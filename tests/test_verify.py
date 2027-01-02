"""Tests for ``convoy verify``: real gates recorded in a folder, read back through the command.

What decides is in ``tests/test_coverage.py``. Here a repository, a series file outside it and a
results folder stand side by side, and most envelopes are a real one, edited.
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

import convoy.interface.cli as cli
from convoy import __version__
from convoy.interface import verify_service
from convoy.interface.gate_service import trust_project

runner = CliRunner()

_PY = Path(sys.executable).as_posix()
_MARK = 'ran.txt'


def _git(repo: Path, *args: str) -> str:
    identity = ('-c', 'user.name=t', '-c', 'user.email=t@example.com')
    unsigned = ('-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false')
    done = subprocess.run(
        ['git', *identity, *unsigned, *args],
        cwd=repo,
        capture_output=True,
        encoding='utf-8',
    )
    if done.returncode != 0:
        pytest.fail(f'git {" ".join(args)} exited {done.returncode}: {done.stderr}')
    return done.stdout.strip()


class Project:
    """A committed repository, a series file, a results folder, and a command that counts."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self.repo = top / 'repo'
        self.repo.mkdir()
        self.results = top / 'results'
        self.results.mkdir()
        self.series = top / 'series.toml'
        self.ran = top / _MARK
        (top / 'ok.py').write_text(
            f'open({self.ran.as_posix()!r}, "a").write("x")\n', encoding='utf-8'
        )
        (top / 'bad.py').write_text('raise SystemExit("broken")\n', encoding='utf-8')
        _git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_bytes(b'a\n')
        _git(self.repo, 'add', '-A')
        _git(self.repo, 'commit', '-q', '-m', 'one')
        self.write_series(self.check('a'), self.check('b'))

    def check(self, name: str, script: str = 'ok', more: str = '') -> str:
        run = f'"{_PY}" "{(self.top / script).as_posix()}.py"'
        return f"[[checks]]\nname = '{name}'\nrun = '{run}'\nblocking = true\n{more}\n"

    def write_series(self, *checks: str, top: str = '') -> None:
        text = f'{top}\n[series]\nid = "s"\n{"".join(checks)}'
        self.series.write_text(text, encoding='utf-8')

    @property
    def tree(self) -> str:
        return _git(self.repo, 'rev-parse', 'HEAD^{tree}')

    def gate(self, folder: str, *args: str) -> dict[str, Any]:
        where = self.results / folder
        done = runner.invoke(
            cli.app,
            [
                *('gate', str(self.series), '-w', str(self.repo), '--json'),
                *('--log-dir', str(where), *args),
            ],
        )
        assert done.exit_code in (0, 1), done.output
        return json.loads(done.stdout)

    def edit(self, folder: str, change: Callable[[dict[str, Any]], object], to: str = '') -> None:
        """Change the envelope of *folder*, or write the changed one to another file."""
        source = self.results / folder / 'envelope.json'
        data = json.loads(source.read_text(encoding='utf-8'))
        change(data)
        target = self.results / to if to else source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data), encoding='utf-8')

    def gate_long_ago(self, folder: str) -> None:
        """An older gate, whatever the clock does between it and the next."""
        self.gate(folder)
        self.edit(folder, lambda data: data.update(finished_at='2020-01-01T00:00:00.000+00:00'))

    def verify(self, *args: str) -> Result:
        return runner.invoke(
            cli.app,
            [
                *('verify', str(self.series), '-w', str(self.repo)),
                *('--results', str(self.results), *args),
            ],
        )

    def report(self, code: int, *args: str) -> dict[str, Any]:
        done = self.verify('--json', *args)
        assert done.exit_code == code, done.output
        report = json.loads(done.stdout)
        assert report['exit_code'] == code
        return report

    def accept(self, report: dict[str, Any], name: str = 'a', **over: Any) -> Path:
        """An acceptance file for *name*, with the values *report* prints for it."""
        check = _checks(report)[name]
        signed = {
            'check': name,
            'tree': report['tree'],
            'definition': check['definition'],
            'platform': check['platform'],
            'by': 'ana',
            'reason': 'known since May',
            **over,
        }
        path = self.top / 'accepted.toml'
        lines = [f'{key} = {json.dumps(value)}' for key, value in signed.items()]
        path.write_text('\n'.join(['[[accepted]]', *lines, '']), encoding='utf-8')
        return path


def _checks(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check['name']: check for check in report['checks']}


def _states(report: dict[str, Any]) -> dict[str, str]:
    return {check['name']: check['state'] for check in report['checks']}


def _aside(report: dict[str, Any]) -> dict[str, str]:
    return {item['path']: item['reason'] for item in report['left_aside']}


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# --- the answer ---------------------------------------------------------------------------------


def test_two_partial_gates_cover_a_tree_and_every_commit_that_has_it(project: Project) -> None:
    project.gate('one', '--check', 'a')
    project.gate('deep/er/two', '--check', 'b')
    first = _git(project.repo, 'rev-parse', 'HEAD')
    report = project.report(0)
    assert (report['ok'], report['outcome']) == (True, 'covered')
    assert _states(report) == {'a': 'green', 'b': 'green'}
    assert _checks(report)['b']['source'] == 'deep/er/two/envelope.json'
    assert (report['commit'], report['tree']) == (first, project.tree)

    _git(project.repo, 'commit', '-q', '--allow-empty', '-m', 'same tree')
    again = project.report(0)
    assert again['commit'] != first
    assert again['tree'] == report['tree']

    (project.results / 'deep' / 'er' / 'two' / 'envelope.json').unlink()
    less = project.report(1)
    assert (less['ok'], less['outcome']) == (False, 'uncovered')
    assert _states(less) == {'a': 'green', 'b': 'never_run'}
    # The folder of a gate without its envelope names no tree, and is told.
    assert list(_aside(less)) == ['deep/er/two']


