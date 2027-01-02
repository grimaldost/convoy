"""Filesystem pre-flight probes (shell): the pre-run checks that must touch disk.

Composes the pure ``core.preflight.structural_problems`` with filesystem checks — each
PR's prompt file exists, ``[paths]`` are usable and out-of-tree, every blocking
independent check's asset is isolated (reusing ``fs_probe.isolation_result``) — into one
list of :class:`~convoy.core.preflight.Problem`. Used by ``convoy validate`` and by
``convoy run`` before any git mutation, so a misconfigured series fails fast and whole
rather than half-executing and leaving a partially-branched tree behind.

The result is a :class:`~convoy.core.preflight.PreflightReport`: the blocking problems that
decide runnability, plus the non-blocking advisories that do not. :func:`check_pins` is not part
of it: ``convoy validate`` alone asks for it.
"""

import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from convoy.core.gate import CheckResult
from convoy.core.preflight import (
    Advisory,
    PreflightReport,
    Problem,
    inert_assets,
    lineup_origin,
    structural_problems,
    ungated_prs,
)
from convoy.core.spec import Check, Series
from convoy.interface.fs_probe import isolation_result
from convoy.interface.git import Git
from convoy.interface.pin_probe import outside_pin_problem


def check_prompts(series: Series) -> list[Problem]:
    """A Problem when the prompts dir is missing, or a PR's prompt file is not found."""
    prompts_dir = Path(series.paths.prompts)
    if not prompts_dir.is_dir():
        return [
            Problem(
                kind='paths', where='[paths]', message=f'prompts dir does not exist: {prompts_dir}'
            )
        ]
    problems: list[Problem] = []
    for pr in series.prs:
        prompt_path = prompts_dir / pr.prompt
        if not prompt_path.is_file():
            problems.append(
                Problem(
                    kind='prompt',
                    where=f'[[prs]] {pr.id!r}',
                    message=f'prompt file not found: {prompt_path}',
                )
            )
    return problems


def check_outputs(series: Series, workspace: Path) -> list[Problem]:
    """A Problem when outputs is a non-directory, or resolves inside the scored workspace.

    Telemetry (``spawns.jsonl``) is appended throughout a run, including between a PR's
    commit and the next checkout. If outputs lives inside the workspace those writes dirty
    the git tree and abort the checkout, so outputs must be out-of-tree. A missing outputs
    dir is fine — ``convoy run`` creates it.
    """
    outputs = Path(series.paths.outputs)
    problems: list[Problem] = []
    if outputs.exists() and not outputs.is_dir():
        problems.append(
            Problem(
                kind='paths', where='[paths]', message=f'outputs path is not a directory: {outputs}'
            )
        )
    workspace_resolved = workspace.resolve()
    outputs_resolved = outputs.resolve()
    if outputs_resolved == workspace_resolved or workspace_resolved in outputs_resolved.parents:
        problems.append(
            Problem(
                kind='paths',
                where='[paths]',
                message=(
                    f'outputs dir is inside the scored workspace ({outputs}); '
                    'place it out-of-tree so telemetry writes never dirty the git tree'
                ),
            )
        )
    return problems


# The filename globs test runners use for their OWN default discovery — pytest, go test,
# jest/vitest, rspec. They are not convoy's guess at what a test looks like: a file matching
# one of them is a test file by the toolchain's own rule, which is what keeps this a
# comparison rather than a heuristic.
_TEST_FILE_GLOBS = (
    'test_*.py',
    '*_test.py',
    '*_test.go',
    '*.test.js',
    '*.test.jsx',
    '*.test.ts',
    '*.test.tsx',
    '*.spec.js',
    '*.spec.ts',
    '*_spec.rb',
)

# Directory names whose contents belong to somebody else — vendored packages, virtualenvs,
# build output, caches. A test file in there is not the repository's test surface, and
# walking them is slow enough to matter on a large tree. This list is the fast pre-filter
# that needs no repository; the authoritative answer is the workspace's own ignore rules,
# applied afterwards in :func:`_test_files`, which is what catches the borrowed directory
# nobody thought to name here.
_UNSEARCHED_DIRS = frozenset(
    {
        '.git',
        '.venv',
        'venv',
        'node_modules',
        '__pycache__',
        '.tox',
        '.nox',
        '.mypy_cache',
        '.pytest_cache',
        '.ruff_cache',
        'dist',
        'build',
        'target',
        'vendor',
    }
)

# How many uncovered files to name individually before naming their directories instead.
_NAMED_EXAMPLES = 3
# How many directories to name when the file list is too long to be read as a list.
_NAMED_DIRECTORIES = 3


