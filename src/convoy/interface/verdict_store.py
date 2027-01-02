"""The store of an account: where its gates record, what says so, and the pruning (shell).

A store is the folder that holds the run folders (``convoy.interface.gate_record``). It belongs to
one account. Every command that reads or writes it finds it by one rule, :func:`store_of`: what
``$CONVOY_GATE_LOG_ROOT`` names, else ``store`` of the account's file, else ``store/`` in convoy's
per-user directory.

The account's file is ``config.toml`` in that directory. Unlike the file of the machine it refuses:
an unknown key or a wrong value in it is a usage refusal of each command that reads it, since a
``record`` misspelt would leave records that somebody meant not to have.

What a check prints may carry secrets, and the store holds all of it.

Only :func:`prune` deletes from a store, and for good. It deletes a folder that has the name of a
run folder and holds nothing but what a gate puts in one, leaves everything else, and says why. It
deletes nothing behind a link, and trusts no age that it cannot read.

Wherever it stops, what ``convoy verify`` answers from the store for a check on a platform is what
it was, or "never run". Two rules hold that. A run leaves the store before anything of it is
deleted, whole or not at all (:func:`_set_aside`). And the runs of one tree go in the order in which
they ended, none while an older one stays, for whatever reason that one does.
"""

import contextlib
import json
import math
import os
import stat
import time
import tomllib
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from convoy.core.gate import GateUsageError
from convoy.core.spec import SpecError, reject_unknown_keys, stamp_fault
from convoy.interface.file_lock import open_file, release, remove, try_lock
from convoy.interface.gate_record import (
    CHECKS,
    ENVELOPE,
    ENVELOPE_PART,
    LOG_NAME,
    PRUNED_FOLDER,
    RESULTS,
    RUN_FOLDER,
    RUNNING,
    GateRecorder,
    Store,
    is_running,
    pruned_name,
)
from convoy.interface.gate_service import HomeUnknownError, convoy_home
from convoy.interface.machine import fault_of
from convoy.interface.verify_service import ends_in

# Names the store for one process, over the account's file. A server that keeps its results apart
# sets it, to a folder outside every repository that is judged.
LOG_ROOT_ENV = 'CONVOY_GATE_LOG_ROOT'
ACCOUNT_FILE = 'config.toml'
STORE_FOLDER = 'store'
SERIES_FOLDER = 'series'
# What ``store_keep_days`` takes instead of a number.
FOREVER = 'forever'

_STAMP_KEY = 'convoy_schema'
_RECORD_KEY = 'record'
_STORE_KEY = 'store'
_KEEP_KEY = 'store_keep_days'
_STATE_KEY = 'series_state'
_NOTICE_KEY = 'notice_command'
ACCOUNT_KEYS = frozenset({_STAMP_KEY, _RECORD_KEY, _STORE_KEY, _KEEP_KEY, _STATE_KEY, _NOTICE_KEY})
_KEEP_DAYS = 90
# More days than any run is old. A number of thousands of digits is no age a clock can compare.
_MOST_DAYS = 10**7
_SECONDS_OF_A_DAY = 86400


class AccountFileError(SpecError):
    """The account's file cannot be read, or holds a key or a value convoy does not take."""


class StoreError(GateUsageError):
    """The store cannot be pruned. Nothing was deleted."""


@dataclass(frozen=True)
class AccountSettings:
    """What ``config.toml`` says, with the defaults for what it does not."""

    # Where the file is, or would be; ``None`` when convoy's per-user directory is not known.
    path: Path | None = None
    record: bool = True
    # A folder is absolute, or begins with ``~``. Without a file to lie beside there is none.
    store: Path | None = None
    # ``None`` keeps every run.
    store_keep_days: int | None = _KEEP_DAYS
    # Where a series keeps its records and how its notices go out. Nothing reads them yet.
    series_state: Path | None = None
    notice_command: str | None = None
    # The keys the file has.
    written: frozenset[str] = frozenset()


# --- the account's file -------------------------------------------------------------------


