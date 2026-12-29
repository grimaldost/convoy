"""The headless driver — the ``convoy run`` engine (shell).

This is the run loop: stage on the base branch, walk the dependency-ordered PRs,
and integrate as it goes. Each PR branches off the *accumulated* integration
state, so a dependent sees its predecessors' merged work; its implementation is
spawned, committed, and gated, and a green PR is merged onto the integration
branch immediately — before the next PR branches from it. Every agent spawn is
economy-accounted to the telemetry file; the run ends with a single
``run_complete`` carrying its outcome, leaving the integration tree checked out
when the whole series is green.

The loop is deliberately fail-loud: a blocking red is never integrated over. On a
blocking red the driver runs a *bounded* fix loop — up to
``series.review.max_fix_attempts`` fix spawns, re-running the gate after each — and
integrates only if the gate goes green; if it is still red after the attempts the
run halts ``blocked`` and processes no later PR, so a dependent of a failed PR
never runs or integrates. The re-gate is the sole arbiter: a red always blocks
regardless of provenance, so attempting a fix can never make things worse and
green is never emitted while the gate is still ``blocking_red``. An infrastructure
failure — whether from the implementation spawn or a fix spawn — halts before the
gate is trusted so a bad matrix stops cleanly rather than being scored. It iterates
``dag.order`` for a one-PR series exactly as for many, and a one-PR series is
behaviorally identical to integrating once at the end.

The pure decisions (DAG order, gate verdict) live in ``core``; this driver owns
the effects and the orchestration around them, composing the shell adapters
(spawn, git, gate runner, telemetry writer) behind their ports.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex

from convoy.core.dag import order
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_BUDGET, EXIT_INFRASTRUCTURE, EXIT_OK
from convoy.core.external_writes import scan_external_writes
from convoy.core.gate import GateVerdict, checks_for, decide, repair_brief
from convoy.core.governance import ResolvedSpawn, effective_governance, resolve_spawn
from convoy.core.preflight import Advisory, Problem
from convoy.core.spec import PR, Series
from convoy.core.telemetry import (
    AdvisoryLine,
    ExternalWriteLine,
    GateCheckLine,
    GateComplete,
    HaltDetail,
    PRSkipped,
    RunComplete,
    RunStart,
    SpawnComplete,
    SpawnStart,
    budget_is_nearing,
)
from convoy.interface.gate_runner import GateRunner
from convoy.interface.git import Git
from convoy.interface.proc import TEXT_ENCODING, TEXT_ERRORS
from convoy.interface.reporter import NullReporter, Reporter
from convoy.interface.spawn import AgentSpawn, SpawnRequest, SpawnResult
from convoy.interface.telemetry_writer import TelemetryWriter


def format_problems(problems: Sequence[Problem]) -> str:
    """A human-readable summary of pre-flight problems: a count plus one located line each."""
    lines = [f'{len(problems)} problem(s) found:']
    lines += [f'  - {problem.where} [{problem.kind}] {problem.message}' for problem in problems]
    return '\n'.join(lines)


def format_advisories(advisories: Sequence[Advisory]) -> str:
    """The same located shape as ``format_problems``, labelled so advice never reads as failure."""
    lines = [f'{len(advisories)} advisory(ies):']
    lines += [
        f'  - {advisory.where} [{advisory.kind}] {advisory.message}' for advisory in advisories
    ]
    return '\n'.join(lines)


@dataclass(frozen=True)
class RunOutcome:
    """A headless run's result: the coarse outcome, whether it integrated, the exit code."""

    outcome: str  # 'completed' | 'blocked' | 'infrastructure' | 'budget'
    integrated: bool
    exit_code: int


def make_run_id() -> str:
    """A lexicographically-sortable run id: UTC ``%Y%m%dT%H%M%SZ`` plus a short random suffix.

    The timestamp prefix orders runs by start time; the random suffix keeps two
    runs started in the same second distinct.
    """
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
    return f'{stamp}-{token_hex(4)}'


