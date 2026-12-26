"""Which blocking checks a tree has passed, from what gates recorded (pure; no I/O).

``convoy verify`` asks about one git tree and the blocking checks of one file. Its answer rests
on the envelopes gates wrote; ``convoy.interface.verify_service`` reads them and asks git, and
hands both here as data.
"""

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import datetime
from typing import Any

from convoy.core.gate import GateUsageError
from convoy.core.spec import Check, CheckText

GREEN = 'green'
RED = 'red'
ACCEPTED = 'accepted'
NEVER_RUN = 'never_run'

# The one version of a line of ``results.jsonl`` whose meaning is known here.
LINE_VERSION = 1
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


def definition(check: Check) -> str:
    """A SHA-256, in hexadecimal, that tells *check* from a changed one; an envelope records it.

    Over five things the file says of it: ``run``, ``independent``, ``asset``, ``pins`` and the
    names in its environment, every one the file writes for the check. They are taken before
    ``${CONVOY_*}`` expands, so that two machines with their own paths give one check one
    definition. The values of the environment stay out, since a digest of a short secret can be
    guessed, and so do the time limits of the gate and of the check, which say how long to wait
    and not what is asked: a change to any of these is not noticed.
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
    platform: str
    finished_at: str
    ended: datetime
    clean: bool | None
    results: tuple[Result, ...]
    left_out: frozenset[str]
    cut: bool
    # What tells its own lines from another gate's: the entries as listed, and how many checks ran.
    listed: tuple[dict[str, Any], ...]
    selected: int | None


@dataclass(frozen=True)
class LeftAside:
    """A file or folder that is no evidence, by its path under the results folder."""

    path: str
    reason: str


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
    ran, for the series, the tree and the folder of *question*, or has no ``clean``.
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
    return RecordedGate(
        source=source,
        platform=platform,
        finished_at=data['finished_at'],
        ended=ended,
        clean=clean,
        results=results,
        left_out=_left_out(data.get('left_out')),
        # Whatever it says of itself: a result that is not there must not go unnoticed.
        cut=cut or selected is None or len(results) < selected,
        listed=tuple(data['checks']),
        selected=selected,
    )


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


def _left_out(entries: Any) -> frozenset[str]:
    names: set[str] = set()
    for entry in entries if isinstance(entries, list) else [None]:
        name = entry.get('name') if isinstance(entry, dict) else None
        if not isinstance(name, str):
            raise NotCountedError("no list of named checks in 'left_out'")
        names.add(name)
    return frozenset(names)


def with_lines(gate: RecordedGate, lines: Sequence[Any]) -> RecordedGate:
    """*gate*, whose envelope cut its list, with the results its ``results.jsonl`` holds instead.

    Raises :class:`BrokenLinesError` for a line of another ``schema_version``, whose meaning is
    unknown, for one that is not a result, and for lines that are another gate's: its own are as
    many as the checks that ran, and hold each entry of the envelope unchanged.
    """
    found: list[Result] = []
    for number, line in enumerate(lines, start=1):
        version = line.get('schema_version') if isinstance(line, dict) else None
        if type(version) is not int or version != LINE_VERSION:
            raise BrokenLinesError(
                f'line {number} has the schema_version {_said(version)}, not {LINE_VERSION}'
            )
        try:
            found.append(_result(line))
        except ValueError as exc:
            raise BrokenLinesError(f'line {number}: {exc}') from exc
    if len(found) != gate.selected:
        raise BrokenLinesError(
            f'not the lines of {gate.source}: there are {len(found)}, and '
            f'{_said(gate.selected)} check(s) ran'
        )
    told = [{key: line[key] for key in line if key != 'schema_version'} for line in lines]
    for entry in gate.listed:
        if entry not in told:
            raise BrokenLinesError(
                f'not the lines of {gate.source}: what it lists of the check '
                f'{_said(entry["name"])} is not among them'
            )
    return replace(gate, results=tuple(found))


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


def _cover_one(
    check: Check,
    gates: Sequence[RecordedGate],
    signed: Mapping[tuple[str, str, str], Acceptance],
    left_aside: Sequence[LeftAside],
) -> CheckCoverage:
    now = definition(check)
    evidence: list[tuple[RecordedGate, Result]] = []
    lost: dict[str, RecordedGate] = {}
    unclean: list[RecordedGate] = []
    redefined = unrun = advisory = 0
    for gate in gates:
        mine = [result for result in gate.results if result.name == check.name]
        if not gate.clean:
            if any(
                each.definition == now and each.blocking and each.ran and not each.passed
                for each in mine
            ):
                unclean.append(gate)
            continue
        if not mine and gate.cut and check.name not in gate.left_out:
            before = lost.get(gate.platform)
            if before is None or gate.ended > before.ended:
                lost[gate.platform] = gate
        for result in mine:
            if result.definition != now:
                redefined += 1
            elif not result.ran:
                unrun += 1
            elif not result.blocking:
                advisory += 1
            else:
                evidence.append((gate, result))

    platforms: list[PlatformResult] = []
    for platform in sorted({gate.platform for gate, _ in evidence}):
        gate, result = max(
            (each for each in evidence if each[0].platform == platform),
            key=lambda each: (each[0].ended, not each[1].passed, each[0].source),
        )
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
    if redefined:
        notes.append(f'{redefined} result(s) of another definition of the check do not count')
    if unrun:
        notes.append(f'{unrun} result(s) do not count, since the command did not run')
    if advisory:
        notes.append(
            f'{advisory} result(s) from when the check did not block do not count, since its '
            'isolation was not enforced'
        )
    if decided is not None and (told := _told_unclean(unclean, platforms, decided)):
        notes.append(told)
    if state == NEVER_RUN and left_aside:
        notes.append(_told_aside(left_aside))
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
        results=len(evidence),
        red_results=sum(1 for _, result in evidence if not result.passed),
        note='; '.join(notes) or None,
    )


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


def _told_unclean(
    reds: Sequence[RecordedGate], platforms: Sequence[PlatformResult], decided: PlatformResult
) -> str:
    """The reds on a tree not known to be clean, when they ended after a result that decided.

    That is the one the answer rests on, or the one of the red's own platform.
    """
    later = [
        gate
        for gate in reds
        if gate.ended
        > min(each.ended for each in platforms if each is decided or each.platform == gate.platform)
    ]
    if not later:
        return ''
    last = max(later, key=lambda gate: gate.ended)
    return (
        f'{len(later)} later red(s) left aside, since the tree was not known to be clean; the last '
        f'ended at {last.finished_at} ({last.source})'
    )


def _told_aside(left_aside: Sequence[LeftAside]) -> str:
    """Why there may be no evidence: the first few of what was left aside, and how many more."""
    first = ', '.join(f'{each.path} ({each.reason})' for each in left_aside[:_TOLD_ASIDE])
    more = len(left_aside) - _TOLD_ASIDE
    return f'left aside: {first}' + (f', and {more} more' if more > 0 else '')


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