def read_account(env: Mapping[str, str]) -> AccountSettings:
    """The settings of the account; the defaults where it has no file.

    Raises :class:`AccountFileError`, which names the file and the key, for a file that cannot be
    used. A per-user directory that is not known holds no file.
    """
    try:
        home = convoy_home(env).absolute()
    except OSError, HomeUnknownError:
        return AccountSettings()
    path = home / ACCOUNT_FILE
    store, state = home / STORE_FOLDER, home / SERIES_FOLDER
    try:
        # Asked before it is opened: opening a pipe waits for whoever writes to it.
        if not stat.S_ISREG(path.stat().st_mode):
            raise OSError('it is not a regular file')
        text = path.read_text(encoding='utf-8-sig')
    except (FileNotFoundError, NotADirectoryError) as exc:
        if not os.path.lexists(path):
            return AccountSettings(path=path, store=store, series_state=state)
        raise AccountFileError(f'{path} leads to nothing: {exc}') from exc
    except (OSError, ValueError) as exc:
        raise AccountFileError(f'{path} cannot be read: {exc}') from exc
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError) as exc:
        raise AccountFileError(f'{path} is not TOML: {exc}') from exc
    try:
        reject_unknown_keys(data, ACCOUNT_KEYS, str(path))
    except SpecError as exc:
        raise AccountFileError(str(exc)) from exc
    if _STAMP_KEY in data and (fault := stamp_fault(data[_STAMP_KEY])):
        raise AccountFileError(f'{path}: {fault}')
    keep = _keep_days(data, path)
    return AccountSettings(
        path=path,
        record=_record(data, path),
        store=_folder(data, _STORE_KEY, path) or store,
        store_keep_days=keep,
        series_state=_folder(data, _STATE_KEY, path) or state,
        notice_command=_text(data, _NOTICE_KEY, path),
        written=frozenset(data),
    )


def _wrong(path: Path, key: str, value: object, wanted: str) -> AccountFileError:
    said = repr(value) if isinstance(value, str | bool | int | float) else _kind(value)
    return AccountFileError(f'{path}: {key} is {said[:200]}, and has to be {wanted}')


def _kind(value: object) -> str:
    return {dict: 'a table', list: 'a list'}.get(type(value), f'a {type(value).__name__}')


def _record(data: Mapping[str, Any], path: Path) -> bool:
    value = data.get(_RECORD_KEY, True)
    if not isinstance(value, bool):
        raise _wrong(path, _RECORD_KEY, value, 'true or false')
    return value


def _keep_days(data: Mapping[str, Any], path: Path) -> int | None:
    value = data.get(_KEEP_KEY, _KEEP_DAYS)
    if value == FOREVER:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        # A 0 may be meant for no limit, as the 0 of ``slots`` is, and would delete every run.
        raise _wrong(path, _KEEP_KEY, value, f'a whole number of days, 1 or more, or "{FOREVER}"')
    return value


def _text(data: Mapping[str, Any], key: str, path: Path, wanted: str = 'a text') -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise _wrong(path, key, value, f'{wanted}, not blank and without a NUL')
    return value


def _folder(data: Mapping[str, Any], key: str, path: Path) -> Path | None:
    """The folder *key* names, a relative one from the folder of the file and not of the process."""
    value = _text(data, key, path, 'a folder')
    if value is None:
        return None
    folder = Path(value)
    if folder.parts[:1] != ('~',):
        folder = path.parent / folder
        if not folder.is_absolute():
            raise _wrong(path, key, value, 'a folder whose place does not depend on the process')
    return folder


# --- where the store is -------------------------------------------------------------------


def store_of(env: Mapping[str, str], settings: AccountSettings) -> Store:
    """The store, by the one rule every command uses. ``HomeUnknownError`` when it has no place."""
    root = env.get(LOG_ROOT_ENV)
    if root:
        return Store(Path(root), f'${LOG_ROOT_ENV}={root}')
    if settings.store is None:
        # Said by what knows the reason, unless the directory convoy stands in is gone.
        return Store(convoy_home(env) / STORE_FOLDER, 'the store', in_the_home=True)
    if _STORE_KEY in settings.written:
        return Store(settings.store, f'the store {settings.store} of {settings.path}')
    return Store(settings.store, f'the store {settings.store}', in_the_home=True)


def gate_recorder(
    env: Mapping[str, str],
    named: Path | None = None,
    *,
    tell: Callable[[str], None] | None = None,
) -> GateRecorder:
    """What records one gate of this account: in the folder *named*, else in its store.

    With ``record = false`` it records nothing, also where *named* asks for it, and its advisory
    says so. Raises :class:`AccountFileError` for an account's file that cannot be used.
    """
    settings = read_account(env)
    unrecorded = ''
    if not settings.record:
        unrecorded = f'{_RECORD_KEY} is false in {settings.path}'
        if named is not None:
            unrecorded += f', so nothing is written in {named}'
        unrecorded += ', and convoy verify finds no result of it'
    try:
        store: Store | str = store_of(env, settings)
    except HomeUnknownError as exc:
        store = str(exc)
    return GateRecorder(named, store=store, unrecorded=unrecorded, tell=tell)


