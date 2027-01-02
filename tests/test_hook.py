"""Tests for ``convoy hook`` (interface/hook.py): the gate as a PostToolUse hook.

The payloads are the ones Claude Code 2.1.258 actually sends (tests/fixtures/hooks, paths
scrubbed), so the field names pinned here are the real protocol, not a reading of it.
Every test that expects the gate to run trusts its project first, under a ``CONVOY_HOME``
inside ``tmp_path`` — the hook executes nothing in an untrusted project, and no test
touches the real home directory.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from clocks import HANG_GUARD_SECONDS, LockClock, SlowGit, script_the_lock_clock
from pipes import needs_named_pipes, put_a_pipe, without_waiting
from typer.testing import CliRunner

import convoy.interface.cli as cli
import convoy.interface.gate_scaffold as gate_scaffold
import convoy.interface.gate_service as gate_service
import convoy.interface.hook as hook_module
from convoy import __version__
from convoy.core.gate import GateUsageError
from convoy.core.spec import DEFAULT_GATE_TIMEOUT_SECONDS, Check, SpecError, load_gate_spec
from convoy.interface import gate_slot
from convoy.interface.gate_scaffold import Toolchain, scaffold_gate
from convoy.interface.gate_service import (
    GATE_BUDGET_SECONDS,
    HOOK_MARGIN_SECONDS,
    HOOK_TIMEOUT_SECONDS,
    JUDGE_MIN_WAIT_SECONDS,
    LOOK_LIMIT_SECONDS,
    machine_slots,
    trust_project,
)
from convoy.interface.gate_slot import Turn
from convoy.interface.hook import (
    HOOK_EXIT_FEEDBACK,
    HOOK_EXIT_SILENT,
    append_log,
    decide,
    parse_event,
    parse_phase_markers,
    read_transcript,
    run_hook,
)
from convoy.interface.proc import DRAIN_LIMIT_SECONDS, KILL_LIMIT_SECONDS
from convoy.interface.workspace_lock import judge_lock, lock_path

FIXTURES = Path(__file__).parent / 'fixtures' / 'hooks'
runner = CliRunner()

_OK = f'"{sys.executable}" -c "exit(0)"'
_PY_QUOTED = f'"{sys.executable}"'
_RED = f'"{sys.executable}" -c "import sys; sys.stderr.write(\'hook-red-marker\'); sys.exit(1)"'


def _toml_string(value: str) -> str:
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _check(name: str, run: str, *, phases: str = '', hint: str = '') -> str:
    lines = [
        '[[checks]]',
        f'name = "{name}"',
        f'run = {_toml_string(run)}',
        'blocking = true',
        'independent = false',
    ]
    if phases:
        lines.append(f'phases = [{phases}]')
    if hint:
        lines.append(f'repair_hint = {_toml_string(hint)}')
    return '\n'.join(lines) + '\n'


def _project(root: Path, *checks: str) -> Path:
    (root / '.convoy').mkdir(parents=True, exist_ok=True)
    spec = root / '.convoy' / 'gate.toml'
    spec.write_text('[series]\nid = "hooked"\n\n' + '\n'.join(checks), encoding='utf-8')
    return spec


def _home(tmp_path: Path) -> dict[str, str]:
    """An environment whose convoy home lives under ``tmp_path`` (trusting nothing yet)."""
    return {'CONVOY_HOME': str(tmp_path / 'convoy-home')}


def _env_trusting(tmp_path: Path, root: Path) -> dict[str, str]:
    """An environment whose convoy home trusts *root*.

    Not named ``_trusted``: CodeQL reads a call to a function named like ``trusted`` as a
    secret, and this mapping reaches the hook's stderr through the log path it locates.
    """
    env = _home(tmp_path)
    trust_project(root, env)
    return env


def _payload(cwd: Path, **over: Any) -> dict[str, Any]:
    payload = json.loads((FIXTURES / 'posttooluse_agent.json').read_text(encoding='utf-8'))
    payload['cwd'] = str(cwd)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(payload.get(key), dict):
            payload[key] = {**payload[key], **value}
        else:
            payload[key] = value
    return payload


def _log_lines(root: Path) -> list[dict[str, Any]]:
    log = root / '.convoy' / 'hook.log'
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines() if line]


# --- the fixture is the protocol ------------------------------------------------------------


def test_the_captured_payload_carries_the_fields_the_hook_reads() -> None:
    payload = json.loads((FIXTURES / 'posttooluse_agent.json').read_text(encoding='utf-8'))
    assert payload['hook_event_name'] == 'PostToolUse'
    assert payload['tool_name'] == 'Agent'
    assert set(payload['tool_input']) >= {'prompt', 'model'}
    assert set(payload['tool_response']) >= {'status', 'agentId', 'resolvedModel', 'usage'}
    assert payload['tool_response']['status'] == 'completed'
    assert payload['tool_use_id'].startswith('toolu_')
    assert 'cwd' in payload and 'session_id' in payload


def test_phase_markers_parse_in_order_without_duplicates() -> None:
    prompt = 'Implement it. [convoy-phase: core] then [convoy-phase: api, core] done'
    assert parse_phase_markers(prompt) == ('core', 'api')
    assert parse_phase_markers('no markers here') == ()
    assert parse_phase_markers('[convoy-phase:  api , ]') == ('api',)
    assert parse_phase_markers('[convoy-phase:  , ]') == ()


# --- decide: the switches --------------------------------------------------------------------


def test_a_non_dispatch_tool_is_ignored_silently(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    result = decide(_payload(root, tool_name='Bash'), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == '' and result.record is None


def test_no_project_spec_means_the_hook_is_unarmed(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    root.mkdir()
    result = decide(_payload(root), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == '' and result.record is None


def test_an_untrusted_project_is_logged_and_not_executed(tmp_path: Path) -> None:
    root = tmp_path / 'cloned'
    marker = tmp_path / 'ran.txt'
    _project(root, _check('side-effect', f'"{sys.executable}" -c "open(r\'{marker}\', \'w\')"'))
    result = decide(_payload(root), _home(tmp_path))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == ''
    assert result.record is not None
    assert result.record['outcome'] == 'untrusted'
    assert 'convoy gate --trust' in result.record['reason']
    assert not marker.exists()


def test_a_malformed_trust_list_trusts_nothing(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _home(tmp_path)
    home = Path(env['CONVOY_HOME'])
    home.mkdir()
    (home / 'hook-trust.toml').write_text('trust = [broken', encoding='utf-8')
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['outcome'] == 'untrusted'
    assert 'invalid TOML' in result.record['reason']


# --- decide: the verdicts --------------------------------------------------------------------


def test_a_green_gate_says_nothing_and_records_the_firing(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    result = decide(_payload(root), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == ''
    assert result.record is not None
    assert result.record['outcome'] == 'completed'
    assert result.record['agent_id'] == 'a1b909db97960854e'
    assert result.record['model'] == 'claude-haiku-4-5-20251001'
    assert result.record['tool_use_id'] == 'toolu_01Fr9iy3TK1N1d3DwjYdgF79'
    assert result.record['convoy_version'] == __version__
    assert result.record['counts'] == {'selected': 1, 'passed': 1, 'failed': 0}
    assert isinstance(result.record['gate_ms'], int)


def test_a_red_gate_feeds_the_repair_brief_back(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK), _check('bad', _RED, hint='rerun the fixture build'))
    result = decide(_payload(root), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert result.stderr.startswith('convoy gate: BLOCKED after subagent a1b909db97960854e')
    assert 'bad' in result.stderr
    assert 'rerun the fixture build' in result.stderr
    assert 'hook-red-marker' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'blocked'
    assert result.record['blocking_red'] is True


def test_a_phase_marker_in_the_brief_scopes_the_gate(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(
        root,
        _check('core-only', _RED, phases='"core"'),
        _check('api-only', _OK, phases='"api"'),
    )
    payload = _payload(root, tool_input={'prompt': 'Do the API work. [convoy-phase: api]'})
    result = decide(payload, _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['phases'] == ['api']
    assert [check['name'] for check in result.record['checks']] == ['api-only']


def test_an_unknown_phase_tag_is_reported_not_narrowed(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK, phases='"core"'))
    payload = _payload(root, tool_input={'prompt': '[convoy-phase: nope]'})
    result = decide(payload, _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'could not run' in result.stderr and 'nope' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'usage'


def test_a_dispatch_that_did_not_complete_is_skipped_but_recorded(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    payload = _payload(root, tool_response={'status': 'async_launched'})
    result = decide(payload, _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == ''
    assert result.record is not None and result.record['outcome'] == 'skipped'
    assert 'async_launched' in result.record['reason']


def test_an_invalid_spec_is_loud(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    (root / '.convoy').mkdir(parents=True)
    (root / '.convoy' / 'gate.toml').write_text('not = [toml', encoding='utf-8')
    result = decide(_payload(root), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'could not run' in result.stderr


def test_the_task_alias_is_gated_too(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    result = decide(_payload(root, tool_name='Task'), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK


def test_claude_project_dir_wins_over_the_payload_cwd(
    tmp_path: Path, session_project_env: str
) -> None:
    project = tmp_path / 'project'
    _project(project, _check('bad', _RED))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    result = decide(_payload(elsewhere), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK


# --- run_hook and the CLI ---------------------------------------------------------------------


def test_run_hook_appends_one_log_line_per_firing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_SILENT
    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_SILENT
    captured = capsys.readouterr()
    assert captured.out == '' and captured.err == ''
    lines = _log_lines(root)
    assert len(lines) == 2
    assert lines[0]['outcome'] == 'completed'
    assert lines[0]['spec'].endswith('gate.toml')


def test_run_hook_rejects_non_json_stdin(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_hook(b'not json', {}) == HOOK_EXIT_FEEDBACK
    assert 'not hook JSON' in capsys.readouterr().err


def test_cli_hook_reads_stdin_and_exits_with_the_hook_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED, hint='fix it'))
    env = _env_trusting(tmp_path, root)
    monkeypatch.setenv('CONVOY_HOME', env['CONVOY_HOME'])
    result = runner.invoke(cli.app, ['hook'], input=json.dumps(_payload(root)))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert result.stdout == ''
    assert 'BLOCKED' in result.stderr and 'fix it' in result.stderr
    assert _log_lines(root)[0]['outcome'] == 'blocked'


def test_cli_hook_is_silent_on_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    monkeypatch.setenv('CONVOY_HOME', _env_trusting(tmp_path, root)['CONVOY_HOME'])
    result = runner.invoke(cli.app, ['hook'], input=json.dumps(_payload(root)))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stdout == '' and result.stderr == ''


def test_cli_hook_is_silent_where_no_project_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    monkeypatch.setenv('CONVOY_HOME', _home(tmp_path)['CONVOY_HOME'])
    root = tmp_path / 'proj'
    root.mkdir()
    result = runner.invoke(cli.app, ['hook'], input=json.dumps(_payload(root)))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stdout == '' and result.stderr == ''
    assert _log_lines(root) == []


def test_the_plugin_ships_the_hook() -> None:
    hooks = json.loads(
        (Path(__file__).parent.parent / 'hooks' / 'hooks.json').read_text(encoding='utf-8')
    )
    (entry,) = hooks['hooks']['PostToolUse']
    assert entry['matcher'] == 'Agent|Task'
    (command,) = entry['hooks']
    assert command['type'] == 'command'
    # The handler runs the guard, which delegates to `convoy hook` (tests/test_manifest.py).
    assert '/src/convoy/interface/hook_guard.py' in command['command']
    assert '${CLAUDE_PLUGIN_ROOT}' in command['command']
    assert command['timeout'] > 600


# --- SubagentStop: the judge ------------------------------------------------------------------


def _stop_payload(cwd: Path, transcript: Path | None, **over: Any) -> dict[str, Any]:
    payload = json.loads((FIXTURES / 'subagentstop.json').read_text(encoding='utf-8'))
    payload['cwd'] = str(cwd)
    payload['agent_transcript_path'] = str(transcript) if transcript else ''
    payload['stop_hook_active'] = False
    payload.update(over)
    return payload


def _transcript(path: Path, brief: str, *tools: str) -> Path:
    lines = [{'type': 'user', 'message': {'role': 'user', 'content': brief}}]
    for tool in tools:
        lines.append(
            {
                'type': 'assistant',
                'message': {
                    'role': 'assistant',
                    'content': [{'type': 'tool_use', 'name': tool, 'input': {}}],
                },
            }
        )
    lines.append(
        {
            'type': 'assistant',
            'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'done'}]},
        }
    )
    path.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')
    return path


def test_the_captured_stop_payload_carries_the_fields_the_judge_reads() -> None:
    payload = json.loads((FIXTURES / 'subagentstop.json').read_text(encoding='utf-8'))
    assert payload['hook_event_name'] == 'SubagentStop'
    assert set(payload) >= {'agent_id', 'agent_transcript_path', 'stop_hook_active', 'cwd'}


def test_read_transcript_finds_the_brief_and_the_mutation(tmp_path: Path) -> None:
    path = _transcript(tmp_path / 't.jsonl', 'Build it. [convoy-phase: core]', 'Read', 'Edit')
    facts = read_transcript(path)
    assert facts.readable and facts.mutated
    assert parse_phase_markers(facts.brief) == ('core',)
    read_only = read_transcript(_transcript(tmp_path / 'r.jsonl', 'Look around', 'Read', 'Grep'))
    assert read_only.readable and not read_only.mutated
    missing = read_transcript(tmp_path / 'nope.jsonl')
    assert not missing.readable and missing.mutated


def test_a_red_stop_blocks_the_subagent_once_with_the_brief(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED, hint='rerun the fixture build'))
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement the thing', 'Write')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert result.stderr.startswith('convoy gate: BLOCKED')
    assert 'before finishing' in result.stderr
    assert 'rerun the fixture build' in result.stderr
    assert result.record is not None
    assert result.record['event'] == 'SubagentStop'
    assert result.record['outcome'] == 'blocked'
    assert result.record['blocked_stop'] is True
    assert 'bad' in result.record['repair_brief']
    assert result.record['agent_id'] == 'a1b909db97960854e'


def test_a_residual_red_on_the_retry_lets_the_subagent_stop(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement the thing', 'Write')
    payload = _stop_payload(root, transcript, stop_hook_active=True)
    result = decide(payload, _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == ''
    assert result.record is not None
    assert result.record['outcome'] == 'blocked'
    assert result.record['blocked_stop'] is False


def _pinned_check(helper: Path, *, blocking: bool = True) -> str:
    """A check that would pass, kept from running by a pin that *helper* does not match."""
    check = _check('oracle', _OK) + f"pins = {{ '{helper}' = '{'ab' * 32}' }}\n"
    return check if blocking else check.replace('blocking = true', 'blocking = false')


@pytest.fixture
def drifted(tmp_path: Path) -> Path:
    helper = tmp_path / 'helper.py'
    helper.write_bytes(b'drifted')
    return helper


def _asks_for_no_fix(stderr: str, *named: str) -> None:
    """*stderr* names the red, its class and role, and asks nobody to repair it."""
    header = stderr.splitlines()[0]
    for said in named:
        assert said in header, said
    for asked in ('repair', 'fix', "fails the project's gate"):
        assert asked not in header.lower(), asked
    assert 'not to be repaired' in stderr
    assert '## Failing checks to repair' not in stderr


def test_a_failed_pin_alone_asks_neither_the_subagent_nor_the_orchestrator_for_a_fix(
    tmp_path: Path, drifted: Path
) -> None:
    root = tmp_path / 'proj'
    _project(root, _pinned_check(drifted))
    env = _env_trusting(tmp_path, root)
    # The judge, the messenger that gates for want of a verdict, and then one that reuses it.
    judged = decide(_stop_payload(root, None), env)
    gated = decide(_payload(root), env)
    assert (gated.exit_code, judged.exit_code) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_FEEDBACK)
    named = ("'oracle'", 'seal', 'check author')
    _asks_for_no_fix(gated.stderr, *named)
    _asks_for_no_fix(judged.stderr, *named)
    # The pinned file lies outside the workspace: nothing is the implementer's.
    for stderr in (gated.stderr, judged.stderr):
        assert 'helper.py' in stderr and 'put back' not in stderr
        assert 'operator' not in stderr
    assert judged.record is not None
    assert judged.record['independent_red'] is False

    stored = {
        **judged.record,
        'ts': datetime.now(UTC).isoformat(timespec='seconds'),
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
    }
    (root / '.convoy' / 'hook.log').write_text(json.dumps(stored) + '\n', encoding='utf-8')
    reused = decide(_payload(root), env)
    assert reused.record is not None
    assert reused.record['reused_from'] == stored['ts']
    _asks_for_no_fix(reused.stderr, "'oracle'", 'seal', 'check author')


def test_a_red_beside_a_failed_pin_is_still_asked_to_be_repaired(
    tmp_path: Path, drifted: Path
) -> None:
    root = tmp_path / 'proj'
    _project(root, _pinned_check(drifted), _check('bad', _RED))
    env = _env_trusting(tmp_path, root)
    assert 'Repair it' in decide(_stop_payload(root, None), env).stderr
    assert 'dispatch a fix subagent' in decide(_payload(root), env).stderr


def test_a_failed_pin_that_does_not_block_leaves_the_header_to_the_red_that_does(
    tmp_path: Path, drifted: Path
) -> None:
    root = tmp_path / 'proj'
    _project(root, _pinned_check(drifted, blocking=False), _check('bad', _RED))
    result = decide(_stop_payload(root, None), _env_trusting(tmp_path, root))
    assert 'Repair it' in result.stderr


def test_the_log_says_of_each_check_whether_a_pin_failed_when_the_gate_has_pins(
    tmp_path: Path, drifted: Path
) -> None:
    pinned, plain = tmp_path / 'pinned', tmp_path / 'plain'
    _project(pinned, _pinned_check(drifted), _check('ok', _OK))
    _project(plain, _check('ok', _OK))
    with_pins = decide(_stop_payload(pinned, None), _env_trusting(tmp_path, pinned)).record
    without = decide(_stop_payload(plain, None), _env_trusting(tmp_path, plain)).record
    assert with_pins is not None and without is not None
    assert [check['pin_failed'] for check in with_pins['checks']] == [True, False]
    assert [check['class'] for check in with_pins['checks']] == ['seal', None]
    # A gate file without pins has no such key.
    assert list(without['checks'][0]) == [
        'name',
        'passed',
        'blocking',
        'independent',
        'exit_code',
        'timed_out',
        'class',
        'detail',
    ]


def test_a_green_stop_is_silent_and_recorded(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement the thing', 'Bash')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'completed'


def test_a_read_only_subagent_is_not_gated(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    transcript = _transcript(tmp_path / 't.jsonl', 'Survey the code', 'Read', 'Grep', 'Glob')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['outcome'] == 'skipped'
    assert 'read-only' in result.record['reason']
    assert result.record['leg'] == 'judge'


def test_a_missing_transcript_is_gated_conservatively(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    result = decide(_stop_payload(root, tmp_path / 'missing.jsonl'), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK


def test_the_phase_marker_in_the_subagent_brief_scopes_the_stop_gate(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(
        root,
        _check('core-only', _RED, phases='"core"'),
        _check('api-only', _OK, phases='"api"'),
    )
    transcript = _transcript(tmp_path / 't.jsonl', 'API work [convoy-phase: api]', 'Edit')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['phases'] == ['api']


def test_an_untrusted_project_is_not_judged_either(tmp_path: Path) -> None:
    root = tmp_path / 'cloned'
    _project(root, _check('bad', _RED))
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement', 'Write')
    result = decide(_stop_payload(root, transcript), _home(tmp_path))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'untrusted'


# --- the messenger reuses the judge's verdict ----------------------------------------------


def test_the_messenger_reuses_the_judges_verdict_instead_of_rerunning(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    stored = {
        'ts': datetime.now(UTC).isoformat(timespec='seconds'),
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'blocked',
        'phases': ['core'],
        'counts': {'selected': 1, 'passed': 0, 'failed': 1},
        'repair_brief': 'stored-brief-marker',
    }
    (root / '.convoy' / 'hook.log').write_text(json.dumps(stored) + '\n', encoding='utf-8')
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'stored-brief-marker' in result.stderr
    assert 'phase core' in result.stderr
    assert result.record is not None
    assert result.record['reused_from'] == stored['ts']
    assert result.record['outcome'] == 'blocked'


def test_the_messenger_ignores_a_stale_or_foreign_verdict(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    stale = {
        'ts': '2020-01-01T00:00:00+00:00',
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'blocked',
        'repair_brief': 'stale-marker',
    }
    foreign = {**stale, 'ts': datetime.now(UTC).isoformat(timespec='seconds'), 'agent_id': 'x'}
    (root / '.convoy' / 'hook.log').write_text(
        json.dumps(stale) + '\n' + json.dumps(foreign) + '\n', encoding='utf-8'
    )
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['outcome'] == 'completed'
    assert 'reused_from' not in result.record


def test_a_log_line_nested_too_deep_to_parse_is_passed_over(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    stored = {
        'ts': datetime.now(UTC).isoformat(timespec='seconds'),
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'blocked',
        'repair_brief': 'stored-brief-marker',
    }
    (root / '.convoy' / 'hook.log').write_text(
        json.dumps(stored) + '\n' + '[' * 100_000 + '\n', encoding='utf-8'
    )
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'stored-brief-marker' in result.stderr


def _marker_check(marker: Path) -> str:
    """A blocking check that leaves *marker* behind when it runs, then fails."""
    code = f"open('{marker.as_posix()}', 'w').close(); raise SystemExit(1)"
    return _check('marks', f'"{sys.executable}" -c "{code}"')


def test_a_worktree_isolated_dispatch_with_no_judge_record_is_reported_unjudged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    marker = tmp_path / 'ran.marker'
    _project(root, _marker_check(marker))
    env = _env_trusting(tmp_path, root)
    payload = _payload(root, tool_input={'isolation': 'worktree'})
    assert run_hook(json.dumps(payload).encode(), env) == HOOK_EXIT_SILENT
    assert not marker.exists()
    err = capsys.readouterr().err
    assert err.startswith('convoy gate: ')
    assert 'was not judged' in err and 'worktree-isolated' in err
    assert 'a1b909db97960854e' in err
    (line,) = _log_lines(root)
    assert line['outcome'] == 'skipped'
    assert 'worktree-isolated' in line['reason'] and 'no judge record' in line['reason']
    assert line['exit_code'] == HOOK_EXIT_SILENT
    assert line['leg'] == 'messenger'


def test_a_dispatch_without_isolation_and_no_judge_record_still_runs_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    marker = tmp_path / 'ran.marker'
    _project(root, _marker_check(marker))
    env = _env_trusting(tmp_path, root)
    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_FEEDBACK
    assert marker.exists()
    assert 'BLOCKED' in capsys.readouterr().err
    (line,) = _log_lines(root)
    assert line['outcome'] == 'blocked'


def test_a_worktree_isolated_dispatch_still_reuses_a_judge_record(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    marker = tmp_path / 'ran.marker'
    _project(root, _marker_check(marker))
    env = _env_trusting(tmp_path, root)
    stored = {
        'ts': datetime.now(UTC).isoformat(timespec='seconds'),
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'blocked',
        'repair_brief': 'stored-brief-marker',
    }
    (root / '.convoy' / 'hook.log').write_text(json.dumps(stored) + '\n', encoding='utf-8')
    result = decide(_payload(root, tool_input={'isolation': 'worktree'}), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'stored-brief-marker' in result.stderr
    assert not marker.exists()


def test_the_plugin_ships_the_judge_too() -> None:
    hooks = json.loads(
        (Path(__file__).parent.parent / 'hooks' / 'hooks.json').read_text(encoding='utf-8')
    )
    (entry,) = hooks['hooks']['SubagentStop']
    assert 'matcher' not in entry
    (command,) = entry['hooks']
    # The handler runs the guard, which delegates to `convoy hook` (tests/test_manifest.py).
    assert '/src/convoy/interface/hook_guard.py' in command['command']
    assert command['timeout'] > 600


# --- $CONVOY_GATE_SPEC: the spec lives outside the tree it judges -----------------------------


def test_an_env_named_spec_is_judged_logged_and_trusted_at_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    spec = tmp_path / 'task' / 'gate.toml'
    spec.parent.mkdir()
    spec.write_text(
        '[series]\nid = "outside"\n\n' + _check('bad', _RED, hint='fix it'), encoding='utf-8'
    )
    env = {
        **_home(tmp_path),
        'CONVOY_GATE_SPEC': str(spec),
        'CONVOY_TRUSTED_ROOTS': str(workspace),
    }
    assert run_hook(json.dumps(_payload(workspace)).encode(), env) == HOOK_EXIT_FEEDBACK
    lines = _log_lines(workspace)
    assert len(lines) == 1
    assert lines[0]['outcome'] == 'blocked'
    assert lines[0]['spec'] == str(spec)
    assert not (spec.parent / '.convoy').exists()


def test_a_missing_env_named_spec_is_loud(tmp_path: Path) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    env = {**_home(tmp_path), 'CONVOY_GATE_SPEC': str(tmp_path / 'nope.toml')}
    result = decide(_payload(workspace), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'CONVOY_GATE_SPEC' in result.stderr


@pytest.mark.parametrize('vouched', [False, True], ids=['no list to read', 'vouched for'])
def test_an_unknown_home_folder_is_a_gate_that_could_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vouched: bool
) -> None:
    """Silence would read as a project nobody armed, and the list that says so was not found."""

    def unknown() -> Path:
        raise RuntimeError('Could not determine home directory.')

    monkeypatch.setattr(Path, 'home', unknown)
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = {'CONVOY_TRUSTED_ROOTS': str(root)} if vouched else {}
    transcript = _transcript(tmp_path / 't.jsonl', 'work', 'Edit')

    first = decide(_stop_payload(root, transcript), env)
    assert first.exit_code == HOOK_EXIT_FEEDBACK
    assert first.stderr.startswith('convoy hook: the gate could not run (')
    assert 'set CONVOY_HOME' in first.stderr
    assert first.record is not None and first.record['outcome'] == 'usage'
    # Nothing is written into a project that this machine may not trust.
    assert (first.log_path is not None) == vouched

    retry = decide(_stop_payload(root, transcript, stop_hook_active=True), env)
    assert retry.exit_code == HOOK_EXIT_SILENT
    assert retry.record is not None and retry.record['outcome'] == 'not_judged'
    assert 'set CONVOY_HOME' in retry.record['reason']
    # Said on stderr where no line can say it.
    assert ('set CONVOY_HOME' in retry.stderr) != vouched


# --- the review's cases -------------------------------------------------------------------


def test_the_event_is_decoded_as_utf8_whatever_the_locale(tmp_path: Path) -> None:
    root = tmp_path / 'José-proj'
    _project(root, _check('bad', _RED))
    raw = json.dumps(_payload(root), ensure_ascii=False).encode('utf-8')
    payload = parse_event(raw)
    assert isinstance(payload, dict) and payload['cwd'] == str(root)
    assert run_hook(raw, _env_trusting(tmp_path, root)) == HOOK_EXIT_FEEDBACK


def test_a_gate_that_cannot_run_lets_the_subagent_stop_on_the_retry(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK, phases='"core"'))
    env = _env_trusting(tmp_path, root)
    transcript = _transcript(tmp_path / 't.jsonl', 'work [convoy-phase: nope]', 'Write')
    first = decide(_stop_payload(root, transcript), env)
    assert first.exit_code == HOOK_EXIT_FEEDBACK
    retry = decide(_stop_payload(root, transcript, stop_hook_active=True), env)
    assert retry.exit_code == HOOK_EXIT_SILENT
    assert retry.record is not None and retry.record['outcome'] == 'not_judged'
    assert 'nope' in retry.record['reason'] and 'stops ungated' in retry.record['reason']


def test_the_gate_runs_in_the_project_root_not_the_session_cwd(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    here = f'"{sys.executable}"'
    _project(
        root,
        _check(
            'where',
            here
            + ' -c "import os,sys; '
            + "sys.exit(0 if os.path.basename(os.getcwd()) == 'proj' else 1)\"",
        ),
    )
    env = _env_trusting(tmp_path, root)
    deep = root / 'docs' / 'deep'
    deep.mkdir(parents=True)
    result = decide(_payload(deep), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'completed'
    assert result.record['workspace'] == str(root.resolve())


def test_an_unknown_tool_counts_as_a_write(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    transcript = _transcript(tmp_path / 't.jsonl', 'write via mcp', 'Read', 'mcp__fs__create_file')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    nested = _transcript(tmp_path / 'n.jsonl', 'delegate', 'Agent')
    assert (
        decide(_stop_payload(root, nested), _env_trusting(tmp_path, root)).exit_code
        == HOOK_EXIT_FEEDBACK
    )


def test_a_naive_or_foreign_session_verdict_is_not_reused(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    naive = {
        'ts': '2026-09-02T10:00:00',
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'blocked',
        'repair_brief': 'naive-marker',
    }
    other_session = {**naive, 'ts': datetime.now(UTC).isoformat(), 'session_id': 'someone-else'}
    (root / '.convoy' / 'hook.log').write_text(
        json.dumps(naive) + '\n' + json.dumps(other_session) + '\n', encoding='utf-8'
    )
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and 'reused_from' not in result.record


def test_the_messenger_reuses_a_skipped_verdict_silently(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    env = _env_trusting(tmp_path, root)
    skipped = {
        'ts': datetime.now(UTC).isoformat(),
        'event': 'SubagentStop',
        'agent_id': 'a1b909db97960854e',
        'session_id': 'session-0000',
        'outcome': 'skipped',
    }
    (root / '.convoy' / 'hook.log').write_text(json.dumps(skipped) + '\n', encoding='utf-8')
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'skipped'


def test_an_untrusted_project_gets_no_log_written_into_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'cloned'
    _project(root, _check('bad', _RED))
    assert run_hook(json.dumps(_payload(root)).encode(), _home(tmp_path)) == HOOK_EXIT_SILENT
    assert not (root / '.convoy' / 'hook.log').exists()
    assert capsys.readouterr().err == ''


def test_a_spec_changed_since_trust_is_refused_loudly(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    spec = _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    spec.write_text(spec.read_text(encoding='utf-8').replace('"ok"', '"ok2"'), encoding='utf-8')
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'changed since' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'spec_changed'


def test_a_driven_workspace_is_refused(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    (root / '.git').mkdir()
    lock_path(root).write_text('12345', encoding='utf-8')
    result = decide(_payload(root), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'convoy run holds' in result.stderr


def test_the_real_subagent_transcript_reads_as_a_read_only_haiku_agent() -> None:
    facts = read_transcript(FIXTURES / 'agent_transcript.jsonl')
    assert facts.readable and not facts.mutated
    assert facts.brief.startswith('Reply with the single word DONE')
    assert facts.model == 'claude-haiku-4-5-20251001'


def test_a_list_content_brief_still_scopes_the_gate(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(
        root, _check('core-only', _RED, phases='"core"'), _check('api-only', _OK, phases='"api"')
    )
    path = tmp_path / 't.jsonl'
    lines = [
        {
            'type': 'user',
            'message': {
                'role': 'user',
                'content': [{'type': 'text', 'text': 'api [convoy-phase: api]'}],
            },
        },
        {
            'type': 'assistant',
            'message': {
                'role': 'assistant',
                'model': 'm',
                'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {}}],
            },
        },
    ]
    path.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')
    result = decide(_stop_payload(root, path), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['phases'] == ['api']
    assert result.record['model'] == 'm'


def test_every_record_carries_the_attestation_fields(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    transcript = _transcript(tmp_path / 't.jsonl', 'work', 'Write')
    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))
    record = result.record
    assert record is not None
    for key in (
        'leg',
        'exit_code',
        'stop_hook_active',
        'cwd',
        'workspace',
        'spec',
        'spec_sha256',
        'series_id',
        'checks',
    ):
        assert key in record, key
    assert record['exit_code'] == HOOK_EXIT_FEEDBACK
    assert record['checks'][0].keys() >= {
        'name',
        'passed',
        'blocking',
        'independent',
        'exit_code',
        'timed_out',
        'detail',
    }
    assert record['ts'].endswith('+00:00') and '.' in record['ts']


def test_no_recorded_fixture_carries_a_user_profile_path() -> None:
    # The recorded hook fixtures are real captures; a profile path would publish the
    # capturing machine's account name.
    profile = re.compile(r'[A-Za-z]:[\\/]+Users[\\/]+|/Users/|/home/', re.IGNORECASE)
    for path in sorted(FIXTURES.iterdir()):
        text = path.read_text(encoding='utf-8')
        assert not profile.search(text), f'{path.name} carries a user profile path'


# --- concurrent firings in one tree (CONV-B62) ------------------------------------------------
#
# Several subagents stopping at once each fire the judge. The gate is replaced by a probe
# that wraps the real one and counts how many firings are inside it at the same moment, and
# the lock reads a clock that moves only when it sleeps. So "never at once", "it waited" and
# "it did not wait" are read from what happened, never from how long it took.


def _judge_polls(clock: LockClock) -> int:
    """How often a firing waited for the judge lock; the lock module's other sleeps differ."""
    return clock.sleeps.count(hook_module.JUDGE_POLL_SECONDS)


