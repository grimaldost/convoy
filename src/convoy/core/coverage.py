"""Which blocking checks a tree has passed, from what gates recorded (pure; no I/O).

``convoy verify`` asks about one git tree and the blocking checks of one file. Its answer rests
on the envelopes gates wrote; ``convoy.interface.verify_service`` reads them and asks git, and
hands both here as data.
"""

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import Any

from convoy.core.gate import GateUsageError
from convoy.core.spec import Check, CheckText

GREEN = 'green'
RED = 'red'
ACCEPTED = 'accepted'
NEVER_RUN = 'never_run'

# The versions of a line of ``results.jsonl`` whose meaning is known here. In the first a check has
# one line, whatever its runs; in the second each run has its own.
_LINE_OF_A_CHECK, _LINE_OF_A_RUN = 1, 2
# What such a line has beside the fields of the envelope's entry.
_OF_THE_LINE = frozenset({'schema_version', 'run_id', 'ts', 'key'})
# Why an envelope is no evidence, by a ``clean`` that is not true.
WHY_NOT_CLEAN = {
    False: (
        'git reported a change before the checks or after them, or HEAD had moved (clean is false)'
    ),
    None: (
        'git could not say whether the tree was clean, or was told not to look at some file '
        '(clean is null)'
    ),
}
# How much of what was left aside the note of a check that never ran repeats.
_TOLD_ASIDE = 3
# Added to the reason of a red nobody asked about when it is no verdict on the work.
_DID_NOT_RUN = '; its command did not run, as after a failed pin'


def definition(check: Check) -> str:
    """A SHA-256, in hexadecimal, that tells *check* from a changed one; an envelope records it.

    Over five things the file says of it: ``run``, ``independent``, ``asset``, ``pins`` and the
    names in its environment, every one the file writes for the check. They are taken before
    ``${CONVOY_*}`` expands, so that two machines with their own paths give one check one
    definition. The values of the environment stay out, since a digest of a short secret can be
    guessed, and so do the limits on the time and the silence of a check, which say how long to wait
    and not what is asked, and ``reruns`` and ``[gate] repeat_after_kill``, which say how often
    a check is run: a change to any of these is not noticed. Nor is one to ``judged_at`` or
    ``reads``, and the base and the tasks a ``reads`` check was given are not looked at.
    """
    written = check.written or CheckText(
        run=check.run, asset=check.asset, pins=check.pins, env_names=tuple(check.env)
    )
    what = {
        'run': written.run,
        'independent': check.independent,
        'asset': written.asset,
        'pins': dict(written.pins),
        'env_names': sorted(written.env_names),
    }
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode('utf-8')).hexdigest()


class AcceptanceError(GateUsageError):
    """An acceptance file that does not say what somebody accepted."""


class NotCountedError(ValueError):
    """An envelope is no evidence for the tree asked about; the message is the reason."""

    # The gate it records, for one that is of the tree asked about and contradicts itself.
    gate: RecordedGate | None = None


class BrokenLinesError(ValueError):
    """A ``results.jsonl`` that cannot be used as the results of the gate beside it."""


@dataclass(frozen=True)
class Question:
    """What an envelope has to match to count: the series, the tree, and a platform when named."""

    series_id: str
    tree: str
    platform: str | None = None
    # The judged folder in the tree, ``''`` for the top one.
    path_in_tree: str = ''


@dataclass(frozen=True)
class Result:
    """One check of one gate, reduced to what decides."""

    name: str
    definition: str
    passed: bool
    blocking: bool
    # False when the command never ran, as for an isolation that nothing backs.
    ran: bool


@dataclass(frozen=True)
class RecordedGate:
    """What an envelope for the question holds. *cut* says that its list lacks results.

    Unless *clean* is true it is no evidence, and only a later red of it is told.
    """

    source: str
    tree: str
    platform: str
    finished_at: str
    ended: datetime
    clean: bool | None
    # Whether its outcome says that a blocking check is red.
    blocked: bool
    results: tuple[Result, ...]
    left_out: frozenset[str]
    cut: bool
    # What tells its own lines from another gate's: the entries as listed, and how many checks ran.
    listed: tuple[dict[str, Any], ...]
    selected: int | None
    # The run it is of, which its lines name too; an envelope of an earlier version names none.
    run_id: object = None


