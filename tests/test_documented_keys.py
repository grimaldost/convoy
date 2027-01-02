"""The documented keys of the series file and the loader, compared both ways.

The three lists of docs/design/02-formats.md (``### Settings``, ``### Declarations`` and
``### Structural keys``) name every key a loader accepts, with the values it may take and the
default the loader applies. A key on one side alone is a red, and so is a value or a default
that differs. Two more, inside ``### Settings``, do the same for the files that are no series file:
``#### Settings of the machine`` for ``machine.toml`` and what reads it, and
``#### Settings of the account`` for the account's ``config.toml``.
"""

import copy
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from convoy.core import spec
from convoy.core.spec import SpecError, load_gate_spec, load_series
from convoy.interface import gate_slot
from convoy.interface.gate_slot import SlotSettings, read_settings
from convoy.interface.verdict_store import ACCOUNT_KEYS, AccountSettings, read_account

_DOCUMENT = Path(__file__).resolve().parents[1] / 'docs' / 'design' / '02-formats.md'
_LISTS = ('### Settings', '### Declarations', '### Structural keys')
_CHECKS = '[[checks]]'

# A key as the lists write it: its table and its name, '' for the top level.
Key = tuple[str, str]


def _documented(headings: tuple[str, ...] = _LISTS) -> list[tuple[Key, str, str]]:
    """``(key, values cell, default cell)`` for each row of the lists under *headings*."""
    lines = _DOCUMENT.read_text(encoding='utf-8').splitlines()
    rows: list[tuple[Key, str, str]] = []
    for heading in headings:
        start = lines.index(heading) + 1
        end = next((n for n in range(start, len(lines)) if lines[n].startswith('#')), len(lines))
        table = [
            [cell.strip() for cell in line.strip('|').split('|')]
            for line in lines[start:end]
            if line.startswith('|')
        ]
        assert table[0][:3] == ['Key', 'Values', 'Default'], heading
        for name, values, default, *_ in table[2:]:
            rows.append((_key(name), values, default))
    return rows


def _key(cell: str) -> Key:
    """The key of a first cell: `` `name` `` is one of a check."""
    if top := re.fullmatch(r'`\[?(\w+)\]?` top level', cell):
        return '', top[1]
    found = re.fullmatch(r'`(?:(\[\[?[\w.]+\]\]?) )?(\w+)`', cell)
    assert found, f'not a key as the lists write one: {cell}'
    return found[1] or _CHECKS, found[2]


def _rows() -> dict[Key, tuple[str, str]]:
    return {key: (values, default) for key, values, default in _documented()}


def _accepted() -> set[Key]:
    """Every key a loader accepts: what it refuses any other name beside, in a stamped file."""
    accepted: set[Key] = set()
    for table, names in spec._KNOWN_KEYS.items():
        for name in names:
            # A name that stands for a table of the file is listed through that table's keys.
            inner = f'{table[1:-1]}.{name}' if table else name
            if f'[{inner}]' in spec._KNOWN_KEYS or f'[[{inner}]]' in spec._KNOWN_KEYS:
                continue
            accepted.add((table, name))
    return accepted


def _file() -> dict[str, Any]:
    """A stamped series file with every required key and no other."""
    roles = ('implementation', 'review', 'fix')
    return {
        'convoy_schema': 1,
        'series': {'id': 's', 'version': '1'},
        'branches': {'base': 'base', 'integration': 'integration'},
        'paths': {'prompts': 'prompts', 'outputs': 'outputs'},
        'governance': {
            'effort': 'low',
            'permission_mode': 'default',
            'timeout_seconds': 60,
            'budgets': dict.fromkeys(roles, 1.0),
            'tools': {role: ['Read'] for role in roles},
        },
        'review': {'max_fix_attempts': 1},
        'checks': [{'name': 'c', 'run': 'exit 0', 'blocking': True}],
        'prs': [{'id': 'p', 'branch': 'p', 'prompt': 'p.md', 'phase': 'core'}],
    }


def _table_of(file: dict[str, Any], table: str) -> dict[str, Any]:
    value: Any = file
    for part in filter(None, table.strip('[]').split('.')):
        value = value.setdefault(part, {})
    return value[0] if table.startswith('[[') else value


def _with(key: Key, value: object) -> str:
    file = copy.deepcopy(_file())
    _table_of(file, key[0])[key[1]] = value
    return tomli_w.dumps(file)


