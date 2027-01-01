"""The request-level headless run service (shell) — the one path the CLI and MCP tool share.

``convoy run`` (the CLI) and the ``convoy_run`` MCP tool both drive a validated series
through the headless engine. This module owns that shared operation: pre-flight the series
(raising :class:`PreflightError` on any problem, before any side effect), create the
telemetry output dir, wrap the scored spawn in credential-only config isolation, wire the
shell adapters, and call ``run_series``. It raises plain exceptions — :class:`PreflightError`
and the engine's ``GovernanceError`` / ``GitError`` / ``OSError`` — rather than exiting, so
each caller maps them to its own surface: the CLI to an exit code, the MCP tool to a
structured result.
"""

from pathlib import Path

from convoy.core.preflight import PreflightReport, Problem
from convoy.core.spec import Series
from convoy.core.telemetry import RunAbandoned
from convoy.interface.config_isolation import isolated_config
from convoy.interface.drivers.headless import RunOutcome, format_problems, run_series
from convoy.interface.gate_runner import SubprocessGateRunner
from convoy.interface.git import Git, GitError
from convoy.interface.headless_spawn import HeadlessSpawn
from convoy.interface.preflight_probe import preflight
from convoy.interface.reporter import NullReporter, Reporter
from convoy.interface.run_summary import (
    ABANDONED_BY_CLEAN_REASON,
    TREE_ONLY_CLEANUP,
    orphaned_run_id,
    run_recorded,
)
from convoy.interface.seat_probe import seat_problem
from convoy.interface.telemetry_writer import TelemetryWriter
from convoy.interface.workspace_lock import workspace_lock

# How many uncommitted paths a tree problem names before it only counts the rest — the
# bound the gate-scope advisory uses for the files it names.
_NAMED_PATHS = 3


class PreflightError(Exception):
    """A series failed pre-flight: :attr:`problems` holds every located :class:`Problem`.

    Raised before any side effect (no git mutation, no scored spawn — the seat probe's
    unmetered micro-spawn is the one exception), so a caller can surface the problems and
    stop with nothing half-executed.
    """

    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems
        super().__init__(format_problems(problems))


def _resume_problems(
    series: Series, workspace: Path, *, fresh: bool, resume: bool
) -> list[Problem]:
    """Pre-flight problems specific to ``resume``, checked before any side effect.

    Two ways to ask for something incoherent, both cheap to catch and expensive to
    discover late:

    - **``fresh`` and ``resume`` together.** ``fresh`` deletes the integration branch;
      ``resume`` continues from it. Whichever ran first would silently defeat the other,
      so the combination is rejected rather than given an arbitrary precedence.
    - **``resume`` with no integration branch.** There is nothing to resume. Falling back
      to a normal run would be friendlier but far more expensive when the real cause is a
      wrong workspace or a typo'd branch name: convoy would quietly spawn the whole series
      from scratch. A first run takes no flag; this fails loud instead.
    """
    if not resume:
        return []
    if fresh:
        return [
            Problem(
                kind='resume',
                where='[branches]',
                message=(
                    'resume and fresh are mutually exclusive: fresh deletes the '
                    'integration branch that resume continues from'
                ),
            )
        ]
    if not Git(workspace).branch_exists(series.branches.integration):
        return [
            Problem(
                kind='resume',
                where='[branches]',
                message=(
                    f'nothing to resume: integration branch '
                    f'{series.branches.integration!r} does not exist in {workspace}. '
                    'A first run takes no --resume.'
                ),
            )
        ]
    return []


def _changed_path(line: str) -> str:
    """The path a ``git status --porcelain`` line names: the new name of a rename or copy."""
    entry = line[3:]
    return entry.split(' -> ', 1)[1] if ' -> ' in entry else entry


def _tree_problems(workspace: Path, *, fresh: bool, resume: bool) -> list[Problem]:
    """Refuse to start on a working tree with uncommitted changes.

    A run commits each PR with ``git add -A``, and every checkout it makes carries
    uncommitted changes along, so anything in the tree when the run starts — a modified
    tracked file, a staged file, an untracked file the repository does not ignore — is
    committed into the first PR and reaches the integration branch. That nearly happened
    to an untracked JSON file left in a workspace root, because nothing before the first
    commit read the tree.

    Not checked under ``fresh``, which discards exactly these changes before it stages
    anything. Under ``resume`` the usual cause is the debris a halted spawn left
    uncommitted, so the message names a cleanup that touches only the tree: ``convoy
    clean`` would delete the integration branch the resume continues from.

    A workspace that is not a git repository (or a machine with no ``git``) has no tree to
    read; it answers nothing here and the run fails later, where it always did.
    """
    if fresh:
        return []
    try:
        lines = Git(workspace).status_porcelain()
    except GitError, OSError:
        return []
    if not lines:
        return []
    paths = [_changed_path(line) for line in lines]
    named = ', '.join(paths[:_NAMED_PATHS])
    if len(paths) > _NAMED_PATHS:
        named += f' and {len(paths) - _NAMED_PATHS} more'
    found = (
        f'the working tree has {len(paths)} uncommitted change(s) ({named}); a run commits '
        'with `git add -A`, so they would be committed into the first PR'
    )
    if resume:
        remedy = (
            'They are most likely what the halted spawn left uncommitted. Discard them with '
            f'{TREE_ONLY_CLEANUP}, which keeps every branch (the integration branch '
            'included) and every ignored file, then resume; commit or ignore anything you '
            'mean to keep first'
        )
    else:
        remedy = (
            'Commit them, ignore them in .gitignore, or remove them. `reset` (CLI `--fresh`) '
            'also clears the tree, but it deletes every untracked file without listing it, '
            "and the series' branches with them"
        )
    return [Problem(kind='workspace', where=str(workspace), message=f'{found}. {remedy}.')]