# --- the pruning --------------------------------------------------------------------------

# How often something is tried that the system refuses, and the seconds between two tries: a program
# that has a file open for a moment is in the way on Windows.
_TRIES = 5
_BETWEEN_TRIES_SECONDS = 0.1
# The file of the store whose lock a pruning holds. It is gone when none is at work.
PRUNING = 'prune.lock'

# The tree and the end of each gate recorded in a folder, and whether it is red. ``None`` is for
# what cannot be read, and may be of any tree.
type _Trees = list[tuple[str | None, float, bool]]


@dataclass(frozen=True)
class Pruned:
    """What :func:`prune` did."""

    store: Path
    # ``None``: every run is kept.
    keep_days: int | None
    # The file that sets it, or ``None`` for the default.
    limit_from: Path | None = None
    # The folders it deleted, in the order they went.
    removed: tuple[Path, ...] = ()
    # How many run folders are within the limit.
    kept: int = 0
    # What else the store holds and every run folder that was not deleted, each with the reason.
    left: tuple[tuple[Path, str], ...] = ()


class _StaysError(Exception):
    """Something in the store is not to be deleted; the message says why."""


def prune(env: Mapping[str, str], tell: Callable[[str], None] = lambda _: None) -> Pruned:
    """Delete for good the run folders of the store that are older than ``store_keep_days``.

    The default limit applies where the account has no file or its file does not have the key.
    The age of a run is that of the newest line of its ``results.jsonl``, else that of its folder.
    A run that is old stays all the same while something in the store stays that has an older result
    of its tree, or that cannot be read. What a pruning took out of the store and could not delete
    is deleted by the next, whatever its age. *tell* is given a line for the limit, and one for each
    folder as soon as it is deleted or left. A second pruning of the store waits for the first.

    Raises, with nothing deleted: :class:`AccountFileError` for an account's file that cannot be
    used; :class:`StoreError` when the place of that file is not known, and for a store that is a
    link, belongs to another account or cannot be read or written.
    """
    settings = read_account(env)
    store = store_of(env, settings)
    if settings.path is None:
        # Not the same as no file: the one that cannot be looked for may keep every run.
        raise StoreError(
            f'the folder of {ACCOUNT_FILE} is not known, so nothing was deleted: the file may set '
            f'{_KEEP_KEY}. Set CONVOY_HOME to that folder'
        )
    days = settings.store_keep_days
    limit_from = settings.path if _KEEP_KEY in settings.written else None
    limit = f'"{FOREVER}"' if days is None else days
    origin = 'the default' if limit_from is None else f'from {limit_from}'
    with contextlib.ExitStack() as held:
        try:
            place = store.place()
            fault = fault_of(place, 'folder')
            if fault:
                raise StoreError(
                    f'{store.name}: {place} {fault}, so nothing was deleted; name the folder itself'
                )
            names: list[str] = []
            if fault is not None:
                place = place.resolve()
                held.enter_context(_alone(place, tell))
                names = sorted(set(os.listdir(place)) - {PRUNING})
        except (OSError, ValueError) as exc:
            if isinstance(exc, StoreError):
                raise
            raise StoreError(f'{store.name} cannot be used, so nothing was deleted: {exc}') from exc
        tell(f'{_KEEP_KEY} is {limit}, {origin}')
        oldest = -math.inf
        if days is not None:
            oldest = time.time() - min(days, _MOST_DAYS) * _SECONDS_OF_A_DAY
        removed, kept, left = _prune(place, names, oldest, tell)
    return Pruned(place, days, limit_from, tuple(removed), kept, tuple(sorted(left.items())))


