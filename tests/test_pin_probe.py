"""Tests for the files a check pins: hashed just before it runs, and a drifted one a red."""

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from clocks import HANG_GUARD_SECONDS
from typer.testing import CliRunner

import convoy.interface.cli as cli
from convoy.core.exit_codes import EXIT_BLOCKED, EXIT_OK, EXIT_USAGE
from convoy.core.gate import CheckResult, decide, repair_brief
from convoy.core.spec import Check
from convoy.interface.gate_record import GateRecorder
from convoy.interface.gate_runner import SubprocessGateRunner
from convoy.interface.pin_probe import outside_pin_problem, pin_result

_ABSENT = 'ab' * 32


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _touch(marker: Path) -> str:
    """A command that leaves *marker*, so that a test can tell whether it ran."""
    return f'"{sys.executable}" -c "open(r\'{marker}\', \'w\').close()"'


def _pinning(pins: dict[str, str], run: str = 'exit 0', *, blocking: bool = True) -> Check:
    return Check(name='pinning', run=run, blocking=blocking, pins=tuple(pins.items()))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / 'workspace'
    folder.mkdir()
    return folder


@pytest.fixture
def helper(tmp_path: Path) -> Path:
    """A held-out file beside the workspace."""
    path = tmp_path / 'held-out' / 'helper.py'
    path.parent.mkdir()
    path.write_bytes(b'VALUE = 1\n')
    return path


def _refused(workspace: Path, check: Check) -> CheckResult:
    result = pin_result(workspace, check)
    assert result is not None
    assert result.passed is False
    assert result.pin_failed is True
    assert (result.exit_code, result.duration_s, result.timed_out) == (None, None, False)
    assert result.detail.startswith('pin failed')
    assert 'did not run' in result.detail
    return result


# --- the probe ----------------------------------------------------------------------------


def test_a_check_without_pins_or_whose_files_match_may_run(workspace: Path, helper: Path) -> None:
    assert pin_result(workspace, _pinning({})) is None
    assert pin_result(workspace, _pinning({str(helper): _digest(b'VALUE = 1\n')})) is None


def test_every_file_that_failed_is_named_with_both_digests_or_the_reason(
    workspace: Path, helper: Path
) -> None:
    held = helper.parent
    (held / 'same.py').write_bytes(b'same')
    pins = {
        str(helper): _digest(b'VALUE = 0\n'),
        str(held / 'gone.py'): _ABSENT,
        str(held): _ABSENT,
        f'{held}/nul\x00.py': _ABSENT,
        str(held / 'same.py'): _digest(b'same'),
    }
    detail = _refused(workspace, _pinning(pins)).detail
    assert (
        f'{helper} (expected {_digest(b"VALUE = 0\n")}, found {_digest(b"VALUE = 1\n")})' in detail
    )
    assert f'{held / "gone.py"} (expected {_ABSENT}, but there is no such file)' in detail
    assert f'{held} (expected {_ABSENT}, but it is not a file)' in detail
    assert f'(expected {_ABSENT}, but it cannot be read: ' in detail
    assert 'same.py' not in detail
    assert detail.endswith('the check author restores the file, or pins it again.')


def test_what_the_implementer_reads_never_tells_it_to_pin_again(
    workspace: Path, helper: Path
) -> None:
    brief = repair_brief(decide([_refused(workspace, _pinning({str(helper): _ABSENT}))]))
    assert 'pin it again' not in brief
    assert 'the check author restores the file, or pins it again' in brief
    # The check author needs both, and the implementer is shown them.
    assert str(helper) in brief
    assert _ABSENT in brief
    assert _digest(b'VALUE = 1\n') in brief


def test_a_file_below_a_file_is_told_as_absent(workspace: Path, helper: Path) -> None:
    detail = _refused(workspace, _pinning({str(helper / 'x.py'): _ABSENT})).detail
    assert 'there is no such file' in detail


def test_a_file_that_cannot_be_opened_fails_its_pin(
    workspace: Path, helper: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, 'Permission denied', str(self))

    monkeypatch.setattr(Path, 'open', refuse)
    detail = _refused(workspace, _pinning({str(helper): _digest(b'VALUE = 1\n')})).detail
    assert 'it cannot be read: Permission denied' in detail


def test_the_bytes_are_hashed_as_they_are_on_disk(workspace: Path, helper: Path) -> None:
    helper.write_bytes(b'VALUE = 1\r\n')
    assert pin_result(workspace, _pinning({str(helper): _digest(b'VALUE = 1\r\n')})) is None
    _refused(workspace, _pinning({str(helper): _digest(b'VALUE = 1\n')}))


