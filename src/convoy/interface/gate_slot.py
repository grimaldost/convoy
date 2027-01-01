"""The slots of a machine: how many gates run their checks at once, and in which order (shell).

Gates that run side by side slow each other until a limit decides a verdict. So ``convoy gate``,
``convoy_gate`` and the hook run their checks inside a slot, one gate at a time unless the
machine's settings say otherwise (:func:`read_settings`). A caller takes a turn with
:meth:`GateSlots.turn`; the run driver takes none.

Everything here is a file in one folder: the one the accounts of the machine share
(``convoy.interface.machine``), or where there is none one of convoy's per-user directory, named
after the machine and its system. Every question is answered by the lock of a file
(``convoy.interface.file_lock``), never by its content or a recorded pid:

- ``slot-<n>.lock``: slot *n* is taken while this is locked. convoy never deletes or replaces it.
  Others may, so a gate that has locked one makes sure that it still has its name. Its content
  names the holder, for the line another gate prints, and nothing else.
- ``wait-<order>-<made>-<slots>-<token>.lock``: a gate waits while this is locked. *order* sorts
  the queue, *made* is the clock when the file was made, *slots* is how many slots that gate
  may choose from. The gate dates the file anew every few seconds, and makes it again under the
  same name when somebody deleted it. One that is locked and has an old date belongs to a gate
  that was suspended: it is passed over until the gate goes on.
- ``run-<made>-<token>.lock``: a gate runs its checks while this is locked. Its path is what a
  check is told in ``CONVOY_GATE_RUN``, so that a gate the check starts can see that it runs
  inside another one, and does not wait for it.

A gate that dies in any way leaves files that nobody locks. The next one ignores and removes them,
except for a few seconds in which such a file may belong to a gate that has made it and not locked
it yet.

A fault of the queue decides no verdict. Whatever goes wrong with a file of it, the gate runs
without a slot and an advisory says why (ADR-0016). A wait that ends is no fault: the gate runs
without a slot too, unless its caller said that it may not (:class:`NoSlotError`).
"""

import contextlib
import difflib
import json
import os
import platform
import re
import secrets
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from convoy.core.advisory import Advisory
from convoy.core.gate import GateUsageError
from convoy.core.spec import stamp_fault
from convoy.interface.file_lock import is_gone, open_file, release, remove, try_lock

# The settings of one process. They win over the machine's file.
SLOTS_ENV = 'CONVOY_GATE_SLOTS'
WAIT_ENV = 'CONVOY_GATE_WAIT_SECONDS'
# What a gate tells its checks: the path of its ``run-…`` file.
RUN_ENV = 'CONVOY_GATE_RUN'

MACHINE_FILE = 'machine.toml'
_TABLE = 'gate'
_STAMP_KEY = 'convoy_schema'
_SLOTS_KEY = 'slots'
_WAIT_KEY = 'wait_seconds'
_HOOK_KEY = 'hook_waits_for_slot'
_KEYS = (_SLOTS_KEY, _WAIT_KEY, _HOOK_KEY)
_DEFAULT_SLOTS = 1

_FOLDER = 'gate-slots'
# The rights of a file that every account of the machine opens and locks.
_SHARED_MODE = 0o666
# How often a waiting gate looks.
POLL_SECONDS = 0.2
# The age from which a file nobody locks is one its gate left behind.
ABANDONED_AFTER_SECONDS = 5.0
# How often a waiting gate dates its file anew, and the age from which it seems suspended.
SIGN_OF_LIFE_SECONDS = 5.0
SUSPENDED_AFTER_SECONDS = 30.0
# How long a file that another program holds, so that it cannot be opened, is tried again.
OPEN_RETRY_SECONDS = 3.0
_SHORT_PAUSE_SECONDS = 0.01

# How often a file is locked that loses its name in that moment, before that is a fault.
_NAME_TRIES = 5

# More slots than any machine has gates; it keeps the number short in a file name.
_MOST_SLOTS = 1_000_000
_NAMED_HOLDERS = 5

