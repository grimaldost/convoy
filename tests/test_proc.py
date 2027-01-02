"""Tests for the bounded-timeout process runner, including a real no-orphan reaping test.

The load-bearing test (``test_timeout_reaps_grandchild_no_orphan``) genuinely spawns a
process tree three levels deep — the runner's shell, a child ``python``, and a grandchild
``python`` — on this machine. The grandchild holds a connection to the test; after the
timeout fires we speak to it, and the connection must be dead rather than answered, i.e. the
tree-kill reached the grandchild and it was not orphaned.
"""

import ctypes
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

import pytest
from clocks import (
    HANG_GUARD_SECONDS,
    let_the_kill_finish,
    refuse_the_kill,
    start_timeouts_when,
    without_a_container,
)
from survivors import PRINTED, surviving_process, wait_for_file

import convoy.interface.proc as proc_module
from convoy.interface.gate_service import HOOK_MARGIN_SECONDS
from convoy.interface.proc import (
    ProcResult,
    kill_process_tree,
    process_is_alive,
    run_with_timeout,
    wait_with_timeout,
)

# ``sys.executable`` (the venv python) is reused for every spawned process so the tree is
# built from the same interpreter the test itself runs under.
_PY = sys.executable

# What ends a command where the system offers nothing that holds all its processes.
_PLAIN_KILL = 'process tree' if sys.platform == 'win32' else 'process group'


def test_exit_zero_captures_stdout() -> None:
    result = run_with_timeout(
        f'{_PY} -c "print(\'ok\')"',
        cwd=Path.cwd(),
        timeout_seconds=30.0,
    )
    assert result.exit_code == 0
    assert 'ok' in result.stdout
    assert result.timed_out is False


def test_nonzero_exit_code_is_reported() -> None:
    result = run_with_timeout(
        f'{_PY} -c "import sys; sys.exit(3)"',
        cwd=Path.cwd(),
        timeout_seconds=30.0,
    )
    assert result.exit_code == 3
    assert result.timed_out is False


def test_result_is_frozen_dataclass() -> None:
    result = run_with_timeout(f'{_PY} -c "pass"', cwd=Path.cwd(), timeout_seconds=30.0)
    assert isinstance(result, ProcResult)


def test_undecodable_bytes_decode_to_replacement_not_a_crash() -> None:
    """Child output no text encoding accepts degrades to U+FFFD instead of raising.

    Byte 0x90 is undefined in cp1252 (the Windows locale default) and invalid as UTF-8,
    so an implicit locale-default decode raises ``UnicodeDecodeError`` and kills the whole
    run mid-series. The decode policy must pin UTF-8 with replacement on both pipes.
    """
    result = run_with_timeout(
        f'"{_PY}" -c "import sys; sys.stdout.buffer.write(b\'\\x90ok\'); '
        f"sys.stderr.buffer.write(b'\\x81')\"",
        cwd=Path.cwd(),
        timeout_seconds=30.0,
    )
    assert result.exit_code == 0
    assert result.stdout == '�ok'
    assert result.stderr == '�'
    assert result.timed_out is False


def test_utf8_child_output_decodes_as_utf8_not_as_the_locale_default() -> None:
    """Agent-produced UTF-8 (a check mark) decodes to the same text on every locale.

    Under a cp1252 locale default the bytes E2 9C 93 decode to mojibake instead of
    '✓', silently corrupting gate details and fix briefs even when nothing crashes.
    """
    result = run_with_timeout(
        f'"{_PY}" -c "import sys; sys.stdout.buffer.write(\'\\u2713\'.encode())"',
        cwd=Path.cwd(),
        timeout_seconds=30.0,
    )
    assert result.exit_code == 0
    assert result.stdout == '✓'


