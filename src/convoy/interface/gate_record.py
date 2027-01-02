"""The folder a gate run leaves behind (shell).

A verdict keeps about two thousand characters of what a check said, and a gate that is
stopped returns none at all. ``convoy gate`` and ``convoy_gate`` therefore record each run in
a folder of its own, outside the workspace:

- ``checks/<NN>-<name>.log``: the whole output of a check that ran, and
  ``<NN>-<name>.run<K>.log`` that of its K-th run when it was repeated;
- ``results.jsonl``: one line per finished check, written before the next one starts;
- ``envelope.json``: the full envelope, absent when the gate did not reach its end.

The record serves the reader and never the verdict. A folder the caller named and that cannot
be used is refused before any check runs; after that, no failure here changes a result. What was
written survives the end of the process, not a loss of power: nothing is synced to the disk. The
hook and the run driver ask for no record. Convoy never deletes a run folder (ADR-0013).
"""

import contextlib
import errno
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from convoy.core.advisory import Advisory
from convoy.core.coverage import definition
from convoy.core.gate import CheckResult, CheckRun, LogDirError
from convoy.interface.fs_probe import lies_inside
from convoy.interface.proc import TEXT_ENCODING, TEXT_ERRORS

# The folder default folders are made in, instead of the system's temporary one. A server that
# keeps its results sets it, outside every workspace, and cleans that folder itself.
LOG_ROOT_ENV = 'CONVOY_GATE_LOG_ROOT'
_FOLDER_PREFIX = 'convoy-gate-'
_CHECKS = 'checks'
_RESULTS = 'results.jsonl'
_ENVELOPE = 'envelope.json'
# The first field of every results line. As in the telemetry, a field added later keeps it.
_RESULTS_SCHEMA_VERSION = 1

_UNSAFE_IN_A_NAME = re.compile(r'[^A-Za-z0-9._-]')
# Short enough that a log under a temporary folder stays inside the 260 characters Windows
# allows a path by default.
_NAME_CHARS = 60


def check_entry(result: CheckResult) -> dict[str, Any]:
    """What the envelope says of one check; a line of ``results.jsonl`` says it after a version."""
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
        # The file of a run of its own is not named yet: ``output_path`` of the entry has it.
        'output_path': None,
    }


