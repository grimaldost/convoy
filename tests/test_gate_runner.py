"""Tests for the subprocess gate runner against a real ``tmp_path`` workspace.

These genuinely spawn processes on this machine: a passing check (exit 0), a
failing check (exit 1, which must carry a non-empty detail), and a hanging check
run under a short timeout (which must go red with a detail that names the
timeout). ``sys.executable`` is reused so every command runs under the same
interpreter as the test.
"""

import errno
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from clocks import (
    HANG_GUARD_SECONDS,
    let_the_kill_finish,
    refuse_the_kill,
    start_timeouts_when,
    without_a_container,
)
from survivors import PRINTED, surviving_process, wait_for_file

from convoy.core.gate import CheckResult, decide, repair_brief
from convoy.core.spec import Check, SpecError, load_gate_spec, load_series
from convoy.interface import gate_runner
from convoy.interface.gate_runner import SubprocessGateRunner, gate_env

_PY = sys.executable


def _check(name: str, run: str) -> Check:
    """A blocking check with the given command; independence is irrelevant here."""
    return Check(name=name, run=run, blocking=True)


def test_exit_zero_passes(tmp_path: Path) -> None:
    runner = SubprocessGateRunner()
    (result,) = runner.run(tmp_path, [_check('ok', f'"{_PY}" -c "exit(0)"')])
    assert isinstance(result, CheckResult)
    assert result.passed is True
    assert result.detail == ''
    assert result.check.name == 'ok'


def test_exit_nonzero_fails_with_detail(tmp_path: Path) -> None:
    runner = SubprocessGateRunner()
    (result,) = runner.run(tmp_path, [_check('bad', f'"{_PY}" -c "exit(1)"')])
    assert result.passed is False
    assert result.detail != ''


def test_stderr_tail_is_in_the_detail(tmp_path: Path) -> None:
    # A failing check that prints to stderr should surface that text in the detail
    # so a fix loop has something to re-brief with.
    command = f'"{_PY}" -c "import sys; sys.stderr.write(\'boom-marker\'); sys.exit(1)"'
    runner = SubprocessGateRunner()
    (result,) = runner.run(tmp_path, [_check('bad', command)])
    assert result.passed is False
    assert 'boom-marker' in result.detail


