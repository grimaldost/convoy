"""The folder a gate run leaves behind (shell).

A verdict keeps about two thousand characters of what a check said, and a gate that is
stopped returns none at all. ``convoy gate``, ``convoy_gate`` and the hook therefore record each
run in a folder of its own, outside the workspace:

- ``checks/<NN>-<name>.log``: the whole output of a check that ran, and
  ``<NN>-<name>.run<K>.log`` that of its K-th run when it was repeated;
- ``results.jsonl``: one line per finished run of a check, written before the next one starts;
- ``envelope.json``: the full envelope, absent when the gate did not reach its end;
- ``running.lock``: in a folder that has the name of one in the store, whoever named it, locked
  while the gate writes there and gone once it has ended. One that a stopped gate left is locked by
  nobody.

The folder is a new one in the store of the account (``convoy.interface.verdict_store``, which
says where that is and prunes it), or the one a caller named. The record serves the reader and
never the verdict. A folder the caller named and that cannot be used is refused before any check
runs; after that, no failure here changes a result. What was written survives the end of the
process, not a loss of power: nothing is synced to the disk. The run driver asks for no record.
A gate deletes no run folder (ADR-0013).
"""

import contextlib
import errno
import json
import os
import re
import secrets
import string
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from convoy.core.advisory import Advisory
from convoy.core.coverage import definition
from convoy.core.gate import CheckResult, CheckRun, LogDirError
from convoy.interface.file_lock import open_file, release, remove, try_lock
from convoy.interface.fs_probe import lies_inside, working_tree_of
from convoy.interface.proc import TEXT_ENCODING, TEXT_ERRORS

_FOLDER_PREFIX = 'convoy-gate-'
_NAME_LETTERS = f'{string.ascii_lowercase}{string.digits}_'
_RANDOM_LETTERS = 8
# The name of a run folder in the store.
RUN_FOLDER = re.compile(f'{re.escape(_FOLDER_PREFIX)}[{_NAME_LETTERS}]{{{_RANDOM_LETTERS}}}')
# The name of one that a pruning took out of the store and has yet to delete. Nobody reads it. It is
# no longer than the other, or Windows might not delete a file in it whose path it only just takes.
_PRUNED_PREFIX = 'convoy-gone-'
PRUNED_FOLDER = re.compile(f'{re.escape(_PRUNED_PREFIX)}[{_NAME_LETTERS}]{{{_RANDOM_LETTERS}}}')
# How often another name is tried for one that is taken.
_NAME_TRIES = 5
CHECKS = 'checks'
RESULTS = 'results.jsonl'
ENVELOPE = 'envelope.json'
# The name of the envelope while it is written.
ENVELOPE_PART = f'{ENVELOPE}.tmp'
RUNNING = 'running.lock'
# The first field of every results line. As in the telemetry, a field added later keeps it.
_RESULTS_SCHEMA_VERSION = 2

_UNSAFE_IN_A_NAME = re.compile(r'[^A-Za-z0-9._-]')
# The longest part of a check's name in the name of its log, and the longest name of a log. Short
# enough that a log in the store stays, for most homes, inside the 260 characters Windows allows a
# path by default. What is stated of them in the formats document is held by a test.
_NAME_CHARS = 60
LONGEST_LOG_NAME = 80
LOG_NAME = re.compile(r'[0-9]{2,}-[A-Za-z0-9._-]*\.log')
# From here on Windows refuses a path, unless the machine and the program allow long ones.
_LONG_ON_WINDOWS = 260


def check_entry(result: CheckResult) -> dict[str, Any]:
    """What the envelope says of one check; a line of ``results.jsonl`` says it of one run."""
    return {
        'name': result.check.name,
        'passed': result.passed,
        'blocking': result.check.blocking,
        'independent': result.check.independent,
        'phases': list(result.check.phases),
        'exit_code': result.exit_code,
        'timed_out': result.timed_out,
        'timeout_seconds': result.timeout_seconds,
        'pin_failed': result.pin_failed,
        'class': result.outcome_class,
        'killed_by': result.killed_by,
        'survivor': result.survivor,
        'runs': [_run_entry(run) for run in result.runs],
        'not_repeated': result.not_repeated,
        'detail': result.detail,
        'command': result.check.run,
        'definition': definition(result.check),
        'env_names': sorted(result.check.env),
        'duration_s': result.duration_s,
        'output_tail': result.output_tail,
        'output_truncated': result.output_truncated,
        'output_path': result.output_path,
    }


def _run_entry(run: CheckRun) -> dict[str, Any]:
    """One object of the ``runs`` of a check's entry."""
    return {
        'passed': run.passed,
        'class': run.outcome_class,
        'exit_code': run.exit_code,
        'duration_s': run.duration_s,
        'killed_by': run.killed_by,
        'survivor': run.survivor,
        'output_path': run.output_path,
    }


