"""Tests for the slots of a machine.

The first part takes turns inside this process. Two turns of one process count as two gates, and
a waiting one sleeps on a clock that moves only then, so what happens "while it waits" is a
function the test hands to that clock. The second part starts ``convoy gate`` processes and
reads the order in which their checks ran; nothing there is judged by how long it took.
"""

import asyncio
import contextlib
import errno
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS, LockClock
from survivors import wait_for_file
from typer.testing import CliRunner

import convoy.interface.mcp.server as srv
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.core.spec import Check, CheckEnv, GateSpec
from convoy.interface import file_lock, gate_slot
from convoy.interface.cli import app
from convoy.interface.file_lock import open_file, release, try_lock
from convoy.interface.gate_service import machine_slots, run_gate
from convoy.interface.gate_slot import (
    RUN_ENV,
    CallerLeftError,
    GateSlots,
    NoSlotError,
    SlotSettingError,
    SlotSettings,
    Turn,
    read_settings,
)
from convoy.interface.machine import init_machine, machine_folder

_NS = 10**9


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / 'home'


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> LockClock:
    scripted = LockClock()
    monkeypatch.setattr(gate_slot, 'time', scripted)
    return scripted


@dataclass
class _Taker:
    """Takes turns as the gate of one caller does, and keeps what it was told."""

    home: Path | None
    slots: int = 1
    wait: int | None = None
    run: str = ''
    left: threading.Event | None = None
    told: list[str] = field(default_factory=list)

    def turn(self, name: str = 'a', *, longest: float | None = None) -> Any:
        settings = SlotSettings(self.slots, self.wait)
        slots = GateSlots(self.home, settings, run=self.run, tell=self.told.append, left=self.left)
        return slots.turn(name, Path('/work') / name, longest=longest)

    def waited(self) -> float | None:
        """What a turn taken and given back at once came to."""
        with self.turn() as got:
            return got.waited_s


def _folder(home: Path) -> Path:
    (folder,) = (home / 'gate-slots').iterdir()
    return folder


def _names(home: Path, kind: str = '') -> list[str]:
    return sorted(path.name for path in _folder(home).iterdir() if path.name.startswith(kind))


def _leave_a_waiting_file(home: Path, made: float, *, slots: int = 1) -> Path:
    """What a gate that died while it waited leaves, dated *made* seconds."""
    with _Taker(home).turn():
        pass
    stamp = int(made * _NS)
    path = _folder(home) / f'wait-{stamp}-{stamp}-{slots}-{"0" * 12}.lock'
    path.touch()
    return path


@contextmanager
def _another_waits(home: Path, *, dated: float) -> Iterator[Path]:
    """The file of a gate that waits, locked, and dated that many seconds from now."""
    path = _leave_a_waiting_file(home, time.time())
    fd = open_file(path)
    assert try_lock(fd)
    date = time.time_ns() + int(dated * _NS)
    os.utime(path, ns=(date, date))
    try:
        yield path
    finally:
        release(fd)


def _while_one_waits(clock: LockClock, events: dict[float, Callable[[], object]]) -> None:
    """Let each event happen while a gate waits, once the clock has reached its time."""
    due = sorted(events.items(), key=lambda event: event[0])

    def look() -> None:
        if clock.now >= due[0][0]:
            due.pop(0)[1]()
        if due:
            clock.on_first_sleep = look

    clock.on_first_sleep = look


# --- a slot is taken and given back ---------------------------------------------------------


def test_a_free_slot_is_taken_without_a_wait_or_a_word(home: Path, clock: LockClock) -> None:
    taker = _Taker(home)
    with taker.turn() as got:
        assert (got.waited_s, got.advisories) == (0, ())
    assert taker.told == []
    assert clock.sleeps == []


def test_a_turn_leaves_the_slot_file_and_nothing_else(home: Path) -> None:
    with _Taker(home).turn():
        assert [name.split('-')[0] for name in _names(home)] == ['run', 'slot']
        slot = (_folder(home) / 'slot-1.lock').stat()
    assert _names(home) == ['slot-1.lock']
    assert (_folder(home) / 'slot-1.lock').read_bytes() == b'', 'it still names the gate'
    with _Taker(home).turn():
        assert os.path.samestat((_folder(home) / 'slot-1.lock').stat(), slot)


def test_the_second_gate_waits_for_the_first_and_is_told_who_holds_the_slot(
    home: Path, clock: LockClock
) -> None:
    second = _Taker(home)
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn('first-series'))
        clock.on_first_sleep = first.close
        with second.turn('second-series') as got:
            assert got.waited_s is not None and got.waited_s > 0
            assert got.advisories == ()
    begun, ended = second.told
    assert f'process {os.getpid()} on {gate_slot.machine_name()}' in begun
    assert 'series first-series' in begun
    assert str(Path('/work/first-series')) in begun and 'since 20' in begun
    assert ended == f'gate slot: waited {got.waited_s:.1f} s for a slot'


def test_the_slot_is_free_again_after_an_error_in_the_gate(home: Path) -> None:
    with pytest.raises(OSError, match='boom'), _Taker(home).turn():
        raise OSError('boom')
    assert _Taker(home, wait=0).waited() == 0
    assert _names(home) == ['slot-1.lock']


def test_a_gate_that_came_later_does_not_take_a_slot_that_came_free(
    home: Path, clock: LockClock
) -> None:
    """While the second one waits the slot comes free and a third one tries for it once."""
    third: list[Turn] = []
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())

        def meanwhile() -> None:
            first.close()
            with _Taker(home, wait=0).turn() as got:
                third.append(got)

        clock.on_first_sleep = meanwhile
        with _Taker(home).turn() as second:
            assert second.waited_s
    assert [got.waited_s for got in third] == [None]


@pytest.mark.parametrize('by', [-3600, 3600])
def test_the_order_holds_after_the_clock_was_set(home: Path, clock: LockClock, by: int) -> None:
    """Set back, the later gate reads an earlier time than the one it stands behind.

    That one has looked once since: until then its file has a date of the old clock.
    """
    third: list[Turn] = []
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())

        def set_the_clock() -> None:
            clock.wall = lambda: time.time() + by

        def meanwhile() -> None:
            first.close()
            with _Taker(home, wait=0).turn() as got:
                third.append(got)

        _while_one_waits(clock, {0.1: set_the_clock, 0.3: meanwhile})
        with _Taker(home).turn() as second:
            assert second.waited_s
    assert [got.waited_s for got in third] == [None]


def test_two_slots_let_two_gates_run_and_not_a_third(home: Path) -> None:
    taker = _Taker(home, slots=2, wait=0)
    with taker.turn() as one, taker.turn() as two, taker.turn() as three:
        assert [one.waited_s, two.waited_s, three.waited_s] == [0, 0, None]


@pytest.mark.parametrize('moment', ['_try_slots', '_sign'])
def test_gates_that_come_together_each_take_a_free_slot_at_once(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """The second one comes while the first looks for its slot, or has just taken it."""
    second: list[Turn] = []
    taker = _Taker(home, slots=2, wait=1)
    real = getattr(gate_slot, moment)
    with ExitStack() as other:

        def meanwhile(*args: Any) -> Any:
            monkeypatch.setattr(gate_slot, moment, real)
            second.append(other.enter_context(taker.turn()))
            return real(*args)

        monkeypatch.setattr(gate_slot, moment, meanwhile)
        with taker.turn() as first:
            assert first.waited_s == 0
    assert [got.waited_s for got in second] == [0]
    assert (clock.sleeps, taker.told) == ([], [])


def test_a_waiting_gate_holds_back_only_the_slots_it_could_take(
    home: Path, clock: LockClock
) -> None:
    """Two processes may be set to different numbers of slots."""
    wide: list[Turn] = []
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())

        def meanwhile() -> None:
            with _Taker(home, slots=2, wait=0).turn() as got:
                wide.append(got)
            first.close()

        clock.on_first_sleep = meanwhile
        with _Taker(home, slots=1).turn() as narrow:
            assert narrow.waited_s
    assert [got.waited_s for got in wide] == [0]


def test_no_limit_on_the_gates_means_no_slot_and_no_remark(home: Path) -> None:
    taker = _Taker(home, slots=0)
    with taker.turn() as one, taker.turn() as two:
        assert (one.waited_s, two.waited_s) == (None, None)
        assert one.advisories == two.advisories == ()
        assert 'slot-1.lock' not in _names(home)


# --- a wait that ends without a slot --------------------------------------------------------


@pytest.mark.parametrize(
    ('wait', 'longest', 'waited'), [(1, None, 1), (None, 2.5, 2.5), (3, 1.5, 1.5), (1, 90, 1)]
)
def test_a_wait_that_passes_runs_the_gate_without_a_slot(
    home: Path, clock: LockClock, wait: int | None, longest: float | None, waited: float
) -> None:
    taker = _Taker(home, wait=wait)
    with _Taker(home).turn(), taker.turn(longest=longest) as got:
        assert got.waited_s is None
        [advisory] = got.advisories
        assert advisory.kind == 'slot'
        assert f'waited {waited:.1f} s' in advisory.message
        assert 'without one' in advisory.message
        assert _names(home, 'wait') == []
    assert sum(clock.sleeps) == pytest.approx(waited)
    assert len(taker.told) == 2 and taker.told[1].endswith(advisory.message)


def test_a_wait_of_nothing_tries_once(home: Path, clock: LockClock) -> None:
    with _Taker(home).turn(), _Taker(home, wait=0).turn() as got:
        assert got.waited_s is None
        assert [advisory.kind for advisory in got.advisories] == ['slot']
    assert clock.sleeps == []


def test_a_wait_too_long_for_a_number_is_no_limit(home: Path, clock: LockClock) -> None:
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())
        clock.on_first_sleep = first.close
        assert _Taker(home, wait=10**400).waited()


def test_a_caller_that_left_leaves_the_queue_and_runs_nothing(home: Path) -> None:
    left = threading.Event()
    ran = False
    with _Taker(home).turn():
        taker = _Taker(home, left=left)
        # Told once the wait has begun, which is when the caller goes.
        taker.told = _Says(left.set)
        with pytest.raises(CallerLeftError), taker.turn():
            ran = True
        assert _names(home, 'wait') == []
    assert not ran