def _fix_brief(original_brief: str, verdict: GateVerdict) -> str:
    """The original brief plus the shared failing-checks section.

    The section itself is :func:`convoy.core.gate.repair_brief`, which the gate-only
    envelope also carries — so an external orchestrator repairing a red gate reads the
    same words convoy briefs its own fix spawn with. Only ever called on a blocking red,
    where that section is non-empty.
    """
    return original_brief + '\n\n' + repair_brief(verdict)


# Git's own tooling assumes a short subject: ``--oneline``, ``format:%s``, and the
# 72-column convention every reviewer's terminal is sized for. The whole subject is
# budgeted, not just the summary, since the id prefix spends part of it. Below
# ``_MIN_SUMMARY`` characters a cut sentence carries no information, so the summary is
# dropped rather than shown as a stub.
_SUBJECT_BUDGET = 72
_MIN_SUMMARY = 20
_ELLIPSIS = '...'


def _commit_subject(prefix: str, brief: str) -> str:
    """``<prefix>: <the brief's opening line>``, or bare ``prefix`` when there is none.

    The sweep after each spawn commits whatever the agent left uncommitted, so this text
    becomes the message of record in the integration branch's history. It used to be the
    bare PR id, which made ``git log --oneline`` a list of opaque identifiers — and the id
    is already on the branch name, so it was the one thing the reader could get elsewhere.

    A ``PR`` carries no title, so the prompt's own opening line is the closest thing to a
    human title the series holds. Leading ``#`` marks are stripped, since a prompt written
    as markdown opens with a heading. A line with no alphanumeric character at all is not a
    title (a ``---`` frontmatter fence, a code fence) and falls back to the bare id, as does
    an empty brief — so this never invents a subject where the prompt offers none.

    A long opening line is cut at a word boundary rather than dropped: convoy's own starter
    prompt opens with an 85-character sentence, and most of a real subject beats none. The
    id stays the prefix either way, so anything matching on it by prefix is unaffected.
    """
    summary = next((line for line in map(str.strip, brief.splitlines()) if line), '')
    summary = summary.lstrip('#').strip()
    budget = _SUBJECT_BUDGET - len(prefix) - len(': ')
    if not any(char.isalnum() for char in summary) or budget < _MIN_SUMMARY:
        return prefix
    if len(summary) > budget:
        head = summary[: budget - len(_ELLIPSIS)]
        summary = (head.rsplit(' ', 1)[0] if ' ' in head else head).rstrip() + _ELLIPSIS
    return f'{prefix}: {summary}'


def _gate_event(run_id: str, pr_id: str, attempt: int, verdict: GateVerdict) -> GateComplete:
    """A ``gate_complete`` event for ``verdict``: one line per check plus the derived flags.

    ``attempt`` is 0 for the initial gate and ``n`` after the nth fix spawn's re-gate.
    """
    checks = tuple(
        GateCheckLine(
            name=result.check.name,
            passed=result.passed,
            blocking=result.check.blocking,
            independent=result.check.independent,
            detail=result.detail,
        )
        for result in verdict.results
    )
    return GateComplete(
        run_id=run_id,
        pr_id=pr_id,
        attempt=attempt,
        blocking_red=verdict.blocking_red,
        independent_red=verdict.independent_red,
        checks=checks,
    )


def _skip_remaining(
    telemetry: TelemetryWriter,
    reporter: Reporter,
    run_id: str,
    ordered: Sequence[PR],
    halted_pr_id: str,
    reason: str,
) -> None:
    """Record every PR after ``halted_pr_id`` in ``ordered`` as skipped — telemetry and reporter.

    Once the series halts on ``halted_pr_id`` no later PR in the dependency order is ever
    processed, so each is recorded as skipped with ``reason``. A halt on the last PR
    writes nothing. ``reason`` states why the series stopped, not a direct dependency edge.
    """
    seen_halt = False
    for pr in ordered:
        if seen_halt:
            telemetry.write(PRSkipped(run_id=run_id, pr_id=pr.id, reason=reason))
            reporter.pr_skipped(pr.id, reason)
        elif pr.id == halted_pr_id:
            seen_halt = True