@dataclass(frozen=True)
class LeftAside:
    """A file or folder that is no evidence, by its path under the results folder."""

    path: str
    reason: str
    # What the file says it recorded, when it is a gate of the tree that contradicts itself.
    gate: RecordedGate | None = None


@dataclass(frozen=True)
class Acceptance:
    """A red somebody signed for: one check as defined, on one tree and one platform."""

    check: str
    tree: str
    definition: str
    platform: str
    by: str
    reason: str


@dataclass(frozen=True)
class PlatformResult:
    """How a check stands on one platform that gave evidence, by its latest result there.

    *state* is ``green``, ``red``, ``accepted``, or ``never_run`` when an envelope that did not
    end before it lost the check's result on that platform.
    """

    platform: str
    state: str
    finished_at: str
    ended: datetime
    source: str
    acceptance: Acceptance | None = None


@dataclass(frozen=True)
class CheckCoverage:
    """The answer for one blocking check; *decided* is the result it rests on, if any."""

    name: str
    state: str
    independent: bool
    phases: tuple[str, ...]
    definition: str
    platforms: tuple[PlatformResult, ...]
    decided: PlatformResult | None
    results: int
    red_results: int
    note: str | None


@dataclass(frozen=True)
class UnaskedRed:
    """A red of a check that was not asked about. It changes no answer, and has to be told."""

    name: str
    platform: str
    finished_at: str
    source: str
    definition: str
    # Why the question leaves the check out.
    reason: str
    # The check the file has now with the same definition: another name is a renamed check.
    same_definition: str | None


@dataclass(frozen=True)
class Coverage:
    checks: tuple[CheckCoverage, ...]
    # Each acceptance that changed nothing, with the reason.
    unused: tuple[tuple[Acceptance, str], ...]

    @property
    def outcome(self) -> str:
        """``covered``: all green; ``uncovered``: one red or never run; else ``accepted``."""
        states = {check.state for check in self.checks}
        if states <= {GREEN}:
            return 'covered'
        return 'accepted' if states <= {GREEN, ACCEPTED} else 'uncovered'


# --- reading what gates recorded --------------------------------------------------------------


def _said(value: object) -> str:
    """*value* as a reason quotes it: on one line, and short, whatever the file held."""
    if isinstance(value, str):
        return repr(value if len(value) <= 80 else f'{value[:77]}...')
    if value is None or isinstance(value, bool | int | float):
        return repr(value)
    return f'a {type(value).__name__}'


def _result(entry: Any) -> Result:
    """One entry of a ``checks`` list or one line of ``results.jsonl``; ``ValueError`` if broken."""
    if not isinstance(entry, dict):
        raise ValueError(f'expected an object, got {_said(entry)}')
    kinds = (('name', str), ('definition', str), ('passed', bool), ('blocking', bool))
    for key, kind in kinds:
        if not isinstance(entry.get(key), kind):
            raise ValueError(f'{key!r} is {_said(entry.get(key))}')
    duration = entry.get('duration_s', '')
    if isinstance(duration, bool) or not isinstance(duration, int | float | None):
        raise ValueError(f"'duration_s' is {_said(duration)}")
    return Result(
        name=entry['name'],
        definition=entry['definition'],
        passed=entry['passed'],
        blocking=entry['blocking'],
        ran=duration is not None,
    )


def _folder(path: str) -> str:
    return f'the folder {_said(path)}' if path else 'the top folder'


