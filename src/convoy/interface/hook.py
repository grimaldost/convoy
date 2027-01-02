"""``convoy hook`` — the gate as a Claude Code hook around subagent dispatch.

Two hook events, one gate, two legs:

- ``SubagentStop`` is the judge. When a subagent tries to finish, the hook runs the
  project's gate in the tree the spec governs. Green: exit 0, nothing said (but one
  stderr line, outside the model's context, when that tree is not the one the agent
  worked in). Blocking
  red: exit 2 with the repair brief on stderr, which Claude Code hands to the SUBAGENT as
  the reason it may not stop yet — the implementer repairs its own work, the same shape
  as a governed run's fix spawn — once: on the retry (``stop_hook_active``) a residual
  red lets the subagent stop and is recorded, and so does a gate that could not run. A
  subagent whose transcript shows only read-only tool use (a reader, a reviewer) is not
  gated; any tool the hook does not know is treated as a write.
- ``PostToolUse`` on ``Agent`` (or ``Task``) is the messenger, for synchronous dispatch.
  When the dispatch returns completed, the hook reuses the judge's verdict for that
  subagent from the log — same session, same agent, within the hour — or runs the gate
  when there is none, except for an agent the orchestrator dispatched with
  ``isolation: "worktree"``: with no judge record the tree this firing finds is the
  orchestrator's checkout, not the agent's worktree, so the messenger runs no gate, says on
  stderr (exit 0) that the agent was not judged, and logs ``skipped``. On a residual red it
  exits 2 with the brief on stderr, which Claude Code shows to the ORCHESTRATOR as feedback on
  the completed tool call — its cue to dispatch a fix subagent. When no blocking red is of
  class ``product``, neither leg asks for a fix: each names the reds, their classes and who
  acts. An asynchronous dispatch
  (the Agent tool's default when ``run_in_background`` is unset) returns before the subagent
  has done anything (``async_launched``); it is recorded and not gated here, and its
  subagent is still judged at its stop.

The vocabulary is the hook protocol's, not convoy's: exit 0 means nothing to say, exit
2 means stderr is feedback. Nothing enters a model's context on a green gate.

Which spec, which tree. The nearest ``.convoy/gate.toml`` above the event's ``cwd`` is
judged (then the session project's: ``$CONVOY_PROJECT_DIR``, else ``$CLAUDE_PROJECT_DIR``;
then a linked worktree's main checkout's), and an agent working in a linked git worktree is
judged in that worktree. A worktree that carries the
spec runs on its anchor's trust (``gate_service.trust_anchor``: the session
project, else git's main checkout) while its spec matches the anchor's trusted one. A
worktree with no spec of its own, or one whose copy cannot be vouched for (an anchor
trusted without a pin), is judged by the anchor's trusted spec, run in the worktree
(``gate_service.gated_tree``): the spec is read from where it was trusted, the checks see
the agent's edits. Either way the verdict is logged in the anchor, which outlives the
worktree and is where the orchestrator's messenger looks, and the default oracles dir is
the anchor's. A worktree spec that differs is refused loudly once and let through on the
retry, recorded. A worktree spec nothing trusted vouches for, under a trusted checkout
with no spec to judge it by, is not run: the firing says so on stderr (exit 0) and
leaves an ``untrusted`` line in that checkout's log. A tree that is no checkout of the
spec's repository (a separate repository nested in the project) is judged in the spec's
tree, and the verdict says so.

Three switches, all before anything executes. The presence of a project spec is the
per-project switch: with none found the hook exits 0 silently, so shipping it in the
plugin arms nothing until a project opts in. The operator's trust is the per-machine
switch: a spec in a project this machine has not trusted (``convoy gate --trust`` records
the root and the spec's hash; a harness sets ``CONVOY_TRUSTED_ROOTS``) is recorded in
this process's log record and not executed — and never written into that project. A spec
that changed since it was trusted is refused loudly (exit 2): the implementer edits the
tree the spec lives in, and a gate it can rewrite is no gate. A workspace a ``convoy
run`` is driving (its lock exists) is refused loudly too: the run's commit step stages
the whole tree. A gate that cannot run (an unreadable or invalid spec, a refused
invocation, a dead workspace) is exit 2 with a one-line reason — the loud answer,
because a hook that swallowed its own misconfiguration would look like a green gate. So is
any error nobody foresaw (:func:`_unforeseen`). On the retry each of them is a ``not_judged`` stop,
or a reason on stderr where no trusted spec says which log to write (:func:`_no_gate`).

The plugin does not start this process for the first two switches. Its handler runs
``hook_guard.py`` first, a standard-library script that exits 0 by itself when no spec is
found or the spec's project is not trusted, and delegates every other firing here with the
same stdin. Invoked directly, ``convoy hook`` still decides every case as described above.

Firings take turns, twice over. A firing that runs a gate first waits for a slot of the
machine, where one gate runs at a time unless its settings say otherwise
(``convoy.interface.gate_slot``), or takes none when its ``hook_waits_for_slot`` is false.
Then it takes the judge lock of the tree, always in that order: several subagents stopping at
once each fire the judge, and two suites running in one tree share its caches and build
output. It holds ``.convoy/judge.lock`` from just before the gate until its log line is
written; another waits up to :data:`JUDGE_WAIT_SECONDS`. A firing whose wait for either ends
runs no check and gives up loudly (exit 2, recorded as ``busy``, with ``waited_for`` saying
which). On the retry a wait that ends so again lets the subagent stop, recorded as
``not_judged``, as is a retry whose gate could not run for any other reason, and one whose
blocking reds are none of them ``product``: stops the judge lets through without a verdict, which
the messenger tells the orchestrator of. A queue of slots that cannot be used is no wait that
ended: the gate then runs without a slot.

A hook judges at ``attempt`` and has no base and no task to give, so a check judged at
``integration`` and one that declares ``reads`` are outside its scope: it lists them in the
line's ``left_out`` and judges the others (``gate_service.hook_selection``). When that leaves no
blocking check to run, it refuses nothing: it writes a ``not_judged`` line and lets the agent
stop, and the messenger says nothing of it.

The gate also asks git which tree it judges and whether that is clean, before its first check and
after its last, since its record is evidence for ``convoy verify`` only with both. All that is asked
in one of the two looks takes at most ``gate_service.LOOK_LIMIT_SECONDS``, the second also no longer
than until the deadline below. What git has not answered by then is ``null`` in the record, and no
verdict changes. With ``record = false`` git is asked for ``HEAD`` alone.

Both waits come out of one time plan. A firing may wait only for what the hook timeout leaves
after the margin, the two looks, the sum of the limits of every check of the file that a hook may
run (judged at ``attempt``, with no ``reads``), also when a marker scopes the gate, the time it
takes to end each of them when it passes its limit, and the time already spent
(:func:`time_to_spare`). Of
that the judge lock is left ``gate_service.JUDGE_MIN_WAIT_SECONDS``, or half when there is not
twice as much, and the slot gets the rest. So a gate at the full budget
(``gate_service.GATE_BUDGET_SECONDS``, which the scaffold fits and ``convoy validate`` warns past
for a gate-only file) with five checks waits about a minute and a half for a slot, and one whose
worst case fills the timeout takes only what is free at its first look. The checks and their repeats
draw on the same deadline, the timeout less the margin counted from the start of the firing: a plan
counts each check once, and a repeat starts only when it, the checks still to run and the second
look fit before the deadline, with the time to end each of them. The judge lock orders judges. It
does not make concurrent writers safe: subagents that edit one tree at the same time need a tree
each (a worktree per agent), because each gate judges whatever the others have half-written.

Attestation: one JSON line per firing is appended to ``.convoy/hook.log`` under the
project root, or a worktree's anchor (the scaffold gitignores it): the leg, the event, the
verdict, the hook's exit code, the subagent's id, type and dated model, the phases, the
retry flag, the per-check facts, the gate's wall-clock without the waits, the run folder the gate
left in the store of the account (``convoy.interface.verdict_store``), why it left none, the seconds
waited for a slot and what is wrong with the machine's settings, the spec's path and hash, the
workspace, the anchor, the agent's own tree and whether it was the one judged — so an
experiment counts firings from the log rather than from transcripts, and the messenger
finds the judge's verdict there. Each append holds ``.convoy/hook.log.lock``, so no two
lines interleave. Writing the log is best-effort and never changes the verdict. The judged agent
can put something else in the place of the log or of a lock, such as a pipe, which would keep
whoever opens it waiting: only a regular file is opened (``fs_probe.open_regular``).
"""

