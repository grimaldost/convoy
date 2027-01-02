"""Fail-closed isolation guard for blocking independent checks (shell).

A check marked ``independent`` claims the implementer could not reach it. For a
*blocking* independent check that claim is load-bearing: if isolation does not
hold, the gate would silently degrade to self-grading — the exact thing the
marker was meant to prevent. So before such a check runs, its oracle ``asset``
must be shown to live out-of-tree and to exist. When it cannot, this probe
returns a synthetic FAILING ``CheckResult`` and the check is not run — the gate
fails closed rather than trusting an independence it cannot back.

The filesystem work (resolving paths, containment, existence) lives here; the
pure verdict in ``convoy.core.gate`` only ever sees pass/fail as data.

:func:`lies_inside` is the containment question, which the run's record and the pinned files ask
too, and :func:`working_tree_of` names the repository a folder lies in. :func:`open_regular` opens
a file in a place where the judged agent may have put something else.
"""

import ctypes
import errno
import os
import stat
import sys
from contextlib import suppress
from pathlib import Path

from convoy.core.gate import CheckResult
from convoy.core.spec import Check

if sys.platform == 'win32':
    import msvcrt

    _GENERIC_WRITE = 0x40000000
    _SHARE_READ_WRITE = 0x00000003
    _CREATE_NEW = 1
    _NO_LINK = 0x00000080 | 0x00200000  # an ordinary file, and FILE_FLAG_OPEN_REPARSE_POINT
    _NO_HANDLE = ctypes.c_void_p(-1).value
    _CreateFile = ctypes.WinDLL('kernel32', use_last_error=True).CreateFileW
    _CreateFile.restype = ctypes.c_void_p
    _CreateFile.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )


def lies_inside(place: Path, workspace: Path) -> bool:
    """By the text of the paths, and by asking whether *place* or a parent is the workspace.

    *place* is resolved already. The text alone is not enough: one folder can have names that
    stay apart when resolved, such as a ``\\\\?\\`` or a network form on Windows, or another case
    on a mount that ignores it. A place that does not exist yet lies where its nearest existing
    parent does.
    """
    return place.is_relative_to(workspace.resolve()) or any(
        _is_same(folder, workspace) for folder in (place, *place.parents)
    )


def working_tree_of(path: Path) -> Path | None:
    """The nearest directory at or above *path* holding a ``.git``: the working tree it lies in."""
    resolved = Path(path).resolve()
    return next((d for d in (resolved, *resolved.parents) if (d / '.git').exists()), None)


def _is_same(place: Path, workspace: Path) -> bool:
    try:
        return place.samefile(workspace)
    except OSError:
        return False  # most often a place that does not exist yet


def open_regular(path: str, flags: int) -> int:
    """An ``opener`` for ``open`` that takes a regular file, links followed, and nothing else.

    The open of a pipe waits for whoever has its other end, which may be nobody, and that of a
    device may do something to it. So what is there is asked before the open, and again of what
    was opened, since it may have changed between the two; that open does not wait. Anything but
    a regular file is an ``OSError`` that says so and names *path*. With the flag that makes a
    file, a missing one is made.
    """
    with suppress(FileNotFoundError):
        _refuse_unless_regular(os.stat(path), path)
    # Windows has no such flag, and an open of a pipe that does not wait.
    fd = os.open(path, flags | getattr(os, 'O_NONBLOCK', 0), 0o666)
    try:
        _refuse_unless_regular(os.fstat(fd), path)
    except OSError:
        os.close(fd)
        raise
    return fd


def create_new(path: Path) -> int:
    """Make *path*, which must not be there, and return it open for writing.

    Whatever is there is a ``FileExistsError``, or on Windows a ``PermissionError`` when it is a
    folder, and so is a link that leads to nothing. ``O_EXCL`` says that on POSIX. On Windows
    it follows a link, and would make the file somebody chose to have made.
    """
    if sys.platform != 'win32':
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    handle = _CreateFile(
        str(path), _GENERIC_WRITE, _SHARE_READ_WRITE, None, _CREATE_NEW, _NO_LINK, None
    )
    if handle == _NO_HANDLE:
        error = ctypes.get_last_error()
        raise OSError(0, ctypes.FormatError(error), str(path), error)
    return msvcrt.open_osfhandle(handle, os.O_WRONLY)


def read_regular(path: Path) -> bytes:
    """The bytes of a regular file; an ``OSError`` for anything else (:func:`open_regular`)."""
    with open(path, 'rb', opener=open_regular) as file:
        return file.read()


def _refuse_unless_regular(found: os.stat_result, path: str) -> None:
    if not stat.S_ISREG(found.st_mode):
        raise OSError(errno.EINVAL, 'not a regular file', str(path))


def _fail(check: Check, reason: str) -> CheckResult:
    """A synthetic failing result for a check that cannot back its independence."""
    return CheckResult(check=check, passed=False, detail=f'isolation failed: {reason}')


def isolation_result(workspace: Path, check: Check) -> CheckResult | None:
    """Guard a blocking independent check, fail-closed.

    Returns a FAILING ``CheckResult`` when ``check`` is blocking and independent
    but cannot back that independence; returns ``None`` when the check is fine to
    run normally — either it is not a blocking independent check, or its ``asset``
    is genuinely out-of-tree and present.

    For a check where ``check.independent`` and ``check.blocking``:

    - no ``asset`` declared -> fail closed
    - ``asset`` is ``workspace`` or lies inside it, by any name of that folder
      (:func:`lies_inside`) -> fail closed
    - ``asset`` does not exist -> fail closed
    - otherwise -> ``None`` (isolated; run it)

    Non-blocking or non-independent checks always return ``None``.
    """
    if not (check.independent and check.blocking):
        return None

    if not check.asset:
        return _fail(check, 'blocking independent check declares no out-of-tree asset')

    # Resolved so containment survives symlinks, ``..`` and relative assets.
    # ``strict=False``: a nonexistent asset must still resolve so we can test
    # containment, then report the missing path.
    asset = Path(check.asset).resolve()

    if lies_inside(asset, Path(workspace)):
        return _fail(check, f'asset {check.asset!r} is inside the scored workspace')

    if not asset.exists():
        return _fail(check, f'asset {check.asset!r} does not exist')

    return None


def isolation_refusal(workspace: Path, check: Check) -> CheckResult | None:
    """:func:`isolation_result` for a gate: an asset the system cannot look at fails closed too.

    So does a path longer than it takes, which is a ``ValueError`` on Windows. ``convoy run`` asks
    the other one and ends at the error: it is frozen (ADR-0011).
    """
    try:
        return isolation_result(workspace, check)
    except OSError as exc:
        return _fail(check, f'asset {check.asset!r} cannot be looked at: {exc.strerror or exc}')
    except ValueError as exc:  # a path no system takes, as with a NUL, or one too long
        return _fail(check, f'asset {check.asset!r} cannot be looked at: {exc}')
