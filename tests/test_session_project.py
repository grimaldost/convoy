"""The session project: one input, two variable names, one resolver (ADR-0012).

``gate_service.session_project`` reads ``$CONVOY_PROJECT_DIR``, which any host can set, ahead
of ``$CLAUDE_PROJECT_DIR``, which Claude Code sets. These tests hold four things: the neutral
name reaches every reader on both paths (discovery, and the trust decision with its fallback);
a wrong value is refused on every surface instead of being walked past; a host that sets
neither still gets the outcomes of :data:`_WITHOUT_A_SESSION_PROJECT`; and no module reads
either name outside the resolver and the guard's mirror. The scenarios that existed for
``$CLAUDE_PROJECT_DIR`` are replayed under both names in the modules they live in, through the
``session_project_env`` fixture.
"""

import ast
import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import convoy.interface.cli as cli
import convoy.interface.mcp.server as srv
from convoy.interface import gate_service
from convoy.interface.gate_service import (
    GateSpecNotFoundError,
    find_gate_spec,
    judged_target,
    resolve_gate_spec,
    trust_anchor,
    trust_decision,
    trust_project,
)
from convoy.interface.hook import HOOK_EXIT_FEEDBACK, HOOK_EXIT_SILENT, decide

_SRC = Path(__file__).resolve().parent.parent / 'src' / 'convoy'
_NAMES = ('CONVOY_PROJECT_DIR', 'CLAUDE_PROJECT_DIR')
_SPEC_RELPATH = Path('.convoy') / 'gate.toml'
_OK = f'"{sys.executable}" -c "exit(0)"'

runner = CliRunner()


def _spec(root: Path, series_id: str) -> Path:
    spec = root / _SPEC_RELPATH
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(
        f'[series]\nid = "{series_id}"\n\n[[checks]]\nname = "ok"\nrun = {json.dumps(_OK)}\n'
        'blocking = true\nindependent = false\n',
        encoding='utf-8',
    )
    return spec


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _repository(root: Path, *, committed_spec: str | None) -> Path:
    """A main checkout with one commit, carrying a spec when *committed_spec* names one."""
    root.mkdir()
    (root / 'README').write_text('x\n', encoding='utf-8')
    if committed_spec is not None:
        _spec(root, committed_spec)
    _git(root, 'init', '-q', '-b', 'main')
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '-m', 'init')
    return root


def _linked(main: Path, path: Path) -> Path:
    _git(main, 'worktree', 'add', '-q', '-b', path.name, str(path))
    return path


@dataclass(frozen=True)
class _Layout:
    """*workspace* is what the gate is given; *project* is the session project, trusted."""

    workspace: Path
    project: Path


def _arrange(tmp_path: Path, name: str) -> _Layout:
    """Build the layout *name*; every spec's series id says which tree the spec is from."""
    main, session, agent = tmp_path / 'main', tmp_path / 'session', tmp_path / 'agent'
    trusted: tuple[Path, ...]
    match name:
        case 'inside-the-project':
            _spec(session, 'project')
            agent = session / 'sub'
            agent.mkdir()
            trusted = (session,)
        case 'worktree-carrying-the-committed-spec':
            session = _repository(main, committed_spec='project')
            _linked(main, agent)
            trusted = (session,)
        case 'worktree-beside-a-project-with-an-uncommitted-spec':
            session = _repository(main, committed_spec=None)
            _linked(main, agent)
            _spec(session, 'project')
            trusted = (session,)
        case 'worktree-whose-sibling-is-the-trusted-project':
            _repository(main, committed_spec='shared')
            _linked(main, session)
            _linked(main, agent)
            trusted = (session,)
        case 'nested-untrusted-spec':
            _spec(session, 'project')
            agent = session / 'vendor'
            _spec(agent, 'nested')
            trusted = (session,)
        case 'outside-every-repository':
            _spec(session, 'project')
            agent.mkdir()
            trusted = (session,)
        case 'worktree-beside-a-project-whose-spec-is-not-the-main-checkouts':
            _repository(main, committed_spec=None)
            _linked(main, session)
            _linked(main, agent)
            _spec(main, 'main')
            _spec(session, 'project')
            trusted = (session, main)
        case _:
            raise AssertionError(name)
    for root in trusted:
        trust_project(root, os.environ)
    return _Layout(agent, session)


_UNTRUSTED = 'untrusted'
_NOT_FOUND = 'not found'

