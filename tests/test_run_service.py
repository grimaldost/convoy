"""Tests for the shared headless run service (interface/run_service.py)."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from convoy.core.exit_codes import EXIT_OK
from convoy.core.preflight import Problem
from convoy.core.spec import (
    PR,
    Branches,
    Budgets,
    Check,
    Governance,
    Paths,
    Review,
    Series,
    Tools,
)
from convoy.interface import run_service
from convoy.interface.drivers.headless import RunOutcome
from convoy.interface.gate_service import machine_slots
from convoy.interface.git import Git, GitError
from convoy.interface.headless_spawn import HeadlessSpawn
from convoy.interface.run_service import PreflightError, run_series_headless
from convoy.interface.run_summary import TREE_ONLY_CLEANUP_STEPS
from convoy.interface.spawn import FakeSpawn, SpawnRequest, SpawnResult, budget_result, ok_result
from convoy.interface.workspace_lock import workspace_lock


def _series(prompts: Path, outputs: Path) -> Series:
    return Series(
        id='s',
        version='1',
        branches=Branches(base='base', integration='integration'),
        paths=Paths(prompts=str(prompts), outputs=str(outputs)),
        governance=Governance(
            effort='low',
            permission_mode='default',
            timeout_seconds=60,
            budgets=Budgets(implementation=1.0, review=1.0, fix=1.0),
            tools=Tools(implementation=('Read',), review=(), fix=()),
            model='claude-haiku-5-5',
        ),
        review=Review(blocking=False, max_fix_attempts=0),
        checks=(),
        prs=(PR(id='pr-1', branch='pr-1', prompt='pr1.md', phase='p'),),
    )


def _clean(tmp_path: Path) -> tuple[Path, Series, Path]:
    ws = tmp_path / 'ws'
    ws.mkdir()
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / 'pr1.md').write_text('do it')
    outputs = tmp_path / 'outputs'
    return ws, _series(prompts, outputs), outputs


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(['git', *args], cwd=repo, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def _init_repo(ws: Path) -> None:
    """Init a real git repo at ``ws`` on branch ``base`` with one commit — matches ``_series``."""
    _git(ws, 'init', '-b', 'base')
    _git(ws, 'config', 'user.email', 'test@example.com')
    _git(ws, 'config', 'user.name', 'Test User')
    (ws / 'README.md').write_text('initial\n', encoding='utf-8')
    _git(ws, 'add', '-A')
    _git(ws, 'commit', '-m', 'initial commit')


def test_preflight_failure_raises_before_any_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / 'ws'
    ws.mkdir()
    prompts = tmp_path / 'prompts'
    prompts.mkdir()  # no pr1.md -> a prompt problem
    outputs = tmp_path / 'outputs'
    series = _series(prompts, outputs)

    called: list[int] = []
    monkeypatch.setattr(run_service, 'run_series', lambda *a, **k: called.append(1))

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r')
    assert excinfo.value.problems  # the located problems ride along
    assert called == []  # engine never reached
    assert not outputs.exists()  # no output dir created before the run


def test_clean_run_isolates_by_default_and_returns_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, outputs = _clean(tmp_path)
    captured: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        captured['spawn'] = k['spawn']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    outcome = run_series_headless(series, ws, run_id='r')
    assert outcome == RunOutcome('completed', True, EXIT_OK)
    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is not None  # a credential-only isolated dir was passed
    assert outputs.is_dir()  # the telemetry output dir was created


def test_the_checks_of_a_run_take_no_slot_and_are_told_of_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One gate has the machine's only slot. A run's check starts all the same, as no gate's."""
    ws, series, _outputs = _clean(tmp_path)
    script = tmp_path / 'look.py'
    script.write_text(
        'import json, os, pathlib\n'
        "queue = pathlib.Path(os.environ['CONVOY_HOME']).glob('gate-slots/*/*')\n"
        "kinds = sorted(path.name.split('-')[0] for path in queue)\n"
        "print(json.dumps([os.environ.get('CONVOY_GATE_RUN'), kinds]))\n",
        encoding='utf-8',
    )
    seen: list[str] = []

    def _fake(*_a: object, **k: Any) -> RunOutcome:
        check = Check('look', f'"{sys.executable}" "{script}"', blocking=True)
        (result,) = k['gate_runner'].run(ws, [check])
        seen.append(result.output_tail.removeprefix('stdout:\n'))
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    with machine_slots(os.environ).turn('another', tmp_path):
        run_series_headless(series, ws, run_id='r')
    assert [json.loads(text) for text in seen] == [[None, ['run', 'slot']]]


