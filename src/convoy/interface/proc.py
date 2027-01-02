"""Run external commands under a bounded timeout with whole-tree kill (shell).

convoy runs external commands: quality-gate checks and agent spawns. One that hangs must not
leave grandchildren lingering in the scored workspace, so on timeout we kill the whole process
tree, not just the direct child.

Launching matters for that reach: on POSIX the child gets its own session
(``start_new_session=True``) so a single ``killpg`` reaps the group; on Windows it gets a
new process group (``CREATE_NEW_PROCESS_GROUP``) and ``taskkill /T`` walks the tree. The
kill itself is best-effort — a command that has already exited is not an error.

A process can still outlive that kill: on Windows one whose parent has exited, on POSIX one
that left the group, and whatever the command started when the kill itself cannot start.
While it holds the output pipes open they do not end, so nothing here waits for their end
without a limit. One that holds neither pipe is not noticed at all.

So a check, and nothing else, runs in something that holds every process it starts, where the
system has that (:func:`_new_container`): a job object on Windows, and on Linux a control group,
when the account may make one. Ending that ends them all, wherever their parents are, and the
system then says that none is left. It holds what the check starts, and not what a service of
the system starts because a check asked it to. Where there is none, the group or the tree of
above is ended, and the result says which of them it was. A command that ends by itself is not
followed: what it leaves running stays.
"""

import contextlib
import ctypes
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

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


def kill_seconds(commands: int) -> float:
    """How long past their limits *commands* commands may take when each one passes its own."""
    return commands * (KILL_LIMIT_SECONDS + DRAIN_LIMIT_SECONDS)


_READ_BYTES = 65536

# What ended a command at a limit (``ProcResult.killed_by``).
JOB_OBJECT = 'job object'
CONTROL_GROUP = 'control group'
PROCESS_GROUP = 'process group'
PROCESS_TREE = 'process tree'

# How often a wait for the last process of a job or a control group looks.
_LOOK_SECONDS = 0.02