import hashlib
import json
import re
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from convoy import __version__
from convoy.core.advisory import Advisory
from convoy.core.gate import CAP, PRODUCT, SEAL, SILENT, GateUsageError, repair_brief, role_of
from convoy.core.spec import GateSpec, SpecError
from convoy.interface.fs_probe import open_regular, read_regular
from convoy.interface.gate_record import GateRecorder
from convoy.interface.gate_service import (
    HOOK_MARGIN_SECONDS,
    HOOK_TIMEOUT_SECONDS,
    JUDGE_MIN_WAIT_SECONDS,
    LOOK_LIMIT_SECONDS,
    GateOutcome,
    HomeUnknownError,
    find_gate_spec,
    gate_envelope,
    gate_root,
    gated_tree,
    git_layout,
    has_own_entry,
    hook_plan,
    hook_selection,
    judged_target,
    load_gate_spec_file,
    machine_slots,
    oracles_root_for,
    refusal_reason,
    run_gate,
    trust_hint,
    working_tree_of,
)
from convoy.interface.gate_slot import NoSlotError, Turn
from convoy.interface.proc import (
    TEXT_ENCODING,
    TEXT_ERRORS,
    kill_seconds,
)
from convoy.interface.streams import say
from convoy.interface.verdict_store import gate_recorder
from convoy.interface.workspace_lock import JudgeBusyError, judge_lock, lock_path

# The hook protocol's exit codes — not convoy's. 0: nothing to say; 2: stderr is feedback
# (to the subagent on SubagentStop, to the orchestrator on PostToolUse).
HOOK_EXIT_SILENT = 0
HOOK_EXIT_FEEDBACK = 2

# The dispatch tools the messenger leg gates: ``Agent``, and its pre-2.1.63 name ``Task``.
DISPATCH_TOOLS = frozenset({'Agent', 'Task'})

# Tools that leave the tree as they found it. Anything else — a built-in editor, Bash,
# an MCP tool the hook has never heard of, a nested dispatch — counts as a write: the
# judge gates what it cannot see, rather than waving it through.
READ_ONLY_TOOLS = frozenset(
    {
        'Read',
        'Grep',
        'Glob',
        'LS',
        'WebFetch',
        'WebSearch',
        'TodoWrite',
        'TodoRead',
        'AskUserQuestion',
        'ListMcpResourcesTool',
        'ReadMcpResourceTool',
    }
)

HOOK_LOG_RELPATH = Path('.convoy') / 'hook.log'

# The lock a firing holds, next to the log, while it gates the tree and writes its line.
JUDGE_LOCK_NAME = 'judge.lock'

# The longest a firing waits for another firing's gate in the same tree before it gives up
# loudly, and how often it looks. Read when a firing starts waiting, so a test can shorten
# them. What a given firing may wait is :func:`judge_wait_seconds` of its spare time.
JUDGE_WAIT_SECONDS = HOOK_TIMEOUT_SECONDS / 3
JUDGE_POLL_SECONDS = 1.0

# Every append holds ``hook.log.lock`` for the milliseconds it takes, so the line of a
# firing that gave up waiting is written whole beside the holder's.
_APPEND_WAIT_SECONDS = 10.0
_APPEND_POLL_SECONDS = 0.01

# How far back the messenger looks for the judge's verdict on the same subagent.
_REUSE_WINDOW_SECONDS = 3600

# ``[convoy-phase: core]`` in the subagent's brief scopes the gate to that PR's checks —
# the same selection ``convoy gate --phase core`` makes. Repeatable; tags union, and a blocking
# check, scoped to it or unscoped, must cover each (``gate_service.select_checks``).
_PHASE_MARKER = re.compile(r'\[convoy-phase:\s*([^\]]+)\]')


@dataclass(frozen=True)
class HookResult:
    """What the hook decided: the exit code, what to say on stderr, the log record and its log.

    *log_path* is where :func:`run_hook` appends the record; ``None`` when no tree was found
    to write it in.
    """

    exit_code: int
    stderr: str
    record: dict[str, Any] | None
    log_path: Path | None = None


@dataclass(frozen=True)
class JudgedTree:
    """What a firing judges by and where: the spec, the tree its checks run in, and the rest.

    *workspace* is the tree the checks run in: the spec's own tree, or the agent's worktree
    when a trusted spec from another checkout of the repository judges it
    (``gate_service.gated_tree``). *anchor* is the tree a linked worktree's trust came from
    (``gate_service.trust_anchor``), or the spec's tree when the checks run elsewhere: the
    verdict is logged there, because the worktree is deleted when its agent is done and
    the orchestrator's messenger looks there. *oracles_root* keys the default oracles dir.
    *lock* is the judge lock of *workspace*. *agent_tree* is the working tree the event's
    ``cwd`` lies in; *mismatch* says it is not the one judged. *fallback_from* is the
    nearest spec, when it was untrusted and an older discovery's spec was judged instead
    (``gate_service.fallback_gate``).
    """

    spec: Path
    workspace: Path
    oracles_root: Path
    log: Path
    lock: Path
    anchor: Path | None
    agent_tree: Path
    mismatch: bool
    fallback_from: Path | None = None


@dataclass(frozen=True)
class TranscriptFacts:
    """What the judge reads from a subagent transcript: its brief, its model, whether it wrote."""

    brief: str
    mutated: bool
    readable: bool
    model: str = ''


