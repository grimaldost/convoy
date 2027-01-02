"""Tests for the hook guard (interface/hook_guard.py): the plugin hook's no-gate fast path.

The guard runs before ``convoy hook`` on every firing and decides, from the standard library
alone, whether the full hook could have anything to say. It skips only when the full hook
would certainly be silent and write nothing; every other case — including every case it
does not understand — is delegated. The parity table below holds that claim against the
full hook's own :func:`convoy.interface.hook.decide`, not against a restatement of it.
"""

import ast
import hashlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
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

import convoy.interface.hook_guard as hook_guard
from convoy.interface.gate_service import trust_project
from convoy.interface.hook import decide, parse_event, run_hook

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUARD = _REPO_ROOT / 'src' / 'convoy' / 'interface' / 'hook_guard.py'
_FIXTURES = Path(__file__).parent / 'fixtures' / 'hooks'

_OK = f'"{sys.executable}" -c "exit(0)"'
_SIDE_EFFECT = f'"{sys.executable}" -c "open(\'side-effect.txt\', \'w\').close()"'


class _Recorder:
    """A delegate that records what it was handed and answers with a fixed exit code."""

    def __init__(self, exit_code: int = 0) -> None:
        self.calls: list[bytes] = []
        self.exit_code = exit_code

    def __call__(self, raw: bytes) -> int:
        self.calls.append(raw)
        return self.exit_code


def _spec(root: Path, run: str = _OK) -> Path:
    (root / '.convoy').mkdir(parents=True, exist_ok=True)
    spec = root / '.convoy' / 'gate.toml'
    spec.write_text(
        '[series]\nid = "guarded"\n\n[[checks]]\nname = "ok"\n'
        f'run = {json.dumps(run)}\nblocking = true\nindependent = false\n',
        encoding='utf-8',
    )
    return spec


def _home(tmp_path: Path) -> dict[str, str]:
    return {'CONVOY_HOME': str(tmp_path / 'guard-home')}


def _trust_file(env: Mapping[str, str]) -> Path:
    return Path(env['CONVOY_HOME']) / 'hook-trust.toml'


def _write_trust(env: Mapping[str, str], text: str) -> None:
    path = _trust_file(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _stop(cwd: Path | str, transcript: Path | None = None) -> dict[str, Any]:
    payload = json.loads((_FIXTURES / 'subagentstop.json').read_text(encoding='utf-8'))
    payload['cwd'] = str(cwd)
    payload['agent_transcript_path'] = str(transcript) if transcript else ''
    payload['stop_hook_active'] = False
    return payload


def _raw(payload: Any) -> bytes:
    return json.dumps(payload).encode('utf-8')


def _guard(raw: bytes, env: Mapping[str, str], cwd: Path, delegate: Callable[[bytes], int]) -> int:
    return hook_guard.main(raw, env, cwd, delegate)


# --- skip: nothing for the full hook to judge -------------------------------------------------


def test_no_spec_anywhere_exits_silently_and_starts_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], session_project_env: str
) -> None:
    work = tmp_path / 'bare' / 'sub'
    work.mkdir(parents=True)
    env = {**_home(tmp_path), session_project_env: str(tmp_path / 'bare')}
    delegate = _Recorder()
    assert _guard(_raw(_stop(work)), env, work, delegate) == 0
    assert delegate.calls == []  # no convoy process was started
    out = capsys.readouterr()
    assert out.out == '' and out.err == ''


def test_a_spec_with_no_trust_file_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    delegate = _Recorder()
    assert _guard(_raw(_stop(root)), _home(tmp_path), root, delegate) == 0
    assert delegate.calls == []


def test_a_spec_whose_root_is_not_listed_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    other = tmp_path / 'other'
    _spec(other)
    env = _home(tmp_path)
    trust_project(other, env)
    delegate = _Recorder()
    assert _guard(_raw(_stop(root)), env, root, delegate) == 0
    assert delegate.calls == []


# --- delegate: the full hook has something to say ---------------------------------------------