def test_config_isolation_off_inherits_the_operator_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _outputs = _clean(tmp_path)
    captured: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        captured['spawn'] = k['spawn']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r', config_isolation=False)
    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is None  # inherits the operator config


def test_fresh_true_resets_the_workspace_before_the_engine_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _outputs = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'checkout', '-b', 'pr-1')
    _git(ws, 'checkout', '-b', 'integration')
    _git(ws, 'checkout', 'base')

    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r', fresh=True)

    assert Git(ws).current_branch() == 'base'
    result = subprocess.run(
        ['git', 'branch', '--list'], cwd=ws, capture_output=True, text=True, check=True
    )
    assert 'pr-1' not in result.stdout
    assert 'integration' not in result.stdout


def test_fresh_clears_the_debris_a_halt_leaves_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case --fresh could not serve, which is also the common one.

    A budget or infrastructure halt returns BEFORE the truncated spawn's work is committed,
    so it leaves exactly the uncommitted changes and untracked files that branch deletion
    cannot remove — and that abort the checkout --fresh itself needs. Budget halts were two
    of ten terminal runs on disk. --fresh now performs `clean`'s tree-restoring steps first,
    so there is one destructive path rather than two with a gap between them.
    """
    ws, series, _outputs = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'checkout', '-b', 'pr-1')
    _git(ws, 'checkout', 'base')
    (ws / 'README.md').write_text('modified by a truncated spawn\n')
    (ws / 'debris.txt').write_text('left uncommitted by the halt\n')
    (ws / 'subdir').mkdir()
    (ws / 'subdir' / 'more.txt').write_text('nested debris\n')

    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r', fresh=True)

    assert (ws / 'README.md').read_text() == 'initial\n'
    assert not (ws / 'debris.txt').exists()
    assert not (ws / 'subdir').exists()
    assert Git(ws).current_branch() == 'base'
    assert Git(ws).status_porcelain() == ()


def test_fresh_false_touches_nothing_in_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The escalation is opt-in: without the flag a dirty tree is left exactly as it was.

    The run refuses it at pre-flight (see the dirty-tree tests below) rather than wiping it.
    """
    ws, series, _outputs = _clean(tmp_path)
    _init_repo(ws)
    (ws / 'debris.txt').write_text('mine\n')

    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    with pytest.raises(PreflightError):
        run_series_headless(series, ws, run_id='r', fresh=False)

    assert (ws / 'debris.txt').read_text() == 'mine\n'


def test_fresh_false_leaves_existing_branches_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _outputs = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'checkout', '-b', 'pr-1')
    _git(ws, 'checkout', 'base')

    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r', fresh=False)

    result = subprocess.run(
        ['git', 'branch', '--list'], cwd=ws, capture_output=True, text=True, check=True
    )
    assert 'pr-1' in result.stdout