# How much of a non-ok spawn's combined output to keep on its telemetry line — enough to
# diagnose an auth/usage halt from telemetry alone, mirroring the gate's detail bound.
_OUTPUT_TAIL_CHARS = 2000

# The ``pr_skipped.reason`` for a PR a resumed run did not re-process because its work is
# already contained in the integration branch. Distinct from the halt reasons on purpose: a
# consumer folding a resumed run must be able to tell "already done, deliberately not
# re-spent" from "never ran because the series stopped", which are opposite outcomes.
_RESUME_DONE_REASON = 'already integrated before this resume'


def _record_spawn(
    telemetry: TelemetryWriter,
    reporter: Reporter,
    run_id: str,
    pr_id: str,
    role: str,
    result: SpawnResult,
    governed: ResolvedSpawn,
) -> None:
    """Write a ``spawn_complete`` line for ``result`` under ``role``, and narrate it.

    A non-``ok`` classification carries the tail of the spawn's output on the line
    (``output_tail``), so an infrastructure or budget halt is diagnosable without
    re-running the spawn by hand; an ok spawn's stream stays out of telemetry.

    ``governed`` supplies what the spawn was *asked* for, which the result cannot report
    back. Its budget is the ceiling this role's spawn ran under: recorded on every line —
    a reader could previously see what a spawn cost but not how close that was to halting
    the series — and when the spend reaches ``BUDGET_NEARING_FRACTION`` of it, the reporter
    says so too. The cap is unchanged: a bust still truncates and halts. What moves is
    *when* the ceiling becomes visible, from the exit code to the spawn before it. Its
    ``effort`` is recorded for the same reason and a sharper one: the CLI reports nothing
    back about effort and only *warns* on a value it does not know, so without this the
    series file and the ledger could both name a level the spawn never ran at.

    The nearing test reads the provider's reported cost rather than the post-fallback one,
    because the reported cost is what the CLI's own spend cap meters against; an estimate
    substituted for a zero would be measuring a different quantity.

    Every spawn's stream is also scanned for the commands it issued that write outside the
    workspace (``core.external_writes``): a push, a PR, a write to a named GitHub
    repository. A run never pushes, so these are outside what it governs and what its gate
    judged; they are recorded on the line and narrated, and nothing else changes — the
    caller's control flow never reads them.
    """
    output_tail = '' if result.classification == 'ok' else result.output[-_OUTPUT_TAIL_CHARS:]
    writes = scan_external_writes(result.output)
    spend_usd = result.economy.cost_usd
    cap_usd = governed.budget_usd
    nearing = budget_is_nearing(spend_usd, cap_usd)
    telemetry.write(
        SpawnComplete(
            run_id=run_id,
            pr_id=pr_id,
            role=role,
            exit_code=result.exit_code,
            input_tokens=result.economy.input_tokens,
            output_tokens=result.economy.output_tokens,
            num_turns=result.economy.num_turns,
            duration_s=result.economy.duration_s,
            cost_usd=spend_usd,
            effective_model=result.economy.effective_model,
            effort=governed.effort,
            output_tail=output_tail,
            classification=result.classification,
            budget_cap_usd=cap_usd,
            budget_nearing=nearing,
            external_writes=tuple(
                ExternalWriteLine(
                    kind=write.kind, command=write.command, target=write.target, failed=write.failed
                )
                for write in writes
            ),
        )
    )
    reporter.spawn_done(pr_id, role, result)
    if writes:
        reporter.external_writes(pr_id, role, writes)
    if nearing:
        reporter.budget_nearing(pr_id, role, spend_usd, cap_usd)


