"""Tests for the gate-only service: selection, execution, envelope, and refusals.

The service is the single fold both surfaces (CLI ``convoy gate`` and the MCP
``convoy_gate`` tool) consume, so what is pinned here is pinned for both: the
exit-code mapping, the envelope shape, and the fail-closed refusal of a vacuous
selection. Commands run for real against ``tmp_path`` under ``sys.executable``,
the same way the gate runner's own tests do.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pipes import (
    every_path_reads_as_a_file,
    linked_by_hand,
    needs_named_pipes,
    put_a_pipe,
    without_waiting,
)

from convoy import __version__
from convoy.core.advisory import Advisory
from convoy.core.coverage import definition
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK
from convoy.core.gate import (
    AdvisoryOnlySelectionError,
    EmptySelectionError,
    GateUsageError,
    IsolationRefusedError,
    MixedSelectionError,
    UnknownCheckError,
    UnknownPhaseError,
    repair_brief,
)
from convoy.core.spec import Check, GateSpec, SpecError, load_gate_spec
from convoy.interface import gate_service, tree_probe
from convoy.interface.gate_record import GateRecorder
from convoy.interface.gate_runner import SubprocessGateRunner
from convoy.interface.gate_service import (
    GateSpecNotFoundError,
    GateTarget,
    HostFacts,
    TrustDecision,
    anchor_of,
    convoy_home,
    fallback_gate,
    find_gate_spec,
    gate_brief_envelope,
    gate_envelope,
    gate_root,
    gate_spec_env,
    gate_usage_envelope,
    gated_tree,
    head_commit,
    host_facts,
    is_trusted,
    main_checkout_of,
    oracles_dir_for,
    oracles_root_for,
    resolve_gate_spec,
    run_gate,
    same_path,
    trust_anchor,
    trust_decision,
    trust_project,
    trust_status,
    trusted_projects,
    working_tree_of,
)
from convoy.interface.streams import say

_PY = sys.executable

_OK = f'"{_PY}" -c "exit(0)"'
_RED = f'"{_PY}" -c "import sys; sys.stderr.write(\'boom-marker\'); sys.exit(1)"'


def _spec(*checks: Check, timeout: int = 60) -> GateSpec:
    return GateSpec(id='svc-test', checks=checks, timeout_seconds=timeout)


def _check(
    name: str,
    run: str,
    *,
    blocking: bool = True,
    independent: bool = False,
    phases: tuple[str, ...] = (),
) -> Check:
    return Check(name=name, run=run, blocking=blocking, independent=independent, phases=phases)


# --- run_gate -----------------------------------------------------------------------------


def test_all_green_is_exit_ok(tmp_path: Path) -> None:
    outcome = run_gate(_spec(_check('a', _OK), _check('b', _OK)), tmp_path)
    assert outcome.exit_code == EXIT_OK
    assert outcome.verdict.blocking_red is False
    assert [r.check.name for r in outcome.verdict.results] == ['a', 'b']


def test_a_blocking_red_is_exit_blocked(tmp_path: Path) -> None:
    outcome = run_gate(_spec(_check('a', _OK), _check('bad', _RED)), tmp_path)
    assert outcome.exit_code == EXIT_BLOCKED
    assert outcome.verdict.blocking_red is True


def test_a_non_blocking_red_is_exit_ok(tmp_path: Path) -> None:
    """Advisory checks advise; only a blocking red blocks — same rule as the run."""
    outcome = run_gate(_spec(_check('a', _OK), _check('advice', _RED, blocking=False)), tmp_path)
    assert outcome.exit_code == EXIT_OK
    assert outcome.verdict.blocking_red is False
    assert outcome.verdict.results[1].passed is False


def test_selected_carries_the_selection_in_order(tmp_path: Path) -> None:
    a, b = _check('a', _OK), _check('b', _OK, phases=('core',))
    outcome = run_gate(_spec(a, b), tmp_path)
    assert outcome.selected == (a, b)
    assert outcome.phases == ()


def test_an_advisory_only_selection_is_refused(tmp_path: Path) -> None:
    """Nothing selected can say no — `completed` would assure nothing, so it is refused."""
    spec = _spec(_check('advice', _OK, blocking=False))
    with pytest.raises(AdvisoryOnlySelectionError, match='no blocking check'):
        run_gate(spec, tmp_path)


def test_an_unknown_phase_tag_is_refused(tmp_path: Path) -> None:
    """A typo'd tag must not silently narrow the gate to the unscoped checks and go green."""
    spec = _spec(_check('always', _OK), _check('scoped', _RED, phases=('core',)))
    with pytest.raises(UnknownPhaseError, match="'cores'"):
        run_gate(spec, tmp_path, phases=('cores',))


def test_a_red_detail_carries_the_check_output(tmp_path: Path) -> None:
    outcome = run_gate(_spec(_check('bad', _RED)), tmp_path)
    assert 'boom-marker' in outcome.verdict.results[0].detail


def test_phase_selection_narrows_what_runs(tmp_path: Path) -> None:
    spec = _spec(
        _check('always', _OK),
        _check('core-only', _RED, phases=('core',)),
        _check('later-only', _RED, phases=('later',)),
    )
    outcome = run_gate(spec, tmp_path, phases=('later',))
    assert [r.check.name for r in outcome.verdict.results] == ['always', 'later-only']
    assert outcome.exit_code == EXIT_BLOCKED


def test_no_phases_runs_the_whole_gate(tmp_path: Path) -> None:
    spec = _spec(_check('a', _OK), _check('scoped', _OK, phases=('core',)))
    outcome = run_gate(spec, tmp_path)
    assert [r.check.name for r in outcome.verdict.results] == ['a', 'scoped']


def test_an_empty_selection_is_refused(tmp_path: Path) -> None:
    """The fail-closed backstop for a directly constructed spec the loader would refuse."""
    spec = GateSpec(id='empty', checks=(), timeout_seconds=60)
    with pytest.raises(EmptySelectionError, match='vacuous'):
        run_gate(spec, tmp_path)


def test_unbacked_isolation_is_a_usage_refusal_not_a_red(tmp_path: Path) -> None:
    """The run reports this identical spec defect at pre-flight as usage; so does gate-only.

    Classifying it as a red would set ``independent_red`` — the signal an auto-repair
    loop keys on — for a misconfiguration no repair can fix.
    """
    spec = _spec(_check('indep', _OK, independent=True))
    with pytest.raises(IsolationRefusedError, match="'indep'"):
        run_gate(spec, tmp_path)


def test_the_spec_timeout_governs_the_run(tmp_path: Path) -> None:
    hang = f'"{_PY}" -c "import time; time.sleep(30)"'
    outcome = run_gate(_spec(_check('hang', hang, phases=()), timeout=1), tmp_path)
    assert outcome.exit_code == EXIT_BLOCKED
    assert 'timed out' in outcome.verdict.results[0].detail.lower()


# --- gate_envelope ------------------------------------------------------------------------


def _pin_host(
    monkeypatch: pytest.MonkeyPatch,
    *,
    windows: bool = False,
    shell: str | None = '/bin/sh',
    bash: str | None = '/usr/bin/bash',
    lang: str | None = 'C.UTF-8',
    lc_all: str | None = None,
    lc_ctype: str | None = 'C.UTF-8',
    platform: str = 'linux',
) -> HostFacts:
    """Replace the one helper the envelope reads the host through, so a test names its host."""
    facts = HostFacts(
        windows=windows,
        shell=shell,
        bash=bash,
        lang=lang,
        lc_all=lc_all,
        lc_ctype=lc_ctype,
        platform=platform,
    )
    monkeypatch.setattr(gate_service, 'host_facts', lambda: facts)
    return facts


def test_envelope_shape_is_stable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every key and its value, except the two a machine's own output decides.

    ``repair_brief`` is popped rather than compared against itself: its value belongs to
    ``test_envelope_repair_brief_is_the_run_s_own_fix_section``, and an entry that reads
    the envelope back is true by construction, so it would pin the key's presence while
    letting any value regression through. The pop still fails loudly if the key is gone.
    The host facts are pinned, so ``environment`` and ``advisories`` do not depend on the
    machine the suite runs on. The run record is pinned the same way: ``command`` and
    ``output_tail`` exactly, ``duration_s`` and the two timestamps by type and order (a
    clock is not a value to pin), and ``head`` through a monkeypatched probe.
    """
    _pin_host(monkeypatch)
    monkeypatch.setattr(gate_service, 'head_commit', lambda workspace, **limit: 'f' * 40)
    spec = _spec(
        _check('a', _OK),
        _check('bad', _RED, phases=('core',)),
        _check('later-only', _OK, phases=('later',)),
    )
    outcome = run_gate(spec, tmp_path, phases=('core',))
    envelope = gate_envelope(spec, tmp_path, outcome)
    brief = envelope.pop('repair_brief')
    durations = [check.pop('duration_s') for check in envelope['checks']]
    assert all(isinstance(duration, float) and duration >= 0.0 for duration in durations)
    assert [check['runs'] for check in envelope['checks']] == [
        [
            {
                'passed': passed,
                'class': outcome_class,
                'exit_code': exit_code,
                'duration_s': duration,
                'killed_by': None,
                'survivor': None,
                'output_path': None,
            }
        ]
        for passed, outcome_class, exit_code, duration in (
            (True, None, 0, durations[0]),
            (False, 'product', 1, durations[1]),
        )
    ]
    started = datetime.fromisoformat(envelope.pop('started_at'))
    finished = datetime.fromisoformat(envelope.pop('finished_at'))
    assert started.utcoffset() == UTC.utcoffset(None)
    assert finished.utcoffset() == UTC.utcoffset(None)
    assert started <= finished
    assert envelope == {
        'ok': False,
        'outcome': 'blocked',
        'series_id': 'svc-test',
        'workspace': str(tmp_path.resolve()),
        'phases': ['core'],
        'partial': False,
        'at': 'attempt',
        'task': None,
        'members': [],
        'base': None,
        'checks': [
            {
                'name': 'a',
                'passed': True,
                'blocking': True,
                'independent': False,
                'phases': [],
                'exit_code': 0,
                'timed_out': False,
                'timeout_seconds': 60,
                'pin_failed': False,
                'class': None,
                'killed_by': None,
                'survivor': None,
                'runs': envelope['checks'][0]['runs'],
                'not_repeated': None,
                'detail': '',
                'command': _OK,
                'definition': definition(_check('any', _OK)),
                'env_names': [],
                'output_tail': '',
                'output_truncated': False,
                'output_path': None,
            },
            {
                'name': 'bad',
                'passed': False,
                'blocking': True,
                'independent': False,
                'phases': ['core'],
                'exit_code': 1,
                'timed_out': False,
                'timeout_seconds': 60,
                'pin_failed': False,
                'class': 'product',
                'killed_by': None,
                'survivor': None,
                'runs': envelope['checks'][1]['runs'],
                'not_repeated': None,
                'detail': envelope['checks'][1]['detail'],
                'command': _RED,
                'definition': definition(_check('any', _RED)),
                'env_names': [],
                'output_tail': 'stderr:\nboom-marker',
                'output_truncated': False,
                'output_path': None,
            },
        ],
        'blocking_red': True,
        'independent_red': False,
        'counts': {'total': 3, 'selected': 2, 'passed': 1, 'failed': 1},
        'environment': {
            'shell': '/bin/sh',
            'bash': '/usr/bin/bash',
            'lang': 'C.UTF-8',
            'lc_all': None,
            'lc_ctype': 'C.UTF-8',
            'platform': 'linux',
        },
        'advisories': [],
        'truncated': {'any': False, 'checks': 0},
        'waited_s': None,
        'head': 'f' * 40,
        'tree': None,
        'path_in_tree': None,
        'clean': None,
        'not_applicable': [],
        'left_out': [{'name': 'later-only', 'blocking': True, 'phases': ['later']}],
        'log_dir': None,
        'run_id': None,
        'exit_code': EXIT_BLOCKED,
        'convoy_version': __version__,
    }
    assert 'boom-marker' in envelope['checks'][1]['detail']
    assert brief.startswith('## Failing checks to repair')
    assert 'bad' in brief


def test_envelope_environment_is_the_hosts_shell_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``environment`` says which shell ran the checks; an unset ``LANG`` or no bash is null."""
    _pin_host(
        monkeypatch,
        windows=True,
        shell=r'C:\Windows\System32\cmd.exe',
        bash=None,
        lang=None,
        lc_all='pt_BR.UTF-8',
        lc_ctype=None,
        platform='win32',
    )
    spec = _spec(_check('a', _OK))
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    assert envelope['environment'] == {
        'shell': r'C:\Windows\System32\cmd.exe',
        'bash': None,
        'lang': None,
        'lc_all': 'pt_BR.UTF-8',
        'lc_ctype': None,
        'platform': 'win32',
    }