class GateRecorder:
    """Records one gate run, in the folder *named* or in a new one of its own.

    ``run_gate`` opens and closes it and the runner reports each check to it. The caller, who
    shapes the envelope, hands that over last. Without a folder every call does nothing.

    *tell* is given each line somebody should read while the gate runs: the folder's path and
    every advisory. Without it the recorder is silent and its caller has the advisories alone,
    which is what a server needs: its host may never read what it writes to stderr, and once
    that pipe is full a write waits for ever.
    """

    def __init__(
        self, named: Path | None = None, *, tell: Callable[[str], None] | None = None
    ) -> None:
        self._named = named
        self._tell = tell
        self._folder: Path | None = None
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
        if self._named is not None:
            self._folder = _named_folder(self._named, Path(workspace))
        else:
            try:
                self._folder = _default_folder(Path(workspace))
            except OSError as exc:
                return (self._advise(f'the gate runs without a record: {exc}'),)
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
        safe = _UNSAFE_IN_A_NAME.sub('_', name)[:_NAME_CHARS]
        repeat = '' if run == 1 else f'.run{run}'
        path = self._folder / _CHECKS / f'{position:02d}-{safe}{repeat}.log'
        separator = '' if not stdout or stdout.endswith('\n') else '\n'
        try:
            with path.open('xb') as log:
                self._logs[path] = sum(
                    log.write(part.encode(TEXT_ENCODING, TEXT_ERRORS))
                    for part in ('stdout:\n', stdout, separator, 'stderr:\n', stderr)
                )
        except OSError as exc:
            self._logs.pop(path, None)
            self._lost[f'{_CHECKS}/{path.name}'] = _reason(exc)
            return None
        return str(path)

    def check_finished(self, result: CheckResult) -> None:
        """Add the check's line to ``results.jsonl``, written when this returns.

        A file that something cut short gets all its lines again. After a write that failed the
        file is cut back to the lines it had, when that is still possible.
        """
        if self._folder is None:
            return
        line = {'schema_version': _RESULTS_SCHEMA_VERSION, **check_entry(result)}
        self._results += f'{json.dumps(line)}\n'.encode(TEXT_ENCODING)
        path = self._folder / _RESULTS
        start = self._results_written
        try:
            with path.open('r+b') as results:
                if results.seek(0, os.SEEK_END) < start:
                    start = 0
                results.seek(start)
                results.write(self._results[start:])
                results.truncate()
        except OSError as exc:
            self._lost[_RESULTS] = _reason(exc)
            with contextlib.suppress(OSError):
                if path.stat().st_size > start:
                    os.truncate(path, start)
            return
        self._lost.pop(_RESULTS, None)
        self._results_written = len(self._results)

    def close(self) -> tuple[Advisory, ...]:
        """The advisory naming each file that is missing or incomplete, once the checks ended."""
        for log, size in self._logs.items():
            try:
                changed = '' if log.stat().st_size == size else 'changed since it was written'
            except OSError as exc:
                changed = _reason(exc)
            if changed:
                self._lost[f'{_CHECKS}/{log.name}'] = changed
        if not self._lost:
            return ()
        files = '; '.join(f'{name} ({reason})' for name, reason in sorted(self._lost.items()))
        return (self._advise(f'missing or incomplete, with no effect on any verdict: {files}'),)

    def write_envelope(self, envelope: Mapping[str, Any]) -> tuple[Advisory, ...]:
        """Write the full envelope, whole or not at all; the advisory when that failed."""
        if self._folder is None:
            return ()
        target = self._folder / _ENVELOPE
        partial = self._folder / f'{_ENVELOPE}.tmp'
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
            return (self._advise(f'{target} could not be written ({_reason(exc)})'),)
        return ()

    def _advise(self, message: str) -> Advisory:
        self._say(message)
        return Advisory(kind='record', where='log_dir', message=message)

    def _say(self, message: str) -> None:
        if self._tell is not None:
            self._tell(f'gate record: {message}')


def _named_folder(named: Path, workspace: Path) -> Path:
    """The folder the caller named, made ready for one run, or a refusal."""
    try:
        folder = _from_home(named).resolve()
        if lies_inside(folder, workspace):
            raise LogDirError(
                f'the log dir {named} is the workspace or lies inside it; name one outside, '
                f'where the record cannot change the tree that is judged'
            )
        folder.mkdir(parents=True, exist_ok=True)
        if any(folder.iterdir()):
            raise LogDirError(
                f'the log dir {named} is not empty; name a new folder, so that one run never '
                f'mixes with another'
            )
        _lay_out(folder)
    except LogDirError:
        raise
    except (OSError, ValueError) as exc:
        raise LogDirError(f'the log dir {named} cannot be used: {exc}') from exc
    return folder


def _default_folder(workspace: Path) -> Path:
    """A new folder nobody named; ``OSError`` with the reason when there can be none."""
    root = os.environ.get(LOG_ROOT_ENV)
    if not root:
        return _new_folder(_outside(Path(tempfile.gettempdir()), workspace))
    try:
        parent = _outside(_from_home(Path(root)), workspace)
        parent.mkdir(parents=True, exist_ok=True)
        return _new_folder(parent)
    except OSError as exc:
        raise OSError(f'${LOG_ROOT_ENV}={root} cannot be used: {exc}') from exc


def _from_home(folder: Path) -> Path:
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


def _outside(parent: Path, workspace: Path) -> Path:
    resolved = parent.resolve()
    if lies_inside(resolved, workspace):
        raise OSError(f'the folder {resolved} is the workspace or lies inside it')
    return resolved


def _new_folder(parent: Path) -> Path:
    folder = Path(tempfile.mkdtemp(prefix=_FOLDER_PREFIX, dir=parent))
    _lay_out(folder)
    return folder


def _lay_out(folder: Path) -> None:
    """Make what the checks will write into. Of two runs given one folder, the second fails."""
    (folder / _CHECKS).mkdir()
    (folder / _RESULTS).touch(exist_ok=False)
    if not (folder / _CHECKS).is_dir():
        # Windows lets a folder be made in a device such as ``nul``, and nothing is there.
        raise OSError(f'{folder} is not there once it was made')


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)