# The place in the queue of a gate that has not joined it: behind every number a name can hold.
_BEHIND_ALL = 10**30

_WAIT_FILE = re.compile(r'wait-([0-9]{1,30})-([0-9]{1,30})-([0-9]{1,7})-[0-9a-f]{12}\.lock')
_RUN_FILE = re.compile(r'run-([0-9]{1,30})-[0-9a-f]{12}\.lock')


class SlotSettingError(GateUsageError):
    """A variable that sets the slots or the wait holds something else than a whole number.

    It comes from the one who started convoy, so the gate is refused before any check runs. The
    same mistake in the machine's file refuses nothing (:func:`read_settings`).
    """


class NoSlotError(Exception):
    """The wait for a slot ended without one, and the caller runs no gate without a slot."""

    def __init__(self, message: str, advisories: tuple[Advisory, ...]) -> None:
        super().__init__(message)
        # What else there is to say of the slots of this machine.
        self.advisories = advisories


class CallerLeftError(GateUsageError):
    """The caller of a gate that was waiting for its slot has gone; no check ran."""


@dataclass(frozen=True)
class SlotSettings:
    """How many gates may run at once (0: no limit) and how long one waits (``None``: no limit)."""

    slots: int = _DEFAULT_SLOTS
    wait_seconds: int | None = None
    # What is wrong with the machine's file, which refuses no gate.
    advisories: tuple[Advisory, ...] = ()
    # Whether a gate of the hook takes a slot at all.
    hook_waits_for_slot: bool = True


@dataclass(frozen=True)
class Turn:
    """What a gate knows when its turn has come."""

    # The seconds it waited, 0 when a slot was free; ``None`` when it runs without one.
    waited_s: float | None = None
    advisories: tuple[Advisory, ...] = ()
    # Set last in the environment of each check; ``None`` takes the variable away.
    check_env: Mapping[str, str | None] = field(default_factory=dict)


def machine_name() -> str:
    """The name of this machine, read here and nowhere else."""
    return platform.node() or 'unnamed'


# --- the settings ---------------------------------------------------------------------------


def read_settings(home: Path | None, env: Mapping[str, str]) -> SlotSettings:
    """The settings of ``machine.toml`` in *home* under the variables of *env*, which win.

    *home* is the folder the accounts of the machine share, or else the account's own: one file is
    read and never both. What is wrong with it is told also when the variables set its values. A
    wrong value in a variable raises :class:`SlotSettingError`; an empty one counts as unset.
    """
    values, advisories = ({}, ()) if home is None else _machine_file(home / MACHINE_FILE)
    slots, wait = _from_env(env, SLOTS_ENV), _from_env(env, WAIT_ENV)
    return SlotSettings(
        slots=values.get(_SLOTS_KEY, _DEFAULT_SLOTS) if slots is None else slots,
        wait_seconds=values.get(_WAIT_KEY) if wait is None else wait,
        hook_waits_for_slot=bool(values.get(_HOOK_KEY, True)),
        advisories=advisories,
    )


def _from_env(env: Mapping[str, str], name: str) -> int | None:
    value = env.get(name)
    if not value:
        return None
    try:
        if re.fullmatch('[0-9]+', value):
            return int(value)
    except ValueError:
        pass  # more digits than Python reads
    raise SlotSettingError(f'${name}={value[:80]} is not a whole number, 0 or more')