def test_the_report_has_the_keys_the_formats_document_lists(project: Project) -> None:
    recorded = project.gate('one', '--check', 'a')
    report = project.report(1)
    assert set(report) == {
        *('ok', 'outcome', 'exit_code', 'series_file', 'spec_sha256', 'series_id', 'commit'),
        *('tree', 'phases', 'checks', 'not_asked', 'left_aside', 'unused_acceptances'),
        *('unasked_reds', 'platform_asked', 'convoy_version'),
    }
    assert report['unasked_reds'] == []
    assert report['series_file'] == str(project.series)
    assert report['spec_sha256'] == sha256(project.series.read_bytes()).hexdigest()
    assert (report['series_id'], report['convoy_version']) == ('s', __version__)
    assert (report['phases'], report['not_asked'], report['platform_asked']) == ([], [], None)
    ran, unrun = report['checks']
    decided = {
        'platform': sys.platform,
        'finished_at': recorded['finished_at'],
        'source': 'one/envelope.json',
        'accepted_by': None,
        'accepted_reason': None,
    }
    assert ran == {
        'name': 'a',
        'state': 'green',
        'independent': False,
        'phases': [],
        'definition': recorded['checks'][0]['definition'],
        'results': 1,
        'red_results': 0,
        'platforms': [{'state': 'green', **decided}],
        'note': None,
        **decided,
    }
    assert set(unrun) == set(ran)
    assert (unrun['platform'], unrun['finished_at'], unrun['source']) == (None, None, None)
    assert unrun['platforms'] == []


def _all_files(top: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(top).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in top.rglob('*')
        if path.is_file()
    }


def test_verify_runs_no_command_and_writes_nothing(project: Project) -> None:
    project.gate('one')
    assert project.ran.read_text(encoding='utf-8') == 'xx'
    # A touched file is what makes git refresh its index.
    os.utime(project.repo / 'a.txt', (1, 1))
    before = _all_files(project.top)
    project.report(0)
    assert project.verify().exit_code == 0
    assert _all_files(project.top) == before


def test_uncommitted_work_plays_no_part_in_the_question(project: Project) -> None:
    project.gate('one')
    (project.repo / 'a.txt').write_bytes(b'edited\n')
    assert project.report(0)['tree'] == project.tree


def test_another_commit_is_asked_about_by_name(project: Project) -> None:
    project.gate('one')
    _git(project.repo, 'tag', '-a', 'v1', '-m', 'v1')
    old = _git(project.repo, 'rev-parse', 'HEAD')
    (project.repo / 'a.txt').write_bytes(b'two\n')
    _git(project.repo, 'commit', '-q', '-am', 'two')
    now = project.report(1)
    assert 'of another tree' in _aside(now)['one/envelope.json']
    # The commit an annotated tag stands for, not the tag's own hash.
    assert project.report(0, '--commit', 'v1')['commit'] == old
    assert project.report(0, '--commit', 'HEAD~1')['commit'] == old


def test_a_gate_on_a_changed_tree_does_not_count(project: Project) -> None:
    (project.repo / 'new.txt').write_bytes(b'n\n')
    project.gate('one')
    report = project.report(1)
    assert _states(report) == {'a': 'never_run', 'b': 'never_run'}
    assert 'clean' in _aside(report)['one/envelope.json']


def test_a_commit_made_during_the_gate_is_told_though_the_tree_is_the_same(
    project: Project,
) -> None:
    git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com']
    commit = [*git, '-c', 'commit.gpgsign=false', 'commit', '-q', '--allow-empty', '-m', 'more']
    (project.top / 'ok.py').write_text(
        f'import subprocess\nsubprocess.run({commit!r}, check=True)\n', encoding='utf-8'
    )
    envelope = project.gate('one')
    assert (envelope['outcome'], envelope['clean']) == ('completed', False)
    assert envelope['tree'] == project.tree
    assert 'HEAD had moved' in _aside(project.report(1))['one/envelope.json']


def _add_docs(project: Project) -> str:
    docs = project.repo / 'docs'
    docs.mkdir()
    (docs / 'a.md').write_bytes(b'a\n')
    _git(project.repo, 'add', '-A')
    _git(project.repo, 'commit', '-q', '-m', 'docs')
    return str(docs)


def test_a_gate_counts_for_the_folder_it_judged_alone(project: Project) -> None:
    """The commands of a check run in that folder, so one passed in ``docs`` says nothing of the
    whole tree, and the other way round."""
    docs = _add_docs(project)
    assert project.gate('one', '-w', docs)['path_in_tree'] == 'docs'
    whole = project.report(1)
    assert _states(whole) == {'a': 'never_run', 'b': 'never_run'}
    reason = _aside(whole)['one/envelope.json']
    assert "'docs'" in reason
    assert 'the top folder' in reason
    assert project.report(0, '-w', docs)['outcome'] == 'covered'

    (project.results / 'one').rename(project.top / 'elsewhere')
    assert project.gate('two')['path_in_tree'] == ''
    assert project.report(0)['outcome'] == 'covered'
    assert list(_aside(project.report(1, '-w', docs))) == ['two/envelope.json']


def test_an_envelope_that_names_no_folder_is_left_aside(project: Project) -> None:
    project.gate('one')
    project.edit('one', lambda data: data.pop('path_in_tree'))
    assert 'path_in_tree' in _aside(project.report(1))['one/envelope.json']