def test_a_caller_that_left_before_a_free_slot_runs_nothing_either(home: Path) -> None:
    left = threading.Event()
    left.set()
    with pytest.raises(CallerLeftError), _Taker(home, left=left).turn():
        pytest.fail('the gate ran')
    assert _Taker(home, wait=0).waited() == 0


@pytest.mark.parametrize('inside', [False, True])
def test_a_caller_that_left_runs_nothing_where_no_slot_is_taken(home: Path, inside: bool) -> None:
    left = threading.Event()
    with _Taker(home).turn() as outer:
        run = str(outer.check_env[RUN_ENV]) if inside else ''
        taker = _Taker(home, slots=1 if inside else 0, run=run, left=left)
        assert taker.waited() is None
        left.set()
        with pytest.raises(CallerLeftError), taker.turn():
            pytest.fail('the gate ran')


class _Says(list[str]):
    """A list of what was said that does something when it is said."""

    def __init__(self, then: Callable[[], object]) -> None:
        super().__init__()
        self._then = then

    def append(self, line: str) -> None:
        super().append(line)
        self._then()


# --- gates that died ------------------------------------------------------------------------


@pytest.mark.parametrize('away', [-3600.0, -6.0, 6.0, 3600.0])
def test_a_waiting_file_nobody_locks_holds_nobody_back(
    home: Path, clock: LockClock, away: float
) -> None:
    """In either direction: one dated in the future is what a clock set back leaves."""
    now = time.time()
    clock.wall = lambda: now
    left_over = _leave_a_waiting_file(home, now + away)
    assert _Taker(home).waited() == 0
    assert clock.sleeps == []
    assert not left_over.exists()


def test_a_waiting_file_just_made_is_given_the_time_to_be_locked(
    home: Path, clock: LockClock
) -> None:
    now = time.time()
    clock.wall = lambda: now + clock.now
    _leave_a_waiting_file(home, now - 1)
    waited = _Taker(home).waited()
    assert waited is not None
    assert waited == pytest.approx(gate_slot.ABANDONED_AFTER_SECONDS - 1, abs=0.5)


def _fail_once_open(
    monkeypatch: pytest.MonkeyPatch, path: Path, asked: str, code: int
) -> list[int]:
    """Once *path* is open, what is *asked* of it is answered with an error; the descriptors."""
    this = path.stat()
    failed: list[int] = []
    real_fstat, real_lock = os.fstat, gate_slot.try_lock
    # ``open_file`` asks for the kind of the file first, and then the date is wanted.
    answered = {'kind': 0, 'date': 1}.get(asked)

    def fail(fd: int) -> None:
        failed.append(fd)
        raise OSError(code, os.strerror(code))

    def fstat(fd: int) -> os.stat_result:
        nonlocal answered
        facts = real_fstat(fd)
        if answered is not None and os.path.samestat(facts, this):
            if answered == 0:
                fail(fd)
            answered -= 1
        return facts

    def try_lock(fd: int) -> bool:
        if asked == 'lock' and os.path.samestat(real_fstat(fd), this):
            fail(fd)
        return real_lock(fd)

    monkeypatch.setattr(os, 'fstat', fstat)
    monkeypatch.setattr(gate_slot, 'try_lock', try_lock)
    return failed


def _all_closed(descriptors: list[int]) -> bool:
    """Asked once the turn is over, when nothing of it uses the same number again."""
    still_open = []
    for fd in descriptors:
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_CUR)
            still_open.append(fd)
    return bool(descriptors) and still_open == []


@pytest.mark.parametrize('code', [errno.ENOENT, errno.ESTALE])
@pytest.mark.parametrize('asked', ['kind', 'date', 'lock'])
def test_a_waiting_gate_that_leaves_while_its_file_is_looked_at_holds_nobody_back(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, asked: str, code: int
) -> None:
    """A network share answers nothing about an open file that its owner has deleted."""
    path = _leave_a_waiting_file(home, time.time())
    failed = _fail_once_open(monkeypatch, path, asked, code)
    with _Taker(home).turn() as got:
        assert (got.waited_s, got.advisories) == (0, ())
    assert clock.sleeps == []
    assert _all_closed(failed)


@pytest.mark.parametrize('asked', ['kind', 'date', 'lock'])
def test_a_waiting_file_that_cannot_be_asked_costs_the_gate_its_slot_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    """Any other error is a fault, and told."""
    path = _leave_a_waiting_file(home, time.time())
    failed = _fail_once_open(monkeypatch, path, asked, errno.EIO)
    with _Taker(home).turn() as got:
        _runs_without_a_slot(got, os.strerror(errno.EIO))
    assert _all_closed(failed)