def parse_event(raw: bytes) -> dict[str, Any] | str:
    """The hook event object from stdin bytes, or the reason it is not one.

    Decoded as UTF-8 regardless of the locale: Claude Code writes the event as UTF-8, and
    a locale codec on a path with an accent would silently break discovery — the one
    failure a gate must not have, a green that never looked.
    """
    try:
        payload = json.loads(raw.decode(TEXT_ENCODING, errors=TEXT_ERRORS))
    except (ValueError, RecursionError) as exc:
        return f'stdin was not hook JSON: {exc}'
    if not isinstance(payload, dict):
        return 'stdin was not a hook event object'
    return payload


def parse_phase_markers(prompt: str) -> tuple[str, ...]:
    """The phase tags a brief carries, in order of first appearance, de-duplicated."""
    seen: list[str] = []
    for match in _PHASE_MARKER.finditer(prompt):
        for tag in match.group(1).split(','):
            cleaned = tag.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
    return tuple(seen)


def _text_of(content: Any) -> str:
    """A user turn's text, whether the transcript stores it as a string or as blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(block.get('text', ''))
            for block in content
            if isinstance(block, dict) and block.get('type') == 'text'
        ]
        return '\n'.join(part for part in parts if part)
    return ''


def read_transcript(path: Path) -> TranscriptFacts:
    """The brief (first user turn), the model, and whether the subagent used a writing tool.

    An unreadable transcript reads as ``mutated=True``: the judge gates what it cannot
    see, rather than waving it through.
    """
    brief = ''
    model = ''
    mutated = False
    try:
        with open(path, encoding=TEXT_ENCODING, errors=TEXT_ERRORS, opener=open_regular) as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError, RecursionError:
                    continue
                if not isinstance(entry, dict):
                    continue
                message = entry.get('message')
                if not isinstance(message, dict):
                    continue
                content = message.get('content')
                if entry.get('type') == 'user' and not brief:
                    brief = _text_of(content)
                elif entry.get('type') == 'assistant':
                    model = str(message.get('model') or model)
                    if isinstance(content, list):
                        for block in content:
                            if (
                                isinstance(block, dict)
                                and block.get('type') == 'tool_use'
                                and block.get('name') not in READ_ONLY_TOOLS
                            ):
                                mutated = True
    except OSError:
        return TranscriptFacts(brief='', mutated=True, readable=False)
    return TranscriptFacts(brief=brief, mutated=mutated, readable=True, model=model)


def _string(mapping: Any, key: str) -> str:
    value = mapping.get(key) if isinstance(mapping, Mapping) else None
    return value if isinstance(value, str) else ''


def _record(payload: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
    tool_input = payload.get('tool_input')
    tool_response = payload.get('tool_response')
    event = _string(payload, 'hook_event_name')
    return {
        'ts': datetime.now(UTC).isoformat(timespec='milliseconds'),
        'event': event,
        'leg': 'judge' if event == 'SubagentStop' else 'messenger',
        'tool_name': _string(payload, 'tool_name'),
        'tool_use_id': _string(payload, 'tool_use_id'),
        'session_id': _string(payload, 'session_id'),
        'agent_id': _string(tool_response, 'agentId') or _string(payload, 'agent_id'),
        'agent_type': _string(payload, 'agent_type') or _string(tool_response, 'agentType'),
        'model': _string(tool_response, 'resolvedModel') or _string(tool_input, 'model'),
        'stop_hook_active': bool(payload.get('stop_hook_active', False)),
        'cwd': _string(payload, 'cwd'),
        'convoy_version': __version__,
        **fields,
    }


def _finish(result: HookResult) -> HookResult:
    """Stamp the hook's own exit code onto the record, so the log says what was said."""
    if result.record is not None:
        result.record['exit_code'] = result.exit_code
    return result


def spec_sha256(spec_path: Path) -> str:
    try:
        return hashlib.sha256(read_regular(spec_path)).hexdigest()
    except OSError:
        return ''


def log_path_for(spec_path: Path, cwd: Path) -> Path:
    """The hook log of the tree *spec_path* governs — the workspace, never the spec's own dir."""
    return gate_root(spec_path, cwd) / HOOK_LOG_RELPATH


def _mismatch(cwd: Path, workspace: Path) -> bool:
    """Whether the gate runs in another working tree than the one the event's ``cwd`` is in.

    A subdirectory of the judged tree is the same tree; a worktree nested under it is not.
    Outside git, a ``cwd`` outside the workspace is a mismatch.
    """
    own, judged = working_tree_of(cwd), working_tree_of(workspace)
    if own is None or judged is None:
        return not Path(cwd).resolve().is_relative_to(Path(workspace).resolve())
    return own != judged


def _judged_line(spec: Any, workspace: Any) -> str:
    """The line that names the tree a verdict is about and the spec it was judged by."""
    return f'convoy gate: judged {workspace} against {spec}\n'


def _notice(tree: JudgedTree) -> str:
    """What a verdict says about the tree it judged, when that is not the agent's own ('' else).

    Said on a green too: a red that exists only in the agent's tree passes unseen when the
    gate ran in another one, and this line is the trace of that.
    """
    lines = ''
    if tree.fallback_from is not None:
        lines += (
            f'convoy gate: the nearest gate spec {tree.fallback_from} is not vouched for by a '
            f'trusted spec, so the gate ran in {tree.workspace} with {tree.spec} instead\n'
        )
    if tree.mismatch:
        lines += (
            _judged_line(tree.spec, tree.workspace).rstrip('\n')
            + f' — not {tree.agent_tree}, the tree this agent worked in; a red only there '
            f'was not judged\n'
        )
    return lines


def judge_lock_path(spec_path: Path, cwd: Path) -> Path:
    """The judge lock of the tree *spec_path* governs: beside its hook log, in ``.convoy/``.

    Not under ``.git``: a tree the hook gates need not be a repository, and in a git
    worktree ``.git`` is a file. A scaffolded ``.convoy/.gitignore`` ignores the lock; in
    a project scaffolded before it did, the file shows as untracked while a gate runs.
    """
    return log_path_for(spec_path, cwd).parent / JUDGE_LOCK_NAME


def visiting_lock_path(log: Path, workspace: Path) -> Path:
    """The judge lock of *workspace* when its checks come from another tree's spec.

    Kept beside that tree's log, where the scaffold's ``judge.lock*`` ignore covers it, and
    named after *workspace*: the agent's worktree gets no file, and two worktrees, or a
    worktree and the project, never wait for each other here. The slots of the machine they share.
    """
    key = hashlib.sha256(str(Path(workspace).resolve()).encode('utf-8')).hexdigest()[:16]
    return log.parent / f'{JUDGE_LOCK_NAME}.{key}'


