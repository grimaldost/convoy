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
from pathlib import Path

import pytest
from clocks import HANG_GUARD_SECONDS, start_timeouts_when

from convoy.interface.proc import ProcResult, process_is_alive, run_with_timeout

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
    so an implicit locale-default decode raises ``UnicodeDecodeError`` inside
    ``communicate`` and kills the whole run mid-series. The decode policy must pin
    UTF-8 with replacement on both pipes.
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