def _prune(
    place: Path, names: list[str], oldest: float, tell: Callable[[str], None]
) -> tuple[list[Path], int, dict[Path, str]]:
    """Delete what is older than *oldest* of *names* in the store at *place*.

    The folders deleted, how many runs are young, and what stays besides with the reason.
    """
    removed: list[Path] = []
    kept = 0
    left: dict[Path, str] = {}
    # The earliest result of each tree in what stays, and the folder that has it.
    staying: dict[str | None, tuple[float, Path]] = {}

    def stay(folder: Path, trees: _Trees, why: object = None) -> None:
        for tree, end, _ in trees:
            if tree not in staying or end < staying[tree][0]:
                staying[tree] = end, folder
        if why is not None:
            left[folder] = str(why)
            tell(f'left {folder}: {why}')

    def held_back(trees: _Trees) -> str:
        """Why a run with *trees* has to stay for the sake of another; ``''`` when it has not."""
        for tree, end, _ in trees:
            for other in staying if tree is None else (tree, None):
                since, folder = staying.get(other, (math.inf, place))
                if since <= end:
                    has = 'has as old a result of its tree' if other else 'cannot be read whole'
                    return f'it is held back by {folder.name}, which stays and {has}'
        return ''

    def look(folder: Path) -> tuple[list[Path], float]:
        """What the run *folder* holds, and its age, which is read last."""
        if not RUN_FOLDER.fullmatch(folder.name):
            raise _StaysError('it is not named as a run folder is')
        parts = _parts_of(folder)
        if parts and folder / RESULTS not in parts:
            raise _StaysError(f'it has no {RESULTS}, so it is not a run folder')
        then = _last_written(folder) if parts else os.lstat(folder).st_mtime
        if not parts and then >= oldest:
            raise _StaysError('it is empty, and may be the folder of a gate that is starting')
        return parts, then

    def take(folder: Path) -> Path | None:
        """Take the run *folder* out of the store; where it is now, or ``None`` if it is young."""
        # Looked at anew, and at each try: a gate may have been given the folder meanwhile.
        parts, then = look(folder)
        if then >= oldest:
            return None
        aside = _set_aside(folder)
        # A gate begins in no folder but an empty one.
        if not parts and os.listdir(aside):
            try:
                _tried(lambda: aside.rename(folder))
            except OSError as exc:
                why = (
                    f'a gate began in it; give {aside} its name back before the next pruning: {exc}'
                )
                raise _StaysError(why) from exc
            return take(folder)
        return aside

    def delete(aside: Path, was: Path) -> None:
        try:
            _tried(lambda: _delete(aside))
        except (OSError, ValueError, _StaysError) as exc:
            what = 'a run' if aside == was else was.name
            stay(aside, [], f'it is what is left of {what}, no run any more, and cannot go: {exc}')
        else:
            removed.append(was)
            tell(f'deleted {was}')

    old: list[tuple[float, bool, Path, _Trees]] = []
    for folder in (place / name for name in names):
        if PRUNED_FOLDER.fullmatch(folder.name):
            delete(folder, folder)
            continue
        then, why = -math.inf, None
        try:
            _, then = _tried(lambda folder=folder: look(folder))
        except (OSError, ValueError, _StaysError) as exc:
            why = _reason(exc)
        trees = _trees_in(folder, place, then)
        if why is None and then < oldest:
            # Of two that ended together the red one decides, so it goes last.
            end, red = min((each[1:] for each in trees), default=(then, False))
            old.append((end, red, folder, trees))
            continue
        stay(folder, trees, why)
        kept += why is None
    for *_, folder, trees in sorted(old):
        try:
            if why := held_back(trees):
                raise _StaysError(why)
            aside = _tried(lambda folder=folder: take(folder))
        except (OSError, ValueError, _StaysError) as exc:
            stay(folder, trees, _reason(exc))
            continue
        if aside is None:
            stay(folder, trees)
            kept += 1
        else:
            delete(aside, folder)
    return removed, kept, left


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, _StaysError) else f'it cannot be read or deleted: {exc}'


def _tried[T](act: Callable[[], T]) -> T:
    """What *act* gives, tried a few times while the system refuses it."""
    for _ in range(_TRIES - 1):
        with contextlib.suppress(OSError):
            return act()
        time.sleep(_BETWEEN_TRIES_SECONDS)
    return act()


@contextlib.contextmanager
def _alone(place: Path, tell: Callable[[str], None]) -> Generator[None]:
    """Hold the lock of the one pruning that is at work in the store at *place*, or wait for it.

    Without it two would delete one folder at once, and Windows tells both that they did.
    """
    path = place / PRUNING
    told = False
    while True:
        fd = _tried(lambda: open_file(path, create=True))
        try:
            free = try_lock(fd)
        except OSError:
            free = True  # A file system without locks cannot say.
        # The one before deletes the file, and may have done so since it was opened.
        with contextlib.suppress(OSError):
            if free and os.path.samestat(os.fstat(fd), os.stat(path)):
                break
        if free:
            release(fd)
        else:
            os.close(fd)
            if not told:
                tell(f'another pruning is at work in {place}, and this one waits for it')
            told = True
        time.sleep(_BETWEEN_TRIES_SECONDS)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            remove(fd, path)


