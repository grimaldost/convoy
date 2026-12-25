"""Std-stream hardening for convoy's process entry points (shell).

Agent- and gate-produced text (check marks, emoji, box drawing) flows through
convoy's own narration and MCP responses. A redirected stream on Windows defaults
to cp1252, where writing that text raises ``UnicodeEncodeError`` — one stray
character kills a run that survived everything else. Entry points call
:func:`harden_std_streams` once, before any output.

A stream can also refuse what is written to it: its reader left, or its disk is full. What
:func:`say` narrates must not change an answer that is already there.
"""

import contextlib
import sys


def harden_std_streams() -> None:
    """Reconfigure stdout/stderr to UTF-8 with replacement, where supported.

    UTF-8 is what every consumer of convoy's streams expects (JSON-RPC over stdio
    is UTF-8, logs are read as UTF-8), and ``errors='replace'`` guarantees a write
    never raises for content reasons. A replaced stream without ``reconfigure``
    (StringIO under a capture harness, an exotic shim) is left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            reconfigure(encoding='utf-8', errors='replace')


def say(message: str) -> None:
    """One line on stderr, or nothing: a host may have closed it or given convoy none.

    ``print`` without a stream would fall back to stdout, which the stdio server owns.
    """
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        print(message, file=sys.stderr, flush=True)


def let_go_of_a_broken_stderr() -> None:
    """Before a process exits with an answer: drop a stderr that takes nothing any more.

    What it still holds is written again as Python ends, and when that fails too the exit code
    becomes 120, whatever the process meant to say with its own.
    """
    if sys.stderr is None:
        return
    try:
        sys.stderr.flush()
    except OSError, ValueError:
        sys.stderr = None
