"""Running a series' checks against a workspace (shell).

The pure verdict (``convoy.core.gate``) receives pass/fail as data; this adapter
is where the commands actually run. ``SubprocessGateRunner`` executes each
check's ``run`` command in the workspace under a bounded timeout via
``convoy.interface.proc.run_with_timeout``, and a limit on its silence when it states
one. A check passes only when no limit ended it and it did not exit nonzero; on a red it
carries a short, useful ``detail`` — a note of the limit, or a labelled, bounded tail of each stream
that said anything (stdout, stderr, or both) — so a fix loop has something to re-brief with — and
its class, which says who acts on it (``core.gate``). A command the check ``requires`` is looked up
before the check runs, and a missing one is an ``environment`` red with no run.

A caller may ask for repeats: of a check a limit killed, and of a ``product`` red of a check
that says ``reruns``. The result is that of the last run: a repeat that runs no command does not
replace it.

Checks run under a sanitized environment (:func:`gate_env`): the host env minus the
variables that make a Python launcher print an environment-mismatch warning, which would
otherwise add a launcher warning to the stderr tail in ``detail``, then the variables the
series file sets for the check (``Check.env``), and last what a gate tells its checks itself:
among it, for a check that says what it reads, the base and the task or tasks judged, whose
values from the host reach no check of a gate.
"""

import os
import shutil
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from convoy.core.gate import CAP, ENVIRONMENT, PRODUCT, SILENT, CheckResult, CheckRun
from convoy.core.spec import GATE_VARIABLES, Check
from convoy.interface.fs_probe import isolation_refusal, isolation_result
from convoy.interface.pin_probe import pin_result
from convoy.interface.proc import ProcResult, kill_seconds, run_with_timeout

# How much of a failing command's captured output to keep in the detail. Enough
# to be useful in a re-brief without dragging a whole test log into telemetry.
_DETAIL_TAIL_CHARS = 2000

# Why a repeat that was due does not start when it does not fit before the caller's deadline.
_NO_TIME_LEFT = 'no time left'

# Host variables that make a Python launcher announce an environment mismatch on stderr
# before the check has done anything. convoy runs checks in the scored workspace, which is
# not the environment convoy itself was launched from, so an inherited ``VIRTUAL_ENV``
# pointing elsewhere is *expected* — and a warning about it is noise convoy provoked, not a
# signal from the check.
#
# It is not harmless noise. ``_red_detail`` reports the tail of each stream, so that warning
# lands in the stderr tail of ``detail`` and competes with the real failure for its budget —
# and ``detail`` is what the fix spawn is re-briefed with, so the repair agent is pointed at
# a non-problem. Stripping the
# variables removes the warning at its source rather than filtering it downstream, where a
# pattern match would rot with every launcher release.
#
# Same posture as ``_ENV_STRIP`` in ``headless_spawn`` (which strips billing/routing
# overrides from a scored spawn); these are the check-environment counterpart.
_ENV_STRIP: frozenset[str] = frozenset({'VIRTUAL_ENV', 'VIRTUAL_ENV_PROMPT', 'UV_PROJECT'})


def gate_env(
    environ: Mapping[str, str] | None = None,
    set_by_file: Mapping[str, str] = MappingProxyType({}),
    *,
    last: Mapping[str, str | None] = MappingProxyType({}),
    windows: bool = os.name == 'nt',
) -> dict[str, str]:
    """The host environment minus the launcher variables, then what the file sets for a check.

    The variables that provoke a launcher mismatch warning are removed first, so one the file
    sets stands. Everything else is inherited unchanged: a check legitimately needs ``PATH``,
    the platform variables, and whatever the repo's own tooling reads. Windows reads names
    without case, so there a file's name replaces the host's in any case instead of standing
    beside it, and of two spellings with one value the first in *set_by_file* is given, which for
    a check's ``env`` is the first by code point; on POSIX they are two variables. Then *last*,
    what convoy itself tells the check, which the file cannot replace; ``None`` takes a
    variable away. Defaults to ``os.environ`` and this platform, and takes both so the
    behaviour is testable without changing either.
    """
    source = os.environ if environ is None else environ
    if windows:
        spelled: dict[str, tuple[str, str]] = {}
        for name, value in set_by_file.items():
            spelled.setdefault(name.upper(), (name, value))
        set_by_file = dict(spelled.values())
    stripped = {key: value for key, value in source.items() if key not in _ENV_STRIP}
    env = {**_without(stripped, set_by_file, windows=windows), **set_by_file}
    told = {name: value for name, value in last.items() if value is not None}
    return {**_without(env, last, windows=windows), **told}


