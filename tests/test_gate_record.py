"""Tests for the folder a gate run leaves, through ``convoy gate`` and ``convoy_gate``.

The place of the folders nobody named, its settings, the hook and the pruning are in
``test_verdict_store.py``.

The checks are real commands. Each one is a small script beside the workspace, so nothing in
the workspace is the test's own and an empty workspace afterwards says that convoy wrote
nothing there.
"""

import asyncio
import errno
import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS, start_timeouts_when
from pipes import full_pipe
from survivors import wait_for_file
from typer.testing import CliRunner

import convoy.interface.cli as cli
import convoy.interface.gate_runner as gate_runner
import convoy.interface.gate_service as gate_service
import convoy.interface.mcp.server as srv
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.core.gate import LogDirError
from convoy.core.spec import Check, GateSpec
from convoy.interface import gate_record

runner = CliRunner()

_PASS = 'print("fine")'
_MANY_LINES = 5000
_NOISY_RED = f"""\
import sys
print('the failure: expected 3, got 4')
for number in range({_MANY_LINES}):
    print('other line', number)
sys.exit(1)
"""


@dataclass
class _Gate:
    """A workspace, a gate file whose checks are scripts, and the ways to run it."""

    root: Path
    checks: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.workspace.mkdir()

    @property
    def workspace(self) -> Path:
        return self.root / 'workspace'

    @property
    def file(self) -> Path:
        return self.root / 'gate.toml'

    def check(self, name: str, script: str, *, extra: str = '') -> None:
        path = self.root / f'check-{len(self.checks)}.py'
        path.write_text(script, encoding='utf-8')
        self.checks.append(
            f'[[checks]]\nname = \'{name}\'\nrun = \'"{sys.executable}" "{path}"\'\n'
            f'blocking = true\nindependent = false\n{extra}'
        )
        self.file.write_text(
            '[series]\nid = "recorded"\n\n' + '\n'.join(self.checks), encoding='utf-8'
        )

    def arguments(self, *arguments: str | Path) -> list[str]:
        return ['gate', str(self.file), '-w', str(self.workspace), *map(str, arguments)]

    def run(self, *arguments: str | Path) -> tuple[int, dict[str, Any], str]:
        """``convoy gate --json``: the exit code, the printed object and stderr."""
        result = runner.invoke(cli.app, self.arguments('--json', *arguments))
        assert result.stdout, result.stderr
        return result.exit_code, json.loads(result.stdout), result.stderr

    def call(self, **arguments: Any) -> dict[str, Any]:
        """The same gate through ``convoy_gate``."""
        return asyncio.run(srv.convoy_gate(str(self.workspace), str(self.file), **arguments))


@pytest.fixture
def gate(tmp_path: Path) -> _Gate:
    return _Gate(tmp_path)


def _records_root() -> Path:
    """Where a gate of the test makes a default folder."""
    return Path(os.environ['CONVOY_HOME'], 'store')


def _results(folder: Path) -> list[dict[str, Any]]:
    """The entries of ``results.jsonl``, each without what its line has beside the entry."""
    entries = []
    for line in (folder / 'results.jsonl').read_text(encoding='utf-8').splitlines():
        entry = json.loads(line)
        assert list(entry)[:3] == ['schema_version', 'run_id', 'ts']
        assert entry.pop('schema_version') == 2
        assert entry.pop('run_id') == folder.name
        assert datetime.fromisoformat(entry.pop('ts')).tzinfo is not None
        assert entry.pop('key') is None
        entries.append(entry)
    return entries


def _records(envelope: dict[str, Any]) -> list[dict[str, str]]:
    return [item for item in envelope['advisories'] if item['kind'] == 'record']


def _files(folder: Path) -> set[str]:
    return {path.relative_to(folder).as_posix() for path in folder.rglob('*') if not path.is_dir()}


def _ran(marker: Path) -> str:
    return f'open({str(marker)!r}, "w").close()'