def read_envelope(data: Any, source: str, question: Question) -> RecordedGate:
    """The gate that *data*, a parsed JSON file at *source*, records.

    Raises :class:`NotCountedError` with the reason when it is not a full envelope of a gate that
    ran, for the series, the tree and the folder of *question*, has no ``clean``, or contradicts
    itself.
    """
    outcome = data.get('outcome') if isinstance(data, dict) else None
    if not isinstance(outcome, str):
        raise NotCountedError('not a gate envelope')
    if outcome == 'usage':
        raise NotCountedError('a usage envelope: refused, or ended by an error')
    if outcome not in ('completed', 'blocked'):
        raise NotCountedError(f'not a gate that ended: its outcome is {_said(outcome)}')
    if 'series_id' not in data:
        raise NotCountedError('names no series, like a brief envelope')
    if data['series_id'] != question.series_id:
        raise NotCountedError(
            f'of the series {_said(data["series_id"])}, not {_said(question.series_id)}'
        )
    if 'tree' not in data:
        version = data.get('convoy_version')
        raise NotCountedError(
            'names no tree, as the envelope of a run, or of a gate of an earlier version '
            f'(convoy {_said(version)})'
        )
    if data['tree'] is None:
        raise NotCountedError('names no tree: git could not say which one was judged')
    if data['tree'] != question.tree:
        raise NotCountedError(f'of another tree: {_said(data["tree"])}')
    path = data.get('path_in_tree')
    if not isinstance(path, str):
        raise NotCountedError(
            f"does not name the folder it judged: 'path_in_tree' is {_said(path)}"
        )
    if path != question.path_in_tree:
        raise NotCountedError(
            f'judged {_folder(path)} of the repository, not {_folder(question.path_in_tree)}'
        )
    clean = data.get('clean', '')
    if not isinstance(clean, bool | None):
        raise NotCountedError("does not say whether the tree was clean ('clean')")
    ended = _end(data.get('finished_at'))
    environment = data.get('environment')
    platform = environment.get('platform') if isinstance(environment, dict) else None
    if not isinstance(platform, str) or not platform.strip():
        raise NotCountedError('names no platform')
    if question.platform is not None and platform != question.platform:
        raise NotCountedError(f'of the platform {_said(platform)}, not {_said(question.platform)}')
    truncated = data.get('truncated')
    cut = truncated.get('any') if isinstance(truncated, dict) else None
    if not isinstance(cut, bool):
        raise NotCountedError("does not say whether it cut its list of checks ('truncated')")
    results = _results(data.get('checks'))
    counts = data.get('counts')
    selected = counts.get('selected') if isinstance(counts, dict) else None
    if type(selected) is not int:
        selected = None
    # Whatever it says of itself: a result that is not there must not go unnoticed.
    cut = cut or selected is None or len(results) < selected
    blocked = outcome == 'blocked'
    gate = RecordedGate(
        source=source,
        tree=question.tree,
        platform=platform,
        finished_at=data['finished_at'],
        ended=ended,
        clean=clean,
        blocked=blocked,
        results=results,
        left_out=_left_out(data.get('left_out')) | _not_applicable(data.get('not_applicable', [])),
        cut=cut,
        listed=tuple(data['checks']),
        selected=selected,
        run_id=data.get('run_id'),
    )
    if wrong := _contradiction(results, blocked=blocked, cut=cut):
        error = NotCountedError(f'contradicts itself: {wrong}')
        error.gate = gate
        raise error
    return gate


def _end(value: Any) -> datetime:
    try:
        ended = datetime.fromisoformat(value)
    except TypeError, ValueError:
        raise NotCountedError(f"no readable time in 'finished_at': {_said(value)}") from None
    if ended.utcoffset() is None:
        raise NotCountedError(f"no readable time in 'finished_at': {_said(value)} has no offset")
    return ended


def _results(entries: Any) -> tuple[Result, ...]:
    if not isinstance(entries, list):
        raise NotCountedError(f"no list in 'checks': {_said(entries)}")
    try:
        return tuple(_result(entry) for entry in entries)
    except ValueError as exc:
        raise NotCountedError(f"a broken entry in 'checks': {exc}") from exc


def _contradiction(results: Sequence[Result], *, blocked: bool, cut: bool = False) -> str:
    """What no gate records: a check twice, or an outcome its results do not give; else ``''``.

    A list that is *cut* may lack the red that made the outcome.
    """
    seen: set[str] = set()
    for result in results:
        if result.name in seen:
            return f'the check {_said(result.name)} is there more than once'
        seen.add(result.name)
    red = next((each.name for each in results if each.blocking and not each.passed), None)
    if cut or blocked == (red is not None):
        return ''
    if red is None:
        return "its outcome is 'blocked', and no blocking check is red"
    return f"its outcome is 'completed', and the blocking check {_said(red)} is red"


