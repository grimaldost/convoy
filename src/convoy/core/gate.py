"""The gate verdict (pure; no I/O).

Turns per-check results into a ``GateVerdict``. Two properties drive the run:
``blocking_red`` decides the merge/exit (a red is a red — full stop), and
``independent_red`` reports whether a *trustworthy* red (a blocking check the
implementer cannot reach) failed, which is what a fix loop may safely repair
against. Independence never suppresses ``blocking_red``: an independent-blocking
red is still a red.

A red also carries a class, assigned by rule, which decides who acts on it and nothing else.
Only a ``product`` red, from a command that ran to its own exit and failed, is the
implementer's to repair; one of any other class can be a ``blocking_red`` and never an
``independent_red``. All command execution lives in the shell runner
(``convoy.interface.gate_runner``); this module never touches the filesystem.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from convoy.core.advisory import Advisory
from convoy.core.spec import BOTH, PR, Check

# The class of a red (``CheckResult.outcome_class``).
PRODUCT = 'product'
SEAL = 'seal'
ENVIRONMENT = 'environment'
CAP = 'cap'
SILENT = 'silent'
# Who acts on a red of each class. A role names a part and not a person: where nobody has
# divided the parts, each is whoever runs the gate.
_ROLES: Mapping[str, str] = MappingProxyType(
    {
        PRODUCT: 'implementer',
        SEAL: 'check author',
        ENVIRONMENT: 'operator',
        CAP: 'operator',
        SILENT: 'operator',
    }
)


def role_of(outcome_class: str | None) -> str:
    """Who acts on a red of *outcome_class*; the operator for one with no class."""
    return _ROLES.get(outcome_class or '', 'operator')


class GateUsageError(ValueError):
    """A gate-only invocation that cannot yield a meaningful verdict.

    The gate-only service refuses these before running anything — the caller asked a
    question the given spec + arguments cannot answer, which is a usage defect, not a
    red gate. Defined here (pure, data-only) so the classification that maps them to a
    ``usage`` outcome can live anywhere without importing the service.
    """


class EmptySelectionError(GateUsageError):
    """The selection is empty — a vacuous green, refused fail-closed."""


class UnknownPhaseError(GateUsageError):
    """A requested phase tag is not one the gate knows — the named gate cannot run.

    The known tags are :func:`known_phases`.

    The run-side twin is pre-flight's ``check_phases`` problem: a tag typo silently
    disabling a check is worse than a missing check, because the result still looks
    gated. Without this, a typo'd tag selects only the unscoped checks and reports
    green while the check the caller named the phase FOR never ran.
    """


class UnknownCheckError(GateUsageError):
    """A requested check name is the name of no check — the named gate cannot run.

    Running the names that do exist would answer a narrower question than the one asked,
    and report it green.
    """


class MixedSelectionError(GateUsageError):
    """Two parts of the question that do not agree: checks named together with a phase tag, or a
    check named that gates none of the tasks named or is not judged at the point asked for."""


class AdvisoryOnlySelectionError(GateUsageError):
    """The selection contains no blocking check — nothing can block, so nothing gates.

    Inside a series an ungated PR is the author's declared choice and pre-flight
    advises about it; a gate-only caller asked a question, and ``ok: true`` from a
    selection that cannot say no is the vacuous assurance this surface refuses. A task
    that states ``ungated`` in its ``[[prs]]`` table is the author's choice said in the
    file, which a gate asked about it takes.
    """


class IsolationRefusedError(GateUsageError):
    """A blocking independent check's isolation cannot be backed — a spec defect.

    The run reports this identical defect as a pre-flight ``usage`` problem before
    anything executes; the gate-only surface classifies it the same way rather than
    synthesizing a failing check result, so an auto-repair loop keyed on
    ``independent_red`` is never launched against a misconfiguration it cannot fix.
    ``blocked`` alone does not say that the work is bad: the class of each red says who acts.
    A file a check pins may have changed, which is a red of that check
    (``CheckResult.pin_failed``) and not a refusal, so that it does not cost the verdict of
    the others.
    """


class LogDirError(GateUsageError):
    """The folder named for the run's record cannot be used.

    It is the workspace or lies inside it, holds something already, or cannot be made. The
    caller asked for a record in that place, so the gate is refused before any check runs
    rather than run without one.
    """


@dataclass(frozen=True)
class CheckRun:
    """One run of a check's command: what it gave, and the class when that was a red."""

    passed: bool
    outcome_class: str | None
    exit_code: int | None
    duration_s: float
    # Of a run a limit ended, what ended it and whether a process outlived that, as in
    # ``CheckResult``.
    killed_by: str | None = None
    survivor: bool | None = None
    # The file with the whole output of this run; ``None`` when nothing recorded it.
    output_path: str | None = None