def test_a_hang_times_out_and_the_detail_says_only_that(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    runner = SubprocessGateRunner(timeout_seconds=1.0)
    command = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    (result,) = runner.run(tmp_path, [_check('hang', command)])
    assert result.passed is False
    assert result.detail == 'timed out after 1s'


def test_the_limit_of_a_check_replaces_the_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    checks = [replace(_check('own', hang), timeout_seconds=1), _check('plain', 'exit 0')]
    runner = SubprocessGateRunner(timeout_seconds=HANG_GUARD_SECONDS * 2)
    own, plain = runner.run(tmp_path, checks)
    assert (own.timed_out, own.detail) == (True, 'timed out after 1s')
    assert (own.timeout_seconds, plain.timeout_seconds) == (1, HANG_GUARD_SECONDS * 2)


def test_a_check_that_never_ran_still_names_the_limit_it_had(tmp_path: Path) -> None:
    (tmp_path / 'oracle.py').write_text('', encoding='utf-8')
    check = replace(_check('oracle', 'exit 0'), independent=True, asset=str(tmp_path / 'oracle.py'))
    (result,) = SubprocessGateRunner(timeout_seconds=9).run(tmp_path, [check])
    assert (result.duration_s, result.timeout_seconds) == (None, 9)


def test_a_timeout_with_a_survivor_says_so_and_the_next_check_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    with surviving_process(tmp_path) as survivor:
        # One per check, in order: the second is waited for until it has run.
        ready = iter([survivor.wait_until_orphaned, lambda: wait_for_file(tmp_path / 'next-ran')])
        start_timeouts_when(monkeypatch, lambda: next(ready)())
        checks = [_check('stuck', survivor.hangs), _check('next', 'echo yes> next-ran')]
        stuck, following = SubprocessGateRunner(timeout_seconds=2.0).run(tmp_path, checks)
        assert survivor.answers()

    assert stuck.passed is False
    assert stuck.timed_out is True
    assert stuck.exit_code is None
    assert stuck.detail.startswith('timed out after 2s')
    assert 'survived' in stuck.detail
    assert 'kill' not in stuck.detail, 'a command that has exited gets none on Windows'
    assert stuck.killed_by == ('process tree' if os.name == 'nt' else 'process group')
    assert stuck.survivor is True
    assert PRINTED in stuck.output_tail
    assert following.check.name == 'next'


def test_a_kill_that_cannot_start_leaves_a_red_check_and_the_next_check_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of the check only its first process is ended then, and what it started is a survivor."""
    over = tmp_path / 'over'
    without_a_container(monkeypatch)
    refuse_the_kill(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=0.5)
    with surviving_process(tmp_path) as survivor:
        script = tmp_path / 'stuck.py'
        script.write_text(
            'import os, subprocess, time\n'
            f'subprocess.run({survivor.exits!r}, shell=True)\n'
            f'guard = time.monotonic() + {HANG_GUARD_SECONDS}\n'
            f'while not os.path.exists({str(over)!r}) and time.monotonic() < guard:\n'
            '    time.sleep(0.02)\n',
            encoding='utf-8',
        )
        ready = iter([survivor.wait_until_orphaned, lambda: wait_for_file(tmp_path / 'next-ran')])
        start_timeouts_when(monkeypatch, lambda: next(ready)())
        checks = [
            _check('stuck', f'"{_PY}" "{script}"'),
            _check('next', 'echo yes> next-ran'),
        ]
        try:
            stuck, following = SubprocessGateRunner(timeout_seconds=2.0).run(tmp_path, checks)
        finally:
            over.touch()

    assert (stuck.passed, stuck.timed_out, stuck.exit_code) == (False, True, None)
    assert stuck.detail.startswith('timed out after 2s')
    assert 'survived' in stuck.detail
    assert PRINTED in stuck.output_tail
    assert (following.check.name, following.passed) == ('next', True)


def test_a_check_past_its_limit_is_killed_at_it_with_class_cap(tmp_path: Path) -> None:
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    check = replace(_check('hang', hang), timeout_seconds=5)
    (result,) = SubprocessGateRunner(HANG_GUARD_SECONDS).run(tmp_path, [check])
    assert (result.outcome_class, result.timed_out) == ('cap', True)
    assert result.duration_s is not None and 5 <= result.duration_s < 60
    assert result.killed_by in ('job object', 'control group', 'process group')
    assert [run.killed_by for run in result.runs] == [result.killed_by]


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has job objects')
def test_on_windows_a_killed_check_leaves_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path) as grandchild:
        start_timeouts_when(monkeypatch, grandchild.wait_until_orphaned)
        checks = [_check('stuck', grandchild.hangs)]
        (stuck,) = SubprocessGateRunner(timeout_seconds=1.0).run(tmp_path, checks)
        assert not grandchild.answers()
    assert (stuck.killed_by, stuck.survivor) == ('job object', False)


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no process groups to end')
def test_on_posix_a_killed_check_leaves_no_process_of_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody can say that none is left: one in a session of its own would not be noticed."""
    without_a_container(monkeypatch)
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    with surviving_process(tmp_path, leaves_group=False) as grandchild:
        start_timeouts_when(monkeypatch, grandchild.wait_until_orphaned)
        checks = [_check('stuck', grandchild.hangs)]
        (stuck,) = SubprocessGateRunner(timeout_seconds=1.0).run(tmp_path, checks)
        assert not grandchild.answers()
    assert (stuck.killed_by, stuck.survivor) == ('process group', None)


def test_a_silent_check_is_killed_with_class_silent_and_repeated_like_any_killed_one(
    tmp_path: Path,
) -> None:
    script = tmp_path / 'quiet.py'
    script.write_text(
        'import pathlib, time\n'
        "print('a word', flush=True)\n"
        "first = pathlib.Path('was-here')\n"
        'if not first.exists():\n'
        '    first.touch()\n'
        f'    time.sleep({HANG_GUARD_SECONDS})\n',
        encoding='utf-8',
    )
    check = replace(_check('quiet', f'"{_PY}" "{script}"'), silence_seconds=5)
    (once,) = SubprocessGateRunner(HANG_GUARD_SECONDS).run(tmp_path, [check])
    assert (once.passed, once.outcome_class, once.exit_code) == (False, 'silent', None)
    assert once.timed_out is False, 'its time limit did not pass'
    assert once.detail == 'printed nothing for 5s, the limit on its silence'
    assert 'a word' in once.output_tail
    assert once.killed_by is not None

    (tmp_path / 'was-here').unlink()
    runner = SubprocessGateRunner(HANG_GUARD_SECONDS, repeat_after_kill=1)
    (again,) = runner.run(tmp_path, [check])
    assert again.passed is True
    assert [run.outcome_class for run in again.runs] == ['silent', None]
    assert (again.killed_by, again.survivor) == (None, None)
    assert again.runs[0].killed_by == once.killed_by


def test_a_silent_red_is_the_operators_and_not_to_be_repaired(tmp_path: Path) -> None:
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    check = replace(_check('quiet', hang), silence_seconds=1)
    brief = repair_brief(decide(SubprocessGateRunner().run(tmp_path, [check])))
    assert 'quiet (silent, for the operator)' in brief
    assert 'not to be repaired' in brief and 'to repair\n' not in brief


def test_results_are_one_per_check_in_order(tmp_path: Path) -> None:
    runner = SubprocessGateRunner()
    checks = [
        _check('first', f'"{_PY}" -c "exit(0)"'),
        _check('second', f'"{_PY}" -c "exit(1)"'),
        _check('third', f'"{_PY}" -c "exit(0)"'),
    ]
    results = runner.run(tmp_path, checks)
    assert isinstance(results, tuple)
    assert [r.check.name for r in results] == ['first', 'second', 'third']
    assert [r.passed for r in results] == [True, False, True]


# --- fail-closed isolation for blocking independent checks -------------------


def _touch_command(target: Path) -> str:
    """A command that creates ``target`` and exits 0, as a proof-of-execution probe.

    The path is emitted with forward slashes (``as_posix``) so it needs no
    backslash escaping inside the ``-c`` string literal; Windows accepts ``/`` as
    a separator in ``open``.
    """
    literal = target.as_posix()
    return f'"{_PY}" -c "open(\'{literal}\', \'w\').close()"'


def test_blocking_independent_in_tree_asset_fails_closed_without_running(tmp_path: Path) -> None:
    # A blocking independent check whose asset is IN the workspace must fail closed
    # and must NOT run its command. The command would create a sentinel; its
    # absence afterwards proves the command never ran.
    sentinel = tmp_path / 'ran.sentinel'
    in_tree_asset = tmp_path / 'oracle.py'
    in_tree_asset.write_text('# reachable by the implementer\n', encoding='utf-8')
    check = Check(
        name='oracle',
        run=_touch_command(sentinel),
        blocking=True,
        independent=True,
        asset=str(in_tree_asset),
    )

    (result,) = SubprocessGateRunner().run(tmp_path, [check])

    assert result.passed is False
    assert result.detail != ''
    assert not sentinel.exists(), 'the run command must not execute when isolation fails closed'


def test_blocking_independent_missing_asset_fails_closed_without_running(tmp_path: Path) -> None:
    # An out-of-tree but nonexistent asset also fails closed without running.
    sentinel = tmp_path / 'ran.sentinel'
    missing_asset = tmp_path.parent / 'no-such-oracle' / 'oracle.py'
    check = Check(
        name='oracle',
        run=_touch_command(sentinel),
        blocking=True,
        independent=True,
        asset=str(missing_asset),
    )

    (result,) = SubprocessGateRunner().run(tmp_path, [check])

    assert result.passed is False
    assert not sentinel.exists()


def test_blocking_independent_valid_out_of_tree_asset_runs(tmp_path: Path) -> None:
    # With a real out-of-tree asset, isolation holds, so the check runs normally.
    # The command creates a sentinel (proving it ran) and exits 0 (so it passes).
    outside = tmp_path.parent / f'{tmp_path.name}-oracle'
    outside.mkdir(exist_ok=True)
    asset = outside / 'oracle.py'
    asset.write_text('# out-of-tree oracle\n', encoding='utf-8')
    sentinel = tmp_path / 'ran.sentinel'
    check = Check(
        name='oracle',
        run=_touch_command(sentinel),
        blocking=True,
        independent=True,
        asset=str(asset),
    )

    (result,) = SubprocessGateRunner().run(tmp_path, [check])

    assert result.passed is True
    assert sentinel.exists(), 'an isolated check must actually run its command'


# --- environment sanitation --------------------------------------------------
#
# A check runs in the scored workspace, not in the environment convoy was launched from,
# so an inherited VIRTUAL_ENV pointing elsewhere makes a Python launcher announce a
# mismatch on stderr. _red_detail reports the tail of each stream, so that warning lands in
# the stderr tail of `detail` -- and `detail` is what the fix spawn is re-briefed with, so
# the repair agent gets pointed at a non-problem convoy itself provoked.


def test_gate_env_strips_the_mismatch_variables() -> None:
    env = gate_env(
        {
            'VIRTUAL_ENV': '/somewhere/else/.venv',
            'VIRTUAL_ENV_PROMPT': '(else)',
            'UV_PROJECT': '/somewhere/else',
            'PATH': '/usr/bin',
            'HOME': '/home/x',
        }
    )
    assert 'VIRTUAL_ENV' not in env
    assert 'VIRTUAL_ENV_PROMPT' not in env
    assert 'UV_PROJECT' not in env


@pytest.mark.parametrize('windows', [True, False])
def test_what_convoy_tells_a_check_stands_over_the_file(windows: bool) -> None:
    host = {'TOLD': 'host', 'GONE': 'host', 'KEPT': 'host'}
    by_file = {'told': 'file', 'gone': 'file'}
    env = gate_env(host, by_file, windows=windows, last={'TOLD': 'convoy', 'GONE': None})
    # Where names differ in case alone, Windows has one variable and POSIX two.
    beside = {} if windows else by_file
    assert env == {'KEPT': 'host', 'TOLD': 'convoy', **beside}


def test_gate_env_inherits_everything_else_unchanged() -> None:
    """A check legitimately needs PATH and the repo's own tooling variables."""
    source = {'PATH': '/usr/bin', 'HOME': '/home/x', 'MY_REPO_FLAG': '1', 'VIRTUAL_ENV': '/v'}
    env = gate_env(source)
    assert env == {'PATH': '/usr/bin', 'HOME': '/home/x', 'MY_REPO_FLAG': '1'}


def test_gate_env_defaults_to_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('VIRTUAL_ENV', '/somewhere/else/.venv')
    monkeypatch.setenv('CONVOY_GATE_ENV_PROBE', 'kept')
    env = gate_env()
    assert 'VIRTUAL_ENV' not in env
    assert env['CONVOY_GATE_ENV_PROBE'] == 'kept'


def test_the_check_process_does_not_see_a_stale_virtual_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: the variable is absent in the child, which is what kills the warning.

    Asserting on the child's own view rather than on warning text keeps the test tied to
    the mechanism instead of to one launcher release's wording.
    """
    monkeypatch.setenv('VIRTUAL_ENV', str(tmp_path / 'not-the-workspace' / '.venv'))
    runner = SubprocessGateRunner()
    command = f'"{_PY}" -c "import os,sys; sys.exit(1 if os.environ.get(\'VIRTUAL_ENV\') else 0)"'
    (result,) = runner.run(tmp_path, [_check('env', command)])
    assert result.passed is True, result.detail


def test_an_inherited_variable_the_check_needs_still_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The strip is surgical: sanitizing must not amount to running checks env-less."""
    monkeypatch.setenv('CONVOY_GATE_NEEDED', 'yes')
    runner = SubprocessGateRunner()
    command = (
        f'"{_PY}" -c "import os,sys; '
        f"sys.exit(0 if os.environ.get('CONVOY_GATE_NEEDED') == 'yes' else 1)\""
    )
    (result,) = runner.run(tmp_path, [_check('env', command)])
    assert result.passed is True, result.detail


# --- the detail is chosen by content, never by stream -------------------------------------
#
# `_red_detail` was `stderr.strip() or stdout.strip()`, so any content on stderr meant
# stdout was never read. The case that proves it: a subset-scoped pytest run whose
# coverage-floor failure went to stdout while stderr held only a launcher warning -- the
# answer was not truncated, it was discarded. And the bound was a character count, so a
# tail could begin inside a word and read as though the fragment were the failure.


def _red_detail_of(tmp_path: Path, command: str) -> str:
    runner = SubprocessGateRunner()
    (result,) = runner.run(tmp_path, [_check('bad', command)])
    assert result.passed is False
    return result.detail


def test_stdout_survives_when_stderr_also_has_something(tmp_path: Path) -> None:
    """The real failure on stdout is no longer discarded by a warning on stderr."""
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write('Required test coverage of 80% not reached'); "
        "sys.stderr.write('warning: VIRTUAL_ENV does not match the project'); "
        'sys.exit(1)"'
    )
    detail = _red_detail_of(tmp_path, command)
    assert 'Required test coverage' in detail
    assert 'VIRTUAL_ENV' in detail