@dataclass(frozen=True)
class Store:
    """The folder in which the run folders are made that no caller named.

    *name* is what a message calls it. *in_the_home* is the default one, a part of convoy's
    per-user directory: that one may lie in the repository that is judged, where git has to ignore
    it, and the store with it. A store somebody chose may not.
    """

    folder: Path
    name: str
    in_the_home: bool = False

    def place(self) -> Path:
        """Its absolute path, as written: no link is followed. ``OSError`` when it has none."""
        return from_home(self.folder).absolute()


class GateRecorder:
    """Records one gate run, in the folder *named* or in a new one in the *store*.

    *store* may be a text instead, which says why there is none. *unrecorded* says why this gate
    leaves no record at all, whatever the other two are.

    ``run_gate`` opens and closes it and the runner reports each run of a check to it. The caller,
    who shapes the envelope, hands that over last. Without a folder every call does nothing.

    *tell* is given each line somebody should read while the gate runs: the folder's path and
    every advisory. Without it the recorder is silent and its caller has the advisories alone,
    which is what a server needs: its host may never read what it writes to stderr, and once
    that pipe is full a write waits for ever.
    """

    def __init__(
        self,
        named: Path | None = None,
        *,
        store: Store | str = 'nobody said where the store is',
        unrecorded: str = '',
        tell: Callable[[str], None] | None = None,
    ) -> None:
        self._named = named
        self._store = store
        self._unrecorded = unrecorded
        self._tell = tell
        self._folder: Path | None = None
        # The file that is locked while this run is written.
        self._running: int | None = None
        # Each log that was written, with its size.
        self._logs: dict[Path, int] = {}
        # Why each file of the folder is missing or incomplete, by its path inside it.
        self._lost: dict[str, str] = {}
        # Every line so far, and how much of them the file held after the last write: the next
        # one starts there, so it also repairs one that failed.
        self._results = bytearray()
        self._results_written = 0

    @property
    def log_dir(self) -> str | None:
        """The absolute path of the run's folder; ``None`` while, or when, there is none."""
        return None if self._folder is None else str(self._folder)

    @property
    def records(self) -> bool:
        """Whether a folder is meant to be left; ``False`` when it was said that none is."""
        return not self._unrecorded

    def open(self, workspace: Path) -> tuple[Advisory, ...]:
        """Make the folder and tell its path; the advisory when the gate runs without one.

        Raises :class:`~convoy.core.gate.LogDirError` for a named folder that cannot be used,
        and ``NotADirectoryError`` for a workspace that is no directory, which would otherwise
        surface at the first check, after the folder was made.
        """
        if not Path(workspace).is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, 'the workspace is not an existing directory', str(workspace)
            )
        if self._unrecorded:
            return (self._advise(f'the gate leaves no record: {self._unrecorded}'),)
        if self._named is not None:
            self._folder, self._running = _named_folder(self._named, Path(workspace))
        elif isinstance(self._store, str):
            return (self._advise(f'the gate runs without a record: {self._store}'),)
        else:
            try:
                self._folder, self._running = _new_folder(self._store, Path(workspace))
            except (OSError, ValueError) as exc:
                said = f'{self._store.name} cannot be used: {exc}'
                return (self._advise(f'the gate runs without a record: {said}'),)
        self._say(str(self._folder))
        return ()

    def save_output(
        self, position: int, name: str, stdout: str, stderr: str, *, run: int = 1
    ) -> str | None:
        """Write the whole output of a check's *run*-th run; the file's path, or ``None``.

        Each stream follows a line that names it, and one that ends inside a line gets a line
        break before the next stream's name.
        """
        if self._folder is None:
            return None
        path = self._folder / CHECKS / _log_name(position, name, run)
        separator = '' if not stdout or stdout.endswith('\n') else '\n'
        try:
            with path.open('xb') as log:
                self._logs[path] = sum(
                    log.write(part.encode(TEXT_ENCODING, TEXT_ERRORS))
                    for part in ('stdout:\n', stdout, separator, 'stderr:\n', stderr)
                )
        except OSError as exc:
            self._logs.pop(path, None)
            self._lost[f'{CHECKS}/{path.name}'] = _reason(exc, path)
            return None
        return str(path)

    def check_finished(self, result: CheckResult) -> None:
        """Add the line of a run of a check to ``results.jsonl``, written when this returns.

        *result* is that of the run, with the runs so far, or of a check whose command did not run.
        A file that something cut short gets all its lines again. After a write that failed the
        file is cut back to the lines it had, when that is still possible.
        """
        if self._folder is None:
            return
        line = {
            'schema_version': _RESULTS_SCHEMA_VERSION,
            'run_id': self._folder.name,
            'ts': datetime.now(UTC).isoformat(timespec='milliseconds'),
            **check_entry(result),
            # Room for what ties the result to the tree it was computed on. Nothing fills it yet.
            'key': None,
        }
        self._results += f'{json.dumps(line)}\n'.encode(TEXT_ENCODING)
        path = self._folder / RESULTS
        start = self._results_written
        try:
            with path.open('r+b') as results:
                if results.seek(0, os.SEEK_END) < start:
                    start = 0
                results.seek(start)
                results.write(self._results[start:])
                results.truncate()
        except OSError as exc:
            self._lost[RESULTS] = _reason(exc, path)
            with contextlib.suppress(OSError):
                if path.stat().st_size > start:
                    os.truncate(path, start)
            return
        self._lost.pop(RESULTS, None)
        self._results_written = len(self._results)

    def close(self) -> tuple[Advisory, ...]:
        """The advisory naming each file that is missing or incomplete, once the checks ended."""
        for log, size in self._logs.items():
            try:
                changed = '' if log.stat().st_size == size else 'changed since it was written'
            except OSError as exc:
                changed = _reason(exc, log)
            if changed:
                self._lost[f'{CHECKS}/{log.name}'] = changed
        if not self._lost:
            return ()
        files = '; '.join(f'{name} ({reason})' for name, reason in sorted(self._lost.items()))
        return (self._advise(f'missing or incomplete, with no effect on any verdict: {files}'),)

    def write_envelope(self, envelope: Mapping[str, Any]) -> tuple[Advisory, ...]:
        """Write the full envelope, whole or not at all; the advisory when that failed.

        It is the last of the record, which is no longer being written after it.
        """
        try:
            return self._write_envelope(envelope)
        finally:
            self.release()

    def release(self) -> None:
        """Say that nothing more is written: the run ended, or an error ended it."""
        fd, self._running = self._running, None
        if fd is not None and self._folder is not None:
            # One that stays is locked by nobody, which says the same.
            with contextlib.suppress(OSError):
                remove(fd, self._folder / RUNNING)

    def _write_envelope(self, envelope: Mapping[str, Any]) -> tuple[Advisory, ...]:
        if self._folder is None:
            return ()
        target = self._folder / ENVELOPE
        partial = self._folder / ENVELOPE_PART
        made = False
        try:
            # Exclusively: a check may have left something there, even a pipe nobody reads.
            with partial.open('xb') as file:
                made = True
                file.write(f'{json.dumps(envelope)}\n'.encode(TEXT_ENCODING))
            os.replace(partial, target)
        except OSError as exc:
            if made:
                with contextlib.suppress(OSError):
                    partial.unlink()
            return (self._advise(f'{target} could not be written ({_reason(exc, partial)})'),)
        return ()

    def _advise(self, message: str) -> Advisory:
        self._say(message)
        return Advisory(kind='record', where='log_dir', message=message)

    def _say(self, message: str) -> None:
        if self._tell is not None:
            self._tell(f'gate record: {message}')


