"""Tests for the bounded-timeout process runner, including a real no-orphan reaping test.

The load-bearing test (``test_timeout_reaps_grandchild_no_orphan``) genuinely spawns a
process tree three levels deep — the runner's shell, a child ``python``, and a grandchild
``python`` — on this machine. The grandchild holds a connection to the test; after the
timeout fires we speak to it, and the connection must be dead rather than answered, i.e. the
tree-kill reached the grandchild and it was not orphaned.
"""

import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO

import pytest
from clocks import (
    HANG_GUARD_SECONDS,
    let_the_kill_finish,
    refuse_the_kill,
    start_timeouts_when,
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
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    with surviving_process(tmp_path) as survivor:
        start_timeouts_when(monkeypatch, survivor.wait_until_orphaned)
        result = run_with_timeout(getattr(survivor, command), cwd=tmp_path, timeout_seconds=0.5)
        assert survivor.answers(after_writing=True), (
            'the timeout returned only once the survivor was gone'
        )
        assert [len(reader.text()) for reader in readers] == [0, 0]

    assert result == ProcResult(
        exit_code=-1, stdout=f'{PRINTED}\n', stderr='', timed_out=True, survivor=True
    )


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no process group to kill')
def test_the_group_kill_reaches_descendants_of_a_command_that_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path, leaves_group=False) as descendant:
        start_timeouts_when(monkeypatch, descendant.wait_until_orphaned)
        result = run_with_timeout(descendant.exits, cwd=tmp_path, timeout_seconds=0.5)
        assert not descendant.answers()

    assert result.timed_out is True
    assert result.survivor is False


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
        result = wait_with_timeout(child, 0.5, raise_failed_kill=False)
        still_running = child.poll() is None
    finally:
        child.kill()
        child.wait()
    assert result == ProcResult(exit_code=-1, stdout='', stderr='', timed_out=True)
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
            result = wait_with_timeout(child, 0.5, raise_failed_kill=False)
        assert child.poll() is None, 'the command was to outlive the wait'
    finally:
        child.kill()
        child.wait()
    assert result == ProcResult(exit_code=-1, stdout='', stderr='', timed_out=True, survivor=True)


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

    def kill(pid: int) -> None:
        limit.touch()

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
    monkeypatch.setattr(proc_module, 'kill_process_tree', lambda pid: None)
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
    assert result == ProcResult(exit_code=-1, stdout='', stderr='', timed_out=True)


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


# --- process liveness: what tells a killed run apart from a slow one -----------------------


def test_this_process_is_alive() -> None:
    assert process_is_alive(os.getpid()) is True


def test_a_process_that_has_exited_is_not_alive() -> None:
    """A real child, run to completion and reaped, so the pid genuinely names nothing."""
    child = subprocess.Popen([_PY, '-c', 'pass'], stdin=subprocess.DEVNULL)
    pid = child.pid
    child.wait()

    assert process_is_alive(pid) is False


def test_a_nonsense_pid_is_not_alive() -> None:
    # 0 and negatives address a process GROUP on POSIX, never a process, so they can only
    # ever be a caller mistake -- answering them without asking the OS keeps a stray -1 from
    # reaching a signal call.
    assert process_is_alive(0) is False
    assert process_is_alive(-1) is False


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