def _trees_in(folder: Path, place: Path, then: float) -> _Trees:
    """What ``convoy verify`` may read in *folder*, whose time is *then* where it cannot be read."""
    if _is_link(folder):
        target = Path(os.path.realpath(folder))
        # What is in the store is looked at in its own place. Links in a circle lead nowhere.
        if target.is_relative_to(place) and not _is_link(target):
            return []
    return [(None, then, False) if end is None else end for end in ends_in(folder)]


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _set_aside(folder: Path) -> Path:
    """Take the run *folder* out of the store, whole or not at all; where it is now.

    It gets a name that no reader of the store looks into. An older convoy reads whatever ends in
    ``.json`` in any folder, so the envelope has another name by then. Where the folder cannot be
    renamed, as on Windows while a file in it is open, both have their names and the time again.
    """
    before = os.lstat(folder)
    envelope, hidden = folder / ENVELOPE, folder / ENVELOPE_PART
    has_envelope = os.path.lexists(envelope)
    if has_envelope:
        envelope.replace(hidden)
    try:
        aside = folder.with_name(pruned_name(folder.name))
        while os.path.lexists(aside):
            aside = folder.with_name(pruned_name())
        folder.rename(aside)
    except OSError:
        with contextlib.suppress(OSError):
            if has_envelope:
                _tried(lambda: hidden.rename(envelope))
                os.utime(folder, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise
    return aside


def _delete(folder: Path) -> None:
    for part in _parts_of(folder):
        if part.name == CHECKS:
            part.rmdir()
        else:
            part.unlink()
    folder.rmdir()


def _parts_of(folder: Path) -> list[Path]:
    """Everything in *folder*, which nobody writes any more, in the order to delete it.

    Raises :class:`_StaysError` when it holds anything but what a gate makes.
    """
    _refuse(folder, 'folder')
    names = set(os.listdir(folder))
    own = (CHECKS, ENVELOPE_PART, ENVELOPE, RUNNING, RESULTS)
    _refuse_others(names - set(own))
    for name in own:
        if name in names:
            _refuse(folder / name, 'folder' if name == CHECKS else 'file')
    if is_running(folder):
        raise _StaysError('a gate is still writing it')
    logs = sorted(os.listdir(folder / CHECKS)) if CHECKS in names else []
    _refuse_others({log for log in logs if not LOG_NAME.fullmatch(log)})
    for log in logs:
        _refuse(folder / CHECKS / log, 'file')
    return [
        *(folder / CHECKS / log for log in logs),
        *(folder / name for name in own if name in names),
    ]


def _refuse(part: Path, kind: str) -> None:
    """Leave the folder *part* lies in when it is no *kind* of this account's."""
    fault = fault_of(part, kind)
    if fault is None:
        raise FileNotFoundError(f'{part.name} went away while it was looked at')
    if fault:
        raise _StaysError(f'{part.name} {fault}')


def _refuse_others(names: set[str]) -> None:
    if names:
        raise _StaysError(f'it holds {min(names)!r}, which no gate puts there')


def _last_written(folder: Path) -> float:
    """When the run of *folder* wrote last: the newest ``ts`` of its lines, else the folder's time.

    Lines of an earlier version have no ``ts``. What follows the last line break is a line that was
    cut short, unless it is whole.
    """
    *lines, rest = (folder / RESULTS).read_bytes().split(b'\n')
    newest = None
    for number, line in enumerate([*lines, rest], start=1):
        try:
            entry = json.loads(line)
        except ValueError, RecursionError:
            if number > len(lines):
                break
            entry = None
        if not isinstance(entry, dict):
            raise _StaysError(f'line {number} of {RESULTS} cannot be read, so its age is not known')
        if 'ts' not in entry:
            continue
        try:
            written = datetime.fromisoformat(entry['ts'])
        except TypeError, ValueError:
            written = None
        if written is None or written.utcoffset() is None:
            raise _StaysError(
                f'line {number} of {RESULTS} has no readable ts, so its age is not known'
            )
        newest = written if newest is None else max(newest, written)
    return os.lstat(folder).st_mtime if newest is None else newest.timestamp()