def time_to_spare(worst_case: float, checks: int, spent: float = 0.0) -> float:
    """How long a firing may wait in all, given the *worst_case* and the number of *checks*.

    Both are of the checks of its file that a hook may run (``gate_service.hook_plan``).

    The waits and the gate run one after the other under one hook timeout, and Claude Code
    kills a hook that outlasts it without a word. So this is what the timeout leaves after
    ``HOOK_MARGIN_SECONDS``, ``LOOK_LIMIT_SECONDS`` for what git is asked before the checks and
    again for what it is asked after them, the *worst_case* (the sum of the checks' limits), the
    kill limit and the drain time once for each check, since every one of them may pass its limit,
    and the seconds already *spent*. Zero when nothing is left.
    """
    if worst_case >= HOOK_TIMEOUT_SECONDS:
        return 0.0
    own = HOOK_MARGIN_SECONDS + 2 * LOOK_LIMIT_SECONDS
    return max(0.0, HOOK_TIMEOUT_SECONDS - own - worst_case - kill_seconds(checks) - spent)


def slot_wait_seconds(spare: float) -> float:
    """How much of the *spare* time a firing may wait for a slot of the machine.

    It keeps ``JUDGE_MIN_WAIT_SECONDS`` for the judge lock, which comes after, or half when
    there is not twice as much. The machine's settings may make the wait shorter, not longer.
    """
    return spare - min(JUDGE_MIN_WAIT_SECONDS, spare / 2)


def judge_wait_seconds(spare: float) -> float:
    """How much of the *spare* time a firing may then wait for the judge lock."""
    return min(JUDGE_WAIT_SECONDS, spare)


class Waits(Protocol):
    """What a firing waits for just before its gate runs, in the order of the methods."""

    def slot(self, spec: GateSpec, workspace: Path) -> AbstractContextManager[Turn]:
        """A slot of the machine, held while the gate runs; ``NoSlotError`` when none came free."""
        ...

    def judge(self, spec: GateSpec, lock: Path) -> None:
        """The judge lock at *lock*; ``JudgeBusyError`` when another firing keeps it."""
        ...

    def deadline(self) -> float | None:
        """The ``time.monotonic()`` by which the firing has to end; ``None`` for no limit."""
        ...


class _NoWaits:
    """For :func:`decide` alone, which takes neither and has no deadline."""

    def slot(self, spec: GateSpec, workspace: Path) -> AbstractContextManager[Turn]:
        return nullcontext(Turn())

    def judge(self, spec: GateSpec, lock: Path) -> None:
        return None

    def deadline(self) -> float | None:
        return None


class _FiringWaits:
    """Both waits of one firing, inside one time plan that began when it did.

    The judge lock stays in *held*, which :func:`run_hook` closes once the log line is written.
    """

    def __init__(self, env: Mapping[str, str], held: ExitStack) -> None:
        self._env = env
        self._held = held
        self._began = time.monotonic()

    def deadline(self) -> float:
        return self._began + HOOK_TIMEOUT_SECONDS - HOOK_MARGIN_SECONDS

    def _spare(self, spec: GateSpec) -> float:
        spent = time.monotonic() - self._began
        planned = hook_plan(spec)
        return time_to_spare(planned.worst_case_seconds, len(planned.checks), spent)

    def slot(self, spec: GateSpec, workspace: Path) -> AbstractContextManager[Turn]:
        longest = slot_wait_seconds(self._spare(spec))
        slots = machine_slots(self._env, hook=True)
        return slots.turn(spec.id, workspace, longest=longest, only_with_a_slot=True)

    def judge(self, spec: GateSpec, lock: Path) -> None:
        self._held.enter_context(
            judge_lock(
                lock,
                wait_seconds=judge_wait_seconds(self._spare(spec)),
                poll_seconds=JUDGE_POLL_SECONDS,
            )
        )


_NO_WAITS = _NoWaits()


def latest_stop_record(
    log_path: Path, agent_id: str, session_id: str = ''
) -> dict[str, Any] | None:
    """The judge's most recent verdict for *agent_id* in *session_id*, if the log has a fresh one.

    Keyed on the session as well as the agent: a ``hook.log`` is in-tree state, and a
    committed one cannot know the session id Claude Code assigned this run.
    """
    if not agent_id:
        return None
    try:
        with open(
            log_path, encoding=TEXT_ENCODING, errors=TEXT_ERRORS, opener=open_regular
        ) as handle:
            # Not ``splitlines``, which also ends a line at characters that a JSON text may hold.
            lines = handle.read().split('\n')
    except OSError:
        return None
    latest: dict[str, Any] | None = None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError, RecursionError:
            continue
        if (
            isinstance(entry, dict)
            and entry.get('event') == 'SubagentStop'
            and entry.get('agent_id') == agent_id
            and entry.get('session_id') == session_id
            and entry.get('outcome')
            in ('completed', 'blocked', 'not_judged', 'skipped', 'spec_changed')
        ):
            latest = entry
    if latest is None:
        return None
    try:
        stamped = datetime.fromisoformat(str(latest.get('ts')))
        if stamped.tzinfo is None:
            return None
        age = datetime.now(UTC) - stamped
    except TypeError, ValueError:
        return None
    return latest if age.total_seconds() <= _REUSE_WINDOW_SECONDS else None


def _gate(
    payload: Mapping[str, Any],
    tree: JudgedTree,
    phases: tuple[str, ...],
    env: Mapping[str, str],
    waits: Waits,
) -> tuple[GateOutcome, int, GateSpec] | HookResult:
    """Run the gate: the outcome, its wall-clock and the spec, or the loud result.

    The waits come after every refusal of the gate. Its wall-clock begins once both are over, and
    is 0 for a gate that did not come that far.
    A slot or a judge lock that another gate still holds when the wait runs out is answered like
    a gate that could not run, but recorded as ``busy``, not ``usage``: nothing is wrong with the
    spec or the tree (:func:`_busy`). A gate that a hook's scope leaves with no
    blocking check runs nothing and waits for nothing (:func:`_nothing_to_judge`).

    The gate records in the store of the account like any other, and says nothing of it: the line of
    the log names the folder. An account's file that cannot be used is a file that does not load.
    """
    spec_path, workspace = tree.spec, tree.workspace
    started: float | None = None
    granted = Turn()
    recorder: GateRecorder | None = None

    def gate_ms() -> int:
        return 0 if started is None else round((time.monotonic() - started) * 1000)

    try:
        # Loaded before the waits: how long a firing may wait depends on the checks of the file.
        spec = load_gate_spec_file(spec_path, env, root=tree.oracles_root)
        recorder = gate_recorder(env)
        selected, left = hook_selection(spec, phases)
        if not selected:
            return _nothing_to_judge(payload, spec, phases, left)

        @contextmanager
        def turn(_series_id: str, judged: Path) -> Generator[Turn]:
            nonlocal started, granted
            with waits.slot(spec, judged) as granted:
                waits.judge(spec, tree.lock)
                started = time.monotonic()
                yield granted

        outcome = run_gate(
            spec,
            workspace,
            phases,
            hook=True,
            recorder=recorder,
            # They tie a record to a tree, so they are not asked for where there is none.
            tree_facts=recorder.records,
            turn=turn,
            deadline=waits.deadline(),
            look_seconds=LOOK_LIMIT_SECONDS,
        )
    except (OSError, UnicodeDecodeError, SpecError, GateUsageError) as exc:
        return _could_not_run(payload, spec_path, phases, exc, gate_ms(), granted, recorder)
    except NoSlotError as exc:
        granted = Turn(advisories=exc.advisories)
        answer = _could_not_run(payload, spec_path, phases, exc, gate_ms(), granted, recorder)
        return _busy(answer, spec, 'slot', 'no slot of the machine came free')
    except JudgeBusyError as exc:
        answer = _could_not_run(payload, spec_path, phases, exc, gate_ms(), granted, recorder)
        return _busy(answer, spec, 'tree', 'another firing held the judge lock of the tree')
    if lost := recorder.write_envelope(gate_envelope(spec, workspace, outcome)):
        outcome = replace(outcome, record_advisories=(*outcome.record_advisories, *lost))
    return outcome, gate_ms(), spec


