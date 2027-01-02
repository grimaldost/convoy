"""Tests for the pure half of ``convoy verify``: what a check is, and what a tree passed."""

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from convoy.core import coverage as coverage_module
from convoy.core.coverage import (
    Acceptance,
    AcceptanceError,
    BrokenLinesError,
    CheckCoverage,
    Coverage,
    LeftAside,
    NotCountedError,
    Question,
    RecordedGate,
    cover,
    definition,
    read_acceptances,
    read_envelope,
    with_lines,
)
from convoy.core.spec import Check, dump_series, load_gate_spec, load_series
from convoy.interface import gate_runner
from convoy.interface.gate_record import check_entry
from convoy.interface.gate_runner import SubprocessGateRunner
from convoy.interface.verify_service import read_results

_GATE = """
[series]
id = "s"
{top}
[[checks]]
name = "a"
run = "{run}"
blocking = true
{check}
"""


_PIN = 'a' * 64


def _loaded(
    run: str = 'python t.py', check: str = '', top: str = '', env: dict[str, str] | None = None
) -> Check:
    return load_gate_spec(_GATE.format(run=run, check=check, top=top), env=env or {}).checks[0]


# --- the definition of a check --------------------------------------------------------------


def test_a_definition_is_a_sha256_in_hexadecimal() -> None:
    assert re.fullmatch('[0-9a-f]{64}', definition(_loaded()))


def test_a_definition_is_the_one_that_was_recorded() -> None:
    """Fixed digests: another value for one voids every result and acceptance on disk."""
    assert definition(_loaded()) == (
        '35e22f2abcf2819acf1b7955ed55b8759bfecfa7868187b034871bf8b2b24564'
    )
    held = _loaded(
        run='python ${CONVOY_ORACLES}/t.py',
        check=(
            'independent = true\nasset = "${CONVOY_ORACLES}/t.py"\nenv = { OWN = "2" }\n'
            f'pins = {{ "${{CONVOY_ORACLES}}/t.py" = "{_PIN}" }}'
        ),
        top='[env]\nSHARED = "1"',
        env={'CONVOY_ORACLES': '/o'},
    )
    assert definition(held) == '1f41ad20ed6941974f32ea385f0ece82ad036688364d6526a2dfadf4f6aca4c7'


@pytest.mark.parametrize(
    'other',
    [
        {'run': 'python t.py -v'},
        {'check': 'independent = true'},
        {'check': 'asset = "/o/a.py"'},
        {'check': 'env = { A = "1" }'},
        {'top': '[env]\nA = "1"'},
        {'check': f'pins = {{ "/o/a.py" = "{_PIN}" }}'},
    ],
    ids=['run', 'independent', 'asset', 'own env name', 'shared env name', 'pins'],
)
def test_a_change_to_what_the_check_is_changes_its_definition(other: dict[str, str]) -> None:
    assert definition(_loaded(**other)) != definition(_loaded())


@pytest.mark.parametrize(
    'other',
    [
        {'check': 'phases = ["x"]'},
        {'check': 'repair_hint = "run it"'},
        {'check': 'pins = {}'},
        {'check': 'timeout_seconds = 5'},
    ],
    ids=['phases', 'repair_hint', 'an empty table of pins', 'timeout_seconds'],
)
def test_what_does_not_decide_the_result_is_not_in_the_definition(other: dict[str, str]) -> None:
    assert definition(_loaded(**other)) == definition(_loaded())


def _pinned(*pins: tuple[str, str]) -> str:
    return definition(
        _loaded(check='\n'.join(['[checks.pins]', *(f'"{p}" = "{d}"' for p, d in pins)]))
    )


def test_a_pin_is_its_path_and_its_digest_whatever_the_order_and_the_case() -> None:
    one, two = ('/o/a.py', _PIN), ('/o/b.py', 'b' * 64)
    whole = _pinned(one, two)
    assert whole == _pinned(two, ('/o/a.py', _PIN.upper()))
    others = [
        _pinned(one),
        _pinned(one, ('/o/c.py', 'b' * 64)),
        _pinned(one, ('/o/b.py', 'c' * 64)),
    ]
    assert whole not in others


def test_a_changed_environment_value_is_not_in_the_definition() -> None:
    """A digest of a short secret can be guessed, so the values stay out."""
    one, two = (_loaded(check=f'env = {{ TOKEN = "{value}" }}') for value in ('1', '2'))
    assert one != two
    assert definition(one) == definition(two)


def test_the_time_limit_of_the_gate_is_not_in_the_definition() -> None:
    """The formats document lists a changed one among what ``verify`` does not notice."""
    short = _GATE.format(run='python t.py', check='', top='[governance]\ntimeout_seconds = 5')
    spec = load_gate_spec(short, env={})
    assert spec.timeout_seconds == 5
    assert definition(spec.checks[0]) == definition(_loaded())


def test_two_machines_with_their_own_paths_give_one_definition() -> None:
    parts = {
        'run': 'python ${CONVOY_ORACLES}/t.py',
        'check': (
            'asset = "${CONVOY_ORACLES}/t.py"\nenv = { WHERE = "${CONVOY_ORACLES}" }\n'
            f'pins = {{ "${{CONVOY_ORACLES}}/t.py" = "{_PIN}" }}'
        ),
    }
    here = _loaded(**parts, env={'CONVOY_ORACLES': 'C:/oracles'})
    there = _loaded(**parts, env={'CONVOY_ORACLES': '/srv/oracles'})
    assert here.run != there.run
    assert here.pins != there.pins
    assert definition(here) == definition(there)
    assert definition(here) != definition(
        _loaded(
            run='python C:/oracles/t.py',
            check=parts['check'].replace('${CONVOY_ORACLES}', 'C:/oracles'),
        )
    )


def test_a_pair_of_names_in_two_cases_gives_one_definition_whatever_its_values() -> None:
    """Whether both spellings are kept depends on the expanded values, which differ by
    machine."""
    parts = {'top': '[env]\nhttp_proxy = "${CONVOY_PROXY}"', 'check': 'env = { HTTP_PROXY = "p" }'}
    both = _loaded(**parts, env={'CONVOY_PROXY': 'p'})
    one = _loaded(**parts, env={'CONVOY_PROXY': 'other'})

    assert sorted(both.env) == ['HTTP_PROXY', 'http_proxy']
    assert sorted(one.env) == ['HTTP_PROXY']
    assert definition(both) == definition(one)


