"""The shipped documents agree with the shipped engine, on the claims that have drifted.

Deliberately narrow, and not a prose linter. It pins the small set of claims the repository
has actually got wrong — the MCP tool count and names, the CLI verb list, and the
`convoy_run` arguments — against the code that provides them, in the shape of
``test_versions_are_locked``.

The class earned a mechanism the third time it recurred. `SKILL.md` stated "there is no
resume" for three releases after `--resume` shipped and documented it 300 lines above; the
server docstring and the serving design both said "two tools" while three were registered;
`marketplace.json` advertised two for three releases; and `convoy clean` appeared zero
times in the manual, which cost two operators a hand-deleted branch that the engine already
deletes. Both earlier fixes for the class were prose — a PR-template line and an AGENTS.md
rule. AGENTS.md already carries the right rule ("if docs and code diverge, code wins"); what
was missing was something that fails.

What it does NOT do: read prose for meaning or check that a claim is well phrased. It asks
only whether each name the code publishes appears where the document promises to list them,
and whether a stated count matches the real one. The one word count is the authoring guide's
budget, which the guide states in its own header.
"""

import asyncio
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import typer

import convoy.interface.cli as cli
from convoy.core import coverage
from convoy.core.spec import _KNOWN_CHECK_KEYS, MAX_TIMEOUT_SECONDS, Check, GateSpec
from convoy.interface.gate_runner import _ENV_STRIP
from convoy.interface.gate_slot import MACHINE_FILE, RUN_ENV, SLOTS_ENV, WAIT_ENV
from convoy.interface.mcp.server import build_server
from convoy.interface.verify_service import Answer, SeriesFile, verify_report

_ROOT = Path(__file__).resolve().parent.parent

# As pytest was started, for the two programs that need the user's own home folder, which no test
# has (conftest): uv keeps its packages there, and git what it trusts.
_HOST_ENV = dict(os.environ)

# The number words a count claim is written with. Any of them followed by "tools" is a
# stated tool count, and exactly one of them is allowed to appear.
_COUNT_WORDS = {1: 'one', 2: 'two', 3: 'three', 4: 'four', 5: 'five', 6: 'six'}


def _text(*parts: str) -> str:
    return (_ROOT.joinpath(*parts)).read_text(encoding='utf-8')


def _mcp_tool_names() -> set[str]:
    return {tool.name for tool in asyncio.run(build_server().list_tools())}


def _mcp_run_parameters() -> set[str]:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    return set(tools['convoy_run'].input_schema['properties'])


def _cli_verbs() -> set[str]:
    """Every verb ``convoy <verb>`` accepts, from the registered typer commands.

    One of a group is written with the group's name before it: ``machine init``.
    """
    groups = {'': cli.app.registered_commands}
    for group in cli.app.registered_groups:
        groups[f'{group.name} '] = group.typer_instance.registered_commands
    return {
        prefix + (command.name or command.callback.__name__).replace('_', '-')
        for prefix, commands in groups.items()
        for command in commands
        if command.callback is not None
    }


# Documents that promise to list every MCP tool: the shipped manual, the serving design,
# the marketplace entry an installer reads, the front page, and the server's own docstring.
_TOOL_LISTING_DOCS = (
    ('skills', 'convoy', 'SKILL.md'),
    ('docs', 'design', '03-serving.md'),
    ('.claude-plugin', 'marketplace.json'),
    ('README.md',),
    ('src', 'convoy', 'interface', 'mcp', 'server.py'),
)

# Documents that promise to list every CLI verb.
_VERB_LISTING_DOCS = (
    ('docs', 'design', '03-serving.md'),
    ('README.md',),
)


def test_the_names_being_pinned_are_actually_discovered() -> None:
    """Non-vacuity guard: every assertion below is empty-set-true if discovery breaks.

    A check that cannot fail is worse than no check, and this whole module is a set
    difference against two registries. If either stops answering — a typer internal moves,
    the MCP SDK renames ``list_tools`` — the assertions all pass while checking nothing.
    """
    assert _cli_verbs() >= {'run', 'validate', 'gate', 'verify', 'clean', 'status', 'init'}
    assert 'machine init' in _cli_verbs()
    assert _mcp_tool_names() == {'convoy_run', 'convoy_gate', 'convoy_init', 'convoy_status'}
    assert {'resume', 'detach'} <= _mcp_run_parameters()


@pytest.mark.parametrize('parts', _TOOL_LISTING_DOCS, ids=lambda parts: parts[-1])
def test_every_registered_mcp_tool_is_named_where_the_tools_are_listed(
    parts: tuple[str, ...],
) -> None:
    """`convoy_status` shipped unadvertised for three releases in exactly this way."""
    body = _text(*parts)
    missing = sorted(name for name in _mcp_tool_names() if name not in body)
    assert not missing, f'{parts[-1]} does not name {missing}'


@pytest.mark.parametrize('parts', _TOOL_LISTING_DOCS, ids=lambda parts: parts[-1])
def test_a_stated_tool_count_matches_the_registered_one(parts: tuple[str, ...]) -> None:
    """ "two tools" survived in two documents while three were registered."""
    body = _text(*parts)
    actual = len(_mcp_tool_names())
    wrong = [
        word
        for count, word in _COUNT_WORDS.items()
        if count != actual and re.search(rf'\b{word} tools\b', body)
    ]
    assert not wrong, f'{parts[-1]} states a tool count of {wrong} but {actual} are registered'


@pytest.mark.parametrize('parts', _VERB_LISTING_DOCS, ids=lambda parts: parts[-1])
def test_every_cli_verb_is_named_where_the_verbs_are_listed(parts: tuple[str, ...]) -> None:
    """`convoy clean` shipped in 0.4.0 and appeared zero times in the manual."""
    body = _text(*parts)
    missing = sorted(verb for verb in _cli_verbs() if f'convoy {verb}' not in body)
    assert not missing, f'{parts[-1]} does not name {missing}'


def test_the_manual_documents_every_convoy_run_argument() -> None:
    """`resume` and `detach` are the arguments a halted run's recovery depends on."""
    body = _text('skills', 'convoy', 'SKILL.md')
    missing = sorted(name for name in _mcp_run_parameters() if f'`{name}`' not in body)
    assert not missing, f'SKILL.md does not document {missing}'


def test_the_manual_names_the_recovery_verb() -> None:
    """The manual is where an operator meets a halt, and `clean` is what it needs then."""
    assert 'convoy clean' in _text('skills', 'convoy', 'SKILL.md')


def test_the_marketplace_entry_is_the_one_the_installer_reads() -> None:
    """The tool-name assertion above reads the whole file; this pins where it must appear."""
    marketplace = json.loads(_text('.claude-plugin', 'marketplace.json'))
    convoy = next(plugin for plugin in marketplace['plugins'] if plugin['name'] == 'convoy')
    missing = sorted(name for name in _mcp_tool_names() if name not in convoy['description'])
    assert not missing, f'the marketplace plugin description does not name {missing}'