def test_timeout_reaps_grandchild_no_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grandchild that outlives its timeout must be reaped by the whole-tree kill.

    The child launches a grandchild that connects back to the test, then blocks so the whole
    tree stays alive until killed. The timeout starts counting once the grandchild has
    connected. After the kill the test sends it a byte: an orphan answers, while the system
    closes the connection of a dead process, so one of the two always happens.
    """
    grandchild = tmp_path / 'grandchild.py'
    child = tmp_path / 'child.py'
    connections: list[socket.socket] = []

    with socket.create_server(('127.0.0.1', 0)) as server:
        server.settimeout(HANG_GUARD_SECONDS)
        grandchild.write_text(
            'import socket\n'
            f'with socket.create_connection({server.getsockname()!r}) as test:\n'
            '    if test.recv(1):\n'
            "        test.sendall(b'!')\n",
            encoding='utf-8',
        )
        # Not waiting on the grandchild is the point: orphaning it is the failure this test
        # guards against. It holds none of the child's pipes, so an orphan cannot keep the
        # runner waiting for their end.
        child.write_text(
            'import subprocess, sys, time\n'
            f'subprocess.Popen([sys.executable, {str(grandchild)!r}], stdin=subprocess.DEVNULL,\n'
            '    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
            f'time.sleep({HANG_GUARD_SECONDS})\n',
            encoding='utf-8',
        )

        def grandchild_connects() -> None:
            connection, _ = server.accept()
            connection.settimeout(HANG_GUARD_SECONDS)
            connections.append(connection)

        start_timeouts_when(monkeypatch, grandchild_connects)
        let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
        result = run_with_timeout(f'"{_PY}" "{child}"', cwd=tmp_path, timeout_seconds=0.5)

    # The timeout, not a natural exit, ended it.
    assert result.timed_out is True
    assert result.exit_code == -1

    (connection,) = connections
    with connection:
        try:
            connection.sendall(b'?')
            answer = connection.recv(1)
        except ConnectionError:
            answer = b''
    assert answer == b'', 'the grandchild answered after the tree-kill: orphaned, not reaped'


# --- a timeout ends, whatever is left behind -----------------------------------------------


@pytest.mark.parametrize('command', ['hangs', 'exits'])
def test_a_timeout_ends_while_a_survivor_holds_the_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The wait after the kill has a limit, and the output read before it is kept.

    ``exits`` is a command that ends by itself: the output is still open, so it is waited for
    until the timeout like the one that hangs. The survivor answering afterwards is the proof
    that nobody waited for it. It first writes a megabyte to the output it still holds, which
    would block it if the abandoned readers stopped reading, and which they do not keep.
    """
    readers: list[proc_module._OutputReader] = []

    class Reader(proc_module._OutputReader):
        def __init__(self, stream: IO[bytes]) -> None:
            super().__init__(stream)
            readers.append(self)

    monkeypatch.setattr(proc_module, '_OutputReader', Reader)
    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    with surviving_process(tmp_path) as survivor:
        start_timeouts_when(monkeypatch, survivor.wait_until_orphaned)
        result = run_with_timeout(getattr(survivor, command), cwd=tmp_path, timeout_seconds=0.5)
        assert survivor.answers(after_writing=True), (
            'the timeout returned only once the survivor was gone'
        )
        assert [len(reader.text()) for reader in readers] == [0, 0]

    # Windows kills nothing for a command that has exited: the kill looks below its parents.
    gone = command == 'exits' and sys.platform == 'win32'
    assert result == ProcResult(
        exit_code=-1,
        stdout=f'{PRINTED}\n',
        stderr='',
        timed_out=True,
        survivor=True,
        killed_by=None if gone else _PLAIN_KILL,
    )


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no process group to kill')
def test_the_group_kill_reaches_descendants_of_a_command_that_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path, leaves_group=False) as descendant:
        start_timeouts_when(monkeypatch, descendant.wait_until_orphaned)
        result = run_with_timeout(descendant.exits, cwd=tmp_path, timeout_seconds=0.5)
        assert not descendant.answers()

    assert result.timed_out is True
    assert result.survivor is False
    assert (result.killed_by, result.proven) == ('process group', False)


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows kills through a command')
def test_the_kill_command_has_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def popen(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        assert argv[0] == 'taskkill'
        stuck = [_PY, '-c', f'import time; time.sleep({HANG_GUARD_SECONDS})']
        started.append(real_popen(stuck, **kwargs))
        return started[-1]

    monkeypatch.setattr(proc_module, 'KILL_LIMIT_SECONDS', 0.5)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    try:
        kill_process_tree(2**30)  # no such process, should the stand-in ever be missed
        assert started[0].poll() is None, 'the kill returned only once its command had ended'
    finally:
        for process in started:
            process.kill()
            process.wait()


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows kills through a command')
def test_no_kill_command_starts_for_a_command_that_has_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would find nothing, and a slow one could meet the process id in new hands."""
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def popen(argv: str | list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(argv, **kwargs))
        return started[-1]

    def command_has_exited() -> None:
        survivor.wait_until_orphaned()
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while process_is_alive(started[0].pid):
            assert time.monotonic() < guard, 'the command never exited'

    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    with surviving_process(tmp_path) as survivor:
        start_timeouts_when(monkeypatch, command_has_exited)
        result = run_with_timeout(survivor.exits, cwd=tmp_path, timeout_seconds=0.5)

    assert result.survivor is True
    assert not [process.args for process in started if process.args[0] == 'taskkill']


def test_a_dead_command_is_reaped_while_a_survivor_holds_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait after the kill ends at the open output, before it asks for the command."""
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def popen(argv: str | list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(argv, **kwargs))
        return started[-1]

    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    with surviving_process(tmp_path) as survivor:
        start_timeouts_when(monkeypatch, survivor.wait_until_orphaned)
        _wait_for_the_death_after_the_drain(monkeypatch)
        result = run_with_timeout(survivor.hangs, cwd=tmp_path, timeout_seconds=0.5)

    assert result.survivor is True
    # Read, not asked with ``poll``, which would reap it here.
    assert started[0].returncode is not None


def _wait_for_the_death_after_the_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the second wait, the drain, until the killed command has ended.

    A slow machine may take longer to end it than the drain lasts, and the command can only be
    reaped once it is dead. Nothing here reaps it.
    """
    wrapped = proc_module._ends_within
    waits: list[object] = []

    def ends_within(
        child: subprocess.Popen[bytes],
        readers: Sequence[proc_module._OutputReader],
        seconds: float,
    ) -> bool:
        ended = wrapped(child, readers, seconds)
        waits.append(child)
        if len(waits) == 2:
            _wait_until_dead_unreaped(child)
        return ended

    monkeypatch.setattr(proc_module, '_ends_within', ends_within)


def _wait_until_dead_unreaped(child: subprocess.Popen[bytes]) -> None:
    """Return once *child* has ended, leaving it to whoever reaps it."""
    guard = time.monotonic() + HANG_GUARD_SECONDS
    while True:
        if sys.platform == 'win32':
            if not process_is_alive(child.pid):
                return
        elif os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
            return
        assert time.monotonic() < guard, 'the killed command never ended'
        time.sleep(0.02)


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows kills through a command')
def test_a_timeout_ends_beside_a_kill_command_that_never_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_popen = subprocess.Popen
    stuck = [_PY, '-c', f'import time; time.sleep({HANG_GUARD_SECONDS})']
    started: list[subprocess.Popen[bytes]] = []

    def popen(argv: str | list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(stuck if argv[0] == 'taskkill' else argv, **kwargs))
        return started[-1]

    monkeypatch.setattr(proc_module, 'KILL_LIMIT_SECONDS', 0.5)
    monkeypatch.setattr(proc_module, 'DRAIN_LIMIT_SECONDS', 0.5)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    without_a_container(monkeypatch)
    try:
        result = run_with_timeout(subprocess.list2cmdline(stuck), tmp_path, timeout_seconds=0.5)
        still_running = [process.poll() is None for process in started]
    finally:
        monkeypatch.undo()
        for process in started:
            kill_process_tree(process.pid)
            process.wait()
    assert (result.exit_code, result.timed_out, result.survivor) == (-1, True, True)
    assert still_running == [True, True], 'the timeout returned only once one of them had ended'


def test_a_kill_that_cannot_start_leaves_a_timeout_and_the_command_is_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One process, whatever it has come to at the limit: no launcher to leave another behind."""
    refuse_the_kill(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    sleep = f'import time; time.sleep({HANG_GUARD_SECONDS * 2})'
    child = _start([sys._base_executable, '-c', sleep])
    try:
        result = wait_with_timeout(child, 0.5)
        still_running = child.poll() is None
    finally:
        child.kill()
        child.wait()
    assert result == ProcResult(
        exit_code=-1, stdout='', stderr='', timed_out=True, killed_by=_PLAIN_KILL
    )
    assert not still_running


def test_a_command_no_kill_can_end_leaves_a_timeout_and_is_a_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused() -> None:
        raise PermissionError('the process cannot be ended')

    sleep = f'import time; time.sleep({HANG_GUARD_SECONDS})'
    child = _start([sys._base_executable, '-c', sleep])
    try:
        with monkeypatch.context() as patched:
            refuse_the_kill(patched)
            let_the_kill_finish(patched, drain_seconds=0.5)
            patched.setattr(child, 'kill', refused)
            result = wait_with_timeout(child, 0.5)
        assert child.poll() is None, 'the command was to outlive the wait'
    finally:
        child.kill()
        child.wait()
    assert result == ProcResult(
        exit_code=-1, stdout='', stderr='', timed_out=True, survivor=True, killed_by=_PLAIN_KILL
    )


def test_output_that_comes_between_the_limit_and_the_end_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command writes and ends only once the kill has returned, so the drain is waited for."""
    limit = tmp_path / 'limit'
    printed = tmp_path / 'printed'
    script = tmp_path / 'late.py'
    script.write_text(
        'import os, sys, time\n'
        "print('before the limit', flush=True)\n"
        f'open({str(printed)!r}, "w", encoding="utf-8").close()\n'
        f'guard = time.monotonic() + {HANG_GUARD_SECONDS}\n'
        f'while not os.path.exists({str(limit)!r}) and time.monotonic() < guard:\n'
        '    time.sleep(0.02)\n'
        "print('after it', flush=True)\n"
        "print('after it too', file=sys.stderr, flush=True)\n",
        encoding='utf-8',
    )

    def kill(*_: object) -> None:
        limit.touch()

    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    monkeypatch.setattr(proc_module, 'kill_process_tree', kill)
    start_timeouts_when(monkeypatch, lambda: wait_for_file(printed))
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, timeout_seconds=0.5)
    assert result == ProcResult(
        exit_code=-1,
        stdout='before the limit\nafter it\n',
        stderr='after it too\n',
        timed_out=True,
        survivor=False,
        killed_by=_PLAIN_KILL,
    )


def test_a_command_that_outlives_the_kill_with_its_output_closed_is_a_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started with no shell and no launcher around it: either would hold the output open too.

    A virtual environment's own ``python`` is such a launcher on Windows.
    """
    closed = tmp_path / 'closed'
    quiet = (
        'import os, time; os.close(1); os.close(2); '
        f'open({str(closed)!r}, "w", encoding="utf-8").close(); time.sleep({HANG_GUARD_SECONDS})'
    )
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    monkeypatch.setattr(proc_module, 'kill_process_tree', lambda *_: None)
    start_timeouts_when(monkeypatch, lambda: wait_for_file(closed))
    child = _start([sys._base_executable, '-c', quiet])
    try:
        result = wait_with_timeout(child, 0.5)
        assert child.poll() is None, 'the command was to outlive the wait'
    finally:
        child.kill()
        child.wait()
    assert (result.timed_out, result.survivor) == (True, True)


def _start(argv: list[str]) -> subprocess.Popen[bytes]:
    """A command as :func:`wait_with_timeout` takes it, with no shell around it."""
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=sys.platform != 'win32',
    )


def test_a_timeout_ends_within_the_margin_the_hook_keeps() -> None:
    """The hook's plan does not count these limits, so one late check must fit its margin."""
    late = proc_module.KILL_LIMIT_SECONDS + proc_module.DRAIN_LIMIT_SECONDS
    assert late < HOOK_MARGIN_SECONDS


def test_a_command_that_closes_its_output_is_still_waited_for(tmp_path: Path) -> None:
    script = tmp_path / 'quiet.py'
    script.write_text(
        'import os, sys, time\n'
        "print('done talking', flush=True)\n"
        'os.close(1)\n'
        'os.close(2)\n'
        'time.sleep(0.5)\n'
        'os._exit(3)\n',
        encoding='utf-8',
    )
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, HANG_GUARD_SECONDS)
    assert result == ProcResult(exit_code=3, stdout='done talking\n', stderr='', timed_out=False)