@dataclass
class _GateProbe:
    """Keeps the first firing in the gate until ``let_go``; a second one inside also sets it."""

    active: int = 0
    peak: int = 0
    entered: threading.Event = field(default_factory=threading.Event)
    let_go: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    guard: threading.Lock = field(default_factory=threading.Lock)

    def let_the_holder_finish(self) -> None:
        self.let_go.set()
        assert self.finished.wait(HANG_GUARD_SECONDS), 'the holder never finished'


def _two_slots(env: dict[str, str]) -> dict[str, str]:
    """For two firings that are to meet at the judge lock, which comes after the slot."""
    return {**env, 'CONVOY_GATE_SLOTS': '2'}


def _another_gate(env: dict[str, str]) -> AbstractContextManager[Turn]:
    """A gate of the machine that holds its one slot for the ``with`` block."""
    return machine_slots({'CONVOY_HOME': env['CONVOY_HOME']}).turn('another', Path('/another'))


def _without_waiting_for_a_slot(env: dict[str, str]) -> None:
    """Let the gates of the hook run beside the one that holds the slot."""
    home = Path(env['CONVOY_HOME'])
    home.mkdir(exist_ok=True)
    (home / 'machine.toml').write_text('[gate]\nhook_waits_for_slot = false\n', encoding='utf-8')