# The gate a contributor reproduces is the pipeline railform runs for this repository's frame
# (railform.toml over the python-package preset), not a list in the workflow file: ci.yml only
# calls railform's reusable workflow at a pinned commit. So the expectation is read from the
# effective frame, `railform frame --json`, run at the commit ci.yml pins.
#
# The documents spell the commands the way a contributor types them: no `--frozen` (a CI
# flag) and `uv run pytest` for the test command (pytest's `-q` is in pyproject.toml).

_RAILFORM_REPOSITORY = 'git+https://github.com/grimaldost/railform'


def _railform_pin() -> str:
    """The railform commit ci.yml's `railform` job passes as `railform-sha`.

    Read from the workflow, the file `railform adopt --pin` rewrites, so the pin has no copy
    here that could lag behind it.
    """
    workflow = _text('.github', 'workflows', 'ci.yml')
    match = re.search(r'^\s*railform-sha: ([0-9a-f]{40})\s*$', workflow, re.M)
    assert match is not None, 'ci.yml passes no 40-hex `railform-sha` to the railform job'
    return match.group(1)


def _inside_repository() -> bool:
    """Whether ``_ROOT`` is the root of a git repository.

    ``railform frame`` needs one. A snapshot of the tracked files without ``.git`` (a ``lab run``
    copy) has none, and a copy nested in some other repository answers with that repository's root,
    not ``_ROOT``; both count as no repository.
    """
    try:
        done = subprocess.run(
            ['git', 'rev-parse', '--show-toplevel'],
            cwd=_ROOT,
            env=_HOST_ENV,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=60,
            check=False,
        )
    except OSError:
        return False
    return done.returncode == 0 and Path(done.stdout.strip()).resolve() == _ROOT.resolve()