def test_a_command_that_closes_its_output_and_hangs_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    closed = tmp_path / 'closed'
    script = tmp_path / 'quiet.py'
    script.write_text(
        'import os, time\n'
        'os.close(1)\n'
        'os.close(2)\n'
        f'open({str(closed)!r}, "w", encoding="utf-8").close()\n'
        f'time.sleep({HANG_GUARD_SECONDS})\n',
        encoding='utf-8',
    )
    start_timeouts_when(monkeypatch, lambda: wait_for_file(closed))
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, timeout_seconds=0.5)
    assert (result.exit_code, result.stdout, result.stderr) == (-1, '', '')
    assert (result.timed_out, result.survivor) == (True, False)


def test_characters_and_line_endings_split_between_writes_decode_whole(tmp_path: Path) -> None:
    """The output is read as it arrives, so a piece can end inside either."""
    script = tmp_path / 'pieces.py'
    script.write_text(
        'import sys, time\n'
        "for piece in (b'a\\r', b'\\nb\\xe2\\x9c', b'\\x93\\rc\\r\\n\\xe2'):\n"
        '    sys.stdout.buffer.write(piece)\n'
        '    sys.stdout.buffer.flush()\n'
        '    time.sleep(0.2)\n',
        encoding='utf-8',
    )
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, HANG_GUARD_SECONDS)
    assert result.stdout == 'a\nb\u2713\nc\n\ufffd'


