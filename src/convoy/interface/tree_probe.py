"""What git says of the tree a gate judges and ``convoy verify`` asks about (shell).

Every question is read-only and bounded, and one git cannot answer gives ``None``: a record
field must never change a verdict. git is asked about the repository the folder belongs to. The
variables that name another one, as a git hook sets them, are left out of its environment.
"""

import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path

from convoy.interface.proc import (
    DRAIN_LIMIT_SECONDS,
    GIT_HERMETIC_FLAGS,
    TEXT_ENCODING,
    TEXT_ERRORS,
    kill_process_tree,
)

GIT: tuple[str, ...] = ('git',)
# How long git may take to answer one question. A probe that hangs must not hang the envelope.
GIT_LIMIT_SECONDS = 30.0

_NAMES_A_REPOSITORY = frozenset({'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'})
# No setting may hide an untracked file, in a submodule neither, and no look may write the index.
_STATUS = (
    '--no-optional-locks',
    '-c',
    'status.showUntrackedFiles=normal',
    'status',
    '--porcelain',
    '--ignore-submodules=none',
)
# git warns of a folder it may not read and still exits with 0.
_UNREAD_FOLDER = 'could not open directory'
_OBJECT_ID = re.compile('[0-9a-f]{40,64}')


def _ask(workspace: Path, *args: str) -> tuple[str, str] | None:
    """What git prints on stdout and stderr, or ``None`` when it fails or takes too long."""
    env = {name: value for name, value in os.environ.items() if name not in _NAMES_A_REPOSITORY}
    try:
        child = subprocess.Popen(
            [*GIT, *GIT_HERMETIC_FLAGS, *args],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding=TEXT_ENCODING,
            errors=TEXT_ERRORS,
            env={**env, 'LC_ALL': 'C'},
            # The group kill needs a group of its own.
            start_new_session=sys.platform != 'win32',
        )
    except OSError, ValueError:
        return None
    try:
        stdout, stderr = child.communicate(timeout=GIT_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        kill_process_tree(child.pid)
        # A process git started may hold the output open; it is not waited for without a limit.
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.communicate(timeout=DRAIN_LIMIT_SECONDS)
        return None
    return (stdout, stderr) if child.returncode == 0 else None


def resolve_object(workspace: Path, name: str) -> str | None:
    """The full hash *name* stands for, or ``None``; a range or an option names no object."""
    if name.startswith('-'):
        return None
    said = _ask(workspace, 'rev-parse', '--verify', name)
    found = said[0].strip() if said is not None else ''
    return found if _OBJECT_ID.fullmatch(found) else None


def is_clean(workspace: Path) -> bool | None:
    """Whether the whole repository is as committed, ignored files aside; ``None``: git cannot say.

    False for a change to a tracked file, staged or not, for an untracked file that is not
    ignored, and for either inside a submodule.
    """
    said = _ask(workspace, *_STATUS)
    if said is None:
        return None
    changes, warnings = said
    if changes.strip():
        return False
    return None if _UNREAD_FOLDER in warnings else True


class TreeWatch:
    """The tree of a commit before a gate's checks, and whether it was unchanged after them."""

    def __init__(self, workspace: Path, head: str | None) -> None:
        """Look at the tree of *head*, the ``HEAD`` of *workspace*; ``None`` gives no answers."""
        self._workspace = workspace
        self._head = head
        self.tree = None if head is None else resolve_object(workspace, f'{head}^{{tree}}')
        self._before = None if head is None else is_clean(workspace)

    def clean(self) -> bool | None:
        """Look again: true when nothing had changed at either look and ``HEAD`` has not moved.

        False when either look showed a change; ``None`` when git could not say.
        """
        if self._head is None or self._before is False:
            return self._before
        head = resolve_object(self._workspace, 'HEAD')
        after = is_clean(self._workspace)
        if after is False or (head is not None and head != self._head):
            return False
        return None if head is None or None in (self._before, after) else True
