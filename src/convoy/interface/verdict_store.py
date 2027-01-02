"""The store of an account: where its gates record, what says so, and the pruning (shell).

A store is the folder that holds the run folders (``convoy.interface.gate_record``). It belongs to
one account. Every command that reads or writes it finds it by one rule, :func:`store_of`: what
``$CONVOY_GATE_LOG_ROOT`` names, else ``store`` of the account's file, else ``store/`` in convoy's
per-user directory.

The account's file is ``config.toml`` in that directory. Unlike the file of the machine it refuses:
an unknown key or a wrong value in it is a usage refusal of each command that reads it, since a
``record`` misspelt would leave records that somebody meant not to have.

What a check prints may carry secrets, and the store holds all of it.

Only :func:`prune` deletes from a store, and for good. So it takes nothing for granted: it deletes a
folder that has the name of a run folder and holds nothing but what a gate puts in one, and leaves
everything else and says why. It follows no link, and trusts no age that it cannot read. It begins
with the oldest run, since a later red answers an older green (``convoy verify``), and ends at one
that it cannot delete: wherever it stops, no run went before an older one that had to go too. Only
what is not to be deleted, or has no age that it can read, stays without the newer ones.
"""

import contextlib
import json
import os
import stat
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from convoy.core.gate import GateUsageError
from convoy.core.spec import SpecError, reject_unknown_keys, stamp_fault
from convoy.interface.gate_record import (
    CHECKS,
    ENVELOPE,
    ENVELOPE_PART,
    LOG_NAME,
    RESULTS,
    RUN_FOLDER,
    RUNNING,
    GateRecorder,
    Store,
    is_running,
)
from convoy.interface.gate_service import HomeUnknownError, convoy_home
from convoy.interface.machine import fault_of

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


class _NotNowError(OSError):
    """A run folder cannot be deleted now, and may be when it is tried again; says why.

    It holds no result that could answer for a tree, so it holds up no newer run either.
    """


# How often a folder is tried that could not be read or deleted, and the seconds between two tries.
# Another pruning may have been at it, which has a file open for a moment.
_TRIES = 5
_BETWEEN_TRIES_SECONDS = 0.1