def test_a_command_that_writes_a_lot_on_both_streams_is_captured_whole(tmp_path: Path) -> None:
    script = tmp_path / 'loud.py'
    script.write_text(
        'import sys\n'
        'for number in range(40):\n'
        "    sys.stdout.write(f'{number:09}\\n' * 10_000)\n"
        "    sys.stderr.write(f'{number:09}\\n' * 10_000)\n",
        encoding='utf-8',
    )
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, HANG_GUARD_SECONDS)
    expected = ''.join(f'{number:09}\n' * 10_000 for number in range(40))
    assert result.exit_code == 0
    # Compared outside the assert: a failure would print megabytes.
    both_whole = result.stdout == expected and result.stderr == expected
    assert both_whole, (len(result.stdout), len(result.stderr), len(expected))


# --- what holds the processes of a check ---------------------------------------------------


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has job objects')
@pytest.mark.parametrize('command', ['hangs', 'exits'])
def test_a_job_object_ends_a_process_whose_parent_has_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The one a walk of the parents misses, also when the command itself has exited."""
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path) as descendant:
        start_timeouts_when(monkeypatch, descendant.wait_until_orphaned)
        result = run_with_timeout(getattr(descendant, command), cwd=tmp_path, timeout_seconds=0.5)
        assert not descendant.answers()

    assert result.stdout == f'{PRINTED}\n'
    assert (result.exit_code, result.timed_out) == (-1, True)
    assert (result.killed_by, result.survivor, result.proven) == ('job object', False, True)


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has job objects')
@pytest.mark.parametrize('refused', ['AssignProcessToJobObject', 'NtResumeProcess'])
def test_a_command_no_job_can_hold_runs_once_and_is_ended_by_its_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    ran = tmp_path / 'ran'
    script = tmp_path / 'hang.py'
    script.write_text(
        'import time\n'
        f'with open({str(ran)!r}, "a", encoding="utf-8") as file:\n'
        "    file.write('once')\n"
        f'time.sleep({HANG_GUARD_SECONDS})\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(proc_module, f'_{refused}', lambda *_: 0)
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    start_timeouts_when(monkeypatch, lambda: wait_for_file(ran))
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, timeout_seconds=0.5)
    assert ran.read_text('utf-8') == 'once'
    assert (result.timed_out, result.killed_by) == (True, 'process tree')
    assert (result.survivor, result.proven) == (False, False)


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has job objects')
def test_a_job_that_still_holds_a_process_after_the_kill_is_told_as_a_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proc_module._JobObject, 'is_empty', lambda self: False)
    monkeypatch.setattr(proc_module, 'DRAIN_LIMIT_SECONDS', 0.5)
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    result = run_with_timeout(hang, tmp_path, timeout_seconds=0.5)
    assert (result.killed_by, result.survivor, result.proven) == ('job object', True, False)


def test_a_process_left_by_a_command_that_ended_by_itself_lives_on(tmp_path: Path) -> None:
    """Only a kill ends what a check started: a server it leaves for the next check stays."""
    pid = tmp_path / 'pid'
    script = tmp_path / 'leaves.py'
    script.write_text(
        'import subprocess, sys\n'
        f"left = [sys.executable, '-c', 'import time; time.sleep({HANG_GUARD_SECONDS})']\n"
        'child = subprocess.Popen(left, stdin=-3, stdout=-3, stderr=-3)\n'
        f'with open({str(pid)!r}, "w", encoding="utf-8") as file:\n'
        '    file.write(str(child.pid))\n',
        encoding='utf-8',
    )
    result = run_with_timeout(f'"{_PY}" "{script}"', tmp_path, HANG_GUARD_SECONDS)
    left = int(pid.read_text('utf-8'))
    try:
        assert (result.exit_code, result.timed_out, result.killed_by) == (0, False, None)
        assert process_is_alive(left)
    finally:
        if sys.platform == 'win32':
            kill_process_tree(left)
        else:
            os.kill(left, signal.SIGKILL)


class _CgroupFiles:
    """A folder that answers as the control groups of Linux do, for the group of one check.

    It stands in for the kernel: a new group has its files, a process that writes its number
    into ``cgroup.procs`` is in it, and ``cgroup.kill`` empties it.
    """

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, *, kills: bool = True) -> None:
        self.mount, self.proc = root / 'cgroup', root / 'proc'
        self.own = self.mount / 'user' / 'app.scope'
        self.own.mkdir(parents=True)
        (self.own / 'cgroup.procs').write_text('', encoding='utf-8')
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'self' / 'cgroup').write_text('0::/user/app.scope\n', encoding='utf-8')
        self.kills = kills
        real_mkdir, real_rmdir = os.mkdir, os.rmdir

        def mkdir(path: str | Path, *args: int, **how: int) -> None:
            real_mkdir(path, *args, **how)
            if Path(path).parent == self.own:
                for name in ['cgroup.procs', *(['cgroup.kill'] if self.kills else [])]:
                    (Path(path) / name).write_text('', encoding='utf-8')
                (Path(path) / 'cgroup.events').write_text('populated 1\nfrozen 0\n', 'utf-8')

        def rmdir(path: str | Path) -> None:
            if Path(path).parent == self.own:
                if (Path(path) / 'cgroup.procs').read_text('utf-8').strip():
                    raise OSError(16, 'the group has processes')
                for file in Path(path).iterdir():
                    file.unlink()
            real_rmdir(path)

        monkeypatch.setattr(os, 'mkdir', mkdir)
        monkeypatch.setattr(os, 'rmdir', rmdir)

    def make(self) -> proc_module._ControlGroup | None:
        return proc_module._ControlGroup.make(mount=self.mount, proc=self.proc)

    def enter(self, group: proc_module._ControlGroup, pid: int) -> None:
        (self.proc / str(pid)).mkdir()
        path = f'0::/user/app.scope/{group.folder.name}\n'
        (self.proc / str(pid) / 'cgroup').write_text(path, encoding='utf-8')
        (group.folder / 'cgroup.procs').write_text(f'{pid}\n', encoding='utf-8')

    def groups(self) -> list[Path]:
        return [path for path in self.own.iterdir() if path.is_dir()]


def _named(pid: int) -> Any:
    """What the group asks of a command: its number."""
    return SimpleNamespace(pid=pid)


def test_a_control_group_kills_all_that_is_in_it_and_proves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stand-in of the test below, for a machine that offers no group."""
    files = _CgroupFiles(tmp_path, monkeypatch)
    group = files.make()
    assert group is not None
    files.enter(group, 41)
    assert group.kill(_named(41)) is True
    assert (group.folder / 'cgroup.kill').read_text('utf-8') == '1'
    assert group.is_empty() is False
    (group.folder / 'cgroup.events').write_text('populated 0\nfrozen 0\n', 'utf-8')
    (group.folder / 'cgroup.procs').write_text('', 'utf-8')
    assert group.is_empty() is True
    group.close()
    assert files.groups() == []