def _without(key: Key) -> str:
    file = copy.deepcopy(_file())
    _table_of(file, key[0]).pop(key[1], None)
    return tomli_w.dumps(file)


# A value each key takes, so that the loader is seen to accept it. A key without one is a red.
_SAMPLES: dict[Key, object] = {
    ('', 'convoy_schema'): 1,
    ('', 'env'): {'NAME': 'value'},
    ('', 'extra'): {'owner': 'another tool'},
    ('[series]', 'id'): 'other',
    ('[series]', 'version'): '2',
    ('[series]', 'spec_path'): 'spec.md',
    ('[series]', 'spec_sha256'): '0' * 64,
    ('[branches]', 'base'): 'main',
    ('[branches]', 'integration'): 'work',
    ('[paths]', 'prompts'): 'p',
    ('[paths]', 'outputs'): 'o',
    ('[governance]', 'model'): 'a-model',
    ('[governance]', 'tier'): 'weak',
    ('[governance]', 'effort'): 'max',
    ('[governance]', 'permission_mode'): 'plan',
    ('[governance]', 'timeout_seconds'): 5,
    ('[governance]', 'tier_models'): {'weak': 'a-model'},
    ('[governance.budgets]', 'implementation'): 2.0,
    ('[governance.budgets]', 'review'): 2.0,
    ('[governance.budgets]', 'fix'): 2.0,
    ('[governance.tools]', 'implementation'): ['Edit'],
    ('[governance.tools]', 'review'): ['Edit'],
    ('[governance.tools]', 'fix'): ['Edit'],
    ('[review]', 'blocking'): True,
    ('[review]', 'max_fix_attempts'): 0,
    (_CHECKS, 'name'): 'other',
    (_CHECKS, 'run'): 'exit 1',
    (_CHECKS, 'blocking'): False,
    (_CHECKS, 'independent'): True,
    (_CHECKS, 'asset'): '/held/out.py',
    (_CHECKS, 'repair_hint'): 'run the generator',
    (_CHECKS, 'phases'): ['core'],
    (_CHECKS, 'phases_from'): 'core',
    (_CHECKS, 'env'): {'NAME': 'value'},
    (_CHECKS, 'timeout_seconds'): 5,
    (_CHECKS, 'pins'): {'held.py': '0' * 64},
    (_CHECKS, 'requires'): ['git'],
    (_CHECKS, 'environment_exit_codes'): [9],
    (_CHECKS, 'reruns'): 2,
    (_CHECKS, 'judged_at'): 'integration',
    (_CHECKS, 'reads'): ['base'],
    (_CHECKS, 'silence_seconds'): 5,
    ('[gate]', 'repeat_after_kill'): 2,
    ('[[prs]]', 'id'): 'q',
    ('[[prs]]', 'branch'): 'q',
    ('[[prs]]', 'prompt'): 'q.md',
    ('[[prs]]', 'phase'): 'later',
    ('[[prs]]', 'depends_on'): [],
    ('[[prs]]', 'model'): 'a-model',
    ('[[prs]]', 'tier'): 'weak',
    ('[[prs]]', 'effort'): 'high',
    ('[[prs]]', 'ungated'): True,
}
# The keys that are only read together with another.
_TOGETHER: dict[Key, dict[str, object]] = {
    ('[series]', 'spec_path'): {'spec_sha256': '0' * 64},
    ('[series]', 'spec_sha256'): {'spec_path': 'spec.md'},
}


def _whole(value: object) -> str:
    """*value* as a ``Default`` cell writes it."""
    if value is None:
        return 'none'
    if isinstance(value, bool):
        return str(value).lower()
    if value == '':
        return '""'
    if isinstance(value, (list, tuple)):
        assert not value
        return '[]'
    if isinstance(value, dict):
        assert not value
        return '{}'
    return str(value)


def _series(text: str) -> spec.Series:
    return load_series(text, env={})