def test_the_text_before_expansion_takes_no_part_in_equality() -> None:
    expanded = _loaded(run='python ${CONVOY_X}/t.py', env={'CONVOY_X': '/x'})
    written = _loaded(run='python /x/t.py')
    assert expanded == written
    assert hash(expanded) == hash(written)
    assert definition(expanded) != definition(written)


def test_a_check_built_without_a_file_is_defined_by_what_it_holds() -> None:
    built = Check(name='a', run='python t.py', blocking=True)
    assert definition(built) == definition(_loaded())
    pinned = replace(built, pins=(('/o/a.py', _PIN),))
    assert definition(pinned) == _pinned(('/o/a.py', _PIN))


def test_both_loaders_and_a_dump_give_a_check_the_definition_of_its_text() -> None:
    text = """
[series]
id = "s"
version = "1"
[branches]
base = "main"
integration = "int"
[paths]
prompts = "p"
outputs = "o"
[governance]
effort = "high"
permission_mode = "default"
timeout_seconds = 60
model = "m"
[governance.budgets]
implementation = 1
review = 1
fix = 1
[governance.tools]
implementation = []
review = []
fix = []
[review]
max_fix_attempts = 0
[[checks]]
name = "a"
run = "python ${CONVOY_X}/t.py"
blocking = true
[[prs]]
id = "p"
branch = "b"
prompt = "p.md"
phase = "one"
"""
    env = {'CONVOY_X': '/x'}
    series = load_series(text, env=env)
    assert definition(series.checks[0]) == definition(load_gate_spec(text, env=env).checks[0])
    dumped = load_series(dump_series(series), env=env)
    assert dumped == series
    assert definition(dumped.checks[0]) == definition(_loaded(run='python /x/t.py'))


# --- which envelopes count ------------------------------------------------------------------

_TREE = 'a' * 40
_ASKED = Question(series_id='s', tree=_TREE)
_A = Check(name='a', run='run a', blocking=True)
_B = Check(name='b', run='run b', blocking=True)


def _entry(check: Check, passed: bool = True, **over: Any) -> dict[str, Any]:
    entry = {
        'name': check.name,
        'passed': passed,
        'blocking': check.blocking,
        'definition': definition(check),
        'duration_s': 1.5,
    }
    return {**entry, **over}


def _envelope(*entries: dict[str, Any], **over: Any) -> dict[str, Any]:
    truncated = over.get('truncated')
    unlisted = truncated.get('checks', 0) if isinstance(truncated, dict) else 0
    red = any(
        isinstance(entry, dict) and entry.get('blocking') is True and entry.get('passed') is False
        for entry in entries
    )
    envelope = {
        'outcome': 'blocked' if red else 'completed',
        'series_id': 's',
        'checks': list(entries),
        'left_out': [],
        'environment': {'platform': 'linux'},
        'finished_at': '2026-12-25T10:00:00.000+00:00',
        'tree': _TREE,
        'path_in_tree': '',
        'clean': True,
        'counts': {'selected': len(entries) + unlisted},
        'truncated': {'any': False, 'checks': 0},
        'convoy_version': '0.21.0',
    }
    return {**envelope, **over}


def _without(envelope: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in envelope.items() if name != key}


def _gate(
    *entries: dict[str, Any], at: int = 10, on: str = 'linux', source: str = '', **over: Any
) -> RecordedGate:
    data = _envelope(
        *entries,
        finished_at=f'2026-12-25T{at:02d}:00:00.000+00:00',
        environment={'platform': on},
        **over,
    )
    return read_envelope(data, source or f'{on}-{at}/envelope.json', _ASKED)


@pytest.mark.parametrize(('outcome', 'passed'), [('completed', True), ('blocked', False)])
def test_a_full_envelope_of_the_series_and_the_tree_is_read(outcome: str, passed: bool) -> None:
    data = _envelope(_entry(_A, passed), outcome=outcome)
    gate = read_envelope(data, 'x/envelope.json', _ASKED)
    assert (gate.source, gate.platform) == ('x/envelope.json', 'linux')
    assert [(result.name, result.passed) for result in gate.results] == [('a', passed)]
    assert gate.clean is True


_ADVICE = Check(name='advice', run='run it', blocking=False)


@pytest.mark.parametrize(
    ('data', 'said'),
    [
        (_envelope(_entry(_A), outcome='blocked'), 'no blocking check is red'),
        (
            _envelope(_entry(_A), _entry(_ADVICE, False), outcome='blocked'),
            'no blocking check is red',
        ),
        (_envelope(_entry(_A, False), outcome='completed'), "the blocking check 'a' is red"),
        (_envelope(_entry(_A), _entry(_A)), "the check 'a' is there more than once"),
        (
            _envelope(_entry(_A), _entry(_A), truncated={'any': True, 'checks': 1}),
            "the check 'a' is there more than once",
        ),
    ],
    ids=['no red', 'a red that does not block', 'a red', 'twice', 'twice in a cut list'],
)
def test_an_envelope_that_contradicts_itself_is_left_aside(data: Any, said: str) -> None:
    with pytest.raises(NotCountedError, match='contradicts itself') as left:
        read_envelope(data, 'x.json', _ASKED)
    assert said in str(left.value)


def test_an_outcome_a_cut_list_does_not_explain_is_no_contradiction() -> None:
    data = _envelope(_entry(_A), outcome='blocked', truncated={'any': True, 'checks': 1})
    assert read_envelope(data, 'x.json', _ASKED).cut is True
    advice = _envelope(_entry(_ADVICE, False), outcome='completed')
    assert read_envelope(advice, 'x.json', _ASKED).cut is False


def test_the_folder_asked_about_is_the_one_an_envelope_has_to_name() -> None:
    asked = replace(_ASKED, path_in_tree='docs')
    assert read_envelope(_envelope(path_in_tree='docs'), 'x', asked).results == ()
    with pytest.raises(NotCountedError, match="the top folder of the repository, not .*'docs'"):
        read_envelope(_envelope(), 'x', asked)


_BRIEF = {
    'ok': True,
    'outcome': 'completed',
    'repair_brief': '',
    'partial': False,
    'convoy_version': '0.21.0',
}


