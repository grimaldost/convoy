"""Run external commands under a bounded timeout with whole-tree kill (shell).

convoy runs external commands: quality-gate checks and agent spawns. One that hangs must not
leave grandchildren lingering in the scored workspace, so on timeout we kill the whole process
tree, not just the direct child.

Launching matters for that reach: on POSIX the child gets its own session
(``start_new_session=True``) so a single ``killpg`` reaps the group; on Windows it gets a
new process group (``CREATE_NEW_PROCESS_GROUP``) and ``taskkill /T`` walks the tree. The
kill itself is best-effort — a command that has already exited is not an error.

A process can still outlive the kill: on Windows one whose parent has exited, on POSIX one
that left the group, and whatever the command started when the kill itself cannot start.
While it holds the output pipes open they do not end, so nothing here waits for their end
without a limit. One that holds neither pipe is not noticed at all.
"""

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

# Git-for-Windows can spawn background daemons (fsmonitor, auto-maintenance, auto-gc) that
# outlive the git command and inherit its handles. Under a stdio MCP server that is fatal: a
# lingering daemon holding an inherited pipe keeps ``subprocess`` from ever seeing EOF, so the
# git call — and the tool response behind it — hangs forever. Every git convoy runs is passed
# these flags to suppress those daemons; every child convoy spawns is also given
# ``stdin=subprocess.DEVNULL`` so none inherits the server's JSON-RPC input pipe.
GIT_HERMETIC_FLAGS: tuple[str, ...] = (
    '-c',
    'core.fsmonitor=false',
    '-c',
    'maintenance.auto=false',
    '-c',
    'gc.auto=0',
)

# Every text-mode child convoy runs is decoded as UTF-8 with replacement, never via the
# locale default: on Windows that default is cp1252, which cannot decode agent-produced
# UTF-8 (bytes 0x81/0x8D/0x8F/0x90/0x9D raise UnicodeDecodeError inside ``communicate``
# and kill the run mid-series). 'replace' degrades a genuinely undecodable byte to U+FFFD
# — child output feeds telemetry details and fix briefs, never re-execution, so lossy
# beats dead. Every new text-mode subprocess site must pass BOTH constants.
TEXT_ENCODING = 'utf-8'
TEXT_ERRORS = 'replace'

# How long a timeout waits for the kill command, and then for the output to end and the child
# to be gone. A command that times out returns within its own limit plus these two.
KILL_LIMIT_SECONDS = 10.0
DRAIN_LIMIT_SECONDS = 5.0

_READ_BYTES = 65536


