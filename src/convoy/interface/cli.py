"""convoy command-line interface."""

import errno
import json
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

import typer

from convoy import __version__
from convoy.core.advisory import Advisory
from convoy.core.exit_codes import EXIT_OK, EXIT_USAGE
from convoy.core.gate import GateUsageError
from convoy.core.governance import GovernanceError
from convoy.core.preflight import Problem, unlisted_phases
from convoy.core.spec import (
    ATTEMPT,
    INTEGRATION,
    Check,
    GateSpec,
    Series,
    SpecError,
    gate_file_fault,
    load_gate_spec,
    load_series,
    lookalike_phase_advisories,
    unread_key_advisories,
)
from convoy.interface.drivers.headless import (
    format_advisories,
    format_problems,
    make_run_id,
)
from convoy.interface.fs_probe import isolation_result
from convoy.interface.gate_scaffold import GateScaffoldError, scaffold_gate
from convoy.interface.gate_service import (
    GATE_BUDGET_SECONDS,
    HOOK_MARGIN_SECONDS,
    HOOK_TIMEOUT_SECONDS,
    LOOK_LIMIT_SECONDS,
    TRUST_FILE,
    advisory_only_detail,
    convoy_home,
    find_gate_spec,
    gate_brief_envelope,
    gate_envelope,
    gate_root,
    gate_spec_env,
    gate_usage_envelope,
    gated_tree,
    hook_plan,
    judged_target,
    load_gate_spec_file,
    machine_slots,
    oracles_root_for,
    project_root_of,
    resolve_gate_spec,
    run_gate,
    trust_hint,
    trust_project,
    working_tree_of,
)
from convoy.interface.gate_slot import MACHINE_FILE
from convoy.interface.git import Git, GitError
from convoy.interface.hook import run_hook, slot_wait_seconds, time_to_spare
from convoy.interface.machine import MachineFolderError, init_machine
from convoy.interface.preflight_probe import check_pins, preflight
from convoy.interface.proc import kill_seconds
from convoy.interface.reporter import NullReporter, Reporter, StderrReporter
from convoy.interface.run_service import (
    PreflightError,
    abandon_orphaned_run,
    run_series_headless,
)
from convoy.interface.run_summary import (
    ABANDONED_BY_UNLOCK_REASON,
    error_kind,
    orphaned_run_id,
    status_of,
    summarize_run,
)
from convoy.interface.scaffold import ScaffoldError, scaffold
from convoy.interface.streams import harden_std_streams, say
from convoy.interface.verdict_store import FOREVER, gate_recorder, prune
from convoy.interface.verify_service import read_series, verify_lines, verify_report
from convoy.interface.verify_service import verify as verify_tree
from convoy.interface.workspace_lock import (
    WorkspaceBusyError,
    lock_ownership,
    lock_path,
    remove_stale_lock,
)

app = typer.Typer(
    help='Governed, measurable multi-PR execution engine.',
    no_args_is_help=True,
    add_completion=False,
    # Help text names TOML sections (`[[checks]]`, `[series]`); Rich markup would read them as
    # style tags and drop them from the rendered help.
    rich_markup_mode=None,
    # Said, not left to the installed default: a traceback with local values would print the
    # environment of a check.
    pretty_exceptions_show_locals=False,
)
machine_app = typer.Typer(
    help='The settings and the slots that the gates of every account of this machine share.',
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_show_locals=False,
)
app.add_typer(machine_app, name='machine')
store_app = typer.Typer(
    help='The store in which the gates of this account leave a folder each.',
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_show_locals=False,
)
app.add_typer(store_app, name='store')


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit


@app.callback()
def root(
    version: bool = typer.Option(
        False,
        '--version',
        callback=_version_callback,
        is_eager=True,
        help='Show the convoy version and exit.',
    ),
) -> None:
    """convoy — governed, measurable multi-PR execution."""


def _read_or_exit(series_file: Path) -> str:
    """Read ``series_file`` as UTF-8, or exit ``EXIT_USAGE`` with a message."""
    try:
        return series_file.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError: the read is pinned to UTF-8, so a legacy-encoded file is a
        # usage error like malformed TOML — never an uncaught traceback.
        say(str(exc))
        raise typer.Exit(EXIT_USAGE) from exc


def _load_or_exit(series_file: Path) -> Series:
    """Read and structurally parse ``series_file``, or exit ``EXIT_USAGE`` with a message."""
    try:
        return load_series(_read_or_exit(series_file))
    except SpecError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_USAGE) from exc


_WORKSPACE_HELP = (
    'The git repository to operate on (the scored tree). Defaults to the current '
    'directory, which is what the workspace was implicitly before this option existed.'
)


_STATUS_WORKSPACE_HELP = (
    'The git repository the run operates on. Read for one thing: the run lock names its '
    'owner, which is what separates a run still going from one whose driver is gone. '
    'Defaults to the current directory; nothing is written to it.'
)


def _workspace_or_exit(workspace: Path | None) -> Path:
    """Resolve the workspace — ``--workspace`` when given, else the cwd — or exit ``EXIT_USAGE``.

    Resolved at call time, never at import: a module-level ``Path.cwd()`` default would
    freeze whatever directory the process started in. A path that is not an existing
    directory fails here with one located message, rather than surfacing later as a
    confusing git or filesystem error against a tree that was never there.
    """
    resolved = Path.cwd() if workspace is None else workspace
    if not resolved.is_dir():
        say(f'workspace is not an existing directory: {resolved}')
        raise typer.Exit(EXIT_USAGE)
    return resolved


# The four tables that mark an orchestration series. ``load_gate_spec`` reads none of the
# first three, and of ``[[prs]]`` only the ``id``, ``phase`` and ``depends_on``, for a check
# carrying ``phases_from``. A file carrying any one of them is a series whatever else is wrong with
# it, and must never be answered with a gate's narrower yes. ``[governance]`` is absent from
# the set on purpose: the gate loader does read one field from it, so a gate-only file
# may legitimately carry it.
_SERIES_ONLY_TABLES = frozenset({'branches', 'paths', 'review', 'prs'})


def _is_gate_shaped(text: str) -> bool:
    """Whether ``text`` carries no orchestration table, and so may be read as a gate.

    Shape, not validity: a file that answers yes here still has to satisfy
    ``load_gate_spec``. Unparseable TOML is not gate-shaped — the series loader has
    already produced the better message for it.
    """
    try:
        data = tomllib.loads(text)
    except ValueError:
        return False
    return not (_SERIES_ONLY_TABLES & data.keys())


def _declares_a_gate(text: str) -> bool:
    """Whether ``text`` has ``[[checks]]`` and neither ``[branches]`` nor ``[[prs]]``.

    What a file written for the gate looks like, whatever else it carries, so the reason the
    gate loader refuses it is the one to report.
    """
    try:
        data = tomllib.loads(text)
    except ValueError:
        return False
    return 'checks' in data and not ({'branches', 'prs'} & data.keys())


