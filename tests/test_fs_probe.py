"""Tests for the fail-closed isolation guard (``convoy.interface.fs_probe``).

``tmp_path`` is the scored workspace throughout. A check only gets guarded when it
is *both* blocking and independent; otherwise the probe waves it through. A guarded
check passes the probe only when its ``asset`` genuinely lives out-of-tree and
exists — every other case fails closed with a failing ``CheckResult``, so the pure
verdict never runs a self-graded check as if it were independent.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pipes import needs_named_pipes, put_a_pipe, without_waiting

import convoy.interface.fs_probe as fs_probe
from convoy.core.gate import CheckResult
from convoy.core.spec import Check
from convoy.interface.fs_probe import (
    isolation_refusal,
    isolation_result,
    lies_inside,
    open_regular,
)


def _check(*, blocking: bool, independent: bool, asset: str = '') -> Check:
    return Check(
        name='oracle',
        run='python -c "pass"',
        blocking=blocking,
        independent=independent,
        asset=asset,
    )


@pytest.mark.parametrize(
    ('blocking', 'independent'),
    [(False, False), (True, False), (False, True)],
)
def test_non_blocking_or_non_independent_is_waved_through(
    tmp_path: Path, blocking: bool, independent: bool
) -> None:
    # Only a blocking AND independent check is guarded; anything else returns None
    # regardless of asset (here: none declared).
    check = _check(blocking=blocking, independent=independent)
    assert isolation_result(tmp_path, check) is None


def test_blocking_independent_with_no_asset_fails_closed(tmp_path: Path) -> None:
    result = isolation_result(tmp_path, _check(blocking=True, independent=True))
    assert isinstance(result, CheckResult)
    assert result.passed is False
    assert result.detail != ''


def test_asset_inside_workspace_fails_closed(tmp_path: Path) -> None:
    # An asset that lives under the scored workspace is reachable by the
    # implementer, so independence cannot hold: fail closed. The asset exists, to
    # prove containment — not existence — is what trips the guard.
    asset = tmp_path / 'oracles' / 'probe.py'
    asset.parent.mkdir(parents=True)
    asset.write_text('# in-tree oracle\n', encoding='utf-8')
    result = isolation_result(tmp_path, _check(blocking=True, independent=True, asset=str(asset)))
    assert isinstance(result, CheckResult)
    assert result.passed is False


def test_asset_equal_to_workspace_fails_closed(tmp_path: Path) -> None:
    # The workspace directory itself is trivially in-tree.
    result = isolation_result(
        tmp_path, _check(blocking=True, independent=True, asset=str(tmp_path))
    )
    assert isinstance(result, CheckResult)
    assert result.passed is False


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows: the \\\\?\\ form of a path')
@pytest.mark.parametrize('below', ['', 'oracles/probe.py'], ids=['the workspace', 'a file in it'])
def test_asset_inside_the_workspace_by_another_name_fails_closed(
    tmp_path: Path, below: str
) -> None:
    # Resolving leaves the prefix in place, so by its text this path is no part of the workspace.
    asset = tmp_path / below
    if below:
        asset.parent.mkdir()
        asset.write_text('# in-tree oracle\n', encoding='utf-8')
    other_name = Path(f'\\\\?\\{asset}')
    assert other_name.exists()
    assert not other_name.resolve().is_relative_to(tmp_path.resolve())

    check = _check(blocking=True, independent=True, asset=str(other_name))
    result = isolation_result(tmp_path, check)

    assert isinstance(result, CheckResult)
    assert result.passed is False
    assert 'is inside the scored workspace' in result.detail


def test_the_workspace_by_another_name_does_not_hide_an_asset_inside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``resolve`` is silenced here, to stand for a second name of a folder that stays apart, as a
    bind mount does on Linux."""
    workspace, other = tmp_path / 'workspace', tmp_path / 'other-name'
    workspace.mkdir()
    (workspace / 'probe.py').write_text('# in-tree oracle\n', encoding='utf-8')
    _link(other, workspace)
    monkeypatch.setattr(Path, 'resolve', lambda self, strict=False: self)

    check = _check(blocking=True, independent=True, asset=str(other / 'probe.py'))
    result = isolation_result(workspace, check)

    assert isinstance(result, CheckResult)
    assert 'is inside the scored workspace' in result.detail


def test_nonexistent_out_of_tree_asset_fails_closed(tmp_path: Path) -> None:
    # Out-of-tree but missing: still fail closed — there is no oracle to trust.
    missing = tmp_path.parent / 'does-not-exist-oracle' / 'probe.py'
    assert not missing.exists()
    result = isolation_result(tmp_path, _check(blocking=True, independent=True, asset=str(missing)))
    assert isinstance(result, CheckResult)
    assert result.passed is False


