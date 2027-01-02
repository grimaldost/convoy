"""The gate-only service: run a spec's checks against a workspace, once, no run loop.

This is the fold both gate-only surfaces consume — the CLI's ``convoy gate`` and the MCP
``convoy_gate`` tool — so the two can never disagree about a verdict, an envelope, or an
exit code. It reuses the run's own machinery end to end: selection is
:func:`convoy.core.gate.checks_for_phases` (or, by name,
:func:`~convoy.core.gate.checks_for_names`), execution is
:class:`~convoy.interface.gate_runner.SubprocessGateRunner`, and the verdict is
:func:`convoy.core.gate.decide`. Nothing here spawns an agent, moves a branch, writes
telemetry, or takes the workspace lock. A gate waits for a slot of the machine when its caller
asks for one, as the two surfaces and the hook do (:func:`machine_slots`); a slot orders gates
and protects no workspace. Convoy itself writes nothing to the workspace, unless its per-user
directory lies there — but the CHECK COMMANDS run in it and routinely do (``__pycache__``,
coverage files, build output), so gating a tree a ``convoy run`` is actively driving risks more
than a stale read: the run's commit step stages the whole tree, and a concurrent gate's
artifacts can be committed into a scored branch. Don't gate a driven workspace.

What a run leaves is a folder outside the workspace, and only for a caller that hands
:func:`run_gate` a recorder, as ``convoy gate``, ``convoy_gate`` and the hook do
(``convoy.interface.verdict_store``).

A gate-only invocation judges at one point, ``attempt`` or ``integration``, and may name the
tasks it judges. An invocation that cannot produce a meaningful answer is refused before
anything executes, and mapped to a ``usage`` outcome rather than a verdict
(:class:`~convoy.core.gate.GateUsageError` and its subclasses carry the reasons; :func:`run_gate`
lists them): an empty selection, a name the gate does not know, a mix of selections that has no
one answer, a task or a phase that no blocking check covers, what a ``reads`` check needs and was
not given or cannot be given, and a blocking independent check whose isolation cannot be backed.
The common thread: a gate-only caller asked a question — the run path handles the same conditions
with pre-flight problems and author-declared advisories, which a standalone invocation does not
have. One more
concerns the record alone: a named folder that cannot be used.
"""

import hashlib
import os
import re
import shutil
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import tomli_w

from convoy import __version__
from convoy.core.advisory import Advisory
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.core.gate import (
    SEAL,
    AdvisoryOnlySelectionError,
    EmptySelectionError,
    GateUsageError,
    GateVerdict,
    IsolationRefusedError,
    MixedSelectionError,
    UnknownCheckError,
    UnknownPhaseError,
    checks_for_names,
    checks_for_phases,
    decide,
    judged_there,
    known_phases,
    path_set_by_file,
    repair_brief,
    shell_advisories,
)
from convoy.core.spec import (
    ATTEMPT,
    BASE_VARIABLE,
    GATE_VARIABLES,
    INTEGRATION,
    MEMBERS_VARIABLE,
    TASK_VARIABLE,
    Check,
    GateSpec,
    SpecError,
    Task,
    expand_env,
    gate_variables_in,
    load_gate_spec,
    spelled,
)
from convoy.interface.fs_probe import (
    isolation_refusal,
    open_regular,
    read_regular,
    working_tree_of,
)
from convoy.interface.gate_record import GateRecorder, check_entry
from convoy.interface.gate_runner import GateRunner, SubprocessGateRunner
from convoy.interface.gate_slot import RUN_ENV, GateSlots, Turn, read_settings
from convoy.interface.machine import SLOTS_FOLDER, shared_folder
from convoy.interface.tree_probe import TreeWatch, resolve_object

# Cap the per-check list projected inline, the same bound and report shape as the run
# envelope's per-PR list (`run_summary._PR_CAP`). What is dropped is counted, never
# silent, and stays in the `results.jsonl` of a recorded run.
_CHECK_CAP = 50

# The per-project gate spec: the gate-only file shape, at a fixed place under the project
# root, so ``convoy gate`` and ``convoy hook`` need no argument to find it — and its
# presence is the per-project switch that arms the hook.
GATE_SPEC_RELPATH = Path('.convoy') / 'gate.toml'
# The names of the session project, the folder the session was started in, strongest first:
# the one any host can set, then the one Claude Code exports to hooks and MCP servers. Only
# :func:`session_project` and its mirror in ``hook_guard.py`` read them (ADR-0012).
SESSION_PROJECT_ENVS = ('CONVOY_PROJECT_DIR', 'CLAUDE_PROJECT_DIR')
# An explicit spec path from the launching process — a harness or CI job that keeps the
# gate outside the tree it stages. Wins over discovery; a missing file is refused.
GATE_SPEC_ENV = 'CONVOY_GATE_SPEC'
# The out-of-tree home for a project's held-out oracles (see ``core.spec.expand_env``).
ORACLES_ENV = 'CONVOY_ORACLES'
# Convoy's per-user directory: the default oracles home and the hook trust list live
# here. ``~/.convoy`` unless overridden (tests, CI, a shared machine).
HOME_ENV = 'CONVOY_HOME'
# The projects whose ``.convoy/gate.toml`` the hook may execute on this machine.
TRUST_FILE = 'hook-trust.toml'
# Roots the process that launched Claude Code vouches for (``os.pathsep``-separated) —
# a harness or CI job staging a fresh workspace per run has no trust list to edit.
TRUSTED_ROOTS_ENV = 'CONVOY_TRUSTED_ROOTS'


# The timeout ``hooks/hooks.json`` declares for both hook events, in seconds. Claude Code kills a
# hook that outlasts it without a word, and a gate runs its checks one after another, each
# bounded by its own ``timeout_seconds`` or the spec's — so the sum of the limits of the checks a
# hook may run (:func:`hook_can_run`) must stay under this. The JSON file sits outside the
# package, so the number lives here and ``tests/test_manifest.py`` pins the two together.
HOOK_TIMEOUT_SECONDS = 1800

# Held back from the hook timeout for the hook's own start-up and its log append, which are
# not part of the gate's worst case. On an armed firing the start-up runs uv twice: once for
# the plugin's guard (``hook_guard.py``), once more for ``convoy hook`` it delegates to.
# Not in here: a check that times out may take up to ``proc.KILL_LIMIT_SECONDS`` plus
# ``proc.DRAIN_LIMIT_SECONDS`` past its own limit, which the hook's plan counts for each check, and
# the two looks at the tree, which it counts too.
HOOK_MARGIN_SECONDS = 30

# How long all that a hook asks git in one look at the tree may take, the end of a git that hangs
# included. It looks twice, before the first check and after the last (``tree_probe.TreeWatch``).
LOOK_LIMIT_SECONDS = 10

# How much of the hook timeout a gate's worst case (the sum of the limits of the checks a hook
# may run) may take:
# five checks at the default 300 s, what ``convoy gate --init`` scaffolds for a Python
# project. The rest holds the margin, the two looks at the tree, the time to end each check that
# passes its limit, and what that leaves for the two waits of a firing: for a slot of the machine
# and for another firing's gate in the same tree. Many short checks inside the budget may leave
# them nothing.
# The scaffold fits its checks inside it, and ``convoy validate`` warns past it, and when the
# waits get too little, for a gate-only file.
GATE_BUDGET_SECONDS = 1500
# What the hook keeps of its spare time for the second wait before it spends any on the first,
# when there is twice as much (``hook.slot_wait_seconds``).
JUDGE_MIN_WAIT_SECONDS = HOOK_TIMEOUT_SECONDS - HOOK_MARGIN_SECONDS - GATE_BUDGET_SECONDS


class GateSpecNotFoundError(SpecError):
    """No series file was given and no project gate spec could be found."""


class HomeUnknownError(SpecError):
    """Convoy's per-user directory cannot be found: no ``CONVOY_HOME``, and no home folder."""


class SessionProjectError(SpecError):
    """``$CONVOY_PROJECT_DIR`` is set and is not the absolute path of an existing folder."""


@dataclass(frozen=True)
class SessionProject:
    """The folder the session was started in, and the variable that named it.

    *path* is the value as given, not resolved. *value* is its spelling, for messages.
    """

    path: Path
    source: str
    value: str = field(default='', compare=False)


def session_project(env: Mapping[str, str]) -> SessionProject | None:
    """The session project *env* names, or ``None``: the one reader of its variables.

    ``$CONVOY_PROJECT_DIR`` first, for any host; then ``$CLAUDE_PROJECT_DIR``, which Claude
    Code sets. An empty value is an unset one. A ``$CONVOY_PROJECT_DIR`` that is relative or
    names no folder is refused (:class:`SessionProjectError`), as a missing
    ``$CONVOY_GATE_SPEC`` is; ``$CLAUDE_PROJECT_DIR`` is taken as it stands, and each caller
    resolves it or not. Naming a project trusts nothing: ``convoy_gate`` and the hook use a
    spec or an anchor found through it only when this machine trusts it, while ``convoy gate``
    runs the spec it discovers, as the operator's own act.
    """
    for source in SESSION_PROJECT_ENVS:
        value = env.get(source)
        if not value:
            continue
        path = Path(value)
        if source == 'CONVOY_PROJECT_DIR' and not (path.is_absolute() and path.is_dir()):
            raise SessionProjectError(
                f'${source}={value} is not the absolute path of an existing folder'
            )
        return SessionProject(path, source, value)
    return None


