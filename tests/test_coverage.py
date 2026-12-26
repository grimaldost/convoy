"""Tests for the pure half of ``convoy verify``: what a check is, and what a tree passed."""

import re
from dataclasses import replace
from typing import Any

import pytest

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
        'definition': definition(check),
        'duration_s': 1.5,
    }
    return {**entry, **over}


def _envelope(*entries: dict[str, Any], **over: Any) -> dict[str, Any]:
    envelope = {
        'outcome': 'completed',
        'series_id': 's',
        'checks': list(entries),
        'left_out': [],
        'environment': {'platform': 'linux'},
        'finished_at': '2026-12-25T10:00:00.000+00:00',
        'tree': _TREE,
        'clean': True,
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


@pytest.mark.parametrize('outcome', ['completed', 'blocked'])
def test_a_full_envelope_of_the_series_and_the_clean_tree_counts(outcome: str) -> None:
    gate = read_envelope(_envelope(_entry(_A), outcome=outcome), 'x/envelope.json', _ASKED)
    assert (gate.source, gate.platform) == ('x/envelope.json', 'linux')
    assert [(result.name, result.passed) for result in gate.results] == [('a', True)]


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
        ({'outcome': 'usage', 'error': 'x', 'exit_code': 3}, 'refused'),
        (_BRIEF, 'brief'),
        (_envelope(outcome='infrastructure'), 'infrastructure'),
        (_envelope(series_id='other'), "'other'"),
        (_envelope(series_id=None), 'series'),
        (_without(_envelope(convoy_version='0.20.0'), 'tree'), '0.20.0'),
        (_envelope(tree=None), 'tree'),
        (_envelope(tree='b' * 40), 'b' * 40),
        (_envelope(tree=3), 'tree'),
        (_envelope(clean=False), 'changed'),
        (_envelope(clean=None), 'git could not say'),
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
        (_envelope('a'), 'checks'),
        (_envelope({}), 'checks'),
        (_envelope(_entry(_A, name=None)), 'checks'),
        (_envelope(_entry(_A, passed='yes')), 'checks'),
        (_envelope(_entry(_A, definition=None)), 'checks'),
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
    return {'schema_version': 1, **_entry(check, passed), **over}


def test_the_lines_are_read_instead_of_a_cut_list() -> None:
    gate = with_lines(_gate(_entry(_A), truncated=_CUT), [_line(_A), _line(_B, False)])
    assert [(result.name, result.passed) for result in gate.results] == [('a', True), ('b', False)]


def test_an_entry_the_lines_lack_is_kept() -> None:
    gate = with_lines(_gate(_entry(_A), truncated=_CUT), [_line(_B)])
    assert sorted(result.name for result in gate.results) == ['a', 'b']


@pytest.mark.parametrize('version', [2, 0, None, '1', True, 1.0])
def test_a_line_of_another_version_leaves_the_envelope_aside(version: Any) -> None:
    gate = _gate(_entry(_A), truncated=_CUT)
    with pytest.raises(NotCountedError, match='schema_version'):
        with_lines(gate, [_line(_A), _line(_B, schema_version=version)])


@pytest.mark.parametrize('line', ['a', 3, [], None])
def test_a_line_that_is_no_object_has_no_version(line: Any) -> None:
    with pytest.raises(NotCountedError, match='schema_version'):
        with_lines(_gate(_entry(_A), truncated=_CUT), [line])


def test_a_broken_line_is_told_from_one_of_another_version() -> None:
    with pytest.raises(BrokenLinesError, match='line 2'):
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


def test_a_check_whose_command_did_not_run_gives_no_evidence_and_is_told() -> None:
    check = _only(cover([_A], [_gate(_entry(_A, False, duration_s=None))], _TREE, [_accept(_A)]))
    assert (check.state, check.results) == ('never_run', 0)
    assert 'did not run' in (check.note or '')


def test_a_check_that_never_ran_tells_what_was_left_aside() -> None:
    left = [LeftAside('r1/envelope.json', 'the tree changed')]
    check = _only(cover([_A], [], _TREE, left_aside=left))
    assert 'r1/envelope.json' in (check.note or '')
    assert 'the tree changed' in (check.note or '')


def test_an_asset_that_nothing_pins_is_told_in_every_state() -> None:
    held = replace(_A, asset='/o/a.py')
    for gates in ([], [_gate(_entry(held))]):
        assert "'/o/a.py'" in (_only(cover([held], gates, _TREE)).note or '')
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


# --- an accepted red ------------------------------------------------------------------------


def test_a_red_somebody_accepted_is_accepted_and_no_green() -> None:
    acceptance = _accept(_A)
    coverage = cover([_A], [_gate(_entry(_A, False))], _TREE, [acceptance])
    check = _only(coverage)
    assert (check.state, coverage.outcome) == ('accepted', 'accepted')
    assert check.decided is not None
    assert check.decided.acceptance is acceptance
    assert coverage.unused == ()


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
        (_accept(_A, 'win32'), False, 'no result on win32'),
        (_accept(_A), True, 'passed'),
        (_accept(_B), False, 'never ran'),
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
