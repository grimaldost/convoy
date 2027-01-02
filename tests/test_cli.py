"""CLI tests: ``convoy validate``, the hardened ``convoy run``, and ``convoy clean``.

Uses typer's ``CliRunner``. ``run`` is exercised with ``run_series`` monkeypatched (patched
on the ``cli`` module, where it is imported), so no real agent spawns and no git is driven —
the tests assert the CLI's own behavior: pre-flight before any side effect, clean exit codes,
and mapping runtime errors to ``EXIT_USAGE`` instead of a traceback.

``clean`` is the exception: it is exercised against a REAL temp git repo, because the whole
point of the verb is what it does to a dirty working tree, which a stubbed ``Git`` cannot
demonstrate. It drives git only — never a spawn.
"""

import ast
import errno
import json
import os
import re
import subprocess
import sys
import threading
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import tomli_w
import typer
from clocks import HANG_GUARD_SECONDS
from survivors import PRINTED, surviving_process
from typer.testing import CliRunner, Result

import convoy.interface.cli as cli
from convoy import __version__
from convoy.core.exit_codes import (
    EXIT_BLOCKED,
    EXIT_BUDGET,
    EXIT_INFRASTRUCTURE,
    EXIT_OK,
    EXIT_USAGE,
)
from convoy.core.governance import GovernanceError
from convoy.core.spec import CONVOY_SCHEMA, SpecError, load_gate_spec, load_series
from convoy.interface import gate_service
from convoy.interface.drivers.headless import RunOutcome
from convoy.interface.gate_service import GATE_BUDGET_SECONDS
from convoy.interface.git import Git, GitError
from convoy.interface.headless_spawn import HeadlessSpawn
from convoy.interface.preflight_probe import preflight
from convoy.interface.reporter import NullReporter, StderrReporter
from convoy.interface.run_summary import TREE_ONLY_CLEANUP, summarize_run
from convoy.interface.workspace_lock import lock_path

runner = CliRunner()


def _series_toml(
    prompts: Path, outputs: Path, *, model: str = 'claude-haiku-5-5', tier: str = ''
) -> str:
    model_line = f'model = "{model}"' if model else ''
    tier_line = f'tier = "{tier}"' if tier else ''
    return f"""
[series]
id = "cli-test"
version = "1"
[branches]
base = "base"
integration = "integration"
[paths]
prompts = "{prompts.as_posix()}"
outputs = "{outputs.as_posix()}"
[governance]
{model_line}
{tier_line}
effort = "low"
permission_mode = "acceptEdits"
timeout_seconds = 60
[governance.budgets]
implementation = 0.5
review = 0.25
fix = 0.25
[governance.tools]
implementation = ["Read", "Write"]
review = ["Read"]
fix = ["Read", "Write"]
[review]
blocking = false
max_fix_attempts = 0
[[checks]]
name = "noop"
run = "python -c pass"
blocking = true
independent = false
[[prs]]
id = "pr-1"
branch = "pr-1"
prompt = "pr1.md"
phase = "core"
depends_on = []
"""


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A workspace to chdir into, an out-of-tree prompts dir, and an out-of-tree outputs dir."""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    outputs = tmp_path / 'outputs'
    return workspace, prompts, outputs


# --- validate -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('blocking', 'code', 'said'),
    [(True, EXIT_USAGE, '1 problem(s) found:'), (False, EXIT_OK, 'advisory(ies):')],
)
def test_validate_of_a_series_tells_a_drifted_pin(
    tmp_path: Path, blocking: bool, code: int, said: str
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    helper = tmp_path / 'helper.py'
    helper.write_bytes(b'drifted')
    pinned = (
        '[[checks]]\nname = "oracle"\nrun = "exit 0"\n'
        f'blocking = {str(blocking).lower()}\n'
        f"pins = {{ '{helper}' = '{'ab' * 32}' }}\n"
    )
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs) + pinned, encoding='utf-8')
    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])
    assert result.exit_code == code
    assert result.stdout.strip() == ('ok' if code == EXIT_OK else '')
    assert said in result.stderr
    assert "[[checks]] 'oracle' [pins] pin failed" in result.stderr


def test_validate_ok_on_clean_series(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'ok' in result.output


def test_validate_reports_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    # No pr1.md written -> a prompt problem.
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'problem(s) found' in result.output


def test_validate_rejects_a_phase_tag_no_pr_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo'd phase would silently gate nothing, so it fails loud — a Problem, not advice."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(
        _series_toml(prompts, outputs).replace('blocking = true', 'blocking = true\nphases = ["x"]')
    )
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'problem(s) found' in result.output
    assert 'phases' in result.output


def test_validate_advisory_on_a_pr_no_check_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    (prompts / 'pr2.md').write_text('docs only')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(
        _series_toml(prompts, outputs)
        # Scope the blocking check to 'core', then add a second PR in a 'docs' phase that
        # nothing gates. Both phases are declared, so there is no phases problem.
        .replace('blocking = true', 'blocking = true\nphases = ["core"]')
        + """
[[prs]]
id = "pr-2"
branch = "pr-2"
prompt = "pr2.md"
phase = "docs"
depends_on = []
"""
    )
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'advisory(ies)' in result.output
    assert 'pr-2' in result.output
    assert 'ok' in result.output


def test_validate_bad_toml_is_usage(tmp_path: Path) -> None:
    series_file = tmp_path / 'bad.toml'
    series_file.write_text('this is = = not valid toml')
    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE


def test_validate_ok_on_series_with_non_ascii_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A UTF-8 series file with non-ASCII text validates under any platform locale.

    'ѐ' (bytes D1 90) is undecodable under cp1252, so the unpinned read raised
    ``UnicodeDecodeError`` on Windows instead of parsing the series.
    """
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    non_ascii = _series_toml(prompts, outputs).replace('id = "cli-test"', 'id = "cli-tëst ✓ ѐ"')
    series_file.write_text(non_ascii, encoding='utf-8')
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'ok' in result.output


def test_validate_non_utf8_series_file_is_usage_not_a_traceback(tmp_path: Path) -> None:
    """A series file that is not valid UTF-8 exits ``EXIT_USAGE`` with a message.

    With the read pinned to UTF-8, a legacy-encoded file must surface as a located
    usage error like malformed TOML does — never as an uncaught ``UnicodeDecodeError``.
    """
    series_file = tmp_path / 'latin.toml'
    series_file.write_bytes('id = "café"\n'.encode('cp1252'))

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE


def test_validate_missing_file_is_usage(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ['validate', str(tmp_path / 'nope.toml')])
    assert result.exit_code == EXIT_USAGE


# --- validate: gate-only files ------------------------------------------------------------


def _gate_only_toml(*, independent: bool = False, asset: str = '') -> str:
    asset_line = f'asset = "{asset}"\n' if asset else ''
    return (
        '[series]\nid = "gate-only"\n\n'
        '[[checks]]\nname = "suite"\nrun = "python -c pass"\n'
        f'blocking = true\nindependent = {str(independent).lower()}\n{asset_line}'
    )


def test_validate_accepts_a_gate_only_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file with only ``[series] id`` and ``[[checks]]`` is a valid gate, not a broken series."""
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_only_toml())
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'ok (gate-only)' in result.output


def _wide_gate_toml(checks: int, timeout_seconds: int) -> str:
    check = '[[checks]]\nname = "c{i}"\nrun = "python -c pass"\nblocking = true\n\n'
    return (
        '[series]\nid = "gate-only"\n\n'
        f'[governance]\ntimeout_seconds = {timeout_seconds}\n\n'
        + ''.join(check.format(i=i) for i in range(checks))
    )


def test_validate_warns_when_a_gate_can_outlast_the_hook_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """7 checks x 300 s = 2100 s: Claude Code would kill the hook silently at 1800 s."""
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_wide_gate_toml(7, 300))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok (gate-only)'
    assert '1800' in result.stderr
    assert '2100' in result.stderr


def test_validate_warns_when_a_gate_leaves_a_waiting_firing_no_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """6 checks x 300 s = 1800 s fits the hook timeout but leaves nothing to wait with.

    A firing that finds another firing's gate running in the tree waits only as long as
    its own gate's worst case leaves, so this one would give up at once. The threshold is
    the one the scaffold fits its checks into and the hook plans its wait against.
    """
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_wide_gate_toml(6, 300))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok (gate-only)'
    assert f'{GATE_BUDGET_SECONDS} s' in result.stderr
    assert '1800' in result.stderr
    assert 'wait' in result.stderr


def test_the_budget_warning_scopes_the_hook_consequence_to_the_hook_spec() -> None:
    """A file only ever given to ``convoy_gate`` never runs under the hook timeout."""
    for checks, timeout in ((6, 300), (7, 300)):  # between the budget and the timeout; past it
        spec = load_gate_spec(_wide_gate_toml(checks, timeout))
        assert "if this file is the project's hook spec" in cli._gate_budget_warning(spec)
    assert cli._gate_budget_warning(load_gate_spec(_wide_gate_toml(1, 300))) == ''


def test_the_budget_warning_adds_up_the_limits_of_the_checks() -> None:
    """Three checks at 300 s are 900 s, and 1610 s when one of them has 1010 s of its own."""
    text = _wide_gate_toml(3, 300)
    assert cli._gate_budget_warning(load_gate_spec(text)) == ''
    own = text.replace('blocking = true', 'blocking = true\ntimeout_seconds = 1010', 1)
    assert '1610 s' in cli._gate_budget_warning(load_gate_spec(own))
    # And a check with less of its own takes a file back under the budget.
    short = _wide_gate_toml(6, 300).replace(
        'blocking = true', 'blocking = true\ntimeout_seconds = 1', 1
    )
    assert '1501 s' in cli._gate_budget_warning(load_gate_spec(short))
    shorter = short.replace('timeout_seconds = 300', 'timeout_seconds = 299')
    assert cli._gate_budget_warning(load_gate_spec(shorter)) == ''


@pytest.mark.parametrize(
    ('checks', 'timeout', 'says'),
    [
        (1, 1600, ['15 s to end', '135 s in all', '67.5 s for a slot', 'at least 67.5 s']),
        (5, 330, ['75 s to end', '25 s in all', '12.5 s for a slot', 'at least 12.5 s']),
        (100, 16, ['1500 s to end', 'does not wait']),
        (6, 300, ['90 s to end', 'does not wait']),
    ],
)
def test_the_budget_warning_says_how_long_a_firing_can_wait_with_the_checks_of_the_file(
    checks: int, timeout: int, says: list[str]
) -> None:
    warning = cli._gate_budget_warning(load_gate_spec(_wide_gate_toml(checks, timeout)))
    assert [text for text in says if text not in warning] == [], warning
    # What the hook needs may be more than the limits leave, so it is not said to fit there.
    assert 'the hook needs 30 s for itself, 20 s for what it asks git about the tree' in warning


@pytest.mark.parametrize(
    ('checks', 'timeout', 'killed'),
    [
        (6, 300, True),  # 1800 s of limits, 90 s to end the checks, 50 s for the hook and git
        (40, 30, True),  # 1850 s, inside the budget
        (1, 1736, True),  # 1801 s
        (1, 1735, False),  # 1800 s
        (47, 22, False),  # 1789 s
        (7, 300, True),  # the limits alone are too much
    ],
)
def test_the_budget_warning_says_when_claude_code_may_kill_the_hook(
    checks: int, timeout: int, killed: bool
) -> None:
    """The limits may fit the hook timeout, and not fit once each check has to be ended."""
    warning = cli._gate_budget_warning(load_gate_spec(_wide_gate_toml(checks, timeout)))
    assert warning
    assert ('Claude Code kills a hook' in warning) == killed, warning


@pytest.mark.parametrize(
    ('checks', 'timeout', 'says'),
    [
        (40, 30, ['1200 s', 'within the 1500 s', '600 s to end', 'does not wait']),
        (47, 22, ['1034 s', 'within the 1500 s', '705 s to end', '11 s in all']),
        (18, 81, ['1458 s', 'within the 1500 s', '270 s to end', '22 s in all']),
        (10, 150, []),  # 100 s
        (13, 115, []),  # 60 s
    ],
)
def test_validate_warns_when_many_short_checks_leave_a_firing_no_time_to_wait(
    checks: int, timeout: int, says: list[str]
) -> None:
    """The hook keeps 15 s to end each check, so their number counts and not their limits alone."""
    warning = cli._gate_budget_warning(load_gate_spec(_wide_gate_toml(checks, timeout)))
    assert [text for text in says if text not in warning] == [], warning
    assert bool(warning) == bool(says)
    assert ('merge short ones' in warning) == bool(says)


def test_validate_says_nothing_of_the_budget_for_a_full_series(tmp_path: Path) -> None:
    """The documents promise the warning for a gate-only file alone."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    more = ''.join(
        f'[[checks]]\nname = "c{i}"\nrun = "python -c pass"\nblocking = true\n' for i in range(30)
    )
    text = _series_toml(prompts, outputs) + more
    assert cli._gate_budget_warning(load_gate_spec(text)), 'the file is inside the budget'
    series_file = tmp_path / 'series.toml'
    series_file.write_text(text, encoding='utf-8')
    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])
    assert (result.exit_code, result.stdout.strip()) == (EXIT_OK, 'ok')
    assert 'hook timeout' not in result.stderr


def test_validate_stays_quiet_when_a_gate_fits_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_wide_gate_toml(5, 300))  # exactly 1500: at the budget, not over
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok (gate-only)'
    assert 'warning' not in result.stderr


def test_validate_gate_only_refuses_a_selection_with_no_blocking_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate refuses what the gate refuses, in the gate's own words.

    Whether any check can fail is decidable from the spec alone, so a file validate
    called sound and ``convoy gate`` then rejected as usage would be the one answer the
    pre-flight exists to prevent.
    """
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_only_toml().replace('blocking = true', 'blocking = false'))
    monkeypatch.chdir(workspace)

    validated = runner.invoke(cli.app, ['validate', str(series_file)])
    gated = runner.invoke(cli.app, ['gate', str(series_file)])
    assert validated.exit_code == EXIT_USAGE
    assert gated.exit_code == EXIT_USAGE
    assert 'contains no blocking check' in validated.output
    assert 'gate-only' not in validated.output
    assert validated.output.strip() == gated.output.strip()


def test_validate_gate_only_reports_unbacked_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-tree oracle on a blocking independent check is the defect a gate-only run hits."""
    workspace, _, _ = _layout(tmp_path)
    in_tree = workspace / 'oracle.py'
    in_tree.write_text('print("hi")')
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_only_toml(independent=True, asset=in_tree.as_posix()))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'suite' in result.output
    assert 'inside the scored workspace' in result.output


def test_validate_gate_only_marks_the_narrower_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid full series validates as a series — unchanged behaviour, guarded."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'gate-only' not in result.output