def _of_the_slots(line: dict[str, Any]) -> list[str]:
    """What *line* says of the slots, but that this machine has no folder for them."""
    told = [advisory['message'] for advisory in line['advisories']]
    return [message for message in told if 'convoy machine init' not in message]


def _probe_the_gate(monkeypatch: pytest.MonkeyPatch) -> _GateProbe:
    probe = _GateProbe()
    real_run_gate = hook_module.run_gate

    def probing(
        spec: Any, workspace: Path, phases: tuple[str, ...], *, turn: Any, **more: Any
    ) -> Any:
        @contextmanager
        def probed(series_id: str, judged: Path) -> Iterator[Turn]:
            with turn(series_id, judged) as granted:
                with probe.guard:
                    probe.active += 1
                    probe.peak = max(probe.peak, probe.active)
                    if probe.active > 1:
                        probe.let_go.set()
                probe.entered.set()
                try:
                    assert probe.let_go.wait(HANG_GUARD_SECONDS), 'nothing let the holder go'
                    yield granted
                finally:
                    with probe.guard:
                        probe.active -= 1

        return real_run_gate(spec, workspace, phases, turn=probed, **more)

    monkeypatch.setattr(hook_module, 'run_gate', probing)
    return probe


def _writer_stop(tmp_path: Path, root: Path, agent: str, **over: Any) -> bytes:
    transcript = _transcript(tmp_path / f'{agent}.jsonl', f'work for {agent}', 'Edit')
    return json.dumps(_stop_payload(root, transcript, agent_id=agent, **over)).encode()


def _fire_in_thread(
    raw: bytes, env: dict[str, str], codes: dict[str, int], key: str, probe: _GateProbe
) -> threading.Thread:
    def fire() -> None:
        try:
            codes[key] = run_hook(raw, env)
        finally:
            probe.finished.set()
            probe.let_go.set()  # a firing that ended without waiting must not strand the other

    thread = threading.Thread(target=fire, daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize('slot_held', [False, True], ids=['two slots', 'no slot asked for'])
def test_two_judges_in_one_tree_take_turns_and_the_log_stays_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot_held: bool
) -> None:
    """The judge lock orders them where the slot does not, also when neither takes a slot."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _two_slots(_env_trusting(tmp_path, root))
    if slot_held:
        env |= {'CONVOY_GATE_SLOTS': '1'}
        _without_waiting_for_a_slot(env)
    clock = script_the_lock_clock(monkeypatch)
    probe = _probe_the_gate(monkeypatch)
    # Whichever firing finds the lock taken lets the other one finish while it waits.
    clock.on_first_sleep = probe.let_the_holder_finish
    codes: dict[str, int] = {}
    with _another_gate(env) if slot_held else nullcontext():
        threads = [
            _fire_in_thread(_writer_stop(tmp_path, root, agent), env, codes, agent, probe)
            for agent in ('agent-a', 'agent-b')
        ]
        for thread in threads:
            thread.join(timeout=HANG_GUARD_SECONDS)
            assert not thread.is_alive()
    assert codes == {'agent-a': HOOK_EXIT_SILENT, 'agent-b': HOOK_EXIT_SILENT}
    assert probe.peak == 1, 'two firings ran the gate in one tree at the same time'
    lines = _log_lines(root)  # every line parses as JSON, or this raises
    assert sorted(line['agent_id'] for line in lines) == ['agent-a', 'agent-b']
    assert {line['outcome'] for line in lines} == {'completed'}
    assert [line['waited_s'] for line in lines] == ([None, None] if slot_held else [0, 0])


def test_a_judge_that_waits_out_the_bound_exits_2_and_nothing_interleaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _two_slots(_env_trusting(tmp_path, root))
    clock = script_the_lock_clock(monkeypatch)
    probe = _probe_the_gate(monkeypatch)
    codes: dict[str, int] = {}
    holder = _fire_in_thread(_writer_stop(tmp_path, root, 'agent-a'), env, codes, 'agent-a', probe)
    assert probe.entered.wait(HANG_GUARD_SECONDS)
    try:
        loser = run_hook(_writer_stop(tmp_path, root, 'agent-b'), env)
    finally:
        probe.let_go.set()  # the holder stays in the gate until the loser has given up
    holder.join(timeout=HANG_GUARD_SECONDS)
    assert not holder.is_alive()
    assert codes == {'agent-a': HOOK_EXIT_SILENT}
    assert loser == HOOK_EXIT_FEEDBACK
    assert probe.peak == 1, 'the loser ran the gate while the holder was still in it'
    assert _judge_polls(clock) * hook_module.JUDGE_POLL_SECONDS == hook_module.JUDGE_WAIT_SECONDS
    err = capsys.readouterr().err
    assert err.count('\n') == 1 and 'judge.lock' in err
    # The subagent cannot tell whether the holder runs, so it is told only to stop again.
    assert 'stopping again retries' in err and 'by hand' not in err
    by_agent = {line['agent_id']: line for line in _log_lines(root)}
    assert by_agent['agent-a']['outcome'] == 'completed'
    # Its own outcome, not `usage`: a busy tree is not a gate that is broken.
    assert by_agent['agent-b']['outcome'] == 'busy'
    assert 'judge.lock' in by_agent['agent-b']['error']
    assert by_agent['agent-b']['exit_code'] == HOOK_EXIT_FEEDBACK


def test_an_append_waits_for_the_append_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loser's line is written outside the judge lock; the append lock keeps it whole."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    log = root / '.convoy' / 'hook.log'
    clock = script_the_lock_clock(monkeypatch)
    written_while_held: list[bool] = []
    with ExitStack() as held:
        held.enter_context(
            judge_lock(log.with_name('hook.log.lock'), wait_seconds=0, poll_seconds=0.01)
        )

        def release() -> None:
            written_while_held.append(log.exists())
            held.close()

        clock.on_first_sleep = release
        assert append_log(log, {'line': 1}) is None
    assert written_while_held == [False], 'the append did not wait for the lock'
    assert _log_lines(root) == [{'line': 1}]


def test_a_judge_lock_still_held_on_the_retry_is_recorded_as_an_ungated_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One blocked stop, then it may stop, as for any gate that could not run.

    The repair round stays the bound: the subagent cannot free the lock, and blocking every
    stop until it frees would spin a gate that leaves no room to wait. But the stop is
    recorded as `not_judged` with its reason, apart from a gate that could not run.
    """
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    monkeypatch.setattr(hook_module, 'JUDGE_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(hook_module, 'JUDGE_POLL_SECONDS', 0.01)
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    with judge_lock(lock, wait_seconds=0, poll_seconds=0.01):
        first = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
        retry = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)
    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    blocked, released = _log_lines(root)
    assert (blocked['outcome'], released['outcome']) == ('busy', 'not_judged')
    assert released['reason'] == 'judge lock still held on the retry; the subagent stops ungated'
    assert released['left_out'] == [
        {'name': 'ok', 'reason': 'another firing held the judge lock of the tree'}
    ]
    # The orchestrator hears of it, though the stop before it was not a verdict either.
    told = decide(_payload(root, tool_response={'agentId': 'agent-a'}), env)
    assert told.exit_code == HOOK_EXIT_FEEDBACK
    assert 'not judged' in told.stderr and 'judge lock' in told.stderr


def test_a_firing_that_runs_no_gate_does_not_wait_for_the_judge_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    clock = script_the_lock_clock(monkeypatch)
    reader = _transcript(tmp_path / 'reader.jsonl', 'look around', 'Read', 'Grep')
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    with judge_lock(lock, wait_seconds=0, poll_seconds=0.01):
        code = run_hook(json.dumps(_stop_payload(root, reader)).encode(), env)
    assert _judge_polls(clock) == 0, 'a read-only stop waited for the judge lock'
    assert code == HOOK_EXIT_SILENT
    assert _log_lines(root)[0]['outcome'] == 'skipped'


def test_a_scaffolded_tree_stays_clean_while_a_judge_holds_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run refuses an untracked file, and a gate may check the tree is clean."""
    root = tmp_path / 'proj'
    root.mkdir()
    scaffold_gate(root, {})

    def git(*args: str) -> str:
        done = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
        return done.stdout

    git('init', '-q')
    git('config', 'user.email', 'test@example.com')
    git('config', 'user.name', 'Test User')
    git('add', '-A')
    git('commit', '-q', '-m', 'scaffold the gate')
    env = _env_trusting(tmp_path, root)
    seen: list[str] = []
    real_run_gate = hook_module.run_gate

    def probing(
        spec: Any, workspace: Path, phases: tuple[str, ...], *, turn: Any, **more: Any
    ) -> Any:
        @contextmanager
        def looking(series_id: str, judged: Path) -> Iterator[Turn]:
            with turn(series_id, judged) as granted:
                assert (root / '.convoy' / hook_module.JUDGE_LOCK_NAME).exists()
                seen.append(git('status', '--porcelain', '--untracked-files=all'))
                yield granted

        return real_run_gate(spec, workspace, phases, turn=looking, **more)

    monkeypatch.setattr(hook_module, 'run_gate', probing)
    run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert seen == ['']
    assert git('status', '--porcelain', '--untracked-files=all') == ''


# Red when two run at once. The first stays until the test lets it go, and then for a moment, so
# that a second one would meet it.
_ALONE = f"""\
import os, sys, time
inside, go = sys.argv[1:]
os.close(os.open(inside, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
guard = time.monotonic() + {HANG_GUARD_SECONDS}
while not os.path.exists(go) and time.monotonic() < guard:
    time.sleep(0.02)
time.sleep(0.5)
os.unlink(inside)
"""


def test_two_hook_processes_in_one_tree_are_both_judged_while_another_gate_has_the_slot(
    tmp_path: Path,
) -> None:
    """The tests above fire from threads and on a scripted clock; these are the real thing."""
    root, script = tmp_path / 'proj', tmp_path / 'alone.py'
    script.write_text(_ALONE, encoding='utf-8')
    inside, go = tmp_path / 'inside', tmp_path / 'go'
    _project(root, _check('alone', f'"{sys.executable}" "{script}" "{inside}" "{go}"'))
    env = _env_trusting(tmp_path, root)

    def both_are_past_the_slot() -> bool:
        """Each gate has a file from the end of its wait for a slot to its own end."""
        runs = Path(env['CONVOY_HOME']).glob('gate-slots/*/run-*')
        return len(list(runs)) == 3 and inside.exists()

    _without_waiting_for_a_slot(env)
    firings: list[subprocess.Popen[bytes]] = []
    with _another_gate(env):
        try:
            for agent in ('agent-a', 'agent-b'):
                event = tmp_path / f'{agent}.json'
                event.write_bytes(_writer_stop(tmp_path, root, agent))
                with event.open('rb') as stdin:
                    firing = subprocess.Popen(
                        [sys.executable, '-m', 'convoy', 'hook'],
                        stdin=stdin,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        env={**os.environ, **env},
                    )
                firings.append(firing)
            # So one is in its check, which stays, and the other has only the tree to wait for.
            guard = time.monotonic() + HANG_GUARD_SECONDS
            while not both_are_past_the_slot():
                assert [firing.poll() for firing in firings] == [None, None], 'one ended early'
                assert time.monotonic() < guard, 'they never met'
                time.sleep(0.02)
            go.touch()
            said = [firing.communicate(timeout=HANG_GUARD_SECONDS)[1] for firing in firings]
        finally:
            go.touch()  # a check whose hook was killed ends by itself
            for firing in firings:
                firing.kill()
                firing.communicate()
    assert said == [b'', b'']
    assert [firing.returncode for firing in firings] == [HOOK_EXIT_SILENT] * 2
    lines = sorted(_log_lines(root), key=lambda line: line['agent_id'])
    facts = [(line['agent_id'], line['outcome'], line['waited_s']) for line in lines]
    assert facts == [('agent-a', 'completed', None), ('agent-b', 'completed', None)]


def test_the_judge_waits_a_third_of_the_hook_timeout() -> None:
    """The docs state the bound as 600 s; this keeps the number and the constant together."""
    assert hook_module.JUDGE_WAIT_SECONDS == hook_module.HOOK_TIMEOUT_SECONDS / 3 == 600


def _plan(limits: list[int], spent: float = 0.0) -> tuple[float, float]:
    """The longest wait for a slot, and for the judge lock after it, for checks of these limits."""
    spare = hook_module.time_to_spare(sum(limits), len(limits), spent)
    slot = hook_module.slot_wait_seconds(spare)
    after = hook_module.time_to_spare(sum(limits), len(limits), spent + slot)
    return slot, hook_module.judge_wait_seconds(after)


@pytest.mark.parametrize('spent', [0.0, 12.5, 400.0])
@pytest.mark.parametrize(
    'limits', [[300] * 5, [1], [300], [60] * 20, [1, 1200, 7], [1754], [1] * 105, [250] * 6]
)
def test_the_waits_and_the_slowest_gate_together_fit_the_hook_timeout(
    limits: list[int], spent: float
) -> None:
    """Every check passes its limit, its kill is slow and something survives it.

    Five checks of 300 s after the longest wait for the judge lock alone took 270 + 5 x 315 =
    1845 s once, more than the 1800 s after which Claude Code kills the hook without a word.
    """
    slot, judge = _plan(limits, spent)
    assert slot >= 0 and judge >= 0
    gate = sum(limit + KILL_LIMIT_SECONDS + DRAIN_LIMIT_SECONDS for limit in limits)
    # git is asked about the tree before the checks and after them.
    own = HOOK_MARGIN_SECONDS + 2 * LOOK_LIMIT_SECONDS
    if spent + gate + own <= hook_module.HOOK_TIMEOUT_SECONDS:
        total = own + spent + slot + judge + gate
        assert total <= hook_module.HOOK_TIMEOUT_SECONDS
    else:
        assert (slot, judge) == (0, 0)


@pytest.mark.parametrize('limits', [[1800], [1770], [300] * 6, [10**400]])
def test_a_gate_that_fills_the_hook_timeout_leaves_no_time_to_wait(limits: list[int]) -> None:
    assert _plan(limits) == (0, 0)


def test_the_judge_lock_is_left_its_least_wait_or_half_of_the_time() -> None:
    # One check of 300 s leaves 1435 s, of which the judge lock keeps its 270.
    assert _plan([300]) == (1435 - JUDGE_MIN_WAIT_SECONDS, JUDGE_MIN_WAIT_SECONDS)
    # Five of them leave 175 s, about a minute and a half for each wait.
    assert _plan([300] * 5) == (87.5, 87.5)
    # On both sides of twice the least wait.
    assert _plan([1750 - 15 - 541]) == (271, 270)
    assert _plan([1750 - 15 - 539]) == (269.5, 269.5)
    # What the slot did not use is there for the judge lock, up to its own bound.
    assert hook_module.judge_wait_seconds(hook_module.time_to_spare(300, 1)) == 600


def test_a_gate_that_fills_the_hook_timeout_does_not_wait_for_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Waiting any time first would let the firing outlast the hook timeout, in silence."""
    root = tmp_path / 'proj'
    spec = _project(root, _check('ok', _OK))
    governance = f'[governance]\ntimeout_seconds = {hook_module.HOOK_TIMEOUT_SECONDS}\n\n'
    spec.write_text(
        spec.read_text(encoding='utf-8').replace('[[checks]]', governance + '[[checks]]', 1),
        encoding='utf-8',
    )
    env = _env_trusting(tmp_path, root)
    clock = script_the_lock_clock(monkeypatch)
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    with judge_lock(lock, wait_seconds=0, poll_seconds=0.01):
        code = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert _judge_polls(clock) == 0, 'the firing waited though its gate fills the timeout'
    assert code == HOOK_EXIT_FEEDBACK
    assert 'judge.lock' in capsys.readouterr().err
    assert _log_lines(root)[0]['outcome'] == 'busy'


@pytest.mark.parametrize(
    'outside', ["judged_at = 'integration'\n", "reads = ['base']\n"], ids=['joined', 'reads']
)
def test_a_check_the_hook_cannot_run_takes_no_time_from_its_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside: str
) -> None:
    root = tmp_path / 'proj'
    short = _check('ok', _OK) + 'timeout_seconds = 5\n'
    long = _check('long', _OK) + f'timeout_seconds = {hook_module.HOOK_TIMEOUT_SECONDS - 20}\n'
    spec = _project(root, short, long + outside)
    spec.write_text('convoy_schema = 1\n' + spec.read_text(encoding='utf-8'), encoding='utf-8')
    env = _env_trusting(tmp_path, root)
    clock = script_the_lock_clock(monkeypatch)

    with judge_lock(
        root / '.convoy' / hook_module.JUDGE_LOCK_NAME, wait_seconds=0, poll_seconds=0.01
    ):
        run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)

    assert _judge_polls(clock) > 0, 'the firing did not wait for a gate it had the time for'