def test_a_command_that_did_not_enter_its_control_group_is_not_ended_by_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account may make a group and yet be refused to move a process into it."""
    files = _CgroupFiles(tmp_path, monkeypatch)
    group = files.make()
    assert group is not None
    (files.proc / '41').mkdir()
    (files.proc / '41' / 'cgroup').write_text('0::/user/app.scope\n', encoding='utf-8')
    assert group.kill(_named(41)) is False
    assert group.kill(_named(42)) is False  # one the system knows nothing of
    assert (group.folder / 'cgroup.kill').read_text('utf-8') == ''


def test_what_a_command_left_goes_back_to_the_group_of_convoy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process a check leaves behind stays alive, and no group is left for it."""
    files = _CgroupFiles(tmp_path, monkeypatch)
    group = files.make()
    assert group is not None
    files.enter(group, 41)
    moved: list[str] = []
    real_write = proc_module._write_pid

    def write_pid(procs: Path, pid: str) -> None:
        real_write(procs, pid)
        moved.append(pid)
        (group.folder / 'cgroup.procs').write_text('', encoding='utf-8')

    monkeypatch.setattr(proc_module, '_write_pid', write_pid)
    group.close()
    assert moved == ['41']
    assert (files.own / 'cgroup.procs').read_text('utf-8') == '41'
    assert files.groups() == []