def _run_railform(*args: str, **env: str) -> str:
    """Run ``railform <args>`` at the pinned commit, through an interpreter launch (never a
    console-script shim), and return its output without the closing verdict line.

    Needs the network the first time a commit is installed, like the CI jobs that do the same.
    """
    if not _inside_repository():
        pytest.skip('not inside a git repository')
    uv = shutil.which('uv')
    assert uv is not None, 'uv is not on PATH'
    done = subprocess.run(
        [
            uv,
            'run',
            '--no-project',
            '--with',
            f'{_RAILFORM_REPOSITORY}@{_railform_pin()}',
            'python',
            '-m',
            'railform',
            *args,
        ],
        cwd=_ROOT,
        env={**_HOST_ENV, **env},
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, f'railform {" ".join(args)} failed:\n{done.stdout}{done.stderr}'
    return '\n'.join(
        line for line in done.stdout.splitlines() if not line.startswith('railform-verdict:')
    )


def test_the_railform_reading_tests_skip_outside_a_git_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot without ``.git`` skips the tests that read ``railform frame``, with its reason."""
    monkeypatch.setattr(sys.modules[__name__], '_ROOT', tmp_path)
    with pytest.raises(pytest.skip.Exception, match='not inside a git repository'):
        _run_railform('frame', '--json')


def test_a_missing_git_executable_skips_the_railform_reading_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_git(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError('git')

    monkeypatch.setattr(subprocess, 'run', _no_git)
    with pytest.raises(pytest.skip.Exception, match='not inside a git repository'):
        _run_railform('frame', '--json')


@functools.cache
def _effective_frame() -> dict:
    return json.loads(_run_railform('frame', '--json'))


def _documented(command: str) -> str:
    """The form a contributor document spells a pipeline command in."""
    spelled = command.replace(' --frozen', '')
    return re.sub(r'\bpython -m pytest( -q)?$', 'pytest', spelled)


def _ci_gate_commands() -> list[str]:
    """Every command the CI pipeline runs for this repository, in its order, as documented.

    Built from the effective frame in the order of railform's python-package pipeline: the
    lock check, the sync, the extra installs, the format check, the lint, the type check and
    the test command. ``test_the_commands_read_from_the_frame_are_the_pipeline_ci_runs`` holds
    this list to the pipeline railform itself writes, so the two cannot part.
    """
    frame = _effective_frame()
    python = frame['python']
    installs = frame['ci']['setup']['extra_installs']
    lint = ' '.join(python['lint_paths'])
    commands = ['uv lock --check', ' '.join(['uv', 'sync', *python['sync_args']])]
    if installs:
        commands.append(' '.join(['uv', 'pip', 'install', *installs]))
    commands += [f'uv run ruff format --check {lint}', f'uv run ruff check {lint}']
    if python['type_check']:
        commands.append(f'uv run ty check {python["type_check"]}')
    commands += [_documented(line) for line in python['test_command'].splitlines() if line.strip()]
    return commands


def test_the_commands_read_from_the_frame_are_the_pipeline_ci_runs(tmp_path: Path) -> None:
    """The list above is a reading of the frame; this holds it to the pipeline itself.

    `railform frame --github-output` writes the `pipeline` output the reusable workflow's
    `checks` job runs line by line. Both are read at the commit ci.yml pins.
    """
    output = tmp_path / 'github-output'
    output.write_text('', encoding='utf-8')
    _run_railform('frame', '--github-output', GITHUB_OUTPUT=str(output))
    text = output.read_text(encoding='utf-8')
    block = re.search(r'^pipeline<<(\S+)\n(.*?)\n\1$', text, re.M | re.S)
    assert block is not None, f'no multi-line `pipeline` output in {text!r}'
    pipeline = block.group(2).splitlines()
    assert [_documented(line) for line in pipeline] == _ci_gate_commands()


def _gate_block(body: str) -> str | None:
    """The document's fenced block that lists the gate, or ``None`` if no block lists it all.

    The block, not the whole document: `uv sync` appears in a setup section too, and a
    document-wide search would read that mention as the gate's first step and call the order
    wrong.
    """
    commands = _ci_gate_commands()
    for block in re.findall(r'^```[^\n]*\n(.*?)^```', body, re.M | re.S):
        if all(command in block for command in commands):
            return block
    return None


# Documents that promise to list the gate a contributor must pass. CONTRIBUTING said "the
# same set CI runs" while listing four of the six.
_GATE_LISTING_DOCS = (('CONTRIBUTING.md',), ('AGENTS.md',))

# Documents whose gate list must also keep the pipeline's order.
_ORDERED_GATE_DOCS = _GATE_LISTING_DOCS


@pytest.mark.parametrize('parts', _GATE_LISTING_DOCS, ids=lambda parts: parts[-1])
def test_the_documented_gate_names_every_command_ci_runs(parts: tuple[str, ...]) -> None:
    """CONTRIBUTING listed four commands and said CI ran "the same set"; CI ran six.

    The missing one was `uv lock --check` — the step whose position the same document
    elsewhere calls load-bearing, and whose absence from a cut is why `uv.lock` recorded
    `convoy-engine 0.1.1` through the whole of `0.2.0`. A contributor working from that list
    runs everything except the one check that cannot repair what it measures.
    """
    body = _text(*parts)
    missing = [command for command in _ci_gate_commands() if command not in body]
    assert _gate_block(body) is not None, (
        f'{parts[-1]} has no fenced block listing every CI step; absent from the file: {missing}'
    )


@pytest.mark.parametrize('parts', _ORDERED_GATE_DOCS, ids=lambda parts: parts[-1])
def test_the_documented_gate_keeps_cis_order(parts: tuple[str, ...]) -> None:
    """`uv lock --check` before `uv sync` is the whole reason it can ever fail.

    Naming every command is not enough on its own: a list carrying `uv sync` first would
    satisfy the check above while documenting the one arrangement in which the lock check is
    guaranteed to pass.
    """
    block = _gate_block(_text(*parts))
    assert block is not None  # the check above owns this failure
    positions = [block.index(command) for command in _ci_gate_commands()]
    assert positions == sorted(positions), (
        f'{parts[-1]} lists the gate commands in a different order than the pipeline runs them'
    )


def test_the_ci_gate_is_not_empty() -> None:
    """Non-vacuity guard: an unread frame would make both checks above pass silently."""
    commands = _ci_gate_commands()
    assert len(commands) >= 4, commands
    assert 'uv lock --check' in commands
    assert commands.index('uv lock --check') < commands.index('uv sync')


# The commit-time lane (.pre-commit-config.yaml) mirrors the fast half of the gate. The
# mirror is the drift risk: CONTRIBUTING once said "the same set CI runs" over four of six
# commands, and a hook lane can rot the same way while looking armed.


def _commit_lane_commands() -> list[str]:
    """Every hook ``entry`` in .pre-commit-config.yaml that runs the project's tooling.

    Read from the config in file order, same line-regex approach as ``_ci_gate_commands``
    and for the same reason. The ``uv `` prefix is the boundary between the gate mirror
    (which must match CI) and the commit-message lane (subject shape, attribution ban —
    checks CI has no seat for).
    """
    config = _text('.pre-commit-config.yaml')
    entries = [match.group(1).strip() for match in re.finditer(r'^\s*entry: (.+)$', config, re.M)]
    return [entry for entry in entries if entry.startswith('uv ')]


def test_every_commit_lane_command_is_a_ci_gate_command() -> None:
    """The hook lane may only run what CI runs; a hook-only command would gate commits on
    something no PR is ever gated on, and a reworded one would drift from the gate silently."""
    unknown = [command for command in _commit_lane_commands() if command not in _ci_gate_commands()]
    assert not unknown, f'.pre-commit-config.yaml runs commands CI does not: {unknown}'


def test_the_commit_lane_keeps_cis_order() -> None:
    """`uv lock --check` before anything that would repair the lock — the pipeline's argument."""
    gate = _ci_gate_commands()
    positions = [gate.index(command) for command in _commit_lane_commands()]
    assert positions == sorted(positions), (
        '.pre-commit-config.yaml runs the gate commands in a different order than the pipeline'
    )


def test_the_commit_lane_is_not_empty() -> None:
    """Non-vacuity guard: an unparsed config would make both checks above pass silently."""
    commands = _commit_lane_commands()
    assert 'uv lock --check' in commands
    assert len(commands) >= 3, commands


def test_the_required_status_check_context_is_a_plain_job_named_gate() -> None:
    """The branch ruleset requires one context, `gate`, and only a plain job reports it.

    A matrix job reports one check per leg (`gate (ubuntu-latest)`), never the bare `gate`
    context; when the gate gained its second operating system the context stopped existing
    and the pull request that made the change sat unmergeable with all eight of its checks
    green. `railform adopt` now writes the `gate` job, after the `railform` job that calls
    the reusable workflow (whose matrix lives inside the called workflow and reports under
    that job's name). What is asserted here is the set of properties the ruleset silently
    depends on — the ruleset lives in repository settings and is invisible from the tree, so
    the next person to reshape this file has no way to know it is watching.
    """
    workflow = _text('.github', 'workflows', 'ci.yml')
    job = re.search(r'^  gate:\n(.*?)(?=^  \S|\Z)', workflow, re.M | re.S)
    assert job is not None, (
        'ci.yml declares no job named `gate`, so the required status check is never reported '
        'and every pull request blocks with its checks green'
    )
    body = job.group(1)
    assert 'strategy:' not in body and 'matrix:' not in body, (
        'the `gate` job is a matrix, so it reports `gate (<leg>)` per leg and never the bare '
        '`gate` context the ruleset requires'
    )
    needs = re.search(r'^    needs: \[?([^\n\]]+)\]?$', body, re.M)
    assert needs is not None and 'railform' in [n.strip() for n in needs.group(1).split(',')], (
        'the `gate` aggregate must depend on the `railform` job, or it reports success without '
        'the pipeline having run'
    )
    assert re.search(r'^    if: always\(\)$', body, re.M), (
        'without `if: always()` a red job leaves the aggregate SKIPPED, and a skipped '
        'required check never fails a pull request — it just never arrives'
    )


# A model id: a family name (`claude-haiku-5-5`, `claude-opus-5-5`) or a numbered id
# (`claude-3-5-sonnet`). `claude-plugin` and `claude -p` are not model ids.
_MODEL_ID = re.compile(r'claude-(?:haiku|sonnet|opus|\d|[a-z]+-\d)')


def test_the_skill_names_no_model_id() -> None:
    """The manual points at the resolution chain; it does not copy the lineup.

    ADR-0010: a model id written in prose goes stale between releases with nothing to say
    so. The skill named a Haiku id in three places after that model became a
    legacy one, which is the drift the ADR describes. The lineup lives in code
    (`DEFAULT_TIER_MODELS`, which raises a `lineup` advisory when a run resolves through it)
    and in the series file (`[governance.tier_models]`), and the skill says where to look.
    """
    found = _MODEL_ID.findall(_text('skills', 'convoy', 'SKILL.md'))
    assert found == [], (
        f'skills/convoy/SKILL.md names model ids {found}; say "an explicit `model`" or use '
        'a tier, and point at the resolution chain instead (ADR-0010)'
    )


# `[governance.budgets]` and `[governance.tools]` are keyed by the governance role
# (implementation / review / fix); "phase" is the `[[prs]].phase` grouping tag. These files
# say so.
_ROLE_TABLE_DOCS = (
    'README.md',
    'docs/design/02-formats.md',
    'docs/authoring-series.md',
    'skills/convoy/SKILL.md',
    '.claude-plugin/plugin.json',
    '.claude-plugin/marketplace.json',
    'docs/design/00-overview.md',
)
_PER_PHASE = re.compile(r'(?i)per[- ]phase')
_ROLE_TABLE_WORDS = re.compile(r'(?i)budget|cap|ceiling|allow-list|tool')


@pytest.mark.parametrize('doc', _ROLE_TABLE_DOCS)
def test_the_role_tables_are_not_called_per_phase(doc: str) -> None:
    """The budget and tool tables are per role; "phase" is the grouping tag, a different thing."""
    offenders = [
        f'{doc}:{number}: {line.strip()}'
        for number, line in enumerate(_text(*doc.split('/')).splitlines(), start=1)
        if _PER_PHASE.search(line) and _ROLE_TABLE_WORDS.search(line)
    ]
    assert offenders == [], (
        'the budget and tool tables are keyed by the governance role (implementation / '
        'review / fix), not by phase; say "per role":\n' + '\n'.join(offenders)
    )


def test_the_convoy_gate_section_names_the_per_check_timeout_key() -> None:
    """An operator who reads ``timed out after`` in a result must find the key that bounds it."""
    body = _text('skills', 'convoy', 'SKILL.md')
    section = body.split('### `convoy_gate`', 1)[1].split('### `convoy_status`', 1)[0]
    assert '[governance] timeout_seconds' in section


def test_the_changelog_states_what_trust_pins_in_a_linked_worktree() -> None:
    flat = ' '.join(_text('CHANGELOG.md').split())
    assert any('linked worktree' in s and 'judge.lock.' in s for s in flat.split('. '))


def test_the_setup_section_names_both_cli_forms_and_the_server_form() -> None:
    """A plugin install puts no ``convoy`` on PATH; Setup must say how to reach the CLI.

    The skill tells its reader to run ``convoy validate`` and ``convoy gate``, and Setup
    used to name only the server's launch form, so sessions found ``uvx --from <cache>``
    by trying.
    """
    body = _text('skills', 'convoy', 'SKILL.md')
    section = body.split('## Setup (first run)', 1)[1].split('\n## ', 1)[0]
    assert 'uv tool install git+https://github.com/grimaldost/convoy' in section
    assert 'uvx --from ${CLAUDE_PLUGIN_ROOT} convoy' in section
    assert 'python -m convoy.interface.mcp' in section


def test_the_skill_says_which_shell_runs_a_check_on_each_platform() -> None:
    """A check runs through ``shell=True``: ``cmd.exe`` on Windows, ``/bin/sh`` elsewhere."""
    body = _text('skills', 'convoy', 'SKILL.md')
    after = body.split('- **Checks** run as shell commands', 1)[1]
    bullet = ' '.join(after.split('\n- **')[0].split())
    assert 'COMSPEC' in bullet
    assert 'cmd.exe' in bullet
    assert '/bin/sh' in bullet
    assert 'interpreter' in bullet
    # sh and env are found when Git's usr/bin is on PATH: the bullet hedges.
    assert 'does not find' not in bullet
    assert "Git's `usr/bin`" in bullet


@pytest.mark.parametrize(
    'parts', [('skills', 'convoy', 'SKILL.md'), ('docs', 'design', '03-serving.md')]
)
def test_the_gate_envelope_docs_name_the_environment_and_the_shell_advisories(
    parts: tuple[str, ...],
) -> None:
    flat = ' '.join(_text(*parts).split())
    assert '`environment`' in flat
    assert '`shell`' in flat


def test_the_convoy_gate_tool_docstring_names_the_environment_and_the_shell_advisories() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    text = tools['convoy_gate'].description or ''
    assert 'environment' in text
    assert 'shell' in text


def test_no_shipped_text_calls_the_envelope_advisories_always_empty() -> None:
    """The slot carries the shell advisories now; the docstring wraps after "currently always"."""
    offenders = [
        f'{path}:{number}: {line.strip()}'
        for path in (
            *Path(_ROOT, 'src').rglob('*.py'),
            Path(_ROOT, 'skills', 'convoy', 'SKILL.md'),
        )
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1)
        if 'currently always' in line
    ]
    assert offenders == []


