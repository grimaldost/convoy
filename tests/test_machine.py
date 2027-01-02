"""Tests for the folder the accounts of a machine share, and the command that makes it.

What another account may do is read from the rights the folder and its parts have, since a test
runs as one account alone.
"""

import ctypes
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from convoy.core.exit_codes import EXIT_OK, EXIT_USAGE
from convoy.interface import machine
from convoy.interface.cli import app
from convoy.interface.file_lock import open_file, release, remove, try_lock
from convoy.interface.gate_service import machine_slots
from convoy.interface.gate_slot import SlotSettings, read_settings
from convoy.interface.machine import (
    MachineFolderError,
    init_machine,
    machine_folder,
    shared_folder,
    system_folder,
)


@pytest.fixture
def folder() -> Path:
    """Where this test's machine has its folder; the suite sets the variable."""
    return Path(os.environ['CONVOY_MACHINE_DIR'])


def _init(*options: str) -> tuple[int, str, str]:
    done = CliRunner().invoke(app, ['machine', 'init', *options])
    return done.exit_code, done.stdout, done.stderr


def _rights(path: Path) -> str:
    """The rights of *path* as Windows writes them, in its own notation."""
    with tempfile.TemporaryDirectory() as elsewhere:
        saved = Path(elsewhere, 'rights')
        subprocess.run(['icacls', str(path), '/save', str(saved)], check=True, capture_output=True)
        return saved.read_text('utf-16-le').splitlines()[1]


def _identifier(account: str) -> str:
    """The security identifier of *account*, which Windows writes as two letters when it is one
    that every machine has: ``LA`` for the built-in administrator, which a test may run as.
    """
    if sys.platform != 'win32':
        raise AssertionError('only Windows has them')
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    sid, text = ctypes.c_void_p(), ctypes.c_wchar_p()
    if not advapi32.ConvertStringSidToSidW(ctypes.c_wchar_p(account), ctypes.byref(sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    assert advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text))
    return text.value or ''


_EVERYBODY = 'S-1-5-11'
# Of the names Windows has for what an account may do, the one it writes for convoy's rights.
_NAMED_RIGHTS = {'FA': 0x1F01FF}
_ENTRY = re.compile(r'\((A|D);((?:[A-Z]{2})*);(FA|0x[0-9a-f]+);;;([^;)]+)\)')


def _entries(path: Path) -> list[tuple[str, frozenset[str], int, str]]:
    """Each entry of the rights of *path*: its kind, its flags, what may be done, and by whom."""
    rules = _rights(path).partition('(')[1:]
    found = _ENTRY.findall(''.join(rules))
    assert len(found) == ''.join(rules).count('('), rules
    return [
        (
            kind,
            frozenset(re.findall('..', flags)),
            _NAMED_RIGHTS.get(may) or int(may, 16),
            _identifier(account),
        )
        for kind, flags, may, account in found
    ]


def _only_its_maker_writes(path: Path) -> bool:
    if sys.platform != 'win32':
        return path.stat().st_mode & 0o022 == 0 and path.stat().st_mode & 0o044 == 0o044
    inside = frozenset({'OI', 'CI'} if path.is_dir() else ())
    mine = ('A', inside, 0x1F01FF, machine._my_id())
    everybody = ('A', inside, 0x1200A9, _EVERYBODY)  # to read and to run, no more
    given = _entries(path)
    return 'P' in _rights(path).partition('(')[0] and sorted(given, key=str) == sorted(
        [mine, everybody], key=str
    )


# An account of this machine, or of another, that is neither this one nor the system's.
_STRANGER = 'S-1-5-21-1-2-3-1001' if sys.platform == 'win32' else '54321'


def _belongs_to(monkeypatch: pytest.MonkeyPatch, owner: str, *paths: Path) -> None:
    """Have the system say that each of *paths* belongs to *owner*."""
    ask = machine._ask

    def said(path: Path) -> machine._Part | None:
        part = ask(path)
        return replace(part, owner=owner) if part is not None and path in paths else part

    monkeypatch.setattr(machine, '_ask', said)