def _link(link: Path, target: Path) -> None:
    """A second way to *target* that needs no privilege: a junction on Windows."""
    if sys.platform == 'win32':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def _live_in(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    for variable in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(variable, str(home))


def _cannot_be_used(gate: _Gate, monkeypatch: pytest.MonkeyPatch, folder: str) -> None:
    """*folder* refuses the gate as a named one, and leaves it without a record as the root."""
    code, envelope, _ = gate.run('--log-dir', folder)
    assert (code, envelope['error_kind'], envelope['log_dir']) == (EXIT_USAGE, 'spec', None)
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', folder)
    code, envelope, _ = gate.run()
    assert (code, envelope['log_dir']) == (EXIT_OK, None)
    (advisory,) = _records(envelope)
    assert 'CONVOY_GATE_LOG_ROOT' in advisory['message']


def _unread(*arguments: str | Path) -> subprocess.CompletedProcess[bytes]:
    """``convoy`` in a process of its own, with a stderr whose reader has left."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        return subprocess.run(
            [sys.executable, '-m', 'convoy', *map(str, arguments)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=writer,
            check=False,
        )
    finally:
        os.close(writer)


# --- what a run leaves --------------------------------------------------------------------


def test_a_reds_whole_output_is_in_the_file_its_entry_names(gate: _Gate) -> None:
    gate.check('noisy', _NOISY_RED)
    code, envelope, stderr = gate.run()

    (entry,) = envelope['checks']
    folder = Path(envelope['log_dir'])
    assert code == EXIT_BLOCKED
    assert folder.is_absolute()
    assert folder.name.startswith('convoy-gate-')
    assert str(folder) in stderr
    assert 'the failure' not in entry['output_tail']
    assert entry['output_truncated'] is True
    assert Path(entry['output_path']) == folder / 'checks' / '01-noisy.log'
    lines = Path(entry['output_path']).read_text(encoding='utf-8').splitlines()
    assert lines[:2] == ['stdout:', 'the failure: expected 3, got 4']
    assert lines.count(f'other line {_MANY_LINES - 1}') == 1
    assert len(lines) == _MANY_LINES + 3
    assert _records(envelope) == []
    assert list(gate.workspace.iterdir()) == []


def test_the_default_folder_differs_per_run_and_over_mcp(
    gate: _Gate, capsys: pytest.CaptureFixture[str]
) -> None:
    gate.check('ok', _PASS)
    first, second = gate.call(), gate.call()
    assert first['log_dir'] != second['log_dir']
    captured = capsys.readouterr()
    for envelope in (first, second):
        assert _files(Path(envelope['log_dir'])) == {
            'checks/01-ok.log',
            'results.jsonl',
            'envelope.json',
        }
    assert captured.out == '', 'the stdio server owns stdout'
    assert captured.err == '', 'its host may never read stderr'


def test_a_log_holds_both_streams_as_convoy_decoded_them(gate: _Gate, tmp_path: Path) -> None:
    gate.check(
        'streams',
        'import sys\n'
        'sys.stdout.buffer.write(b"  caf\\xc3\\xa9 \\xff\\r\\nno line end")\n'
        'sys.stderr.buffer.write(b"\\nto stderr\\n\\n")\n',
    )
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    log = Path(envelope['checks'][0]['output_path']).read_bytes()
    assert log == ('stdout:\n  caf\u00e9 \ufffd\nno line end\nstderr:\n\nto stderr\n\n'.encode())
    assert envelope['checks'][0]['output_truncated'] is False


def test_the_whole_envelope_is_recorded_whatever_the_caller_asked_for(
    gate: _Gate, tmp_path: Path
) -> None:
    gate.check('ok', _PASS)
    _, printed, _ = gate.run('--log-dir', tmp_path / 'json')
    recorded = (tmp_path / 'json' / 'envelope.json').read_bytes()
    assert json.loads(recorded) == printed
    assert b'\r' not in recorded

    for mode, arguments in (('brief', ['--brief']), ('plain', [])):
        folder = tmp_path / mode
        result = runner.invoke(cli.app, gate.arguments('--log-dir', folder, *arguments))
        assert result.exit_code == EXIT_OK
        assert str(folder) in result.stderr
        assert str(folder) not in result.stdout
        envelope = json.loads((folder / 'envelope.json').read_text(encoding='utf-8'))
        assert envelope['log_dir'] == str(folder)
        assert [entry['name'] for entry in envelope['checks']] == ['ok']

    assert 'log_dir' not in gate.call(brief=True, log_dir=str(tmp_path / 'mcp-brief'))
    recorded = json.loads((tmp_path / 'mcp-brief' / 'envelope.json').read_text(encoding='utf-8'))
    assert [entry['name'] for entry in recorded['checks']] == ['ok']


def test_results_hold_the_entry_of_every_finished_check_past_the_cap(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ('one', 'two', 'three'):
        gate.check(name, _PASS)
    _, whole, _ = gate.run('--log-dir', tmp_path / 'whole')
    assert _results(tmp_path / 'whole') == whole['checks']

    monkeypatch.setattr(gate_service, '_CHECK_CAP', 1)
    _, cut, _ = gate.run('--log-dir', tmp_path / 'cut')
    assert [entry['name'] for entry in cut['checks']] == ['one']
    assert [entry['name'] for entry in _results(tmp_path / 'cut')] == ['one', 'two', 'three']


def test_a_log_is_named_by_position_and_a_safe_short_name(gate: _Gate, tmp_path: Path) -> None:
    gate.check('skipped', _PASS, extra='phases = ["other"]\n')
    gate.check('../a b:\u00e7/..\\con', _PASS, extra='phases = ["this"]\n')
    gate.check('Az0._-' + 'x' * 300, _PASS, extra='phases = ["this"]\n')
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs', '--phase', 'this')
    first, second = (Path(entry['output_path']) for entry in envelope['checks'])
    assert first.name == '01-.._a_b___.._con.log'
    assert second.name.startswith('02-Az0._-xxx')
    assert len(second.name) < 100
    assert first.parent == second.parent == tmp_path / 'logs' / 'checks'
    assert first.is_file()
    assert second.is_file()


def test_the_log_of_a_timed_out_check_holds_what_was_read(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printed = tmp_path / 'printed'
    gate.check(
        'hangs',
        f'import time\nprint("before the limit", flush=True)\n{_ran(printed)}\n'
        f'time.sleep({HANG_GUARD_SECONDS})\n',
        extra='\n[governance]\ntimeout_seconds = 1\n',
    )
    start_timeouts_when(monkeypatch, lambda: wait_for_file(printed))
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    (entry,) = envelope['checks']
    assert entry['timed_out'] is True
    assert 'before the limit' in Path(entry['output_path']).read_text(encoding='utf-8')


def test_a_check_whose_command_never_ran_has_a_line_and_no_log(tmp_path: Path) -> None:
    """The surfaces refuse this one before the folder exists; a guard can still trip later."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    command = f'"{sys.executable}" -c "print(1)"'
    refused = Check(name='held-out', run=command, blocking=True, independent=True)
    recorder = gate_record.GateRecorder(tmp_path / 'logs')
    recorder.open(workspace)
    gate_runner.SubprocessGateRunner(recorder=recorder).run(
        workspace, [refused, Check(name='ok', run=command, blocking=True)]
    )
    assert recorder.close() == ()
    first, second = _results(tmp_path / 'logs')
    assert (first['name'], first['output_path'], first['output_truncated']) == (
        'held-out',
        None,
        False,
    )
    assert Path(second['output_path']).name == '02-ok.log'
    assert _files(tmp_path / 'logs') == {'results.jsonl', 'checks/02-ok.log'}


def test_a_killed_gate_leaves_its_finished_checks(gate: _Gate, tmp_path: Path) -> None:
    started, release = tmp_path / 'started', tmp_path / 'release'
    folder = tmp_path / 'new' / 'logs'
    gate.check('first', _PASS)
    gate.check(
        'second',
        f'import pathlib, time\n{_ran(started)}\n'
        f'end = time.monotonic() + {HANG_GUARD_SECONDS}\n'
        f'while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < end:\n'
        '    time.sleep(0.05)\n',
    )
    stderr = tmp_path / 'stderr'
    with stderr.open('wb') as stderr_file:
        process = subprocess.Popen(
            [sys.executable, '-m', 'convoy', *gate.arguments('--log-dir', folder)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
        )
        try:
            wait_for_file(started, process)
            told = stderr.read_text(encoding='utf-8')
            before_the_kill = _results(folder)
        finally:
            process.kill()
            process.wait(HANG_GUARD_SECONDS)
            release.touch()
    assert str(folder) in told, 'the folder is named before the checks run'
    assert [entry['name'] for entry in before_the_kill] == ['first']
    assert _results(folder) == before_the_kill
    assert _files(folder) == {'results.jsonl', 'checks/01-first.log'}


# --- a folder that is refused -------------------------------------------------------------


@pytest.mark.parametrize('where', ['workspace', 'inside', 'inside-by-dots', 'in-use', 'a-file'])
def test_a_named_folder_that_cannot_serve_is_refused_before_any_check(
    gate: _Gate, tmp_path: Path, where: str
) -> None:
    used = tmp_path / 'used'
    used.mkdir()
    (used / 'kept.txt').write_text('kept', encoding='utf-8')
    folder = {
        'workspace': gate.workspace,
        'inside': gate.workspace / 'new' / 'logs',
        'inside-by-dots': used / '..' / 'workspace' / 'logs',
        'in-use': used,
        'a-file': used / 'kept.txt',
    }[where]
    marker = tmp_path / 'ran'
    gate.check('marks', _ran(marker))

    code, envelope, stderr = gate.run('--log-dir', folder)
    assert code == EXIT_USAGE
    assert envelope['outcome'] == 'usage'
    assert envelope['error_kind'] == 'spec'
    assert envelope['log_dir'] is None
    assert str(folder) in stderr
    over_mcp = gate.call(log_dir=str(folder))
    assert over_mcp == envelope
    assert not marker.exists()
    assert list(gate.workspace.iterdir()) == []
    assert _files(used) == {'kept.txt'}


def test_a_workspace_given_as_a_relative_path_still_holds_no_record(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('ok', _PASS)
    monkeypatch.chdir(gate.workspace)
    folder = str(gate.workspace / 'logs')
    result = runner.invoke(cli.app, ['gate', str(gate.file), '-w', '.', '--log-dir', folder])
    assert result.exit_code == EXIT_USAGE
    assert list(gate.workspace.iterdir()) == []


# On Linux and macOS no second spelling that stays apart from the first once resolved can be made
# without privileges: it takes a mount that ignores case, or one folder mounted twice.
@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has these spellings')
@pytest.mark.parametrize('spelled', ['named', 'variable', 'workspace'])
def test_another_spelling_of_the_workspace_is_still_the_workspace(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    gate.check('ok', _PASS)
    other = Path(f'\\\\?\\{gate.workspace}')
    assert not other.resolve().is_relative_to(gate.workspace)
    if spelled == 'variable':
        monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(other / 'records'))
        code, envelope, _ = gate.run()
        assert (code, envelope['log_dir']) == (EXIT_OK, None)
    else:
        workspace, logs = (
            (gate.workspace, other / 'logs')
            if spelled == 'named'
            else (other, gate.workspace / 'logs')
        )
        arguments = ['gate', str(gate.file), '-w', str(workspace), '--log-dir', str(logs)]
        assert runner.invoke(cli.app, arguments).exit_code == EXIT_USAGE
    assert list(gate.workspace.iterdir()) == []


@pytest.mark.parametrize('named_by', ['log-dir', 'variable', 'file'])
def test_a_link_that_leads_into_the_workspace_holds_no_record(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_by: str
) -> None:
    gate.check('ok', _PASS)
    inside, link = gate.workspace / 'inside', tmp_path / 'link'
    inside.mkdir()
    _link(link, inside)
    if named_by == 'log-dir':
        code, envelope, _ = gate.run('--log-dir', link / 'logs')
        assert code == EXIT_USAGE
    else:
        if named_by == 'variable':
            monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(link))
        else:
            settings = Path(os.environ['CONVOY_HOME'], 'config.toml')
            settings.write_text(f"store = '{link}'\n", encoding='utf-8')
        code, envelope, _ = gate.run()
        assert code == EXIT_OK
    assert envelope['log_dir'] is None
    assert list(inside.iterdir()) == []


def test_of_two_runs_given_one_folder_at_once_the_second_is_refused(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both found the folder empty; one of them laid it out first."""
    late, early = (gate_record.GateRecorder(tmp_path / 'logs') for _ in range(2))
    lay_out = gate_record._lay_out

    def after_the_other(folder: Path) -> None:
        monkeypatch.setattr(gate_record, '_lay_out', lay_out)
        early.open(gate.workspace)
        lay_out(folder)

    monkeypatch.setattr(gate_record, '_lay_out', after_the_other)
    with pytest.raises(LogDirError):
        late.open(gate.workspace)
    assert late.log_dir is None
    assert early.log_dir == str(tmp_path / 'logs')


def test_a_folder_name_no_system_takes_is_a_refusal(gate: _Gate) -> None:
    """Over MCP a name can hold a NUL, which no path may."""
    gate.check('ok', _PASS)
    envelope = gate.call(log_dir='a\0b')
    assert (envelope['outcome'], envelope['error_kind']) == ('usage', 'spec')


def test_a_named_folder_that_exists_and_is_empty_is_used(gate: _Gate, tmp_path: Path) -> None:
    gate.check('ok', _PASS)
    (tmp_path / 'logs').mkdir()
    code, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert code == EXIT_OK
    assert envelope['log_dir'] == str(tmp_path / 'logs')


def test_a_relative_folder_resolves_against_the_working_directory(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('ok', _PASS)
    monkeypatch.chdir(tmp_path)
    _, envelope, _ = gate.run('--log-dir', 'logs')
    assert envelope['log_dir'] == str(tmp_path / 'logs')
    assert Path(gate.call(log_dir='others')['log_dir']) == tmp_path / 'others'


def test_every_other_refusal_comes_before_the_folder(gate: _Gate, tmp_path: Path) -> None:
    gate.check('ok', _PASS)
    folder = tmp_path / 'logs'
    code, envelope, stderr = gate.run('--log-dir', folder, '--phase', 'nope')
    assert (code, envelope['error_kind'], envelope['log_dir']) == (EXIT_USAGE, 'spec', None)
    assert str(folder) not in stderr

    gate.workspace.rmdir()
    over_mcp = gate.call(log_dir=str(folder))
    assert (over_mcp['exit_code'], over_mcp['error_kind']) == (EXIT_USAGE, 'filesystem')
    assert over_mcp['log_dir'] is None
    assert not folder.exists()


def test_a_usage_envelope_for_a_file_that_does_not_load_has_no_folder(
    gate: _Gate, tmp_path: Path
) -> None:
    gate.file.write_text('[series]\nid = "no-checks"\n', encoding='utf-8')
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert envelope['log_dir'] is None
    assert gate.call()['log_dir'] is None
    assert not (tmp_path / 'logs').exists()


@pytest.mark.parametrize('named_by', ['log-dir', 'mcp', 'variable'])
def test_a_tilde_at_the_start_is_the_home_folder(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_by: str
) -> None:
    gate.check('ok', _PASS)
    home = tmp_path / 'home'
    _live_in(monkeypatch, home)
    monkeypatch.chdir(tmp_path)
    if named_by == 'variable':
        monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', '~/records')
        _, envelope, _ = gate.run()
        assert Path(envelope['log_dir']).parent == home / 'records'
    else:
        if named_by == 'mcp':
            envelope = gate.call(log_dir='~/records')
        else:
            _, envelope, _ = gate.run('--log-dir', '~/records')
        assert envelope['log_dir'] == str(home / 'records')
    assert not (tmp_path / '~').exists()


@pytest.mark.parametrize('name', ['~somebody', '$PLACE', '%PLACE%', 'a~'])
def test_nothing_else_in_a_folder_name_is_expanded(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    gate.check('ok', _PASS)
    monkeypatch.setenv('PLACE', str(tmp_path / 'expanded'))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', f'{name}/records')
    _, envelope, _ = gate.run()
    assert Path(envelope['log_dir']).parent == tmp_path / name / 'records'
    _, envelope, _ = gate.run('--log-dir', f'{name}/named')
    assert envelope['log_dir'] == str(tmp_path / name / 'named')


@pytest.mark.parametrize('home', ['unknown', 'relative'])
def test_a_home_folder_that_is_not_known_cannot_be_used(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    gate.check('ok', _PASS)
    monkeypatch.chdir(tmp_path)
    if home == 'relative':
        _live_in(monkeypatch, Path('relative'))
    else:
        monkeypatch.setattr(os.path, 'expanduser', lambda path: path)
    _cannot_be_used(gate, monkeypatch, '~/records')
    assert not (tmp_path / '~').exists()
    assert not (tmp_path / 'relative').exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows makes a folder in a device')
def test_a_folder_that_is_not_there_once_made_cannot_be_used(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('ok', _PASS)
    _cannot_be_used(gate, monkeypatch, 'nul')


# --- where the default folder is made -----------------------------------------------------


def test_an_empty_variable_names_no_folder(gate: _Gate, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', '')
    gate.check('ok', _PASS)
    _, envelope, _ = gate.run()
    folder = Path(envelope['log_dir'])
    assert folder.name.startswith('convoy-gate-')
    assert folder.parent == _records_root()


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no mode for others')
def test_nobody_else_may_read_a_default_folder(gate: _Gate) -> None:
    gate.check('ok', _PASS)
    _, envelope, _ = gate.run()
    assert stat.S_IMODE(Path(envelope['log_dir']).stat().st_mode) == 0o700


def test_the_variable_names_the_folder_default_folders_are_made_in(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('ok', _PASS)
    root = tmp_path / 'new' / 'records'
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(root))
    _, named, _ = gate.run('--log-dir', tmp_path / 'named')
    assert named['log_dir'] == str(tmp_path / 'named')
    assert not root.exists(), 'the variable has no say beside a named folder'

    _, envelope, _ = gate.run()
    folders = [Path(envelope['log_dir']), Path(gate.call()['log_dir'])]
    assert set(root.iterdir()) == set(folders)
    assert len(set(folders)) == 2
    assert all(folder.name.startswith('convoy-gate-') for folder in folders)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', 'relative')
    _, envelope, _ = gate.run()
    assert Path(envelope['log_dir']).parent == tmp_path / 'relative'


@pytest.mark.parametrize('why', ['the-workspace', 'inside', 'a-file', 'below-a-file'])
def test_a_variable_that_cannot_be_used_changes_no_exit_code(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    file = tmp_path / 'file'
    file.write_text('kept', encoding='utf-8')
    root = {
        'the-workspace': gate.workspace,
        'inside': gate.workspace / 'new' / 'records',
        'a-file': file,
        'below-a-file': file / 'records',
    }[why]
    monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(root))
    gate.check('ok', _PASS)
    code, envelope, stderr = gate.run()
    assert (code, envelope['outcome']) == (EXIT_OK, 'completed')
    assert envelope['log_dir'] is None
    assert envelope['checks'][0]['output_path'] is None
    (advisory,) = _records(envelope)
    assert 'CONVOY_GATE_LOG_ROOT' in advisory['message']
    assert advisory['message'] in stderr
    assert gate.call()['outcome'] == 'completed'
    assert list(gate.workspace.iterdir()) == []
    assert file.read_text(encoding='utf-8') == 'kept'


@pytest.mark.parametrize('why', ['inside', 'cannot-be-made'])
def test_a_gate_without_a_possible_default_folder_runs_without_a_record(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    inside, file = gate.workspace / 'home', tmp_path / 'file'
    if why == 'inside':
        inside.mkdir()
        monkeypatch.setenv('CONVOY_HOME', str(inside))
    else:
        # No folder can be made below a file.
        file.touch()
        monkeypatch.setenv('CONVOY_HOME', str(file))
    monkeypatch.setenv('CONVOY_GATE_SLOTS', '0')
    gate.check('noisy', _NOISY_RED)

    code, envelope, stderr = gate.run()
    assert code == EXIT_BLOCKED
    assert envelope['log_dir'] is None
    (entry,) = envelope['checks']
    assert entry['output_path'] is None
    assert entry['output_truncated'] is True
    (advisory,) = _records(envelope)
    assert set(advisory) == {'kind', 'where', 'message'}
    assert advisory['message'] in stderr
    if why == 'inside':
        assert str(inside) in advisory['message']
        assert not (inside / 'store').exists()
    else:
        assert str(file) in advisory['message']


# --- a write that fails once the checks run -----------------------------------------------


def test_a_lost_file_changes_no_verdict_and_is_named(gate: _Gate, tmp_path: Path) -> None:
    folder = tmp_path / 'logs'
    gate.check('first', _PASS)
    gate.check(
        'breaks',
        'import os, pathlib, shutil\n'
        f'folder = pathlib.Path({str(folder)!r})\n'
        'shutil.rmtree(folder / "checks")\n'
        'os.remove(folder / "results.jsonl")\n'
        '(folder / "envelope.json" / "in the way").mkdir(parents=True)\n',
    )
    code, envelope, stderr = gate.run('--log-dir', folder)
    assert code == EXIT_OK
    assert envelope['outcome'] == 'completed'
    assert [entry['passed'] for entry in envelope['checks']] == [True, True]
    assert envelope['checks'][1]['output_path'] is None
    (advisory,) = _records(envelope)
    for name in ('checks/01-first.log', 'checks/02-breaks.log', 'results.jsonl'):
        assert name in advisory['message']
    assert advisory['message'] in stderr
    assert 'envelope.json' in stderr
    assert _files(folder) == set(), 'no part of an envelope stays behind'


def test_a_result_that_could_not_be_written_goes_in_with_the_next_one(
    gate: _Gate, tmp_path: Path
) -> None:
    results = tmp_path / 'logs' / 'results.jsonl'
    aside = tmp_path / 'aside'
    gate.check('first', _PASS)
    gate.check('takes', f'import os\nos.replace({str(results)!r}, {str(aside)!r})')
    gate.check('gives', f'import os\nos.replace({str(aside)!r}, {str(results)!r})')
    code, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert code == EXIT_OK
    assert _results(tmp_path / 'logs') == envelope['checks']
    assert _records(envelope) == []


@pytest.mark.parametrize('length', [4, 100_000])
def test_what_follows_the_last_whole_line_is_replaced(
    gate: _Gate, tmp_path: Path, length: int
) -> None:
    """Also when it is longer than the line that replaces it."""
    results = tmp_path / 'logs' / 'results.jsonl'
    gate.check('first', _PASS)
    gate.check(
        'tears', f'with open({str(results)!r}, "ab") as file:\n    file.write(b"x" * {length})'
    )
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert _results(tmp_path / 'logs') == envelope['checks']


@pytest.mark.parametrize('left', [0, 10])
def test_results_a_check_cut_short_are_written_again(
    gate: _Gate, tmp_path: Path, left: int
) -> None:
    results = tmp_path / 'logs' / 'results.jsonl'
    gate.check('first', _PASS)
    gate.check('cuts', f'import os\nos.truncate({str(results)!r}, {left})')
    gate.check('last', _PASS)
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert b'\0' not in results.read_bytes()
    assert _results(tmp_path / 'logs') == envelope['checks']
    assert _records(envelope) == []


def test_a_write_that_fails_half_way_leaves_whole_lines(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('first', _PASS)
    gate.check('second', _PASS)
    real_open = Path.open
    written: list[Path] = []

    def open_on_a_full_disk(self: Path, mode: str = 'r', *arguments: Any, **options: Any) -> Any:
        file = real_open(self, mode, *arguments, **options)
        if self.name == 'results.jsonl' and '+' in mode:
            written.append(self)
            if len(written) == 2:
                write = file.write

                def half(data: bytes) -> None:
                    write(data[: len(data) // 2])
                    raise OSError(errno.ENOSPC, 'no space left')

                file.write = half
        return file

    monkeypatch.setattr(Path, 'open', open_on_a_full_disk)
    code, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    monkeypatch.undo()
    assert code == EXIT_OK
    assert [entry['name'] for entry in _results(tmp_path / 'logs')] == ['first']
    (advisory,) = _records(envelope)
    assert 'results.jsonl (no space left)' in advisory['message']


@pytest.mark.parametrize('change', ['os.truncate(log, 3)', 'open(log, "a").write("more")'])
def test_a_log_another_check_changed_is_named(gate: _Gate, tmp_path: Path, change: str) -> None:
    log = tmp_path / 'logs' / 'checks' / '01-first.log'
    gate.check('first', _PASS)
    gate.check('changes', f'import os\nlog = {str(log)!r}\n{change}')
    code, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert code == EXIT_OK
    (advisory,) = _records(envelope)
    assert 'checks/01-first.log' in advisory['message']
    assert '02-changes.log' not in advisory['message']


def test_the_envelope_is_not_written_over_what_a_check_left(gate: _Gate, tmp_path: Path) -> None:
    """Its name while it is written may be taken, by a pipe that nobody reads for one."""
    taken = tmp_path / 'logs' / 'envelope.json.tmp'
    gate.check('takes', f'open({str(taken)!r}, "w").write("mine")')
    code, _, stderr = gate.run('--log-dir', tmp_path / 'logs')
    assert code == EXIT_OK
    assert taken.read_text(encoding='utf-8') == 'mine'
    assert not (tmp_path / 'logs' / 'envelope.json').exists()
    assert 'envelope.json could not be written' in stderr


def test_the_envelope_is_moved_into_place(gate: _Gate, tmp_path: Path) -> None:
    """A second name of the file that stood there keeps the old content."""
    target, aside = tmp_path / 'logs' / 'envelope.json', tmp_path / 'aside'
    gate.check(
        'plants',
        f'import os\nopen({str(target)!r}, "w").write("old")\n'
        f'os.link({str(target)!r}, {str(aside)!r})',
    )
    _, envelope, _ = gate.run('--log-dir', tmp_path / 'logs')
    assert json.loads(target.read_text(encoding='utf-8')) == envelope
    assert aside.read_text(encoding='utf-8') == 'old'


def test_an_oserror_that_ends_the_gate_keeps_what_finished(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.check('first', _PASS)
    gate.check('second', _PASS)
    real_run = gate_runner.run_with_timeout

    def vanishing(command: str, *arguments: Any, **options: Any) -> Any:
        if 'check-1.py' in command:
            # The workspace is what went: a shell that alone cannot start is a class of the check.
            gate.workspace.rename(tmp_path / 'vanished')
            raise OSError('mount vanished')
        return real_run(command, *arguments, **options)

    monkeypatch.setattr(gate_runner, 'run_with_timeout', vanishing)
    code, envelope, _ = gate.run('--log-dir', tmp_path / 'cli')
    assert (code, envelope['error_kind']) == (EXIT_USAGE, 'filesystem')
    assert envelope['log_dir'] == str(tmp_path / 'cli')
    (tmp_path / 'vanished').rename(gate.workspace)
    assert gate.call(log_dir=str(tmp_path / 'mcp'))['log_dir'] == str(tmp_path / 'mcp')
    for folder in (tmp_path / 'cli', tmp_path / 'mcp'):
        assert [entry['name'] for entry in _results(folder)] == ['first']
        assert _files(folder) == {'results.jsonl', 'checks/01-first.log'}


# --- the verdict stands, whatever happened to the place it is told in ---------------------


@pytest.mark.skipif(
    sys.platform == 'win32', reason='Windows keeps the working directory of a process in place'
)
@pytest.mark.parametrize('mode', ['plain', '--brief', '--json', 'mcp'])
def test_a_workspace_a_check_removed_and_remade_still_has_its_verdict(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    folder = str(gate.workspace)
    gate.check('remakes', f'import os\nos.rmdir({folder!r})\nos.mkdir({folder!r})')
    monkeypatch.chdir(gate.workspace)
    if mode == 'mcp':
        envelope = asyncio.run(srv.convoy_gate('.', str(gate.file)))
        assert (envelope['outcome'], envelope['workspace']) == ('completed', folder)
        return
    options = [] if mode == 'plain' else [mode]
    result = runner.invoke(cli.app, ['gate', str(gate.file), '-w', '.', *options])
    assert result.exit_code == EXIT_OK, result.exception
    assert 'completed' in result.stdout


@pytest.mark.parametrize(('script', 'code'), [(_PASS, EXIT_OK), (_NOISY_RED, EXIT_BLOCKED)])
def test_a_stderr_nobody_reads_leaves_the_exit_code(gate: _Gate, script: str, code: int) -> None:
    gate.check('check', script)
    result = _unread(*gate.arguments('--json'))
    assert result.returncode == code
    assert json.loads(result.stdout)['exit_code'] == code


@pytest.mark.parametrize('mode', ['plain', '--json'])
def test_a_stderr_nobody_reads_does_not_stop_a_discovered_gate(gate: _Gate, mode: str) -> None:
    """One whose project is not trusted, so there is a note to print before it runs."""
    gate.check('ok', _PASS)
    spec = gate.workspace / '.convoy' / 'gate.toml'
    spec.parent.mkdir()
    spec.write_bytes(gate.file.read_bytes())
    result = _unread('gate', '-w', gate.workspace, *([] if mode == 'plain' else [mode]))
    assert result.returncode == EXIT_OK
    if mode == 'plain':
        assert result.stdout.split() == [b'completed']
    else:
        assert json.loads(result.stdout)['outcome'] == 'completed'


@pytest.mark.parametrize('mode', ['plain', '--json'])
@pytest.mark.parametrize('why', ['unknown-phase', 'folder-in-use', 'no-such-file'])
def test_a_stderr_nobody_reads_leaves_a_refusal_a_refusal(
    gate: _Gate, tmp_path: Path, why: str, mode: str
) -> None:
    gate.check('ok', _PASS)
    options = {
        'unknown-phase': ['--phase', 'unknown'],
        'folder-in-use': ['--log-dir', tmp_path],
        'no-such-file': [],
    }[why]
    if why == 'no-such-file':
        gate.file.unlink()
    result = _unread(*gate.arguments(*options, *([] if mode == 'plain' else [mode])))
    assert result.returncode == EXIT_USAGE
    if mode == 'plain':
        assert result.stdout == b''
    else:
        assert json.loads(result.stdout)['outcome'] == 'usage'


@pytest.mark.parametrize(
    'options', [['-w', 'absent'], ['--independent', 'name'], ['--trust'], ['--init']]
)
def test_a_stderr_nobody_reads_leaves_the_other_refusals_too(
    gate: _Gate, options: list[str]
) -> None:
    if options == ['--init']:
        spec = gate.workspace / '.convoy' / 'gate.toml'
        spec.parent.mkdir()
        spec.touch()
    result = _unread('gate', '-w', gate.workspace, *options)
    assert (result.returncode, result.stdout) == (EXIT_USAGE, b'')


def test_a_captured_stderr_holds_no_colour_codes(gate: _Gate) -> None:
    gate.check('paints', 'import sys\nprint("\\033[31mnot blue\\033[0m")\nsys.exit(1)')
    result = subprocess.run(
        [sys.executable, '-m', 'convoy', *gate.arguments('--json')],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert result.returncode == EXIT_BLOCKED
    assert b'not blue' in result.stderr
    assert b'\033' not in result.stderr
    assert '\033[31mnot blue' in json.loads(result.stdout)['checks'][0]['detail']


# --- the server says nothing on its stderr ------------------------------------------------

_CALL = """\
import asyncio, json, sys
from convoy.interface.mcp.server import convoy_gate
print(json.dumps(asyncio.run(convoy_gate(**json.loads(sys.argv[1])))))
"""


@pytest.mark.parametrize('what', ['folder', 'no-folder', 'lost-envelope'])
def test_convoy_gate_answers_beside_a_stderr_that_takes_nothing_more(
    gate: _Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A host may never read it. A write then does not fail, it waits."""
    logs = tmp_path / 'logs'
    call = {'workspace': str(gate.workspace), 'series_file': str(gate.file)}
    if what == 'lost-envelope':
        gate.check('takes', f'open({str(logs / "envelope.json.tmp")!r}, "w").close()')
        call['log_dir'] = str(logs)
    else:
        gate.check('ok', _PASS)
    if what == 'no-folder':
        monkeypatch.setenv('CONVOY_GATE_LOG_ROOT', str(gate.workspace))
    with full_pipe() as writer:
        answer = subprocess.run(
            [sys.executable, '-c', _CALL, json.dumps(call)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=writer,
            timeout=HANG_GUARD_SECONDS,
            check=True,
        )
    envelope = json.loads(answer.stdout)
    assert envelope['outcome'] == 'completed'
    messages = [advisory['message'] for advisory in _records(envelope)]
    if what == 'folder':
        assert messages == []
        assert Path(envelope['log_dir'], 'envelope.json').is_file()
    elif what == 'no-folder':
        assert envelope['log_dir'] is None
        assert 'CONVOY_GATE_LOG_ROOT' in messages[0]
    else:
        assert not (logs / 'envelope.json').exists()
        assert str(logs / 'envelope.json') in messages[0]


# --- who does not record ------------------------------------------------------------------


def test_a_gate_nobody_asked_to_record_leaves_no_folder(gate: _Gate) -> None:
    check = Check(name='ok', run=f'"{sys.executable}" -c "print(1)"', blocking=True)
    spec = GateSpec(id='silent', checks=(check,), timeout_seconds=60)
    outcome = gate_service.run_gate(spec, gate.workspace)
    envelope = gate_service.gate_envelope(spec, gate.workspace, outcome)
    assert envelope['log_dir'] is None
    assert envelope['checks'][0]['output_path'] is None
    assert _records(envelope) == []
    assert not _records_root().exists()


def test_the_suites_gates_record_under_the_sessions_directory(
    gate: _Gate, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """In a child process too."""
    gate.check('ok', _PASS)
    child = subprocess.run(
        [sys.executable, '-m', 'convoy', *gate.arguments('--json')],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding='utf-8',
        check=True,
    )
    for envelope in (gate.run()[1], json.loads(child.stdout)):
        assert Path(envelope['log_dir']).is_relative_to(tmp_path_factory.getbasetemp())


def test_a_check_that_its_class_kept_from_running_has_its_line(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    checks = (
        Check(name='tool', run='exit 0', blocking=True, requires=('no-such-command-zz',)),
        Check(name='sealed', run='exit 0', blocking=True, pins=(('gone.py', 'ab' * 32),)),
    )
    spec = GateSpec(id='rec', checks=checks, timeout_seconds=60)
    recorder = gate_record.GateRecorder(tmp_path / 'log')

    gate_service.run_gate(spec, workspace, recorder=recorder)

    lines = (tmp_path / 'log' / 'results.jsonl').read_text(encoding='utf-8').splitlines()
    assert [(line['class'], line['output_path']) for line in map(json.loads, lines)] == [
        ('environment', None),
        ('seal', None),
    ]


def test_each_run_of_a_repeated_check_keeps_its_output(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    script = workspace / 'twice.py'
    script.write_text(
        'import pathlib, sys\n'
        "seen = pathlib.Path('ran').exists()\n"
        "pathlib.Path('ran').write_text('')\n"
        "print('second' if seen else 'first')\n"
        'sys.exit(0 if seen else 1)\n',
        encoding='utf-8',
    )
    check = Check(name='flaky', run=f'"{sys.executable}" twice.py', blocking=True, reruns=1)
    spec = GateSpec(id='rec', checks=(check,), timeout_seconds=60)
    recorder = gate_record.GateRecorder(tmp_path / 'log')

    outcome = gate_service.run_gate(spec, workspace, recorder=recorder)

    assert recorder.close() == ()
    logs = tmp_path / 'log' / 'checks'
    assert sorted(path.name for path in logs.iterdir()) == ['01-flaky.log', '01-flaky.run2.log']
    assert 'first' in (logs / '01-flaky.log').read_text(encoding='utf-8')
    assert 'second' in (logs / '01-flaky.run2.log').read_text(encoding='utf-8')
    (result,) = outcome.verdict.results
    assert result.output_path == str(logs / '01-flaky.run2.log')
    first, last = _results(tmp_path / 'log')
    assert [run['passed'] for run in last['runs']] == [False, True]
    assert first['runs'] == last['runs'][:1]