# What `convoy_gate` and `convoy gate` answer: the series id of the spec that ran, or why none
# did. The command line runs the spec it discovers whatever its trust (the operator's command
# is the act), so it differs from the tool where the nearest spec is untrusted.
_WITHOUT_A_SESSION_PROJECT = {
    'inside-the-project': ('project', 'project'),
    'worktree-carrying-the-committed-spec': ('project', 'project'),
    'worktree-beside-a-project-with-an-uncommitted-spec': ('project', 'project'),
    'worktree-whose-sibling-is-the-trusted-project': (_UNTRUSTED, 'shared'),
    'nested-untrusted-spec': (_UNTRUSTED, 'nested'),
    'outside-every-repository': (_NOT_FOUND, _NOT_FOUND),
    'worktree-beside-a-project-whose-spec-is-not-the-main-checkouts': ('main', 'main'),
}
_WITH_A_SESSION_PROJECT = {
    'inside-the-project': ('project', 'project'),
    'worktree-carrying-the-committed-spec': ('project', 'project'),
    'worktree-beside-a-project-with-an-uncommitted-spec': ('project', 'project'),
    'worktree-whose-sibling-is-the-trusted-project': ('shared', 'shared'),
    'nested-untrusted-spec': ('project', 'nested'),
    'outside-every-repository': ('project', 'project'),
    'worktree-beside-a-project-whose-spec-is-not-the-main-checkouts': ('project', 'project'),
}


def _tool(workspace: Path) -> dict[str, Any]:
    return asyncio.run(srv.convoy_gate(workspace=str(workspace)))


def _command(workspace: Path) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(cli.app, ['gate', '--workspace', str(workspace), '--json'])
    return result.exit_code, json.loads(result.stdout)


def _answer(envelope: dict[str, Any]) -> str:
    if envelope['ok']:
        return envelope['series_id']
    assert envelope['outcome'] == 'usage' and envelope['error_kind'] == 'spec', envelope
    if 'is untrusted on this machine' in envelope['error']:
        assert 'run `convoy gate --trust` in ' in envelope['error']
        return _UNTRUSTED
    assert 'no series file given and no .convoy/gate.toml found' in envelope['error'], envelope
    return _NOT_FOUND


def _stop(workspace: Path, tmp_path: Path) -> dict[str, Any]:
    """A `SubagentStop` event of an agent that wrote a file in *workspace*."""
    lines = [
        {'type': 'user', 'message': {'role': 'user', 'content': 'Build it'}},
        {
            'type': 'assistant',
            'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'name': 'Write'}]},
        },
    ]
    transcript = tmp_path / 'transcript.jsonl'
    transcript.write_text('\n'.join(json.dumps(line) for line in lines), encoding='utf-8')
    return {
        'hook_event_name': 'SubagentStop',
        'session_id': 's',
        'agent_id': 'a',
        'cwd': str(workspace),
        'agent_transcript_path': str(transcript),
        'stop_hook_active': False,
    }


# --- the resolver ---------------------------------------------------------------------------


@pytest.mark.parametrize('env', [{}, dict.fromkeys(_NAMES, '')], ids=['unset', 'empty'])
def test_no_variable_is_no_session_project(env: dict[str, str]) -> None:
    assert gate_service.session_project(env) is None


@pytest.mark.parametrize('name', _NAMES)
def test_the_resolver_says_which_variable_it_took(tmp_path: Path, name: str) -> None:
    session = gate_service.session_project({name: str(tmp_path)})
    assert session is not None
    assert (session.path, session.source) == (tmp_path, name)


def test_the_neutral_name_wins_over_claude_codes(tmp_path: Path) -> None:
    neutral, host = tmp_path / 'neutral', tmp_path / 'host'
    neutral.mkdir()
    host.mkdir()
    env = {'CONVOY_PROJECT_DIR': str(neutral), 'CLAUDE_PROJECT_DIR': str(host)}
    session = gate_service.session_project(env)
    assert session is not None and session.path == neutral
    fallen_through = gate_service.session_project({**env, 'CONVOY_PROJECT_DIR': ''})
    assert fallen_through is not None and fallen_through.path == host


@pytest.mark.parametrize('value', ['relative/dir', 'no-such-folder'])
def test_claude_codes_variable_is_taken_as_it_stands(value: str) -> None:
    """No validation and no resolving: each reader resolves it, or not, as it always has."""
    session = gate_service.session_project({'CLAUDE_PROJECT_DIR': value})
    assert session is not None and session.path == Path(value)


# --- both paths take the session project from it ----------------------------------------------