# --- the gate budget: one threshold for the scaffold, validate and the wait (CONV-B61/B62) ----


def test_the_gate_budget_leaves_the_margin_and_the_minimum_wait() -> None:
    """The budget is five checks at the default 300 s, so a Python scaffold keeps 300 s."""
    assert (
        GATE_BUDGET_SECONDS + HOOK_MARGIN_SECONDS + JUDGE_MIN_WAIT_SECONDS == HOOK_TIMEOUT_SECONDS
    )
    assert GATE_BUDGET_SECONDS == 5 * DEFAULT_GATE_TIMEOUT_SECONDS
    assert JUDGE_MIN_WAIT_SECONDS > 0
    assert hook_module.HOOK_MARGIN_SECONDS == HOOK_MARGIN_SECONDS


@pytest.mark.parametrize('checks', [1, 5, 10])
def test_a_gate_at_the_budget_leaves_a_firing_time_for_both_waits(checks: int) -> None:
    slot, judge = _plan([GATE_BUDGET_SECONDS // checks] * checks)
    assert slot >= 50 and judge >= 50


def _six_check_scaffold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, str]]:
    """What ``convoy gate --init --independent oracle`` writes for a Python project, made runnable.

    Five toolchain checks plus the oracle, with the timeout the scaffold chose. The checks
    and the oracle are replaced by ones that pass with this interpreter, so the test runs
    no toolchain.
    """
    root = tmp_path / 'proj'
    root.mkdir()
    five = Toolchain('python', tuple(Check(name=f'c{i}', run=_OK, blocking=True) for i in range(5)))
    monkeypatch.setattr(gate_scaffold, 'detect_toolchain', lambda _root: five)
    oracles = tmp_path / 'oracles'
    env = {**_home(tmp_path), 'CONVOY_ORACLES': str(oracles)}
    scaffold_gate(root, env, independent='oracle')
    (oracles / 'oracle.py').write_text('raise SystemExit(0)\n', encoding='utf-8')
    spec_path = root / '.convoy' / 'gate.toml'
    interpreter = f'run = "\\"{sys.executable}\\" "'.replace('\\', '\\\\')
    text = spec_path.read_text(encoding='utf-8').replace('run = "python "', interpreter, 1)
    spec_path.write_text(text, encoding='utf-8')
    trust_project(root, env)
    return root, env


def test_two_judges_under_the_six_check_scaffold_take_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loser waits for the holder's gate, then runs its own.

    Six checks at 300 s filled the 1800 s hook timeout, so the second firing did not wait
    at all: it exited 2 at once, and its retry, seconds later and with the first gate still
    running, let the subagent stop without a gate.
    """
    root, env = _six_check_scaffold(tmp_path, monkeypatch)
    env = _two_slots(env)
    clock = script_the_lock_clock(monkeypatch)
    probe = _probe_the_gate(monkeypatch)
    clock.on_first_sleep = probe.let_the_holder_finish
    codes: dict[str, int] = {}
    holder = _fire_in_thread(_writer_stop(tmp_path, root, 'agent-a'), env, codes, 'agent-a', probe)
    assert probe.entered.wait(HANG_GUARD_SECONDS)
    try:
        loser = run_hook(_writer_stop(tmp_path, root, 'agent-b'), env)
    finally:
        probe.let_go.set()
    holder.join(timeout=HANG_GUARD_SECONDS)
    assert not holder.is_alive()
    assert codes == {'agent-a': HOOK_EXIT_SILENT}
    assert loser == HOOK_EXIT_SILENT
    assert probe.peak == 1, 'the loser ran the gate while the holder was still in it'
    assert _judge_polls(clock) > 0, 'the loser did not wait for the holder'
    by_agent = {line['agent_id']: line for line in _log_lines(root)}
    assert by_agent['agent-a']['outcome'] == by_agent['agent-b']['outcome'] == 'completed'
    assert by_agent['agent-b']['counts'] == {'selected': 6, 'passed': 6, 'failed': 0}


# --- the slot of the machine comes first ----------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> LockClock:
    """One clock for both waits and for the hook's own plan. It moves only while one waits."""
    scripted = script_the_lock_clock(monkeypatch)
    monkeypatch.setattr(gate_slot, 'time', scripted)
    monkeypatch.setattr(hook_module, 'time', scripted)
    return scripted