@pytest.mark.parametrize('cause', ['no kill file', 'no group', 'outside', 'refused'])
def test_a_system_without_a_usable_control_group_offers_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    files = _CgroupFiles(tmp_path, monkeypatch, kills=cause != 'no kill file')
    own = files.proc / 'self' / 'cgroup'
    if cause == 'no group':
        own.write_text('3:cpu:/x\n', encoding='utf-8')
    elif cause == 'outside':
        own.write_text('0::/../other\n', encoding='utf-8')
    elif cause == 'refused':

        def refuse(path: object, *args: object) -> None:
            raise PermissionError(13, 'not yours')

        monkeypatch.setattr(os, 'mkdir', refuse)
    assert files.make() is None
    assert files.groups() == []


def _a_group_is_offered() -> bool:
    """Whether this account may make a control group here, as in a systemd scope of its own."""
    if sys.platform != 'linux':
        return False
    group = proc_module._ControlGroup.make()
    if group is None:
        return False
    group.close()
    return True


@pytest.mark.skipif(not _a_group_is_offered(), reason='no control group this account may use')
def test_a_control_group_ends_a_process_that_left_the_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path) as descendant:
        start_timeouts_when(monkeypatch, descendant.wait_until_orphaned)
        result = run_with_timeout(descendant.hangs, cwd=tmp_path, timeout_seconds=0.5)
        assert not descendant.answers()

    assert result.stdout == f'{PRINTED}\n'
    assert result.stderr == ''
    assert (result.killed_by, result.survivor, result.proven) == ('control group', False, True)