def _validate_gate_only_or_exit(
    text: str, workspace: Path | None, series_error: SpecError, series_file: Path
) -> None:
    """Validate ``text`` as a gate-only file, or report the series failure it really is.

    Reached only when :func:`load_series` has already refused ``text``. The gate loader
    reads ``[series] id``, ``[[checks]]`` and one ``[governance]`` field, and reads the values of
    ``[[prs]]`` only for ``phases_from`` and for a gate asked about a task, so it accepts any
    series whose defect lies in what it does not read — which would turn every such broken
    orchestration file into a passing gate. ``_is_gate_shaped`` is the guard: a
    file carrying ``[branches]``, ``[paths]``, ``[review]`` or ``[[prs]]`` is reported as
    the broken series it is, exit code included.

    For a file that is gate-shaped and loads, the pre-flight that remains meaningful is
    the pair of refusals ``convoy gate`` can decide from the spec alone: a selection with
    no blocking check assures nothing, and a blocking independent check whose oracle is
    in-tree or absent makes the gate self-graded. Both are told before the checks cost
    anything, in the gate's own words, and with them a pinned file outside the workspace that
    is not as pinned: a problem for a check that blocks, an advisory for one that does not. The
    refusals that depend on a selection are left to the gate, which alone takes ``--phase`` and
    ``--check``.

    When both loaders refuse, the gate loader's reason is reported for a file with
    ``[[checks]]`` and neither ``[branches]`` nor ``[[prs]]`` (:func:`_declares_a_gate`), and
    ``series_error`` otherwise — a file that meant to be a series should not be told it is a
    bad gate.
    """
    declares_a_gate = _declares_a_gate(text)
    if not (_is_gate_shaped(text) or declares_a_gate):
        say(str(series_error))
        raise typer.Exit(EXIT_USAGE)
    try:
        # A project spec is entitled to the same environment `convoy gate` gives it when it
        # finds the file, or validate would blame a missing table for an unset CONVOY_ORACLES. In a
        # linked worktree that is the held-out folder of the worktree's anchor.
        project = project_root_of(series_file.absolute())
        root = None if project is None else oracles_root_for(project, os.environ)
    except (OSError, UnicodeDecodeError) as exc:
        # Of the trust list, the one file read here whose errors are not taken as an answer.
        say(f'the trust list {convoy_home(os.environ) / TRUST_FILE} cannot be read: {exc}')
        raise typer.Exit(EXIT_USAGE) from exc
    try:
        spec = load_gate_spec(text, env=gate_spec_env(series_file, os.environ, root=root))
    except SpecError as exc:
        say(str(exc if declares_a_gate else series_error))
        raise typer.Exit(EXIT_USAGE) from exc
    if not _is_gate_shaped(text):
        # The gate loads it, and it still carries a table only a series has.
        say(str(series_error))
        raise typer.Exit(EXIT_USAGE)
    # Every line here and in ``validate`` goes through ``say``: a stderr nobody reads must
    # change neither the answer nor the exit code.
    if spec.advisories:
        say(format_advisories(spec.advisories))
    if not any(check.blocking for check in spec.checks):
        say(advisory_only_detail(spec.checks))
        raise typer.Exit(EXIT_USAGE)
    target = _workspace_or_exit(workspace)
    refused = [result for check in spec.checks if (result := isolation_result(target, check))]
    problems = [
        Problem(kind='isolation', where=f'[[checks]] {r.check.name!r}', message=r.detail)
        for r in refused
    ]
    pin_problems, pin_advisories = check_pins(spec.checks, target)
    problems += pin_problems
    advisories = (*_requires_advisories(spec.checks), *pin_advisories)
    if advisories:
        say(format_advisories(advisories))
    if problems:
        say(format_problems(problems))
        raise typer.Exit(EXIT_USAGE)
    warning = _gate_budget_warning(spec)
    if warning:
        say(warning)
    typer.echo('ok (gate-only)')


def _requires_advisories(checks: Sequence[Check]) -> tuple[Advisory, ...]:
    """An advisory for each check that names no command it ``requires``; ``validate``'s alone."""
    return tuple(
        Advisory(
            kind='requires',
            where=f'[[checks]] {check.name!r}',
            message=(
                'names no command it requires, so a program it needs and does not find is a '
                'red of the work; list the programs in requires, and it is one of the environment'
            ),
        )
        for check in checks
        if not check.requires
    )


# With less than this for its two waits, a firing of the hook hardly ever meets the end of
# another gate.
_LEAST_WAIT_SECONDS = 60


def _gate_budget_warning(spec: GateSpec) -> str:
    """The advisory for a gate that leaves a firing of the hook too little time, or ``''``.

    One threshold is ``GATE_BUDGET_SECONDS``, the one the scaffold fits its checks into, not
    the bare hook timeout: a gate between the two fits the timeout but leaves a firing that
    finds another gate running little time to wait, or none. How much is the hook's own plan
    (:func:`~convoy.interface.hook.time_to_spare`) for the checks of this file that a hook may
    run (``gate_service.hook_plan``). It keeps time to
    end each check, so many short ones may use it up inside the budget: the other threshold is
    ``_LEAST_WAIT_SECONDS`` of it. ``validate`` asks for a gate-only file alone: a full series gets
    no such warning, also when it is a project's spec.

    The hook consequence is stated conditionally: only the project's own spec ever runs
    under the hook, and a file given to ``convoy_gate``, or to ``convoy gate`` as an
    argument, is bounded by its checks' own timeouts alone.
    """
    planned = hook_plan(spec)
    worst_case, count = planned.worst_case_seconds, len(planned.checks)
    spare = time_to_spare(worst_case, count)
    over = worst_case > GATE_BUDGET_SECONDS
    if not over and spare >= _LEAST_WAIT_SECONDS:
        return ''
    found = (
        f'warning: the limits of the {count} check(s) add up to {worst_case} s, '
        f'{"over" if over else "within"} the {GATE_BUDGET_SECONDS} s a gate may use of the '
        f'{HOOK_TIMEOUT_SECONDS} s hook timeout'
    )
    if not over:
        found += f', but their number leaves a firing less than {_LEAST_WAIT_SECONDS} s to wait'
    killed = 'Claude Code kills a hook that outlasts the timeout without a word'
    if worst_case > HOOK_TIMEOUT_SECONDS:
        consequence = killed
    else:
        ending = kill_seconds(count)
        looks = 2 * LOOK_LIMIT_SECONDS
        consequence = (
            f'the hook needs {HOOK_MARGIN_SECONDS} s for itself, {looks} s for what it asks git '
            f'about the tree and {ending:g} s to end checks that pass their limit, so '
        )
        if spare:
            consequence += (
                f'a firing can wait {spare:g} s in all: {slot_wait_seconds(spare):g} s for a slot '
                f'of the machine and at least {spare - slot_wait_seconds(spare):g} s for another '
                'firing that gates the same tree, and it gives up, with no check run, when either '
                'wait ends'
            )
        else:
            consequence += (
                'a firing does not wait: it gives up, with no check run, when another gate holds '
                'the slot of the machine or another firing gates the same tree'
            )
        if HOOK_MARGIN_SECONDS + looks + worst_case + ending > HOOK_TIMEOUT_SECONDS:
            consequence += (
                '; when its checks pass their limits it may outlast the timeout, and ' + killed
            )
    return (
        f"{found}: if this file is the project's hook spec, {consequence}. "
        'A file only ever given to convoy_gate, or to `convoy gate` as an argument, never '
        'runs under the hook timeout. Lower timeout_seconds, or have fewer checks in the file: '
        'merge short ones, or move some to another file.'
    )


class _SeriesFlagRejected(typer.BadParameter):
    """A usage error (exit 2) that shows its message as written.

    Typer's own ``BadParameter`` is the one public usage-error class that survives typer
    vendoring Click (from 0.27 on, a raw ``click.UsageError`` escapes as a traceback); the
    override drops its "Invalid value for ..." prefix.
    """

    def format_message(self) -> str:
        return self.message


def _named_series_rejected(ctx: typer.Context, _param: object, value: str | None) -> None:
    """Reject ``--series`` / ``--series-file`` by naming the positional form.

    The MCP surface takes ``series_file=``, so a caller who carries that name over to the
    command line types a flag the CLI does not have. Click would answer with a bare "No such
    option"; this answers with the form that works. It raises ``UsageError``, which exits 2
    exactly as Click's own unknown-option error does, so the exit taxonomy does not change.
    The option is declared eager so this runs before Click reports a missing positional.
    """
    if value is not None:
        raise _SeriesFlagRejected(
            f'the series file is positional, not a flag: convoy {ctx.info_name} <series.toml>',
            ctx=ctx,
        )


_RejectedSeriesFlag = Annotated[
    str | None,
    typer.Option(
        '--series',
        '--series-file',
        hidden=True,
        is_eager=True,
        callback=_named_series_rejected,
    ),
]