def _link(path: Path, target: Path) -> None:
    """Make *path* lead to the folder *target*, as any account of each system can."""
    if sys.platform == 'win32':
        importlib.import_module('_winapi').CreateJunction(str(target), str(path))
    else:
        path.symlink_to(target)


def _state(*paths: Path) -> list[object]:
    """What a refusal must leave as it was: the rights of *paths* and what lies in them."""
    return [
        (
            _rights(path) if sys.platform == 'win32' else path.stat().st_mode,
            path.read_bytes() if path.is_file() else sorted(path.iterdir()),
        )
        for path in paths
    ]


_PARTS = ('folder', 'machine.toml', 'slots')
# One of the parts, and the one the folder lacks, or none.
_ONE_OF = [(name, lacks) for name in _PARTS for lacks in ('', *_PARTS[1:]) if name != lacks]


def _part(folder: Path, name: str) -> Path:
    return folder if name == 'folder' else folder / name


def _for_the_system() -> dict[str, str]:
    """What convoy is started with where nobody moved the folder of the machine."""
    return {name: value for name, value in os.environ.items() if name != 'CONVOY_MACHINE_DIR'}


def test_the_command_makes_the_folder_the_file_and_the_slots(folder: Path) -> None:
    code, out, _ = _init('--json')
    assert code == EXIT_OK
    said = json.loads(out)
    assert (said['outcome'], said['folder']) == ('created', str(folder))
    assert (said['ok'], said['exit_code']) == (True, EXIT_OK)
    assert sorted(path.name for path in folder.iterdir()) == ['machine.toml', 'slots']
    assert shared_folder(os.environ) == (folder, '')
    # What the file it makes says is the default of every key.
    assert read_settings(folder, {}) == SlotSettings()


def test_no_other_account_may_write_the_file_nor_replace_it(folder: Path) -> None:
    old = None if sys.platform == 'win32' else os.umask(0)
    try:
        _init()
    finally:
        if old is not None:
            os.umask(old)
    assert _only_its_maker_writes(folder / 'machine.toml')
    assert _only_its_maker_writes(folder)
    (folder / 'machine.toml').write_text('[gate]\nslots = 2\n', encoding='utf-8')
    assert read_settings(folder, {}).slots == 2


def test_every_account_may_write_in_the_slots(folder: Path) -> None:
    old = None if sys.platform == 'win32' else os.umask(0o077)
    try:
        _init()
    finally:
        if old is not None:
            os.umask(old)
    if sys.platform != 'win32':
        assert (folder / 'slots').stat().st_mode & 0o7777 == 0o1777
        assert folder.stat().st_mode & 0o055 == 0o055, 'nobody else can enter it'
        return
    slots = folder / 'slots'
    others = [entry[:3] for entry in _entries(slots) if entry[3] == _EVERYBODY]
    # The right to delete, 0x10000, is for what lies in it alone.
    assert others == [
        ('A', frozenset(), 0x1201BF),
        ('A', frozenset({'OI', 'CI', 'IO'}), 0x1301BF),
    ]
    made = slots / 'slot-1.lock'
    made.touch()
    assert ('A', frozenset({'ID'}), 0x1301BF, _EVERYBODY) in _entries(made)


def test_a_folder_that_has_all_its_parts_is_left_as_it_is(folder: Path) -> None:
    _init()
    (folder / 'machine.toml').write_text('[gate]\nslots = 3\n', encoding='utf-8')
    if sys.platform != 'win32':
        (folder / 'machine.toml').chmod(0o640)
    before = [(path.stat().st_mtime_ns, path.stat().st_mode) for path in sorted(folder.iterdir())]
    code, out, _ = _init('--json')
    assert (code, json.loads(out)['outcome']) == (EXIT_OK, 'exists')
    assert [
        (path.stat().st_mtime_ns, path.stat().st_mode) for path in sorted(folder.iterdir())
    ] == before


