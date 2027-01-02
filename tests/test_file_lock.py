"""Tests for the lock on an open file.

The behaviour is tested on the system the suite runs on. What each implementation asks of its
system is tested with a stand-in for that system's module, so both are looked at everywhere.
"""

import errno
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS

from convoy.interface import file_lock
from convoy.interface.file_lock import (
    PosixLock,
    WindowsLock,
    open_file,
    release,
    system_lock,
    try_lock,
)

_HOLDER = """\
import sys
import time
from pathlib import Path
from convoy.interface.file_lock import open_file, try_lock
print(try_lock(open_file(Path(sys.argv[1]))), flush=True)
sys.stdin.read()
"""


def test_two_openings_in_one_process_exclude_each_other(tmp_path: Path) -> None:
    path = tmp_path / 'a.lock'
    first, second = open_file(path, create=True), open_file(path)
    assert try_lock(first) is True
    assert try_lock(second) is False
    release(first)
    assert try_lock(second) is True
    release(second)


def test_closing_another_opening_does_not_give_the_lock_back(tmp_path: Path) -> None:
    """A POSIX lock of the process, not of the opening, would be lost here."""
    path = tmp_path / 'a.lock'
    held, asking, later = open_file(path, create=True), open_file(path), open_file(path)
    assert try_lock(held) is True
    assert try_lock(asking) is False
    os.close(asking)
    assert try_lock(later) is False
    release(held)
    release(later)