def test_discovery_finds_the_session_projects_spec(tmp_path: Path) -> None:
    layout = _arrange(tmp_path, 'outside-every-repository')
    env = {'CONVOY_PROJECT_DIR': str(layout.project)}
    assert find_gate_spec(layout.workspace, env) == layout.project / _SPEC_RELPATH


def test_with_both_set_the_neutral_name_decides_discovery_and_the_fallback(
    tmp_path: Path,
) -> None:
    neutral, host, workspace = tmp_path / 'p1', tmp_path / 'p2', tmp_path / 'ws'
    env = {
        'CONVOY_HOME': os.environ['CONVOY_HOME'],
        'CONVOY_PROJECT_DIR': str(neutral),
        'CLAUDE_PROJECT_DIR': str(host),
    }
    for root in (neutral, host):
        _spec(root, root.name)
        trust_project(root, env)
    workspace.mkdir()
    assert find_gate_spec(workspace, env) == neutral / _SPEC_RELPATH
    nested = _spec(workspace, 'untrusted')
    assert judged_target(nested, workspace, env).spec == neutral.resolve() / _SPEC_RELPATH


def test_a_nested_untrusted_spec_falls_back_to_the_session_projects(tmp_path: Path) -> None:
    layout = _arrange(tmp_path, 'nested-untrusted-spec')
    env = {**os.environ, 'CONVOY_PROJECT_DIR': str(layout.project)}
    nested = layout.workspace / _SPEC_RELPATH
    target = judged_target(nested, layout.workspace, env)
    assert target.spec == layout.project.resolve() / _SPEC_RELPATH
    assert target.workspace == layout.project.resolve()
    assert target.decision.status == 'trusted'
    assert target.fallback_from == nested


def test_a_worktree_anchors_on_the_trusted_sibling_that_is_the_session_project(
    tmp_path: Path,
) -> None:
    layout = _arrange(tmp_path, 'worktree-whose-sibling-is-the-trusted-project')
    env = {**os.environ, 'CONVOY_PROJECT_DIR': str(layout.project)}
    assert trust_anchor(layout.workspace, env) == layout.project.resolve()
    decision = trust_decision(layout.workspace, layout.workspace / _SPEC_RELPATH, env)
    assert (decision.status, decision.anchor) == ('trusted', layout.project.resolve())