def find_gate_spec(start: Path, env: Mapping[str, str]) -> Path | None:
    """Locate the project gate spec, or ``None``.

    ``$CONVOY_GATE_SPEC`` first when set — an explicit file the launching process names,
    refused (:class:`GateSpecNotFoundError`) when it does not exist, because a caller
    that set it and got a walk-up result instead would never learn its file is missing.
    Then ``.convoy/gate.toml`` in *start* and each of its parents, nearest first, so a
    gate invoked from a subdirectory finds the project's spec the way git finds ``.git``,
    and a subagent working in a worktree of the project (Claude Code puts an isolated
    agent's under ``<project>/.claude/worktrees/<id>``) finds the worktree's own spec, not
    the main checkout's. Only when the walk finds none, the :func:`session_project`'s
    (``$CONVOY_PROJECT_DIR``, else ``$CLAUDE_PROJECT_DIR``), which may lie outside *start*'s
    ancestry — and last, when *start* lies in a linked git worktree, its main checkout's
    spec: a worktree made beside the project, or from a project whose spec is not
    committed, has none of its own.

    An invalid session project is refused first, whatever the walk would find: the trust
    decision that follows reads it too, and must not be where the mistake surfaces.
    """
    session = session_project(env)
    explicit = env.get(GATE_SPEC_ENV)
    if explicit:
        named = Path(explicit)
        if not named.is_file():
            raise GateSpecNotFoundError(f'${GATE_SPEC_ENV}={explicit} is not an existing file')
        return named
    resolved = Path(start).resolve()
    candidates = [directory / GATE_SPEC_RELPATH for directory in (resolved, *resolved.parents)]
    if session is not None:
        candidates.append(session.path / GATE_SPEC_RELPATH)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    tree = working_tree_of(resolved)
    main = main_checkout_of(tree) if tree is not None else None
    if main is not None and (main / GATE_SPEC_RELPATH).is_file():
        return main / GATE_SPEC_RELPATH
    return None


def resolve_gate_spec(series_file: Path | None, start: Path, env: Mapping[str, str]) -> Path:
    """An explicit *series_file* as given; otherwise the discovered project spec.

    Raises :class:`GateSpecNotFoundError` (a ``SpecError``, so both surfaces classify it
    as ``spec``) naming everywhere it looked, when there is nothing to run.
    """
    if series_file is not None:
        return series_file
    found = find_gate_spec(start, env)
    if found is None:
        session = session_project(env)
        # With none, the name reported is the last one looked for.
        source = session.source if session is not None else SESSION_PROJECT_ENVS[-1]
        value = session.value if session is not None else 'unset'
        raise GateSpecNotFoundError(
            f'no series file given and no {GATE_SPEC_RELPATH.as_posix()} found — searched '
            f'{Path(start).resolve()} and its parents, then ${source} '
            f'({value}); pass a series file, or create the project spec'
        )
    return found


def project_root_of(spec_path: Path) -> Path | None:
    """The project a ``.convoy/gate.toml`` belongs to; ``None`` for any other file."""
    if spec_path.parent.name == GATE_SPEC_RELPATH.parent.name:
        return spec_path.parent.parent
    return None


def gate_root(spec_path: Path, workspace: Path) -> Path:
    """The project a gate spec governs: its ``.convoy`` parent's parent, else the workspace.

    A spec named by ``$CONVOY_GATE_SPEC`` or passed explicitly may live anywhere — a task
    directory, a CI checkout — so the tree it judges, not the directory it sits in, is
    what the trust list is checked against and where the hook log goes.
    """
    return project_root_of(spec_path) or Path(workspace).resolve()


def same_path(a: str, b: str, *, windows: bool = os.name == 'nt') -> bool:
    """Whether two path strings name one path, read the way this platform reads paths.

    Git on Windows may write a lower-case drive letter and backslashes in the pointers it
    leaves (``c:\\work\\proj\\.git``) where Python spells ``C:/work/proj/.git``; on
    Windows the two are one path, on POSIX a difference in case is a different path.
    """
    flavour = PureWindowsPath if windows else PurePosixPath
    return flavour(a) == flavour(b)


@dataclass(frozen=True)
class GitLayout:
    """Where a working tree's repository lives: its shared git dir, and whether it is linked."""

    common: Path
    linked: bool


def git_layout(root: Path) -> GitLayout | None:
    """Read *root*'s ``.git`` the way git wrote it; ``None`` when *root* holds none git reads.

    Read from files rather than by running git: the hook's guard mirrors this with the
    standard library alone, and a firing should not start a process to learn it. A
    ``.git`` directory is a main checkout. A ``.git`` file names a git dir: with a
    ``commondir`` in it, *root* is a linked worktree whose repository is that shared dir,
    and the git dir must name *root*'s ``.git`` back (its ``gitdir`` file) or the pointer
    is not believed; without one, it is a ``--separate-git-dir`` main checkout or a
    submodule, whose repository is the git dir itself. A pointer that cannot be read, or
    one carrying a byte no path can hold, is no layout. Nor is one that is, or leads to,
    something else than a regular file: the judged agent can put a pipe there, whose open waits
    for ever (``fs_probe.open_regular``).
    """
    dot_git = Path(root) / '.git'
    try:
        if dot_git.is_dir():
            return GitLayout(dot_git.resolve(), linked=False)
        if not dot_git.is_file():
            return None
        pointer = read_regular(dot_git).decode('utf-8').strip()
        if not pointer.startswith('gitdir:'):
            return None
        own = (Path(root) / pointer.removeprefix('gitdir:').strip()).resolve()
        commondir = own / 'commondir'
        if not commondir.is_file():
            return GitLayout(own, linked=False) if own.is_dir() else None
        common = (own / read_regular(commondir).decode('utf-8').strip()).resolve()
        back = (own / read_regular(own / 'gitdir').decode('utf-8').strip()).resolve()
        if not same_path(str(back), str(dot_git.resolve())):
            return None
    except OSError, UnicodeDecodeError, ValueError:
        return None
    return GitLayout(common, linked=True)


def main_checkout_of(root: Path) -> Path | None:
    """The main checkout of the linked git worktree at *root*; ``None`` for anything else.

    The shared git dir's parent, when that dir is a checkout's ``.git``. A bare
    repository's worktrees and a ``--separate-git-dir`` repository's have none that can be
    read from the worktree; a submodule or a main checkout is no linked worktree.
    """
    layout = git_layout(root)
    if layout is None or not layout.linked or layout.common.name != '.git':
        return None
    return layout.common.parent


def convoy_home(env: Mapping[str, str]) -> Path:
    """Convoy's per-user directory: ``$CONVOY_HOME``, else ``~/.convoy``.

    Raises :class:`HomeUnknownError` without the variable when the user has no home folder
    that Python can find.
    """
    explicit = env.get(HOME_ENV)
    if explicit:
        return Path(explicit)
    try:
        return Path.home() / '.convoy'
    except RuntimeError as exc:
        raise HomeUnknownError(
            "the user's home folder is not known, so convoy's own folder in it is not either: "
            f'set {HOME_ENV} to the folder convoy is to use'
        ) from exc


def oracles_dir_for(root: Path, env: Mapping[str, str]) -> Path:
    """Where a project's held-out oracles live: ``CONVOY_ORACLES`` when set, else the default.

    The default is ``<convoy home>/oracles/<project dir name>`` — outside every checkout the
    implementer can reach, keyed by the project directory's name so two clones of one
    project share their oracles.
    """
    explicit = env.get(ORACLES_ENV)
    if explicit:
        return Path(explicit)
    # The directory name becomes part of a shell command through ``${CONVOY_ORACLES}``;
    # anything a shell could read as syntax is replaced, never passed through.
    safe = re.sub(r'[^A-Za-z0-9._-]', '_', Path(root).resolve().name) or 'project'
    return convoy_home(env) / 'oracles' / safe


@dataclass(frozen=True)
class TrustEntry:
    """One trusted project: its root and the hash of the gate spec the operator read."""

    root: Path
    spec_sha256: str = ''


def spec_text_digest(spec_path: Path) -> str:
    """sha256 of the spec's bytes with CRLF and CR line endings read as LF; ``''`` when unreadable.

    What a worktree's spec is compared with its anchor's by: git's line-ending conversion
    (``core.autocrlf``, ``.gitattributes`` ``eol``) can check one spec out with other line
    endings than the anchor's file has, and that is no difference in what the gate runs.
    """
    try:
        data = read_regular(spec_path)
    except OSError:
        return ''
    return hashlib.sha256(data.replace(b'\r\n', b'\n').replace(b'\r', b'\n')).hexdigest()


def spec_digest(spec_path: Path) -> str:
    """sha256 of the spec file's bytes, ``''`` when it cannot be read."""
    try:
        return hashlib.sha256(read_regular(spec_path)).hexdigest()
    except OSError:
        return ''