def prune(env: Mapping[str, str], tell: Callable[[str], None] = lambda _: None) -> Pruned:
    """Delete for good the run folders of the store that are older than ``store_keep_days``.

    The default limit applies where the account has no file or its file does not have the key.
    The age of a run is that of the newest line of its ``results.jsonl``, else that of its folder,
    and the oldest goes first. One that cannot be deleted ends the pruning, and the newer ones stay
    with it. *tell* is given a line for the limit, and one for each folder as soon as it is deleted
    or left. What another pruning takes away meanwhile is not told as left.

    Raises, with nothing deleted: :class:`AccountFileError` for an account's file that cannot be
    used; :class:`StoreError` when the place of that file is not known, and for a store that is a
    link, belongs to another account or cannot be read.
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
    try:
        place = store.place()
        fault = fault_of(place, 'folder')
        if fault:
            raise StoreError(
                f'{store.name}: {place} {fault}, so nothing was deleted; name the folder itself'
            )
        if fault is not None:
            place = place.resolve()
        names = [] if fault is None else os.listdir(place)
    except (OSError, ValueError) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError(f'{store.name} cannot be read, so nothing was deleted: {exc}') from exc
    tell(f'{_KEEP_KEY} is {limit}, {origin}')
    oldest = None if days is None else time.time() - min(days, _MOST_DAYS) * _SECONDS_OF_A_DAY
    written: dict[Path, float] = {}
    # The time of each folder after a deletion in it that failed, which set that time anew.
    changed: dict[Path, float] = {}
    removed: list[Path] = []
    fresh: list[Path] = []
    left: dict[Path, str] = {}

    def is_old(then: float) -> bool:
        return oldest is not None and then < oldest

    def look(folder: Path) -> tuple[list[Path], float]:
        """What is to be deleted of *folder*, and its age, which is read last."""
        parts = _parts_of(folder)
        then = _last_written(folder) if parts else os.lstat(folder).st_mtime
        if then == changed.get(folder):
            then = written[folder]
        if not parts and not is_old(then):
            # Or of one that another pruning has just emptied, and is gone at the next try.
            raise _NotNowError('it is empty, and may be the folder of a gate that is starting')
        return parts, then

    def note(folder: Path) -> None:
        written[folder] = look(folder)[1]

    def delete(folder: Path) -> None:
        # Looked at anew, and at each try: a gate may have been given the folder meanwhile.
        parts, then = look(folder)
        if not is_old(then):
            fresh.append(folder)
            return
        try:
            _delete(folder, parts)
        except OSError:
            with contextlib.suppress(OSError):
                changed[folder] = os.lstat(folder).st_mtime
            raise
        removed.append(folder)
        tell(f'deleted {folder}')

    def leave(folders: Mapping[Path, str]) -> None:
        for folder in sorted(folders):
            if not _is_gone(folder):
                left[folder] = folders[folder]
                tell(f'left {folder}: {folders[folder]}')

    stay, unread = _for_each([place / name for name in names], note)
    leave(stay | unread)
    old = [folder for folder, then in written.items() if is_old(then)]
    old.sort(key=lambda folder: (written[folder], folder.name))
    for position, folder in enumerate(old, start=1):
        stay, stuck = _for_each([folder], delete)
        leave(stay | stuck)
        if stuck:
            reason = f'its turn comes after {folder.name}, which could not be deleted'
            leave(dict.fromkeys(old[position:], reason))
            break
    # Another pruning may have emptied one meanwhile, whose time was then new for a moment.
    kept = len(written) - len(old) + sum(not _is_gone(folder) for folder in fresh)
    return Pruned(place, days, limit_from, tuple(removed), kept, tuple(sorted(left.items())))


def _for_each(
    folders: list[Path], act: Callable[[Path], None]
) -> tuple[dict[Path, str], dict[Path, str]]:
    """Do *act* for each of *folders*, and again a few times where it fails.

    The reason of each that stays, and that of each that could not be read or deleted.
    """
    stay: dict[Path, str] = {}
    failed: dict[Path, Exception] = {}
    for tries_left in reversed(range(_TRIES)):
        failed = {}
        for folder in folders:
            try:
                act(folder)
            except _StaysError as exc:
                stay[folder] = str(exc)
            except (OSError, ValueError) as exc:
                failed[folder] = exc
        folders = [folder for folder in failed if not _is_gone(folder)]
        if not folders or not tries_left:
            break
        time.sleep(_BETWEEN_TRIES_SECONDS)
    stuck: dict[Path, str] = {}
    for folder in folders:
        exc = failed[folder]
        if isinstance(exc, _NotNowError):
            stay[folder] = str(exc)
        else:
            stuck[folder] = f'it could not be read or deleted whole: {exc}'
    return stay, stuck


def _is_gone(folder: Path) -> bool:
    """Whether nothing is there any more, not even something that cannot be looked at."""
    try:
        os.lstat(folder)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _parts_of(folder: Path) -> list[Path]:
    """Everything in *folder*, a run folder that nobody writes any more, in the order to delete it.

    Raises :class:`_StaysError` for what is not one: a run folder is known by its name, and by
    holding the lines of a gate and nothing but what a gate makes. An empty one is what is left of
    a pruning that could not delete the folder itself, or of a gate that had only begun.
    """
    if not RUN_FOLDER.fullmatch(folder.name):
        raise _StaysError('it is not named as a run folder is')
    _refuse(folder, 'folder')
    names = set(os.listdir(folder))
    if not names:
        return []
    if RESULTS not in names:
        raise _StaysError(f'it has no {RESULTS}, so it is not a run folder')
    own = (CHECKS, ENVELOPE_PART, ENVELOPE, RUNNING, RESULTS)
    _refuse_others(names - set(own))
    for name in own:
        if name in names:
            _refuse(folder / name, 'folder' if name == CHECKS else 'file')
    if is_running(folder):
        raise _NotNowError('a gate is still writing it')
    logs = sorted(os.listdir(folder / CHECKS)) if CHECKS in names else []
    _refuse_others({log for log in logs if not LOG_NAME.fullmatch(log)})
    for log in logs:
        _refuse(folder / CHECKS / log, 'file')
    # The lines last: a folder of which only a part could be deleted is still known by them.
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


def _delete(folder: Path, parts: list[Path]) -> None:
    """Delete *parts*, all that a gate left in *folder*, and then the folder when it is empty."""
    for part in parts:
        if part.name == CHECKS:
            part.rmdir()
        else:
            part.unlink()
    try:
        folder.rmdir()
    except OSError as exc:
        raise _NotNowError(
            f'its content is gone, and the folder itself could not be deleted: {exc}'
        ) from exc