def test_real_out_of_tree_asset_is_isolated(tmp_path: Path) -> None:
    # A real file OUTSIDE the workspace is the one case that runs normally: the
    # probe returns None. Use a sibling dir so it shares no ancestry with tmp_path.
    outside = tmp_path.parent / f'{tmp_path.name}-oracle'
    outside.mkdir(exist_ok=True)
    asset = outside / 'probe.py'
    asset.write_text('# out-of-tree oracle\n', encoding='utf-8')
    names = [str(asset), f'\\\\?\\{asset}'] if sys.platform == 'win32' else [str(asset)]
    for name in names:
        check = _check(blocking=True, independent=True, asset=name)
        assert isolation_result(tmp_path, check) is None


# --- lies_inside --------------------------------------------------------------------------


def _link(link: Path, target: Path) -> None:
    """A second name of the folder *target* that needs no privilege: a junction on Windows."""
    if sys.platform == 'win32':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def test_a_place_lies_inside_by_the_folder_it_is_in_and_not_by_the_text_alone(
    tmp_path: Path,
) -> None:
    """The link is left unresolved here, to stand for a name that stays apart once resolved."""
    workspace, other = tmp_path / 'workspace', tmp_path / 'other-name'
    workspace.mkdir()
    _link(other, workspace)
    assert not (other / 'new' / 'file').is_relative_to(workspace)
    assert lies_inside(other / 'new' / 'file', workspace) is True
    assert lies_inside(other, workspace) is True
    assert lies_inside(workspace / 'new' / 'file', workspace) is True
    assert lies_inside(tmp_path / 'workspace-2' / 'file', workspace) is False
    assert lies_inside(tmp_path, workspace) is False


# --- opening a file that another may have put something else in the place of ---------------


def _read(path: Path | str) -> str:
    with open(path, encoding='utf-8', opener=open_regular) as handle:
        return handle.read()


def test_a_regular_file_is_opened_as_ever(tmp_path: Path) -> None:
    path = tmp_path / 'a.log'
    for line in ('one', 'two'):
        with open(path, 'a', encoding='utf-8', opener=open_regular) as handle:
            handle.write(f'{line}\n')

    assert _read(path) == 'one\ntwo\n'
    with pytest.raises(FileNotFoundError):
        _read(tmp_path / 'absent')


@pytest.mark.parametrize('mode', ['r', 'a'])
def test_a_device_or_a_folder_is_refused_by_name(tmp_path: Path, mode: str) -> None:
    for path in (os.devnull, str(tmp_path)):
        with (
            pytest.raises(OSError, match='not a regular file') as refused,
            open(path, mode, encoding='utf-8', opener=open_regular),
        ):
            pass
        assert refused.value.filename == path


@needs_named_pipes
@pytest.mark.parametrize('mode', ['r', 'a'])
@pytest.mark.parametrize('late', [False, True], ids=['before', 'between the two'])
def test_a_pipe_is_refused_and_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, late: bool
) -> None:
    """Also one that is put there after the question and before the open."""
    path = put_a_pipe(tmp_path / 'hook.log')
    if late:
        system = SimpleNamespace(**vars(os))
        system.stat = lambda _path: os.stat(__file__)
        monkeypatch.setattr(fs_probe, 'os', system)

    def opened() -> None:
        with open(path, mode, encoding='utf-8', opener=open_regular):
            pass

    with pytest.raises(OSError):
        without_waiting(opened)


# --- an asset the system cannot look at ----------------------------------------------------


@pytest.mark.parametrize('asset', ['nul\x00here', 'x' * 40_000], ids=['NUL', 'too long'])
def test_an_asset_no_system_takes_fails_closed(tmp_path: Path, asset: str) -> None:
    result = isolation_refusal(tmp_path, _check(blocking=True, independent=True, asset=asset))

    assert result is not None and not result.passed
    assert result.detail.startswith('isolation failed: asset')
    assert repr(asset) in result.detail


@pytest.mark.parametrize('error', [PermissionError(13, 'Permission denied'), ValueError('odd')])
def test_any_error_of_the_look_at_an_asset_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(_place: Path, _workspace: Path) -> bool:
        raise error

    monkeypatch.setattr(fs_probe, 'lies_inside', fail)

    result = isolation_refusal(tmp_path, _check(blocking=True, independent=True, asset='held-out'))

    assert result is not None and not result.passed
    assert "'held-out'" in result.detail and ('Permission denied' in result.detail) is (
        isinstance(error, OSError)
    )


def test_the_look_of_a_run_ends_as_it_did(tmp_path: Path) -> None:
    """The run is frozen (ADR-0011): its pre-flight and its gate ask ``isolation_result``."""
    with pytest.raises(ValueError, match='null'):
        isolation_result(tmp_path, _check(blocking=True, independent=True, asset='nul\x00here'))