def test_the_run_tool_docstring_says_per_role_budget() -> None:
    """The budgets are keyed by the governance role, not by phase."""
    server = _text('src', 'convoy', 'interface', 'mcp', 'server.py')
    assert 'per-phase budget' not in server
    assert 'per-role budget' in server


_RUN_RECORD_FIELDS = (
    '`duration_s`',
    '`command`',
    '`output_tail`',
    '`output_truncated`',
    '`output_path`',
    '`log_dir`',
    '`started_at`',
    '`finished_at`',
    '`head`',
    '`tree`',
    '`path_in_tree`',
    '`clean`',
    '`left_out`',
    '`definition`',
)


@pytest.mark.parametrize(
    'parts', [('skills', 'convoy', 'SKILL.md'), ('docs', 'design', '03-serving.md')]
)
def test_the_gate_envelope_docs_name_the_run_record_fields(parts: tuple[str, ...]) -> None:
    flat = ' '.join(_text(*parts).split())
    for field in _RUN_RECORD_FIELDS:
        assert field in flat, field
    # head names the commit the work stands on; a gate usually judges uncommitted work.
    assert 'not a claim that the working tree was clean' in flat


def test_the_convoy_gate_tool_docstring_names_the_run_record_fields() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    text = ' '.join((tools['convoy_gate'].description or '').split())
    for field in _RUN_RECORD_FIELDS:
        assert field.strip('`') in text, field
    assert 'not a claim that the working tree was clean' in text


@pytest.mark.parametrize(
    'parts',
    [
        ('skills', 'convoy', 'SKILL.md'),
        ('docs', 'design', '01-gate.md'),
        ('docs', 'design', '02-formats.md'),
        ('docs', 'design', '03-serving.md'),
        ('src', 'convoy', 'interface', 'mcp', 'server.py'),
    ],
)
def test_the_gate_docs_name_the_field_that_tells_a_failed_pin(parts: tuple[str, ...]) -> None:
    assert 'pin_failed' in _text(*parts)