def test_envelope_advisories_carry_the_shell_advisories_of_the_selected_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a selected check opening with ``env `` is advised; an unselected one is not."""
    _pin_host(monkeypatch, windows=True, bash='D:/Apps/Microsoft/WindowsApps/bash.exe')
    spec = _spec(
        _check('a', _OK),
        _check('probe', f'env CONVOY_PROBE=1 {_OK}', blocking=False, phases=('core',)),
        _check('later-env', f'env X=1 {_OK}', blocking=False, phases=('later',)),
    )
    outcome = run_gate(spec, tmp_path, phases=('core',))
    envelope = gate_envelope(spec, tmp_path, outcome)
    assert [(a['kind'], a['where']) for a in envelope['advisories']] == [
        ('shell', 'bash'),
        ('shell', "[[checks]] 'probe'"),
    ]
    assert set(envelope['advisories'][0]) == {'kind', 'where', 'message'}


def test_envelope_advisories_are_empty_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_host(monkeypatch, windows=False)
    spec = _spec(_check('a', _OK), _check('probe', f'env CONVOY_PROBE=1 {_OK}', blocking=False))
    assert gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))['advisories'] == []


# --- the run record: when, on which commit, and what each check said -----------------------


def _rev_parse_head(repo: Path) -> str:
    return subprocess.run(
        ['git', 'rev-parse', 'HEAD'], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_one_file(repo: Path) -> None:
    _git(repo, 'init', '-q')
    (repo / 'a.txt').write_text('a\n', encoding='utf-8')
    _git(repo, 'add', 'a.txt')
    _git(repo, 'commit', '-q', '-m', 'init')


def _inside_a_work_tree(path: Path) -> bool:
    probe = subprocess.run(
        ['git', 'rev-parse', '--is-inside-work-tree'], cwd=path, capture_output=True, text=True
    )
    return probe.returncode == 0


def test_run_gate_records_when_it_ran_in_utc(tmp_path: Path) -> None:
    outcome = run_gate(_spec(_check('a', _OK)), tmp_path)
    assert outcome.started_at is not None
    assert outcome.finished_at is not None
    started = datetime.fromisoformat(outcome.started_at)
    finished = datetime.fromisoformat(outcome.finished_at)
    assert started.utcoffset() == UTC.utcoffset(None)
    assert finished.utcoffset() == UTC.utcoffset(None)
    assert started <= finished


def test_head_commit_is_the_workspace_head(tmp_path: Path) -> None:
    _commit_one_file(tmp_path)
    assert head_commit(tmp_path) == _rev_parse_head(tmp_path)
    spec = _spec(_check('a', _OK))
    assert gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))['head'] == head_commit(tmp_path)


def test_head_commit_is_null_for_a_repository_with_no_commit(tmp_path: Path) -> None:
    _git(tmp_path, 'init', '-q')
    assert head_commit(tmp_path) is None


def test_head_commit_is_null_outside_a_work_tree(tmp_path: Path) -> None:
    if _inside_a_work_tree(tmp_path):
        pytest.skip('tmp_path lies inside a git work tree')
    assert head_commit(tmp_path) is None
    spec = _spec(_check('a', _OK))
    assert gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))['head'] is None


def test_head_commit_is_null_when_git_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ``git`` is an ``OSError`` at spawn; both surfaces call the envelope unguarded."""
    _commit_one_file(tmp_path)
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    monkeypatch.setenv('PATH', str(empty))
    assert shutil.which('git') is None
    assert head_commit(tmp_path) is None
    spec = _spec(_check('a', f'"{_PY}" -c "exit(0)"'))
    outcome = run_gate(spec, tmp_path)
    assert outcome.head is None
    assert gate_envelope(spec, tmp_path, outcome)['head'] is None


def test_head_commit_is_null_when_git_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_one_file(tmp_path)
    monkeypatch.setattr(tree_probe, 'GIT', (_PY, '-c', 'import time; time.sleep(30)'))
    monkeypatch.setattr(tree_probe, 'GIT_LIMIT_SECONDS', 0.5)
    assert head_commit(tmp_path) is None


def test_host_facts_read_the_real_host() -> None:
    facts = host_facts()
    assert facts.windows == (os.name == 'nt')
    assert facts.shell == (os.environ.get('COMSPEC') if os.name == 'nt' else '/bin/sh')
    assert facts.bash == shutil.which('bash')
    assert facts.lang == os.environ.get('LANG')
    assert facts.lc_all == os.environ.get('LC_ALL')
    assert facts.lc_ctype == os.environ.get('LC_CTYPE')
    assert facts.platform == sys.platform


def test_brief_envelope_does_not_carry_the_environment(tmp_path: Path) -> None:
    spec = _spec(_check('a', _OK))
    brief = gate_brief_envelope(run_gate(spec, tmp_path))
    assert set(brief) == {'ok', 'outcome', 'repair_brief', 'partial', 'classes', 'convoy_version'}


def test_envelope_repair_brief_is_empty_on_a_green_gate(tmp_path: Path) -> None:
    """Nothing blocking failed, so there is nothing to brief a repair with."""
    spec = _spec(_check('a', _OK))
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    assert envelope['repair_brief'] == ''


def test_envelope_repair_brief_is_the_run_s_own_fix_section(tmp_path: Path) -> None:
    """The envelope hands out exactly the section the run's fix loop briefs a repair with."""
    spec = _spec(_check('bad', _RED))
    outcome = run_gate(spec, tmp_path)
    envelope = gate_envelope(spec, tmp_path, outcome)
    assert envelope['repair_brief'] == repair_brief(outcome.verdict)


def test_envelope_green_outcome_word(tmp_path: Path) -> None:
    spec = _spec(_check('a', _OK))
    outcome = run_gate(spec, tmp_path)
    envelope = gate_envelope(spec, tmp_path, outcome)
    assert envelope['ok'] is True
    assert envelope['outcome'] == 'completed'
    assert envelope['exit_code'] == EXIT_OK


def test_envelope_workspace_is_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative workspace means nothing outside the invoking shell — resolve it."""
    monkeypatch.chdir(tmp_path)
    spec = _spec(_check('a', _OK))
    envelope = gate_envelope(spec, Path('.'), run_gate(spec, Path('.')))
    assert envelope['workspace'] == str(tmp_path.resolve())


def test_a_timed_out_check_reports_structured_fields(tmp_path: Path) -> None:
    hang = f'"{_PY}" -c "import time; time.sleep(30)"'
    outcome = run_gate(_spec(_check('hang', hang), timeout=1), tmp_path)
    envelope = gate_envelope(_spec(_check('hang', hang), timeout=1), tmp_path, outcome)
    entry = envelope['checks'][0]
    assert entry['timed_out'] is True
    assert entry['exit_code'] is None


def test_the_check_list_is_capped_with_a_truncation_report(tmp_path: Path) -> None:
    """No silent drop: past the cap the count of omitted checks is reported."""
    checks = tuple(_check(f'c{i}', _OK) for i in range(gate_service._CHECK_CAP + 3))
    spec = GateSpec(id='many', checks=checks, timeout_seconds=60)
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    assert len(envelope['checks']) == gate_service._CHECK_CAP
    assert envelope['truncated'] == {'any': True, 'checks': 3}
    assert envelope['counts']['selected'] == gate_service._CHECK_CAP + 3


def test_the_usage_envelope_carries_the_documented_exit_code() -> None:
    envelope = gate_usage_envelope(ValueError('nope'), error_kind='spec', series_id='s')
    assert envelope == {
        'ok': False,
        'outcome': 'usage',
        'error_kind': 'spec',
        'error': 'nope',
        'exit_code': 3,
        'log_dir': None,
        'series_id': 's',
    }
    assert 'series_id' not in gate_usage_envelope(ValueError('x'), error_kind='spec')


def test_gate_usage_errors_classify_as_spec_not_filesystem() -> None:
    """`error_kind` once mislabeled these as 'filesystem' via its OSError catch-all."""
    from convoy.interface.run_summary import error_kind

    for exc in (
        EmptySelectionError('x'),
        UnknownPhaseError('x'),
        AdvisoryOnlySelectionError('x'),
        IsolationRefusedError('x'),
    ):
        assert error_kind(exc) == 'spec'


def test_the_default_timeout_matches_the_runner_signature() -> None:
    """The comment in spec.py claims the two cannot drift; this is the pin behind it."""
    import inspect

    from convoy.core.spec import DEFAULT_GATE_TIMEOUT_SECONDS

    default = inspect.signature(SubprocessGateRunner.__init__).parameters['timeout_seconds']
    assert default.default == float(DEFAULT_GATE_TIMEOUT_SECONDS)


# --- project spec discovery, the oracles default, and the brief envelope ---------------


def _project_with_spec(root: Path) -> Path:
    (root / '.convoy').mkdir(parents=True)
    spec = root / '.convoy' / 'gate.toml'
    spec.write_text('', encoding='utf-8')
    return spec


def test_find_gate_spec_prefers_the_walk_over_the_project_dir(
    tmp_path: Path, session_project_env: str
) -> None:
    """The nearest spec wins: a worktree's own, not the main checkout's (CONV-B75)."""
    _project_with_spec(tmp_path / 'project')
    worktree_spec = _project_with_spec(tmp_path / 'project' / '.claude' / 'worktrees' / 'a')
    env = {session_project_env: str(tmp_path / 'project')}
    assert find_gate_spec(tmp_path / 'project' / '.claude' / 'worktrees' / 'a', env) == (
        worktree_spec
    )


def test_find_gate_spec_falls_back_to_the_project_dir(
    tmp_path: Path, session_project_env: str
) -> None:
    project_spec = _project_with_spec(tmp_path / 'project')
    (tmp_path / 'elsewhere').mkdir()
    env = {session_project_env: str(tmp_path / 'project')}
    assert find_gate_spec(tmp_path / 'elsewhere', env) == project_spec


def test_find_gate_spec_walks_up_from_the_start_directory(tmp_path: Path) -> None:
    spec = _project_with_spec(tmp_path / 'repo')
    nested = tmp_path / 'repo' / 'src' / 'pkg'
    nested.mkdir(parents=True)
    assert find_gate_spec(nested, {}) == spec


def test_find_gate_spec_falls_through_a_project_dir_without_a_spec(
    tmp_path: Path, session_project_env: str
) -> None:
    spec = _project_with_spec(tmp_path / 'repo')
    (tmp_path / 'bare').mkdir()
    env = {session_project_env: str(tmp_path / 'bare')}
    assert find_gate_spec(tmp_path / 'repo', env) == spec


def test_find_gate_spec_returns_none_when_nothing_is_found(tmp_path: Path) -> None:
    (tmp_path / 'empty').mkdir()
    assert find_gate_spec(tmp_path / 'empty', {}) is None


def test_resolve_gate_spec_keeps_an_explicit_series_file(tmp_path: Path) -> None:
    _project_with_spec(tmp_path)
    explicit = tmp_path / 'series.toml'
    assert resolve_gate_spec(explicit, tmp_path, {}) == explicit


def test_resolve_gate_spec_refuses_when_nothing_is_found(tmp_path: Path) -> None:
    (tmp_path / 'empty').mkdir()
    with pytest.raises(GateSpecNotFoundError) as excinfo:
        resolve_gate_spec(None, tmp_path / 'empty', {})
    message = str(excinfo.value)
    assert 'gate.toml' in message
    assert 'CLAUDE_PROJECT_DIR' in message


def test_gate_spec_env_defaults_the_oracles_dir_for_a_project_spec(tmp_path: Path) -> None:
    spec = tmp_path / 'proj' / '.convoy' / 'gate.toml'
    env = gate_spec_env(spec, {'PATH': 'x', 'CONVOY_HOME': str(tmp_path / 'home')})
    assert env['CONVOY_ORACLES'] == str(tmp_path / 'home' / 'oracles' / 'proj')
    assert env['PATH'] == 'x'


def test_gate_spec_env_keeps_an_explicit_oracles_dir(tmp_path: Path) -> None:
    spec = tmp_path / 'proj' / '.convoy' / 'gate.toml'
    env = gate_spec_env(spec, {'CONVOY_ORACLES': '/mine', 'CONVOY_HOME': str(tmp_path)})
    assert env['CONVOY_ORACLES'] == '/mine'


def test_gate_spec_env_injects_no_default_for_an_explicit_series_file(tmp_path: Path) -> None:
    env = gate_spec_env(tmp_path / 'proj' / 'series.toml', {'CONVOY_HOME': str(tmp_path)})
    assert 'CONVOY_ORACLES' not in env


def test_gate_brief_envelope_carries_exactly_six_fields(tmp_path: Path) -> None:
    outcome = run_gate(_spec(_check('ok', _OK)), tmp_path)
    assert gate_brief_envelope(outcome) == {
        'ok': True,
        'outcome': 'completed',
        'repair_brief': '',
        'partial': False,
        'classes': {},
        'convoy_version': __version__,
    }


def test_gate_brief_envelope_agrees_with_the_full_envelope_on_red(tmp_path: Path) -> None:
    spec = _spec(_check('bad', _RED))
    outcome = run_gate(spec, tmp_path)
    full = gate_envelope(spec, tmp_path, outcome)
    brief = gate_brief_envelope(outcome)
    assert brief['ok'] is False
    assert brief['outcome'] == 'blocked'
    assert brief['repair_brief'] == full['repair_brief']
    assert 'bad' in brief['repair_brief']


# --- the hook trust list ---------------------------------------------------------------------


def test_convoy_home_defaults_to_the_dot_convoy_dir_under_home() -> None:
    assert convoy_home({}) == Path.home() / '.convoy'
    assert convoy_home({'CONVOY_HOME': '/elsewhere'}) == Path('/elsewhere')


def test_convoy_home_says_what_to_set_when_the_home_folder_is_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unknown() -> Path:
        raise RuntimeError('Could not determine home directory.')

    monkeypatch.setattr(Path, 'home', unknown)
    with pytest.raises(SpecError, match='home folder is not known.*set CONVOY_HOME'):
        convoy_home({})
    assert convoy_home({'CONVOY_HOME': '/elsewhere'}) == Path('/elsewhere')


def test_trust_list_is_empty_until_written(tmp_path: Path) -> None:
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    assert trusted_projects(env) == ()
    assert is_trusted(tmp_path / 'proj', env) is False


def test_trust_project_writes_resolves_and_is_idempotent(tmp_path: Path) -> None:
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    project = tmp_path / 'proj'
    project.mkdir()
    path = trust_project(project, env)
    assert path == tmp_path / 'home' / 'hook-trust.toml'
    trust_project(project / '..' / 'proj', env)
    assert len(trusted_projects(env)) == 1
    assert is_trusted(project, env) is True
    assert is_trusted(tmp_path / 'other', env) is False


def test_trust_pins_the_spec_and_a_changed_spec_is_reported(tmp_path: Path) -> None:
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    project = tmp_path / 'proj'
    spec = project / '.convoy' / 'gate.toml'
    spec.parent.mkdir(parents=True)
    spec.write_text('[series]\nid = "a"\n', encoding='utf-8')
    trust_project(project, env)
    (entry,) = trusted_projects(env)
    assert entry.spec_sha256 and entry.root == project.resolve()
    assert trust_status(project, spec, env) == 'trusted'
    spec.write_text('[series]\nid = "b"\n', encoding='utf-8')
    assert trust_status(project, spec, env) == 'changed'
    assert is_trusted(project, env, spec) is False
    trust_project(project, env)  # re-trusting accepts the new spec
    assert trust_status(project, spec, env) == 'trusted'


def test_vouched_roots_carry_no_pin(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    spec = tmp_path / 'outside.toml'
    spec.write_text('x = 1\n', encoding='utf-8')
    env = {'CONVOY_HOME': str(tmp_path / 'home'), 'CONVOY_TRUSTED_ROOTS': str(workspace)}
    assert trust_status(workspace, spec, env) == 'trusted'


# --- a linked git worktree inherits its main checkout's pinned spec (CONV-B75) -----------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A repository with a committed spec, and a linked worktree under it."""
    project = tmp_path / 'proj'
    spec = _project_with_spec(project)
    spec.write_text('[series]\nid = "a"\n', encoding='utf-8')
    _git(project, 'init', '-q', '-b', 'main')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'spec')
    worktree = project / '.claude' / 'worktrees' / 'agent'
    _git(project, 'worktree', 'add', '-q', '-b', 'agent', str(worktree))
    return project, worktree