@pytest.mark.parametrize(
    ('data', 'reason'),
    [
        ([], 'not a gate envelope'),
        ('text', 'not a gate envelope'),
        (None, 'not a gate envelope'),
        ({'name': 'package'}, 'not a gate envelope'),
        ({'outcome': []}, 'not a gate envelope'),
        ({'outcome': 'usage', 'error': 'x', 'exit_code': 3}, 'refused, or ended by an error'),
        (_BRIEF, 'names no series, like a brief envelope'),
        (_envelope(outcome='infrastructure'), 'infrastructure'),
        (_envelope(series_id='other'), "'other'"),
        (_envelope(series_id=None), 'series'),
        (_without(_envelope(convoy_version='0.20.0'), 'tree'), "(convoy '0.20.0')"),
        (_without(_envelope(), 'tree'), 'a run, or of a gate of an earlier version'),
        (_envelope(tree=None), 'tree'),
        (_envelope(tree='b' * 40), 'b' * 40),
        (_envelope(tree=3), 'tree'),
        (_envelope(path_in_tree='docs'), "'docs'"),
        (_envelope(path_in_tree='docs'), 'the top folder'),
        (_envelope(path_in_tree=None), 'path_in_tree'),
        (_without(_envelope(), 'path_in_tree'), 'path_in_tree'),
        (_envelope(clean=1), 'clean'),
        (_without(_envelope(), 'clean'), 'clean'),
        (_envelope(finished_at=None), 'finished_at'),
        (_envelope(finished_at=17), 'finished_at'),
        (_envelope(finished_at='yesterday'), 'finished_at'),
        (_envelope(finished_at='2026-12-25T10:00:00'), 'offset'),
        (_envelope(environment=None), 'platform'),
        (_envelope(environment={}), 'platform'),
        (_envelope(environment={'platform': ' '}), 'platform'),
        (_envelope(truncated=None), 'truncated'),
        (_envelope(truncated={'any': 'no'}), 'truncated'),
        (_envelope(checks=None), 'checks'),
        (_envelope(checks={'a': True}), 'checks'),
        (_envelope(left_out=None), 'left_out'),
        (_envelope(left_out=[{'blocking': True}]), 'left_out'),
        (_envelope(not_applicable=None), 'not_applicable'),
        (_envelope(not_applicable=[{'name': 'a'}]), 'not_applicable'),
        (_envelope('a'), 'checks'),
        (_envelope({}), 'checks'),
        (_envelope(_entry(_A, name=None)), 'checks'),
        (_envelope(_entry(_A, passed='yes')), 'checks'),
        (_envelope(_entry(_A, definition=None)), 'checks'),
        (_envelope(_entry(_A, blocking=None)), 'checks'),
        (_envelope(_entry(_A, duration_s='fast')), 'checks'),
        (_envelope(_entry(_A, duration_s=True)), 'checks'),
        (_envelope(_without(_entry(_A), 'duration_s')), 'checks'),
    ],
)
def test_any_other_is_left_aside_with_its_reason(data: Any, reason: str) -> None:
    with pytest.raises(NotCountedError, match=re.escape(reason)):
        read_envelope(data, 'x.json', _ASKED)


def test_a_reason_quotes_no_more_than_a_line_of_a_file() -> None:
    with pytest.raises(NotCountedError) as left:
        read_envelope(_envelope(series_id='x\n' * 5000), 'x.json', _ASKED)
    assert len(str(left.value)) < 300
    assert '\n' not in str(left.value)


def test_a_named_platform_lets_only_its_results_count() -> None:
    asked = Question(series_id='s', tree=_TREE, platform='win32')
    with pytest.raises(NotCountedError, match='linux'):
        read_envelope(_envelope(), 'x.json', asked)
    windows = _envelope(environment={'platform': 'win32'})
    assert read_envelope(windows, 'x.json', asked).platform == 'win32'


# --- the lines of an envelope that cut its list ---------------------------------------------

_CUT = {'any': True, 'checks': 1}


def _line(check: Check, passed: bool = True, **over: Any) -> dict[str, Any]:
    """The line of a check, from when it had one whatever its runs."""
    return {'schema_version': 1, **_entry(check, passed), **over}


def _run_line(check: Check, passed: bool = True, **over: Any) -> dict[str, Any]:
    """The line of one run of a check."""
    mine = {'schema_version': 2, 'run_id': 'r', 'ts': '2026-12-25T10:00:00+00:00', 'key': None}
    return {**mine, **_entry(check, passed), **over}


def test_the_lines_are_read_instead_of_a_cut_list() -> None:
    gate = _gate(_entry(_A), truncated=_CUT, outcome='blocked')
    gate = with_lines(gate, [_line(_A), _line(_B, False)])
    assert [(result.name, result.passed) for result in gate.results] == [('a', True), ('b', False)]


@pytest.mark.parametrize(
    ('lines', 'said'),
    [
        ([_line(_A)], 'there are 1'),
        ([_line(_A), _line(_B), _line(_B)], 'there are 3'),
        ([_line(_B), _line(replace(_B, name='c'))], "'a'"),
        ([_line(_A, False), _line(_B)], "'a'"),
        ([_line(_A, duration_s=1.6), _line(_B)], "'a'"),
        ([_line(_A, output_tail='x'), _line(_B)], "'a'"),
    ],
    ids=['too few', 'too many', 'lacks it', 'other verdict', 'other field', 'one field more'],
)
def test_lines_that_are_not_of_the_envelope_are_refused(
    lines: list[dict[str, Any]], said: str
) -> None:
    gate = _gate(_entry(_A), truncated=_CUT, source='r/envelope.json')
    with pytest.raises(BrokenLinesError, match='not the lines of r/envelope.json') as refused:
        with_lines(gate, lines)
    assert said in str(refused.value)


@pytest.mark.parametrize(
    ('outcome', 'lines', 'said'),
    [
        ('completed', [_line(_A), _line(_A)], "the check 'a' is there more than once"),
        ('completed', [_line(_A), _line(_B, False)], "the blocking check 'b' is red"),
        ('blocked', [_line(_A), _line(_B)], 'no blocking check is red'),
    ],
    ids=['twice', 'a red', 'no red'],
)
def test_whole_lines_that_do_not_fit_the_envelope_are_refused(
    outcome: str, lines: list[dict[str, Any]], said: str
) -> None:
    gate = _gate(_entry(_A), truncated=_CUT, outcome=outcome, source='r/envelope.json')
    with pytest.raises(BrokenLinesError, match='not the lines of r/envelope.json') as refused:
        with_lines(gate, lines)
    assert said in str(refused.value)


@pytest.mark.parametrize('counts', [None, {}, {'selected': '2'}, {'selected': True}])
def test_no_lines_are_of_an_envelope_that_does_not_say_how_many_ran(counts: Any) -> None:
    gate = _gate(_entry(_A), truncated=_CUT, counts=counts)
    with pytest.raises(BrokenLinesError, match='not the lines of'):
        with_lines(gate, [_line(_A), _line(_B)])