def test_a_firing_waits_for_the_slot_without_the_judge_lock_and_logs_the_wait(
    tmp_path: Path, clock: LockClock, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    locked: list[bool] = []
    with ExitStack() as other:
        other.enter_context(_another_gate(env))

        def release() -> None:
            locked.append((root / '.convoy' / hook_module.JUDGE_LOCK_NAME).exists())
            other.close()

        clock.on_first_sleep = release
        code = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert locked == [False], 'the firing held the judge lock while it waited for a slot'
    assert code == HOOK_EXIT_SILENT
    assert capsys.readouterr().err == ''
    (line,) = _log_lines(root)
    assert line['outcome'] == 'completed'
    assert line['waited_s'] == pytest.approx(clock.now)
    assert line['gate_ms'] == 0, 'the time of the gate has the wait in it'
    assert _of_the_slots(line) == []


# What the queue holds while a check runs, and what the check was told of its gate.
_LOOK = """\
import json, os, sys
from pathlib import Path
queue = list(Path(sys.argv[1]).glob('gate-slots/*/*'))
holders = [path.read_text('utf-8') for path in queue if path.name.startswith('slot-')]
runs = [str(path) for path in queue if path.name.startswith('run-')]
facts = [holders, runs, os.environ.get('CONVOY_GATE_RUN')]
Path(sys.argv[2]).write_text(json.dumps(facts), 'utf-8')
"""


def test_a_firing_holds_its_slot_while_its_checks_run(tmp_path: Path) -> None:
    root, script, seen = tmp_path / 'proj', tmp_path / 'look.py', tmp_path / 'seen.json'
    script.write_text(_LOOK, encoding='utf-8')
    env = _home(tmp_path)
    look = f'"{sys.executable}" "{script}" "{env["CONVOY_HOME"]}" "{seen}"'
    _project(root, _check('look', look))
    trust_project(root, env)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    [holder], runs, told = json.loads(seen.read_text(encoding='utf-8'))
    # A slot's file names its holder until the slot is given back, which empties it.
    assert holder, 'the slot was given back before the check ran'
    assert json.loads(holder)['series'] == 'hooked'
    assert runs == [told], 'a gate the check starts could not know the one around it'


def test_a_firing_whose_slot_wait_passes_ends_busy_and_runs_nothing(
    tmp_path: Path, clock: LockClock, capsys: pytest.CaptureFixture[str]
) -> None:
    root, ran = tmp_path / 'proj', tmp_path / 'ran'
    _project(root, _check('marks', f'echo yes> "{ran}"'))
    env = _env_trusting(tmp_path, root)
    with _another_gate(env):
        code = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert code == HOOK_EXIT_FEEDBACK
    longest = _plan([300])[0]
    said = capsys.readouterr().err
    assert f'waited {longest:.1f} s and no slot came free' in said
    assert said.endswith('; stopping again retries\n')
    assert clock.now == pytest.approx(longest)
    (line,) = _log_lines(root)
    assert (line['outcome'], line['waited_s'], line['gate_ms']) == ('busy', None, 0)
    assert (line['waited_for'], line['exit_code']) == ('slot', HOOK_EXIT_FEEDBACK)
    assert f'{longest:.1f} s' in line['error']
    assert line['left_out'] == [{'name': 'marks', 'reason': 'no slot of the machine came free'}]
    assert not ran.exists()


def test_a_subagent_stopped_twice_while_another_project_holds_the_slot_is_not_judged(
    tmp_path: Path, clock: LockClock, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second time it may stop, and the orchestrator is told that nobody judged it."""
    root, other = tmp_path / 'proj', tmp_path / 'other'
    _project(root, _check('ok', _OK))
    other.mkdir()
    env = {**_env_trusting(tmp_path, root), 'CONVOY_GATE_WAIT_SECONDS': '3'}
    with machine_slots({'CONVOY_HOME': env['CONVOY_HOME']}).turn('of another project', other):
        first = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
        retry = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)
    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    busy, let_go = _log_lines(root)
    assert (busy['outcome'], let_go['outcome']) == ('busy', 'not_judged')
    assert let_go['reason'] == (
        'no slot of the machine on the retry either: waited 3.0 s and no slot came free; '
        'the subagent stops ungated'
    )
    # Told apart from a hook that had nothing to judge, and from one whose tree was held.
    assert let_go['waited_for'] == 'slot' and 'nothing_left' not in let_go
    assert let_go['left_out'] == [{'name': 'ok', 'reason': 'no slot of the machine came free'}]
    assert 'checks' not in let_go

    capsys.readouterr()
    told = run_hook(
        json.dumps(
            _payload(
                root,
                session_id=let_go['session_id'],
                tool_response={'agentId': 'agent-a'},
            )
        ).encode(),
        env,
    )
    assert told == HOOK_EXIT_FEEDBACK
    assert 'not judged' in (said := capsys.readouterr().err) and 'no slot' in said
    message = _log_lines(root)[-1]
    assert (message['leg'], message['outcome']) == ('messenger', 'not_judged')
    assert message['waited_for'] == 'slot'


@pytest.mark.parametrize('first', ['busy', 'blocked', 'completed', ''])
def test_a_red_at_the_retry_is_logged_by_the_fact_alone(
    tmp_path: Path, clock: LockClock, first: str
) -> None:
    """The stops before it have lines of their own, so its reason does not tell of them."""
    root, red = tmp_path / 'proj', tmp_path / 'red'
    looks = f'"{sys.executable}" -c "import os, sys; sys.exit(os.path.exists(sys.argv[1]))"'
    _project(root, _check('looks', f'{looks} "{red}"'))
    env = {**_env_trusting(tmp_path, root), 'CONVOY_GATE_WAIT_SECONDS': '0'}
    if first == 'blocked':
        red.touch()
    if first:
        with _another_gate(env) if first == 'busy' else nullcontext():
            run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
        assert _log_lines(root)[0]['outcome'] == first
    red.touch()
    code = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)
    last = _log_lines(root)[-1]
    assert (code, last['outcome'], last['blocked_stop']) == (HOOK_EXIT_SILENT, 'blocked', False)
    assert last['reason'] == 'red on the retry; the subagent may stop'


def test_a_messenger_whose_own_gate_gets_no_slot_says_so(
    tmp_path: Path, clock: LockClock, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = {**_env_trusting(tmp_path, root), 'CONVOY_GATE_WAIT_SECONDS': '0'}
    with _another_gate(env):
        code = run_hook(json.dumps(_payload(root)).encode(), env)
    assert code == HOOK_EXIT_FEEDBACK
    assert 'no slot came free' in capsys.readouterr().err
    assert _log_lines(root)[0]['outcome'] == 'busy'


def test_a_firing_that_does_not_wait_for_the_slot_runs_beside_its_holder_and_says_so(
    tmp_path: Path, clock: LockClock
) -> None:
    root, seen = tmp_path / 'proj', tmp_path / 'seen'
    told = 'import os, sys; open(sys.argv[1], "w").write(os.environ["CONVOY_GATE_RUN"])'
    script = tmp_path / 'told.py'
    script.write_text(told, encoding='utf-8')
    _project(root, _check('told', f'"{sys.executable}" "{script}" "{seen}"'))
    env = _env_trusting(tmp_path, root)
    _without_waiting_for_a_slot(env)
    with _another_gate(env):
        assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    assert clock.sleeps == []
    (line,) = _log_lines(root)
    assert (line['outcome'], line['waited_s']) == ('completed', None)
    [message] = [advisory['message'] for advisory in line['advisories']]
    assert 'hook_waits_for_slot' in message and 'without a slot' in message
    assert Path(seen.read_text('utf-8')).name.startswith('run-'), 'it did not announce itself'


def test_a_queue_that_cannot_be_used_does_not_stop_a_firing(tmp_path: Path) -> None:
    """A fault of it is no wait that ended: the gate runs, and the log says that it had no slot."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    (Path(env['CONVOY_HOME']) / 'gate-slots').write_text('a file', encoding='utf-8')
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    (line,) = _log_lines(root)
    assert (line['outcome'], line['waited_s']) == ('completed', None)
    [message] = _of_the_slots(line)
    assert 'no slot can be managed' in message


def test_a_gate_at_the_budget_waits_for_a_slot_that_is_held_for_a_short_time(
    tmp_path: Path, clock: LockClock
) -> None:
    root = tmp_path / 'proj'
    checks = [_check(f'c{number}', _OK) for number in range(5)]
    spec = _project(root, *checks)
    assert load_gate_spec(spec.read_text('utf-8')).worst_case_seconds == GATE_BUDGET_SECONDS
    env = _env_trusting(tmp_path, root)
    with ExitStack() as other:
        other.enter_context(_another_gate(env))

        def release() -> None:
            if clock.now >= 20:
                other.close()
            else:
                clock.on_first_sleep = release

        clock.on_first_sleep = release
        code = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert code == HOOK_EXIT_SILENT
    (line,) = _log_lines(root)
    assert line['outcome'] == 'completed'
    assert line['waited_s'] == pytest.approx(20, abs=1)


def test_a_firing_with_no_time_to_wait_takes_a_slot_that_is_free(
    tmp_path: Path, clock: LockClock
) -> None:
    root = tmp_path / 'proj'
    limit = f'timeout_seconds = {hook_module.HOOK_TIMEOUT_SECONDS}\n'
    _project(root, _check('long', _OK) + limit)
    env = _env_trusting(tmp_path, root)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    with _another_gate(env):
        assert run_hook(_writer_stop(tmp_path, root, 'agent-b'), env) == HOOK_EXIT_FEEDBACK
    free, held = _log_lines(root)
    assert (free['outcome'], free['waited_s']) == ('completed', 0)
    assert (held['outcome'], clock.sleeps) == ('busy', [])


def test_the_log_says_what_ended_a_check_at_its_limit(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    hang = f'"{sys.executable}" -c "import time; time.sleep(120)"'
    limits = '[gate]\nrepeat_after_kill = 0\n'
    spec = _project(root, _check('hang', hang) + 'silence_seconds = 1\n', _check('ok', _OK))
    spec.write_text('convoy_schema = 1\n' + spec.read_text('utf-8') + limits, encoding='utf-8')
    env = _env_trusting(tmp_path, root)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_FEEDBACK
    hang_line, ok_line = _log_lines(root)[0]['checks']
    assert (hang_line['class'], hang_line['timed_out']) == ('silent', False)
    assert hang_line['killed_by'] in ('job object', 'control group', 'process group')
    assert hang_line['survivor'] is not True
    assert (ok_line['killed_by'], ok_line['survivor']) == (None, None)


def test_the_plan_counts_every_check_of_the_file_also_those_a_marker_leaves_out(
    tmp_path: Path, clock: LockClock
) -> None:
    root = tmp_path / 'proj'
    others = [_check(f'c{number}', _OK, phases='"api"') for number in range(4)]
    _project(root, _check('mine', _OK, phases='"core"'), *others)
    env = _env_trusting(tmp_path, root)
    transcript = _transcript(tmp_path / 'a.jsonl', 'Build it. [convoy-phase: core]', 'Edit')
    with _another_gate(env):
        code = run_hook(json.dumps(_stop_payload(root, transcript)).encode(), env)
    assert code == HOOK_EXIT_FEEDBACK
    (line,) = _log_lines(root)
    assert line['phases'] == ['core']
    assert clock.now == pytest.approx(_plan([300] * 5)[0])


def test_a_firing_waits_no_longer_than_the_machine_says(tmp_path: Path, clock: LockClock) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = {**_env_trusting(tmp_path, root), 'CONVOY_GATE_WAIT_SECONDS': '3'}
    with _another_gate(env):
        assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_FEEDBACK
    assert clock.now == pytest.approx(3)


def test_the_judge_lock_gets_what_the_slot_wait_left(tmp_path: Path, clock: LockClock) -> None:
    """The slot comes free at the last moment: the two waits together stay inside the plan."""
    root = tmp_path / 'proj'
    checks = [_check(f'c{number}', _OK) for number in range(5)]
    _project(root, *checks)
    env = _env_trusting(tmp_path, root)
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    slot, judge = _plan([300] * 5)
    with ExitStack() as other, judge_lock(lock, wait_seconds=0, poll_seconds=0.01):
        other.enter_context(_another_gate(env))

        def release() -> None:
            if clock.now >= slot - 1:
                other.close()
            else:
                clock.on_first_sleep = release

        clock.on_first_sleep = release
        code = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    assert code == HOOK_EXIT_FEEDBACK
    assert clock.now == pytest.approx(slot + judge, abs=hook_module.JUDGE_POLL_SECONDS)
    (line,) = _log_lines(root)
    assert (line['outcome'], line['waited_for']) == ('busy', 'tree')
    assert line['waited_s'] == pytest.approx(slot, abs=1)
    assert line['gate_ms'] == 0, 'no gate ran, so the wait for the tree is not its time'
    with _another_gate(env):
        pass  # and the firing that gave up left the queue


def test_a_refused_firing_waits_for_nothing(tmp_path: Path, clock: LockClock) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    transcript = _transcript(tmp_path / 'a.jsonl', '[convoy-phase: nope]', 'Edit')
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    with _another_gate(env), judge_lock(lock, wait_seconds=0, poll_seconds=0.01):
        code = run_hook(json.dumps(_stop_payload(root, transcript)).encode(), env)
    assert code == HOOK_EXIT_FEEDBACK
    assert clock.sleeps == []
    assert _log_lines(root)[0]['outcome'] == 'usage'


def test_a_wrong_slot_variable_is_a_gate_that_could_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = {**_env_trusting(tmp_path, root), 'CONVOY_GATE_SLOTS': 'two'}
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_FEEDBACK
    assert 'CONVOY_GATE_SLOTS' in capsys.readouterr().err
    assert _log_lines(root)[0]['outcome'] == 'usage'


def test_a_wrong_machine_file_is_told_in_the_log_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    (Path(env['CONVOY_HOME']) / 'machine.toml').write_text('[gate]\nslots = -1\n', 'utf-8')
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    assert capsys.readouterr().err == ''
    (line,) = _log_lines(root)
    assert line['waited_s'] == 0
    [message] = _of_the_slots(line)
    assert 'slots = ' not in message and '[gate] slots' in message


# --- a worktree-isolated subagent is judged in its own worktree (CONV-B75) -------------------

# Red only where ``broken.txt`` exists in the tree the gate runs in.
_RED_IF_BROKEN = (
    f'"{sys.executable}" -c "import pathlib, sys; '
    "sys.exit(1 if pathlib.Path('broken.txt').exists() else 0)\""
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _project_with_worktree(tmp_path: Path, *checks: str) -> tuple[Path, Path]:
    """A git project whose committed spec carries *checks*, and a linked worktree under it.

    The worktree sits where Claude Code puts an isolated agent's:
    ``<project>/.claude/worktrees/<id>``.
    """
    project = tmp_path / 'project'
    _project(project, *checks)
    _git(project, 'init', '-q', '-b', 'main')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'spec')
    worktree = project / '.claude' / 'worktrees' / 'agent-1'
    _git(project, 'worktree', 'add', '-q', '-b', 'agent-1', str(worktree))
    return project, worktree


def test_a_worktree_agent_is_judged_in_its_own_worktree(
    tmp_path: Path, session_project_env: str
) -> None:
    """The probe's case: payload cwd is the worktree, ``$CLAUDE_PROJECT_DIR`` the project.

    The only red is in the worktree, so a gate run in the main checkout passes it.
    """
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.record is not None
    assert result.record['workspace'] == str(worktree.resolve())
    assert result.record['spec'] == str(worktree.resolve() / '.convoy' / 'gate.toml')
    assert result.record['outcome'] == 'blocked'
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    # The brief names the tree it judged, so a reader can tell which one that was.
    assert str(worktree.resolve()) in result.stderr
    assert str(worktree.resolve() / '.convoy' / 'gate.toml') in result.stderr


def test_the_main_checkout_agent_is_still_judged_in_the_main_checkout(
    tmp_path: Path, session_project_env: str
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(project, transcript), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['workspace'] == str(project.resolve())


def test_a_worktree_that_rewrote_its_gate_is_refused_loudly(
    tmp_path: Path, session_project_env: str
) -> None:
    """A worktree inherits its main checkout's trust only for the spec hash that was pinned."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8').replace('"clean"', '"lax"'), encoding='utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'differs from the spec trusted for' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'spec_changed'


def test_a_worktree_of_an_untrusted_project_is_not_judged(
    tmp_path: Path, session_project_env: str
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_home(tmp_path), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'untrusted'


def test_run_hook_logs_a_worktree_verdict_in_its_anchors_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], session_project_env: str
) -> None:
    """The worktree is deleted when its agent is done; the anchor's log outlives it."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    raw = json.dumps(_stop_payload(worktree, transcript)).encode()
    assert run_hook(raw, env) == HOOK_EXIT_FEEDBACK
    assert f'judged {worktree.resolve()}' in capsys.readouterr().err
    (line,) = _log_lines(project)
    assert line['outcome'] == 'blocked'
    assert line['workspace'] == str(worktree.resolve())
    assert line['anchor'] == str(project.resolve())
    assert _log_lines(worktree) == []


# --- the review of CONV-B75 -------------------------------------------------------------------

# An independent check whose oracle lives out of tree, under the default oracles dir.
_ORACLE_CHECK = (
    '\n'.join(
        [
            '[[checks]]',
            'name = "oracle"',
            f'run = {_toml_string(f"{_PY_QUOTED} ${{CONVOY_ORACLES}}/oracle1.py")}',
            'asset = "${CONVOY_ORACLES}/oracle1.py"',
            'blocking = true',
            'independent = true',
        ]
    )
    + '\n'
)


def test_an_oracle_check_in_a_worktree_runs_the_projects_oracle(
    tmp_path: Path, session_project_env: str
) -> None:
    """MAJOR 1: the default oracles dir keys on the anchor, not on the worktree's name."""
    project, worktree = _project_with_worktree(tmp_path, _ORACLE_CHECK)
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    oracles = Path(env['CONVOY_HOME']) / 'oracles' / 'project'
    oracles.mkdir(parents=True)
    (oracles / 'oracle1.py').write_text('raise SystemExit(0)\n', encoding='utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    for cwd in (project, worktree):
        result = decide(_stop_payload(cwd, transcript), env)
        assert result.record is not None
        assert result.record['outcome'] == 'completed', (cwd, result.record)
        assert result.exit_code == HOOK_EXIT_SILENT


@pytest.mark.parametrize('eol', [b'\r\n', b'\r'], ids=['crlf', 'cr'])
def test_a_worktree_spec_differing_only_in_line_endings_is_judged(
    tmp_path: Path, eol: bytes, session_project_env: str
) -> None:
    """MAJOR 2 (i): git's eol conversion is no difference in the gate."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_bytes(spec.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', eol))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.record is not None and result.record['outcome'] == 'blocked'


def test_a_differing_worktree_spec_is_refused_once_then_let_through(
    tmp_path: Path, session_project_env: str
) -> None:
    """MAJOR 2 (ii, iii): loud once, addressed to the operator; the retry stops, recorded."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8').replace('"clean"', '"lax"'), encoding='utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    first = run_hook(json.dumps(_stop_payload(worktree, transcript)).encode(), env)
    assert first == HOOK_EXIT_FEEDBACK
    retry_payload = _stop_payload(worktree, transcript, stop_hook_active=True)
    retry = decide(retry_payload, env)
    assert retry.exit_code == HOOK_EXIT_SILENT
    assert retry.record is not None and retry.record['outcome'] == 'spec_changed'
    assert run_hook(json.dumps(retry_payload).encode(), env) == HOOK_EXIT_SILENT
    lines = _log_lines(project)
    assert [line['outcome'] for line in lines] == ['spec_changed', 'spec_changed']
    assert str(project.resolve()) in lines[0]['reason']
    assert '--trust' not in lines[0]['reason']
    # The orchestrator hears of it from the messenger, which reads the anchor's log.
    messenger = decide(
        _payload(
            project,
            tool_response={'agentId': lines[0]['agent_id']},
            session_id=lines[0]['session_id'],
        ),
        env,
    )
    assert messenger.exit_code == HOOK_EXIT_FEEDBACK
    assert 'REFUSED' in messenger.stderr and 'differs from the spec trusted for' in messenger.stderr


def test_the_refusal_message_never_tells_the_subagent_to_trust(
    tmp_path: Path, session_project_env: str
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    spec = worktree / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8') + '\n# edited\n', encoding='utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert '--trust' not in result.stderr
    assert 'operator' in result.stderr
    assert 'changed since this machine trusted it' not in result.stderr


def test_a_session_in_a_linked_worktree_still_gates_its_agents_worktrees(
    tmp_path: Path, session_project_env: str
) -> None:
    """MAJOR 3, probe A: the session project S is a worktree of M; the agent's is made from S."""
    main, _worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    session = tmp_path / 'session'
    _git(main, 'worktree', 'add', '-q', '-b', 'session', str(session))
    agent = session / '.claude' / 'worktrees' / 'agent-2'
    _git(session, 'worktree', 'add', '-q', '-b', 'agent-2', str(agent))
    (agent / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, session), session_project_env: str(session)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(agent, transcript), env)
    assert result.record is not None
    assert result.record['outcome'] == 'blocked'
    assert result.record['workspace'] == str(agent.resolve())
    assert result.record['anchor'] == str(session.resolve())


def _write_unpinned_entry(env: dict[str, str], root: Path) -> None:
    """A trust entry for *root* with no pinned spec hash."""
    home = Path(env['CONVOY_HOME'])
    home.mkdir(parents=True, exist_ok=True)
    (home / 'hook-trust.toml').write_text(
        f'[[projects]]\nroot = {json.dumps(root.resolve().as_posix())}\n', encoding='utf-8'
    )


def _env_vouching(tmp_path: Path, project: Path, trust: str) -> dict[str, str]:
    """An environment that trusts *project* without a pin: vouched for, or an unpinned entry."""
    env = _home(tmp_path)
    if trust == 'vouched':
        env['CONVOY_TRUSTED_ROOTS'] = str(project)
    else:
        _write_unpinned_entry(env, project)
    return env


@pytest.mark.parametrize(
    'project_dir',
    ['CLAUDE_PROJECT_DIR', 'CONVOY_PROJECT_DIR', None],
    ids=['claude-project-dir', 'convoy-project-dir', 'no-project-dir'],
)
@pytest.mark.parametrize('trust', ['vouched', 'unpinned'])
def test_a_project_that_cannot_vouch_for_a_worktree_spec_judges_the_worktree(
    tmp_path: Path, trust: str, project_dir: str | None
) -> None:
    """Third review, MAJOR (S8, S8b): the project's own spec runs in the agent's worktree.

    The worktree's copy of the spec cannot be vouched for by an entry with no pin, so the
    project's spec is judged instead, and it runs where the agent worked: the only red is
    there.
    """
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = _env_vouching(tmp_path, project, trust)
    if project_dir is not None:
        env[project_dir] = str(project)
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.record is not None
    assert result.record['outcome'] == 'blocked'
    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert result.record['workspace'] == str(worktree.resolve())
    assert result.record['spec'] == str(project.resolve() / '.convoy' / 'gate.toml')
    assert result.record['anchor'] == str(project.resolve())
    assert result.record['tree_mismatch'] is False
    assert result.record['fallback_from'] == str(worktree.resolve() / '.convoy' / 'gate.toml')
    assert f'judged {worktree.resolve()}' in result.stderr
    assert 'not vouched for' in result.stderr


def _project_with_untracked_spec(
    tmp_path: Path, *checks: str, sibling: bool = False
) -> tuple[Path, Path]:
    """A git project whose spec is written but not committed, and a linked worktree of it.

    The state `convoy gate --init` leaves until the operator commits: the worktree has no
    spec. *sibling* puts the worktree beside the project instead of under it.
    """
    project = tmp_path / 'project'
    project.mkdir()
    _git(project, 'init', '-q', '-b', 'main')
    (project / 'README').write_text('x\n', encoding='utf-8')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'init')
    _project(project, *checks)
    worktree = tmp_path / 'agent-wt' if sibling else project / '.claude' / 'worktrees' / 'agent-3'
    _git(project, 'worktree', 'add', '-q', '-b', 'agent-3', str(worktree))
    return project, worktree


@pytest.mark.parametrize(
    'project_dir',
    ['CLAUDE_PROJECT_DIR', 'CONVOY_PROJECT_DIR', None],
    ids=['claude-project-dir', 'convoy-project-dir', 'no-project-dir'],
)
@pytest.mark.parametrize('sibling', [False, True], ids=['nested', 'sibling'])
def test_an_untracked_project_spec_judges_the_agents_worktree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sibling: bool, project_dir: str | None
) -> None:
    """Third review, MAJOR (S3, S3b, S6) and MINOR (S6b).

    The worktree has no spec, so discovery finds the project's: on the walk (nested), from
    `$CLAUDE_PROJECT_DIR`, or from git's main checkout (sibling, no project dir). It runs in
    the agent's worktree and is logged in the project; nothing is written into the worktree.
    """
    project, worktree = _project_with_untracked_spec(
        tmp_path, _check('clean', _RED_IF_BROKEN), sibling=sibling
    )
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = _env_trusting(tmp_path, project)
    if project_dir is not None:
        env[project_dir] = str(project)
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    raw = json.dumps(_stop_payload(worktree, transcript)).encode()
    assert run_hook(raw, env) == HOOK_EXIT_FEEDBACK
    spec = project.resolve() / '.convoy' / 'gate.toml'
    assert f'judged {worktree.resolve()} against {spec}' in capsys.readouterr().err
    (line,) = _log_lines(project)
    assert line['outcome'] == 'blocked'
    assert line['workspace'] == str(worktree.resolve())
    assert line['spec'] == str(spec)
    assert line['anchor'] == str(project.resolve())
    assert line['agent_tree'] == str(worktree.resolve())
    assert line['tree_mismatch'] is False
    assert not (worktree / '.convoy').exists()


def test_a_worktree_judged_by_the_projects_spec_does_not_wait_for_the_projects_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_project_env: str
) -> None:
    """Two trees, two judge locks: a gate running in the project does not hold the worktree's."""
    project, worktree = _project_with_untracked_spec(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    monkeypatch.setattr(hook_module, 'JUDGE_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(hook_module, 'JUDGE_POLL_SECONDS', 0.01)
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    held = project / '.convoy' / hook_module.JUDGE_LOCK_NAME
    with judge_lock(held, wait_seconds=0, poll_seconds=0.01):
        code = run_hook(json.dumps(_stop_payload(worktree, transcript)).encode(), env)
    assert code == HOOK_EXIT_SILENT
    (line,) = _log_lines(project)
    assert line['outcome'] == 'completed'
    assert line['workspace'] == str(worktree.resolve())


def test_a_nested_repository_is_judged_in_the_project_and_says_so(
    tmp_path: Path, session_project_env: str
) -> None:
    """A separate repository under the project is no worktree of it: the project is judged.

    A green there says which tree it judged, on stderr and in `tree_mismatch`.
    """
    project = tmp_path / 'project'
    _project(project, _check('clean', _RED_IF_BROKEN))
    _git(project, 'init', '-q', '-b', 'main')
    nested = project / 'vendor' / 'lib'
    nested.mkdir(parents=True)
    _git(nested, 'init', '-q', '-b', 'main')
    (nested / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(nested, transcript), env)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'completed'
    assert result.record['workspace'] == str(project.resolve())
    assert result.record['tree_mismatch'] is True
    assert result.record['agent_tree'] == str(nested.resolve())
    assert f'judged {project.resolve()}' in result.stderr
    assert str(nested.resolve()) in result.stderr


# Writes side-effect.txt in the tree it runs in: proof that a check ran.
_TOUCH = f"{_PY_QUOTED} -c \"open('side-effect.txt', 'w').close()\""


@pytest.mark.parametrize('trust', ['vouched', 'unpinned'])
def test_a_worktree_spec_nothing_trusted_can_vouch_for_leaves_a_trace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trust: str, session_project_env: str
) -> None:
    """Third review, MINOR (S4): the project is trusted, has no spec, the worktree has one.

    Nothing trusted vouches for the worktree's spec, so it is not run; the firing says so on
    stderr (exit 0) and leaves an `untrusted` line in the trusted project's log.
    """
    project = tmp_path / 'project'
    project.mkdir()
    _git(project, 'init', '-q', '-b', 'main')
    (project / 'README').write_text('x\n', encoding='utf-8')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'init')
    worktree = project / '.claude' / 'worktrees' / 'agent-4'
    _git(project, 'worktree', 'add', '-q', '-b', 'agent-4', str(worktree))
    _project(worktree, _check('touch', _TOUCH))
    env = {**_env_vouching(tmp_path, project, trust), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    raw = json.dumps(_stop_payload(worktree, transcript)).encode()
    assert run_hook(raw, env) == HOOK_EXIT_SILENT
    err = capsys.readouterr().err
    assert f'convoy gate: {worktree.resolve()} was not judged' in err
    assert f'`convoy gate --trust` in {project.resolve()}' in err
    (line,) = _log_lines(project)
    assert line['outcome'] == 'untrusted'
    assert line['agent_tree'] == str(worktree.resolve())
    assert not (worktree / 'side-effect.txt').exists()
    assert not (worktree / '.convoy' / 'hook.log').exists()


def test_a_worktree_of_an_untrusted_project_leaves_no_file(
    tmp_path: Path, session_project_env: str
) -> None:
    """The per-machine switch is unchanged: an untrusted project gets nothing written."""
    project, worktree = _project_with_untracked_spec(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_home(tmp_path), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    raw = json.dumps(_stop_payload(worktree, transcript)).encode()
    assert run_hook(raw, env) == HOOK_EXIT_SILENT
    assert _log_lines(project) == []
    assert not (worktree / '.convoy').exists()


def test_a_worktree_agent_is_judged_and_reused_without_a_project_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Third review, NIT (S2, S5b): with `$CLAUDE_PROJECT_DIR` unset, the main checkout anchors."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = _env_trusting(tmp_path, project)
    assert 'CLAUDE_PROJECT_DIR' not in env
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    stop = _stop_payload(worktree, transcript, stop_hook_active=True)
    assert run_hook(json.dumps(stop).encode(), env) == HOOK_EXIT_SILENT  # residual red, recorded
    (judged,) = _log_lines(project)
    assert judged['outcome'] == 'blocked' and judged['blocked_stop'] is False
    assert judged['workspace'] == str(worktree.resolve())
    assert judged['anchor'] == str(project.resolve())
    capsys.readouterr()
    messenger = _payload(
        project, tool_response={'agentId': judged['agent_id']}, session_id=judged['session_id']
    )
    assert run_hook(json.dumps(messenger).encode(), env) == HOOK_EXIT_FEEDBACK
    assert f'judged {worktree.resolve()}' in capsys.readouterr().err
    assert _log_lines(project)[-1]['reused_from'] == judged['ts']


@pytest.mark.parametrize('trust', ['vouched', 'unpinned'])
def test_convoy_gate_in_a_worktree_says_what_the_hook_judges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust: str
) -> None:
    """Third review, MINOR (S8): the note describes the hook's decision, not `trust_decision`'s."""
    project, worktree = _project_with_worktree(tmp_path, _check('ok', _OK))
    env = _env_vouching(tmp_path, project, trust)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    monkeypatch.delenv('CONVOY_TRUSTED_ROOTS', raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    result = runner.invoke(cli.app, ['gate', '--workspace', str(worktree)])
    assert result.exit_code == 0, result.stderr + result.stdout
    assert 'not armed' not in result.stderr
    spec = project.resolve() / '.convoy' / 'gate.toml'
    assert f'the hook judges {worktree.resolve()} with {spec}' in result.stderr


def test_a_green_in_the_agents_own_tree_says_nothing(
    tmp_path: Path, session_project_env: str
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.exit_code == HOOK_EXIT_SILENT and result.stderr == ''
    assert result.record is not None and result.record['tree_mismatch'] is False


def test_the_messenger_reuses_a_worktree_judges_verdict(
    tmp_path: Path, session_project_env: str
) -> None:
    """MINOR 5: the judge logs in the anchor, where the orchestrator's messenger looks."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    (worktree / 'broken.txt').write_text('red\n', encoding='utf-8')
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    stop = _stop_payload(worktree, transcript, stop_hook_active=True)
    assert run_hook(json.dumps(stop).encode(), env) == HOOK_EXIT_SILENT  # residual red, recorded
    (judged,) = _log_lines(project)
    messenger = decide(
        _payload(
            project, tool_response={'agentId': judged['agent_id']}, session_id=judged['session_id']
        ),
        env,
    )
    assert messenger.exit_code == HOOK_EXIT_FEEDBACK
    assert messenger.record is not None and messenger.record['reused_from'] == judged['ts']
    assert f'judged {worktree.resolve()}' in messenger.stderr


def test_a_nul_byte_in_a_git_pointer_does_not_crash_the_hook(tmp_path: Path) -> None:
    """MINOR 7."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    (root / '.git').write_text('gitdir: bad\x00path\n', encoding='utf-8')
    result = decide(_payload(root), _home(tmp_path))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'untrusted'


# --- the second review of CONV-B75 -------------------------------------------------------------


def _session_worktree(tmp_path: Path, *checks: str) -> tuple[Path, Path]:
    """The owner's layout: a main checkout M and a session checkout S, a worktree of M."""
    main, _agent = _project_with_worktree(tmp_path, *checks)
    session = tmp_path / 'session-wt'
    _git(main, 'worktree', 'add', '-q', '-b', 'session', str(session))
    return main, session


@pytest.mark.parametrize('main_listed', [False, True], ids=['main-unlisted', 'main-listed'])
def test_a_trusted_session_worktree_finds_the_oracles_its_scaffold_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_listed: bool, session_project_env: str
) -> None:
    """MAJOR 1: S is a linked worktree with its own entry; init, gate and hook agree on S."""
    monkeypatch.delenv('CONVOY_ORACLES', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    main, session = _session_worktree(tmp_path, _check('ok', _OK))
    one = Toolchain('python', (Check(name='c0', run=_OK, blocking=True),))
    monkeypatch.setattr(gate_scaffold, 'detect_toolchain', lambda _root: one)
    env = _home(tmp_path)
    if main_listed:
        trust_project(main, env)
    (session / '.convoy' / 'gate.toml').unlink()
    written = scaffold_gate(session, env, independent='oracle1')
    oracle = next(path for path in written if path.name == 'oracle1.py')
    assert oracle.parent.name == 'session-wt'
    oracle.write_text('raise SystemExit(0)\n', encoding='utf-8')
    spec_path = session / '.convoy' / 'gate.toml'
    interpreter = f'run = "\\"{sys.executable}\\" "'.replace('\\', '\\\\')
    text = spec_path.read_text(encoding='utf-8').replace('run = "python "', interpreter, 1)
    spec_path.write_text(text, encoding='utf-8')
    trust_project(session, env)
    monkeypatch.setenv('CONVOY_HOME', env['CONVOY_HOME'])
    gated = runner.invoke(cli.app, ['gate', '--workspace', str(session)])
    assert gated.exit_code == 0, gated.stderr + gated.stdout
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    hooked = decide(_stop_payload(session, transcript), {**env, session_project_env: str(session)})
    assert hooked.record is not None and hooked.record['outcome'] == 'completed', hooked.record


def test_a_changed_anchor_spec_reached_from_a_worktree_is_refused_once(
    tmp_path: Path, session_project_env: str
) -> None:
    """MINOR m2: the fallback judges the main checkout, whose spec changed since it was trusted."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    spec = project / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8') + '\n# edited after trust\n', 'utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    first = decide(_stop_payload(worktree, transcript), env)
    assert first.exit_code == HOOK_EXIT_FEEDBACK
    assert first.record is not None and first.record['outcome'] == 'spec_changed'
    assert 'operator' in first.stderr
    assert str(worktree.resolve()) in first.stderr
    assert f'`convoy gate --trust` in {project.resolve()}' in first.stderr
    retry = decide(_stop_payload(worktree, transcript, stop_hook_active=True), env)
    assert retry.exit_code == HOOK_EXIT_SILENT
    assert retry.record is not None and retry.record['outcome'] == 'spec_changed'


def test_a_changed_main_checkout_spec_still_refuses_its_own_agents_every_time(
    tmp_path: Path, session_project_env: str
) -> None:
    """The main checkout's own `changed` behaviour is unchanged."""
    project, _worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_env_trusting(tmp_path, project), session_project_env: str(project)}
    spec = project / '.convoy' / 'gate.toml'
    spec.write_text(spec.read_text(encoding='utf-8') + '\n# edited after trust\n', 'utf-8')
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    retry = decide(_stop_payload(project, transcript, stop_hook_active=True), env)
    assert retry.exit_code == HOOK_EXIT_FEEDBACK
    assert 'changed since' in retry.stderr


def test_an_untrusted_worktree_is_never_told_to_trust_itself(
    tmp_path: Path, session_project_env: str
) -> None:
    """MAJOR 2: the advice names the checkout the worktree is made from."""
    project, worktree = _project_with_worktree(tmp_path, _check('clean', _RED_IF_BROKEN))
    env = {**_home(tmp_path), session_project_env: str(project)}
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement it', 'Write')
    result = decide(_stop_payload(worktree, transcript), env)
    assert result.record is not None and result.record['outcome'] == 'untrusted'
    reason = result.record['reason']
    assert f'`convoy gate --trust` in {project.resolve()}' in reason
    assert f'in {worktree.resolve()}' not in reason


# --- the run folder -----------------------------------------------------------------------


def test_the_store_is_the_one_of_the_environment_the_hook_was_given(tmp_path: Path) -> None:
    """And a firing that runs no gate leaves nothing there. More in ``test_verdict_store.py``."""
    root = tmp_path / 'proj'
    _project(root, _marker_check(tmp_path / 'ran.marker'))
    store = tmp_path / 'elsewhere' / 'store'
    env = {'CONVOY_HOME': str(store.parent)}
    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_SILENT
    assert not store.exists()
    env['CONVOY_TRUSTED_ROOTS'] = str(root)
    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_FEEDBACK
    assert len(list(store.iterdir())) == 1
    assert not Path(os.environ['CONVOY_HOME'], 'store').exists()


def test_the_hook_prints_nothing_about_a_key_it_does_not_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK) + 'retries = 5\n')
    result = decide(_payload(root), _env_trusting(tmp_path, root))
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.stderr == ''
    assert result.record is not None and result.record['outcome'] == 'completed'
    assert 'retries' not in capsys.readouterr().err


# --- the environment of the checks --------------------------------------------------------

_PLANTED = 'zz-planted-value-91c4'
# Red either way, saying whether the file's variable arrived and not what it holds.
_SAYS_IF_SEEN = (
    f'{_PY_QUOTED} -c "import os, sys; '
    "print('seen' if os.environ.get('TOKEN') else 'missing'); sys.exit(1)\""
)


def _env_table(value: str) -> str:
    return f'[env]\nTOKEN = {value}\n'


def test_the_hook_sets_a_trusted_file_s_env_and_says_no_value(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('says', _SAYS_IF_SEEN), _env_table(f'"{_PLANTED}"'))
    env = _env_trusting(tmp_path, root)
    transcript = _transcript(tmp_path / 't.jsonl', 'Implement the thing', 'Write')

    for payload in (_payload(root), _stop_payload(root, transcript)):
        result = decide(payload, env)
        assert result.exit_code == HOOK_EXIT_FEEDBACK
        assert 'seen' in result.stderr
        assert _PLANTED not in result.stderr
        assert _PLANTED not in json.dumps(result.record)


def test_the_hook_refuses_a_bad_env_value_without_quoting_it(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK), _env_table(f'["{_PLANTED}"]'))

    result = decide(_payload(root), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'TOKEN' in result.stderr
    assert _PLANTED not in result.stderr
    assert _PLANTED not in json.dumps(result.record)


def test_the_hook_s_log_names_what_the_file_set_for_each_check(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    sets = _check('sets', _OK) + f'env = {{ TOKEN = "{_PLANTED}" }}\n'
    _project(root, sets, _check('other', _OK))

    result = decide(_payload(root), _env_trusting(tmp_path, root))

    assert result.record is not None
    assert [check['env_names'] for check in result.record['checks']] == [['TOKEN'], []]
    assert _PLANTED not in json.dumps(result.record)


def test_the_hook_s_log_has_no_env_names_when_no_check_that_ran_sets_any(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'proj'
    sets = _check('sets', _OK, phases='"cli"') + 'env = { TOKEN = "x" }\n'
    _project(root, sets, _check('other', _OK, phases='"api"'))
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: api]', 'Edit')

    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))

    assert result.record is not None
    (ran,) = result.record['checks']
    assert ran['name'] == 'other'
    assert 'env_names' not in ran


def test_the_hook_s_log_of_a_file_without_env_is_as_it_was(tmp_path: Path) -> None:
    """Guards that a file with none of the environment keys is logged as before."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))

    result = decide(_payload(root), _env_trusting(tmp_path, root))

    assert result.record is not None
    assert [sorted(check) for check in result.record['checks']] == [
        ['blocking', 'class', 'detail', 'exit_code', 'independent', 'name', 'passed', 'timed_out']
    ]


@pytest.mark.parametrize('retry', [False, True])
def test_a_phase_only_prs_declares_still_runs_the_unscoped_suite(
    tmp_path: Path, retry: bool
) -> None:
    """Refused as unknown, the retry let the agent stop with the required suite never run."""
    root = tmp_path / 'proj'
    prs = ''.join(f'[[prs]]\nid = "pr-{name}"\nphase = "{name}"\n' for name in ('a', 'b'))
    _project(root, _check('suite', _RED), _check('later', _OK) + 'phases_from = "b"\n' + prs)
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: a]', 'Edit')
    payload = _stop_payload(root, transcript, stop_hook_active=retry)

    result = decide(payload, _env_trusting(tmp_path, root))

    assert result.record is not None
    assert result.record['outcome'] == 'blocked'
    assert [check['name'] for check in result.record['checks']] == ['suite']
    assert result.exit_code == (HOOK_EXIT_SILENT if retry else HOOK_EXIT_FEEDBACK)


def test_a_misspelt_tag_in_a_file_with_phases_from_is_not_passed_in_silence(
    tmp_path: Path,
) -> None:
    """Asked for ``api``, the suite alone would run and the misspelt check never be missed."""
    root = tmp_path / 'proj'
    prs = ''.join(f'[[prs]]\nid = "pr-{name}"\nphase = "{name}"\n' for name in ('api', 'z'))
    _project(
        root,
        _check('suite', _OK),
        _check('api-contract', _RED, phases='"apii"'),
        _check('later', _OK) + 'phases_from = "z"\n' + prs,
    )
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: api]', 'Edit')

    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'could not run' in result.stderr
    assert "phases ['apii'] match no [[prs]].phase" in result.stderr


@pytest.mark.parametrize('retry', [False, True], ids=['first stop', 'retry'])
def test_a_marker_with_a_phase_no_check_covers_is_refused_beside_a_covered_one(
    tmp_path: Path, retry: bool
) -> None:
    """The union ran ``later`` for ``b``, with nothing said of ``a``.

    The refusal sends the agent back once; on the retry it stops with no check run.
    """
    root = tmp_path / 'proj'
    prs = ''.join(f'[[prs]]\nid = "pr-{name}"\nphase = "{name}"\n' for name in ('a', 'b'))
    _project(root, _check('later', _RED) + 'phases_from = "b"\n' + prs)
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: b, a]', 'Edit')
    payload = _stop_payload(root, transcript, stop_hook_active=retry)

    result = decide(payload, _env_trusting(tmp_path, root))

    assert result.record is not None
    assert result.record['outcome'] == ('not_judged' if retry else 'usage')
    assert "no check covers phase 'a'" in result.record['error']
    if retry:
        assert result.exit_code == HOOK_EXIT_SILENT
        assert 'stops ungated' in result.record['reason']
    else:
        assert result.exit_code == HOOK_EXIT_FEEDBACK
        assert 'could not run' in result.stderr
        assert "no check covers phase 'a'" in result.stderr


def test_a_marker_with_two_covered_phases_runs_the_checks_of_both(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('one', _OK, phases='"a"'), _check('two', _OK, phases='"b"'))
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: a, b]', 'Edit')

    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))

    assert result.record is not None
    assert [check['name'] for check in result.record['checks']] == ['one', 'two']
    assert result.record['phases'] == ['a', 'b']
    assert result.exit_code == HOOK_EXIT_SILENT


def test_the_hook_judges_nothing_by_a_file_with_a_top_level_check_table(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    marker = tmp_path / 'ran'
    run = f'{_PY_QUOTED} -c "open({marker.as_posix()!r}, \'w\')"'
    _project(root, _check('suite', run), '[[check]]\nname = "lint"\nrun = "x"\n')

    result = decide(_payload(root), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'could not run' in result.stderr and '[[checks]]' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'usage'
    assert not marker.exists()


# --- reds that are not the implementer's --------------------------------------------------------

_AGENT = {'agent_id': 'a1b909db97960854e', 'session_id': 'session-0000'}


def _stamped(root: Path, *checks: str) -> Path:
    spec = _project(root, *checks)
    spec.write_text('convoy_schema = 1\n' + spec.read_text(encoding='utf-8'), encoding='utf-8')
    return spec


def _missing_tool(name: str = 'tool') -> str:
    return _check(name, _OK) + 'requires = ["no-such-command-zz"]\n'


def _counting(runs: Path) -> str:
    code = f"open('{runs.as_posix()}', 'a').write('x')"
    return _check('counts', f'"{sys.executable}" -c "{code}"')


def _fire(root: Path, env: dict[str, str], payload: dict[str, Any]) -> int:
    return run_hook(json.dumps(payload).encode(), env)


@pytest.mark.parametrize(
    ('check', 'outcome_class', 'role'),
    [
        (_missing_tool(), 'environment', 'operator'),
        (
            _check('tool', f'"{sys.executable}" -c "import time; time.sleep(60)"')
            + 'timeout_seconds = 1\n',
            'cap',
            'operator',
        ),
    ],
)
def test_a_hook_gate_with_no_product_red_asks_for_no_fix_on_either_leg(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    check: str,
    outcome_class: str,
    role: str,
) -> None:
    root, runs = tmp_path / 'proj', tmp_path / 'runs'
    _stamped(root, _counting(runs), check)
    env = _env_trusting(tmp_path, root)
    named = ("'tool'", outcome_class, role)

    first = _fire(root, env, _stop_payload(root, None, **_AGENT))
    said = capsys.readouterr().err

    assert first == HOOK_EXIT_FEEDBACK
    _asks_for_no_fix(said, *named)

    second = _fire(root, env, _stop_payload(root, None, **_AGENT, stop_hook_active=True))
    assert second == HOOK_EXIT_SILENT
    assert runs.read_text(encoding='utf-8') == 'xx', 'the gate runs again at the second stop'
    blocked, let_go = _log_lines(root)
    assert (blocked['outcome'], let_go['outcome']) == ('blocked', 'not_judged')
    assert let_go['blocked_stop'] is False
    for said_in_record in named:
        assert said_in_record in let_go['reason']
    assert [each['class'] for each in let_go['checks']] == [None, outcome_class]
    assert let_go['left_out'] == []
    capsys.readouterr()

    # The messenger reads the last stop, not the blocked one before it.
    assert _fire(root, env, _payload(root)) == HOOK_EXIT_FEEDBACK
    told = capsys.readouterr().err
    assert runs.read_text(encoding='utf-8') == 'xx'
    _asks_for_no_fix(told, *named)
    assert 'not judged' in told.splitlines()[0]
    assert _log_lines(root)[-1]['reused_from'] == let_go['ts']


def test_the_messenger_reports_the_last_stop_when_an_older_one_was_blocked(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    now = datetime.now(UTC).isoformat(timespec='seconds')
    older = {
        'ts': now,
        'event': 'SubagentStop',
        **_AGENT,
        'outcome': 'blocked',
        'repair_brief': 'older-brief',
    }
    last = {**older, 'outcome': 'not_judged', 'repair_brief': '', 'reason': 'the last stop'}
    (root / '.convoy' / 'hook.log').write_text(
        json.dumps(older) + '\n' + json.dumps(last) + '\n', encoding='utf-8'
    )

    result = decide(_payload(root), env)

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'the last stop' in result.stderr and 'older-brief' not in result.stderr
    assert result.record is not None and result.record['outcome'] == 'not_judged'


def test_a_product_red_at_the_second_stop_is_a_residual_red(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _stamped(root, _missing_tool(), _check('bad', _RED))
    env = _env_trusting(tmp_path, root)

    first = decide(_stop_payload(root, None), env)
    second = decide(_stop_payload(root, None, stop_hook_active=True), env)

    assert 'Repair it' in first.stderr
    assert second.record is not None
    assert second.record['outcome'] == 'blocked'
    assert second.record['reason'].startswith('red on the retry')


def test_the_hook_s_log_names_the_checks_it_did_not_run(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(
        root,
        _check('core-only', _OK, phases='"core"'),
        _check('api-only', _OK, phases='"api"'),
    )
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: api]', 'Edit')

    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))

    assert result.record is not None
    (left,) = result.record['left_out']
    assert left['name'] == 'core-only'
    assert 'api' in left['reason']


def test_a_pinned_file_in_the_workspace_is_told_to_be_put_back(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('oracle', _OK) + f"pins = {{ 'data.txt' = '{'ab' * 32}' }}\n")
    (root / 'data.txt').write_text('changed', encoding='utf-8')

    result = decide(_stop_payload(root, None), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    (said,) = [line for line in result.stderr.splitlines() if 'put back' in line]
    assert 'data.txt' in said


# --- repeats --------------------------------------------------------------------------------------


def _killed_and_counted(runs: Path, more: str = '') -> str:
    code = f"import time; open('{runs.as_posix()}', 'a').write('x'); time.sleep(60)"
    return _check('slow', f'"{sys.executable}" -c "{code}"') + f'timeout_seconds = 1\n{more}'


@dataclass
class _NearDeadline:
    """The waits of a firing that take nothing, with a deadline *left* seconds away."""

    left: float

    def slot(self, spec: Any, workspace: Path) -> AbstractContextManager[Turn]:
        return nullcontext(Turn())

    def judge(self, spec: Any, lock: Path) -> None:
        return None

    def deadline(self) -> float:
        return time.monotonic() + self.left


def test_a_hook_gate_repeats_a_killed_check_only_before_its_deadline(tmp_path: Path) -> None:
    root, runs = tmp_path / 'proj', tmp_path / 'runs'
    _project(root, _killed_and_counted(runs))
    env = _env_trusting(tmp_path, root)

    near = decide(_stop_payload(root, None), env, _NearDeadline(1.5))

    assert runs.read_text(encoding='utf-8') == 'x'
    assert near.record is not None
    assert 'not repeated: no time left' in near.record['checks'][0]['detail']
    assert run_hook(json.dumps(_stop_payload(root, None)).encode(), env) == HOOK_EXIT_FEEDBACK
    assert runs.read_text(encoding='utf-8') == 'xxx', 'a firing with time left repeats once'


def test_the_deadline_of_a_firing_is_its_timeout_less_the_margin_from_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hook_module.time, 'monotonic', lambda: 1000.0)
    with ExitStack() as held:
        waits = hook_module._FiringWaits({}, held)
        monkeypatch.setattr(hook_module.time, 'monotonic', lambda: 1500.0)
        assert waits.deadline() == 1000.0 + HOOK_TIMEOUT_SECONDS - HOOK_MARGIN_SECONDS


# --- what git is asked about the tree, and the time of a firing ----------------------------------


def _recorded(env: dict[str, str]) -> dict[str, Any]:
    (folder,) = Path(env['CONVOY_HOME'], 'store').iterdir()
    return json.loads((folder / 'envelope.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize(
    ('seconds', 'tree', 'clean'),
    [(0.5, 'a' * 40, True), (3, 'a' * 40, None), (29, None, None), (600, None, None)],
)
def test_a_slow_git_takes_no_more_of_a_firing_than_its_plan_keeps_for_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: LockClock,
    seconds: float,
    tree: str | None,
    clean: bool | None,
) -> None:
    """Of the eight questions each had its own 30 s, and the plan of the firing had none of them."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    git = SlowGit(monkeypatch, clock, seconds)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    assert git.asked
    assert clock.now <= 2 * LOOK_LIMIT_SECONDS == 20
    (line,) = _log_lines(root)
    assert line['outcome'] == 'completed'
    envelope = _recorded(env)
    assert (envelope['tree'], envelope['clean']) == (tree, clean)


@pytest.mark.parametrize(
    ('left', 'clean'), [(LOOK_LIMIT_SECONDS, True), (4, None), (1, None), (0, None), (-100, None)]
)
def test_the_look_after_the_checks_ends_by_the_deadline_of_the_firing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: LockClock,
    left: float,
    clean: bool | None,
) -> None:
    """Every question takes a second, and the checks have left less than a look may take."""
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    git = SlowGit(monkeypatch, clock, 1)
    deadline = HOOK_TIMEOUT_SECONDS - HOOK_MARGIN_SECONDS
    run = gate_service.SubprocessGateRunner.run

    def late(runner: Any, *arguments: Any) -> Any:
        results = run(runner, *arguments)
        git.asked.clear()
        clock.now = deadline - left
        return results

    monkeypatch.setattr(gate_service.SubprocessGateRunner, 'run', late)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    assert clock.now <= deadline - min(left, 0)
    assert bool(git.asked) == (left > 1)
    envelope = _recorded(env)
    assert (envelope['tree'], envelope['clean']) == ('a' * 40, clean)