def test_a_relative_path_is_one_of_the_workspace_not_of_the_process(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (workspace / 'data').mkdir()
    (workspace / 'data' / 'x.json').write_bytes(b'{}')
    monkeypatch.chdir(tmp_path)
    check = _pinning({'data/x.json': _digest(b'{}')})
    assert pin_result(workspace, check) is None
    assert pin_result(Path('workspace'), check) is None
    # The path as written, and the place it stands for: a wrong folder shows.
    detail = _refused(tmp_path, check).detail
    assert f'data/x.json, looked for at {tmp_path / "data" / "x.json"} (expected ' in detail
    absolute = str(tmp_path / 'gone.py')
    assert 'looked for' not in _refused(workspace, _pinning({absolute: _ABSENT})).detail


@pytest.mark.skipif(sys.platform == 'win32', reason='a named pipe in the file system is POSIX')
def test_a_pipe_is_refused_without_waiting_for_a_writer(workspace: Path, tmp_path: Path) -> None:
    pipe = tmp_path / 'pipe'
    os.mkfifo(pipe)
    probe = (
        'import sys, pathlib\n'
        'from convoy.core.spec import Check\n'
        'from convoy.interface.pin_probe import pin_result\n'
        f"check = Check(name='c', run='x', blocking=True, pins=(({str(pipe)!r}, {_ABSENT!r}),))\n"
        f'print(pin_result(pathlib.Path({str(workspace)!r}), check).detail)\n'
    )
    ended = subprocess.run(
        [sys.executable, '-c', probe],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=HANG_GUARD_SECONDS,
        check=True,
    )
    assert 'it is not a file' in ended.stdout


# --- in a gate ----------------------------------------------------------------------------


def test_a_drifted_file_stops_the_check_that_pins_it_and_no_other(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    ran_a, ran_b = tmp_path / 'ran-a', tmp_path / 'ran-b'
    pinned = _pinning({str(helper): _digest(b'VALUE = 1\n')}, _touch(ran_a))
    other = Check(name='other', run=_touch(ran_b), blocking=True)
    helper.write_bytes(b'VALUE = 2\n')

    first, second = SubprocessGateRunner().run(workspace, [pinned, other])
    assert (first.passed, first.pin_failed, ran_a.exists()) == (False, True, False)
    assert 'helper.py' in first.detail
    assert (second.passed, second.pin_failed, ran_b.exists()) == (True, False, True)

    helper.write_bytes(b'VALUE = 1\n')
    (again,) = SubprocessGateRunner().run(workspace, [pinned])
    assert (again.passed, again.pin_failed, ran_a.exists()) == (True, False, True)


def test_a_file_an_earlier_check_changed_is_seen(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    """Hashed just before its own check runs, not once for the gate."""
    marker = tmp_path / 'ran'
    results = SubprocessGateRunner().run(
        workspace,
        [
            Check(name='writes', run=_touch(helper), blocking=True),
            _pinning({str(helper): _digest(b'VALUE = 1\n')}, _touch(marker)),
        ],
    )
    assert [result.pin_failed for result in results] == [False, True]
    assert not marker.exists()


def test_the_isolation_guard_comes_first(workspace: Path, helper: Path) -> None:
    check = Check(
        name='c', run='exit 0', blocking=True, independent=True, pins=((str(helper), _ABSENT),)
    )
    (result,) = SubprocessGateRunner().run(workspace, [check])
    assert result.detail.startswith('isolation failed')
    assert result.pin_failed is False


def test_a_pinned_asset_removed_during_the_gate_is_a_red_of_its_isolation(
    workspace: Path, helper: Path
) -> None:
    remove = f'"{sys.executable}" -c "import os; os.remove(r\'{helper}\')"'
    first, oracle, last = SubprocessGateRunner().run(
        workspace,
        [
            Check(name='removes', run=remove, blocking=True),
            Check(
                name='oracle',
                run='exit 0',
                blocking=True,
                independent=True,
                asset=str(helper),
                pins=((str(helper), _digest(b'VALUE = 1\n')),),
            ),
            Check(name='last', run='exit 0', blocking=True),
        ],
    )
    assert (first.passed, oracle.passed, last.passed) == (True, False, True)
    assert oracle.detail.startswith('isolation failed')
    assert oracle.pin_failed is False
    assert oracle.duration_s is None


def test_the_record_of_a_failed_pin_is_a_line_and_no_log(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    recorder = GateRecorder(tmp_path / 'logs')
    recorder.open(workspace)
    ok = Check(name='ok', run=f'"{sys.executable}" -c "exit(0)"', blocking=True)
    pinning = replace(_pinning({str(helper): _ABSENT}, 'exit 0'), timeout_seconds=7)
    SubprocessGateRunner(60, recorder=recorder).run(workspace, [pinning, ok])
    assert recorder.close() == ()
    lines = (tmp_path / 'logs' / 'results.jsonl').read_text(encoding='utf-8').splitlines()
    first, second = map(json.loads, lines)
    not_run = {
        'passed': False,
        'pin_failed': True,
        'exit_code': None,
        'timed_out': False,
        # The limit its command would have had, its own and not the file's.
        'timeout_seconds': 7,
        'duration_s': None,
        'output_tail': '',
        'output_truncated': False,
        'output_path': None,
    }
    assert {key: first[key] for key in not_run} == not_run
    assert (second['pin_failed'], second['timeout_seconds']) == (False, 60)
    assert [log.name for log in (tmp_path / 'logs' / 'checks').iterdir()] == ['02-ok.log']


# --- through the command line -------------------------------------------------------------


def _gate_file(
    tmp_path: Path, pinned: Path, *, blocking: bool = True, extra: str = ''
) -> tuple[Path, Path]:
    """A gate file whose check ``a`` pins *pinned* as ``VALUE = 1``; the marker ``a`` leaves."""
    marker = tmp_path / 'ran-a'
    file = tmp_path / 'gate.toml'
    file.write_text(
        '[series]\nid = "pinned"\n\n'
        f"[[checks]]\nname = 'a'\nrun = '''{_touch(marker)}'''\n"
        f'blocking = {str(blocking).lower()}\n{extra}'
        f"pins = {{ '{pinned}' = '{_digest(b'VALUE = 1\n')}' }}\n\n"
        f'[[checks]]\nname = \'b\'\nrun = \'"{sys.executable}" -c "exit(0)"\'\nblocking = true\n',
        encoding='utf-8',
    )
    return file, marker


def test_a_gate_blocks_on_a_failed_pin_and_tells_the_check_author(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    file, marker = _gate_file(
        tmp_path, helper, extra=f"independent = true\nasset = '{helper}'\nrepair_hint = 'hint-x'\n"
    )
    arguments = ['gate', str(file), '-w', str(workspace), '--json']
    helper.write_bytes(b'VALUE = 2\n')
    red = CliRunner().invoke(cli.app, arguments)
    assert red.exit_code == EXIT_BLOCKED
    envelope = json.loads(red.stdout)
    assert (envelope['outcome'], envelope['independent_red']) == ('blocked', False)
    assert [entry['pin_failed'] for entry in envelope['checks']] == [True, False]
    assert not marker.exists()
    brief = envelope['repair_brief']
    assert 'helper.py' in brief
    assert 'for the check author' in brief
    assert 'hint-x' not in brief

    helper.write_bytes(b'VALUE = 1\n')
    assert CliRunner().invoke(cli.app, arguments).exit_code == EXIT_OK
    assert marker.exists()


def test_a_pinned_asset_missing_at_the_start_refuses_the_whole_gate(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    file, marker = _gate_file(tmp_path, helper, extra=f"independent = true\nasset = '{helper}'\n")
    helper.unlink()
    result = CliRunner().invoke(cli.app, ['gate', str(file), '-w', str(workspace), '--json'])
    assert result.exit_code == EXIT_USAGE
    assert 'isolation failed' in result.stdout
    assert 'pin failed' not in result.stdout
    assert not marker.exists()


def test_a_failed_pin_of_a_check_that_does_not_block_blocks_nothing(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    file, marker = _gate_file(tmp_path, helper, blocking=False)
    helper.write_bytes(b'VALUE = 2\n')
    result = CliRunner().invoke(cli.app, ['gate', str(file), '-w', str(workspace), '--json'])
    assert result.exit_code == EXIT_OK
    envelope = json.loads(result.stdout)
    assert envelope['checks'][0]['pin_failed'] is True
    assert envelope['repair_brief'] == ''
    assert not marker.exists()


# --- before anything runs -----------------------------------------------------------------


def _link(link: Path, target: Path) -> None:
    """A second way to the folder *target* that needs no privilege: a junction on Windows."""
    if sys.platform == 'win32':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def test_a_failed_pin_is_a_problem_before_the_run_only_outside_the_workspace(
    workspace: Path, helper: Path
) -> None:
    inside = workspace / 'inside.py'
    pins = {str(helper): _ABSENT, str(inside): _ABSENT, 'relative.py': _ABSENT}
    said = outside_pin_problem(workspace, _pinning(pins))
    assert said is not None
    assert said.startswith('pin failed')
    assert 'helper.py' in said
    assert 'inside.py' not in said
    assert 'relative.py' not in said
    assert outside_pin_problem(workspace, _pinning({str(inside): _ABSENT})) is None
    beside = outside_pin_problem(workspace, _pinning({'../held-out/gone.py': _ABSENT}))
    assert beside is not None
    assert '../held-out/gone.py' in beside
    good = {str(helper): _digest(b'VALUE = 1\n')}
    assert outside_pin_problem(workspace, _pinning(good)) is None


def test_where_a_pinned_file_lies_is_decided_by_where_its_path_leads(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    _link(workspace / 'out', helper.parent)
    _link(tmp_path / 'in', workspace)
    assert outside_pin_problem(workspace, _pinning({'out/helper.py': _ABSENT})) is not None
    through = str(tmp_path / 'in' / 'gone.py')
    assert outside_pin_problem(workspace, _pinning({through: _ABSENT})) is None


def test_a_pin_no_system_can_look_for_is_told_before_the_run(workspace: Path, helper: Path) -> None:
    said = outside_pin_problem(workspace, _pinning({f'{helper.parent}/nul\x00.py': _ABSENT}))
    assert said is not None
    assert 'it cannot be read' in said


def test_a_pinned_file_is_inside_by_the_folder_it_is_in_when_no_name_says_so(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``resolve`` is made to join nothing, as for one folder mounted under two names."""
    _link(tmp_path / 'other-name', workspace)
    monkeypatch.setattr(Path, 'resolve', lambda self, strict=False: self)
    within = str(tmp_path / 'other-name' / 'new' / 'gone.py')
    assert outside_pin_problem(workspace, _pinning({within: _ABSENT})) is None
    beside = str(tmp_path / 'gone.py')
    assert outside_pin_problem(workspace, _pinning({beside: _ABSENT})) is not None


# The same with real names. Elsewhere no second name that stays apart from the first once
# resolved can be made without privileges.
@pytest.mark.skipif(sys.platform != 'win32', reason='only Windows has these spellings')
@pytest.mark.parametrize('form', ['extended', 'network'])
def test_another_spelling_of_the_workspace_is_still_inside_it(
    workspace: Path, helper: Path, form: str
) -> None:
    def spelled(path: Path) -> Path:
        if form == 'extended':
            return Path(f'\\\\?\\{path}')
        share = Path(f'\\\\localhost\\{path.drive[0]}$')
        return share / path.relative_to(path.anchor)

    if not spelled(workspace).exists():
        pytest.skip('the drive is not shared under this name')
    assert not spelled(workspace).resolve().is_relative_to(workspace)
    for inside in (workspace / 'gone.py', workspace / 'new' / 'gone.py'):
        assert outside_pin_problem(workspace, _pinning({str(spelled(inside)): _ABSENT})) is None
    assert outside_pin_problem(workspace, _pinning({str(spelled(helper)): _ABSENT})) is not None


def test_validate_reports_a_failed_pin_of_a_gate_file(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    file, marker = _gate_file(tmp_path, helper)
    arguments = ['validate', str(file), '-w', str(workspace)]
    fine = CliRunner().invoke(cli.app, arguments)
    assert (fine.exit_code, fine.stdout.strip()) == (EXIT_OK, 'ok (gate-only)')
    helper.write_bytes(b'VALUE = 2\n')
    drifted = CliRunner().invoke(cli.app, arguments)
    assert drifted.exit_code == EXIT_USAGE
    assert "[[checks]] 'a' [pins] pin failed" in drifted.stderr
    assert 'helper.py' in drifted.stderr
    assert not marker.exists()


def test_validate_only_advises_of_a_failed_pin_of_a_check_that_does_not_block(
    workspace: Path, helper: Path, tmp_path: Path
) -> None:
    """The gate passes with it, so ``validate`` does not refuse it."""
    file, _ = _gate_file(tmp_path, helper, blocking=False)
    helper.write_bytes(b'VALUE = 2\n')
    told = CliRunner().invoke(cli.app, ['validate', str(file), '-w', str(workspace)])
    assert (told.exit_code, told.stdout.strip()) == (EXIT_OK, 'ok (gate-only)')
    assert told.stderr.count('[pins]') == 1
    assert "[[checks]] 'a' [pins] pin failed" in told.stderr
    assert 'problem' not in told.stderr


@pytest.mark.parametrize('inside', [True, False])
def test_a_failed_pin_is_a_seal_red_and_only_a_file_in_the_workspace_is_to_put_back(
    tmp_path: Path, inside: bool
) -> None:
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    helper = (workspace if inside else tmp_path) / 'helper.py'
    helper.write_bytes(b'drifted')
    written = 'helper.py' if inside else str(helper)
    check = Check(name='oracle', run='exit 0', blocking=True, pins=((written, 'ab' * 32),))

    (result,) = SubprocessGateRunner().run(workspace, [check])

    assert result.outcome_class == 'seal'
    assert result.restorable == ((written,) if inside else ())
    assert 'check author' in result.detail and 'operator' not in result.detail
    assert 'put back' not in result.detail