@pytest.mark.parametrize(
    'name', ['nested-untrusted-spec', 'worktree-whose-sibling-is-the-trusted-project']
)
def test_the_tool_and_the_command_give_one_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Both run in the workspace; the nested spec repeats the project's, so what runs is one text.

    The command runs the spec it discovers and the tool the trusted one it falls back to: with
    two different texts the two would differ, as :data:`_WITH_A_SESSION_PROJECT` records.
    """
    layout = _arrange(tmp_path, name)
    if name == 'nested-untrusted-spec':
        _spec(layout.workspace, 'project')
    monkeypatch.setenv('CONVOY_PROJECT_DIR', str(layout.project))
    tool = _tool(layout.workspace)
    exit_code, command = _command(layout.workspace)
    assert tool['ok'] is True and exit_code == 0
    for envelope in (tool, command):
        del envelope['started_at'], envelope['finished_at']
        del envelope['log_dir'], envelope['run_id']
        for check in envelope['checks']:
            del check['duration_s'], check['output_path']
            for run in check['runs']:
                del run['duration_s'], run['output_path']
    assert tool == command


def test_the_session_project_is_a_candidate_and_never_a_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, workspace = tmp_path / 'project', tmp_path / 'ws'
    _spec(project, 'project')
    workspace.mkdir()
    monkeypatch.setenv('CONVOY_PROJECT_DIR', str(project))
    assert _answer(_tool(workspace)) == _UNTRUSTED
    result = decide(_stop(workspace, tmp_path), os.environ)
    assert result.exit_code == HOOK_EXIT_SILENT
    assert result.record is not None and result.record['outcome'] == 'untrusted'


# --- the layouts, with and without a session project --------------------------------------------


@pytest.mark.parametrize('name', _WITHOUT_A_SESSION_PROJECT)
def test_the_outcome_of_each_layout_on_a_host_that_sets_no_session_project(
    tmp_path: Path, name: str
) -> None:
    layout = _arrange(tmp_path, name)
    tool, command = _WITHOUT_A_SESSION_PROJECT[name]
    assert _answer(_tool(layout.workspace)) == tool
    exit_code, envelope = _command(layout.workspace)
    assert _answer(envelope) == command
    assert exit_code == (3 if command == _NOT_FOUND else 0)


@pytest.mark.parametrize('name', _WITH_A_SESSION_PROJECT)
def test_the_outcome_of_each_layout_with_a_session_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_project_env: str, name: str
) -> None:
    layout = _arrange(tmp_path, name)
    monkeypatch.setenv(session_project_env, str(layout.project))
    tool, command = _WITH_A_SESSION_PROJECT[name]
    assert _answer(_tool(layout.workspace)) == tool
    exit_code, envelope = _command(layout.workspace)
    assert (exit_code, _answer(envelope)) == (0, command)


# --- a value that names no project is refused ---------------------------------------------------


@pytest.fixture(params=['relative', 'missing', 'a-file'])
def invalid_project_dir(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> str:
    """A ``$CONVOY_PROJECT_DIR`` no surface may accept; ``relative`` names a folder that exists."""
    (tmp_path / 'here').mkdir()
    (tmp_path / 'file').write_text('', encoding='utf-8')
    monkeypatch.chdir(tmp_path)
    return {
        'relative': 'here',
        'missing': str(tmp_path / 'absent'),
        'a-file': str(tmp_path / 'file'),
    }[request.param]


@pytest.mark.parametrize('trusted_spec', [False, True], ids=['no-spec', 'a-trusted-spec'])
def test_an_invalid_session_project_is_a_usage_refusal_on_every_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_project_dir: str, trusted_spec: bool
) -> None:
    """Refused whether or not the walk would have found a spec: the host learns of its mistake."""
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    if trusted_spec:
        _spec(workspace, 'own')
        trust_project(workspace, os.environ)
    monkeypatch.setenv('CONVOY_PROJECT_DIR', invalid_project_dir)

    exit_code, command = _command(workspace)
    assert exit_code == 3
    for envelope in (command, _tool(workspace)):
        assert (envelope['outcome'], envelope['error_kind']) == ('usage', 'spec')
        assert envelope['exit_code'] == 3
        assert f'$CONVOY_PROJECT_DIR={invalid_project_dir}' in envelope['error']

    hooked = decide(_stop(workspace, tmp_path), os.environ)
    assert hooked.exit_code == HOOK_EXIT_FEEDBACK
    assert f'$CONVOY_PROJECT_DIR={invalid_project_dir}' in hooked.stderr
    assert hooked.record is not None and hooked.record['outcome'] == 'usage'


def test_an_invalid_session_project_is_refused_beside_an_explicit_gate_spec(
    tmp_path: Path, invalid_project_dir: str
) -> None:
    """`$CONVOY_GATE_SPEC` skips the walk, not the trust decision the session project enters."""
    named = _spec(tmp_path / 'elsewhere', 'named')
    env = {
        'CONVOY_HOME': os.environ['CONVOY_HOME'],
        'CONVOY_GATE_SPEC': str(named),
        'CONVOY_PROJECT_DIR': invalid_project_dir,
    }
    hooked = decide(_stop(tmp_path, tmp_path), env)
    assert hooked.exit_code == HOOK_EXIT_FEEDBACK
    assert '$CONVOY_PROJECT_DIR=' in hooked.stderr


# --- the message when no spec is found ----------------------------------------------------------


@pytest.mark.parametrize('value', [None, '', 'spelled/as given/'], ids=['unset', 'empty', 'set'])
def test_the_not_found_message_is_unchanged_without_the_neutral_name(
    tmp_path: Path, value: str | None
) -> None:
    """Byte for byte what it was before there was a second name, the value as it was spelled."""
    env = {} if value is None else {'CLAUDE_PROJECT_DIR': value}
    with pytest.raises(GateSpecNotFoundError) as excinfo:
        resolve_gate_spec(None, tmp_path, env)
    assert str(excinfo.value) == (
        f'no series file given and no .convoy/gate.toml found — searched {tmp_path.resolve()} '
        f'and its parents, then $CLAUDE_PROJECT_DIR ({value or "unset"}); pass a series file, '
        f'or create the project spec'
    )


def test_the_not_found_message_names_the_variable_that_was_taken(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    project.mkdir()
    env = {'CONVOY_PROJECT_DIR': project.as_posix(), 'CLAUDE_PROJECT_DIR': str(tmp_path)}
    with pytest.raises(GateSpecNotFoundError) as excinfo:
        resolve_gate_spec(None, tmp_path, env)
    assert f'then $CONVOY_PROJECT_DIR ({project.as_posix()});' in str(excinfo.value)
    assert 'CLAUDE_PROJECT_DIR' not in str(excinfo.value)


# --- no other reader ----------------------------------------------------------------------------

# Where a read of either name is allowed: the resolver, and the mirror the guard carries because
# it can import nothing from convoy.
_READERS = {
    ('interface/gate_service.py', 'session_project'),
    ('interface/hook_guard.py', '_session_project'),
}
_LOOKUPS = {'get', 'getenv', 'pop', 'setdefault', '__getitem__'}


def _identifier(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _mentions(node: ast.AST, bound: set[str]) -> bool:
    """Whether *node* holds either variable's name, or an identifier bound to one."""
    return any(
        (isinstance(part, ast.Constant) and part.value in _NAMES) or _identifier(part) in bound
        for part in ast.walk(node)
    )