def _beside(project: Path, name: str = 'beside') -> Path:
    """A linked worktree of *project* made next to it, not under it."""
    worktree = project.parent / name
    _git(project, 'worktree', 'add', '-q', '-b', name, str(worktree))
    return worktree


def test_find_gate_spec_falls_back_to_the_main_checkouts_spec(tmp_path: Path) -> None:
    """A worktree beside the project, with no spec and no project dir, finds the project's."""
    project, _nested = _repo_with_worktree(tmp_path)
    worktree = _beside(project)
    (worktree / '.convoy' / 'gate.toml').unlink()
    assert find_gate_spec(worktree, {}) == (project.resolve() / '.convoy' / 'gate.toml')
    # Its own spec, when it has one, is still the nearest.
    (worktree / '.convoy' / 'gate.toml').write_text('', encoding='utf-8')
    assert find_gate_spec(worktree, {}) == worktree.resolve() / '.convoy' / 'gate.toml'


def test_find_gate_spec_does_not_reach_a_separate_repositorys_spec(tmp_path: Path) -> None:
    project, _nested = _repo_with_worktree(tmp_path)
    other = tmp_path / 'other'
    other.mkdir()
    _git(other, 'init', '-q', '-b', 'main')
    assert find_gate_spec(other, {}) is None
    assert working_tree_of(other / 'x') == other.resolve()
    assert working_tree_of(project / '.claude') == project.resolve()


def _target(spec: Path, workspace: Path, status: str = 'trusted') -> GateTarget:
    return GateTarget(spec, workspace, TrustDecision(status), nearest=spec)


def test_a_trusted_spec_runs_in_a_linked_worktree_of_its_repository(tmp_path: Path) -> None:
    project, nested = _repo_with_worktree(tmp_path)
    beside = _beside(project)
    spec = project / '.convoy' / 'gate.toml'
    assert gated_tree(_target(spec, project), nested) == nested.resolve()
    assert gated_tree(_target(spec, project), beside) == beside.resolve()
    assert gated_tree(_target(spec, project), project) == project.resolve()


@pytest.mark.parametrize('status', ['untrusted', 'changed', 'differs'])
def test_a_spec_that_may_not_run_keeps_its_own_tree(tmp_path: Path, status: str) -> None:
    project, nested = _repo_with_worktree(tmp_path)
    spec = project / '.convoy' / 'gate.toml'
    assert gated_tree(_target(spec, project, status), nested) == project.resolve()


def test_a_tree_of_another_repository_is_not_judged_by_the_spec(tmp_path: Path) -> None:
    """A separate repository nested in the project, or a directory outside git, is no checkout."""
    project, _nested = _repo_with_worktree(tmp_path)
    vendored = project / 'vendor'
    vendored.mkdir()
    _git(vendored, 'init', '-q', '-b', 'main')
    spec = project / '.convoy' / 'gate.toml'
    assert gated_tree(_target(spec, project), vendored) == project.resolve()
    assert gated_tree(_target(spec, project), tmp_path) == project.resolve()


def test_a_subproject_spec_runs_in_the_same_directory_of_the_worktree(tmp_path: Path) -> None:
    """A spec governing ``pkg/`` of the repository runs in the worktree's ``pkg/``."""
    project = tmp_path / 'mono'
    (project / 'pkg').mkdir(parents=True)
    (project / 'pkg' / 'mod.py').write_text('', encoding='utf-8')
    _git(project, 'init', '-q', '-b', 'main')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'init')
    spec = _project_with_spec(project / 'pkg')
    worktree = _beside(project)
    assert gated_tree(_target(spec, project / 'pkg'), worktree) == worktree.resolve() / 'pkg'
    (worktree / 'pkg' / 'mod.py').unlink()
    (worktree / 'pkg').rmdir()
    assert gated_tree(_target(spec, project / 'pkg'), worktree) == (project / 'pkg').resolve()


def test_main_checkout_of_names_a_linked_worktrees_main_checkout(tmp_path: Path) -> None:
    project, worktree = _repo_with_worktree(tmp_path)
    assert main_checkout_of(worktree) == project.resolve()
    assert main_checkout_of(project) is None
    assert main_checkout_of(tmp_path) is None


def test_a_git_file_its_git_dir_does_not_name_back_is_no_worktree(tmp_path: Path) -> None:
    """A ``.git`` file copied elsewhere points at a real worktree's git dir, which disowns it."""
    _project, worktree = _repo_with_worktree(tmp_path)
    impostor = tmp_path / 'impostor'
    impostor.mkdir()
    gitdir = (worktree / '.git').read_text(encoding='utf-8').removeprefix('gitdir:').strip()
    (impostor / '.git').write_text(f'gitdir: {(worktree / gitdir).resolve()}\n', encoding='utf-8')
    assert main_checkout_of(impostor) is None


def test_a_worktree_inherits_the_main_checkouts_pinned_spec(tmp_path: Path) -> None:
    project, worktree = _repo_with_worktree(tmp_path)
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    spec = worktree / '.convoy' / 'gate.toml'
    assert trust_status(worktree, spec, env) == 'untrusted'
    trust_project(project, env)
    assert trust_status(worktree, spec, env) == 'trusted'
    spec.write_text('[series]\nid = "b"\n', encoding='utf-8')
    assert trust_status(worktree, spec, env) == 'changed'
    # Trusting the worktree itself is its own entry, with its own pin.
    trust_project(worktree, env)
    assert trust_status(worktree, spec, env) == 'trusted'


def test_an_unpinned_or_vouched_main_checkout_passes_nothing_on(tmp_path: Path) -> None:
    project, worktree = _repo_with_worktree(tmp_path)
    spec = worktree / '.convoy' / 'gate.toml'
    home = tmp_path / 'home'
    vouched = {'CONVOY_HOME': str(home), 'CONVOY_TRUSTED_ROOTS': str(project)}
    assert trust_status(project, project / '.convoy' / 'gate.toml', vouched) == 'trusted'
    assert trust_status(worktree, spec, vouched) == 'untrusted'
    home.mkdir()
    (home / 'hook-trust.toml').write_text(
        f'[[projects]]\nroot = "{project.resolve().as_posix()}"\nspec_sha256 = ""\n',
        encoding='utf-8',
    )
    unpinned = {'CONVOY_HOME': str(home)}
    assert trust_status(project, project / '.convoy' / 'gate.toml', unpinned) == 'trusted'
    assert trust_status(worktree, spec, unpinned) == 'untrusted'


# --- the trust anchor of a worktree, and the layouts git allows (CONV-B75 review) --------------


def _point(root: Path, text: str) -> None:
    """Write *root*'s ``.git`` file, replacing the one git wrote.

    Git for Windows creates it hidden (``core.hideDotFiles``), and opening a hidden file for
    writing raises ``PermissionError`` there: it is removed first, never written over.
    """
    dot_git = root / '.git'
    dot_git.unlink(missing_ok=True)
    dot_git.write_text(text, encoding='utf-8')


