"""Tests for the store of an account: where it is, its settings, what a gate leaves and the pruning.

The gates are real ones of ``convoy gate``, ``convoy_gate`` and the hook, and every store is one
the test made.
"""

import asyncio
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS
from survivors import wait_for_file
from typer.testing import CliRunner

import convoy.interface.cli as cli
import convoy.interface.mcp.server as srv
from convoy.core.coverage import Question, cover
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.interface import gate_record, machine, verdict_store
from convoy.interface.file_lock import open_file, release, try_lock
from convoy.interface.hook import HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT, run_hook
from convoy.interface.verdict_store import read_account
from convoy.interface.verify_service import read_results, read_series

_PY = Path(sys.executable).as_posix()


def _home() -> Path:
    return Path(os.environ['CONVOY_HOME'])


def _store() -> Path:
    return _home() / 'store'


def _config(text: str) -> Path:
    path = _home() / 'config.toml'
    path.write_text(text, encoding='utf-8')
    return path


class _Project:
    """A workspace with a gate file beside it, whose checks are scripts beside it too."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace = root / 'workspace'
        self.workspace.mkdir()
        self.file = root / 'gate.toml'
        self._tables: list[str] = []

    def check(self, name: str, script: str = 'print("fine")', extra: str = '') -> None:
        path = self.root / f'check-{len(self._tables)}.py'
        path.write_text(script, encoding='utf-8')
        self._tables.append(
            f'[[checks]]\nname = "{name}"\nrun = \'"{_PY}" "{path.as_posix()}"\'\n'
            f'blocking = true\n{extra}'
        )
        self.file.write_text(self.text(), encoding='utf-8')

    def text(self) -> str:
        return 'convoy_schema = 1\n[series]\nid = "stored"\n\n' + '\n'.join(self._tables)

    def arguments(self, *arguments: str | Path) -> list[str]:
        return ['gate', str(self.file), '-w', str(self.workspace), '--json', *map(str, arguments)]

    def gate(self, *arguments: str | Path) -> tuple[int, dict[str, Any]]:
        result = CliRunner().invoke(cli.app, self.arguments(*arguments))
        assert result.stdout, result.stderr
        return result.exit_code, json.loads(result.stdout)

    def call(self, **arguments: Any) -> dict[str, Any]:
        return asyncio.run(srv.convoy_gate(str(self.workspace), str(self.file), **arguments))

    def fire(self, **event: Any) -> tuple[int, dict[str, Any]]:
        """One stop of a subagent in the workspace: the hook's exit code and its log line."""
        spec = self.workspace / '.convoy' / 'gate.toml'
        spec.parent.mkdir(exist_ok=True)
        spec.write_text(self.text(), encoding='utf-8')
        env = {**os.environ, 'CONVOY_TRUSTED_ROOTS': str(self.workspace)}
        payload = {
            'hook_event_name': 'SubagentStop',
            'session_id': 's',
            'agent_id': 'a',
            'cwd': str(self.workspace),
            **event,
        }
        code = run_hook(json.dumps(payload).encode(), env)
        log = (spec.parent / 'hook.log').read_text(encoding='utf-8')
        return code, json.loads(log.splitlines()[-1])


@pytest.fixture
def project(tmp_path: Path) -> _Project:
    return _Project(tmp_path)


def _lines(folder: str | Path) -> list[dict[str, Any]]:
    text = Path(folder, 'results.jsonl').read_text(encoding='utf-8')
    return [json.loads(line) for line in text.splitlines()]


def _records(told: dict[str, Any]) -> list[str]:
    return [each['message'] for each in told['advisories'] if each['kind'] == 'record']


def _fails_once(mark: Path) -> str:
    return (
        'import pathlib, sys\n'
        f'mark = pathlib.Path({str(mark)!r})\n'
        'seen = mark.exists()\n'
        'mark.touch()\n'
        'print("second" if seen else "first")\n'
        'sys.exit(0 if seen else 1)\n'
    )


def _link(link: Path, target: Path) -> None:
    """A link to the folder *target* that needs no privilege: a junction on Windows."""
    if sys.platform == 'win32':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


# --- what a gate leaves, and where --------------------------------------------------------


def test_a_gate_records_in_the_store_of_the_account(project: _Project) -> None:
    project.check('ok')
    folders = [Path(project.gate()[1]['log_dir']), Path(project.call()['log_dir'])]
    assert sorted(folders) == sorted(_store().iterdir())
    for folder in folders:
        envelope = json.loads((folder / 'envelope.json').read_text(encoding='utf-8'))
        assert envelope['run_id'] == folder.name
        assert sorted(path.name for path in folder.iterdir()) == [
            'checks',
            'envelope.json',
            'results.jsonl',
        ]