@dataclass(frozen=True)
class CheckResult:
    check: Check
    passed: bool
    detail: str
    # The structured half of ``detail``, for a consumer that branches rather than
    # parses prose: the command's process exit code (``None`` when it never ran to an
    # exit — a limit that ended it, or a check whose command a guard did not run) and whether the
    # time limit ended it. Defaulted so existing constructors and telemetry are unchanged.
    exit_code: int | None = None
    timed_out: bool = False
    # The record half, for a consumer that wants what the command did rather than only
    # whether it passed: its wall time in seconds (``None`` when it never ran, as for a
    # failed pin) and the labelled tails of its output, kept on a
    # pass as on a red. Defaulted like the two fields above, and not serialized into run
    # telemetry, which reads ``CheckResult`` field by field.
    duration_s: float | None = None
    output_tail: str = ''
    # Where the rest of the output is: whether ``output_tail`` leaves out any of what was read,
    # and the file that holds all of it (``None`` when none was written). Neither reaches run
    # telemetry either.
    output_truncated: bool = False
    output_path: str | None = None
    # The seconds the check had, from its own ``timeout_seconds`` or the file's. Not in run
    # telemetry either; ``None`` for a result no gate runner made.
    timeout_seconds: float | None = None
    # Whether a file the check pins is why its command did not run
    # (``interface.pin_probe``). Such a red blocks like any other and is no evidence about the
    # work. No run telemetry field carries it.
    pin_failed: bool = False
    # The class of a red: ``PRODUCT``, ``SEAL``, ``ENVIRONMENT``, ``CAP`` or ``SILENT``. ``None``
    # for a green, and for the one red that only ``convoy run`` can have: an isolation that nothing
    # backs. No run telemetry field carries it.
    outcome_class: str | None = None
    # What ended the command at a limit: ``job object``, ``control group``, ``process group`` or
    # ``process tree``. ``None`` when nothing was killed. No run telemetry field carries it, nor
    # the next.
    killed_by: str | None = None
    # Whether a process of the command outlived its end at a limit: true when one was noticed,
    # false when what ended the command proves that none did, ``None`` when nobody can say, and for
    # a command no limit ended.
    survivor: bool | None = None
    # The runs of the command, in order; empty for a check whose command did not run. The
    # result is that of the last one.
    runs: tuple[CheckRun, ...] = ()
    # Why a repeat that was due did not run; ``None`` when none was kept from running.
    not_repeated: str | None = None
    # Of a seal red, the pinned files that lie in the workspace and are not as pinned, as the
    # check writes them: an implementer that changed one can put it back.
    restorable: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateVerdict:
    results: tuple[CheckResult, ...]

    @property
    def blocking_red(self) -> bool:
        "Any blocking check failed. A red is a red — this drives the merge/exit decision."
        return any(not r.passed and r.check.blocking for r in self.results)

    @property
    def independent_red(self) -> bool:
        """A blocking *independent* check failed — a trustworthy signal (safe to auto-fix against).

        Only a ``product`` red counts: one of any other class is no evidence about the work.
        """
        return any(
            not r.passed and r.check.blocking and r.check.independent and r.outcome_class == PRODUCT
            for r in self.results
        )


def decide(results: Sequence[CheckResult]) -> GateVerdict:
    """Wrap results into a verdict (pure)."""
    return GateVerdict(results=tuple(results))


def repair_brief(verdict: GateVerdict) -> str:
    """The failing-checks section a repair attempt is briefed with — ``''`` when nothing blocks.

    Lists every blocking check that is red, with its ``name`` and ``detail``. The ``product``
    reds come first, as what there is to repair, and — when the check declares a
    ``repair_hint`` — with the repo's own repair recipe verbatim, so a fix attempt is not left
    inferring a regeneration command from failure text. Whether any of those reds is
    *independent* is recorded as provenance only — it never changes that the red blocks; the
    re-gate is the arbiter.

    A red of any other class stands apart, after those, with the role that acts on it
    (:func:`role_of`) and no hint. When there is nothing else, the first line says that the
    implementer has nothing to repair, because the caller may put a request to repair above it.
    A pinned file may lie where the implementer reaches it, and one it changed is the
    exception: putting it back is then what turns the check green, so both places say it, and
    neither says it of any other file.

    Pure text over a verdict, so the run's own fix loop and the gate-only envelope hand
    out the same words: an orchestrator that runs the gate standalone gets the section
    convoy would have briefed its own fix spawn with, rather than reconstructing it from
    the per-check fields.
    """
    failures = [r for r in verdict.results if not r.passed and r.check.blocking]
    repairable = [r for r in failures if r.outcome_class == PRODUCT]
    others = [r for r in failures if r.outcome_class != PRODUCT]
    sections: list[str] = []
    if repairable:
        sections.append(_to_repair(repairable, trustworthy=verdict.independent_red))
    elif others:
        exception = ''
        if any(r.restorable for r in others):
            exception = ' The one exception is a pinned file in the workspace, named below.'
        sections.append(
            'Nothing here is for the implementer to repair, whatever the text above it says.'
            + exception
        )
    if others:
        sections.append(_not_to_repair(others))
    return '\n\n'.join(sections)