def test_a_root_vouched_for_in_the_environment_delegates(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = {**_home(tmp_path), 'CONVOY_TRUSTED_ROOTS': os.pathsep.join(['', str(root)])}
    raw = _raw(_stop(root))
    delegate = _Recorder(exit_code=2)
    assert _guard(raw, env, root, delegate) == 2
    assert delegate.calls == [raw]


def test_a_root_on_the_trust_list_delegates_with_the_exact_bytes(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = _home(tmp_path)
    trust_project(root, env)
    # Bytes as Claude Code may send them: not ASCII, not re-serialised by the guard.
    raw = json.dumps(_stop(root) | {'last_assistant_message': 'feito, ação'}).encode('utf-8')
    delegate = _Recorder(exit_code=7)
    assert _guard(raw, env, root, delegate) == 7
    assert delegate.calls == [raw]


def test_a_changed_spec_delegates_so_the_full_hook_can_refuse_it(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    spec = _spec(root)
    env = _home(tmp_path)
    trust_project(root, env)
    spec.write_text(spec.read_text(encoding='utf-8') + '# edited\n', encoding='utf-8')
    raw = _raw(_stop(root))
    delegate = _Recorder(exit_code=2)
    assert _guard(raw, env, root, delegate) == 2
    assert delegate.calls == [raw]


def test_an_explicit_gate_spec_always_delegates(tmp_path: Path) -> None:
    # Even naming a file that does not exist: the full hook refuses that loudly.
    env = {**_home(tmp_path), 'CONVOY_GATE_SPEC': str(tmp_path / 'missing.toml')}
    raw = _raw(_stop(tmp_path))
    delegate = _Recorder(exit_code=2)
    assert _guard(raw, env, tmp_path, delegate) == 2
    assert delegate.calls == [raw]


@pytest.mark.parametrize(
    'raw',
    [b'', b'not json', b'[1, 2]', b'"text"', b'\xff\xfe{}', b'{"cwd": '],
    ids=['empty', 'not-json', 'array', 'string', 'not-utf8', 'truncated'],
)
def test_stdin_that_is_not_a_hook_event_delegates(tmp_path: Path, raw: bytes) -> None:
    delegate = _Recorder(exit_code=2)
    assert _guard(raw, _home(tmp_path), tmp_path, delegate) == 2
    assert delegate.calls == [raw]


@pytest.mark.parametrize(
    'text',
    [
        'this is [not toml',
        'projects = "a string"',
        '[other]\nkey = 1\n',
        'projects = [1]',
        '[[projects]]\nspec_sha256 = "x"\n',
        '[[projects]]\nroot = "relative/root"\n',
        '[[projects]]\nroot = "/abs"\nspec_sha256 = 3\n',
    ],
    ids=[
        'invalid',
        'projects-not-list',
        'no-projects',
        'item-not-table',
        'no-root',
        'relative-root',
        'digest-not-string',
    ],
)
def test_a_malformed_trust_file_delegates(tmp_path: Path, text: str) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = _home(tmp_path)
    _write_trust(env, text)
    delegate = _Recorder()
    _guard(_raw(_stop(root)), env, root, delegate)
    assert len(delegate.calls) == 1


def test_an_unreadable_trust_file_delegates(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = _home(tmp_path)
    _write_trust(env, '')
    _trust_file(env).write_bytes(b'\xff\xfe\x00broken')
    delegate = _Recorder()
    _guard(_raw(_stop(root)), env, root, delegate)
    assert len(delegate.calls) == 1


def test_an_unexpected_error_delegates_rather_than_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError('unexpected')

    monkeypatch.setattr(hook_guard, 'should_delegate', boom)
    delegate = _Recorder()
    _guard(_raw(_stop(tmp_path)), _home(tmp_path), tmp_path, delegate)
    assert len(delegate.calls) == 1


# --- discovery: the full hook's order ---------------------------------------------------------


def test_the_project_dir_spec_is_the_fallback_when_the_walk_finds_none(
    tmp_path: Path, session_project_env: str
) -> None:
    project = tmp_path / 'project'
    _spec(project)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    env = {**_home(tmp_path), session_project_env: str(project)}
    trust_project(project, env)
    delegate = _Recorder()
    _guard(_raw(_stop(elsewhere)), env, elsewhere, delegate)
    assert len(delegate.calls) == 1


def test_the_walk_wins_over_the_project_dir(tmp_path: Path, session_project_env: str) -> None:
    """A spec on the walk from the payload cwd is found first: trusted here, it delegates."""
    project = tmp_path / 'project'
    _spec(project)
    nearer = tmp_path / 'nearer'
    _spec(nearer)
    env = {**_home(tmp_path), session_project_env: str(project)}
    trust_project(nearer, env)
    delegate = _Recorder()
    _guard(_raw(_stop(nearer)), env, nearer, delegate)
    assert len(delegate.calls) == 1


def test_an_untrusted_nearer_spec_delegates_when_the_project_is_trusted(
    tmp_path: Path, session_project_env: str
) -> None:
    """The full hook falls back to the trusted project's spec; the guard must not skip it."""
    project = tmp_path / 'project'
    _spec(project)
    nearer = tmp_path / 'nearer'
    _spec(nearer)
    env = {**_home(tmp_path), session_project_env: str(project)}
    trust_project(project, env)
    delegate = _Recorder()
    _guard(_raw(_stop(nearer)), env, nearer, delegate)
    assert len(delegate.calls) == 1


def test_the_walk_finds_a_parents_spec(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    deep = root / 'a' / 'b'
    deep.mkdir(parents=True)
    env = _home(tmp_path)
    trust_project(root, env)
    delegate = _Recorder()
    _guard(_raw(_stop(deep)), env, deep, delegate)
    assert len(delegate.calls) == 1


def test_a_relative_payload_cwd_resolves_against_the_process_cwd(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = _home(tmp_path)
    trust_project(root, env)
    for cwd_field in ('', '.'):
        delegate = _Recorder()
        _guard(_raw(_stop(cwd_field)), env, root, delegate)
        assert len(delegate.calls) == 1, cwd_field


# --- a worktree of a trusted project (CONV-B75) -------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _worktree_of(project: Path, run: str = _OK) -> Path:
    """Commit a spec in *project* and add a linked worktree under it; return the worktree."""
    _spec(project, run)
    _git(project, 'init', '-q', '-b', 'main')
    _git(project, 'add', '-A')
    _git(project, 'commit', '-q', '-m', 'spec')
    worktree = project / '.claude' / 'worktrees' / 'agent'
    _git(project, 'worktree', 'add', '-q', '-b', 'agent', str(worktree))
    return worktree


def test_a_worktree_whose_main_checkout_is_listed_delegates(
    tmp_path: Path, session_project_env: str
) -> None:
    project = tmp_path / 'project'
    worktree = _worktree_of(project)
    env = {**_home(tmp_path), session_project_env: str(project)}
    delegate = _Recorder()
    _guard(_raw(_stop(worktree)), env, worktree, delegate)
    assert delegate.calls == []
    trust_project(project, env)
    _guard(_raw(_stop(worktree)), env, worktree, delegate)
    assert len(delegate.calls) == 1


@pytest.mark.parametrize('trust', ['none', 'listed', 'vouched', 'unpinned', 'changed'])
def test_a_skipped_worktree_firing_is_one_the_full_hook_is_silent_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust: str, session_project_env: str
) -> None:
    project = tmp_path / 'project'
    worktree = _worktree_of(project, _SIDE_EFFECT)
    env = {**_home(tmp_path), session_project_env: str(project)}
    match trust:
        case 'listed':
            trust_project(project, env)
        case 'vouched':
            env['CONVOY_TRUSTED_ROOTS'] = str(project)
        case 'unpinned':
            _write_trust(env, f'[[projects]]\nroot = {json.dumps(project.resolve().as_posix())}\n')
        case 'changed':
            trust_project(project, env)
            spec = worktree / '.convoy' / 'gate.toml'
            spec.write_text(spec.read_text(encoding='utf-8') + '\n', encoding='utf-8')
    monkeypatch.chdir(worktree)
    raw = _raw(_stop(worktree))
    delegate = _Recorder()
    _guard(raw, env, Path.cwd(), delegate)
    # A vouched-for main checkout cannot vouch for the worktree's spec, but the hook falls
    # back to judging the main checkout itself, so the guard must hand the firing on.
    assert bool(delegate.calls) == (trust in ('listed', 'vouched', 'unpinned', 'changed'))
    if delegate.calls:
        return
    payload = parse_event(raw)
    assert not isinstance(payload, str)
    result = decide(payload, env)
    assert result.exit_code == 0 and result.stderr == ''
    assert result.record is None or result.record.get('outcome') == 'untrusted'
    assert not (worktree / 'side-effect.txt').exists()


def test_a_session_in_a_linked_worktree_delegates_its_agents_firings(
    tmp_path: Path, session_project_env: str
) -> None:
    """Probe A: the session project is a worktree of M and trusted; M is not listed."""
    main = tmp_path / 'main'
    _worktree_of(main)
    session = tmp_path / 'session'
    _git(main, 'worktree', 'add', '-q', '-b', 'session', str(session))
    agent = session / '.claude' / 'worktrees' / 'a'
    _git(session, 'worktree', 'add', '-q', '-b', 'a', str(agent))
    env = {**_home(tmp_path), session_project_env: str(session)}
    trust_project(session, env)
    delegate = _Recorder()
    _guard(_raw(_stop(agent)), env, agent, delegate)
    assert len(delegate.calls) == 1


def test_a_nul_byte_in_a_git_pointer_does_not_skip_a_trusted_firing(tmp_path: Path) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    (root / '.git').write_text('gitdir: bad\x00path\n', encoding='utf-8')
    env = _home(tmp_path)
    trust_project(root, env)
    delegate = _Recorder()
    _guard(_raw(_stop(root)), env, root, delegate)
    assert len(delegate.calls) == 1


def test_a_session_inheriting_from_its_main_checkout_delegates_a_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_project_env: str
) -> None:
    """Probe P8: S is an unlisted worktree of listed M; the agent's own spec is untrusted.

    The full hook falls back to S's spec, which S inherits from M, and blocks; the guard must
    not skip that firing.
    """
    main = tmp_path / 'main'
    _worktree_of(main, _SIDE_EFFECT)
    session = tmp_path / 'session'
    _git(main, 'worktree', 'add', '-q', '-b', 'session', str(session))
    sub = session / 'sub'
    _spec(sub)  # its own spec, which nobody trusted
    env = {**_home(tmp_path), session_project_env: str(session)}
    trust_project(main, env)
    monkeypatch.chdir(sub)
    raw = _raw(_stop(sub))
    payload = parse_event(raw)
    assert not isinstance(payload, str)
    acted = decide(payload, env)
    assert acted.record is not None and acted.record['outcome'] != 'untrusted', acted.record
    delegate = _Recorder()
    _guard(raw, env, Path.cwd(), delegate)
    assert len(delegate.calls) == 1


@pytest.mark.parametrize('listed', [True, False], ids=['main-listed', 'main-unlisted'])
def test_a_sibling_worktree_finds_its_main_checkouts_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    """Third review (S6b): no spec in the worktree, none on the walk, no project dir.

    The full hook falls back to git's main checkout's spec; the guard must look there too,
    and skip only when the full hook would be silent.
    """
    main = tmp_path / 'main'
    main.mkdir()
    _git(main, 'init', '-q', '-b', 'main')
    (main / 'README').write_text('x\n', encoding='utf-8')
    _git(main, 'add', '-A')
    _git(main, 'commit', '-q', '-m', 'init')
    _spec(main, _SIDE_EFFECT)  # untracked: the worktree has none
    worktree = tmp_path / 'beside'
    _git(main, 'worktree', 'add', '-q', '-b', 'beside', str(worktree))
    env = _home(tmp_path)
    if listed:
        trust_project(main, env)
    monkeypatch.chdir(worktree)
    raw = _raw(_stop(worktree))
    delegate = _Recorder()
    _guard(raw, env, Path.cwd(), delegate)
    assert bool(delegate.calls) == listed
    if listed:
        return
    payload = parse_event(raw)
    assert not isinstance(payload, str)
    result = decide(payload, env)
    assert result.exit_code == 0 and result.stderr == ''
    assert result.record is not None and result.record['outcome'] == 'untrusted'
    assert not (worktree / 'side-effect.txt').exists()


# --- parity with the full hook ------------------------------------------------------------------


@dataclass(frozen=True)
class _Layout:
    """One arrangement of spec, trust and payload, built under a fresh ``tmp_path``.

    *project_env* is the variable a ``project_dir`` layout names the session project with.
    *relative* spells every path the hook reads from its input — *project_env*, the
    payload's ``cwd``, ``CONVOY_HOME``, ``CONVOY_TRUSTED_ROOTS``, ``CONVOY_GATE_SPEC`` —
    relative to a process cwd that is not the payload's ``cwd``, so a guard resolving them
    against any other base than the full hook does disagrees with it.
    """

    name: str
    spec_at: str  # 'none' | 'cwd' | 'parent' | 'project_dir'
    trust: str  # see _arrange
    payload: str = 'stop'  # 'stop' | 'dispatch' | 'not-json' | 'not-object'
    relative: bool = False
    project_env: str = 'CLAUDE_PROJECT_DIR'


_SPEC_PLACES = ('none', 'cwd', 'parent', 'project_dir')
_TRUSTS = (
    'no-file',
    'other-root',
    'listed',
    'listed-changed',
    'env-root',
    'env-other-root',
    'invalid-toml',
    'relative-root',
    'empty-projects',
)
_LAYOUTS = [
    _Layout(f'{spec}-{trust}', spec, trust) for spec in _SPEC_PLACES for trust in _TRUSTS
] + [
    _Layout('dispatch-cwd-no-file', 'cwd', 'no-file', 'dispatch'),
    _Layout('dispatch-cwd-listed', 'cwd', 'listed', 'dispatch'),
    _Layout('not-json', 'none', 'no-file', 'not-json'),
    _Layout('not-object', 'none', 'no-file', 'not-object'),
    _Layout('explicit-spec', 'none', 'explicit', 'stop'),
]
_LAYOUTS += [
    _Layout(f'relative-{layout.name}', layout.spec_at, layout.trust, layout.payload, True)
    for layout in _LAYOUTS
    if layout.payload in ('stop', 'dispatch')
]
_PROJECT_DIR_LAYOUTS = [layout for layout in _LAYOUTS if layout.spec_at == 'project_dir']
_LAYOUTS += [
    replace(layout, name=f'convoy-{layout.name}', project_env='CONVOY_PROJECT_DIR')
    for layout in _PROJECT_DIR_LAYOUTS
]


def _arrange(tmp_path: Path, layout: _Layout) -> tuple[bytes, dict[str, str], Path]:
    """Build *layout*: the stdin bytes, the environment and the process cwd to run in.

    The process cwd is the payload's ``cwd`` for an absolute layout and the layout's base
    directory, two levels above it, for a relative one.
    """
    base = tmp_path / 'layout'
    project = base / 'project'
    cwd = project / 'sub'
    cwd.mkdir(parents=True)
    spec_root = {
        'none': None,
        'cwd': cwd,
        'parent': project,
        'project_dir': base / 'claimed',
    }[layout.spec_at]
    env = _home(tmp_path)
    if layout.spec_at == 'project_dir':
        env[layout.project_env] = str(base / 'claimed')
    if spec_root is not None:
        _spec(spec_root, _SIDE_EFFECT)
    root = spec_root or project
    other = base / 'other'
    match layout.trust:
        case 'no-file':
            pass
        case 'other-root':
            other.mkdir()
            trust_project(other, env)
        case 'listed':
            trust_project(root, env)
        case 'listed-changed':
            _write_trust(
                env,
                f'[[projects]]\nroot = {json.dumps(root.resolve().as_posix())}\n'
                f'spec_sha256 = "{hashlib.sha256(b"old").hexdigest()}"\n',
            )
        case 'env-root':
            env['CONVOY_TRUSTED_ROOTS'] = str(root)
        case 'env-other-root':
            env['CONVOY_TRUSTED_ROOTS'] = str(other)
        case 'invalid-toml':
            _write_trust(env, 'this is [not toml')
        case 'relative-root':
            _write_trust(env, '[[projects]]\nroot = "relative"\n')
        case 'empty-projects':
            _write_trust(env, 'projects = []\n')
        case 'explicit':
            env['CONVOY_GATE_SPEC'] = str(base / 'missing.toml')
        case _:
            raise AssertionError(layout.trust)
    process_cwd = cwd
    payload_cwd = str(cwd)
    if layout.relative:
        # Written above with absolute paths (trust_project resolves CONVOY_HOME against the
        # test's own cwd); respelled now, relative to the base the hook will run in.
        process_cwd = base
        payload_cwd = os.path.relpath(cwd, base)
        for key in (layout.project_env, 'CONVOY_HOME', 'CONVOY_GATE_SPEC'):
            if key in env:
                env[key] = os.path.relpath(env[key], base)
        if 'CONVOY_TRUSTED_ROOTS' in env:
            env['CONVOY_TRUSTED_ROOTS'] = os.pathsep.join(
                os.path.relpath(item, base)
                for item in env['CONVOY_TRUSTED_ROOTS'].split(os.pathsep)
            )
    match layout.payload:
        case 'stop':
            raw = _raw(_stop(payload_cwd))
        case 'dispatch':
            payload = json.loads((_FIXTURES / 'posttooluse_agent.json').read_text(encoding='utf-8'))
            payload['cwd'] = payload_cwd
            raw = _raw(payload)
        case 'not-json':
            raw = b'{not json'
        case 'not-object':
            raw = b'[]'
        case _:
            raise AssertionError(layout.payload)
    return raw, env, process_cwd


def _tree_files(root: Path) -> set[Path]:
    return {path for path in root.rglob('*') if path.is_file()}


@pytest.mark.parametrize('layout', _LAYOUTS, ids=[layout.name for layout in _LAYOUTS])
def test_whenever_the_guard_skips_the_full_hook_is_silent_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: _Layout
) -> None:
    raw, env, cwd = _arrange(tmp_path, layout)
    # Both sides run in the same process cwd: the guard is handed it, decide() reads it.
    monkeypatch.chdir(cwd)
    delegate = _Recorder()
    exit_code = _guard(raw, env, Path.cwd(), delegate)
    if delegate.calls:
        assert delegate.calls == [raw]
        return
    assert exit_code == 0
    before = _tree_files(tmp_path)
    # The full hook's own reading of stdin first: a payload it cannot parse is a loud exit 2.
    payload = parse_event(raw)
    assert not isinstance(payload, str), (layout.name, payload)
    result = decide(payload, env)
    assert result.exit_code == 0, (layout.name, result)
    assert result.stderr == ''
    assert result.record is None or result.record.get('outcome') == 'untrusted', (
        layout.name,
        result.record,
    )
    # decide() runs a trusted gate; a skipped layout must never have reached one.
    assert _tree_files(tmp_path) == before


def test_the_parity_table_exercises_both_answers(tmp_path: Path) -> None:
    """Non-vacuity: the table holds layouts the guard skips and layouts it delegates.

    Both answers occur among the absolute layouts and among the relative ones.
    """
    answers: set[tuple[bool, bool]] = set()
    for index, layout in enumerate(_LAYOUTS):
        raw, env, cwd = _arrange(tmp_path / str(index), layout)
        delegate = _Recorder()
        _guard(raw, env, cwd, delegate)
        answers.add((layout.relative, bool(delegate.calls)))
    assert answers == {(False, True), (False, False), (True, True), (True, False)}


@pytest.mark.parametrize(
    'layout',
    [layout for layout in _PROJECT_DIR_LAYOUTS if not layout.relative],
    ids=lambda layout: layout.name,
)
def test_the_guard_answers_alike_under_either_name(tmp_path: Path, layout: _Layout) -> None:
    raw, env, cwd = _arrange(tmp_path, layout)
    renamed = {
        'CONVOY_PROJECT_DIR' if key == 'CLAUDE_PROJECT_DIR' else key: value
        for key, value in env.items()
    }
    assert 'CONVOY_PROJECT_DIR' in renamed
    assert hook_guard.should_delegate(raw, renamed, cwd) == hook_guard.should_delegate(
        raw, env, cwd
    )


def test_the_guard_takes_the_neutral_name_first(tmp_path: Path) -> None:
    """The full hook judges the project ``CONVOY_PROJECT_DIR`` names; trust in the other is moot."""
    neutral, host, work = tmp_path / 'neutral', tmp_path / 'host', tmp_path / 'work'
    _spec(neutral)
    _spec(host)
    work.mkdir()
    env = _home(tmp_path)
    trust_project(neutral, env)
    both = {**env, 'CONVOY_PROJECT_DIR': str(neutral), 'CLAUDE_PROJECT_DIR': str(host)}
    swapped = {**env, 'CONVOY_PROJECT_DIR': str(host), 'CLAUDE_PROJECT_DIR': str(neutral)}
    assert hook_guard.should_delegate(_raw(_stop(work)), both, work) is True
    assert hook_guard.should_delegate(_raw(_stop(work)), swapped, work) is False


@pytest.mark.parametrize('value', ['here', 'absent', 'file'])
def test_a_neutral_name_that_names_no_folder_delegates(tmp_path: Path, value: str) -> None:
    """The full hook refuses it loudly (exit 2), so no firing may be skipped over it.

    ``here`` exists and is relative; the other two are absolute and are no folder.
    """
    (tmp_path / 'here').mkdir()
    (tmp_path / 'file').write_text('', encoding='utf-8')
    named = value if value == 'here' else str(tmp_path / value)
    raw = _raw(_stop(tmp_path))
    env = _home(tmp_path)
    assert hook_guard.should_delegate(raw, env, tmp_path) is False
    assert hook_guard.should_delegate(raw, {**env, 'CONVOY_PROJECT_DIR': named}, tmp_path) is True
    lenient = {**env, 'CLAUDE_PROJECT_DIR': named}
    assert hook_guard.should_delegate(raw, lenient, tmp_path) is False


# --- the module itself ------------------------------------------------------------------------


def test_the_guard_imports_only_the_standard_library() -> None:
    tree = ast.parse(_GUARD.read_text(encoding='utf-8'))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, 'relative import'
            imported.append(node.module or '')
    assert imported, 'no imports found — the walk is not reading the guard'
    outside = [name for name in imported if name.split('.')[0] not in sys.stdlib_module_names]
    assert outside == []


def test_the_delegate_runs_convoy_hook_from_the_plugin_root() -> None:
    argv = hook_guard.delegate_argv('uv')
    assert argv[0] == 'uv'
    assert argv[1:3] == ['run', '--project']
    assert Path(argv[3]) == _REPO_ROOT
    assert argv[-2:] == ['convoy', 'hook']


def test_uv_comes_from_the_environment_when_it_names_a_file(tmp_path: Path) -> None:
    fake = tmp_path / 'uv-binary'
    fake.write_bytes(b'')
    assert hook_guard.find_uv({'UV': str(fake)}) == str(fake)
    assert hook_guard.find_uv({'UV': str(tmp_path / 'missing')}) != str(tmp_path / 'missing')


def test_no_uv_at_all_is_a_loud_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr('shutil.which', lambda _name: None)
    assert hook_guard.run_delegate(b'{}', {}) == 2
    err = capsys.readouterr().err
    assert err.count('\n') == 1 and 'uv' in err


class _Child:
    """A stand-in for the delegate process: *arrives* are signals delivered while it runs."""

    returncode = 143

    def __init__(self, arrives: list[int]) -> None:
        self.arrives = arrives
        self.signals: list[int] = []
        self.stdin: bytes | None = None

    def communicate(self, raw: bytes) -> tuple[None, None]:
        self.stdin = raw
        for signum in self.arrives:
            signal.raise_signal(signum)
        return None, None

    def send_signal(self, signum: int) -> None:
        self.signals.append(signum)


@pytest.mark.parametrize('signum', [signal.SIGTERM, signal.SIGINT], ids=['SIGTERM', 'SIGINT'])
def test_a_termination_signal_while_the_delegate_runs_is_passed_on_to_it(signum: int) -> None:
    # Claude Code ending a hook that ran past its timeout signals the process it started. The
    # guard sits between that process and ``convoy hook``; dying without passing the signal
    # on would leave the full hook running (and holding the judge lock) after the firing ended.
    before = signal.getsignal(signum)
    child = _Child([signum])
    assert hook_guard.wait_forwarding_signals(child, b'{"x": 1}') == 143
    assert child.stdin == b'{"x": 1}'
    assert child.signals == [signum]
    assert signal.getsignal(signum) is before  # the guard's own handling is restored after


def test_the_delegate_is_waited_on_with_signals_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received = tmp_path / 'stdin.bin'
    child = f'import sys; open({str(received)!r}, "wb").write(sys.stdin.buffer.read()); sys.exit(5)'
    monkeypatch.setattr(hook_guard, 'delegate_argv', lambda _uv: [sys.executable, '-c', child])
    waited: list[object] = []
    real_wait = hook_guard.wait_forwarding_signals

    def recording_wait(proc: Any, raw: bytes) -> int:
        waited.append(proc)
        return real_wait(proc, raw)

    monkeypatch.setattr(hook_guard, 'wait_forwarding_signals', recording_wait)
    raw = b'{"hook_event_name": "SubagentStop"}'
    assert hook_guard.run_delegate(raw, {'UV': sys.executable}) == 5
    assert received.read_bytes() == raw
    assert len(waited) == 1


# --- end to end ---------------------------------------------------------------------------------


def _run_guard(raw: bytes, env: Mapping[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, '-I', str(_GUARD)],
        input=raw,
        capture_output=True,
        cwd=cwd,
        env=dict(env),
        timeout=300,
        check=False,
    )


def test_the_script_exits_silently_on_an_unarmed_payload(
    tmp_path: Path, session_project_env: str
) -> None:
    work = tmp_path / 'bare'
    work.mkdir()
    env = {**os.environ, session_project_env: str(work)}
    done = _run_guard(_raw(_stop(work)), env, work)
    assert done.returncode == 0
    assert done.stdout == b''
    assert done.stderr == b''


def test_the_script_delegates_an_armed_trusted_gate_to_convoy_hook(
    tmp_path: Path, session_project_env: str
) -> None:
    root = tmp_path / 'proj'
    _spec(root, _OK)
    env = {**os.environ, session_project_env: str(root)}
    trust_project(root, env)
    transcript = tmp_path / 'agent.jsonl'
    transcript.write_text(
        json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'Build it'}})
        + '\n'
        + json.dumps(
            {
                'type': 'assistant',
                'message': {
                    'role': 'assistant',
                    'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {}}],
                },
            }
        )
        + '\n',
        encoding='utf-8',
    )
    done = _run_guard(_raw(_stop(root, transcript)), env, root)
    assert done.returncode == 0, done.stderr.decode('utf-8', 'backslashreplace')
    lines = (root / '.convoy' / 'hook.log').read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])['outcome'] == 'completed'