def _busy(answer: HookResult, spec: GateSpec, waited_for: str, why: str) -> HookResult:
    """*answer*, that of a firing whose wait ended, so that none of its checks ran.

    *waited_for* is what it did not get, ``slot`` or ``tree``.
    """
    if answer.record is not None:
        answer.record.update(
            outcome='busy',
            waited_for=waited_for,
            left_out=[{'name': check.name, 'reason': why} for check in spec.checks],
        )
    return answer


def _nothing_to_judge(
    payload: Mapping[str, Any],
    spec: GateSpec,
    phases: tuple[str, ...],
    left: Sequence[tuple[str, str]],
) -> HookResult:
    """The answer of a firing that a hook's scope leaves with no blocking check.

    Nothing is refused and the agent may stop: a ``not_judged`` line says which checks were left
    out, and ``nothing_left`` tells it from a stop that was not judged for another reason.
    """
    return HookResult(
        HOOK_EXIT_SILENT,
        '',
        _record(
            payload,
            outcome='not_judged',
            reason='nothing was left to judge: a hook runs no blocking check of this gate',
            nothing_left=True,
            series_id=spec.id,
            phases=list(phases),
            counts={'selected': 0, 'passed': 0, 'failed': 0},
            checks=[],
            left_out=_left_out(left),
            gate_ms=0,
            **_gate_fields(None, None, ()),
        ),
    )