def test_of_the_runs_of_a_check_the_last_line_is_its_result() -> None:
    once, twice = [{'passed': False}], [{'passed': False}, {'passed': True}]
    gate = _gate(_entry(_A, runs=twice), truncated=_CUT, run_id='r')
    lines = [
        _run_line(_A, False, runs=once),
        _run_line(_A, runs=twice),
        _run_line(_B, False, runs=once),
        _run_line(_B, runs=twice),
    ]
    results = with_lines(gate, lines).results
    assert [(result.name, result.passed) for result in results] == [('a', True), ('b', True)]


def test_the_last_line_may_lack_why_a_repeat_that_was_tried_did_not_run() -> None:
    """It was written before the repeat was tried."""
    why = {
        'detail': 'exited 1\nnot repeated: pin failed',
        'not_repeated': 'not repeated: pin failed',
    }
    gate = _gate(_entry(_A, False, **why), truncated=_CUT, run_id='r', outcome='blocked')
    line = _run_line(_A, False, detail='exited 1', not_repeated=None)
    assert len(with_lines(gate, [line, _run_line(_B)]).results) == 2
    told = {**line, 'not_repeated': 'not repeated: no time left'}
    for other in ({**line, 'detail': 'exited 2'}, {**line, 'duration_s': 99.0}, told):
        with pytest.raises(BrokenLinesError, match="what it lists of the check 'a'"):
            with_lines(gate, [other, _run_line(_B)])


@pytest.mark.parametrize(
    ('lines', 'said'),
    [
        ([_run_line(_A), _run_line(_B), _run_line(_A)], 'there are 3'),
        ([_run_line(_A), _run_line(_B), _run_line(replace(_B, name='c'))], 'there are 3'),
        ([_run_line(_A, False), _run_line(_A, False)], 'there are 1'),
        ([_run_line(_A), _run_line(_B, run_id='other')], "the run 'other'"),
        ([_run_line(_A), _run_line(_B, run_id=None)], 'the run None'),
        ([_run_line(_A), _line(_B)], 'line 2 has the schema_version 1'),
        ([_line(_A), _run_line(_B)], 'line 2 has the schema_version 2'),
    ],
    ids=['apart', 'too many', 'too few', 'another run', 'no run', 'older line', 'newer line'],
)
def test_lines_of_runs_that_are_not_those_of_the_gate_are_refused(
    lines: list[dict[str, Any]], said: str
) -> None:
    gate = _gate(_entry(_A), truncated=_CUT, run_id='r')
    with pytest.raises(BrokenLinesError) as refused:
        with_lines(gate, lines)
    assert said in str(refused.value)


@pytest.mark.parametrize('version', [3, 0, None, '1', True, 1.0])
def test_lines_with_one_of_another_version_are_refused(version: Any) -> None:
    gate = _gate(_entry(_A), truncated=_CUT)
    with pytest.raises(BrokenLinesError, match='line 2 has the schema_version'):
        with_lines(gate, [_line(_A), _line(_B, schema_version=version)])


@pytest.mark.parametrize('line', ['a', 3, [], None])
def test_a_line_that_is_no_object_has_no_version(line: Any) -> None:
    with pytest.raises(BrokenLinesError, match='schema_version'):
        with_lines(_gate(_entry(_A), truncated=_CUT), [line])


def test_a_broken_line_is_told_from_one_of_another_version() -> None:
    with pytest.raises(BrokenLinesError, match="line 2: 'passed'"):
        with_lines(_gate(_entry(_A), truncated=_CUT), [_line(_A), _line(_B, passed=None)])


# --- the state of a check -------------------------------------------------------------------


def _accept(check: Check, on: str = 'linux', **over: str) -> Acceptance:
    values = {
        'check': check.name,
        'tree': _TREE,
        'definition': definition(check),
        'platform': on,
        'by': 'ana',
        'reason': 'known',
    }
    return Acceptance(**{**values, **over})


def _states(coverage: Coverage) -> dict[str, str]:
    return {check.name: check.state for check in coverage.checks}


def _only(coverage: Coverage) -> CheckCoverage:
    (check,) = coverage.checks
    return check


def test_two_gates_each_with_a_part_cover_the_tree() -> None:
    coverage = cover([_A, _B], [_gate(_entry(_A)), _gate(_entry(_B), at=11)], _TREE)
    assert _states(coverage) == {'a': 'green', 'b': 'green'}
    assert coverage.outcome == 'covered'


def test_a_check_no_gate_ran_uncovers_the_tree() -> None:
    coverage = cover([_A, _B], [_gate(_entry(_A))], _TREE)
    assert _states(coverage) == {'a': 'green', 'b': 'never_run'}
    assert coverage.outcome == 'uncovered'
    assert coverage.checks[1].decided is None


def test_no_gate_at_all_is_an_answer() -> None:
    assert _states(cover([_A], [], _TREE)) == {'a': 'never_run'}


@pytest.mark.parametrize('flip', [False, True])
def test_the_latest_result_of_a_platform_decides_whatever_the_order_read(flip: bool) -> None:
    gates = [_gate(_entry(_A, False), at=10), _gate(_entry(_A), at=11)]
    check = _only(cover([_A], gates[::-1] if flip else gates, _TREE))
    assert (check.state, check.results, check.red_results) == ('green', 2, 1)
    assert check.decided is not None
    assert check.decided.source == 'linux-11/envelope.json'


def test_the_end_is_compared_as_a_time_and_not_as_text() -> None:
    early = _envelope(_entry(_A, False), finished_at='2026-12-25T12:00:00+05:00')
    late = _envelope(_entry(_A), finished_at='2026-12-25T08:00:00Z')
    gates = [read_envelope(data, 'x', _ASKED) for data in (late, early)]
    assert _only(cover([_A], gates, _TREE)).state == 'green'


@pytest.mark.parametrize('end', ['0001-01-01T00:00:00+23:59', '9999-12-31T23:59:59-23:59'])
def test_an_end_at_the_edge_of_what_a_date_holds_is_compared(end: str) -> None:
    far = read_envelope(_envelope(_entry(_A), finished_at=end), 'far', _ASKED)
    assert _only(cover([_A], [far, _gate(_entry(_A))], _TREE)).state == 'green'


@pytest.mark.parametrize('flip', [False, True])
def test_of_two_that_ended_together_the_red_one_decides(flip: bool) -> None:
    gates = [_gate(_entry(_A), source='z'), _gate(_entry(_A, False), source='b')]
    check = _only(cover([_A], gates[::-1] if flip else gates, _TREE))
    assert check.state == 'red'
    assert check.decided is not None
    assert check.decided.source == 'b'


