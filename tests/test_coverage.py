"""Tests for the pure half of ``convoy verify``: what a check is, and what a tree passed."""

import re

import pytest

from convoy.core.coverage import definition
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
    ],
    ids=['run', 'independent', 'asset', 'own env name', 'shared env name'],
)
def test_a_change_to_what_the_check_is_changes_its_definition(other: dict[str, str]) -> None:
    assert definition(_loaded(**other)) != definition(_loaded())


@pytest.mark.parametrize(
    'other',
    [{'check': 'phases = ["x"]'}, {'check': 'repair_hint = "run it"'}],
    ids=['phases', 'repair_hint'],
)
def test_what_does_not_decide_the_result_is_not_in_the_definition(other: dict[str, str]) -> None:
    assert definition(_loaded(**other)) == definition(_loaded())


def test_a_changed_environment_value_is_not_in_the_definition() -> None:
    """A digest of a short secret can be guessed, so the values stay out."""
    one, two = (_loaded(check=f'env = {{ TOKEN = "{value}" }}') for value in ('1', '2'))
    assert one != two
    assert definition(one) == definition(two)


def test_two_machines_with_their_own_paths_give_one_definition() -> None:
    parts = {
        'run': 'python ${CONVOY_ORACLES}/t.py',
        'check': 'asset = "${CONVOY_ORACLES}/t.py"\nenv = { WHERE = "${CONVOY_ORACLES}" }',
    }
    here = _loaded(**parts, env={'CONVOY_ORACLES': 'C:/oracles'})
    there = _loaded(**parts, env={'CONVOY_ORACLES': '/srv/oracles'})
    assert here.run != there.run
    assert definition(here) == definition(there)
    assert definition(here) != definition(_loaded(run='python C:/oracles/t.py'))


def test_the_text_before_expansion_takes_no_part_in_equality() -> None:
    expanded = _loaded(run='python ${CONVOY_X}/t.py', env={'CONVOY_X': '/x'})
    written = _loaded(run='python /x/t.py')
    assert expanded == written
    assert hash(expanded) == hash(written)
    assert definition(expanded) != definition(written)


def test_a_check_built_without_a_file_is_defined_by_what_it_holds() -> None:
    built = Check(name='a', run='python t.py', blocking=True)
    assert definition(built) == definition(_loaded())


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