@pytest.mark.parametrize('asked', ['kind', 'lock'])
def test_a_slot_file_that_answers_as_if_deleted_is_a_fault(
    home: Path, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    """No gate deletes one, so this is not a gate that left."""
    with _Taker(home).turn():
        pass
    path = _folder(home) / 'slot-1.lock'
    failed = _fail_once_open(monkeypatch, path, asked, errno.ENOENT)
    with _Taker(home).turn() as got:
        _runs_without_a_slot(got, os.strerror(errno.ENOENT))
    assert _all_closed(failed)


def test_a_waiting_file_that_lost_its_name_once_open_holds_nobody_back(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a local disk has it: the open file still answers, and nobody locks it any more.

    Asked of the one look alone. A whole turn looks a second time at once, when it joins the
    queue, and finds the file gone from the folder whatever this answered.
    """
    path = _leave_a_waiting_file(home, time.time())
    [waiting] = gate_slot._queue(_folder(home))
    opened: list[int] = []
    real = gate_slot.open_file

    def open_file(asked: Path, **how: bool) -> int:
        assert asked == path
        path.unlink()
        opened.append(real(tmp_path / 'open-without-its-name', new=True))
        return opened[-1]

    monkeypatch.setattr(gate_slot, 'open_file', open_file)
    assert gate_slot._still_waits(waiting, gate_slot._Patience()) is False
    assert _all_closed(opened)


def _cannot_look_up(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    code: int,
    *,
    now: Callable[[], bool] = lambda: True,
) -> list[int]:
    """The names of these files are answered with an error while *now* holds; the descriptors."""
    opened: list[int] = []
    real_open, real_stat = gate_slot.open_file, os.stat

    def open_file(path: Path, **how: bool) -> int:
        fd = real_open(path, **how)
        if path.name.startswith(kind):
            opened.append(fd)
        return fd

    def stat(path: Any, *args: Any, **how: Any) -> os.stat_result:
        if isinstance(path, Path) and path.name.startswith(f'{kind}-') and now():
            raise OSError(code, os.strerror(code))
        return real_stat(path, *args, **how)

    monkeypatch.setattr(gate_slot, 'open_file', open_file)
    monkeypatch.setattr(os, 'stat', stat)
    return opened


@pytest.mark.parametrize('code', [errno.EIO, errno.EACCES])
@pytest.mark.parametrize('kind', ['wait', 'slot', 'run'])
def test_a_name_that_cannot_be_looked_up_is_a_fault(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, kind: str, code: int
) -> None:
    """It does not say that the file is gone, so it lets nobody pass without a word."""
    _leave_a_waiting_file(home, time.time() - (0 if kind == 'wait' else 60))
    with monkeypatch.context() as patch:
        opened = _cannot_look_up(patch, kind, code)
        with _Taker(home).turn() as got:
            told = [advisory.message for advisory in got.advisories]
    assert [os.strerror(code) in message for message in told] == [True], told
    assert got.waited_s == (0 if kind == 'run' else None)
    assert _all_closed(opened)


@pytest.mark.parametrize('code', [errno.EIO, errno.EACCES])
def test_a_waiting_gate_that_can_no_longer_look_up_its_own_file_says_so(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """It has stood in line and paused once by then."""
    with _Taker(home).turn(), monkeypatch.context() as patch:
        opened = _cannot_look_up(patch, 'wait', code, now=lambda: bool(clock.sleeps))
        with _Taker(home, wait=1).turn() as got:
            _runs_without_a_slot(got, os.strerror(code))
    assert clock.sleeps == [gate_slot.POLL_SECONDS]
    assert _all_closed(opened)


def test_what_a_dead_gate_left_is_removed_by_the_next_one(home: Path) -> None:
    with _Taker(home).turn():
        pass
    old = int((time.time() - 60) * _NS)
    (_folder(home) / f'run-{old}-{"0" * 12}.lock').touch()
    (_folder(home) / f'wait-{old}-{old}-1-{"0" * 12}.lock').touch()
    (_folder(home) / 'something-else').touch()
    assert _Taker(home, slots=0).waited() is None
    assert _names(home) == ['slot-1.lock', 'something-else']


@pytest.mark.parametrize('kind', ['run', 'wait'])
def test_a_gate_that_stopped_before_it_locked_its_file_sees_that_the_file_is_gone(
    home: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """It goes on the moment another gate, which took the file for left over, gives the lock back.

    On POSIX the file is gone by then. Windows keeps it, since this gate has it open.
    """
    path = _leave_a_waiting_file(home, time.time() - 60)
    if kind == 'run':
        path = path.rename(path.with_name(f'run-{int((time.time() - 60) * _NS)}-{"0" * 12}.lock'))
    sure: list[bool] = []
    real = file_lock.release
    with ExitStack() as mine:
        fd = open_file(path)
        mine.callback(real, fd)

        def give_back(other: int) -> None:
            of_the_file = os.path.samestat(os.fstat(other), os.fstat(fd))
            real(other)
            if of_the_file and try_lock(fd):
                # What a gate asks of its new file before it relies on it.
                there = path.exists() and os.path.samestat(os.fstat(fd), path.stat())
                sure.append(there)

        monkeypatch.setattr(file_lock, 'release', give_back)
        monkeypatch.setattr(gate_slot, 'release', give_back)
        assert _Taker(home).waited() == 0
        assert sure == [path.exists()], 'it relies on a file that was removed after it looked'


# --- gates that were suspended --------------------------------------------------------------


@pytest.mark.parametrize('dated', [-3600.0, -45.0, 45.0, 3600.0])
def test_a_waiting_gate_that_shows_no_life_holds_nobody_back_and_keeps_its_file(
    home: Path, clock: LockClock, dated: float
) -> None:
    """In either direction: one dated in the future is what a clock set back leaves."""
    with _another_waits(home, dated=dated) as path:
        assert _Taker(home, wait=0).waited() == 0
        assert path.exists()


@pytest.mark.parametrize('dated', [-15.0, 0.0, 15.0])
def test_a_waiting_gate_that_showed_life_lately_holds_the_later_ones_back(
    home: Path, clock: LockClock, dated: float
) -> None:
    with _another_waits(home, dated=dated):
        assert _Taker(home, wait=0).waited() is None


def test_a_gate_that_waits_for_long_keeps_its_place(home: Path, clock: LockClock) -> None:
    began = time.time()
    clock.wall = lambda: began + clock.now
    third: list[float | None] = []
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())

        def meanwhile() -> None:
            first.close()
            third.append(_Taker(home, wait=0).waited())

        _while_one_waits(clock, {100.0: meanwhile})
        assert _Taker(home).waited()
    assert third == [None]


def test_a_suspended_gate_that_goes_on_has_its_place_again(home: Path, clock: LockClock) -> None:
    """All that happens in one sleep of the second gate happens while it is suspended."""
    began, suspended = time.time(), [0.0]
    clock.wall = lambda: began + clock.now + suspended[0]
    later: list[float | None] = []
    with ExitStack() as first, ExitStack() as third:
        first.enter_context(_Taker(home).turn())

        def while_suspended() -> None:
            suspended[0] = 60.0
            first.close()
            later.append(third.enter_context(_Taker(home, wait=0).turn()).waited_s)

        def after_it_went_on() -> None:
            third.close()
            later.append(_Taker(home, wait=0).waited())

        _while_one_waits(clock, {1.0: while_suspended, 1.3: after_it_went_on})
        assert _Taker(home).waited()
    assert later == [0, None]


def test_a_file_whose_time_cannot_be_set_costs_the_gate_no_slot(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(1, 'not on this file system')

    monkeypatch.setattr(os, 'utime', refuse)
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())
        clock.on_first_sleep = first.close
        with _Taker(home).turn() as got:
            assert got.waited_s
            assert got.advisories == ()


# --- a queue that cannot be used ------------------------------------------------------------


def _runs_without_a_slot(got: Turn, why: str) -> None:
    assert got.waited_s is None
    [advisory] = got.advisories
    assert advisory.kind == 'slot'
    assert 'runs without one' in advisory.message
    assert why in advisory.message


def test_a_home_that_is_a_file_costs_the_gate_its_slot_alone(home: Path, clock: LockClock) -> None:
    """One fault, so one advisory, and it is not tried a second time."""
    home.touch()
    with _Taker(home).turn() as got:
        _runs_without_a_slot(got, 'home')
        assert got.check_env == {RUN_ENV: None}
    assert clock.sleeps == []


def test_a_home_that_cannot_be_determined_costs_the_gate_its_slot_alone() -> None:
    with _Taker(None).turn() as got:
        _runs_without_a_slot(got, 'cannot be determined')


def test_a_home_folder_that_cannot_be_found_costs_the_gate_its_slot_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above, from the variables on: without ``CONVOY_HOME`` the user's home folder is asked."""

    def unknown() -> Path:
        raise RuntimeError('no home folder')

    monkeypatch.setattr(Path, 'home', unknown)
    with machine_slots({}).turn('a', tmp_path) as got:
        _runs_without_a_slot(replace(got, advisories=got.advisories[1:]), 'cannot be determined')
        assert 'has no folder for its slots' in got.advisories[0].message


def test_a_relative_home_is_one_a_gate_started_elsewhere_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check runs in the workspace, not where the gate was started."""
    monkeypatch.chdir(tmp_path)
    env = {'CONVOY_HOME': 'home', 'CONVOY_GATE_WAIT_SECONDS': '0'}
    (tmp_path / 'elsewhere').mkdir()
    with machine_slots(env).turn('outer', tmp_path) as outer:
        run = outer.check_env[RUN_ENV]
        assert run is not None and Path(run).is_absolute()
        monkeypatch.chdir('elsewhere')
        with machine_slots({**env, RUN_ENV: run}).turn('inner', tmp_path) as inner:
            assert (inner.waited_s, inner.advisories) == (None, ())


def test_a_file_system_without_locks_costs_the_gate_its_slot_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_locks(_fd: int) -> bool:
        raise OSError('no locks here')

    monkeypatch.setattr(gate_slot, 'try_lock', no_locks)
    with _Taker(home).turn() as got:
        _runs_without_a_slot(got, 'no locks here')
    assert _names(home) == ['slot-1.lock']  # a slot's file stays, once made


def _refuse_to_open(
    monkeypatch: pytest.MonkeyPatch, kind: str, *, times: int, new: bool = False
) -> list[Path]:
    """Windows' answer for a file another program holds for itself, *times* over.

    Of the files that are there, or with *new* of those a gate makes for itself.
    """
    refused: list[Path] = []
    real = gate_slot.open_file

    def open_file(path: Path, **how: bool) -> int:
        if path.name.startswith(kind) and how.get('new', False) == new and len(refused) < times:
            refused.append(path)
            raise PermissionError(13, 'held by another program', str(path))
        return real(path, **how)

    monkeypatch.setattr(gate_slot, 'open_file', open_file)
    return refused


@pytest.mark.parametrize('kind', ['slot', 'wait'])
def test_a_file_that_cannot_be_opened_for_long_costs_the_gate_its_slot_alone(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _leave_a_waiting_file(home, time.time() - 3600)
    _refuse_to_open(monkeypatch, kind, times=1000)
    with _Taker(home).turn() as got:
        _runs_without_a_slot(got, 'held by another program')
    assert sum(clock.sleeps) == pytest.approx(gate_slot.OPEN_RETRY_SECONDS, abs=0.5)


@pytest.mark.parametrize('kind', ['slot', 'wait'])
def test_a_file_that_can_be_opened_again_costs_a_wait(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _leave_a_waiting_file(home, time.time() - 3600)
    refused = _refuse_to_open(monkeypatch, kind, times=2)
    assert _Taker(home).waited()
    assert len(refused) == 2


def test_the_seconds_of_trying_again_start_afresh_once_the_file_was_opened(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused twice, each time for less than convoy tries, with more than that between them."""
    real = gate_slot.open_file

    def open_file(path: Path, **how: bool) -> int:
        if path.name.startswith('slot') and (clock.now < 1 or 5 <= clock.now < 6):
            raise PermissionError(13, 'held by another program', str(path))
        return real(path, **how)

    with _Taker(home).turn():
        monkeypatch.setattr(gate_slot, 'open_file', open_file)
        with _Taker(home, wait=10).turn() as got:
            _runs_without_a_slot(got, 'waited 10.0 s')


@pytest.mark.parametrize('kind', ['wait', 'run'])
def test_a_new_file_that_another_gate_looks_at_is_locked_a_moment_later(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """To ask whether a file is locked takes its lock for an instant."""
    made: list[int] = []
    looks: list[int] = []
    real_open, real_lock = gate_slot.open_file, gate_slot.try_lock

    def open_file(path: Path, **how: bool) -> int:
        fd = real_open(path, **how)
        if how.get('new') and path.name.startswith(kind) and not made:
            made.append(fd)
        return fd

    def try_lock(fd: int) -> bool:
        if fd in made and len(looks) < 2:
            looks.append(fd)
            return False
        return real_lock(fd)

    with _Taker(home).turn():
        monkeypatch.setattr(gate_slot, 'open_file', open_file)
        monkeypatch.setattr(gate_slot, 'try_lock', try_lock)
        with _Taker(home, wait=0).turn() as got:
            _runs_without_a_slot(got, 'no slot came free')
    assert len(looks) == 2
    assert clock.sleeps == [gate_slot._SHORT_PAUSE_SECONDS] * 2


@pytest.mark.parametrize('kind', ['run', 'wait'])
def test_a_new_file_that_was_removed_before_it_was_locked_is_made_again(
    home: Path, clock: LockClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Else a gate that a check starts would look for a file that is not there.

    And a gate that stopped for a while in that moment would not wait at all.
    """
    removed: list[Path] = []
    real = gate_slot.open_file

    def open_file(path: Path, **how: bool) -> int:
        if how.get('new') and path.name.startswith(kind) and not removed:
            removed.append(path)
            # What an opened file is once its name is gone, on a system that lets it go.
            return real(tmp_path / 'removed', new=True)
        return real(path, **how)

    with ExitStack() as first:
        if kind == 'wait':
            first.enter_context(_Taker(home).turn())
            clock.on_first_sleep = first.close
        monkeypatch.setattr(gate_slot, 'open_file', open_file)
        with _Taker(home).turn() as got:
            run = got.check_env[RUN_ENV]
            assert run is not None and Path(run).exists()
            assert got.advisories == ()
            assert bool(got.waited_s) == (kind == 'wait')
    assert len(removed) == 1


@pytest.mark.parametrize('code', [errno.ENOENT, errno.ESTALE])
def test_a_new_file_that_answers_as_if_deleted_when_it_is_locked_is_made_again(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The same on a network share, which answers nothing about an open file that is gone."""
    made: list[int] = []
    real_open, real_lock = gate_slot.open_file, gate_slot.try_lock

    def open_file(path: Path, **how: bool) -> int:
        fd = real_open(path, **how)
        if how.get('new') and path.name.startswith('wait'):
            made.append(fd)
        return fd

    def try_lock(fd: int) -> bool:
        if made == [fd]:
            made.append(-1)
            raise OSError(code, os.strerror(code))
        return real_lock(fd)

    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())
        clock.on_first_sleep = first.close
        monkeypatch.setattr(gate_slot, 'open_file', open_file)
        monkeypatch.setattr(gate_slot, 'try_lock', try_lock)
        with _Taker(home).turn() as got:
            assert got.waited_s and got.advisories == ()
    assert made[1] == -1 and len(made) == 3


@pytest.mark.parametrize('off', [0.0, -60.0, 60.0])
def test_a_waiting_gate_whose_file_is_deleted_makes_it_again_and_keeps_its_place(
    home: Path, tmp_path: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, off: float
) -> None:
    """Also on a network share whose clock, which dates a new file, is *off* from this one."""
    mine: list[tuple[Path, int]] = []
    third: list[float | None] = []
    names: list[list[str]] = []
    real = gate_slot.open_file

    def open_file(path: Path, **how: bool) -> int:
        fd = real(path, **how)
        if path.name.startswith('wait') and how.get('new'):
            made = time.time_ns() + int(off * _NS)
            os.utime(path, ns=(made, made))
            if not mine:
                mine.append((path, fd))
        return fd

    def delete() -> None:
        [(path, fd)] = mine
        # On Windows an open file cannot be deleted. So the gate's descriptor gets another file,
        # which is what an open file is once its name is gone: one that *path* does not name.
        other = real(tmp_path / 'nameless', new=True)
        os.dup2(other, fd, inheritable=False)
        os.close(other)
        path.unlink()

    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())
        monkeypatch.setattr(gate_slot, 'open_file', open_file)

        def meanwhile() -> None:
            names.append(_names(home, 'wait'))
            first.close()
            third.append(_Taker(home, wait=0).waited())

        _while_one_waits(clock, {0.1: delete, 0.5: meanwhile})
        with _Taker(home).turn() as second:
            assert second.waited_s and second.advisories == ()
    assert names == [[mine[0][0].name]], 'it did not make its file again under the same name'
    assert third == [None], 'one that came later took the slot'
    assert _names(home) == ['slot-1.lock']
    assert _all_closed([fd for _, fd in mine])


def _lose_the_name(
    monkeypatch: pytest.MonkeyPatch, kind: str, aside: Path, *, times: int, made_anew: bool = False
) -> list[int]:
    """Somebody deletes a file of this *kind* between its opening and its lock, *times* over.

    What is opened instead is a file of another name. That is all an open file is once its own
    name is gone, on a system that lets it go. With *made_anew* another gate has made a new one.
    Returns the descriptors.
    """
    aside.mkdir()
    lost: list[int] = []
    real = gate_slot.open_file

    def open_file(path: Path, **how: bool) -> int:
        if not path.name.startswith(kind) or len(lost) >= times:
            return real(path, **how)
        if made_anew:
            path.touch()
        lost.append(real(aside / str(len(lost)), new=True))
        return lost[-1]

    monkeypatch.setattr(gate_slot, 'open_file', open_file)
    return lost


@pytest.mark.parametrize('made_anew', [False, True])
def test_a_slot_whose_file_was_deleted_before_it_was_locked_is_taken_again(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made_anew: bool
) -> None:
    lost = _lose_the_name(monkeypatch, 'slot', tmp_path / 'aside', times=1, made_anew=made_anew)
    with _Taker(home).turn() as got:
        assert (got.waited_s, got.advisories) == (0, ())
        assert _Taker(home, wait=0).waited() is None, 'two gates have the one slot'
    assert len(lost) == 1 and _all_closed(lost)


@pytest.mark.parametrize('kind', ['slot', 'wait'])
def test_a_file_that_never_keeps_its_name_costs_the_gate_its_slot_alone(
    home: Path, tmp_path: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """As on a file system that numbers its files anew each time: a fault, and not a wait."""
    with ExitStack() as first:
        if kind == 'wait':
            first.enter_context(_Taker(home).turn())
        lost = _lose_the_name(monkeypatch, kind, tmp_path / 'aside', times=1000)
        with _Taker(home, wait=1).turn() as got:
            _runs_without_a_slot(got, 'removed or replaced')
    assert clock.sleeps == []
    assert _all_closed(lost)


def test_a_file_that_cannot_be_removed_at_once_is_tried_again(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to delete a file another gate is looking at."""
    refused: list[Path] = []
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.startswith('run') and len(refused) < 2:
            refused.append(self)
            raise PermissionError(13, 'in use', str(self))
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, 'unlink', unlink)
    with _Taker(home).turn():
        pass
    assert len(refused) == 2
    assert _names(home) == ['slot-1.lock']


def test_a_gate_of_very_many_slots_has_a_place_in_the_queue_the_others_can_read(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    def none_free(folder: Path, *_args: object) -> None:
        seen.append(len(gate_slot._queue(folder)))

    monkeypatch.setattr(gate_slot, '_try_slots', none_free)
    assert _Taker(home, slots=10**9, wait=0).waited() is None
    assert seen == [0, 1]


def test_the_file_the_gates_of_a_check_look_for_is_tried_again(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = _refuse_to_open(monkeypatch, 'run', times=2, new=True)
    with _Taker(home).turn() as got:
        assert (got.waited_s, got.advisories) == (0, ())
        assert got.check_env[RUN_ENV] is not None
    assert len(refused) == 2


@pytest.mark.parametrize(('slots', 'waited'), [(1, 0), (0, None)])
def test_a_gate_that_cannot_make_that_file_says_what_it_costs(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch, slots: int, waited: float | None
) -> None:
    _refuse_to_open(monkeypatch, 'run', times=1000, new=True)
    taker = _Taker(home, slots=slots)
    with taker.turn() as got:
        assert got.waited_s == waited
        assert got.check_env == {RUN_ENV: None}
        [advisory] = got.advisories
    assert advisory.kind == 'slot'
    assert 'waits like any other' in advisory.message
    assert 'held by another program' in advisory.message
    assert taker.told == [f'gate slot: {advisory.message}']
    assert sum(clock.sleeps) == pytest.approx(gate_slot.OPEN_RETRY_SECONDS, abs=0.5)


def test_a_wait_that_passed_does_not_hide_that_the_file_cannot_be_made(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _Taker(home).turn():
        _refuse_to_open(monkeypatch, 'run', times=1000, new=True)
        with _Taker(home, wait=0).turn() as got:
            passed, cannot = got.advisories
    assert 'no slot came free' in passed.message
    assert 'waits like any other' in cannot.message


def test_an_unreadable_slot_file_says_another_gate_holds_it(home: Path, clock: LockClock) -> None:
    second = _Taker(home)
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn())
        (_folder(home) / 'slot-1.lock').write_bytes(b'\xff not json')
        clock.on_first_sleep = first.close
        with second.turn() as got:
            assert got.waited_s
    assert 'held by another gate' in second.told[0]


def test_the_holder_is_named_without_what_a_terminal_would_obey(
    home: Path, clock: LockClock
) -> None:
    second = _Taker(home)
    with ExitStack() as first:
        first.enter_context(_Taker(home).turn('red \x1b[31m'))
        clock.on_first_sleep = first.close
        assert second.waited()
    assert 'red ?[31m' in second.told[0]


def test_each_machine_and_system_has_a_folder_of_its_own(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A home on a network is one folder for every machine that mounts it."""
    with _Taker(home).turn():
        monkeypatch.setattr(gate_slot, 'machine_name', lambda: 'other/../machine')
        assert _Taker(home, wait=0).waited() == 0
        monkeypatch.setattr(sys, 'platform', 'another-system')
        assert _Taker(home, wait=0).waited() == 0
    names = sorted(folder.name for folder in (home / 'gate-slots').iterdir())
    assert len(names) == 3
    assert 'other_.._machine-another-system' in names


# --- the folder the accounts of a machine share ---------------------------------------------


def _shared(text: str | None = None) -> Path:
    """Make the folder of this test's machine, with *text* in its file when it is given."""
    folder = init_machine(os.environ).path
    if text is not None:
        (folder / 'machine.toml').write_text(text, encoding='utf-8')
    return folder


def _account(tmp_path: Path, name: str, **env: str) -> dict[str, str]:
    """What convoy is started with by another account of this machine: a home of its own."""
    home = tmp_path / name
    home.mkdir(exist_ok=True)
    return {**os.environ, 'CONVOY_HOME': str(home), **env}


def test_gates_of_two_accounts_wait_for_each_other_in_the_folder_of_the_machine(
    tmp_path: Path, clock: LockClock
) -> None:
    folder = _shared()
    one, other = _account(tmp_path, 'one'), _account(tmp_path, 'other')
    with ExitStack() as first:
        first.enter_context(machine_slots(one).turn('a', tmp_path))
        clock.on_first_sleep = first.close
        with machine_slots(other).turn('b', tmp_path) as got:
            assert got.waited_s
            assert got.advisories == ()
            assert str(got.check_env[RUN_ENV]).startswith(str(folder / 'slots'))
    assert [path.name for path in (folder / 'slots').iterdir()] == ['slot-1.lock']
    assert list((tmp_path / 'one').iterdir()) == list((tmp_path / 'other').iterdir()) == []


def test_without_the_folder_two_gates_of_one_account_wait_and_each_says_so(
    tmp_path: Path, clock: LockClock
) -> None:
    """And nothing is made for the others: that is an administrator's to do."""
    expected = machine_folder(os.environ)
    with ExitStack() as first:
        got = first.enter_context(machine_slots(os.environ).turn('a', tmp_path))
        assert 'has no folder for its slots' in got.advisories[0].message
        clock.on_first_sleep = first.close
        with machine_slots(os.environ).turn('b', tmp_path) as later:
            assert later.waited_s
            [advisory] = later.advisories
    assert (advisory.kind, str(expected) in advisory.message) == ('slot', True)
    assert 'convoy machine init' in advisory.message
    assert not expected.exists()


def test_a_folder_without_its_slots_counts_as_none(tmp_path: Path) -> None:
    folder = _shared('[gate]\nslots = 9\n')
    (folder / 'slots').rmdir()
    with machine_slots(os.environ).turn('a', tmp_path) as got:
        [advisory] = got.advisories
        assert 'has no folder for its slots' in advisory.message
        # Its file does not count either.
        with machine_slots({**os.environ, 'CONVOY_GATE_WAIT_SECONDS': '0'}).turn(
            'b', tmp_path
        ) as b:
            assert b.waited_s is None
    assert [path.name for path in folder.iterdir()] == ['machine.toml']


def test_a_gate_that_asks_for_no_slot_says_nothing_of_the_folder(tmp_path: Path) -> None:
    with machine_slots({**os.environ, 'CONVOY_GATE_SLOTS': '0'}).turn('a', tmp_path) as got:
        assert (got.waited_s, got.advisories) == (None, ())
        inside = {**os.environ, RUN_ENV: str(got.check_env[RUN_ENV])}
        with machine_slots(inside).turn('b', tmp_path) as inner:
            assert inner.advisories == ()


def test_the_file_of_the_machine_is_read_whole_in_place_of_the_accounts(
    tmp_path: Path, clock: LockClock
) -> None:
    """Not key by key: the account's wait is not used, nor is what is wrong in its file told."""
    env = _account(tmp_path, 'one')
    (tmp_path / 'one' / 'machine.toml').write_text(
        '[gate]\nslots = 0\nwait_seconds = 1\ncolour = 2\n', encoding='utf-8'
    )
    folder = _shared('[gate]\nslots = "many"\nhook_waits_for_slot = false\n')
    with ExitStack() as first:
        got = first.enter_context(machine_slots(env).turn('a', tmp_path))
        assert got.waited_s == 0, 'a wrong value gives the default, and that is one slot'
        [advisory] = got.advisories
        assert str(folder / 'machine.toml') in advisory.message and 'slots' in advisory.message
        clock.on_first_sleep = lambda: setattr(clock, 'now', clock.now + 100) or first.close()
        with machine_slots(env).turn('b', tmp_path) as later:
            assert later.waited_s is not None and later.waited_s > 100
    # A variable wins over it.
    both = {**env, 'CONVOY_GATE_SLOTS': '2'}
    with machine_slots(both).turn('a', tmp_path), machine_slots(both).turn('b', tmp_path) as got:
        assert got.waited_s == 0


def test_a_machine_without_a_file_has_the_defaults_and_not_the_accounts(tmp_path: Path) -> None:
    env = _account(tmp_path, 'one')
    (tmp_path / 'one' / 'machine.toml').write_text('[gate]\nslots = 0\n', encoding='utf-8')
    (_shared() / 'machine.toml').unlink()
    with machine_slots(env).turn('a', tmp_path) as got:
        assert (got.waited_s, got.advisories) == (0, ())


def test_a_gate_of_the_hook_takes_no_slot_where_the_machine_says_so(tmp_path: Path) -> None:
    _shared('[gate]\nhook_waits_for_slot = false\n')
    with machine_slots(os.environ).turn('a', tmp_path) as gate:
        assert (gate.waited_s, gate.advisories) == (0, ())
        with machine_slots(os.environ, hook=True).turn('b', tmp_path, only_with_a_slot=True) as got:
            assert got.waited_s is None
            [advisory] = got.advisories
            assert advisory.kind == 'slot' and 'hook_waits_for_slot' in advisory.message
            assert got.check_env[RUN_ENV] is not None


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no umask; the folder decides')
def test_every_file_of_the_shared_queue_is_open_to_every_account(tmp_path: Path) -> None:
    """Whatever the umask of the account that made it takes away."""
    slots = _shared() / 'slots'
    old = os.umask(0o077)
    try:
        with machine_slots(os.environ).turn('a', tmp_path):
            waiting = machine_slots({**os.environ, 'CONVOY_GATE_WAIT_SECONDS': '1'})
            modes: dict[str, int] = {}

            def look() -> None:
                while len(modes) < 3:
                    for path in slots.iterdir():
                        with contextlib.suppress(FileNotFoundError):
                            kind = path.name.partition('-')[0]
                            modes[kind] = path.stat().st_mode & 0o777
                    time.sleep(0.01)

            watcher = threading.Thread(target=look, daemon=True)
            watcher.start()
            with waiting.turn('b', tmp_path):
                watcher.join(HANG_GUARD_SECONDS)
    finally:
        os.umask(old)
    assert modes == {'slot': 0o666, 'wait': 0o666, 'run': 0o666}


def test_a_caller_that_needs_a_slot_runs_nothing_when_the_wait_ends(
    home: Path, clock: LockClock
) -> None:
    with _Taker(home).turn():
        taker = _Taker(home, wait=3)
        slots = GateSlots(home, SlotSettings(1, 3), alone='alone', tell=taker.told.append)
        with (
            pytest.raises(NoSlotError, match=r'waited 3\.0 s and no slot came free') as ended,
            slots.turn('b', home, only_with_a_slot=True),
        ):
            pytest.fail('it was given a turn')
        assert [advisory.message for advisory in ended.value.advisories] == ['alone']
        assert _names(home, 'wait') == [], 'it still stands in the queue'
    assert clock.now == pytest.approx(3)


def test_a_slot_whose_file_cannot_be_opened_is_a_fault_also_under_a_short_wait(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody is known to hold it, so a caller that needs a slot is not turned away."""
    _refuse_to_open(monkeypatch, 'slot', times=100)
    slots = GateSlots(home, SlotSettings(1, 0))
    with slots.turn('a', home, only_with_a_slot=True) as got:
        _runs_without_a_slot(got, 'no slot can be managed')


# --- a gate inside another ------------------------------------------------------------------


@pytest.mark.parametrize('slots', [1, 0])
def test_a_gate_inside_another_takes_no_slot_and_does_not_wait(
    home: Path, clock: LockClock, slots: int
) -> None:
    with _Taker(home, slots=slots).turn() as outer:
        run = outer.check_env[RUN_ENV]
        assert run is not None
        inner_taker = _Taker(home, run=run)
        with inner_taker.turn() as inner:
            assert (inner.waited_s, inner.advisories) == (None, ())
            deeper = inner.check_env[RUN_ENV]
            assert deeper not in (None, run)
            assert _Taker(home, run=str(deeper)).waited() is None
    assert inner_taker.told == []
    assert clock.sleeps == []


def test_the_outer_gate_may_have_another_home(home: Path, tmp_path: Path) -> None:
    """Else a gate two levels down would wait for the slot its outermost gate holds."""
    with _Taker(home).turn(), _Taker(tmp_path / 'other').turn() as middle:
        assert _Taker(home, wait=0, run=str(middle.check_env[RUN_ENV])).waited() is None
        with _Taker(home, wait=0, run=str(middle.check_env[RUN_ENV])).turn() as inner:
            assert inner.advisories == ()


def test_a_run_that_ended_or_was_made_up_is_ignored(home: Path, tmp_path: Path) -> None:
    with _Taker(home).turn() as ended:
        copied = str(ended.check_env[RUN_ENV])
    unlocked = tmp_path / Path(copied).name
    unlocked.touch()
    with _Taker(home).turn():
        slot = str(_folder(home) / 'slot-1.lock')
        for value in (copied, str(unlocked), slot, Path(copied).name, 'yes', '\0', str(tmp_path)):
            with _Taker(home, wait=0, run=value).turn() as got:
                assert [advisory.kind for advisory in got.advisories] == ['slot'], value


@pytest.mark.parametrize('code', [errno.ENOENT, errno.ESTALE])
def test_an_outer_gate_that_ends_while_its_file_is_looked_at_is_no_outer_gate(
    home: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    with _Taker(home).turn() as outer:
        run = str(outer.check_env[RUN_ENV])
        failed = _fail_once_open(monkeypatch, Path(run), 'lock', code)
        with _Taker(home, wait=0, run=run).turn() as got:
            _runs_without_a_slot(got, 'no slot came free')
        assert _all_closed(failed)


def test_the_file_of_the_outer_gate_is_tried_again(
    home: Path, clock: LockClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _Taker(home).turn() as outer:
        refused = _refuse_to_open(monkeypatch, 'run', times=2)
        inner = _Taker(home, wait=0, run=str(outer.check_env[RUN_ENV]))
        with inner.turn() as got:
            assert (got.waited_s, got.advisories) == (None, ())
    assert len(refused) == 2


def test_an_inner_gate_that_can_make_no_file_passes_the_outer_one_on(
    home: Path, tmp_path: Path
) -> None:
    unusable = tmp_path / 'file'
    unusable.touch()
    with _Taker(home).turn() as outer:
        run = outer.check_env[RUN_ENV]
        with _Taker(unusable, run=str(run)).turn() as inner:
            assert inner.check_env == {RUN_ENV: run}
            assert inner.advisories == ()


# --- the settings ---------------------------------------------------------------------------


def _machine(home: Path, text: str) -> Path:
    home.mkdir(exist_ok=True)
    path = home / 'machine.toml'
    path.write_text(text, encoding='utf-8')
    return path


@pytest.mark.parametrize('value', ['1', '0', '"false"', '[]', '""'])
def test_a_wrong_value_for_the_hook_counts_as_absent_and_is_told(home: Path, value: str) -> None:
    path = _machine(home, f'[gate]\nhook_waits_for_slot = {value}\n')
    settings = read_settings(home, {})
    assert settings.hook_waits_for_slot is True
    [advisory] = settings.advisories
    assert advisory.kind == 'slot'
    assert str(path) in advisory.message and 'hook_waits_for_slot' in advisory.message


def test_the_file_says_whether_the_hook_waits(home: Path) -> None:
    _machine(home, '[gate]\nhook_waits_for_slot = false\n')
    assert read_settings(home, {}) == SlotSettings(hook_waits_for_slot=False)
    _machine(home, '[gate]\nhook_waits_for_slot = true\n')
    assert read_settings(home, {}) == SlotSettings()


def test_without_file_and_variables_one_gate_runs_and_the_others_wait(home: Path) -> None:
    assert read_settings(home, {}) == SlotSettings(slots=1, wait_seconds=None)
    assert read_settings(None, {}) == SlotSettings()


def test_the_file_sets_both_and_a_variable_wins_over_it(home: Path) -> None:
    _machine(home, '[gate]\nslots = 3\nwait_seconds = 600\n')
    assert read_settings(home, {}) == SlotSettings(3, 600)
    assert read_settings(home, {'CONVOY_GATE_SLOTS': '2'}) == SlotSettings(2, 600)
    assert read_settings(home, {'CONVOY_GATE_WAIT_SECONDS': '0'}) == SlotSettings(3, 0)
    empty = {'CONVOY_GATE_SLOTS': '', 'CONVOY_GATE_WAIT_SECONDS': ''}
    assert read_settings(home, empty) == SlotSettings(3, 600)


@pytest.mark.parametrize('name', ['CONVOY_GATE_SLOTS', 'CONVOY_GATE_WAIT_SECONDS'])
@pytest.mark.parametrize('value', ['two', '-1', '1.5', ' ', '1 ', '٣', '9' * 5000])
def test_a_wrong_value_in_a_variable_is_refused(home: Path, name: str, value: str) -> None:
    with pytest.raises(SlotSettingError, match=name):
        read_settings(home, {name: value})


def test_the_file_may_carry_the_schema_stamp(home: Path) -> None:
    _machine(home, 'convoy_schema = 1\n[gate]\nslots = 3\n')
    assert read_settings(home, {}) == SlotSettings(3)


@pytest.mark.parametrize('value', ['0', '99', 'true', '"1"'])
def test_a_wrong_stamp_in_the_file_is_told_and_refuses_nothing(home: Path, value: str) -> None:
    path = _machine(home, f'convoy_schema = {value}\n[gate]\nslots = 3\n')
    settings = read_settings(home, {})
    assert settings.slots == 3
    [advisory] = settings.advisories
    assert str(path) in advisory.message and 'convoy_schema' in advisory.message


@pytest.mark.parametrize('value', ['-1', '1.0', 'true', '"2"', '[]'])
@pytest.mark.parametrize('key', ['slots', 'wait_seconds'])
def test_a_wrong_value_in_the_file_counts_as_absent_and_is_told(
    home: Path, key: str, value: str
) -> None:
    other = {'slots': 'wait_seconds', 'wait_seconds': 'slots'}[key]
    path = _machine(home, f'[gate]\n{key} = {value}\n{other} = 7\n')
    settings = read_settings(home, {})
    assert (settings.slots, settings.wait_seconds) == ((1, 7) if key == 'slots' else (7, None))
    [advisory] = settings.advisories
    assert advisory.kind == 'slot'
    assert str(path) in advisory.message and key in advisory.message


@pytest.mark.parametrize('content', [b'[gate', b'\xff\xfe', b'[gate]\nslots = 1\nslots = 2\n'])
def test_a_file_that_is_no_toml_counts_as_absent_and_is_told(home: Path, content: bytes) -> None:
    path = _machine(home, '')
    path.write_bytes(content)
    settings = read_settings(home, {})
    assert (settings.slots, settings.wait_seconds) == (1, None)
    [advisory] = settings.advisories
    assert advisory.kind == 'slot' and str(path) in advisory.message


def test_a_file_that_cannot_be_opened_counts_as_absent_and_is_told(home: Path) -> None:
    (home / 'machine.toml').mkdir(parents=True)
    [advisory] = read_settings(home, {}).advisories
    assert advisory.kind == 'slot' and str(home / 'machine.toml') in advisory.message


def test_a_gate_that_is_no_table_counts_as_absent_and_is_told(home: Path) -> None:
    _machine(home, 'gate = 2\n')
    settings = read_settings(home, {})
    assert (settings.slots, [a.kind for a in settings.advisories]) == (1, ['slot'])


def test_a_key_of_the_file_convoy_does_not_read_is_told(home: Path) -> None:
    path = _machine(home, 'colour = 1\n[gate]\nslot = 2\nslots = 2\n')
    settings = read_settings(home, {})
    assert settings.slots == 2
    top, inside = settings.advisories
    assert {top.kind, inside.kind} == {'spec'}
    assert "'colour'" in top.message and str(path) in top.message
    assert "'slot'" in inside.message and str(path) in inside.message
    assert "did you mean 'slots'?" in inside.message


def test_the_file_is_read_also_when_the_variables_set_both(home: Path) -> None:
    _machine(home, '[gate]\nslots = "many"\n')
    both = {'CONVOY_GATE_SLOTS': '2', 'CONVOY_GATE_WAIT_SECONDS': '1'}
    settings = read_settings(home, both)
    assert (settings.slots, settings.wait_seconds) == (2, 1)
    assert len(settings.advisories) == 1


def test_what_is_wrong_with_the_file_is_told_and_goes_with_the_turn(home: Path) -> None:
    _machine(home, '[gate]\nslots = "many"\n')
    told: list[str] = []
    with GateSlots(home, read_settings(home, {}), tell=told.append).turn('s', home) as got:
        [advisory] = got.advisories
    assert told == [f'gate slot: {advisory.message}']


# --- the gate and its turn ------------------------------------------------------------------


def _print_the_variable(tmp_path: Path, name: str) -> str:
    script = tmp_path / 'env.py'
    script.write_text(
        'import json, os\n'
        f'print(json.dumps({{k: v for k, v in os.environ.items() if k.upper() == {name!r}}}))\n',
        encoding='utf-8',
    )
    return f'"{sys.executable}" "{script}"'


def _seen_by_a_check(
    tmp_path: Path, value: str | None, check_env: Mapping[str, str]
) -> dict[str, str]:
    """The variable as a check of a gate sees it, whose turn sets it to *value*."""

    @contextmanager
    def turn(series_id: str, workspace: Path) -> Iterator[Turn]:
        yield Turn(check_env={RUN_ENV: value})

    command = _print_the_variable(tmp_path, RUN_ENV)
    check = Check('env', command, blocking=True, env=CheckEnv(check_env))
    outcome = run_gate(GateSpec('s', (check,), 60), tmp_path, turn=turn)
    (result,) = outcome.verdict.results
    return json.loads(result.output_tail.removeprefix('stdout:\n'))


def test_the_variable_is_set_last(tmp_path: Path) -> None:
    """Over the file's own, in whatever case Windows would read as the same name."""
    assert _seen_by_a_check(tmp_path, 'mine', {}) == {RUN_ENV: 'mine'}
    assert _seen_by_a_check(tmp_path, 'mine', {RUN_ENV: 'theirs'}) == {RUN_ENV: 'mine'}
    seen = _seen_by_a_check(tmp_path, 'mine', {RUN_ENV.lower(): 'theirs'})
    assert seen[RUN_ENV] == 'mine'
    assert len(seen) == (1 if os.name == 'nt' else 2)


def test_a_gate_without_a_file_of_its_own_takes_a_stale_variable_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RUN_ENV, 'stale')
    assert _seen_by_a_check(tmp_path, None, {}) == {}


def test_a_refused_gate_takes_no_turn(tmp_path: Path) -> None:
    def turn(series_id: str, workspace: Path) -> Any:
        pytest.fail('a gate that is refused waited for a slot')

    spec = GateSpec('s', (Check('a', 'exit 0', blocking=True),), 60)
    with pytest.raises(ValueError, match='nope'):
        run_gate(spec, tmp_path, ('nope',), turn=turn)


def test_the_tree_is_looked_at_after_the_wait(tmp_path: Path) -> None:
    """The gate judges what is there when its checks run, and names that commit."""
    work = tmp_path / 'work'
    work.mkdir()

    def git(*args: str) -> str:
        identity = ('-c', 'user.name=t', '-c', 'user.email=t@example.com')
        command = ['git', *identity, '-c', 'commit.gpgsign=false', *args]
        done = subprocess.run(command, cwd=work, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    git('init', '-q')
    (work / 'file').write_text('before', encoding='utf-8')
    git('add', '-A')
    git('commit', '-q', '-m', 'before the wait')
    (work / 'file').write_text('after', encoding='utf-8')

    @contextmanager
    def turn(series_id: str, workspace: Path) -> Iterator[Turn]:
        git('commit', '-q', '-a', '-m', 'during the wait')
        yield Turn(waited_s=1)

    spec = GateSpec('s', (Check('a', f'"{sys.executable}" -c "pass"', blocking=True),), 60)
    outcome = run_gate(spec, work, tree_facts=True, turn=turn)
    assert outcome.head == git('rev-parse', 'HEAD')
    assert outcome.tree == git('rev-parse', 'HEAD^{tree}')
    assert outcome.clean is True


def test_a_gate_interrupted_while_it_waits_ends_as_one_interrupted_during_its_checks(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file, marker = _touching_gate(tmp_path)

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    def gate() -> Any:
        return CliRunner().invoke(app, ['gate', str(file), '-w', str(tmp_path)])

    with monkeypatch.context() as patch:
        patch.setattr('convoy.interface.gate_runner.run_with_timeout', interrupt)
        during_its_checks = gate()
    with machine_slots({**os.environ, 'CONVOY_HOME': str(home)}).turn('another', tmp_path):
        with monkeypatch.context() as patch:
            patch.setenv('CONVOY_HOME', str(home))
            patch.setattr('convoy.interface.gate_slot.time.sleep', interrupt)
            while_it_waits = gate()
        assert _names(home, 'wait') == []
    assert 'waiting for a slot' in while_it_waits.output
    assert 'waiting for a slot' not in during_its_checks.output
    assert while_it_waits.exit_code == during_its_checks.exit_code != EXIT_OK
    assert not marker.exists()


# --- a tool call that waits -----------------------------------------------------------------


def _touching_gate(tmp_path: Path) -> tuple[Path, Path]:
    """A gate file whose one check leaves a file, and that file."""
    marker, script, file = tmp_path / 'ran', tmp_path / 'touch.py', tmp_path / 'gate.toml'
    script.write_text(f'open({str(marker)!r}, "w").close()\n', encoding='utf-8')
    file.write_text(
        "[series]\nid = 'call'\n\n[[checks]]\nname = 'touch'\nblocking = true\n"
        f'run = \'"{sys.executable}" "{script}"\'\n',
        encoding='utf-8',
    )
    return file, marker


def _waiting_in_line() -> list[str]:
    return _names(Path(os.environ['CONVOY_HOME']), 'wait')


async def _until(happened: Callable[[], object]) -> None:
    guard = time.monotonic() + HANG_GUARD_SECONDS
    while not happened():
        assert time.monotonic() < guard, 'it never happened'
        await asyncio.sleep(0.02)


def test_a_call_cancelled_while_it_waits_leaves_the_queue_and_runs_no_check(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its folder was made before the wait, and stays with nothing recorded in it."""
    file, marker = _touching_gate(tmp_path)
    logs = tmp_path_factory.mktemp('logs')

    async def drive() -> None:
        call = asyncio.create_task(srv.convoy_gate(str(tmp_path), str(file), log_dir=str(logs)))
        await _until(_waiting_in_line)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await _until(lambda: not _waiting_in_line())

    # The slot stays taken, so only the cancelled call can have emptied the queue.
    with machine_slots(os.environ).turn('another', tmp_path):
        asyncio.run(drive())
    assert not marker.exists()
    assert sorted(path.name for path in logs.rglob('*')) == ['checks', 'results.jsonl']
    assert (logs / 'results.jsonl').read_bytes() == b''
    assert 'gate slot' not in capsys.readouterr().err


def test_a_call_cancelled_once_its_checks_run_goes_to_its_end(tmp_path: Path) -> None:
    machine = _Machine(tmp_path)

    async def drive() -> None:
        call = asyncio.create_task(srv.convoy_gate(str(tmp_path / 'work'), str(machine.file('a'))))
        await _until((tmp_path / 'began-a').exists)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        machine.go('a')

    try:
        asyncio.run(drive())  # returns once the thread of the gate has ended
    finally:
        machine.go('a')
    assert machine.log() == ['a begin', 'a end']


def test_a_call_that_waited_says_so_in_its_answer_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    file, marker = _touching_gate(tmp_path)
    real_pause = GateSlots._pause
    waits = threading.Event()

    def pause(self: GateSlots, seconds: float) -> None:
        waits.set()
        real_pause(self, seconds)

    monkeypatch.setattr(GateSlots, '_pause', pause)

    async def drive() -> dict[str, Any]:
        with ExitStack() as other:
            other.enter_context(machine_slots(os.environ).turn('another', tmp_path))
            call = asyncio.create_task(srv.convoy_gate(str(tmp_path), str(file)))
            # Standing in line is not enough: it has to have found the slot taken, or it takes
            # the one this frees without having waited.
            await _until(waits.is_set)
            other.close()
            return await call

    answer = asyncio.run(drive())
    assert answer['waited_s'] > 0
    assert marker.exists()
    assert 'gate slot' not in capsys.readouterr().err


@pytest.mark.parametrize('how', ['cancelled', 'input closed'])
def test_a_server_whose_client_left_runs_no_check(tmp_path: Path, how: str) -> None:
    """Over the real transport: the client cancels its call, or goes away altogether."""
    file, marker = _touching_gate(tmp_path)
    server = subprocess.Popen(
        [sys.executable, '-m', 'convoy.interface.mcp'],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert server.stdin is not None

    def send(**message: Any) -> None:
        assert server.stdin is not None
        server.stdin.write(json.dumps({'jsonrpc': '2.0', **message}).encode() + b'\n')
        server.stdin.flush()

    client = {'name': 'test', 'version': '1'}
    hello = {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': client}
    arguments = {'workspace': str(tmp_path), 'series_file': str(file)}
    try:
        with machine_slots(os.environ).turn('another', tmp_path):
            send(id=1, method='initialize', params=hello)
            send(method='notifications/initialized')
            send(id=2, method='tools/call', params={'name': 'convoy_gate', 'arguments': arguments})
            asyncio.run(_until(_waiting_in_line))
            if how == 'cancelled':
                send(method='notifications/cancelled', params={'requestId': 2})
                asyncio.run(_until(lambda: not _waiting_in_line()))
            _, stderr = server.communicate(timeout=HANG_GUARD_SECONDS)
            # It ended by itself, while the slot was still taken.
            assert server.returncode == 0, stderr
            assert _waiting_in_line() == []
    finally:
        server.kill()
        server.communicate()
    assert not marker.exists()
    assert b'gate slot' not in stderr


# --- gates in processes of their own --------------------------------------------------------

# Writes ``<name> begin`` to the log, waits for the file ``go-<name>``, writes ``<name> end``.
_STEP = f"""\
import sys, time
from pathlib import Path
name, root = sys.argv[1], Path(sys.argv[2])
def note(what):
    with (root / 'log').open('a') as log:
        log.write(f'{{name}} {{what}}\\n')
note('begin')
(root / f'began-{{name}}').touch()
guard = time.monotonic() + {HANG_GUARD_SECONDS}
while not (root / f'go-{{name}}').exists():
    if time.monotonic() > guard:
        sys.exit('nobody let the check go')
    time.sleep(0.02)
note('end')
"""


# ``convoy gate`` that leaves its process id behind: the one ``Popen`` knows may be a launcher's.
_GATE = """\
import os, sys
from pathlib import Path
from convoy.interface.cli import main
Path(sys.argv.pop(1)).write_text(str(os.getpid()), encoding='utf-8')
main()
"""


@dataclass
class _Machine:
    """Runs gates whose check ends when the test says so, and ends them all at the end."""

    root: Path
    gates: list[subprocess.Popen[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        (self.root / 'work').mkdir()
        (self.root / 'step.py').write_text(_STEP, encoding='utf-8')

    def file(self, name: str, run: str | None = None, extra: str = '') -> Path:
        path = self.root / f'{name}.toml'
        run = run or f'"{sys.executable}" "{self.root / "step.py"}" {name} "{self.root}"'
        path.write_text(
            f"[series]\nid = '{name}'\n\n[[checks]]\nname = 'step'\nrun = '''{run}'''\n"
            f'blocking = true\n{extra}\n',
            encoding='utf-8',
        )
        return path

    def start(self, file: Path, **env: str) -> subprocess.Popen[str]:
        # Its stderr goes to a file, so that a test can read it while the gate runs.
        with (self.root / f'{file.stem}.err').open('w', encoding='utf-8') as stderr:
            gate = subprocess.Popen(
                [sys.executable, '-c', _GATE, str(self.root / f'{file.stem}.pid')]
                + ['gate', str(file), '--json', '--workspace', str(self.root / 'work')],
                env={**os.environ, **env},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                encoding='utf-8',
            )
        self.gates.append(gate)
        return gate

    def said(self, name: str) -> str:
        return (self.root / f'{name}.err').read_text(encoding='utf-8')

    def until_waiting(self, name: str) -> None:
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while (words := 'waiting for a slot') not in self.said(name):
            assert not (self.root / f'began-{name}').exists(), f'{name} did not wait'
            assert time.monotonic() < guard, f'{name} never said {words!r}: {self.said(name)}'
            time.sleep(0.02)

    def began(self, name: str, gate: subprocess.Popen[str]) -> None:
        wait_for_file(self.root / f'began-{name}', gate)  # ty: ignore

    def go(self, *names: str) -> None:
        for name in names:
            (self.root / f'go-{name}').touch()

    def log(self) -> list[str]:
        return (self.root / 'log').read_text(encoding='utf-8').splitlines()

    def end(self) -> None:
        for gate in self.gates:
            gate.kill()
            with contextlib.suppress(ValueError):
                gate.communicate()


def _envelope(gate: subprocess.Popen[str]) -> dict[str, Any]:
    stdout, _ = gate.communicate(timeout=HANG_GUARD_SECONDS)
    return json.loads(stdout)


def _advisories(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Those of an envelope but for what the machine is the cause of.

    That is ``shell``, which tells of its ``bash``, and that it has no folder for its slots.
    """
    return [
        item
        for item in envelope['advisories']
        if item['kind'] != 'shell' and 'convoy machine init' not in item['message']
    ]


@pytest.fixture
def machine(tmp_path: Path) -> Iterator[_Machine]:
    gates = _Machine(tmp_path)
    try:
        yield gates
    finally:
        gates.go('a', 'b', 'c')  # a check whose gate was killed ends by itself
        gates.end()


def test_three_gates_run_one_after_the_other_in_the_order_they_came(machine: _Machine) -> None:
    first = machine.start(machine.file('a', extra='timeout_seconds = 100'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.until_waiting('b')
    third = machine.start(machine.file('c'))
    machine.until_waiting('c')
    assert machine.log() == ['a begin']
    machine.go('a', 'b', 'c')
    envelopes = [_envelope(gate) for gate in (first, second, third)]
    assert machine.log() == [f'{name} {what}' for name in 'abc' for what in ('begin', 'end')]
    assert envelopes[0]['waited_s'] == 0
    assert envelopes[1]['waited_s'] > 0 and envelopes[2]['waited_s'] > 0
    assert [envelope['exit_code'] for envelope in envelopes] == [EXIT_OK] * 3
    holder = (machine.root / 'a.pid').read_text(encoding='utf-8')
    for name in 'bc':
        assert f'process {holder} on ' in machine.said(name)
    # The record's folder is named before the wait, and the wait is no part of the gate's time.
    said = machine.said('b')
    assert said.index('gate record:') < said.index('waiting for a slot') < said.index('waited ')
    assert envelopes[0]['finished_at'] <= envelopes[1]['started_at']


def test_a_killed_gate_frees_its_slot_while_its_check_still_runs(machine: _Machine) -> None:
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.until_waiting('b')
    first.kill()
    machine.began('b', second)
    assert machine.log() == ['a begin', 'b begin']
    machine.go('b')
    assert _envelope(second)['waited_s'] > 0


def test_gates_of_two_accounts_take_turns_and_no_check_is_killed_for_the_wait(
    machine: _Machine, tmp_path: Path
) -> None:
    """Each in a process and a home of its own; the second waits for longer than its limit."""
    _shared('[gate]\nslots = 1\n')
    first = machine.start(machine.file('a'), CONVOY_HOME=str(tmp_path / 'one'))
    machine.began('a', first)
    limited = machine.file('b', extra='timeout_seconds = 20')
    began = time.monotonic()
    second = machine.start(limited, CONVOY_HOME=str(tmp_path / 'other'))
    machine.until_waiting('b')
    while time.monotonic() - began < 22:
        time.sleep(0.1)
    first.kill()
    machine.began('b', second)
    machine.go('b')
    envelope = _envelope(second)
    assert (envelope['ok'], envelope['checks'][0]['killed_by']) == (True, None)
    assert envelope['waited_s'] > 15
    assert envelope['checks'][0]['duration_s'] < 20
    assert [item for item in envelope['advisories'] if item['kind'] == 'slot'] == []


def test_without_a_folder_of_the_machine_gates_take_turns_and_each_verdict_says_so(
    machine: _Machine, tmp_path: Path
) -> None:
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.until_waiting('b')
    machine.go('a', 'b')
    envelopes = [_envelope(first), _envelope(second)]
    assert [envelope['ok'] for envelope in envelopes] == [True, True]
    assert envelopes[0]['waited_s'] == 0 and envelopes[1]['waited_s'] > 0
    envelopes.append(asyncio.run(srv.convoy_gate(str(tmp_path / 'work'), str(tmp_path / 'a.toml'))))
    for envelope in envelopes:
        told = [item['message'] for item in envelope['advisories'] if item['kind'] == 'slot']
        assert ['convoy machine init' in message for message in told] == [True]
    assert not machine_folder(os.environ).exists()


def test_a_killed_waiting_gate_holds_nobody_back(machine: _Machine) -> None:
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.until_waiting('b')
    third = machine.start(machine.file('c'))
    machine.until_waiting('c')
    second.kill()
    machine.go('a', 'c')
    assert _envelope(third)['ok'] is True
    assert machine.log() == ['a begin', 'a end', 'c begin', 'c end']


def _suspend(pid: int, *, on: bool) -> None:
    """Stop a process where it is, as Ctrl-Z in a shell does, or let it go on."""
    if os.name != 'nt':
        os.kill(pid, signal.SIGSTOP if on else signal.SIGCONT)
        return
    import ctypes

    kernel, ntdll = ctypes.WinDLL('kernel32'), ctypes.WinDLL('ntdll')
    kernel.OpenProcess.restype = ctypes.c_void_p
    process = ctypes.c_void_p(kernel.OpenProcess(0x0800, False, pid))  # PROCESS_SUSPEND_RESUME
    assert process, f'process {pid} cannot be opened'
    status = (ntdll.NtSuspendProcess if on else ntdll.NtResumeProcess)(process)
    kernel.CloseHandle(process)
    assert status == 0


def test_a_suspended_waiting_gate_holds_nobody_back_and_ends_once_it_goes_on(
    machine: _Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.until_waiting('b')
    pid = int((machine.root / 'b.pid').read_text(encoding='utf-8'))
    # For the gate of this process alone, which would else wait half a minute.
    monkeypatch.setattr(gate_slot, 'SUSPENDED_AFTER_SECONDS', 1.0)
    _suspend(pid, on=True)
    try:
        machine.go('a')
        assert _envelope(first)['ok'] is True
        # The limit only ends a failure; a gate that is not held back waits about a second.
        later = machine_slots(os.environ).turn('later', machine.root, longest=30)
        with later as got:
            assert got.waited_s is not None, 'the suspended gate held it back'
            assert machine.log() == ['a begin', 'a end']
    finally:
        _suspend(pid, on=False)
    machine.go('b')
    assert _envelope(second)['waited_s'] > 0


@pytest.mark.parametrize('slots', ['1', '0'])
def test_a_gate_started_by_a_check_ends_without_waiting(machine: _Machine, slots: str) -> None:
    inner = machine.file('inner', run=f'"{sys.executable}" -c "pass"')
    command = f'"{sys.executable}" -m convoy gate "{inner}" --json -w "{machine.root / "work"}"'
    # The inner gate asks for one slot whatever the outer one was started with.
    extra = "timeout_seconds = 100\nenv = { CONVOY_GATE_SLOTS = '1' }"
    outer = _envelope(machine.start(machine.file('a', command, extra), CONVOY_GATE_SLOTS=slots))
    assert outer['waited_s'] == (0 if slots == '1' else None)
    (check,) = outer['checks']
    assert check['passed'] is True, check['detail']
    assert check['env_names'] == ['CONVOY_GATE_SLOTS']
    log = Path(check['output_path']).read_text(encoding='utf-8').splitlines()
    told = json.loads(log[1])
    assert (told['ok'], told['waited_s'], _advisories(told)) == (True, None, [])


def test_a_gate_inside_one_that_got_no_slot_does_not_wait_either(machine: _Machine) -> None:
    inner = machine.file('inner', run=f'"{sys.executable}" -c "pass"')
    command = f'"{sys.executable}" -m convoy gate "{inner}" --json -w "{machine.root / "work"}"'
    # The outer gate gives up at once; the inner one, were it to wait, would do so for ever.
    extra = "timeout_seconds = 100\nenv = { CONVOY_GATE_WAIT_SECONDS = '' }"
    with machine_slots(os.environ).turn('another', machine.root):
        gate = machine.start(machine.file('a', command, extra), CONVOY_GATE_WAIT_SECONDS='0')
        outer = _envelope(gate)
    assert [item['kind'] for item in _advisories(outer)] == ['slot']
    assert (outer['waited_s'], outer['checks'][0]['detail']) == (None, '')


def test_a_check_ends_at_its_own_limit_and_not_at_the_files(machine: _Machine) -> None:
    file = machine.file('a', extra='timeout_seconds = 2\n[governance]\ntimeout_seconds = 60')
    envelope = _envelope(machine.start(file))
    (check,) = envelope['checks']
    assert (check['timed_out'], check['timeout_seconds'], check['passed']) == (True, 2, False)
    assert check['detail'].startswith('timed out after 2s')
    assert 2 <= check['duration_s'] < 60


def test_a_gate_whose_wait_passes_runs_beside_the_holder_and_says_so(machine: _Machine) -> None:
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'), CONVOY_GATE_WAIT_SECONDS='1')
    machine.began('b', second)
    machine.go('b')
    envelope = _envelope(second)
    assert first.poll() is None
    assert (envelope['ok'], envelope['waited_s']) == (True, None)
    [advisory] = _advisories(envelope)
    assert advisory['kind'] == 'slot'
    assert advisory['message'] in machine.said('b')


def test_the_machines_file_lets_two_gates_run_and_the_variable_wins(machine: _Machine) -> None:
    home = Path(os.environ['CONVOY_HOME'])
    _machine(home, '[gate]\nslots = 2\nwait_seconds = "long"\n')
    first = machine.start(machine.file('a'))
    machine.began('a', first)
    second = machine.start(machine.file('b'))
    machine.began('b', second)
    third = machine.start(machine.file('c'), CONVOY_GATE_SLOTS='1')
    machine.until_waiting('c')
    machine.go('a', 'b', 'c')
    envelopes = [_envelope(gate) for gate in (first, second, third)]
    assert [envelope['exit_code'] for envelope in envelopes] == [EXIT_OK] * 3
    assert [envelope['waited_s'] for envelope in envelopes[:2]] == [0, 0]
    # A wrong value beside the right one is told, and refuses nothing.
    for envelope in envelopes:
        [advisory] = _advisories(envelope)
        assert 'wait_seconds' in advisory['message']
    assert 'wait_seconds' in machine.said('a')


def test_a_wrong_variable_is_a_usage_refusal_before_any_check(machine: _Machine) -> None:
    gate = machine.start(machine.file('a'), CONVOY_GATE_SLOTS='two')
    envelope = _envelope(gate)
    assert gate.returncode == envelope['exit_code'] == EXIT_USAGE
    assert (envelope['error_kind'], envelope['log_dir']) == ('spec', None)
    assert 'CONVOY_GATE_SLOTS' in envelope['error']
    assert not (machine.root / 'log').exists()


def test_an_unusable_home_changes_no_exit_code(machine: _Machine, tmp_path: Path) -> None:
    unusable = tmp_path / 'a-file'
    unusable.touch()
    red = machine.file('a', run=f'"{sys.executable}" -c "raise SystemExit(1)"')
    gate = machine.start(red, CONVOY_HOME=str(unusable))
    envelope = _envelope(gate)
    assert gate.returncode == EXIT_BLOCKED
    assert envelope['waited_s'] is None
    assert [item['kind'] for item in _advisories(envelope)] == ['record', 'slot']


# Takes turns and says of each whether more gates were inside than there are slots, by files of
# its own that only one can make. Arguments: home, slots, the least number of turns, the file that
# lets it stop after them, the folder for those files ('' for one that is only there to be killed).
_TURNS = """\
import itertools, json, os, sys, time
from pathlib import Path
from convoy.interface.gate_slot import GateSlots, SlotSettings
home, stop, marks = Path(sys.argv[1]), Path(sys.argv[4]), sys.argv[5]
slots, turns = int(sys.argv[2]), int(sys.argv[3])
print(os.getpid(), flush=True)

def enter():
    for _ in range(200):
        refused = False
        for number in range(slots):
            mark = Path(marks, f'inside-{number}')
            try:
                os.close(os.open(mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return mark
            except FileExistsError:
                pass
            except PermissionError:  # Windows, while the one before is being deleted
                refused = True
        if not refused:
            return None
        time.sleep(0.005)
    sys.exit('no mark could be made')

for number in itertools.count():
    if number >= turns and stop.exists():
        break
    with GateSlots(home, SlotSettings(slots)).turn('w', home) as got:
        mark = enter() if marks else None
        time.sleep(0.005)
        if mark:
            mark.unlink()
    said = [advisory.message for advisory in got.advisories]
    print(json.dumps([bool(marks) and mark is None, got.waited_s, said]), flush=True)
"""


@pytest.mark.parametrize('slots', [1, 2])
def test_gates_killed_at_any_moment_cost_the_others_no_slot_and_let_no_two_share_one(
    home: Path, tmp_path: Path, slots: int
) -> None:
    """The three that count go on until the last one that is killed is dead."""
    seed = random.randrange(10**6)
    chance = random.Random(seed)
    started: list[subprocess.Popen[str]] = []
    killed = tmp_path / 'the-last-one-is-killed'

    def start(marks: str) -> subprocess.Popen[str]:
        arguments = [str(home), str(slots), '6', str(killed), marks]
        gate = subprocess.Popen(
            [sys.executable, '-c', _TURNS, *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            encoding='utf-8',
        )
        started.append(gate)
        return gate

    def end_all() -> None:
        for gate in started:
            gate.kill()

    guard = threading.Timer(HANG_GUARD_SECONDS, end_all)
    guard.start()
    try:
        workers = [start(str(tmp_path)) for _ in range(3)]
        for worker in workers:
            assert worker.stdout is not None
            assert worker.stdout.readline(), 'it never started'
        for _ in range(3):
            victim = start('')
            assert victim.stdout is not None
            # The one ``Popen`` knows may be a launcher.
            pid = int(victim.stdout.readline())
            for _ in range(chance.randrange(3)):
                victim.stdout.readline()
            # No verdict depends on this: it moves the kill to another step of a turn.
            time.sleep(chance.random() / 20)
            os.kill(pid, signal.SIGTERM if os.name == 'nt' else signal.SIGKILL)
            victim.wait()
        killed.touch()
        turns = []
        for worker in workers:
            assert worker.stdout is not None
            # Not ``communicate``: what ``readline`` has read ahead would be lost to it.
            said = worker.stdout.read()
            assert worker.wait() == 0, f'seed {seed}: a gate ended early, or never'
            turns += [json.loads(line) for line in said.splitlines()]
    finally:
        guard.cancel()
        end_all()
        for gate in started:
            gate.wait()
            if gate.stdout is not None:
                gate.stdout.close()
    assert len(turns) >= 18
    assert [turn for turn in turns if turn[0]] == [], f'seed {seed}: more gates than slots'
    assert [turn for turn in turns if turn[1] is None] == [], f'seed {seed}: a gate got no slot'
    assert any(turn[1] for turn in turns), f'seed {seed}: nobody had to wait, so nothing was tried'