def _gitdir_of(worktree: Path) -> Path:
    pointer = (worktree / '.git').read_text(encoding='utf-8').removeprefix('gitdir:').strip()
    return (worktree / pointer).resolve()


def test_same_path_reads_windows_spellings_of_one_path_as_one() -> None:
    """Git on Windows may write a lower-case drive and backslashes where Python resolves ``C:/``."""
    assert same_path('c:\\work\\proj\\.git', 'C:/work/proj/.git', windows=True)
    assert same_path('C:\\Work\\Proj', 'c:/work/proj', windows=True)
    assert not same_path('c:\\work\\proj', 'c:\\work\\other', windows=True)
    assert not same_path('/work/Proj', '/work/proj', windows=False)


def test_a_nul_byte_in_a_git_pointer_is_no_worktree(tmp_path: Path) -> None:
    root = tmp_path / 'odd'
    root.mkdir()
    _point(root, 'gitdir: bad\x00path\n')
    assert main_checkout_of(root) is None
    assert trust_anchor(root, {'CONVOY_HOME': str(tmp_path / 'home')}) is None


def test_relative_gitdir_pointers_are_followed(tmp_path: Path) -> None:
    """``git worktree add --relative-paths`` (git 2.48+) writes both pointers relative."""
    project, worktree = _repo_with_worktree(tmp_path)
    own = _gitdir_of(worktree)
    _point(worktree, f'gitdir: {os.path.relpath(own, worktree)}\n')
    (own / 'gitdir').write_text(os.path.relpath(worktree / '.git', own) + '\n', encoding='utf-8')
    assert main_checkout_of(worktree) == project.resolve()


def test_a_submodule_is_not_a_worktree(tmp_path: Path) -> None:
    """A submodule's ``.git`` file names a git dir under ``.git/modules`` with no ``commondir``."""
    project = tmp_path / 'proj'
    modules = project / '.git' / 'modules' / 'sub'
    modules.mkdir(parents=True)
    sub = project / 'sub'
    sub.mkdir()
    _point(sub, 'gitdir: ../.git/modules/sub\n')
    assert main_checkout_of(sub) is None
    assert trust_anchor(sub, {'CONVOY_HOME': str(tmp_path / 'home')}) is None


def test_a_worktree_whose_commondir_is_missing_is_no_worktree(tmp_path: Path) -> None:
    _project, worktree = _repo_with_worktree(tmp_path)
    (_gitdir_of(worktree) / 'commondir').unlink()
    assert main_checkout_of(worktree) is None


def test_a_bare_repositorys_worktree_anchors_on_the_session_project(
    tmp_path: Path, session_project_env: str
) -> None:
    """Bare repository plus worktrees: no main checkout, so the session project is the anchor."""
    project, _worktree = _repo_with_worktree(tmp_path)
    bare = tmp_path / 'repo.git'
    _git(tmp_path, 'clone', '-q', '--bare', str(project), str(bare))
    session = tmp_path / 'session'
    _git(bare, 'worktree', 'add', '-q', str(session), 'main')
    agent = session / '.claude' / 'worktrees' / 'a'
    _git(session, 'worktree', 'add', '-q', '-b', 'a', str(agent))
    assert main_checkout_of(agent) is None
    env = {'CONVOY_HOME': str(tmp_path / 'home'), session_project_env: str(session)}
    spec = agent / '.convoy' / 'gate.toml'
    assert trust_decision(agent, spec, env).status == 'untrusted'
    trust_project(session, env)
    decision = trust_decision(agent, spec, env)
    assert (decision.status, decision.anchor) == ('trusted', session.resolve())


def test_a_session_in_a_linked_worktree_anchors_its_agents_worktrees(
    tmp_path: Path, session_project_env: str
) -> None:
    """The session project is a worktree of M; an agent worktree made from it anchors there."""
    project, _worktree = _repo_with_worktree(tmp_path)
    session = tmp_path / 'session'
    _git(project, 'worktree', 'add', '-q', '-b', 'session', str(session))
    agent = session / '.claude' / 'worktrees' / 'a'
    _git(session, 'worktree', 'add', '-q', '-b', 'a', str(agent))
    env = {'CONVOY_HOME': str(tmp_path / 'home'), session_project_env: str(session)}
    trust_project(session, env)
    assert trust_anchor(agent, env) == session.resolve()
    decision = trust_decision(agent, agent / '.convoy' / 'gate.toml', env)
    assert (decision.status, decision.anchor) == ('trusted', session.resolve())
    # A session project nobody trusted is no anchor: git's main checkout is the next one.
    untrusting = {'CONVOY_HOME': str(tmp_path / 'other-home'), session_project_env: str(session)}
    assert trust_anchor(agent, untrusting) == project.resolve()


@pytest.mark.parametrize(
    ('anchor_bytes', 'worktree_bytes'),
    [
        (b'[series]\nid = "a"\n', b'[series]\r\nid = "a"\r\n'),
        (b'[series]\r\nid = "a"\r\n', b'[series]\nid = "a"\n'),
        (b'[series]\nid = "a"\n', b'[series]\rid = "a"\r'),
    ],
    ids=['lf-to-crlf', 'crlf-to-lf', 'lf-to-cr'],
)
def test_line_endings_do_not_break_inheritance(
    tmp_path: Path, anchor_bytes: bytes, worktree_bytes: bytes
) -> None:
    project, worktree = _repo_with_worktree(tmp_path)
    (project / '.convoy' / 'gate.toml').write_bytes(anchor_bytes)
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_bytes(worktree_bytes)
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    trust_project(project, env)
    assert trust_decision(worktree, spec, env).status == 'trusted'
    spec.write_bytes(worktree_bytes.replace(b'"a"', b'"b"'))
    decision = trust_decision(worktree, spec, env)
    assert (decision.status, decision.anchor) == ('differs', project.resolve())
    assert trust_status(worktree, spec, env) == 'changed'


def test_an_anchor_that_cannot_vouch_falls_back_to_judging_its_own_tree(tmp_path: Path) -> None:
    """Unpinned or vouched anchors leave the worktree untrusted; the fallback gates the anchor."""
    project, worktree = _repo_with_worktree(tmp_path)
    spec = worktree / '.convoy' / 'gate.toml'
    env = {'CONVOY_HOME': str(tmp_path / 'home'), 'CONVOY_TRUSTED_ROOTS': str(project)}
    decision = trust_decision(worktree, spec, env)
    assert (decision.status, decision.anchor) == ('untrusted', project.resolve())
    fallback = fallback_gate(spec, worktree, decision.anchor, env)
    assert fallback is not None
    fallback_spec, fallback_root, fallback_decision = fallback
    assert fallback_spec == project.resolve() / '.convoy' / 'gate.toml'
    assert fallback_root == project.resolve()
    assert fallback_decision.status == 'trusted'
    assert (
        fallback_gate(spec, worktree, decision.anchor, {'CONVOY_HOME': env['CONVOY_HOME']}) is None
    )


def test_a_tree_with_its_own_entry_is_its_own_anchor(tmp_path: Path) -> None:
    """A session checkout S, a linked worktree of M, keys on itself once it has its own entry."""
    project, _worktree = _repo_with_worktree(tmp_path)
    session = tmp_path / 'session-wt'
    _git(project, 'worktree', 'add', '-q', '-b', 'session', str(session))
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    # S checks out M's committed spec: it is M's spec, and keys where M keys.
    assert anchor_of(session, env) == project.resolve()
    trust_project(project, env)
    assert anchor_of(session, env) == project.resolve()
    trust_project(session, env)
    assert anchor_of(session, env) == session.resolve()  # its own entry wins
    assert oracles_root_for(session, env) == session.resolve()


def test_a_tree_with_its_own_spec_or_none_is_its_own_anchor(tmp_path: Path) -> None:
    """What ``--init`` scaffolds has no spec yet, then a spec of its own: both key on itself."""
    project, _worktree = _repo_with_worktree(tmp_path)
    session = tmp_path / 'session-wt'
    _git(project, 'worktree', 'add', '-q', '-b', 'session', str(session))
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    trust_project(project, env)
    spec = session / '.convoy' / 'gate.toml'
    spec.unlink()
    assert anchor_of(session, env) == session.resolve()
    spec.write_text('[series]\nid = "session-wt"\n', encoding='utf-8')
    assert anchor_of(session, env) == session.resolve()


def test_a_worktrees_oracles_default_to_its_anchors(tmp_path: Path) -> None:
    project, worktree = _repo_with_worktree(tmp_path)
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    assert oracles_root_for(worktree, env) == project.resolve()
    assert oracles_root_for(project, env) == project.resolve()
    spec_env = gate_spec_env(
        worktree / '.convoy' / 'gate.toml', env, root=oracles_root_for(worktree, env)
    )
    assert spec_env['CONVOY_ORACLES'] == str(tmp_path / 'home' / 'oracles' / 'proj')


def test_a_malformed_trust_list_is_a_spec_error(tmp_path: Path) -> None:
    home = tmp_path / 'home'
    home.mkdir()
    env = {'CONVOY_HOME': str(home)}
    (home / 'hook-trust.toml').write_text('projects = "not-a-list"\n', encoding='utf-8')
    with pytest.raises(SpecError, match='tables expected'):
        trusted_projects(env)
    with pytest.raises(SpecError):
        trust_project(tmp_path / 'proj', env)
    (home / 'hook-trust.toml').write_text(
        '[[projects]]\nroot = "relative/dir"\nspec_sha256 = ""\n', encoding='utf-8'
    )
    with pytest.raises(SpecError, match='must be absolute'):
        trusted_projects(env)


def test_the_launching_process_can_vouch_for_roots(tmp_path: Path) -> None:
    home = tmp_path / 'home'
    project = tmp_path / 'staged'
    project.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    env = {
        'CONVOY_HOME': str(home),
        'CONVOY_TRUSTED_ROOTS': os.pathsep.join([str(other), str(project / '..' / 'staged')]),
    }
    assert is_trusted(project, env) is True
    assert is_trusted(other, env) is True
    assert is_trusted(tmp_path / 'else', env) is False
    assert trusted_projects(env) == ()


# --- $CONVOY_GATE_SPEC: an explicit spec, rooted at the workspace ---------------------------


def test_convoy_gate_spec_wins_over_discovery(tmp_path: Path, session_project_env: str) -> None:
    project_spec = _project_with_spec(tmp_path / 'repo')
    named = tmp_path / 'elsewhere' / 'gate.toml'
    named.parent.mkdir()
    named.write_text('', encoding='utf-8')
    env = {'CONVOY_GATE_SPEC': str(named), session_project_env: str(tmp_path / 'repo')}
    assert find_gate_spec(tmp_path / 'repo', env) == named
    assert find_gate_spec(tmp_path / 'repo', {}) == project_spec


def test_a_missing_convoy_gate_spec_is_refused_not_walked_past(tmp_path: Path) -> None:
    _project_with_spec(tmp_path / 'repo')
    with pytest.raises(GateSpecNotFoundError, match='CONVOY_GATE_SPEC'):
        find_gate_spec(tmp_path / 'repo', {'CONVOY_GATE_SPEC': str(tmp_path / 'nope.toml')})


