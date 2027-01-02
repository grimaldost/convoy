"""Tests for the pure gate verdict.

These pin the two properties the run branches on. ``blocking_red`` is the safety
contract — any blocking check that failed makes it true, full stop.
``independent_red`` is the narrower, trustworthy signal — a blocking *and*
independent check that failed. The invariant that carries the safety claim,
checked with hypothesis, is that independence never *suppresses* ``blocking_red``:
marking a failing blocking check independent can only ever add ``independent_red``
on top, never take a red away.

``Check`` values are built directly here (independent+blocking included), which is
fine — the parse-time guard against that combination lives in ``load_series``, not
on the dataclass.
"""

import subprocess
import sys
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from convoy.core.gate import (
    CheckResult,
    GateVerdict,
    checks_for,
    checks_for_names,
    checks_for_phases,
    decide,
    repair_brief,
    shell_advisories,
)
from convoy.core.spec import PR, Check


def _check(name: str, *, blocking: bool, independent: bool = False) -> Check:
    """A ``Check`` with a placeholder ``run``; the verdict never looks at it."""
    return Check(name=name, run='true', blocking=blocking, independent=independent)


def _result(check: Check, *, passed: bool) -> CheckResult:
    """A green, or the red of a command that ran to its own exit and failed."""
    return CheckResult(
        check=check,
        passed=passed,
        detail='' if passed else 'red',
        outcome_class=None if passed else 'product',
    )


def test_decide_wraps_results_in_order() -> None:
    a = _result(_check('a', blocking=True), passed=True)
    b = _result(_check('b', blocking=False), passed=False)
    verdict = decide([a, b])
    assert isinstance(verdict, GateVerdict)
    assert verdict.results == (a, b)


def test_all_pass_is_neither_red() -> None:
    verdict = decide(
        [
            _result(_check('a', blocking=True), passed=True),
            _result(_check('b', blocking=True, independent=True), passed=True),
            _result(_check('c', blocking=False), passed=True),
        ]
    )
    assert verdict.blocking_red is False
    assert verdict.independent_red is False


def test_empty_is_neither_red() -> None:
    verdict = decide([])
    assert verdict.blocking_red is False
    assert verdict.independent_red is False


def test_blocking_failure_is_blocking_red() -> None:
    verdict = decide([_result(_check('a', blocking=True), passed=False)])
    assert verdict.blocking_red is True
    # Not marked independent, so not an independent red.
    assert verdict.independent_red is False


def test_blocking_independent_failure_is_both_reds() -> None:
    verdict = decide([_result(_check('a', blocking=True, independent=True), passed=False)])
    assert verdict.blocking_red is True
    assert verdict.independent_red is True


def test_non_blocking_failure_is_not_blocking_red() -> None:
    # A red on a non-blocking check must never block, independent or not.
    verdict = decide(
        [
            _result(_check('a', blocking=False), passed=False),
            _result(_check('b', blocking=False, independent=True), passed=False),
        ]
    )
    assert verdict.blocking_red is False
    assert verdict.independent_red is False


def test_independent_blocking_red_still_blocks_alongside_a_plain_red() -> None:
    # A blocking independent red and a blocking implementer red together: both
    # properties hold, and the independent one has not softened the block.
    verdict = decide(
        [
            _result(_check('impl', blocking=True), passed=False),
            _result(_check('oracle', blocking=True, independent=True), passed=False),
        ]
    )
    assert verdict.blocking_red is True
    assert verdict.independent_red is True


# --- property: independence never suppresses blocking_red --------------------
#
# A blocking check that failed makes the gate blocking_red no matter what its
# independence flag is. So for any set of results, flipping every failing
# blocking check's ``independent`` flag to True leaves blocking_red unchanged:
# independence can only add independent_red on top, never remove the block.

_BOOL = st.booleans()
_NOT_PRODUCT = ('seal', 'environment', 'cap', 'silent', None)
_CLASSES = ('product', *_NOT_PRODUCT)


@st.composite
def _results(draw: st.DrawFn) -> tuple[CheckResult, ...]:
    count = draw(st.integers(min_value=0, max_value=6))
    out: list[CheckResult] = []
    for i in range(count):
        blocking = draw(_BOOL)
        independent = draw(_BOOL)
        passed = draw(_BOOL)
        check = _check(f'c{i}', blocking=blocking, independent=independent)
        result = _result(check, passed=passed)
        if not passed:
            result = replace(result, outcome_class=draw(st.sampled_from(_CLASSES)))
        out.append(result)
    return tuple(out)