def test_the_lock_of_a_killed_process_is_free(tmp_path: Path) -> None:
    path = tmp_path / 'a.lock'
    path.touch()
    holder = subprocess.Popen(
        [sys.executable, '-c', _HOLDER, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    mine = open_file(path)
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b'True'
        assert try_lock(mine) is False
        holder.kill()
        # To the end of its output: what was killed may be a launcher, and the holder its child.
        holder.communicate(timeout=HANG_GUARD_SECONDS)
        # The system frees the lock, and Windows does not promise that it is done by now.
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while not try_lock(mine):
            assert time.monotonic() < guard, 'the lock outlived its process'
            time.sleep(0.01)
    finally:
        holder.kill()
        holder.communicate()
        release(mine)


def test_a_child_process_does_not_keep_the_lock(tmp_path: Path) -> None:
    path = tmp_path / 'a.lock'
    held, mine = open_file(path, create=True), open_file(path)
    assert try_lock(held) is True
    child = subprocess.Popen(
        [sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE
    )
    try:
        os.close(held)  # not released: the end of the process would do no more than this
        assert try_lock(mine) is True
    finally:
        child.communicate(timeout=HANG_GUARD_SECONDS)
        release(mine)


def test_a_lock_given_back_is_free_while_a_child_still_shares_the_opening(tmp_path: Path) -> None:
    """As a child does on POSIX until its program starts. A second descriptor stands for it."""
    path = tmp_path / 'a.lock'
    held = open_file(path, create=True)
    assert try_lock(held) is True
    shared = os.dup(held)
    release(held)
    mine = open_file(path)
    try:
        assert try_lock(mine) is True
    finally:
        os.close(shared)
        release(mine)


def test_a_removed_file_is_gone_and_one_that_cannot_be_removed_is_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'a.lock'
    held = open_file(path, create=True)
    assert try_lock(held) is True
    file_lock.remove(held, path)
    assert not path.exists()

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, 'not yours to delete', str(self))

    held, mine = open_file(path, create=True), open_file(path)
    assert try_lock(held) is True
    monkeypatch.setattr(Path, 'unlink', refuse)
    try:
        with pytest.raises(PermissionError):
            file_lock.remove(held, path)
        assert try_lock(mine) is True
    finally:
        release(mine)


def test_the_content_of_a_locked_file_can_be_read_and_written(tmp_path: Path) -> None:
    path = tmp_path / 'a.lock'
    held = open_file(path, create=True)
    assert try_lock(held) is True
    os.lseek(held, 0, os.SEEK_SET)
    os.write(held, b'who holds it')
    assert path.read_bytes() == b'who holds it'
    release(held)


def test_a_new_file_must_not_exist_and_a_missing_one_is_not_made(tmp_path: Path) -> None:
    path = tmp_path / 'a.lock'
    with pytest.raises(FileNotFoundError):
        open_file(path)
    os.close(open_file(path, new=True))
    with pytest.raises(FileExistsError):
        open_file(path, new=True)


def test_a_folder_is_no_file_to_lock(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        open_file(tmp_path)


# --- each implementation, asked with a stand-in for its system's module ----------------------


class _Fcntl:
    """``fcntl`` as it answers when *error* is what the system says."""

    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def __init__(self, error: OSError | None = None) -> None:
        self.error = error
        self.asked: list[tuple[int, int]] = []

    def flock(self, fd: int, operation: int) -> None:
        self.asked.append((fd, operation))
        if self.error is not None:
            raise self.error


class _Msvcrt:
    """``msvcrt`` in the same way, noting where in the file it was asked to lock."""

    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self, error: OSError | None = None) -> None:
        self.error = error
        self.asked: list[tuple[int, int, int]] = []

    def locking(self, fd: int, mode: int, count: int) -> None:
        self.asked.append((os.lseek(fd, 0, os.SEEK_CUR), mode, count))
        if self.error is not None:
            raise self.error


def test_posix_asks_for_the_lock_of_the_opening_without_waiting() -> None:
    fcntl = _Fcntl()
    lock = PosixLock(fcntl)
    assert lock.try_lock(7) is True
    lock.unlock(7)
    assert fcntl.asked == [(7, 2 | 4), (7, 8)]


def test_windows_locks_one_byte_past_the_content_without_waiting(tmp_path: Path) -> None:
    msvcrt = _Msvcrt()
    lock = WindowsLock(msvcrt)
    fd = open_file(tmp_path / 'a.lock', create=True)
    try:
        assert lock.try_lock(fd) is True
        os.lseek(fd, 0, os.SEEK_SET)  # as a write of the content leaves it
        lock.unlock(fd)
    finally:
        os.close(fd)
    (place, mode, count), unlocked = msvcrt.asked
    assert (mode, count) == (2, 1) and place > 1_000_000
    assert unlocked == (place, 0, 1)


@pytest.mark.parametrize(
    ('system', 'held'),
    [
        (lambda error: PosixLock(_Fcntl(error)), BlockingIOError(errno.EWOULDBLOCK, 'held')),
        (lambda error: WindowsLock(_Msvcrt(error)), PermissionError(errno.EACCES, 'held')),
    ],
    ids=['posix', 'windows'],
)
def test_held_is_an_answer_and_a_file_system_without_locks_is_an_error(
    tmp_path: Path, system: Any, held: OSError
) -> None:
    fd = open_file(tmp_path / 'a.lock', create=True)
    try:
        assert system(held).try_lock(fd) is False
        with pytest.raises(OSError, match='no locks'):
            system(OSError(errno.ENOLCK, 'no locks')).try_lock(fd)
    finally:
        os.close(fd)


def test_the_implementation_is_chosen_by_the_system(monkeypatch: pytest.MonkeyPatch) -> None:
    modules = {'msvcrt': _Msvcrt(), 'fcntl': _Fcntl()}
    monkeypatch.setattr(file_lock.importlib, 'import_module', modules.__getitem__)
    assert isinstance(system_lock('win32'), WindowsLock)
    assert isinstance(system_lock('linux'), PosixLock)
    assert isinstance(system_lock('darwin'), PosixLock)


def test_a_system_with_neither_implementation_has_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str) -> Any:
        raise ImportError(name)

    monkeypatch.setattr(file_lock.importlib, 'import_module', missing)
    assert system_lock('win32') is None
    assert system_lock('wasi') is None
    monkeypatch.setattr(file_lock, '_LOCK', None)
    fd = open_file(tmp_path / 'a.lock', create=True)
    try:
        with pytest.raises(OSError, match='no file lock'):
            try_lock(fd)
    finally:
        release(fd)


def test_a_file_that_is_there_is_opened_without_the_flag_that_makes_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux refuses that flag for the file of another account in a folder everybody may write.

    Stands in for a second account, which a test cannot have.
    """
    path = tmp_path / 'a.lock'
    os.close(open_file(path, create=True))
    real = os.open

    def protected(asked: Path, flags: int, *args: int) -> int:
        if flags & os.O_CREAT and Path(asked).exists():
            raise PermissionError(errno.EACCES, 'another account made it', str(asked))
        return real(asked, flags, *args)

    monkeypatch.setattr(os, 'open', protected)
    os.close(open_file(path, create=True))
    os.close(open_file(tmp_path / 'b.lock', create=True))


@pytest.mark.parametrize('new', [False, True], ids=['create', 'new'])
def test_a_file_another_gate_makes_first_is_opened_and_not_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    path = tmp_path / 'a.lock'
    real = os.open

    def made_between(asked: Path, flags: int, *args: int) -> int:
        if flags & os.O_CREAT:
            path.write_text('theirs', encoding='utf-8')
        return real(asked, flags, *args)

    monkeypatch.setattr(os, 'open', made_between)
    if new:
        with pytest.raises(FileExistsError):
            open_file(path, new=True)
        return
    fd = open_file(path, create=True)
    try:
        assert os.read(fd, 10) == b'theirs'
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no umask')
def test_the_mode_of_a_new_file_is_not_left_to_the_umask(tmp_path: Path) -> None:
    old = os.umask(0o077)
    try:
        os.close(open_file(tmp_path / 'shared', create=True, mode=0o666))
        os.close(open_file(tmp_path / 'shared-too', new=True, mode=0o666))
        os.close(open_file(tmp_path / 'own', create=True))
        # One that is there keeps the mode its maker gave it.
        os.close(open_file(tmp_path / 'own', create=True, mode=0o666))
    finally:
        os.umask(old)
    modes = [(tmp_path / name).stat().st_mode & 0o777 for name in ('shared', 'shared-too', 'own')]
    assert modes[:2] == [0o666, 0o666] and modes[2] & 0o077 == 0


@pytest.mark.skipif(not hasattr(os, 'O_NOFOLLOW'), reason='this system follows every link')
def test_a_link_is_not_followed(tmp_path: Path) -> None:
    """In a folder everybody may write, another account may have put it there."""
    theirs, link = tmp_path / 'target', tmp_path / 'slot-1.lock'
    theirs.write_text('untouched', encoding='utf-8')
    link.symlink_to(theirs)
    with pytest.raises(OSError):
        open_file(link, create=True)
