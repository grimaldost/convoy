"""Pipes that keep whoever opens or writes them waiting."""

import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from clocks import HANG_GUARD_SECONDS

needs_named_pipes = pytest.mark.skipif(
    sys.platform == 'win32', reason='a pipe in the place of a file is a thing of POSIX'
)


def put_a_pipe(path: Path) -> Path:
    """A named pipe at *path*, which nobody has open: an ordinary open of it never returns."""
    if sys.platform != 'win32':
        os.mkfifo(path)
    return path


def without_waiting[T](call: Callable[[], T]) -> T:
    """What *call* returns; a failure, and not a test that never ends, when it does not return."""
    answers: list[T] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            answers.append(call())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(HANG_GUARD_SECONDS)
    assert not thread.is_alive(), 'it waits for the other end of the pipe'
    if errors:
        raise errors[0]
    return answers[0]


@contextmanager
def full_pipe() -> Iterator[int]:
    """The writing end; whoever writes one byte more waits until the block ends."""
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        for size in (4096, 1):
            while _took(writer, b'x' * size):
                pass
        os.set_blocking(writer, True)
        yield writer
    finally:
        os.close(writer)
        os.close(reader)


def _took(writer: int, data: bytes) -> bool:
    try:
        return os.write(writer, data) > 0
    except BlockingIOError:
        return False