def trusted_projects(env: Mapping[str, str]) -> tuple[TrustEntry, ...]:
    """The trust list — ``[[projects]]`` tables of ``root`` and ``spec_sha256``; ``()`` when absent.

    A malformed trust list is a ``SpecError`` — the hook treats it as trusting nothing,
    and ``convoy gate --trust`` refuses to append to a file it cannot read. A relative
    ``root`` is malformed too: it would trust whatever directory the hook happens to run
    in.
    """
    path = convoy_home(env) / TRUST_FILE
    if not path.is_file():
        return ()
    # A list that cannot be read at all, or is no text, is not a malformed one: that error passes.
    with open(path, encoding='utf-8', opener=open_regular) as trusted:
        text = trusted.read()
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError) as exc:  # no TOML, or nested too deep
        raise SpecError(f'{path}: invalid TOML: {exc}') from exc
    projects = data.get('projects')
    if not isinstance(projects, list):
        raise SpecError(f'{path}: [[projects]] tables expected')
    entries: list[TrustEntry] = []
    for index, item in enumerate(projects):
        root = item.get('root') if isinstance(item, dict) else None
        digest = item.get('spec_sha256', '') if isinstance(item, dict) else None
        if not isinstance(root, str) or not root or not isinstance(digest, str):
            raise SpecError(f'{path}: [[projects]][{index}] needs a string root (and spec_sha256)')
        if not Path(root).is_absolute():
            raise SpecError(f'{path}: [[projects]][{index}] root must be absolute, got {root!r}')
        entries.append(TrustEntry(root=Path(root), spec_sha256=digest))
    return tuple(entries)


@dataclass(frozen=True)
class TrustDecision:
    """Whether the hook may run a spec, and the tree a worktree's trust came from.

    *status* is ``trusted``, ``untrusted``, ``changed`` (the root's own pinned spec is not
    the one that was trusted) or ``differs`` (a worktree's spec is not its anchor's).
    *anchor* is the tree a linked worktree inherits from — set for ``differs``, for an
    inherited ``trusted``, and for an ``untrusted`` worktree whose anchor could not vouch.
    """

    status: str
    anchor: Path | None = None


def _vouched(resolved: Path, env: Mapping[str, str]) -> bool:
    vouched = env.get(TRUSTED_ROOTS_ENV, '')
    return any(Path(item).resolve() == resolved for item in vouched.split(os.pathsep) if item)


def _listed(resolved: Path, env: Mapping[str, str]) -> TrustEntry | None:
    return next((e for e in trusted_projects(env) if e.root.resolve() == resolved), None)


def has_own_entry(root: Path, env: Mapping[str, str]) -> bool:
    """Whether this machine trusts *root* by name: listed, pinned or not, or vouched for.

    The operator opted that tree in, so a firing it cannot vouch for is worth a trace there.
    A trust list that cannot be read names nothing.
    """
    resolved = Path(root).resolve()
    try:
        return _vouched(resolved, env) or _listed(resolved, env) is not None
    except SpecError:
        return False


def trust_anchor(root: Path, env: Mapping[str, str]) -> Path | None:
    """The tree the linked git worktree at *root* takes its trust from; ``None`` when there is none.

    The :func:`session_project` first, when *root* lies inside it or belongs to the same
    repository (it was made from it: an agent's worktree under a session that is itself a
    worktree) and this machine trusts it (listed or vouched for); otherwise git's main
    checkout. A *root* that is not a linked worktree has no anchor: it is its own tree.
    """
    layout = git_layout(root)
    if layout is None or not layout.linked:
        return None
    resolved = Path(root).resolve()
    session = session_project(env)
    if session is not None:
        project = session.path.resolve()
        project_layout = git_layout(project)
        related = resolved.is_relative_to(project) or (
            project_layout is not None and same_path(str(project_layout.common), str(layout.common))
        )
        if (
            project != resolved
            and related
            and (_vouched(project, env) or _listed(project, env) is not None)
        ):
            return project
    return main_checkout_of(root)


def trust_decision(root: Path, spec_path: Path | None, env: Mapping[str, str]) -> TrustDecision:
    """Whether the hook may run *spec_path* in *root*, with the anchor a worktree's trust came from.

    ``CONVOY_TRUSTED_ROOTS`` in *env* names roots the process that launched Claude Code
    vouches for — a harness or a CI job that stages a workspace it created and cannot
    have listed in advance; those carry no spec pin, because the spec lives with the
    harness, outside the tree. A root on the trust list is ``trusted`` while the spec's
    hash matches the one recorded when the operator trusted it, and ``changed`` when it
    does not: the implementer edits the tree the spec lives in, and a gate it can
    rewrite is no gate. The claim is only as strong as the environment the hook runs in;
    a project's own settings can set these variables, which is Claude Code's trust model
    to enforce, not this function's.

    A linked git worktree that is not itself listed or vouched for inherits from its
    :func:`trust_anchor`, for a pinned spec only: the anchor's own spec must still be the
    one its entry pins, and the worktree's spec must match it once line endings are read
    alike (:func:`spec_text_digest`) — ``trusted`` when it does, ``differs`` when it does
    not, so a worktree cannot arm a different gate by itself. An anchor that cannot vouch
    (an unpinned entry, a vouched-for root, a spec missing or changed) leaves the
    worktree ``untrusted``, with the anchor named so the caller can judge the anchor's
    own tree instead (:func:`fallback_gate`).
    """
    resolved = Path(root).resolve()
    if _vouched(resolved, env):
        return TrustDecision('trusted')
    entry = _listed(resolved, env)
    if entry is not None:
        if (
            entry.spec_sha256
            and spec_path is not None
            and spec_digest(spec_path) != entry.spec_sha256
        ):
            return TrustDecision('changed')
        return TrustDecision('trusted')
    anchor = trust_anchor(resolved, env)
    if anchor is None or spec_path is None:
        return TrustDecision('untrusted')
    anchor_entry = _listed(anchor, env)
    anchor_spec = anchor / GATE_SPEC_RELPATH
    if (
        anchor_entry is None
        or not anchor_entry.spec_sha256
        or not anchor_spec.is_file()
        or spec_digest(anchor_spec) != anchor_entry.spec_sha256
    ):
        return TrustDecision('untrusted', anchor)
    if spec_text_digest(spec_path) == spec_text_digest(anchor_spec):
        return TrustDecision('trusted', anchor)
    return TrustDecision('differs', anchor)


def trust_status(root: Path, spec_path: Path | None, env: Mapping[str, str]) -> str:
    """:func:`trust_decision`'s status, with ``differs`` read as ``changed``."""
    status = trust_decision(root, spec_path, env).status
    return 'changed' if status == 'differs' else status


def fallback_gate(
    spec_path: Path, workspace: Path, anchor: Path | None, env: Mapping[str, str]
) -> tuple[Path, Path, TrustDecision] | None:
    """The spec to judge by instead of an untrusted nearest one, so no gated tree goes ungated.

    Before CONV-B75 the hook tried the :func:`session_project`'s spec first and judged that
    tree. When the nearest spec is untrusted, the anchor's spec and then that one are
    tried, and the first whose tree the machine trusts (or refuses loudly) is returned
    with its root and decision: the agent is judged in that tree, which the caller says.
    ``None`` when neither gives anything but silence.
    """
    candidates: list[Path] = []
    if anchor is not None:
        candidates.append(anchor / GATE_SPEC_RELPATH)
    session = session_project(env)
    if session is not None:
        candidates.append(session.path.resolve() / GATE_SPEC_RELPATH)
    nearest = Path(spec_path).resolve()
    for candidate in candidates:
        if not candidate.is_file() or candidate.resolve() == nearest:
            continue
        root = gate_root(candidate, workspace)
        decision = trust_decision(root, candidate, env)
        if decision.status != 'untrusted':
            return candidate, root.resolve(), decision
    return None


def anchor_of(root: Path, env: Mapping[str, str]) -> Path:
    """The tree *root* keys its default oracles on: itself, or the tree its spec came from.

    A tree whose trust is its own entry (listed, or vouched for) is its own anchor, and so
    is a tree with no spec yet (what ``convoy gate --init`` scaffolds) or one whose spec is
    its own. A linked worktree whose spec is its :func:`trust_anchor`'s, line endings
    aside, is that tree's checkout of it, and keys where that tree keys: an agent's worktree
    under the session project runs the project's oracles, never ones named after the
    worktree's own directory. Content and the trust list decide it, not who asks, so the
    scaffold that writes an oracle and every gate that reads it agree.
    """
    resolved = Path(root).resolve()
    if _vouched(resolved, env) or _listed(resolved, env) is not None:
        return resolved
    anchor = trust_anchor(resolved, env)
    if anchor is None:
        return resolved
    own, theirs = resolved / GATE_SPEC_RELPATH, anchor / GATE_SPEC_RELPATH
    if not own.is_file() or not theirs.is_file():
        return resolved
    if spec_text_digest(own) != spec_text_digest(theirs):
        return resolved
    return anchor_of(anchor, env)


def oracles_root_for(root: Path, env: Mapping[str, str]) -> Path:
    """The tree whose name keys *root*'s default oracles dir: :func:`anchor_of`.

    A malformed trust list is no list here: the loader is not where that is reported, and the
    tree keys on itself. One that cannot be opened or decoded raises its own error.
    """
    try:
        return anchor_of(root, env)
    except SpecError:
        return Path(root).resolve()