def test_gate_root_is_the_workspace_for_a_spec_outside_dot_convoy(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    assert gate_root(tmp_path / 'task' / 'gate.toml', workspace) == workspace.resolve()
    assert gate_root(tmp_path / 'repo' / '.convoy' / 'gate.toml', workspace) == tmp_path / 'repo'


def test_gate_spec_env_defaults_oracles_for_a_named_root(tmp_path: Path) -> None:
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    resolved = gate_spec_env(tmp_path / 'task' / 'gate.toml', env, root=tmp_path / 'ws')
    assert resolved['CONVOY_ORACLES'] == str(tmp_path / 'home' / 'oracles' / 'ws')


def test_the_default_oracles_dir_never_carries_shell_syntax(tmp_path: Path) -> None:
    root = tmp_path / 'repo$(cmd)'
    root.mkdir()
    env = {'CONVOY_HOME': str(tmp_path / 'home')}
    assert oracles_dir_for(root, env).name == 'repo__cmd_'


def test_envelope_advisories_tell_the_unread_keys_before_the_shell_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_host(monkeypatch, windows=True, bash='D:/Apps/Microsoft/WindowsApps/bash.exe')
    told = Advisory('spec', 'top level', 'a key nobody reads')
    spec = replace(
        _spec(_check('a', _OK), _check('probe', f'env X=1 {_OK}', blocking=False)),
        advisories=(told,),
    )
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    kinds = [advisory['kind'] for advisory in envelope['advisories']]
    assert envelope['advisories'].count(asdict(told)) == 1
    assert kinds.index('spec') < kinds.index('shell')
    assert envelope['outcome'] == 'completed'
    assert envelope['exit_code'] == EXIT_OK


# --- selection by check name --------------------------------------------------------------


def _touch(path: Path) -> str:
    """A command that leaves *path* behind: the proof that a check ran."""
    return f'"{_PY}" -c "import pathlib; pathlib.Path(r\'{path}\').touch()"'


def _ran(outcome: gate_service.GateOutcome) -> list[str]:
    return [result.check.name for result in outcome.verdict.results]


def test_named_checks_run_alone_in_declaration_order_and_once(tmp_path: Path) -> None:
    spec = _spec(_check('x', _OK), _check('red', _RED), _check('y', _OK, phases=('core',)))

    outcome = run_gate(spec, tmp_path, names=('y', 'x', 'y'))

    assert _ran(outcome) == ['x', 'y']
    assert outcome.exit_code == EXIT_OK
    assert outcome.partial is True
    envelope = gate_envelope(spec, tmp_path, outcome)
    assert envelope['partial'] is True
    assert envelope['ok'] is True
    assert envelope['counts'] == {'total': 3, 'selected': 2, 'passed': 2, 'failed': 0}
    assert gate_brief_envelope(outcome)['partial'] is True


@pytest.mark.parametrize('phases', [(), ('core',)])
def test_a_gate_not_selected_by_name_is_not_partial(
    tmp_path: Path, phases: tuple[str, ...]
) -> None:
    spec = _spec(_check('x', _OK), _check('y', _OK, phases=('core',)))

    outcome = run_gate(spec, tmp_path, phases=phases, names=())

    assert gate_envelope(spec, tmp_path, outcome)['partial'] is False
    assert gate_brief_envelope(outcome)['partial'] is False


def test_naming_every_check_is_still_a_selection_by_name(tmp_path: Path) -> None:
    spec = _spec(_check('x', _OK), _check('y', _OK))

    outcome = run_gate(spec, tmp_path, names=('y', 'x'))

    assert gate_envelope(spec, tmp_path, outcome)['partial'] is True
    assert gate_brief_envelope(outcome)['partial'] is True


def test_a_name_that_differs_only_in_case_is_unknown_beside_a_known_one(tmp_path: Path) -> None:
    marker = tmp_path / 'ran'
    spec = _spec(_check('suite', _touch(marker)))

    with pytest.raises(UnknownCheckError, match="'Suite'"):
        run_gate(spec, tmp_path, names=('suite', 'Suite'))

    assert not marker.exists()


@pytest.mark.parametrize(
    ('declared', 'asked', 'shown_declared', 'shown_asked'),
    [
        ('max', 'm\u0430x', "'max'", "'m\\u0430x'"),
        ('m\u0430x', 'max', "'m\\u0430x'", "'max'"),
    ],
    ids=['the asked name looks declared', 'the declared name looks plain'],
)
def test_names_that_look_alike_are_told_apart(
    tmp_path: Path, declared: str, asked: str, shown_declared: str, shown_asked: str
) -> None:
    """U+0430, a Cyrillic letter, prints as the Latin ``a`` does."""
    spec = _spec(_check(declared, _OK))

    with pytest.raises(UnknownCheckError) as refused:
        run_gate(spec, tmp_path, names=(asked,))

    message = str(refused.value)
    assert f'check name(s) {shown_asked} match no check' in message
    assert f'declared: {shown_declared})' in message


def test_an_unknown_check_name_is_refused_before_any_check_runs(tmp_path: Path) -> None:
    marker = tmp_path / 'ran'
    spec = _spec(_check('x', _touch(marker)), _check('y z', _OK))

    with pytest.raises(UnknownCheckError) as refused:
        run_gate(spec, tmp_path, names=('x', 'nope\n', 'nope\n', 'gone'))

    message = str(refused.value)
    assert "'nope\\n', 'gone'" in message
    assert "declared: 'x', 'y z'" in message
    assert '\n' not in message
    assert not marker.exists()


def test_a_check_name_with_a_phase_is_refused_before_any_check_runs(tmp_path: Path) -> None:
    marker = tmp_path / 'ran'
    spec = _spec(_check('x', _touch(marker), phases=('core',)))

    with pytest.raises(MixedSelectionError, match='phase'):
        run_gate(spec, tmp_path, phases=('core',), names=('x',))

    assert not marker.exists()


def test_named_checks_without_a_blocking_one_are_refused(tmp_path: Path) -> None:
    spec = _spec(_check('x', _OK), _check('advice', _OK, blocking=False))

    with pytest.raises(AdvisoryOnlySelectionError, match='no blocking check'):
        run_gate(spec, tmp_path, names=('advice',))


def test_the_isolation_guard_is_asked_about_the_named_checks_alone(tmp_path: Path) -> None:
    spec = _spec(_check('x', _OK), _check('indep', _OK, independent=True))

    assert _ran(run_gate(spec, tmp_path, names=('x',))) == ['x']
    with pytest.raises(IsolationRefusedError, match="'indep'"):
        run_gate(spec, tmp_path, names=('indep',))


@pytest.mark.parametrize('values', [(None, None, None), ('pt_BR.UTF-8', 'C', 'en_GB.UTF-8')])
def test_host_facts_read_each_locale_variable_from_its_own(
    monkeypatch: pytest.MonkeyPatch, values: tuple[str | None, ...]
) -> None:
    for name, value in zip(('LANG', 'LC_ALL', 'LC_CTYPE'), values, strict=True):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    facts = host_facts()
    assert (facts.lang, facts.lc_all, facts.lc_ctype) == values


def test_a_path_the_file_sets_leaves_no_wsl_bash_advisory_and_the_host_s_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``[env]`` counts as the check's own; ``environment.bash`` stays what the host has."""
    bash = 'C:/Windows/System32/bash.exe'
    _pin_host(monkeypatch, windows=True, bash=bash)
    spec = load_gate_spec(
        '[series]\nid = "s"\n[env]\nPath = "x"\n'
        '[[checks]]\nname = "a"\nrun = "exit 0"\nblocking = true\n'
    )
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    assert envelope['advisories'] == []
    assert envelope['environment']['bash'] == bash


# --- names, never values ------------------------------------------------------------------

_PLANTED = 'zz-planted-value-91c4'


def test_each_entry_names_what_the_file_set_sorted_by_code_point(tmp_path: Path) -> None:
    spec = _spec(
        replace(_check('set', _OK), env={'b': '1', '_c': '2', 'Z': '3', 'a': '4'}),
        _check('unset', _OK),
    )
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    assert [entry['env_names'] for entry in envelope['checks']] == [['Z', '_c', 'a', 'b'], []]


_ONE_CHECK = '[[checks]]\nname = "a"\nrun = "exit 0"\nblocking = true\n'


def test_each_entry_names_every_spelling_the_file_wrote(tmp_path: Path) -> None:
    spec = load_gate_spec(
        '[series]\nid = "s"\n[env]\nhttp_proxy = "p"\nHTTP_PROXY = "p"\n' + _ONE_CHECK
    )

    [entry] = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))['checks']

    assert entry['env_names'] == ['HTTP_PROXY', 'http_proxy']


def test_a_check_s_bash_is_looked_for_on_the_path_the_file_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The advisory says which kind of folder the file's ``PATH`` leads to, and quotes none."""
    folder = f'C:/{_PLANTED}/Microsoft/WindowsApps'
    _pin_host(monkeypatch, windows=True, bash='D:/Git/bin/bash.exe')
    asked: list[tuple[str, str | None]] = []

    def which(name: str, path: str | None = None) -> str:
        asked.append((name, path))
        return f'{path}/bash.exe'

    monkeypatch.setattr(gate_service.shutil, 'which', which)
    spec = load_gate_spec(f'[series]\nid = "s"\n[env]\nPath = "{folder}"\n' + _ONE_CHECK)

    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))

    assert asked == [('bash', folder)]
    [told] = envelope['advisories']
    assert (told['kind'], told['where']) == ('shell', 'bash')
    assert "check 'a'" in told['message']
    assert 'WindowsApps' in told['message']
    assert _PLANTED not in json.dumps(envelope)


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows finds bash.exe by the name bash')
def test_a_path_that_leads_to_a_system32_bash_is_advised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / 'Windows' / 'System32'
    folder.mkdir(parents=True)
    (folder / 'bash.exe').write_bytes(b'')
    _pin_host(monkeypatch, windows=True, bash='D:/Git/bin/bash.exe')
    spec = load_gate_spec(f'[series]\nid = "s"\n[env]\nPATH = \'{folder}\'\n' + _ONE_CHECK)

    [told] = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))['advisories']

    assert 'System32' in told['message']


def test_no_env_value_reaches_the_envelope_the_record_or_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, log_dir = tmp_path / 'ws', tmp_path / 'log'
    workspace.mkdir()
    env = {'TOKEN': _PLANTED}
    hang = f'"{_PY}" -c "import time; time.sleep(30)"'
    spec = _spec(
        replace(_check('green', _OK), env=env),
        replace(_check('red', _RED), env=env, repair_hint='see the log'),
        replace(_check('slow', hang), env=env),
        replace(_check('guarded', _OK, blocking=False, independent=True), env=env),
        timeout=2,
    )
    recorder = GateRecorder(log_dir, tell=say)
    outcome = run_gate(spec, workspace, recorder=recorder)
    envelope = gate_envelope(spec, workspace, outcome)
    recorder.write_envelope(envelope)

    said = capsys.readouterr()
    assert 'gate record:' in said.err  # the recorder spoke, so its lines are looked at
    written = {path.name: path.read_bytes() for path in log_dir.rglob('*') if path.is_file()}
    assert {'results.jsonl', 'envelope.json', '01-green.log', '02-red.log'} <= set(written)
    shown = [
        json.dumps(envelope),
        json.dumps(gate_brief_envelope(outcome)),
        envelope['repair_brief'],
        repr(outcome),
        repr(outcome.verdict),
        repr(spec),
        said.out,
        said.err,
        *(data.decode('utf-8') for data in written.values()),
    ]
    assert not [text for text in shown if _PLANTED in text]
    lines = written['results.jsonl'].decode('utf-8').splitlines()
    assert [json.loads(line)['env_names'] for line in lines] == [['TOKEN']] * 5


@pytest.mark.parametrize('refusal', ['isolation', 'unknown name'])
def test_no_env_value_reaches_a_refusal(tmp_path: Path, refusal: str) -> None:
    spec = _spec(replace(_check('a', _OK, independent=refusal == 'isolation'), env={'T': _PLANTED}))
    names = () if refusal == 'isolation' else ('zz',)
    with pytest.raises((IsolationRefusedError, UnknownCheckError)) as refused:
        run_gate(spec, tmp_path, names=names)
    usage = gate_usage_envelope(refused.value, error_kind='spec')
    assert _PLANTED not in json.dumps(usage)
    assert _PLANTED not in ''.join(traceback.format_exception(refused.value))


# --- the phases [[prs]] declares, for a file that carries phases_from -----------------------


def _phased_file(*checks: str, prs: tuple[str, ...] = ('a', 'b', 'c')) -> GateSpec:
    tables = ''.join(f'[[prs]]\nid = "pr-{name}"\nphase = "{name}"\n' for name in prs)
    return load_gate_spec('[series]\nid = "phased"\n' + ''.join(checks) + tables)


def _table(name: str, extra: str = '') -> str:
    return f'[[checks]]\nname = "{name}"\nrun = "exit 0"\nblocking = true\n{extra}'