@app.command()
def validate(
    series_file: Path,
    _series_flag: _RejectedSeriesFlag = None,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
) -> None:
    """Validate a series without running it: structure, model resolution, paths, gate isolation.

    The filesystem checks — ``[paths]`` existence, ``outputs`` out-of-tree,
    independent-check asset isolation, and pinned files outside the workspace — are
    evaluated against ``--workspace`` (default: the current directory), so validate against
    the same tree you will run against.

    Advisories (a PR that phase-scoped checks leave ungated, a PR whose tag ``--phase``
    would refuse while a check is scoped, a name in the file that convoy tells as
    unread (``env`` under ``[series]`` among them), a pinned file outside the workspace that is
    not as pinned for a check that does not block, and with ``phases_from`` phases that differ
    only in case or end spaces, and a check that names no command it ``requires``) print to
    stderr and do NOT change the exit code: stdout stays
    ``ok`` and the exit stays 0, because an advisory describes an unusual series, not an invalid
    one.

    A **gate-only** file — one carrying just ``[series] id`` and ``[[checks]]``, the
    input ``convoy gate`` accepts — is validated as the gate it is rather than rejected
    as a series missing its orchestration sections. It gets the two refusals that stay
    decidable without a run, both in ``convoy gate``'s own words: the selection must
    contain a blocking check, and every blocking independent check must back its
    isolation. It is refused too, as a series is, when a check that blocks pins a file outside
    the workspace that is not as pinned. Stdout otherwise says ``ok (gate-only)``, naming the
    narrower answer.

    The narrower answer is only ever given to a file that is actually gate-shaped. A
    file carrying ``[branches]``, ``[paths]``, ``[review]`` or ``[[prs]]`` is an
    orchestration series, so a defect anywhere in it is reported as a broken series —
    exit ``3``, never a gate's pass, in the series loader's words, or in the gate loader's when
    that one refuses a file with ``[[checks]]`` and neither ``[branches]`` nor ``[[prs]]``.
    Without that guard the gate loader, which ignores ``[branches]``, ``[paths]`` and
    ``[review]`` and reads the values of ``[[prs]]`` only for ``phases_from`` and for a gate
    asked about a task, would validate any series that had quietly lost one. So a checks-only
    file whose check carries ``phases_from`` needs ``[[prs]]`` and is judged here as a series,
    although ``convoy gate`` runs it.
    """
    text = _read_or_exit(series_file)
    # Asked first: the run's loader says nothing of a check table in a file without the stamp,
    # and for a file with no [[checks]] it would give its own reason.
    if fault := gate_file_fault(text):
        say(fault)
        raise typer.Exit(EXIT_USAGE)
    try:
        series = load_series(text)
    except SpecError as series_error:
        _validate_gate_only_or_exit(text, workspace, series_error, series_file)
        return
    target = _workspace_or_exit(workspace)
    report = preflight(series, target)
    pin_problems, pin_advisories = check_pins(series.checks, target)
    rows = [(pr.id, pr.phase) for pr in series.prs]
    # Look-alike phases matter where the gate knows the phases of [[prs]]: with phases_from.
    alike = lookalike_phase_advisories(rows) if series.pr_phases else ()
    # What these add to the pre-flight's own advisories is said here alone, so no run report
    # has it.
    advisories = (
        *unread_key_advisories(text),
        *alike,
        *report.advisories,
        *unlisted_phases(series),
        *_requires_advisories(series.checks),
        *pin_advisories,
    )
    if advisories:
        say(format_advisories(advisories))
    problems = (*report.problems, *pin_problems)
    if problems:
        say(format_problems(problems))
        raise typer.Exit(EXIT_USAGE)
    typer.echo('ok')


def _gate_usage_exit(
    exc: Exception,
    json_summary: bool,
    series_id: str | None = None,
    log_dir: str | None = None,
) -> typer.Exit:
    """Report a gate usage failure on both channels and build the ``EXIT_USAGE`` exit.

    Under ``--json`` stdout still carries exactly one parseable object — the same usage
    envelope the MCP tool returns — because the failure case is the one a machine
    consumer most needs to classify (the reasoning ``run``'s ``_emit_failure_json``
    already records).
    """
    if json_summary:
        typer.echo(
            json.dumps(
                gate_usage_envelope(
                    exc, error_kind=error_kind(exc), series_id=series_id, log_dir=log_dir
                )
            )
        )
    say(str(exc))
    return typer.Exit(EXIT_USAGE)


def _note_the_hooks_decision(spec_path: Path, target: Path) -> None:
    """Say on stderr when the hook would not run the discovered *spec_path* as it stands.

    A discovered project spec is used here because the operator asked; the hook would not run
    it until the project is trusted, and a silent difference between the two surfaces is
    exactly what an operator cannot see. The note describes the hook's own decision
    (``judged_target``), fallback included.
    """
    try:
        hooked = judged_target(spec_path, target, os.environ)
        decision = hooked.decision
        hint = trust_hint(hooked.workspace, os.environ)
    except (OSError, UnicodeDecodeError, SpecError) as exc:
        hooked, decision, hint = None, None, ''
        say(f'note: {exc}')
    status = 'untrusted' if decision is None else decision.status
    if status == 'trusted' and hooked is not None and hooked.fallback_from is not None:
        judged = gated_tree(hooked, working_tree_of(target) or target.resolve())
        say(
            f'note: {spec_path} is not vouched for, so the hook judges {judged} with '
            f'{hooked.spec} instead',
        )
    elif status == 'differs' and decision is not None:
        say(
            f"note: this worktree's gate spec differs from the one trusted for "
            f'{decision.anchor}; the hook refuses it until the two match (commit the '
            f'trusted spec where the worktree is made from)',
        )
    elif status == 'changed':
        say(
            f'note: the gate spec changed since the hook was armed; to re-arm it, {hint}',
        )
    elif status != 'trusted' and decision is not None:
        say(f'note: the hook is not armed for this project; to arm it, {hint}')