def test_a_later_green_on_one_platform_does_not_hide_a_red_on_another() -> None:
    gates = [_gate(_entry(_A, False), at=10, on='win32'), _gate(_entry(_A), at=11)]
    check = _only(cover([_A], gates, _TREE))
    assert check.state == 'red'
    assert [(each.platform, each.state) for each in check.platforms] == [
        ('linux', 'green'),
        ('win32', 'red'),
    ]
    assert check.decided is not None
    assert check.decided.platform == 'win32'


@pytest.mark.parametrize(('linux', 'decided'), [(10, 'win32'), (12, 'linux')])
@pytest.mark.parametrize('passed', [False, True])
def test_of_platforms_that_stand_alike_the_latest_result_is_reported(
    linux: int, decided: str, passed: bool
) -> None:
    entry = _entry(_A, passed)
    check = _only(cover([_A], [_gate(entry, at=linux), _gate(entry, at=11, on='win32')], _TREE))
    assert check.decided is not None
    assert check.decided.platform == decided


def test_a_verdict_from_another_definition_does_not_count_and_is_told() -> None:
    before = replace(_A, run='run a, once')
    check = _only(cover([_A], [_gate(_entry(before))], _TREE))
    assert (check.state, check.results) == ('never_run', 0)
    assert 'another definition' in (check.note or '')


@pytest.mark.parametrize(
    'red',
    [
        _entry(replace(_A, run='run a, once'), False),
        _entry(_A, False, duration_s=None),
        _entry(replace(_A, blocking=False), False),
    ],
    ids=['another definition', 'did not run', 'did not block'],
)
def test_the_note_says_which_of_the_results_that_do_not_count_were_red_and_where(
    red: dict[str, Any],
) -> None:
    gates = [_gate(red, on='win32'), _gate(red, at=9, on='win32'), _gate(red, at=9, on='plan9')]
    check = _only(cover([_A], [*gates, _gate(_entry(_A), at=11)], _TREE))
    assert check.state == 'green'
    assert '3 result(s)' in (check.note or '')
    assert '(3 red, on plan9, win32)' in (check.note or '')
    passed = {**red, 'passed': True}
    alone = _only(cover([_A], [_gate(passed), _gate(_entry(_A), at=11)], _TREE))
    assert '1 result(s)' in (alone.note or '')
    assert 'red' not in (alone.note or '')


def test_a_check_whose_command_did_not_run_gives_no_evidence_and_is_told() -> None:
    check = _only(cover([_A], [_gate(_entry(_A, False, duration_s=None))], _TREE, [_accept(_A)]))
    assert (check.state, check.results) == ('never_run', 0)
    assert 'did not run' in (check.note or '')


def test_a_check_whose_command_did_not_run_hides_no_earlier_result() -> None:
    unrun = _entry(_A, False, duration_s=None)
    for platform in ('linux', 'win32'):
        gates = [_gate(_entry(_A)), _gate(unrun, at=11, on=platform)]
        check = _only(cover([_A], gates, _TREE))
        assert (check.state, check.results, check.red_results) == ('green', 1, 0)
        assert 'did not run' in (check.note or '')