@pytest.mark.parametrize(
    ('label', 'mutate', 'expected'),
    [
        ('dropped governance field', lambda t: t.replace('effort = "low"\n', ''), 'effort'),
        ('deleted section', lambda t: t.replace('[branches]\n', '[unused]\n'), 'branches'),
        ('mistyped section', lambda t: t.replace('[branches]', '[branchs]'), 'branches'),
    ],
)
def test_validate_refuses_a_full_series_that_fails_to_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    mutate: Callable[[str], str],
    expected: str,
) -> None:
    """An orchestration file with a load defect is a broken series, never a valid gate.

    The gate loader reads only ``[series] id``, ``[[checks]]`` and one ``[governance]``
    field, so without a shape test every full series that lost a section would fall
    through to it and validate. The exit code is what a caller keys on, so it is the
    assertion that matters here.
    """
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(mutate(_series_toml(prompts, outputs)))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE, label
    assert expected in result.output
    assert 'gate-only' not in result.output


def test_validate_reports_the_series_error_when_both_loaders_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that is neither a series nor a gate is reported as the broken series it looks like."""
    workspace, _, _ = _layout(tmp_path)
    series_file = tmp_path / 'series.toml'
    series_file.write_text('[series]\nid = "neither"\n')
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'branches' in result.output


# --- run: pre-flight before side effects --------------------------------------------------


def test_run_aborts_before_running_when_a_problem_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    # Missing pr1.md -> pre-flight fails; run_series must never be called.
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    calls: list[object] = []
    monkeypatch.setattr(
        'convoy.interface.run_service.run_series', lambda *a, **k: calls.append((a, k))
    )

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert calls == []


def test_run_unknown_tier_is_usage_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs, model='', tier='banana'))
    monkeypatch.chdir(workspace)

    called: list[object] = []
    monkeypatch.setattr('convoy.interface.run_service.run_series', lambda *a, **k: called.append(1))

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert result.exit_code != EXIT_BLOCKED
    assert called == []


def test_run_clean_series_reaches_run_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    called: list[object] = []

    def _fake_run_series(*_a: object, **_k: object) -> RunOutcome:
        called.append(1)
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake_run_series)

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert called == [1]


@pytest.mark.parametrize('exc', [GovernanceError, GitError, OSError])
def test_run_maps_runtime_error_to_usage(
    exc: type[Exception], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every runtime failure type the handler contracts to catch must map to EXIT_USAGE with a
    # message, not escape as a traceback (and not collide with EXIT_BLOCKED).
    series_file = _valid_run_setup(tmp_path, monkeypatch)

    def _boom(*_a: object, **_k: object) -> RunOutcome:
        raise exc('runtime failure')

    monkeypatch.setattr('convoy.interface.run_service.run_series', _boom)

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'Traceback' not in result.output


def test_run_outputs_mkdir_failure_maps_to_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An ANCESTOR of [paths].outputs is a regular file, so mkdir(parents=True) raises OSError.
    # Pre-flight passes (it only checks the final component), so this exercises run's own guard:
    # the failure must map to EXIT_USAGE before any run, never an uncaught traceback.
    workspace, prompts, _outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    afile = tmp_path / 'afile'
    afile.write_text('i am a file, not a directory')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, afile / 'sub' / 'out'))
    monkeypatch.chdir(workspace)

    called: list[object] = []
    monkeypatch.setattr('convoy.interface.run_service.run_series', lambda *a, **k: called.append(1))

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'Traceback' not in result.output
    assert called == []  # aborted before the run


# --- reporter selection -------------------------------------------------------------------


def test_select_reporter_quiet_is_null() -> None:
    assert isinstance(cli._select_reporter(quiet=True), NullReporter)


def test_select_reporter_default_narrates_to_stderr() -> None:
    assert isinstance(cli._select_reporter(quiet=False), StderrReporter)


# --- init (scaffold) end-to-end -----------------------------------------------------------


def test_init_then_validate_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / 'proj'
    assert runner.invoke(cli.app, ['init', str(root)]).exit_code == EXIT_OK
    # The scaffolded series must validate clean from its scored workspace.
    monkeypatch.chdir(root / 'workspace')
    validated = runner.invoke(cli.app, ['validate', str(root / 'series.toml')])
    assert validated.exit_code == EXIT_OK
    assert 'ok' in validated.output


def test_init_refuses_to_clobber_with_usage_exit(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    assert runner.invoke(cli.app, ['init', str(root)]).exit_code == EXIT_OK
    assert runner.invoke(cli.app, ['init', str(root)]).exit_code == EXIT_USAGE


# --- config isolation wiring --------------------------------------------------------------


@pytest.mark.parametrize(
    ('env', 'flag', 'expected'),
    [
        ({}, False, False),
        ({}, True, True),
        ({'CONVOY_NO_CONFIG_ISOLATION': '1'}, False, True),
        ({'CONVOY_NO_CONFIG_ISOLATION': 'true'}, False, True),
        ({'CONVOY_NO_CONFIG_ISOLATION': 'on'}, False, True),
        ({'CONVOY_NO_CONFIG_ISOLATION': 'no'}, False, False),
        ({'CONVOY_NO_CONFIG_ISOLATION': ''}, False, False),
    ],
)
def test_isolation_disabled_table(env: dict[str, str], flag: bool, expected: bool) -> None:
    assert cli._isolation_disabled(env, flag) is expected


def _valid_run_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A chdir'd workspace + a clean series file, ready for a monkeypatched `run`."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)
    return series_file


def test_run_uses_isolated_config_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        captured['spawn'] = k['spawn']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake)

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_OK
    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is not None  # a credential-only isolated dir was passed


def test_run_flag_opts_out_of_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        captured['spawn'] = k['spawn']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake)

    result = runner.invoke(cli.app, ['run', '--no-config-isolation', str(series_file)])
    assert result.exit_code == EXIT_OK
    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is None  # inherits the operator config


def test_run_env_opts_out_of_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    monkeypatch.setenv('CONVOY_NO_CONFIG_ISOLATION', '1')
    captured: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        captured['spawn'] = k['spawn']
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake)

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_OK
    spawn = captured['spawn']
    assert isinstance(spawn, HeadlessSpawn)
    assert spawn._config_dir is None


def test_isolated_config_is_cleaned_up_even_when_run_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    captured: dict[str, object] = {}

    def _boom(*_a: object, **k: object) -> RunOutcome:
        spawn = k['spawn']
        assert isinstance(spawn, HeadlessSpawn)
        captured['config_dir'] = spawn._config_dir
        raise GovernanceError('boom at runtime')

    monkeypatch.setattr('convoy.interface.run_service.run_series', _boom)

    result = runner.invoke(cli.app, ['run', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    config_dir = captured['config_dir']
    assert isinstance(config_dir, Path)
    assert not config_dir.exists()  # the temp isolated dir was removed on exit


# --- --workspace --------------------------------------------------------------------------
#
# Before this option the workspace was implicitly the process cwd, which is not discoverable
# from `--help` and bit four separate campaigns. The default is unchanged; the flag makes the
# coupling explicit and lets validate/run target a tree the shell is not sitting in.


def test_validate_defaults_the_workspace_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --workspace behaves exactly as before the option existed."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK


def test_validate_accepts_an_explicit_workspace_from_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check that keys on the workspace (outputs out-of-tree) follows --workspace, not cwd."""
    workspace, prompts, _ = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    # outputs lives INSIDE the explicit workspace, which is the one thing preflight rejects.
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, workspace / 'out'))
    # Sit somewhere else entirely, so a cwd-based workspace would NOT see the violation.
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    # Without the flag the cwd is the workspace and outputs is out-of-tree => clean.
    assert runner.invoke(cli.app, ['validate', str(series_file)]).exit_code == EXIT_OK
    # With it, the real workspace is probed and the violation surfaces.
    result = runner.invoke(cli.app, ['validate', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_USAGE
    assert 'inside the scored workspace' in result.output


def test_workspace_short_flag_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])
    assert result.exit_code == EXIT_OK


def test_a_missing_workspace_is_a_usage_error_not_a_confusing_later_failure(
    tmp_path: Path,
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))

    result = runner.invoke(
        cli.app, ['validate', str(series_file), '--workspace', str(tmp_path / 'nope')]
    )
    assert result.exit_code == EXIT_USAGE
    assert 'not an existing directory' in result.output


def test_a_file_as_workspace_is_rejected(tmp_path: Path) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))

    result = runner.invoke(cli.app, ['validate', str(series_file), '--workspace', str(series_file)])
    assert result.exit_code == EXIT_USAGE
    assert 'not an existing directory' in result.output