def _machine_file(path: Path) -> tuple[dict[str, int], tuple[Advisory, ...]]:
    """The usable values of the machine's file, and what is wrong with the rest of it."""
    try:
        data = tomllib.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError, NotADirectoryError:
        return {}, ()
    except (OSError, ValueError, RecursionError) as exc:
        return {}, (_about_the_file(path, f'cannot be read, so it counts as absent: {exc}'),)
    top = (_TABLE, _STAMP_KEY)
    advisories = [_unread(path, 'top level', name, top) for name in data if name not in top]
    # The values of a file with a stamp this convoy cannot read are still taken: nothing
    # written in this file refuses a gate.
    if _STAMP_KEY in data and (wrong := stamp_fault(data[_STAMP_KEY])):
        advisories.append(_about_the_file(path, wrong))
    table = data.get(_TABLE, {})
    if not isinstance(table, dict):
        advisories.append(
            _about_the_file(path, f'[{_TABLE}] is not a table, so it counts as absent')
        )
        table = {}
    values: dict[str, int] = {}
    for name, value in table.items():
        if name not in _KEYS:
            advisories.append(_unread(path, f'[{_TABLE}]', name, _KEYS))
        elif name == _HOOK_KEY:
            if isinstance(value, bool):
                values[name] = value
                continue
            wrong = f'[{_TABLE}] {name} is not true or false, so it counts as absent'
            advisories.append(_about_the_file(path, wrong))
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            wrong = f'[{_TABLE}] {name} is not a whole number, 0 or more, so it counts as absent'
            advisories.append(_about_the_file(path, wrong))
        else:
            values[name] = value
    return values, tuple(advisories)


def _about_the_file(path: Path, message: str) -> Advisory:
    return Advisory(kind='slot', where=MACHINE_FILE, message=f'{path}: {message}')


def _unread(path: Path, where: str, name: str, known: tuple[str, ...]) -> Advisory:
    """What a series file gets for a key convoy does not read, with the file named."""
    message = f'{path}: convoy does not read the key {name!r}'
    if near := difflib.get_close_matches(name, known, n=1, cutoff=0.7):
        message += f'; did you mean {near[0]!r}?'
    return Advisory(kind='spec', where=f'{MACHINE_FILE} {where}', message=message)


# --- the files of the queue -----------------------------------------------------------------


@dataclass(frozen=True, order=True)
class _Waiting:
    """A gate in the queue. They sort by when they began to wait."""

    order: int
    made: int
    slots: int
    path: Path


class _Patience:
    """Opens files of the queue, trying one again for a while when another program holds it.

    *mode* is that of a file it makes, as :func:`~convoy.interface.file_lock.open_file` takes it.
    """

    def __init__(self, mode: int | None = None) -> None:
        self._mode = mode
        self._refused_since: dict[Path, float] = {}
        # Why each file that cannot be opened now was refused.
        self.refusals: dict[Path, PermissionError] = {}

    def open(self, path: Path, *, create: bool = False) -> int | None:
        """The descriptor; ``None`` for a file to try again later; ``OSError`` once it is late."""
        try:
            fd = open_file(path, create=create, mode=self._mode)
        except PermissionError as exc:
            self.refusals[path] = exc
            since = self._refused_since.setdefault(path, time.monotonic())
            if time.monotonic() - since >= OPEN_RETRY_SECONDS:
                raise
            return None
        self._refused_since.pop(path, None)
        self.refusals.pop(path, None)
        return fd


def _is_abandoned(made: int, now: int) -> bool:
    """Whether a file nobody locks, *made* at that clock, is no longer about to be locked.

    In either direction: after the clock was set back, a file may be dated in the future.
    """
    return abs(now - made) > ABANDONED_AFTER_SECONDS * 1e9


def _lock_if_free(fd: int) -> bool:
    """Lock *fd*, or close it; an error closes it too."""
    try:
        if try_lock(fd):
            return True
    except OSError:
        os.close(fd)
        raise
    os.close(fd)
    return False


def _is_locked(fd: int) -> bool:
    """Whether another opening of the file holds its lock; closes *fd*.

    Nobody holds that of a file that is gone: a gate deletes its own when it ends.
    """
    try:
        if not _lock_if_free(fd):
            return True
    except OSError as exc:
        if is_gone(exc):
            return False
        raise
    release(fd)
    return False


def _date_of(fd: int) -> int:
    """When the open file was dated last. An error closes *fd*."""
    try:
        return os.fstat(fd).st_mtime_ns
    except OSError:
        os.close(fd)
        raise