# --- the limit on a silence ------------------------------------------------------------------


def test_a_command_that_says_nothing_is_ended_at_the_limit_on_its_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    result = run_with_timeout(hang, tmp_path, HANG_GUARD_SECONDS, silence_seconds=1)
    assert (result.silent, result.timed_out, result.exit_code) == (True, False, -1)
    assert result.killed_by is not None


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
def test_a_silence_is_counted_from_the_last_output_on_either_stream(
    tmp_path: Path, stream: str
) -> None:
    """It works for longer than the limit in all, and never for as long without a word."""
    script = tmp_path / 'talks.py'
    script.write_text(
        'import sys, time\n'
        'began = time.monotonic()\n'
        'while time.monotonic() - began < 12:\n'
        f"    print('.', end='', file=sys.{stream}, flush=True)\n"
        '    time.sleep(0.2)\n',
        encoding='utf-8',
    )
    result = run_with_timeout(
        f'"{_PY}" "{script}"', tmp_path, HANG_GUARD_SECONDS, silence_seconds=10
    )
    assert (result.exit_code, result.silent, result.killed_by) == (0, False, None)


def test_the_time_limit_that_comes_first_is_the_one_that_ends_a_silent_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    result = run_with_timeout(hang, tmp_path, 1, silence_seconds=HANG_GUARD_SECONDS)
    assert (result.timed_out, result.silent) == (True, False)


# --- process liveness: what tells a killed run apart from a slow one -----------------------


def test_this_process_is_alive() -> None:
    assert process_is_alive(os.getpid()) is True