def test_the_formats_document_says_how_files_are_pinned_and_what_a_pin_is_worth() -> None:
    flat = ' '.join(_text('docs', 'design', '02-formats.md').split())
    assert '## Pinned files' in flat
    section = flat.split('## Pinned files', 1)[1].split(' ## ', 1)[0]
    for said in (
        '`pins`',
        '${CONVOY_*}',
        'as they are on disk',
        'belongs outside the workspace',
        # Git converts wherever it checks out, a folder outside the workspace included.
        'in any checkout, that of a held-out folder included',
        '`-text`',
        '`.gitattributes`',
        # Git does not rewrite a file it holds for unchanged when only its attributes changed.
        'delete such files, check them out again, and only then take the digests',
        'no checkout',
        'convoy gate --trust` again',
        'out of reach, or trusted by hash where the hash is enforced',
        'and not in `convoy gate`',
        'A change after that is not seen',
        '`independent_red`',
        'stays a refusal of the whole gate',
        'to put that file back as it was',
        "A run's telemetry does not carry `pin_failed`",
        "shown a pinned file's path and both digests",
        'can confirm the guess',
        'when one of those its gate selected has pins',
        'before any check runs, so a file that an earlier check of the gate writes is reported',
        'does not look at pins',
    ):
        assert said in section, said
    for wider in ('neither the conversion', 'give no content'):
        assert wider not in section, wider


def test_the_texts_on_validate_say_which_pinned_files_it_looks_at() -> None:
    """Silence of ``validate`` is no word on a pinned file inside the workspace."""
    skill = ' '.join(_text('skills', 'convoy', 'SKILL.md').split())
    assert 'pins a file outside the workspace that changed' in skill
    assert "a run's pre-flight does not look, its gate does" in skill
    assert 'then delete them and check them out again before you take the digest' in skill
    told = ' '.join((cli.validate.__doc__ or '').split())
    assert 'a pinned file outside the workspace that is not as pinned for a check' in told
    record = ' '.join(_text('docs', 'adr', '0014-held-out-files-are-pinned-per-check.md').split())
    assert 'It looks before any check runs' in record
    assert 'deleted and checked out again before the digest is taken' in record
    assert 'gives no content' not in record


def test_the_formats_document_and_the_skill_say_the_longest_limit() -> None:
    flat = ' '.join(_text('docs', 'design', '02-formats.md').split())
    assert f'above 0 and at most {MAX_TIMEOUT_SECONDS} (30 days' in flat
    skill = ' '.join(_text('skills', 'convoy', 'SKILL.md').split())
    assert f'**`timeout_seconds`** (at most {MAX_TIMEOUT_SECONDS}, on a check too)' in skill


def test_the_texts_say_which_faults_a_gate_runs_through() -> None:
    queue = ' '.join(_text('docs', 'design', '02-formats.md').split())
    assert 'fails on the name of a file of the queue' in queue
    assert 'one passing error there ends its wait' in queue
    # A project's own gate is refused without that folder; the slot is not what it needs it for.
    assert 'is such a fault only for a gate that needs it for nothing else' in queue
    kill = ' '.join(_text('docs', 'design', '01-gate.md').split())
    assert "cannot start, the check's own process is ended directly and what it had started" in kill
    assert 'when it starts and fails, that process may live on too' in kill


def test_the_command_the_formats_document_gives_for_a_digest_prints_it(tmp_path: Path) -> None:
    section = _text('docs', 'design', '02-formats.md').split('## Pinned files', 1)[1]
    given = re.search(r'python -c "([^"]+)" <file>', section)
    assert given, 'the section gives no command'
    file = tmp_path / 'helper.py'
    file.write_bytes(b'VALUE = 1\r\n')
    command = [sys.executable, '-c', given[1], str(file)]
    printed = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    assert printed.strip() == hashlib.sha256(b'VALUE = 1\r\n').hexdigest()


def test_the_recipe_sends_a_brief_that_is_the_operators_to_the_operator() -> None:
    residual = _text('docs', 'recipes', 'workflow-gate.md').split('## A residual red', 1)[1]
    flat = ' '.join(residual.split('\n## ', 1)[0].split())
    assert '`Nothing here is for the implementer to repair`' in flat
    assert 'goes to the operator' in flat


@pytest.mark.parametrize(
    'parts', [('docs', 'design', '02-formats.md'), ('skills', 'convoy', 'SKILL.md')]
)
def test_the_docs_say_that_a_failed_pin_leaves_the_repair_hint_out(parts: tuple[str, ...]) -> None:
    assert 'runs and fails (a failed pin leaves it out)' in ' '.join(_text(*parts).split())


def test_the_formats_document_says_what_each_result_field_means_for_a_check_not_run() -> None:
    """The lines are read back later, where a null or a false must not pass for a result."""
    flat = _text('docs', 'design', '02-formats.md')
    record = flat.split('## The record of a gate', 1)[1].split('\n## ', 1)[0]
    for row in (
        '| `passed` | `false` |',
        '| `pin_failed` | `true` |',
        '| `exit_code` | `null` |',
        '| `timed_out` | `false` |',
        '| `duration_s` | `null` |',
        '| `output_tail` | `""` |',
        '| `output_truncated` | `false` |',
        '| `output_path` | `null` |',
    ):
        assert row in record, row


@pytest.mark.parametrize('where', ['skill', 'serving design', 'tool description'])
def test_a_long_gate_is_sent_to_a_background_shell(where: str) -> None:
    """A client may drop a long call, and ``convoy_gate`` has no ``detach`` to answer that."""
    flat = _long_gate_text(where)
    assert '30 minutes' in flat
    assert 'convoy gate --log-dir <dir>' in flat
    assert 'results.jsonl' in flat


def _long_gate_text(where: str) -> str:
    """What *where* says of ``convoy_gate``, on one line."""
    if where == 'tool description':
        tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
        text = tools['convoy_gate'].description or ''
    elif where == 'skill':
        body = _text('skills', 'convoy', 'SKILL.md')
        text = body.split('### `convoy_gate`', 1)[1].split('### `convoy_status`', 1)[0]
    else:
        text = _text('docs', 'design', '03-serving.md')
    return ' '.join(text.split())


@pytest.mark.parametrize(
    ('where', 'sentence'),
    [
        ('tool description', 'Pass ``log_dir`` to a call that may be dropped or is ``brief``'),
        ('skill', 'pass `log_dir` to a call that may be dropped or is `brief`'),
        ('serving design', 'learns only from a full answer, never from a brief one'),
    ],
)
def test_a_caller_that_wants_the_record_is_told_to_name_the_folder(
    where: str, sentence: str
) -> None:
    """The brief answer names neither the folder nor a record advisory."""
    assert sentence in _long_gate_text(where)


def test_the_brief_and_log_dir_arguments_say_the_brief_answer_names_no_folder() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    properties = tools['convoy_gate'].input_schema['properties']
    assert 'pass log_dir with brief to keep the record' in properties['brief']['description']
    for left_out in ('waited_s', 'slot advisory'):
        assert left_out in properties['brief']['description']
    assert 'the brief one does not' in properties['log_dir']['description']