def trust_hint(root: Path, env: Mapping[str, str]) -> str:
    """What the operator does to arm *root*'s gate — never ``--trust`` inside an agent's worktree.

    Trusting a linked worktree pins that worktree's own spec, which is how an edited gate
    would arm itself; the advice names the checkout it is made from instead. A worktree that
    already has its own entry (a long-lived checkout the operator trusted) is re-trusted
    where it is.
    """
    resolved = Path(root).resolve()
    layout = git_layout(resolved)
    try:
        own_entry = _vouched(resolved, env) or _listed(resolved, env) is not None
        anchor = trust_anchor(resolved, env) if layout is not None and layout.linked else None
    except SpecError:
        own_entry, anchor = False, main_checkout_of(resolved)
    if layout is None or not layout.linked or own_entry:
        return f'run `convoy gate --trust` in {resolved}'
    anchor = anchor or main_checkout_of(resolved)
    if anchor is None:
        return (
            f'{resolved} is a git worktree: trust the checkout it is made from, and commit '
            f'the spec there, never `convoy gate --trust` in the worktree itself'
        )
    return (
        f'{resolved} is a git worktree: run `convoy gate --trust` in {anchor}, the checkout it '
        f'inherits from, and commit the spec there so the worktree carries it'
    )


@dataclass(frozen=True)
class GateTarget:
    """The spec a discovered gate judges by, the tree it governs, and the machine's decision.

    *nearest* is the spec discovery found; it differs from *spec* when
    :func:`fallback_gate` replaced an untrusted nearest spec.
    """

    spec: Path
    workspace: Path
    decision: TrustDecision
    nearest: Path

    @property
    def fallback_from(self) -> Path | None:
        return self.nearest if self.spec != self.nearest else None


def judged_target(spec_path: Path, start: Path, env: Mapping[str, str]) -> GateTarget:
    """Decide which discovered spec runs where, for the hook and ``convoy_gate`` alike.

    The nearest spec and the tree it governs, with :func:`trust_decision`; when that is
    ``untrusted``, :func:`fallback_gate`'s spec and tree if it has one. Raises ``SpecError``
    when the trust list cannot be read.
    """
    workspace = gate_root(spec_path, start)
    decision = trust_decision(workspace, spec_path, env)
    if decision.status == 'untrusted':
        fallback = fallback_gate(spec_path, workspace, decision.anchor, env)
        if fallback is not None:
            spec, root, found = fallback
            return GateTarget(spec, root, found, nearest=spec_path)
    return GateTarget(spec_path, workspace, decision, nearest=spec_path)


def gated_tree(target: GateTarget, agent_tree: Path) -> Path:
    """The tree a trusted *target*'s checks run in for an agent working in *agent_tree*.

    *target*'s own workspace, unless the agent works in another linked git worktree of the
    same repository: then the same directory in the agent's worktree, so the checks see the
    agent's edits. The spec stays the trusted one (it is read from where it was trusted,
    never from the agent's tree), which is why a worktree with no spec of its own, or one
    whose copy cannot be vouched for, is still judged where it worked. This is what
    ``convoy gate`` and ``convoy_gate`` do when given the worktree as their workspace. Any
    other tree (a separate repository nested in the project, a directory outside git, a
    refused or untrusted target) is left to *target*'s workspace, and the hook says so.
    """
    workspace = Path(target.workspace).resolve()
    if target.decision.status != 'trusted':
        return workspace
    agent = Path(agent_tree).resolve()
    home = working_tree_of(workspace)
    if home is None or home == agent:
        return workspace
    mine, theirs = git_layout(agent), git_layout(home)
    if (
        mine is None
        or not mine.linked
        or theirs is None
        or not same_path(str(mine.common), str(theirs.common))
    ):
        return workspace
    counterpart = agent / workspace.relative_to(home)
    return counterpart if counterpart.is_dir() else workspace


def refusal_reason(target: GateTarget, env: Mapping[str, str]) -> str:
    """Why *target* may not run, addressed to the operator; ``''`` when it may."""
    decision = target.decision
    if decision.status == 'untrusted':
        return (
            f'the discovered gate spec {target.spec} is untrusted on this machine; '
            f'{trust_hint(target.workspace, env)}'
        )
    if decision.status == 'changed':
        return (
            f'the gate spec {target.spec} changed since this machine trusted it; review it, '
            f'then {trust_hint(target.workspace, env)}'
        )
    if decision.status == 'differs':
        anchor = decision.anchor or target.workspace
        return (
            f'the gate spec {target.spec} in the worktree {target.workspace} differs from the '
            f'spec trusted for {anchor} ({anchor / GATE_SPEC_RELPATH}); the worktree must carry '
            f'the trusted spec: commit it where the worktree is made from, or review the '
            f'difference'
        )
    return ''


def is_trusted(root: Path, env: Mapping[str, str], spec_path: Path | None = None) -> bool:
    """Whether the hook would execute *root*'s spec: :func:`trust_status` is ``trusted``."""
    return trust_status(root, spec_path, env) == 'trusted'


def trust_project(root: Path, env: Mapping[str, str], spec_path: Path | None = None) -> Path:
    """Record *root* (and the hash of its spec) on the trust list; return the list's path.

    With no *spec_path*, the project's own ``.convoy/gate.toml`` is pinned when it exists.
    Re-trusting a root replaces its entry, which is how an operator accepts a changed spec.
    """
    path = convoy_home(env) / TRUST_FILE
    resolved = Path(root).resolve()
    pinned = spec_path if spec_path is not None else resolved / GATE_SPEC_RELPATH
    digest = spec_digest(pinned) if Path(pinned).is_file() else ''
    entries = [e for e in trusted_projects(env) if e.root.resolve() != resolved]
    entries.append(TrustEntry(root=resolved, spec_sha256=digest))
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = [{'root': e.root.as_posix(), 'spec_sha256': e.spec_sha256} for e in entries]
    path.write_text(tomli_w.dumps({'projects': listed}), encoding='utf-8')
    return path


def gate_spec_env(
    spec_path: Path, env: Mapping[str, str], *, root: Path | None = None
) -> dict[str, str]:
    """The environment a spec at *spec_path* is loaded with.

    A project spec (one living at ``.convoy/gate.toml``, or one whose governed *root* the
    caller names — the ``$CONVOY_GATE_SPEC`` case) gets ``CONVOY_ORACLES`` defaulted
    through :func:`oracles_dir_for` when the caller has not set it, so the scaffolded
    ``${CONVOY_ORACLES}/...`` references resolve on a machine that never exported the
    variable. An explicit series file with no named root gets no default: its author
    wrote its paths, and an unset reference is refused at load, as documented.
    """
    resolved = dict(env)
    governed = project_root_of(spec_path) if root is None else root
    if governed is not None and ORACLES_ENV not in resolved:
        resolved[ORACLES_ENV] = str(oracles_dir_for(governed, env))
    return resolved


def load_gate_spec_file(
    spec_path: Path, env: Mapping[str, str], *, root: Path | None = None
) -> GateSpec:
    """Read and parse *spec_path* under :func:`gate_spec_env`; the loader's errors pass through.

    The spec of a project is opened only when it is a regular file, since the judged agent works
    in the tree that holds it. A file the operator names may be a pipe, as a shell makes one.
    """
    governed = project_root_of(spec_path) if root is None else root
    with open(
        spec_path, encoding='utf-8', opener=None if governed is None else open_regular
    ) as spec:
        text = spec.read()
    return load_gate_spec(text, env=gate_spec_env(spec_path, env, root=root))


def advisory_only_detail(selected: Sequence[Check]) -> str:
    """Why a selection carrying no blocking check is refused.

    Its own function because two surfaces reach the same conclusion from the spec alone:
    :func:`run_gate` raises it, and ``convoy validate`` reports it on a gate-only file
    before any check runs. One spelling keeps the two from drifting into different words
    for the same defect.
    """
    return (
        f'the selection ({len(selected)} check(s)) contains no blocking check — '
        f'nothing in it can fail the gate, so "completed" would assure nothing; '
        f'mark a check blocking, or widen the selection'
    )


def machine_slots(
    env: Mapping[str, str],
    *,
    tell: Callable[[str], None] | None = None,
    left: threading.Event | None = None,
    hook: bool = False,
) -> GateSlots:
    """The slots of this machine as *env* and the machine's file set them (``gate_slot``).

    Those of every account when the machine has a folder that a gate takes
    (:func:`~convoy.interface.machine.shared_folder`), whose file is then the one read; else those
    of this account, with its own file, and each gate that asks for one says so, and why, in an
    advisory. With *hook* they are for a gate of the hook, which takes none when
    ``hook_waits_for_slot`` is false, and says that.

    Raises :class:`~convoy.interface.gate_slot.SlotSettingError` for a wrong value in a variable
    of *env*, and nothing else: a home that cannot be determined costs a gate its slot alone.
    """
    try:
        home = convoy_home(env).absolute()
    except OSError, HomeUnknownError:
        home = None
    shared, missing = shared_folder(env)
    alone = ''
    if shared is None:
        alone = (
            f'{missing}, so this gate takes turns with the gates of its own account alone; '
            '`convoy machine init`, run once by an administrator, makes the folder'
        )
    settings = read_settings(home if shared is None else shared, env)
    if hook and settings.slots and not settings.hook_waits_for_slot:
        said = 'hook_waits_for_slot is false, so the gate of the hook runs without a slot'
        without = Advisory(kind='slot', where='gate slot', message=said)
        settings = replace(settings, slots=0, advisories=(*settings.advisories, without))
    return GateSlots(
        home,
        settings,
        shared=None if shared is None else shared / SLOTS_FOLDER,
        alone=alone,
        run=env.get(RUN_ENV, ''),
        tell=tell,
        left=left,
    )