def _has_its_name(fd: int, path: Path) -> bool:
    """Whether *path* still names the file open as *fd*, and not another one or none.

    An error that says anything else than that the file is gone is raised, and leaves *fd* open.
    """
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except OSError as exc:
        if is_gone(exc):
            return False
        raise


def _make_locked(path: Path, mode: int | None = None) -> int:
    """Make the new file *path*, with the rights *mode*, and lock it.

    Others may remove it between the two steps, once it looks abandoned. Then it is made again.
    """
    for _ in range(_NAME_TRIES):
        fd = open_file(path, new=True, mode=mode)
        locked = False
        try:
            locked = _lock_new(fd, path)
        finally:
            if not locked:
                _leave(fd, path)
        if locked:
            return fd
    raise _never_keeps_its_name(path)


def _lock_new(fd: int, path: Path) -> bool:
    """Lock the gate's own new file; ``False`` when it was removed before that.

    Another gate may be asking in the same moment whether it is locked, which takes the lock for
    an instant, so this tries for a while.
    """
    since = time.monotonic()
    try:
        while not try_lock(fd):
            if time.monotonic() - since >= OPEN_RETRY_SECONDS:
                raise OSError(f'{path} could not be locked')
            time.sleep(_SHORT_PAUSE_SECONDS)
    except OSError as exc:
        if is_gone(exc):
            return False
        raise
    return _has_its_name(fd, path)


def _never_keeps_its_name(path: Path) -> OSError:
    return OSError(f'{path} is removed or replaced each time it is locked')


def _leave(fd: int, path: Path) -> None:
    """Give a file back and remove it. One that cannot be removed is no longer locked."""
    release(fd)
    since = time.monotonic()
    while True:
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            # Another gate is looking at it, which Windows answers with a refusal.
            if time.monotonic() - since < 1.0:
                time.sleep(_SHORT_PAUSE_SECONDS)
                continue
        except OSError:
            pass
        return


def _remove_if_abandoned(path: Path, made: int) -> None:
    if not _is_abandoned(made, time.time_ns()):
        return
    with contextlib.suppress(OSError):
        fd = open_file(path)
        if _lock_if_free(fd):
            remove(fd, path)


def _queue(folder: Path) -> list[_Waiting]:
    """The waiting files, whether or not somebody still locks them, the first in line first."""
    return sorted(
        _Waiting(int(match[1]), int(match[2]), int(match[3]), folder / name)
        for name in os.listdir(folder)
        if (match := _WAIT_FILE.fullmatch(name))
    )


@contextmanager
def _in_line(
    folder: Path, slots: int, mode: int | None
) -> Generator[tuple[_Waiting, Callable[[], bool]]]:
    """Stand at the end of the queue for the ``with`` block: the place, and what keeps it.

    The second is for each look. When somebody deleted the gate's file it makes it again, under the
    same name and so at the same place, and says that it did. Until that look the gate is not in
    the queue, and one that comes then may pass it.
    """
    now = time.time_ns()
    # Behind everybody, also behind a gate that came before the clock was set back.
    order = max([now, *(waiting.order + 1 for waiting in _queue(folder))])
    path = folder / f'wait-{order}-{now}-{slots}-{secrets.token_hex(6)}.lock'
    fd = _make_locked(path, mode)

    def keep() -> bool:
        nonlocal fd
        if _has_its_name(fd, path):
            return False
        nameless, fd = fd, _make_locked(path, mode)
        release(nameless)
        return True

    try:
        yield _Waiting(order, now, slots, path), keep
    finally:
        _leave(fd, path)


def _show_life(path: Path, shown: int) -> int:
    """Date the gate's own waiting file anew if *shown* is a while ago; the time it was last done.

    By the clock the other gates compare with. So when that clock was set, or the machine slept,
    the next look puts the date right, and until then only the order may suffer.
    """
    now = time.time_ns()
    if abs(now - shown) < SIGN_OF_LIFE_SECONDS * 1e9:
        return shown
    # Where a file's time cannot be set, the gate loses its place after a while, and no more.
    with contextlib.suppress(OSError):
        os.utime(path, ns=(now, now))
    return now


