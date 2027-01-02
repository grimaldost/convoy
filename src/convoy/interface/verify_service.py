"""``convoy verify``: read recorded gates and answer which checks a tree has passed (shell).

Reads the series file, every JSON file under a results folder, an acceptance file, and asks git
for the tree of a commit. ``convoy.core.coverage`` decides. Nothing of the series is run, so no
trust is asked, and nothing is written.

The files were written by other programs, or by hand: each one that cannot be used ends as a
named reason. Under the results folder it is left aside and reported; the series file, the
acceptance file and the question itself are refused.
"""

import errno
import io
import json
import os
import stat
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from convoy import __version__
from convoy.core.coverage import (
    ACCEPTED,
    NEVER_RUN,
    RED,
    WHY_NOT_CLEAN,
    Acceptance,
    AcceptanceError,
    BrokenLinesError,
    CheckCoverage,
    Coverage,
    LeftAside,
    NotCountedError,
    PlatformResult,
    Question,
    RecordedGate,
    UnaskedRed,
    cover,
    read_acceptances,
    read_envelope,
    unasked_reds,
    with_lines,
)
from convoy.core.exit_codes import EXIT_ACCEPTED, EXIT_BLOCKED, EXIT_OK
from convoy.core.spec import GateSpec, SpecError, load_gate_spec
from convoy.interface.gate_record import PRUNED_FOLDER
from convoy.interface.gate_service import (
    gate_root,
    gate_spec_env,
    oracles_root_for,
    resolve_gate_spec,
    select_checks,
)
from convoy.interface.git import GitError
from convoy.interface.tree_probe import holds_folder, path_in_tree, resolve_object

# An accepted red is a decision somebody signed and not a green, so a caller has to ask for it.
_EXIT_CODES = {'covered': EXIT_OK, 'uncovered': EXIT_BLOCKED, 'accepted': EXIT_ACCEPTED}

_RESULTS = 'results.jsonl'
_ENVELOPE = 'envelope.json'


@dataclass(frozen=True)
class SeriesFile:
    """The file that says what has to pass, as read once: its path, its digest and its checks."""

    path: Path
    sha256: str
    spec: GateSpec


@dataclass(frozen=True)
class Answer:
    series: SeriesFile
    commit: str
    tree: str
    phases: tuple[str, ...]
    platform: str | None
    not_asked: tuple[str, ...]
    # Reds of checks the question leaves out. They change neither the outcome nor its code.
    unasked_reds: tuple[UnaskedRed, ...]
    left_aside: tuple[LeftAside, ...]
    coverage: Coverage

    def exit_code(self, *, pass_accepted: bool) -> int:
        """The code of the outcome; *pass_accepted* turns the one of ``accepted`` into 0."""
        code = _EXIT_CODES[self.coverage.outcome]
        return EXIT_OK if pass_accepted and code == EXIT_ACCEPTED else code


def read_series(series_file: Path | None, workspace: Path, env: Mapping[str, str]) -> SeriesFile:
    """The series file, found and read as ``convoy gate`` does, with the digest of its bytes."""
    path = resolve_gate_spec(series_file, workspace, env)
    data = path.read_bytes()
    try:
        root = None
        if series_file is None:
            root = oracles_root_for(gate_root(path, workspace), env)
        # Decoded as a text file is, so that a line ending is read as the gate reads it.
        text = io.TextIOWrapper(io.BytesIO(data), encoding='utf-8').read()
        spec = load_gate_spec(text, env=gate_spec_env(path, env, root=root))
    except SpecError, UnicodeDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SpecError(f'the series file {path} cannot be read: {exc}') from exc
    return SeriesFile(path.absolute(), sha256(data).hexdigest(), spec)


