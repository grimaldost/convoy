"""What the tests use instead of trusting the machine to be fast."""

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import pytest

import convoy.interface.proc as proc_module
import convoy.interface.workspace_lock as lock_module

# Ends a test that hangs; no verdict depends on it.
HANG_GUARD_SECONDS = 120.0


@dataclass
class LockClock:
    """Stands in for the ``time`` module inside one module that waits, and nowhere else.

    It moves only when the lock code sleeps. ``on_first_sleep`` is what happens in the world
    while the first waiter waits. ``wall`` is compared with file modification times: real
    unless a test stamps its files itself.
    """

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    on_first_sleep: Callable[[], object] | None = None
    wall: Callable[[], float] = time.time

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.wall()

    def time_ns(self) -> int:
        return int(self.wall() * 1e9)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        assert self.now < 86_400 and len(self.sleeps) < 5_000, 'the wait never ended'
        event, self.on_first_sleep = self.on_first_sleep, None
        if event is not None:
            event()


def script_the_lock_clock(monkeypatch: pytest.MonkeyPatch) -> LockClock:
    clock = LockClock()
    monkeypatch.setattr(lock_module, 'time', clock)
    return clock


def start_check_timeouts_when(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object]) -> None:
    """Run *ready* before the timeout of each command ``run_with_timeout`` runs starts counting.

    The timeout is still a real one that really expires. It just cannot expire before the
    child has reached the state the test is about, however slowly the child starts. The wait
    after a kill goes through the same function and is left alone.
    """
    real_ends_within = proc_module._ends_within
    started: list[object] = []

    def ends_within(
        child: subprocess.Popen[bytes],
        readers: Sequence[proc_module._OutputReader],
        seconds: float,
    ) -> bool:
        if child not in started:
            started.append(child)
            ready()
        return real_ends_within(child, readers, seconds)

    monkeypatch.setattr(proc_module, '_ends_within', ends_within)


def start_timeouts_when(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object]) -> None:
    """The same for every timeout: those of ``run_with_timeout`` and of any ``communicate``."""
    start_check_timeouts_when(monkeypatch, ready)
    real_communicate = subprocess.Popen.communicate

    def communicate(
        self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if timeout is not None:
            ready()
        return real_communicate(self, input, timeout)

    monkeypatch.setattr(subprocess.Popen, 'communicate', communicate)


def let_the_kill_finish(monkeypatch: pytest.MonkeyPatch, *, drain_seconds: float) -> None:
    """Give the kill command all the time it needs, and the drain after it *drain_seconds*.

    A test whose processes all die passes the hang guard, since the drain then ends by itself.
    One with a survivor passes a short time, since the drain then always runs out.
    """
    monkeypatch.setattr(proc_module, 'KILL_LIMIT_SECONDS', HANG_GUARD_SECONDS)
    monkeypatch.setattr(proc_module, 'DRAIN_LIMIT_SECONDS', drain_seconds)