def test_seat_probe_failure_raises_preflight_before_any_git_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead seat halts the run with zero side effects: no reset, no output dir, no engine.

    Production halted twice at PR1 on an expired seat — after branches were staged. The
    probe must fail the run before ``fresh`` branch surgery or any staging.
    """
    ws, series, outputs = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'checkout', '-b', 'pr-1')  # a leftover series branch fresh=True would delete
    _git(ws, 'checkout', 'base')

    called: list[int] = []
    monkeypatch.setattr(run_service, 'run_series', lambda *_a, **_k: called.append(1))
    monkeypatch.setattr(
        run_service,
        'seat_problem',
        lambda *_a, **_k: Problem(
            kind='seat', where='[governance]', message='seat probe failed: Not logged in'
        ),
    )

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r', fresh=True)

    assert any(problem.kind == 'seat' for problem in excinfo.value.problems)
    assert called == []  # the engine never ran
    assert not outputs.exists()  # no output dir was created
    branches = subprocess.run(
        ['git', 'branch', '--list'], cwd=ws, capture_output=True, text=True, check=True
    )
    assert 'pr-1' in branches.stdout  # the fresh reset never ran either


def test_seat_probe_receives_the_isolated_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe tests the SAME seat the scored run will use — the isolated credential dir."""
    ws, series, _outputs = _clean(tmp_path)
    captured: dict[str, object] = {}

    def _probe(spawn: object, *_a: object, **_k: object) -> None:
        captured['spawn'] = spawn
        return None

    monkeypatch.setattr(run_service, 'seat_problem', _probe)
    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )

    run_series_headless(series, ws, run_id='r')

    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is not None  # probed under the credential-only config


def test_run_releases_the_workspace_lock_so_a_second_run_is_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _outputs = _clean(tmp_path)

    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r1')
    run_series_headless(series, ws, run_id='r2')  # would raise WorkspaceBusyError if r1 leaked

    with workspace_lock(ws):
        pass  # confirms the lock is free after both runs


def test_rerun_without_fresh_fails_where_fresh_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, outputs = _clean(tmp_path)
    _init_repo(ws)

    from convoy.interface.drivers.headless import run_series
    from convoy.interface.gate_runner import SubprocessGateRunner
    from convoy.interface.spawn import FakeSpawn, ok_result
    from convoy.interface.telemetry_writer import TelemetryWriter

    outputs.mkdir(parents=True, exist_ok=True)
    run_series(
        series,
        ws,
        spawn=FakeSpawn([ok_result()]),
        git=Git(ws),
        gate_runner=SubprocessGateRunner(series.governance.timeout_seconds),
        telemetry=TelemetryWriter(outputs / 'spawns.jsonl'),
        run_id='r1',
    )  # first run: branches into pr-1 and integration, then merges back to base

    # A bare re-run would recreate the same branches and fail loud.
    with pytest.raises(GitError):
        Git(ws).checkout('pr-1', create=True)
    Git(ws).checkout('base')

    # fresh=True resets the workspace first, so a second run's checkout -b calls succeed
    # where they would otherwise collide with the branches the first run left behind.
    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)
    run_series_headless(series, ws, run_id='r2', fresh=True)
    Git(ws).checkout('pr-1', create=True)  # would have raised GitError before the reset


# --- resume consistency ------------------------------------------------------
#
# Both checks run in pre-flight, before the lock, the seat probe, or any git mutation, so
# an incoherent request costs nothing.


def test_resume_with_fresh_is_a_preflight_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They contradict: fresh deletes the integration branch resume continues from."""
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'branch', 'integration')

    called: list[int] = []
    monkeypatch.setattr(run_service, 'run_series', lambda *a, **k: called.append(1))

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r', fresh=True, resume=True)

    kinds = {problem.kind for problem in excinfo.value.problems}
    assert 'resume' in kinds
    assert 'mutually exclusive' in ' '.join(p.message for p in excinfo.value.problems)
    assert called == []


def test_resume_without_an_integration_branch_is_a_preflight_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to resume. Silently starting a full run instead would spend real money."""
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)  # base only; no integration branch

    called: list[int] = []
    monkeypatch.setattr(run_service, 'run_series', lambda *a, **k: called.append(1))

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r', resume=True)

    messages = ' '.join(p.message for p in excinfo.value.problems)
    assert 'nothing to resume' in messages
    assert 'integration' in messages
    assert called == []