def _without(env: Mapping[str, str], names: Iterable[str], *, windows: bool) -> dict[str, str]:
    """*env* less *names*, compared as this platform compares the names of variables."""
    taken = {name.upper() for name in names} if windows else frozenset(names)
    return {
        key: value for key, value in env.items() if (key.upper() if windows else key) not in taken
    }


def _missing_commands(
    workspace: Path,
    commands: Sequence[str],
    env: Mapping[str, str],
    *,
    windows: bool = os.name == 'nt',
) -> list[str]:
    """Those of *commands* that are no program on the ``PATH`` of *env*, as a shell there looks.

    A relative folder of the ``PATH`` is read from *workspace*, where the check runs, and on
    Windows that folder is looked in first, as ``cmd.exe`` does, and the extensions are those of
    the ``PATHEXT`` of *env*. A command written with a folder is looked for there alone. A builtin
    of a shell is no program, so it is missing.
    """
    root = Path(os.path.abspath(workspace))
    path = next(
        (value for name, value in env.items() if (name.upper() if windows else name) == 'PATH'),
        os.defpath,
    )
    pathext = ''
    if windows:
        pathext = next((value for name, value in env.items() if name.upper() == 'PATHEXT'), '')
    folders = [
        root / entry.strip('"') if windows else root / entry for entry in path.split(os.pathsep)
    ]
    if windows:
        folders.insert(0, root)
    missing = []
    for command in commands:
        written_with_a_folder = bool(os.path.dirname(command))
        places = [root / command] if written_with_a_folder else [f / command for f in folders]
        # Each with its folder, so that nothing is looked for on convoy's own PATH or beside it.
        if not any(_is_program(str(place), pathext) for place in places):
            missing.append(command)
    return missing


def _is_program(place: str, pathext: str) -> bool:
    """Whether a shell finds a program at *place*, a path with its folder.

    Under a *pathext*, a ``PATHEXT`` of Windows, the name is tried with each extension of it, and
    as written when it ends in one. Under an empty one ``shutil.which`` decides, which reads the
    ``PATHEXT`` of convoy itself.
    """
    extensions = [extension.rstrip('.') for extension in pathext.split(';') if extension]
    if not extensions:
        return shutil.which(place) is not None
    names = [place + extension for extension in extensions]
    if place.upper().endswith(tuple(extension.upper() for extension in extensions)):
        names.append(place)
    return any(os.path.isfile(name) for name in names)


class GateRunner(Protocol):
    def run(self, workspace: Path, checks: Sequence[Check]) -> tuple[CheckResult, ...]: ...


class CheckRecorder(Protocol):
    """What the runner tells about each run of a check while the gate still runs.

    Neither method raises for a failed write: a record never changes a verdict.
    """

    def save_output(
        self, position: int, name: str, stdout: str, stderr: str, *, run: int = 1
    ) -> str | None:
        """Keep the whole output of run *run* of the check at *position* (both from 1).

        Returns the file's path.
        """
        ...

    def check_finished(self, result: CheckResult) -> None:
        """Called when a run of a check has ended, before anything else starts.

        *result* is that run's, and its ``runs`` are those the check has had so far. A check whose
        command never ran is told of once, with no run. A repeat that ran no command is not told of.
        """
        ...


