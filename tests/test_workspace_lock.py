"""Tests for the exclusive per-workspace lock (interface/workspace_lock.py)."""

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from clocks import LockClock, script_the_lock_clock
from pipes import needs_named_pipes, put_a_pipe, without_waiting

from convoy.interface.workspace_lock import (
    JudgeBusyError,
    WorkspaceBusyError,
    judge_lock,
    lock_owner_pid,
    lock_ownership,
    lock_path,
    workspace_lock,
)


def test_second_acquire_raises_busy_while_first_holds_the_lock(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    with workspace_lock(ws), pytest.raises(WorkspaceBusyError), workspace_lock(ws):
        pass


def test_lock_is_released_on_normal_exit_so_a_later_acquire_succeeds(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    with workspace_lock(ws):
        pass

    with workspace_lock(ws):
        pass  # would have raised WorkspaceBusyError if the first lock leaked


def test_lock_is_released_after_an_exception_inside_the_block(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    with pytest.raises(ValueError), workspace_lock(ws):
        raise ValueError('boom')

    with workspace_lock(ws):
        pass  # would have raised WorkspaceBusyError if the failed run leaked the lock


# --- the owner pid: the one durable trace a hard-killed run leaves behind -------------------


def test_lock_owner_pid_is_this_process_while_the_lock_is_held(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    with workspace_lock(ws):
        assert lock_owner_pid(ws) == os.getpid()


def test_lock_owner_pid_is_none_when_no_lock_is_held(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    assert lock_owner_pid(ws) is None


@pytest.mark.parametrize('contents', ['', '   ', 'not-a-pid', '12.5'])
def test_lock_owner_pid_is_none_for_contents_that_are_not_a_pid(
    tmp_path: Path, contents: str
) -> None:
    """A lock caught between O_CREAT and the write is empty, not corrupt — same answer."""
    ws = tmp_path / 'ws'
    (ws / '.git').mkdir(parents=True)
    lock_path(ws).write_text(contents, encoding='utf-8')

    assert lock_owner_pid(ws) is None


# --- lock_ownership: the one place "is this lock stale" is decided ------------------------
#
# Composes lock_owner_pid with process_is_alive so convoy status (dead/running) and
# convoy unlock (refuse a live owner) read the same judgement instead of two inline
# copies of it drifting apart.


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.DEVNULL)
    pid = child.pid
    child.wait()
    return pid


def test_lock_ownership_has_no_pid_when_there_is_no_lock(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    ownership = lock_ownership(ws)
    assert ownership.pid is None
    assert ownership.stale is False


def test_lock_ownership_is_not_stale_while_the_owner_is_alive(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    (ws / '.git').mkdir(parents=True)
    lock_path(ws).write_text(str(os.getpid()), encoding='utf-8')

    ownership = lock_ownership(ws)
    assert ownership.pid == os.getpid()
    assert ownership.stale is False


def test_lock_ownership_is_stale_once_the_owner_is_gone(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    (ws / '.git').mkdir(parents=True)
    dead_pid = _dead_pid()
    lock_path(ws).write_text(str(dead_pid), encoding='utf-8')

    ownership = lock_ownership(ws)
    assert ownership.pid == dead_pid
    assert ownership.stale is True


# --- judge_lock: the hook's advisory lock, with a bounded wait ------------------------------
#
# A second, separately named lock. A held one must never read as a run lock, and a run lock
# must never stop a judge from taking it: the run lock means "a convoy run is driving this
# tree", which the hook refuses on its own, before it ever waits for a judge.


def test_judge_lock_records_the_holder_and_is_gone_after_release(tmp_path: Path) -> None:
    path = tmp_path / '.convoy' / 'judge.lock'

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        assert path.read_text(encoding='utf-8') == str(os.getpid())

    assert not path.exists()


def test_judge_lock_is_released_after_an_exception_inside_the_block(tmp_path: Path) -> None:
    path = tmp_path / 'judge.lock'

    with pytest.raises(ValueError), judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        raise ValueError('boom')

    assert not path.exists()


def test_a_second_judge_waits_out_the_bound_then_raises_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'judge.lock'
    clock = script_the_lock_clock(monkeypatch)

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        with (
            pytest.raises(JudgeBusyError, match=str(os.getpid())) as caught,
            judge_lock(path, wait_seconds=600, poll_seconds=1.0),
        ):
            pass
        assert clock.now == 600
        assert path.exists(), 'the waiter removed a lock it never held'
        # The holder is alive: a reader told to delete its lock would gate beside it.
        assert 'by hand' not in str(caught.value)

    assert not path.exists()


@pytest.mark.parametrize('directory', ['.convoy', '.git'])
def test_a_held_judge_lock_is_not_a_run_lock(tmp_path: Path, directory: str) -> None:
    ws = tmp_path / 'ws'
    (ws / '.git').mkdir(parents=True)

    with judge_lock(ws / directory / 'judge.lock', wait_seconds=0, poll_seconds=0.01):
        assert lock_ownership(ws).pid is None
        assert not lock_path(ws).exists()
        with workspace_lock(ws):
            assert lock_owner_pid(ws) == os.getpid()


def test_a_held_run_lock_does_not_stop_a_judge(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()

    with (
        workspace_lock(ws),
        judge_lock(ws / '.convoy' / 'judge.lock', wait_seconds=0, poll_seconds=0.01),
    ):
        pass


def test_a_judge_lock_left_by_a_dead_process_is_taken_over(tmp_path: Path) -> None:
    """A firing Claude Code killed at its timeout never ran its ``finally``."""
    path = tmp_path / 'judge.lock'
    path.write_text(str(_dead_pid()), encoding='utf-8')

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        assert path.read_text(encoding='utf-8') == str(os.getpid())

    assert not path.exists()
    assert not list(tmp_path.iterdir()), 'the takeover left a file behind'


def _keep_fresh(path: Path, clock: LockClock) -> None:
    """Make *path* one second old on the clock the lock reads, however slow the machine is."""
    written = path.stat().st_mtime
    clock.wall = lambda: written + 1.0


@pytest.mark.parametrize('contents', ['', 'not-a-pid'])
def test_a_fresh_judge_lock_naming_no_pid_is_not_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str
) -> None:
    """Empty and new is a holder caught between O_CREAT and its write: busy, not stale."""
    path = tmp_path / 'judge.lock'
    path.write_text(contents, encoding='utf-8')
    _keep_fresh(path, script_the_lock_clock(monkeypatch))

    with pytest.raises(JudgeBusyError), judge_lock(path, wait_seconds=0.05, poll_seconds=0.01):
        pass

    assert path.read_text(encoding='utf-8') == contents


def _age(path: Path, seconds: float) -> None:
    """Make *path* look *seconds* old, as a file left by a process that died."""
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_a_judge_lock_naming_no_pid_is_taken_over_once_it_has_aged(tmp_path: Path) -> None:
    """A holder killed between O_CREAT and the pid write leaves an empty lock for good."""
    path = tmp_path / 'judge.lock'
    path.write_text('', encoding='utf-8')
    _age(path, 3600)

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        assert path.read_text(encoding='utf-8') == str(os.getpid())

    assert not list(tmp_path.iterdir()), 'the takeover left a file behind'


def test_a_break_file_left_by_a_killed_waiter_does_not_jam_the_takeover(tmp_path: Path) -> None:
    """The break file records no pid, so only its age can say its waiter is gone."""
    path = tmp_path / 'judge.lock'
    breaker = tmp_path / 'judge.lock.break'
    path.write_text(str(_dead_pid()), encoding='utf-8')
    breaker.write_text('', encoding='utf-8')
    _age(breaker, 3600)

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        assert path.read_text(encoding='utf-8') == str(os.getpid())

    assert not list(tmp_path.iterdir()), 'the takeover left a file behind'


def test_a_fresh_break_file_means_another_waiter_is_taking_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'judge.lock'
    breaker = tmp_path / 'judge.lock.break'
    path.write_text(str(_dead_pid()), encoding='utf-8')
    breaker.write_text('', encoding='utf-8')
    _keep_fresh(breaker, script_the_lock_clock(monkeypatch))

    with pytest.raises(JudgeBusyError), judge_lock(path, wait_seconds=0.05, poll_seconds=0.01):
        pass

    assert breaker.exists(), 'a waiter removed the break file of one still at work'


def test_the_busy_message_for_a_dead_holder_names_both_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the takeover cannot proceed, the remedy covers the file the pid does not explain."""
    path = tmp_path / 'judge.lock'
    path.write_text(str(_dead_pid()), encoding='utf-8')
    breaker = tmp_path / 'judge.lock.break'
    breaker.write_text('', encoding='utf-8')
    _keep_fresh(breaker, script_the_lock_clock(monkeypatch))

    with (
        pytest.raises(JudgeBusyError) as caught,
        judge_lock(path, wait_seconds=0.05, poll_seconds=0.01),
    ):
        pass

    message = str(caught.value)
    assert 'is gone' in message and 'held by pid' not in message
    assert 'judge.lock.break' in message


def test_the_run_lock_is_released_while_a_reader_has_it_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``convoy status`` reads the lock, and Windows deletes no file that is open."""
    ws = tmp_path / 'ws'
    ws.mkdir()
    clock = script_the_lock_clock(monkeypatch)

    with workspace_lock(ws):
        reader = lock_path(ws).open(encoding='utf-8')
        clock.on_first_sleep = reader.close
    reader.close()

    assert not lock_path(ws).exists()


# --- what another put in the place of a lock file ------------------------------------------


@needs_named_pipes
def test_a_pipe_in_the_place_of_a_lock_names_no_owner(tmp_path: Path) -> None:
    ws = tmp_path / 'ws'
    (ws / '.git').mkdir(parents=True)
    put_a_pipe(lock_path(ws))

    assert without_waiting(lambda: lock_owner_pid(ws)) is None


def _take(path: Path, wait_seconds: float) -> str:
    """The pid in *path* once the judge lock is taken there."""
    with judge_lock(path, wait_seconds=wait_seconds, poll_seconds=1.0):
        return path.read_text(encoding='utf-8')


@needs_named_pipes
def test_a_pipe_in_the_place_of_the_judge_lock_is_removed_once_it_has_aged(tmp_path: Path) -> None:
    """The rule of a lock that names no pid: nobody's once it is some seconds old."""
    path = put_a_pipe(tmp_path / 'judge.lock')
    _age(path, 3600)

    assert without_waiting(lambda: _take(path, 0)) == str(os.getpid())


def _put_a_link_to_nothing(path: Path) -> None:
    path.symlink_to(path.parent / 'absent')


def _put_a_junction_to_nothing(path: Path) -> None:
    """The link of Windows that an ordinary account may make."""
    if sys.platform != 'win32':
        pytest.skip('a junction is a thing of Windows')
    import _winapi

    target = path.parent / 'absent'
    target.mkdir()
    _winapi.CreateJunction(str(target), str(path))
    target.rmdir()


@pytest.mark.parametrize(
    ('put', 'waited'),
    [
        (Path.mkdir, 0),
        (put_a_pipe, 600),
        (_put_a_link_to_nothing, 600),
        (_put_a_junction_to_nothing, 600),
    ],
)
def test_what_is_no_lock_file_is_named_and_not_taken_for_a_holder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    put: Callable[[Path], object],
    waited: float,
) -> None:
    """A folder is never removed, so nothing is waited for."""
    path = tmp_path / 'judge.lock'
    try:
        put(path)
    except OSError:
        pytest.skip('this account may make no links')
    if not os.path.lexists(path):
        pytest.skip('this system has no named pipes')
    clock = script_the_lock_clock(monkeypatch)
    # As old as when it was put there, so that what can be removed stays too young for it.
    clock.wall = lambda: path.lstat().st_mtime

    with pytest.raises(OSError, match='not a regular file.*by hand') as refused:
        without_waiting(lambda: _take(path, 600))

    assert clock.now == waited
    assert refused.value.filename == str(path)
    assert not (path.parent / 'absent').exists(), 'the lock was made through the link'


@pytest.mark.parametrize('put', [_put_a_link_to_nothing, _put_a_junction_to_nothing])
def test_a_link_to_nothing_in_the_place_of_the_lock_is_removed_once_it_has_aged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, put: Callable[[Path], None]
) -> None:
    """The link itself: what it leads to is not made, which ``O_EXCL`` does on Windows."""
    path = tmp_path / 'judge.lock'
    try:
        put(path)
    except OSError:
        pytest.skip('this account may make no links')
    clock = script_the_lock_clock(monkeypatch)
    made = path.lstat().st_mtime
    clock.wall = lambda: made + 3600

    assert _take(path, 0) == str(os.getpid())
    assert not list(tmp_path.iterdir())


def test_a_lock_that_is_no_text_names_no_pid(tmp_path: Path) -> None:
    path = tmp_path / 'judge.lock'
    path.write_bytes(b'\xff\xfe\x00')
    _age(path, 3600)

    assert _take(path, 0) == str(os.getpid())


def test_a_lock_that_became_a_folder_does_not_end_its_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check the gate runs may do it, and the verdict is there by then."""
    path = tmp_path / 'judge.lock'
    script_the_lock_clock(monkeypatch)

    with judge_lock(path, wait_seconds=0, poll_seconds=0.01):
        path.unlink()
        path.mkdir()

    assert path.is_dir()