def test_a_normal_run_is_unaffected_by_the_resume_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --resume neither check applies, so a first run needs no integration branch."""
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)

    seen: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        seen['resume'] = k['resume']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    monkeypatch.setattr(run_service, 'seat_problem', lambda *a, **k: None)

    outcome = run_series_headless(series, ws, run_id='r')
    assert outcome == RunOutcome('completed', True, EXIT_OK)
    assert seen['resume'] is False


def test_resume_threads_through_to_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    _git(ws, 'branch', 'integration')

    seen: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        seen['resume'] = k['resume']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    monkeypatch.setattr(run_service, 'seat_problem', lambda *a, **k: None)

    run_series_headless(series, ws, run_id='r', resume=True)
    assert seen['resume'] is True


# --- advisories on the run path -----------------------------------------------------------
#
# They used to be computed here and thrown away: only `convoy validate` and a dry run ever
# surfaced one, so ADR-0008's ungated-PR advisory said nothing on the run that actually
# integrated the unverified PR. `_series` declares no checks, so pre-flight always has one
# to say.


def test_advisories_reach_the_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, series, _ = _clean(tmp_path)
    seen: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        seen['advisories'] = k['advisories']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(run_service, 'run_series', _fake)
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    run_series_headless(series, ws, run_id='r')

    advisories = seen['advisories']
    assert isinstance(advisories, tuple)
    assert [a.kind for a in advisories] == ['gate']
    assert 'integrates unverified' in advisories[0].message


def test_an_advisory_still_never_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carrying them must not have turned advice into a failure — the ADR-0008 invariant."""
    ws, series, _ = _clean(tmp_path)
    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: None)

    assert run_series_headless(series, ws, run_id='r') == RunOutcome('completed', True, EXIT_OK)


def test_start_report_separates_advice_from_what_gates_the_run(tmp_path: Path) -> None:
    _ws, series, _ = _clean(tmp_path)
    report = run_service.start_report(series, tmp_path / 'ws', run_id='r')

    assert report.problems == ()
    assert report.clean is True
    assert [a.kind for a in report.advisories] == ['gate']


# --- a dirty working tree ----------------------------------------------------------------
#
# A run stages every change with `git add -A`, so anything already sitting in the tree when
# it starts rides into the first PR's commit. That is how an untracked JSON file in a
# workspace root nearly went into a commit: pre-flight read nothing about the tree. These
# use real git repositories and stub every spawn.


def _branches(ws: Path) -> list[str]:
    listed = subprocess.run(
        ['git', 'branch', '--format=%(refname:short)'],
        cwd=ws,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(listed.stdout.split())


def _tree_problems(problems: tuple[Problem, ...] | list[Problem]) -> list[Problem]:
    return [problem for problem in problems if problem.kind == 'workspace']


def test_an_untracked_file_refuses_the_run_before_the_probe_or_any_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, outputs = _clean(tmp_path)
    _init_repo(ws)
    (ws / 'private-notes.json').write_text('{"not": "for a commit"}\n', encoding='utf-8')

    probed: list[int] = []
    ran: list[int] = []
    monkeypatch.setattr(run_service, 'seat_problem', lambda *_a, **_k: probed.append(1))
    monkeypatch.setattr(run_service, 'run_series', lambda *_a, **_k: ran.append(1))

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r')

    [problem] = _tree_problems(excinfo.value.problems)
    assert 'private-notes.json' in problem.message
    assert problem.where == str(ws)
    assert probed == []  # refused before the seat probe
    assert ran == []  # and before the engine
    assert _branches(ws) == ['base']  # no integration or PR branch was created
    assert not outputs.exists()
    assert (ws / 'private-notes.json').exists()  # the refusal touches nothing


def test_a_modified_tracked_file_refuses_the_run(tmp_path: Path) -> None:
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / 'README.md').write_text('edited by hand\n', encoding='utf-8')

    report = run_service.start_report(series, ws, run_id='r')

    [problem] = _tree_problems(report.problems)
    assert 'README.md' in problem.message


def test_a_gitignored_file_does_not_refuse_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / '.gitignore').write_text('*.log\n', encoding='utf-8')
    _git(ws, 'add', '.gitignore')
    _git(ws, 'commit', '-m', 'ignore logs')
    (ws / 'local.log').write_text('ignored on purpose\n', encoding='utf-8')
    monkeypatch.setattr(
        run_service, 'run_series', lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK)
    )

    assert run_series_headless(series, ws, run_id='r') == RunOutcome('completed', True, EXIT_OK)