# What the loader holds for a key that was left out, for every key that has a default.
_DEFAULTS: dict[Key, Callable[[str], object]] = {
    ('', 'convoy_schema'): lambda text: None,
    ('', 'env'): lambda text: dict(_series(text).checks[0].env),
    ('', 'extra'): lambda text: None,
    ('[series]', 'spec_path'): lambda text: _series(text).spec_path,
    ('[series]', 'spec_sha256'): lambda text: _series(text).spec_sha256,
    ('[governance]', 'model'): lambda text: _series(text).governance.model,
    ('[governance]', 'tier'): lambda text: _series(text).governance.tier,
    # The gate's: the run's loader requires the key.
    ('[governance]', 'timeout_seconds'): lambda text: load_gate_spec(text, env={}).timeout_seconds,
    ('[governance]', 'tier_models'): lambda text: dict(_series(text).governance.tier_models),
    ('[review]', 'blocking'): lambda text: _series(text).review.blocking,
    (_CHECKS, 'independent'): lambda text: _series(text).checks[0].independent,
    (_CHECKS, 'asset'): lambda text: _series(text).checks[0].asset,
    (_CHECKS, 'repair_hint'): lambda text: _series(text).checks[0].repair_hint,
    (_CHECKS, 'phases'): lambda text: _series(text).checks[0].phases,
    # Not held by itself: without it a check has the phases it lists, here none.
    (_CHECKS, 'phases_from'): lambda text: _series(text).checks[0].phases or None,
    (_CHECKS, 'env'): lambda text: dict(_series(text).checks[0].env),
    (_CHECKS, 'timeout_seconds'): lambda text: _series(text).checks[0].timeout_seconds,
    (_CHECKS, 'pins'): lambda text: dict(_series(text).checks[0].pins),
    (_CHECKS, 'requires'): lambda text: _series(text).checks[0].requires,
    (_CHECKS, 'environment_exit_codes'): (
        lambda text: _series(text).checks[0].environment_exit_codes
    ),
    (_CHECKS, 'reruns'): lambda text: _series(text).checks[0].reruns,
    (_CHECKS, 'judged_at'): lambda text: _series(text).checks[0].judged_at,
    (_CHECKS, 'reads'): lambda text: _series(text).checks[0].reads,
    (_CHECKS, 'silence_seconds'): lambda text: _series(text).checks[0].silence_seconds,
    ('[[prs]]', 'ungated'): lambda text: _series(text).prs[0].ungated,
    ('[gate]', 'repeat_after_kill'): lambda text: _series(text).repeat_after_kill,
    ('[[prs]]', 'depends_on'): lambda text: _series(text).prs[0].depends_on,
    ('[[prs]]', 'model'): lambda text: _series(text).prs[0].model,
    ('[[prs]]', 'tier'): lambda text: _series(text).prs[0].tier,
    ('[[prs]]', 'effort'): lambda text: _series(text).prs[0].effort,
}

# The keys that take one of a closed set of values, as the loader has each set.
_CLOSED: dict[Key, set[str]] = {
    ('', 'convoy_schema'): {str(stamp) for stamp in range(1, spec.CONVOY_SCHEMA + 1)},
    ('[governance]', 'effort'): set(spec.EFFORT_LEVELS),
    ('[governance]', 'permission_mode'): set(spec.PERMISSION_MODES),
    ('[[prs]]', 'effort'): set(spec.EFFORT_LEVELS),
    ('[review]', 'blocking'): {'true', 'false'},
    (_CHECKS, 'blocking'): {'true', 'false'},
    (_CHECKS, 'independent'): {'true', 'false'},
    (_CHECKS, 'reruns'): {'0', '1', '2', '3'},
    ('[gate]', 'repeat_after_kill'): {'0', '1', '2', '3'},
    (_CHECKS, 'judged_at'): set(spec.JUDGED_AT),
    (_CHECKS, 'reads'): set(spec.READS),
    ('[[prs]]', 'ungated'): {'true', 'false'},
}
# The keys that take a list of the values of their closed set.
_LISTS_OF: set[Key] = {(_CHECKS, 'reads')}
# The closed sets whose values are numbers in the file.
_NUMBERS: set[Key] = {
    ('', 'convoy_schema'),
    (_CHECKS, 'reruns'),
    ('[gate]', 'repeat_after_kill'),
}
# The keys whose whole numbers have the limits of a time limit.
_LIMITS: set[Key] = {
    ('[governance]', 'timeout_seconds'),
    (_CHECKS, 'timeout_seconds'),
    (_CHECKS, 'silence_seconds'),
}


def test_the_lists_name_each_key_once() -> None:
    keys = [key for key, _, _ in _documented()]
    assert sorted(keys) == sorted(set(keys))


def test_every_key_a_loader_accepts_is_documented() -> None:
    assert sorted(_accepted() - _rows().keys()) == []


def test_every_documented_key_is_accepted_by_a_loader() -> None:
    assert sorted(_rows().keys() - _accepted()) == []