@contextmanager
def _no_turn(_series_id: str, _workspace: Path) -> Generator[Turn]:
    yield Turn()


@contextmanager
def _released_by_an_error(recorder: GateRecorder | None) -> Generator[None]:
    """Say of *recorder* that its run is over when an error ends the gate."""
    try:
        yield
    except BaseException:
        if recorder is not None:
            recorder.release()
        raise


@dataclass(frozen=True)
class GateOutcome:
    verdict: GateVerdict
    selected: tuple[Check, ...]
    phases: tuple[str, ...]
    exit_code: int
    # The run record the envelope reports and cannot recompute from the verdict: when the
    # checks ran (ISO 8601, UTC) and the workspace's ``HEAD`` commit at that time. Defaulted
    # so a directly constructed outcome stays valid.
    started_at: str | None = None
    finished_at: str | None = None
    head: str | None = None
    # The folder the run left and what is wrong with it; empty for a run nobody recorded.
    log_dir: str | None = None
    record_advisories: tuple[Advisory, ...] = ()
    # The check names the caller selected by; empty when it did not select by name.
    names: tuple[str, ...] = ()
    # The tree of ``head``, the judged folder in it, and whether it was clean before and after the
    # checks (``tree_probe.TreeWatch``); ``None`` for a gate that was not asked to look.
    tree: str | None = None
    path_in_tree: str | None = None
    clean: bool | None = None
    # The seconds the gate waited for a slot of the machine, ``None`` when it ran without
    # taking one, and what there is to say about that or about the machine's settings.
    waited_s: float | None = None
    slot_advisories: tuple[Advisory, ...] = ()
    # The judging point, the task or tasks the caller named and the full id of the base it
    # gave; ``None`` and empty for what it did not give.
    at: str = ATTEMPT
    task: str | None = None
    members: tuple[str, ...] = ()
    base: str | None = None

    @property
    def run_id(self) -> str | None:
        """What names the run in its own lines: the name of its folder; ``None`` without one."""
        return None if self.log_dir is None else Path(self.log_dir).name

    @property
    def partial(self) -> bool:
        """Whether the checks were chosen by name, so that the gate is only the part asked for.

        True also when the names cover every check: it says how the selection was made, and a
        caller reads it without counting. A phase selection is not partial in this sense.
        """
        return bool(self.names)


def head_commit(workspace: Path, *, by: float | None = None) -> str | None:
    """The workspace's ``HEAD`` commit sha, or ``None`` when git cannot say.

    ``None`` outside a git work tree, in a repository with no commit, when ``git`` is not
    on ``PATH``, and when git fails to answer in time. The probe never raises: both
    surfaces build the envelope outside any handler, and a record field must not turn a
    finished gate into an exception. It is asked of the repository *workspace* lies in,
    whatever ``GIT_DIR`` says. It names the commit the work stands on, not whether
    the tree is clean, which :class:`~convoy.interface.tree_probe.TreeWatch` answers. *by* is that
    of ``tree_probe``.
    """
    return resolve_object(workspace, 'HEAD', by=by)


def _utc_now() -> str:
    """The current time as ISO 8601 in UTC, with its offset."""
    return datetime.now(UTC).isoformat(timespec='milliseconds')


def _refuse_an_uncovered_phase(
    checks: Sequence[Check], phases: Sequence[str], note: str = ''
) -> None:
    """Refuse a selection by tags when no blocking check of *checks* covers a tag asked for.

    A check covers a tag when it lists it or is unscoped. Each tag is judged as if it were
    asked alone. What runs is the union of the tags' checks, and a green for the union would
    say nothing of a tag that only the others' checks ran for.
    """
    bare: list[str] = []
    advised: list[str] = []
    for phase in dict.fromkeys(phases):
        covering = checks_for_phases(checks, (phase,))
        if not covering:
            bare.append(phase)
        elif not any(check.blocking for check in covering):
            advised.append(phase)
    if not bare and not advised:
        return
    said = []
    if bare:
        said.append(f'no check covers phase {", ".join(map(repr, bare))}')
    if advised:
        named = ', '.join(map(repr, advised))
        said.append(f'no blocking check covers phase {named}, only advising ones')
    refusal = AdvisoryOnlySelectionError if advised else EmptySelectionError
    raise refusal(
        f'{", and ".join(said)}, so a green would say nothing of it: a blocking check with no '
        f'phases, or one that lists it, would cover it{note}'
    )


def _judged_elsewhere(checks: Sequence[Check], at: str | None) -> str:
    """What a refusal adds about the blocking checks that another judging point has; ``''``."""
    if at is None:
        return ''
    other = [check for check in checks if check.blocking and not judged_there(check, at)]
    if not other:
        return ''
    named = ', '.join(repr(check.name) for check in other)
    verb = 'is' if len(other) == 1 else 'are'
    return f'; {named} {verb} judged at {other[0].judged_at}, and this gate judges at {at}'


def _refuse_a_name_judged_elsewhere(
    checks: Sequence[Check], names: Sequence[str], at: str | None
) -> None:
    """Refuse a check named that is not judged at the point asked for, whatever else is named.

    A caller that names a check asks for its verdict, and a green without it would not be one.
    """
    if at is None:
        return
    elsewhere = [check for check in checks if check.name in names and not judged_there(check, at)]
    if not elsewhere:
        return
    named = ', '.join(repr(check.name) for check in elsewhere)
    verb, them = ('is', 'it') if len(elsewhere) == 1 else ('are', 'them')
    other = elsewhere[0].judged_at
    raise MixedSelectionError(
        f'check {named} {verb} judged at {other}, and this gate judges at {at}: ask with --at '
        f'{other}, or leave {them} out'
    )


def _scope_of(
    checks: Sequence[Check],
    here: Sequence[Check],
    tasks: Sequence[Task],
    names: Sequence[str],
    at: str | None,
) -> tuple[Check, ...]:
    """The checks of *here*, those judged at the point asked for, that gate *tasks*.

    Each task is judged by itself, before any other selection narrows: one that no blocking check
    of *here* gates is refused by name, unless it states ``ungated``. A check named that gates
    none of the tasks is refused too, since the two selections would not agree on what is asked.
    """
    gating = {task.id: checks_for_phases(here, (task.phase,)) for task in tasks}
    bare = [
        task.id
        for task in tasks
        if not task.ungated and not any(check.blocking for check in gating[task.id])
    ]
    if bare:
        advised = any(gating[each] for each in bare)
        refusal = AdvisoryOnlySelectionError if advised else EmptySelectionError
        raise refusal(
            f'no blocking check judged at {at} gates task {", ".join(map(repr, bare))}, so a '
            'green would say nothing of it: a blocking check with no phases, or one that lists '
            'its phase, would gate it, and ungated = true in its [[prs]] table says that none '
            f'needs to{_judged_elsewhere(checks, at)}'
        )
    phases = [task.phase for task in tasks]
    theirs = {check.name for check in checks_for_phases(checks, phases)}
    outside = [name for name in dict.fromkeys(names) if name not in theirs]
    if outside:
        raise MixedSelectionError(
            f'check {", ".join(map(repr, outside))} does not gate task '
            f'{", ".join(repr(task.id) for task in tasks)}: the check named and the task named '
            'would not say which one decided what ran'
        )
    return checks_for_phases(here, phases)


