"""Tests for what git is asked about a tree: its hash, and whether it was as committed."""

import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from clocks import HANG_GUARD_SECONDS, LockClock, SlowGit, let_the_kill_finish, refuse_the_kill
from survivors import surviving_process, wait_for_file

from convoy.core.spec import Check, GateSpec
from convoy.interface import proc, tree_probe
from convoy.interface.gate_service import GateOutcome, gate_envelope, head_commit, run_gate
from convoy.interface.proc import kill_process_tree, process_is_alive
from convoy.interface.tree_probe import TreeWatch, is_clean, resolve_object

_PY = Path(sys.executable).as_posix()


def _git(repo: Path, *args: str) -> str:
    identity = ('-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false')
    done = subprocess.run(
        ['git', *identity, *args], cwd=repo, check=True, capture_output=True, encoding='utf-8'
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / 'repo'
    (folder / 'sub').mkdir(parents=True)
    _git(folder, 'init', '-q', '-b', 'main')
    (folder / 'a.txt').write_bytes(b'a\n')
    (folder / 'sub' / 'b.txt').write_bytes(b'b\n')
    (folder / '.gitignore').write_bytes(b'*.log\n')
    _git(folder, 'add', '-A')
    _git(folder, 'commit', '-q', '-m', 'init')
    return folder


def _gate(workspace: Path, code: str = 'pass', **kwargs: bool) -> GateOutcome:
    script = Path(_git(workspace, 'rev-parse', '--show-toplevel')).parent / 'check.py'
    script.write_text(code, encoding='utf-8')
    spec = GateSpec(
        id='s',
        checks=(Check(name='a', run=f'"{_PY}" "{script.as_posix()}"', blocking=True),),
        timeout_seconds=60,
    )
    return run_gate(spec, workspace, **{'tree_facts': True, **kwargs})


# --- one look ---------------------------------------------------------------------------------


def test_a_committed_tree_is_clean_and_has_the_hash_git_gives_it(repo: Path) -> None:
    assert is_clean(repo) is True
    assert resolve_object(repo, 'HEAD^{tree}') == _git(repo, 'rev-parse', 'HEAD^{tree}')


def _edit(repo: Path) -> None:
    (repo / 'a.txt').write_bytes(b'other\n')


def _stage(repo: Path) -> None:
    _edit(repo)
    _git(repo, 'add', 'a.txt')


def _delete(repo: Path) -> None:
    (repo / 'a.txt').unlink()


def _add_untracked(repo: Path) -> None:
    (repo / 'new.txt').write_bytes(b'n\n')


@pytest.mark.parametrize('change', [_edit, _stage, _delete, _add_untracked])
def test_a_change_anywhere_in_the_repository_is_seen_from_a_subdirectory(
    repo: Path, change: Callable[[Path], None]
) -> None:
    change(repo)
    assert is_clean(repo) is False
    assert is_clean(repo / 'sub') is False


def test_settings_that_hide_untracked_files_do_not_apply(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = tmp_path / 'user.gitconfig'
    user.write_text('[status]\n\tshowUntrackedFiles = no\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(user))
    _git(repo, 'config', 'status.showUntrackedFiles', 'no')
    _add_untracked(repo)
    assert _git(repo, 'status', '--porcelain') == ''
    assert is_clean(repo) is False


def test_a_change_inside_a_submodule_is_a_change_whatever_the_settings_say(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = tmp_path / 'outer'
    outer.mkdir()
    _git(outer, 'init', '-q')
    _git(
        outer,
        '-c',
        'protocol.file.allow=always',
        'submodule',
        '--quiet',
        'add',
        repo.as_posix(),
        'm',
    )
    _git(outer, 'config', '-f', '.gitmodules', 'submodule.m.ignore', 'all')
    _git(outer, 'add', '-A')
    _git(outer, 'commit', '-q', '-m', 'init')
    user = tmp_path / 'user.gitconfig'
    user.write_text('[status]\n\tshowUntrackedFiles = no\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(user))
    assert is_clean(outer) is True
    _add_untracked(outer / 'm')
    assert is_clean(outer) is False


def test_an_ignored_file_is_not_looked_at_the_user_s_own_rules_included(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = tmp_path / 'ignore'
    rules.write_text('*.mine\n', encoding='utf-8')
    user = tmp_path / 'user.gitconfig'
    user.write_text(f'[core]\n\texcludesFile = {rules.as_posix()}\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(user))
    (repo / 'x.log').write_bytes(b'')
    (repo / 'x.mine').write_bytes(b'')
    assert is_clean(repo) is True


def test_the_look_writes_nothing_the_index_included(repo: Path) -> None:
    """``git status`` refreshes the index of a file that was touched, unless told not to."""
    index = repo / '.git' / 'index'
    past = time.time() - 1000
    os.utime(index, (past, past))
    os.utime(repo / 'a.txt', (past + 500, past + 500))
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    assert is_clean(repo) is True
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_the_repository_is_the_one_of_the_workspace_and_not_of_the_environment(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate started by a git hook inherits variables that name the hook's own repository."""
    other = tmp_path / 'other'
    other.mkdir()
    _git(other, 'init', '-q')
    (other / 'z.txt').write_bytes(b'z\n')
    _git(other, 'add', '-A')
    _git(other, 'commit', '-q', '-m', 'other')
    mine = _git(repo, 'rev-parse', 'HEAD^{tree}')
    monkeypatch.setenv('GIT_DIR', str(other / '.git'))
    monkeypatch.setenv('GIT_WORK_TREE', str(other))
    monkeypatch.setenv('GIT_INDEX_FILE', str(other / '.git' / 'index'))
    monkeypatch.setenv('GIT_COMMON_DIR', str(other / '.git'))
    assert resolve_object(repo, 'HEAD^{tree}') == mine
    assert is_clean(repo) is True
    _edit(repo)
    assert is_clean(repo) is False


def test_a_repository_that_only_the_environment_names_is_not_that_of_the_workspace(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / 'plain'
    folder.mkdir()
    # Nothing above the folder may answer in its place.
    monkeypatch.setenv('GIT_CEILING_DIRECTORIES', str(tmp_path))
    monkeypatch.setenv('GIT_DIR', str(repo / '.git'))
    monkeypatch.setenv('GIT_WORK_TREE', str(repo))
    assert head_commit(folder) is None
    # The checks still get what the environment says.
    inherits = f'"{_PY}" -c "import os; raise SystemExit(\'GIT_DIR\' not in os.environ)"'
    spec = GateSpec(
        id='s', checks=(Check(name='a', run=inherits, blocking=True),), timeout_seconds=60
    )
    outcome = run_gate(spec, folder, tree_facts=True)
    assert (outcome.exit_code, outcome.head, outcome.tree) == (0, None, None)


def test_git_that_cannot_say_gives_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = tmp_path / 'broken'
    broken.mkdir()
    (broken / '.git').write_text('gitdir: nowhere\n', encoding='utf-8')
    assert is_clean(broken) is None
    assert resolve_object(broken, 'HEAD') is None
    monkeypatch.setattr(tree_probe, 'GIT', ('no-such-git-program',))
    assert is_clean(broken) is None


def test_a_folder_git_could_not_open_leaves_the_answer_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git warns, in the user's language unless told otherwise, and exits with 0.

    An untracked file in that folder would go unseen.
    """
    fake = tmp_path / 'git.py'
    fake.write_text(
        textwrap.dedent(
            """
            import os, sys
            english = os.environ.get('LC_ALL') == 'C'
            said = 'could not open directory' if english else 'sem acesso a pasta'
            sys.stderr.write(f"warning: {said} 'x/': Permission denied")
            """
        ),
        encoding='utf-8',
    )
    monkeypatch.setenv('LC_ALL', 'pt_BR.UTF-8')
    monkeypatch.setattr(tree_probe, 'GIT', (sys.executable, str(fake)))
    assert is_clean(tmp_path) is None


def test_git_is_told_to_fetch_nothing_and_to_ask_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / 'git.py'
    fake.write_text(
        textwrap.dedent(
            """
            import os
            for name, value in (('GIT_NO_LAZY_FETCH', '1'), ('GIT_TERMINAL_PROMPT', '0')):
                if os.environ.get(name) != value:
                    print(f' M {name}')
            """
        ),
        encoding='utf-8',
    )
    monkeypatch.delenv('GIT_NO_LAZY_FETCH', raising=False)
    monkeypatch.setenv('GIT_TERMINAL_PROMPT', '1')
    monkeypatch.setattr(tree_probe, 'GIT', (sys.executable, str(fake)))
    assert is_clean(tmp_path) is True


def _git_hangs(
    monkeypatch: pytest.MonkeyPatch, script: Path, ready: Callable[[], object], drain: float
) -> None:
    """A git that never answers. The kill waits until *ready* returns, and then as it needs."""

    def kill(pid: int, limit: float | None = None) -> None:
        ready()
        kill_process_tree(pid, limit)

    let_the_kill_finish(monkeypatch, drain_seconds=drain)
    monkeypatch.setattr(tree_probe, 'DRAIN_LIMIT_SECONDS', drain)
    monkeypatch.setattr(tree_probe, 'GIT', (sys.executable, str(script)))
    monkeypatch.setattr(tree_probe, 'GIT_LIMIT_SECONDS', 0.5)
    monkeypatch.setattr(proc, 'kill_process_tree', kill)


def test_a_git_that_hangs_gives_none_and_dies_with_its_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child, pid_file = tmp_path / 'child.py', tmp_path / 'pid'
    child.write_text(
        textwrap.dedent(
            f"""
            import os, time
            with open({str(pid_file)!r} + '.new', 'w', encoding='utf-8') as file:
                file.write(str(os.getpid()))
            os.replace({str(pid_file)!r} + '.new', {str(pid_file)!r})
            time.sleep(600)
            """
        ),
        encoding='utf-8',
    )
    fake = tmp_path / 'git.py'
    fake.write_text(
        f'import subprocess, sys\nsubprocess.run([sys.executable, {str(child)!r}])\n',
        encoding='utf-8',
    )
    _git_hangs(monkeypatch, fake, lambda: wait_for_file(pid_file), HANG_GUARD_SECONDS)
    assert is_clean(tmp_path) is None
    pid = int(pid_file.read_text(encoding='utf-8'))
    guard = time.monotonic() + HANG_GUARD_SECONDS
    while process_is_alive(pid):
        assert time.monotonic() < guard, 'the child of git outlived the kill'
        time.sleep(0.1)


def test_a_process_git_left_behind_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It holds the output open and the kill does not reach it, so only the limit ends the wait."""
    with surviving_process(tmp_path) as survivor:
        _git_hangs(monkeypatch, tmp_path / 'hanging.py', survivor.wait_until_orphaned, 0.5)
        assert is_clean(tmp_path) is None
        assert survivor.answers(), 'the answer came only once the survivor was gone'


def test_a_kill_that_cannot_start_leaves_the_answer_open_and_ends_git_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows the kill is a program of its own, and starting one can be refused."""
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[str]] = []

    def popen(argv: list[str], **kwargs: object) -> subprocess.Popen[str]:
        started.append(real_popen(argv, **kwargs))
        return started[-1]

    sleep = f'import time; time.sleep({HANG_GUARD_SECONDS})'
    monkeypatch.setattr(tree_probe, 'GIT', (_PY, '-c', sleep))
    monkeypatch.setattr(tree_probe, 'GIT_LIMIT_SECONDS', 0.5)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    refuse_the_kill(monkeypatch)
    assert is_clean(tmp_path) is None
    (git,) = started
    assert git.wait(timeout=HANG_GUARD_SECONDS) != 0


def test_a_git_that_hangs_is_ended_by_the_time_its_caller_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long before its own limit, and past that time none is started."""
    real_popen = subprocess.Popen
    started: list[subprocess.Popen[str]] = []

    def popen(argv: list[str], **kwargs: object) -> subprocess.Popen[str]:
        child = real_popen(argv, **kwargs)
        if argv[0] == _PY:
            started.append(child)
        return child

    sleep = f'import time; time.sleep({10 * HANG_GUARD_SECONDS})'
    monkeypatch.setattr(tree_probe, 'GIT', (_PY, '-c', sleep))
    monkeypatch.setattr(tree_probe, 'GIT_LIMIT_SECONDS', 5 * HANG_GUARD_SECONDS)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    began = time.monotonic()
    assert is_clean(tmp_path, by=began + 3) is None
    assert time.monotonic() - began < HANG_GUARD_SECONDS
    (git,) = started
    assert git.wait(timeout=HANG_GUARD_SECONDS) != 0
    assert is_clean(tmp_path, by=time.monotonic()) is None
    assert started == [git]


@pytest.mark.parametrize('name', ['', '--all', '-q', '^HEAD', 'HEAD..HEAD', 'nope', 'HEAD\x00'])
def test_what_names_no_single_object_resolves_to_nothing(repo: Path, name: str) -> None:
    assert resolve_object(repo, name) is None


# --- around a gate ------------------------------------------------------------------------------


def test_a_gate_on_a_clean_tree_says_so_and_names_the_tree_and_the_folder(repo: Path) -> None:
    # On POSIX also a name git would read as more than a path.
    named = ['sub/a [b] ção', *([] if sys.platform == 'win32' else [':x'])]
    for name in named:
        (repo / name).mkdir()
        (repo / name / 'c.txt').write_bytes(b'c\n')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'deeper')
    for folder in ('', 'sub', *named):
        outcome = _gate(repo / folder)
        assert outcome.tree == _git(repo, 'rev-parse', 'HEAD^{tree}')
        assert (outcome.path_in_tree, outcome.clean) == (folder, True)


@pytest.mark.parametrize('variable', ['GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS'])
def test_a_folder_that_is_not_in_the_tree_is_not_clean(
    repo: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """An exported copy, say: git ignores it, and none of its files is in the tree it names."""
    monkeypatch.setenv(variable, '1')
    (repo / '.gitignore').write_bytes(b'*.log\n\\[a-s\\]ub/\n')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'ignore')
    # Read as a pattern, the name is that of the folder which is in the tree.
    copy = repo / '[a-s]ub'
    copy.mkdir()
    (copy / 'b.txt').write_bytes(b'other\n')
    assert is_clean(repo) is True
    outcome = _gate(copy)
    assert (outcome.path_in_tree, outcome.clean) == ('[a-s]ub', False)
    assert _gate(repo / 'sub').clean is True


@pytest.mark.parametrize('mark', ['--assume-unchanged', '--skip-worktree'])
def test_a_file_git_was_told_not_to_look_at_leaves_the_answer_open(repo: Path, mark: str) -> None:
    _git(repo, 'update-index', mark, 'a.txt')
    # What the mark hides, as a sparse checkout does.
    (repo / 'a.txt').unlink()
    assert is_clean(repo) is True
    for folder in (repo, repo / 'sub'):
        outcome = _gate(folder)
        assert outcome.exit_code == 0
        assert outcome.clean is None
    _add_untracked(repo)
    assert _gate(repo).clean is False


@pytest.mark.parametrize('mark', ['--assume-unchanged', '--skip-worktree'])
def test_a_check_that_hides_a_file_from_git_leaves_the_answer_open(repo: Path, mark: str) -> None:
    """The second look finds nothing, though the check changed the folder the next ones judge."""
    hide = (
        'import os, subprocess\n'
        f"subprocess.run('git update-index {mark} a.txt', shell=True, check=True)\n"
        "os.remove('a.txt')\n"
    )
    outcome = _gate(repo, hide)
    assert is_clean(repo) is True
    assert (outcome.exit_code, outcome.clean) == (0, None)
    _git(repo, 'update-index', mark.replace('--', '--no-', 1), 'a.txt')
    _git(repo, 'checkout', '-q', 'a.txt')
    # A change that git does see is still one.
    assert _gate(repo, f"{hide}open('left.txt', 'w').close()\n").clean is False


def test_a_mark_git_cannot_say_after_the_checks_leaves_the_answer_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([False, None])
    monkeypatch.setattr(tree_probe, 'looks_away', lambda *asked, **limit: next(answers))
    assert _gate(repo).clean is None


def test_a_name_that_looks_like_a_mark_is_none(repo: Path) -> None:
    names = ['S b', 'h c'] + ([] if sys.platform == 'win32' else ['d\nS e', 'f\nh g'])
    for name in names:
        (repo / name).write_bytes(b'x\n')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'names')
    assert _gate(repo).clean is True


@pytest.mark.parametrize('question', ['path_in_tree', 'holds_folder', 'looks_away'])
def test_what_git_does_not_answer_before_the_checks_leaves_the_answer_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    monkeypatch.setattr(tree_probe, question, lambda *asked, **limit: None)
    outcome = _gate(repo)
    assert outcome.clean is None
    assert outcome.tree == _git(repo, 'rev-parse', 'HEAD^{tree}')
    assert outcome.path_in_tree == (None if question == 'path_in_tree' else '')


def test_a_head_git_cannot_name_after_the_checks_leaves_the_answer_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = TreeWatch(repo, _git(repo, 'rev-parse', 'HEAD'))
    monkeypatch.setattr(tree_probe, 'resolve_object', lambda *asked, **limit: None)
    assert watch.clean() is None


def test_a_gate_that_is_no_hook_gives_git_its_whole_limit_for_every_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = SlowGit(monkeypatch, LockClock(), 29)
    spec = GateSpec(
        id='s', checks=(Check(name='a', run='exit 0', blocking=True),), timeout_seconds=60
    )
    outcome = run_gate(spec, tmp_path, tree_facts=True, deadline=1000.0)
    assert (outcome.tree, outcome.clean) == ('a' * 40, True)
    assert [given for _, _, given in git.asked] == [30.0] * 8


def test_a_tree_changed_before_the_gate_is_not_clean(repo: Path) -> None:
    _add_untracked(repo)
    outcome = _gate(repo, "import os; os.remove('new.txt')")
    assert outcome.clean is False


@pytest.mark.parametrize(
    'code',
    [
        "open('left.txt', 'w').close()",
        "open('a.txt', 'w').close()",
        "import subprocess; subprocess.run('git -c user.name=t -c user.email=t@example.com "
        "-c commit.gpgsign=false commit -q --allow-empty -m x', shell=True, check=True)",
    ],
    ids=['new file', 'edited file', 'new commit of the same tree'],
)
def test_a_check_that_changes_the_tree_makes_it_not_clean(repo: Path, code: str) -> None:
    outcome = _gate(repo, code)
    assert outcome.exit_code == 0
    assert outcome.clean is False


def test_a_repository_without_a_commit_has_no_head_no_tree_and_no_clean(tmp_path: Path) -> None:
    empty = tmp_path / 'empty'
    empty.mkdir()
    _git(empty, 'init', '-q')
    outcome = _gate(empty)
    assert (outcome.head, outcome.tree, outcome.clean) == (None, None, None)
    assert outcome.path_in_tree is None


@pytest.mark.parametrize(
    ('looks', 'clean'),
    [
        ([True, True], True),
        ([True, False], False),
        ([True, None], None),
        ([None, True], None),
        ([None, False], False),
        ([False, None], False),
    ],
)
def test_both_looks_decide(
    repo: Path, monkeypatch: pytest.MonkeyPatch, looks: list[bool | None], clean: bool | None
) -> None:
    answers = iter(looks)
    monkeypatch.setattr(tree_probe, 'is_clean', lambda *asked, **limit: next(answers))
    outcome = _gate(repo)
    assert outcome.clean is clean
    assert outcome.exit_code == 0


def test_a_gate_that_is_not_asked_reports_neither_and_does_not_look(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_look(*asked: object, **limit: object) -> bool:
        raise AssertionError('looked at the tree')

    monkeypatch.setattr(tree_probe, 'is_clean', no_look)
    outcome = _gate(repo, tree_facts=False)
    assert outcome.head == _git(repo, 'rev-parse', 'HEAD')
    assert (outcome.tree, outcome.path_in_tree, outcome.clean) == (None, None, None)


def test_the_envelope_carries_the_tree_and_what_the_gate_left_out(repo: Path) -> None:
    ok = f'"{_PY}" -c "exit(0)"'
    many = tuple(
        Check(name=f'c{number}', run=ok, blocking=number % 2 == 0, phases=('late',))
        for number in range(60)
    )
    spec = GateSpec(
        id='s', checks=(*many, Check(name='a', run=ok, blocking=True)), timeout_seconds=60
    )
    outcome = run_gate(spec, repo, names=('a',), tree_facts=True)
    envelope = json.loads(json.dumps(gate_envelope(spec, repo, outcome)))
    assert envelope['tree'] == _git(repo, 'rev-parse', 'HEAD^{tree}')
    assert (envelope['path_in_tree'], envelope['clean']) == ('', True)
    assert envelope['environment']['platform'] == sys.platform
    assert envelope['left_out'] == [
        {'name': f'c{number}', 'blocking': number % 2 == 0, 'phases': ['late']}
        for number in range(60)
    ]
    assert len(envelope['checks'][0]['definition']) == 64