@pytest.mark.parametrize('key', sorted(_accepted()), ids=' '.join)
def test_the_loader_takes_each_accepted_key_in_a_stamped_file(key: Key) -> None:
    file = copy.deepcopy(_file())
    _table_of(file, key[0]).update({key[1]: _SAMPLES[key], **_TOGETHER.get(key, {})})
    _series(tomli_w.dumps(file))


@pytest.mark.parametrize('table', list(spec._KNOWN_KEYS))
def test_the_loader_takes_no_other_key_in_a_stamped_file(table: str) -> None:
    """So the sets that are compared with the lists are what the loaders enforce."""
    text = _with((table, 'undocumented'), 1)
    with pytest.raises(SpecError, match='undocumented'):
        _series(text)
    if table in spec._GATE_TABLES:
        with pytest.raises(SpecError, match='undocumented'):
            load_gate_spec(text, env={})


@pytest.mark.parametrize('key', sorted(_rows()), ids=' '.join)
def test_the_documented_default_is_the_loader_s(key: Key) -> None:
    default = _rows()[key][1]
    if default.startswith('required'):
        with pytest.raises(SpecError):
            _series(_without(key))
        return
    written = re.match(r'(none|`([^`]*)`)', default)
    assert written, f'{key}: a default is `required`, `none` or a value in backticks: {default}'
    expected = 'none' if written[2] is None else written[2]
    assert _whole(_DEFAULTS[key](_without(key))) == expected


@pytest.mark.parametrize('key', sorted(_rows()), ids=' '.join)
def test_the_documented_values_are_the_loader_s(key: Key) -> None:
    listed = set(re.findall(r'`([^`]*)`', _rows()[key][0]))
    if key in _LIMITS:
        assert listed == {'1', str(spec.MAX_TIMEOUT_SECONDS)}
    else:
        # A key that is not of a closed set lists no value.
        assert listed == _CLOSED.get(key, set())


@pytest.mark.parametrize('key', sorted(_CLOSED), ids=' '.join)
def test_the_loader_takes_every_value_of_a_closed_set_and_no_other(key: Key) -> None:
    for value in _CLOSED[key]:
        parsed = {'true': True, 'false': False}.get(value, value)
        given = int(value) if key in _NUMBERS else parsed
        _series(_with(key, [given] if key in _LISTS_OF else given))
    with pytest.raises(SpecError):
        _series(_with(key, 99))


class _Recording(dict[str, Any]):
    """A table of the file that notes in *seen* each key looked up in it by name."""

    def __init__(self, table: str, values: dict[str, Any], seen: set[Key]) -> None:
        super().__init__(values)
        self._table = table
        self._seen = seen

    def __getitem__(self, name: str) -> Any:
        self._seen.add((self._table, name))
        return super().__getitem__(name)

    def __contains__(self, name: object) -> bool:
        self._seen.add((self._table, str(name)))
        return super().__contains__(name)

    def get(self, name: str, default: Any = None) -> Any:
        self._seen.add((self._table, name))
        return super().get(name, default)

    def pop(self, name: str, *default: Any) -> Any:
        self._seen.add((self._table, name))
        return super().pop(name, *default)


def _recording(value: object, path: str, seen: set[Key], *, in_array: bool = False) -> Any:
    """*value* as it was read, with each table of it replaced by a :class:`_Recording` one."""
    if isinstance(value, list):
        return [_recording(item, path, seen, in_array=True) for item in value]
    if not isinstance(value, dict):
        return value
    table = f'[[{path}]]' if in_array else f'[{path}]' if path else ''
    values = {
        name: _recording(inner, f'{path}.{name}' if path else name, seen)
        for name, inner in value.items()
    }
    return _Recording(table, values, seen)


def _unstamped_keys() -> set[Key]:
    """The keys a file without the stamp may hold, the stamp itself apart."""
    known = {(table, name) for table, names in spec._KNOWN_KEYS.items() for name in names}
    return known - spec._STAMPED_KEYS - {('', 'convoy_schema')}


def _unstamped_file() -> dict[str, Any]:
    """A series file without the stamp that holds every key such a file may hold."""
    file = _file()
    del file['convoy_schema']
    for (table, name), value in _SAMPLES.items():
        if (table, name) not in spec._STAMPED_KEYS | {('', 'convoy_schema')}:
            _table_of(file, table).setdefault(name, copy.deepcopy(value))
    assert [key for key in _unstamped_keys() if key[1] not in _table_of(file, key[0])] == []
    return file