def test_a_fresh_install_records_where_the_document_says(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process of its own, with a home folder and no variable of convoy's."""
    home = tmp_path / 'user'
    home.mkdir()
    for name in ('CONVOY_HOME', 'CONVOY_GATE_LOG_ROOT'):
        monkeypatch.delenv(name, raising=False)
    for name in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(name, str(home))
    project.check('ok')
    told = subprocess.run(
        [sys.executable, '-m', 'convoy', *project.arguments()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )
    folder = Path(json.loads(told.stdout)['log_dir'])
    assert folder.parent.samefile(home / '.convoy' / 'store')
    document = Path(__file__).resolve().parents[1] / 'docs' / 'design' / '02-formats.md'
    assert '`~/.convoy/store`' in document.read_text(encoding='utf-8')


def test_a_first_line_before_a_hundred_thousand_characters_is_kept(project: _Project) -> None:
    project.check(
        'noisy', 'import sys\nprint("expected 3, got 4")\nprint("x" * 100_000)\nsys.exit(1)'
    )
    code, envelope = project.gate()
    (entry,) = envelope['checks']
    assert code == EXIT_BLOCKED
    assert 'expected 3, got 4' not in json.dumps(envelope)
    assert entry['output_truncated'] is True
    (line,) = _lines(envelope['log_dir'])
    stored = Path(line['output_path']).read_text(encoding='utf-8')
    assert stored.splitlines()[1] == 'expected 3, got 4'
    assert stored.count('x') >= 100_000


def test_a_gate_stopped_after_two_of_three_checks_leaves_two_lines(
    project: _Project, tmp_path: Path
) -> None:
    started, over = tmp_path / 'started', tmp_path / 'over'
    project.check('one')
    project.check('two')
    project.check(
        'three',
        f'import pathlib, time\npathlib.Path({str(started)!r}).touch()\n'
        f'end = time.monotonic() + {HANG_GUARD_SECONDS}\n'
        f'while not pathlib.Path({str(over)!r}).exists() and time.monotonic() < end:\n'
        '    time.sleep(0.05)\n',
    )
    process = subprocess.Popen(
        [sys.executable, '-m', 'convoy', *project.arguments()],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_file(started, process)
    finally:
        process.kill()
        process.wait(HANG_GUARD_SECONDS)
        over.touch()
    (folder,) = _store().iterdir()
    lines = _lines(folder)
    assert [line['name'] for line in lines] == ['one', 'two']
    for line in lines:
        assert line['schema_version'] == 2
        assert line['run_id'] == folder.name
        assert datetime.fromisoformat(line['ts']).utcoffset() == timedelta(0)
        assert line['key'] is None
    assert not (folder / 'envelope.json').exists()


def test_each_run_of_a_repeated_check_is_an_outcome_of_its_own(
    project: _Project, tmp_path: Path
) -> None:
    project.check('flaky', _fails_once(tmp_path / 'mark'), extra='reruns = 2\n')
    code, envelope = project.gate()
    (entry,) = envelope['checks']
    first, second = _lines(envelope['log_dir'])
    assert (code, entry['passed']) == (EXIT_OK, True)
    assert [(line['passed'], line['class']) for line in (first, second)] == [
        (False, 'product'),
        (True, None),
    ]
    assert (first['exit_code'], second['exit_code']) == (1, 0)
    for line, printed in ((first, 'first'), (second, 'second')):
        assert printed in Path(line['output_path']).read_text(encoding='utf-8')
        assert printed in line['output_tail']
    assert first['output_path'] != second['output_path']
    assert first['ts'] <= second['ts']
    # Each holds the runs so far, and the envelope the whole list, each with its file.
    assert first['runs'] == entry['runs'][:1]
    assert second['runs'] == entry['runs']
    assert [run['output_path'] for run in entry['runs']] == [
        first['output_path'],
        second['output_path'],
    ]


def test_the_line_of_a_run_is_there_before_the_next_run_starts(
    project: _Project, tmp_path: Path
) -> None:
    seen = tmp_path / 'seen'
    project.check(
        'looks',
        'import pathlib, sys\n'
        f'(results,) = pathlib.Path({str(_store())!r}).glob("*/results.jsonl")\n'
        f'with open({str(seen)!r}, "a") as file:\n'
        '    print(len(results.read_text(encoding="utf-8").splitlines()), file=file)\n'
        'sys.exit(1)\n',
        extra='reruns = 2\n',
    )
    project.gate()
    assert seen.read_text(encoding='utf-8').split() == ['0', '1', '2']


@pytest.mark.parametrize('how', ['killed', 'silent'])
def test_the_line_of_a_run_a_limit_ended_says_so_of_that_run(project: _Project, how: str) -> None:
    limit = 'timeout_seconds = 1\n' if how == 'killed' else 'silence_seconds = 1\n'
    project.check('hangs', f'import time\ntime.sleep({HANG_GUARD_SECONDS})', extra=limit)
    _, envelope = project.gate()
    lines = _lines(envelope['log_dir'])
    assert [line['class'] for line in lines] == ['cap' if how == 'killed' else 'silent'] * 2
    for line, run in zip(lines, envelope['checks'][0]['runs'], strict=True):
        assert (line['timed_out'], line['exit_code']) == (how == 'killed', None)
        assert line['killed_by'] is not None
        assert (line['killed_by'], line['survivor']) == (run['killed_by'], run['survivor'])


def test_a_repeat_that_ran_no_command_has_no_line(project: _Project, tmp_path: Path) -> None:
    held = tmp_path / 'held.txt'
    held.write_bytes(b'')
    project.check(
        'moves',
        f'import os, sys\nos.remove({str(held)!r})\nsys.exit(1)',
        extra=f'reruns = 1\npins = {{ "{held.as_posix()}" = "{_digest(b"")}" }}\n',
    )
    _, envelope = project.gate()
    (entry,) = envelope['checks']
    (line,) = _lines(envelope['log_dir'])
    assert entry['not_repeated'].startswith('not repeated: ')
    assert line['not_repeated'] is None
    assert line['runs'] == entry['runs']


def _digest(data: bytes) -> str:
    from hashlib import sha256

    return sha256(data).hexdigest()


def test_an_invocation_lists_the_checks_it_did_not_select(project: _Project) -> None:
    for number in range(33):
        project.check(f'c{number}', extra=f'phases = ["{"this" if number < 5 else "other"}"]\n')
    _, envelope = project.gate('--phase', 'this')
    assert [entry['name'] for entry in envelope['checks']] == [f'c{n}' for n in range(5)]
    assert [(each['name'], each['phases']) for each in envelope['left_out']] == [
        (f'c{n}', ['other']) for n in range(5, 33)
    ]


def test_the_names_convoy_makes_in_the_store_have_a_longest_length(
    project: _Project, tmp_path: Path
) -> None:
    recorder = gate_record.GateRecorder(tmp_path / 'logs')
    recorder.open(project.workspace)
    path = recorder.save_output(10**9, 'n' * 500, '', '', run=7)
    assert path is not None
    assert len(Path(path).name) == gate_record.LONGEST_LOG_NAME == 80
    project.check('ok')
    project.gate()
    (folder,) = _store().iterdir()
    assert gate_record.RUN_FOLDER.fullmatch(folder.name)
    # Nor does the name of a pruned one make a path too long that was not.
    assert len(gate_record.pruned_name(folder.name)) == len(folder.name)
    assert len(gate_record.pruned_name()) == len(folder.name)
    longest = len(f'/{folder.name}/checks/') + gate_record.LONGEST_LOG_NAME
    assert longest == 109
    document = Path(__file__).resolve().parents[1] / 'docs' / 'design' / '02-formats.md'
    assert f'{longest} characters longer than' in document.read_text(encoding='utf-8')


def _long_folder(top: Path, length: int) -> Path:
    """A folder below *top* whose whole path has *length* characters."""
    folder = top
    while (missing := length - len(str(folder))) > 0:
        step = missing - 1 if missing <= 200 else min(200, missing - 2)
        folder = folder / ('d' * max(step, 1))
    assert len(str(folder)) == length
    return folder


def test_a_path_the_system_does_not_take_is_a_record_that_is_told_as_missing(
    project: _Project, tmp_path: Path
) -> None:
    """The run folder fits and the log below it does not, unless this system takes long paths."""
    limit = 260 if sys.platform == 'win32' else os.pathconf(tmp_path, 'PC_PATH_MAX')
    store = _long_folder(tmp_path, limit - 50)
    _config(f"store = '{store}'\n")
    name = 'a-check-with-a-name-that-is-long-enough'
    project.check(name)
    try:
        (tmp_path / ('p' * 200)).mkdir()
        (tmp_path / ('p' * 200) / ('q' * 100)).touch()
        takes_long = sys.platform == 'win32'
    except OSError:
        takes_long = False
    code, envelope = project.gate()
    assert code == EXIT_OK
    (entry,) = envelope['checks']
    if takes_long:
        assert Path(entry['output_path']).is_file()
        assert _records(envelope) == []
        return
    assert Path(envelope['log_dir']).parent == store
    assert entry['output_path'] is None
    (said,) = _records(envelope)
    assert f'checks/01-{name}.log' in said
    assert 'long' in said


def test_a_run_folder_that_cannot_be_finished_is_taken_away_again(
    project: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As where the system takes the path of the folder and not that of a file in it."""

    def too_long(folder: Path) -> int:
        raise OSError(36, 'File name too long', str(folder / 'running.lock'))

    monkeypatch.setattr(gate_record, '_mark_running', too_long)
    project.check('ok')
    code, envelope = project.gate()
    assert (code, envelope['log_dir']) == (EXIT_OK, None)
    assert 'File name too long' in _records(envelope)[0]
    assert list(_store().iterdir()) == []


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows calls such a file missing')
def test_a_path_too_long_for_windows_is_told_by_its_length(tmp_path: Path) -> None:
    """Where long paths are switched on, as on many machines, no write fails for this."""
    absent = FileNotFoundError(2, 'No such file or directory')
    long, short = tmp_path / ('x' * 260), tmp_path / 'x'
    assert f'{len(str(long))} characters long' in gate_record._reason(absent, long)
    assert gate_record._reason(absent, short) == 'No such file or directory'


@contextmanager
def _closed(folder: Path) -> Iterator[None]:
    """*folder*, while this account may make nothing in it."""
    if sys.platform == 'win32':
        me = f'*{machine._my_id()}'
        deny, allow = ('/deny', f'{me}:(WD,AD)'), ('/remove:d', me)
        subprocess.run(['icacls', str(folder), *deny], check=True, capture_output=True)
    else:
        folder.chmod(0o500)
    try:
        yield
    finally:
        if sys.platform == 'win32':
            subprocess.run(['icacls', str(folder), *allow], check=True, capture_output=True)
        else:
            folder.chmod(0o700)


@pytest.mark.parametrize('surface', ['gate', 'hook'])
def test_a_store_this_account_cannot_write_in_ends_no_gate(project: _Project, surface: str) -> None:
    """In a process of its own: on Windows such a store once held the gate for ever."""
    project.check('ok')
    spec = project.workspace / '.convoy' / 'gate.toml'
    spec.parent.mkdir()
    spec.write_text(project.text(), encoding='utf-8')
    event = {'hook_event_name': 'SubagentStop', 'agent_id': 'a', 'cwd': str(project.workspace)}
    _store().mkdir()
    with _closed(_store()):
        try:
            (_store() / 'probe').mkdir()
        except PermissionError:
            pass
        else:
            (_store() / 'probe').rmdir()
            pytest.skip('this process passes over the rights of a folder')
        done = subprocess.run(
            [
                *(sys.executable, '-m', 'convoy'),
                *(project.arguments() if surface == 'gate' else ['hook']),
            ],
            input=json.dumps(event).encode(),
            capture_output=True,
            timeout=HANG_GUARD_SECONDS,
            check=False,
            env={**os.environ, 'CONVOY_TRUSTED_ROOTS': str(project.workspace)},
        )
    assert done.returncode == EXIT_OK == HOOK_EXIT_SILENT, done.stderr
    told = done.stdout if surface == 'gate' else (spec.parent / 'hook.log').read_bytes()
    answer = json.loads(told)
    assert (answer['outcome'], answer['log_dir']) == ('completed', None)
    (said,) = _records(answer)
    assert 'without a record' in said
    assert str(_store()) in said
    assert list(_store().iterdir()) == []


@pytest.mark.parametrize('refusal', [PermissionError(13, 'Access is denied'), OSError(28, 'full')])
def test_a_refused_run_folder_is_not_asked_for_again(
    project: _Project, monkeypatch: pytest.MonkeyPatch, refusal: OSError
) -> None:
    project.check('ok')
    asked = _mkdir_answers(monkeypatch, [refusal] * 10)
    code, envelope = project.gate()
    assert (code, envelope['log_dir'], len(asked)) == (EXIT_OK, None, 1)
    assert str(refusal) in _records(envelope)[0]


def test_a_name_that_is_taken_gives_way_to_another_a_few_times(
    project: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.check('ok')
    taken = FileExistsError(17, 'File exists')
    asked = _mkdir_answers(monkeypatch, [taken, taken])
    folder = Path(project.gate()[1]['log_dir'])
    assert folder.name == asked[-1]
    assert len(set(asked)) == 3
    assert all(gate_record.RUN_FOLDER.fullmatch(name) for name in asked)

    asked = _mkdir_answers(monkeypatch, [taken] * 50)
    code, envelope = project.gate()
    assert (code, envelope['log_dir']) == (EXIT_OK, None)
    assert 1 < len(asked) < 50
    assert 'File exists' in _records(envelope)[0]


def _mkdir_answers(monkeypatch: pytest.MonkeyPatch, refusals: list[OSError]) -> list[str]:
    """Meet the making of run folders with *refusals*, and then make them; each name asked for."""
    real, asked, left = os.mkdir, [], list(refusals)

    def mkdir(path: Any, *arguments: Any, **options: Any) -> None:
        name = Path(path).name
        if name.startswith('convoy-gate-'):
            if len(asked) > 100:
                pytest.fail('it asks without an end')
            asked.append(name)
            if left:
                raise left.pop(0)
        real(path, *arguments, **options)

    monkeypatch.setattr(os, 'mkdir', mkdir)
    return asked


# --- the settings of the account ----------------------------------------------------------


def test_an_account_without_a_file_has_the_defaults() -> None:
    settings = read_account(os.environ)
    assert (settings.record, settings.store, settings.store_keep_days) == (True, _store(), 90)
    assert (settings.series_state, settings.notice_command) == (_home() / 'series', None)


def _surfaces(project: _Project) -> list[str]:
    """What each command that reads the file says when it refuses it, each with its own code."""
    told = []
    code, envelope = project.gate()
    assert (code, envelope['outcome'], envelope['error_kind']) == (EXIT_USAGE, 'usage', 'spec')
    told.append(envelope['error'])
    envelope = project.call()
    assert (envelope['exit_code'], envelope['outcome']) == (EXIT_USAGE, 'usage')
    told.append(envelope['error'])
    code, line = project.fire()
    assert (code, line['outcome']) == (HOOK_EXIT_FEEDBACK, 'usage')
    told.append(line['error'])
    code, line = project.fire(stop_hook_active=True)
    assert (code, line['outcome']) == (HOOK_EXIT_SILENT, 'usage')
    result = CliRunner().invoke(cli.app, ['store', 'prune', '--json'])
    envelope = json.loads(result.stdout)
    assert (result.exit_code, envelope['outcome'], envelope['ok']) == (EXIT_USAGE, 'usage', False)
    assert envelope['error'] in result.stderr
    told.append(envelope['error'])
    return told


@pytest.mark.parametrize(
    ('text', 'named'),
    [
        ('recrod = false\n', ("'recrod'", "'record'")),
        ('[gate]\nslots = 1\n', ("'gate'",)),
        ('record = "no"\n', ('record', "'no'")),
        ('record = 0\n', ('record', '0')),
        ('store = ""\n', ('store', "''")),
        ('store = "  "\n', ('store', "'  '")),
        ('store = 3\n', ('store', '3')),
        ('store = "a\\u0000b"\n', ('store', "'a\\x00b'")),
        ('store_keep_days = 0\n', ('store_keep_days', '0')),
        ('store_keep_days = -3\n', ('store_keep_days', '-3')),
        ('store_keep_days = 1.5\n', ('store_keep_days', '1.5')),
        ('store_keep_days = true\n', ('store_keep_days', 'True')),
        ('store_keep_days = "ninety"\n', ('store_keep_days', "'ninety'")),
        ('store_keep_days = ""\n', ('store_keep_days', "''")),
        ('series_state = []\n', ('series_state', 'a list')),
        ('notice_command = ""\n', ('notice_command', "''")),
        ('notice_command = "a\\u0000"\n', ('notice_command', "'a\\x00'")),
        ('convoy_schema = 99\n', ('convoy_schema = 99',)),
        ('convoy_schema = "1"\n', ('convoy_schema',)),
        ('record = \n', ('not TOML',)),
    ],
)
def test_an_unknown_key_or_a_wrong_value_refuses_every_command_that_reads_the_file(
    project: _Project, text: str, named: tuple[str, ...]
) -> None:
    project.check('ok')
    path = _config(text)
    for told in _surfaces(project):
        assert str(path) in told
        for each in named:
            assert each in told
    assert not _store().exists()


def test_a_file_that_cannot_be_read_is_a_refusal_and_not_an_absent_one(project: _Project) -> None:
    project.check('ok')
    (_home() / 'config.toml').mkdir()
    for told in _surfaces(project):
        assert str(_home() / 'config.toml') in told


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no named pipe in a folder')
def test_a_pipe_in_the_place_of_the_file_is_refused_and_not_waited_for(project: _Project) -> None:
    project.check('ok')
    os.mkfifo(_home() / 'config.toml')
    done = subprocess.run(
        [sys.executable, '-m', 'convoy', *project.arguments()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )
    assert done.returncode == EXIT_USAGE
    error = json.loads(done.stdout)['error']
    assert f'{_home() / "config.toml"} cannot be read' in error
    assert 'regular file' in error


def test_the_stamp_and_every_key_are_taken(tmp_path: Path) -> None:
    _config(
        'convoy_schema = 1\nrecord = true\nstore = "elsewhere"\nstore_keep_days = "forever"\n'
        'series_state = "state"\nnotice_command = "notify me"\n'
    )
    settings = read_account(os.environ)
    assert settings.store == _home() / 'elsewhere', 'a relative folder lies in the home of convoy'
    assert settings.store_keep_days is None
    assert settings.series_state == _home() / 'state'
    assert settings.notice_command == 'notify me'


@pytest.mark.parametrize('spelled', ['absolute', 'relative', 'tilde'])
def test_the_file_names_the_store(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    user = tmp_path / 'user'
    for name in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(name, str(user))
    monkeypatch.chdir(tmp_path)
    written, store = {
        'absolute': (tmp_path / 'new' / 'kept', tmp_path / 'new' / 'kept'),
        'relative': ('kept', _home() / 'kept'),
        'tilde': ('~/kept', user / 'kept'),
    }[spelled]
    _config(f"store = '{written}'\n")
    project.check('ok')
    assert Path(project.gate()[1]['log_dir']).parent == store
    assert Path(project.call()['log_dir']).parent == store
    assert Path(project.fire()[1]['log_dir']).parent == store
    assert not _store().exists()


def test_the_variable_wins_over_the_file(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(f"store = '{tmp_path / 'file'}'\n")
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(tmp_path / 'variable'))
    project.check('ok')
    assert Path(project.gate()[1]['log_dir']).parent == tmp_path / 'variable'
    assert Path(project.fire()[1]['log_dir']).parent == tmp_path / 'variable'
    assert not (tmp_path / 'file').exists()


def test_without_a_record_nothing_is_written_and_every_surface_says_so(
    project: _Project, tmp_path: Path
) -> None:
    path = _config('record = false\n')
    project.check('ok')
    named = tmp_path / 'named'
    told = [
        project.gate()[1],
        project.gate('--log-dir', named)[1],
        project.call(log_dir=str(named)),
        project.fire()[1],
    ]
    for each in told:
        assert each['outcome'] == 'completed'
        assert (each['log_dir'], each['run_id']) == (None, None)
        (said,) = _records(each)
        assert str(path) in said
        assert 'record' in said
    for each in told[1:3]:
        assert str(named) in _records(each)[0]
    assert not named.exists()
    assert not _store().exists()


def test_without_a_record_a_named_folder_is_not_even_judged(project: _Project) -> None:
    _config('record = false\n')
    project.check('ok')
    code, envelope = project.gate('--log-dir', project.workspace)
    assert (code, envelope['log_dir']) == (EXIT_OK, None)
    assert list(project.workspace.iterdir()) == []


@pytest.mark.parametrize('where', ['workspace', 'repository'])
@pytest.mark.parametrize('named_by', ['file', 'variable'])
def test_a_store_in_the_judged_tree_is_not_used(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, named_by: str
) -> None:
    """The tree is the whole repository, of which the workspace may be a folder."""
    store = project.workspace / 'kept' if where == 'workspace' else tmp_path / 'kept'
    if where == 'repository':
        (tmp_path / '.git').mkdir()
    if named_by == 'file':
        _config(f"store = '{store}'\n")
    else:
        monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(store))
    project.check('ok')
    for told in (project.gate()[1], project.call(), project.fire()[1]):
        assert (told['outcome'], told['log_dir']) == ('completed', None)
        (said,) = _records(told)
        assert str(store) in said
    assert not store.exists()


def test_an_account_whose_home_is_not_known_gates_without_a_record(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CONVOY_HOME')
    monkeypatch.setattr(os.path, 'expanduser', lambda path: path)
    project.check('ok')
    code, envelope = project.gate()
    assert (code, envelope['log_dir']) == (EXIT_OK, None)
    assert 'CONVOY_HOME' in _records(envelope)[0]
    _, envelope = project.gate('--log-dir', tmp_path / 'named')
    assert (envelope['log_dir'], _records(envelope)) == (str(tmp_path / 'named'), [])


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no mode for others')
def test_no_other_account_may_look_into_a_store_convoy_made(project: _Project) -> None:
    project.check('ok')
    _, envelope = project.gate()
    for folder in (_store(), Path(envelope['log_dir'])):
        assert folder.stat().st_mode & 0o777 == 0o700


# --- the hook -----------------------------------------------------------------------------


def test_a_firing_leaves_a_run_folder_and_tells_the_model_nothing_of_it(
    project: _Project, capsys: pytest.CaptureFixture[str]
) -> None:
    project.check('ok')
    project.check('bad', 'print("the cause")\nraise SystemExit(1)')
    code, line = project.fire()
    assert (code, line['outcome']) == (HOOK_EXIT_FEEDBACK, 'blocked')
    (folder,) = _store().iterdir()
    assert (line['log_dir'], line['run_id']) == (str(folder), folder.name)
    assert [(each['name'], each['class']) for each in _lines(folder)] == [
        ('ok', None),
        ('bad', 'product'),
    ]
    envelope = json.loads((folder / 'envelope.json').read_text(encoding='utf-8'))
    assert (envelope['outcome'], envelope['run_id']) == ('blocked', folder.name)
    assert not (folder / 'running.lock').exists()
    said = capsys.readouterr()
    assert str(folder) not in said.err + said.out
    assert 'gate record' not in said.err


def test_the_messenger_names_the_folder_of_the_verdict_it_reuses(project: _Project) -> None:
    project.check('ok')
    _, judged = project.fire()
    code, line = project.fire(
        hook_event_name='PostToolUse',
        tool_name='Agent',
        tool_response={'status': 'completed', 'agentId': 'a'},
    )
    assert (code, line['reused_from']) == (HOOK_EXIT_SILENT, judged['ts'])
    assert (line['log_dir'], line['run_id']) == (judged['log_dir'], judged['run_id'])
    assert len(list(_store().iterdir())) == 1


def test_a_firing_whose_wait_ended_leaves_no_line(
    project: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.check('ok')
    lock = project.workspace / '.convoy' / 'judge.lock'
    lock.parent.mkdir()
    monkeypatch.setattr('convoy.interface.hook.JUDGE_WAIT_SECONDS', 0.2)
    held = open_file(lock, create=True)
    try:
        assert try_lock(held)
        for retry, outcome in ((False, 'busy'), (True, 'not_judged')):
            _, line = project.fire(stop_hook_active=retry)
            assert (line['outcome'], line['waited_for']) == (outcome, 'tree')
    finally:
        release(held)
    for folder in _store().iterdir():
        assert _lines(folder) == []
        assert not (folder / 'envelope.json').exists()
        assert not (folder / 'running.lock').exists(), 'a run that ended is not still written'


def test_a_firing_that_has_nothing_to_judge_leaves_no_folder(project: _Project) -> None:
    project.check('later', extra='judged_at = "integration"\n')
    _, line = project.fire()
    assert (line['outcome'], line['log_dir'], line['run_id']) == ('not_judged', None, None)
    assert not _store().exists()


def test_verify_reads_what_a_hook_recorded(project: _Project) -> None:
    """In a clean tree the envelope of a hook is evidence like any other."""
    project.check('ok')
    _commit(project.workspace)
    project.fire()
    assert _verified(project) == (EXIT_OK, {'ok': 'green'})


def test_verify_takes_no_result_from_a_firing_that_judged_nothing(
    project: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.check('ok')
    _commit(project.workspace)
    monkeypatch.setattr('convoy.interface.hook.JUDGE_WAIT_SECONDS', 0.2)
    (project.workspace / '.convoy').mkdir()
    held = open_file(project.workspace / '.convoy' / 'judge.lock', create=True)
    try:
        assert try_lock(held)
        project.fire()
    finally:
        release(held)
    assert len(list(_store().iterdir())) == 1
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'never_run'})


def test_verify_takes_the_last_run_of_a_check_that_the_envelope_cut(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.check('ok')
    project.check('flaky', _fails_once(tmp_path / 'mark'), extra='reruns = 1\n')
    _commit(project.workspace)
    monkeypatch.setattr('convoy.interface.gate_service._CHECK_CAP', 1)
    _, envelope = project.gate()
    assert [entry['name'] for entry in envelope['checks']] == ['ok']
    assert len(_lines(envelope['log_dir'])) == 3
    assert _verified(project) == (EXIT_OK, {'ok': 'green', 'flaky': 'green'})


def _commit(workspace: Path) -> None:
    (workspace / '.gitignore').write_text('.convoy/\n', encoding='utf-8')
    for arguments in (('init', '-q'), ('add', '.'), ('commit', '-q', '-m', 'work')):
        _git(workspace, *arguments)


def _verified(project: _Project) -> tuple[int, dict[str, str]]:
    asked = ['verify', str(project.file), '-w', str(project.workspace), '--json']
    result = CliRunner().invoke(cli.app, [*asked, '--results', str(_store())])
    checks = json.loads(result.stdout)['checks']
    return result.exit_code, {check['name']: check['state'] for check in checks}


def _git(folder: Path, *arguments: str) -> None:
    identity = ('-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false')
    subprocess.run(['git', *identity, *arguments], cwd=folder, check=True, capture_output=True)


# --- the pruning --------------------------------------------------------------------------


def _prune() -> tuple[int, dict[str, Any], str]:
    result = CliRunner().invoke(cli.app, ['store', 'prune', '--json'])
    return result.exit_code, json.loads(result.stdout), result.stderr


def _run(project: _Project, days: float = 0) -> Path:
    """The folder of a gate that ended *days* ago, by its own lines."""
    folder = Path(project.gate()[1]['log_dir'])
    _age(folder, days)
    return folder


def _age(folder: Path, days: float) -> None:
    then = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec='milliseconds')
    lines = [json.dumps({**line, 'ts': then}) + '\n' for line in _lines(folder)]
    (folder / 'results.jsonl').write_bytes(''.join(lines).encode())


@pytest.fixture
def aged(project: _Project) -> _Project:
    """A project with one check, in an account that keeps its runs for ten days."""
    project.check('ok')
    _config('store_keep_days = 10\n')
    return project


def _left(report: dict[str, Any]) -> dict[str, str]:
    return {Path(each['path']).name: each['reason'] for each in report['left']}


def test_prune_removes_the_run_folders_older_than_the_limit(aged: _Project) -> None:
    old, young = _run(aged, 10.1), _run(aged, 9.9)
    code, report, stderr = _prune()
    assert (code, report['ok'], report['outcome']) == (EXIT_OK, True, 'pruned')
    assert report['exit_code'] == EXIT_OK
    assert report['removed'] == [str(old)]
    assert (report['kept'], report['left']) == (1, [])
    assert report['store'] == str(_store())
    assert str(old) in stderr
    assert f'store_keep_days is 10, from {_home() / "config.toml"}' in stderr
    assert list(_store().iterdir()) == [young]

    result = CliRunner().invoke(cli.app, ['store', 'prune'])
    assert (result.exit_code, result.stdout) == (EXIT_OK, 'pruned\n')


def test_a_gate_and_a_hook_remove_nothing(aged: _Project) -> None:
    old = _run(aged, 5000)
    aged.gate()
    aged.call()
    aged.fire()
    assert (old / 'envelope.json').is_file()
    assert len(list(_store().iterdir())) == 4


@pytest.mark.parametrize(('days', 'goes'), [(9.9, False), (10.1, True)])
def test_the_age_of_a_run_is_that_of_its_newest_line(
    aged: _Project, days: float, goes: bool
) -> None:
    """Not of its last line, nor of its folder, whose time says the opposite."""
    aged.check('two')
    folder = _run(aged, 50)
    lines = _lines(folder)
    lines[0]['ts'] = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    (folder / 'results.jsonl').write_text(
        ''.join(json.dumps(line) + '\n' for line in lines), encoding='utf-8'
    )
    then = time.time() if goes else 0
    os.utime(folder, (then, then))
    _, report, _ = _prune()
    assert (report['removed'], report['kept']) == (([str(folder)], 0) if goes else ([], 1))


@pytest.mark.parametrize('lines', ['none', 'of an earlier version', 'one cut short'])
def test_a_run_without_a_time_of_its_own_has_that_of_its_folder(aged: _Project, lines: str) -> None:
    folder = _run(aged)
    (line,) = _lines(folder)
    del line['ts']
    text = {
        'none': '',
        'of an earlier version': json.dumps(line) + '\n',
        'one cut short': '{"schema_version": 2, "ts": "20',
    }[lines]
    (folder / 'results.jsonl').write_text(text, encoding='utf-8')
    (folder / 'envelope.json').unlink()
    assert _prune()[1]['kept'] == 1
    then = time.time() - 11 * 86400
    os.utime(folder, (then, then))
    assert _prune()[1]['removed'] == [str(folder)]


def test_every_run_of_a_repeated_check_goes_with_its_folder(aged: _Project, tmp_path: Path) -> None:
    aged.check('flaky', _fails_once(tmp_path / 'mark'), extra='reruns = 1\n')
    folder = _run(aged, 11)
    assert len(list((folder / 'checks').iterdir())) == 3
    assert _prune()[1]['removed'] == [str(folder)]
    assert list(_store().iterdir()) == []


def test_what_is_no_run_folder_stays_whatever_its_age(aged: _Project, tmp_path: Path) -> None:
    run = _run(aged, 400)
    store = _store()
    kept = tmp_path / 'kept'
    (kept / 'checks').mkdir(parents=True)
    (kept / 'results.jsonl').touch()
    (store / 'acceptances.jsonl').write_text('{}\n', encoding='utf-8')
    (store / 'notes').mkdir()
    (store / 'notes' / 'results.jsonl').touch()
    (store / 'convoy-gate-nolines0' / 'checks').mkdir(parents=True)
    (store / 'convoy-gate-afile000').touch()
    _link(store / 'convoy-gate-alink000', kept)
    nested = store / 'more'
    nested.mkdir()
    run.rename(nested / run.name)
    for path in store.iterdir():
        if path.name != 'convoy-gate-alink000':
            os.utime(path, (0, 0))
    before = sorted(store.iterdir())

    code, report, _ = _prune()
    assert (code, report['removed'], report['kept']) == (EXIT_OK, [], 0)
    assert sorted(store.iterdir()) == before
    assert (nested / run.name / 'envelope.json').is_file()
    assert sorted(path.name for path in kept.iterdir()) == ['checks', 'results.jsonl']
    left = _left(report)
    assert sorted(left) == [path.name for path in before]
    assert 'link' in left['convoy-gate-alink000']
    assert 'results.jsonl' in left['convoy-gate-nolines0']
    assert 'not a folder' in left['convoy-gate-afile000']


@pytest.mark.parametrize('where', ['.', 'checks'])
@pytest.mark.parametrize('what', ['file', 'folder', 'link'])
def test_a_run_folder_that_holds_something_else_stays(
    aged: _Project, tmp_path: Path, where: str, what: str
) -> None:
    folder = _run(aged, 400)
    target = tmp_path / 'target'
    target.mkdir()
    (target / 'precious.txt').write_text('precious', encoding='utf-8')
    strange = folder / where / 'strange'
    if what == 'file':
        strange.write_text('mine', encoding='utf-8')
    elif what == 'folder':
        strange.mkdir()
    else:
        _link(strange, target)
    _, report, _ = _prune()
    assert report['removed'] == []
    assert "'strange'" in _left(report)[folder.name]
    assert (folder / 'envelope.json').is_file()
    assert (target / 'precious.txt').is_file()


@pytest.mark.parametrize('name', ['checks', 'results.jsonl', 'checks/01-ok.log'])
def test_a_link_in_the_place_of_a_part_of_a_run_is_not_followed(
    aged: _Project, tmp_path: Path, name: str
) -> None:
    folder = _run(aged, 400)
    target = tmp_path / 'target'
    target.mkdir()
    (target / '01-ok.log').write_text('precious', encoding='utf-8')
    part = folder / name
    if part.is_dir():
        (part / '01-ok.log').unlink()
        part.rmdir()
    else:
        part.unlink()
    _link(part, target)
    _, report, _ = _prune()
    assert report['removed'] == []
    assert 'link' in _left(report)[folder.name]
    assert (target / '01-ok.log').read_text(encoding='utf-8') == 'precious'
    assert (folder / 'envelope.json').is_file()


@pytest.mark.parametrize(
    'line', ['not JSON', '[]', '{"ts": 5}', '{"ts": "yesterday"}', '{"ts": "2020-01-01T00:00:00"}']
)
def test_a_run_whose_lines_cannot_be_read_stays(aged: _Project, line: str) -> None:
    folder = _run(aged, 400)
    with (folder / 'results.jsonl').open('a', encoding='utf-8') as results:
        results.write(f'{line}\n')
    os.utime(folder, (0, 0))
    _, report, _ = _prune()
    assert report['removed'] == []
    assert 'line 2 of results.jsonl' in _left(report)[folder.name]


def test_a_run_still_being_written_stays_whatever_its_age(aged: _Project, tmp_path: Path) -> None:
    """Its first check ended long ago, and the second has not."""
    ready, over = tmp_path / 'ready', tmp_path / 'over'
    aged.check(
        'two',
        f'import pathlib, time\npathlib.Path({str(ready)!r}).touch()\n'
        f'end = time.monotonic() + {HANG_GUARD_SECONDS}\n'
        f'while not pathlib.Path({str(over)!r}).exists() and time.monotonic() < end:\n'
        '    time.sleep(0.05)\n',
    )
    process = subprocess.Popen(
        [sys.executable, '-m', 'convoy', *aged.arguments()],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_file(ready, process)
        (folder,) = _store().iterdir()
        _age(folder, 400)
        _, report, _ = _prune()
        assert report['removed'] == []
        assert 'still' in _left(report)[folder.name]
        over.touch()
        assert process.wait(HANG_GUARD_SECONDS) == EXIT_OK
    finally:
        over.touch()
        process.kill()
        process.wait(HANG_GUARD_SECONDS)
    assert [line['name'] for line in _lines(folder)] == ['ok', 'two']
    _age(folder, 400)
    assert _prune()[1]['removed'] == [str(folder)]


def test_the_run_of_a_gate_that_was_killed_can_be_pruned(aged: _Project, tmp_path: Path) -> None:
    """The system gives its lock back, and the file of the lock goes with the folder."""
    ready = tmp_path / 'ready'
    aged.check('two', f'import pathlib, time\npathlib.Path({str(ready)!r}).touch()\ntime.sleep(20)')
    process = subprocess.Popen(
        [sys.executable, '-m', 'convoy', *aged.arguments()],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_file(ready, process)
    finally:
        process.kill()
        process.wait(HANG_GUARD_SECONDS)
    (folder,) = _store().iterdir()
    assert (folder / 'running.lock').is_file()
    _age(folder, 400)
    assert _prune()[1]['removed'] == [str(folder)]


def test_a_store_that_is_a_link_is_refused(aged: _Project, tmp_path: Path) -> None:
    target = tmp_path / 'target'
    folder = _run(aged, 400)
    _store().rename(target)
    _link(_store(), target)
    code, report, stderr = _prune()
    assert (code, report['outcome']) == (EXIT_USAGE, 'usage')
    assert str(_store()) in report['error']
    assert 'link' in report['error']
    assert report['error'] in stderr
    assert (target / folder.name / 'envelope.json').is_file()


def _prunes_by_the_default(project: _Project) -> None:
    old, young = _run(project, 90.1), _run(project, 89.9)
    code, report, stderr = _prune()
    assert (code, report['outcome']) == (EXIT_OK, 'pruned')
    assert report['store_keep_days'] == 90
    assert (report['removed'], report['kept']) == ([str(old)], 1)
    assert list(_store().iterdir()) == [young]
    assert 'store_keep_days is 90, the default' in stderr


def test_an_account_without_a_file_prunes_by_the_default_limit(project: _Project) -> None:
    project.check('ok')
    assert not (_home() / 'config.toml').exists()
    _prunes_by_the_default(project)


def test_a_file_without_the_key_prunes_by_the_default_limit(project: _Project) -> None:
    project.check('ok')
    _config('record = true\n')
    _prunes_by_the_default(project)


@pytest.mark.parametrize(
    'text', ['store_keep_days = 0\n', 'store_keep_days = "90"\n', 'store_keep_day = 9999\n']
)
def test_a_limit_that_is_written_wrong_deletes_nothing_by_the_default(
    aged: _Project, text: str
) -> None:
    folder = _run(aged, 5000)
    _config(text)
    code, report, _ = _prune()
    assert (code, report['outcome']) == (EXIT_USAGE, 'usage')
    assert 'store_keep_day' in report['error']
    assert (folder / 'envelope.json').is_file()


def test_an_account_whose_file_cannot_be_looked_for_loses_nothing(
    aged: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its file may say "forever", so it is not taken for one that is absent."""
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(tmp_path / 'variable'))
    folder = _run(aged, 5000)
    monkeypatch.delenv('CONVOY_HOME')
    monkeypatch.setattr(os.path, 'expanduser', lambda path: path)
    code, report, _ = _prune()
    assert (code, report['outcome']) == (EXIT_USAGE, 'usage')
    assert 'CONVOY_HOME' in report['error']
    assert (folder / 'envelope.json').is_file()


def test_a_limit_of_more_days_than_a_clock_can_count_keeps_every_run(aged: _Project) -> None:
    folder = _run(aged, 5000)
    _config(f'store_keep_days = {"9" * 400}\n')
    code, report, _ = _prune()
    assert (code, report['removed'], report['kept']) == (EXIT_OK, [], 1)
    assert folder.is_dir()


def test_an_account_that_keeps_its_runs_forever_loses_none(aged: _Project) -> None:
    folder = _run(aged, 5000)
    path = _config('store_keep_days = "forever"\n')
    code, report, stderr = _prune()
    assert (code, report['outcome'], report['removed']) == (EXIT_OK, 'pruned', [])
    assert (report['store_keep_days'], report['kept']) == ('forever', 1)
    assert f'store_keep_days is "forever", from {path}' in stderr
    assert folder.is_dir()


@pytest.mark.parametrize('store', ['absent', 'a file'])
def test_a_store_that_is_not_there_and_one_that_cannot_be_read(aged: _Project, store: str) -> None:
    if store == 'a file':
        _store().write_text('mine', encoding='utf-8')
    code, report, _ = _prune()
    if store == 'absent':
        assert (code, report['outcome'], report['removed']) == (EXIT_OK, 'pruned', [])
        assert not _store().exists()
        return
    assert (code, report['outcome']) == (EXIT_USAGE, 'usage')
    assert str(_store()) in report['error']
    assert _store().read_text(encoding='utf-8') == 'mine'


@pytest.mark.skipif(
    sys.platform == 'win32' or not hasattr(os, 'geteuid') or os.geteuid() == 0,
    reason='needs a folder that its own account may not read',
)
def test_a_folder_that_cannot_be_read_stays(aged: _Project) -> None:
    hidden, old = _run(aged, 400), _run(aged, 400)
    hidden.chmod(0)
    try:
        _, report, _ = _prune()
        assert report['removed'] == [str(old)]
        assert list(_left(report)) == [hidden.name]
        _store().chmod(0)
        code, report, _ = _prune()
        assert (code, report['outcome']) == (EXIT_USAGE, 'usage')
    finally:
        _store().chmod(0o700)
        hidden.chmod(0o700)
    assert (hidden / 'envelope.json').is_file()


def test_prune_looks_where_gates_record(
    aged: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = _run(aged, 400)
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(tmp_path / 'variable'))
    other = _run(aged, 400)
    _, report, _ = _prune()
    assert report['removed'] == [str(other)]
    assert own.is_dir()


def _named(folder: Path, name: str) -> Path:
    """The run *folder* under the *name* of another, so that the order of the names is known."""
    return folder.rename(folder.with_name(f'convoy-gate-{name}'))


def test_prune_deletes_the_oldest_run_first(
    aged: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So one that stops in the middle leaves no older result without the newer ones."""
    oldest = _named(_run(aged, 400), 'zzzzzzzz')
    newest = _named(_run(aged, 20), 'aaaaaaaa')
    between = _named(_run(aged, 200), 'mmmmmmmm')
    delete = verdict_store._delete

    def interrupted(folder: Path) -> None:
        if not between.exists():
            raise KeyboardInterrupt
        delete(folder)

    with monkeypatch.context() as patched:
        patched.setattr(verdict_store, '_delete', interrupted)
        result = CliRunner().invoke(cli.app, ['store', 'prune', '--json'])
    aside = _pruned(between)
    assert sorted(_store().iterdir()) == [newest, aside]
    assert result.exit_code != EXIT_OK
    assert result.stdout == ''
    assert f'deleted {oldest}' in result.stderr, 'what is gone for good was not told'
    assert _prune()[1]['removed'] == [str(aside), str(newest)]


def test_an_interrupted_prune_turns_no_red_into_a_green(
    project: _Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = tmp_path / 'mark'
    project.check('ok', f'import os, sys\nsys.exit(os.path.exists({str(mark)!r}))')
    _commit(project.workspace)
    green = _named(Path(project.gate()[1]['log_dir']), 'zzzzzzzz')
    mark.touch()
    red = _named(Path(project.gate()[1]['log_dir']), 'aaaaaaaa')
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})
    _age(green, 101)
    _age(red, 100)
    delete = verdict_store._delete

    def one(folder: Path) -> None:
        delete(folder)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(verdict_store, '_delete', one)
        CliRunner().invoke(cli.app, ['store', 'prune'])
    assert not green.exists()
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})


def test_an_empty_folder_goes_when_it_is_old_by_its_own_time(aged: _Project) -> None:
    empty = _store() / 'convoy-gate-nolines0'
    empty.mkdir(parents=True)
    for days, goes in ((9.9, False), (10.1, True)):
        then = time.time() - days * 86400
        os.utime(empty, (then, then))
        _, report, _ = _prune()
        assert report['removed'] == ([str(empty)] if goes else [])
        assert goes or 'starting' in _left(report)[empty.name]
    assert not empty.exists()


def test_an_empty_folder_stays_when_every_run_is_kept(aged: _Project) -> None:
    _config('store_keep_days = "forever"\n')
    empty = _store() / 'convoy-gate-nolines0'
    empty.mkdir(parents=True)
    os.utime(empty, (0, 0))
    _, report, _ = _prune()
    assert (report['removed'], list(_left(report))) == ([], [empty.name])


@pytest.mark.parametrize('name', ['convoy-gate-named123', 'my-run'])
def test_a_named_folder_in_the_store_stays_while_its_gate_writes(
    aged: _Project, tmp_path: Path, name: str
) -> None:
    """One whose name no pruning takes for a run has no file more than it always had."""
    ready, over = tmp_path / 'ready', tmp_path / 'over'
    folder = _store() / name
    aged.check(
        'two',
        f'import pathlib, time\npathlib.Path({str(ready)!r}).touch()\n'
        f'end = time.monotonic() + {HANG_GUARD_SECONDS}\n'
        f'while not pathlib.Path({str(over)!r}).exists() and time.monotonic() < end:\n'
        '    time.sleep(0.05)\n',
    )
    process = subprocess.Popen(
        [sys.executable, '-m', 'convoy', *aged.arguments('--log-dir', folder)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_file(ready, process)
        files = ['checks', 'results.jsonl']
        if name != 'my-run':
            files.append('running.lock')
        assert sorted(path.name for path in folder.iterdir()) == files
        _age(folder, 400)
        _, report, _ = _prune()
        assert report['removed'] == []
        assert ('still' if name != 'my-run' else 'named') in _left(report)[name]
        over.touch()
        assert process.wait(HANG_GUARD_SECONDS) == EXIT_OK
    finally:
        over.touch()
        process.kill()
        process.wait(HANG_GUARD_SECONDS)
    assert sorted(path.name for path in folder.iterdir()) == [
        'checks',
        'envelope.json',
        'results.jsonl',
    ]


def test_a_named_folder_that_cannot_be_marked_is_refused_and_left_empty(
    project: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(folder: Path) -> int:
        raise OSError(28, 'No space left on device', str(folder / 'running.lock'))

    monkeypatch.setattr(gate_record, '_mark_running', refused)
    project.check('ok')
    folder = _store() / 'convoy-gate-named123'
    code, told = project.gate('--log-dir', folder)
    assert (code, told['outcome']) == (EXIT_USAGE, 'usage')
    assert 'No space left' in told['error']
    assert list(folder.iterdir()) == [], 'the next gate may be given the same folder'


@pytest.mark.parametrize('named', [True, False])
def test_a_run_folder_whose_files_cannot_be_made_keeps_no_lock_file(
    project: _Project, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """They are made after the lock, which nobody would hold any more."""
    touch = Path.touch

    def refused(path: Path, *arguments: Any, **options: Any) -> None:
        if path.name == 'results.jsonl':
            assert (path.parent / 'running.lock').is_file()
            raise OSError(28, 'No space left on device', str(path))
        touch(path, *arguments, **options)

    monkeypatch.setattr(Path, 'touch', refused)
    project.check('ok')
    folder = _store() / 'convoy-gate-named123'
    code, told = project.gate(*(('--log-dir', folder) if named else ()))
    assert code == (EXIT_USAGE if named else EXIT_OK)
    assert 'No space left' in (told['error'] if named else _records(told)[0])
    assert list(_store().rglob('running.lock')) == []
    assert list(_store().iterdir()) == ([folder] if named else [])


@pytest.mark.parametrize(
    ('function', 'name'),
    [
        ('replace', 'envelope.json'),
        ('rename', 'convoy-gate-named123'),
        ('unlink', 'results.jsonl'),
        ('rmdir', 'convoy-gone-named123'),
    ],
)
def test_what_is_refused_for_a_moment_is_tried_again(
    aged: _Project, monkeypatch: pytest.MonkeyPatch, function: str, name: str
) -> None:
    """Of a run without a time of its own, whose folder the first try changes."""
    folder = _named(_run(aged), 'named123')
    (folder / 'results.jsonl').write_bytes(b'')
    os.utime(folder, (0, 0))
    with monkeypatch.context() as patched:
        refused = _refuse(patched, function, lambda path: path.name == name, times=1)
        _, report, _ = _prune()
    assert len(refused) == 1
    assert (report['removed'], report['left'], report['kept']) == ([str(folder)], [], 0)


def test_a_fresh_run_that_takes_the_place_of_an_old_one_before_a_retry_is_kept(
    aged: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _run(aged, 400)
    sleep = time.sleep

    def replaced(seconds: float) -> None:
        monkeypatch.setattr(time, 'sleep', sleep)
        shutil.rmtree(folder)
        assert aged.gate('--log-dir', folder)[0] == EXIT_OK

    with monkeypatch.context() as patched:
        _refuse(patched, 'rename', lambda path: path == folder, times=1)
        monkeypatch.setattr(time, 'sleep', replaced)
        _, report, _ = _prune()
    assert (report['removed'], report['kept'], report['left']) == ([], 1, [])
    assert (folder / 'envelope.json').is_file()


@pytest.mark.parametrize('why', ['foreign', 'running'])
def test_a_folder_that_stays_and_names_no_tree_holds_back_no_run(
    aged: _Project, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Also when it became so after the pruning had looked at it."""
    oldest, folder, newest = _run(aged, 402), _run(aged, 401), _run(aged, 400)
    locks: list[int] = []
    delete = verdict_store._delete

    def meets(other: Path) -> None:
        if other == _pruned(oldest) and why == 'foreign':
            (folder / 'note.txt').touch()
        elif other == _pruned(oldest):
            locks.append(gate_record._mark_running(folder))
        delete(other)

    try:
        with monkeypatch.context() as patched:
            patched.setattr(verdict_store, '_delete', meets)
            _, report, _ = _prune()
    finally:
        for lock in locks:
            release(lock)
    assert report['removed'] == [str(oldest), str(newest)]
    assert list(_left(report)) == [folder.name]
    assert {'foreign': 'note.txt', 'running': 'still'}[why] in _left(report)[folder.name]


def test_an_interrupted_prune_has_told_what_it_left(
    aged: _Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign, late, newest = _run(aged, 402), _run(aged, 401), _run(aged, 400)
    (foreign / 'note.txt').touch()
    parts_of = verdict_store._parts_of
    seen: list[Path] = []

    def changes(folder: Path) -> list[Path]:
        if folder == late and folder in seen:
            (folder / 'late.txt').touch()
        seen.append(folder)
        return parts_of(folder)

    def interrupted(folder: Path, *arguments: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(verdict_store, '_parts_of', changes)
        patched.setattr(verdict_store, '_delete', interrupted)
        result = CliRunner().invoke(cli.app, ['store', 'prune'])
    assert result.exit_code != EXIT_OK
    assert _pruned(newest).is_dir()
    assert f"left {foreign}: it holds 'note.txt'" in result.stderr
    assert f"left {late}: it holds 'late.txt'" in result.stderr


def _refuse(
    patched: pytest.MonkeyPatch, function: str, which: Callable[[Path], bool], times: int = 10**6
) -> list[Path]:
    """Let ``os.<function>`` fail for the paths *which* picks, that often; the paths refused."""
    real, refused = getattr(os, function), []

    def act(path: Any, *arguments: Any, **options: Any) -> Any:
        if which(Path(path)) and len(refused) < times:
            refused.append(Path(path))
            raise PermissionError(13, 'used by another process', str(path))
        return real(path, *arguments, **options)

    patched.setattr(os, function, act)
    return refused


@pytest.fixture
def judged(project: _Project, tmp_path: Path) -> Callable[..., Path]:
    """Makes a run on the one tree of a repository, green or red, that ended *days* ago."""
    mark = tmp_path / 'mark'
    project.check('ok', f'import os, sys\nsys.exit(os.path.exists({str(mark)!r}))')
    _config('store_keep_days = 10\n')
    _commit(project.workspace)

    def run(days: float, *, red: bool = False, lines: bool = True) -> Path:
        mark.touch() if red else mark.unlink(missing_ok=True)
        folder = Path(project.gate()[1]['log_dir'])
        _end(folder, time.time() - days * 86400, lines=lines)
        return folder

    return run


def _end(folder: Path, then: float, *, lines: bool = True, last_line: float = 0) -> None:
    """Let the run of *folder* have ended at *then*, and its last line, if any, that much before."""
    envelope = folder / 'envelope.json'
    told = json.loads(envelope.read_text(encoding='utf-8'))
    told['finished_at'] = datetime.fromtimestamp(then, UTC).isoformat()
    envelope.write_text(json.dumps(told), encoding='utf-8')
    if lines:
        _age(folder, (time.time() - then + last_line) / 86400)
    else:
        (folder / 'results.jsonl').write_bytes(b'')
    os.utime(folder, (then - last_line, then - last_line))


def _pruned(run: Path) -> Path:
    return run.with_name(run.name.replace('convoy-gate-', 'convoy-gone-'))


def _adds_up(report: dict[str, Any], entries: int) -> None:
    assert len(report['removed']) + report['kept'] + len(report['left']) == entries


@pytest.mark.parametrize('stuck', ['checks/01-ok.log', 'envelope.json.tmp', 'results.jsonl', '.'])
def test_what_cannot_be_deleted_is_no_run_any_more_and_goes_with_the_next_prune(
    project: _Project, judged: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    """The green has no time of its own and a folder that was changed just now."""
    green, red = judged(101, lines=False), judged(100, red=True)
    aside = _pruned(green)
    with monkeypatch.context() as patched:
        _refuse(patched, 'rmdir' if stuck == '.' else 'unlink', lambda path: path == aside / stuck)
        _, report, stderr = _prune()
    assert (report['removed'], report['kept']) == ([str(red)], 0)
    _adds_up(report, 2)
    assert list(_left(report)) == [aside.name]
    for said in (green.name, 'used by another process'):
        assert said in _left(report)[aside.name]
    assert f'left {aside}' in stderr
    assert list(_store().iterdir()) == [aside]
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'never_run'})

    _, report, _ = _prune()
    assert (report['removed'], report['kept'], report['left']) == ([str(aside)], 0, [])
    assert list(_store().iterdir()) == []


@pytest.mark.parametrize('lines', [True, False])
def test_a_run_that_cannot_leave_the_store_is_whole_and_holds_back_the_newer_ones_of_its_tree(
    project: _Project,
    judged: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    lines: bool,
) -> None:
    oldest, green, red = judged(102), judged(101, lines=lines), judged(100, red=True)
    (project.workspace / 'more.txt').touch()
    _git(project.workspace, 'add', '.')
    _git(project.workspace, 'commit', '-q', '-m', 'more')
    other = judged(99)
    _git(project.workspace, 'checkout', '-q', 'HEAD~')
    before = {path: path.read_bytes() for path in green.rglob('*') if path.is_file()}
    with monkeypatch.context() as patched:
        refused = _refuse(patched, 'rename', lambda path: path == green)
        for _ in range(2):
            _, report, stderr = _prune()
            assert 1 < len(refused) < 20
            refused.clear()
            assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})
            assert {
                path: path.read_bytes() for path in green.rglob('*') if path.is_file()
            } == before
            left = _left(report)
            assert sorted(left) == sorted([green.name, red.name])
            assert 'used by another process' in left[green.name]
            assert f'held back by {green.name}' in left[red.name]
            assert stderr.index(f'left {green}') < stderr.index(f'left {red}')
    _adds_up(report, 2)
    assert not oldest.exists()
    assert not other.exists(), 'a run of another tree was held back'
    _, report, _ = _prune()
    assert report['removed'] == [str(green), str(red)]


@pytest.mark.skipif(sys.platform != 'win32', reason='POSIX renames a folder with an open file')
@pytest.mark.parametrize('part', ['envelope.json', 'results.jsonl', 'checks/01-ok.log'])
def test_a_file_that_somebody_has_open_keeps_the_run_whole(
    project: _Project, judged: Callable[..., Path], part: str
) -> None:
    green, red = judged(101, lines=False), judged(100, red=True)
    with (green / part).open('rb'):
        for _ in range(2):
            _, report, _ = _prune()
            assert sorted(_left(report)) == sorted([green.name, red.name])
            assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})
    assert sorted(path.name for path in green.iterdir()) == [
        'checks',
        'envelope.json',
        'results.jsonl',
    ]
    assert _prune()[1]['removed'] == [str(green), str(red)]


@pytest.mark.parametrize(
    'why', ['foreign', 'link', 'account', 'age', 'running', 'young', 'named', 'file', 'outside']
)
def test_whatever_verify_reads_and_stays_holds_back_the_newer_runs_of_its_tree(
    project: _Project,
    judged: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    green, red = judged(101), judged(100, red=True)
    store, locks = _store(), []
    if why == 'foreign':
        (green / 'note.txt').touch()
    elif why == 'link':
        (green / 'checks' / '01-ok.log').unlink()
        _link(green / 'checks' / '01-ok.log', tmp_path)
    elif why == 'age':
        (green / 'results.jsonl').write_text('{"ts": "yesterday"}\n', encoding='utf-8')
    elif why == 'running':
        locks.append(gate_record._mark_running(green))
    elif why == 'young':
        # Its clock was set back since: its last line is young, and its end is not.
        _age(green, 1)
    elif why == 'named':
        green = green.rename(store / 'my-run')
    elif why == 'file':
        saved = (green / 'envelope.json').rename(store / 'saved.json')
        shutil.rmtree(green)
        green = saved
    elif why == 'outside':
        target = green.rename(tmp_path / 'elsewhere')
        green = store / 'convoy-gate-alink000'
        _link(green, target)
    fault_of = machine.fault_of
    if why == 'account':
        monkeypatch.setattr(
            verdict_store,
            'fault_of',
            lambda path, kind: (
                'belongs to another account' if path.parent == green else fault_of(path, kind)
            ),
        )
    try:
        _, report, stderr = _prune()
    finally:
        for lock in locks:
            release(lock)
    assert (report['removed'], report['kept']) == ([], int(why == 'young'))
    _adds_up(report, 2)
    assert f'held back by {green.name}' in _left(report)[red.name]
    assert f'left {red}: it is held back by {green.name}' in stderr
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})