def test_a_red_whose_repeat_could_not_run_leaves_the_tree_uncovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older green on the same tree does not stand for a tree the check was then red on."""
    real = gate_runner.run_with_timeout
    started: list[str] = []

    def refuse_the_second(command: str, *args: Any, **kwargs: Any) -> Any:
        started.append(command)
        if len(started) > 1:
            raise OSError('no such shell')
        return real(command, *args, **kwargs)

    monkeypatch.setattr(gate_runner, 'run_with_timeout', refuse_the_second)
    check = Check(name='a', run='exit 1', blocking=True, reruns=1)
    (red,) = SubprocessGateRunner(rerun_red=True).run(tmp_path, [check])

    gates = [_gate(_entry(check)), _gate(check_entry(red), at=11)]
    coverage = cover([check], gates, _TREE)

    assert (coverage.outcome, _only(coverage).state) == ('uncovered', 'red')


def test_a_result_from_when_the_check_did_not_block_is_no_evidence_and_is_told() -> None:
    """Whether it blocks is not in the definition, and the isolation of one that does not is not
    enforced."""
    advice = replace(_A, blocking=False)
    assert definition(advice) == definition(_A)
    check = _only(cover([_A], [_gate(_entry(advice))], _TREE))
    assert (check.state, check.results) == ('never_run', 0)
    assert 'did not block' in (check.note or '')
    red = _only(cover([_A], [_gate(_entry(_A)), _gate(_entry(advice, False), at=11)], _TREE))
    assert (red.state, red.results) == ('green', 1)


def _unclean(*entries: dict[str, Any], at: int, on: str = 'linux') -> RecordedGate:
    return _gate(*entries, at=at, on=on, clean=False)


def test_a_later_red_on_a_tree_not_known_to_be_clean_is_told_and_decides_nothing() -> None:
    unknown = _gate(_entry(_A, False), at=11, clean=None)
    reds = [_unclean(_entry(_A, False), at=12), unknown]
    check = _only(cover([_A], [_gate(_entry(_A)), *reds], _TREE))
    assert (check.state, check.results, check.red_results) == ('green', 1, 0)
    note = check.note or ''
    assert '2 later red(s) left aside' in note
    assert '2026-12-25T12:00:00.000+00:00' in note
    assert 'linux-12/envelope.json' in note


@pytest.mark.parametrize(
    'gate',
    [
        _unclean(_entry(_A, False), at=9),
        _unclean(_entry(_A, False), at=10),
        _unclean(_entry(_A), at=11),
        _unclean(_entry(_B, False), at=11),
        _unclean(_entry(_A, False, duration_s=None), at=11),
        _unclean(_entry(replace(_A, blocking=False), False), at=11),
        _unclean(_entry(replace(_A, run='run a, once'), False), at=11),
    ],
    ids=[
        *('earlier', 'at the same time', 'a green', 'another check', 'did not run'),
        *('did not block', 'another definition'),
    ],
)
def test_what_else_an_unclean_tree_gave_is_not_told(gate: RecordedGate) -> None:
    check = _only(cover([_A], [_gate(_entry(_A)), gate], _TREE))
    assert (check.state, check.note) == ('green', None)


def test_a_red_on_an_unclean_tree_is_told_when_it_follows_its_own_platform() -> None:
    """Another platform passed later still, and its result is the one reported."""
    gates = [
        _gate(_entry(_A)),
        _unclean(_entry(_A, False), at=11),
        _gate(_entry(_A), at=12, on='win32'),
    ]
    check = _only(cover([_A], gates, _TREE))
    assert check.decided is not None
    assert check.decided.platform == 'win32'
    assert 'linux-11/envelope.json' in (check.note or '')


def test_a_red_on_an_unclean_tree_is_told_from_a_platform_without_evidence_too() -> None:
    red = _entry(_A, False)
    later = _only(cover([_A], [_gate(_entry(_A)), _unclean(red, at=11, on='win32')], _TREE))
    assert later.state == 'green'
    assert 'win32-11/envelope.json' in (later.note or '')
    earlier = _only(cover([_A], [_gate(_entry(_A)), _unclean(red, at=9, on='win32')], _TREE))
    assert (earlier.state, earlier.note) == ('green', None)


def test_a_check_only_an_unclean_tree_passed_never_ran() -> None:
    check = _only(cover([_A], [_unclean(_entry(_A), at=10)], _TREE))
    assert (check.state, check.results, check.platforms) == ('never_run', 0, ())


def test_a_check_that_never_ran_tells_what_was_left_aside() -> None:
    left = [LeftAside('r1/envelope.json', 'the tree changed')]
    check = _only(cover([_A], [], _TREE, left_aside=left))
    assert 'r1/envelope.json' in (check.note or '')
    assert 'the tree changed' in (check.note or '')


def _with_a_file_left_aside(
    folder: Path, *entries: dict[str, Any], at: int = 11, on: str = 'linux', outcome: str
) -> CheckCoverage:
    """The answer for a check that passed at 10, with another envelope beside that one."""
    told = {
        'old': _envelope(_entry(_A)),
        'new': _envelope(
            *entries,
            outcome=outcome,
            finished_at=f'2026-12-25T{at:02d}:00:00.000+00:00',
            environment={'platform': on},
        ),
    }
    for name, envelope in told.items():
        (folder / name).mkdir()
        (folder / name / 'envelope.json').write_text(json.dumps(envelope), encoding='utf-8')
    gates, left = read_results(folder, _ASKED)
    assert [each.path for each in left] == ['new/envelope.json']
    return _only(cover([_A], gates, _TREE, left_aside=left))


@pytest.mark.parametrize('on', ['linux', 'win32'])
@pytest.mark.parametrize(
    ('entries', 'outcome', 'said'),
    [
        ([_entry(_A, False)], 'completed', "the blocking check 'a' is red"),
        ([_entry(_A, False), _entry(_A)], 'blocked', "the check 'a' is there more than once"),
    ],
    ids=['a red in a completed gate', 'twice'],
)
def test_the_note_tells_a_newer_envelope_that_contradicts_itself(
    tmp_path: Path, entries: list[dict[str, Any]], outcome: str, said: str, on: str
) -> None:
    """It decides nothing, so an older green stands, and the reader of the check has to know."""
    check = _with_a_file_left_aside(tmp_path, *entries, outcome=outcome, on=on)
    assert (check.state, check.results, check.red_results) == ('green', 1, 0)
    note = check.note or ''
    assert '1 newer file(s) about the check left aside' in note
    assert 'the last is new/envelope.json (contradicts itself: ' in note
    assert said in note


@pytest.mark.parametrize(
    ('entry', 'at'),
    [(_entry(_A, False), 9), (_entry(_A, False), 10), (_entry(_B, False), 11)],
    ids=['earlier', 'at the same time', 'another check'],
)
def test_the_note_says_nothing_of_another_contradiction(
    tmp_path: Path, entry: dict[str, Any], at: int
) -> None:
    check = _with_a_file_left_aside(tmp_path, entry, at=at, outcome='completed')
    assert (check.state, check.note) == ('green', None)


def test_an_asset_that_nothing_pins_is_told_in_every_state() -> None:
    held = replace(_A, asset='/o/a.py')
    for gates in ([], [_gate(_entry(held))]):
        note = _only(cover([held], gates, _TREE)).note or ''
        assert "the asset '/o/a.py' is not noticed, unless the tree holds it" in note
    assert _only(cover([_A], [_gate(_entry(_A))], _TREE)).note is None


def test_an_asset_is_told_unless_a_pin_has_its_path_once_both_are_expanded() -> None:
    def note(pin: str) -> str | None:
        check = _loaded(
            check=f'asset = "${{CONVOY_O}}/a.py"\npins = {{ "{pin}" = "{_PIN}" }}',
            env={'CONVOY_O': '/o'},
        )
        return _only(cover([check], [_gate(_entry(check))], _TREE)).note

    assert note('${CONVOY_O}/a.py') is None
    assert note('/o/a.py') is None
    assert "'/o/a.py'" in (note('${CONVOY_O}/helper.py') or '')


# --- a result the envelope lost -------------------------------------------------------------


def _cut(at: int, on: str = 'linux', **over: Any) -> RecordedGate:
    return _gate(_entry(_B), at=at, on=on, truncated=_CUT, **over)


def test_no_older_evidence_makes_a_lost_result_green() -> None:
    check = _only(cover([_A], [_gate(_entry(_A), at=9), _cut(10)], _TREE))
    assert (check.state, check.results) == ('never_run', 1)
    assert check.decided is None
    assert 'linux-10/envelope.json' in (check.note or '')
    assert [(each.platform, each.state) for each in check.platforms] == [('linux', 'never_run')]


def test_a_result_that_ended_with_the_lost_one_does_not_replace_it() -> None:
    check = _only(cover([_A], [_cut(10), _gate(_entry(_A), at=10, source='x')], _TREE))
    assert check.state == 'never_run'


def test_a_gate_whose_command_did_not_run_does_not_replace_a_lost_result() -> None:
    unrun = _entry(_A, False, duration_s=None)
    gates = [_gate(_entry(_A), at=9), _cut(10), _gate(unrun, at=11)]
    check = _only(cover([_A], gates, _TREE))
    assert (check.state, check.results) == ('never_run', 1)
    assert 'linux-10/envelope.json' in (check.note or '')


def test_a_later_gate_on_the_same_platform_replaces_a_lost_result() -> None:
    check = _only(cover([_A], [_cut(10), _gate(_entry(_A), at=11)], _TREE))
    assert check.state == 'green'
    assert check.note is None


@pytest.mark.parametrize('flip', [False, True])
def test_the_latest_of_two_lost_results_has_to_be_replaced(flip: bool) -> None:
    cuts = [_cut(10), _cut(12)]
    gates = [*(cuts[::-1] if flip else cuts), _gate(_entry(_A), at=11)]
    assert _only(cover([_A], gates, _TREE)).state == 'never_run'


def test_a_later_gate_on_another_platform_does_not() -> None:
    check = _only(cover([_A], [_cut(10), _gate(_entry(_A), at=11, on='win32')], _TREE))
    assert check.state == 'never_run'


def test_a_red_on_another_platform_is_told_beside_a_lost_result_and_never_accepted() -> None:
    gates = [_cut(10), _gate(_entry(_A, False), on='win32')]
    assert _only(cover([_A], gates, _TREE)).state == 'red'
    coverage = cover([_A], gates, _TREE, [_accept(_A, 'win32')])
    assert _only(coverage).state == 'red'
    assert coverage.outcome == 'uncovered'


def test_a_check_a_cut_envelope_left_out_or_holds_in_its_lines_is_not_lost() -> None:
    out = _cut(10, left_out=[{'name': 'a', 'blocking': True, 'phases': []}])
    in_lines = with_lines(_cut(10), [_line(_B), _line(_A)])
    for gate in (out, in_lines):
        assert _only(cover([_A], [_gate(_entry(_A), at=9), gate], _TREE)).state == 'green'


_NOT_COMPARED = 'the base and the tasks its results were given were not compared'


def test_a_covered_check_that_declares_reads_says_that_its_base_was_not_compared() -> None:
    reading = replace(_A, reads=('base',))
    covered = _only(cover([reading], [_gate(_entry(reading))], _TREE))
    assert covered.state == 'green'
    assert _NOT_COMPARED in (covered.note or '')

    accepted = cover([reading], [_gate(_entry(reading, False))], _TREE, [_accept(reading)])
    assert _NOT_COMPARED in (_only(accepted).note or '')
    assert accepted.outcome == 'accepted'

    red = _only(cover([reading], [_gate(_entry(reading, False))], _TREE))
    assert _NOT_COMPARED not in (red.note or '')
    assert _only(cover([_A], [_gate(_entry(_A))], _TREE)).note is None


def test_a_check_of_another_judging_point_is_not_lost_from_a_cut_envelope() -> None:
    """The gate did not run it, as it did not run one it left out."""
    other = _cut(10, not_applicable=['a'])
    assert _only(cover([_A], [_gate(_entry(_A), at=9), other], _TREE)).state == 'green'


def test_whole_lines_without_a_check_say_that_it_was_not_there_and_not_that_it_is_lost() -> None:
    added = replace(_A, name='added')
    gate = with_lines(_gate(_entry(_A), truncated=_CUT, on='win32'), [_line(_A), _line(_B)])
    check = _only(cover([added], [gate, _gate(_entry(added), at=11)], _TREE))
    assert (check.state, check.note) == ('green', None)


def test_a_lost_result_leaves_no_older_red_to_accept() -> None:
    gates = [_gate(_entry(_A, False), at=9), _cut(10)]
    coverage = cover([_A], gates, _TREE, [_accept(_A)])
    assert _only(coverage).state == 'never_run'
    ((_, why),) = coverage.unused
    assert why == 'the result on linux is lost'


# --- a red nobody asked about ---------------------------------------------------------------


def _unasked(
    gates: list[RecordedGate], declared: list[Check], asked: list[Check] | None = None
) -> list[tuple[str, str, str]]:
    found = coverage_module.unasked_reds(declared, declared if asked is None else asked, gates)
    return [(each.name, each.platform, each.source) for each in found]


def test_a_red_under_the_name_a_check_had_before_is_told_with_the_name_it_has_now() -> None:
    now = replace(_A, name='renamed')
    gates = [_gate(_entry(_A, False), on='win32'), _gate(_entry(now), at=11)]
    assert cover([now], gates, _TREE).outcome == 'covered'
    (red,) = coverage_module.unasked_reds([_B, now], [_B, now], gates)
    assert (red.name, red.platform, red.source) == ('a', 'win32', 'win32-10/envelope.json')
    assert red.finished_at == '2026-12-25T10:00:00.000+00:00'
    assert (red.definition, red.same_definition) == (definition(_A), 'renamed')
    assert 'no check of that name' in red.reason


@pytest.mark.parametrize(
    ('declared', 'said', 'same'),
    [
        ([_B], 'no check of that name', None),
        ([_B, replace(_A, blocking=False)], 'does not block now', 'a'),
        ([replace(_A, name='z'), _A], 'another phase', 'a'),
        ([replace(_A, run='run a, once'), _B], 'another phase', None),
    ],
    ids=['gone', 'advisory now', 'another phase', 'another phase and definition'],
)
def test_a_red_that_was_not_asked_about_says_why(
    declared: list[Check], said: str, same: str | None
) -> None:
    gates = [_gate(_entry(_A, False), _entry(_B))]
    (red,) = coverage_module.unasked_reds(declared, [_B], gates)
    assert red.name == 'a'
    assert said in red.reason
    assert red.same_definition == same


def test_the_latest_result_of_a_name_on_each_platform_says_whether_a_red_is_told() -> None:
    red, green = _entry(_A, False), _entry(_A)
    first = [_gate(red), _gate(red, on='win32')]
    assert _unasked([*first, _gate(green, at=11)], [_B]) == [
        ('a', 'win32', 'win32-10/envelope.json')
    ]
    assert _unasked([_gate(green, at=9), _gate(red)], [_B]) == [
        ('a', 'linux', 'linux-10/envelope.json')
    ]
    # Of two that ended together the red one is the latest, as for a check asked about.
    assert _unasked([_gate(green, source='z'), _gate(red, source='b')], [_B]) == [
        ('a', 'linux', 'b')
    ]
    # Whatever its definition was: nobody asked for one.
    fixed = _entry(replace(_A, run='run a, fixed'))
    assert _unasked([_gate(red), _gate(fixed, at=11)], [_B]) == []


def test_an_unasked_red_whose_command_did_not_run_is_told_with_that_reason() -> None:
    unrun = _gate(_entry(_A, False, duration_s=None), _entry(_B))
    assert cover([_B], [unrun], _TREE).outcome == 'covered'
    (red,) = coverage_module.unasked_reds([_B], [_B], [unrun])
    assert (red.name, red.source) == ('a', 'linux-10/envelope.json')
    assert red.reason == (
        'the series file has no check of that name; its command did not run, as after a failed pin'
    )


def test_an_unasked_red_that_did_not_run_hides_no_other_and_ends_with_a_later_green() -> None:
    unrun = _gate(_entry(_A, False, duration_s=None), at=11)
    ran = _gate(_entry(_A, False))
    (red,) = coverage_module.unasked_reds([_B], [_B], [ran, unrun])
    assert (red.source, 'did not run' in red.reason) == ('linux-10/envelope.json', False)
    assert _unasked([unrun, _gate(_entry(_A), at=12)], [_B]) == []
    # A green before it says nothing of the file that changed since.
    assert _unasked([_gate(_entry(_A)), unrun], [_B]) == [('a', 'linux', 'linux-11/envelope.json')]


@pytest.mark.parametrize(
    'over', [{'duration_s': None}, {'blocking': False}, 'unclean'], ids=['unrun', 'advice', 'tree']
)
def test_what_does_not_count_clears_no_unasked_red(over: Any) -> None:
    clean = over != 'unclean'
    more = over if clean else {}
    if 'duration_s' not in more:
        red = _gate(_entry(_A, False, **more), at=11, clean=clean)
        assert _unasked([red], [_B]) == []
    green = _gate(_entry(_A, **more), at=11, clean=clean)
    assert _unasked([_gate(_entry(_A, False)), green], [_B]) == [
        ('a', 'linux', 'linux-10/envelope.json')
    ]


def test_a_check_that_was_asked_about_is_no_unasked_red() -> None:
    assert _unasked([_gate(_entry(_A, False), _entry(_B, False))], [_A, _B]) == []


# --- an accepted red ------------------------------------------------------------------------


def test_a_red_somebody_accepted_is_accepted_and_no_green() -> None:
    acceptance = _accept(_A)
    coverage = cover([_A], [_gate(_entry(_A, False))], _TREE, [acceptance])
    check = _only(coverage)
    assert (check.state, coverage.outcome) == ('accepted', 'accepted')
    assert check.decided is not None
    assert check.decided.acceptance is acceptance
    assert coverage.unused == ()


def test_an_accepted_red_is_reported_before_a_later_green_of_another_platform() -> None:
    acceptance = _accept(_A)
    gates = [_gate(_entry(_A, False)), _gate(_entry(_A), at=11, on='win32')]
    check = _only(cover([_A], gates, _TREE, [acceptance]))
    assert check.state == 'accepted'
    assert check.decided is not None
    assert (check.decided.platform, check.decided.acceptance) == ('linux', acceptance)


def test_a_red_or_an_unrun_check_beside_an_accepted_one_uncovers() -> None:
    coverage = cover([_A, _B], [_gate(_entry(_A, False))], _TREE, [_accept(_A)])
    assert _states(coverage) == {'a': 'accepted', 'b': 'never_run'}
    assert coverage.outcome == 'uncovered'


def test_an_acceptance_for_another_tree_does_not_displace_the_one_for_this() -> None:
    others = [_accept(_A), _accept(_A, tree='b' * 40)]
    for acceptances in (others, others[::-1]):
        coverage = cover([_A], [_gate(_entry(_A, False))], _TREE, acceptances)
        assert _only(coverage).state == 'accepted'
        assert [each.tree for each, _ in coverage.unused] == ['b' * 40]


def test_every_red_platform_needs_an_acceptance_of_its_own() -> None:
    gates = [_gate(_entry(_A, False), at=11), _gate(_entry(_A, False), at=10, on='win32')]
    coverage = cover([_A], gates, _TREE, [_accept(_A)])
    check = _only(coverage)
    assert check.state == 'red'
    # The red without an acceptance decided, though the accepted one is later.
    assert check.decided is not None
    assert (check.decided.platform, check.decided.acceptance) == ('win32', None)
    assert [each.state for each in check.platforms] == ['accepted', 'red']
    assert coverage.unused == ()
    both = cover([_A], gates, _TREE, [_accept(_A), _accept(_A, 'win32')])
    assert _only(both).state == 'accepted'


@pytest.mark.parametrize(
    ('acceptance', 'passed', 'reason'),
    [
        (_accept(_A, tree='b' * 40), False, 'another tree'),
        (_accept(_A, definition='0' * 64), False, 'another definition'),
        (_accept(_A, 'win32'), False, 'no result of the check on win32 counts'),
        (_accept(_A), True, 'passed'),
        (_accept(_B), False, 'no result of the check counts'),
        (_accept(replace(_A, name='advice')), False, 'not asked'),
    ],
)
def test_an_acceptance_that_changed_nothing_is_told(
    acceptance: Acceptance, passed: bool, reason: str
) -> None:
    coverage = cover([_A, _B], [_gate(_entry(_A, passed))], _TREE, [acceptance])
    ((unused, why),) = coverage.unused
    assert unused is acceptance
    assert reason in why
    assert _states(coverage)['a'] == ('green' if passed else 'red')


# --- the acceptance file --------------------------------------------------------------------

_SIGNED = {
    'check': 'a',
    'tree': _TREE,
    'definition': 'd',
    'platform': 'linux',
    'by': 'ana',
    'reason': 'known',
}


def test_the_acceptance_file_is_read() -> None:
    assert read_acceptances({'accepted': [_SIGNED]}, {'a'}) == (Acceptance(**_SIGNED),)
    assert read_acceptances({}, {'a'}) == ()


@pytest.mark.parametrize(
    ('data', 'said'),
    [
        ({'accepted': {'a': 1}}, 'accepted'),
        ({'accepted': 'a'}, 'accepted'),
        ({'accepted': ['a']}, 'accepted'),
        ({'accept': [_SIGNED]}, "'accept'"),
        ({'accepted': [_SIGNED], 'note': 'x'}, "'note'"),
        ({'accepted': [{**_SIGNED, 'expires': 'x'}]}, "'expires'"),
        ({'accepted': [{**_SIGNED, 'check': 'zz'}]}, "'zz'"),
        ({'accepted': [_SIGNED, {**_SIGNED, 'by': 'rui'}]}, 'two'),
        *(({'accepted': [_without(_SIGNED, key)]}, f"'{key}'") for key in _SIGNED),
        *(({'accepted': [{**_SIGNED, key: ' \t'}]}, f"'{key}'") for key in _SIGNED),
        *(({'accepted': [{**_SIGNED, key: 7}]}, f"'{key}'") for key in _SIGNED),
    ],
)
def test_a_malformed_acceptance_file_is_refused_by_name(data: dict[str, Any], said: str) -> None:
    with pytest.raises(AcceptanceError, match=re.escape(said)):
        read_acceptances(data, {'a'})