def _run_id_problems(series: Series, run_id: str) -> list[Problem]:
    """Refuse a run id the ledger already holds lines for.

    Only reachable when the caller pinned one: convoy's own ids carry a timestamp and a
    random suffix. The ledger is append-only across runs and every fold selects by
    ``run_id``, so a reused id would sum two runs' economies into one envelope and report
    whichever halt came last — wrong in a way nothing downstream can detect.
    """
    telemetry_path = Path(series.paths.outputs) / 'spawns.jsonl'
    if not run_recorded(telemetry_path, run_id):
        return []
    return [
        Problem(
            kind='run_id',
            where='[paths]',
            message=(
                f'run id {run_id!r} already has lines in {telemetry_path}: reusing it would '
                'fold two runs into one summary. Pick another, or omit it to have one minted.'
            ),
        )
    ]


def _unhonoured_problems(series: Series) -> list[Problem]:
    """Refuse what the file asks of a check that ``convoy run`` cannot give it.

    A check that declares ``reads`` needs a base and the task or tasks judged, which the run
    does not pass to it; ``convoy gate`` does. Only the run refuses: ``convoy validate``, which
    shares the rest of pre-flight, takes such a file. ``judged_at`` is not here, since a run
    judges each task on top of the joined state and so runs every check its phases select.
    """
    return [
        Problem(
            kind='reads',
            where=f'[[checks]] {check.name!r}',
            message=(
                'declares reads, which convoy run does not honour: it gives a check no base and '
                'no task. Judge the tree with `convoy gate`, which takes --base, --task and '
                '--members'
            ),
        )
        for check in series.checks
        if check.reads
    ]


def abandon_orphaned_run(series: Series, *, reason: str = ABANDONED_BY_CLEAN_REASON) -> str | None:
    """Close a killed run's ledger entry with a terminal ``run_abandoned`` line.

    Returns the run id recorded, or ``None`` when there was no unfinished run to close.

    Called from the recovery path, right where a stale workspace lock is cleared, because
    that is the last moment at which the fact is still establishable: the lock names the
    process that owned the run, and once the lock is gone a pid tells nobody anything —
    pids are reused. Asked a day later, no amount of process querying can distinguish a run
    that died from one still going. So the answer is written down while it is knowable, and
    the ledger stops reporting the run as ``running`` forever.

    Idempotent by construction: the line it writes is itself terminal, so a second call
    finds a finished run and does nothing.
    """
    telemetry_path = Path(series.paths.outputs) / 'spawns.jsonl'
    run_id = orphaned_run_id(telemetry_path)
    if run_id is None:
        return None
    TelemetryWriter(telemetry_path).write(RunAbandoned(run_id=run_id, reason=reason))
    return run_id


def start_report(
    series: Series, workspace: Path, *, run_id: str, fresh: bool = False, resume: bool = False
) -> PreflightReport:
    """Everything pre-flight has to say about starting this run, spending nothing.

    The free half of the gate: the structural and filesystem pre-flight, the consistency
    checks on the options themselves, and a read of the working tree (see
    :func:`_tree_problems`). The seat probe is deliberately not here —
    it costs a spawn and needs the isolated config dir, so it runs inside
    :func:`run_series_headless` once the workspace is locked.

    Returns the whole :class:`PreflightReport`, not just the blocking half, because the
    advisories are as much a part of "what pre-flight said" as the problems — and a caller
    that only ever received the problems is exactly how they came to be dropped on the run
    path. A caller that only gates on runnability reads ``.problems``; a caller that reports
    reads both.

    Named and shared because a *detached* launch needs exactly this much: the parent
    process can still answer a malformed series immediately, and only what genuinely needs
    the running process is left for the child to discover.
    """
    report = preflight(series, workspace)
    problems = [
        *report.problems,
        *_unhonoured_problems(series),
        *_resume_problems(series, workspace, fresh=fresh, resume=resume),
        *_tree_problems(workspace, fresh=fresh, resume=resume),
        *_run_id_problems(series, run_id),
    ]
    return PreflightReport(problems=tuple(problems), advisories=report.advisories)