def _still_waits(waiting: _Waiting, patience: _Patience) -> bool:
    """Whether the gate of a waiting file still looks for a slot.

    A file its gate left behind is removed. That of a suspended gate stays, and holds its place
    again once the gate goes on. A gate that leaves the queue deletes its file, and may do so at
    any moment, also when the file is open here.
    """
    try:
        fd = patience.open(waiting.path)
        if fd is None:
            return True
        dated = _date_of(fd)
        free = _lock_if_free(fd)
    except OSError as exc:
        if is_gone(exc):
            return False
        raise
    if not free:
        return abs(time.time_ns() - dated) <= SUSPENDED_AFTER_SECONDS * 1e9
    if not _is_abandoned(waiting.made, time.time_ns()):
        try:
            return _has_its_name(fd, waiting.path)
        finally:
            release(fd)
    with contextlib.suppress(OSError):
        remove(fd, waiting.path)
    return False


def _slot_path(folder: Path, number: int) -> Path:
    return folder / f'slot-{number}.lock'


def _lock_slot(path: Path, patience: _Patience) -> int | None:
    """Lock the file of a slot; ``None`` when it is taken or cannot be opened now.

    A file that lost its name between the opening and the lock is no slot: the next gate would
    make a new one and hold that. So this one opens it again, and an ``OSError`` ends the trying.
    """
    for _ in range(_NAME_TRIES):
        fd = patience.open(path, create=True)
        if fd is None or not _lock_if_free(fd):
            return None
        named = False
        try:
            named = _has_its_name(fd, path)
        finally:
            if not named:
                release(fd)
        if named:
            return fd
    raise _never_keeps_its_name(path)


def _try_slots(folder: Path, mine: _Waiting, patience: _Patience) -> int | None:
    """Lock a slot that no gate before *mine* could take; ``None`` when there is none now.

    A gate chooses among the slots from 1 to its own number of them. So one that waits with
    fewer slots holds back only those, and a later gate that may use more takes one of the rest.
    """
    held_back = 0
    for earlier in _queue(folder):
        if earlier >= mine or held_back >= mine.slots:
            break
        if earlier.slots > held_back and _still_waits(earlier, patience):
            held_back = earlier.slots
    for number in range(held_back + 1, mine.slots + 1):
        fd = _lock_slot(_slot_path(folder, number), patience)
        if fd is not None:
            return fd
    return None


def _sign(fd: int, series_id: str, workspace: Path) -> None:
    """Write who holds the slot into its file, for the line a waiting gate prints."""
    text = json.dumps(
        {
            'machine': machine_name(),
            'pid': os.getpid(),
            'series': series_id,
            'workspace': str(workspace),
            'since': datetime.now(UTC).isoformat(timespec='seconds'),
        }
    )
    with contextlib.suppress(OSError):
        _write(fd, text.encode('utf-8'))


def _write(fd: int, content: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, content)
    os.ftruncate(fd, len(content))


def _give_back(fd: int) -> None:
    with contextlib.suppress(OSError):
        _write(fd, b'')
    release(fd)


def _holder(path: Path) -> str:
    """The holder a slot's file names; ``''`` when it names none that can be read."""
    try:
        with path.open('rb') as file:
            content: Any = json.loads(file.read(16_384))
        text = (
            f'process {content["pid"]} on {content["machine"]} (series {content["series"]}, '
            f'workspace {content["workspace"]}, since {content["since"]})'
        )
    except OSError, ValueError, KeyError, TypeError, RecursionError:
        return ''
    return ''.join(char if char.isprintable() else '?' for char in text)


def _clear_away(folder: Path) -> None:
    """Remove what gates that died left in the queue."""
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if match := _WAIT_FILE.fullmatch(name):
                _remove_if_abandoned(folder / name, int(match[2]))
            elif match := _RUN_FILE.fullmatch(name):
                _remove_if_abandoned(folder / name, int(match[1]))


def _same_fault(one: OSError, other: OSError | None) -> bool:
    return type(one) is type(other) and one.errno == getattr(other, 'errno', None)


