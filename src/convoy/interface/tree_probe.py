"""What git says of the tree a gate judges and ``convoy verify`` asks about (shell).

Every question is read-only and bounded, and one git cannot answer gives ``None``: a record
field must never change a verdict. git is asked about the repository the folder belongs to, so
the variables that would change what a question is about are left out of its environment.

Each question has a limit of its own. Where a caller has to end by some time, as a hook has, it
gives *by*, a value of ``time.monotonic()``: no question is asked past it, and git is ended by then.
"""

import contextlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from convoy.interface.proc import (
    DRAIN_LIMIT_SECONDS,
    GIT_HERMETIC_FLAGS,
    KILL_LIMIT_SECONDS,
    TEXT_ENCODING,
    end_process_tree,
)

GIT: tuple[str, ...] = ('git',)
# How long git may take to answer one question. A probe that hangs must not hang the envelope.
GIT_LIMIT_SECONDS = 30.0
# What is kept of the time until *by* to end a git that does not answer. A kill that is slower is
# left to finish by itself.
_TO_END_SECONDS = 2.0

# The first four name another repository, as a git hook sets them; the others change how git reads
# the path it is given.
_NOT_FOR_GIT = frozenset(
    {
        *('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'),
        *('GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS'),
        *('GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS'),
    }
)
# Answers in English, from what is on disk: git fetches no object that a partial clone lacks
# (one that knows ``--no-lazy-fetch``), and asks for no password on the terminal.
_FOR_GIT = {'LC_ALL': 'C', 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'}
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


def _left(by: float | None, most: float) -> float:
    """The seconds until *by*, no more than *most* and no less than 0."""
    return most if by is None else max(0.0, min(most, by - time.monotonic()))


def _ask(workspace: Path, *args: str, by: float | None) -> tuple[str, str] | None:
    """What git prints on stdout and stderr, or ``None`` when it fails or takes too long."""
    answer_by = None if by is None else by - _TO_END_SECONDS
    if not _left(answer_by, GIT_LIMIT_SECONDS):
        return None
    env = {name: value for name, value in os.environ.items() if name not in _NOT_FOR_GIT}
    try:
        child = subprocess.Popen(
            [*GIT, *GIT_HERMETIC_FLAGS, *args],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding=TEXT_ENCODING,
            # A folder whose name is no UTF-8 can be asked about by the name git gave.
            errors='surrogateescape',
            env={**env, **_FOR_GIT},
            # The group kill needs a group of its own.
            start_new_session=sys.platform != 'win32',
        )
    except OSError, ValueError:
        return None
    try:
        stdout, stderr = child.communicate(timeout=_left(answer_by, GIT_LIMIT_SECONDS))
    except subprocess.TimeoutExpired:
        end_process_tree(child, None if by is None else _left(by, KILL_LIMIT_SECONDS))
        # A process git started may hold the output open; it is not waited for without a limit.
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.communicate(timeout=_left(by, DRAIN_LIMIT_SECONDS))
        return None
    return (stdout, stderr) if child.returncode == 0 else None


def resolve_object(workspace: Path, name: str, *, by: float | None = None) -> str | None:
    """The full hash *name* stands for, or ``None``; a range or an option names no object."""
    if name.startswith('-'):
        return None
    said = _ask(workspace, 'rev-parse', '--verify', name, by=by)
    found = said[0].strip() if said is not None else ''
    return found if _OBJECT_ID.fullmatch(found) else None


def is_clean(workspace: Path, *, by: float | None = None) -> bool | None:
    """Whether the whole repository is as committed, ignored files aside; ``None``: git cannot say.

    False for a change to a tracked file, staged or not, for an untracked file that is not
    ignored, and for either inside a submodule.
    """
    said = _ask(workspace, *_STATUS, by=by)
    if said is None:
        return None
    changes, warnings = said
    if changes.strip():
        return False
    return None if _UNREAD_FOLDER in warnings else True


def path_in_tree(workspace: Path, *, by: float | None = None) -> str | None:
    """Where *workspace* lies in its repository, ``''`` for the top; ``None``: git cannot say."""
    said = _ask(workspace, 'rev-parse', '--show-prefix', by=by)
    return None if said is None else said[0].removesuffix('\n').removesuffix('/')


def holds_folder(workspace: Path, tree: str, path: str, *, by: float | None = None) -> bool | None:
    """Whether *tree*, a commit or a tree, has the folder *path*; ``None``: git cannot say.

    An ignored folder is in none, and a submodule stands there as a commit and not as a folder.
    """
    if not path:
        return True
    said = _ask(workspace, 'ls-tree', '-z', '--full-tree', tree, f':(literal){path}', by=by)
    return None if said is None else said[0].startswith('040000 tree ')


def looks_away(workspace: Path, *, by: float | None = None) -> bool | None:
    """Whether git was told not to look at a tracked file; ``None``: git cannot say.

    Marked "assume unchanged" or "skip worktree", as in a sparse checkout, a file that changed or
    is not on disk goes unseen by :func:`is_clean`.
    """
    said = _ask(workspace, 'ls-files', '-v', '-z', ':/', by=by)
    if said is None:
        return None
    # Each entry is a letter, a space and a name that may hold anything but a NUL.
    return any(entry[:1] == 'S' or entry[:1].islower() for entry in said[0].split('\0'))


class TreeWatch:
    """The tree a gate judges, and what git says of changes before its checks and after them.

    A file that one check changed and a later one put back is not noticed.
    """

    def __init__(self, workspace: Path, head: str | None, *, by: float | None = None) -> None:
        """Look at the tree of *head*, the ``HEAD`` of *workspace*; ``None`` gives no answers."""
        self._workspace = workspace
        self._head = head
        self.tree = None if head is None else resolve_object(workspace, f'{head}^{{tree}}', by=by)
        self.path_in_tree = None if self.tree is None else path_in_tree(workspace, by=by)
        self._before = None if head is None else self._first_look(head, by)

    def _first_look(self, head: str, by: float | None) -> bool | None:
        """False too when *head* does not hold the folder, and ``None`` when git looks away."""
        path = self.path_in_tree
        held = None if path is None else holds_folder(self._workspace, head, path, by=by)
        before = is_clean(self._workspace, by=by)
        if held is False or before is False:
            return False
        if held is None or before is None:
            return None
        return True if looks_away(self._workspace, by=by) is False else None

    def clean(self, *, by: float | None = None) -> bool | None:
        """Look again: true when nothing had changed at either look and ``HEAD`` has not moved.

        False when either look showed a change, ``HEAD`` moved or the judged folder is not in the
        tree; else ``None`` when git could not say, or was told at either look not to look at some
        file: a check may have marked one and then changed it.
        """
        if self._head is None or self._before is False:
            return self._before
        head = resolve_object(self._workspace, 'HEAD', by=by)
        after = is_clean(self._workspace, by=by)
        if after is False or (head is not None and head != self._head):
            return False
        if head is None or None in (self._before, after):
            return None
        return True if looks_away(self._workspace, by=by) is False else None