def verify(
    series: SeriesFile,
    workspace: Path,
    results: Path,
    *,
    commit: str = 'HEAD',
    accepted: Path | None = None,
    phases: tuple[str, ...] = (),
    platform: str | None = None,
) -> Answer:
    """Which blocking checks of *series* the tree of *commit* has passed, by the gates in *results*.

    Raises for a question that has no answer: a selection without a blocking check, a *results*
    that is no folder, a *commit* git does not know or whose tree it cannot read, a *workspace* that
    is no folder of its tree, an acceptance file that is not one.
    """
    spec = series.spec
    asked = [check for check in select_checks(spec, phases) if check.blocking]
    if not results.is_dir():
        raise NotADirectoryError(
            errno.ENOTDIR, 'the results folder is not an existing folder', str(results)
        )
    acceptances = _acceptances(accepted, spec) if accepted is not None else ()
    sha, tree = _commit_and_tree(workspace, commit)
    folder = path_in_tree(workspace)
    if folder is None or holds_folder(workspace, tree, folder) is not True:
        raise GitError(f'git cannot find the workspace {workspace} in the tree of {commit!r}')
    gates, left_aside = read_results(results, Question(spec.id, tree, platform, folder))
    names = {check.name for check in asked}
    return Answer(
        series=series,
        commit=sha,
        tree=tree,
        phases=phases,
        platform=platform,
        not_asked=tuple(
            check.name for check in spec.checks if check.blocking and check.name not in names
        ),
        unasked_reds=unasked_reds(spec.checks, asked, gates),
        left_aside=left_aside,
        coverage=cover(asked, gates, tree, acceptances, left_aside),
    )


def _commit_and_tree(workspace: Path, name: str) -> tuple[str, str]:
    # By its own hash first: a name such as `:/text` would swallow what is written after it.
    found = resolve_object(workspace, name)
    commit = None if found is None else resolve_object(workspace, f'{found}^{{commit}}')
    tree = None if commit is None else resolve_object(workspace, f'{commit}^{{tree}}')
    if commit is None:
        raise GitError(f'git cannot name the commit {name!r} in {workspace}')
    if tree is None:
        raise GitError(
            f'git has the commit {name!r} in {workspace} and cannot read its tree. A partial clone '
            'may lack it, and verify fetches nothing'
        )
    return commit, tree


def _acceptances(path: Path, spec: GateSpec) -> tuple[Acceptance, ...]:
    data = path.read_bytes()
    try:
        return read_acceptances(
            tomllib.loads(data.decode('utf-8')), {check.name for check in spec.checks}
        )
    except (AcceptanceError, ValueError, RecursionError) as exc:
        raise AcceptanceError(f'the acceptance file {path}: {exc}') from exc


# --- the results folder ---------------------------------------------------------------------------


