"""The store of an account: where its gates record, and what says so (shell).

A store is the folder that holds the run folders (``convoy.interface.gate_record``). It belongs to
one account. Every command that reads or writes it finds it by one rule, :func:`store_of`: what
``$CONVOY_GATE_LOG_ROOT`` names, else ``store`` of the account's file, else ``store/`` in convoy's
per-user directory.

The account's file is ``config.toml`` in that directory. Unlike the file of the machine it refuses:
an unknown key or a wrong value in it is a usage refusal of each command that reads it, since a
``record`` misspelt would leave records that somebody meant not to have.

What a check prints may carry secrets, and the store holds all of it.
"""

import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from convoy.core.spec import SpecError, reject_unknown_keys, stamp_fault
from convoy.interface.gate_record import GateRecorder, Store
from convoy.interface.gate_service import HomeUnknownError, convoy_home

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


class AccountFileError(SpecError):
    """The account's file cannot be read, or holds a key or a value convoy does not take."""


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