def _halt(pr: PR, role: str, result: SpawnResult, cap_usd: float | None = None) -> HaltDetail:
    """The located halt record for a spawn that stopped the run.

    ``cap_usd`` is supplied only for a ``budget`` classification — the ceiling that spawn
    actually ran under. For any other halt no ceiling caused it, so both money fields stay
    ``None`` rather than reporting a cap that would send the reader after the wrong fix.
    """
    is_budget = result.classification == 'budget'
    return HaltDetail(
        pr_id=pr.id,
        phase=pr.phase,
        role=role,
        spend_usd=result.economy.cost_usd if is_budget else None,
        cap_usd=cap_usd if is_budget else None,
    )


def run_series(
    series: Series,
    workspace: Path,
    *,
    spawn: AgentSpawn,
    git: Git,
    gate_runner: GateRunner,
    telemetry: TelemetryWriter,
    run_id: str,
    reporter: Reporter | None = None,
    resume: bool = False,
    advisories: Sequence[Advisory] = (),
) -> RunOutcome:
    """Run ``series`` end-to-end in ``workspace``, returning its outcome.

    Stages on ``series.branches.base``, ensures the integration branch exists,
    then walks ``dag.order(series.prs)`` — always via the DAG, whether one PR or
    many. Per PR: check out the integration branch (so the PR branches off the
    *accumulated* integrated state and a dependent sees its predecessors), branch,
    read the prompt, spawn the implementation, record its economy, and (unless the
    spawn was an infrastructure failure) commit and run the gate. A green PR is
    merged onto ``series.branches.integration`` immediately, before the next PR
    branches from it. A blocking red does not integrate; instead the driver runs a
    bounded fix loop (up to ``series.review.max_fix_attempts`` fix spawns, re-gating
    after each) and integrates only if the gate turns green. If it is still red
    after the attempts the run halts ``blocked`` and processes no later PR, so a
    dependent of a failed PR never runs or integrates; an infrastructure
    classification (from the implementation or a fix spawn) halts before the gate is
    trusted. Green is never emitted while the gate is still ``blocking_red``. When
    every PR is green, the integration branch — carrying every PR's work — is left
    checked out.

    With ``resume``, the existing integration branch is checked out instead of created,
    and any PR whose branch is already contained in it (``git merge-base --is-ancestor``)
    is recorded as skipped and not re-spawned: after a halt that branch provably retains
    every green merge, so re-running those PRs would pay again for work already present. A
    PR branch that exists but never merged is a partial or gate-failed attempt; it is
    deleted and re-attempted from the current integration state rather than built on. The
    caller verifies the integration branch exists before the run starts.
    """
    reporter = reporter if reporter is not None else NullReporter()
    # Recorded and narrated at the top, before anything is staged. The caller pre-flighted;
    # this run carries what that said so a reader of the ledger — or of stderr — sees it
    # without having to have run `convoy validate` separately first.
    telemetry.write(
        RunStart(
            run_id=run_id,
            series_id=series.id,
            advisories=tuple(
                AdvisoryLine(kind=a.kind, where=a.where, message=a.message) for a in advisories
            ),
            spec_path=series.spec_path,
            spec_sha256=series.spec_sha256,
        )
    )
    reporter.run_start(series.id, run_id, len(series.prs))
    reporter.advisories(advisories)

    # Stage on base, then create the integration branch from it. v1 requires a CLEAN
    # base: this creates the integration branch (and each PR branch below) with
    # ``git checkout -b``, which fails loud if the branch already exists — so a re-run
    # must first reset the workspace to base and delete the prior integration / PR
    # branches (see "Limits and re-runs" in the convoy skill). Every PR below branches
    # off the accumulated integration state rather than off base.
    #
    # Resuming inverts that one step: the integration branch already exists and carries
    # every PR the halted run merged, so it is checked out rather than created. Its
    # existence is verified before the run starts (``run_service``), so reaching here
    # with ``resume`` means it is there.
    if resume:
        git.checkout(series.branches.integration)
    else:
        git.checkout(series.branches.base)
        git.checkout(series.branches.integration, create=True)

    ordered = order(series.prs)
    for pr in ordered:
        # Branch off the accumulated integration state so this PR builds on every
        # predecessor already merged onto the integration branch.
        git.checkout(series.branches.integration)

        if resume and git.branch_exists(pr.branch):
            if git.is_merged_into(pr.branch, series.branches.integration):
                # Its work is already in the integration branch — the halted run got this
                # far and merged it. Re-running would re-spend to reproduce work that is
                # provably present, which is the whole cost this flag exists to avoid.
                telemetry.write(PRSkipped(run_id=run_id, pr_id=pr.id, reason=_RESUME_DONE_REASON))
                reporter.pr_skipped(pr.id, _RESUME_DONE_REASON)
                continue
            # The branch exists but never merged: a partial or gate-failed attempt from the
            # halted run. Drop it and re-attempt from the current integration state rather
            # than layering a new attempt on a failed one. Strictly narrower than --fresh,
            # which deletes every PR branch including the integrated ones.
            git.delete_branch(pr.branch)

        git.checkout(pr.branch, create=True)

        # UTF-8 pinned, replacement over crash: by here money is already spent on the
        # series, so a stray byte in a prompt degrades the brief instead of halting it.
        brief = (Path(series.paths.prompts) / pr.prompt).read_text(
            encoding=TEXT_ENCODING, errors=TEXT_ERRORS
        )

        # A PR's own model/tier/effort layer over [governance] here, once, and the same
        # resolved governance drives both this PR's implementation spawn and its fix spawn
        # below — so a repair never runs on a different model than the work it repairs.
        pr_governance = effective_governance(series.governance, pr)
        governed = resolve_spawn(pr_governance, 'implementation')
        request = SpawnRequest(
            brief=brief,
            model=governed.model,
            effort=governed.effort,
            permission_mode=governed.permission_mode,
            budget_usd=governed.budget_usd,
            tools=governed.tools,
            timeout_seconds=governed.timeout_seconds,
        )
        # Written BEFORE the spawn, so the ledger names the PR in flight for the 30–90
        # minutes it takes rather than only once it is over.
        telemetry.write(SpawnStart(run_id=run_id, pr_id=pr.id, role='implementation'))
        result = spawn.spawn(request, workspace)
        _record_spawn(telemetry, reporter, run_id, pr.id, 'implementation', result, governed)

        if result.classification == 'infrastructure':
            reason = f'series halted at {pr.id} (infrastructure) before this PR started'
            _skip_remaining(telemetry, reporter, run_id, ordered, pr.id, reason)
            telemetry.write(
                RunComplete(
                    run_id=run_id,
                    outcome='infrastructure',
                    integrated=False,
                    halt=_halt(pr, 'implementation', result),
                )
            )
            reporter.run_done('infrastructure', False)
            return RunOutcome('infrastructure', False, EXIT_INFRASTRUCTURE)

        if result.classification == 'budget':
            # A budget-truncated spawn is untrustworthy partial work: halt the PR before
            # committing, gating, or integrating it. Distinct outcome/exit for an observer.
            reason = f'series halted at {pr.id} (budget) before this PR started'
            _skip_remaining(telemetry, reporter, run_id, ordered, pr.id, reason)
            telemetry.write(
                RunComplete(
                    run_id=run_id,
                    outcome='budget',
                    integrated=False,
                    halt=_halt(pr, 'implementation', result, governed.budget_usd),
                )
            )
            reporter.run_done('budget', False)
            return RunOutcome('budget', False, EXIT_BUDGET)

        git.commit_all(_commit_subject(pr.id, brief))

        # Gate the PR, then repair on a blocking red. The re-gate after each fix is
        # the sole arbiter: a red always blocks regardless of provenance, so
        # attempting a fix never makes things worse and green is never emitted while
        # the gate is still red. Bounded by ``series.review.max_fix_attempts`` — zero
        # means a blocking red halts immediately with no fix spawn.
        #
        # Resolved ONCE per PR and reused by the re-gate below, so a repair is judged by
        # exactly the checks that failed it. A check with no ``phases`` gates every PR, so
        # a series that scopes nothing selects the whole tuple here, as it always did.
        pr_checks = checks_for(series.checks, pr)
        verdict = decide(gate_runner.run(workspace, pr_checks))
        telemetry.write(_gate_event(run_id, pr.id, 0, verdict))
        reporter.gate_result(pr.id, 0, verdict)
        attempts = 0
        while verdict.blocking_red and attempts < series.review.max_fix_attempts:
            attempts += 1
            reporter.fix_attempt(pr.id, attempts, series.review.max_fix_attempts)
            # Reuse this PR's own resolved governance so the fix runs on the same model as
            # the implementation it repairs, not the series model.
            governed = resolve_spawn(pr_governance, 'fix')
            fix_request = SpawnRequest(
                brief=_fix_brief(brief, verdict),
                model=governed.model,
                effort=governed.effort,
                permission_mode=governed.permission_mode,
                budget_usd=governed.budget_usd,
                tools=governed.tools,
                timeout_seconds=governed.timeout_seconds,
            )
            telemetry.write(SpawnStart(run_id=run_id, pr_id=pr.id, role='fix'))
            fix_result = spawn.spawn(fix_request, workspace)
            _record_spawn(telemetry, reporter, run_id, pr.id, 'fix', fix_result, governed)

            if fix_result.classification == 'infrastructure':
                reason = f'series halted at {pr.id} (infrastructure) before this PR started'
                _skip_remaining(telemetry, reporter, run_id, ordered, pr.id, reason)
                telemetry.write(
                    RunComplete(
                        run_id=run_id,
                        outcome='infrastructure',
                        integrated=False,
                        halt=_halt(pr, 'fix', fix_result),
                    )
                )
                reporter.run_done('infrastructure', False)
                return RunOutcome('infrastructure', False, EXIT_INFRASTRUCTURE)

            if fix_result.classification == 'budget':
                reason = f'series halted at {pr.id} (budget) before this PR started'
                _skip_remaining(telemetry, reporter, run_id, ordered, pr.id, reason)
                telemetry.write(
                    RunComplete(
                        run_id=run_id,
                        outcome='budget',
                        integrated=False,
                        # The FIX role's ceiling, not the implementation's — a repair
                        # exhausting its own smaller cap is a different diagnosis.
                        halt=_halt(pr, 'fix', fix_result, governed.budget_usd),
                    )
                )
                reporter.run_done('budget', False)
                return RunOutcome('budget', False, EXIT_BUDGET)

            # The PR's own brief, not the fix brief: both commits then name the same work,
            # and the ``-fix-N`` suffix already says which kind of commit this is.
            git.commit_all(_commit_subject(f'{pr.id}-fix-{attempts}', brief))
            verdict = decide(gate_runner.run(workspace, pr_checks))
            telemetry.write(_gate_event(run_id, pr.id, attempts, verdict))
            reporter.gate_result(pr.id, attempts, verdict)

        if verdict.blocking_red:
            _skip_remaining(
                telemetry,
                reporter,
                run_id,
                ordered,
                pr.id,
                f'series halted at {pr.id} (blocked) before this PR started',
            )
            telemetry.write(
                RunComplete(
                    run_id=run_id,
                    outcome='blocked',
                    integrated=False,
                    # No spawn hit a ceiling here: the gate stayed red after the bounded
                    # fix loop, so the halt belongs to the gate, not to a role's budget.
                    halt=HaltDetail(pr_id=pr.id, phase=pr.phase, role='gate'),
                )
            )
            reporter.run_done('blocked', False)
            return RunOutcome('blocked', False, EXIT_BLOCKED)

        # Green: integrate this PR now so the next one branches from it. git.merge
        # checks out the integration branch and leaves it checked out.
        git.merge(pr.branch, series.branches.integration)
        reporter.integrated(pr.id)

    telemetry.write(RunComplete(run_id=run_id, outcome='completed', integrated=True))
    reporter.run_done('completed', True)
    return RunOutcome('completed', True, EXIT_OK)