def test_fresh_proceeds_on_a_dirty_tree_because_it_wipes_it(tmp_path: Path) -> None:
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / 'debris.txt').write_text('left by a halt\n', encoding='utf-8')

    report = run_service.start_report(series, ws, run_id='r', fresh=True)

    assert _tree_problems(report.problems) == []


def test_the_listing_is_bounded_and_counts_every_path(tmp_path: Path) -> None:
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    for index in range(5):
        (ws / f'stray-{index}.json').write_text('{}\n', encoding='utf-8')

    [problem] = _tree_problems(run_service.start_report(series, ws, run_id='r').problems)

    assert '5 uncommitted' in problem.message
    assert sum(f'stray-{index}.json' in problem.message for index in range(5)) == 3
    assert '2 more' in problem.message


def test_the_refusal_names_the_wiping_option_by_both_spellings(tmp_path: Path) -> None:
    """The same message reaches `convoy run` and `convoy_run`, whose option is `reset`."""
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / 'debris.txt').write_text('left by hand\n', encoding='utf-8')

    [problem] = _tree_problems(run_service.start_report(series, ws, run_id='r').problems)

    assert '`reset` (CLI `--fresh`)' in problem.message
    assert 'deletes every untracked file' in problem.message


def _halted_resume_workspace(tmp_path: Path) -> tuple[Path, Series]:
    """A workspace a budget halt left behind: the integration branch, plus spawn debris.

    The debris covers all three shapes a truncated spawn leaves: a modified tracked file,
    an untracked file, and a file it staged without committing. ``*.log`` is ignored, so a
    test can show an ignored file surviving the cleanup.
    """
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / '.gitignore').write_text('*.log\n', encoding='utf-8')
    _git(ws, 'add', '.gitignore')
    _git(ws, 'commit', '-m', 'ignore logs')
    _git(ws, 'branch', 'integration')
    _git(ws, 'checkout', '-b', 'pr-1')
    (ws / 'README.md').write_text('half-written by a truncated spawn\n', encoding='utf-8')
    (ws / 'scratch.json').write_text('{}\n', encoding='utf-8')
    (ws / 'staged.txt').write_text('staged, never committed\n', encoding='utf-8')
    _git(ws, 'add', 'staged.txt')
    return ws, series


def test_resume_on_a_dirty_tree_refuses_and_names_a_tree_only_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, series = _halted_resume_workspace(tmp_path)
    ran: list[int] = []
    monkeypatch.setattr(run_service, 'run_series', lambda *_a, **_k: ran.append(1))

    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r', resume=True)

    assert ran == []
    [problem] = _tree_problems(excinfo.value.problems)
    for path in ('README.md', 'scratch.json', 'staged.txt'):
        assert path in problem.message
    assert run_service.TREE_ONLY_CLEANUP in problem.message
    # Not `convoy clean`: it deletes the integration branch resume continues from.
    assert 'convoy clean' not in problem.message


class _HaltingSpawn(FakeSpawn):
    """A spawn its budget cuts short with work half-written: modified, untracked and staged."""

    def spawn(self, request: SpawnRequest, cwd: Path) -> SpawnResult:
        (cwd / 'README.md').write_text('half-written by a truncated spawn\n', encoding='utf-8')
        (cwd / 'scratch.json').write_text('{}\n', encoding='utf-8')
        (cwd / 'staged.txt').write_text('staged, never committed\n', encoding='utf-8')
        _git(cwd, 'add', 'staged.txt')
        return super().spawn(request, cwd)


class _WritingSpawn(FakeSpawn):
    """A spawn that finishes: it leaves one new file for the run to commit."""

    def spawn(self, request: SpawnRequest, cwd: Path) -> SpawnResult:
        (cwd / 'feature.txt').write_text('the work\n', encoding='utf-8')
        return super().spawn(request, cwd)