def _left_out(entries: Any) -> frozenset[str]:
    names: set[str] = set()
    for entry in entries if isinstance(entries, list) else [None]:
        name = entry.get('name') if isinstance(entry, dict) else None
        if not isinstance(name, str):
            raise NotCountedError("no list of named checks in 'left_out'")
        names.add(name)
    return frozenset(names)


def _not_applicable(names: Any) -> frozenset[str]:
    """The checks a gate did not run for being judged at another point.

    An envelope from before judging points has no such list.
    """
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise NotCountedError("no list of names in 'not_applicable'")
    return frozenset(names)


def with_lines(gate: RecordedGate, lines: Sequence[Any]) -> RecordedGate:
    """*gate*, whose envelope cut its list, with the results its ``results.jsonl`` holds instead.

    The lines of one check follow each other, and the last is its result: that of its last run.

    Raises :class:`BrokenLinesError` for a line of a ``schema_version`` whose meaning is unknown,
    or of another than the first line has, for one that is not a result, and for lines that are
    another gate's: its own name its run, are of as many checks as ran, hold each entry of the
    envelope, name no check twice and fit its outcome. With them the list is whole.
    """
    found: list[Result] = []
    last: list[Mapping[str, Any]] = []
    known: tuple[int, ...] = (_LINE_OF_A_CHECK, _LINE_OF_A_RUN)
    for number, line in enumerate(lines, start=1):
        version = line.get('schema_version') if isinstance(line, dict) else None
        if type(version) is not int or version not in known:
            raise BrokenLinesError(
                f'line {number} has the schema_version {_said(version)}, not '
                f'{" or ".join(map(str, known))}'
            )
        known = (version,)
        try:
            result = _result(line)
        except ValueError as exc:
            raise BrokenLinesError(f'line {number}: {exc}') from exc
        if version == _LINE_OF_A_RUN:
            if line.get('run_id') != gate.run_id:
                raise BrokenLinesError(
                    f'not the lines of {gate.source}: line {number} is of the run '
                    f'{_said(line.get("run_id"))}'
                )
            if found and found[-1].name == result.name:
                del found[-1], last[-1]
        found.append(result)
        last.append(line)
    if len(found) != gate.selected:
        raise BrokenLinesError(
            f'not the lines of {gate.source}: there are {len(found)}, and '
            f'{_said(gate.selected)} check(s) ran'
        )
    for entry in gate.listed:
        if not any(_is_line_of(line, entry) for line in last):
            raise BrokenLinesError(
                f'not the lines of {gate.source}: what it lists of the check '
                f'{_said(entry["name"])} is not among them'
            )
    if wrong := _contradiction(found, blocked=gate.blocked):
        raise BrokenLinesError(f'not the lines of {gate.source}: {wrong}')
    return replace(gate, results=tuple(found), cut=False)