def _mark_all_independent(results: tuple[CheckResult, ...]) -> tuple[CheckResult, ...]:
    return tuple(
        CheckResult(
            check=Check(
                name=r.check.name,
                run=r.check.run,
                blocking=r.check.blocking,
                independent=True,
            ),
            passed=r.passed,
            detail=r.detail,
            outcome_class=r.outcome_class,
        )
        for r in results
    )


@given(_results())
def test_independence_never_suppresses_blocking_red(results: tuple[CheckResult, ...]) -> None:
    baseline = decide(results).blocking_red
    # Marking every check independent cannot change whether a red blocks.
    all_independent = decide(_mark_all_independent(results)).blocking_red
    assert all_independent == baseline
    # And a blocking failure anywhere always means blocking_red, directly.
    expected = any(not r.passed and r.check.blocking for r in results)
    assert baseline == expected


@given(_results())
def test_a_red_is_independent_exactly_when_an_independent_blocking_check_is_product(
    results: tuple[CheckResult, ...],
) -> None:
    verdict = decide(results)
    product = [r for r in results if r.outcome_class == 'product']
    expected = any(r.check.blocking and r.check.independent for r in product)
    assert verdict.independent_red == expected
    assert verdict.blocking_red or not verdict.independent_red


# --- phase scoping (checks_for) ----------------------------------------------
#
# Scoping decides WHICH checks run for a PR; it never touches what a red means.
# The default — a check with no ``phases`` — must select every PR, so a series that
# scopes nothing behaves exactly as it did before the field existed.


def _pr(pr_id: str, phase: str) -> PR:
    return PR(id=pr_id, branch=pr_id, prompt=f'{pr_id}.md', phase=phase)


def test_unscoped_check_gates_every_pr() -> None:
    check = _check('suite', blocking=True)
    assert checks_for([check], _pr('pr-1', 'core')) == (check,)
    assert checks_for([check], _pr('pr-2', 'extras')) == (check,)


def test_scoped_check_gates_only_its_phases() -> None:
    core = Check(name='core-suite', run='true', blocking=True, phases=('core',))
    late = Check(name='late-suite', run='true', blocking=True, phases=('extras',))
    assert checks_for([core, late], _pr('pr-1', 'core')) == (core,)
    assert checks_for([core, late], _pr('pr-4', 'extras')) == (late,)


def test_check_may_name_several_phases() -> None:
    both = Check(name='shared', run='true', blocking=True, phases=('core', 'extras'))
    assert checks_for([both], _pr('pr-1', 'core')) == (both,)
    assert checks_for([both], _pr('pr-4', 'extras')) == (both,)
    assert checks_for([both], _pr('pr-9', 'docs')) == ()


def test_selection_preserves_declaration_order() -> None:
    a = Check(name='a', run='true', blocking=True, phases=('core',))
    b = _check('b', blocking=True)
    c = Check(name='c', run='true', blocking=True, phases=('core',))
    assert checks_for([a, b, c], _pr('pr-1', 'core')) == (a, b, c)


def test_a_pr_may_select_no_checks() -> None:
    # Deliberately not an error: pre-flight reports it as a non-blocking advisory.
    scoped = Check(name='core-suite', run='true', blocking=True, phases=('core',))
    assert checks_for([scoped], _pr('pr-9', 'docs')) == ()


@given(
    st.lists(st.sampled_from(['core', 'extras', 'docs']), max_size=4),
    st.sampled_from(['core', 'extras', 'docs']),
)
def test_scoping_never_changes_what_a_red_means(phases: list[str], pr_phase: str) -> None:
    """Whatever survives selection is judged by the same rules — a blocking red still blocks."""
    check = Check(name='c', run='true', blocking=True, phases=tuple(phases))
    selected = checks_for([check], _pr('pr-1', pr_phase))
    verdict = decide([_result(c, passed=False) for c in selected])
    assert verdict.blocking_red is bool(selected)


# --- checks_for_phases: the gate-only selection ------------------------------------------


def _scoped(name: str, *phases: str) -> Check:
    return Check(name=name, run='true', blocking=True, phases=phases)


def test_no_phases_selects_the_whole_tuple() -> None:
    checks = (_scoped('a'), _scoped('b', 'core'), _scoped('c', 'later'))
    assert checks_for_phases(checks, ()) == checks


def test_a_phase_selects_unscoped_plus_matching_in_declaration_order() -> None:
    unscoped = _scoped('a')
    core = _scoped('b', 'core')
    later = _scoped('c', 'later')
    assert checks_for_phases((later, unscoped, core), ('core',)) == (unscoped, core)