def test_each_stream_is_labelled_so_the_reader_knows_which_is_which(tmp_path: Path) -> None:
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write('out-marker'); sys.stderr.write('err-marker'); sys.exit(1)\""
    )
    detail = _red_detail_of(tmp_path, command)
    assert 'stdout:' in detail
    assert 'stderr:' in detail
    assert detail.index('out-marker') < detail.index('err-marker')


def test_a_stream_with_nothing_on_it_is_not_mentioned(tmp_path: Path) -> None:
    command = f'"{_PY}" -c "import sys; sys.stdout.write(\'only-out\'); sys.exit(1)"'
    detail = _red_detail_of(tmp_path, command)
    assert 'only-out' in detail
    assert 'stderr' not in detail


def test_a_silent_failing_check_still_says_it_exited(tmp_path: Path) -> None:
    detail = _red_detail_of(tmp_path, f'"{_PY}" -c "exit(3)"')
    assert 'exited 3' in detail
    assert 'no output' in detail


def test_a_long_stream_is_cut_at_a_line_boundary_not_mid_token(tmp_path: Path) -> None:
    """A fragment beginning mid-word reads as though it were the failure."""
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write((chr(10)).join('xfail-reason-%04d-not-the-failure' % i "
        'for i in range(400))); sys.exit(1)"'
    )
    detail = _red_detail_of(tmp_path, command)
    lines = detail.split('stdout:\n', 1)[1].splitlines()

    assert lines[0] == '...'
    # Every carried line is whole -- none is the suffix of one the cut landed inside.
    assert all(line.startswith('xfail-reason-') for line in lines[1:])
    assert lines[-1] == 'xfail-reason-0399-not-the-failure'


def test_a_truncated_detail_says_that_it_is_a_tail(tmp_path: Path) -> None:
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write((chr(10)).join('line-%d' % i for i in range(2000))); sys.exit(1)\""
    )
    detail = _red_detail_of(tmp_path, command)
    assert '...' in detail
    assert 'line-1999' in detail
    assert 'line-0\n' not in detail