# --- a turn ---------------------------------------------------------------------------------


class GateSlots:
    """Takes the turns of the gates one caller runs.

    *shared* is the folder of the slots of every account of the machine. Without one the gates of
    the account take turns alone, in a folder of *home*, convoy's per-user directory (``None``
    when it cannot be determined), and a gate that asks for a slot says *alone*, when it is given,
    in an advisory. *run* is the value of ``CONVOY_GATE_RUN`` convoy was started with. *tell* gets a
    line when a wait begins and when it ends, and each advisory; without it nothing is said. *left*
    is set when the caller has gone: a gate that waits then leaves the queue and runs no check.
    """

    def __init__(
        self,
        home: Path | None,
        settings: SlotSettings,
        *,
        shared: Path | None = None,
        alone: str = '',
        run: str = '',
        tell: Callable[[str], None] | None = None,
        left: threading.Event | None = None,
    ) -> None:
        self._home = home
        self._shared = shared
        self._mode = None if shared is None else _SHARED_MODE
        self._alone = alone
        self._settings = settings
        self._slots = min(settings.slots, _MOST_SLOTS)
        self._run = run
        self._tell = tell
        self._left = left

    @contextmanager
    def turn(
        self,
        series_id: str,
        workspace: Path,
        *,
        longest: float | None = None,
        only_with_a_slot: bool = False,
    ) -> Generator[Turn]:
        """Wait for a slot, hold it for the ``with`` block, and say what the wait came to.

        Waits as the settings say, and at most *longest* seconds. A gate that a check of another
        gate started takes no slot and does not wait. Nor does one that has waited long enough or
        that finds no usable queue: it runs without a slot, and an advisory says so. Another says
        so when the gates its checks start cannot know this one. Nothing of the queue raises,
        except :class:`CallerLeftError` and, when the caller asks for *only_with_a_slot* and the
        wait has ended without one, :class:`NoSlotError`.
        """
        advisories = [*self._settings.advisories]
        for advisory in advisories:
            self._say(advisory.message)

        def remark(message: str) -> None:
            advisories.append(Advisory(kind='slot', where='gate slot', message=message))
            self._say(message)

        with ExitStack() as held:
            inside, waited, trouble = False, None, ''
            fault: OSError | None = None
            try:
                inside = self._runs_inside_another()
                if self._slots and not inside:
                    if self._alone:
                        remark(self._alone)
                    waited, trouble = self._take(held, series_id, workspace, longest)
                    if trouble and only_with_a_slot:
                        raise NoSlotError(trouble, tuple(advisories))
            except OSError as exc:
                fault = exc
                trouble = f'no slot can be managed, so the gate runs without one: {exc}'
            if trouble:
                remark(trouble if fault else f'{trouble}, so the gate runs without one')
            # Without a file of its own, a gate inside another passes that one's on.
            run = self._run if inside else None
            try:
                run = self._announce(held, once=inside or fault is not None)
            except OSError as exc:
                if not inside and not _same_fault(exc, fault):
                    remark(
                        'the file that tells a gate started by a check about this one cannot be '
                        f'made, so such a gate waits like any other: {exc}'
                    )
            self._stop_if_the_caller_left()
            yield Turn(waited, tuple(advisories), {RUN_ENV: run})

    def _take(
        self, held: ExitStack, series_id: str, workspace: Path, longest: float | None
    ) -> tuple[float | None, str]:
        """The seconds waited for the slot now in *held*, or why the wait ended without one."""
        limits = [limit for limit in (self._settings.wait_seconds, longest) if limit is not None]
        limit = min(limits, default=None)
        folder = self._folder()
        began = time.monotonic()
        patience = _Patience(self._mode)
        had_to_wait = False
        waited = 0.0
        self._stop_if_the_caller_left()
        # A gate that finds a slot at once never stands in line. While it stood there, choosing,
        # one that comes in the same moment would wait behind it with another slot free.
        slot = _try_slots(folder, _Waiting(_BEHIND_ALL, 0, self._slots, folder), patience)
        if slot is not None:
            held.callback(_give_back, slot)
        else:
            with _in_line(folder, self._slots, self._mode) as (mine, keep):
                shown = 0
                while True:
                    self._stop_if_the_caller_left()
                    if keep():
                        shown = 0  # the new file has the date the file system gave it
                    shown = _show_life(mine.path, shown)
                    slot = _try_slots(folder, mine, patience)
                    waited = time.monotonic() - began
                    if slot is not None:
                        held.callback(_give_back, slot)
                        break
                    if limit is not None and waited >= limit:
                        # A slot whose file cannot be opened is a fault of the queue, and a short
                        # limit must not make it look like a slot that is taken.
                        for path, refusal in patience.refusals.items():
                            if path.name.startswith('slot-'):
                                raise refusal
                        return None, f'waited {waited:.1f} s and no slot came free'
                    if not had_to_wait:
                        had_to_wait = True
                        self._say(f'waiting for a slot of this machine, {self._taken_by(folder)}')
                    # Compared before it is subtracted: a limit may be too large for a float.
                    ends_first = limit is not None and waited + POLL_SECONDS > limit
                    self._pause(limit - waited if limit and ends_first else POLL_SECONDS)
        _sign(slot, series_id, workspace)
        if not had_to_wait:
            return 0.0, ''
        self._say(f'waited {waited:.1f} s for a slot')
        return max(round(waited, 3), 0.001), ''

    def _folder(self) -> Path:
        if self._shared is not None:
            return self._shared  # never made here: who may use it is set when it is made
        if self._home is None:
            raise OSError("the folder of convoy's settings cannot be determined")
        name = re.sub(r'[^A-Za-z0-9._-]', '_', machine_name())[:80]
        folder = self._home / _FOLDER / f'{name}-{sys.platform}'
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _taken_by(self, folder: Path) -> str:
        numbers = range(1, min(self._slots, _NAMED_HOLDERS) + 1)
        holders = [text for n in numbers if (text := _holder(_slot_path(folder, n)))]
        return f'held by {"; ".join(holders)}' if holders else 'held by another gate'

    def _announce(self, held: ExitStack, *, once: bool) -> str:
        """Lock this gate's own ``run-…`` file while *held* lasts, and return its path.

        What cannot be made is tried again for a while, unless *once*: a gate that a check starts
        would otherwise wait for this one, until the limit of that check.
        """
        since = time.monotonic()
        while True:
            try:
                folder = self._folder()
                path = folder / f'run-{time.time_ns()}-{secrets.token_hex(6)}.lock'
                fd = _make_locked(path, self._mode)
                break
            except OSError:
                if once or time.monotonic() - since >= OPEN_RETRY_SECONDS:
                    raise
            self._stop_if_the_caller_left()
            self._pause(POLL_SECONDS)
        held.callback(_leave, fd, path)
        _clear_away(folder)
        return str(path)

    def _runs_inside_another(self) -> bool:
        """Whether the gate whose check started this one still runs.

        A value that names no file of a run, or one nobody locks, is left over or made up. The file
        may lie in another home than this gate's: the gate in between may have been given its own.
        """
        path = Path(self._run)
        if not path.is_absolute() or not _RUN_FILE.fullmatch(path.name):
            return False
        patience = _Patience()
        while True:
            try:
                fd = patience.open(path)
            except PermissionError:
                raise
            except OSError, ValueError:
                return False
            if fd is not None:
                return _is_locked(fd)
            self._stop_if_the_caller_left()
            self._pause(POLL_SECONDS)

    def _pause(self, seconds: float) -> None:
        if self._left is None:
            time.sleep(seconds)
        else:
            self._left.wait(seconds)

    def _stop_if_the_caller_left(self) -> None:
        if self._left is not None and self._left.is_set():
            raise CallerLeftError('the caller left while the gate waited; no check ran')

    def _say(self, message: str) -> None:
        if self._tell is not None:
            self._tell(f'gate slot: {message}')
