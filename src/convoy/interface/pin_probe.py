"""The files a check pins, hashed on disk (shell).

A held-out check rests on more files than the one its command names, and one of them can
change while the check keeps running and keeps its name. ``pins`` on a check says which bytes
each of those files must hold. The runner asks :func:`pin_result` just before the command, so
a file an earlier check changed is seen too, and one changed after that, by the command itself
included, is not. When one is not as pinned the command does not run and the check is red. The
red is about the check and not about the work, which ``CheckResult.pin_failed`` and the class
``seal`` say to whoever reads the verdict: it is for the check author.
"""

import hashlib
import stat
from collections.abc import Iterable
from pathlib import Path

from convoy.core.gate import SEAL, CheckResult
from convoy.core.spec import Check
from convoy.interface.fs_probe import lies_inside


def pin_result(workspace: Path, check: Check) -> CheckResult | None:
    """A failing result when a file *check* pins is not as pinned; ``None`` when it may run."""
    failures = _failures(workspace, check.pins)
    if not failures:
        return None
    return CheckResult(
        check=check,
        passed=False,
        detail=(
            f'pin failed: {"; ".join(failures.values())}. The check did not run; '
            'the check author restores the file, or pins it again.'
        ),
        pin_failed=True,
        outcome_class=SEAL,
        restorable=tuple(path for path in failures if _inside(workspace, path)),
    )


def outside_pin_problem(workspace: Path, check: Check) -> str | None:
    """What ``validate`` says of the pins that fail on a file outside *workspace*, if any do.

    A file inside the workspace is left to the gate: the work may still have to write it.
    """
    failures = _failures(
        workspace, [(path, digest) for path, digest in check.pins if not _inside(workspace, path)]
    )
    if not failures:
        return None
    return (
        f'pin failed: {"; ".join(failures.values())}. A gate would not run the check; '
        'restore the file, or pin it again.'
    )


def _failures(workspace: Path, pins: Iterable[tuple[str, str]]) -> dict[str, str]:
    """By each pinned path that is not as pinned, a phrase for it with the digest it should have."""
    told = [
        (path, expected, _what_is_wrong(Path(workspace) / path, expected))
        for path, expected in pins
    ]
    return {
        path: f'{_named(workspace, path)} (expected {expected}, {wrong})'
        for path, expected, wrong in told
        if wrong
    }


def _named(workspace: Path, path: str) -> str:
    """The path as the check writes it, and the place it stands for when it is relative."""
    if Path(path).is_absolute():
        return path
    return f'{path}, looked for at {(Path(workspace) / path).absolute()}'


def _what_is_wrong(file: Path, expected: str) -> str:
    """Why *file* does not hold the bytes *expected* names; ``''`` when it does.

    Its kind is looked at before it is opened: opening a pipe waits for whoever writes to it.
    """
    try:
        if not stat.S_ISREG(file.stat().st_mode):
            return 'but it is not a file'
        with file.open('rb') as opened:
            found = hashlib.file_digest(opened, 'sha256').hexdigest()
    except FileNotFoundError, NotADirectoryError:
        return 'but there is no such file'
    except OSError as exc:
        return f'but it cannot be read: {exc.strerror or exc}'
    except ValueError as exc:  # a name no system takes, such as one with a NUL character
        return f'but it cannot be read: {exc}'
    return '' if found == expected else f'found {found}'


def _inside(workspace: Path, path: str) -> bool:
    """Whether *path* leads into *workspace*, links followed; a name no system takes does not."""
    try:
        return lies_inside((Path(workspace) / path).resolve(), Path(workspace))
    except OSError, ValueError:
        return False
