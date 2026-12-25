"""A process that outlives the kill of the command that started it, for the timeout tests."""

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from clocks import HANG_GUARD_SECONDS

# What the commands print before the survivor starts.
PRINTED = 'printed before the limit'

# Asked with ``w`` it first writes a megabyte to the output pipe it holds.
_SURVIVOR = """\
import os, socket, sys
with socket.create_connection({address!r}, timeout={guard}) as test:
    test.sendall(b'%d\\n' % os.getpid())
    while asked := test.recv(1):
        if asked == b'w':
            sys.stdout.buffer.write(b'x' * 1_000_000)
            sys.stdout.buffer.flush()
        test.sendall(b'!')
"""

# Its connection closes when the process is gone, not before: nothing here closes it.
_LAUNCHER = """\
import os, socket, subprocess, sys
print({printed!r}, flush=True)
test = socket.create_connection({address!r}, timeout={guard})
subprocess.Popen([sys.executable, {survivor!r}], start_new_session={leaves_group})
os._exit(0)
"""

_HANGING = """\
import subprocess, sys, time
subprocess.run([sys.executable, {launcher!r}])
time.sleep({guard})
"""


@dataclass
class Survivor:
    """The commands that start the process, and the test's connection to it."""

    server: socket.socket
    # Starts the survivor and exits by itself.
    exits: str
    # Starts the survivor through a process that exits, and then never ends.
    hangs: str
    pid: int | None = None
    _connections: list[socket.socket] = field(default_factory=list)

    def wait_until_orphaned(self, host: subprocess.Popen[bytes] | None = None) -> None:
        """Return once the survivor runs and the process that started it is gone.

        Before that, a kill that walks the live parent links would still reach it. *host* is
        the process that runs the command, when it is not this one; its end ends the wait.
        """
        launcher, survivor = self._accept(host), self._accept(host)
        self.pid = int(survivor.makefile('rb').readline())
        with contextlib.suppress(ConnectionError):
            assert launcher.recv(1) == b''

    def answers(self, *, after_writing: bool = False) -> bool:
        """Whether the process is alive: the system closes the connection of a dead one.

        *after_writing* makes it first fill the output it holds, which blocks unless read.
        """
        survivor = self._connections[1]
        try:
            survivor.sendall(b'w' if after_writing else b'?')
            return survivor.recv(1) == b'!'
        except ConnectionError:
            return False

    def end(self) -> None:
        if self.pid is not None:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGTERM)
        for connection in self._connections:
            connection.close()

    def _accept(self, host: subprocess.Popen[bytes] | None) -> socket.socket:
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while True:
            try:
                connection, _ = self.server.accept()
                break
            except TimeoutError:
                assert host is None or host.poll() is None, 'the host of the command ended'
                assert time.monotonic() < guard, 'the command never started its processes'
        connection.settimeout(HANG_GUARD_SECONDS)
        self._connections.append(connection)
        return connection


@contextmanager
def surviving_process(folder: Path, *, leaves_group: bool = True) -> Iterator[Survivor]:
    """A survivor for commands run inside the block; ended, by pid, when the block ends.

    Windows' ``taskkill /T`` misses it because its parent has exited. A POSIX group kill
    misses it because it leaves the group, unless *leaves_group* is false.
    """
    with socket.create_server(('127.0.0.1', 0)) as server:
        server.settimeout(1.0)  # how often a wait looks at the host
        values = {'address': server.getsockname(), 'guard': HANG_GUARD_SECONDS}
        survivor, launcher, hanging = (
            folder / name for name in ('survivor.py', 'launcher.py', 'hanging.py')
        )
        survivor.write_text(_SURVIVOR.format(**values), encoding='utf-8')
        launcher.write_text(
            _LAUNCHER.format(
                printed=PRINTED, survivor=str(survivor), leaves_group=leaves_group, **values
            ),
            encoding='utf-8',
        )
        hanging.write_text(
            _HANGING.format(launcher=str(launcher), guard=HANG_GUARD_SECONDS), encoding='utf-8'
        )
        process = Survivor(
            server,
            exits=f'"{sys.executable}" "{launcher}"',
            hangs=f'"{sys.executable}" "{hanging}"',
        )
        try:
            yield process
        finally:
            process.end()


def wait_for_file(path: Path, host: subprocess.Popen[bytes] | None = None) -> None:
    """Return once *path* exists; the end of *host*, the process that makes it, ends the wait."""
    guard = time.monotonic() + HANG_GUARD_SECONDS
    while not path.exists():
        assert host is None or host.poll() is None, f'the process ended without {path.name}'
        assert time.monotonic() < guard, f'{path.name} never appeared'
        time.sleep(0.02)