def test_multiple_phases_union_without_duplicates() -> None:
    both = _scoped('b', 'core', 'later')
    assert checks_for_phases((both, _scoped('c', 'later')), ('core', 'later')) == (
        both,
        _scoped('c', 'later'),
    )


def test_an_unknown_phase_still_selects_the_unscoped_checks() -> None:
    unscoped = _scoped('a')
    assert checks_for_phases((unscoped, _scoped('b', 'core')), ('nope',)) == (unscoped,)


def test_phase_selection_agrees_with_the_per_pr_fold() -> None:
    """One phase tag must select exactly what a PR carrying that tag is gated on."""
    checks = (_scoped('a'), _scoped('b', 'core'), _scoped('c', 'later'))
    pr = PR(id='p', branch='p', prompt='p.md', phase='core', depends_on=())
    assert checks_for_phases(checks, ('core',)) == checks_for(checks, pr)


# --- repair_brief -------------------------------------------------------------------------


def _hinted(name: str, hint: str = '') -> Check:
    return Check(name=name, run='true', blocking=True, independent=False, repair_hint=hint)


def test_repair_brief_is_empty_when_nothing_blocking_failed() -> None:
    """A green gate has nothing to repair, so the section is absent rather than empty-headed."""
    verdict = decide(
        [
            _result(_check('a', blocking=True), passed=True),
            _result(_check('advice', blocking=False), passed=False),
        ]
    )
    assert verdict.blocking_red is False
    assert repair_brief(verdict) == ''


def test_repair_brief_names_the_check_its_detail_and_its_hint() -> None:
    """The three facts a repair is briefed with reach the section verbatim."""
    check = _hinted('refs-fresh', 'run scripts/generate_references.py and commit the diff')
    red = _result(check, passed=False)
    verdict = decide([replace(red, detail='exited 1: stale mirror')])

    section = repair_brief(verdict)

    assert section.startswith('## Failing checks to repair')
    assert 'refs-fresh' in section
    assert 'exited 1: stale mirror' in section
    assert 'repair hint: run scripts/generate_references.py and commit the diff' in section


def test_repair_brief_marks_an_independent_red_as_trustworthy() -> None:
    check = Check(name='oracle', run='true', blocking=True, independent=True)
    verdict = decide([_result(check, passed=False)])
    assert 'independent' in repair_brief(verdict)


# --- reds that are not the implementer's --------------------------------------------------


def _red(
    name: str,
    outcome_class: str | None,
    *,
    blocking: bool = True,
    independent: bool = True,
    hint: str = '',
    restorable: tuple[str, ...] = (),
) -> CheckResult:
    check = Check(
        name=name,
        run='x',
        blocking=blocking,
        independent=independent,
        repair_hint=hint,
    )
    return CheckResult(
        check=check,
        passed=False,
        detail=f'why-{name}',
        outcome_class=outcome_class,
        restorable=restorable,
    )


@pytest.mark.parametrize('outcome_class', ['seal', 'environment', 'cap', 'silent', None])
def test_a_red_that_is_not_product_blocks_and_is_no_independent_red(
    outcome_class: str | None,
) -> None:
    verdict = decide([_red('oracle', outcome_class)])
    assert verdict.blocking_red is True
    assert verdict.independent_red is False


def test_a_red_of_another_class_hides_no_independent_red_beside_it() -> None:
    assert decide([_red('a', 'seal'), _red('b', 'product')]).independent_red is True


def test_a_product_red_is_listed_to_repair_and_an_environment_red_apart() -> None:
    suite = _red('suite', 'product', independent=False, hint='hint-suite')
    tool = _red('tool', 'environment', hint='hint-tool')

    brief = repair_brief(decide([tool, suite]))

    to_repair, heading, apart = brief.partition('\n\n## ')
    assert to_repair.startswith('## Failing checks to repair')
    assert '- suite: why-suite' in to_repair and 'hint-suite' in to_repair
    assert 'tool' not in to_repair
    assert heading
    assert 'not to be repaired' in apart
    assert 'the implementer edits neither the check nor its files' in apart
    assert '- tool (environment, for the operator): why-tool' in apart
    assert 'hint-tool' not in brief
    assert 'suite' not in apart


@pytest.mark.parametrize(
    ('outcome_class', 'role'),
    [
        ('seal', 'check author'),
        ('environment', 'operator'),
        ('cap', 'operator'),
        ('silent', 'operator'),
        (None, 'operator'),
    ],
)
def test_the_brief_names_the_role_of_the_reds_it_holds_and_no_other(
    outcome_class: str | None, role: str
) -> None:
    brief = repair_brief(decide([_red('only', outcome_class)]))
    said = f'- only ({outcome_class or "no class"}, for the {role}): why-only'
    assert said in brief
    other = 'operator' if role == 'check author' else 'check author'
    assert other not in brief