def test_what_cannot_be_read_holds_back_every_run_that_names_a_tree(
    judged: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    unfinished, run = judged(102), judged(100)
    (unfinished / 'envelope.json').unlink()
    strange = _store() / 'strange'
    strange.mkdir()
    scandir = os.scandir

    def shut(path: Any = '.') -> Any:
        if Path(path) == strange:
            raise PermissionError(13, 'Permission denied', str(path))
        return scandir(path)

    monkeypatch.setattr(os, 'scandir', shut)
    _, report, _ = _prune()
    assert report['removed'] == [str(unfinished)], 'it answers for no tree'
    assert 'held back by strange' in _left(report)[run.name]
    assert 'cannot be read' in _left(report)[run.name]


@pytest.mark.parametrize('link', ['archive', 'mine/archive', 'mine/old.json'])
def test_a_link_whose_target_is_away_holds_back_every_run_that_names_a_tree(
    project: _Project, judged: Callable[..., Path], tmp_path: Path, link: str
) -> None:
    """As on a drive that is not connected: its green would answer once it is back."""
    green, red = judged(101).rename(tmp_path / 'green'), judged(100, red=True)
    (_store() / 'mine').mkdir()
    _link(_store() / link, green)
    away = green.rename(tmp_path / 'away')
    _, report, _ = _prune()
    assert report['removed'] == []
    holder = link.split('/', maxsplit=1)[0]
    assert f'held back by {holder}, which stays and cannot be read' in _left(report)[red.name]
    away.rename(green)
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})