def _gate_descriptions() -> dict[str, str]:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    pages = {
        'README': _text('README.md').split('**`convoy_gate(', 1)[1].split('\n- **`', 1)[0],
        'skill': _text('skills', 'convoy', 'SKILL.md'),
        'serving design': _text('docs', 'design', '03-serving.md'),
        'formats': _text('docs', 'design', '02-formats.md'),
        'tool description': tools['convoy_gate'].description or '',
    }
    return {name: ' '.join(text.split()) for name, text in pages.items()}


def test_every_description_of_the_gate_says_that_it_may_wait() -> None:
    for name, text in _gate_descriptions().items():
        for word in ('waited_s', 'timeout_seconds', 'another gate'):
            assert word in text, f'{name}: {word}'


def test_the_tool_and_the_readme_say_that_the_wait_has_no_limit_and_what_sets_one() -> None:
    descriptions = _gate_descriptions()
    for name in ('README', 'tool description'):
        assert 'without a limit unless' in descriptions[name], name
        assert 'wait_seconds' in descriptions[name], name


def test_the_formats_document_has_the_settings_of_the_machine() -> None:
    text = _gate_descriptions()['formats']
    names = (SLOTS_ENV, WAIT_ENV, RUN_ENV, MACHINE_FILE, '[gate] slots', '[gate] wait_seconds')
    assert [name for name in names if name not in text] == []


def test_no_page_says_that_a_gate_takes_no_lock_or_that_a_check_has_no_limit_of_its_own() -> None:
    pages = [_ROOT / 'README.md', _ROOT / 'skills' / 'convoy' / 'SKILL.md']
    pages += [*(_ROOT / 'docs' / 'design').glob('*.md'), *(_ROOT / 'docs' / 'recipes').glob('*.md')]
    unreleased = _text('CHANGELOG.md').split('## [Unreleased]', 1)[1].split('\n## [', 1)[0]
    texts = {page.name: page.read_text(encoding='utf-8') for page in pages}
    texts['CHANGELOG.md, unreleased'] = unreleased
    false_now = (
        'no branch and takes no lock',
        'no git mutation, no lock',
        'no branch, no lock',
        'has no limit of its own',
        'sets the limit for all',
        'sets it for all',
        'checks x `timeout_seconds`',
        'queue never decides a verdict',
        '**It never decides a verdict',
        "or of a check's limit",
    )
    offenders = [
        f'{name}: {claim}'
        for name, text in texts.items()
        for claim in false_now
        if claim in ' '.join(text.split())
    ]
    assert offenders == []


def test_no_skill_text_puts_a_dollar_sign_before_a_digit() -> None:
    """A host may read ``$`` before a digit in skill text as an argument placeholder."""
    pages = sorted((_ROOT / 'skills').rglob('*.md'))
    assert pages
    offenders = [
        f'{page.relative_to(_ROOT).as_posix()}:{number}: {line.strip()}'
        for page in pages
        for number, line in enumerate(page.read_text(encoding='utf-8').splitlines(), start=1)
        if re.search(r'\$\d', line)
    ]
    assert offenders == [], 'write amounts as `0.04 USD`:\n' + '\n'.join(offenders)


def _shipped_text() -> list[Path]:
    """The text a reader is served today: source, skill, README and the current documents."""
    return [
        *Path(_ROOT, 'src').rglob('*.py'),
        *Path(_ROOT, 'skills').rglob('*.md'),
        Path(_ROOT, 'README.md'),
        *Path(_ROOT, 'docs', 'design').glob('*.md'),
        *Path(_ROOT, 'docs', 'recipes').glob('*.md'),
    ]


def test_no_shipped_text_spells_the_environment_without_a_key_it_has() -> None:
    short = [
        str(path)
        for path in _shipped_text()
        if re.search(
            r'{shell, bash, lang(, lc_all, lc_ctype)?}',
            ' '.join(path.read_text(encoding='utf-8').split()),
        )
    ]
    assert short == []


@pytest.mark.parametrize(
    'parts',
    [
        ('skills', 'convoy', 'SKILL.md'),
        ('docs', 'design', '03-serving.md'),
        ('src', 'convoy', 'interface', 'mcp', 'server.py'),
    ],
)
def test_the_gate_envelope_docs_name_the_locale_and_the_env_names(parts: tuple[str, ...]) -> None:
    flat = ' '.join(_text(*parts).split())
    assert 'env_names' in flat
    assert '{shell, bash, lang, lc_all, lc_ctype, platform}' in flat


# The rules of ``[env]`` and ``env``, each as the formats document words it.
_ENV_RULES = (
    'the later one winning',
    'The table sets and never removes',
    '`""` sets an empty variable',
    'accepted with one value and refused with two',
    'is refused, since nothing expands it there',
    'except that `;`',
    'never a name that `[env]` sets',
    'has `CONVOY_ORACLES` filled in',
    'need the same `${CONVOY_*}` variables',
    'sorted by code point',
    'Do not keep a secret in the file',
    "The hook's log has them",
    'the records of `convoy run` hold no `env_names`',
    'judged by the `PATH` each check runs with',
    'over 131072 bytes',
    '`env -u NAME command`',
    '`set "NAME=" && command`',
    '`export PATH="/opt/tools/bin:$PATH" && command`',
    '`set "PATH=C:\\tools;%PATH%" && command`',
)


def test_the_formats_document_holds_the_rules_of_env_as_sentences() -> None:
    flat = ' '.join(_text('docs', 'design', '02-formats.md').split())
    assert '## The environment of the checks' in flat
    section = flat.split('## The environment of the checks', 1)[1].split(' ## ', 1)[0]
    for rule in _ENV_RULES:
        assert rule in section, rule
    assert 'An `env` written inside `[series]` gets one' in flat


@pytest.mark.parametrize(
    'parts', [('docs', 'design', '02-formats.md'), ('skills', 'convoy', 'SKILL.md')]
)
def test_the_tables_of_the_series_file_name_env_and_every_key_of_a_check(
    parts: tuple[str, ...],
) -> None:
    """Holds each table to the loader: a key it reads and a table does not list is a red."""
    rows = {}
    for line in _text(*parts).splitlines():
        cells = [cell.strip() for cell in line.split('|')]
        if line.startswith('| `['):
            rows[cells[1]] = cells[2]
    fields = re.sub(r'\([^)]*\)', '', rows['`[[checks]]`'])

    assert set(re.findall(r'`(\w+)`', fields)) == _KNOWN_CHECK_KEYS
    assert '`[env]`' in rows


def test_the_skill_names_every_variable_convoy_takes_out_of_a_check_s_environment() -> None:
    body = _text('skills', 'convoy', 'SKILL.md')
    for name in sorted(_ENV_STRIP):
        assert f'`{name}`' in body, name