def _to_repair(failures: Sequence[CheckResult], *, trustworthy: bool) -> str:
    lines = ['## Failing checks to repair', '']
    if trustworthy:
        lines.append(
            'At least one failing check is independent (author-supplied, unreachable '
            'by you) — its red is a trustworthy signal.'
        )
        lines.append('')
    for result in failures:
        lines.append(f'- {result.check.name}: {result.detail}')
        if result.check.repair_hint:
            lines.append(f'  repair hint: {result.check.repair_hint}')
    return '\n'.join(lines)


def _not_to_repair(failures: Sequence[CheckResult]) -> str:
    lines = [
        '## Reds for others',
        '',
        'These reds are not to be repaired: the implementer edits neither the check nor its '
        'files. After each name stand the class of the red and who acts on it.',
        '',
    ]
    lines += [
        f'- {r.check.name} ({r.outcome_class or "no class"}, for the '
        f'{role_of(r.outcome_class)}): {r.detail}'
        for r in failures
    ]
    restorable = dict.fromkeys(path for r in failures for path in r.restorable)
    if restorable:
        named = ', '.join(f'`{path}`' for path in restorable)
        lines += [
            '',
            f'One exception, for pinned files in the workspace: {named}. The implementer that '
            f'changed it is to put back what was there, and never edits the pin.',
        ]
    return '\n'.join(lines)


def judged_there(check: Check, at: str) -> bool:
    """Whether *check* is judged at the point *at*, ``attempt`` or ``integration``.

    A gate-only invocation judges at one point. ``convoy run`` asks nothing of it.
    """
    return check.judged_at in (at, BOTH)


def checks_for(checks: Sequence[Check], pr: PR) -> tuple[Check, ...]:
    """The checks that gate ``pr``, in declaration order.

    A check with no ``phases`` gates every PR — the series-global default, so a series
    that sets ``phases`` nowhere selects the whole tuple for every PR and behaves exactly
    as it did before the field existed. A check that names phases gates only the PRs
    whose ``phase`` tag is among them, which is what lets an incremental series run: PR1
    is not gated on a check belonging to a phase PR4 will land.

    Scoping narrows *which checks run*, never what a red means. Whatever is selected here
    is judged by :func:`decide` under the same rules — a blocking red still blocks.
    Selecting nothing is possible and is deliberately not an error: the series author may
    leave a PR ungated (a docs-only PR, say), and pre-flight reports that as a non-blocking
    advisory rather than refusing to run.
    """
    return tuple(check for check in checks if not check.phases or pr.phase in check.phases)


def checks_for_phases(checks: Sequence[Check], phases: Sequence[str]) -> tuple[Check, ...]:
    """The checks a gate-only invocation runs, in declaration order.

    The phase-tag counterpart of :func:`checks_for`, for a caller that stands at no PR
    boundary: no tags selects the whole tuple (the whole gate), and one tag selects
    exactly what :func:`checks_for` selects for a PR carrying it — the unscoped checks
    plus the ones scoped to that tag. Several tags union, so an invocation can stand in
    for a span of phases at once (the gate-only service also judges each tag by itself,
    ``gate_service.select_checks``). Selecting nothing is possible here too; the *caller*
    decides what an empty selection means, and the gate-only service refuses it
    (fail-closed) where the per-PR run deliberately does not, unless every task it was
    asked about states ``ungated``.
    """
    if not phases:
        return tuple(checks)
    return tuple(
        check
        for check in checks
        if not check.phases or any(phase in check.phases for phase in phases)
    )


def known_phases(checks: Sequence[Check], pr_phases: Sequence[str]) -> frozenset[str]:
    """The phase tags a gate-only invocation may be asked for.

    Those the checks list, and *pr_phases*: the ``[[prs]].phase`` tags of a file whose check
    carries ``phases_from`` (``GateSpec.pr_phases``), empty otherwise. A tag only ``[[prs]]``
    declares selects the unscoped checks, which is what a run takes for that PR.
    """
    return frozenset(pr_phases).union(*(check.phases for check in checks))