def _named_folder(named: Path, workspace: Path) -> tuple[Path, int | None]:
    """The folder the caller named, made ready for one run, or a refusal.

    One with the name of a run folder may lie in a store, where a pruning would take it for one. So
    it has the same lock, and any other has no file that is not of the record.
    """
    try:
        folder = from_home(named).resolve()
        if lies_inside(folder, workspace):
            raise LogDirError(
                f'the log dir {named} is the workspace or lies inside it; name one outside, '
                f'where the record cannot change the tree that is judged'
            )
        if PRUNED_FOLDER.fullmatch(folder.name):
            raise LogDirError(
                f'the log dir {named} has the name of a pruned run, which convoy verify passes '
                f'over and convoy store prune deletes; choose another'
            )
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.iterdir()):
            raise LogDirError(
                f'the log dir {named} is not empty; name a new folder, so that one run never '
                f'mixes with another'
            )
        running = None
        if RUN_FOLDER.fullmatch(folder.name):
            running = _begin(folder)
        else:
            _lay_out(folder)
    except LogDirError:
        raise
    except (OSError, ValueError) as exc:
        raise LogDirError(f'the log dir {named} cannot be used: {exc}') from exc
    return folder, running


def from_home(folder: Path) -> Path:
    """*folder* with a first part ``~`` replaced by the home folder; nothing else is expanded.

    An environment's settings and an MCP call reach convoy without a shell to do it.
    """
    if folder.parts[:1] != ('~',):
        return folder
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise OSError(f'the home folder is not known: {exc}') from exc
    if not home.is_absolute():
        raise OSError(f'the home folder is not an absolute path: {home}')
    return home.joinpath(*folder.parts[1:])