def _is_line_of(line: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    """Whether *line* is the one written for what became *entry* of the envelope.

    A repeat that was tried and ran no command changes the entry after the line was written: the
    entry then says why, and its ``detail`` says it at the end.
    """
    told = {key: value for key, value in line.items() if key not in _OF_THE_LINE}
    why = entry.get('not_repeated')
    if isinstance(why, str) and told.get('not_repeated', '') is None:
        told['not_repeated'] = why
        told['detail'] = f'{told.get("detail")}\n{why}'
    return told == entry


# --- the decision -------------------------------------------------------------------------------


def cover(
    checks: Sequence[Check],
    gates: Sequence[RecordedGate],
    tree: str,
    acceptances: Sequence[Acceptance] = (),
    left_aside: Sequence[LeftAside] = (),
) -> Coverage:
    """How each of *checks*, all blocking, stands on *tree*, given what gates recorded of it.

    Of the results that count, the latest on each platform decides, the red one of two that ended
    together, and such a red stands until that platform passes or somebody accepts it there. Red
    or green, a result does not count when it is of another definition or of a tree not known to
    be clean, when the command did not run, or when the check did not block then.
    """
    signed = {
        (each.check, each.definition, each.platform): each
        for each in acceptances
        if each.tree == tree
    }
    covered = tuple(_cover_one(check, gates, signed, left_aside) for check in checks)
    states = {check.name: check for check in covered}
    used = {id(result.acceptance) for check in covered for result in check.platforms}
    return Coverage(
        checks=covered,
        unused=tuple(
            (each, _why_unused(each, tree, states.get(each.check)))
            for each in acceptances
            if id(each) not in used
        ),
    )


# One result, with the gate that recorded it.
type _Recorded = tuple[RecordedGate, Result]


@dataclass(frozen=True)
class _Found:
    """What the gates say of one check: the results that count, and what does not and why."""

    counted: list[_Recorded] = field(default_factory=list)
    redefined: list[_Recorded] = field(default_factory=list)
    unrun: list[_Recorded] = field(default_factory=list)
    advisory: list[_Recorded] = field(default_factory=list)
    # The latest gate of each platform that lost its result.
    lost: dict[str, RecordedGate] = field(default_factory=dict)
    # The gates on a tree not known to be clean where it was a red that would have counted.
    unclean: list[RecordedGate] = field(default_factory=list)


def _find(check: Check, now: str, gates: Sequence[RecordedGate]) -> _Found:
    """What *gates* say of *check*, whose definition is *now*."""
    found = _Found()
    for gate in gates:
        mine = next((result for result in gate.results if result.name == check.name), None)
        if mine is None:
            if gate.clean and gate.cut and check.name not in gate.left_out:
                before = found.lost.get(gate.platform)
                if before is None or gate.ended > before.ended:
                    found.lost[gate.platform] = gate
        elif not gate.clean:
            if mine.definition == now and mine.ran and mine.blocking and not mine.passed:
                found.unclean.append(gate)
        elif mine.definition != now:
            found.redefined.append((gate, mine))
        elif not mine.ran:
            found.unrun.append((gate, mine))
        elif not mine.blocking:
            found.advisory.append((gate, mine))
        else:
            found.counted.append((gate, mine))
    return found


def _order(recorded: _Recorded) -> tuple[datetime, bool, str]:
    """What the latest result is the greatest by: its end, and the red one of two together."""
    gate, result = recorded
    return gate.ended, not result.passed, gate.source


def _latest(results: Iterable[_Recorded]) -> dict[str, _Recorded]:
    """The latest of *results* on each platform."""
    latest: dict[str, _Recorded] = {}
    for each in results:
        before = latest.get(each[0].platform)
        if before is None or _order(each) > _order(before):
            latest[each[0].platform] = each
    return latest


def _cover_one(
    check: Check,
    gates: Sequence[RecordedGate],
    signed: Mapping[tuple[str, str, str], Acceptance],
    left_aside: Sequence[LeftAside],
) -> CheckCoverage:
    now = definition(check)
    found = _find(check, now, gates)
    lost = dict(found.lost)
    platforms: list[PlatformResult] = []
    for platform, (gate, result) in sorted(_latest(found.counted).items()):
        if platform in lost and gate.ended > lost[platform].ended:
            del lost[platform]
        acceptance = None
        if platform in lost:
            state = NEVER_RUN
        elif result.passed:
            state = GREEN
        else:
            acceptance = signed.get((check.name, now, platform))
            state = RED if acceptance is None else ACCEPTED
        platforms.append(
            PlatformResult(platform, state, gate.finished_at, gate.ended, gate.source, acceptance)
        )

    state = _state({each.state for each in platforms}, bool(lost))
    decided = None if state == NEVER_RUN else _deciding(platforms)
    notes = [
        f'the result on {gate.platform} is lost: {gate.source} cut its list of checks and '
        'does not say how this one ended'
        for _, gate in sorted(lost.items())
    ]
    notes += _uncounted(found.redefined, 'of another definition of the check do not count')
    notes += _uncounted(found.unrun, 'do not count, since the command did not run')
    notes += _uncounted(
        found.advisory,
        'from when the check did not block do not count, since its isolation was not enforced',
    )
    if decided is not None:
        notes += _told_unclean(found.unclean, platforms, decided)
        notes += _told_contradictions(check.name, left_aside, platforms, decided)
    if state == NEVER_RUN and left_aside:
        notes.append(_told_aside(left_aside))
    if check.reads and state in (GREEN, ACCEPTED):
        notes.append('the base and the tasks its results were given were not compared')
    if check.asset and check.asset not in dict(check.pins):
        notes.append(
            f'a later change of the asset {_said(check.asset)} is not noticed, unless the tree '
            'holds it'
        )
    return CheckCoverage(
        name=check.name,
        state=state,
        independent=check.independent,
        phases=check.phases,
        definition=now,
        platforms=tuple(platforms),
        decided=decided,
        results=len(found.counted),
        red_results=sum(1 for _, result in found.counted if not result.passed),
        note='; '.join(notes) or None,
    )


def _uncounted(results: Sequence[_Recorded], why: str) -> list[str]:
    """How many results do not count and *why*, and how many were red, and where; if any."""
    if not results:
        return []
    reds = [gate.platform for gate, result in results if not result.passed]
    told = f' ({len(reds)} red, on {", ".join(sorted(set(reds)))})' if reds else ''
    return [f'{len(results)} result(s) {why}{told}']


def _state(states: Collection[str], lost: bool) -> str:
    """The state of a check from its state on each platform; *lost*: a result is missing."""
    if RED in states or (ACCEPTED in states and lost):
        return RED
    if lost or not states:
        return NEVER_RUN
    return ACCEPTED if ACCEPTED in states else GREEN


def _deciding(platforms: Sequence[PlatformResult]) -> PlatformResult:
    """The latest red without an acceptance, else the latest red, else the latest."""
    rank = {RED: 2, ACCEPTED: 1}
    return max(platforms, key=lambda each: (rank.get(each.state, 0), each.ended))


def _is_later(
    gate: RecordedGate, platforms: Sequence[PlatformResult], decided: PlatformResult
) -> bool:
    """Whether *gate*, which decides nothing, ended after a result that did.

    That is the one the answer rests on, or the one of the gate's own platform.
    """
    return gate.ended > min(
        each.ended for each in platforms if each is decided or each.platform == gate.platform
    )


def _told_unclean(
    reds: Sequence[RecordedGate], platforms: Sequence[PlatformResult], decided: PlatformResult
) -> list[str]:
    """The later reds on a tree not known to be clean, if any."""
    later = [gate for gate in reds if _is_later(gate, platforms, decided)]
    if not later:
        return []
    last = max(later, key=lambda gate: gate.ended)
    return [
        f'{len(later)} later red(s) left aside, since the tree was not known to be clean; the last '
        f'ended at {last.finished_at} ({last.source})'
    ]


def _told_contradictions(
    name: str,
    left_aside: Sequence[LeftAside],
    platforms: Sequence[PlatformResult],
    decided: PlatformResult,
) -> list[str]:
    """The last of the later envelopes that list the check *name* and contradict themselves."""
    later = [
        (each.gate.ended, each.path, each.reason)
        for each in left_aside
        if each.gate is not None
        and any(result.name == name for result in each.gate.results)
        and _is_later(each.gate, platforms, decided)
    ]
    if not later:
        return []
    _, path, reason = max(later)
    return [f'{len(later)} newer file(s) about the check left aside; the last is {path} ({reason})']


def _told_aside(left_aside: Sequence[LeftAside]) -> str:
    """Why there may be no evidence: the first few of what was left aside, and how many more."""
    first = ', '.join(f'{each.path} ({each.reason})' for each in left_aside[:_TOLD_ASIDE])
    more = len(left_aside) - _TOLD_ASIDE
    return f'left aside: {first}' + (f', and {more} more' if more > 0 else '')


def unasked_reds(
    declared: Sequence[Check], asked: Sequence[Check], gates: Sequence[RecordedGate]
) -> tuple[UnaskedRed, ...]:
    """The reds in *gates* of checks that are not among *asked*, by name and platform.

    *declared* are the checks the series file has. A red stands as in :func:`cover`: it is the
    latest result of that name on that platform, of those on a clean tree whose command ran and
    that blocked. Its definition may be any, since nobody asked for one. Where none stands, the
    red of a command that did not run is told, when no result of that name and platform is later.
    """
    left = {check.name for check in asked}
    recorded: dict[str, list[_Recorded]] = {}
    for gate in gates:
        for result in gate.results if gate.clean else ():
            if result.name not in left and result.blocking:
                recorded.setdefault(result.name, []).append((gate, result))
    now = {check.name: check for check in declared}
    return tuple(
        UnaskedRed(
            name=name,
            platform=platform,
            finished_at=gate.finished_at,
            source=gate.source,
            definition=result.definition,
            reason=_why_unasked(now.get(name)) + ('' if result.ran else _DID_NOT_RUN),
            same_definition=_named_now(name, result.definition, declared),
        )
        for name, results in sorted(recorded.items())
        for platform, (gate, result) in sorted(_standing(results).items())
        if not result.passed
    )


def _standing(results: Sequence[_Recorded]) -> dict[str, _Recorded]:
    """The latest of *results* on each platform, but a red that ran before one that did not."""
    ran = _latest(each for each in results if each[1].ran)
    reds = {platform: each for platform, each in ran.items() if not each[1].passed}
    return {**_latest(results), **reds}


def _why_unasked(check: Check | None) -> str:
    if check is None:
        return 'the series file has no check of that name'
    if not check.blocking:
        return 'the check does not block now'
    return 'the check belongs to another phase than those asked about'


def _named_now(name: str, wanted: str, declared: Sequence[Check]) -> str | None:
    """The check of *declared* with the definition *wanted*, the one called *name* first."""
    same = [check.name for check in declared if definition(check) == wanted]
    return name if name in same else next(iter(same), None)


def _why_unused(acceptance: Acceptance, tree: str, check: CheckCoverage | None) -> str:
    if check is None:
        return 'the check was not asked about: it is not blocking, or belongs to another phase'
    if acceptance.tree != tree:
        return 'it is for another tree'
    if acceptance.definition != check.definition:
        return 'it is for another definition of the check'
    if not check.platforms:
        return 'no result of the check counts'
    here = next((each for each in check.platforms if each.platform == acceptance.platform), None)
    if here is None:
        return f'no result of the check on {acceptance.platform} counts'
    if here.state == NEVER_RUN:
        return f'the result on {acceptance.platform} is lost'
    return f'the check passed on {acceptance.platform}'


# --- the acceptance file ------------------------------------------------------------------------

_ACCEPTANCE_KEYS = tuple(each.name for each in fields(Acceptance))


def read_acceptances(data: Mapping[str, Any], declared: Collection[str]) -> tuple[Acceptance, ...]:
    """The ``[[accepted]]`` tables of an acceptance file, or :class:`AcceptanceError`.

    *declared* are the names of the checks the series file has. Nothing is ignored: an unknown
    key may be a condition its author believes in.
    """
    for key in data:
        if key != 'accepted':
            raise AcceptanceError(f'unknown key {_said(key)} beside the [[accepted]] tables')
    tables = data.get('accepted', [])
    if not isinstance(tables, list) or not all(isinstance(table, dict) for table in tables):
        raise AcceptanceError("'accepted' must be an array of tables: [[accepted]]")
    found: dict[tuple[str, str, str, str], Acceptance] = {}
    for index, table in enumerate(tables):
        where = f'[[accepted]][{index}]'
        for key in table:
            if key not in _ACCEPTANCE_KEYS:
                raise AcceptanceError(
                    f'{where}: unknown key {_said(key)} (known: {", ".join(_ACCEPTANCE_KEYS)})'
                )
        for key in _ACCEPTANCE_KEYS:
            value = table.get(key)
            if not isinstance(value, str) or not value.strip():
                raise AcceptanceError(f'{where}: {key!r} must be a non-empty string')
        each = Acceptance(**table)
        if each.check not in declared:
            raise AcceptanceError(f'{where}: the series file has no check {_said(each.check)}')
        key = (each.check, each.tree, each.definition, each.platform)
        if key in found:
            raise AcceptanceError(
                f'{where}: two tables accept {_said(each.check)} for one tree, definition and '
                'platform'
            )
        found[key] = each
    return tuple(found.values())