def _declared_paths(command: str, workspace: Path) -> tuple[list[Path], bool]:
    """The in-tree paths ``command`` names, and whether it names any existing path at all.

    A token is a declared path when it resolves to something that exists — nothing is
    guessed from shape, so a flag, a module name or a stray word is simply not a path. The
    second value distinguishes the two ways a check can name no in-tree path, which mean
    opposite things: a command naming **no existing path anywhere** runs whatever its tool
    discovers by default, i.e. the whole tree; a command naming only paths *outside* the
    workspace is an out-of-tree oracle and says nothing about in-tree coverage.
    """
    workspace = workspace.resolve()
    in_tree: list[Path] = []
    names_any_path = False
    for raw in command.split():
        token = raw.strip('"\'')
        if not token or token.startswith('-'):
            continue
        candidate = Path(token)
        resolved = (workspace / candidate).resolve() if not candidate.is_absolute() else candidate
        if not resolved.exists():
            continue
        names_any_path = True
        if resolved == workspace or workspace in resolved.parents:
            in_tree.append(resolved)
    return in_tree, names_any_path


def _test_files(workspace: Path) -> list[Path]:
    """Every test file in ``workspace``, by the runners' own discovery globs.

    Then minus the ones the workspace's own ignore rules exclude. Two production workspaces
    turned this advisory into noise the same way: one held a virtualenv under a name no
    hardcoded list anticipated (526 site-packages test files), the other a build directory
    of archived sibling repositories (474). Both are ignored by the repository that holds
    them, so the repository had already answered the question — the advisory just never
    asked. Asking keeps this a comparison against somebody else's rule rather than a
    lengthening list of directory names convoy guesses at, which is the same standard
    ``_TEST_FILE_GLOBS`` is held to.

    A workspace that is not a repository, or a machine with no ``git``, answers nothing and
    the glob walk stands alone — the pre-``git`` behaviour, which was never wrong, only
    incomplete.
    """
    found: list[Path] = []
    for glob in _TEST_FILE_GLOBS:
        for path in workspace.rglob(glob):
            if any(part in _UNSEARCHED_DIRS for part in path.relative_to(workspace).parts):
                continue
            if path.is_file():
                found.append(path.resolve())
    candidates = sorted(set(found))
    root = workspace.resolve()
    relative = [candidate.relative_to(root).as_posix() for candidate in candidates]
    ignored = Git(root).ignored(relative)
    return [
        candidate
        for candidate, name in zip(candidates, relative, strict=True)
        if name not in ignored
    ]