def test_a_phase_only_prs_declares_takes_the_checks_a_run_would(tmp_path: Path) -> None:
    spec = _phased_file(_table('suite'), _table('later', 'phases_from = "b"\n'))

    outcome = run_gate(spec, tmp_path, phases=('a',))

    assert _ran(outcome) == ['suite']
    assert outcome.partial is False


def test_a_tag_neither_a_check_nor_a_pr_declares_is_refused_and_told_the_known(
    tmp_path: Path,
) -> None:
    spec = _phased_file(_table('suite'), _table('later', 'phases_from = "b"\n'))

    with pytest.raises(UnknownPhaseError) as refused:
        run_gate(spec, tmp_path, phases=('z',))

    assert "'z'" in str(refused.value)
    assert "(declared: 'a', 'b', 'c')" in str(refused.value)


def test_a_known_phase_with_nothing_blocking_is_refused(tmp_path: Path) -> None:
    spec = _phased_file(_table('later', 'phases_from = "b"\n'))

    with pytest.raises(EmptySelectionError):
        run_gate(spec, tmp_path, phases=('a',))


def test_a_phase_no_check_covers_is_named_with_what_would_cover_it(tmp_path: Path) -> None:
    spec = _phased_file(_table('later', 'phases_from = "b"\n'))

    with pytest.raises(EmptySelectionError) as refused:
        run_gate(spec, tmp_path, phases=('a',))

    message = str(refused.value)
    assert "no check covers phase 'a'" in message
    assert 'a blocking check with no phases, or one that lists it' in message


def _advising(name: str, extra: str = '') -> str:
    return _table(name, extra).replace('blocking = true', 'blocking = false')


def test_an_unscoped_blocking_check_covers_every_tag_asked_for(tmp_path: Path) -> None:
    """The checks scoped to the tags only advise; the unscoped one is what covers them."""
    spec = _phased_file(
        _table('suite'),
        _advising('api', 'phases = ["a"]\n'),
        _advising('cli', 'phases = ["c"]\n'),
    )

    outcome = run_gate(spec, tmp_path, phases=('a', 'c'))

    assert _ran(outcome) == ['suite', 'api', 'cli']
    assert outcome.exit_code == EXIT_OK


def test_a_phase_no_check_covers_is_refused_beside_one_that_is_covered(tmp_path: Path) -> None:
    spec = _phased_file(_table('later', 'phases_from = "b"\n'))

    with pytest.raises(EmptySelectionError) as refused:
        run_gate(spec, tmp_path, phases=('a', 'b'))

    message = str(refused.value)
    assert "no check covers phase 'a'" in message
    assert "'b'" not in message


@pytest.mark.parametrize('phases', [('a',), ('a', 'b')], ids=['alone', 'beside a covered one'])
def test_a_phase_only_advising_checks_cover_is_named(
    tmp_path: Path, phases: tuple[str, ...]
) -> None:
    spec = _phased_file(_advising('lint'), _table('later', 'phases_from = "b"\n'))

    with pytest.raises(AdvisoryOnlySelectionError) as refused:
        run_gate(spec, tmp_path, phases=phases)

    message = str(refused.value)
    assert "no blocking check covers phase 'a', only advising ones" in message
    assert 'a blocking check with no phases, or one that lists it' in message


def test_every_uncovered_phase_asked_for_is_named_at_once(tmp_path: Path) -> None:
    spec = _phased_file(
        _table('later', 'phases_from = "b"\n'),
        _advising('lint', 'phases = ["c"]\n'),
        prs=('a', 'c', 'b'),
    )

    with pytest.raises(AdvisoryOnlySelectionError) as refused:
        run_gate(spec, tmp_path, phases=('a', 'c', 'b', 'a'))

    message = str(refused.value)
    assert "no check covers phase 'a'," in message
    assert "no blocking check covers phase 'c', only advising ones," in message
    assert "'b'" not in message


def test_an_unknown_phase_is_refused_before_the_uncovered_ones_are_judged(
    tmp_path: Path,
) -> None:
    spec = _phased_file(_table('later', 'phases_from = "b"\n'))

    with pytest.raises(UnknownPhaseError) as refused:
        run_gate(spec, tmp_path, phases=('z', 'a'))

    message = str(refused.value)
    assert "phase tag(s) 'z' appear on no check" in message
    assert 'covers phase' not in message


def test_the_declared_phases_of_a_refusal_are_quoted(tmp_path: Path) -> None:
    """Unquoted, the space at the end of ``api `` does not show."""
    spec = _phased_file(_table('later', 'phases_from = "api "\n'), prs=('api ',))

    with pytest.raises(UnknownPhaseError, match=r"\(declared: 'api '\)"):
        run_gate(spec, tmp_path, phases=('api',))


def test_the_phases_of_a_refusal_are_told_apart_and_stay_readable(tmp_path: Path) -> None:
    """U+0430, a Cyrillic letter, prints as the Latin ``a`` does; an accent is there to be read."""
    prs = ('m\u0430x', 'produ\u00e7\u00e3o')
    spec = _phased_file(_table('later', f'phases_from = "{prs[0]}"\n'), prs=prs)

    with pytest.raises(UnknownPhaseError) as refused:
        run_gate(spec, tmp_path, phases=('max',))
    message = str(refused.value)
    assert "phase tag(s) 'max' appear on no check" in message
    assert "'m\u0430x' ('m\\u0430x')" in message
    assert "'produ\u00e7\u00e3o' ('produ\\xe7\\xe3o')" in message

    with pytest.raises(UnknownPhaseError) as refused:
        run_gate(spec, tmp_path, phases=('m\u0430x ',))
    assert "phase tag(s) 'm\u0430x ' ('m\\u0430x ') appear" in str(refused.value)


@pytest.mark.parametrize(
    'extra',
    ['phases_from = "max"\n', 'phases_from = "m\u0430x"\nphases = ["max"]\n'],
    ids=['phases_from', 'phases'],
)
def test_the_loader_tells_look_alike_phases_apart(extra: str) -> None:
    with pytest.raises(SpecError) as refused:
        _phased_file(_table('later', extra), prs=('m\u0430x',))
    message = str(refused.value)
    assert "'max'" in message
    assert "declared phases: 'm\u0430x' ('m\\u0430x')" in message


def test_without_phases_from_look_alike_phases_of_the_prs_are_not_told() -> None:
    spec = _phased_file(_table('suite', 'phases = ["api"]\n'), prs=('api', 'Api'))

    assert spec.advisories == ()


@pytest.mark.parametrize('prs', [('api', 'Api', 'z'), ('api', 'api ', 'z')], ids=['case', 'spaces'])
def test_phases_that_differ_only_in_case_or_end_spaces_are_told_in_the_envelope(
    tmp_path: Path, prs: tuple[str, ...]
) -> None:
    spec = _phased_file(_table('suite'), _table('later', 'phases_from = "z"\n'), prs=prs)

    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))

    [told] = [a for a in envelope['advisories'] if a['kind'] == 'spec']
    for phase in prs[:2]:
        assert f'{phase!r} (PR {"pr-" + phase!r})' in told['message']
    assert 'a check that lists only one of them does not gate the other' in told['message']
    assert envelope['exit_code'] == EXIT_OK


def test_without_phases_from_the_prs_declare_nothing_to_the_gate(tmp_path: Path) -> None:
    spec = _phased_file(_table('suite'), _table('later', 'phases = ["b"]\n'))

    with pytest.raises(UnknownPhaseError, match=r"\(declared: 'b'\)"):
        run_gate(spec, tmp_path, phases=('a',))


# --- a table convoy does not read, beside the one it does ---------------------------------


@pytest.mark.parametrize('top', ['', 'convoy_schema = 1'], ids=['unstamped', 'stamped'])
def test_the_loader_refuses_a_check_table_beside_checks(top: str) -> None:
    tables = [('[[checks]]', 'suite'), ('[[check]]', 'lint')]
    text = f'{top}\n[series]\nid = "mixed"\n' + ''.join(
        f'{table}\nname = "{name}"\nrun = "exit 0"\nblocking = true\n' for table, name in tables
    )

    with pytest.raises(SpecError, match=re.escape('[[checks]]')):
        load_gate_spec(text)


def test_an_unstamped_file_with_unknown_names_keeps_its_verdict(tmp_path: Path) -> None:
    text = (
        '[series]\nid = "old"\n[[checks]]\nname = "suite"\nrun = "exit 1"\nblocking = true\n'
        'blockng = true\n[governance]\ntimeout_second = 5\n[notes]\n'
    )
    spec = load_gate_spec(text)

    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))

    assert (envelope['outcome'], envelope['exit_code']) == ('blocked', EXIT_BLOCKED)
    told = [a['message'] for a in envelope['advisories'] if a['kind'] == 'spec']
    assert len(told) == 3
    for name, message in zip(('notes', 'timeout_second', 'blockng'), told, strict=True):
        assert repr(name) in message


# --- the class of a red -------------------------------------------------------------------------


def _held_out(tmp_path: Path, name: str = 'oracle', run: str = _RED, **more: Any) -> Check:
    asset = tmp_path / f'{name}.py'
    asset.write_text('', encoding='utf-8')
    return Check(name=name, run=run, blocking=True, independent=True, asset=str(asset), **more)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    return workspace