def _left_out(left: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """What a log line says of each check the hook did not run."""
    return [{'name': name, 'reason': reason} for name, reason in left]


def _could_not_run(
    payload: Mapping[str, Any],
    spec_path: Path,
    phases: tuple[str, ...],
    exc: Exception,
    gate_ms: int,
    granted: Turn,
    recorder: GateRecorder | None,
) -> HookResult:
    return HookResult(
        HOOK_EXIT_FEEDBACK,
        f'convoy hook: the gate could not run ({spec_path}): {exc}\n',
        _record(
            payload,
            outcome='usage',
            error=str(exc),
            phases=list(phases),
            gate_ms=gate_ms,
            **_gate_fields(
                None if recorder is None else recorder.log_dir,
                granted.waited_s,
                granted.advisories,
            ),
        ),
    )


def _gate_fields(
    log_dir: str | None, waited_s: float | None, advisories: Sequence[Advisory]
) -> dict[str, Any]:
    """What a log line says of the record and of the slot: the only place where the hook does."""
    return {
        'log_dir': log_dir,
        'run_id': None if log_dir is None else Path(log_dir).name,
        'waited_s': waited_s,
        'advisories': [asdict(advisory) for advisory in advisories],
    }


def _verdict_record(
    payload: Mapping[str, Any],
    outcome: GateOutcome,
    phases: tuple[str, ...],
    gate_ms: int,
    spec: GateSpec,
) -> dict[str, Any]:
    verdict = outcome.verdict
    results = verdict.results
    passed = sum(1 for result in results if result.passed)
    # Each of these keys is said of every check that ran or of none: a firing whose checks pin
    # no file, set no variable and pass no limit keeps the line it always had. Of a variable the
    # name alone, never the value.
    pinned = any(result.check.pins for result in results)
    sets_env = any(result.check.env for result in results)
    ended = any(result.outcome_class in (CAP, SILENT) for result in results)
    return _record(
        payload,
        outcome='blocked' if verdict.blocking_red else 'completed',
        series_id=spec.id,
        phases=list(phases),
        blocking_red=verdict.blocking_red,
        independent_red=verdict.independent_red,
        counts={'selected': len(results), 'passed': passed, 'failed': len(results) - passed},
        checks=[
            {
                'name': result.check.name,
                'passed': result.passed,
                'blocking': result.check.blocking,
                'independent': result.check.independent,
                'exit_code': result.exit_code,
                'timed_out': result.timed_out,
                'class': result.outcome_class,
                **({'killed_by': result.killed_by, 'survivor': result.survivor} if ended else {}),
                **({'pin_failed': result.pin_failed} if pinned else {}),
                'detail': result.detail,
                **({'env_names': sorted(result.check.env)} if sets_env else {}),
            }
            for result in results
        ],
        left_out=_left_out(hook_selection(spec, phases)[1]),
        repair_brief=repair_brief(verdict),
        gate_ms=gate_ms,
        **_gate_fields(
            outcome.log_dir,
            outcome.waited_s,
            (*outcome.record_advisories, *outcome.slot_advisories),
        ),
    )


def _blocking_reds(record: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """The name and class of each blocking red of a verdict's *record*.

    The record may be a line read back from the log, so nothing in it is taken for granted.
    """
    checks = record.get('checks')
    reds: list[tuple[str, str | None]] = []
    for entry in checks if isinstance(checks, list) else []:
        if not isinstance(entry, dict) or not entry.get('blocking') or entry.get('passed'):
            continue
        # A line written before reds had a class says only whether a pin failed.
        outcome_class = entry.get('class', SEAL if entry.get('pin_failed') is True else PRODUCT)
        reds.append(
            (str(entry.get('name')), outcome_class if isinstance(outcome_class, str) else None)
        )
    return reds


def _none_is_product(record: Mapping[str, Any]) -> bool:
    """Whether the verdict has blocking reds and none of them is the implementer's to repair."""
    reds = _blocking_reds(record)
    return bool(reds) and all(outcome_class != PRODUCT for _, outcome_class in reds)


def _who_acts(record: Mapping[str, Any]) -> str:
    """Each blocking red of *record* with its class and the role that acts on it."""
    return ', '.join(
        f'{name!r} is {outcome_class or "of no class"}, for the {role_of(outcome_class)}'
        for name, outcome_class in _blocking_reds(record)
    )


def _still_could_not_run(why: str) -> str:
    """The ``reason`` of a stop let through because no gate could run at the retry either."""
    return f'the gate could not run on the retry: {why}; the subagent stops ungated'


def _decide_stop(
    payload: Mapping[str, Any],
    tree: JudgedTree,
    env: Mapping[str, str],
    waits: Waits,
) -> HookResult:
    """The judge: gate the subagent's work as it tries to stop."""
    transcript = _string(payload, 'agent_transcript_path')
    facts = (
        read_transcript(Path(transcript))
        if transcript
        else TranscriptFacts(brief='', mutated=True, readable=False)
    )
    if facts.readable and not facts.mutated:
        return HookResult(
            HOOK_EXIT_SILENT,
            '',
            _record(
                payload,
                outcome='skipped',
                reason='read-only subagent: no writing tool use',
                model=facts.model,
            ),
        )
    retry = bool(payload.get('stop_hook_active'))
    phases = parse_phase_markers(facts.brief)
    gated = _gate(payload, tree, phases, env, waits)
    if isinstance(gated, HookResult):
        if gated.record is not None and gated.record.get('nothing_left'):
            gated.record['model'] = gated.record['model'] or facts.model
            return gated
        if retry:
            # The gate could not run on the retry either; the subagent cannot act on
            # that (it cannot edit its brief or the spec, or free another gate's slot or lock),
            # so it may stop. Recorded as a stop that was not judged, whatever kept the gate: it
            # carries no verdict, and the messenger tells the orchestrator of it.
            record = dict(gated.record or {})
            still = _still_could_not_run(str(record.get('error')))
            if record.get('outcome') == 'busy':
                still = 'judge lock still held on the retry; the subagent stops ungated'
                if record.get('waited_for') == 'slot':
                    still = (
                        f'no slot of the machine on the retry either: {record.get("error")}; '
                        'the subagent stops ungated'
                    )
            record.update(outcome='not_judged', reason=still)
            return HookResult(HOOK_EXIT_SILENT, '', record)
        if (gated.record or {}).get('outcome') == 'busy':
            # Waiting is all the subagent can do about another gate, and its next stop is the
            # retry: it gates again, or stops ungated if what it waits for is still held.
            return replace(gated, stderr=gated.stderr.rstrip('\n') + '; stopping again retries\n')
        return gated
    outcome, gate_ms, spec = gated
    record = _verdict_record(payload, outcome, phases, gate_ms, spec)
    record['model'] = record['model'] or facts.model
    if not outcome.verdict.blocking_red:
        return HookResult(HOOK_EXIT_SILENT, _notice(tree), record)
    others_alone = _none_is_product(record)
    if retry:
        record['blocked_stop'] = False
        if others_alone:
            # Still nothing the subagent can do, so it stops, with no verdict on its work.
            record['outcome'] = 'not_judged'
            record['reason'] = f"no red is the work's: {_who_acts(record)}"
        else:
            # One repair round is the bound: on the retry a residual red is recorded and the
            # subagent may stop, so a red it cannot fix never holds it forever.
            record['reason'] = 'red on the retry; the subagent may stop'
        return HookResult(HOOK_EXIT_SILENT, _notice(tree), record)
    record['blocked_stop'] = True
    scope = f' (phase {", ".join(phases)})' if phases else ''
    asked = (
        f"none of this is the implementer's to change: {_who_acts(record)}. The brief below "
        'says what, if anything, is yours to do before finishing'
        if others_alone
        else "your work fails the project's gate. Repair it before finishing"
    )
    header = f'convoy gate: BLOCKED{scope} — {asked}; the gate re-runs when you stop again.\n'
    return HookResult(
        HOOK_EXIT_FEEDBACK,
        header
        + _judged_line(tree.spec, tree.workspace)
        + (_notice(replace(tree, mismatch=False)))
        + repair_brief(outcome.verdict),
        record,
    )


def _orchestrator_header(agent_id: str, phases: tuple[str, ...], verdict: Mapping[str, Any]) -> str:
    who = f'subagent {agent_id}' if agent_id else 'the subagent'
    scope = f' (phase {", ".join(phases)})' if phases else ''
    if _none_is_product(verdict):
        return (
            f"convoy gate: BLOCKED after {who}{scope} — none of this is a subagent's to "
            f'change: {_who_acts(verdict)}. The brief below says who acts.\n'
        )
    return (
        f'convoy gate: BLOCKED after {who}{scope} — dispatch a fix subagent with the brief '
        f'below; the gate re-runs when it returns.\n'
    )


def _decide_dispatch(
    payload: Mapping[str, Any],
    tree: JudgedTree,
    env: Mapping[str, str],
    waits: Waits,
) -> HookResult:
    """The messenger: after a synchronous dispatch returns, tell the orchestrator of a red."""
    tool_response = payload.get('tool_response')
    status = _string(tool_response, 'status')
    if status and status != 'completed':
        # An asynchronous dispatch returns before the subagent has done anything; a failed
        # one produced nothing to gate. Recorded, so the log shows the dispatch happened.
        return HookResult(
            HOOK_EXIT_SILENT,
            '',
            _record(payload, outcome='skipped', reason=f'dispatch status {status!r}'),
        )
    agent_id = _string(tool_response, 'agentId')
    # A worktree agent's judge logs in the worktree's anchor, the tree this firing found:
    # its verdict is reused here rather than a second gate run in this tree.
    judged = latest_stop_record(tree.log, agent_id, _string(payload, 'session_id'))
    if judged is not None:
        phases = tuple(str(tag) for tag in judged.get('phases') or ())
        brief = str(judged.get('repair_brief') or '')
        record = _record(
            payload,
            outcome=str(judged['outcome']),
            phases=list(phases),
            reused_from=judged.get('ts'),
            counts=judged.get('counts'),
            checks=judged.get('checks'),
            repair_brief=brief,
            judged_workspace=judged.get('workspace'),
            judged_spec=judged.get('spec'),
            judged_tree_mismatch=judged.get('tree_mismatch'),
        )
        # With the folder in which the judge's gate recorded.
        for key in ('left_out', 'log_dir', 'run_id'):
            if key in judged:
                record[key] = judged[key]
        line = _judged_line(judged.get('spec'), judged.get('workspace'))
        if judged['outcome'] == 'not_judged' and judged.get('nothing_left'):
            # Nothing of the agent's work was due a verdict here, so there is nothing to tell.
            record.update(reason=judged.get('reason'), nothing_left=True)
            return HookResult(HOOK_EXIT_SILENT, '', record)
        if judged['outcome'] == 'not_judged':
            record['reason'] = judged.get('reason')
            if 'waited_for' in judged:
                record['waited_for'] = judged['waited_for']
            who = f'subagent {agent_id}' if agent_id else 'the subagent'
            return HookResult(
                HOOK_EXIT_FEEDBACK,
                f'convoy gate: {who} was not judged — {judged.get("reason") or ""}\n{line}{brief}',
                record,
            )
        if judged['outcome'] == 'spec_changed':
            record['reason'] = judged.get('reason')
            who = f'subagent {agent_id}' if agent_id else 'the subagent'
            return HookResult(
                HOOK_EXIT_FEEDBACK,
                f'convoy gate: REFUSED for {who} — its work was not judged.\n'
                f'{judged.get("reason") or ""}\n',
                record,
            )
        if judged['outcome'] != 'blocked':
            notice = line if judged.get('tree_mismatch') else ''
            return HookResult(HOOK_EXIT_SILENT, notice, record)
        return HookResult(
            HOOK_EXIT_FEEDBACK,
            _orchestrator_header(agent_id, phases, record) + line + brief,
            record,
        )
    if _string(payload.get('tool_input'), 'isolation') == 'worktree':
        # The agent worked in a worktree of its own and the judge left no record of it, so the
        # only tree this firing can run the gate in is the orchestrator's checkout: a green
        # there says nothing about the agent's work. Said once, not gated.
        who = f'subagent {agent_id}' if agent_id else 'the subagent'
        return HookResult(
            HOOK_EXIT_SILENT,
            f'convoy gate: {who} was not judged — it was worktree-isolated and the judge '
            f'left no record, and this tree is not its worktree.\n',
            _record(
                payload,
                outcome='skipped',
                reason='worktree-isolated dispatch with no judge record: not gated in this tree',
            ),
        )
    phases = parse_phase_markers(_string(payload.get('tool_input'), 'prompt'))
    gated = _gate(payload, tree, phases, env, waits)
    if isinstance(gated, HookResult):
        return gated
    outcome, gate_ms, spec = gated
    record = _verdict_record(payload, outcome, phases, gate_ms, spec)
    if not outcome.verdict.blocking_red:
        return HookResult(HOOK_EXIT_SILENT, _notice(tree), record)
    return HookResult(
        HOOK_EXIT_FEEDBACK,
        _orchestrator_header(agent_id, phases, record)
        + _judged_line(tree.spec, tree.workspace)
        + _notice(replace(tree, mismatch=False))
        + repair_brief(outcome.verdict),
        record,
    )


@dataclass
class _Found:
    """What a firing knows so far: where its line goes, and what the line says of the trees.

    The log is known as soon as the spec is trusted. Until then there is none: an untrusted
    project is not to be written into.
    """

    log: Path | None = None
    stamp: dict[str, Any] = field(default_factory=dict)


def _no_gate(payload: Mapping[str, Any], found: _Found, why: str) -> HookResult:
    """The answer of a firing that ended before its gate, by *why* and with what it had *found*.

    The first stop is refused. On the retry the agent may stop, recorded as ``not_judged``, which
    the messenger tells the orchestrator of, so what comes back at every stop holds no agent for
    ever. Where there is no log to record it in, stderr has the reason.
    """
    retry = _string(payload, 'hook_event_name') == 'SubagentStop' and bool(
        payload.get('stop_hook_active')
    )
    if retry:
        reason = _still_could_not_run(why)
        record = _record(payload, outcome='not_judged', reason=reason, error=why, **found.stamp)
        said = '' if found.log is not None else f'convoy hook: {reason}\n'
        return _finish(HookResult(HOOK_EXIT_SILENT, said, record, found.log))
    where = f' ({found.stamp["spec"]})' if 'spec' in found.stamp else ''
    return _finish(
        HookResult(
            HOOK_EXIT_FEEDBACK,
            f'convoy hook: the gate could not run{where}: {why}\n',
            _record(payload, outcome='usage', error=why, **found.stamp),
            found.log,
        )
    )


def _unforeseen(payload: Mapping[str, Any], found: _Found, exc: Exception) -> HookResult:
    """The answer to an exception nobody foresaw: a gate that could not run.

    The one place for them. Left to itself such an exception ends the hook with exit 1, which
    Claude Code does not read as a refusal, so the agent would stop unjudged and nobody hear of
    it.
    """
    return _no_gate(payload, found, f'{type(exc).__name__}: {exc}')


def decide(
    payload: Mapping[str, Any], env: Mapping[str, str], waits: Waits = _NO_WAITS
) -> HookResult:
    """The hook's whole decision, given the parsed event and the environment (no I/O on stdio).

    Runs the gate — check commands execute in the tree the spec governs — and appends
    nothing; :func:`run_hook` owns the streams, the log and the two waits. *waits* is asked
    just before a gate runs, so nothing that answers without running one (a read-only
    subagent, a reused verdict, a refusal) waits. Never raises: whatever goes wrong is answered
    as a gate that could not run (:func:`_unforeseen`).
    """
    found = _Found()
    try:
        return _decide(payload, env, waits, found)
    except Exception as exc:
        return _unforeseen(payload, found, exc)


def _decide(
    payload: Mapping[str, Any], env: Mapping[str, str], waits: Waits, found: _Found
) -> HookResult:
    """:func:`decide` but for an exception; *found* gets what :func:`_no_gate` needs."""
    event = _string(payload, 'hook_event_name')
    if event == 'PostToolUse':
        if _string(payload, 'tool_name') not in DISPATCH_TOOLS:
            return HookResult(HOOK_EXIT_SILENT, '', None)
    elif event != 'SubagentStop':
        return HookResult(HOOK_EXIT_SILENT, '', None)

    cwd = Path(_string(payload, 'cwd') or '.')
    try:
        spec_path = find_gate_spec(cwd, env)
    except SpecError as exc:
        # $CONVOY_GATE_SPEC names a file that is not there, or $CONVOY_PROJECT_DIR no
        # folder: the launcher asked for a gate it cannot get, which must not read as a
        # green one.
        return _finish(
            HookResult(
                HOOK_EXIT_FEEDBACK,
                f'convoy hook: {exc}\n',
                _record(payload, outcome='usage', error=str(exc)),
            )
        )
    if spec_path is None:
        return HookResult(HOOK_EXIT_SILENT, '', None)

    try:
        # When the nearest spec is not vouched for and the tree discovery judged before
        # CONV-B75 is trusted, that tree is judged, and the verdict says so, rather than a
        # tree that was gated going silent (gate_service.fallback_gate).
        target = judged_target(spec_path, cwd, env)
        if target.decision.status != 'untrusted':
            found.log = (target.decision.anchor or target.workspace) / HOOK_LOG_RELPATH
            found.stamp = _stamp(target.spec, target.workspace)
        trust_advice = refusal_reason(target, env)
    except HomeUnknownError as exc:
        # Unlike a trust list that cannot be read, which trusts nothing: the list is not found, so
        # this may be an armed project, and its gate must not go missing without a word.
        found.stamp = found.stamp or _stamp(spec_path, gate_root(spec_path, cwd))
        return _no_gate(payload, found, str(exc))
    except SpecError as exc:
        workspace = gate_root(spec_path, cwd)
        return _finish(
            HookResult(
                HOOK_EXIT_SILENT,
                '',
                _record(
                    payload, outcome='untrusted', reason=str(exc), **_stamp(spec_path, workspace)
                ),
            )
        )
    spec_path, home, decision = target.spec, target.workspace, target.decision
    agent_tree = working_tree_of(cwd) or cwd.resolve()
    # A trusted spec from another checkout of the repository runs in the agent's worktree,
    # the tree that holds its edits; the spec's own tree keeps the log and the oracles.
    moved = gated_tree(target, agent_tree)
    visiting = moved != Path(home).resolve()
    workspace = moved if visiting else home
    log = (decision.anchor or home) / HOOK_LOG_RELPATH
    tree = JudgedTree(
        spec=spec_path,
        workspace=workspace,
        oracles_root=oracles_root_for(home, env),
        log=log,
        lock=visiting_lock_path(log, workspace) if visiting else judge_lock_path(spec_path, home),
        anchor=decision.anchor or (Path(home).resolve() if visiting else None),
        agent_tree=agent_tree,
        mismatch=_mismatch(cwd, workspace),
        fallback_from=target.fallback_from,
    )
    stamp = {
        **_stamp(spec_path, workspace),
        'anchor': str(tree.anchor) if tree.anchor is not None else None,
        'agent_tree': str(tree.agent_tree),
        'tree_mismatch': tree.mismatch,
    }
    if tree.fallback_from is not None:
        stamp['fallback_from'] = str(tree.fallback_from)

    def finish(result: HookResult) -> HookResult:
        return _finish(replace(result, log_path=tree.log))

    if decision.status == 'untrusted':
        record = _record(payload, outcome='untrusted', reason=trust_advice, **stamp)
        if decision.anchor is not None and has_own_entry(decision.anchor, env):
            # The checkout the worktree is made from is trusted, but nothing it holds vouches
            # for the worktree's spec, and it has no spec to judge the worktree by instead.
            # The operator opted that checkout in, so the unjudged agent leaves a trace there.
            message = (
                f'convoy gate: {tree.agent_tree} was not judged — its gate spec {spec_path} is '
                f'not vouched for, and {decision.anchor}, the trusted checkout it is made from, '
                f'has no gate spec to judge it by; {trust_hint(home, env)}'
            )
            record['reason'] = message
            return finish(HookResult(HOOK_EXIT_SILENT, message + '\n', record))
        return _finish(HookResult(HOOK_EXIT_SILENT, '', record))
    found.stamp = stamp
    agent_in_worktree = tree.mismatch and _is_linked_worktree(tree.agent_tree)
    if decision.status == 'changed' and agent_in_worktree:
        # Reached through the fallback: the agent works in a worktree, and the tree judged
        # for it has a spec edited since it was trusted. The operator's to settle.
        return finish(
            _refuse_for_operator(
                payload,
                event,
                f'convoy hook: for the operator — {trust_advice}. The agent working in '
                f'{tree.agent_tree} was not judged. Nothing here is for the subagent to repair.',
                stamp,
            )
        )
    if decision.status == 'changed':
        message = f'convoy hook: {trust_advice}'
        return finish(
            HookResult(
                HOOK_EXIT_FEEDBACK,
                message + '\n',
                _record(payload, outcome='spec_changed', reason=message, **stamp),
            )
        )
    if decision.status == 'differs':
        return finish(
            _refuse_for_operator(
                payload,
                event,
                f'convoy hook: for the operator — {trust_advice}, so the gate was not run. '
                f'Nothing here is for the subagent to repair.',
                stamp,
            )
        )
    if lock_path(workspace).exists():
        message = (
            f'convoy hook: a convoy run holds {workspace} (lock present); the hook does not '
            f'gate a driven workspace'
        )
        return finish(
            HookResult(
                HOOK_EXIT_FEEDBACK,
                message + '\n',
                _record(payload, outcome='usage', error=message, **stamp),
            )
        )

    if event == 'SubagentStop':
        result = _decide_stop(payload, tree, env, waits)
    else:
        result = _decide_dispatch(payload, tree, env, waits)
    if result.record is not None:
        result.record.update(stamp)
    return finish(result)


def _stamp(spec_path: Path, workspace: Path) -> dict[str, Any]:
    return {
        'spec': str(spec_path),
        'spec_sha256': spec_sha256(spec_path),
        'workspace': str(workspace),
    }


def _is_linked_worktree(path: Path) -> bool:
    layout = git_layout(path)
    return layout is not None and layout.linked


def _refuse_for_operator(
    payload: Mapping[str, Any], event: str, message: str, stamp: Mapping[str, Any]
) -> HookResult:
    """A refusal the subagent cannot act on: loud once, then let through on the retry.

    The difference is the operator's to settle (a worktree made from a commit whose spec is
    not the trusted one, or a spec edited since it was trusted), not the subagent's: the
    message is addressed to the operator and never tells anyone to trust a worktree, which
    would pin the worktree's own spec. On the judge's retry the subagent stops unjudged and
    the refusal is recorded, where the messenger reports it to the orchestrator — a
    refusal the subagent cannot act on must not hold it forever.
    """
    retry = event == 'SubagentStop' and bool(payload.get('stop_hook_active'))
    if retry:
        record = _record(
            payload,
            outcome='spec_changed',
            reason=message + ' Refused again on the retry; the subagent stopped unjudged.',
            blocked_stop=False,
            **stamp,
        )
        return HookResult(HOOK_EXIT_SILENT, '', record)
    tail = (
        ' Stopping again lets the subagent finish; the refusal is recorded for the orchestrator.'
        if event == 'SubagentStop'
        else ''
    )
    record = _record(payload, outcome='spec_changed', reason=message, **stamp)
    return HookResult(HOOK_EXIT_FEEDBACK, message + tail + '\n', record)


def append_log(log_path: Path, record: Mapping[str, Any]) -> str | None:
    """Append one JSON line to the hook log at *log_path*; return a message on any failure.

    Under ``hook.log.lock``: ``open('a')`` is not atomic across processes on Windows, and
    a firing that gave up on the judge lock writes its line while the holder may be
    writing one. A log that is no regular file is not opened, and the message says so. Half a
    character, which an event may name and no encoding has, is written as JSON escapes it.
    """
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with (
            judge_lock(
                log_path.with_name(log_path.name + '.lock'),
                wait_seconds=_APPEND_WAIT_SECONDS,
                poll_seconds=_APPEND_POLL_SECONDS,
            ),
            open(
                log_path, 'a', encoding='utf-8', errors='backslashreplace', opener=open_regular
            ) as handle,
        ):
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    except Exception as exc:  # the verdict is there, and stands whatever becomes of its line
        return f'convoy hook: could not append {log_path}: {exc}\n'
    return None


def run_hook(raw: bytes, env: Mapping[str, str]) -> int:
    """Parse the event, decide, write stderr and the log, return the hook exit code.

    A firing that runs a gate waits for a slot of the machine, holds it while the gate runs,
    and holds the tree's judge lock from just before the gate until its log line is written,
    so two firings never gate one tree at once. One that waits out :func:`slot_wait_seconds`, or
    then :func:`judge_wait_seconds`, is answered as a gate that could not run, recorded as
    ``busy`` (on the judge's retry, as ``not_judged``).
    """
    payload = parse_event(raw)
    if isinstance(payload, str):
        say(f'convoy hook: {payload}')
        return HOOK_EXIT_FEEDBACK

    with ExitStack() as held:
        result = decide(payload, env, _FiringWaits(env, held))
        # An untrusted project gets no file written into it: the machine refused it, and a
        # log line in a clone's tree would be the first trace the refusal left. ``decide``
        # names no log for one; an ``untrusted`` line it does name goes to a trusted checkout.
        if result.record is not None and result.log_path is not None:
            failure = append_log(result.log_path, result.record)
            if failure is not None:
                say(failure.removesuffix('\n'))
    if result.stderr:
        say(result.stderr.removesuffix('\n'))
    return result.exit_code