def kill_process_tree(pid: int) -> None:
    """Kill process ``pid`` and ALL its descendants.

    Windows uses ``taskkill /F /T /PID <pid>`` (``/T`` walks the child tree); POSIX kills
    the process group with ``SIGKILL`` via ``os.killpg``. Best-effort — never raises if the
    process (or group) is already gone.

    Waits at most ``KILL_LIMIT_SECONDS`` for ``taskkill``. One that is slower is left to
    finish: ending it would leave alive the tree it was about to kill. It writes to no pipe,
    so nobody waits for its output.
    """
    if sys.platform == 'win32':
        killer = subprocess.Popen(
            ['taskkill', '/F', '/T', '/PID', str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with contextlib.suppress(subprocess.TimeoutExpired):
            killer.wait(timeout=KILL_LIMIT_SECONDS)
        return
    # Already reaped, or the group is gone — best-effort, so a missing process is fine.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(pid), signal.SIGKILL)


def end_process_tree(child: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    """Kill ``child`` and all its descendants, or ``child`` alone where that cannot start.

    On Windows the tree kill is a program of its own, and a system short of memory may refuse
    to start it. What ``child`` had started then lives on. Never raises: a caller whose time
    limit has passed still has its answer to give.
    """
    try:
        kill_process_tree(child.pid)
    except OSError:
        with contextlib.suppress(OSError):
            child.kill()


def process_is_alive(pid: int) -> bool:
    """Whether process ``pid`` currently exists. Never signals it, never raises.

    Deliberately NOT ``os.kill(pid, 0)`` on every platform: on Windows CPython implements
    ``os.kill`` as ``TerminateProcess``, so the POSIX idiom for "does this exist" would kill
    the process it was asked about. Windows therefore asks ``tasklist`` and POSIX uses the
    null signal, where it means what it says.

    Fails **safe rather than certain**: when liveness cannot be established — no
    ``tasklist``, a refused query, a nonsense pid — the answer is ``True``. The caller is a
    status reader deciding whether to call a run dead, and wrongly reporting a live run dead
    would send an operator to restart work that is still going; wrongly reporting it alive
    is the state that reader already had.
    """
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        try:
            listed = subprocess.run(
                ['tasklist', '/FI', f'PID eq {pid}', '/NH', '/FO', 'CSV'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding=TEXT_ENCODING,
                errors=TEXT_ERRORS,
                check=False,
            )
        except OSError:
            return True  # cannot ask, so cannot claim it is gone
        # A filter that matches nothing prints an INFO line, not a CSV row; a match prints
        # ``"image","pid",...``. Compare the quoted pid field rather than searching the whole
        # output, so a pid appearing inside an image name never reads as a match.
        return any(
            row.split(',')[1].strip('"') == str(pid)
            for row in listed.stdout.splitlines()
            if row.count(',') >= 1
        )
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists (or cannot be asked about), it is simply not ours to signal
    return True


@dataclass(frozen=True)
class ProcResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    # After the kill, the output was still open or the child still alive when the drain ended.
    # False does not show that nothing is left: a process that holds no output is not noticed.
    survivor: bool = False


class _OutputReader:
    """Reads one output pipe as it fills, on a thread of its own, until it ends.

    The standard library's Windows reader hands over nothing before the pipe closes, which a
    surviving process can put off for as long as it lives; this one can be asked at any time.

    A read that is blocked cannot be interrupted, and closing the pipe under it would block
    too on Windows. So an abandoned reader is left alone: it is a daemon thread, which never
    holds up the exit of convoy, on an unbuffered stream, which has no lock the exit could
    wait for. It throws away what it still reads, so the process on the other end does not
    block on a full pipe and nothing grows.
    """

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._data = bytearray()
        self._abandoned = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        with self._stream as stream:
            while piece := stream.read(_READ_BYTES):
                with self._lock:
                    if not self._abandoned:
                        self._data += piece

    def ended_by(self, deadline: float) -> bool:
        """Wait for the end of the output until ``deadline``; whether it came."""
        self._thread.join(max(0.0, deadline - time.monotonic()))
        return not self._thread.is_alive()

    def text(self) -> str:
        """What was read so far, as text; whatever comes later is dropped.

        Decoded whole rather than piece by piece, so a character or a line ending that was
        split between two reads needs no care.
        """
        with self._lock:
            self._abandoned = True
            data, self._data = self._data, bytearray()
        text = data.decode(TEXT_ENCODING, TEXT_ERRORS)
        return text.replace('\r\n', '\n').replace('\r', '\n')


def _ends_within(
    child: subprocess.Popen[bytes], readers: Sequence[_OutputReader], seconds: float
) -> bool:
    """Whether the output ends and the child exits within ``seconds``.

    The output comes first. On POSIX waiting for the child reaps it, which frees its pid, and
    the group kill needs that pid as long as a descendant may be holding the output.
    """
    deadline = time.monotonic() + seconds
    if not all(reader.ended_by(deadline) for reader in readers):
        return False
    try:
        child.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return False
    return True


def wait_with_timeout(
    child: subprocess.Popen[bytes], timeout_seconds: float, *, raise_failed_kill: bool = True
) -> ProcResult:
    """Collect ``child``'s output until it is over, or end it at ``timeout_seconds``.

    ``child`` leads a session (POSIX) or process group (Windows) of its own, and its stdout and
    stderr are unbuffered binary pipes nobody has read. It is over when its output has ended
    and it has exited, and the real exit code is then returned with ``timed_out=False``. A
    child that exits while a descendant keeps its output open is therefore waited for like one
    that hangs.

    When that takes longer than ``timeout_seconds`` the process tree is killed, the output gets
    ``DRAIN_LIMIT_SECONDS`` to end, and what was read by then is returned with ``exit_code=-1``
    and ``timed_out=True``. ``survivor`` says that the output was still open, or the child still
    alive, when the drain ended. Nothing is looked for: a process that outlived the kill without
    holding the output is not noticed.

    A kill that cannot start raises its ``OSError`` and leaves the child alive. That is what the
    agent spawn of ``convoy run`` gets, whose driver is frozen (ADR-0011). A check passes
    ``raise_failed_kill=False``: it is ended by :func:`end_process_tree`, and is a timeout.
    """
    assert child.stdout is not None
    assert child.stderr is not None
    stdout, stderr = _OutputReader(child.stdout), _OutputReader(child.stderr)
    timed_out = not _ends_within(child, (stdout, stderr), timeout_seconds)
    survivor = False
    if timed_out:
        # On Windows the kill finds nothing below a child that has exited, and a slow one could
        # meet its pid in new hands. On POSIX the question is not asked: asking reaps the child,
        # and the group kill still reaches its descendants.
        if sys.platform != 'win32' or child.poll() is None:
            if raise_failed_kill:
                kill_process_tree(child.pid)
            else:
                end_process_tree(child)
        # The kill closes the pipes only when it reached every process that holds them.
        survivor = not _ends_within(child, (stdout, stderr), DRAIN_LIMIT_SECONDS)
        child.poll()  # reap a child that is dead while a survivor holds its output
    return ProcResult(
        exit_code=-1 if timed_out else child.returncode,
        stdout=stdout.text(),
        stderr=stderr.text(),
        timed_out=timed_out,
        survivor=survivor,
    )


def run_with_timeout(
    command: str,
    cwd: Path,
    timeout_seconds: float,
    env: Mapping[str, str] | None = None,
) -> ProcResult:
    """Run ``command`` as a shell command in ``cwd`` under a bounded timeout.

    stdout and stderr are captured as text. The child is launched so its whole tree can be
    killed — POSIX ``start_new_session=True``, Windows ``CREATE_NEW_PROCESS_GROUP``. When the
    command is over, and what happens at the timeout, is :func:`wait_with_timeout`'s to say.
    """
    # Launch the child detached from convoy's own group/session so the whole tree can be
    # killed on timeout. Both knobs are passed on every platform at their no-op defaults
    # (0 / False) so ``Popen``'s overloads still resolve to ``Popen[bytes]`` — the Windows
    # flag is only referenced under the ``win32`` guard, where the attribute exists.
    creationflags = 0
    new_session = False
    if sys.platform == 'win32':
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        new_session = True

    child = subprocess.Popen(
        command,
        cwd=cwd,
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=dict(env) if env is not None else None,
        creationflags=creationflags,
        start_new_session=new_session,
    )
    return wait_with_timeout(child, timeout_seconds, raise_failed_kill=False)