def test_neither_stream_can_crowd_the_other_out(tmp_path: Path) -> None:
    """Both are bounded, and the total stays inside one budget."""
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write('o' * 40000 + chr(10) + 'OUT-END'); "
        "sys.stderr.write('e' * 40000 + chr(10) + 'ERR-END'); sys.exit(1)\""
    )
    detail = _red_detail_of(tmp_path, command)
    assert 'OUT-END' in detail
    assert 'ERR-END' in detail
    assert len(detail) < 4500


def test_a_short_stream_donates_its_share_to_the_long_one(tmp_path: Path) -> None:
    """One line of stderr must not cost stdout half its budget."""
    long_only = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write((chr(10)).join('line-%d' % i for i in range(2000))); sys.exit(1)\""
    )
    with_short_stderr = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write((chr(10)).join('line-%d' % i for i in range(2000))); "
        "sys.stderr.write('one short warning'); sys.exit(1)\""
    )
    alone = _red_detail_of(tmp_path, long_only)
    together = _red_detail_of(tmp_path, with_short_stderr)

    # The stdout tail is essentially unchanged: it lost only what stderr actually used.
    alone_lines = alone.count('\n')
    together_lines = together.count('\n')
    assert together_lines >= alone_lines - 2


# --- the run record: duration and output tail, kept on green as on red ---------------------


def _one(tmp_path: Path, command: str, *, timeout: float = 300.0) -> CheckResult:
    (result,) = SubprocessGateRunner(timeout_seconds=timeout).run(tmp_path, [_check('c', command)])
    return result


def test_a_green_check_keeps_its_output_and_its_duration(tmp_path: Path) -> None:
    result = _one(tmp_path, f'"{_PY}" -c "print(\'hello-green\')"')
    assert result.passed is True
    assert result.detail == ''
    assert result.output_tail == 'stdout:\nhello-green'
    assert isinstance(result.duration_s, float)
    assert result.duration_s >= 0.0


def test_a_red_check_keeps_detail_and_adds_the_same_tail_without_the_exit_line(
    tmp_path: Path,
) -> None:
    command = (
        f'"{_PY}" -c "import sys; print(\'out-marker\'); '
        "sys.stderr.write('err-marker'); sys.exit(3)\""
    )
    result = _one(tmp_path, command)
    assert result.detail.startswith('exited 3:\n')
    assert result.output_tail == 'stdout:\nout-marker\nstderr:\nerr-marker'
    assert result.detail == f'exited 3:\n{result.output_tail}'
    assert isinstance(result.duration_s, float)


def test_a_silent_check_has_an_empty_tail(tmp_path: Path) -> None:
    assert _one(tmp_path, f'"{_PY}" -c "exit(0)"').output_tail == ''


def test_the_output_tail_is_bounded_like_the_detail(tmp_path: Path) -> None:
    command = (
        f'"{_PY}" -c "import sys; '
        "sys.stdout.write('o' * 40000 + chr(10) + 'OUT-END'); "
        "sys.stderr.write('e' * 40000 + chr(10) + 'ERR-END')\""
    )
    result = _one(tmp_path, command)
    assert result.passed is True
    assert 'OUT-END' in result.output_tail
    assert 'ERR-END' in result.output_tail
    assert len(result.output_tail) < 2100


def test_a_timed_out_check_still_records_its_duration(tmp_path: Path) -> None:
    result = _one(tmp_path, f'"{_PY}" -c "import time; time.sleep(30)"', timeout=1.0)
    assert result.timed_out is True
    assert 'timed out' in result.detail.lower()
    assert isinstance(result.duration_s, float)
    assert result.duration_s >= 0.5


def test_an_isolation_refused_result_has_no_duration_and_no_tail(tmp_path: Path) -> None:
    in_tree_asset = tmp_path / 'oracle.py'
    in_tree_asset.write_text('# reachable by the implementer\n', encoding='utf-8')
    check = Check(
        name='oracle',
        run=f'"{_PY}" -c "exit(0)"',
        blocking=True,
        independent=True,
        asset=str(in_tree_asset),
    )
    (result,) = SubprocessGateRunner().run(tmp_path, [check])
    assert result.passed is False
    assert result.duration_s is None
    assert result.output_tail == ''


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
@pytest.mark.parametrize(('length', 'truncated'), [(2000, False), (2001, True)])
def test_output_truncated_says_whether_the_tail_leaves_anything_out(
    tmp_path: Path, stream: str, length: int, truncated: bool
) -> None:
    """Blank space around the output does not count, and the other stream stays silent."""
    command = (
        f'"{_PY}" -c "import sys; sys.{stream}.write(\' \' * 50 + \'x\' * {length} + chr(10))"'
    )
    result = _one(tmp_path, command)
    assert result.output_truncated is truncated
    assert (result.output_tail == f'{stream}:\n' + 'x' * length) is not truncated
    assert result.output_path is None


# --- the environment the file sets for a check --------------------------------------------


def test_gate_env_applies_the_file_s_variables_over_the_host_s() -> None:
    env = gate_env({'KEPT': 'host', 'BOTH': 'host'}, {'BOTH': 'file', 'NEW': 'file'})
    assert env == {'KEPT': 'host', 'BOTH': 'file', 'NEW': 'file'}


def test_a_launcher_variable_the_file_sets_stands() -> None:
    host = {'VIRTUAL_ENV': '/host/.venv', 'UV_PROJECT': '/host'}
    assert gate_env(host, {'VIRTUAL_ENV': '/author/.venv'}) == {'VIRTUAL_ENV': '/author/.venv'}


@pytest.mark.parametrize(
    ('windows', 'expected'),
    [(True, {'Path': 'file'}), (False, {'PATH': 'host', 'Path': 'file'})],
)
def test_gate_env_compares_names_as_the_platform_does(
    windows: bool, expected: dict[str, str]
) -> None:
    assert gate_env({'PATH': 'host'}, {'Path': 'file'}, windows=windows) == expected


def test_gate_env_compares_names_by_this_platform_s_rule_by_default() -> None:
    env = gate_env({'PATH': 'host'}, {'Path': 'file'})
    assert env == gate_env({'PATH': 'host'}, {'Path': 'file'}, windows=sys.platform == 'win32')


@pytest.mark.parametrize(
    ('windows', 'expected'),
    [(True, {'HTTP_PROXY': 'file'}), (False, {'HTTP_PROXY': 'file', 'http_proxy': 'file'})],
)
def test_gate_env_gives_windows_one_spelling_of_a_name(
    windows: bool, expected: dict[str, str]
) -> None:
    set_by_file = {'HTTP_PROXY': 'file', 'http_proxy': 'file'}
    assert gate_env({'http_proxy': 'host'}, set_by_file, windows=windows) == expected