def _commits_touching(ws: Path, *args: str) -> str:
    done = subprocess.run(
        ['git', 'log', '--name-only', '--format=', *args],
        cwd=ws,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def test_the_named_cleanup_lets_a_resume_continue_and_the_debris_reaches_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The halt, the cleanup and the resume, end to end with stubbed spawns."""
    ws, series, _ = _clean(tmp_path)
    _init_repo(ws)
    (ws / '.gitignore').write_text('*.log\n', encoding='utf-8')
    _git(ws, 'add', '.gitignore')
    _git(ws, 'commit', '-m', 'ignore logs')

    halting = _HaltingSpawn([budget_result()])
    monkeypatch.setattr(run_service, 'HeadlessSpawn', lambda: halting)
    halted = run_series_headless(series, ws, run_id='r1', config_isolation=False)
    assert halted.outcome == 'budget'
    assert Git(ws).status_porcelain() != (), 'the stubbed halt left no debris to clean'
    (ws / 'local.log').write_text('ignored, and kept\n', encoding='utf-8')

    # The refusal first, then exactly the commands it names, each run the way an operator
    # would paste it. One at a time: a shell may not chain them.
    with pytest.raises(PreflightError) as excinfo:
        run_series_headless(series, ws, run_id='r2', resume=True, config_isolation=False)
    [problem] = _tree_problems(excinfo.value.problems)
    assert run_service.TREE_ONLY_CLEANUP in problem.message
    for step in TREE_ONLY_CLEANUP_STEPS:
        subprocess.run(step, shell=True, cwd=ws, check=True)

    assert Git(ws).status_porcelain() == ()
    assert (ws / 'local.log').exists()  # ignored files survive
    writing = _WritingSpawn([ok_result()])
    monkeypatch.setattr(run_service, 'HeadlessSpawn', lambda: writing)
    resumed = run_series_headless(series, ws, run_id='r2', resume=True, config_isolation=False)

    assert resumed == RunOutcome('completed', True, EXIT_OK)
    assert len(writing.calls) == 1
    assert 'feature.txt' in _commits_touching(ws, 'integration')
    history = _commits_touching(ws, '--all')
    assert 'scratch.json' not in history
    assert 'staged.txt' not in history
    assert (
        'half-written'
        not in subprocess.run(
            ['git', 'log', '--all', '-p'], cwd=ws, capture_output=True, text=True, check=True
        ).stdout
    )


def test_the_named_cleanup_clears_the_debris_and_keeps_the_branch_resume_needs(
    tmp_path: Path,
) -> None:
    ws, series = _halted_resume_workspace(tmp_path)
    (ws / 'local.log').write_text('ignored, and kept\n', encoding='utf-8')

    for step in TREE_ONLY_CLEANUP_STEPS:
        subprocess.run(step, shell=True, cwd=ws, check=True)

    assert Git(ws).status_porcelain() == ()
    assert Git(ws).branch_exists('integration')
    assert (ws / 'local.log').exists()  # ignored files survive
    assert run_service.start_report(series, ws, run_id='r', resume=True).problems == ()


def test_a_workspace_that_is_not_a_repository_has_no_tree_problem(tmp_path: Path) -> None:
    """Many callers pre-flight a plain directory; the engine reports that later, as before."""
    ws, series, _ = _clean(tmp_path)
    (ws / 'anything.txt').write_text('not under git\n', encoding='utf-8')

    assert _tree_problems(run_service.start_report(series, ws, run_id='r').problems) == []


def test_preflight_refuses_a_check_that_declares_reads_and_names_convoy_gate(
    tmp_path: Path,
) -> None:
    ws, series, outputs = _clean(tmp_path)
    scope = Check(name='scope', run='git diff ${CONVOY_BASE}', blocking=True, reads=('base',))
    advice = Check(name='names', run='exit 0', blocking=False, reads=('branch',))
    joined = Check(name='joined', run='exit 0', blocking=True, judged_at='integration')
    series = replace(series, checks=(joined, scope, advice))

    report = run_service.start_report(series, ws, run_id='r')

    assert [(p.kind, p.where) for p in report.problems] == [
        ('reads', "[[checks]] 'scope'"),
        ('reads', "[[checks]] 'names'"),
    ]
    assert all('`convoy gate`' in p.message for p in report.problems)
    with pytest.raises(PreflightError):
        run_series_headless(series, ws, run_id='r')
    assert not outputs.exists()