def test_links_that_lead_to_each_other_hold_back_every_run_that_names_a_tree(
    judged: Callable[..., Path],
) -> None:
    run = judged(100)
    one, two = _store() / 'one', _store() / 'two'
    # Windows makes a junction only to what is there, and lets it go away after.
    two.mkdir()
    _link(one, two)
    two.rmdir()
    _link(two, one)
    _, report, _ = _prune()
    assert report['removed'] == []
    assert 'cannot be read' in _left(report)[run.name]


def test_a_link_to_a_run_of_the_same_store_holds_nothing_back(judged: Callable[..., Path]) -> None:
    run = judged(100)
    _link(_store() / 'latest', run)
    _link(_store() / 'all', _store())
    assert _prune()[1]['removed'] == [str(run)]
    later = judged(100)
    assert _prune()[1]['removed'] == [str(later)], 'nor once the run it led to is gone'


def test_the_runs_of_a_tree_go_in_the_order_in_which_they_ended(
    project: _Project, judged: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two gates at once: the red one ended last, and the green one had the last line."""
    green, red = judged(100), judged(100, red=True)
    now = time.time()
    _end(green, now - 100 * 86400, last_line=1)
    _end(red, now - 100 * 86400 + 5, last_line=60)
    delete = verdict_store._delete

    def one(folder: Path) -> None:
        delete(folder)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(verdict_store, '_delete', one)
        CliRunner().invoke(cli.app, ['store', 'prune'])
    assert not green.exists()
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})


def test_of_two_runs_that_ended_together_the_green_one_goes_first(
    project: _Project, judged: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The red one decides then, and the green one alone would pass the tree."""
    green = _named(judged(100), 'zzzzzzzz')
    red = _named(judged(100, red=True), 'aaaaaaaa')
    then = time.time() - 100 * 86400
    _end(green, then)
    _end(red, then)
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})
    with monkeypatch.context() as patched:
        _refuse(patched, 'rename', lambda path: path == green)
        _, report, _ = _prune()
    assert report['removed'] == []
    assert f'held back by {green.name}' in _left(report)[red.name]
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'red'})
    assert _prune()[1]['removed'] == [str(green), str(red)]


