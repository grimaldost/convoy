"""Tests for the folder the accounts of a machine share, and the command that makes it.

What another account may do is read from the rights the folder and its parts have, since a test
runs as one account alone.
"""

import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from convoy.core.exit_codes import EXIT_OK, EXIT_USAGE
from convoy.interface import machine
from convoy.interface.cli import app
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
    mine = ('A', inside, 0x1F01FF, machine._my_sid())
    everybody = ('A', inside, 0x1200A9, _EVERYBODY)  # to read and to run, no more
    given = _entries(path)
    return 'P' in _rights(path).partition('(')[0] and sorted(given, key=str) == sorted(
        [mine, everybody], key=str
    )


def test_the_command_makes_the_folder_the_file_and_the_slots(folder: Path) -> None:
    code, out, _ = _init('--json')
    assert code == EXIT_OK
    said = json.loads(out)
    assert (said['outcome'], said['folder']) == ('created', str(folder))
    assert (said['ok'], said['exit_code']) == (True, EXIT_OK)
    assert sorted(path.name for path in folder.iterdir()) == ['machine.toml', 'slots']
    assert shared_folder(os.environ) == folder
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
    everybody = ('A', frozenset({'OI', 'CI'}), 0x1301BF, _EVERYBODY)
    assert everybody in _entries(folder / 'slots')
    made = folder / 'slots' / 'slot-1.lock'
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
    monkeypatch.setattr(machine, '_my_sid', lambda: administrator)
    machine._let_all_read(path)
    assert ';;;LA)' in _rights(path)
    assert _only_its_maker_writes(path)


def test_a_folder_of_another_account_is_refused(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its owner could give itself every right again, and put another file there."""
    folder.mkdir()
    monkeypatch.setattr(machine, '_is_mine', lambda path: False)
    with pytest.raises(MachineFolderError, match='another account'):
        init_machine(os.environ)
    assert list(folder.iterdir()) == []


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
    assert shared_folder(os.environ) is None
    folder.mkdir()
    (folder / 'machine.toml').write_text('', encoding='utf-8')
    assert shared_folder(os.environ) is None