def checks_for_names(checks: Sequence[Check], names: Sequence[str]) -> tuple[Check, ...]:
    """The checks named, in declaration order; no name selects the whole tuple.

    A name given twice selects its check once. A name no check has selects nothing here;
    the gate-only service refuses it before asking.
    """
    if not names:
        return tuple(checks)
    wanted = set(names)
    return tuple(check for check in checks if check.name in wanted)


# The launchers whose use under ``cmd.exe`` can fail in a way that costs a whole gate run: ``sh``
# and ``env`` are on a Windows PATH only when Git's ``usr/bin`` is, and ``bash`` there is often
# the WSL launcher.
_POSIX_LAUNCHERS = ('sh ', 'bash ', 'env ')


def _wsl_bash_folder(path: str) -> str | None:
    """The folder that makes ``path`` the WSL launcher: ``'System32'`` or ``'WindowsApps'``.

    ``None`` when ``path`` is neither the System32 ``bash.exe`` nor the WindowsApps alias.
    """
    normal = path.replace('\\', '/').lower()
    if normal.endswith('/windows/system32/bash.exe'):
        return 'System32'
    if '/microsoft/windowsapps/' in normal and normal.endswith('/bash.exe'):
        return 'WindowsApps'
    return None


def path_set_by_file(check: Check) -> str | None:
    """The ``PATH`` the file sets for *check*, in any spelling; ``None`` when it sets none."""
    return next((value for name, value in check.env.items() if name.upper() == 'PATH'), None)


def _wsl_bash_advisory(subject: str, folder: str) -> Advisory:
    return Advisory(
        kind='shell',
        where='bash',
        message=(
            f'{subject} the WSL launcher in {folder}, not '
            "Git's bash; a check that runs bash runs it under WSL. Put Git's bash "
            'first on PATH or call it by its full path.'
        ),
    )


def shell_advisories(
    checks: Sequence[Check],
    *,
    windows: bool,
    bash: str | None,
    bash_on_own_path: Mapping[str, str | None] = MappingProxyType({}),
) -> tuple[Advisory, ...]:
    """Located ``shell`` advisories for the Windows traps a check command meets (pure).

    A check runs through the platform's shell, which is ``cmd.exe`` on Windows and ``/bin/sh``
    elsewhere. Off Windows there is nothing to say. On Windows:

    - an advisory with ``where = 'bash'`` for each ``bash`` a check runs with that is the WSL
      launcher: a ``bash.exe`` in the ``Windows`` ``System32`` folder on any drive, or one
      under a ``Microsoft`` ``WindowsApps`` folder (the WSL app alias), compared in any case
      and with either slash. A check that calls ``bash`` then runs a Linux shell with a
      different filesystem, not Git's bash. ``bash`` is the host PATH's resolution (``None``
      when absent) and speaks for the checks that set no ``PATH``. For one that does,
      *bash_on_own_path* gives, by check name, what ``bash`` resolves to there; that folder
      comes from the file, so the message names its kind and not its path;
    - one advisory per check whose ``run``, with leading whitespace stripped, opens with
      ``sh ``, ``bash `` or ``env ``: ``cmd.exe`` finds ``sh`` and ``env`` only when Git's
      ``usr/bin`` is on PATH, and a ``bash`` resolved this way may be the launcher above.
    """
    if not windows:
        return ()
    found: list[Advisory] = []
    folder = None if bash is None else _wsl_bash_folder(bash)
    on_host_path = not checks or any(path_set_by_file(check) is None for check in checks)
    if folder is not None and on_host_path:
        found.append(_wsl_bash_advisory(f'bash on PATH resolves to {bash},', folder))
    for check in checks:
        if path_set_by_file(check) is None:
            continue
        own = bash_on_own_path.get(check.name)
        own_folder = None if own is None else _wsl_bash_folder(own)
        if own_folder is not None:
            subject = f'bash on the PATH the file sets for check {ascii(check.name)} is'
            found.append(_wsl_bash_advisory(subject, own_folder))
    for check in checks:
        if check.run.lstrip().startswith(_POSIX_LAUNCHERS):
            found.append(
                Advisory(
                    kind='shell',
                    where=f'[[checks]] {check.name!r}',
                    message=(
                        'this command runs under cmd.exe on Windows, which finds sh and env '
                        "only when Git's usr/bin is on PATH and may resolve bash to the WSL "
                        "launcher; call the interpreter by its full path (Git's bash) or use a "
                        'command cmd.exe runs.'
                    ),
                )
            )
    return tuple(found)