def test_the_repeats_of_the_checks_leave_the_last_look_its_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: LockClock
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('ok', _OK))
    env = _env_trusting(tmp_path, root)
    given: list[float] = []

    class Told(gate_service.SubprocessGateRunner):
        def __init__(self, *arguments: Any, deadline: float, **options: Any) -> None:
            given.append(deadline)
            super().__init__(*arguments, deadline=deadline, **options)

    monkeypatch.setattr(gate_service, 'SubprocessGateRunner', Told)
    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_SILENT
    assert given == [HOOK_TIMEOUT_SECONDS - HOOK_MARGIN_SECONDS - LOOK_LIMIT_SECONDS]


# --- checks that are outside a hook's scope -----------------------------------------------------


def _reading(ran: Path) -> str:
    """A check that declares ``reads`` and would leave *ran* behind and be red."""
    code = f"open('{ran.as_posix()}', 'w').close(); raise SystemExit(1)"
    return (
        _check('scope', f'"{sys.executable}" -c "{code}" ${{CONVOY_BASE}}') + "reads = ['base']\n"
    )


def _joined_only(ran: Path) -> str:
    code = f"open('{ran.as_posix()}', 'w').close(); raise SystemExit(1)"
    return _check('joined', f'"{sys.executable}" -c "{code}"') + "judged_at = 'integration'\n"