def _new_folder(store: Store, workspace: Path) -> tuple[Path, int]:
    """A new folder in *store*, for its owner alone, and the lock that says that it is written.

    ``OSError`` when there can be none, and then nothing is left of one that was begun.
    """
    parent = store.place().resolve()
    if lies_inside(parent, workspace):
        raise OSError(f'the folder {parent} is the workspace or lies inside it')
    repository = None if store.in_the_home else working_tree_of(workspace)
    if repository is not None and lies_inside(parent, repository):
        raise OSError(f'the folder {parent} lies inside {repository}, the repository judged')
    parent.parent.mkdir(parents=True, exist_ok=True)
    # On Windows such a folder would belong to the one that made it alone: one made with the rights
    # of an administrator could not be used without them. There it has the rights of its place.
    parent.mkdir(mode=0o777 if sys.platform == 'win32' else 0o700, exist_ok=True)
    folder = _make_run_folder(parent)
    try:
        return folder, _begin(folder)
    except OSError:
        # It holds nothing yet, and nobody was told of it.
        for path, take_away in (
            (folder / RESULTS, Path.unlink),
            (folder / CHECKS, Path.rmdir),
            (folder, Path.rmdir),
        ):
            with contextlib.suppress(OSError):
                take_away(path)
        raise


def _make_run_folder(parent: Path) -> Path:
    """Make a run folder with a name of its own in *parent*, for its owner alone.

    Only a name that is taken is tried anew. ``tempfile.mkdtemp`` is not used: on Windows it takes
    a refusal for such a name too, and goes on without an end where this account may not write.
    """
    for tries_left in reversed(range(_NAME_TRIES)):
        folder = parent / f'{_FOLDER_PREFIX}{_new_letters()}'
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            if not tries_left:
                raise
        else:
            return folder
    raise AssertionError('the last try returns or raises')


def pruned_name(run: str = '') -> str:
    """A name for the folder of *run* once it is pruned: with its letters, or with new ones."""
    return f'{_PRUNED_PREFIX}{run[-_RANDOM_LETTERS:] or _new_letters()}'


def _new_letters() -> str:
    return ''.join(secrets.choice(_NAME_LETTERS) for _ in range(_RANDOM_LETTERS))


def _begin(folder: Path) -> int:
    """Lock *folder* and make what the checks will write into; the descriptor of the lock.

    The lock comes first, so that no pruning meets the lines of a run without it.
    """
    running = _mark_running(folder)
    try:
        _lay_out(folder)
    except OSError:
        with contextlib.suppress(OSError):
            remove(running, folder / RUNNING)
        raise
    return running


def _mark_running(folder: Path) -> int:
    """Lock the file that says that the run of *folder* is still written; its descriptor.

    A system without locks leaves the file as it is, which then says that nobody can tell.
    """
    fd = open_file(folder / RUNNING, new=True)
    with contextlib.suppress(OSError):
        try_lock(fd)
    return fd


def is_running(folder: Path) -> bool:
    """Whether a gate still writes the run of *folder*. ``OSError`` when nobody can tell."""
    try:
        fd = open_file(folder / RUNNING)
    except FileNotFoundError:
        return False
    try:
        taken = try_lock(fd)
    except OSError:
        os.close(fd)
        raise
    if taken:
        release(fd)
    else:
        os.close(fd)
    return not taken


def _log_name(position: int, name: str, run: int) -> str:
    """The name of the log of the *run*-th run of the check at *position*, never a longer one."""
    start = f'{position:02d}-'
    end = '.log' if run == 1 else f'.run{run}.log'
    room = min(_NAME_CHARS, LONGEST_LOG_NAME - len(start) - len(end))
    return start + _UNSAFE_IN_A_NAME.sub('_', name)[:room] + end


def _lay_out(folder: Path) -> None:
    """Make what the checks will write into. Of two runs given one folder, the second fails."""
    (folder / CHECKS).mkdir()
    (folder / RESULTS).touch(exist_ok=False)
    if not (folder / CHECKS).is_dir():
        # Windows lets a folder be made in a device such as ``nul``, and nothing is there.
        raise OSError(f'{folder} is not there once it was made')


def _reason(exc: OSError, path: Path) -> str:
    """Why *path* could not be written or read. Of one too long Windows says: it is not there."""
    said = exc.strerror or str(exc)
    length = len(str(path))
    if sys.platform == 'win32' and length >= _LONG_ON_WINDOWS:
        said += f'; its path is {length} characters long, which Windows takes only when allowed to'
    return said