def test_a_name_that_is_taken_gives_way_to_a_new_one(judged: Callable[..., Path]) -> None:
    run = judged(100)
    taken = _pruned(run)
    taken.mkdir()
    (taken / 'note.txt').touch()
    _, report, _ = _prune()
    assert report['removed'] == [str(run)]
    assert list(_left(report)) == [taken.name]
    assert 'note.txt' in _left(report)[taken.name]
    assert list(_store().iterdir()) == [taken]
    _adds_up(report, 2)


@pytest.mark.parametrize('when', ['before', 'after'])
@pytest.mark.parametrize('how', ['whole', 'running'])
def test_a_gate_that_begins_in_an_old_empty_folder_keeps_it(
    aged: _Project, monkeypatch: pytest.MonkeyPatch, when: str, how: str
) -> None:
    """After the pruning had looked at it, and before or after it took the folder away."""
    empty = _store() / 'convoy-gate-named123'
    empty.mkdir(parents=True)
    os.utime(empty, (0, 0))
    set_aside, locks = verdict_store._set_aside, []

    def begins(folder: Path) -> None:
        if how == 'whole':
            assert aged.gate('--log-dir', empty)[0] == EXIT_OK
        else:
            locks.append(gate_record._begin(folder))

    def meets(folder: Path) -> Path:
        monkeypatch.setattr(verdict_store, '_set_aside', set_aside)
        if when == 'before':
            begins(folder)
            return set_aside(folder)
        aside = set_aside(folder)
        begins(aside)
        return aside

    monkeypatch.setattr(verdict_store, '_set_aside', meets)
    try:
        _, report, _ = _prune()
    finally:
        for lock in locks:
            release(lock)
    _adds_up(report, 1)
    if sys.platform == 'win32' and (when, how) == ('after', 'running'):
        # No gate knows the folder by that name. If one did, its open file would hold it there.
        assert 'its name back' in _left(report)[empty.name]
        return
    assert (empty / 'results.jsonl').is_file()
    if (when, how) == ('after', 'whole'):
        # The gate found no folder of that name any more, and made one.
        assert (report['removed'], report['left']) == ([str(empty)], [])
    elif how == 'whole':
        assert (report['removed'], report['kept'], report['left']) == ([], 1, [])
    else:
        assert 'still' in _left(report)[empty.name]
    assert list(_store().iterdir()) == [empty]