def _is_key_like(value: ast.AST, bound: set[str]) -> bool:
    """A value that hands the name on: the literal, an alias, or a collection of them."""
    if isinstance(value, ast.Tuple | ast.List | ast.Set):
        return any(_is_key_like(item, bound) for item in value.elts)
    if isinstance(value, ast.Subscript):
        return _is_key_like(value.value, bound)
    if isinstance(value, ast.Constant):
        return value.value in _NAMES
    return _identifier(value) in bound


def _bound_names(trees: list[ast.AST]) -> set[str]:
    """Every identifier bound to either name, through assignments, loops and imports."""
    bound: set[str] = set()
    while True:
        before = len(bound)
        for node in (node for tree in trees for node in ast.walk(tree)):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
                targets, value = [node.target], node.value
            elif isinstance(node, ast.For | ast.comprehension):
                targets, value = [node.target], node.iter
            elif isinstance(node, ast.alias) and node.name in bound and node.asname:
                bound.add(node.asname)
            if value is not None and _is_key_like(value, bound):
                bound |= {
                    name
                    for target in targets
                    for part in ast.walk(target)
                    if (name := _identifier(part)) is not None
                }
        if len(bound) == before:
            return bound


def _reads(modules: dict[str, ast.AST]) -> Iterator[tuple[str, str]]:
    """``(module, enclosing function)`` of every lookup whose key is either variable's name."""
    bound = _bound_names(list(modules.values()))

    def walk(node: ast.AST, module: str, function: str) -> Iterator[tuple[str, str]]:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        key: ast.AST | None = None
        if isinstance(node, ast.Subscript):
            key = node.slice
        elif isinstance(node, ast.Call) and _identifier(node.func) in _LOOKUPS and node.args:
            key = node.args[0]
        if key is not None and _mentions(key, bound):
            yield module, function
        for child in ast.iter_child_nodes(node):
            yield from walk(child, module, function)

    for module, tree in modules.items():
        yield from walk(tree, module, '')


def test_nothing_reads_either_name_outside_the_resolver_and_its_mirror() -> None:
    modules: dict[str, ast.AST] = {
        path.relative_to(_SRC).as_posix(): ast.parse(path.read_text(encoding='utf-8'))
        for path in sorted(_SRC.rglob('*.py'))
    }
    assert set(_reads(modules)) == _READERS


@pytest.mark.parametrize(
    'source',
    [
        "def f(env): return env['CLAUDE_PROJECT_DIR']",
        "def f(env): return env.get('CONVOY_PROJECT_DIR')",
        "import os\ndef f(): return os.getenv('CLAUDE_PROJECT_DIR')",
        "import os\ndef f(): return os.environ['CONVOY_PROJECT_DIR']",
        "N = 'CLAUDE_PROJECT_DIR'\nM = N\ndef f(env): return env.get(M)",
        "NS = ('CONVOY_PROJECT_DIR',)\ndef f(env):\n    for n in NS:\n        env.get(n)",
        "NS = ('CONVOY_PROJECT_DIR',)\ndef f(env): return env.get(gate_service.NS[0])",
    ],
)
def test_the_reader_search_can_say_no(source: str) -> None:
    assert set(_reads({'planted.py': ast.parse(source)})) == {('planted.py', 'f')}


# --- the suite's own default --------------------------------------------------------------------


@pytest.fixture(scope='module')
def _a_host_that_sets_both() -> Iterator[None]:
    """What a run started inside a session inherits; module scope sets it before the suite guard."""
    with pytest.MonkeyPatch.context() as patch:
        for name in _NAMES:
            patch.setenv(name, str(_SRC))
        yield


@pytest.mark.usefixtures('_a_host_that_sets_both')
def test_no_test_inherits_a_session_project() -> None:
    assert [name for name in _NAMES if name in os.environ] == []