def test_the_envelope_lists_the_product_red_to_repair_and_the_environment_red_apart(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    spec = _spec(
        Check(name='suite', run=_RED, blocking=True),
        _held_out(tmp_path, requires=('no-such-command-zz',)),
        Check(name='ok', run=_OK, blocking=True),
    )

    envelope = gate_envelope(spec, workspace, run_gate(spec, workspace))

    assert [entry['class'] for entry in envelope['checks']] == ['product', 'environment', None]
    to_repair, _, apart = envelope['repair_brief'].partition('\n\n## ')
    assert '- suite: ' in to_repair and 'oracle' not in to_repair
    assert '- oracle (environment, for the operator): ' in apart
    assert envelope['blocking_red'] is True
    # The only red of a held-out check is not one of the work.
    assert envelope['independent_red'] is False


def test_the_brief_envelope_says_the_class_of_each_blocking_red(tmp_path: Path) -> None:
    spec = _spec(
        Check(name='suite', run=_RED, blocking=True),
        Check(name='tool', run=_OK, blocking=True, requires=('no-such-command-zz',)),
        Check(name='advice', run=_RED, blocking=False),
        Check(name='ok', run=_OK, blocking=True),
    )
    envelope = gate_brief_envelope(run_gate(spec, tmp_path))
    assert envelope['classes'] == {'suite': 'product', 'tool': 'environment'}


def test_an_asset_that_goes_away_during_the_gate_is_a_seal_red(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    oracle = _held_out(tmp_path, run=_OK)
    code = f"import os; os.remove(r'{oracle.asset}')"
    remover = Check(name='remover', run=f'"{_PY}" -c "{code}"', blocking=True)

    outcome = run_gate(_spec(remover, oracle), workspace)

    assert [result.outcome_class for result in outcome.verdict.results] == [None, 'seal']
    assert outcome.verdict.independent_red is False


# --- repeats --------------------------------------------------------------------------------------


def _fails_once(tmp_path: Path) -> str:
    marker = (tmp_path / 'ran').as_posix()
    code = f"import os, sys; seen = os.path.exists('{marker}'); open('{marker}', 'w'); "
    return f'"{_PY}" -c "{code}sys.exit(0 if seen else 1)"'


def test_a_check_with_reruns_that_fails_once_is_green_and_both_runs_are_listed(
    tmp_path: Path,
) -> None:
    spec = _spec(Check(name='flaky', run=_fails_once(tmp_path), blocking=True, reruns=2))
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    (entry,) = envelope['checks']
    assert (envelope['outcome'], entry['passed'], entry['class']) == ('completed', True, None)
    assert [(run['passed'], run['class']) for run in entry['runs']] == [
        (False, 'product'),
        (True, None),
    ]
    assert entry['not_repeated'] is None


_SLEEPS = f'"{_PY}" -c "import time; time.sleep(60)"'


@pytest.mark.parametrize(('repeats', 'runs'), [(None, 2), (0, 1), (2, 3)])
def test_the_gate_repeats_a_killed_check_as_often_as_the_file_says(
    tmp_path: Path, repeats: int | None, runs: int
) -> None:
    spec = _spec(Check(name='hangs', run=_SLEEPS, blocking=True, timeout_seconds=1))
    if repeats is not None:
        spec = replace(spec, repeat_after_kill=repeats)
    (result,) = run_gate(spec, tmp_path).verdict.results
    assert (result.outcome_class, len(result.runs)) == ('cap', runs)


def test_a_deadline_that_leaves_less_than_a_second_run_records_no_repeat(
    tmp_path: Path,
) -> None:
    spec = _spec(Check(name='hangs', run=_SLEEPS, blocking=True, timeout_seconds=1))
    outcome = run_gate(spec, tmp_path, deadline=time.monotonic() + 1.5)
    (entry,) = gate_envelope(spec, tmp_path, outcome)['checks']
    assert (entry['class'], len(entry['runs'])) == ('cap', 1)
    assert entry['not_repeated'] == 'not repeated: no time left'


# --- the judging point, the tasks named and what a check reads -----------------------------

_SAYS_THE_VARIABLES = (
    f'"{_PY}" -c "import os; print([os.environ.get(n) for n in '
    "('CONVOY_TASK', 'CONVOY_MEMBER_TASKS', 'CONVOY_BASE')])\""
)
_TASKS = (('A', 'core'), ('B', 'api'), ('C', 'docs'))


def _judged(name: str, *lines: str, run: str = _OK, blocking: bool = True) -> str:
    """One ``[[checks]]`` table of a file with the stamp."""
    head = f"[[checks]]\nname = '{name}'\nrun = {json.dumps(run)}\n"
    return head + f'blocking = {str(blocking).lower()}\n' + ''.join(f'{line}\n' for line in lines)


def _with_tasks(
    *checks: str, tasks: tuple[tuple[str, str], ...] = _TASKS, ungated: tuple[str, ...] = ()
) -> GateSpec:
    rows = ''.join(
        f"[[prs]]\nid = {json.dumps(task)}\nphase = '{phase}'\n"
        + ('ungated = true\n' if task in ungated else '')
        for task, phase in tasks
    )
    return load_gate_spec(
        "convoy_schema = 1\n[series]\nid = 's'\n" + ''.join(checks) + rows, env={}
    )


def _names(checks: Any) -> list[str]:
    return [check['name'] for check in checks]


def test_a_check_of_the_other_judging_point_is_not_applicable(tmp_path: Path) -> None:
    spec = _with_tasks(
        _judged('own'),
        _judged('joined', "judged_at = 'integration'", run=_RED),
        _judged('both', "judged_at = 'both'"),
        _judged('early', "judged_at = 'attempt'"),
    )

    attempt = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path))
    joined = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path, at='integration'))

    assert (attempt['at'], attempt['outcome']) == ('attempt', 'completed')
    assert _names(attempt['checks']) == ['own', 'both', 'early']
    assert attempt['not_applicable'] == ['joined']
    assert attempt['left_out'] == []
    assert (joined['at'], joined['outcome']) == ('integration', 'blocked')
    assert _names(joined['checks']) == ['own', 'joined', 'both']
    assert joined['not_applicable'] == ['early']
    assert (attempt['task'], attempt['members'], attempt['base']) == (None, [], None)


def test_a_judging_point_that_is_not_one_is_refused(tmp_path: Path) -> None:
    with pytest.raises(GateUsageError, match="'landing'"):
        run_gate(_with_tasks(_judged('a')), tmp_path, at='landing')


def test_a_scope_with_no_blocking_check_at_the_point_is_refused(tmp_path: Path) -> None:
    spec = _with_tasks(_judged('joined', "judged_at = 'integration'"))

    with pytest.raises(EmptySelectionError, match="'joined' is judged at integration"):
        run_gate(spec, tmp_path)


def _joined_repository(tmp_path: Path) -> tuple[Path, str, str]:
    """A fresh clone detached on a joined commit, with the base it was joined to."""
    origin = tmp_path / 'origin'
    origin.mkdir()
    _git(origin, 'init', '-b', 'main')
    _git(origin, 'config', 'user.email', 't@example.com')
    _git(origin, 'config', 'user.name', 't')
    (origin / 'src').mkdir()
    (origin / 'src' / 'a.txt').write_text('a\n', encoding='utf-8')
    _git(origin, 'add', '-A')
    _git(origin, 'commit', '-m', 'seed')
    base = _rev_parse_head(origin)
    _git(origin, 'checkout', '-b', 'task')
    (origin / 'src' / 'b.txt').write_text('b\n', encoding='utf-8')
    _git(origin, 'add', '-A')
    _git(origin, 'commit', '-m', 'the task')
    _git(origin, 'checkout', 'main')
    _git(origin, 'merge', '--no-ff', '--no-edit', 'task')
    joined = _rev_parse_head(origin)
    _git(tmp_path, 'clone', '--quiet', str(origin), 'clone')
    clone = tmp_path / 'clone'
    _git(clone, 'checkout', '--quiet', '--detach', joined)
    return clone, base, joined


def test_a_scope_check_that_reads_the_base_is_green_on_a_joined_commit(tmp_path: Path) -> None:
    clone, base, joined = _joined_repository(tmp_path)
    script = tmp_path / 'scope.py'
    script.write_text(
        'import os, subprocess, sys\n'
        'base = os.environ["CONVOY_BASE"]\n'
        'changed = subprocess.run(["git", "diff", "--name-only", base, "HEAD"],\n'
        '    capture_output=True, text=True, check=True).stdout.split()\n'
        'sys.exit(0 if sys.argv[1] == base and changed == ["src/b.txt"] else 1)\n',
        encoding='utf-8',
    )
    run = f'"{_PY}" "{script}" ${{CONVOY_BASE}}'
    spec = _with_tasks(_judged('scope', "reads = ['base']", run=run), _judged('other'))

    outcome = run_gate(spec, clone, at='integration', members=('A',), base='HEAD^1')
    envelope = gate_envelope(spec, clone, outcome)

    assert envelope['outcome'] == 'completed', envelope['checks'][0]['detail']
    assert (envelope['base'], envelope['head'], envelope['members']) == (base, joined, ['A'])
    assert envelope['checks'][0]['command'] == f'"{_PY}" "{script}" {base}'
    assert envelope['checks'][0]['definition'] == definition(spec.checks[0])
    # The command was filled in, so a check is told apart by its name.
    assert envelope['left_out'] == [] and envelope['not_applicable'] == []

    with pytest.raises(GateUsageError) as refused:
        run_gate(spec, clone, at='integration', members=('A',))
    assert "'scope'" in str(refused.value) and '--base' in str(refused.value)


@pytest.mark.parametrize(
    ('at', 'given', 'missing'),
    [
        ('attempt', {'base': 'HEAD'}, '--task'),
        ('attempt', {'task': 'A'}, '--base'),
        ('integration', {'base': 'HEAD'}, '--members'),
        ('integration', {'members': ('A',)}, '--base'),
    ],
)
def test_a_reads_check_without_what_it_needs_is_refused(
    tmp_path: Path, at: str, given: dict[str, Any], missing: str
) -> None:
    _commit_one_file(tmp_path)
    ran = tmp_path / 'ran'
    run = f'"{_PY}" -c "open(r\'{ran}\', \'w\')"'
    spec = _with_tasks(_judged('history', "reads = ['history']", run=run))

    with pytest.raises(GateUsageError) as refused:
        run_gate(spec, tmp_path, at=at, **given)

    assert "'history'" in str(refused.value) and missing in str(refused.value)
    assert not ran.exists()


@pytest.mark.parametrize(
    ('at', 'given', 'used'),
    [
        ('integration', {'members': ('A',)}, '${CONVOY_TASK}'),
        ('integration', {'members': ('A',)}, '$CONVOY_TASK'),
        ('integration', {'members': ('A',)}, '%CONVOY_TASK%'),
        ('integration', {'members': ('A',)}, '${env:CONVOY_TASK}'),
        ('integration', {'members': ('A',)}, '$Env:convoy_task'),
        ('attempt', {'task': 'A'}, '${CONVOY_MEMBER_TASKS}'),
    ],
)
def test_a_name_with_no_value_at_the_point_is_refused(
    tmp_path: Path, at: str, given: dict[str, Any], used: str
) -> None:
    _commit_one_file(tmp_path)
    spec = _with_tasks(_judged('named', "reads = ['branch']", run=f'echo {used}'))

    with pytest.raises(GateUsageError) as refused:
        run_gate(spec, tmp_path, at=at, base='HEAD', **given)

    assert "'named'" in str(refused.value) and 'CONVOY_' in str(refused.value)
    assert at in str(refused.value)


def test_the_gate_gives_a_reads_check_its_variables_and_no_other_value_reaches_a_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ('CONVOY_TASK', 'CONVOY_MEMBER_TASKS', 'CONVOY_BASE'):
        monkeypatch.setenv(name, 'from-the-host')
    _commit_one_file(tmp_path)
    head = _rev_parse_head(tmp_path)
    set_by_file = "env = { CONVOY_TASK = 'from-the-file', CONVOY_MEMBER_TASKS = 'x' }"
    spec = _with_tasks(
        _judged('reads', "reads = ['base']", set_by_file, run=_SAYS_THE_VARIABLES),
        _judged('plain', run=_SAYS_THE_VARIABLES),
        _judged('own', set_by_file, run=_SAYS_THE_VARIABLES),
    )

    def said(**given: Any) -> list[str]:
        results = run_gate(spec, tmp_path, base='HEAD', **given).verdict.results
        return [result.output_tail.split('\n', 1)[1] for result in results]

    assert said(task='B') == [
        f"['B', None, '{head}']",
        '[None, None, None]',
        "['from-the-file', 'x', None]",
    ]
    assert said(at='integration', members=('C', 'A', 'C'))[0] == f"[None, 'A,C', '{head}']"


_UNWRITABLE_IDS = [
    *('a;b', 'a$b', 'a&b', 'a\x00b', 'api v2', 'api^', 'x%OS%', '--help', '-x', '#2', '/q'),
    *('', ' ', 'a,b', 'caf\u00e9', 'a\n'),
]


@pytest.mark.parametrize('name', _UNWRITABLE_IDS)
@pytest.mark.parametrize('flag', ['task', 'members'])
def test_a_task_id_with_shell_syntax_fills_no_command(tmp_path: Path, flag: str, name: str) -> None:
    _commit_one_file(tmp_path)
    ran = tmp_path / 'ran'
    variable = 'CONVOY_TASK' if flag == 'task' else 'CONVOY_MEMBER_TASKS'
    run = f'"{_PY}" -c "open(r\'{ran}\', \'w\')" ${{{variable}}}'
    spec = _with_tasks(_judged('named', "reads = ['branch']", run=run), tasks=((name, 'core'),))
    given: dict[str, Any] = (
        {'task': name} if flag == 'task' else {'at': 'integration', 'members': (name,)}
    )

    with pytest.raises(GateUsageError) as refused:
        run_gate(spec, tmp_path, base='HEAD', **given)

    assert "'named'" in str(refused.value) and ascii(name) in str(refused.value)
    assert not ran.exists()


@pytest.mark.parametrize('name', ['api', 'A-03', 'v1.2', 'core/api_x', '.hidden', '9'])
def test_a_task_id_of_the_characters_allowed_is_written_into_the_command(
    tmp_path: Path, name: str
) -> None:
    _commit_one_file(tmp_path)
    spec = _with_tasks(
        _judged('named', "reads = ['branch']", run='echo ${CONVOY_TASK}'),
        tasks=((name, 'core'),),
    )

    outcome = run_gate(spec, tmp_path, task=name, base='HEAD')

    assert outcome.exit_code == EXIT_OK
    assert outcome.selected[0].run == f'echo {name}'


def test_an_id_is_refused_only_where_a_reads_check_is_selected(tmp_path: Path) -> None:
    spec = _with_tasks(_judged('plain'), tasks=(('api v2', 'core'),))

    assert run_gate(spec, tmp_path, task='api v2').exit_code == EXIT_OK