def select_checks(
    spec: GateSpec,
    phases: tuple[str, ...],
    names: tuple[str, ...] = (),
    *,
    at: str | None = None,
    tasks: Sequence[Task] = (),
) -> tuple[Check, ...]:
    """The checks of *spec* a gate asked for by tags or by names has, blocking and advisory.

    With *at*, those judged at that point alone; with *tasks*, those that gate one of them,
    which *phases* and *names* then narrow. Where every task states ``ungated``, what is left
    need hold no check.

    Raises the refusals of :func:`run_gate` that the file and the question decide alone.
    ``convoy verify`` asks through it too, with no judging point and no task, so a phase means
    the same to both.
    """
    if names and phases:
        raise MixedSelectionError(
            'a check name together with a phase tag is refused: the two selections would not '
            'say which one decided what ran; select by check names or by phase tags'
        )
    had = [check.name for check in spec.checks]
    missing = [name for name in dict.fromkeys(names) if name not in had]
    if missing:
        # ``ascii``, not ``repr``: a Cyrillic letter prints as the Latin one it looks like, and
        # a refusal that shows the same word twice says nothing.
        raise UnknownCheckError(
            f'check name(s) {", ".join(map(ascii, missing))} match no check (declared: '
            f'{", ".join(map(ascii, had)) or "none"}) — the gate you named cannot run, and a '
            f'green from the remaining checks would not be the one you asked for'
        )
    declared = known_phases(spec.checks, spec.pr_phases)
    unknown = [phase for phase in phases if phase not in declared]
    if unknown:
        named = ', '.join(map(spelled, unknown))
        quoted = ', '.join(map(spelled, sorted(declared))) or 'none'
        raise UnknownPhaseError(
            f'phase tag(s) {named} appear on no check (declared: {quoted}) — the gate you named '
            f'cannot run, and a green from the remaining checks would look gated while it never was'
        )
    _refuse_a_name_judged_elsewhere(spec.checks, names, at)
    here = spec.checks
    if at is not None:
        here = tuple(check for check in spec.checks if judged_there(check, at))
    scope = _scope_of(spec.checks, here, tasks, names, at) if tasks else here
    gated = not (tasks and all(task.ungated for task in tasks))
    elsewhere = _judged_elsewhere(spec.checks, at)
    if gated:
        of_tasks = ''
        if tasks:
            named = ', '.join(repr(task.id) for task in tasks)
            of_tasks = f'; only the checks that gate task {named} were counted'
        _refuse_an_uncovered_phase(scope, phases, f'{of_tasks}{elsewhere}')
    selected = checks_for_names(scope, names) if names else checks_for_phases(scope, phases)
    if gated and not selected:
        raise EmptySelectionError(
            f'the selection is empty ({len(spec.checks)} check(s) in the spec) — a green '
            f'verdict from zero checks would be vacuous, so it is refused{elsewhere}'
        )
    if gated and not any(check.blocking for check in selected):
        raise AdvisoryOnlySelectionError(f'{advisory_only_detail(selected)}{elsewhere}')
    return selected


def hook_can_run(check: Check) -> bool:
    """Whether a hook may run *check*: it judges at ``attempt`` and has nothing to give a
    ``reads`` check."""
    return judged_there(check, ATTEMPT) and not check.reads


def hook_plan(spec: GateSpec) -> GateSpec:
    """*spec* with the checks a hook may run alone, which is what its time is planned for.

    Whatever phase a marker names: the plan counts every one of them.
    """
    return replace(spec, checks=tuple(filter(hook_can_run, spec.checks)))


def hook_selection(
    spec: GateSpec, phases: tuple[str, ...]
) -> tuple[tuple[Check, ...], tuple[tuple[str, str], ...]]:
    """The checks a hook runs for *phases*, and ``(name, why)`` for each it does not run.

    A hook judges at ``attempt`` and has no base and no task to give, so a check of another
    judging point and one that declares ``reads`` are outside its scope. When that leaves no
    blocking check, it runs none: nothing is left to judge, which is no refusal. A file or a
    phase with no blocking check at all is refused as any gate refuses it.
    """
    chosen = {check.name for check in select_checks(spec, phases)}
    skipped: dict[str, str] = {}
    for check in spec.checks:
        if not judged_there(check, ATTEMPT):
            skipped[check.name] = f'judged at {check.judged_at}, and a hook judges at attempt'
        elif check.reads:
            skipped[check.name] = 'declares reads, and a hook has no base or task to give it'
        elif check.name not in chosen:
            skipped[check.name] = f'not a check of phase {", ".join(phases)}'
    selected = tuple(check for check in spec.checks if hook_can_run(check) and check.name in chosen)
    if not any(check.blocking for check in selected):
        for check in selected:
            skipped[check.name] = 'no blocking check is left to judge, so the hook ran none'
        selected = ()
    left = tuple(
        (check.name, skipped[check.name]) for check in spec.checks if check.name in skipped
    )
    return selected, left


def _named_tasks(
    spec: GateSpec, at: str, task: str | None, members: Sequence[str] | None
) -> tuple[Task, ...]:
    """The tasks a caller names, in file order, each once; ``()`` when it names none."""
    if at not in (ATTEMPT, INTEGRATION):
        raise GateUsageError(f'{at!r} is not a judging point: {ATTEMPT} or {INTEGRATION}')
    if task is not None and at != ATTEMPT:
        raise GateUsageError(
            f'--task names {task!r}, but a gate at {at} takes the tasks joined, with --members'
        )
    if members is not None and at != INTEGRATION:
        raise GateUsageError(
            f'--members names {", ".join(map(repr, dict.fromkeys(members))) or "no task"}, but a '
            f'gate at {at} takes the one task judged, with --task'
        )
    if task is None and members is None:
        return ()
    flag, wanted = ('--task', [task]) if task is not None else ('--members', list(members or ()))
    if not wanted:
        raise GateUsageError(f'{flag} names no task')
    named = ', '.join(map(repr, dict.fromkeys(wanted)))
    if spec.tasks_fault:
        raise GateUsageError(
            f'{flag} names {named}, and the [[prs]] tables cannot be read: {spec.tasks_fault}'
        )
    if not spec.tasks:
        raise GateUsageError(f'{flag} names {named}, and the file has no [[prs]]')
    declared = [each.id for each in spec.tasks]
    unknown = [each for each in dict.fromkeys(wanted) if each not in declared]
    if unknown:
        raise GateUsageError(
            f'{flag}: no [[prs]] table has the id {", ".join(map(repr, unknown))} (declared: '
            f'{", ".join(map(repr, declared))})'
        )
    return tuple(each for each in spec.tasks if each.id in wanted)


def _full_commit(workspace: Path, name: str) -> str:
    """The id of the one commit *name* stands for in *workspace*."""
    # By its own hash first, as ``verify`` resolves: a name such as `:/text` would swallow
    # what is written after it.
    found = resolve_object(workspace, name)
    commit = None if found is None else resolve_object(workspace, f'{found}^{{commit}}')
    if commit is None:
        raise GateUsageError(f'--base {name!r}: git finds no such commit in {workspace}')
    return commit


# What the id of a task may be when a command is given it: no shell reads any of these
# characters as syntax. An id that starts with ``-`` would be read as an option, and one that
# starts with ``/`` as a switch by a command built into ``cmd.exe``. A ``/`` further in is allowed,
# for ids such as ``core/api``, though some such commands read that one as a switch too.
_WRITABLE_ID = re.compile('[A-Za-z0-9._][A-Za-z0-9._/-]*')


def _filled(
    selected: Sequence[Check], at: str, values: Mapping[str, str | None], ids: Sequence[str]
) -> tuple[Check, ...]:
    """*selected* with the ``GATE_VARIABLES`` of each ``reads`` check written into its command.

    *ids* are those of the tasks the values hold. Refused, naming the check: a ``reads`` check
    without the base, or without the task or the tasks of the point judged at; a command that
    names a variable this point gives no value; and an id that is not made of ASCII letters,
    digits, ``.``, ``_``, ``/`` and ``-``, is empty or starts with ``-`` or ``/``, since it is
    written into a command that nothing quotes.
    """
    reading = [check for check in selected if check.reads]
    if not reading:
        return tuple(selected)
    needed = {BASE_VARIABLE: '--base'}
    if at == ATTEMPT:
        needed[TASK_VARIABLE] = '--task'
    else:
        needed[MEMBERS_VARIABLE] = '--members'
    missing = [flag for name, flag in needed.items() if values[name] is None]
    if missing:
        named = ', '.join(repr(check.name) for check in reading)
        raise GateUsageError(
            f'check {named} declares reads, so a gate at {at} needs {" and ".join(missing)}'
        )
    given = {name: value for name, value in values.items() if value is not None}
    filled: list[Check] = []
    for check in selected:
        if not check.reads:
            filled.append(check)
            continue
        where = f'[[checks]] {check.name!r}'
        for name in gate_variables_in(check.run):
            if name not in given:
                raise GateUsageError(
                    f'check {check.name!r} names {name}, which has no value at {at}'
                )
        for each in ids:
            if not _WRITABLE_ID.fullmatch(each):
                raise GateUsageError(
                    f'check {check.name!r}: the task id {ascii(each)} cannot be written into a '
                    'command: an id given to a reads check is ASCII letters, digits, ".", "_", '
                    '"/" and "-", is not empty and does not start with "-" or "/"'
                )
        run = expand_env(check.run, given, where, 'run', at_gate=True)
        filled.append(replace(check, run=run))
    return tuple(filled)