# --- what the judged agent may put in the place of a file the guard reads -------------------


@needs_named_pipes
@pytest.mark.parametrize('late', [False, True], ids=['before', 'after the question'])
@pytest.mark.parametrize('by_a_link', [False, True], ids=['there', 'by a link'])
@pytest.mark.parametrize('which', ['.git', 'commondir', 'gitdir'])
def test_a_pipe_in_git_s_pointers_keeps_neither_the_guard_nor_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, by_a_link: bool, late: bool
) -> None:
    project, worktree, files = linked_by_hand(tmp_path)
    _spec(worktree)
    env = _home(tmp_path)
    files[which].unlink()
    if by_a_link:
        files[which].symlink_to(put_a_pipe(tmp_path / 'pipe'))
    else:
        put_a_pipe(files[which])
    raw = _raw(_stop(worktree))
    if late:
        every_path_reads_as_a_file(monkeypatch)

    assert without_waiting(lambda: hook_guard._main_checkout_of(worktree)) is None
    assert without_waiting(lambda: run_hook(raw, env)) == 0
    # A tree the machine trusts by name is handed on all the same.
    delegate = _Recorder()
    vouched = {**env, 'CONVOY_TRUSTED_ROOTS': str(worktree)}
    without_waiting(lambda: _guard(raw, vouched, worktree, delegate))
    assert len(delegate.calls) == 1


@needs_named_pipes
def test_a_trust_file_that_becomes_a_pipe_delegates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'proj'
    _spec(root)
    env = _home(tmp_path)
    _write_trust(env, '')
    _trust_file(env).unlink()
    put_a_pipe(_trust_file(env))
    every_path_reads_as_a_file(monkeypatch)
    delegate = _Recorder()

    without_waiting(lambda: _guard(_raw(_stop(root)), env, root, delegate))

    assert len(delegate.calls) == 1