def test_run_passes_the_explicit_workspace_through_to_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run --workspace` must reach run_series, not just pass pre-flight.

    The engine takes the workspace as its second positional argument; asserting on the
    recorded call is what proves the flag is threaded rather than merely accepted.
    """
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    seen: list[Path] = []

    def _fake_run_series(_series: object, ws: Path, **_k: object) -> RunOutcome:
        seen.append(ws)
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake_run_series)

    result = runner.invoke(cli.app, ['run', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert seen == [workspace]
    assert seen != [elsewhere]  # the cwd, which is what it would have been before


def test_run_threads_resume_through_to_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    seen: dict[str, object] = {}

    def _fake(*_a: object, **k: object) -> RunOutcome:
        seen.update(k)
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(cli, 'run_series_headless', _fake)

    assert runner.invoke(cli.app, ['run', str(series_file), '--resume']).exit_code == EXIT_OK
    assert seen['resume'] is True
    assert seen['fresh'] is False

    seen.clear()
    assert runner.invoke(cli.app, ['run', str(series_file)]).exit_code == EXIT_OK
    assert seen['resume'] is False


def test_run_without_the_flag_still_uses_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    seen: list[Path] = []

    def _fake_run_series(_series: object, ws: Path, **_k: object) -> RunOutcome:
        seen.append(ws)
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr('convoy.interface.run_service.run_series', _fake_run_series)

    assert runner.invoke(cli.app, ['run', str(series_file)]).exit_code == EXIT_OK
    assert seen == [Path.cwd()]


def test_run_on_a_dirty_tree_exits_usage_and_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run stages with `git add -A`, so a stray file would ride into the first PR's commit."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    (workspace / 'private-notes.json').write_text('{}\n', encoding='utf-8')
    ran: list[object] = []
    monkeypatch.setattr('convoy.interface.run_service.run_series', lambda *a, **k: ran.append(1))

    result = runner.invoke(cli.app, ['run', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert 'private-notes.json' in result.output
    assert ran == []


# --- clean --------------------------------------------------------------------------------
#
# The recovery path after a halted or killed run. Exercised against a REAL git repo: the
# whole value of the verb is what it does to a dirty tree, which a mocked Git cannot show.


def _repo_with_series(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A git repo on `base` with a committed seed, plus a series naming pr-1/integration."""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / 'pr1.md').write_text('do it')
    outputs = tmp_path / 'outputs'

    def _git(*args: str) -> None:
        subprocess.run(['git', *args], cwd=workspace, check=True, capture_output=True, text=True)

    _git('init', '-b', 'base')
    _git('config', 'user.email', 'test@example.com')
    _git('config', 'user.name', 'Test')
    (workspace / 'README.md').write_text('seed\n')
    _git('add', '-A')
    _git('commit', '-m', 'seed')

    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    return workspace, series_file, prompts


def test_clean_dry_run_changes_nothing(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    (workspace / 'README.md').write_text('modified\n')
    (workspace / 'debris.txt').write_text('left by a killed run\n')

    result = runner.invoke(
        cli.app, ['clean', str(series_file), '--workspace', str(workspace), '--dry-run']
    )
    assert result.exit_code == EXIT_OK
    assert 'would clean' in result.output
    assert 'debris.txt' in result.output
    # Nothing was actually touched.
    assert (workspace / 'debris.txt').exists()
    assert (workspace / 'README.md').read_text() == 'modified\n'


def test_clean_discards_tracked_changes_and_untracked_debris(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    (workspace / 'README.md').write_text('modified\n')
    (workspace / 'debris.txt').write_text('left by a killed run\n')
    (workspace / 'subdir').mkdir()
    (workspace / 'subdir' / 'more.txt').write_text('nested debris\n')

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert (workspace / 'README.md').read_text() == 'seed\n'
    assert not (workspace / 'debris.txt').exists()
    assert not (workspace / 'subdir').exists()


def test_clean_deletes_the_series_branches_and_returns_to_base(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    git = Git(workspace)
    git.checkout('integration', create=True)
    git.checkout('pr-1', create=True)
    assert git.current_branch() == 'pr-1'

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert git.current_branch() == 'base'
    assert not git.branch_exists('integration')
    assert not git.branch_exists('pr-1')


def test_clean_removes_a_stale_run_lock(tmp_path: Path) -> None:
    """The case --fresh cannot serve: --fresh acquires the lock before it resets anything."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    stale = lock_path(workspace)
    stale.write_text('99999')
    assert stale.exists()

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert not stale.exists()
    assert 'removed the run lock' in result.output


def test_clean_closes_the_killed_runs_ledger_entry(tmp_path: Path) -> None:
    """Clearing the lock is the last moment the abandonment is establishable — so record it.

    A pid is reusable once its process is gone, so a live check asked tomorrow cannot answer
    for a run that died today. Without the line the entry reads ``running`` for ever.
    """
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    lock_path(workspace).write_text('99999')

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert 'recorded run r1 as abandoned' in result.output

    written = [json.loads(line) for line in (outputs / 'spawns.jsonl').read_text().splitlines()]
    assert written[-1]['event'] == 'run_abandoned'
    assert written[-1]['run_id'] == 'r1'
    assert written[-1]['reason']
    # Append-only: nothing before it moved.
    assert [entry['event'] for entry in written[:-1]] == ['run_start', 'spawn_complete']


def test_a_run_closed_by_clean_reads_finished_and_abandoned(tmp_path: Path) -> None:
    """The whole point of the line: status stops answering ``running`` for a dead run."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    lock_path(workspace).write_text('99999')
    runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    payload = json.loads(result.stdout.strip())

    assert payload['state'] == 'finished'
    assert payload['outcome'] == 'abandoned'
    assert payload['integrated'] is False
    assert payload['ok'] is False
    # Same exit code an infrastructure halt carries: outside the work, and re-runnable.
    assert payload['exit_code'] == EXIT_INFRASTRUCTURE
    assert payload['convoy_version'] == __version__


def test_clean_records_nothing_when_the_latest_run_already_finished(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _ledger(
        outputs,
        [
            {'schema_version': 1, 'event': 'run_start', 'run_id': 'r1', 'series_id': 'cli-test'},
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': 'r1',
                'outcome': 'completed',
                'integrated': True,
                'halt': None,
            },
        ],
    )
    lock_path(workspace).write_text('99999')

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert 'abandoned' not in result.output

    events = [
        json.loads(line)['event'] for line in (outputs / 'spawns.jsonl').read_text().splitlines()
    ]
    assert events == ['run_start', 'run_complete']


def test_clean_dry_run_names_the_abandonment_and_writes_nothing(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    before = (outputs / 'spawns.jsonl').read_text()
    lock_path(workspace).write_text('99999')

    result = runner.invoke(
        cli.app, ['clean', str(series_file), '--workspace', str(workspace), '--dry-run']
    )
    assert result.exit_code == EXIT_OK
    assert 'record run r1 as abandoned' in result.output
    assert (outputs / 'spawns.jsonl').read_text() == before


def test_clean_without_a_stale_lock_leaves_the_ledger_alone(tmp_path: Path) -> None:
    """The lock is what identifies this workspace as the one a killed run left behind."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    before = (outputs / 'spawns.jsonl').read_text()

    runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])

    assert (outputs / 'spawns.jsonl').read_text() == before


def test_clean_is_idempotent_on_an_already_clean_workspace(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)

    first = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    second = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert first.exit_code == EXIT_OK
    assert second.exit_code == EXIT_OK
    assert Git(workspace).current_branch() == 'base'


def test_clean_dry_run_on_a_clean_workspace_says_so(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    result = runner.invoke(
        cli.app, ['clean', str(series_file), '--workspace', str(workspace), '--dry-run']
    )
    assert result.exit_code == EXIT_OK
    assert 'already clean' in result.output


def test_clean_keeps_ignored_files(tmp_path: Path) -> None:
    """No -x: a local venv or editor state must survive the recovery."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    (workspace / '.gitignore').write_text('keepme/\n')
    subprocess.run(['git', 'add', '-A'], cwd=workspace, check=True, capture_output=True, text=True)
    subprocess.run(
        ['git', 'commit', '-m', 'ignore'], cwd=workspace, check=True, capture_output=True, text=True
    )
    (workspace / 'keepme').mkdir()
    (workspace / 'keepme' / 'venv.txt').write_text('expensive to rebuild\n')

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert (workspace / 'keepme' / 'venv.txt').exists()


def test_clean_on_a_non_repo_is_a_usage_error(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    not_a_repo = tmp_path / 'plain'
    not_a_repo.mkdir()
    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(not_a_repo)])
    assert result.exit_code == EXIT_USAGE


def test_unlock_removes_a_stale_run_lock(tmp_path: Path) -> None:
    """The surgical half `dead` should recommend: releases the workspace, touches nothing else."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    stale = lock_path(workspace)
    stale.write_text('99999')

    result = runner.invoke(cli.app, ['unlock', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert not stale.exists()
    assert 'removed the run lock' in result.output


def test_unlock_leaves_the_tree_and_branches_untouched(tmp_path: Path) -> None:
    """Unlike `clean`, this is not the destructive path -- --resume needs what it leaves."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    git = Git(workspace)
    git.checkout('integration', create=True)
    git.checkout('pr-1', create=True)
    (workspace / 'debris.txt').write_text('left by a killed run\n')
    lock_path(workspace).write_text('99999')

    result = runner.invoke(cli.app, ['unlock', str(series_file), '--workspace', str(workspace)])

    assert result.exit_code == EXIT_OK
    assert git.current_branch() == 'pr-1'
    assert git.branch_exists('integration')
    assert git.branch_exists('pr-1')
    assert (workspace / 'debris.txt').exists()


def test_unlock_closes_the_killed_runs_ledger_entry(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    lock_path(workspace).write_text('99999')

    result = runner.invoke(cli.app, ['unlock', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert 'recorded run r1 as abandoned' in result.output

    written = [json.loads(line) for line in (outputs / 'spawns.jsonl').read_text().splitlines()]
    assert written[-1]['event'] == 'run_abandoned'
    assert written[-1]['run_id'] == 'r1'
    assert 'unlock' in written[-1]['reason']


def test_unlock_without_a_stale_lock_says_so_and_writes_nothing(tmp_path: Path) -> None:
    workspace, series_file, _ = _repo_with_series(tmp_path)
    outputs = tmp_path / 'outputs'
    _unfinished_ledger(outputs)
    before = (outputs / 'spawns.jsonl').read_text()

    result = runner.invoke(cli.app, ['unlock', str(series_file), '--workspace', str(workspace)])

    assert result.exit_code == EXIT_OK
    assert 'no run lock' in result.output
    assert (outputs / 'spawns.jsonl').read_text() == before


def test_unlock_refuses_while_the_lock_owner_is_alive(tmp_path: Path) -> None:
    """`unlock` says `stale`; unlike `clean`, it must not act on a lock that is not.

    A live owner means a run is still going. Removing its lock anyway opens the
    workspace to a second `convoy run` -- two agents racing one tree, exactly the
    invariant the lock exists to enforce -- and stamps a run in progress as abandoned.
    """
    workspace, series_file, _ = _repo_with_series(tmp_path)
    lock_path(workspace).write_text(str(os.getpid()))

    result = runner.invoke(cli.app, ['unlock', str(series_file), '--workspace', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert lock_path(workspace).exists()  # untouched
    assert str(os.getpid()) in result.output
    assert '--force' in result.output


def test_unlock_force_overrides_a_live_owner(tmp_path: Path) -> None:
    """The operator's explicit override, for a reused pid or a probe the operator
    trusts less than their own knowledge of the workspace."""
    workspace, series_file, _ = _repo_with_series(tmp_path)
    lock_path(workspace).write_text(str(os.getpid()))

    result = runner.invoke(
        cli.app, ['unlock', str(series_file), '--workspace', str(workspace), '--force']
    )

    assert result.exit_code == EXIT_OK
    assert not lock_path(workspace).exists()


def test_clean_takes_no_lock_and_runs_no_seat_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is the recovery path: it must not spend money or contend for the lock."""
    workspace, series_file, _ = _repo_with_series(tmp_path)

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError('clean must not probe the seat')

    monkeypatch.setattr('convoy.interface.seat_probe.seat_problem', _boom)
    # A lock held by a "live" run must not stop recovery, and must be cleared by it.
    lock_path(workspace).write_text('12345')

    result = runner.invoke(cli.app, ['clean', str(series_file), '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK
    assert not lock_path(workspace).exists()


# --- run --json ---------------------------------------------------------------------------
#
# The contract is narrow and worth pinning exactly: stdout carries ONE JSON object and
# nothing else, on every path, and only when asked. A measurement harness parses stdout;
# anything else there breaks it, and prose-on-failure forces it to special-case the case it
# most needs to classify.


def _stdout_json(result: object) -> dict[str, object]:
    """Parse the CliRunner result's stdout as a single JSON object."""
    payload = json.loads(result.stdout.strip())  # type: ignore[attr-defined]
    assert isinstance(payload, dict)
    return payload


def _fake_completed(monkeypatch: pytest.MonkeyPatch, outputs: Path) -> None:
    """Stub the engine so it writes a small real ledger and reports completed."""

    def _fake(_series: object, _ws: object, **k: object) -> RunOutcome:
        outputs.mkdir(parents=True, exist_ok=True)
        run_id = k['run_id']
        lines = [
            {'schema_version': 1, 'event': 'run_start', 'run_id': run_id, 'series_id': 'cli-test'},
            {
                'schema_version': 1,
                'event': 'spawn_complete',
                'run_id': run_id,
                'pr_id': 'pr-1',
                'role': 'implementation',
                'exit_code': 0,
                'input_tokens': 10,
                'output_tokens': 2,
                'num_turns': 3,
                'duration_s': 1.5,
                'cost_usd': 0.25,
                'effective_model': 'claude-haiku-5-5',
            },
        ]
        (outputs / 'spawns.jsonl').write_text(
            '\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8'
        )
        return RunOutcome('completed', True, EXIT_OK)

    monkeypatch.setattr(cli, 'run_series_headless', _fake)


def test_stdout_is_empty_without_the_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default is unchanged: a caller reading only the exit code sees nothing on stdout."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)
    _fake_completed(monkeypatch, outputs)

    result = runner.invoke(cli.app, ['run', str(series_file), '--quiet'])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == ''


def test_json_emits_the_run_envelope_on_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)
    _fake_completed(monkeypatch, outputs)

    result = runner.invoke(cli.app, ['run', str(series_file), '--json', '--quiet'])
    assert result.exit_code == EXIT_OK

    payload = _stdout_json(result)
    assert payload['ok'] is True
    assert payload['outcome'] == 'completed'
    assert payload['exit_code'] == EXIT_OK
    assert payload['series_id'] == 'cli-test'
    # The folded economy the harness came for -- not the raw ledger.
    assert payload['economy']['total_cost_usd'] == 0.25
    assert payload['economy']['spawn_count'] == 1
    assert payload['economy']['num_turns'] == 3
    # The full trace is referenced, never inlined.
    assert payload['telemetry_path'].endswith('spawns.jsonl')
    assert [pr['pr_id'] for pr in payload['prs']] == ['pr-1']
    assert payload['prs'][0]['effective_model'] == 'claude-haiku-5-5'
    # Reconstructible from its own artefact -- the gate envelope's existing pattern.
    assert payload['convoy_version'] == __version__


def test_json_failure_is_the_same_shape_the_mcp_tool_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A could-not-start run must still be ONE parseable object, not prose."""
    workspace, prompts, outputs = _layout(tmp_path)
    # No pr1.md -> a prompt pre-flight problem.
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['run', str(series_file), '--json'])
    assert result.exit_code == EXIT_USAGE

    payload = _stdout_json(result)
    assert payload['ok'] is False
    assert payload['outcome'] == 'usage'
    assert any(problem['kind'] == 'prompt' for problem in payload['problems'])


def test_json_failure_carries_the_error_kind_taxonomy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """error_kind comes from the shared module, so the two surfaces cannot drift."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)

    def _boom(*_a: object, **_k: object) -> RunOutcome:
        raise GitError('checkout failed')

    monkeypatch.setattr(cli, 'run_series_headless', _boom)

    result = runner.invoke(cli.app, ['run', str(series_file), '--json'])
    assert result.exit_code == EXIT_USAGE

    payload = _stdout_json(result)
    assert payload['ok'] is False
    assert payload['error_kind'] == 'git'
    assert 'checkout failed' in payload['error']


def test_the_json_envelope_matches_the_mcp_tools_for_the_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both surfaces fold one ledger through one function, so the totals cannot disagree.

    This is the reason summarize_run was lifted out of the MCP server rather than copied.
    """
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)
    _fake_completed(monkeypatch, outputs)

    result = runner.invoke(cli.app, ['run', str(series_file), '--json', '--quiet'])
    from_cli = _stdout_json(result)

    from_module = summarize_run(
        outputs / 'spawns.jsonl',
        run_id=from_cli['run_id'],
        series_id='cli-test',
        outcome=RunOutcome('completed', True, EXIT_OK),
    )
    assert from_cli == from_module


# --- convoy status ------------------------------------------------------------------------
#
# Reads the ledger only, so it reports on a run this process never started -- which is the
# point: the supported long-run pattern is `convoy run` in a background shell, and until
# now nothing could ask that run how it was doing.


def _ledger(outputs: Path, lines: list[dict[str, object]]) -> None:
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / 'spawns.jsonl').write_text(
        '\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8'
    )


def _spawn_line(run_id: str, pr_id: str, cost: float) -> dict[str, object]:
    return {
        'schema_version': 1,
        'event': 'spawn_complete',
        'run_id': run_id,
        'pr_id': pr_id,
        'role': 'implementation',
        'exit_code': 0,
        'input_tokens': 10,
        'output_tokens': 2,
        'num_turns': 4,
        'duration_s': 1.0,
        'cost_usd': cost,
        'effective_model': 'claude-haiku-5-5',
        'classification': 'ok',
    }


def _status_series(tmp_path: Path) -> tuple[Path, Path]:
    """A series file plus its outputs dir."""
    _, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    return series_file, outputs


def test_status_reports_a_run_still_in_progress(tmp_path: Path) -> None:
    """No run_complete line yet: terminal fields are null, the economy is a running total."""
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            {'schema_version': 1, 'event': 'run_start', 'run_id': 'r1', 'series_id': 'cli-test'},
            _spawn_line('r1', 'pr-1', 0.4),
        ],
    )

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    assert result.exit_code == EXIT_OK

    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'running'
    assert payload['outcome'] is None
    assert payload['exit_code'] is None
    assert payload['integrated'] is None
    assert payload['ok'] is False
    # The partial total is the useful thing to watch while it runs.
    assert payload['economy']['total_cost_usd'] == 0.4
    assert payload['economy']['spawn_count'] == 1


def test_status_reports_a_finished_run_with_its_halt(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            {'schema_version': 1, 'event': 'run_start', 'run_id': 'r1', 'series_id': 'cli-test'},
            _spawn_line('r1', 'pr-1', 1.5),
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': 'r1',
                'outcome': 'budget',
                'integrated': False,
                'halt': {
                    'pr_id': 'pr-1',
                    'phase': 'core',
                    'role': 'implementation',
                    'spend_usd': 1.5,
                    'cap_usd': 1.0,
                },
            },
        ],
    )

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    assert result.exit_code == EXIT_OK

    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'finished'
    assert payload['outcome'] == 'budget'
    # Rebuilt from the outcome by the published mapping -- no live RunOutcome existed.
    assert payload['exit_code'] == EXIT_BUDGET
    assert payload['integrated'] is False
    assert payload['halt']['cap_usd'] == 1.0


def test_status_exit_code_does_not_adopt_the_runs_verdict(tmp_path: Path) -> None:
    """Reporting a blocked run is a successful report, not a blocked status command."""
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': 'r1',
                'outcome': 'blocked',
                'integrated': False,
                'halt': {
                    'pr_id': 'pr-1',
                    'phase': 'core',
                    'role': 'gate',
                    'spend_usd': None,
                    'cap_usd': None,
                },
            }
        ],
    )
    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    assert result.exit_code == EXIT_OK
    assert json.loads(result.stdout.strip())['outcome'] == 'blocked'


def test_status_defaults_to_the_most_recent_run(tmp_path: Path) -> None:
    """Run ids sort lexicographically by start time, which is what makes 'latest' answerable."""
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            _spawn_line('20260101T000000Z-aa', 'pr-1', 0.1),
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': '20260101T000000Z-aa',
                'outcome': 'completed',
                'integrated': True,
                'halt': None,
            },
            _spawn_line('20260725T120000Z-bb', 'pr-1', 0.9),
        ],
    )

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    payload = json.loads(result.stdout.strip())
    assert payload['run_id'] == '20260725T120000Z-bb'
    assert payload['state'] == 'running'
    # The older run's economy must not leak into the newer run's totals.
    assert payload['economy']['total_cost_usd'] == 0.9


def test_status_can_target_an_older_run_explicitly(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            _spawn_line('20260101T000000Z-aa', 'pr-1', 0.1),
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': '20260101T000000Z-aa',
                'outcome': 'completed',
                'integrated': True,
                'halt': None,
            },
            _spawn_line('20260725T120000Z-bb', 'pr-1', 0.9),
        ],
    )

    result = runner.invoke(
        cli.app, ['status', str(series_file), '--run-id', '20260101T000000Z-aa', '--json']
    )
    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'finished'
    assert payload['ok'] is True
    assert payload['economy']['total_cost_usd'] == 0.1


def test_status_on_an_empty_ledger_is_unknown_not_an_error(tmp_path: Path) -> None:
    """A run that has not written its first line yet is a legitimate state to observe."""
    series_file, _ = _status_series(tmp_path)

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])
    assert result.exit_code == EXIT_OK

    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'unknown'
    assert payload['ok'] is False
    assert 'no run recorded' in payload['message']
    assert payload['convoy_version'] == __version__


def test_status_human_output_names_the_halt(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            _spawn_line('r1', 'pr-1', 1.5),
            {
                'schema_version': 1,
                'event': 'run_complete',
                'run_id': 'r1',
                'outcome': 'budget',
                'integrated': False,
                'halt': {
                    'pr_id': 'pr-1',
                    'phase': 'core',
                    'role': 'implementation',
                    'spend_usd': 1.5,
                    'cap_usd': 1.0,
                },
            },
        ],
    )

    result = runner.invoke(cli.app, ['status', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert 'finished' in result.output
    assert 'halted at pr-1' in result.output
    assert '$1.50 of $1.00' in result.output


# --- --run-id -----------------------------------------------------------------------------
#
# A caller that must know the run id before the run starts (a detached launch returning a
# handle) pins it. The ledger is append-only across runs and every fold selects by run_id,
# so reusing one is refused rather than silently folding two runs into one summary.


def test_run_id_is_pinned_when_given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        'convoy.interface.run_service.run_series',
        lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK),
    )

    result = runner.invoke(cli.app, ['run', str(series_file), '--run-id', 'pinned-1', '--json'])

    assert result.exit_code == EXIT_OK
    assert json.loads(result.stdout.strip())['run_id'] == 'pinned-1'


def test_run_id_is_minted_when_omitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    series_file = _valid_run_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        'convoy.interface.run_service.run_series',
        lambda *_a, **_k: RunOutcome('completed', True, EXIT_OK),
    )

    result = runner.invoke(cli.app, ['run', str(series_file), '--json'])

    # The minted shape: a UTC stamp plus a random suffix, which is what makes ids sortable.
    assert re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{8}', json.loads(result.stdout.strip())['run_id'])


def test_a_reused_run_id_is_refused_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Folding two runs under one id sums their economies -- undetectable downstream."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs))
    monkeypatch.chdir(workspace)
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / 'spawns.jsonl').write_text(
        json.dumps({'schema_version': 1, 'event': 'run_start', 'run_id': 'taken', 'series_id': 'x'})
        + '\n',
        encoding='utf-8',
    )

    called: list[object] = []
    monkeypatch.setattr(
        'convoy.interface.run_service.run_series', lambda *_a, **_k: called.append(1)
    )

    result = runner.invoke(cli.app, ['run', str(series_file), '--run-id', 'taken', '--json'])

    assert result.exit_code == EXIT_USAGE
    assert called == []
    payload = json.loads(result.stdout.strip())
    assert payload['outcome'] == 'usage'
    assert [p['kind'] for p in payload['problems']] == ['run_id']


# --- status of a run whose driver is gone --------------------------------------------------
#
# The ledger records only completions, so "running" was derived from the absence of a
# terminal line -- exactly what a killed driver leaves behind. The lock has always named its
# owner; reading it back is what separates the two.


def _dead_pid() -> int:
    """A pid that named a real process and no longer does."""
    child = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.DEVNULL)
    pid = child.pid
    child.wait()
    return pid


def _locked_workspace(tmp_path: Path, pid: int) -> Path:
    """A workspace holding a run lock owned by ``pid``."""
    workspace = tmp_path / 'ws'
    (workspace / '.git').mkdir(parents=True, exist_ok=True)
    lock_path(workspace).write_text(str(pid), encoding='utf-8')
    return workspace


def _unfinished_ledger(outputs: Path) -> None:
    _ledger(
        outputs,
        [
            {'schema_version': 1, 'event': 'run_start', 'run_id': 'r1', 'series_id': 'cli-test'},
            _spawn_line('r1', 'pr-1', 0.4),
        ],
    )


def test_status_reports_dead_when_the_lock_owner_is_gone(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _unfinished_ledger(outputs)
    workspace = _locked_workspace(tmp_path, _dead_pid())

    result = runner.invoke(cli.app, ['status', str(series_file), '-w', str(workspace), '--json'])
    assert result.exit_code == EXIT_OK

    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'dead'
    # The terminal fields stay null -- dead is not an outcome, it is the absence of one.
    assert payload['outcome'] is None
    assert payload['ok'] is False
    # The economy is final rather than partial, and the message says how to recover.
    assert payload['economy']['total_cost_usd'] == 0.4
    assert 'resume' in payload['message']


def test_status_stays_running_while_the_lock_owner_lives(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _unfinished_ledger(outputs)
    workspace = _locked_workspace(tmp_path, os.getpid())

    result = runner.invoke(cli.app, ['status', str(series_file), '-w', str(workspace), '--json'])

    assert json.loads(result.stdout.strip())['state'] == 'running'


def test_status_stays_running_when_no_lock_is_there_to_read(tmp_path: Path) -> None:
    """Asking from a directory that holds no lock is the commonest way to be wrong.

    A false ``dead`` sends an operator to restart a run that is still spending, so the
    claim is made only on positive evidence: a lock naming a process that is gone.
    """
    series_file, outputs = _status_series(tmp_path)
    _unfinished_ledger(outputs)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()

    result = runner.invoke(cli.app, ['status', str(series_file), '-w', str(elsewhere), '--json'])

    assert json.loads(result.stdout.strip())['state'] == 'running'


def test_status_human_output_says_how_to_recover_a_dead_run(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _unfinished_ledger(outputs)
    workspace = _locked_workspace(tmp_path, _dead_pid())

    result = runner.invoke(cli.app, ['status', str(series_file), '-w', str(workspace)])

    assert 'dead' in result.stdout
    # Not `convoy clean`: that message would recommend the command that deletes the
    # integration and PR branches `--resume` needs. `unlock` releases the workspace
    # without touching either.
    assert 'convoy unlock' in result.stdout
    assert 'convoy clean' not in result.stdout
    # The killed spawn's uncommitted debris would make --resume refuse, so the message
    # names the cleanup that clears it without touching a branch.
    assert TREE_ONLY_CLEANUP in result.stdout


# --- status of a detached run that never reached the ledger -------------------------------
#
# A detached run can die before writing its first ledger line (a busy workspace, an expired
# seat, a git failure). Reporting that as `running` forever would be the worst answer
# available, so status consults the envelope the child wrote under --json.


def _detached_envelope(outputs: Path, run_id: str, payload: dict[str, object]) -> None:
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / f'{run_id}.json').write_text(json.dumps(payload), encoding='utf-8')


def test_status_reports_a_detached_run_that_failed_to_start(tmp_path: Path) -> None:
    series_file, outputs = _status_series(tmp_path)
    _detached_envelope(
        outputs,
        'r1',
        {'ok': False, 'outcome': 'usage', 'series_id': 'cli-test', 'error_kind': 'busy'},
    )

    result = runner.invoke(cli.app, ['status', str(series_file), '--run-id', 'r1', '--json'])

    assert result.exit_code == EXIT_OK
    payload = json.loads(result.stdout.strip())
    # `finished` is filled in: the could-not-start shape predates `state`, and a run that
    # never started will not advance.
    assert payload['state'] == 'finished'
    assert payload['ok'] is False
    assert payload['error_kind'] == 'busy'


def test_status_prefers_the_ledger_over_the_detached_result_file(tmp_path: Path) -> None:
    """The ledger is the record of a run that actually got going; the file is the gap-filler."""
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            {'schema_version': 1, 'event': 'run_start', 'run_id': 'r1', 'series_id': 'cli-test'},
            _spawn_line('r1', 'pr-1', 0.7),
        ],
    )
    _detached_envelope(outputs, 'r1', {'ok': False, 'outcome': 'usage', 'error_kind': 'busy'})

    result = runner.invoke(cli.app, ['status', str(series_file), '--run-id', 'r1', '--json'])

    payload = json.loads(result.stdout.strip())
    assert payload['state'] == 'running'
    assert payload['economy']['total_cost_usd'] == 0.7
    assert 'error_kind' not in payload


def test_status_treats_a_half_written_result_file_as_absent(tmp_path: Path) -> None:
    """Caught mid-flush it does not parse, which means the child is evidently still going."""
    series_file, outputs = _status_series(tmp_path)
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / 'r1.json').write_text('{"ok": fal', encoding='utf-8')

    result = runner.invoke(cli.app, ['status', str(series_file), '--run-id', 'r1', '--json'])

    assert result.exit_code == EXIT_OK
    assert json.loads(result.stdout.strip())['state'] == 'running'


def test_status_reports_the_runs_advisories(tmp_path: Path) -> None:
    """A run this process never started still reports what its pre-flight said."""
    series_file, outputs = _status_series(tmp_path)
    _ledger(
        outputs,
        [
            {
                'schema_version': 1,
                'event': 'run_start',
                'run_id': 'r1',
                'series_id': 'cli-test',
                'advisories': [
                    {'kind': 'gate', 'where': "[[prs]] 'pr-1'", 'message': 'integrates unverified'}
                ],
            },
            _spawn_line('r1', 'pr-1', 0.2),
        ],
    )

    result = runner.invoke(cli.app, ['status', str(series_file), '--json'])

    assert result.exit_code == EXIT_OK
    payload = json.loads(result.stdout.strip())
    assert [a['kind'] for a in payload['advisories']] == ['gate']


def test_status_human_output_counts_external_writes(tmp_path: Path) -> None:
    """A spawn that pushed or opened a PR elsewhere is counted where the operator looks."""
    series_file, outputs = _status_series(tmp_path)
    push = {
        'kind': 'git_push',
        'command': 'git push origin x',
        'target': 'origin x',
        'failed': False,
    }
    _ledger(outputs, [{**_spawn_line('r1', 'pr-1', 0.2), 'external_writes': [push, push]}])

    result = runner.invoke(cli.app, ['status', str(series_file)])

    assert result.exit_code == EXIT_OK
    assert 'external writes 2' in result.output


def test_status_human_output_says_nothing_of_external_writes_when_there_are_none(
    tmp_path: Path,
) -> None:
    series_file, outputs = _status_series(tmp_path)
    _ledger(outputs, [{**_spawn_line('r1', 'pr-1', 0.2), 'external_writes': []}])

    result = runner.invoke(cli.app, ['status', str(series_file)])

    assert result.exit_code == EXIT_OK
    assert 'external write' not in result.output


# --- gate ---------------------------------------------------------------------------------


_GATE_OK = f'"{sys.executable}" -c "exit(0)"'
_GATE_RED = (
    f'"{sys.executable}" -c "import sys; sys.stderr.write(\'gate-red-marker\'); sys.exit(1)"'
)


def _gate_toml(*check_lines: str) -> str:
    checks = '\n\n'.join(check_lines)
    return f'[series]\nid = "cli-gate"\n\n{checks}\n'


def _gate_check(name: str, run: str, *, blocking: bool = True, phases: str = '') -> str:
    phase_line = f'\nphases = [{phases}]' if phases else ''
    run = run.replace('\\', '\\\\').replace('"', '\\"')
    return (
        f'[[checks]]\nname = "{name}"\nrun = "{run}"\n'
        f'blocking = {str(blocking).lower()}\nindependent = false{phase_line}'
    )


def test_gate_green_exits_ok(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_toml(_gate_check('ok', _GATE_OK)), encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_OK
    assert 'completed' in result.stdout


def test_gate_blocking_red_exits_blocked(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_toml(_gate_check('bad', _GATE_RED)), encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_BLOCKED
    assert 'blocked' in result.stdout


# ``convoy gate`` in a process of its own, its timeouts starting once the file is there, on a system
# whose kill can miss a process.
_GATE_WHOSE_TIMEOUTS_WAIT = """\
import sys
from pathlib import Path
import pytest
from clocks import start_timeouts_when, without_a_container
from survivors import wait_for_file
from convoy.interface.cli import main
ready = Path(sys.argv.pop(1))
without_a_container(pytest.MonkeyPatch())
start_timeouts_when(pytest.MonkeyPatch(), lambda: wait_for_file(ready))
main()
"""


def test_gate_process_ends_while_a_survivor_holds_a_checks_output(tmp_path: Path) -> None:
    """The verdict is out and the process is gone, with the abandoned readers still blocked."""
    orphaned = tmp_path / 'orphaned'
    series_file = tmp_path / 'gate.toml'
    stderr = tmp_path / 'stderr'
    with surviving_process(tmp_path) as survivor, stderr.open('wb') as stderr_file:
        series_file.write_text(
            _gate_toml(_gate_check('stuck', survivor.hangs), _gate_check('next', _GATE_OK))
            + '\n[governance]\ntimeout_seconds = 1\n',
            encoding='utf-8',
        )
        gate = subprocess.Popen(
            [sys.executable, '-c', _GATE_WHOSE_TIMEOUTS_WAIT, str(orphaned)]
            + ['gate', str(series_file), '--workspace', str(tmp_path), '--json'],
            env={**os.environ, 'PYTHONPATH': str(Path(__file__).parent)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )
        try:
            survivor.wait_until_orphaned(gate)
            orphaned.touch()
            stdout, _ = gate.communicate(timeout=HANG_GUARD_SECONDS)
        except (AssertionError, subprocess.TimeoutExpired) as exc:
            pytest.fail(f'{exc}; its stderr:\n{stderr.read_text(encoding="utf-8")}')
        finally:
            gate.kill()
        assert survivor.answers(), 'the gate ended only once the survivor was gone'

    assert gate.returncode == EXIT_BLOCKED, stderr.read_text(encoding='utf-8')
    stuck, _ = json.loads(stdout)['checks']
    assert stuck['timed_out'] is True
    assert stuck['detail'].startswith('timed out after 1s')
    assert 'survived' in stuck['detail']
    assert PRINTED in stuck['output_tail']


def test_gate_json_prints_exactly_one_object(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(_gate_check('ok', _GATE_OK), _gate_check('bad', _GATE_RED)),
        encoding='utf-8',
    )
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--json']
    )
    envelope = json.loads(result.stdout)
    assert envelope['outcome'] == 'blocked'
    assert envelope['series_id'] == 'cli-gate'
    assert [check['name'] for check in envelope['checks']] == ['ok', 'bad']
    assert envelope['exit_code'] == EXIT_BLOCKED
    assert result.exit_code == EXIT_BLOCKED


def test_gate_phase_narrows_selection(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(
            _gate_check('always', _GATE_OK),
            _gate_check('core-green', _GATE_OK, phases='"core"'),
            _gate_check('later-red', _GATE_RED, phases='"later"'),
        ),
        encoding='utf-8',
    )
    green = runner.invoke(
        cli.app,
        ['gate', str(series_file), '--workspace', str(tmp_path), '--phase', 'core', '--json'],
    )
    assert green.exit_code == EXIT_OK
    envelope = json.loads(green.stdout)
    assert [check['name'] for check in envelope['checks']] == ['always', 'core-green']
    # The envelope records the selection that was actually requested and ran.
    assert envelope['phases'] == ['core']
    assert envelope['counts'] == {'total': 3, 'selected': 2, 'passed': 2, 'failed': 0}
    red = runner.invoke(
        cli.app,
        ['gate', str(series_file), '--workspace', str(tmp_path), '--phase', 'later'],
    )
    assert red.exit_code == EXIT_BLOCKED


def test_gate_unknown_phase_tag_is_usage_not_a_narrowed_green(tmp_path: Path) -> None:
    """The typo'd tag must not silently drop to the unscoped checks and report green."""
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(
            _gate_check('always', _GATE_OK),
            _gate_check('scoped', _GATE_RED, phases='"core"'),
        ),
        encoding='utf-8',
    )
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--phase', 'cores']
    )
    assert result.exit_code == EXIT_USAGE
    assert "'cores'" in result.stderr


def _a_gate_with_a_check_per_phase(tmp_path: Path) -> Path:
    """``one`` blocks for phase ``a``, ``two`` for ``b``, and ``c`` has advice alone."""
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(
            _gate_check('one', _GATE_OK, phases='"a"'),
            _gate_check('two', _GATE_OK, phases='"b"'),
            _gate_check('advice', _GATE_OK, blocking=False, phases='"c"'),
        ),
        encoding='utf-8',
    )
    return series_file


def test_gate_runs_the_checks_of_two_phases_asked_together(tmp_path: Path) -> None:
    series_file = _a_gate_with_a_check_per_phase(tmp_path)

    result = runner.invoke(
        cli.app,
        [
            *('gate', str(series_file), '--workspace', str(tmp_path), '--json'),
            *('--phase', 'a', '--phase', 'b'),
        ],
    )

    assert result.exit_code == EXIT_OK
    envelope = json.loads(result.stdout)
    assert [check['name'] for check in envelope['checks']] == ['one', 'two']
    assert envelope['phases'] == ['a', 'b']


def test_gate_refuses_a_second_phase_that_no_blocking_check_covers(tmp_path: Path) -> None:
    series_file = _a_gate_with_a_check_per_phase(tmp_path)

    result = runner.invoke(
        cli.app,
        [
            *('gate', str(series_file), '--workspace', str(tmp_path)),
            *('--phase', 'a', '--phase', 'c'),
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "covers phase 'c'" in result.stderr


def test_gate_json_usage_paths_still_emit_one_object(tmp_path: Path) -> None:
    """Under --json the failure case is the one a machine consumer most needs to classify."""
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(_gate_check('scoped', _GATE_OK, phases='"core"')), encoding='utf-8'
    )
    result = runner.invoke(
        cli.app,
        ['gate', str(series_file), '--workspace', str(tmp_path), '--phase', 'nope', '--json'],
    )
    assert result.exit_code == EXIT_USAGE
    envelope = json.loads(result.stdout)
    assert envelope['outcome'] == 'usage'
    assert envelope['exit_code'] == EXIT_USAGE
    assert envelope['series_id'] == 'cli-gate'
    assert envelope['error_kind'] == 'spec'


def test_gate_advisory_only_selection_is_usage(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(_gate_check('advice', _GATE_OK, blocking=False)), encoding='utf-8'
    )
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_USAGE
    assert 'no blocking check' in result.stderr


def test_gate_missing_series_file_is_usage(tmp_path: Path) -> None:
    result = runner.invoke(
        cli.app, ['gate', str(tmp_path / 'absent.toml'), '--workspace', str(tmp_path)]
    )
    assert result.exit_code == EXIT_USAGE


def test_gate_non_utf8_series_file_is_usage_not_a_traceback(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_bytes('[series]\nid = "caf\xe9"\n'.encode('cp1252'))
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_USAGE


def test_gate_oserror_mid_gate_is_usage_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 1 is a blocking red; an infrastructure failure must not impersonate one."""
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_toml(_gate_check('ok', _GATE_OK)), encoding='utf-8')
    monkeypatch.setattr(
        cli, 'run_gate', lambda *a, **k: (_ for _ in ()).throw(OSError('mount vanished'))
    )
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--json']
    )
    assert result.exit_code == EXIT_USAGE
    assert json.loads(result.stdout)['error_kind'] == 'filesystem'


def test_gate_bad_spec_is_usage(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text('[series]\nid = "no-checks"\n', encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_USAGE


def test_gate_missing_workspace_is_usage(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_toml(_gate_check('ok', _GATE_OK)), encoding='utf-8')
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path / 'absent')]
    )
    assert result.exit_code == EXIT_USAGE


def test_gate_accepts_a_full_series_file(tmp_path: Path) -> None:
    """The same series.toml that drives `run` gates standalone, checks and all."""
    workspace, prompts, outputs = _layout(tmp_path)
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs), encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(workspace)])
    # The fixture's single check is `python -c pass`, green anywhere python resolves.
    assert result.exit_code == EXIT_OK


def test_gate_narrates_each_check_to_stderr(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(_gate_check('ok', _GATE_OK), _gate_check('bad', _GATE_RED)),
        encoding='utf-8',
    )
    result = runner.invoke(cli.app, ['gate', str(series_file), '--workspace', str(tmp_path)])
    assert 'ok' in result.stderr
    assert 'bad' in result.stderr
    assert 'gate-red-marker' in result.stderr


# --- gate: project spec discovery and --brief ---------------------------------------------


def _project_spec(root: Path, *check_lines: str) -> Path:
    (root / '.convoy').mkdir(parents=True, exist_ok=True)
    spec = root / '.convoy' / 'gate.toml'
    spec.write_text(_gate_toml(*check_lines), encoding='utf-8')
    return spec


def test_gate_without_a_series_argument_discovers_the_project_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    project = tmp_path / 'proj'
    _project_spec(project, _gate_check('ok', _GATE_OK))
    result = runner.invoke(cli.app, ['gate', '--workspace', str(project)])
    assert result.exit_code == EXIT_OK
    assert 'completed' in result.stdout


def test_gate_discovery_starts_from_the_workspace_not_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    project = tmp_path / 'proj'
    _project_spec(project, _gate_check('bad', _GATE_RED))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    result = runner.invoke(cli.app, ['gate', '--workspace', str(project)])
    assert result.exit_code == EXIT_BLOCKED


def test_gate_discovery_honours_claude_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_project_env: str
) -> None:
    project = tmp_path / 'proj'
    _project_spec(project, _gate_check('ok', _GATE_OK))
    monkeypatch.setenv(session_project_env, str(project))
    workspace = tmp_path / 'tree'
    workspace.mkdir()
    result = runner.invoke(cli.app, ['gate', '--workspace', str(workspace)])
    assert result.exit_code == EXIT_OK


def test_gate_without_a_spec_anywhere_is_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    empty = tmp_path / 'empty'
    empty.mkdir()
    result = runner.invoke(cli.app, ['gate', '--workspace', str(empty), '--json'])
    assert result.exit_code == EXIT_USAGE
    envelope = json.loads(result.stdout)
    assert envelope['outcome'] == 'usage'
    assert envelope['error_kind'] == 'spec'
    assert 'gate.toml' in envelope['error']


def test_gate_project_spec_expands_the_oracles_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    oracles = tmp_path / 'oracles'
    oracles.mkdir()
    (oracles / 'probe.py').write_text('raise SystemExit(0)', encoding='utf-8')
    monkeypatch.setenv('CONVOY_ORACLES', str(oracles))
    project = tmp_path / 'proj'
    run = f'"{sys.executable}" "${{CONVOY_ORACLES}}/probe.py"'
    _project_spec(project, _gate_check('probe', run))
    result = runner.invoke(cli.app, ['gate', '--workspace', str(project)])
    assert result.exit_code == EXIT_OK, result.stderr


# --- the project's held-out folder, by default --------------------------------------------


def _worktree_of_a_project_with_an_oracle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A linked worktree of ``proj``, whose committed gate runs a held-out file of that project."""
    home = tmp_path / 'home'
    monkeypatch.setenv('CONVOY_HOME', str(home))
    monkeypatch.delenv('CONVOY_ORACLES', raising=False)
    (home / 'oracles' / 'proj').mkdir(parents=True)
    (home / 'oracles' / 'proj' / 'probe.py').write_text('raise SystemExit(0)', encoding='utf-8')
    project, worktree = tmp_path / 'proj', tmp_path / 'agent'
    check = _gate_check('probe', f'"{sys.executable}" "${{CONVOY_ORACLES}}/probe.py"')
    asset = 'independent = true\nasset = "${CONVOY_ORACLES}/probe.py"'
    _project_spec(project, check.replace('independent = false', asset))
    who = ('-c', 'user.name=Test', '-c', 'user.email=test@example.com')
    for args in (
        ('init', '-q', '-b', 'main'),
        ('add', '-A'),
        ('commit', '-q', '-m', 'gate'),
        ('worktree', 'add', '-q', '-b', 'agent', str(worktree)),
    ):
        subprocess.run(['git', *who, *args], cwd=project, check=True, capture_output=True)
    return worktree


@pytest.mark.parametrize('spelled', ['absolute', '.convoy/gate.toml', 'gate.toml'])
def test_validate_in_a_worktree_looks_in_the_held_out_folder_the_gate_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    """The project's folder, not one named after the worktree, where nothing is held."""
    worktree = _worktree_of_a_project_with_an_oracle(tmp_path, monkeypatch)
    spec = worktree / '.convoy' / 'gate.toml'
    monkeypatch.chdir(spec.parent if spelled == 'gate.toml' else worktree)
    named = str(spec) if spelled == 'absolute' else spelled

    gated = runner.invoke(cli.app, ['gate', '-w', str(worktree)])
    assert (gated.exit_code, gated.stdout.strip()) == (EXIT_OK, 'completed')
    told = runner.invoke(cli.app, ['validate', named, '-w', str(worktree)])
    assert (told.exit_code, told.stdout.strip()) == (EXIT_OK, 'ok (gate-only)'), told.stderr


def test_validate_of_a_worktrees_own_spec_looks_in_its_own_held_out_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree_of_a_project_with_an_oracle(tmp_path, monkeypatch)
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8') + '# its own\n', encoding='utf-8')
    for args in (['gate'], ['validate', str(spec)]):
        result = runner.invoke(cli.app, [*args, '-w', str(worktree)])
        assert result.exit_code == EXIT_USAGE
        assert 'agent/probe.py' in result.stderr


@pytest.mark.parametrize('broken', ['no text', 'refused'])
def test_validate_says_that_the_trust_list_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """The list says which project a worktree belongs to; the gate stops at the same error."""
    trust = tmp_path / 'home' / 'hook-trust.toml'
    trust.parent.mkdir()
    trust.write_bytes(b'\xff\xfe' if broken == 'no text' else b'')
    monkeypatch.setenv('CONVOY_HOME', str(trust.parent))
    if broken == 'refused':
        open_regular = gate_service.open_regular

        def refuse(path: str, flags: int) -> int:
            if Path(path) == trust:
                raise PermissionError(errno.EACCES, 'Permission denied')
            return open_regular(path, flags)

        monkeypatch.setattr(gate_service, 'open_regular', refuse)
    spec = _project_spec(tmp_path / 'proj', _gate_check('ok', _GATE_OK))
    told = runner.invoke(cli.app, ['validate', str(spec)])
    assert (told.exit_code, told.stdout) == (EXIT_USAGE, '')
    assert f'the trust list {trust} cannot be read: ' in told.stderr
    assert ("'utf-8' codec" if broken == 'no text' else 'Permission denied') in told.stderr
    assert runner.invoke(cli.app, ['gate', '-w', str(tmp_path / 'proj')]).exit_code == EXIT_USAGE


# --- no home folder -----------------------------------------------------------------------


@pytest.fixture
def _no_home(monkeypatch: pytest.MonkeyPatch) -> None:
    def unknown() -> Path:
        raise RuntimeError('Could not determine home directory.')

    monkeypatch.delenv('CONVOY_HOME')
    monkeypatch.delenv('CONVOY_ORACLES', raising=False)
    monkeypatch.setattr(Path, 'home', unknown)


@pytest.mark.usefixtures('_no_home')
@pytest.mark.parametrize(
    'args',
    [
        ['gate', '--json'],
        ['gate', '--trust'],
        ['verify', '--results', '.', '--json'],
        ['validate', '.convoy/gate.toml'],
        ['gate', '--init', '--independent', 'held'],
    ],
    ids=['gate', 'trust', 'verify', 'validate', 'init'],
)
def test_an_unknown_home_folder_is_usage_and_says_what_to_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    if '--init' not in args:
        _project_spec(tmp_path, _gate_check('ok', _GATE_OK))
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == EXIT_USAGE
    assert 'set CONVOY_HOME' in result.stderr
    if '--json' in args:
        envelope = json.loads(result.stdout)
        assert (envelope['outcome'], envelope['error_kind']) == ('usage', 'spec')
        assert 'set CONVOY_HOME' in envelope['error']
    if '--init' in args:
        assert list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures('_no_home')
def test_gate_needs_no_home_folder_once_the_held_out_one_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It runs without a slot, since those are files in convoy's own folder."""
    monkeypatch.setenv('CONVOY_ORACLES', str(tmp_path / 'held'))
    _project_spec(tmp_path / 'proj', _gate_check('ok', _GATE_OK))
    result = runner.invoke(cli.app, ['gate', '-w', str(tmp_path / 'proj'), '--json'])
    assert result.exit_code == EXIT_OK, result.output
    envelope = json.loads(result.stdout)
    assert envelope['waited_s'] is None
    assert 'slot' in [advisory['kind'] for advisory in envelope['advisories']]


# --- the longest limit --------------------------------------------------------------------

_THIRTY_DAYS = 30 * 24 * 60 * 60


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
@pytest.mark.parametrize('table', ['[governance]', '[[checks]]'])
def test_both_loaders_take_a_limit_of_thirty_days_and_none_above(
    load: Callable[[str], object], table: str
) -> None:
    text = _series_toml(Path('prompts'), Path('outputs')).replace('timeout_seconds = 60\n', '')
    if table == '[[checks]]':
        text = text.replace('[governance]\n', '[governance]\ntimeout_seconds = 60\n')

    def limited(seconds: int) -> str:
        return text.replace(f'{table}\n', f'{table}\ntimeout_seconds = {seconds}\n', 1)

    load(limited(_THIRTY_DAYS))
    for seconds in (_THIRTY_DAYS + 1, 10**400):
        with pytest.raises(SpecError, match='must be at most 2592000') as refused:
            load(limited(seconds))
        assert len(str(refused.value)) < 200


@pytest.mark.parametrize('command', ['gate', 'validate'])
def test_a_number_with_more_digits_than_python_reads_is_usage(tmp_path: Path, command: str) -> None:
    """``tomllib`` lets the ``ValueError`` of ``int`` through, which is no error of its own."""
    text = _series_toml(Path('prompts'), Path('outputs'))
    text = text.replace('timeout_seconds = 60\n', f'timeout_seconds = {"9" * 5000}\n')
    for load in (load_series, load_gate_spec):
        with pytest.raises(SpecError, match='more digits than Python reads') as refused:
            load(text)
        assert '99' not in str(refused.value)
    file = tmp_path / 'gate.toml'
    limit = f'\n[governance]\ntimeout_seconds = {"9" * 5000}\n'
    file.write_text(_gate_toml(_gate_check('ok', _GATE_OK)) + limit, encoding='utf-8')
    result = runner.invoke(cli.app, [command, str(file)])
    assert (result.exit_code, result.stdout) == (EXIT_USAGE, '')
    assert 'more digits than Python reads' in result.stderr


def test_the_longest_limit_is_one_a_wait_takes(tmp_path: Path) -> None:
    """Past ``TIMEOUT_MAX`` Windows ends the wait for a process early."""
    assert _THIRTY_DAYS <= threading.TIMEOUT_MAX
    series_file = tmp_path / 'gate.toml'
    limit = f'\ntimeout_seconds = {_THIRTY_DAYS}'
    series_file.write_text(_gate_toml(_gate_check('ok', _GATE_OK) + limit), encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '-w', str(tmp_path)])
    assert result.exit_code == EXIT_OK, result.output


def test_gate_refuses_an_absurd_limit_before_it_starts_a_command(tmp_path: Path) -> None:
    started = tmp_path / 'started'
    command = f'"{sys.executable}" -c "open(r\'{started}\', \'w\')"'
    series_file = tmp_path / 'gate.toml'
    limit = f'\ntimeout_seconds = {10**400}'
    series_file.write_text(_gate_toml(_gate_check('long', command) + limit), encoding='utf-8')
    result = runner.invoke(cli.app, ['gate', str(series_file), '-w', str(tmp_path), '--json'])
    assert result.exit_code == EXIT_USAGE
    assert "'timeout_seconds' must be at most" in json.loads(result.stdout)['error']
    assert not started.exists()


def test_gate_brief_prints_the_compact_envelope(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(_gate_check('ok', _GATE_OK), _gate_check('bad', _GATE_RED)),
        encoding='utf-8',
    )
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--brief']
    )
    assert result.exit_code == EXIT_BLOCKED
    payload = json.loads(result.stdout)
    assert set(payload) == {'ok', 'outcome', 'repair_brief', 'partial', 'classes', 'convoy_version'}
    assert payload['outcome'] == 'blocked'
    assert 'bad' in payload['repair_brief']


def test_gate_brief_usage_paths_still_emit_one_object(tmp_path: Path) -> None:
    missing = tmp_path / 'missing.toml'
    result = runner.invoke(cli.app, ['gate', str(missing), '--workspace', str(tmp_path), '--brief'])
    assert result.exit_code == EXIT_USAGE
    envelope = json.loads(result.stdout)
    assert envelope['outcome'] == 'usage'


_SERIES_VERBS = ['validate', 'run', 'clean', 'unlock', 'status', 'gate']


@pytest.mark.parametrize('with_positional', [False, True], ids=['no-positional', 'positional'])
@pytest.mark.parametrize('spelling', ['--series', '--series-file'])
@pytest.mark.parametrize('verb', _SERIES_VERBS)
def test_series_flag_spelling_is_rejected_naming_the_positional(
    verb: str,
    spelling: str,
    with_positional: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP surface takes ``series_file=``; the CLI takes the file positionally. A caller
    who types the flag form must be told the positional form, not Click's bare 'No such option'.
    """
    ran: list[object] = []
    monkeypatch.setattr(cli, 'run_series_headless', lambda *a, **k: ran.append((a, k)))
    monkeypatch.chdir(tmp_path)
    args = [verb]
    if with_positional:
        args.append('series.toml')
    args += [spelling, 'x.toml']

    result = runner.invoke(cli.app, args)

    # CI forces colour, and Rich then splits the message with escape codes.
    plain = re.sub(r'\x1b\[[0-9;]*m', '', result.output)
    assert result.exit_code == 2
    assert f'convoy {verb} <series.toml>' in plain
    assert 'No such option' not in plain
    assert ran == []


@pytest.mark.parametrize('verb', _SERIES_VERBS)
def test_series_flag_spelling_is_hidden_from_help(verb: str) -> None:
    result = runner.invoke(cli.app, [verb, '--help'])
    assert result.exit_code == EXIT_OK
    assert '--series' not in result.output


def _plain_help(args: list[str]) -> str:
    result = runner.invoke(cli.app, args)
    assert result.exit_code == EXIT_OK
    # CI forces colour, and Rich then splits the text with escape codes.
    return re.sub(r'\x1b\[[0-9;]*m', '', result.output)


@pytest.mark.parametrize('verb', ['gate', 'validate'])
def test_verb_help_keeps_the_bracketed_toml_section_names(verb: str) -> None:
    # Rich markup reads `[checks]` as a style tag and drops it, which left the help
    # saying "Run a series' `` against ..." with the section names missing.
    plain = _plain_help([verb, '--help'])
    assert '[[checks]]' in plain
    assert '[series]' in plain


def test_root_help_keeps_the_bracketed_toml_section_names() -> None:
    plain = _plain_help(['--help'])
    assert '[[checks]]' in plain


# --- keys the gate does not read ----------------------------------------------------------


def _unread_gate_file(tmp_path: Path, run: str = _GATE_OK, *, phases: str = '') -> Path:
    """A gate file with a key on its check and a table that nothing reads."""
    series_file = tmp_path / 'gate.toml'
    check = _gate_check('suite', run, phases=phases) + '\nretries = 5'
    series_file.write_text(_gate_toml(check) + '\n[notes]\nowner = "me"\n', encoding='utf-8')
    return series_file


def _says_the_unread_names(text: str) -> None:
    assert "'retries'" in text
    assert "'notes'" in text


@pytest.mark.parametrize(('run', 'code'), [(_GATE_OK, EXIT_OK), (_GATE_RED, EXIT_BLOCKED)])
def test_gate_says_the_keys_it_does_not_read_and_keeps_its_verdict(
    tmp_path: Path, run: str, code: int
) -> None:
    series_file = _unread_gate_file(tmp_path, run)
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--json']
    )
    assert result.exit_code == code
    _says_the_unread_names(result.stderr)
    told = [a for a in json.loads(result.stdout)['advisories'] if a['kind'] == 'spec']
    messages = [a['message'] for a in told]
    _says_the_unread_names('\n'.join(messages))
    for name in ("'retries'", "'notes'"):
        assert sum(name in message for message in messages) == 1


def test_gate_brief_says_the_unread_keys_on_stderr_alone(tmp_path: Path) -> None:
    series_file = _unread_gate_file(tmp_path)
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--brief']
    )
    assert result.exit_code == EXIT_OK
    _says_the_unread_names(result.stderr)
    assert 'retries' not in result.stdout
    assert 'notes' not in result.stdout


def test_a_refused_gate_still_says_the_keys_it_does_not_read(tmp_path: Path) -> None:
    series_file = _unread_gate_file(tmp_path, phases='"core"')
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), '--phase', 'nope']
    )
    assert result.exit_code == EXIT_USAGE
    _says_the_unread_names(result.stderr)


def test_validate_says_the_unread_keys_of_a_gate_only_file(tmp_path: Path) -> None:
    series_file = _unread_gate_file(tmp_path)
    result = runner.invoke(cli.app, ['validate', str(series_file), '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok (gate-only)'
    _says_the_unread_names(result.stderr)


@pytest.mark.parametrize('second_check', ['', 'noop'], ids=['plain', 'duplicate check names'])
def test_validate_says_the_unread_keys_of_a_series_and_still_accepts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_check: str
) -> None:
    """A series is not held to the gate loader's own refusals: what was ``ok`` stays ``ok``."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    extra = 'blocking = true\nretries = 5'
    if second_check:
        extra += f'\n[[checks]]\nname = "{second_check}"\nrun = "x"\nblocking = true'
    series_file = tmp_path / 'series.toml'
    series_file.write_text(
        _series_toml(prompts, outputs).replace('blocking = true', extra) + '\n[notes]\n'
    )
    monkeypatch.chdir(workspace)

    result = runner.invoke(cli.app, ['validate', str(series_file)])
    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok'
    _says_the_unread_names(result.stderr)


def _exit_with_stderr_unread(*args: str) -> subprocess.CompletedProcess[bytes]:
    """``python -m convoy ARGS`` with a stderr whose reader has gone."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        return subprocess.run(
            [sys.executable, '-m', 'convoy', *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=writer,
            check=False,
        )
    finally:
        os.close(writer)


@pytest.mark.parametrize(
    'tail',
    ['\n[notes]\n', '\n[governance]\ntimeout_seconds = 1800\n'],
    ids=['unread key', 'hook budget warning'],
)
def test_validate_of_a_gate_only_file_answers_when_nobody_reads_stderr(
    tmp_path: Path, tail: str
) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_gate_toml(_gate_check('suite', _GATE_OK)) + tail, encoding='utf-8')
    result = _exit_with_stderr_unread('validate', str(series_file), '--workspace', str(tmp_path))
    assert (result.returncode, result.stdout.strip()) == (EXIT_OK, b'ok (gate-only)')


@pytest.mark.parametrize(
    ('model', 'tier', 'tail'),
    [('claude-haiku-5-5', '', '\n[notes]\n'), ('', 'weak', '')],
    ids=['unread key', 'pre-flight advisory'],
)
def test_validate_of_a_series_answers_when_nobody_reads_stderr(
    tmp_path: Path, model: str, tier: str, tail: str
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(_series_toml(prompts, outputs, model=model, tier=tier) + tail)
    result = _exit_with_stderr_unread('validate', str(series_file), '--workspace', str(workspace))
    assert (result.returncode, result.stdout.strip()) == (EXIT_OK, b'ok')


@pytest.mark.parametrize(('run', 'code'), [(_GATE_OK, EXIT_OK), (_GATE_RED, EXIT_BLOCKED)])
def test_gate_keeps_its_verdict_when_nobody_reads_about_the_unread_keys(
    tmp_path: Path, run: str, code: int
) -> None:
    series_file = _unread_gate_file(tmp_path, run)
    result = _exit_with_stderr_unread(
        'gate', str(series_file), '--workspace', str(tmp_path), '--json'
    )
    assert result.returncode == code
    assert json.loads(result.stdout)['exit_code'] == code


def test_gate_says_the_unread_keys_of_a_spec_it_discovers(tmp_path: Path) -> None:
    (tmp_path / '.convoy').mkdir()
    _unread_gate_file(tmp_path).rename(tmp_path / '.convoy' / 'gate.toml')
    result = runner.invoke(cli.app, ['gate', '--workspace', str(tmp_path)])
    assert result.exit_code == EXIT_OK
    _says_the_unread_names(result.stderr)


@pytest.mark.parametrize(
    'refused',
    [
        'no file',
        'broken series',
        'broken gate file',
        'no blocking check',
        'unbacked isolation',
        'pre-flight problem',
    ],
)
def test_a_refused_validate_exits_3_when_nobody_reads_stderr(tmp_path: Path, refused: str) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    check = _gate_check('suite', _GATE_OK)
    texts = {
        'broken series': '[series]\nid = "x"\n[paths]\n',
        'broken gate file': '[series]\nid = "x"\n',
        'no blocking check': _gate_toml(_gate_check('suite', _GATE_OK, blocking=False)),
        'unbacked isolation': _gate_toml(
            check.replace('independent = false', 'independent = true')
        ),
        # The prompt the series names is not written.
        'pre-flight problem': _series_toml(prompts, outputs),
    }
    series_file = tmp_path / 'series.toml'
    if refused != 'no file':
        series_file.write_text(texts[refused], encoding='utf-8')
    result = _exit_with_stderr_unread('validate', str(series_file), '--workspace', str(workspace))
    assert (result.returncode, result.stdout) == (EXIT_USAGE, b'')


# --- validate: a phase no check lists -----------------------------------------------------


def _series_with_an_unlisted_phase(tmp_path: Path) -> tuple[Path, Path]:
    """A valid series whose PR 'pr-2' is gated, by a phase that no check lists."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    (prompts / 'pr2.md').write_text('docs only')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(
        _series_toml(prompts, outputs)
        + """
[[checks]]
name = "core-only"
run = "python -c pass"
blocking = true
phases = ["core"]
[[prs]]
id = "pr-2"
branch = "pr-2"
prompt = "pr2.md"
phase = "docs"
""",
        encoding='utf-8',
    )
    return series_file, workspace


def test_validate_advises_a_pr_whose_phase_no_check_lists(tmp_path: Path) -> None:
    series_file, workspace = _series_with_an_unlisted_phase(tmp_path)

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'ok'
    [line] = [line for line in result.stderr.splitlines() if "[[prs]] 'pr-2'" in line]
    assert '[gate]' in line
    assert "'docs'" in line


def test_the_preflight_of_a_run_does_not_carry_the_unlisted_phase(tmp_path: Path) -> None:
    series_file, workspace = _series_with_an_unlisted_phase(tmp_path)
    series = load_series(series_file.read_text(encoding='utf-8'))

    report = preflight(series, workspace)

    assert report.clean
    assert [a for a in report.advisories if 'pr-2' in a.where] == []


def _series_with_a_later_check(tmp_path: Path, tables: str, extra: str = '') -> tuple[Path, Path]:
    """``_series_toml`` plus a check with ``phases_from = "core"`` and more ``[[prs]]``."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    (prompts / 'pr2.md').write_text('more')
    later = (
        '[[checks]]\nname = "later"\nrun = "python -c pass"\nblocking = true\n'
        f'phases_from = "core"\n{extra}'
    )
    series_file = tmp_path / 'series.toml'
    text = _series_toml(prompts, outputs).replace('[[prs]]', f'{later}[[prs]]', 1)
    series_file.write_text(text + tables, encoding='utf-8')
    return series_file, workspace


def test_validate_names_two_phases_that_differ_only_in_case(tmp_path: Path) -> None:
    series_file, workspace = _series_with_a_later_check(
        tmp_path, '[[prs]]\nid = "pr-2"\nbranch = "pr-2"\nprompt = "pr2.md"\nphase = "Core"\n'
    )

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert (result.exit_code, result.stdout.strip()) == (EXIT_OK, 'ok')
    [line] = [line for line in result.stderr.splitlines() if "'Core' (PR 'pr-2')" in line]
    assert '[spec]' in line
    assert "'core' (PR 'pr-1')" in line


def test_validate_says_nothing_of_look_alike_phases_without_phases_from(tmp_path: Path) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    (prompts / 'pr2.md').write_text('more')
    series_file = tmp_path / 'series.toml'
    second = '[[prs]]\nid = "pr-2"\nbranch = "pr-2"\nprompt = "pr2.md"\nphase = "Core"\n'
    series_file.write_text(_series_toml(prompts, outputs) + second, encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert (result.exit_code, result.stdout.strip()) == (EXIT_OK, 'ok')
    assert 'differ only in case' not in result.stderr


def test_validate_names_a_misspelt_tag_before_the_follower_it_leaves_out(
    tmp_path: Path,
) -> None:
    """The gate says the same of this file: the tag is the fault."""
    series_file, workspace = _series_with_a_later_check(
        tmp_path,
        '[[prs]]\nid = "pr-2"\nbranch = "pr-2"\nprompt = "pr2.md"\nphase = "api"\n'
        'depends_on = ["pr-1"]\n',
        extra='phases = ["apii"]\n',
    )
    # pr-2 is written first, and runs after pr-1.
    text = series_file.read_text(encoding='utf-8')
    before, first, second = text.split('[[prs]]')
    series_file.write_text(f'{before}[[prs]]{second}\n[[prs]]{first}', encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert "phases ['apii'] match no [[prs]].phase" in result.stderr


# --- gate: checks chosen by name, and phases_from ------------------------------------------


def _named_gate_file(tmp_path: Path) -> Path:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(
            _gate_check('x', _GATE_OK),
            _gate_check('red', _GATE_RED),
            _gate_check('y', _GATE_OK, phases='"core"'),
        ),
        encoding='utf-8',
    )
    return series_file


def _gate(tmp_path: Path, series_file: Path, *arguments: str) -> Result:
    return runner.invoke(
        cli.app, ['gate', str(series_file), '--workspace', str(tmp_path), *arguments]
    )


@pytest.mark.parametrize('form', ['--json', '--brief'])
def test_gate_check_runs_the_named_checks_and_says_partial(tmp_path: Path, form: str) -> None:
    result = _gate(tmp_path, _named_gate_file(tmp_path), '--check', 'y', '--check', 'x', form)

    assert result.exit_code == EXIT_OK
    payload = json.loads(result.stdout)
    assert payload['partial'] is True
    if form == '--json':
        assert [check['name'] for check in payload['checks']] == ['x', 'y']
    assert 'partial run' not in result.stderr


@pytest.mark.parametrize('form', ['--json', '--brief'])
def test_gate_without_check_is_not_partial(tmp_path: Path, form: str) -> None:
    result = _gate(tmp_path, _named_gate_file(tmp_path), form)

    assert json.loads(result.stdout)['partial'] is False


def test_gate_in_plain_text_says_that_a_run_by_name_was_partial(tmp_path: Path) -> None:
    result = _gate(tmp_path, _named_gate_file(tmp_path), '--check', 'x', '--check', 'y')

    assert result.exit_code == EXIT_OK
    assert result.stdout.strip() == 'completed'
    assert "partial run: 2 of the file's 3 check(s) ran, chosen by name" in result.stderr


def test_gate_in_plain_text_says_nothing_of_a_whole_run(tmp_path: Path) -> None:
    result = _gate(tmp_path, _named_gate_file(tmp_path))

    assert 'partial' not in result.stderr


@pytest.mark.parametrize(
    ('arguments', 'said'),
    [
        (('--check', 'x', '--check', 'nope'), "'nope'"),
        (('--check', 'y', '--phase', 'core'), 'phase'),
    ],
)
def test_gate_refuses_a_selection_by_name_it_cannot_answer(
    tmp_path: Path, arguments: tuple[str, ...], said: str
) -> None:
    # The named folder is outside the workspace, so an accepted gate would make it.
    workspace, folder = tmp_path / 'ws', tmp_path / 'record'
    workspace.mkdir()
    result = _gate(
        workspace, _named_gate_file(tmp_path), *arguments, '--json', '--log-dir', str(folder)
    )

    assert result.exit_code == EXIT_USAGE
    envelope = json.loads(result.stdout)
    assert envelope['error_kind'] == 'spec'
    assert said in envelope['error']
    assert not folder.exists()
    assert '[ok ]' not in result.stderr


@pytest.mark.parametrize('names', [('',), (' x ',), ('x', ''), ('x', 'y ')], ids=repr)
def test_gate_takes_an_empty_or_padded_name_as_it_is_written(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    arguments = [argument for name in names for argument in ('--check', name)]

    result = _gate(tmp_path, _named_gate_file(tmp_path), *arguments, '--json')

    assert result.exit_code == EXIT_USAGE
    assert f'check name(s) {names[-1]!r} match no check' in json.loads(result.stdout)['error']


@pytest.mark.parametrize(('phase', 'selected'), [('a', False), ('b', True), ('c', True)])
def test_gate_phase_selects_a_check_from_the_phase_its_phases_from_names(
    tmp_path: Path, phase: str, selected: bool
) -> None:
    tables = ''.join(
        f'\n[[prs]]\nid = "pr-{name}"\nbranch = "{name}"\nprompt = "p.md"\nphase = "{name}"\n'
        for name in ('a', 'b', 'c')
    )
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(
        _gate_toml(
            # No check lists 'a': only [[prs]] declares it.
            _gate_check('always', _GATE_OK),
            _gate_check('later', _GATE_OK) + '\nphases_from = "b"',
        )
        + tables,
        encoding='utf-8',
    )

    result = _gate(tmp_path, series_file, '--phase', phase, '--json')

    assert result.exit_code == EXIT_OK
    ran = [check['name'] for check in json.loads(result.stdout)['checks']]
    assert ('later' in ran) is selected


# --- the environment of the checks --------------------------------------------------------

_PLANTED = 'zz-planted-value-91c4'
# Green only when the file's variable is there; the command does not spell the value.
_SEES_THE_VALUE = (
    f'"{sys.executable}" -c "import os, sys; '
    "sys.exit(0 if os.environ.get('TOKEN', '')[::-1] == '4c19-eulav-detnalp-zz' else 1)\""
)


def _env_gate_file(path: Path, env: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'[series]\nid = "env"\n\n[env]\n{env}\n\n[[checks]]\nname = "sees"\n'
        f"run = '''{_SEES_THE_VALUE}'''\nblocking = true\n",
        encoding='utf-8',
    )
    return path


@pytest.mark.parametrize('form', [(), ('--json',), ('--brief',)])
def test_gate_sets_the_file_s_env_and_prints_no_value(
    tmp_path: Path, form: tuple[str, ...]
) -> None:
    series_file = _env_gate_file(tmp_path / 'gate.toml', f'TOKEN = "{_PLANTED}"')

    result = _gate(tmp_path, series_file, *form)

    assert result.exit_code == EXIT_OK, result.stderr
    assert _PLANTED not in result.stdout
    assert _PLANTED not in result.stderr


def test_gate_applies_the_env_of_the_untrusted_spec_it_discovers(tmp_path: Path) -> None:
    _env_gate_file(tmp_path / '.convoy' / 'gate.toml', f'TOKEN = "{_PLANTED}"')

    result = runner.invoke(cli.app, ['gate', '--workspace', str(tmp_path)])

    assert result.exit_code == EXIT_OK, result.stderr
    assert 'not armed' in result.stderr
    assert _PLANTED not in result.stderr


@pytest.mark.parametrize(
    'env',
    [
        f'"not a name" = "{_PLANTED}"',
        f'TOKEN = ["{_PLANTED}"]',
        f'TOKEN = "{_PLANTED}\\u0000"',
        f'TOKEN = "{_PLANTED}${{HOME}}"',
        f'TOKEN = "{_PLANTED}${{CONVOY_ABSENT}}"',
        f'TOKEN = "{_PLANTED}"\ntoken = "{_PLANTED}-other"',
    ],
)
def test_a_refused_env_value_is_in_no_output_of_gate_or_validate(tmp_path: Path, env: str) -> None:
    series_file = _env_gate_file(tmp_path / 'gate.toml', env)
    series = tmp_path / 'series.toml'
    series.write_text(
        _series_toml(tmp_path, tmp_path / 'out') + f'\n[env]\n{env}\n', encoding='utf-8'
    )

    gated = _gate(tmp_path, series_file, '--json')
    assert gated.exit_code == EXIT_USAGE
    assert json.loads(gated.stdout)['error_kind'] == 'spec'
    for arguments in (
        ['validate', str(series_file)],
        ['validate', str(series)],
        ['gate', str(series)],
        ['run', str(series)],
    ):
        result = runner.invoke(cli.app, [*arguments, '--workspace', str(tmp_path)])
        assert result.exit_code == EXIT_USAGE, arguments
        assert _PLANTED not in result.output, arguments
        # The refusal of the table itself, not of the series around it at pre-flight.
        assert '[env]' in result.output, arguments
        assert 'problem(s) found' not in result.output, arguments
    assert _PLANTED not in gated.stdout + gated.stderr


_REFUSED_GATE = '[series]\nid = "g"\n\n[[checks]]\nname = "a"\nrun = "x"\nblocking = "yes"\n'


@pytest.mark.parametrize(
    'extra',
    ['', '\n[paths]\nprompts = "p"\noutputs = "o"\n', '\n[review]\nmax_fix_attempts = 0\n'],
)
def test_validate_of_checks_without_branches_or_prs_gives_the_gate_loader_s_reason(
    tmp_path: Path, extra: str
) -> None:
    series_file = tmp_path / 'gate.toml'
    series_file.write_text(_REFUSED_GATE + extra, encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '--workspace', str(tmp_path)])

    assert result.exit_code == EXIT_USAGE
    assert "'blocking' must be a boolean" in result.output
    assert 'branches' not in result.output


def test_validate_of_checks_beside_a_series_table_is_still_no_passing_gate(
    tmp_path: Path,
) -> None:
    """Guards that a file the gate would load, with a table only a series has, stays a broken
    series."""
    series_file = tmp_path / 'series.toml'
    text = _REFUSED_GATE.replace('"yes"', 'true') + '\n[paths]\nprompts = "p"\noutputs = "o"\n'
    series_file.write_text(text, encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '--workspace', str(tmp_path)])

    assert result.exit_code == EXIT_USAGE
    assert 'branches' in result.output
    assert 'gate-only' not in result.output


def test_run_refuses_a_value_the_system_cannot_encode_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.fsencode

    def fsencode(value: str) -> bytes:
        if value == _PLANTED:
            raise UnicodeEncodeError('ascii', value, 0, 1, 'ordinal not in range(128)')
        return real(value)

    monkeypatch.setattr(os, 'fsencode', fsencode)
    started: list[object] = []
    monkeypatch.setattr(cli, 'run_series_headless', lambda *args, **kwargs: started.append(args))
    series = tmp_path / 'series.toml'
    series.write_text(
        _series_toml(tmp_path, tmp_path / 'out') + f'\n[env]\nTOKEN = "{_PLANTED}"\n',
        encoding='utf-8',
    )

    result = runner.invoke(cli.app, ['run', str(series), '--workspace', str(tmp_path)])

    assert result.exit_code == EXIT_USAGE
    assert started == []
    assert "'TOKEN' cannot be written" in result.output
    assert _PLANTED not in result.output


def test_a_traceback_of_the_cli_would_show_no_local_values() -> None:
    """Guards the app as built with the typer installed here; what convoy asks of every version
    is held below."""
    assert cli.app.pretty_exceptions_show_locals is False


def test_the_cli_asks_typer_for_no_local_values_in_a_traceback() -> None:
    """Read from the source, since an installed default could hide that convoy asks for
    nothing."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding='utf-8'))
    apps = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == 'typer.Typer'
    ]
    assert len(apps) == 3, 'the commands, those of the machine and those of the store'
    for app in apps:
        asked = [ast.unparse(keyword) for keyword in app.keywords]
        assert 'pretty_exceptions_show_locals=False' in asked


def test_validate_says_nothing_of_a_phase_the_gate_knows_from_prs(tmp_path: Path) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    (prompts / 'pr0.md').write_text('docs only')
    series_file = tmp_path / 'series.toml'
    series_file.write_text(
        _series_toml(prompts, outputs).replace(
            '[[prs]]',
            '[[checks]]\nname = "later"\nrun = "python -c pass"\nblocking = true\n'
            'phases_from = "core"\n'
            '[[prs]]\nid = "pr-0"\nbranch = "pr-0"\nprompt = "pr0.md"\nphase = "docs"\n'
            '[[prs]]',
        ),
        encoding='utf-8',
    )

    validated = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])
    gated = runner.invoke(
        cli.app, ['gate', str(series_file), '-w', str(workspace), '--phase', 'docs', '--json']
    )

    assert (validated.exit_code, validated.stdout.strip()) == (EXIT_OK, 'ok')
    assert 'pr-0' not in validated.stderr
    assert gated.exit_code == EXIT_OK
    assert [check['name'] for check in json.loads(gated.stdout)['checks']] == ['noop']


def test_the_help_of_brief_says_what_the_brief_envelope_leaves_out() -> None:
    gate_command = typer.main.get_command(cli.app).commands['gate']
    [brief] = [option for option in gate_command.params if option.name == 'brief']

    assert 'neither the phases nor the counts' in brief.help


# --- the schema stamp and a top-level check table ------------------------------------------

_LINT = '\n[[check]]\nname = "lint"\nrun = "x"\nblocking = true\n'


@pytest.mark.parametrize('header', ['[[check]]', '[check]'])
@pytest.mark.parametrize('top', ['', 'convoy_schema = 1\n'], ids=['unstamped', 'stamped'])
@pytest.mark.parametrize(
    'shape',
    ['series', 'series without checks', 'gate', 'gate without checks', 'checks and prs'],
)
def test_validate_refuses_a_top_level_check_table_and_names_checks(
    tmp_path: Path, header: str, top: str, shape: str
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series = _series_toml(prompts, outputs)
    gate = _gate_toml(_gate_check('suite', _GATE_OK))
    text = {
        'series': series,
        'series without checks': series.replace('[[checks]]', '[[others]]'),
        'gate': gate,
        'gate without checks': '[series]\nid = "none"\n',
        'checks and prs': gate + '[[prs]]\nid = "p"\n',
    }[shape]
    series_file = tmp_path / 'series.toml'
    series_file.write_text(top + text + _LINT.replace('[[check]]', header), encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert result.stdout == ''
    assert '[[checks]]' in result.stderr and "'check'" in result.stderr


@pytest.mark.parametrize('command', ['validate', 'gate'])
def test_a_stamped_gate_file_with_a_misspelt_key_is_a_usage_refusal(
    tmp_path: Path, command: str
) -> None:
    series_file = tmp_path / 'gate.toml'
    check = _gate_check('suite', _GATE_OK) + '\nblockng = true'
    series_file.write_text('convoy_schema = 1\n' + _gate_toml(check), encoding='utf-8')

    result = runner.invoke(cli.app, [command, str(series_file), '-w', str(tmp_path)])

    assert result.exit_code == EXIT_USAGE
    assert "'blockng'" in result.stderr and "did you mean 'blocking'?" in result.stderr


def test_validate_refuses_a_stamped_series_with_a_key_the_run_does_not_read(
    tmp_path: Path,
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    series_file = tmp_path / 'series.toml'
    text = 'convoy_schema = 1\n' + _series_toml(prompts, outputs)
    series_file.write_text(text.replace('[review]', '[review]\ncolour = 1'), encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert '[review]' in result.stderr and "'colour'" in result.stderr


@pytest.mark.parametrize('shape', ['series', 'gate'])
def test_validate_names_both_versions_of_a_newer_stamp_beside_a_check_table(
    tmp_path: Path, shape: str
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it')
    text = {
        'series': _series_toml(prompts, outputs),
        'gate': _gate_toml(_gate_check('suite', _GATE_OK)),
    }[shape]
    series_file = tmp_path / 'series.toml'
    newer = CONVOY_SCHEMA + 1
    series_file.write_text(f'convoy_schema = {newer}\n{text}{_LINT}', encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_USAGE
    assert f'convoy_schema = {newer}' in result.stderr
    assert f'up to {CONVOY_SCHEMA}' in result.stderr


@pytest.mark.parametrize('header', ['[[check]]', '[check]'])
def test_trust_refuses_a_gate_file_with_a_check_table_and_pins_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    home = tmp_path / 'home'
    monkeypatch.setenv('CONVOY_HOME', str(home))
    project = tmp_path / 'proj'
    _project_spec(project, _gate_check('suite', _GATE_OK), _LINT.replace('[[check]]', header))

    result = runner.invoke(cli.app, ['gate', '--trust', '-w', str(project)])

    assert result.exit_code == EXIT_USAGE
    assert '[[checks]]' in result.stderr
    assert not (home / 'hook-trust.toml').exists()


@pytest.mark.parametrize('table', ['', _LINT], ids=['stamp alone', 'with a check table'])
def test_trust_refuses_a_gate_file_with_a_newer_stamp_and_pins_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    home = tmp_path / 'home'
    monkeypatch.setenv('CONVOY_HOME', str(home))
    project = tmp_path / 'proj'
    spec = _project_spec(project, _gate_check('suite', _GATE_OK), table)
    newer = CONVOY_SCHEMA + 1
    spec.write_text(f'convoy_schema = {newer}\n{spec.read_text(encoding="utf-8")}', 'utf-8')

    result = runner.invoke(cli.app, ['gate', '--trust', '-w', str(project)])

    assert result.exit_code == EXIT_USAGE
    assert f'convoy_schema = {newer}' in result.stderr
    assert f'up to {CONVOY_SCHEMA}' in result.stderr
    assert not (home / 'hook-trust.toml').exists()


def test_trust_refuses_a_gate_file_nested_too_deep_and_pins_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / 'home'
    monkeypatch.setenv('CONVOY_HOME', str(home))
    project = tmp_path / 'proj'
    spec = _project_spec(project, _gate_check('suite', _GATE_OK))
    nested = 'zz = ' + '[' * 3000 + ']' * 3000
    spec.write_text(f'{nested}\n{spec.read_text(encoding="utf-8")}', 'utf-8')

    result = runner.invoke(cli.app, ['gate', '--trust', '-w', str(project)])

    assert result.exit_code == EXIT_USAGE, repr(result.exception)
    assert 'nested too deep' in result.stderr
    assert not (home / 'hook-trust.toml').exists()


@pytest.mark.parametrize('series', [False, True])
def test_validate_advises_a_check_that_names_no_command_it_requires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, series: bool
) -> None:
    checks = (
        '[[checks]]\nname = "bare-one"\nrun = "exit 0"\nblocking = true\n'
        '[[checks]]\nname = "says-it"\nrun = "exit 0"\nblocking = true\nrequires = ["git"]\n'
    )
    if series:
        workspace, prompts, outputs = _layout(tmp_path)
        (prompts / 'pr1.md').write_text('do it', encoding='utf-8')
        series_file = tmp_path / 'series.toml'
        text = _series_toml(prompts, outputs)
        start, end = text.index('[[checks]]'), text.index('[[prs]]')
        series_file.write_text(
            'convoy_schema = 1\n' + text[:start] + checks + text[end:], encoding='utf-8'
        )
    else:
        workspace = tmp_path
        series_file = tmp_path / 'gate.toml'
        series_file.write_text('convoy_schema = 1\n[series]\nid = "s"\n' + checks, encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == 0, result.output
    advised = [line for line in result.stderr.splitlines() if 'requires' in line]
    assert len(advised) == 1 and "'bare-one'" in advised[0]
    told = runner.invoke(cli.app, ['gate', str(series_file), '-w', str(workspace), '--json'])
    assert 'requires' not in json.dumps(json.loads(told.stdout)['advisories'])


# --- the judging point and the tasks, from the command line -------------------------------


def _judged_file(tmp_path: Path) -> tuple[Path, Path]:
    """A series file with a ``reads`` check and one task, and a workspace with one commit."""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    identity = ('-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false')
    for args in (('init', '-q'), ('commit', '-q', '--allow-empty', '-m', 'init')):
        subprocess.run(['git', *identity, *args], cwd=workspace, check=True, capture_output=True)
    series_file = tmp_path / 'gate.toml'
    scope = _gate_check('scope', 'echo ${CONVOY_BASE}') + '\nreads = ["base"]'
    joined = _gate_check('joined', _GATE_OK) + '\njudged_at = "integration"'
    series_file.write_text(
        'convoy_schema = 1\n'
        + _gate_toml(scope, joined)
        + '\n[[prs]]\nid = "A"\nphase = "core"\n\n[[prs]]\nid = "B"\nphase = "core"\n',
        encoding='utf-8',
    )
    return series_file, workspace


def _gate_json(series_file: Path, workspace: Path, *args: str) -> tuple[int, dict[str, Any]]:
    command = ['gate', str(series_file), '-w', str(workspace), '--json', *args]
    result = runner.invoke(cli.app, command)
    return result.exit_code, json.loads(result.stdout)


def test_gate_takes_the_judging_point_the_tasks_and_the_base(tmp_path: Path) -> None:
    series_file, workspace = _judged_file(tmp_path)

    code, attempt = _gate_json(series_file, workspace, '--task', 'A', '--base', 'HEAD')
    assert (code, attempt['at'], attempt['task']) == (EXIT_OK, 'attempt', 'A')
    assert attempt['not_applicable'] == ['joined']
    assert attempt['base'] == attempt['head'] and len(attempt['base']) == 40

    code, joined = _gate_json(
        series_file, workspace, '--at', 'integration', '--members', 'B,A', '--members', 'B',
        '--base', 'HEAD',
    )  # fmt: skip
    assert (code, joined['at'], joined['members']) == (EXIT_OK, 'integration', ['A', 'B'])
    assert [check['name'] for check in joined['checks']] == ['scope', 'joined']


@pytest.mark.parametrize(
    ('args', 'named'),
    [
        (('--task', 'A'), '--base'),
        (('--base', 'HEAD'), '--task'),
        (('--at', 'landing'), 'landing'),
        (('--at', ''), 'judging point'),
        (('--task', 'A', '--base', 'nothing'), 'nothing'),
        (('--at', 'integration', '--members', ' , ', '--base', 'HEAD'), '--members'),
        (('--at', 'integration', '--members', '', '--base', 'HEAD'), '--members'),
        (('--at', 'integration', '--task', 'A', '--base', 'HEAD'), '--task'),
        (('--task', 'Z', '--base', 'HEAD'), "'Z'"),
        (('--task', 'A', '--task', 'B', '--base', 'HEAD'), "'B'"),
    ],
)
def test_gate_refuses_a_task_argument_with_the_usage_code(
    tmp_path: Path, args: tuple[str, ...], named: str
) -> None:
    series_file, workspace = _judged_file(tmp_path)

    code, envelope = _gate_json(series_file, workspace, *args)

    assert (code, envelope['outcome'], envelope['exit_code']) == (EXIT_USAGE, 'usage', EXIT_USAGE)
    assert envelope['error_kind'] == 'spec'
    assert named in envelope['error']


def test_validate_accepts_a_file_whose_checks_declare_reads(tmp_path: Path) -> None:
    """The run refuses such a file in its own pre-flight, which ``validate`` does not share."""
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it', encoding='utf-8')
    series_file = tmp_path / 'series.toml'
    text = _series_toml(prompts, outputs).replace(
        'run = "python -c pass"', 'run = "git log ${CONVOY_BASE}"\nreads = ["history"]'
    )
    series_file.write_text('convoy_schema = 1\n' + text, encoding='utf-8')

    result = runner.invoke(cli.app, ['validate', str(series_file), '-w', str(workspace)])

    assert result.exit_code == EXIT_OK, result.output


def test_validate_plans_the_hook_s_time_for_the_checks_a_hook_can_run() -> None:
    check = '[[checks]]\nname = "{}"\nrun = "python -c pass"\nblocking = true\n'
    text = (
        'convoy_schema = 1\n[series]\nid = "gate-only"\n'
        + check.format('unit')
        + 'timeout_seconds = 300\n'
        + check.format('joined')
        + 'timeout_seconds = 1780\njudged_at = "integration"\n'
        + check.format('scope')
        + 'timeout_seconds = 1780\nreads = ["base"]\n'
    )

    assert cli._gate_budget_warning(load_gate_spec(text)) == ''


# --- what did not run, in plain words -----------------------------------------------------


def _scoped_file(tmp_path: Path) -> Path:
    series_file = tmp_path / 'gate.toml'
    core = _gate_check('core', _GATE_RED, phases='"core"')
    joined = _gate_check('joined', _GATE_OK) + '\njudged_at = "integration"'
    series_file.write_text(
        'convoy_schema = 1\n'
        + _gate_toml(_gate_check('unit', _GATE_OK), core, joined)
        + '\n[[prs]]\nid = "A"\nphase = "core"\n'
        + '\n[[prs]]\nid = "D"\nphase = "docs"\nungated = true\n',
        encoding='utf-8',
    )
    return series_file


def _said(series_file: Path, *args: str) -> list[str]:
    result = runner.invoke(
        cli.app, ['gate', str(series_file), '-w', str(series_file.parent), *args]
    )
    assert result.exit_code in (EXIT_OK, EXIT_BLOCKED), result.output
    return [
        line for line in result.stderr.splitlines() if line.startswith(('not run', 'no check ran'))
    ]


_LEFT = 'not run, left out by the selection: '
_ELSEWHERE = 'not run, judged at integration: '


@pytest.mark.parametrize('mode', [(), ('--brief',)], ids=['plain', 'brief'])
def test_gate_says_which_checks_did_not_run(tmp_path: Path, mode: tuple[str, ...]) -> None:
    series_file = _scoped_file(tmp_path)

    assert _said(series_file, *mode) == [_ELSEWHERE + "'joined'"]
    assert _said(series_file, '--check', 'unit', *mode) == [
        _LEFT + "'core'",
        _ELSEWHERE + "'joined'",
    ]
    for narrowed in (('--task', 'D', '--phase', 'core'), ('--task', 'D')):
        assert _said(series_file, *narrowed, *mode) == [
            _LEFT + "'core'",
            _ELSEWHERE + "'joined'",
        ]
    assert _said(series_file, '--at', 'integration', *mode) == []


def test_gate_says_when_no_check_ran(tmp_path: Path) -> None:
    series_file = tmp_path / 'gate.toml'
    core = _gate_check('core', _GATE_OK, phases='"core"')
    series_file.write_text(
        'convoy_schema = 1\n'
        + _gate_toml(core)
        + '\n[[prs]]\nid = "D"\nphase = "docs"\nungated = true\n',
        encoding='utf-8',
    )

    assert _said(series_file, '--task', 'D') == [_LEFT + "'core'", 'no check ran']
    assert _said(series_file, '--task', 'D', '--brief') == [_LEFT + "'core'", 'no check ran']
    assert _said(series_file, '--task', 'D', '--json') == []


@pytest.mark.parametrize('key', ['run', 'asset'])
@pytest.mark.parametrize('series', [False, True], ids=['gate-only', 'series'])
def test_a_nul_in_a_check_is_refused_by_every_command_that_reads_it_for_a_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, series: bool
) -> None:
    home = tmp_path / 'home'
    monkeypatch.setenv('CONVOY_HOME', str(home))
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it', encoding='utf-8')
    data = tomllib.loads(_series_toml(prompts, outputs) if series else _gate_only_toml())
    data['checks'] = [
        {'name': 'held-out', 'run': 'exit 0', 'asset': 'a', 'blocking': True, 'independent': True}
    ]
    data['checks'][0][key] += '\x00'
    spec = workspace / '.convoy' / 'gate.toml'
    spec.parent.mkdir()
    spec.write_text(tomli_w.dumps(data), encoding='utf-8')
    at = ['-w', str(workspace)]

    for args in (['gate', str(spec), *at], ['validate', str(spec), *at], ['gate', '--trust', *at]):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == EXIT_USAGE, (args, repr(result.exception))
        assert f"[[checks]] 'held-out': {key!r} holds a NUL" in result.stderr
    assert not (home / 'hook-trust.toml').exists()


@pytest.mark.parametrize('series', [False, True], ids=['gate-only', 'series'])
@pytest.mark.parametrize('command', ['gate', 'validate'])
def test_a_file_nested_too_deep_is_refused_as_no_toml(
    tmp_path: Path, command: str, series: bool
) -> None:
    _, prompts, outputs = _layout(tmp_path)
    spec = tmp_path / 'gate.toml'
    text = _series_toml(prompts, outputs) if series else _gate_only_toml()
    spec.write_text(f'{text}\nzz = {"[" * 20_000}', encoding='utf-8')

    result = runner.invoke(cli.app, [command, str(spec), '-w', str(tmp_path)])

    assert result.exit_code == EXIT_USAGE, repr(result.exception)
    assert 'invalid TOML' in result.stderr


@pytest.mark.parametrize('series', [False, True], ids=['gate-only', 'series'])
def test_an_asset_longer_than_the_system_takes_is_refused_by_gate_and_validate(
    tmp_path: Path, series: bool
) -> None:
    workspace, prompts, outputs = _layout(tmp_path)
    (prompts / 'pr1.md').write_text('do it', encoding='utf-8')
    data = tomllib.loads(_series_toml(prompts, outputs) if series else _gate_only_toml())
    data['checks'] = [
        {
            'name': 'held-out',
            'run': 'exit 0',
            'asset': 'x' * 40_000,
            'blocking': True,
            'independent': True,
        }
    ]
    spec = tmp_path / 'series.toml'
    spec.write_text(tomli_w.dumps(data), encoding='utf-8')

    for command in ('gate', 'validate'):
        result = runner.invoke(cli.app, [command, str(spec), '-w', str(workspace)])
        assert result.exit_code == EXIT_USAGE, (command, repr(result.exception)[:200])
        assert "'held-out'" in result.stderr and 'isolation failed' in result.stderr


def test_trust_refuses_a_trust_list_that_is_no_text_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust = tmp_path / 'home' / 'hook-trust.toml'
    trust.parent.mkdir()
    trust.write_bytes(b'\xff\xfe')
    monkeypatch.setenv('CONVOY_HOME', str(trust.parent))
    project = tmp_path / 'proj'
    _project_spec(project, _gate_check('ok', _GATE_OK))

    result = runner.invoke(cli.app, ['gate', '--trust', '-w', str(project)])

    assert (result.exit_code, result.stdout) == (EXIT_USAGE, ''), repr(result.exception)
    assert f"the trust list {trust} cannot be read: 'utf-8' codec" in result.stderr
    assert trust.read_bytes() == b'\xff\xfe'