class SubprocessGateRunner:
    def __init__(
        self,
        timeout_seconds: float = 300.0,
        recorder: CheckRecorder | None = None,
        last_env: Mapping[str, str | None] = MappingProxyType({}),
        *,
        isolation_class: str | None = None,
        repeat_after_kill: int = 0,
        rerun_red: bool = False,
        deadline: float | None = None,
        judge_env: Mapping[str, Mapping[str, str | None]] | None = None,
    ) -> None:
        """*isolation_class* is the class of a red for an isolation that nothing backs.

        The gate service refuses such a check before it runs anything, so one that fails here
        lost its asset during the gate, which is a ``seal`` red, and so is one that the system can
        no longer look at. ``convoy run`` passes none, and ends at such an asset as it did.

        *repeat_after_kill* is how often a check a limit killed is run again, and *rerun_red*
        whether a ``product`` red is run again as often as its check's ``reruns`` says.
        ``convoy run`` passes neither, so it repeats nothing. A repeat of either kind starts only
        when the check's limit and those of the checks still to run fit before *deadline*, a value
        of ``time.monotonic()``, with the time a kill takes for each of them.

        *judge_env* is the gate's, for the ``GATE_VARIABLES``: no value of the host reaches a
        check, and a check named in it is given what it holds, over what the file sets, ``None``
        taking the variable away. ``convoy run`` passes none and keeps the host's.
        """
        self._timeout_seconds = timeout_seconds
        self._recorder = recorder
        self._last_env = last_env
        self._isolation_class = isolation_class
        self._repeat_after_kill = repeat_after_kill
        self._rerun_red = rerun_red
        self._deadline = deadline
        self._judge_env = judge_env

    def _env_of(self, check: Check) -> dict[str, str]:
        """The environment *check* runs with."""
        environ, last = None, self._last_env
        if self._judge_env is not None:
            environ = _without(os.environ, GATE_VARIABLES, windows=os.name == 'nt')
            last = {**last, **self._judge_env.get(check.name, {})}
        return gate_env(environ, set_by_file=dict(check.env), last=last)

    def run(self, workspace: Path, checks: Sequence[Check]) -> tuple[CheckResult, ...]:
        """Run each check's ``run`` command in ``workspace``, in order.

        A check runs under its own ``timeout_seconds``, else under the runner's, and one that
        states ``silence_seconds`` is also ended when it prints nothing for that long.
        A blocking independent check is first guarded by
        ``isolation_result(workspace, check)``: if that returns a
        ``CheckResult``, isolation failed, so the command is **not** run and that
        failing result is recorded (fail-closed). Then the files the check pins are
        hashed, and ``pin_result(workspace, check)`` does the same for one that is not
        as pinned. Then each command the check ``requires`` is looked up in the environment
        it runs with, and a missing one is an ``environment`` red. A repeat goes through all of
        it again, and one that stops at any of these, or at a shell that cannot be started,
        leaves the result of the last run, with why in ``not_repeated`` and ``detail``.
        Otherwise the command runs via
        ``run_with_timeout`` under :func:`gate_env` — the host environment minus
        the variables that would make a launcher print a mismatch warning ahead
        of the check's own output, with the check's ``env`` over it.
        ``passed`` is true only when no limit ended the command and it did not exit
        nonzero. On a red the ``detail`` is a short, useful note (the limit, or
        the tail of stderr/stdout); on a pass it is empty. For a command a limit ended,
        ``killed_by`` says by what and ``survivor`` whether a process outlived that.
        Every command that ran also
        records its wall time in ``duration_s`` and the labelled tails of its output in
        ``output_tail``, on a pass as on a red; the result of a command that was not run
        keeps ``duration_s`` ``None`` and an empty ``output_tail``. With a recorder, the whole
        output goes to it and every finished run is reported to it before the next one
        starts. Returns one ``CheckResult`` per check, in the given order.
        """
        return tuple(
            self._judged(workspace, check, position, checks[position:])
            for position, check in enumerate(checks, start=1)
        )

    def _limit_of(self, check: Check) -> float:
        return self._timeout_seconds if check.timeout_seconds is None else check.timeout_seconds

    def _longest(self, checks: Sequence[Check]) -> float:
        """How long running each of *checks* once may take, when each one is killed."""
        return sum(self._limit_of(check) for check in checks) + kill_seconds(len(checks))

    def _judged(
        self, workspace: Path, check: Check, position: int, later: Sequence[Check]
    ) -> CheckResult:
        """The result of *check*: that of its last run, with every run it had.

        A repeat starts only when it and the checks of *later*, those still to run after this
        one, fit before the deadline. A repeat that runs no command is no run: the result stays
        that of the run before it, and says why the repeat did not run.
        """
        after_kill = self._repeat_after_kill
        after_red = check.reruns if self._rerun_red else 0
        result = self._attempt(workspace, check, position, 1)
        while True:
            due = False
            if result.outcome_class in (CAP, SILENT) and after_kill:
                due, after_kill = True, after_kill - 1
            elif result.outcome_class == PRODUCT and after_red:
                due, after_red = True, after_red - 1
            if due and not self._has_time_for((check, *later)):
                due, result = False, _not_repeated(result, _NO_TIME_LEFT)
            # The run has ended, whatever comes of a repeat.
            if self._recorder is not None:
                self._recorder.check_finished(result)
            if not due:
                return result
            repeat = self._attempt(workspace, check, position, len(result.runs) + 1)
            if not repeat.runs:
                why = repeat.detail.replace('The check did not run', 'The repeat did not run')
                return _not_repeated(result, why)
            result = replace(repeat, runs=result.runs + repeat.runs)

    def _has_time_for(self, checks: Sequence[Check]) -> bool:
        """Whether running each of *checks* once fits before the deadline, if there is one."""
        deadline = self._deadline
        return deadline is None or time.monotonic() + self._longest(checks) <= deadline

    def _attempt(self, workspace: Path, check: Check, position: int, run: int) -> CheckResult:
        """One run of *check*, its *run*-th, with the limit it has."""
        result = self._guarded(workspace, check, position, run)
        return replace(result, timeout_seconds=self._limit_of(check))

    def _guarded(self, workspace: Path, check: Check, position: int, run: int) -> CheckResult:
        """What the command of *check* gave, or why the command did not run."""
        # Fail-closed: never run a check whose independence isn't backed, or whose own
        # files are not the ones its author pinned.
        look = isolation_result if self._isolation_class is None else isolation_refusal
        unbacked = look(workspace, check)
        if unbacked is not None:
            return replace(unbacked, outcome_class=self._isolation_class)
        unsealed = pin_result(workspace, check)
        if unsealed is not None:
            return unsealed
        env = self._env_of(check)
        missing = _missing_commands(workspace, check.requires, env)
        if missing:
            named = ', '.join(map(repr, missing))
            return _environment(check, f'not on the PATH: {named}. The check did not run.')
        return self._run_one(workspace, check, env, position, run)

    def _run_one(
        self, workspace: Path, check: Check, env: Mapping[str, str], position: int, run: int
    ) -> CheckResult:
        limit = self._limit_of(check)
        started = time.monotonic()
        try:
            result = run_with_timeout(
                check.run, workspace, limit, env=env, silence_seconds=check.silence_seconds
            )
        except (OSError, ValueError) as exc:  # ValueError: no system takes it, as with a NUL
            if not Path(workspace).is_dir():
                raise  # no class: the gate has nothing to judge
            reason = (exc.strerror if isinstance(exc, OSError) else None) or str(exc)
            return _environment(
                check, f'the shell could not be started: {reason}. The check did not run.'
            )
        duration_s = time.monotonic() - started
        output_path = None
        if self._recorder is not None:
            output_path = self._recorder.save_output(
                position, check.name, result.stdout, result.stderr, run=run
            )
        ended = result.timed_out or result.silent
        passed = not ended and result.exit_code == 0
        outcome_class = None if passed else _class_of(result, check)
        # The structured half of the prose: a command a limit ended has no exit
        # of its own, so the code is None exactly when the class says why.
        exit_code = None if ended else result.exit_code
        survivor = _survivor(result) if ended else None
        output_tail, output_truncated = _output_tail(result)
        return CheckResult(
            check=check,
            passed=passed,
            detail='' if passed else _red_detail(result, limit, check.silence_seconds),
            exit_code=exit_code,
            timed_out=result.timed_out,
            duration_s=duration_s,
            output_tail=output_tail,
            output_truncated=output_truncated,
            output_path=output_path,
            outcome_class=outcome_class,
            killed_by=result.killed_by,
            survivor=survivor,
            runs=(
                CheckRun(
                    passed,
                    outcome_class,
                    exit_code,
                    duration_s,
                    result.killed_by,
                    survivor,
                    output_path,
                ),
            ),
        )