_SLOW_PRUNE = """
import os, sys, time
from convoy.interface import cli
unlink = os.unlink
def slow(path, *arguments, **options):
    if 'convoy-gone-' in str(path):
        time.sleep(0.2)
    unlink(path, *arguments, **options)
os.unlink = slow
print('ready', file=sys.stderr, flush=True)
sys.stdin.readline()
sys.argv[1:] = ['store', 'prune', '--json']
cli.app()
"""


def test_two_prunes_at_once_tell_each_folder_once_and_none_as_left(aged: _Project) -> None:
    """Each folder takes longer to delete than anything is tried again."""
    old = {str(_run(aged, days)) for days in (400, 401, 402)}
    for folder in old:
        for number in range(2, 5):
            Path(folder, 'checks', f'{number:02d}-ok.log').touch()
    prunes = [
        subprocess.Popen(
            [sys.executable, '-c', _SLOW_PRUNE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    try:
        for each in prunes:
            assert each.stderr is not None
            assert each.stderr.readline().strip() == b'ready'
        for each in prunes:
            assert each.stdin is not None
            each.stdin.write(b'\n')
            each.stdin.flush()
        told = [each.communicate(timeout=HANG_GUARD_SECONDS) for each in prunes]
    finally:
        for each in prunes:
            each.kill()
            each.wait(HANG_GUARD_SECONDS)
    reports = [json.loads(out) for out, _ in told]
    assert sorted(path for report in reports for path in report['removed']) == sorted(old)
    assert [(report['left'], report['kept']) for report in reports] == [([], 0)] * 2
    assert b'another pruning is at work' in told[0][1] + told[1][1]
    assert list(_store().iterdir()) == []


@pytest.mark.parametrize('name', ['envelope.json', 'envelope.json.tmp'])
def test_nobody_reads_a_folder_that_was_pruned(
    project: _Project, judged: Callable[..., Path], name: str
) -> None:
    run = judged(1, red=True)
    aside = run.rename(_pruned(run))
    (aside / 'envelope.json').rename(aside / name)
    asked = ['verify', str(project.file), '-w', str(project.workspace), '--json', '--results']
    for place in (_store(), _store().parent, aside):
        report = json.loads(CliRunner().invoke(cli.app, [*asked, str(place)]).stdout)
        assert report['checks'][0]['state'] == 'never_run'
        assert report['left_aside'] == []
    other = aside.rename(_store().parent / 'other')
    _link(aside, other)
    assert _verified(project) == (EXIT_BLOCKED, {'ok': 'never_run'})
    code, told = project.gate('--log-dir', _store() / 'convoy-gone-named123')
    assert (code, told['outcome']) == (EXIT_USAGE, 'usage')
    assert 'convoy-gone-named123' in told['error']


class _Killed(BaseException):
    """What ends a pruning that is killed."""


class _Steps:
    """Every change of the files that ``os`` makes, in this process. It can end at one of them."""

    _CHANGES = ('rename', 'replace', 'unlink', 'rmdir', 'utime')

    def __init__(self, patched: pytest.MonkeyPatch) -> None:
        self._left = threading.local()
        # A function of ``os`` and the last part of the path that it is refused for.
        self.refused: set[tuple[str, str]] = set()
        for name in self._CHANGES:
            patched.setattr(os, name, self._step(name, getattr(os, name)))

    def _step(self, name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def act(path: Any, *arguments: Any, **options: Any) -> Any:
            left = getattr(self._left, 'steps', None)
            if left == 0:
                raise _Killed  # And at each later one: nothing tidies up after a kill.
            if (name, Path(path).name) in self.refused:
                raise PermissionError(13, 'used by another process', str(path))
            if left is not None:
                self._left.steps = left - 1
            return real(path, *arguments, **options)

        return act

    def prune(self, stop_after: int | None = None) -> bool:
        """Prune, and let it be killed after that many steps; whether it was."""
        self._left.steps = stop_after
        try:
            verdict_store.prune(os.environ)
        except _Killed:
            return True
        finally:
            self._left.steps = None
        return False


def _as_0_21_reads(store: Path) -> set[str]:
    """What ``convoy verify --results`` of version 0.21 reads: in any folder, whatever its name."""
    return {path.parent.name for path in store.rglob('*.json', recurse_symlinks=True)}


def test_a_prune_that_is_killed_anywhere_leaves_nothing_that_counts_but_whole_runs(
    project: _Project,
    judged: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nor for a convoy of an earlier version that reads the same store."""
    green, red = judged(101, lines=False), judged(100, red=True)
    shutil.copytree(_store(), tmp_path / 'copy')
    monkeypatch.setattr(verdict_store, '_BETWEEN_TRIES_SECONDS', 0)
    steps = _Steps(monkeypatch)
    for stop in range(100):
        killed = steps.prune(stop)
        whole = {run.name for run in (green, red) if (run / 'envelope.json').is_file()}
        assert _as_0_21_reads(_store()) == whole
        assert whole in ({green.name, red.name}, {red.name}, set())
        assert _verified(project)[1] == {'ok': 'red' if whole else 'never_run'}
        steps.prune()
        assert _as_0_21_reads(_store()) == set(), 'half a run passes for a young one'
        if not killed:
            break
        shutil.rmtree(_store())
        shutil.copytree(tmp_path / 'copy', _store())
    assert 10 < stop < 99


# --- the promise, at random ---------------------------------------------------------------

_ROUNDS = 30
_TREES = ('1' * 40, '2' * 40, '3' * 40)
_OBSTACLES = ('note', 'link', 'line', 'locked', 'rename', 'log', 'folder', 'account', 'shut')


def test_no_prune_changes_an_answer_but_to_never_run(
    project: _Project,
    judged: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs, obstacles and the steps at which a pruning is killed, at random.

    The answers are those of the code that ``convoy verify`` decides by. The promise does not
    depend on how that code decides between a green and a red of one tree: when its rule changes,
    this test has to go on holding as it is, and the order of the pruning is what gives way.
    """
    chance = random.Random(20270102)
    patterns = [judged(1, red=red).rename(tmp_path / f'red-{red}') for red in (False, True)]
    spec = read_series(project.file, project.workspace, os.environ).spec
    store, limit = _store(), 10 * 86400
    fault_of, read_bytes = machine.fault_of, Path.read_bytes
    strange: dict[str, str] = {}
    pruning = False
    seen: Counter[str] = Counter()
    steps = _Steps(monkeypatch)

    def fault(path: Path, kind: str) -> str | None:
        if strange.get(path.parent.name) == 'account':
            return 'belongs to another account'
        return fault_of(path, kind)

    def read(path: Path) -> bytes:
        if pruning and path.name == 'envelope.json' and strange.get(path.parent.name) == 'shut':
            raise PermissionError(13, 'Permission denied', str(path))
        return read_bytes(path)

    monkeypatch.setattr(verdict_store, '_BETWEEN_TRIES_SECONDS', 0)
    monkeypatch.setattr(verdict_store, 'fault_of', fault)
    monkeypatch.setattr(Path, 'read_bytes', read)

    def recorded(tree: str) -> tuple[str, set[str]]:
        """The answer for *tree*, and the folders it is taken from."""
        gates, aside = read_results(store, Question(spec.id, tree))
        (check,) = cover(spec.checks, gates, tree, (), aside).checks
        return check.state, {gate.source.split('/')[0] for gate in gates}

    def make(now: float) -> tuple[float, bool, str, Path]:
        """A run of any tree: its end, whether it is young, its tree and its folder."""
        folder = store / f'convoy-gate-{chance.getrandbits(32):08x}'
        shutil.copytree(chance.choice(patterns), folder)
        envelope, tree = folder / 'envelope.json', chance.choice(_TREES)
        told = json.loads(envelope.read_text(encoding='utf-8'))
        envelope.write_text(json.dumps({**told, 'tree': tree}), encoding='utf-8')
        ended, last_line = now - chance.uniform(0.7, 1.6) * limit, chance.uniform(0, limit / 5)
        if ends and chance.random() < 0.3:
            ended = chance.choice(ends)
            seen['ended together'] += 1
        ends.append(ended)
        _end(folder, ended, lines=chance.random() < 0.5, last_line=last_line)
        return ended, ended - last_line >= now - limit, tree, folder

    def obstruct(folder: Path, what: str) -> None:
        strange[folder.name] = what
        seen[what] += 1
        if what == 'note':
            (folder / 'note.txt').touch()
        elif what == 'link':
            _link(folder / 'checks' / '02-ok.log', tmp_path)
        elif what == 'line':
            (folder / 'results.jsonl').write_text('[]\n', encoding='utf-8')
        elif what == 'locked':
            locks.append(gate_record._mark_running(folder))
        elif what == 'rename':
            steps.refused.add(('rename', folder.name))
        elif what == 'folder':
            steps.refused.add(('rmdir', _pruned(folder).name))
        elif what == 'log':
            steps.refused.add(('unlink', '01-ok.log'))

    for _ in range(_ROUNDS):
        shutil.rmtree(store)
        store.mkdir()
        locks: list[int] = []
        ends: list[float] = []
        now = time.time()
        made = [make(now) for _ in range(9)]
        for *_, folder in chance.sample(made, 2):
            obstruct(folder, chance.choice(_OBSTACLES))
        last = {tree: recorded(tree)[0] for tree in _TREES}
        for how in chance.choices(['killed', 'killed twice', 'two at once', 'whole'], k=3):
            seen[how] += 1
            pruning = True
            if how == 'two at once':
                # The one that goes first may be killed while the other waits.
                with ThreadPoolExecutor(2) as both:
                    list(both.map(steps.prune, (chance.randrange(30), None)))
            elif how == 'whole':
                steps.prune()
            else:
                for _ in range(1 + (how == 'killed twice')):
                    steps.prune(chance.randrange(30))
            pruning = False
            for tree, before in last.items():
                state, _ = recorded(tree)
                assert state in (before, 'never_run'), (how, tree, strange)
                seen[f'{before} to {state}'] += 1
                last[tree] = state
        for lock in locks:
            release(lock)
        odd = {tree for *_, tree, folder in made if folder.name in strange}
        strange.clear()
        steps.refused.clear()
        steps.prune()
        assert not list(store.glob('convoy-gone-*'))
        for tree in {*_TREES} - odd:
            # What is young stays, and what ended after it: no run that lost a part passes for one.
            runs = [run for run in made if run[2] == tree]
            first = min((ended for ended, young, *_ in runs if young), default=now)
            assert recorded(tree)[1] == {run[3].name for run in runs if run[0] >= first}
            seen['whole trees'] += 1
    for each in (*_OBSTACLES, 'killed twice', 'two at once', 'whole trees', 'ended together'):
        assert seen[each], seen
    for state in ('red', 'green'):
        assert seen[f'{state} to {state}'] > 20, seen
        assert seen[f'{state} to never_run'] > 2, seen