def test_a_brief_with_nothing_to_repair_opens_by_giving_the_implementer_nothing() -> None:
    brief = repair_brief(decide([_red('oracle', 'seal', hint='hint-x')]))
    first = brief.partition('\n')[0]
    assert (
        first == 'Nothing here is for the implementer to repair, whatever the text above it says.'
    )
    assert '## Failing checks to repair' not in brief
    assert 'hint-x' not in brief
    assert 'put back' not in brief


def test_a_pinned_file_in_the_workspace_is_to_be_put_back_by_the_implementer() -> None:
    sealed = _red('oracle', 'seal', restorable=('fixtures/data.txt',))
    other = _red('second', 'seal', restorable=('fixtures/data.txt',))

    brief = repair_brief(decide([sealed, other]))

    first = brief.partition('\n')[0]
    assert first.startswith('Nothing here is for the implementer to repair')
    assert 'pinned file in the workspace' in first
    (said,) = [line for line in brief.splitlines() if 'put back' in line]
    assert said.count('fixtures/data.txt') == 1
    assert 'implementer that changed it' in said
    assert 'never edits the pin' in said


def test_an_advisory_red_of_another_class_is_not_in_the_brief() -> None:
    advice = _red('advice', 'seal', blocking=False, restorable=('a.txt',))
    brief = repair_brief(decide([_red('suite', 'product'), advice]))
    assert 'advice' not in brief and 'put back' not in brief


# --- shell_advisories ---------------------------------------------------------------------

# A WSL launcher path, and the app alias, both outside any home directory.
_SYSTEM32_BASH = r'C:\Windows\System32\bash.exe'
_ALIAS_BASH = r'D:\Apps\Microsoft\WindowsApps\bash.exe'
_GIT_BASH = 'C:/Program Files/Git/bin/bash.exe'


def _run_check(name: str, run: str) -> Check:
    return Check(name=name, run=run, blocking=True)


@pytest.mark.parametrize(
    'bash',
    [
        _SYSTEM32_BASH,
        'c:/windows/system32/BASH.EXE',
        'D:/Windows/System32/bash.exe',
        _ALIAS_BASH,
        'd:/apps/microsoft/windowsapps/BASH.exe',
    ],
)
def test_a_wsl_bash_on_windows_is_one_advisory_naming_the_trap(bash: str) -> None:
    found = shell_advisories([_run_check('suite', 'uv run pytest')], windows=True, bash=bash)
    assert len(found) == 1
    assert found[0].kind == 'shell'
    assert found[0].where == 'bash'
    assert bash in found[0].message
    assert 'System32' in found[0].message or 'WindowsApps' in found[0].message
    assert 'WSL' in found[0].message
    assert "Git's bash" in found[0].message


def test_the_alias_advisory_names_windowsapps() -> None:
    (found,) = shell_advisories([], windows=True, bash=_ALIAS_BASH)
    assert 'WindowsApps' in found.message


def test_the_system32_advisory_names_system32() -> None:
    (found,) = shell_advisories([], windows=True, bash=_SYSTEM32_BASH)
    assert 'System32' in found.message


def test_the_label_comes_from_the_rule_that_matched() -> None:
    # An alias whose folder name happens to contain 'System32' is still the WindowsApps alias.
    bash = r'D:\System32Tools\Microsoft\WindowsApps\bash.exe'
    (found,) = shell_advisories([], windows=True, bash=bash)
    assert 'launcher in WindowsApps' in found.message


@pytest.mark.parametrize('run', ['sh scripts/check.sh', 'bash -lc "make"', 'env FOO=1 make'])
def test_a_check_opening_with_a_posix_launcher_is_advised_on_windows(run: str) -> None:
    found = shell_advisories([_run_check('probe', run)], windows=True, bash=_GIT_BASH)
    assert len(found) == 1
    assert found[0].kind == 'shell'
    assert found[0].where == "[[checks]] 'probe'"
    assert 'cmd.exe' in found[0].message
    # Git's usr/bin puts sh.exe and env.exe on PATH on many hosts: the message hedges, it does
    # not claim cmd.exe never finds them.
    assert 'neither' not in found[0].message
    assert "Git's usr/bin" in found[0].message


def test_leading_whitespace_does_not_hide_a_posix_launcher() -> None:
    found = shell_advisories([_run_check('probe', '  	sh run.sh')], windows=True, bash=None)
    assert [a.where for a in found] == ["[[checks]] 'probe'"]