@pytest.mark.parametrize('lacks', ['machine.toml', 'slots'])
def test_a_part_that_is_missing_is_made_and_the_other_is_kept(folder: Path, lacks: str) -> None:
    _init()
    (folder / 'machine.toml').write_text('[gate]\nslots = 3\n', encoding='utf-8')
    if lacks == 'slots':
        (folder / 'slots').rmdir()
    else:
        (folder / 'machine.toml').unlink()
    code, out, _ = _init()
    assert (code, out) == (EXIT_OK, 'created\n')
    assert read_settings(folder, {}).slots == (3 if lacks == 'slots' else 1)
    assert (folder / 'slots').is_dir()
    assert _only_its_maker_writes(folder / 'machine.toml')


def test_a_folder_made_by_hand_gets_the_rights_it_needs(folder: Path) -> None:
    folder.mkdir()
    if sys.platform != 'win32':
        folder.chmod(0o777)
    code, out, _ = _init()
    assert (code, out) == (EXIT_OK, 'created\n')
    assert _only_its_maker_writes(folder)
    assert _only_its_maker_writes(folder / 'machine.toml')


@pytest.mark.skipif(sys.platform != 'win32', reason='the rights of Windows')
def test_no_other_account_takes_the_slots_away(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked as one of the others: this account keeps no more than what they all get."""
    if machine._runs_as_administrator():
        pytest.skip(
            "a process with an administrator's rights may hold privileges that pass over the "
            'rights of a folder, so it cannot stand for an ordinary account'
        )
    _init()
    slots = folder / 'slots'
    with monkeypatch.context() as other:
        other.setattr(machine, '_my_id', lambda: 'S-1-5-18')
        with machine._held(slots) as part:
            machine._let_all_use(part)
        for path in (folder / 'machine.toml', folder):
            with machine._held(path) as part:
                machine._let_all_read(part)
    try:
        for take in (
            lambda: slots.rename(tmp_path / 'slots'),
            lambda: slots.rename(folder / 'other'),
            slots.rmdir,
            lambda: (folder / 'machine.toml').unlink(),
        ):
            with pytest.raises(PermissionError):
                take()
        lock = slots / 'slot-1.lock'
        for _ in range(2):  # made, and then found
            fd = open_file(lock, create=True)
            assert try_lock(fd)
            release(fd)
        lock.rename(slots / 'slot-2.lock')
        fd = open_file(slots / 'slot-2.lock')
        assert try_lock(fd)
        remove(fd, slots / 'slot-2.lock')
        assert list(slots.iterdir()) == []
    finally:
        for path in (folder, slots):  # its owner may always set the rights again
            # A right that did not hold lets a folder be moved or removed above.
            with suppress(FileNotFoundError), machine._held(path) as part:
                machine._let_all_read(part)


@pytest.mark.skipif(sys.platform != 'win32', reason='the accounts of Windows')
def test_an_account_that_windows_writes_as_two_letters_is_read_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As that of a machine where the suite runs as the built-in administrator."""
    administrator = _identifier('LA')
    assert re.fullmatch(r'S-1-5-21-\d+-\d+-\d+-500', administrator)
    assert _identifier(administrator) == administrator
    path = tmp_path / 'file'
    path.touch()
    monkeypatch.setattr(machine, '_my_id', lambda: administrator)
    with machine._held(path) as part:
        machine._let_all_read(part)
    assert ';;;LA)' in _rights(path)
    assert _only_its_maker_writes(path)


@pytest.mark.parametrize(('name', 'lacks'), _ONE_OF)
def test_a_part_of_another_account_is_refused_and_nothing_is_changed(
    folder: Path, monkeypatch: pytest.MonkeyPatch, name: str, lacks: str
) -> None:
    """Its owner could give itself every right again, and change what every account relies on."""
    _by_hand(folder, lacks)
    there = [folder, *folder.iterdir()]
    before = _state(*there)
    foreign = _part(folder, name)
    _belongs_to(monkeypatch, _STRANGER, foreign)
    code, out, err = _init('--json')
    assert (code, json.loads(out)['outcome']) == (EXIT_USAGE, 'usage')
    assert f'{foreign} belongs to another account ({_STRANGER})' in json.loads(out)['error']
    assert f'{foreign} belongs to another account' in err
    assert _state(*there) == before


def _by_hand(folder: Path, lacks: str) -> None:
    """A folder somebody made without the command, with no *lacks*."""
    folder.mkdir()
    if lacks != 'machine.toml':
        (folder / 'machine.toml').write_text('[gate]\nslots = 3\n', encoding='utf-8')
    if lacks != 'slots':
        (folder / 'slots').mkdir()


@pytest.mark.parametrize(
    ('name', 'lacks', 'seen'),
    # In a folder that has all its parts nothing is made, so there is no second look.
    [(name, lacks, seen) for name, lacks in _ONE_OF for seen in (True, False) if seen or lacks],
)
def test_a_part_that_is_a_link_is_refused_and_its_target_left_alone(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, lacks: str, seen: bool
) -> None:
    """Also one that took the place of the part after the first look, which then saw no link."""
    target = tmp_path / 'private'
    _by_hand(target, lacks)
    if sys.platform != 'win32':
        target.chmod(0o700)
    link = _part(folder, name)
    if name == 'folder':
        folder.parent.mkdir(exist_ok=True)
    else:
        _by_hand(folder, lacks)
        (link.rmdir if name == 'slots' else link.unlink)()
    _link(link, target)
    there = [target, *target.iterdir(), folder]
    before = _state(*there)
    if not seen:
        ask = machine._ask

        def too_early(path: Path) -> machine._Part | None:
            part = ask(path)
            return replace(part, is_link=False) if part is not None else None

        monkeypatch.setattr(machine, '_ask', too_early)
    code, out, _ = _init('--json')
    assert (code, json.loads(out)['outcome']) == (EXIT_USAGE, 'usage')
    assert f'{link} is a link or a junction' in json.loads(out)['error']
    assert _state(*there) == before


def test_a_file_with_a_second_name_gets_no_new_rights(folder: Path, tmp_path: Path) -> None:
    """Somebody may have given one of this account's private files the name of the settings."""
    private = tmp_path / 'private'
    private.write_text('a secret', encoding='utf-8')
    if sys.platform != 'win32':
        private.chmod(0o600)
    folder.mkdir()
    (folder / 'machine.toml').hardlink_to(private)
    before = _state(private)
    with pytest.raises(MachineFolderError, match='more than one name'):
        init_machine(os.environ)
    assert _state(private) == before
    assert [path.name for path in folder.iterdir()] == ['machine.toml']


@pytest.mark.parametrize('in_the_way', ['folder', 'machine.toml', 'slots'])
def test_what_cannot_be_made_is_a_usage_refusal_that_names_the_folder(
    folder: Path, in_the_way: str
) -> None:
    if in_the_way == 'folder':
        folder.write_text('a file', encoding='utf-8')
    else:
        folder.mkdir()
        if in_the_way == 'slots':
            (folder / 'slots').write_text('a file', encoding='utf-8')
        else:
            (folder / 'machine.toml').mkdir()
    code, out, err = _init('--json')
    said = json.loads(out)
    assert (code, said['exit_code'], said['outcome'], said['ok']) == (
        EXIT_USAGE,
        EXIT_USAGE,
        'usage',
        False,
    )
    assert str(folder) in said['error'] and str(folder) in err
    assert _init()[:2] == (EXIT_USAGE, 'usage\n')


def test_the_command_says_which_file_counts_from_then_on(folder: Path, tmp_path: Path) -> None:
    _, _, err = _init()
    assert f'{folder / "machine.toml"} is used in place of the machine.toml of every account' in err
    assert 'no longer read' not in err
    own = Path(os.environ['CONVOY_HOME']) / 'machine.toml'
    own.write_text('[gate]\nslots = 2\n', encoding='utf-8')
    code, out, err = _init('--json')
    assert (code, json.loads(out)['unread_file']) == (EXIT_OK, str(own))
    assert str(own) in err


def test_the_command_needs_no_home(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As a service account may have none."""

    def unknown() -> Path:
        raise RuntimeError('no home folder')

    monkeypatch.delenv('CONVOY_HOME')
    monkeypatch.setattr(Path, 'home', unknown)
    assert _init()[:2] == (EXIT_OK, 'created\n')


def test_each_system_has_a_place_for_the_folder_and_the_variable_moves_it(tmp_path: Path) -> None:
    assert system_folder({}, platform='linux').as_posix() == '/var/lib/convoy'
    mac = system_folder({}, platform='darwin')
    assert mac.as_posix() == '/Library/Application Support/convoy'
    for name in ('ProgramData', 'PROGRAMDATA'):
        assert system_folder({name: str(tmp_path)}, platform='win32') == tmp_path / 'convoy'
    assert system_folder({}, platform='win32') == Path('C:\\ProgramData', 'convoy')
    assert machine_folder({'CONVOY_MACHINE_DIR': str(tmp_path)}) == tmp_path
    assert machine_folder({'CONVOY_MACHINE_DIR': ''}) != Path()


def test_a_folder_without_its_slots_is_none(folder: Path) -> None:
    missing = (None, f'this machine has no folder for its slots ({folder})')
    assert shared_folder(os.environ) == missing
    folder.mkdir()
    (folder / 'machine.toml').write_text('', encoding='utf-8')
    assert shared_folder(os.environ) == missing
    assert shared_folder(_for_the_system()) == missing


# --- what a gate takes for the folder of the machine ----------------------------------------


def _told(env: dict[str, str], tmp_path: Path) -> tuple[list[str], str]:
    """What a gate says of the slots, and the file by which its checks know it."""
    with machine_slots(env).turn('a', tmp_path) as got:
        assert got.waited_s == 0
        assert all(advisory.kind == 'slot' for advisory in got.advisories)
        return [advisory.message for advisory in got.advisories], str(
            got.check_env['CONVOY_GATE_RUN']
        )


def _complete(folder: Path) -> dict[str, str]:
    """Make *folder* in the system's place; what convoy is started with there."""
    _init()
    (folder / 'machine.toml').write_text('[gate]\nwait_seconds = 7\n', encoding='utf-8')
    env = _for_the_system()
    assert machine_folder(env) == folder
    return env


@pytest.mark.parametrize('owner', ['', *sorted(machine._SYSTEM_OWNERS)], ids=str)
def test_a_folder_of_this_account_or_of_the_system_s_own_is_taken(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    env = _complete(folder)
    if owner:
        _belongs_to(monkeypatch, owner, *(_part(folder, name) for name in _PARTS))
    assert shared_folder(env) == (folder, '')
    told, run = _told(env, tmp_path)
    assert told == [] and run.startswith(str(folder / 'slots'))


@pytest.mark.parametrize('name', _PARTS)
def test_a_folder_in_the_system_s_place_that_another_account_made_is_not_taken(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Any account may make one there on Windows, and would set the slots of all the others."""
    env = _complete(folder)
    foreign = _part(folder, name)
    _belongs_to(monkeypatch, _STRANGER, foreign)
    [told], run = _told(env, tmp_path)
    assert f'{foreign} belongs to another account ({_STRANGER})' in told
    assert 'convoy machine init' in told and 'has no folder' not in told
    assert run.startswith(os.environ['CONVOY_HOME'])
    assert machine_slots(env)._settings.wait_seconds is None, 'its file was read'
    assert list((folder / 'slots').iterdir()) == []


@pytest.mark.parametrize('name', _PARTS)
def test_a_folder_in_the_system_s_place_with_a_link_is_not_taken(
    folder: Path, tmp_path: Path, name: str
) -> None:
    env = _complete(folder)
    part = _part(folder, name)
    part.rename(tmp_path / 'elsewhere')
    if name == 'machine.toml':
        (tmp_path / 'elsewhere').unlink()
        (tmp_path / 'elsewhere').mkdir()
    _link(part, tmp_path / 'elsewhere')
    [told], run = _told(env, tmp_path)
    assert f'{part} is a link or a junction' in told
    assert run.startswith(os.environ['CONVOY_HOME'])


def test_a_folder_in_the_system_s_place_that_cannot_be_examined_is_not_taken(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _complete(folder)

    def refused(path: Path) -> machine._Part | None:
        raise PermissionError(13, 'not for you', str(path))

    monkeypatch.setattr(machine, '_ask', refused)
    [told], run = _told(env, tmp_path)
    assert f'{folder} cannot be examined' in told and 'not for you' in told
    assert run.startswith(os.environ['CONVOY_HOME'])


def test_a_folder_the_variable_names_is_taken_as_it_is(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever runs the gate chose it."""
    _init()
    _belongs_to(monkeypatch, _STRANGER, *(_part(folder, name) for name in _PARTS))
    told, run = _told(dict(os.environ), tmp_path)
    assert told == [] and run.startswith(str(folder / 'slots'))


def test_the_system_says_whose_its_own_files_are(tmp_path: Path) -> None:
    """Asked of the real system: what this account makes, and what it did not make."""
    path = tmp_path / 'mine'
    path.mkdir()
    mine, nothing = machine._ask(path), machine._ask(tmp_path / 'nothing')
    assert nothing is None
    assert mine is not None and (mine.is_link, mine.kind) == (False, 'folder')
    # The group of the administrators, when this runs with an administrator's rights.
    assert mine.owner in {machine._my_id(), *machine._SYSTEM_OWNERS}
    _link(tmp_path / 'link', path)
    link = machine._ask(tmp_path / 'link')
    assert link is not None and link.is_link
    if sys.platform == 'win32':
        # Windows itself belongs to the account that installs its updates.
        system = machine._ask(Path(os.environ['SYSTEMROOT'], 'System32', 'kernel32.dll'))
        assert system is not None and system.owner.startswith('S-1-5-80-')


@pytest.mark.skipif(sys.platform != 'win32', reason='root makes what belongs to root')
def test_what_an_administrator_makes_belongs_to_the_administrators(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By that the gates of another account tell it from a folder that anybody made."""
    if not machine._runs_as_administrator():
        # Anybody else is refused when it is tried, and may give a file to itself.
        monkeypatch.setattr(machine, '_runs_as_administrator', lambda: True)
        with pytest.raises(MachineFolderError, match='cannot be made'):
            init_machine(os.environ)
        monkeypatch.setattr(machine, '_ADMINISTRATORS', machine._my_id())
    assert init_machine(os.environ).made
    parts = [machine._ask(_part(folder, name)) for name in _PARTS]
    assert [part and part.owner for part in parts] == [machine._ADMINISTRATORS] * 3


def test_the_folder_and_each_of_its_parts_are_given_to_the_system(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that stayed with its account would keep the gates of the others from the folder."""
    give = machine._give_to_the_system
    given: list[Path] = []

    def noted(path: Path) -> None:
        given.append(path)
        give(path)

    monkeypatch.setattr(machine, '_give_to_the_system', noted)
    assert init_machine(os.environ).made
    assert given == [folder, folder / 'machine.toml', folder / 'slots']


def test_the_command_says_when_the_gates_of_other_accounts_will_not_take_the_folder(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when it was made without an administrator's rights, which Windows lets any account do."""
    if machine._my_id() in machine._SYSTEM_OWNERS:
        pytest.skip('what root makes is taken by every account')
    monkeypatch.delenv('CONVOY_MACHINE_DIR')
    parts = [_part(folder, name) for name in _PARTS]
    # Not left to the system: what an administrator makes may belong to their group.
    _belongs_to(monkeypatch, machine._my_id(), *parts)
    own = Path(os.environ['CONVOY_HOME']) / 'machine.toml'
    own.write_text('', encoding='utf-8')
    for outcome in ('created', 'exists'):
        code, out, err = _init()
        assert (code, out) == (EXIT_OK, f'{outcome}\n')
        assert f'the gates of other accounts do not take {folder}' in err
        assert 'of every account' not in err
        assert f'{own} is no longer read' in err
    _belongs_to(monkeypatch, min(machine._SYSTEM_OWNERS), *parts)
    _, _, err = _init()
    assert 'is used in place of the machine.toml of every account' in err
    assert 'other accounts do not' not in err
