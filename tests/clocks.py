"""What the tests use instead of trusting the machine to be fast."""

import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

import convoy.interface.workspace_lock as lock_module

# Ends a test that hangs; no verdict depends on it.
HANG_GUARD_SECONDS = 120.0


@dataclass
class LockClock:
    """Stands in for the ``time`` module inside ``workspace_lock``, and nowhere else.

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

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        assert self.now < 86_400, 'the wait never ended'
        event, self.on_first_sleep = self.on_first_sleep, None
        if event is not None:
            event()


def script_the_lock_clock(monkeypatch: pytest.MonkeyPatch) -> LockClock:
    clock = LockClock()
    monkeypatch.setattr(lock_module, 'time', clock)
    return clock


def start_timeouts_when(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object]) -> None:
    """Run *ready* before any ``communicate`` that has a timeout starts counting.

    The timeout is still a real one that really expires. It just cannot expire before the
    child has reached the state the test is about, however slowly the child starts.
    """
    real_communicate = subprocess.Popen.communicate

    def communicate(
        self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if timeout is not None:
            ready()
        return real_communicate(self, input, timeout)

    monkeypatch.setattr(subprocess.Popen, 'communicate', communicate)