def test_a_file_git_was_told_not_to_look_at_makes_a_gate_no_evidence(project: Project) -> None:
    _git(project.repo, 'update-index', '--skip-worktree', 'a.txt')
    (project.repo / 'a.txt').unlink()
    assert project.gate('one')['clean'] is None
    assert 'clean is null' in _aside(project.report(1))['one/envelope.json']


def test_a_result_from_when_the_check_did_not_block_does_not_count(project: Project) -> None:
    """The gate does not enforce the isolation of a check that does not block."""
    held = 'independent = true\n'
    advice = project.check('a', more=held).replace('blocking = true', 'blocking = false')
    project.write_series(advice, project.check('b'))
    project.gate('one')
    project.write_series(project.check('a', more=held), project.check('b'))
    report = project.report(1)
    assert _states(report) == {'a': 'never_run', 'b': 'green'}
    assert 'did not block' in _checks(report)['a']['note']


@pytest.mark.parametrize('clean', [False, None])
def test_a_later_red_on_a_tree_not_known_to_be_clean_is_told_beside_the_green_it_leaves(
    project: Project, clean: bool | None
) -> None:
    project.gate_long_ago('one')
    leaves = 'open("report.txt", "w").close()\n'
    if clean is None:
        leaves = ''
        _git(project.repo, 'update-index', '--skip-worktree', 'a.txt')
    (project.top / 'ok.py').write_text(f'{leaves}raise SystemExit(1)\n', encoding='utf-8')
    later = project.gate('two')
    assert later['clean'] is clean
    report = project.report(0)
    check = _checks(report)['a']
    assert (check['state'], check['red_results']) == ('green', 0)
    assert later['finished_at'] in check['note']
    assert 'two/envelope.json' in check['note']
    assert 'clean' in _aside(report)['two/envelope.json']


def test_the_note_of_a_check_that_never_ran_has_the_reason_of_what_was_left_aside(
    project: Project,
) -> None:
    (project.repo / 'new.txt').write_bytes(b'n\n')
    project.gate('one')
    note = _checks(project.report(1))['a']['note']
    assert 'one/envelope.json' in note
    assert 'clean is false' in note