def _uncovered_summary(uncovered: list[Path], workspace: Path) -> str:
    """How to name ``uncovered`` in the advisory: the files, or the directories holding them.

    A handful of file names is the most useful thing to say, and what the operator can act
    on directly. Past that the list stops being a list — "a, b, c and 471 more" names three
    arbitrary files and hides where the other 471 are, which is the shape that trained an
    operator to skip the advisory. The directories carry that information in the same space.
    """
    root = workspace.resolve()
    names = [path.relative_to(root).as_posix() for path in uncovered]
    if len(names) <= _NAMED_EXAMPLES:
        return ', '.join(names)
    counts: dict[str, int] = {}
    for name in names:
        parent = str(PurePosixPath(name).parent)
        counts[parent] = counts.get(parent, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    shown = ', '.join(f'{directory}/ ({count})' for directory, count in ranked[:_NAMED_DIRECTORIES])
    remaining = len(ranked) - _NAMED_DIRECTORIES
    if remaining <= 0:
        return shown
    return f'{shown} and {remaining} more director{"y" if remaining == 1 else "ies"}'


def gate_scope(series: Series, workspace: Path) -> list[Advisory]:
    """An Advisory naming the test files the blocking gate will not run.

    Phase scoping made subset gates possible, and a subset gate fails in two opposite ways.
    This one is the quiet half: a subtree-scoped suite cannot see the repository-wide guards
    a PR mutates, so a 16-PR wave gated 16/16 green while two of them were red — found only
    by running the full suite by hand after the run reported ``completed``. The series' own
    quality claim was stronger than the tree warranted, and nothing said so.

    Answerable for free, because convoy already holds both the gate commands and the
    workspace. Unlike a path detector this needs no heuristic and has no false-positive
    budget: it compares the paths a command **names** against the files the test runners'
    own discovery globs **find**.

    Silent whenever the answer would be a guess. Only blocking checks are considered, since
    only they can stop a merge. If any of them names no existing path at all, it runs
    whatever its tool discovers — the whole tree — and there is nothing the gate misses. A
    check naming only out-of-tree paths (an independent oracle) neither scopes the tree nor
    covers it, so it is passed over rather than treated as either.
    """
    blocking = [check for check in series.checks if check.blocking]
    scoped: list[Path] = []
    for check in blocking:
        in_tree, names_any_path = _declared_paths(check.run, workspace)
        if not names_any_path:
            return []  # this check runs the whole tree
        scoped.extend(in_tree)
    if not scoped:
        return []
    uncovered = [
        path
        for path in _test_files(workspace)
        if not any(path == root or root in path.parents for root in scoped)
    ]
    if not uncovered:
        return []
    return [
        Advisory(
            kind='gate',
            where='[[checks]]',
            message=(
                f'the blocking gate does not run {len(uncovered)} test file(s) present in the '
                f'workspace ({_uncovered_summary(uncovered, workspace)}), so a green gate is '
                'a narrower claim than the tree warrants; widen a check, or accept it '
                'deliberately'
            ),
        )
    ]


def check_spec_pin(series: Series, workspace: Path) -> list[Problem]:
    """A Problem when the pinned spec is missing, or has moved since decomposition.

    A series records nowhere which spec it was decomposed from, so afterwards nobody can
    answer "which version of which spec produced this run" — the same silent shape as an
    unvalidated ``effort``: nothing fails at run time, and the comparison the ledger exists
    to support is simply unavailable later. The pin closes it, and this is the half that
    makes it load-bearing rather than decorative.

    **Blocking, and before the first spawn is purchased**, which is what "before any paid
    run" means: the point is that no paid run executes against a spec that has moved since
    it was decomposed. Unlike a path detector this needs no heuristic and has no
    false-positive budget — a hash matches or it does not.

    Silent for a series with no pin, which is every series written before the key existed.
    """
    if not series.spec_path:
        return []
    resolved = workspace / series.spec_path
    where = '[series]'
    try:
        actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError as exc:
        return [
            Problem(
                kind='spec_pin',
                where=where,
                message=(
                    f'the pinned spec cannot be read at {resolved}: {exc}. '
                    'spec_path is resolved against the workspace and is repo-relative.'
                ),
            )
        ]
    if actual == series.spec_sha256:
        return []
    return [
        Problem(
            kind='spec_pin',
            where=where,
            message=(
                f'the spec at {series.spec_path} has changed since this series was '
                f'decomposed from it: pinned {series.spec_sha256}, found {actual}. '
                'Re-decompose against the current spec, or update the pin deliberately.'
            ),
        )
    ]


def check_isolation(
    series: Series,
    workspace: Path,
    unbacked: Callable[[Path, Check], CheckResult | None] = isolation_result,
) -> list[Problem]:
    """A Problem for each blocking independent check whose asset isolation fails closed.

    *unbacked* is the look at the asset. ``convoy validate`` gives that of a gate
    (``fs_probe.isolation_refusal``), which refuses what the run's ends at.
    """
    problems: list[Problem] = []
    for check in series.checks:
        result = unbacked(workspace, check)
        if result is not None and not result.passed:
            problems.append(
                Problem(kind='isolation', where=f'[[checks]] {check.name!r}', message=result.detail)
            )
    return problems


def check_pins(
    checks: Sequence[Check], workspace: Path
) -> tuple[tuple[Problem, ...], tuple[Advisory, ...]]:
    """What to say of each check that pins a file outside *workspace* which is not as pinned.

    Such a file changes with no work in the workspace. For a check that blocks, the gate would
    be red whatever the work is: a Problem. For one that does not, the gate can pass without
    it: an Advisory. A file inside is judged at gate time alone. The files are looked at as they
    are before any check runs, so one that an earlier check of the gate writes is told too.

    ``convoy validate`` alone asks for it. :func:`preflight` leaves it out, so a run and its dry
    run do not carry it: the runner is frozen (ADR-0011), and finds a drifted file at its gate.
    """
    told = [
        (check.blocking, f'[[checks]] {check.name!r}', message)
        for check in checks
        if (message := outside_pin_problem(workspace, check)) is not None
    ]
    return (
        tuple(Problem('pins', where, message) for blocks, where, message in told if blocks),
        tuple(Advisory('pins', where, message) for blocks, where, message in told if not blocks),
    )


def preflight(
    series: Series,
    workspace: Path,
    *,
    unbacked: Callable[[Path, Check], CheckResult | None] = isolation_result,
) -> PreflightReport:
    """The full pre-flight report for ``series`` run in ``workspace``.

    Problems are collected structural-then-filesystem, in a stable order, so a caller can
    surface every issue at once. Advisories are collected alongside and never affect
    :attr:`~convoy.core.preflight.PreflightReport.clean`. *unbacked* is :func:`check_isolation`'s.
    """
    return PreflightReport(
        problems=(
            *structural_problems(series),
            *check_prompts(series),
            *check_outputs(series, workspace),
            *check_spec_pin(series, workspace),
            *check_isolation(series, workspace, unbacked),
        ),
        # Appended after the existing producers, so a consumer that has been reading
        # advisories[0] since 0.3.0 still finds the ungated-PR remark there.
        advisories=(
            *ungated_prs(series),
            *inert_assets(series),
            *gate_scope(series, workspace),
            *lineup_origin(series),
        ),
    )