def _not_repeated(result: CheckResult, reason: str) -> CheckResult:
    """*result*, that of the last run, with why no further run of it came."""
    said = f'not repeated: {reason}'
    return replace(result, not_repeated=said, detail=f'{result.detail}\n{said}')


def _environment(check: Check, detail: str) -> CheckResult:
    """The red of a check whose command could not be run here."""
    return CheckResult(check=check, passed=False, detail=detail, outcome_class=ENVIRONMENT)


def _class_of(result: ProcResult, check: Check) -> str:
    """The class of the red of a command that was started."""
    if result.timed_out:
        return CAP
    if result.silent:
        return SILENT
    return ENVIRONMENT if result.exit_code in check.environment_exit_codes else PRODUCT


def _survivor(result: ProcResult) -> bool | None:
    """Whether a process outlived the end of a command at a limit; ``None`` when nobody can say."""
    if result.survivor:
        return True
    return False if result.proven else None


def _split_budget(first: int, second: int, budget: int) -> tuple[int, int]:
    """How much of ``budget`` each of two tails of length ``first`` / ``second`` may keep.

    Equal shares, except that a stream which does not need its share donates the remainder
    to the other. So one line of stderr never costs stdout half its budget, and two long
    streams are cut evenly rather than one silencing the other.
    """
    if first + second <= budget:
        return first, second
    half = budget // 2
    if first <= half:
        return first, budget - first
    if second <= half:
        return budget - second, second
    return half, budget - half