def run_gate(
    spec: GateSpec,
    workspace: Path,
    phases: tuple[str, ...] = (),
    *,
    names: tuple[str, ...] = (),
    at: str = ATTEMPT,
    task: str | None = None,
    members: Sequence[str] | None = None,
    base: str | None = None,
    hook: bool = False,
    runner: GateRunner | None = None,
    recorder: GateRecorder | None = None,
    tree_facts: bool = False,
    turn: Callable[[str, Path], AbstractContextManager[Turn]] | None = None,
    deadline: float | None = None,
    look_seconds: float | None = None,
) -> GateOutcome:
    """Select ``spec``'s checks for ``phases`` or ``names``, run them in ``workspace``, judge once.

    No tags and no names runs the whole gate; tags select what a PR carrying them would be
    gated on; names select exactly the checks named, in declaration order, each once. All of it
    at the judging point *at*, ``attempt`` or ``integration``: a check of the other point is not
    selected. *task*, at ``attempt``, and *members*, at ``integration``, name ``[[prs]]`` tables,
    and the gate is then of the checks that gate one of them, which *phases* or *names* narrow.
    A check that declares ``reads`` is given *base*, a commit as git resolves it, and the task or
    the tasks named, in its environment and where its command names them.

    A *hook* has none of the three to give and runs what :func:`hook_selection` says.
    The exit code is the run's own vocabulary: ``EXIT_OK`` unless a blocking check
    failed, ``EXIT_BLOCKED`` when one did — a non-blocking red advises, exactly as in a
    series.

    Refusals, all :class:`~convoy.core.gate.GateUsageError` subclasses raised before any
    check command runs:

    - names given together with tags (:class:`~convoy.core.gate.MixedSelectionError`);
    - a name no check has (:class:`~convoy.core.gate.UnknownCheckError`);
    - a tag the gate does not know (:class:`~convoy.core.gate.UnknownPhaseError`; the known
      ones are :func:`~convoy.core.gate.known_phases`) — the
      run-side pre-flight makes the same typo a blocking problem, because a check that
      never runs is worse than a missing one: the result still looks gated;
    - a tag asked for that no blocking check covers, each tag judged by itself
      (:class:`~convoy.core.gate.EmptySelectionError` when no such tag has a check at all,
      else :class:`~convoy.core.gate.AdvisoryOnlySelectionError`);
    - a selection with no blocking check
      (:class:`~convoy.core.gate.AdvisoryOnlySelectionError`) — nothing selected can
      say no, so ``completed`` would be vacuous;
    - an empty selection (:class:`~convoy.core.gate.EmptySelectionError`), as where every
      blocking check is judged at the other point;
    - a judging point that is none; *task* at ``integration`` or *members* at ``attempt``; a task
      the file has no ``[[prs]]`` table for; a *base* that names no commit;
    - a task named that no blocking check of the point gates and that does not state
      ``ungated``, and a check named that gates none of the tasks;
    - a check named that is not judged at the point, whatever else is named and also where the
      task states ``ungated``;
    - a ``reads`` check in scope without *base*, or without the task or the tasks of the point,
      one whose command names a variable the point has no value for, and one given the id of a
      task that cannot be written into a command (:func:`_filled`);
    - a blocking independent check whose isolation is not backed
      (:class:`~convoy.core.gate.IsolationRefusedError`) — the run reports this
      identical defect as a pre-flight problem; classifying it as a red would point a
      repair loop keyed on ``independent_red`` at a spec misconfiguration it cannot
      fix.

    A pinned file that is not as pinned is no refusal: it is a red of the check that pins it
    (:func:`~convoy.interface.pin_probe.pin_result`), and the others keep their verdict. Every red
    carries its class (``core.gate``), which changes neither the verdict nor the exit code.

    With a *recorder* the run leaves a folder, made after those refusals, so that a refused gate
    leaves none. One whose caller leaves during the wait in *turn* leaves an empty record. Two
    refusals more are the recorder's, still before any check: a workspace that is no directory
    (``NotADirectoryError``) and a named folder that cannot be used
    (:class:`~convoy.core.gate.LogDirError`). It is told of each run of a check by the runner made
    here; a *runner* the caller brings records only what the caller made it record. The run counts
    as being written until the caller has handed the recorder the envelope, or this raises.

    With *tree_facts* the outcome says which tree was judged and whether it was clean, for a
    surface that reports them. A hook that leaves no record does not, and git is asked for ``HEAD``
    alone. Each question has the limit of ``tree_probe``. *look_seconds*, which a hook gives, is one
    for all the questions before the checks and one for all those after them, and the second look
    ends by the *deadline* too. What git has not answered by then is ``None``.

    The checks run inside *turn*, entered with the series id and the workspace after every
    refusal and after the folder is made, and before any time of the gate is taken: a wait in it
    is no part of the gate. What it raises passes through. Without one the gate runs at once.

    A check a limit killed is repeated as often as ``[gate] repeat_after_kill`` says, and a
    ``product`` red as often as the check's ``reruns``, all inside *turn*. With a *deadline*, a
    value of ``time.monotonic()``, a repeat starts only when it, the checks still to run and the
    second look fit before it (:class:`~convoy.interface.gate_runner.SubprocessGateRunner`).
    A *runner* the caller brings repeats what the caller made it repeat, and gives its checks
    what the caller made it give: the variables of a ``reads`` check reach it in the command alone.
    """
    tasks = _named_tasks(spec, at, task, members)
    if hook:
        selected, _ = hook_selection(spec, phases)
    else:
        selected = select_checks(spec, phases, names, at=at, tasks=tasks)
    base_id = None if base is None else _full_commit(workspace, base)
    joined = tuple(each.id for each in tasks) if at == INTEGRATION else ()
    values = {
        TASK_VARIABLE: task,
        MEMBERS_VARIABLE: ','.join(joined) if joined else None,
        BASE_VARIABLE: base_id,
    }
    if not hook:
        selected = _filled(selected, at, values, [each.id for each in tasks])
    told = {
        check.name: {name: values[name] for name in GATE_VARIABLES}
        for check in selected
        if check.reads
    }
    for check in selected:
        refused = isolation_refusal(workspace, check)
        if refused is not None:
            raise IsolationRefusedError(
                f'check {check.name!r}: {refused.detail} — a gate-spec defect, not a '
                f"red; fix the check's asset, or drop independent"
            )
    record_advisories = () if recorder is None else recorder.open(workspace)
    with (
        _released_by_an_error(recorder),
        (turn or _no_turn)(spec.id, workspace) as granted,
    ):
        checks_by = deadline
        if deadline is not None and look_seconds is not None:
            checks_by = deadline - look_seconds
        gate_runner = runner or SubprocessGateRunner(
            spec.timeout_seconds,
            recorder,
            granted.check_env,
            isolation_class=SEAL,
            repeat_after_kill=spec.repeat_after_kill,
            rerun_red=True,
            deadline=checks_by,
            judge_env=told,
        )
        by = None if look_seconds is None else time.monotonic() + look_seconds
        head = head_commit(workspace, by=by)
        watch = TreeWatch(workspace, head, by=by) if tree_facts else None
        started_at = _utc_now()
        verdict = decide(gate_runner.run(workspace, selected))
        finished_at = _utc_now()
        if look_seconds is not None:
            by = time.monotonic() + look_seconds
            by = by if deadline is None else min(by, deadline)
        clean = None if watch is None else watch.clean(by=by)
    if recorder is not None:
        record_advisories += recorder.close()
    exit_code = EXIT_BLOCKED if verdict.blocking_red else EXIT_OK
    return GateOutcome(
        verdict=verdict,
        selected=selected,
        phases=phases,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        head=head,
        log_dir=None if recorder is None else recorder.log_dir,
        record_advisories=record_advisories,
        names=names,
        tree=None if watch is None else watch.tree,
        path_in_tree=None if watch is None else watch.path_in_tree,
        clean=clean,
        waited_s=granted.waited_s,
        slot_advisories=granted.advisories,
        at=at,
        task=task,
        members=joined,
        base=base_id,
    )


@dataclass(frozen=True)
class HostFacts:
    """What the host says about the shell a check runs under.

    ``windows`` is whether checks run under ``cmd.exe``; ``shell`` is the shell program the
    checks run through (``COMSPEC`` on Windows, ``/bin/sh`` elsewhere; ``None`` when Windows
    sets no ``COMSPEC``); ``bash`` is ``bash`` as the host PATH resolves it (``None`` when
    absent); ``lang``, ``lc_all`` and ``lc_ctype`` are ``LANG``, ``LC_ALL`` and ``LC_CTYPE``
    (``None`` when unset); ``platform`` is Python's name for the system (``sys.platform``).
    """

    windows: bool
    shell: str | None
    bash: str | None
    lang: str | None
    lc_all: str | None
    lc_ctype: str | None
    platform: str


def bash_on_own_paths(checks: Sequence[Check]) -> dict[str, str | None]:
    """What ``bash`` resolves to for each of *checks* whose file sets its ``PATH``, by name."""
    return {
        check.name: shutil.which('bash', path=path)
        for check in checks
        if (path := path_set_by_file(check)) is not None
    }


def host_facts() -> HostFacts:
    """Read the host once, for the envelope's ``environment`` and its shell advisories.

    The single place the gate envelope reads the host's own environment, so a test pins the
    whole host by replacing this one function; where a check sets its ``PATH``, ``bash`` is
    looked for there (:func:`bash_on_own_paths`).
    """
    windows = os.name == 'nt'
    return HostFacts(
        windows=windows,
        shell=os.environ.get('COMSPEC') if windows else '/bin/sh',
        bash=shutil.which('bash'),
        lang=os.environ.get('LANG'),
        lc_all=os.environ.get('LC_ALL'),
        lc_ctype=os.environ.get('LC_CTYPE'),
        platform=sys.platform,
    )