@app.command()
def gate(
    series_file: Annotated[
        Path | None,
        typer.Argument(
            help=(
                'The file holding the [[checks]] to run: a full series.toml, or a minimal '
                '[series] id + [[checks]] file. Omitted, the project gate spec is used: '
                '.convoy/gate.toml in the workspace and its parents, nearest first, then '
                "the session project's ($CONVOY_PROJECT_DIR, else $CLAUDE_PROJECT_DIR), then "
                "the main checkout's when the workspace is a linked git worktree; none found is a "
                'usage failure.'
            ),
            show_default=False,
        ),
    ] = None,
    _series_flag: _RejectedSeriesFlag = None,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
    phase: Annotated[
        list[str] | None,
        typer.Option(
            '--phase',
            help=(
                'Run the checks a PR carrying this phase tag would be gated on — the '
                'unscoped checks plus the ones scoped to it. Repeatable: the tags union, '
                'and a tag no blocking check covers is refused, at the judging point asked. '
                'Without it and without --check, every check of the judging point runs, or of '
                'the tasks named. A tag that no check '
                'declares, nor [[prs]] in a file with phases_from, is refused (usage), not '
                'silently narrowed to a green.'
            ),
        ),
    ] = None,
    check: Annotated[
        list[str] | None,
        typer.Option(
            '--check',
            metavar='NAME',
            help=(
                'Run only the check of this name. Repeatable; the named checks run in '
                'the order the file declares them, each once, and the envelope says '
                'partial. A name no check has, --check with --phase, or a check that gates '
                'none of the tasks named or is not judged at the point, is refused (usage).'
            ),
        ),
    ] = None,
    at: Annotated[
        str,
        typer.Option(
            '--at',
            metavar='attempt|integration',
            help=(
                "The judging point: attempt, a task's own tree, or integration, the tree that "
                'results from joining the task to the base. A check whose judged_at names the '
                'other point is not run, and the envelope lists it in not_applicable; one named '
                'with --check is refused (usage).'
            ),
        ),
    ] = ATTEMPT,
    task: Annotated[
        list[str] | None,
        typer.Option(
            '--task',
            metavar='ID',
            help=(
                'At attempt: judge this [[prs]] table, one only, by the checks that gate its '
                'phase, which '
                '--phase or --check may narrow. One that no blocking check gates is refused '
                '(usage), unless it states ungated.'
            ),
            show_default=False,
        ),
    ] = None,
    members: Annotated[
        list[str] | None,
        typer.Option(
            '--members',
            metavar='IDS',
            help=(
                'At integration: the [[prs]] ids of the tasks joined so far and the one being '
                'joined, separated by commas. Repeatable. The checks that gate any of them run, '
                'and each task is held to the rule --task has.'
            ),
            show_default=False,
        ),
    ] = None,
    base: Annotated[
        str | None,
        typer.Option(
            '--base',
            metavar='COMMIT',
            help=(
                'The base commit, as git resolves it. A check that declares reads is given it '
                'as CONVOY_BASE, and the task or tasks as CONVOY_TASK or CONVOY_MEMBER_TASKS; '
                'without what it needs the gate is refused (usage).'
            ),
            show_default=False,
        ),
    ] = None,
    json_summary: Annotated[
        bool,
        typer.Option(
            '--json',
            help=(
                'Print the gate envelope to stdout as one JSON object — the same envelope '
                'the MCP tool returns. Without it, stdout carries only the outcome word.'
            ),
        ),
    ] = False,
    brief: Annotated[
        bool,
        typer.Option(
            '--brief',
            help=(
                'Print the compact envelope — {ok, outcome, repair_brief, partial, classes, '
                'convoy_version} — as one JSON object, for a caller that reads the verdict '
                'inside a model '
                'turn and wants nothing else in it. It tells neither the phases nor the '
                'counts, so completed there may speak for a part of the checks. Usage paths '
                'print the usage envelope, as under --json.'
            ),
        ),
    ] = False,
    log_dir: Annotated[
        Path | None,
        typer.Option(
            '--log-dir',
            help=(
                "The folder for this run's record: each check's whole output under checks/, "
                'results.jsonl with a line per finished run of a check, and envelope.json. Created '
                'when absent; one that is not empty, or that is the workspace or inside it, is '
                'refused (usage). Without it, a new folder in the store: $CONVOY_GATE_LOG_ROOT, '
                'else store in config.toml of CONVOY_HOME (default ~/.convoy), else store/ there. '
                'Its path goes to stderr before the first check, and no gate deletes it. With '
                'record = false in that config.toml nothing is written, here neither.'
            ),
            show_default=False,
        ),
    ] = None,
    init: Annotated[
        bool,
        typer.Option(
            '--init',
            help=(
                'Scaffold the project gate spec at .convoy/gate.toml (plus a .gitignore for '
                "the hook's log and locks) from the toolchain found in the workspace — the "
                "project's own suite as blocking, non-independent checks — and exit. Refuses to "
                'overwrite. Nothing detected writes a placeholder check that stays red '
                'until you declare the checks.'
            ),
        ),
    ] = False,
    independent: Annotated[
        str | None,
        typer.Option(
            '--independent',
            metavar='NAME',
            help=(
                'With --init: also scaffold a held-out oracle NAME.py under CONVOY_ORACLES '
                '(default ~/.convoy/oracles/<project dir name>/) and declare it as a '
                'blocking independent check referencing ${CONVOY_ORACLES}. The placeholder '
                'stays red until written — write it before dispatching any implementer.'
            ),
        ),
    ] = None,
    trust: Annotated[
        bool,
        typer.Option(
            '--trust',
            help=(
                'Arm the hook for this workspace: record its root in the per-machine trust '
                'list (CONVOY_HOME/hook-trust.toml, default ~/.convoy/), which the hook '
                "requires before it runs a project's checks — a cloned .convoy/gate.toml "
                'must not run commands on dispatch until you say so. Needs an existing '
                'project spec; --init does not trust the project it scaffolds, so run '
                '--trust after it.'
            ),
        ),
    ] = False,
) -> None:
    """Run a series' ``[[checks]]`` against a workspace once — no spawn, no branch, no merge.

    The gate framework standalone: for verifying work produced *outside* convoy (an
    external orchestrator's diff, a hand-written branch) with the same deterministic
    checks, the same fail-closed independence guard, and the same verdict rules a
    governed run applies after every PR. ``series_file`` may be a full series.toml or a
    minimal file carrying only ``[series] id`` and ``[[checks]]``. A check a limit killed is run
    again, as ``[gate] repeat_after_kill`` says (once by default), and a red of a check with
    ``reruns`` too.

    In a file without the schema stamp, a name convoy does not read in the tables the gate reads
    (the top level, ``[series]``, ``[governance]``, ``[[checks]]``, ``[[prs]]``) is told on
    stderr, before the checks, and in the envelope's ``advisories``; it changes no verdict. In a
    file with the stamp such a name is refused (usage). A top-level ``check`` table is refused
    either way.

    ``--check`` runs the named checks alone, with the guards and refusals of the whole
    gate. The envelope then says ``partial: true``, and plain output says so on stderr:
    ``outcome`` and the exit code speak only for the checks that ran.

    A gate judges at one point, ``--at attempt`` (the default) or ``--at integration``: a check
    whose ``judged_at`` names the other one is not run and is listed in ``not_applicable``, and
    one named with ``--check`` is refused (usage). Plain text, and ``--brief``, name on stderr the
    checks a selection left out and those of the other point, and say when no check ran.
    ``--task`` at attempt, or ``--members`` at integration, judges tasks of ``[[prs]]``: the
    checks that gate their phases run, and a task that no blocking check of the point gates is
    refused (usage) unless it states ``ungated``. ``--phase`` or ``--check`` narrow that scope;
    a check named that gates none of the tasks is refused. A check that declares ``reads`` needs
    ``--base`` and the task or tasks of the point.

    Per-check narration goes to stderr; stdout carries the outcome word (``completed`` /
    ``blocked``), or exactly one JSON object under ``--json`` — on the usage paths too,
    where the object is the same usage envelope the MCP tool returns. Exit codes are
    the run's own: 0 green (a non-blocking red advises without blocking), 1 blocking
    red, 3 usage. The run leaves a folder outside the workspace with each check's whole
    output (``--log-dir``), which may hold a secret a check printed; a gate that is stopped leaves
    its finished checks there. ``convoy store prune`` deletes old ones. An unknown key or a wrong
    value in the account's ``config.toml`` refuses the gate (usage).

    One gate runs at a time on a machine unless its settings say otherwise (``CONVOY_GATE_SLOTS``,
    or ``slots`` under ``[gate]`` in ``machine.toml``; 0 lets gates run side by side). The file is
    that of the folder ``convoy machine init`` makes, which the gates of every account share.
    Without that folder, or with one in the system's place that the gate does not take, only the
    gates of one account take turns, by its own ``~/.convoy/machine.toml``, and the envelope has an
    advisory that says so. A folder or part in the system's place counts for other accounts only
    when it belongs to the system or to the group of the administrators, as one made from an
    elevated prompt does; one that belongs to any single account, an administrator's own included,
    is taken by that account alone. On POSIX that owner is root. One with a link in it is taken by
    none. A gate that finds another one running waits, without a limit unless one is set
    (``CONVOY_GATE_WAIT_SECONDS``, or ``wait_seconds`` there), says on stderr who holds the slot
    and how long it waited, and reports the wait in ``waited_s``. When the limit passes it runs
    without a slot and says so.

    Convoy writes nothing to the workspace, unless ``CONVOY_HOME`` lies in it, and does not
    lock it — but the check commands run in the tree and may write (caches, build output), so
    do not gate a workspace a ``convoy run`` is actively driving: beyond gating whatever that
    driver has checked out, the run's commit step stages the whole tree and can commit a
    concurrent gate's artifacts into a scored branch.
    """
    machine = json_summary or brief
    # The workspace first: discovery starts from it, so a gate invoked from anywhere
    # with `-w <project>` finds that project's spec, not the invoking directory's.
    target = _workspace_or_exit(workspace)
    if independent is not None and not init:
        say('--independent needs --init: it scaffolds a check into a new spec')
        raise typer.Exit(EXIT_USAGE)
    if init:
        try:
            written = scaffold_gate(target, os.environ, independent=independent)
        except (OSError, SpecError, GateScaffoldError) as exc:
            say(str(exc))
            raise typer.Exit(EXIT_USAGE) from exc
        for path in written:
            typer.echo(f'created {path}')
        # Arming is a second, deliberate act: the scaffold is red until edited, and the
        # hook must not start blocking every subagent with a brief nothing can satisfy.
        typer.echo(
            f'next: edit .convoy/gate.toml, then `convoy gate --trust --workspace {target}` '
            f'to arm the hook'
        )
        raise typer.Exit(EXIT_OK)
    if trust:
        try:
            found = find_gate_spec(target, os.environ)
        except SpecError as exc:
            say(str(exc))
            raise typer.Exit(EXIT_USAGE) from exc
        if found is None:
            say(
                f'nothing to arm: no .convoy/gate.toml found from {target.resolve()} '
                f'(run `convoy gate --init` to scaffold one)'
            )
            raise typer.Exit(EXIT_USAGE)
        # The hook would refuse such a file at every firing, so it is not armed with it.
        if fault := gate_file_fault(_read_or_exit(found)):
            say(fault)
            raise typer.Exit(EXIT_USAGE)
        root = gate_root(found, target)
        try:
            trust_path = trust_project(root, os.environ, found)
        except (OSError, SpecError) as exc:
            say(str(exc))
            raise typer.Exit(EXIT_USAGE) from exc
        typer.echo(f'trusted {root} for the hook, spec {found} pinned ({trust_path})')
        raise typer.Exit(EXIT_OK)
    try:
        # Once, before anything runs: a check may remove the directory convoy stands in, and a
        # relative path then names nothing.
        target = target.absolute()
        spec_path = resolve_gate_spec(series_file, target, os.environ)
        root = gate_root(spec_path, target) if series_file is None else None
        # A worktree's oracles are its anchor's, never its own directory name's.
        oracles_root = None if root is None else oracles_root_for(root, os.environ)
        spec = load_gate_spec_file(spec_path, os.environ, root=oracles_root)
    except (OSError, UnicodeDecodeError, SpecError) as exc:
        raise _gate_usage_exit(exc, machine) from exc
    # Before the checks, so that a refusal or a stopped gate has said them too.
    for advisory in spec.advisories:
        say(f'gate spec: {advisory.where}: {advisory.message}')
    if series_file is None:
        _note_the_hooks_decision(spec_path, target)
    phases = tuple(phase or ())
    try:
        recorder = gate_recorder(os.environ, log_dir, tell=say)
    except SpecError as exc:
        raise _gate_usage_exit(exc, machine, spec.id) from exc
    try:
        # A list so that a second --task is seen: the last one would otherwise win in silence.
        if task and len(set(task)) > 1:
            raise GateUsageError(
                f'--task names one task, and got {", ".join(map(repr, task))}; the tasks joined '
                'are named at integration, with --members'
            )
        slots = machine_slots(os.environ, tell=say)
        outcome = run_gate(
            spec,
            target,
            phases,
            names=tuple(check or ()),
            at=at,
            task=task[0] if task else None,
            members=None if not members else _ids(members),
            base=base,
            recorder=recorder,
            tree_facts=True,
            turn=slots.turn,
        )
    except GateUsageError as exc:
        raise _gate_usage_exit(exc, machine, spec.id) from exc
    except OSError as exc:
        # A workspace vanishing mid-gate, a dead mount: a usage failure, never a
        # traceback — and never exit 1, which would read as a blocking red to a caller
        # watching only the exit code (same rule as `run`). A shell that cannot be started
        # does not come here: the runner makes it an `environment` red of its check.
        raise _gate_usage_exit(exc, machine, spec.id, recorder.log_dir) from exc
    envelope = gate_envelope(spec, target, outcome)
    recorder.write_envelope(envelope)

    for result in outcome.verdict.results:
        mark = 'ok ' if result.passed else 'RED'
        line = f'  [{mark}] {result.check.name}'
        if not result.passed and result.detail:
            line += f' — {result.detail}'
        say(line)
    if outcome.partial and not machine:
        say(
            f"partial run: {len(outcome.selected)} of the file's {len(spec.checks)} check(s) "
            'ran, chosen by name'
        )
    if brief or not json_summary:
        for line in _not_run_lines(envelope, narrowed=bool(phases or check or task or members)):
            say(line)

    if brief:
        typer.echo(json.dumps(gate_brief_envelope(outcome)))
    elif json_summary:
        typer.echo(json.dumps(envelope))
    else:
        typer.echo('blocked' if outcome.verdict.blocking_red else 'completed')
    raise typer.Exit(outcome.exit_code)