def test_no_shipped_text_says_that_no_field_records_the_state_of_the_tree() -> None:
    """``clean`` records it now."""
    stale = [
        str(path)
        for path in _shipped_text()
        if "no field records the tree's state" in ' '.join(path.read_text(encoding='utf-8').split())
    ]
    assert stale == []


def _verify_section() -> str:
    flat = ' '.join(_text('docs', 'design', '02-formats.md').split())
    return flat.split('## Which checks a tree has passed', 1)[1].split(' ## ', 1)[0]


def _report_with_every_part() -> dict[str, Any]:
    """A report as ``verify`` prints it, with something in each of its lists."""
    tree, on = 'a' * 40, 'linux'
    asked, other = Check(name='a', run='a', blocking=True), Check(name='b', run='b', blocking=True)
    recorded = {
        **{'outcome': 'blocked', 'series_id': 's', 'tree': tree, 'path_in_tree': '', 'clean': True},
        **{'finished_at': '2026-12-25T10:00:00+00:00', 'environment': {'platform': on}},
        **{'left_out': [], 'truncated': {'any': False}, 'counts': {'selected': 2}},
        'checks': [
            {
                **{'name': check.name, 'definition': coverage.definition(check)},
                **{'passed': False, 'blocking': True, 'duration_s': 1.0},
            }
            for check in (asked, other)
        ],
    }
    question = coverage.Question(series_id='s', tree=tree)
    gates = [coverage.read_envelope(recorded, 'one/envelope.json', question)]
    unused = coverage.Acceptance('a', tree, 'another', on, by='ana', reason='known')
    answer = Answer(
        series=SeriesFile(Path('s.toml'), '0' * 64, GateSpec('s', (asked, other), 60)),
        commit='b' * 40,
        tree=tree,
        phases=(),
        platform=None,
        not_asked=('b',),
        unasked_reds=coverage.unasked_reds((asked, other), (asked,), gates),
        left_aside=(coverage.LeftAside('x.json', 'not JSON'),),
        coverage=coverage.cover((asked,), gates, tree, (unused,)),
    )
    return verify_report(answer)


def test_the_formats_document_lists_every_key_of_the_verify_report() -> None:
    section = _verify_section()
    report = _report_with_every_part()
    for key in (*report, *report['checks'][0], *report['checks'][0]['platforms'][0]):
        assert f'`{key}`' in section, key
    for part in ('unasked_reds', 'left_aside', 'unused_acceptances'):
        keys = ', '.join(report[part][0])
        assert f'`{part}`, each `{{{keys}}}`' in section, part
    for word in ('covered', 'uncovered', 'accepted', 'usage'):
        assert re.search(rf'\| `[0135]` \| `{word}` \|', section), word
    assert 'exits with 2 and prints no word' in section


def test_the_formats_document_says_that_pins_are_in_a_definition() -> None:
    flat = ' '.join(_text('docs', 'design', '02-formats.md').split())
    covers = flat.split('- **`definition`** covers', 1)[1].split('. ', 1)[0]
    for said in ('`run`', '`independent`', '`asset`', '`pins`', 'names'):
        assert said in covers, said
    assert '`pins`' in _verify_section().split('What it does not notice', 1)[1]


def test_the_formats_document_says_what_verify_does_not_notice() -> None:
    unnoticed = _verify_section().split('What it does not notice', 1)[1]
    for said in ('environment', 'ignored file', 'submodule', 'version of convoy', '`asset`'):
        assert said in unnoticed, said
    for said in ('timeout_seconds', 'the commit', 'the history', 'a remote', 'version of a tool'):
        assert said in unnoticed, said
    for said in ("each machine's own clock", '`--platform NAME` asks for it', 'cut from the list'):
        assert said in unnoticed, said
    assert '${CONVOY_*}' in unnoticed
    assert 'assume unchanged' not in unnoticed


def test_the_formats_document_says_what_verify_tells_and_does_not_count() -> None:
    section = _verify_section()
    assert 'an envelope that was left aside because it contradicts itself' in section
    assert 'when it is the red of a command that did not run' in section
    # Where the held-out folder of a copy of the series file comes from.
    assert 'its path in `$CONVOY_GATE_SPEC`' in section


def test_the_formats_document_says_which_state_a_lost_result_gives() -> None:
    table = _verify_section().split('**The state of a check**', 1)[1].split('**Exit codes**', 1)[0]
    rows = dict(re.findall(r'\| `(\w+)` \| ([^|]+) \|', table))
    assert 'an accepted one while the result of another platform is lost' in rows['red']
    assert 'no result is lost' in rows['accepted']
    assert 'a result is lost and no other platform is red' in rows['never_run']


def _verify_in_short(where: str) -> str:
    if where == 'help text':
        text = cli.verify.__doc__ or ''
    elif where == 'skill':
        text = _text('skills', 'convoy', 'SKILL.md').split('**Which checks a tree has passed.**')[1]
        text = text.split('\n\n')[0]
    elif where == 'decision record':
        text = _text('docs', 'adr', '0015-verify-answers-for-a-tree.md')
    else:
        (text,) = [
            line
            for line in _text(*where.split('/')).splitlines()
            if line.startswith('| `convoy verify ')
        ]
    return ' '.join(text.split())


@pytest.mark.parametrize(
    'where',
    ['help text', 'skill', 'decision record', 'README.md', 'docs/design/03-serving.md'],
)
def test_the_short_texts_on_verify_do_not_deny_what_the_formats_document_says(where: str) -> None:
    text = _verify_in_short(where)
    # A red whose command did not run hides no green, and more can change than is compared.
    assert 'failed pin' in text
    assert re.search('timeout|time limit', text)
    assert 'formats' in text
    for wider in ('defined as it was', 'start to end', 'Runs nothing and'):
        assert wider not in text, wider


@pytest.mark.parametrize(
    'where',
    ['formats document', 'help text', 'skill', 'decision record', 'docs/design/03-serving.md'],
)
def test_whoever_merges_is_told_that_the_series_file_is_an_input_too(where: str) -> None:
    """Omitted, it is the file of the branch that is judged, which can leave a check out."""
    if where == 'formats document':
        text = _verify_section().split('**Coverage, not authorship.**', 1)[1]
    else:
        text = _verify_in_short(where)
    assert 'spec_sha256' in text
    assert 'SERIES' in text or 'series file asks the question' in text
    assert 'implementer cannot write' in text


@pytest.mark.parametrize('where', ['skill', 'docs/design/03-serving.md', 'tool docstring'])
def test_the_gate_docs_say_what_a_definition_is_a_digest_of(where: str) -> None:
    if where == 'tool docstring':
        tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
        text = tools['convoy_gate'].description or ''
    elif where == 'skill':
        text = _text('skills', 'convoy', 'SKILL.md')
    else:
        text = _text(*where.split('/'))
    flat = ' '.join(text.replace('`', '').split())
    assert 'a digest of its run, independent, asset, pins and environment names' in flat


