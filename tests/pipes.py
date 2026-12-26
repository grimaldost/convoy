"""A pipe that nobody reads and that holds all it can."""

import os
from collections.abc import Iterator
from contextlib import contextmanager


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