def test_a_process_that_has_exited_is_not_alive() -> None:
    """A real child, run to completion and reaped, so the pid genuinely names nothing."""
    child = subprocess.Popen([_PY, '-c', 'pass'], stdin=subprocess.DEVNULL)
    pid = child.pid
    child.wait()

    assert process_is_alive(pid) is False


@pytest.mark.parametrize('pid', [0, -1, 2**31, 2**32, 2**32 + os.getpid(), 2**70])
def test_a_number_no_process_can_have_is_not_alive(pid: int) -> None:
    """0 and negatives address a GROUP on POSIX, so they never reach a signal call.

    One above what the system keeps a pid in names no process either, and not the one whose pid
    it would be cut down to.
    """
    assert process_is_alive(pid) is False


def test_a_process_that_ended_with_the_code_of_a_running_one_is_not_alive() -> None:
    """259 is what Windows answers when it is asked for the exit code of one that still runs."""
    child = subprocess.Popen([_PY, '-c', 'import sys; sys.exit(259)'], stdin=subprocess.DEVNULL)
    child.wait()

    # The open handle of ``child`` keeps the ended process known to the system.
    assert process_is_alive(child.pid) is False


def test_liveness_is_asked_without_starting_a_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """A program that never ends would keep the judge lock, ``status`` and ``unlock`` waiting."""
    gone = subprocess.Popen([_PY, '-c', 'pass'], stdin=subprocess.DEVNULL)
    gone.wait()

    def refused(*_args: object, **_kwargs: object) -> None:
        raise AssertionError('a program was started')

    monkeypatch.setattr(subprocess, 'Popen', refused)
    assert process_is_alive(os.getpid()) is True
    assert process_is_alive(gone.pid) is False


def test_a_process_this_account_may_not_ask_about_is_alive() -> None:
    """The one the system starts first: the kernel's own on Windows, ``init`` elsewhere."""
    assert process_is_alive(4 if sys.platform == 'win32' else 1) is True


@pytest.mark.skipif(sys.platform != 'win32', reason='the questions are those of Windows')
@pytest.mark.parametrize(
    ('handle', 'error', 'waited', 'alive'),
    [
        (None, 87, None, False),  # no process has the pid
        (None, 5, None, True),  # access denied
        (None, 8, None, True),  # the system is short of memory
        (7, 0, 0, False),  # the process has ended
        (7, 0, 258, True),  # it runs
        (7, 0, 0xFFFFFFFF, True),  # the wait failed
    ],
)
def test_only_an_answer_of_the_system_makes_a_process_dead(
    monkeypatch: pytest.MonkeyPatch,
    handle: int | None,
    error: int,
    waited: int | None,
    alive: bool,
) -> None:
    closed: list[int] = []

    def open_process(_access: int, _inherit: bool, _pid: int) -> int | None:
        ctypes.set_last_error(error)
        return handle

    monkeypatch.setattr(proc_module, '_OpenProcess', open_process)
    monkeypatch.setattr(proc_module, '_WaitForSingleObject', lambda _handle, _ms: waited)
    monkeypatch.setattr(proc_module, '_CloseHandle', closed.append)

    assert process_is_alive(1234) is alive
    assert closed == ([] if handle is None else [handle])


# ---------------------------------------------------------------------------
# The decode policy is spelled once
# ---------------------------------------------------------------------------


def test_the_decode_policy_is_spelled_once() -> None:
    """``TEXT_ENCODING``/``TEXT_ERRORS`` in proc.py are the one statement of the policy.

    The guardrail document carried "two spawn sites still carry matching literals" as a
    standing cleanup candidate for two releases; this pins the fold. ``streams.py`` is the
    other legitimate speller — ``harden_std_streams`` runs at the entry points, before any
    import of this module is guaranteed. Everything else imports the constants.
    """
    package_root = Path(__file__).resolve().parent.parent / 'src' / 'convoy'
    allowed = {'proc.py', 'streams.py'}
    offenders = [
        str(path.relative_to(package_root))
        for path in sorted(package_root.rglob('*.py'))
        if path.name not in allowed
        and re.search(r'errors\s*=\s*[\'"]replace[\'"]', path.read_text(encoding='utf-8'))
    ]
    assert not offenders, f'the decode policy is respelled as a literal in: {offenders}'