def _line_tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``text``, starting at a **line** boundary.

    A character-count tail begins wherever the arithmetic lands, which is usually inside a
    word — and a fragment starting mid-word reads as though the fragment were the failure.
    Observed twice in production: a detail opening inside an unrelated xfail reason, and one
    opening inside a structured log line. Aligning the cut to the previous newline costs at
    most one line and removes the whole class.

    A single line longer than the budget has no boundary to align to; it is cut at the
    nearest space instead, and only mid-token if it has none of those either. Any cut at all
    is marked with a leading ``...`` so a reader — or the fix spawn this text re-briefs —
    knows it is looking at a tail rather than at the start of the output.
    """
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    newline = cut.find('\n')
    if newline != -1:
        return '...\n' + cut[newline + 1 :]
    space = cut.find(' ')
    return '...' + (cut[space:] if space != -1 else cut)


def _red_detail(
    result: ProcResult, timeout_seconds: float, silence_seconds: float | None = None
) -> str:
    """A short, useful reason a check went red.

    A limit is reported as such (the command produced no verdict), with a note when the
    check's own process or its output outlasted it, since what survived may still be working in
    the workspace. It names no kill, because on Windows a command that has exited gets none.
    Without it a process that holds no output may still be left: convoy does not notice that
    one. Otherwise the nonzero exit code is reported with a bounded, labelled tail of **each**
    stream that said anything.

    Both streams, because the previous rule — stderr, falling back to stdout — chose by
    channel rather than by content, so any content at all on stderr meant stdout was never
    read. A subset-scoped pytest run puts its coverage-floor failure on stdout while stderr
    carries only a launcher warning: the real answer was not truncated, it was discarded.
    Labelled, because a reader given two tails needs to know which came from where. Bounded
    per stream by :func:`_split_budget`, so neither can crowd the other out and the whole
    detail stays inside one budget — this text goes into telemetry and into the brief the
    repair spawn is aimed with, so an unbounded one would be paid for twice.
    """
    if result.timed_out or result.silent:
        note = f'timed out after {timeout_seconds:g}s'
        if result.silent:
            note = f'printed nothing for {silence_seconds:g}s, the limit on its silence'
        if result.survivor:
            note += '; a process the check started survived it, and the recorded output stops there'
        return note
    tail, _ = _output_tail(result)
    if not tail:
        return f'exited {result.exit_code}: (no output)'
    return f'exited {result.exit_code}:\n{tail}'


def _output_tail(result: ProcResult) -> tuple[str, bool]:
    """The labelled, bounded tail of each stream that said anything, and whether it was cut.

    The text is ``''`` when neither stream did. The cut leaves blank space around a stream out
    of account.

    The text a red's ``detail`` puts after its ``exited N:`` line, and what a check's
    ``output_tail`` records on a pass as on a red: one rule, so the two never disagree about
    what a command said. Bounded per stream by :func:`_split_budget` inside one
    ``_DETAIL_TAIL_CHARS`` budget.
    """
    stdout, stderr = result.stdout.strip(), result.stderr.strip()
    out_budget, err_budget = _split_budget(len(stdout), len(stderr), _DETAIL_TAIL_CHARS)
    text = '\n'.join(
        f'{label}:\n{tail}'
        for label, tail in (
            ('stdout', _line_tail(stdout, out_budget)),
            ('stderr', _line_tail(stderr, err_budget)),
        )
        if tail
    )
    return text, len(stdout) > out_budget or len(stderr) > err_budget