@pytest.mark.parametrize('run', ['uv run pytest', 'shellcheck x.sh', 'bashful go', 'sh'])
def test_other_commands_are_not_advised(run: str) -> None:
    assert shell_advisories([_run_check('d', run)], windows=True, bash=_GIT_BASH) == ()


def test_each_trap_gets_its_own_advisory_in_order() -> None:
    checks = [
        _run_check('a', 'sh a.sh'),
        _run_check('b', 'uv run pytest'),
        _run_check('c', 'env X=1 y'),
    ]
    found = shell_advisories(checks, windows=True, bash=_SYSTEM32_BASH)
    assert [a.where for a in found] == ['bash', "[[checks]] 'a'", "[[checks]] 'c'"]


def _sets(name: str) -> Check:
    return Check(name='own', run='uv run pytest', blocking=True, env={name: 'x'})


@pytest.mark.parametrize('name', ['PATH', 'Path', 'path'])
def test_no_wsl_bash_advisory_for_a_check_that_sets_its_own_path(name: str) -> None:
    """The host's bash says nothing of such a check, whose own PATH was not said to lead to
    the WSL one."""
    assert shell_advisories([_sets(name)], windows=True, bash=_SYSTEM32_BASH) == ()


def test_the_wsl_bash_advisory_stays_for_a_check_on_the_host_s_path() -> None:
    checks = [_sets('PATH'), _run_check('plain', 'uv run pytest'), _sets('PATHEXT')]
    for selected in (checks, checks[1:], checks[2:]):
        (found,) = shell_advisories(selected, windows=True, bash=_SYSTEM32_BASH)
        assert found.where == 'bash'


@pytest.mark.parametrize('bash', [_SYSTEM32_BASH, _ALIAS_BASH])
def test_the_wsl_bash_advisory_follows_the_path_each_check_runs_with(bash: str) -> None:
    """The host's bash is Git's; the folder the file's PATH leads to is not."""
    checks = [_sets('Path'), _run_check('plain', 'uv run pytest')]

    (found,) = shell_advisories(
        checks, windows=True, bash=_GIT_BASH, bash_on_own_path={'own': bash}
    )

    assert (found.kind, found.where) == ('shell', 'bash')
    assert "check 'own'" in found.message
    assert 'WSL' in found.message
    # The folder comes from the file's PATH, so it is named by its kind and never quoted.
    assert bash not in found.message
    assert bash.rsplit('\\', 1)[0] not in found.message


def test_an_own_path_that_leads_to_git_s_bash_or_to_none_is_not_advised() -> None:
    for resolved in (_GIT_BASH, None):
        assert (
            shell_advisories(
                [_sets('PATH')],
                windows=True,
                bash=_SYSTEM32_BASH,
                bash_on_own_path={'own': resolved},
            )
            == ()
        )


def test_nothing_is_advised_off_windows() -> None:
    checks = [_run_check('a', 'sh a.sh'), _run_check('c', 'env X=1 y')]
    assert shell_advisories(checks, windows=False, bash=_SYSTEM32_BASH) == ()


def test_git_bash_and_a_missing_bash_are_silent() -> None:
    checks = [_run_check('d', 'uv run pytest')]
    assert shell_advisories(checks, windows=True, bash=_GIT_BASH) == ()
    assert shell_advisories(checks, windows=True, bash=None) == ()


def test_importing_core_gate_alone_succeeds() -> None:
    """``core.preflight`` imports ``core.gate``, so ``Advisory`` must live in a leaf module."""
    done = subprocess.run(
        [sys.executable, '-c', 'import convoy.core.gate'], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_advisory_is_one_type_whichever_module_names_it() -> None:
    from convoy.core.advisory import Advisory
    from convoy.core.preflight import Advisory as FromPreflight

    assert FromPreflight is Advisory


def test_a_check_result_carries_the_record_fields_as_defaults() -> None:
    """``duration_s`` and ``output_tail`` are defaulted, so existing constructors still work."""
    result = CheckResult(check=_check('a', blocking=True), passed=True, detail='')
    assert result.duration_s is None
    assert result.output_tail == ''


# --- selection by name --------------------------------------------------------------------


def _named(*names: str) -> tuple[Check, ...]:
    return tuple(_check(name, blocking=True) for name in names)


def test_checks_for_names_keeps_declaration_order_and_takes_a_name_once() -> None:
    a, b, c = _named('a', 'b', 'c')

    assert checks_for_names((a, b, c), ('c', 'a', 'c')) == (a, c)


def test_checks_for_names_with_no_name_is_the_whole_gate() -> None:
    checks = _named('a', 'b')

    assert checks_for_names(checks, ()) == checks