@pytest.mark.parametrize('where', ['formats document', 'skill', 'help text'])
def test_verify_is_described_as_coverage_and_not_authorship(where: str) -> None:
    if where == 'help text':
        text = cli.verify.__doc__ or ''
    elif where == 'skill':
        text = _text('skills', 'convoy', 'SKILL.md').split('**Which checks a tree has passed.**')[1]
        text = text.split('\n\n')[0]
    else:
        text = _verify_section().lower()
    flat = ' '.join(text.split())
    assert 'coverage' in flat
    assert 'not authorship' in flat
    assert 'any program of the same user can write such a file' in flat.lower()
    assert 'acceptance file' in flat


def test_the_guardrail_on_subprocesses_names_every_module_that_starts_one() -> None:
    rule = _text('docs', 'GUARDRAILS.md').split('### Every subprocess is hermetic', 1)[1]
    enforced = rule.split('\n### ', 1)[0].split('*Enforced by:*', 1)[1]
    source = _ROOT / 'src' / 'convoy'
    launching = {
        path.relative_to(source).as_posix()
        for path in source.rglob('*.py')
        if re.search(r'subprocess\.(run|Popen)\(', path.read_text(encoding='utf-8'))
    }
    assert 'interface/proc.py' in launching
    assert {name for name in launching if f'`{name}`' not in enforced} == set()


def test_the_manual_marks_as_required_what_the_tools_require() -> None:
    """A model that reads ``series_file (required)`` under ``convoy_gate`` always passes it,
    and so never meets the question of whether the project's own spec is trusted."""
    body = _text('skills', 'convoy', 'SKILL.md')
    arguments = body.split('\n## Arguments', 1)[1].split('\n## ', 1)[0]
    for tool in asyncio.run(build_server().list_tools()):
        section = arguments.split(f'### `{tool.name}`', 1)[1].split('\n### ', 1)[0]
        marked = set(re.findall(r'^- `(\w+)` \(required\)', section, re.MULTILINE))
        assert marked == set(tool.input_schema.get('required', [])), tool.name


def test_the_authoring_guide_stays_within_its_word_budget() -> None:
    text = _text('docs', 'authoring-series.md')
    stated = re.search(r'Word budget: ([\d,]+) words', text)
    assert stated, 'the guide no longer states its budget in its header'
    budget = int(stated[1].replace(',', ''))
    words = len(text.split())  # what `wc -w` counts
    assert words <= budget, f'{words} words, budget {budget}: fold or retire something'


def test_the_authoring_guide_says_how_to_prove_an_independent_check() -> None:
    paragraphs = _text('docs', 'authoring-series.md').split('\n\n')
    (found,) = [p for p in paragraphs if p.startswith('**Judge before defendant.**')]
    flat = ' '.join(found.split())
    for rule in (
        'Write the independent checks before dispatching any implementer',
        'takes one name and refuses an existing file, in which you declare the check by hand',
        'on the base, where each is red or is named as an invariant',
        '`pin_failed` true did not run, and proves nothing ("Pinned files"',
        'written another way, where each is green',
        'accepts the literal or the value the repository declares',
        'Prefer behaviour to wording',
        'bytes matter with `write_bytes`',
    ):
        assert rule in flat, rule
    # The recipe sends its reader there before the first dispatch.
    step = _text('docs', 'recipes', 'workflow-gate.md').split('## Step 1')[1].split('\n## ')[0]
    assert '../authoring-series.md' in step
    assert 'Judge before defendant' in step
    # The other section is about how often to gate, and says nothing of these checks.
    assert 'Gate granularity' not in step


@pytest.mark.parametrize(
    ('parts', 'sentence'),
    [
        (('docs', 'design', '02-formats.md'), 'a spec error and no `dag` problem'),
        (('docs', 'design', '02-formats.md'), 'known when another check lists it'),
        (
            ('docs', 'design', '02-formats.md'),
            'the gate then forgets the phase of the PR left out, unless a check lists it or '
            'another check keeps `phases_from`',
        ),
        (
            ('docs', 'recipes', 'workflow-gate.md'),
            'each tag must be covered by a blocking check, scoped to it or unscoped',
        ),
        (
            ('skills', 'convoy', 'SKILL.md'),
            'each must be covered by a blocking check, scoped to it or unscoped',
        ),
        (
            ('docs', 'design', '02-formats.md'),
            'split at commas, ends at `]` and is read without the spaces around a tag',
        ),
        (
            ('skills', 'convoy', 'SKILL.md'),
            'with `phases_from` one for `[[prs]]` phases that differ only in case or end spaces',
        ),
        (('docs', 'backlog.md'), 'bring with it the refusal of a tag no `[[prs]]` declares'),
        (('CHANGELOG.md',), 'Each phase asked for must be covered by a blocking check'),
    ],
    ids=lambda value: value[-1] if isinstance(value, tuple) else None,
)
def test_the_texts_say_how_phases_and_the_graph_are_judged(
    parts: tuple[str, ...], sentence: str
) -> None:
    assert sentence in ' '.join(_text(*parts).split())


@pytest.mark.parametrize('command', ['gate', 'verify'])
def test_the_help_of_phase_says_each_tag_is_judged(command: str) -> None:
    [phase] = [
        option
        for option in typer.main.get_command(cli.app).commands[command].params
        if option.name == 'phase'
    ]
    assert 'a tag no blocking check covers is refused' in phase.help


def test_no_option_of_the_command_line_loses_its_help() -> None:
    """``Annotated[...] | None`` hides from typer what the option says of itself."""
    commands = typer.main.get_command(cli.app).commands
    silent = [
        f'{name} {option.name}'
        for name, command in commands.items()
        for option in command.params
        if option.param_type_name == 'option' and not option.hidden and not option.help
    ]
    assert silent == []


def test_the_phases_argument_says_each_tag_is_judged() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    described = tools['convoy_gate'].input_schema['properties']['phases']['description']
    assert 'a tag no blocking check covers is refused' in described


def test_the_texts_of_validate_say_when_the_values_of_prs_are_read() -> None:
    command = typer.main.get_command(cli.app).commands['validate']
    for text in (command.help, cli._validate_gate_only_or_exit.__doc__):
        flat = ' '.join((text or '').split())
        assert 'reads the values of ``[[prs]]`` only for ``phases_from`` and for a gate' in flat


def test_the_skill_counts_no_firing_with_nothing_left_as_let_through() -> None:
    flat = ' '.join(_text('skills', 'convoy', 'SKILL.md').split())
    assert 'count those lines, leaving out the ones with `nothing_left`' in flat
