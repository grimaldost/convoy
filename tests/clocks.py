"""What the tests use instead of trusting the machine to be fast."""

import os
import subprocess
import sys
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
        # Twice the hook timeout, the longest any scripted wait may plan for. It bounds the time
        # and not the number of looks: a short poll looks thousands of times in a sound wait.
        assert self.now < 3_600, 'the wait never ended'
        event, self.on_first_sleep = self.on_first_sleep, None
        if event is not None:
            event()


def script_the_lock_clock(monkeypatch: pytest.MonkeyPatch) -> LockClock:
    clock = LockClock()
    monkeypatch.setattr(lock_module, 'time', clock)
    return clock


def start_timeouts_when(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object]) -> None:
    """Run *ready* before the timeout of each check or agent spawn starts counting.

    The timeout is still a real one that really expires. It just cannot expire before the
    child has reached the state the test is about, however slowly the child starts. Checks and
    spawns are waited for by the same function. So is the end of the output after a kill, which
    is left alone.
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


def let_the_kill_finish(monkeypatch: pytest.MonkeyPatch, *, drain_seconds: float) -> None:
    """Give the kill command all the time it needs, and the drain after it *drain_seconds*.

    A test whose processes all die passes the hang guard, since the drain then ends by itself.
    One with a survivor passes a short time, since the drain then always runs out.
    """
    monkeypatch.setattr(proc_module, 'KILL_LIMIT_SECONDS', HANG_GUARD_SECONDS)
    monkeypatch.setattr(proc_module, 'DRAIN_LIMIT_SECONDS', drain_seconds)


def refuse_the_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every kill of a process tree, as a system short of memory may refuse the command."""
    real_popen = subprocess.Popen

    def popen(argv: str | list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        if argv[0] == 'taskkill':
            raise OSError('no process can be started')
        return real_popen(argv, **kwargs)

    def killpg(group: int, signal: int) -> None:
        raise OSError('no signal can be sent')

    if sys.platform == 'win32':
        monkeypatch.setattr(subprocess, 'Popen', popen)
    else:
        monkeypatch.setattr(os, 'killpg', killpg)


def without_a_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the checks of this test as on a system that offers neither a job object nor a group.

    Their processes are then ended through the process group or the tree alone.
    """
    monkeypatch.setattr(proc_module, '_new_container', lambda: None)