def run_series_headless(
    series: Series,
    workspace: Path,
    *,
    run_id: str,
    config_isolation: bool = True,
    reporter: Reporter | None = None,
    fresh: bool = False,
    resume: bool = False,
) -> RunOutcome:
    """Pre-flight then run ``series`` end-to-end in ``workspace``; return its :class:`RunOutcome`.

    Raises :class:`PreflightError` (carrying the located problems) if pre-flight is not
    clean — before any git mutation or scored spawn. After the filesystem pre-flight, a
    **seat probe** (see :mod:`~convoy.interface.seat_probe`) runs a minimal unmetered
    spawn through the same credential/config the run will use, once per distinct model the
    run can spawn on (the ``[governance]`` model plus any per-PR override); an expired or
    capped seat, or a model the seat cannot access, raises :class:`PreflightError` with a
    ``kind='seat'`` problem before the fresh reset or any branch is staged. Otherwise
    creates ``[paths].outputs``, and unless
    ``config_isolation`` is off wraps the scored spawn in a credential-only
    ``CLAUDE_CONFIG_DIR`` (removed on exit, even on error). Propagates the engine's
    ``GovernanceError`` / ``GitError`` / ``OSError`` unchanged.

    When ``fresh`` is true, after a clean pre-flight and before the engine runs,
    ``workspace`` is restored to the series' base branch: uncommitted changes to tracked
    files are discarded, untracked files and directories are deleted, and then the
    integration branch and every PR branch the series names are force-deleted — so a
    completed or halted run can be re-run without a prior "branch already exists" failure.
    That is the same work ``convoy clean`` does, deliberately: ``fresh`` used to touch
    branches only, while a ``budget`` or ``infrastructure`` halt returns *before* the
    truncated spawn's work is committed and so leaves exactly the debris branch deletion
    cannot remove — which then aborts ``fresh``'s own checkout. Off by default: with
    ``fresh`` false, a leftover branch still fails loud exactly as before this option
    existed, nothing in the tree is touched, and a tree with uncommitted changes is a
    pre-flight problem (see :func:`_tree_problems`).

    When ``resume`` is true, the run continues the existing integration branch instead of
    creating one, and skips every PR whose work it already contains — so a halt does not
    re-spend on the PRs that already gated green. ``resume`` with ``fresh``, or ``resume``
    with no integration branch, is a pre-flight problem (see :func:`_resume_problems`). A
    ``run_id`` the ledger already holds lines for is one too (see :func:`start_report`).

    Holds an exclusive lock on ``workspace`` (see :mod:`workspace_lock`) from right after a
    clean pre-flight through the end of the run, so a second concurrent run against the same
    workspace raises :class:`~convoy.interface.workspace_lock.WorkspaceBusyError` instead of
    interleaving git operations. Released on both normal return and exception.
    """
    report = start_report(series, workspace, run_id=run_id, fresh=fresh, resume=resume)
    if report.problems:
        raise PreflightError(list(report.problems))

    with workspace_lock(workspace):
        reporter = reporter if reporter is not None else NullReporter()

        def _execute(spawn: HeadlessSpawn) -> RunOutcome:
            # Probe the seat FIRST — through the same spawn (same credential dir) the scored
            # run will use — against every distinct model the run can spawn on, so an expired
            # or capped seat, or a model the seat cannot access, fails the run here, before
            # the fresh reset or any branch is staged. A few unmetered cents of preflight per
            # model, not a scored spawn (see seat_probe).
            problem = seat_problem(spawn, series, workspace)
            if problem is not None:
                raise PreflightError([problem])

            if fresh:
                # The same three steps ``convoy clean`` performs, in the same order, and
                # for the reason that verb exists: a ``budget`` or ``infrastructure`` halt
                # returns BEFORE the truncated spawn's work is committed, so it leaves
                # exactly the uncommitted changes and untracked files that branch deletion
                # cannot remove and that abort the checkout it needs. Budget halts were two
                # of ten terminal runs on disk, so that is the common path, not the corner.
                # Restoring the tree only to delete branches was two destructive paths with
                # overlapping names and a gap between them; now there is one.
                git = Git(workspace)
                git.discard_changes()
                git.clean_untracked()
                branches = [series.branches.integration, *(pr.branch for pr in series.prs)]
                git.reset_to_base(series.branches.base, branches)

            # Create the telemetry output dir before the run. A filesystem failure here
            # (e.g. an ancestor path component is a regular file) surfaces as OSError to
            # the caller.
            Path(series.paths.outputs).mkdir(parents=True, exist_ok=True)
            return run_series(
                series,
                workspace,
                spawn=spawn,
                git=Git(workspace),
                gate_runner=SubprocessGateRunner(series.governance.timeout_seconds),
                telemetry=TelemetryWriter(Path(series.paths.outputs) / 'spawns.jsonl'),
                run_id=run_id,
                reporter=reporter,
                resume=resume,
                advisories=report.advisories,
            )

        if not config_isolation:
            # Opt-out: the scored spawn inherits the operator's config dir (pre-isolation
            # behavior).
            return _execute(HeadlessSpawn())
        # Default: a credential-only CLAUDE_CONFIG_DIR so no operator settings, hooks,
        # plugins, or memory leak into the scored spawn. Removed on exit (including on error).
        with isolated_config() as cfg:
            return _execute(HeadlessSpawn(config_dir=cfg.path))