def test_gate_env_gives_windows_the_first_spelling_by_code_point_of_a_check_s_env() -> None:
    written = {'http_proxy': 'file', 'HTTP_PROXY': 'file'}
    check = Check(name='c', run='x', blocking=True, env=written)
    assert gate_env({}, dict(check.env), windows=True) == {'HTTP_PROXY': 'file'}


@pytest.mark.parametrize(
    ('windows', 'seen'),
    [
        (False, {'HTTP_PROXY': 'host', 'http_proxy': 'check'}),
        (True, {'http_proxy': 'check'}),
    ],
)
def test_where_a_check_s_name_drops_the_file_s_entry_posix_sees_the_host_s_again(
    windows: bool, seen: dict[str, str]
) -> None:
    text = (
        '[series]\nid = "s"\n[env]\nHTTP_PROXY = "file"\n'
        '[[checks]]\nname = "c"\nrun = "x"\nblocking = true\n'
        'env = { http_proxy = "check" }\n'
    )
    (check,) = load_gate_spec(text, env={}).checks
    assert gate_env({'HTTP_PROXY': 'host'}, dict(check.env), windows=windows) == seen


def _dump_env(tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    """What a check whose file sets *env* finds in its environment."""
    (tmp_path / 'dump.py').write_text(
        'import json, os\nwith open("seen.json", "w", encoding="utf-8") as out:\n'
        '    json.dump(dict(os.environ), out)\n',
        encoding='utf-8',
    )
    check = Check(name='dump', run=f'"{_PY}" dump.py', blocking=True, env=env)
    (result,) = SubprocessGateRunner().run(tmp_path, [check])
    assert result.passed, result.detail
    return json.loads((tmp_path / 'seen.json').read_text(encoding='utf-8'))


def test_a_check_sees_the_variables_set_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('CONVOY_ENV_PROBE_HOST', 'host')
    monkeypatch.setenv('VIRTUAL_ENV', '/host/.venv')
    seen = _dump_env(
        tmp_path,
        {'CONVOY_ENV_PROBE_FILE': 'two words; "quoted" \u00e9\nline', 'VIRTUAL_ENV': '/author'},
    )
    assert seen['CONVOY_ENV_PROBE_FILE'] == 'two words; "quoted" \u00e9\nline'
    assert seen['CONVOY_ENV_PROBE_HOST'] == 'host'
    assert seen['VIRTUAL_ENV'] == '/author'


def test_a_name_in_another_case_replaces_the_host_s_on_windows_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One variable on Windows, where names ignore case; two on POSIX, where they do not."""
    monkeypatch.setenv('CONVOY_ENV_CASE', 'host')
    seen = _dump_env(tmp_path, {'Convoy_Env_Case': 'file'})
    found = {name: value for name, value in seen.items() if name.upper() == 'CONVOY_ENV_CASE'}
    if sys.platform == 'win32':
        assert list(found.values()) == ['file']
    else:
        assert found == {'CONVOY_ENV_CASE': 'host', 'Convoy_Env_Case': 'file'}


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_both_loaders_give_the_runner_the_same_environment(tmp_path: Path, load: Callable) -> None:
    """``load_series`` with this runner is what a run gates with."""
    (tmp_path / 'probe.py').write_text(
        'import os, sys\n'
        'seen = (os.environ.get("FROM_FILE"), os.environ.get("FROM_CHECK"))\n'
        'sys.exit(0 if seen == ("file", "check") else 1)\n',
        encoding='utf-8',
    )
    text = (
        '[series]\nid = "s"\nversion = "1"\n[branches]\nbase = "b"\nintegration = "i"\n'
        '[paths]\nprompts = "p"\noutputs = "o"\n[governance]\nmodel = "m"\neffort = "low"\n'
        'permission_mode = "default"\ntimeout_seconds = 60\n'
        '[governance.budgets]\nimplementation = 1\nreview = 1\nfix = 1\n'
        '[governance.tools]\nimplementation = []\nreview = []\nfix = []\n'
        '[review]\nmax_fix_attempts = 0\n[env]\nFROM_FILE = "file"\n'
        f"[[checks]]\nname = 'probe'\nrun = '\"{_PY}\" probe.py'\nblocking = true\n"
        'env = { FROM_CHECK = "check" }\n'
        '[[prs]]\nid = "a"\nbranch = "a"\nprompt = "a.md"\nphase = "core"\n'
    )
    (result,) = SubprocessGateRunner(60).run(tmp_path, load(text).checks)
    assert result.passed, result.detail


def test_a_variable_of_one_check_reaches_neither_the_next_one_nor_convoy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('CONVOY_ENV_OF_ONE', '')  # so that the test's end removes it again
    monkeypatch.delenv('CONVOY_ENV_OF_ONE')
    (tmp_path / 'probe.py').write_text(
        'import os, sys\n'
        'wanted = (sys.argv[1:] or [None])[0]\n'
        'sys.exit(0 if os.environ.get("CONVOY_ENV_OF_ONE") == wanted else 1)\n',
        encoding='utf-8',
    )
    first = Check(
        name='sets', run=f'"{_PY}" probe.py one', blocking=True, env={'CONVOY_ENV_OF_ONE': 'one'}
    )
    second = Check(name='next', run=f'"{_PY}" probe.py', blocking=True)

    results = SubprocessGateRunner().run(tmp_path, [first, second])

    assert [result.passed for result in results] == [True, True]
    assert 'CONVOY_ENV_OF_ONE' not in os.environ


def test_two_spellings_of_one_value_reach_the_check_as_the_platform_holds_them(
    tmp_path: Path,
) -> None:
    """One variable on Windows and two on POSIX, from a file that writes both."""
    spec = load_gate_spec(
        '[series]\nid = "s"\n[env]\nconvoy_env_proxy = "p"\nCONVOY_ENV_PROXY = "p"\n'
        '[[checks]]\nname = "a"\nrun = "exit 0"\nblocking = true\n'
    )

    seen = _dump_env(tmp_path, dict(spec.checks[0].env))

    found = {name: value for name, value in seen.items() if name.upper() == 'CONVOY_ENV_PROXY'}
    if sys.platform == 'win32':
        assert found == {'CONVOY_ENV_PROXY': 'p'}
    else:
        assert found == {'CONVOY_ENV_PROXY': 'p', 'convoy_env_proxy': 'p'}


def _tool_in(folder: Path) -> str:
    """A program in *folder* that exits 0; the name a command calls it by."""
    folder.mkdir()
    if sys.platform == 'win32':
        (folder / 'convoy-probe-tool.cmd').write_text('@exit /b 0\n', encoding='utf-8')
    else:
        tool = folder / 'convoy-probe-tool'
        tool.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8', newline='\n')
        tool.chmod(0o755)
    return 'convoy-probe-tool'


def test_the_path_the_file_sets_decides_which_program_runs(tmp_path: Path) -> None:
    """Guards that the program a command names is looked for on the check's own ``PATH``."""
    tool = _tool_in(tmp_path / 'bin')
    with_it = Check(name='with', run=tool, blocking=True, env={'PATH': str(tmp_path / 'bin')})

    results = SubprocessGateRunner().run(tmp_path, [with_it, _check('without', tool)])

    assert [result.passed for result in results] == [True, False]


def test_the_commands_the_formats_document_shows_extend_path_and_remove_a_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards the forms the document gives for ``run`` on each system, which convoy only passes
    to the shell. The removal is run with the name set and without it."""
    folder = tmp_path / 'bin'
    tool = _tool_in(folder)
    monkeypatch.setenv('CONVOY_ENV_REMOVE', 'host')
    (tmp_path / 'probe.py').write_text(
        'import os, sys\nsys.exit("CONVOY_ENV_REMOVE" in os.environ)\n', encoding='utf-8'
    )
    if sys.platform == 'win32':
        extend = f'set "PATH={folder};%PATH%" && {tool}'
        remove = f'set "CONVOY_ENV_REMOVE=" && "{_PY}" probe.py'
    else:
        extend = f'export PATH="{folder}:$PATH" && {tool}'
        remove = f'env -u CONVOY_ENV_REMOVE "{_PY}" probe.py'
    checks = [
        _check('extend', extend),
        _check('remove', remove),
        _check('control', f'"{_PY}" probe.py'),
    ]

    results = SubprocessGateRunner().run(tmp_path, checks)

    assert [result.passed for result in results] == [True, True, False], results[0].detail
    monkeypatch.delenv('CONVOY_ENV_REMOVE')
    (absent,) = SubprocessGateRunner().run(tmp_path, [_check('remove', remove)])
    assert absent.passed, absent.detail


@pytest.mark.skipif(sys.platform != 'linux', reason='only Linux limits the size of one variable')
def test_the_longest_variable_the_loader_takes_on_linux_is_one_the_system_passes(
    tmp_path: Path,
) -> None:
    text = '[series]\nid = "s"\n[env]\nT = "{}"\n[[checks]]\nname = "a"\nrun = "exit 0"\n'
    text += 'blocking = true\n'

    (result,) = SubprocessGateRunner().run(
        tmp_path, load_gate_spec(text.format('q' * 131_069)).checks
    )

    assert result.passed, result.detail
    with pytest.raises(SpecError, match='too long'):
        load_gate_spec(text.format('q' * 131_070))


@pytest.mark.skipif(
    sys.platform != 'linux',
    reason='needs a C locale with an ASCII file system encoding; Windows writes every value',
)
def test_under_a_locale_that_is_not_utf8_a_value_it_cannot_write_is_refused_at_load() -> None:
    """The real case behind the refusal: a child with an ASCII file system encoding."""
    text = (
        '[series]\nid = "s"\n[env]\nTOKEN = "planted-\\u20ac"\n'
        '[[checks]]\nname = "a"\nrun = "exit 0"\nblocking = true\n'
    )
    code = (
        'import sys\n'
        'from convoy.core.spec import SpecError, load_gate_spec\n'
        'print(sys.getfilesystemencoding())\n'
        'try:\n'
        f'    load_gate_spec({text!r})\n'
        'except SpecError as refused:\n'
        '    print(refused)\n'
    )
    env = {**os.environ, 'LC_ALL': 'C', 'PYTHONUTF8': '0', 'PYTHONCOERCECLOCALE': '0'}

    child = subprocess.run(
        [_PY, '-c', code], env=env, capture_output=True, encoding='utf-8', check=True
    )

    assert child.stdout.splitlines() == [
        'ascii',
        "[env]: 'TOKEN' cannot be written in the encoding of this system",
    ]
    assert 'planted' not in child.stdout + child.stderr


# --- the class of a red -------------------------------------------------------------------------


def test_a_green_has_no_class_and_a_command_that_exits_1_is_product(tmp_path: Path) -> None:
    checks = [_check('ok', 'exit 0'), _check('bad', 'exit 1')]
    green, red = SubprocessGateRunner().run(tmp_path, checks)
    assert (green.outcome_class, red.outcome_class) == (None, 'product')


def test_a_check_that_calls_a_script_the_tree_no_longer_holds_is_product(tmp_path: Path) -> None:
    (result,) = SubprocessGateRunner().run(tmp_path, [_check('gone', f'"{_PY}" scripts/gone.py')])
    assert (result.passed, result.outcome_class) == (False, 'product')


def test_a_killed_check_is_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    hang = f'"{_PY}" -c "import time; time.sleep({HANG_GUARD_SECONDS})"'
    (result,) = SubprocessGateRunner(timeout_seconds=1.0).run(tmp_path, [_check('hang', hang)])
    assert (result.timed_out, result.outcome_class) == (True, 'cap')


def _tool(folder: Path, name: str = 'zz-tool') -> None:
    """A program *name* in *folder*, as this system finds one."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        (folder / f'{name}.cmd').write_text('@exit 0\n', encoding='utf-8')
    else:
        (folder / name).write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        (folder / name).chmod(0o755)


def test_a_required_command_absent_from_the_path_is_environment_and_runs_nothing(
    tmp_path: Path,
) -> None:
    check = replace(_check('tool', 'echo ran> ran.txt'), requires=('no-such-command-zz',))
    (result,) = SubprocessGateRunner().run(tmp_path, [check])
    assert (result.passed, result.outcome_class) == (False, 'environment')
    assert (result.exit_code, result.duration_s) == (None, None)
    assert 'no-such-command-zz' in result.detail
    assert not (tmp_path / 'ran.txt').exists()


def test_a_required_command_is_looked_for_in_the_path_the_check_runs_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(tmp_path / 'tools')
    plain = replace(_check('plain', 'zz-tool'), requires=('zz-tool',))
    path = str(tmp_path / 'tools') + os.pathsep + os.environ['PATH']
    own = replace(plain, name='own', env={'PATH': path})
    relative = replace(plain, name='relative', env={'PATH': 'tools' + os.pathsep + os.defpath})
    given = replace(plain, name='given', run='exit 0', requires=('tools/zz-tool',))

    results = SubprocessGateRunner().run(tmp_path, [plain, own, relative, given])

    assert [result.outcome_class for result in results] == ['environment', None, None, None]


def test_a_required_command_beside_convoy_and_not_in_the_workspace_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool(tmp_path / 'elsewhere')
    (tmp_path / 'ws').mkdir()
    monkeypatch.chdir(tmp_path / 'elsewhere')
    check = replace(_check('tool', 'exit 0'), requires=('zz-tool',))
    (result,) = SubprocessGateRunner().run(tmp_path / 'ws', [check])
    assert result.outcome_class == 'environment'


def test_an_exit_code_the_check_lists_is_environment(tmp_path: Path) -> None:
    checks = [
        replace(_check('listed', 'exit 9'), environment_exit_codes=(9,)),
        replace(_check('other', 'exit 1'), environment_exit_codes=(9,)),
    ]
    listed, other = SubprocessGateRunner().run(tmp_path, checks)
    assert (listed.outcome_class, listed.exit_code) == ('environment', 9)
    assert other.outcome_class == 'product'


def test_a_shell_that_cannot_be_started_is_environment_and_the_next_check_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate_runner.run_with_timeout

    def refuse_the_first(command: str, *args: Any, **kwargs: Any) -> Any:
        if command == 'first':
            raise OSError(errno.ENOENT, 'no such shell')
        return real(command, *args, **kwargs)

    monkeypatch.setattr(gate_runner, 'run_with_timeout', refuse_the_first)
    checks = [_check('first', 'first'), _check('next', 'exit 0')]
    first, following = SubprocessGateRunner().run(tmp_path, checks)
    assert (first.passed, first.outcome_class, first.duration_s) == (False, 'environment', None)
    assert 'no such shell' in first.detail
    assert following.passed is True


def test_a_command_with_a_nul_is_a_shell_that_cannot_be_started(tmp_path: Path) -> None:
    checks = [_check('nul', 'exit 0\0'), _check('next', 'exit 0')]
    first, following = SubprocessGateRunner().run(tmp_path, checks)
    assert (first.passed, first.outcome_class, first.duration_s) == (False, 'environment', None)
    assert 'the shell could not be started' in first.detail
    assert following.passed is True


@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows finds a program by PATHEXT')
def test_a_required_command_is_found_by_the_pathext_the_check_runs_with(tmp_path: Path) -> None:
    tools = tmp_path / 'tools'
    _tool(tools, 'zz-batch')
    (tools / 'zz-made-up.zzext').write_text('', encoding='utf-8')

    def needs(name: str, command: str, pathext: str) -> Check:
        env = {'PATH': str(tools), 'PATHEXT': pathext}
        return replace(_check(name, 'exit 0'), requires=(command,), env=env)

    checks = [
        needs('its-extension', 'zz-made-up', '.ZZEXT'),
        needs('written-whole', 'zz-made-up.zzext', '.ZZEXT'),
        needs('not-its-extension', 'zz-batch', '.ZZEXT'),
        # With none in the environment of the check, the names are looked up as convoy does.
        needs('none', 'zz-batch', ''),
    ]

    results = SubprocessGateRunner().run(tmp_path, checks)

    assert [result.outcome_class for result in results] == [None, None, 'environment', None]


def test_a_workspace_that_is_gone_is_no_class(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        SubprocessGateRunner().run(tmp_path / 'gone', [_check('ok', 'exit 0')])


@pytest.mark.parametrize(('isolation_class', 'expected'), [(None, None), ('seal', 'seal')])
def test_the_class_of_an_unbacked_isolation_is_the_caller_s(
    tmp_path: Path, isolation_class: str | None, expected: str | None
) -> None:
    check = replace(_check('oracle', 'exit 0'), independent=True, asset=str(tmp_path / 'gone'))
    runner = SubprocessGateRunner(isolation_class=isolation_class)
    (result,) = runner.run(tmp_path, [check])
    assert (result.passed, result.outcome_class) == (False, expected)


# --- repeats --------------------------------------------------------------------------------------


def _script(tmp_path: Path, body: str) -> str:
    """A command that counts its runs in ``runs`` and then does *body*, which sees ``number``."""
    script = tmp_path / 'counted.py'
    script.write_text(
        'import pathlib, sys, time\n'
        "runs = pathlib.Path('runs')\n"
        'number = len(runs.read_text()) + 1 if runs.exists() else 1\n'
        "runs.write_text('x' * number)\n"
        f'{body}\n',
        encoding='utf-8',
    )
    return f'"{_PY}" counted.py'


def _runs(tmp_path: Path) -> int:
    return len((tmp_path / 'runs').read_text(encoding='utf-8'))


_FAILS_ONCE = 'sys.exit(1 if number == 1 else 0)'
_HANGS = f'time.sleep({HANG_GUARD_SECONDS})'


def test_a_runner_that_is_told_no_repeats_repeats_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``convoy run`` tells it none."""
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    hangs = replace(_check('hangs', _script(tmp_path, _HANGS)), reruns=3)
    (result,) = SubprocessGateRunner(timeout_seconds=1.0).run(tmp_path, [hangs])
    assert (result.outcome_class, len(result.runs), _runs(tmp_path)) == ('cap', 1, 1)
    flaky = replace(_check('flaky', _script(tmp_path, 'sys.exit(1)')), reruns=3)
    (red,) = SubprocessGateRunner().run(tmp_path, [flaky])
    assert (red.passed, len(red.runs), _runs(tmp_path)) == (False, 1, 2)


def test_a_check_with_reruns_that_passes_once_is_green_with_each_run_listed(
    tmp_path: Path,
) -> None:
    check = replace(_check('flaky', _script(tmp_path, _FAILS_ONCE)), reruns=2)
    (result,) = SubprocessGateRunner(rerun_red=True).run(tmp_path, [check])
    assert (result.passed, result.outcome_class, result.detail) == (True, None, '')
    assert [(run.passed, run.outcome_class, run.exit_code) for run in result.runs] == [
        (False, 'product', 1),
        (True, None, 0),
    ]
    assert result.not_repeated is None


def test_a_red_that_stays_red_is_repeated_as_often_as_the_check_says(tmp_path: Path) -> None:
    check = replace(_check('bad', _script(tmp_path, 'sys.exit(1)')), reruns=2)
    runner = SubprocessGateRunner(rerun_red=True, repeat_after_kill=3)
    (result,) = runner.run(tmp_path, [check])
    assert (result.outcome_class, len(result.runs), _runs(tmp_path)) == ('product', 3, 3)


def test_a_killed_check_is_repeated_and_the_last_run_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    check = _check('once', _script(tmp_path, f'if number == 1:\n    {_HANGS}'))
    runner = SubprocessGateRunner(timeout_seconds=1.0, repeat_after_kill=2)
    (result,) = runner.run(tmp_path, [check])
    assert result.passed is True
    assert [run.outcome_class for run in result.runs] == ['cap', None]


def test_a_check_killed_after_its_last_repeat_is_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    check = _check('hangs', _script(tmp_path, _HANGS))
    runner = SubprocessGateRunner(timeout_seconds=1.0, repeat_after_kill=1)
    (result,) = runner.run(tmp_path, [check])
    assert (result.outcome_class, len(result.runs), _runs(tmp_path)) == ('cap', 2, 2)


@pytest.mark.parametrize(
    ('left', 'runs', 'said'), [(0.5, 1, 'not repeated: no time left'), (3600, 2, None)]
)
def test_a_repeat_starts_only_when_the_limit_fits_before_the_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    left: float,
    runs: int,
    said: str | None,
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    check = _check('hangs', _script(tmp_path, _HANGS))
    runner = SubprocessGateRunner(
        timeout_seconds=1.0, repeat_after_kill=1, deadline=time.monotonic() + left
    )
    (result,) = runner.run(tmp_path, [check])
    assert (result.outcome_class, len(result.runs), result.not_repeated) == ('cap', runs, said)
    assert (said is not None) == ('not repeated' in result.detail)


@pytest.mark.parametrize(
    ('checks_after', 'left', 'started'),
    [
        (1, 200, False),  # the limit of the check itself fits, not with that of the next
        (1, 320, False),  # both limits fit, and the time of one kill but not of two
        (0, 110, False),  # its own limit fits, not the time a kill takes past it
        (1, 3600, True),
    ],
    ids=['the checks after it', 'a kill for each', 'the kill of the last check', 'everything'],
)
def test_a_repeat_leaves_room_for_the_checks_still_to_run_and_for_their_kills(
    tmp_path: Path, checks_after: int, left: float, started: bool
) -> None:
    flaky = replace(_check('flaky', _script(tmp_path, _FAILS_ONCE)), reruns=1, timeout_seconds=100)
    # Its limit is the runner's, and that it does not block changes nothing.
    after = [Check(name='after', run='exit 0', blocking=False)] * checks_after
    runner = SubprocessGateRunner(
        timeout_seconds=200.0, rerun_red=True, deadline=time.monotonic() + left
    )

    first, *rest = runner.run(tmp_path, [flaky, *after])

    said = None if started else 'not repeated: no time left'
    assert (first.passed, len(first.runs), first.not_repeated) == (started, 1 + started, said)
    assert [result.passed for result in rest] == [True] * checks_after


def test_the_pins_are_looked_at_again_before_a_repeat(tmp_path: Path) -> None:
    (tmp_path / 'data.txt').write_bytes(b'sealed')
    digest = hashlib.sha256(b'sealed').hexdigest()
    body = "pathlib.Path('data.txt').write_text('changed')\nsys.exit(1)"
    check = replace(
        _check('writes', _script(tmp_path, body)), reruns=2, pins=(('data.txt', digest),)
    )
    (result,) = SubprocessGateRunner(rerun_red=True).run(tmp_path, [check])
    assert (result.outcome_class, len(result.runs), _runs(tmp_path)) == ('product', 1, 1)
    assert (result.exit_code, result.pin_failed) == (1, False)
    assert result.duration_s is not None
    assert result.not_repeated is not None
    assert result.not_repeated.startswith('not repeated: pin failed: data.txt')
    assert result.not_repeated in result.detail
    assert 'The check did not run' not in result.detail


def test_a_killed_check_that_spoils_its_pin_stays_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_the_kill_finish(monkeypatch, drain_seconds=HANG_GUARD_SECONDS)
    start_timeouts_when(monkeypatch, lambda: wait_for_file(tmp_path / 'spoiled'))
    (tmp_path / 'data.txt').write_bytes(b'sealed')
    digest = hashlib.sha256(b'sealed').hexdigest()
    body = (
        "pathlib.Path('data.txt').write_text('changed')\n"
        "pathlib.Path('spoiled').write_text('')\n"
        f'{_HANGS}'
    )
    check = replace(_check('writes', _script(tmp_path, body)), pins=(('data.txt', digest),))
    runner = SubprocessGateRunner(timeout_seconds=1.0, repeat_after_kill=2)

    (result,) = runner.run(tmp_path, [check])

    assert (result.outcome_class, result.timed_out, len(result.runs)) == ('cap', True, 1)
    assert result.duration_s is not None
    assert result.detail.startswith('timed out after 1s\nnot repeated: pin failed: ')


def test_a_product_red_whose_repeat_cannot_start_the_shell_stays_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate_runner.run_with_timeout
    started: list[str] = []

    def refuse_the_second(command: str, *args: Any, **kwargs: Any) -> Any:
        started.append(command)
        if len(started) > 1:
            raise OSError(errno.ENOENT, 'no such shell')
        return real(command, *args, **kwargs)

    class Kept:
        def save_output(
            self, position: int, name: str, stdout: str, stderr: str, *, run: int = 1
        ) -> str:
            return f'log of run {run}'

        def check_finished(self, result: CheckResult) -> None:
            pass

    monkeypatch.setattr(gate_runner, 'run_with_timeout', refuse_the_second)
    command = f'"{_PY}" -c "print(\'said-once\'); raise SystemExit(1)"'
    check = replace(_check('bad', command), reruns=2)

    (result,) = SubprocessGateRunner(recorder=Kept(), rerun_red=True).run(tmp_path, [check])

    assert (result.outcome_class, result.exit_code, len(result.runs)) == ('product', 1, 1)
    assert result.duration_s is not None
    assert 'said-once' in result.output_tail
    assert result.output_path == 'log of run 1'
    assert result.not_repeated is not None
    assert result.not_repeated.startswith(
        'not repeated: the shell could not be started: no such shell.'
    )
    assert result.not_repeated in result.detail
    brief = repair_brief(decide((result,)))
    assert '## Failing checks to repair' in brief and '- bad: exited 1:' in brief
    assert '## Reds for others' not in brief


def test_an_environment_red_is_not_repeated(tmp_path: Path) -> None:
    check = replace(
        _check('listed', _script(tmp_path, 'sys.exit(9)')),
        reruns=3,
        environment_exit_codes=(9,),
    )
    runner = SubprocessGateRunner(rerun_red=True, repeat_after_kill=3)
    (result,) = runner.run(tmp_path, [check])
    assert (result.outcome_class, _runs(tmp_path)) == ('environment', 1)