def _not_run_lines(envelope: Mapping[str, Any], *, narrowed: bool) -> list[str]:
    """What plain output says of the checks of the file that did not run.

    Those a selection left out, when the caller *narrowed* the gate, those of the other judging
    point, and that none ran at all, each only when there is something to say.
    """
    lines = []
    if narrowed and envelope['left_out']:
        named = ', '.join(repr(each['name']) for each in envelope['left_out'])
        lines.append(f'not run, left out by the selection: {named}')
    if envelope['not_applicable']:
        other = INTEGRATION if envelope['at'] == ATTEMPT else ATTEMPT
        named = ', '.join(map(repr, envelope['not_applicable']))
        lines.append(f'not run, judged at {other}: {named}')
    if not envelope['counts']['selected']:
        lines.append('no check ran')
    return lines


def _ids(values: Sequence[str]) -> tuple[str, ...]:
    """The ids of each value of an option that takes a list separated by commas."""
    return tuple(part for value in values for each in value.split(',') if (part := each.strip()))


def _verify_usage_exit(exc: Exception, json_summary: bool, series_id: str | None) -> typer.Exit:
    """Report a question ``convoy verify`` cannot answer; stdout says ``usage`` or the envelope."""
    say(str(exc))
    envelope = gate_usage_envelope(exc, error_kind=error_kind(exc), series_id=series_id)
    typer.echo(json.dumps(envelope) if json_summary else 'usage')
    return typer.Exit(EXIT_USAGE)


@app.command()
def verify(
    series_file: Annotated[
        Path | None,
        typer.Argument(
            help=(
                'The file whose blocking checks have to pass, read from disk and not from the '
                'commit. Omitted, the project gate spec is found as `convoy gate` finds it.'
            ),
            show_default=False,
        ),
    ] = None,
    _series_flag: _RejectedSeriesFlag = None,
    results: Annotated[
        str | None,
        typer.Option(
            '--results',
            metavar='DIR',
            help=(
                'The folder with the recorded gates. Every .json file under it is read, at any '
                'depth: the store, where gates and the hook record (~/.convoy/store by default), '
                'the folders of --log-dir, or saved --json output. What convoy store prune has yet '
                'to delete is passed over. Keep it outside the repository '
                'or where git ignores it: otherwise it is itself a change of the tree, and the '
                'gate does not count. '
                'Required.'
            ),
            show_default=False,
        ),
    ] = None,
    commit: Annotated[
        str,
        typer.Option(
            '--commit',
            metavar='REV',
            help='The commit whose tree is asked about. Commits with one tree have one answer.',
        ),
    ] = 'HEAD',
    accepted: Annotated[
        Path | None,
        typer.Option(
            '--accepted',
            metavar='FILE',
            help=(
                'A TOML file of [[accepted]] tables, each a red somebody signed for: check, '
                'tree, definition, platform, by and reason. The report of a red prints the '
                'values it needs.'
            ),
            show_default=False,
        ),
    ] = None,
    pass_accepted: Annotated[
        bool,
        typer.Option(
            '--pass-accepted',
            help=(
                'Exit 0 where the code would be 5, for a caller that reads only success or '
                'failure. The word stays accepted. Whoever can write the acceptance file can '
                'then pass a red.'
            ),
        ),
    ] = False,
    platform: Annotated[
        str | None,
        typer.Option(
            '--platform',
            metavar='NAME',
            help=(
                "Count only results from this platform, by Python's name for it (linux, win32). "
                'Without it, each platform with a result that counts has to pass.'
            ),
            show_default=False,
        ),
    ] = None,
    phase: Annotated[
        list[str] | None,
        typer.Option(
            '--phase',
            help=(
                'Ask only about the checks a PR carrying this phase tag is gated on. '
                'Repeatable: the tags union, and a tag no blocking check covers is refused. '
                'Without it, every blocking check of the file.'
            ),
        ),
    ] = None,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
    json_summary: Annotated[
        bool,
        typer.Option(
            '--json',
            help='Print the report to stdout as one JSON object, instead of the outcome word.',
        ),
    ] = False,
) -> None:
    """Say which blocking checks the tree of a commit has passed, from recorded gates.

    A result counts for a check when a gate recorded it in that tree, in the folder of the
    workspace, clean before the first check and after the last; when the command ran and the
    check blocked; and when its run, independent, asset, pins and environment names are still
    the same. So a red whose command did not run, as after a failed pin, does not count and
    hides no green. Of the results that count, the latest on each platform decides, and a red
    on one platform is not hidden by a green on another. A .json file that does not count is
    reported with its reason.

    Nothing else is compared, so a changed time limit or environment value, another version of
    a tool, and what a check reads from the commit or a remote go unnoticed. The formats
    document has the list. A red of a check that is not asked about, since it left the series
    file, stopped blocking or belongs to another phase, is told and changes no answer.

    Stdout carries one word, or one JSON object under --json, and the exit code says the same:
    0 covered, every blocking check asked about green; 1 uncovered, at least one red or
    never_run; 5 accepted, no red but those somebody signed for in --accepted; 3 usage.

    The answer is coverage and not authorship: any program of the same user can write such a
    file. Whoever merges runs the gate on the merged tree, or takes only envelopes a judge
    wrote where the implementer cannot. The same holds for the acceptance file, and for the
    series file, which can leave a check out: pass as SERIES a copy the implementer cannot
    write, or compare spec_sha256 with the one expected.

    No command of the series is run and nothing is written.
    """
    series_id = None
    try:
        if not results:
            raise GateUsageError('--results DIR is required: the folder with the recorded gates')
        target = (Path.cwd() if workspace is None else workspace).absolute()
        if not target.is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, 'the workspace is not an existing directory', str(target)
            )
        series = read_series(series_file, target, os.environ)
        series_id = series.spec.id
        say(f'series file {series.path} (sha256 {series.sha256})')
        for advisory in series.spec.advisories:
            say(f'gate spec: {advisory.where}: {advisory.message}')
        if series_file is None:
            _note_the_hooks_decision(series.path, target)
        answer = verify_tree(
            series,
            target,
            Path(results),
            commit=commit,
            accepted=accepted,
            phases=tuple(phase or ()),
            platform=platform,
        )
    except (OSError, UnicodeDecodeError, SpecError, GateUsageError, GitError) as exc:
        raise _verify_usage_exit(exc, json_summary, series_id) from exc
    report = verify_report(answer, pass_accepted=pass_accepted)
    if not json_summary:
        for line in verify_lines(answer):
            say(line)
    typer.echo(json.dumps(report) if json_summary else report['outcome'])
    raise typer.Exit(report['exit_code'])