@pytest.mark.parametrize(
    ('names', 'ungated', 'given'),
    [
        (('unit', 'joined'), (), {}),
        (('joined',), (), {}),
        (('joined',), ('D',), {'task': 'D'}),
        (('unit', 'joined'), (), {'task': 'A'}),
    ],
    ids=['company', 'alone', 'ungated task', 'task'],
)
def test_a_check_named_that_is_not_judged_at_the_point_is_refused_by_name(
    tmp_path: Path, names: tuple[str, ...], ungated: tuple[str, ...], given: dict[str, Any]
) -> None:
    ran = tmp_path / 'ran'
    spec = _with_tasks(
        _judged('unit', run=f'"{_PY}" -c "open(r\'{ran}\', \'w\')"'),
        _judged('joined', "judged_at = 'integration'", run=_RED),
        tasks=(('A', 'core'), ('D', 'docs')),
        ungated=ungated,
    )

    with pytest.raises(MixedSelectionError) as refused:
        run_gate(spec, tmp_path, names=names, **given)

    assert "'joined' is judged at integration" in str(refused.value)
    assert "'unit'" not in str(refused.value)
    assert not ran.exists()


@pytest.mark.parametrize('base', ['', 'nothing', 'HEAD..HEAD', '--all', 'a\x00b'])
def test_a_base_that_names_no_commit_is_refused(tmp_path: Path, base: str) -> None:
    _commit_one_file(tmp_path)

    with pytest.raises(GateUsageError, match='--base'):
        run_gate(_with_tasks(_judged('a')), tmp_path, base=base)


@pytest.mark.parametrize(
    ('given', 'named'),
    [
        ({'at': 'integration', 'task': 'A'}, "--task names 'A'"),
        ({'members': ('A', 'B')}, "--members names 'A', 'B'"),
        ({'members': ()}, '--members names no task'),
        ({'task': 'A', 'members': ('B',)}, "--members names 'B'"),
        ({'task': 'Z'}, "'Z'"),
        ({'task': ''}, "''"),
        ({'at': 'integration', 'members': ('A', 'Z')}, "'Z'"),
        ({'at': 'integration', 'members': ()}, '--members'),
    ],
)
def test_a_task_argument_that_has_no_answer_is_refused(
    tmp_path: Path, given: dict[str, Any], named: str
) -> None:
    with pytest.raises(GateUsageError) as refused:
        run_gate(_with_tasks(_judged('a')), tmp_path, **given)

    assert named in str(refused.value)


# The ids are in no file these are used with, so only the question can put them in a refusal.
_ASKED = [
    ({'task': 'X'}, "--task names 'X'"),
    ({'at': 'integration', 'members': ('Y', 'X', 'Y')}, "--members names 'Y', 'X',"),
]


@pytest.mark.parametrize(('given', 'named'), _ASKED, ids=['task', 'members'])
def test_a_task_argument_against_a_file_with_no_tasks_is_refused(
    tmp_path: Path, given: dict[str, Any], named: str
) -> None:
    spec = _with_tasks(_judged('a'), tasks=())

    with pytest.raises(GateUsageError, match=r'no \[\[prs\]\]') as refused:
        run_gate(spec, tmp_path, **given)

    assert named in str(refused.value)


@pytest.mark.parametrize(('given', 'named'), _ASKED, ids=['task', 'members'])
@pytest.mark.parametrize(
    ('prs', 'fault'),
    [
        ("[[prs]]\nid = 'A'\n", "'phase'"),
        ("[[prs]]\nid = 'A'\nphase = 'p'\nungated = 'yes'\n", "'ungated'"),
        ("[[prs]]\nid = 'A'\nphase = 'p'\n[[prs]]\nid = 'A'\nphase = 'q'\n", 'duplicate'),
    ],
)
def test_the_task_tables_are_read_only_when_a_task_is_named(
    tmp_path: Path, prs: str, fault: str, given: dict[str, Any], named: str
) -> None:
    text = "convoy_schema = 1\n[series]\nid = 's'\n" + _judged('a') + prs
    spec = load_gate_spec(text, env={})

    assert run_gate(spec, tmp_path).exit_code == EXIT_OK
    with pytest.raises(GateUsageError, match=fault) as refused:
        run_gate(spec, tmp_path, **given)
    assert named in str(refused.value)


def test_a_task_is_judged_by_the_phase_its_table_gives(tmp_path: Path) -> None:
    """No check lists the phase ``docs``, and the checks with no ``phases`` gate its task."""
    spec = _with_tasks(
        _judged('all'), _judged('core', "phases = ['core']"), _judged('api', "phases = ['api']")
    )

    def ran(**given: Any) -> tuple[list[str], list[str]]:
        envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path, **given))
        return _names(envelope['checks']), _names(envelope['left_out'])

    assert ran(task='C') == (['all'], ['core', 'api'])
    assert ran(task='A') == (['all', 'core'], ['api'])
    assert ran(at='integration', members=('A', 'B')) == (['all', 'core', 'api'], [])
    envelope = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path, task='C'))
    assert envelope['task'] == 'C'


@pytest.mark.parametrize(
    ('given', 'named'),
    [
        ({'task': 'B'}, "'B'"),
        ({'at': 'integration', 'members': ('A', 'B')}, "'B'"),
        ({'task': 'B', 'names': ('advice',)}, "'B'"),
    ],
)
def test_a_task_no_blocking_check_gates_is_refused_by_name(
    tmp_path: Path, given: dict[str, Any], named: str
) -> None:
    """The check of the other judging point does not help it, nor does what gates another."""
    spec = _with_tasks(
        _judged('core', "phases = ['core']"),
        _judged('advice', "phases = ['api']", blocking=False),
        _judged('later', "phases = ['api']", "judged_at = 'integration'"),
    )
    if given.get('at') == 'integration':
        spec = replace(spec, checks=spec.checks[:2])

    with pytest.raises(AdvisoryOnlySelectionError) as refused:
        run_gate(spec, tmp_path, **given)

    assert f'task {named}' in str(refused.value) and "'A'" not in str(refused.value)


def test_a_task_that_states_ungated_needs_no_blocking_check(tmp_path: Path) -> None:
    spec = _with_tasks(
        _judged('core', "phases = ['core']"),
        _judged('advice', "phases = ['api']", blocking=False),
        ungated=('B', 'C'),
    )

    nothing = gate_envelope(spec, tmp_path, run_gate(spec, tmp_path, task='C'))
    advised = run_gate(spec, tmp_path, task='B')
    joined = run_gate(spec, tmp_path, at='integration', members=('B', 'C'))

    assert (nothing['outcome'], nothing['ok'], nothing['checks']) == ('completed', True, [])
    assert _names(nothing['left_out']) == ['core', 'advice']
    assert [check.name for check in advised.selected] == ['advice']
    assert [check.name for check in joined.selected] == ['advice']
    # With a task beside it that is not ungated, what is left still needs a blocking check.
    with pytest.raises(AdvisoryOnlySelectionError):
        run_gate(spec, tmp_path, at='integration', members=('A', 'B'), names=('advice',))


@pytest.mark.parametrize(
    ('given', 'named'),
    [
        ({'task': 'B'}, "task 'B'"),
        ({'at': 'integration', 'members': ('C', 'B')}, "task 'B', 'C'"),
    ],
    ids=['task', 'members'],
)
def test_a_phase_that_no_check_of_the_tasks_covers_is_refused_with_the_tasks(
    tmp_path: Path, given: dict[str, Any], named: str
) -> None:
    """A check of the file covers the phase, so the phase alone would not say what is wrong."""
    spec = _with_tasks(
        _judged('core', "phases = ['core']"),
        _judged('api', "phases = ['api']"),
        _judged('docs', "phases = ['docs']"),
    )

    with pytest.raises(EmptySelectionError) as refused:
        run_gate(spec, tmp_path, ('core',), **given)

    assert "phase 'core'" in str(refused.value) and named in str(refused.value)


def test_the_other_selections_narrow_the_scope_of_the_tasks(tmp_path: Path) -> None:
    spec = _with_tasks(
        _judged('all'), _judged('core', "phases = ['core']"), _judged('api', "phases = ['api']")
    )

    assert _ran(run_gate(spec, tmp_path, task='A', names=('core',))) == ['core']
    assert _ran(run_gate(spec, tmp_path, ('api',), task='A')) == ['all']
    with pytest.raises(MixedSelectionError) as refused:
        run_gate(spec, tmp_path, task='A', names=('core', 'api'))
    assert "'api'" in str(refused.value) and "'A'" in str(refused.value)


def test_a_phase_is_judged_at_the_point_asked_for(tmp_path: Path) -> None:
    spec = _with_tasks(
        _judged('core', "phases = ['core']"),
        _judged('api', "phases = ['api']", "judged_at = 'integration'"),
    )

    with pytest.raises(EmptySelectionError, match="phase 'api'"):
        run_gate(spec, tmp_path, ('core', 'api'))
    assert _ran(run_gate(spec, tmp_path, ('core', 'api'), at='integration')) == ['core', 'api']


@pytest.mark.parametrize(
    'content',
    [b'zz = ' + b'[' * 20_000, b'zz = ' + b'9' * 5_000],
    ids=['too deep', 'too long a number'],
)
def test_a_trust_list_that_cannot_be_read_as_toml_is_a_spec_error(
    tmp_path: Path, content: bytes
) -> None:
    (tmp_path / 'hook-trust.toml').write_bytes(content)
    with pytest.raises(SpecError, match='hook-trust.toml: invalid TOML'):
        trusted_projects({'CONVOY_HOME': str(tmp_path)})


# --- what the judged agent may put in the place of a file that is read before the trust ----


@needs_named_pipes
@pytest.mark.parametrize('late', [False, True], ids=['before', 'after the question'])
@pytest.mark.parametrize('by_a_link', [False, True], ids=['there', 'by a link'])
@pytest.mark.parametrize('which', ['.git', 'commondir', 'gitdir'])
def test_a_pipe_in_git_s_pointers_is_no_worktree_and_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, by_a_link: bool, late: bool
) -> None:
    project, worktree, files = linked_by_hand(tmp_path)
    assert main_checkout_of(worktree) == project.resolve()
    files[which].unlink()
    if by_a_link:
        files[which].symlink_to(put_a_pipe(tmp_path / 'pipe'))
    else:
        put_a_pipe(files[which])
    if late:
        every_path_reads_as_a_file(monkeypatch)

    assert without_waiting(lambda: main_checkout_of(worktree)) is None


@needs_named_pipes
def test_a_pipe_in_the_place_of_a_project_s_spec_is_not_waited_for(tmp_path: Path) -> None:
    spec = tmp_path / '.convoy' / 'gate.toml'
    spec.parent.mkdir()
    put_a_pipe(spec)

    assert without_waiting(lambda: gate_service.spec_digest(spec)) == ''
    assert without_waiting(lambda: gate_service.spec_text_digest(spec)) == ''
    with pytest.raises(OSError, match='not a regular file'):
        without_waiting(lambda: gate_service.load_gate_spec_file(spec, {'CONVOY_HOME': 'h'}))


@needs_named_pipes
def test_a_pipe_in_the_place_of_the_trust_list_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {'CONVOY_HOME': str(tmp_path)}
    put_a_pipe(tmp_path / 'hook-trust.toml')
    assert trusted_projects(env) == ()
    every_path_reads_as_a_file(monkeypatch)

    with pytest.raises(OSError, match='not a regular file'):
        without_waiting(lambda: trusted_projects(env))


@needs_named_pipes
def test_a_series_file_the_operator_names_may_still_be_a_pipe(tmp_path: Path) -> None:
    """As ``convoy gate <(...)`` gives it: the shell names a pipe, and somebody writes to it."""
    pipe = put_a_pipe(tmp_path / 'from-the-shell')
    text = '[series]\nid = "piped"\n[[checks]]\nname = "a"\nrun = "true"\nblocking = true\n'
    writer = threading.Thread(target=pipe.write_text, args=(text, 'utf-8'), daemon=True)
    writer.start()

    loaded = without_waiting(lambda: gate_service.load_gate_spec_file(pipe, {}))

    assert loaded.id == 'piped'
