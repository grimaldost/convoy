"""An exclusive lock on an open file, with one behaviour on Windows and on POSIX (shell).

:func:`try_lock` takes the lock without waiting and says whether it did; :func:`release` gives
it back and closes the file, and :func:`remove` deletes the file as well. The lock belongs to
the opening of the file and not to the process: two openings in one process exclude each other,
as two processes do. The system gives it back when the process that holds it ends, however it
ends, and a child process does not inherit the descriptor. So a lock needs no pid to be judged
by and is never stale.

What differs between the systems, and what is done about it:

- POSIX has ``flock``. (``lockf`` belongs to the process: a second opening in the same process
  would get the lock too, and closing either would give it back.) It is advisory: others may
  read, write, rename or delete the file. Between the start of a child process and its program
  the child shares the opening, so :func:`release` unlocks before it closes, and does not
  leave the unlocking to the close.
- Windows has a lock on a range of bytes, and nobody else can read or write that range. The one
  byte locked lies far past any content, so the content stays readable. A file that is open
  cannot be deleted or replaced.
- So on POSIX :func:`remove` deletes the file with the lock in hand, and whoever gets the lock
  next can see that the name is gone. Were the lock given back first, another could take it, find
  the name still there, and lose it a moment later. On Windows the file is closed first and
  deleted after, and one that another has opened in between stays: the deletion is refused.
- A file another program has open so that it cannot be shared is a ``PermissionError`` from
  :func:`open_file` on Windows. POSIX has no such case.
- In a folder that several accounts share, the files one makes have to be open to the others. On
  POSIX a new file gets the *mode* :func:`open_file` was given, whatever the umask of the account
  takes away; on Windows it gets the rights the folder gives. Linux refuses to open another
  account's file there with the flag that makes one (``fs.protected_regular``), so a file is made
  only when it is not there. A link is not followed, since another account may have put it there.
- On a file system that lies elsewhere, such as a network share, a file that its owner deleted may
  answer nothing any more to those who still have it open. A local one goes on answering. The
  error then says that there is no such file, and :func:`is_gone` knows it.
- A file system without locks is an ``OSError`` from :func:`try_lock` on both, and so is a
  system with neither implementation. It is never read as "somebody holds it".
"""

import contextlib
import errno
import importlib
import os
import stat
import sys
from pathlib import Path
from typing import Any, Protocol

# Where the locked byte is on Windows: past what anybody writes, below any limit of an offset.
_LOCKED_BYTE = 2**30


class _FileLock(Protocol):
    def try_lock(self, fd: int) -> bool: ...

    def unlock(self, fd: int) -> None: ...


class PosixLock:
    """``flock``, from the ``fcntl`` module it is given."""

    def __init__(self, fcntl: Any) -> None:
        self._fcntl = fcntl

    def try_lock(self, fd: int) -> bool:
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_EX | self._fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def unlock(self, fd: int) -> None:
        self._fcntl.flock(fd, self._fcntl.LOCK_UN)


class WindowsLock:
    """A lock on one byte, from the ``msvcrt`` module it is given."""

    def __init__(self, msvcrt: Any) -> None:
        self._msvcrt = msvcrt

    def try_lock(self, fd: int) -> bool:
        os.lseek(fd, _LOCKED_BYTE, os.SEEK_SET)
        try:
            self._msvcrt.locking(fd, self._msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True

    def unlock(self, fd: int) -> None:
        os.lseek(fd, _LOCKED_BYTE, os.SEEK_SET)
        self._msvcrt.locking(fd, self._msvcrt.LK_UNLCK, 1)


def system_lock(platform: str) -> _FileLock | None:
    """The implementation for *platform* (``sys.platform``); ``None`` when it has neither."""
    try:
        if platform == 'win32':
            return WindowsLock(importlib.import_module('msvcrt'))
        fcntl = importlib.import_module('fcntl')
    except ImportError:
        return None
    return PosixLock(fcntl) if hasattr(fcntl, 'flock') else None


# The one place where the implementation is chosen.
_LOCK = system_lock(sys.platform)
_DELETES_OPEN_FILES = sys.platform != 'win32'
# How often a file is looked for and made that goes, or comes, between the two.
_OPEN_TRIES = 5
# How a file system says of an open file that it is no longer there.
_GONE = (errno.ENOENT, errno.ESTALE)


def open_file(
    path: Path, *, create: bool = False, new: bool = False, mode: int | None = None
) -> int:
    """Open *path* to be locked, and return its descriptor.

    A missing file is made when *create* is set. With *new* the file is made and must not
    exist yet. One that is made gets *mode* on POSIX, by default what the umask leaves.
    Anything but a regular file is an ``OSError``.
    """
    flags = os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = _make(path, flags, mode) if new else _open_or_make(path, flags, mode, create=create)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, 'not a regular file', str(path))
    except OSError:
        os.close(fd)
        raise
    return fd


def _make(path: Path, flags: int, mode: int | None) -> int:
    fd = os.open(path, flags | os.O_CREAT | os.O_EXCL)
    if mode is not None and sys.platform != 'win32':
        try:
            os.fchmod(fd, mode)
        except OSError:
            os.close(fd)
            raise
    return fd


def _open_or_make(path: Path, flags: int, mode: int | None, *, create: bool) -> int:
    for tries_left in reversed(range(_OPEN_TRIES)):
        try:
            return os.open(path, flags)
        except FileNotFoundError:
            if not create:
                raise
        try:
            return _make(path, flags, mode)
        except FileExistsError:
            if not tries_left:
                raise
    raise AssertionError('the last try returns or raises')


def is_gone(error: OSError) -> bool:
    """Whether *error* says that the file was deleted, also of one that is open."""
    return error.errno in _GONE


def try_lock(fd: int) -> bool:
    """Take the lock of *fd* if nobody has it, without waiting; whether it was taken."""
    if _LOCK is None:
        raise OSError(errno.ENOLCK, 'this system has no file lock convoy can use')
    return _LOCK.try_lock(fd)


def release(fd: int) -> None:
    """Give back the lock of *fd* and close it. Never raises for a lock that is already gone."""
    with contextlib.suppress(OSError):
        if _LOCK is not None:
            _LOCK.unlock(fd)
    with contextlib.suppress(OSError):
        os.close(fd)


def remove(fd: int, path: Path) -> None:
    """Delete *path*, the file whose lock *fd* holds, give the lock back and close the file.

    In the order the system needs (see the top of the module). The ``OSError`` of a deletion that
    fails is raised, and the lock is given back all the same.
    """
    if not _DELETES_OPEN_FILES:
        release(fd)
        path.unlink()
        return
    try:
        path.unlink()
    finally:
        release(fd)