def _emit_failure_json(
    enabled: bool,
    series_id: str,
    *,
    problems: Sequence[Problem] = (),
    exc: Exception | None = None,
) -> None:
    """Under ``--json``, print the could-not-start envelope — the MCP tool's shape exactly.

    A machine consumer needs one parseable object per invocation, not a parseable object
    on the happy path and prose on stderr otherwise; the failure case is the one it most
    needs to classify. Reuses ``error_kind`` rather than restating the taxonomy, so the two
    surfaces cannot drift on what counts as ``spec`` versus ``git`` versus ``busy``.
    """
    if not enabled:
        return
    envelope: dict[str, object] = {'ok': False, 'outcome': 'usage', 'series_id': series_id}
    if problems:
        envelope['problems'] = [asdict(problem) for problem in problems]
    if exc is not None:
        envelope['error_kind'] = error_kind(exc)
        envelope['error'] = str(exc)
    typer.echo(json.dumps(envelope))


def _select_reporter(quiet: bool) -> Reporter:
    """Silence progress with ``--quiet``; otherwise narrate to stderr (stdout stays clean)."""
    return NullReporter() if quiet else StderrReporter()


def _isolation_disabled(environ: Mapping[str, str], flag: bool) -> bool:
    """True when credential-only config isolation is turned off.

    Off when ``--no-config-isolation`` is passed, or when ``CONVOY_NO_CONFIG_ISOLATION`` is a
    truthy environment value.
    """
    if flag:
        return True
    return environ.get('CONVOY_NO_CONFIG_ISOLATION', '').strip().lower() in {
        '1',
        'true',
        'yes',
        'on',
    }


@app.command()
def run(
    series_file: Path,
    _series_flag: _RejectedSeriesFlag = None,
    quiet: bool = typer.Option(
        False, '--quiet', '-q', help='Silence progress narration (which is written to stderr).'
    ),
    no_config_isolation: bool = typer.Option(
        False,
        '--no-config-isolation',
        help='Run the agent under the operator config instead of an isolated credential-only one.',
    ),
    fresh: bool = typer.Option(
        False,
        '--fresh',
        help=(
            'DESTRUCTIVE. Restore the workspace to base before running — discard '
            'uncommitted changes, delete untracked files, delete prior integration/PR '
            'branches — so a completed or halted run can be re-run cleanly. Same steps as '
            '`convoy clean`; run that with --dry-run first to see them.'
        ),
    ),
    resume: Annotated[
        bool,
        typer.Option(
            '--resume',
            help=(
                'Continue the existing integration branch, skipping every PR whose work '
                'it already contains, so a halted run does not re-spend on PRs that '
                'already gated green. Mutually exclusive with --fresh.'
            ),
        ),
    ] = False,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
    json_summary: Annotated[
        bool,
        typer.Option(
            '--json',
            help=(
                'Print the run summary to stdout as one JSON object — the same envelope '
                'the MCP tool returns. Off by default so stdout stays empty for a caller '
                'that only reads the exit code.'
            ),
        ),
    ] = False,
    pinned_run_id: Annotated[
        str,
        typer.Option(
            '--run-id',
            help=(
                'Use this run id instead of minting one, for a caller that must know the '
                'id before the run starts. An id the ledger already holds lines for is '
                'refused, since folding two runs under one id is undetectable downstream.'
            ),
        ),
    ] = '',
) -> None:
    """Run a convoy series headless.

    With ``--json``, stdout carries exactly one JSON object and nothing else, whatever
    happened: the run envelope (outcome, exit code, economy totals, the per-PR view, and
    the ``telemetry_path`` holding the full trace) for a run that executed, or the same
    ``outcome: "usage"`` shape the MCP tool returns for a run that could not start.
    Progress narration is on stderr either way, so it never contaminates the object.
    The exit code is unchanged — ``--json`` adds output, it does not replace the contract.
    """
    series = _load_or_exit(series_file)
    target = _workspace_or_exit(workspace)
    run_id = pinned_run_id or make_run_id()
    try:
        outcome = run_series_headless(
            series,
            target,
            run_id=run_id,
            config_isolation=not _isolation_disabled(os.environ, no_config_isolation),
            reporter=_select_reporter(quiet),
            fresh=fresh,
            resume=resume,
        )
    except PreflightError as exc:
        # A misconfigured series fails fast and whole, before any git mutation or spawn.
        _emit_failure_json(json_summary, series.id, problems=exc.problems)
        typer.echo(format_problems(exc.problems), err=True)
        raise typer.Exit(EXIT_USAGE) from exc
    except WorkspaceBusyError as exc:
        # Another run already holds the workspace lock — fail loud, not a traceback.
        _emit_failure_json(json_summary, series.id, exc=exc)
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_USAGE) from exc
    except (GovernanceError, GitError, OSError) as exc:
        # A resolvable-only-at-runtime misconfiguration, or a git / filesystem failure, must
        # not escape as a traceback and must not collide with EXIT_BLOCKED — map to EXIT_USAGE.
        _emit_failure_json(json_summary, series.id, exc=exc)
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_USAGE) from exc

    if json_summary:
        # The same fold the MCP tool returns, from the same module — so the two surfaces
        # can never report different totals for one run, and a CLI-driven consumer stops
        # re-implementing the per-spawn fold over the raw ledger.
        typer.echo(
            json.dumps(
                summarize_run(
                    Path(series.paths.outputs) / 'spawns.jsonl',
                    run_id=run_id,
                    series_id=series.id,
                    outcome=outcome,
                )
            )
        )
    raise typer.Exit(outcome.exit_code)


def _clean_plan(git: Git, series: Series, workspace: Path) -> list[str]:
    """What ``clean`` would do to ``workspace``, one human line per item.

    Enumerated from git's stable porcelain status and ref existence, never from parsing
    ``git clean``'s prose output, so the preview means the same thing under any locale.
    """
    lines: list[str] = []
    # One status read: two reads could disagree and report a plan that never existed.
    status = git.status_porcelain()
    modified = [entry for entry in status if not entry.startswith('??')]
    untracked = [entry[3:] for entry in status if entry.startswith('??')]
    if modified:
        lines.append(f'discard {len(modified)} uncommitted change(s) to tracked files')
        lines += [f'    {entry}' for entry in modified]
    if untracked:
        lines.append(f'delete {len(untracked)} untracked path(s)')
        lines += [f'    {path}' for path in untracked]
    # Only when it is actually a change: listing an unconditional "check out base" would
    # make the plan never empty, and "already clean" unreachable.
    if git.current_branch() != series.branches.base:
        lines.append(f'check out base branch {series.branches.base!r}')
    existing = [
        branch
        for branch in (series.branches.integration, *(pr.branch for pr in series.prs))
        if git.branch_exists(branch)
    ]
    if existing:
        lines.append(f'delete {len(existing)} series branch(es)')
        lines += [f'    {branch}' for branch in existing]
    if lock_path(workspace).exists():
        lines.append(f'remove the run lock ({lock_path(workspace)})')
        orphan = orphaned_run_id(Path(series.paths.outputs) / 'spawns.jsonl')
        if orphan is not None:
            lines.append(f'record run {orphan} as abandoned in the ledger')
    return lines