def kill_process_tree(pid: int, limit: float | None = None) -> None:
    """Kill process ``pid`` and ALL its descendants.

    Windows uses ``taskkill /F /T /PID <pid>`` (``/T`` walks the child tree); POSIX kills
    the process group with ``SIGKILL`` via ``os.killpg``. Best-effort — never raises if the
    process (or group) is already gone.

    Waits at most *limit* seconds for ``taskkill``, without one ``KILL_LIMIT_SECONDS``. One that
    is slower is left to finish: ending it would leave alive the tree it was about to kill. It
    writes to no pipe, so nobody waits for its output.
    """
    if sys.platform == 'win32':
        killer = subprocess.Popen(
            ['taskkill', '/F', '/T', '/PID', str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with contextlib.suppress(subprocess.TimeoutExpired):
            killer.wait(timeout=KILL_LIMIT_SECONDS if limit is None else limit)
        return
    # Already reaped, or the group is gone — best-effort, so a missing process is fine.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(pid), signal.SIGKILL)


def end_process_tree(
    child: subprocess.Popen[bytes] | subprocess.Popen[str], limit: float | None = None
) -> None:
    """Kill ``child`` and all its descendants, or ``child`` alone where that cannot start.

    *limit* is that of :func:`kill_process_tree`.

    On Windows the tree kill is a program of its own, and a system short of memory may refuse
    to start it. What ``child`` had started then lives on. Never raises: a caller whose time
    limit has passed still has its answer to give.
    """
    try:
        kill_process_tree(child.pid, limit)
    except OSError:
        with contextlib.suppress(OSError):
            child.kill()


def process_is_alive(pid: int) -> bool:
    """Whether process ``pid`` currently exists. Never signals it, never waits, never raises.

    The system itself is asked, and no other program, which could fail, or never end. On Windows
    that is not ``os.kill(pid, 0)``: CPython implements it there as ``TerminateProcess``, so the
    POSIX idiom for "does this exist" would kill the process it was asked about.

    Fails **safe rather than certain**: the answer is ``False`` only when the system says that
    there is no such process or that it has ended, and for a number that no process can have: 0, a
    negative one, which names a group on POSIX, and one larger than the system keeps a pid in.
    When it cannot say, as when access to the process is denied, the answer is ``True``. The
    callers decide whether to take over a lock or to call a run dead, and wrongly reporting a live
    process dead would put two at work in one tree.

    A pid the system has given to another process since reads as alive, and so does, on POSIX, a
    process that has ended and that its parent has not waited for.
    """
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        return pid <= _LARGEST_PID and _windows_process_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError, OverflowError:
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
    # After the kill, a process was known to be left when the drain ended: the output was still
    # open, the child still alive, or the job or control group not empty. False does not show that
    # nothing is left: a process that holds no output is not noticed, unless ``proven``.
    survivor: bool = False
    # The limit that ended the command was the one on its silence; ``timed_out`` is then False.
    silent: bool = False
    # What ended the command: ``JOB_OBJECT``, ``CONTROL_GROUP``, ``PROCESS_GROUP`` or
    # ``PROCESS_TREE``. ``None`` when nothing was killed.
    killed_by: str | None = None
    # The system said that no process of the command was left after the kill.
    proven: bool = False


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
        self._heard_at = time.monotonic()
        self._abandoned = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        with self._stream as stream:
            while piece := stream.read(_READ_BYTES):
                self._heard_at = time.monotonic()
                with self._lock:
                    if not self._abandoned:
                        self._data += piece

    def heard_at(self) -> float:
        """The ``time.monotonic()`` of the last output, or of the start when there was none."""
        return self._heard_at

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


@dataclass(frozen=True)
class _Limits:
    """How long a command may take, and how long it may be silent (``None``: for any time)."""

    seconds: float
    silence: float | None = None


def _outlasted(
    child: subprocess.Popen[bytes], readers: Sequence[_OutputReader], limits: _Limits
) -> tuple[bool, bool]:
    """Wait until the command is over or passes a limit: whether the time, whether the silence."""
    if limits.silence is None:
        return not _ends_within(child, readers, limits.seconds), False
    began = time.monotonic()
    while True:
        late_at = began + limits.seconds
        silent_at = max(began, *(reader.heard_at() for reader in readers)) + limits.silence
        now = time.monotonic()
        if now >= late_at:
            return True, False
        if now >= silent_at:
            return False, True
        if _ends_within(child, readers, min(late_at, silent_at) - now):
            return False, False


def wait_with_timeout(child: subprocess.Popen[bytes], timeout_seconds: float) -> ProcResult:
    """Collect ``child``'s output until it is over, or end it at ``timeout_seconds``.

    ``child`` leads a session (POSIX) or process group (Windows) of its own, and its stdout and
    stderr are unbuffered binary pipes nobody has read. It is over when its output has ended
    and it has exited, and the real exit code is then returned with ``timed_out=False``. A
    child that exits while a descendant keeps its output open is therefore waited for like one
    that hangs.

    When that takes longer than ``timeout_seconds`` :func:`end_process_tree` ends it, the output
    gets ``DRAIN_LIMIT_SECONDS`` to end, and what was read by then is returned with ``exit_code=-1``
    and ``timed_out=True``. ``survivor`` says that the output was still open, or the child still
    alive, when the drain ended. Nothing is looked for: a process that outlived the kill without
    holding the output is not noticed.
    """
    return _collect(child, _Limits(timeout_seconds), None)


def _collect(
    child: subprocess.Popen[bytes], limits: _Limits, container: _Container | None
) -> ProcResult:
    """What :func:`wait_with_timeout` says, for a command that may run in a *container*.

    The container then ends it. One that cannot leaves that to :func:`end_process_tree`.
    """
    assert child.stdout is not None
    assert child.stderr is not None
    stdout, stderr = _OutputReader(child.stdout), _OutputReader(child.stderr)
    timed_out, silent = _outlasted(child, (stdout, stderr), limits)
    killed_by, survivor, proven = None, False, False
    if timed_out or silent:
        ended = container if container is not None and container.kill(child) else None
        if ended is not None:
            killed_by = ended.name
        # On Windows the kill finds nothing below a child that has exited, and a slow one could
        # meet its pid in new hands. On POSIX the question is not asked: asking reaps the child,
        # and the group kill still reaches its descendants.
        elif sys.platform != 'win32' or child.poll() is None:
            end_process_tree(child)
            killed_by = PROCESS_TREE if sys.platform == 'win32' else PROCESS_GROUP
        drained_by = time.monotonic() + DRAIN_LIMIT_SECONDS
        # The kill closes the pipes only when it reached every process that holds them.
        survivor = not _ends_within(child, (stdout, stderr), DRAIN_LIMIT_SECONDS)
        child.poll()  # reap a child that is dead while a survivor holds its output
        if ended is not None:
            empty = _is_empty_by(ended, drained_by)
            survivor = survivor or empty is False
            proven = empty is True and not survivor
    return ProcResult(
        exit_code=-1 if timed_out or silent else child.returncode,
        stdout=stdout.text(),
        stderr=stderr.text(),
        timed_out=timed_out,
        survivor=survivor,
        silent=silent,
        killed_by=killed_by,
        proven=proven,
    )


# --- what holds every process of a check ----------------------------------------------------


class _Container(Protocol):
    """Something of the system that holds a command and every process it starts."""

    @property
    def name(self) -> str:
        """The word for it in ``ProcResult.killed_by``."""
        ...

    def start(
        self, command: str, cwd: Path, env: Mapping[str, str] | None
    ) -> subprocess.Popen[bytes] | None:
        """Start the shell *command* inside; ``None``, with nothing run, when it cannot hold it."""
        ...

    def kill(self, child: subprocess.Popen[bytes]) -> bool:
        """End all that is inside; ``False``, with nothing done, when *child* was never in it."""
        ...

    def is_empty(self) -> bool | None:
        """Whether no process is left inside; ``None`` when the system does not say."""
        ...

    def close(self) -> None:
        """Give it back. What the command left running in it lives on."""
        ...


def _is_empty_by(container: _Container, deadline: float) -> bool | None:
    """Ask until the container is empty or the deadline has passed; at least once."""
    while (empty := container.is_empty()) is False and time.monotonic() < deadline:
        time.sleep(_LOOK_SECONDS)
    return empty


def _new_container() -> _Container | None:
    """What this system offers to hold the processes of one check; ``None`` when nothing."""
    if sys.platform == 'win32':
        return _JobObject.make()
    return _ControlGroup.make() if sys.platform == 'linux' else None


if sys.platform == 'win32':
    _CREATE_SUSPENDED = 0x00000004
    # What of a process a job takes to hold it, and what it takes to let one go on.
    _HOLD_ACCESS = 0x0001 | 0x0100 | 0x0800  # TERMINATE | SET_QUOTA | SUSPEND_RESUME
    _BASIC_ACCOUNTING = 1

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _CreateJobObject = _kernel32.CreateJobObjectW
    _CreateJobObject.restype = ctypes.c_void_p
    _CreateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    _OpenProcess = _kernel32.OpenProcess
    _OpenProcess.restype = ctypes.c_void_p
    _OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    _AssignProcessToJobObject = _kernel32.AssignProcessToJobObject
    _AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _TerminateJobObject = _kernel32.TerminateJobObject
    _TerminateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    _QueryInformationJobObject = _kernel32.QueryInformationJobObject
    _QueryInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = (ctypes.c_void_p,)
    _WaitForSingleObject = _kernel32.WaitForSingleObject
    _WaitForSingleObject.restype = ctypes.c_uint32
    _WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    _nt_resume = ctypes.WinDLL('ntdll').NtResumeProcess
    _nt_resume.argtypes = (ctypes.c_void_p,)

    def _NtResumeProcess(process: int) -> bool:  # noqa: N802
        """Let a process that was started suspended go on."""
        return _nt_resume(process) == 0

    _LARGEST_PID = 2**32 - 1
    _SYNCHRONIZE = 0x00100000  # the right to wait for the end of a process
    _NO_SUCH_PROCESS = 87  # ERROR_INVALID_PARAMETER, what a pid that nothing has is answered with
    _HAS_ENDED = 0  # WAIT_OBJECT_0

    def _windows_process_is_alive(pid: int) -> bool:
        """Whether *pid* runs: a wait of no time at all for its end.

        Not its exit code: a process that runs is given 259 there, and one may end with 259.
        """
        process = _OpenProcess(_SYNCHRONIZE, False, pid)
        if not process:
            return ctypes.get_last_error() != _NO_SUCH_PROCESS
        try:
            return _WaitForSingleObject(process, 0) != _HAS_ENDED
        finally:
            _CloseHandle(process)

    class _Accounting(ctypes.Structure):
        """``JOBOBJECT_BASIC_ACCOUNTING_INFORMATION``."""

        _fields_ = (
            ('times', ctypes.c_int64 * 4),
            ('page_faults', ctypes.c_uint32),
            ('processes', ctypes.c_uint32),
            ('active', ctypes.c_uint32),
            ('terminated', ctypes.c_uint32),
        )

    class _JobObject:
        """A Windows job: each process started by one that is in it is in it too, for good.

        Nothing leaves it, since it does not allow that. It has no other limit, so a process the
        command leaves behind outlives the job's own handle.
        """

        name = JOB_OBJECT

        def __init__(self, job: int) -> None:
            self._job = job

        @classmethod
        def make(cls) -> _JobObject | None:
            job = _CreateJobObject(None, None)
            return cls(job) if job else None

        def start(
            self, command: str, cwd: Path, env: Mapping[str, str] | None
        ) -> subprocess.Popen[bytes] | None:
            """Started suspended, so that it is in the job before it can start anything."""
            child = _popen(command, cwd, env, creationflags=_CREATE_SUSPENDED)
            process = _OpenProcess(_HOLD_ACCESS, False, child.pid)
            try:
                if (
                    process
                    and _AssignProcessToJobObject(self._job, process)
                    and _NtResumeProcess(process)
                ):
                    return child
            finally:
                if process:
                    _CloseHandle(process)
            _discard(child)
            return None

        def kill(self, child: subprocess.Popen[bytes]) -> bool:
            return bool(_TerminateJobObject(self._job, 1))

        def is_empty(self) -> bool | None:
            facts = _Accounting()
            size = ctypes.sizeof(facts)
            asked = _QueryInformationJobObject(
                self._job, _BASIC_ACCOUNTING, ctypes.byref(facts), size, None
            )
            return facts.active == 0 if asked else None

        def close(self) -> None:
            _CloseHandle(self._job)


def _discard(child: subprocess.Popen[bytes]) -> None:
    """End a command that was started suspended, before it has run anything."""
    child.kill()
    child.wait()
    for stream in (child.stdout, child.stderr):
        if stream is not None:
            stream.close()


# Runs a command in the control group whose ``cgroup.procs`` is ``$0``: the shell moves itself
# there and becomes the one that runs the command, which so starts inside. Where it may not, it
# runs the command all the same, and the group is found to be empty.
_ENTER_AND_RUN = '{ echo $$ > "$0"; } 2>/dev/null; exec /bin/sh -c "$1"'


class _ControlGroup:
    """A control group of Linux (version 2), made for one command below convoy's own.

    A process is in the group of the one that started it, also in a session of its own. It takes
    an account that may make a group where convoy runs, as in a systemd scope or service of that
    user, and a kernel that ends a whole group at once.
    """

    name = CONTROL_GROUP

    def __init__(self, folder: Path, proc: Path) -> None:
        self.folder = folder
        self._proc = proc

    @classmethod
    def make(
        cls, *, mount: Path = Path('/sys/fs/cgroup'), proc: Path = Path('/proc')
    ) -> _ControlGroup | None:
        """A new, empty group; ``None`` where this account can make none that can be ended."""
        own = _group_of(proc, 'self')
        # One outside the part of the tree that is visible here is written with dots.
        if own is None or '..' in own.split('/'):
            return None
        group = cls(mount / own.lstrip('/') / f'convoy-check-{secrets.token_hex(6)}', proc)
        try:
            os.mkdir(group.folder)
        except OSError:
            return None
        if (group.folder / 'cgroup.kill').exists():
            return group
        group.close()
        return None

    def start(
        self, command: str, cwd: Path, env: Mapping[str, str] | None
    ) -> subprocess.Popen[bytes] | None:
        procs = str(self.folder / 'cgroup.procs')
        return _popen(['/bin/sh', '-c', _ENTER_AND_RUN, procs, command], cwd, env)

    def kill(self, child: subprocess.Popen[bytes]) -> bool:
        # Nobody has waited for the child yet, so the system still knows its group.
        group = _group_of(self._proc, str(child.pid))
        if group is None or group.rpartition('/')[2] != self.folder.name:
            return False
        try:
            (self.folder / 'cgroup.kill').write_text('1', encoding='ascii')
        except OSError:
            return False
        return True

    def is_empty(self) -> bool | None:
        try:
            events = (self.folder / 'cgroup.events').read_text(encoding='ascii').splitlines()
        except OSError:
            return None
        return 'populated 0' in events

    def close(self) -> None:
        """Remove the group, after what the command left in it went back to convoy's own."""
        for _ in range(_CLOSE_TRIES):
            with contextlib.suppress(OSError):
                # With the groups the command made inside, the innermost first.
                for folder, _, _ in os.walk(self.folder, topdown=False):
                    os.rmdir(folder)
                return
            with contextlib.suppress(OSError):
                left = (self.folder / 'cgroup.procs').read_text(encoding='ascii').split()
                for pid in left:
                    with contextlib.suppress(OSError):  # it has ended since
                        _write_pid(self.folder.parent / 'cgroup.procs', pid)


# How often a group is emptied and removed: a process in it may start another meanwhile.
_CLOSE_TRIES = 5


def _group_of(proc: Path, pid: str) -> str | None:
    """The control group of a process, as its system writes it; ``None`` when it has none."""
    try:
        lines = (proc / pid / 'cgroup').read_text(encoding=TEXT_ENCODING).splitlines()
    except OSError, UnicodeDecodeError:
        return None
    return next((line.removeprefix('0::') for line in lines if line.startswith('0::')), None)


def _write_pid(procs: Path, pid: str) -> None:
    """Move a process into the group whose ``cgroup.procs`` *procs* is."""
    procs.write_text(pid, encoding='ascii')


def _popen(
    command: str | list[str],
    cwd: Path,
    env: Mapping[str, str] | None,
    *,
    creationflags: int = 0,
) -> subprocess.Popen[bytes]:
    """Start *command*, a line for the shell or the words of a program, as a check is started."""
    # Detached from convoy's own group/session so the whole tree can be killed. Both knobs are
    # passed on every platform at their no-op defaults (0 / False) so ``Popen``'s overloads still
    # resolve to ``Popen[bytes]`` — the Windows flag is only referenced under the ``win32`` guard,
    # where the attribute exists.
    new_session = False
    if sys.platform == 'win32':
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        new_session = True
    return subprocess.Popen(
        command,
        cwd=cwd,
        shell=isinstance(command, str),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=dict(env) if env is not None else None,
        creationflags=creationflags,
        start_new_session=new_session,
    )


def run_with_timeout(
    command: str,
    cwd: Path,
    timeout_seconds: float,
    env: Mapping[str, str] | None = None,
    *,
    silence_seconds: float | None = None,
) -> ProcResult:
    """Run ``command``, a check's, as a shell command in ``cwd`` under a bounded timeout.

    stdout and stderr are captured as text. When the command is over, and what happens at the
    timeout, is :func:`wait_with_timeout`'s to say, but that the command is ended by what holds
    all its processes, where the system has that. ``killed_by`` names what ended it, and
    ``proven`` says that nothing outlived it.

    With ``silence_seconds`` it is also ended when it has printed nothing for that long, on
    either stream, and ``silent`` is then set in place of ``timed_out``.
    """
    limits = _Limits(timeout_seconds, silence_seconds)
    container = _new_container()
    try:
        child = None if container is None else container.start(command, cwd, env)
        if child is None:
            return _collect(_popen(command, cwd, env), limits, None)
        return _collect(child, limits, container)
    finally:
        if container is not None:
            container.close()