def _advising() -> str:
    return _check('advice', _OK).replace('blocking = true', 'blocking = false')


@pytest.mark.parametrize(
    ('outside', 'name', 'why'),
    [(_reading, 'scope', 'reads'), (_joined_only, 'joined', 'integration')],
)
def test_a_hook_lists_a_check_outside_its_scope_and_judges_the_others(
    tmp_path: Path, outside: Callable[[Path], str], name: str, why: str
) -> None:
    root, ran = tmp_path / 'proj', tmp_path / 'ran'
    _stamped(root, _check('ok', _OK), outside(ran))

    result = decide(_stop_payload(root, None), _env_trusting(tmp_path, root))

    assert (result.exit_code, result.stderr) == (HOOK_EXIT_SILENT, '')
    assert result.record is not None
    assert result.record['outcome'] == 'completed'
    assert [each['name'] for each in result.record['checks']] == ['ok']
    (left,) = result.record['left_out']
    assert left['name'] == name and why in left['reason']
    assert not ran.exists()


@pytest.mark.parametrize(
    ('outside', 'name'), [(_reading, 'scope'), (_joined_only, 'joined')], ids=['reads', 'joined']
)
@pytest.mark.parametrize('retry', [False, True], ids=['first', 'retry'])
def test_a_hook_with_nothing_left_to_judge_writes_not_judged_and_refuses_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    outside: Callable[[Path], str],
    name: str,
    retry: bool,
) -> None:
    root, ran = tmp_path / 'proj', tmp_path / 'ran'
    _stamped(root, outside(ran), _advising())
    env = _env_trusting(tmp_path, root)

    judged = _fire(root, env, _stop_payload(root, None, **_AGENT, stop_hook_active=retry))
    told = _fire(root, env, _payload(root))

    assert (judged, told) == (HOOK_EXIT_SILENT, HOOK_EXIT_SILENT)
    assert capsys.readouterr().err == ''
    stop, message = _log_lines(root)
    assert (stop['outcome'], stop['checks']) == ('not_judged', [])
    assert 'nothing was left to judge' in stop['reason']
    assert [each['name'] for each in stop['left_out']] == [name, 'advice']
    assert (message['outcome'], message['leg']) == ('not_judged', 'messenger')
    assert message['reused_from'] == stop['ts']
    assert (message['reason'], message['left_out']) == (stop['reason'], stop['left_out'])
    assert not ran.exists()


def test_a_messenger_that_finds_nothing_to_judge_writes_the_line_too(tmp_path: Path) -> None:
    root, ran = tmp_path / 'proj', tmp_path / 'ran'
    _stamped(root, _reading(ran))

    result = decide(_payload(root), _env_trusting(tmp_path, root))

    assert (result.exit_code, result.stderr) == (HOOK_EXIT_SILENT, '')
    assert result.record is not None
    assert result.record['outcome'] == 'not_judged'
    assert [each['name'] for each in result.record['left_out']] == ['scope']
    assert not ran.exists()