@app.command()
def clean(
    series_file: Path,
    _series_flag: _RejectedSeriesFlag = None,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            '--dry-run',
            '-n',
            help='Print what would be done and change nothing. Do this first.',
        ),
    ] = False,
) -> None:
    """Reset a workspace to the series' base branch after a halted or killed run.

    DESTRUCTIVE AND UNRECOVERABLE. In order: discard uncommitted changes to tracked
    files, delete untracked files and directories (ignored files are kept), check out
    the base branch, delete the series' integration and PR branches, and remove a stale
    run lock. Use ``--dry-run`` first to see exactly what that means for this workspace.
    For a ``dead`` run you mean to ``--resume``, use ``convoy unlock`` instead — it
    releases the lock without deleting the branches ``--resume`` needs.

    This is the recovery path, deliberately separate from ``run --fresh``: it starts no
    run, so it takes no workspace lock and pays for no seat probe — which is precisely
    why ``--fresh`` cannot serve it, since ``--fresh`` acquires the lock and probes the
    seat before it ever resets anything. Recovering by hand was otherwise the only
    option, and one campaign needed it five times.

    Removing a stale lock also **closes the killed run's ledger entry** with a terminal
    ``run_abandoned`` line, if that run recorded no outcome of its own. This is the last
    moment at which the fact is establishable — the lock names the process that owned the
    run, and a pid is reusable once it is gone — so the alternative is a ledger entry that
    reads ``running`` for ever. It is the only write ``clean`` makes outside the workspace,
    and it is append-only like every other.
    """
    series = _load_or_exit(series_file)
    target = _workspace_or_exit(workspace)
    git = Git(target)
    removed_lock = False
    abandoned: str | None = None
    try:
        plan = _clean_plan(git, series, target)
        if dry_run:
            typer.echo(f'would clean {target}:' if plan else f'{target} is already clean')
            for line in plan:
                typer.echo(f'  {line}')
            return
        git.discard_changes()
        git.clean_untracked()
        git.reset_to_base(
            series.branches.base,
            [series.branches.integration, *(pr.branch for pr in series.prs)],
        )
        removed_lock = remove_stale_lock(target)
        if removed_lock:
            # Written only when a lock was actually cleared: that is what identifies this
            # workspace as the one a killed run left behind.
            abandoned = abandon_orphaned_run(series)
    except GitError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_USAGE) from exc
    for line in plan:
        typer.echo(line)
    if removed_lock:
        typer.echo('removed the run lock')
    if abandoned is not None:
        typer.echo(f'recorded run {abandoned} as abandoned')
    typer.echo(f'clean: {target} is on {series.branches.base!r}')


@app.command()
def unlock(
    series_file: Path,
    _series_flag: _RejectedSeriesFlag = None,
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_WORKSPACE_HELP)
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            '--force',
            help=(
                'Remove the lock even though its owner process appears to be alive '
                '(a reused pid, or a liveness check you trust less than your own '
                'knowledge of the workspace). Without it, a live owner is refused.'
            ),
        ),
    ] = False,
) -> None:
    """Release a stale workspace lock, and nothing else — the safe half of ``clean``.

    Removes the run lock (``.git/convoy-run.lock``) if one is there; touches nothing
    else. No discarded changes, no deleted untracked files, no deleted branches — in
    particular, the integration and PR branches ``--resume`` needs stay exactly as a
    killed run left them. This is the recovery a ``dead`` run (``convoy status``) should
    name: ``clean``'s tree-wiping steps and ``--resume``'s continuation cannot both hold,
    since ``--resume`` needs the branches ``clean`` deletes.

    **Refuses when the lock's owner is still alive**, unless ``--force`` is given: a
    verb named for the *stale* case must not act on a lock that is not, or it opens the
    workspace to a second concurrent ``convoy run`` — two agents racing one tree, the
    exact invariant the lock exists to enforce — while also stamping a run still in
    progress as abandoned. Checked with :func:`~convoy.interface.workspace_lock.lock_ownership`,
    the same predicate ``convoy status`` reads its ``dead``/``running`` split from, so the
    two can never disagree about what "stale" means.

    Also **closes the killed run's ledger entry** with a terminal ``run_abandoned`` line,
    exactly as ``clean`` does and for the same reason: the lock names the process that
    owned the run, and a pid is reusable once it is gone, so this is the last moment the
    abandonment is establishable. ``clean`` remains available for when a wipe is actually
    wanted.

    Idempotent: a workspace with no lock is reported and nothing is written.
    """
    series = _load_or_exit(series_file)
    target = _workspace_or_exit(workspace)
    ownership = lock_ownership(target)
    if ownership.pid is not None and not ownership.stale and not force:
        typer.echo(
            f'the run lock at {lock_path(target)} is held by pid {ownership.pid}, which '
            'is still running: this looks like a live run, not a dead one. unlock refuses '
            'to release a live lock. If that pid has been reused by an unrelated process, '
            'or you have reason to distrust this check, pass --force.',
            err=True,
        )
        raise typer.Exit(EXIT_USAGE)
    removed = remove_stale_lock(target)
    if not removed:
        typer.echo(f'{target} has no run lock; nothing to do')
        return
    typer.echo(f'removed the run lock ({lock_path(target)})')
    abandoned = abandon_orphaned_run(series, reason=ABANDONED_BY_UNLOCK_REASON)
    if abandoned is not None:
        typer.echo(f'recorded run {abandoned} as abandoned')


@app.command()
def status(
    series_file: Path,
    _series_flag: _RejectedSeriesFlag = None,
    run_id: Annotated[
        str,
        typer.Option(
            '--run-id',
            help='Which run to report. Defaults to the most recent one in the ledger.',
        ),
    ] = '',
    workspace: Annotated[
        Path | None, typer.Option('--workspace', '-w', help=_STATUS_WORKSPACE_HELP)
    ] = None,
    json_summary: Annotated[
        bool, typer.Option('--json', help='Print the envelope as one JSON object.')
    ] = False,
) -> None:
    """Report a run's state and economy so far — including a run still in progress.

    Reads the append-only ledger under ``[paths].outputs``, so it works for a run this
    process never started: the supported long-run pattern is ``convoy run`` in a background
    shell, and this is how you ask that run how it is doing. It spends nothing and writes
    nothing, so polling is cheap and safe.

    ``state`` is the field to read first — ``running`` (no terminal record yet; the economy
    is a partial running total), ``dead`` (no terminal record and the process that would
    have written one is gone), ``finished`` (the outcome fields are meaningful), or
    ``unknown`` (nothing recorded under that id yet, which is not an error). The exit code
    is ``0`` whenever the status could be read, whatever the run's own outcome was: this
    verb reports, it does not adopt the run's verdict.
    """
    series = _load_or_exit(series_file)
    envelope = status_of(series, run_id=run_id, workspace=_workspace_or_exit(workspace))
    if json_summary:
        typer.echo(json.dumps(envelope))
        return
    state = envelope['state']
    typer.echo(f'{envelope.get("run_id") or "(none)"}: {state}')
    if state == 'unknown':
        typer.echo(str(envelope['message']))
        return
    economy = envelope['economy']
    typer.echo(
        f'  spawns {economy["spawn_count"]}, turns {economy["num_turns"]}, '
        f'${economy["total_cost_usd"]:.2f}'
    )
    external_writes = envelope['external_writes']
    if external_writes:
        typer.echo(
            f'  external writes {len(external_writes)} (not gated by this run; '
            'see external_writes under --json)'
        )
    if state == 'dead':
        typer.echo(f'  {envelope["message"]}')
    if state == 'finished':
        typer.echo(f'  outcome {envelope["outcome"]}, integrated {envelope["integrated"]}')
        halt = envelope['halt']
        if halt:
            typer.echo(f'  halted at {halt["pr_id"]} (phase {halt["phase"]}, {halt["role"]})')
            if halt['cap_usd'] is not None:
                typer.echo(f'    spend ${halt["spend_usd"]:.2f} of ${halt["cap_usd"]:.2f}')