def test_a_file_the_environment_names_is_read_as_the_gate_reads_it(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its ``${CONVOY_ORACLES}`` is the project's folder of held-out files, set by nobody."""
    held = Path(os.environ['CONVOY_HOME']) / 'oracles' / project.repo.name
    held.mkdir(parents=True)
    (held / 'ok.py').write_text('pass\n', encoding='utf-8')
    run = f'"{_PY}" "${{CONVOY_ORACLES}}/ok.py"'
    project.write_series(f"[[checks]]\nname = 'a'\nrun = '{run}'\nblocking = true\n")
    monkeypatch.delenv('CONVOY_ORACLES', raising=False)
    monkeypatch.setenv('CONVOY_GATE_SPEC', str(project.series))
    here = ['-w', str(project.repo), '--json']
    gated = runner.invoke(cli.app, ['gate', *here, '--log-dir', str(project.results / 'one')])
    assert gated.exit_code == 0, gated.output
    done = runner.invoke(cli.app, ['verify', *here, '--results', str(project.results)])
    assert done.exit_code == 0, done.output
    assert json.loads(done.stdout)['series_file'] == str(project.series)


def test_a_check_whose_command_changed_since_has_no_result(project: Project) -> None:
    project.gate('one')
    project.write_series(project.check('a', 'bad'), project.check('b'))
    report = project.report(1)
    assert _states(report) == {'a': 'never_run', 'b': 'green'}
    assert 'another definition' in _checks(report)['a']['note']


def test_paths_of_two_machines_give_one_answer(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = f'"{_PY}" "${{CONVOY_WHERE}}/ok.py"'
    project.write_series(f"[[checks]]\nname = 'a'\nrun = '{run}'\nblocking = true\n")
    monkeypatch.setenv('CONVOY_WHERE', project.top.as_posix())
    project.gate('one')
    monkeypatch.setenv('CONVOY_WHERE', '/somewhere/else')
    assert project.report(0)['outcome'] == 'covered'


def test_an_advisory_check_is_not_asked_about(project: Project) -> None:
    advice = project.check('advice', 'bad').replace('blocking = true', 'blocking = false')
    project.write_series(project.check('a'), advice)
    project.gate('one')
    report = project.report(0)
    assert list(_states(report)) == ['a']
    assert report['not_asked'] == []


def test_phases_narrow_the_question_and_name_what_was_not_asked(project: Project) -> None:
    project.write_series(
        project.check('a'),
        project.check('early', more='phases = ["one"]'),
        project.check('late', more='phases = ["two"]'),
    )
    project.gate('one', '--phase', 'one')
    report = project.report(0, '--phase', 'one')
    assert (report['phases'], report['not_asked']) == (['one'], ['late'])
    assert list(_states(report)) == ['a', 'early']
    assert '1 blocking check(s) of other phases not asked about: late' in ' '.join(
        project.verify('--phase', 'one').stderr.split()
    )
    assert _states(project.report(1))['late'] == 'never_run'


def test_a_phase_only_a_pull_request_declares_is_known_as_the_gate_knows_it(
    project: Project,
) -> None:
    project.write_series(project.check('a'), project.check('late', more='phases_from = "two"'))
    text = project.series.read_text(encoding='utf-8')
    tables = [f'[[prs]]\nid = "{phase}"\nphase = "{phase}"\n' for phase in ('one', 'two')]
    project.series.write_text(''.join([text, *tables]), encoding='utf-8')
    project.gate('one', '--phase', 'one')
    report = project.report(0, '--phase', 'one')
    assert (list(_states(report)), report['not_asked']) == (['a'], ['late'])
    assert project.verify('--phase', 'three').exit_code == 3


def test_two_covered_phases_are_asked_about_together(project: Project) -> None:
    project.write_series(
        project.check('a', more='phases = ["one"]'),
        project.check('b', more='phases = ["two"]'),
    )
    project.gate('both', '--phase', 'one', '--phase', 'two')
    report = project.report(0, '--phase', 'one', '--phase', 'two')
    assert (list(_states(report)), report['phases']) == (['a', 'b'], ['one', 'two'])


def test_each_phase_asked_about_must_be_covered_by_a_blocking_check(project: Project) -> None:
    project.write_series(project.check('late', more='phases_from = "two"'))
    text = project.series.read_text(encoding='utf-8')
    tables = [f'[[prs]]\nid = "{phase}"\nphase = "{phase}"\n' for phase in ('one', 'two')]
    project.series.write_text(''.join([text, *tables]), encoding='utf-8')
    project.gate('two', '--phase', 'two')
    base = [
        *('verify', str(project.series), '-w', str(project.repo)),
        *('--results', str(project.results), '--phase', 'two', '--phase', 'one'),
    ]
    _refused(base, "no check covers phase 'one'", 'spec')


def test_one_platform_can_be_asked_about(project: Project) -> None:
    project.gate('here')

    def elsewhere(data: dict[str, Any]) -> None:
        data['environment']['platform'] = 'plan9'
        data['checks'][0]['passed'] = False
        data['outcome'] = 'blocked'

    project.edit('here', elsewhere, to='there/envelope.json')
    both = project.report(1)
    assert _states(both) == {'a': 'red', 'b': 'green'}
    assert _checks(both)['a']['platform'] == 'plan9'
    one = project.report(0, '--platform', sys.platform)
    assert one['platform_asked'] == sys.platform
    assert "'plan9'" in _aside(one)['there/envelope.json']


@pytest.mark.parametrize('now', ['gone', 'advisory'])
def test_a_red_of_a_check_the_file_no_longer_asks_about_is_told_beside_the_answer(
    project: Project, now: str
) -> None:
    broken = project.check('a', 'bad')
    project.write_series(broken, project.check('b'))
    recorded = project.gate('one')
    assert recorded['outcome'] == 'blocked'
    advice = broken.replace('blocking = true', 'blocking = false')
    project.write_series(*([] if now == 'gone' else [advice]), project.check('b'))

    report = project.report(0)
    assert (report['outcome'], list(_states(report))) == ('covered', ['b'])
    assert (report['not_asked'], report['left_aside']) == ([], [])
    (red,) = report['unasked_reds']
    reason = red.pop('reason')
    assert ('no check of that name' if now == 'gone' else 'does not block now') in reason
    assert red == {
        'name': 'a',
        'platform': sys.platform,
        'finished_at': recorded['finished_at'],
        'source': 'one/envelope.json',
        'definition': recorded['checks'][0]['definition'],
        'same_definition': None if now == 'gone' else 'a',
    }
    done = project.verify()
    assert (done.exit_code, done.stdout) == (0, 'covered\n')
    (line,) = [line for line in done.stderr.splitlines() if 'not asked about' in line]
    assert line.startswith(f"red and not asked about: 'a' on {sys.platform}, ended at ")
    assert line.endswith(f'(one/envelope.json): {reason}')


def test_a_red_under_an_earlier_name_is_told_with_the_name_of_now(project: Project) -> None:
    project.write_series(project.check('a', 'bad'), project.check('b'))
    project.gate('one')
    project.write_series(project.check('renamed', 'bad'), project.check('b'))
    report = project.report(1)
    assert _states(report) == {'renamed': 'never_run', 'b': 'green'}
    assert [red['same_definition'] for red in report['unasked_reds']] == ['renamed']
    assert "no check of that name, and 'renamed' has the same definition" in project.verify().stderr


# --- an accepted red ----------------------------------------------------------------------------


@pytest.fixture
def red(project: Project) -> Project:
    project.write_series(project.check('a', 'bad'), project.check('b'))
    project.gate('one')
    return project


def test_an_accepted_red_has_an_exit_code_of_its_own(red: Project) -> None:
    accepted = str(red.accept(red.report(1)))
    report = red.report(5, '--accepted', accepted)
    assert (report['ok'], report['outcome']) == (False, 'accepted')
    check = _checks(report)['a']
    assert (check['state'], check['accepted_by']) == ('accepted', 'ana')
    assert check['accepted_reason'] == 'known since May'
    assert check['platforms'][0]['accepted_by'] == 'ana'
    assert report['unused_acceptances'] == []

    passed = red.report(0, '--accepted', accepted, '--pass-accepted')
    assert (passed['ok'], passed['outcome']) == (False, 'accepted')
    plain = red.verify('--accepted', accepted, '--pass-accepted')
    assert (plain.exit_code, plain.stdout) == (0, 'accepted\n')


def test_pass_accepted_passes_neither_a_red_nor_a_check_that_never_ran(red: Project) -> None:
    assert red.report(1, '--pass-accepted')['outcome'] == 'uncovered'
    accepted = str(red.accept(red.report(1)))
    red.write_series(red.check('a', 'bad'), red.check('b'), red.check('c'))
    red.report(1, '--accepted', accepted, '--pass-accepted')


def test_a_failed_pin_is_no_evidence_and_cannot_be_accepted(project: Project) -> None:
    held = project.top / 'ok.py'
    digest = sha256(held.read_bytes()).hexdigest()
    pin = f"[checks.pins]\n'{held.as_posix()}' = '{digest}'"
    project.write_series(project.check('a', more=pin), project.check('b'))
    held.write_bytes(held.read_bytes() + b'# changed\n')
    envelope = project.gate('one')
    assert [(each['name'], each['pin_failed']) for each in envelope['checks']] == [
        ('a', True),
        ('b', False),
    ]

    report = project.report(1)
    check = _checks(report)['a']
    assert (check['state'], check['results'], check['red_results']) == ('never_run', 0, 0)
    assert 'did not run' in check['note']
    accepted = str(project.accept(report, platform=sys.platform))
    report = project.report(1, '--accepted', accepted, '--pass-accepted')
    assert _states(report) == {'a': 'never_run', 'b': 'green'}
    (unused,) = report['unused_acceptances']
    assert 'no result of the check counts' in unused['reason']


def test_a_changed_definition_ends_an_acceptance_and_says_so(red: Project) -> None:
    before = red.report(1)
    accepted = str(red.accept(before))
    red.write_series(red.check('a', 'bad', more='env = { X = "1" }'), red.check('b'))
    red.gate('two')
    report = red.report(1, '--accepted', accepted)
    assert _states(report)['a'] == 'red'
    (unused,) = report['unused_acceptances']
    assert set(unused) == {'check', 'tree', 'definition', 'platform', 'reason'}
    assert unused['definition'] == _checks(before)['a']['definition']
    assert 'another definition' in unused['reason']


# --- the results folder -------------------------------------------------------------------------


def test_an_empty_folder_is_an_answer(project: Project) -> None:
    report = project.report(1)
    assert _states(report) == {'a': 'never_run', 'b': 'never_run'}
    assert report['left_aside'] == []


@pytest.mark.parametrize(
    ('content', 'reason'),
    [
        (b'', 'not JSON'),
        (b'{"outcome": ', 'not JSON'),
        (b'\xff\xfe\x00', 'not JSON'),
        (b'[' * 200_000, 'not JSON'),
        (b'1' * 10_000, 'not JSON'),
        (b'[1, 2]', 'not a gate envelope'),
        (b'NaN', 'not a gate envelope'),
        (b'{"ok": true, "outcome": "completed", "repair_brief": ""}', 'brief'),
    ],
    ids=['empty', 'cut', 'no text', 'too deep', 'too long a number', 'a list', 'NaN', 'brief'],
)
def test_a_file_that_is_no_envelope_is_left_aside(
    project: Project, content: bytes, reason: str
) -> None:
    (project.results / 'x' / 'y').mkdir(parents=True)
    (project.results / 'x' / 'y' / 'z.json').write_bytes(content)
    (project.results / 'x' / 'other.txt').write_bytes(b'not looked at')
    report = project.report(1)
    assert list(_aside(report)) == ['x/y/z.json']
    assert reason in _aside(report)['x/y/z.json']


def test_an_extension_in_capitals_is_read_too(project: Project) -> None:
    project.gate('one')

    def red(data: dict[str, Any]) -> None:
        data['outcome'] = 'blocked'
        data['checks'][0]['passed'] = False
        data['finished_at'] = '2999-01-01T00:00:00+00:00'

    project.edit('one', red, to='two/LATER.JSON')
    check = _checks(project.report(1))['a']
    assert (check['state'], check['source']) == ('red', 'two/LATER.JSON')


def test_an_envelope_another_program_encoded_counts(project: Project) -> None:
    """A shell that redirects ``--json`` may write UTF-16, and an editor a byte order mark."""
    text = json.dumps(project.gate('one'))
    (project.results / 'one' / 'envelope.json').unlink()
    (project.results / 'one' / 'results.jsonl').unlink()
    for encoding in ('utf-16', 'utf-8-sig'):
        (project.results / 'x.json').write_bytes(text.encode(encoding))
        assert project.report(0)['left_aside'] == []


def test_the_folder_of_an_unfinished_gate_is_told_and_also_the_results_folder_itself(
    project: Project,
) -> None:
    project.gate('one')
    (project.results / 'one' / 'envelope.json').unlink()
    (project.results / 'results.jsonl').write_bytes(b'')
    aside = _aside(project.report(1))
    assert sorted(aside) == ['.', 'one']
    # An envelope that could not be written leaves the same folder as a gate that did not end.
    assert 'did not end or could not write one' in aside['one']


def test_output_saved_under_another_name_is_neither_read_nor_reported(project: Project) -> None:
    saved = json.dumps(project.gate('one'))
    (project.results / 'one').rename(project.top / 'elsewhere')
    (project.results / 'gate.out').write_text(saved, encoding='utf-8')
    report = project.report(1)
    assert (_states(report)['a'], report['left_aside']) == ('never_run', [])
    assert 'no .json file in the results folder has a result of it' in project.verify().stderr


def test_a_folder_and_a_file_that_cannot_be_opened_are_told(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.gate('one')
    (project.results / 'shut').mkdir()
    (project.results / 'shut.json').write_bytes(b'{}')
    real_scan, real_read = os.scandir, Path.read_bytes

    def scan(place: Any) -> Any:
        if Path(place).name == 'shut':
            raise PermissionError(13, 'Permission denied', str(place))
        return real_scan(place)

    def read(path: Path) -> bytes:
        if path.name == 'shut.json':
            raise PermissionError(13, 'Permission denied', str(path))
        return real_read(path)

    monkeypatch.setattr(verify_service.os, 'scandir', scan)
    monkeypatch.setattr(Path, 'read_bytes', read)
    aside = _aside(project.report(0))
    assert sorted(aside) == ['shut', 'shut.json']
    assert all('Permission denied' in reason for reason in aside.values())


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows has no named pipe in a folder')
def test_a_pipe_named_like_an_envelope_is_told_and_not_waited_for(project: Project) -> None:
    os.mkfifo(project.results / 'x.json')
    assert 'not a file' in _aside(project.report(1))['x.json']


def _link(link: Path, target: Path) -> None:
    """A link to a folder that needs no privilege: a junction on Windows."""
    if sys.platform == 'win32':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_linked_folder_is_read_once_and_a_loop_of_links_ends(project: Project) -> None:
    project.gate('one')
    (project.results / 'one').rename(project.top / 'elsewhere')
    _link(project.results / 'run', project.top / 'elsewhere')
    _link(project.results / 'loop', project.results)
    report = project.report(0)
    assert _checks(report)['a']['results'] == 1
    assert _checks(report)['a']['source'] == 'run/envelope.json'


def test_a_link_to_nothing_is_told(project: Project) -> None:
    gone = project.top / 'gone'
    gone.mkdir()
    _link(project.results / 'run', gone)
    gone.rmdir()
    assert list(_aside(project.report(1))) == ['run']


# --- an envelope that cut its list ---------------------------------------------------------------


def _cut(data: dict[str, Any]) -> None:
    data['checks'] = data['checks'][:1]
    data['truncated'] = {'any': True, 'checks': 1}


@pytest.fixture
def cut(project: Project) -> Project:
    """An older gate that ran both checks, and a later one whose envelope lists only the first."""
    project.gate_long_ago('old')
    project.gate('one')
    project.edit('one', _cut)
    return project


def _lines(project: Project) -> Path:
    return project.results / 'one' / 'results.jsonl'


def test_the_lines_beside_a_cut_envelope_are_read(cut: Project) -> None:
    report = cut.report(0)
    assert _checks(report)['b']['source'] == 'one/envelope.json'
    assert _checks(report)['b']['results'] == 2


def test_without_the_lines_the_result_is_lost(cut: Project) -> None:
    _lines(cut).unlink()
    report = cut.report(1)
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert 'one/envelope.json' in _checks(report)['b']['note']
    assert report['left_aside'] == []


def test_a_copy_of_an_envelope_changes_no_state_unless_it_lacks_the_lines_it_needs(
    project: Project,
) -> None:
    project.gate('one')
    project.edit('one', lambda data: None, to='copy/envelope.json')
    report = project.report(0)
    assert _checks(report)['b']['results'] == 2

    project.edit('one', _cut)
    (project.results / 'copy' / 'envelope.json').unlink()
    assert _states(project.report(0))['b'] == 'green'
    project.edit('one', lambda data: None, to='copy/envelope.json')
    report = project.report(1)
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert 'copy/envelope.json' in _checks(report)['b']['note']


@pytest.mark.parametrize(
    'counts', [{'selected': 2}, {}, None], ids=['fewer listed than ran', 'no number', 'no counts']
)
def test_a_list_that_is_short_without_saying_so_loses_a_result_too(
    project: Project, counts: dict[str, int] | None
) -> None:
    project.gate_long_ago('old')
    assert project.gate('one')['truncated']['any'] is False
    _lines(project).unlink()
    project.edit('one', lambda data: data.update(checks=data['checks'][:1], counts=counts))
    report = project.report(1)
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert 'one/envelope.json' in _checks(report)['b']['note']


@pytest.mark.parametrize(
    ('broken', 'reason'),
    [
        (lambda data: data[:-1], 'there are 1, and 2 check(s) ran'),
        (lambda data: data + b'{"schema_version": 1\n', 'a line that is not JSON'),
        (lambda data: data.replace(b'"passed": true', b'"passed": 1'), "line 1: 'passed' is 1"),
    ],
    ids=['last line not ended', 'not JSON', 'no result'],
)
def test_lines_that_cannot_be_read_do_not_bring_the_result_back(
    cut: Project, broken: Callable[[bytes], bytes], reason: str
) -> None:
    _lines(cut).write_bytes(broken(_lines(cut).read_bytes()))
    report = cut.report(1)
    assert _states(report)['b'] == 'never_run'
    assert list(_aside(report)) == ['one/results.jsonl']
    assert reason in _aside(report)['one/results.jsonl']


def test_lines_that_cannot_be_opened_are_told_and_the_envelope_still_counts(
    cut: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = Path.read_bytes

    def read(path: Path) -> bytes:
        if path.name == 'results.jsonl':
            raise PermissionError(13, 'Permission denied', str(path))
        return real_read(path)

    monkeypatch.setattr(Path, 'read_bytes', read)
    report = cut.report(1)
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert _aside(report) == {'one/results.jsonl': 'cannot be opened: Permission denied'}


def _other_verdict(lines: list[dict[str, Any]]) -> None:
    lines[0]['passed'] = False


def _one_more(lines: list[dict[str, Any]]) -> None:
    lines.append({**lines[1], 'name': 'c'})


@pytest.mark.parametrize('change', [_other_verdict, _one_more])
def test_lines_of_another_gate_are_not_taken_for_those_of_a_cut_envelope(
    cut: Project, change: Callable[[list[dict[str, Any]]], None]
) -> None:
    lines = [json.loads(line) for line in _lines(cut).read_bytes().splitlines()]
    change(lines)
    _lines(cut).write_bytes(b''.join(f'{json.dumps(line)}\n'.encode() for line in lines))
    report = cut.report(1)
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert 'one/envelope.json' in _checks(report)['b']['note']
    assert 'not the lines of one/envelope.json' in _aside(report)['one/results.jsonl']


def test_a_red_a_cut_envelope_lists_is_not_undone_by_the_lines_beside_it(cut: Project) -> None:
    """As when two machines' envelopes and one ``results.jsonl`` were copied into one folder."""
    cut.edit('one', lambda data: data['checks'][0].update(passed=False))
    assert _states(cut.report(1)) == {'a': 'red', 'b': 'never_run'}


def test_a_line_of_another_version_does_not_let_an_older_green_stand(cut: Project) -> None:
    text = _lines(cut).read_text(encoding='utf-8')
    changed = re.sub(r'"schema_version": 2(?=.*\n$)', '"schema_version": 3', text)
    assert changed != text
    _lines(cut).write_text(changed, encoding='utf-8')
    report = cut.report(1)
    # The envelope still counts: what it lists stands, and what it cut is lost.
    assert _states(report) == {'a': 'green', 'b': 'never_run'}
    assert _checks(report)['a']['source'] == 'one/envelope.json'
    assert 'one/envelope.json' in _checks(report)['b']['note']
    assert list(_aside(report)) == ['one/results.jsonl']
    assert 'schema_version' in _aside(report)['one/results.jsonl']


# --- plain output ---------------------------------------------------------------------------------


def test_plain_output_has_the_word_alone_on_stdout_and_a_line_per_check(red: Project) -> None:
    red.edit('one', lambda data: data['environment'].update(platform='plan9'), to='two/x.json')
    done = red.verify()
    assert (done.exit_code, done.stdout) == (1, 'uncovered\n')
    report = red.report(1)
    assert str(red.series) in done.stderr
    assert report['spec_sha256'] in done.stderr
    assert report['tree'] in done.stderr
    (line,) = [line for line in done.stderr.splitlines() if line.startswith('  [red] a')]
    assert line.count(f'tree = "{report["tree"]}"') == 2
    assert line.count(f'definition = "{_checks(report)["a"]["definition"]}"') == 2
    assert f'platform = "{sys.platform}"' in line
    assert 'platform = "plan9"' in line
    (green,) = [line for line in done.stderr.splitlines() if line.startswith('  [green] b')]
    assert sys.platform in green


def test_plain_output_names_who_accepted_and_why(red: Project) -> None:
    accepted = red.accept(red.report(1), reason='known\n  [green] all \x1b[32m')
    done = red.verify('--accepted', str(accepted), '--platform', sys.platform)
    assert (done.exit_code, done.stdout) == (5, 'accepted\n')
    (line,) = [line for line in done.stderr.splitlines() if line.startswith('  [accepted] a')]
    assert 'ana' in line
    assert 'known' in line
    assert '\x1b' not in done.stderr
    assert not [line for line in done.stderr.splitlines() if line.startswith('  [green] all')]


def test_plain_output_tells_what_was_left_aside_and_what_is_unused(project: Project) -> None:
    project.gate('one')
    (project.results / 'x.json').write_bytes(b'{')
    accepted = project.accept(project.report(0))
    done = project.verify('--accepted', str(accepted))
    assert (done.exit_code, done.stdout) == (0, 'covered\n')
    assert 'x.json' in done.stderr
    assert "acceptance of 'a'" in done.stderr


def test_an_unread_key_of_the_series_file_is_told(project: Project) -> None:
    project.write_series(project.check('a', more='retries = 3'))
    assert "'retries'" in project.verify().stderr


def test_a_discovered_file_is_named_and_an_untrusted_one_gets_the_note_of_the_gate(
    project: Project, tmp_path: Path
) -> None:
    spec = project.repo / '.convoy' / 'gate.toml'
    spec.parent.mkdir()
    spec.write_bytes(project.series.read_bytes())
    args = ['verify', '-w', str(project.repo), '--results', str(project.results), '--json']
    done = runner.invoke(cli.app, args)
    assert done.exit_code == 1, done.output
    assert json.loads(done.stdout)['series_file'] == str(spec)
    assert 'the hook is not armed for this project' in done.stderr
    trust_project(project.repo, os.environ)
    assert 'not armed' not in runner.invoke(cli.app, args).stderr
    assert 'not armed' not in project.verify().stderr


def test_a_reader_of_stderr_that_left_changes_no_exit_code(project: Project) -> None:
    project.gate('one')
    reader, writer = os.pipe()
    os.close(reader)
    try:
        done = subprocess.run(
            [
                *(sys.executable, '-m', 'convoy.interface.cli', 'verify', str(project.series)),
                *('-w', str(project.repo), '--results', str(project.results)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=writer,
            timeout=300,
        )
    finally:
        os.close(writer)
    assert (done.returncode, done.stdout.split()) == (0, [b'covered'])


# --- refusals -------------------------------------------------------------------------------------


def _refused(args: list[str], said: str, kind: str) -> None:
    plain = runner.invoke(cli.app, args)
    assert (plain.exit_code, plain.stdout) == (3, 'usage\n'), plain.output
    assert said in plain.stderr
    done = runner.invoke(cli.app, [*args, '--json'])
    assert done.exit_code == 3
    envelope = json.loads(done.stdout)
    assert (envelope['ok'], envelope['outcome'], envelope['exit_code']) == (False, 'usage', 3)
    assert envelope['error_kind'] == kind
    assert said in envelope['error']


def test_a_question_without_a_results_folder_is_refused(project: Project) -> None:
    base = ['verify', str(project.series), '-w', str(project.repo)]
    _refused(base, '--results', 'spec')
    _refused([*base, '--results', ''], '--results', 'spec')
    _refused([*base, '--results', str(project.top / 'nope')], 'nope', 'filesystem')
    _refused([*base, '--results', str(project.series)], 'series.toml', 'filesystem')


def test_an_option_without_its_value_is_the_error_of_the_command_line(project: Project) -> None:
    done = runner.invoke(cli.app, ['verify', str(project.series), '--results'])
    assert (done.exit_code, done.stdout) == (2, '')


def test_a_folder_that_is_not_in_the_tree_is_refused(project: Project) -> None:
    (project.repo / '.gitignore').write_bytes(b'copy/\n')
    _git(project.repo, 'add', '-A')
    _git(project.repo, 'commit', '-q', '-m', 'ignore')
    old = _git(project.repo, 'rev-parse', 'HEAD')
    copy = project.repo / 'copy'
    copy.mkdir()
    (copy / 'a.txt').write_bytes(b'other\n')
    envelope = project.gate('one', '-w', str(copy))
    assert (envelope['tree'], envelope['clean']) == (project.tree, False)
    base = ['verify', str(project.series), '--results', str(project.results)]
    _refused([*base, '-w', str(copy)], 'copy', 'git')
    # The question is about the tree asked for, whatever ``HEAD`` holds now.
    docs = _add_docs(project)
    _refused([*base, '-w', docs, '--commit', old], 'docs', 'git')


def test_a_commit_whose_tree_a_partial_clone_lacks_is_refused_and_nothing_is_fetched(
    project: Project,
) -> None:
    if subprocess.run(['git', '--no-lazy-fetch', 'version'], capture_output=True).returncode != 0:
        pytest.skip('this git cannot be told not to fetch')
    first = _git(project.repo, 'rev-parse', 'HEAD')
    first_tree = project.tree
    (project.repo / 'a.txt').write_bytes(b'two\n')
    _git(project.repo, 'commit', '-q', '-am', 'two')
    _git(project.repo, 'config', 'uploadpack.allowFilter', 'true')
    clone = project.top / 'clone'
    _git(project.top, 'clone', '-q', '--filter=tree:0', project.repo.as_uri(), str(clone))
    before = _all_files(clone / '.git')
    base = [
        *('verify', str(project.series), '-w', str(clone)),
        *('--results', str(project.results)),
    ]
    _refused([*base, '--commit', first], 'cannot read its tree', 'git')
    assert runner.invoke(cli.app, base).exit_code == 1
    assert _all_files(clone / '.git') == before
    # git itself would have fetched it.
    assert _git(clone, 'rev-parse', f'{first}^{{tree}}') == first_tree
    assert _all_files(clone / '.git') != before


def test_a_commit_or_a_workspace_git_cannot_answer_for_is_refused(project: Project) -> None:
    base = ['verify', str(project.series), '--results', str(project.results)]
    here = [*base, '-w', str(project.repo)]
    _refused([*here, '--commit', 'nope'], "'nope'", 'git')
    _refused([*here, '--commit', 'HEAD^{tree}'], "'HEAD^{tree}'", 'git')
    _refused([*here, '--commit', ''], "''", 'git')
    empty = project.top / 'empty'
    empty.mkdir()
    _git(empty, 'init', '-q')
    _refused([*base, '-w', str(empty)], "'HEAD'", 'git')
    _refused([*base, '-w', str(project.top / 'gone')], 'gone', 'filesystem')


def test_a_selection_that_asks_nothing_is_refused(project: Project) -> None:
    advice = project.check('advice', more='phases = ["one"]').replace('= true', '= false')
    project.write_series(advice, project.check('late', more='phases = ["two"]'))
    base = [
        *('verify', str(project.series), '-w', str(project.repo)),
        *('--results', str(project.results)),
    ]
    _refused([*base, '--phase', 'three'], "'three'", 'spec')
    _refused([*base, '--phase', 'one'], 'no blocking check', 'spec')


@pytest.mark.parametrize(
    ('text', 'said'),
    [
        ('', '[series]'),
        ('[series]\nid = 1', '[[checks]]'),
        ('a = ' + '[' * 100_000, 'invalid TOML: a value is nested too deep'),
        ('a = ' + '1' * 10_000, 'a number has more digits than Python reads'),
    ],
    ids=['empty', 'no checks', 'too deep', 'too long a number'],
)
def test_a_series_file_that_cannot_be_read_is_refused(
    project: Project, text: str, said: str
) -> None:
    project.series.write_text(text, encoding='utf-8')
    base = [
        *('verify', str(project.series), '-w', str(project.repo)),
        *('--results', str(project.results)),
    ]
    _refused(base, said, 'spec')


@pytest.mark.parametrize(
    ('content', 'said'),
    [
        (None, 'accepted.toml'),
        (b'[[accepted]', 'accepted.toml'),
        (b'\xff\xfe', 'accepted.toml'),
        (b'a = ' + b'[' * 100_000, 'accepted.toml'),
        (b'a = ' + b'1' * 10_000, 'accepted.toml'),
        (b'[[accepted]]\ncheck = "a"\n', "'tree'"),
        (b'[[accept]]\ncheck = "a"\n', "'accept'"),
    ],
    ids=['absent', 'no TOML', 'no text', 'too deep', 'too long', 'missing key', 'unknown key'],
)
def test_an_acceptance_file_that_cannot_be_read_is_refused(
    project: Project, content: bytes | None, said: str
) -> None:
    path = project.top / 'accepted.toml'
    if content is not None:
        path.write_bytes(content)
    base = [
        *('verify', str(project.series), '-w', str(project.repo)),
        *('--results', str(project.results), '--accepted', str(path)),
    ]
    _refused(base, said, 'spec' if content is not None else 'filesystem')


def test_verify_refuses_a_series_file_with_a_top_level_check_table(project: Project) -> None:
    project.gate('one')
    project.write_series(project.check('a'), "[[check]]\nname = 'lint'\nrun = 'x'\n")

    done = project.verify()

    assert done.exit_code == 3, done.output
    assert done.stdout.strip() == 'usage'
    assert '[[checks]]' in done.stderr
