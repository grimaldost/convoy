"""Tests for the store of an account: where it is, its settings, and what a gate leaves.

The gates are real ones of ``convoy gate``, ``convoy_gate`` and the hook, and every store is one
the test made.
"""

import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS
from survivors import wait_for_file
from typer.testing import CliRunner

import convoy.interface.cli as cli
import convoy.interface.mcp.server as srv
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.interface import gate_record
from convoy.interface.file_lock import open_file, release, try_lock
from convoy.interface.hook import HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT, run_hook
from convoy.interface.verdict_store import read_account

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