@app.command()
def hook() -> None:
    """Run the project gate as a Claude Code hook around subagent dispatch.

    Reads the hook event JSON from stdin. On ``SubagentStop`` (the judge) a blocking red
    is exit 2 with the repair brief on stderr, which the subagent receives as the reason
    it may not stop yet — one repair round, then it may stop; read-only subagents are
    not gated. On ``PostToolUse`` for ``Agent``/``Task`` (the messenger, synchronous
    dispatch) the judge's verdict is reused and a residual red is exit 2 with the brief
    shown to the orchestrator, its cue to dispatch a fix subagent. When no blocking red is of
    class ``product``, neither leg asks for a fix: each names the reds, their classes and who
    acts, and a stop that is let through so is logged ``not_judged``. The hook judges at
    ``attempt`` and has no base or task to give, so it does not run a check judged at
    ``integration`` or one that declares ``reads``; when that leaves no blocking check it logs
    ``not_judged`` and exits 0. Nothing happens
    unless the project has a gate spec — ``.convoy/gate.toml`` from the event's ``cwd``
    upward, nearest first, then the session project's (``$CONVOY_PROJECT_DIR``, else
    ``$CLAUDE_PROJECT_DIR``), then a linked worktree's main checkout's — and this
    machine trusts the project (``convoy gate --init`` / ``--trust``); a linked git
    worktree runs on its session project's or main checkout's entry while its spec
    matches the trusted one. Green: exit 0 and no output, except one stderr line naming
    the judged tree when it is not the one the agent worked in. A gate that cannot run is
    exit 2 with a one-line reason, and so is a firing that waits out its bound for
    another firing gating the same tree (``.convoy/judge.lock``): up to 600 s, less when
    the limits of the checks a hook may run need the time. Before that it waits for a slot of the
    machine, as ``convoy gate`` does but for part of what its timeout leaves, and no check runs
    when none came free, unless ``hook_waits_for_slot`` is false in ``machine.toml``. Both are
    logged ``busy``, and the subagent's next stop that ends so is let through, logged
    ``not_judged``. A ``[convoy-phase: <tag>]`` marker in the
    subagent's brief scopes the gate. git is asked about the tree before the checks and after them,
    at most 10 s each time. A gate leaves its record in the store of the account, as
    ``convoy gate`` does; an unknown key or a wrong value in the account's ``config.toml`` is a gate
    that cannot run. Every firing appends one JSON line to
    ``.convoy/hook.log`` (a worktree's, to its anchor's), which names that record. Exit codes
    are the hook protocol's (0 silent, 2 feedback), not convoy's.
    """
    raise typer.Exit(run_hook(sys.stdin.buffer.read(), os.environ))


def _refused(exc: Exception, json_summary: bool) -> typer.Exit:
    """Report why a command that judges nothing did nothing; stdout says ``usage`` or an object."""
    say(str(exc))
    refusal = {'ok': False, 'outcome': 'usage', 'error': str(exc), 'exit_code': EXIT_USAGE}
    typer.echo(json.dumps(refusal) if json_summary else 'usage')
    return typer.Exit(EXIT_USAGE)


@machine_app.command('init')
def machine_init(
    json_summary: Annotated[
        bool, typer.Option('--json', help='Print the result as one JSON object.')
    ] = False,
) -> None:
    """Make the folder that the gates of every account of this machine share.

    An administrator runs it once, on Windows with the rights of one. The folder is
    ``%ProgramData%\\convoy`` on Windows, ``/var/lib/convoy`` on Linux and
    ``/Library/Application Support/convoy`` on macOS, or the one ``CONVOY_MACHINE_DIR`` names. It
    gets ``machine.toml``, the settings of every gate of the machine, which every account reads and
    only the account that ran this may write, and ``slots/``, where every account writes the lock
    files of the slots. The file is used in place of the ``machine.toml`` of every account. On
    Windows a folder made without an administrator's rights counts for the gates of the account
    that made it alone, and the command says so.

    Prints ``created``, or ``exists`` for a folder that has both parts, of which nothing is
    changed; one that lacks a part gets it, and its rights are set anew. Exit codes: 0, or 3 when
    the folder cannot be made, and when it or a part that is there is a link or a junction or
    belongs to another account, and then nothing is changed.
    """
    try:
        found = init_machine(os.environ)
    except (MachineFolderError, OSError) as exc:
        raise _refused(exc, json_summary) from exc
    outcome = 'created' if found.made else 'exists'
    say(f'{outcome} {found.path}')
    whose = 'every account' if found.for_all else 'this account'
    say(
        f'{found.path / MACHINE_FILE} is used in place of the {MACHINE_FILE} of {whose}, '
        'also for the keys it does not set'
    )
    if not found.for_all:
        say(
            f'the gates of other accounts do not take {found.path}, since it was made without an '
            "administrator's rights: remove it, and run this command again from an elevated prompt"
        )
    try:
        own = convoy_home(os.environ).absolute() / MACHINE_FILE
    except OSError, SpecError:
        own = None  # no home is known, so there is no file in it
    if own is not None and own.is_file():
        say(f'{own} is no longer read: move what it sets to the file above')
    if json_summary:
        summary = {
            'ok': True,
            'outcome': outcome,
            'folder': str(found.path),
            'unread_file': None if own is None or not own.is_file() else str(own),
            'exit_code': EXIT_OK,
        }
        typer.echo(json.dumps(summary))
    else:
        typer.echo(outcome)


@store_app.command('prune')
def store_prune(
    json_summary: Annotated[
        bool, typer.Option('--json', help='Print the result as one JSON object.')
    ] = False,
) -> None:
    """Delete for good the run folders of this account's store that are older than its limit.

    The store is the folder ``CONVOY_GATE_LOG_ROOT`` names, else ``store`` in the account's
    ``config.toml`` (in ``CONVOY_HOME``, default ``~/.convoy``), else ``store/`` beside that file.
    The limit is ``store_keep_days`` there, a number of days or "forever", and 90 days where the
    file or the key is absent; stderr says which limit was used and whether the file or the default
    gave it. No gate deletes anything, so a store grows until this is run.

    A run folder is one a gate made, by its name and by holding nothing else than a gate puts in
    one, or nothing at all. Its age is that of the newest line of its ``results.jsonl``, else that
    of the folder. Anything else in the store stays, as does a run a gate is still writing, one that
    holds another file, or one with a part that is a link or belongs to another account. Nothing
    behind a link is deleted. Stderr names each folder as soon as it is deleted, or left and why.

    No answer of ``convoy verify`` for a check on a platform changes but to never_run, wherever
    this is stopped; ask before or after this, not during it. A run folder is renamed to
    ``convoy-gone-...``, which ``verify`` passes over, before anything in it is deleted; what cannot
    be deleted then goes with the next pruning. And a run that is old stays while an older one of
    the same tree does, or something that cannot be read: stderr names what holds it back. A second
    pruning of the store waits for the first.

    Prints ``pruned``, also when nothing was old enough. Exit codes: 0, or 3 with nothing deleted:
    an unknown key or a wrong value in ``config.toml``, a folder of that file that is not known, or
    a store that is a link or a junction, belongs to another account or cannot be read or written.
    """
    try:
        done = prune(os.environ, say)
    except (GateUsageError, SpecError, OSError) as exc:
        raise _refused(exc, json_summary) from exc
    say(f'{done.store}: {len(done.removed)} run folder(s) deleted, {done.kept} kept')
    if not json_summary:
        typer.echo('pruned')
        return
    summary = {
        'ok': True,
        'outcome': 'pruned',
        'store': str(done.store),
        'store_keep_days': FOREVER if done.keep_days is None else done.keep_days,
        'removed': [str(folder) for folder in done.removed],
        'kept': done.kept,
        'left': [{'path': str(path), 'reason': reason} for path, reason in done.left],
        'exit_code': EXIT_OK,
    }
    typer.echo(json.dumps(summary))


@app.command()
def init(
    directory: Path = typer.Argument(
        Path('.'), help='Directory to scaffold the starter series into.'
    ),
) -> None:
    """Scaffold a runnable starter series (series.toml, a prompt, an oracle, a git workspace)."""
    try:
        written = scaffold(directory)
    except (OSError, ScaffoldError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(EXIT_USAGE) from exc
    for path in written:
        typer.echo(f'created {path}')
    typer.echo(f'next: cd {directory / "workspace"} && convoy run {directory / "series.toml"}')


def main() -> None:
    """Console-script entry point."""
    harden_std_streams()
    app()


if __name__ == '__main__':
    main()