def gate_envelope(spec: GateSpec, workspace: Path, outcome: GateOutcome) -> dict[str, Any]:
    """The one result envelope both surfaces emit for a gate-only invocation.

    ``outcome`` keeps the run's vocabulary — ``completed`` for a green gate, ``blocked``
    for a blocking red — so a consumer already reading run envelopes learns no new
    words. ``partial`` is true exactly when the checks were selected by name
    (:attr:`GateOutcome.partial`); ``outcome``, ``ok`` and ``exit_code`` speak for the
    checks that ran. Every selected check appears (capped at ``_CHECK_CAP`` with the run envelope's
    ``truncated`` report shape) as :func:`~convoy.interface.gate_record.check_entry` shapes it: its
    verdict, the structured failure facts (``exit_code``, ``timed_out``, ``timeout_seconds``, the
    limit it had, and ``pin_failed``, true when a pinned file is why the command did not run; the
    ``class`` of a red, ``null`` on a green; ``killed_by`` and ``survivor``, what ended a command
    at a limit and whether a process outlived that, ``null`` for one that no limit ended;
    ``runs``, one object for each run of the command,
    ``[]`` when it did not run; and ``not_repeated``, why a repeat that was due did not run) and
    the prose ``detail`` a repair can be briefed with, and a record of what ran: ``command``
    (the check's ``run``), ``env_names`` (the sorted names the file set in its environment, never a
    value), ``duration_s`` (wall time in seconds; ``null`` for a command that did not run),
    ``output_tail`` (the labelled, bounded tails of its output, kept on a pass as on a red),
    ``output_truncated``
    (whether that tail leaves out any of it) and ``output_path`` (the file with all of it, ``null``
    when there is none). ``log_dir`` is the folder the run left and ``run_id`` its name,
    ``null`` for a run without one. The envelope itself records ``started_at`` and
    ``finished_at`` (ISO 8601, UTC, around the checks' execution) and ``head``, the workspace's
    ``HEAD`` commit sha at gate time (``null`` outside a
    git work tree or when git is absent): the commit the work stands on, not a claim that the
    working tree was clean, since a gate usually judges uncommitted work. ``clean`` says whether
    it was, before the first check and after the last, ``tree`` is the tree hash of ``head`` and
    ``path_in_tree`` the workspace's place in it; each is ``null`` when git could not say, and
    ``clean`` also when git was told not to look at some file.
    ``at`` is the judging point, ``task`` and ``members`` the tasks the caller named (``null``
    and ``[]`` for none) and ``base`` the full id of the commit it gave, ``null`` without one.
    ``not_applicable`` names the checks of the file that are judged at the other point, and
    ``left_out`` lists those of this point that this run did not select, both uncapped. Each check
    entry has its :func:`~convoy.core.coverage.definition`: what ``convoy verify`` reads, with
    those two lists.
    ``workspace`` is
    resolved so the envelope means the same thing outside the invoking shell. ``environment`` is
    ``{shell, bash, lang, lc_all, lc_ctype, platform}``, the shell the checks ran under and the
    ``bash``, ``LANG``, ``LC_ALL``, ``LC_CTYPE`` and system of the host (:func:`host_facts`), so a
    red that is a shell or a locale trap is recognisable from the envelope alone. These are the
    host's values:
    what the file sets for a check is in that check's ``env_names``.
    ``advisories`` is always present, empty when there is nothing to say — the same
    read-unconditionally guarantee every other convoy envelope gives — as located
    ``{kind, where, message}`` items: first the file's own of kind ``spec``, about names convoy
    does not read (``env`` under ``[series]`` among them) and, with ``phases_from``, about
    ``[[prs]]`` phases that differ only in case or end spaces (``GateSpec.advisories``); then
    :func:`~convoy.core.gate.shell_advisories` over the selected checks, of kind ``shell``;
    then those of kind ``record``: why a run has no folder, or which of its files are missing
    or incomplete; and last those about the machine's slots: of kind ``slot``, a wrong value in
    ``machine.toml``, that the machine has no folder for the slots of every account or why it is
    not used, or why the gate ran without a slot, and of kind ``spec``, a key of that file
    convoy does not read. ``waited_s`` is the seconds the gate waited for its slot, before
    ``started_at``: 0 when one was free, ``null`` when it ran without taking one.

    Two fields serve a caller that orchestrates its own repairs. ``repair_brief`` is the
    ready-to-append failing-checks section — :func:`convoy.core.gate.repair_brief`, the
    same text the run's own fix loop briefs a fix spawn with, and ``''`` on a green gate
    — so an external orchestrator appends it to its implementer's brief instead of
    reassembling one from the per-check fields. ``convoy_version`` names the engine that
    produced the envelope, so a stored verdict stays interpretable when the shape later
    grows.

    ``repair_brief`` is deliberately uncapped, unlike the neighbouring ``checks`` list:
    the list is a record, and a record can report what it dropped, while the brief is an
    instruction that covers every blocking red. A brief missing some of them would send a
    fix at part of the problem while reading as the whole of it. A gate wide enough for
    the size to matter has a spec problem the cap would only hide.
    """
    results = outcome.verdict.results
    passed = sum(1 for result in results if result.passed)
    listed = results[:_CHECK_CAP]
    host = host_facts()
    # Only Windows has the trap, so elsewhere nothing is looked for.
    own_bash = bash_on_own_paths(outcome.selected) if host.windows else {}
    # By name: a ``reads`` check of the selection has its command filled in.
    ran = {check.name for check in outcome.selected}
    return {
        'ok': outcome.exit_code == EXIT_OK,
        'outcome': 'blocked' if outcome.verdict.blocking_red else 'completed',
        'series_id': spec.id,
        'workspace': str(Path(workspace).resolve()),
        'phases': list(outcome.phases),
        'partial': outcome.partial,
        'at': outcome.at,
        'task': outcome.task,
        'members': list(outcome.members),
        'base': outcome.base,
        'checks': [check_entry(result) for result in listed],
        'blocking_red': outcome.verdict.blocking_red,
        'independent_red': outcome.verdict.independent_red,
        'repair_brief': repair_brief(outcome.verdict),
        'counts': {
            'total': len(spec.checks),
            'selected': len(results),
            'passed': passed,
            'failed': len(results) - passed,
        },
        'environment': {
            'shell': host.shell,
            'bash': host.bash,
            'lang': host.lang,
            'lc_all': host.lc_all,
            'lc_ctype': host.lc_ctype,
            'platform': host.platform,
        },
        'advisories': [
            asdict(advisory)
            for advisory in (
                *spec.advisories,
                *shell_advisories(
                    outcome.selected,
                    windows=host.windows,
                    bash=host.bash,
                    bash_on_own_path=own_bash,
                ),
                *outcome.record_advisories,
                *outcome.slot_advisories,
            )
        ],
        'started_at': outcome.started_at,
        'finished_at': outcome.finished_at,
        'waited_s': outcome.waited_s,
        'head': outcome.head,
        'tree': outcome.tree,
        'path_in_tree': outcome.path_in_tree,
        'clean': outcome.clean,
        'not_applicable': [
            check.name for check in spec.checks if not judged_there(check, outcome.at)
        ],
        'left_out': [
            {'name': check.name, 'blocking': check.blocking, 'phases': list(check.phases)}
            for check in spec.checks
            if judged_there(check, outcome.at) and check.name not in ran
        ],
        'log_dir': outcome.log_dir,
        'run_id': outcome.run_id,
        'truncated': {
            'any': len(results) > _CHECK_CAP,
            'checks': max(0, len(results) - _CHECK_CAP),
        },
        'exit_code': outcome.exit_code,
        'convoy_version': __version__,
    }


def gate_brief_envelope(outcome: GateOutcome) -> dict[str, Any]:
    """The compact envelope: ``ok``, ``outcome``, ``repair_brief``, ``partial``, ``classes``,
    ``convoy_version``.

    For a caller that must read the verdict inside a model turn and wants nothing else
    in it — what a repair decision needs, and no per-check list to skim past. ``classes`` gives
    the class of each blocking check that is not green, by its name.
    Agrees with :func:`gate_envelope` field for field; the full envelope remains the
    record.
    """
    return {
        'ok': outcome.exit_code == EXIT_OK,
        'outcome': 'blocked' if outcome.verdict.blocking_red else 'completed',
        'repair_brief': repair_brief(outcome.verdict),
        'partial': outcome.partial,
        'classes': {
            result.check.name: result.outcome_class
            for result in outcome.verdict.results
            if not result.passed and result.check.blocking
        },
        'convoy_version': __version__,
    }


def gate_usage_envelope(
    error: Exception,
    *,
    error_kind: str,
    series_id: str | None = None,
    log_dir: str | None = None,
) -> dict[str, Any]:
    """The could-not-answer envelope, shared by both surfaces (CLI ``--json`` and MCP).

    Mirrors the run surfaces' usage results and carries the two fields a consumer
    branches on unconditionally: ``exit_code`` (the documented ``3``, which would
    otherwise appear in prose only) and ``series_id`` when the spec loaded far enough
    to have one. ``log_dir`` is always there: the run's folder when an error ended a gate
    that had made one, whose finished checks are in it, else ``null``.
    """
    envelope: dict[str, Any] = {
        'ok': False,
        'outcome': 'usage',
        'error_kind': error_kind,
        'error': str(error),
        'exit_code': EXIT_USAGE,
        'log_dir': log_dir,
    }
    if series_id is not None:
        envelope['series_id'] = series_id
    return envelope