@dataclass
class _Reader:
    """Reads one results folder. A path is relative to it, with forward slashes.

    Without a *question* each envelope is asked its own, so that every one that counts for any is in
    *gates*.
    """

    top: Path
    question: Question | None
    gates: list[RecordedGate] = field(default_factory=list)
    aside: list[LeftAside] = field(default_factory=list)
    # How many files and folders could not be opened.
    unopened: int = 0

    def read(self) -> None:
        pending, seen = [''], set()
        while pending:
            folder = pending.pop()
            # A link may lead to a folder that is read already, or back up: each is read once.
            real = os.path.realpath(self.top / folder)
            if real in seen:
                continue
            seen.add(real)
            # By the name it has here or, as the top one or behind a link, by its own.
            if any(PRUNED_FOLDER.fullmatch(os.path.basename(each)) for each in (folder, real)):
                continue
            folders, files = self._list(folder)
            pending.extend(folders)
            for name in files:
                if _is_json(name):
                    self.read_envelope(folder, name, beside=_RESULTS in files)
            if _RESULTS in files and _ENVELOPE not in map(str.lower, files):
                self._leave(
                    folder or '.',
                    f'{_RESULTS} has no {_ENVELOPE} beside it, as when the gate did not end or '
                    'could not write one',
                )

    def _leave(self, path: str, reason: str) -> None:
        self.aside.append(LeftAside(path, reason))

    def _leave_unopened(self, path: str, exc: OSError) -> None:
        self.unopened += 1
        self._leave(path, f'cannot be opened: {exc.strerror or exc}')

    def _list(self, folder: str) -> tuple[list[str], list[str]]:
        """The folders and the files in *folder*, by path and by name."""
        folders: list[str] = []
        files: list[str] = []
        try:
            with os.scandir(self.top / folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as exc:
            self._leave_unopened(folder or '.', exc)
            return folders, files
        for entry in entries:
            path = _join(folder, entry.name)
            try:
                if entry.is_dir():
                    folders.append(path)
                elif entry.is_file():
                    files.append(entry.name)
                elif (is_link := entry.is_symlink() or entry.is_junction()) or _is_json(entry.name):
                    # Opening a pipe would wait for somebody to write into it. What a link leads to
                    # may only be away.
                    self.unopened += is_link
                    self._leave(path, 'not a file or folder that can be opened')
            except OSError as exc:
                self._leave_unopened(path, exc)
        return folders, files

    def read_envelope(self, folder: str, name: str, *, beside: bool) -> None:
        source = _join(folder, name)
        try:
            # From the bytes: the parser tells UTF-8 from UTF-16, which some shells write.
            data = json.loads((self.top / source).read_bytes())
        except OSError as exc:
            self._leave_unopened(source, exc)
            return
        except (ValueError, RecursionError) as exc:
            self._leave(source, f'not JSON: {exc}')
            return
        try:
            gate = read_envelope(data, source, self.question or _its_own(data))
        except NotCountedError as exc:
            self.aside.append(LeftAside(source, str(exc), exc.gate))
            return
        if gate.cut and beside:
            gate = self._with_lines(gate, _join(folder, _RESULTS))
        if not gate.clean:
            self._leave(source, WHY_NOT_CLEAN[gate.clean])
        self.gates.append(gate)

    def _with_lines(self, gate: RecordedGate, path: str) -> RecordedGate:
        """*gate* with its lines, or as it is when they cannot be used: what it cut is lost."""
        try:
            # What follows the last line break is a line whose writing was cut short.
            whole = (self.top / path).read_bytes().split(b'\n')[:-1]
            return with_lines(gate, [json.loads(line) for line in whole])
        except OSError as exc:
            self._leave_unopened(path, exc)
        except BrokenLinesError as exc:
            self._leave(path, str(exc))
        except (ValueError, RecursionError) as exc:
            self._leave(path, f'a line that is not JSON: {exc}')
        return gate


def read_results(
    folder: Path, question: Question
) -> tuple[tuple[RecordedGate, ...], tuple[LeftAside, ...]]:
    """The gates under *folder*, at any depth, that answer *question*, and what was left aside.

    A gate on a tree not known to be clean is in both: no evidence, but its red may be told.

    Each ``.json`` file that is no evidence, each folder with a ``results.jsonl`` and no envelope,
    and each folder or link that cannot be opened is left aside with a reason. No other kind of
    file is looked at, and nothing in a folder that a pruning took out of a store.
    """
    reader = _Reader(folder, question)
    reader.read()
    return tuple(reader.gates), tuple(sorted(reader.aside, key=lambda each: each.path))


def ends_in(path: Path) -> list[tuple[str, float, bool] | None]:
    """The tree, the end and whether it is red, of each gate that *path* may be evidence of.

    Found and read as :func:`read_results` does. ``None`` when something there cannot be opened, as
    a link whose target is away.
    """
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return [None]
    reader = _Reader(path if stat.S_ISDIR(mode) else path.parent, None)
    if stat.S_ISDIR(mode):
        reader.read()
    elif stat.S_ISREG(mode) and _is_json(path.name):
        reader.read_envelope('', path.name, beside=False)
    ends: list[tuple[str, float, bool] | None] = [
        (gate.tree, gate.ended.timestamp(), gate.blocked)
        for gate in reader.gates
        if isinstance(gate.tree, str)
    ]
    return [*ends, None] if reader.unopened else ends


def _its_own(data: Any) -> Question:
    """The question an envelope answers, by what it says of itself."""
    said = data if isinstance(data, dict) else {}
    series, tree, path = (said.get(key, '') for key in ('series_id', 'tree', 'path_in_tree'))
    return Question(series, tree, path_in_tree=path)


def _is_json(name: str) -> bool:
    return name.lower().endswith('.json')


def _join(folder: str, name: str) -> str:
    return f'{folder}/{name}' if folder else name


# --- the report ---------------------------------------------------------------------------------


def verify_report(answer: Answer, *, pass_accepted: bool = False) -> dict[str, Any]:
    """The one object ``--json`` prints; the formats document describes it."""
    outcome = answer.coverage.outcome
    return {
        'ok': outcome == 'covered',
        'outcome': outcome,
        'exit_code': answer.exit_code(pass_accepted=pass_accepted),
        'series_file': str(answer.series.path),
        'spec_sha256': answer.series.sha256,
        'series_id': answer.series.spec.id,
        'commit': answer.commit,
        'tree': answer.tree,
        'phases': list(answer.phases),
        'checks': [_check_report(check) for check in answer.coverage.checks],
        'not_asked': list(answer.not_asked),
        'unasked_reds': [asdict(each) for each in answer.unasked_reds],
        'left_aside': [{'path': each.path, 'reason': each.reason} for each in answer.left_aside],
        'unused_acceptances': [
            {
                'check': each.check,
                'tree': each.tree,
                'definition': each.definition,
                'platform': each.platform,
                'reason': reason,
            }
            for each, reason in answer.coverage.unused
        ],
        'platform_asked': answer.platform,
        'convoy_version': __version__,
    }


def _check_report(check: CheckCoverage) -> dict[str, Any]:
    return {
        'name': check.name,
        'state': check.state,
        'independent': check.independent,
        'phases': list(check.phases),
        'definition': check.definition,
        **_result_report(check.decided),
        'results': check.results,
        'red_results': check.red_results,
        'platforms': [{**_result_report(each), 'state': each.state} for each in check.platforms],
        'note': check.note,
    }


def _result_report(result: PlatformResult | None) -> dict[str, Any]:
    signed = None if result is None else result.acceptance
    return {
        'platform': None if result is None else result.platform,
        'finished_at': None if result is None else result.finished_at,
        'source': None if result is None else result.source,
        'accepted_by': None if signed is None else signed.by,
        'accepted_reason': None if signed is None else signed.reason,
    }


def verify_lines(answer: Answer) -> Sequence[str]:
    """What plain mode says on stderr, each item one line whatever the files hold."""
    lines = [f'commit {answer.commit}, tree {answer.tree}']
    if answer.platform is not None:
        lines.append(f'only results of the platform {answer.platform} count')
    lines += [_check_line(check, answer.tree) for check in answer.coverage.checks]
    lines += [_unasked_line(red) for red in answer.unasked_reds]
    if answer.not_asked:
        lines.append(
            f'{len(answer.not_asked)} blocking check(s) of other phases not asked about: '
            f'{", ".join(answer.not_asked)}'
        )
    lines += [f'left aside: {each.path}: {each.reason}' for each in answer.left_aside]
    lines += [
        f'the acceptance of {each.check!r} on {each.platform} changed nothing: {reason}'
        for each, reason in answer.coverage.unused
    ]
    return [_one_line(line) for line in lines]


def _check_line(check: CheckCoverage, tree: str) -> str:
    parts = [f'  [{check.state}] {check.name}']
    if check.platforms:
        parts.append(', '.join(f'{each.platform} {each.state}' for each in check.platforms))
    if check.results:
        parts.append(f'{check.results} result(s), {check.red_results} red')
    for each in check.platforms:
        if each.state == ACCEPTED and each.acceptance is not None:
            signed = each.acceptance
            parts.append(f'accepted on {each.platform} by {signed.by}: {signed.reason}')
        elif each.state == RED:
            parts.append(
                f'to accept it on {each.platform}: tree = "{tree}", '
                f'definition = "{check.definition}", platform = "{each.platform}"'
            )
    if check.note is not None:
        parts.append(check.note)
    elif check.state == NEVER_RUN:
        parts.append('no .json file in the results folder has a result of it')
    return ' - '.join(parts)


def _unasked_line(red: UnaskedRed) -> str:
    line = (
        f'red and not asked about: {red.name!r} on {red.platform}, ended at {red.finished_at} '
        f'({red.source}): {red.reason}'
    )
    if red.same_definition not in (None, red.name):
        line += f', and {red.same_definition!r} has the same definition'
    return line


def _one_line(text: str) -> str:
    """*text* without a line break or a control character, which a file could forge a line with."""
    return ''.join(each if each.isprintable() else ' ' for each in text)