def test_a_hook_with_nothing_to_judge_does_not_wait_for_another_gate(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _stamped(root, _reading(tmp_path / 'ran'))
    env = _env_trusting(tmp_path, root)

    with (
        _another_gate(env),
        judge_lock(root / '.convoy' / 'judge.lock', wait_seconds=0, poll_seconds=0.01),
    ):
        assert _fire(root, env, _stop_payload(root, None, **_AGENT)) == HOOK_EXIT_SILENT

    (line,) = _log_lines(root)
    assert (line['outcome'], line['waited_s']) == ('not_judged', None)


def test_a_phase_whose_only_check_is_outside_the_hook_s_scope_is_not_judged(
    tmp_path: Path,
) -> None:
    root, ran = tmp_path / 'proj', tmp_path / 'ran'
    scope = _reading(ran) + "phases = ['core']\n"
    _stamped(root, scope, _check('api', _OK, phases='"api"'))
    transcript = _transcript(tmp_path / 't.jsonl', 'Do it [convoy-phase: core]', 'Edit')

    result = decide(_stop_payload(root, transcript), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None
    assert result.record['outcome'] == 'not_judged'
    assert [each['name'] for each in result.record['left_out']] == ['scope', 'api']
    assert not ran.exists()


def test_a_hook_still_refuses_a_file_with_no_blocking_check(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _stamped(root, _advising())

    result = decide(_stop_payload(root, None), _env_trusting(tmp_path, root))

    assert result.exit_code == HOOK_EXIT_FEEDBACK
    assert 'no blocking check' in result.stderr
    assert result.record is not None and result.record['outcome'] == 'usage'


# --- what the judged agent may put in the place of the hook's files ------------------------


def _red_project(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    return root, _env_trusting(tmp_path, root)


@pytest.mark.parametrize(
    'put', [Path.mkdir, pytest.param(put_a_pipe, marks=needs_named_pipes)], ids=['folder', 'pipe']
)
@pytest.mark.parametrize('name', ['hook.log', 'hook.log.lock'])
def test_a_log_that_is_no_file_loses_the_line_and_not_the_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    put: Callable[[Path], object],
) -> None:
    root, env = _red_project(tmp_path)
    put(root / '.convoy' / name)
    event = _writer_stop(tmp_path, root, 'agent-a')
    script_the_lock_clock(monkeypatch).wall = lambda: 0.0  # nothing is old enough to be removed

    assert without_waiting(lambda: run_hook(event, env)) == HOOK_EXIT_FEEDBACK

    said = capsys.readouterr().err
    assert 'hook-red-marker' in said
    assert 'could not append' in said and 'not a regular file' in said
    # The messenger finds no line there and gates by itself.
    told = without_waiting(lambda: decide(_payload(root), env))
    assert told.exit_code == HOOK_EXIT_FEEDBACK and 'hook-red-marker' in told.stderr


def test_a_folder_in_the_place_of_the_judge_lock_is_a_gate_that_could_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, env = _red_project(tmp_path)
    lock = root / '.convoy' / hook_module.JUDGE_LOCK_NAME
    lock.mkdir()
    clock = script_the_lock_clock(monkeypatch)

    first = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    said = capsys.readouterr().err
    retry = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)

    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    assert 'could not run' in said and 'not a regular file' in said and 'judge.lock' in said
    assert clock.now == 0


@needs_named_pipes
def test_a_pipe_in_the_place_of_the_judge_lock_does_not_keep_the_gate(tmp_path: Path) -> None:
    root, env = _red_project(tmp_path)
    lock = put_a_pipe(root / '.convoy' / hook_module.JUDGE_LOCK_NAME)
    os.utime(lock, (1, 1))

    fired = without_waiting(lambda: run_hook(_writer_stop(tmp_path, root, 'agent-a'), env))

    assert fired == HOOK_EXIT_FEEDBACK
    assert _log_lines(root)[0]['outcome'] == 'blocked'


@needs_named_pipes
def test_a_transcript_that_is_a_pipe_is_one_that_cannot_be_read(tmp_path: Path) -> None:
    facts = without_waiting(lambda: read_transcript(put_a_pipe(tmp_path / 't.jsonl')))

    assert facts.mutated is True and facts.readable is False


# --- odd text in what the hook reads and writes ---------------------------------------------


@pytest.mark.parametrize('mark', ['\u2028', '\u2029', '\x85', '\x0b', '\x0c', '\x1e'])
def test_a_verdict_whose_text_holds_another_line_end_reaches_the_messenger(
    tmp_path: Path, mark: str
) -> None:
    """A line of the log ends at a line feed alone; JSON escapes some of these and not others."""
    root = tmp_path / 'proj'
    runs = tmp_path / 'runs'
    count = f"\"{sys.executable}\" -c \"open(r'{runs}', 'a').write('x'); exit(1)\""
    hint = json.dumps(f'before{mark}after')[1:-1]
    spec = _project(root, _check('bad', count) + f'repair_hint = "{hint}"\n')
    assert mark in load_gate_spec(spec.read_text(encoding='utf-8')).checks[0].repair_hint
    env = _env_trusting(tmp_path, root)

    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_FEEDBACK
    told = decide(_payload(root, tool_response={'agentId': 'agent-a'}), env)

    assert told.exit_code == HOOK_EXIT_FEEDBACK
    assert f'before{mark}after' in told.stderr
    assert runs.read_text(encoding='utf-8') == 'x', 'the messenger judged again'


_TOO_DEEP = '[' * 100_000


def test_an_event_nested_too_deep_is_no_event(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_hook(_TOO_DEEP.encode(), {}) == HOOK_EXIT_FEEDBACK
    assert 'not hook JSON' in capsys.readouterr().err


def test_a_transcript_line_nested_too_deep_is_passed_over(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path / 't.jsonl', 'the brief', 'Read')
    written = transcript.read_text(encoding='utf-8')

    transcript.write_text(f'{_TOO_DEEP}\n{written}', encoding='utf-8')
    assert read_transcript(transcript).brief == 'the brief'
    assert read_transcript(transcript).mutated is False
    transcript.write_text(f'{written}{_TOO_DEEP}\n', encoding='utf-8')
    assert read_transcript(transcript).readable is True


def test_a_name_with_half_a_character_is_logged(tmp_path: Path) -> None:
    """JSON can name half of a character, and no encoding has it."""
    root, env = _red_project(tmp_path)
    event = _writer_stop(tmp_path, root, 'agent-a', agent_type='half \ud800')

    assert run_hook(event, env) == HOOK_EXIT_FEEDBACK
    assert _log_lines(root)[0]['agent_type'] == 'half \ud800'


def test_a_nul_in_an_asset_is_a_gate_that_could_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It ended the hook in an error, and the agent stopped with nobody the wiser."""
    root = tmp_path / 'proj'
    _project(
        root,
        _check('held-out', _OK).replace('independent = false', 'independent = true')
        + 'asset = "a\\u0000"\n',
    )
    env = _env_trusting(tmp_path, root)

    assert run_hook(_writer_stop(tmp_path, root, 'agent-a'), env) == HOOK_EXIT_FEEDBACK

    said = capsys.readouterr().err
    assert 'could not run' in said and "'held-out': 'asset' holds a NUL" in said
    assert _log_lines(root)[0]['outcome'] == 'usage'


def test_a_trust_list_nested_too_deep_trusts_nothing(tmp_path: Path) -> None:
    root, env = _red_project(tmp_path)
    (Path(env['CONVOY_HOME']) / 'hook-trust.toml').write_text('a = ' + '[' * 20_000, 'utf-8')

    result = decide(_payload(root), env)

    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'untrusted'


# --- an error nobody foresaw ----------------------------------------------------------------


def _raise_in(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise KeyError('nobody-foresaw-this')

    monkeypatch.setattr(hook_module, name, fail)


def test_an_unforeseen_error_refuses_the_first_stop_and_lets_the_second_go_unjudged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In the middle of the gate, with the judge lock held, and again at the retry."""
    root, env = _red_project(tmp_path)
    with monkeypatch.context() as broken:
        _raise_in(broken, 'repair_brief')
        first = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
        said = capsys.readouterr().err
        retry = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)

    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    assert 'the gate could not run' in said and "KeyError: 'nobody-foresaw-this'" in said
    refused, released = _log_lines(root)
    assert (refused['outcome'], refused['exit_code']) == ('usage', HOOK_EXIT_FEEDBACK)
    assert (released['outcome'], released['exit_code']) == ('not_judged', HOOK_EXIT_SILENT)
    for line in (refused, released):
        assert 'nobody-foresaw-this' in line['error']
        assert line['spec'].endswith('gate.toml') and line['workspace'] == str(root)
    assert 'nobody-foresaw-this' in released['reason'] and 'ungated' in released['reason']
    assert not (root / '.convoy' / hook_module.JUDGE_LOCK_NAME).exists()

    told = decide(_payload(root, tool_response={'agentId': 'agent-a'}), env)
    assert told.exit_code == HOOK_EXIT_FEEDBACK
    assert 'not judged' in told.stderr and 'nobody-foresaw-this' in told.stderr


def test_an_unforeseen_error_of_the_messenger_is_told_to_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, env = _red_project(tmp_path)
    _raise_in(monkeypatch, 'run_gate')

    assert run_hook(json.dumps(_payload(root)).encode(), env) == HOOK_EXIT_FEEDBACK
    assert 'could not run' in capsys.readouterr().err
    assert _log_lines(root)[0]['outcome'] == 'usage'


@pytest.mark.parametrize('place', ['find_gate_spec', 'judged_target', 'refusal_reason'])
def test_an_unforeseen_error_before_the_trust_is_known_writes_no_file_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], place: str
) -> None:
    root = tmp_path / 'proj'
    _project(root, _check('bad', _RED))
    _raise_in(monkeypatch, place)
    env = _home(tmp_path)

    first = run_hook(_writer_stop(tmp_path, root, 'agent-a'), env)
    capsys.readouterr()
    retry = run_hook(_writer_stop(tmp_path, root, 'agent-a', stop_hook_active=True), env)

    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    assert _log_lines(root) == []
    said = capsys.readouterr().err
    assert 'nobody-foresaw-this' in said and 'stops ungated' in said


@pytest.mark.parametrize('place', ['refusal_reason', 'working_tree_of', 'gated_tree', '_mismatch'])
def test_an_unforeseen_error_once_the_trust_is_known_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """In the log of the anchor, for an agent whose worktree goes away."""
    project, worktree = _project_with_worktree(tmp_path, _check('ok', _OK))
    env = _env_trusting(tmp_path, project)
    with monkeypatch.context() as broken:
        _raise_in(broken, place)
        first = run_hook(_writer_stop(tmp_path, worktree, 'agent-a'), env)
        retry = run_hook(_writer_stop(tmp_path, worktree, 'agent-a', stop_hook_active=True), env)

    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    assert [line['outcome'] for line in _log_lines(project)] == ['usage', 'not_judged']
    told = decide(_payload(project, tool_response={'agentId': 'agent-a'}), env)
    assert told.exit_code == HOOK_EXIT_FEEDBACK and 'nobody-foresaw-this' in told.stderr


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows finds the project above such a path')
def test_an_event_whose_folder_no_system_takes_is_refused_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, env = _red_project(tmp_path)
    nowhere = root / 'sub\x00'

    first = run_hook(_writer_stop(tmp_path, nowhere, 'agent-a'), env)
    refused = capsys.readouterr().err
    retry = run_hook(_writer_stop(tmp_path, nowhere, 'agent-a', stop_hook_active=True), env)
    released = capsys.readouterr().err

    assert (first, retry) == (HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT)
    for said in (refused, released):
        assert 'could not run' in said and 'embedded null' in said


def test_a_line_that_cannot_be_written_for_any_reason_is_told_and_not_raised(
    tmp_path: Path,
) -> None:
    told = append_log(tmp_path / 'hook.log', {'no': object()})
    assert told is not None and 'could not append' in told and 'not JSON serializable' in told


# --- a retry whose gate cannot run is told to the orchestrator -------------------------------


def _stopped_twice_and_told(
    tmp_path: Path, project: Path, worktree: Path, env: dict[str, str], brief: str = 'work'
) -> str:
    """What the messenger says of an isolated agent whose gate could run at neither stop."""
    transcript = _transcript(tmp_path / 'isolated.jsonl', brief, 'Edit')
    for active, code in ((False, HOOK_EXIT_FEEDBACK), (True, HOOK_EXIT_SILENT)):
        stop = _stop_payload(worktree, transcript, agent_id='agent-a', stop_hook_active=active)
        assert without_waiting(partial(run_hook, json.dumps(stop).encode(), env)) == code
    refused, released = _log_lines(project)
    assert (refused['outcome'], released['outcome']) == ('usage', 'not_judged')
    assert refused['error'] in released['reason'] and refused['error'] == released['error']
    told = decide(
        _payload(
            project,
            tool_input={'isolation': 'worktree'},
            tool_response={'agentId': 'agent-a'},
        ),
        env,
    )
    assert told.exit_code == HOOK_EXIT_FEEDBACK
    assert 'agent-a was not judged' in told.stderr
    return told.stderr


@pytest.mark.parametrize(
    'error',
    [
        OSError(28, 'No space left on device'),
        UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'),
        SpecError('the file is wrong'),
        GateUsageError('the request is wrong'),
        RuntimeError('nobody foresaw this'),
    ],
    ids=lambda error: type(error).__name__,
)
def test_every_kind_of_error_at_the_retry_reaches_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('ok', _OK))
    env = _env_trusting(tmp_path, project)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(hook_module, 'run_gate', fail)

    assert str(error) in _stopped_twice_and_told(tmp_path, project, worktree, env)


def test_a_spec_that_does_not_load_reaches_the_orchestrator_at_the_retry(tmp_path: Path) -> None:
    project, worktree = _project_with_worktree(
        tmp_path, _check('ok', _OK).replace('exit(0)', 'exit(0)\\u0000')
    )
    env = _env_trusting(tmp_path, project)

    assert 'holds a NUL' in _stopped_twice_and_told(tmp_path, project, worktree, env)


def test_a_phase_no_check_has_reaches_the_orchestrator_at_the_retry(tmp_path: Path) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('ok', _OK, phases='"core"'))
    env = _env_trusting(tmp_path, project)
    brief = 'work [convoy-phase: nope]'

    assert "'nope'" in _stopped_twice_and_told(tmp_path, project, worktree, env, brief)


@pytest.mark.parametrize(
    'put', [Path.mkdir, pytest.param(put_a_pipe, marks=needs_named_pipes)], ids=['folder', 'pipe']
)
def test_what_stands_in_the_place_of_the_judge_lock_reaches_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, put: Callable[[Path], object]
) -> None:
    project, worktree = _project_with_worktree(tmp_path, _check('ok', _OK))
    env = _env_trusting(tmp_path, project)
    lock = worktree / '.convoy' / hook_module.JUDGE_LOCK_NAME
    put(lock)
    # Dated in the future, so that what goes by its age never has any.
    os.utime(lock, (4e9, 4e9))
    script_the_lock_clock(monkeypatch)

    assert 'not a regular file' in _stopped_twice_and_told(tmp_path, project, worktree, env)


@pytest.mark.parametrize('what', ['red', 'no event', 'no log'])
def test_a_stderr_nobody_reads_leaves_the_hook_its_exit_code(tmp_path: Path, what: str) -> None:
    """A write into it fails once more as Python ends, which made the exit code 120."""
    root, env = _red_project(tmp_path)
    if what == 'no log':
        (root / '.convoy' / 'hook.log').mkdir()
    event = b'no event' if what == 'no event' else _writer_stop(tmp_path, root, 'agent-a')
    reader, writer = os.pipe()
    os.close(reader)
    try:
        ended = subprocess.run(
            [sys.executable, '-m', 'convoy', 'hook'],
            input=event,
            stdout=subprocess.PIPE,
            stderr=writer,
            env={**os.environ, **env},
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )
    finally:
        os.close(writer)

    assert (ended.returncode, ended.stdout) == (HOOK_EXIT_FEEDBACK, b'')
    if what == 'red':
        assert _log_lines(root)[0]['exit_code'] == HOOK_EXIT_FEEDBACK