def _required_file() -> dict[str, Any]:
    """A series file without the stamp that holds every key the run requires and no other."""
    file = _file()
    del file['convoy_schema']
    return file


def _required_gate_file() -> dict[str, Any]:
    """A file that holds every key the gate requires and no other."""
    return {'series': {'id': 's'}, 'checks': [{'name': 'c', 'run': 'exit 0', 'blocking': True}]}


# Looked up in a table of the file although it is no key of that table, each with why.
_LOOKED_UP_AND_NOT_KNOWN: dict[Key, str] = {
    ('', 'check'): 'the gate looks for a table of this name, [[checks]] misspelt, to refuse it',
    ('[[prs]]', 'budget'): 'a budget on a PR is refused in words of its own',
    ('[[prs]]', 'budgets'): 'a budget on a PR is refused in words of its own',
}


# Each loader on a file with every key, so that each branch for a key that is there is taken,
# and on one with the required keys alone, for what is read when a key is left out.
@pytest.mark.parametrize(
    ('load', 'make', 'reached'),
    [
        # The run's loader reads every table, so it looks up every key the file holds.
        (load_series, _unstamped_file, _unstamped_keys),
        # The gate's reads [[prs]] only for phases_from, which the file has.
        (load_gate_spec, _unstamped_file, lambda: {('[[checks]]', 'pins'), ('[[prs]]', 'phase')}),
        (load_series, _required_file, lambda: {('[[checks]]', 'run'), ('[[prs]]', 'phase')}),
        (load_gate_spec, _required_gate_file, lambda: {('[[checks]]', 'run')}),
    ],
    ids=['series, every key', 'gate, every key', 'series, required', 'gate, required'],
)
def test_a_loader_looks_up_no_key_that_is_not_known(
    load: Callable[..., object],
    make: Callable[[], dict[str, Any]],
    reached: Callable[[], set[Key]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other side of the comparison with the lists: a parser cannot read a key unlisted."""
    text = tomli_w.dumps(make())
    seen: set[Key] = set()
    read = spec._read_toml
    monkeypatch.setattr(spec, '_read_toml', lambda text: _recording(read(text), '', seen))

    load(text, env={})

    assert sorted(reached() - seen) == []
    looked_up = {(table, name) for table, name in seen if table in spec._KNOWN_KEYS}
    unknown = {(table, name) for table, name in looked_up if name not in spec._KNOWN_KEYS[table]}
    assert sorted(unknown - _LOOKED_UP_AND_NOT_KNOWN.keys()) == []


# --- the file of the machine ----------------------------------------------------------------

_MACHINE = ('#### Settings of the machine',)
# What reads each key of ``machine.toml``, from the settings a gate gets.
_MACHINE_READS: dict[Key, Callable[[SlotSettings], object]] = {
    ('[gate]', 'slots'): lambda settings: settings.slots,
    ('[gate]', 'wait_seconds'): lambda settings: settings.wait_seconds,
    ('[gate]', 'hook_waits_for_slot'): lambda settings: settings.hook_waits_for_slot,
}
# A value of each key that is not its default, and one it does not take.
_MACHINE_SAMPLES: dict[Key, tuple[object, object]] = {
    ('[gate]', 'slots'): (3, -1),
    ('[gate]', 'wait_seconds'): (7, 'long'),
    ('[gate]', 'hook_waits_for_slot'): (False, 0),
}


def _machine_settings(folder: Path, table: dict[str, object]) -> SlotSettings:
    (folder / 'machine.toml').write_text(tomli_w.dumps({'gate': table}), encoding='utf-8')
    return read_settings(folder, {})


def test_the_keys_of_the_machines_file_are_those_that_are_read() -> None:
    documented = sorted(key for key, _, _ in _documented(_MACHINE))
    assert documented == sorted([('', 'convoy_schema'), *_MACHINE_READS])
    assert {name for _, name in _MACHINE_READS} == set(gate_slot._KEYS)


def test_no_key_of_the_machines_file_is_read_in_a_series_file() -> None:
    for _, name in _MACHINE_READS:
        assert name not in spec._KNOWN_KEYS['[gate]']
        with pytest.raises(SpecError, match=name):
            load_gate_spec(_with(('[gate]', name), 1), env={})


@pytest.mark.parametrize('key', sorted(_MACHINE_READS), ids=' '.join)
def test_each_key_of_the_machines_file_is_read_as_it_is_documented(
    key: Key, tmp_path: Path
) -> None:
    """Its value, the default the document gives, and that default for a value it does not take."""
    ((values, default),) = [(v, d) for k, v, d in _documented(_MACHINE) if k == key]
    value, wrong = _MACHINE_SAMPLES[key]
    read = _MACHINE_READS[key]
    taken = _machine_settings(tmp_path, {key[1]: value})
    assert (read(taken), taken.advisories) == (value, ())
    written = re.match(r'(none|`([^`]*)`)', default)
    assert written, default
    expected = 'none' if written[2] is None else written[2]
    assert _whole(read(_machine_settings(tmp_path, {}))) == expected
    refused = _machine_settings(tmp_path, {key[1]: wrong})
    assert _whole(read(refused)) == expected
    [advisory] = refused.advisories
    assert key[1] in advisory.message
    closed = {'true', 'false'} if isinstance(value, bool) else set()
    assert set(re.findall(r'`([^`]*)`', values)) == closed


# --- the file of the account ----------------------------------------------------------------

_ACCOUNT = ('#### Settings of the account',)
_KEEP = 'store_keep_days'
# What reads each key of ``config.toml``, a folder as the document writes one.
_ACCOUNT_READS: dict[str, Callable[[AccountSettings], object]] = {
    'record': lambda settings: settings.record,
    'store': lambda settings: _folder(settings.store),
    _KEEP: lambda settings: settings.store_keep_days or 'forever',
    'series_state': lambda settings: _folder(settings.series_state),
    'notice_command': lambda settings: settings.notice_command,
}
# A value of each key that is not its default, and one it does not take.
_ACCOUNT_SAMPLES: dict[str, tuple[object, object]] = {
    'record': (False, 1),
    'store': ('records/', ''),
    _KEEP: (7, 0),
    'series_state': ('state/', 5),
    'notice_command': ('tell me', ['tell', 'me']),
}


def _folder(path: Path | None) -> str:
    assert path is not None
    return f'{path.name}/'


def _account(home: Path, values: dict[str, object]) -> AccountSettings:
    (home / 'config.toml').write_text(tomli_w.dumps(values), encoding='utf-8')
    return read_account({'CONVOY_HOME': str(home)})


def test_the_keys_of_the_accounts_file_are_those_that_are_read() -> None:
    documented = sorted(key for key, _, _ in _documented(_ACCOUNT))
    assert documented == sorted(('', key) for key in ('convoy_schema', *_ACCOUNT_READS))
    assert {'convoy_schema', *_ACCOUNT_READS} == ACCOUNT_KEYS


def test_the_accounts_file_takes_no_other_key_with_the_stamp_or_without(tmp_path: Path) -> None:
    for stamp in ({}, {'convoy_schema': 1}):
        assert _account(tmp_path, stamp).written == stamp.keys()
        with pytest.raises(SpecError, match="'recrod'; did you mean 'record'"):
            _account(tmp_path, {**stamp, 'recrod': False})


def test_no_key_of_the_accounts_file_is_read_in_a_series_file() -> None:
    for name in _ACCOUNT_READS:
        with pytest.raises(SpecError, match=name):
            load_gate_spec(_with(('', name), 1), env={})


@pytest.mark.parametrize('key', sorted(_ACCOUNT_READS))
def test_each_key_of_the_accounts_file_is_read_as_it_is_documented(
    key: str, tmp_path: Path
) -> None:
    """Its value, the default the document gives, and the refusal of a value it does not take."""
    ((values, default),) = [(v, d) for k, v, d in _documented(_ACCOUNT) if k == ('', key)]
    value, wrong = _ACCOUNT_SAMPLES[key]
    read = _ACCOUNT_READS[key]
    assert read(_account(tmp_path, {key: value})) == value
    written = re.match(r'(none|`([^`]*)`)', default)
    assert written, default
    expected = 'none' if written[2] is None else written[2]
    assert _whole(read(_account(tmp_path, {}))) == expected
    with pytest.raises(SpecError, match=key):
        _account(tmp_path, {key: wrong})
    closed = {'record': {'true', 'false'}, _KEEP: {'"forever"'}}.get(key, set())
    assert set(re.findall(r'`([^`]*)`', values)) == closed
    if key == _KEEP:
        assert read(_account(tmp_path, {key: 'forever'})) == 'forever'
