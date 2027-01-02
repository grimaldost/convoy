"""Tests for the series spec: parsing, the validation rules, and round-trip."""

import json
import os
import re
import tomllib
import traceback
from collections.abc import Callable

import pytest
import tomli_w
from hypothesis import example, given, settings
from hypothesis import strategies as st

from convoy.core import spec as spec_module
from convoy.core.dag import order
from convoy.core.gate import checks_for
from convoy.core.preflight import check_phases
from convoy.core.spec import (
    DEFAULT_GATE_TIMEOUT_SECONDS,
    EFFORT_LEVELS,
    PERMISSION_MODES,
    PR,
    Branches,
    Budgets,
    Check,
    GateSpec,
    Governance,
    Paths,
    Review,
    Series,
    SpecError,
    Tools,
    dump_gate_spec,
    dump_series,
    load_gate_spec,
    load_series,
)

# A complete, valid spec. Mirrors the worked example in docs/design/02-formats.md,
# except the independent check is non-blocking (a blocking independent check would need an
# out-of-tree ``asset``, which fail-closed isolation guards at gate time — see fs_probe).
VALID_TOML = """
[series]
id = "add-comparison-ops"
version = "1"

[branches]
base = "convoy/base"
integration = "convoy/integration"

[paths]
prompts = "/abs/assets/prompts"
outputs = "/abs/assets/outputs"

[governance]
model = "claude-sonnet-5-5"
effort = "medium"
permission_mode = "default"
timeout_seconds = 1800

[governance.budgets]
implementation = 2.50
review = 0.75
fix = 1.00

[governance.tools]
implementation = ["Read", "Edit", "Write", "Bash"]
review = ["Read", "Grep", "Glob"]
fix = ["Read", "Edit", "Write", "Bash"]

[review]
blocking = true
max_fix_attempts = 2

[[checks]]
name = "suite"
run = "python -m pytest -q"
blocking = true
independent = false

[[checks]]
name = "type-contract"
run = "python /abs/assets/oracles/type_probe.py"
blocking = false
independent = true

[[prs]]
id = "pr-1-lexer"
branch = "convoy/pr-1"
prompt = "01-lexer.md"
phase = "core"
depends_on = []

[[prs]]
id = "pr-2-parser"
branch = "convoy/pr-2"
prompt = "02-parser.md"
phase = "core"
depends_on = ["pr-1-lexer"]
"""


def test_an_unknown_key_under_governance_is_rejected() -> None:
    """A key the engine does not read must fail loudly, not be dropped.

    ``tier_models`` is the worked example of why. Authored against a convoy that
    reads it, a series carrying one would have loaded on an older build, had the key
    silently ignored, and resolved every PR through the built-in floor instead -- a
    run that looks correct and whose telemetry agrees with it. That key is read now,
    so the guard is exercised here with a shape convoy does not have yet, which is
    exactly the point: the failure is always the key nobody thought to forbid.
    ADR-0005 refuses an unknown per-PR governance key for the same reason.
    """
    text = VALID_TOML.replace(
        'effort = "medium"',
        'effort = "medium"\nretry_policy = "aggressive"',
    )
    with pytest.raises(SpecError) as exc:
        load_series(text)
    assert 'retry_policy' in str(exc.value)
    assert '[governance]' in str(exc.value)


def test_a_typo_under_governance_names_the_keys_it_could_have_been() -> None:
    """The rejection has to be actionable: a bare 'unknown key' sends the author
    hunting through a schema doc for a name they already almost typed."""
    text = VALID_TOML.replace('permission_mode = "default"', 'permision_mode = "default"')
    with pytest.raises(SpecError) as exc:
        load_series(text)
    assert 'permision_mode' in str(exc.value)
    assert 'permission_mode' in str(exc.value)


def test_valid_full_example_parses_to_expected_series() -> None:
    series = load_series(VALID_TOML)

    assert series == Series(
        id='add-comparison-ops',
        version='1',
        branches=Branches(base='convoy/base', integration='convoy/integration'),
        paths=Paths(prompts='/abs/assets/prompts', outputs='/abs/assets/outputs'),
        governance=Governance(
            effort='medium',
            permission_mode='default',
            timeout_seconds=1800,
            budgets=Budgets(implementation=2.50, review=0.75, fix=1.00),
            tools=Tools(
                implementation=('Read', 'Edit', 'Write', 'Bash'),
                review=('Read', 'Grep', 'Glob'),
                fix=('Read', 'Edit', 'Write', 'Bash'),
            ),
            model='claude-sonnet-5-5',
            tier=None,
        ),
        review=Review(blocking=True, max_fix_attempts=2),
        checks=(
            Check(name='suite', run='python -m pytest -q', blocking=True, independent=False),
            Check(
                name='type-contract',
                run='python /abs/assets/oracles/type_probe.py',
                blocking=False,
                independent=True,
            ),
        ),
        prs=(
            PR(
                id='pr-1-lexer',
                branch='convoy/pr-1',
                prompt='01-lexer.md',
                phase='core',
                depends_on=(),
            ),
            PR(
                id='pr-2-parser',
                branch='convoy/pr-2',
                prompt='02-parser.md',
                phase='core',
                depends_on=('pr-1-lexer',),
            ),
        ),
    )


# --- the five validation rules ----------------------------------------------


def test_rule1_missing_section_raises() -> None:
    # Drop the required [branches] section.
    text = VALID_TOML.replace('[branches]\nbase = "convoy/base"\n', '')
    with pytest.raises(SpecError):
        load_series(text)


def test_rule1_wrong_type_field_raises() -> None:
    # timeout_seconds must be an integer, not a string.
    text = VALID_TOML.replace('timeout_seconds = 1800', 'timeout_seconds = "soon"')
    with pytest.raises(SpecError):
        load_series(text)


def test_rule1_bool_is_not_int_for_timeout() -> None:
    # bool is an int subclass in Python; the spec must not accept it as timeout.
    text = VALID_TOML.replace('timeout_seconds = 1800', 'timeout_seconds = true')
    with pytest.raises(SpecError):
        load_series(text)


def test_rule2_bad_permission_mode_raises() -> None:
    text = VALID_TOML.replace('permission_mode = "default"', 'permission_mode = "yolo"')
    with pytest.raises(SpecError):
        load_series(text)


@pytest.mark.parametrize('mode', sorted(PERMISSION_MODES))
def test_every_mode_the_agent_cli_accepts_is_accepted_here(mode: str) -> None:
    """The allow-list rejected three modes the CLI supports; a spec must not refuse valid input."""
    text = VALID_TOML.replace('permission_mode = "default"', f'permission_mode = "{mode}"')
    assert load_series(text).governance.permission_mode == mode


@pytest.mark.parametrize('level', sorted(EFFORT_LEVELS))
def test_every_effort_level_the_agent_cli_accepts_is_accepted_here(level: str) -> None:
    text = VALID_TOML.replace('effort = "medium"', f'effort = "{level}"')
    assert load_series(text).governance.effort == level


def test_an_unknown_effort_is_rejected_at_load() -> None:
    """The CLI only WARNS on an unknown effort and runs at its default.

    So an unvalidated typo produces a run whose series file and whose ledger both claim a
    level the spawn never ran at — silent, and undetectable downstream. Caught here instead,
    the same treatment permission_mode already got.
    """
    text = VALID_TOML.replace('effort = "medium"', 'effort = "lo"')
    with pytest.raises(SpecError, match='effort'):
        load_series(text)


def test_an_unknown_effort_names_the_levels_that_would_work() -> None:
    text = VALID_TOML.replace('effort = "medium"', 'effort = "lo"')
    with pytest.raises(SpecError, match='xhigh'):
        load_series(text)


def test_an_unknown_per_pr_effort_is_rejected_too() -> None:
    """A per-PR typo is the same silent failure, one table further down."""
    text = VALID_TOML.replace('id = "pr-1-lexer"', 'id = "pr-1-lexer"\neffort = "hgih"')
    with pytest.raises(SpecError, match='effort'):
        load_series(text)


def test_per_pr_model_parses_onto_the_pr() -> None:
    # A [[prs]] table may carry its own model; it falls back to [governance] when absent.
    text = VALID_TOML.replace(
        'id = "pr-1-lexer"',
        'id = "pr-1-lexer"\nmodel = "claude-opus-4-8"',
    )
    assert load_series(text).prs[0].model == 'claude-opus-4-8'


def test_per_pr_tier_parses_onto_the_pr() -> None:
    text = VALID_TOML.replace(
        'id = "pr-1-lexer"',
        'id = "pr-1-lexer"\ntier = "weak"',
    )
    assert load_series(text).prs[0].tier == 'weak'


def test_per_pr_effort_parses_onto_the_pr() -> None:
    text = VALID_TOML.replace(
        'id = "pr-1-lexer"',
        'id = "pr-1-lexer"\neffort = "low"',
    )
    assert load_series(text).prs[0].effort == 'low'


def test_absent_per_pr_governance_defaults_to_none() -> None:
    # Absent per-PR governance is today's behaviour: the PR inherits [governance].
    for pr in load_series(VALID_TOML).prs:
        assert pr.model is None
        assert pr.tier is None
        assert pr.effort is None


@pytest.mark.parametrize('key', ['model', 'tier', 'effort'])
def test_empty_per_pr_governance_is_rejected(key: str) -> None:
    # An empty model resolves to a blank effective_model (never-blank is a telemetry
    # contract); an empty tier is unresolvable; an empty effort blanks a value
    # [governance] requires. All three are rejected at load.
    text = VALID_TOML.replace(
        'id = "pr-1-lexer"',
        f'id = "pr-1-lexer"\n{key} = ""',
    )
    with pytest.raises(SpecError, match='non-empty'):
        load_series(text)


@pytest.mark.parametrize('key', ['budget', 'budgets'])
def test_per_pr_budget_keys_are_rejected(key: str) -> None:
    """Budgets are per-role (implementation/review/fix), so a per-PR scalar has no role
    to bind to — a different axis, not a narrower version of the same thing.
    """
    text = VALID_TOML.replace(
        'id = "pr-1-lexer"',
        f'id = "pr-1-lexer"\n{key} = "x"',
    )
    with pytest.raises(SpecError):
        load_series(text)


def test_rule4_unresolved_depends_on_raises() -> None:
    text = VALID_TOML.replace('depends_on = ["pr-1-lexer"]', 'depends_on = ["pr-does-not-exist"]')
    with pytest.raises(SpecError):
        load_series(text)


def test_blocking_independent_check_now_parses_with_asset() -> None:
    # B4: a blocking + independent check is no longer rejected at spec-load; its
    # independence is enforced fail-closed at gate time by asset isolation. It
    # parses, and the optional out-of-tree ``asset`` round-trips onto the Check.
    text = VALID_TOML.replace(
        'run = "python /abs/assets/oracles/type_probe.py"\nblocking = false\nindependent = true',
        'run = "python /abs/assets/oracles/type_probe.py"\n'
        'blocking = true\nindependent = true\nasset = "/abs/assets/oracles/type_probe.py"',
    )
    series = load_series(text)
    independent_check = series.checks[1]
    assert independent_check.blocking is True
    assert independent_check.independent is True
    assert independent_check.asset == '/abs/assets/oracles/type_probe.py'


def test_check_asset_defaults_to_empty_when_omitted() -> None:
    # The worked example declares no asset on either check; the field defaults to ''.
    series = load_series(VALID_TOML)
    assert all(check.asset == '' for check in series.checks)


def test_check_repair_hint_parses_verbatim() -> None:
    # An optional repo-declared repair recipe for THIS check, handed verbatim to the
    # fix spawn when the check fails — without it, whether a fix spawn infers the
    # regeneration command is luck.
    text = VALID_TOML.replace(
        'name = "suite"',
        'name = "suite"\nrepair_hint = "run scripts/generate_references.py and commit the diff"',
    )
    series = load_series(text)
    assert series.checks[0].repair_hint == (
        'run scripts/generate_references.py and commit the diff'
    )


def test_check_repair_hint_defaults_to_empty_when_omitted() -> None:
    series = load_series(VALID_TOML)
    assert all(check.repair_hint == '' for check in series.checks)


def test_check_phases_parse_as_a_tuple() -> None:
    text = VALID_TOML.replace('name = "suite"', 'name = "suite"\nphases = ["core", "extras"]')
    series = load_series(text)
    assert series.checks[0].phases == ('core', 'extras')


def test_check_phases_default_to_empty_meaning_every_pr() -> None:
    # Empty is the series-global default: a series that never sets phases is unchanged.
    series = load_series(VALID_TOML)
    assert all(check.phases == () for check in series.checks)


def test_check_phases_must_be_an_array_of_strings() -> None:
    text = VALID_TOML.replace('name = "suite"', 'name = "suite"\nphases = "core"')
    with pytest.raises(SpecError, match='phases'):
        load_series(text)


def test_blank_phase_entry_is_rejected() -> None:
    # A blank tag matches no PR, so it would silently narrow the check to gating nothing.
    text = VALID_TOML.replace('name = "suite"', 'name = "suite"\nphases = ["core", "  "]')
    with pytest.raises(SpecError, match='non-empty'):
        load_series(text)


def test_review_blocking_defaults_to_false_when_omitted() -> None:
    # `[review].blocking` is reserved for an optional blocking LLM self-review the v1 driver
    # does not run, so it is optional (default False) — authors are not forced to set a no-op.
    text = VALID_TOML.replace('blocking = true\nmax_fix_attempts = 2', 'max_fix_attempts = 2')
    series = load_series(text)
    assert series.review.blocking is False
    assert series.review.max_fix_attempts == 2


def test_review_blocking_is_honored_when_present() -> None:
    assert load_series(VALID_TOML).review.blocking is True


# --- malformed TOML is wrapped ----------------------------------------------


def test_malformed_toml_raises_spec_error() -> None:
    with pytest.raises(SpecError):
        load_series('this is [not valid toml')


# --- round-trip property -----------------------------------------------------
#
# The strategy generates only valid Series: permission_mode from the allowed set,
# and depends_on referencing only earlier PR ids. A check may be blocking +
# independent (B4 allows it) and may carry an out-of-tree ``asset`` or not, so the
# round-trip exercises the optional-asset omit path. A PR draws its optional
# ``model``/``tier``/``effort`` as a value or None: the None branch is what exercises
# the omit-on-dump path (``tomli_w`` cannot encode ``None``). Text is drawn from a
# TOML-safe printable alphabet and floats exclude NaN/inf so the property isolates
# structural round-trip, not tomli_w's encoding edge cases.

_TEXT = st.text(
    alphabet=st.characters(
        min_codepoint=0x21,
        max_codepoint=0x7E,
        blacklist_characters='"\\',
    ),
    min_size=1,
    max_size=12,
)
_CHECK_TEXT = _TEXT.filter(lambda text: '${' not in text)
# A check's environment: names in the file's own alphabet and values of any text a TOML string
# holds, some of them written twice in two cases with one value. ``${...}`` is left out for the
# reason ``run`` has, and ``path`` so that no ``PATH`` drawn names itself.
_ENV_NAME = st.from_regex(r'[A-Za-z_][A-Za-z0-9_]{0,8}', fullmatch=True)
_ENV_VALUE = st.text(
    alphabet=st.characters(blacklist_categories=('Cs',), blacklist_characters='\x00'),
    max_size=12,
).filter(lambda text: '${' not in text and 'path' not in text.lower())
_ENV = st.lists(
    st.tuples(_ENV_NAME, _ENV_VALUE, st.booleans()),
    max_size=4,
    unique_by=lambda row: row[0].upper(),
).map(
    lambda rows: {
        **{name: value for name, value, _ in rows},
        **{name.swapcase(): value for name, value, twice in rows if twice},
    }
)
# A check's pins: any path but a blank one, to a digest in the lower case the loader keeps.
_PINS = st.dictionaries(
    _ENV_VALUE.filter(str.strip), st.binary(min_size=32, max_size=32).map(bytes.hex), max_size=3
)
_TOOL_LIST = st.lists(_TEXT, max_size=4).map(tuple)
# Budgets must be strictly positive (load_series rejects <= 0), so keep the strategy above 0.
_MONEY = st.floats(min_value=0.001, max_value=1000, allow_nan=False, allow_infinity=False)


@st.composite
def _series(draw: st.DrawFn) -> Series:
    governance = Governance(
        effort=draw(st.sampled_from(sorted(EFFORT_LEVELS))),
        permission_mode=draw(st.sampled_from(sorted(PERMISSION_MODES))),
        timeout_seconds=draw(st.integers(min_value=1, max_value=86_400)),
        budgets=Budgets(implementation=draw(_MONEY), review=draw(_MONEY), fix=draw(_MONEY)),
        tools=Tools(
            implementation=draw(_TOOL_LIST),
            review=draw(_TOOL_LIST),
            fix=draw(_TOOL_LIST),
        ),
        model=draw(st.none() | _TEXT),
        tier=draw(st.none() | _TEXT),
    )

    checks = tuple(
        Check(
            name=draw(_TEXT),
            # ``run``/``asset`` expand ``${NAME}`` at load (a load-time transform, not a
            # round-trip property), so the property draws literal text for them.
            run=draw(_CHECK_TEXT),
            blocking=draw(st.booleans()),
            independent=draw(st.booleans()),
            # asset, repair_hint and phases are optional; the empty value exercises the
            # omit-on-dump path, a non-empty one the round-trip-through-TOML path. Spec
            # data only here — no filesystem is touched by load/dump.
            asset=draw(st.just('') | _CHECK_TEXT),
            repair_hint=draw(st.just('') | _TEXT),
            phases=draw(st.just(()) | st.lists(_TEXT, max_size=3).map(tuple)),
            env=draw(_ENV),
            timeout_seconds=draw(st.none() | st.integers(min_value=1, max_value=86_400)),
            pins=draw(_PINS),
            judged_at=draw(st.sampled_from(['attempt', 'integration', 'both'])),
            silence_seconds=draw(st.none() | st.integers(min_value=1, max_value=86_400)),
            reads=draw(st.just(()) | st.just(('base', 'branch'))),
        )
        for _ in draw(st.lists(st.booleans(), max_size=4))
    )

    # Generate unique PR ids, then let each depend only on earlier ids.
    pr_ids = draw(
        st.lists(_TEXT, min_size=1, max_size=5, unique=True),
    )
    prs: list[PR] = []
    for index, pr_id in enumerate(pr_ids):
        earlier = pr_ids[:index]
        depends_on = (
            draw(st.lists(st.sampled_from(earlier), max_size=len(earlier), unique=True))
            if earlier
            else []
        )
        prs.append(
            PR(
                id=pr_id,
                branch=draw(_TEXT),
                prompt=draw(_TEXT),
                phase=draw(_TEXT),
                depends_on=tuple(depends_on),
                model=draw(st.none() | _TEXT),
                tier=draw(st.none() | _TEXT),
                effort=draw(st.none() | st.sampled_from(sorted(EFFORT_LEVELS))),
                ungated=draw(st.booleans()),
            )
        )

    return Series(
        id=draw(_TEXT),
        version=draw(_TEXT),
        branches=Branches(base=draw(_TEXT), integration=draw(_TEXT)),
        paths=Paths(prompts=draw(_TEXT), outputs=draw(_TEXT)),
        governance=governance,
        review=Review(blocking=draw(st.booleans()), max_fix_attempts=draw(st.integers(0, 10))),
        checks=checks,
        prs=tuple(prs),
    )


@given(_series())
def test_round_trip(series: Series) -> None:
    assert load_series(dump_series(series)) == series


@given(_series())
def test_dump_is_valid_toml(series: Series) -> None:
    # dump_series output must itself be parseable TOML.
    tomllib.loads(dump_series(series))


# --- budgets must be strictly positive (a zero budget silently disables the spend cap) ----

_BUDGET_LINES = {
    'implementation': 'implementation = 2.50',
    'review': 'review = 0.75',
    'fix': 'fix = 1.00',
}


@pytest.mark.parametrize('role', ['implementation', 'review', 'fix'])
@pytest.mark.parametrize('bad', ['0', '0.0', '-1'])
def test_nonpositive_budget_is_rejected(role: str, bad: str) -> None:
    toml = VALID_TOML.replace(_BUDGET_LINES[role], f'{role} = {bad}')
    with pytest.raises(SpecError, match='must be > 0'):
        load_series(toml)


def test_small_positive_budget_parses() -> None:
    toml = VALID_TOML.replace('implementation = 2.50', 'implementation = 0.001')
    series = load_series(toml)
    assert series.governance.budgets.implementation == 0.001


# --- an empty model / tier is rejected (it would resolve to a blank effective_model) -------


def test_empty_model_is_rejected() -> None:
    toml = VALID_TOML.replace('model = "claude-sonnet-5-5"', 'model = ""')
    with pytest.raises(SpecError, match='non-empty'):
        load_series(toml)


def test_empty_tier_is_rejected() -> None:
    toml = VALID_TOML.replace(
        'model = "claude-sonnet-5-5"', 'model = "claude-sonnet-5-5"\ntier = ""'
    )
    with pytest.raises(SpecError, match='non-empty'):
        load_series(toml)


# --- the spec pin: which spec this series was decomposed from -------------------------------

_PIN_HASH = 'a' * 64


def _with_pin(path: str = 'docs/specs/comparison-ops.md', digest: str = _PIN_HASH) -> str:
    return VALID_TOML.replace(
        'version = "1"',
        f'version = "1"\nspec_path = "{path}"\nspec_sha256 = "{digest}"',
        1,
    )


def test_a_series_carries_the_spec_it_was_decomposed_from() -> None:
    series = load_series(_with_pin())
    assert series.spec_path == 'docs/specs/comparison-ops.md'
    assert series.spec_sha256 == _PIN_HASH


def test_a_series_without_a_pin_parses_exactly_as_before() -> None:
    series = load_series(VALID_TOML)
    assert series.spec_path == ''
    assert series.spec_sha256 == ''


@pytest.mark.parametrize('key', ['spec_path', 'spec_sha256'])
def test_half_a_pin_is_rejected(key: str) -> None:
    """A path with no hash pins nothing; a hash with no path cannot be resolved."""
    value = 'docs/spec.md' if key == 'spec_path' else _PIN_HASH
    text = VALID_TOML.replace('version = "1"', f'version = "1"\n{key} = "{value}"', 1)
    with pytest.raises(SpecError, match='together'):
        load_series(text)


@pytest.mark.parametrize('path', ['/abs/docs/spec.md', 'C:/abs/docs/spec.md'])
def test_an_absolute_spec_path_is_rejected(path: str) -> None:
    """A series directory travels by copy, so an absolute path is wrong on arrival.

    A drive-letter path is rejected on every platform, not only on Windows: the series file
    is what travels, so the machine that reads it is not the one that wrote it.
    """
    with pytest.raises(SpecError, match='repo-relative'):
        load_series(_with_pin(path=path))


@pytest.mark.parametrize('digest', ['abc', 'a' * 63, 'z' * 64, ''])
def test_a_hash_that_is_not_a_sha256_digest_is_rejected(digest: str) -> None:
    """A truncated hash would fail the pre-flight for a reason that looks like spec drift."""
    with pytest.raises(SpecError):
        load_series(_with_pin(digest=digest))


def test_an_uppercase_digest_is_normalised() -> None:
    """A hex digest is the same value in either case; the comparison must not care."""
    assert load_series(_with_pin(digest='A' * 64)).spec_sha256 == 'a' * 64


def test_a_pinned_series_round_trips() -> None:
    original = load_series(_with_pin())
    assert load_series(dump_series(original)) == original


def test_an_unpinned_series_dumps_no_pin_keys() -> None:
    dumped = tomllib.loads(dump_series(load_series(VALID_TOML)))
    assert 'spec_path' not in dumped['series']
    assert 'spec_sha256' not in dumped['series']


# --- load_gate_spec: the checks-only subset loader ---------------------------------------


GATE_ONLY_TOML = """
[series]
id = "gate-only"

[[checks]]
name = "suite"
run = "pytest -q"
blocking = true
independent = false

[[checks]]
name = "later-only"
run = "pytest tests/later -q"
blocking = true
independent = false
phases = ["later"]
"""


def test_a_checks_only_file_loads() -> None:
    spec = load_gate_spec(GATE_ONLY_TOML)
    assert spec.id == 'gate-only'
    assert [check.name for check in spec.checks] == ['suite', 'later-only']
    assert spec.checks[1].phases == ('later',)
    assert spec.timeout_seconds == DEFAULT_GATE_TIMEOUT_SECONDS


def test_a_full_series_file_loads_as_a_gate_spec() -> None:
    """The same file drives `run` and `gate`; the subset loader ignores what it doesn't need."""
    series = load_series(VALID_TOML)
    spec = load_gate_spec(VALID_TOML)
    assert spec.id == series.id
    assert spec.checks == series.checks
    assert spec.timeout_seconds == series.governance.timeout_seconds


def test_gate_spec_requires_an_id() -> None:
    with pytest.raises(SpecError, match=r'\[series\]'):
        load_gate_spec('[[checks]]\nname = "a"\nrun = "x"\nblocking = true\n')


def test_gate_spec_requires_at_least_one_check() -> None:
    with pytest.raises(SpecError, match='checks'):
        load_gate_spec('[series]\nid = "empty"\n')


def test_gate_spec_rejects_a_malformed_check_with_its_location() -> None:
    text = '[series]\nid = "bad"\n\n[[checks]]\nname = "a"\nblocking = true\n'  # no run
    with pytest.raises(SpecError, match=r'\[\[checks\]\]\[0\]'):
        load_gate_spec(text)


def test_gate_spec_rejects_bad_toml() -> None:
    with pytest.raises(SpecError, match='invalid TOML'):
        load_gate_spec('not = [toml')


def test_gate_spec_reads_a_governance_timeout_when_present() -> None:
    text = GATE_ONLY_TOML + '\n[governance]\ntimeout_seconds = 7\n'
    assert load_gate_spec(text).timeout_seconds == 7


def test_gate_spec_rejects_an_empty_checks_array() -> None:
    """`checks = []` is present-but-empty — the docstring's claim, made true."""
    with pytest.raises(SpecError, match='at least one check'):
        load_gate_spec('checks = []\n\n[series]\nid = "empty"\n')


def test_gate_spec_requires_id_even_when_series_table_is_present() -> None:
    with pytest.raises(SpecError, match="missing required field 'id'"):
        load_gate_spec('[series]\n\n[[checks]]\nname = "a"\nrun = "x"\nblocking = true\n')


def test_gate_spec_rejects_duplicate_check_names() -> None:
    text = (
        '[series]\nid = "dup"\n\n'
        '[[checks]]\nname = "t"\nrun = "x"\nblocking = true\n\n'
        '[[checks]]\nname = "t"\nrun = "y"\nblocking = true\n'
    )
    with pytest.raises(SpecError, match='duplicate check name'):
        load_gate_spec(text)


def test_gate_spec_rejects_a_malformed_governance_section() -> None:
    """Ignoring orchestration fields is deliberate; accepting a malformed section is not."""
    with pytest.raises(SpecError, match=r'\[governance\] must be a table'):
        load_gate_spec('governance = "nope"\n' + GATE_ONLY_TOML)


def test_gate_spec_rejects_a_non_positive_timeout() -> None:
    for value in (0, -5):
        with pytest.raises(SpecError, match='must be positive'):
            load_gate_spec(GATE_ONLY_TOML + f'\n[governance]\ntimeout_seconds = {value}\n')


def test_load_series_rejects_a_non_positive_timeout() -> None:
    """The full loader shares the guard: a 0s timeout reads as a full red gate."""
    with pytest.raises(SpecError, match='must be positive'):
        load_series(VALID_TOML.replace('timeout_seconds = 1800', 'timeout_seconds = 0'))


# --- a limit of its own on a check ---------------------------------------------------------


def _series_and_gate_checks(extra: str) -> tuple[Check, Check]:
    """The first check of the valid series with *extra* on it, as each loader reads it."""
    text = VALID_TOML.replace('[[checks]]\n', f'[[checks]]\n{extra}\n', 1)
    return load_series(text).checks[0], load_gate_spec(text).checks[0]


def test_both_loaders_read_the_limit_of_a_check() -> None:
    from_series, from_gate = _series_and_gate_checks('timeout_seconds = 7')
    assert from_series.timeout_seconds == from_gate.timeout_seconds == 7
    assert from_series == from_gate


def test_a_check_without_a_limit_of_its_own_has_none() -> None:
    assert [check.timeout_seconds for check in load_gate_spec(GATE_ONLY_TOML).checks] == [None] * 2


@pytest.mark.parametrize('value', ['0', '-5', '1.5', 'true', '"60"'])
@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_check_limit_that_is_no_positive_whole_number_is_refused(
    load: Callable[[str], object], value: str
) -> None:
    text = VALID_TOML.replace('[[checks]]\n', f'[[checks]]\ntimeout_seconds = {value}\n', 1)
    with pytest.raises(SpecError, match=r"\[\[checks\]\]\[0\]: 'timeout_seconds' must be"):
        load(text)


def test_the_worst_case_adds_up_the_limit_of_each_check() -> None:
    plain = GATE_ONLY_TOML + '\n[governance]\ntimeout_seconds = 100\n'
    assert load_gate_spec(plain).worst_case_seconds == 200
    own = plain.replace('blocking = true', 'blocking = true\ntimeout_seconds = 7', 1)
    assert load_gate_spec(own).worst_case_seconds == 107


# --- ``${NAME}`` expansion in ``[[checks]]`` ``run`` and ``asset`` (both loaders) ---


def _gate_only(run: str, asset: str = '', repair_hint: str = '') -> str:
    extra = ''
    if asset:
        extra += f'asset = "{asset}"\n'
    if repair_hint:
        extra += f'repair_hint = "{repair_hint}"\n'
    return (
        '[series]\nid = "x"\n\n[[checks]]\nname = "probe"\n'
        f'run = "{run}"\nblocking = true\nindependent = false\n{extra}'
    )


def test_checks_expand_braced_env_references_in_run_and_asset() -> None:
    env = {'CONVOY_ORACLES': '/oracles/proj'}
    spec = load_gate_spec(
        _gate_only('python ${CONVOY_ORACLES}/probe.py', asset='${CONVOY_ORACLES}/probe.py'),
        env=env,
    )
    assert spec.checks[0].run == 'python /oracles/proj/probe.py'
    assert spec.checks[0].asset == '/oracles/proj/probe.py'


def test_checks_leave_unbraced_and_percent_forms_alone() -> None:
    spec = load_gate_spec(
        _gate_only('echo $CONVOY_X %CONVOY_X% ${CONVOY_X}'), env={'CONVOY_X': 'expanded'}
    )
    assert spec.checks[0].run == 'echo $CONVOY_X %CONVOY_X% expanded'


def test_checks_refuse_a_reference_outside_the_convoy_namespace() -> None:
    with pytest.raises(SpecError) as excinfo:
        load_gate_spec(_gate_only('echo ${HOME}'), env={'HOME': '/h'})
    assert 'only CONVOY_* variables expand' in str(excinfo.value)


def test_checks_refuse_an_expanded_value_carrying_shell_syntax() -> None:
    bad = {'CONVOY_ORACLES': '/tmp/x"; echo PWNED; #'}
    with pytest.raises(SpecError) as excinfo:
        load_gate_spec(_gate_only('python ${CONVOY_ORACLES}/o.py'), env=bad)
    assert 'shell syntax' in str(excinfo.value)
    windows = {'CONVOY_ORACLES': 'C:\\Users\\me\\oracles'}
    spec = load_gate_spec(_gate_only('python ${CONVOY_ORACLES}/o.py'), env=windows)
    assert spec.checks[0].run == 'python C:\\Users\\me\\oracles/o.py'


def test_checks_refuse_an_unset_env_reference_naming_field_and_variable() -> None:
    with pytest.raises(SpecError) as excinfo:
        load_gate_spec(_gate_only('python probe.py', asset='${CONVOY_ORACLES}/probe.py'), env={})
    message = str(excinfo.value)
    assert '[[checks]][0]' in message
    assert "'asset'" in message
    assert '${CONVOY_ORACLES}' in message
    assert 'not set' in message


def test_a_repair_hint_is_prose_and_is_not_expanded() -> None:
    spec = load_gate_spec(
        _gate_only('python probe.py', repair_hint='set ${CONVOY_X} before running'),
        env={'CONVOY_X': 'v'},
    )
    assert spec.checks[0].repair_hint == 'set ${CONVOY_X} before running'


def test_load_series_expands_check_references_the_same_way() -> None:
    text = VALID_TOML.replace(
        'python /abs/assets/oracles/type_probe.py', 'python ${CONVOY_ORACLES}/type_probe.py'
    )
    series = load_series(text, env={'CONVOY_ORACLES': '/oracles/proj'})
    assert any(check.run == 'python /oracles/proj/type_probe.py' for check in series.checks)


def test_loaders_read_the_process_environment_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('CONVOY_ORACLES', '/from/process')
    spec = load_gate_spec(_gate_only('python ${CONVOY_ORACLES}/probe.py'))
    assert spec.checks[0].run == 'python /from/process/probe.py'


# --- [governance.tier_models]: the artefact carries the lineup ------------------


def _with_tier_models(table: str = '{ weak = "w-model", strong = "s-model" }') -> str:
    return VALID_TOML.replace('effort = "medium"', f'effort = "medium"\ntier_models = {table}')


def test_a_series_can_carry_its_own_tier_table() -> None:
    """The point of the whole design: the run's artefact carries the resolved lineup,
    so the engine's built-in table stops being what decides a run."""
    series = load_series(_with_tier_models())
    assert series.governance.tier_models == {'weak': 'w-model', 'strong': 's-model'}


def test_a_series_without_the_table_keeps_it_empty_not_absent() -> None:
    """An empty mapping, not None: every reader asks the same question of every
    series, and 'inherited the floor' is a value rather than a missing case."""
    assert load_series(VALID_TOML).governance.tier_models == {}


def test_the_tier_table_round_trips_through_the_dumper() -> None:
    """``dump_series`` builds the governance table key by key, so a field it is not
    taught is silently dropped -- and any read-modify-write of a series file would
    then erase the lineup it carried, with nothing to show for it."""
    series = load_series(_with_tier_models())
    assert load_series(dump_series(series)) == series
    assert 'tier_models' in dump_series(series)


def test_an_empty_tier_table_is_omitted_by_the_dumper() -> None:
    """So a series that carries no table round-trips to the same minimal file it
    came from, exactly as the other optional governance fields do."""
    assert 'tier_models' not in dump_series(load_series(VALID_TOML))


def test_a_tier_table_value_must_be_a_non_empty_string() -> None:
    text = _with_tier_models('{ weak = "" }')
    with pytest.raises(SpecError):
        load_series(text)


def test_a_tier_table_value_must_not_be_a_number() -> None:
    text = _with_tier_models('{ weak = 5 }')
    with pytest.raises(SpecError):
        load_series(text)


# --- keys the gate does not read ----------------------------------------------------------


def _gate_file(*, top: str = '', check: str = '', tail: str = '') -> str:
    return (
        f'{top}\n[series]\nid = "unread"\n\n[[checks]]\nname = "suite"\nrun = "pytest -q"\n'
        f'blocking = true\n{check}\n\n{tail}\n'
    )


def _told(text: str, name: str) -> list[str]:
    """The ``spec`` advisories of a gate file that name *name*, each as its place and message."""
    return [
        f'{advisory.where}: {advisory.message}'
        for advisory in load_gate_spec(text).advisories
        if advisory.kind == 'spec' and repr(name) in advisory.message
    ]


def test_a_check_key_convoy_does_not_read_is_told_with_the_nearest_name() -> None:
    [line] = _told(_gate_file(check='blockng = true'), 'blockng')
    assert line.startswith("[[checks]] 'suite': ")
    assert "did you mean 'blocking'?" in line


@pytest.mark.parametrize(
    ('top', 'tail', 'name', 'what'),
    [
        ('extras = 1', '', 'extras', 'top-level key'),
        ('', '[notes]\nowner = "me"', 'notes', 'top-level table'),
        ('', '[[reviews]]\nblocking = true', 'reviews', 'top-level table'),
    ],
)
def test_a_top_level_name_convoy_does_not_read_is_told(
    top: str, tail: str, name: str, what: str
) -> None:
    [line] = _told(_gate_file(top=top, tail=tail), name)
    assert what in line


def test_a_close_top_level_name_is_suggested() -> None:
    [line] = _told(_gate_file(tail='[gouvernance]\ntimeout_seconds = 5'), 'gouvernance')
    assert "did you mean 'governance'?" in line


def test_a_key_with_a_line_break_in_it_is_told_on_one_line() -> None:
    [line] = _told(_gate_file(check='"a\\nb" = 1'), 'a\nb')
    assert '\n' not in line


def test_keys_inside_governance_series_and_prs_are_told() -> None:
    text = _gate_file(
        tail='[governance]\ncolour = 1\n\n[[prs]]\ncolour = 1',
    ).replace('id = "unread"', 'id = "unread"\ncolour = 1')
    assert [line.split(':')[0] for line in _told(text, 'colour')] == [
        '[series]',
        '[governance]',
        '[[prs]][0]',
    ]


def test_the_series_loader_s_other_tables_are_told_for_a_series() -> None:
    """The gate does not read them, so it does not speak of them."""
    text = VALID_TOML
    tables = ('branches', 'paths', 'review', 'governance.budgets', 'governance.tools')
    for table in tables:
        text = text.replace(f'[{table}]\n', f'[{table}]\ncolour = 1\n')

    told = spec_module.unread_key_advisories(text)

    assert [advisory.where for advisory in told] == [
        '[branches]',
        '[paths]',
        '[governance.budgets]',
        '[governance.tools]',
        '[review]',
    ]
    assert load_gate_spec(text).advisories == ()


def test_the_names_either_loader_reads_are_not_told() -> None:
    assert spec_module.unread_key_advisories(VALID_TOML) == ()


@given(_series())
def test_every_key_the_dump_writes_is_one_convoy_reads(series: Series) -> None:
    assert spec_module.unread_key_advisories(dump_series(series)) == ()


def test_an_unread_key_takes_no_part_in_equality() -> None:
    told = load_gate_spec(_gate_file(check='blockng = true'))
    plain = load_gate_spec(_gate_file())
    assert told.advisories
    assert told == plain
    assert hash(told) == hash(plain)


def test_every_check_table_is_looked_at() -> None:
    second = '[[checks]]\nname = "second"\nrun = "x"\nblocking = true\nblockng = true'
    [line] = _told(_gate_file(tail=second), 'blockng')
    assert line.startswith("[[checks]] 'second': ")


# --- phases_from: a check that holds from one phase on ------------------------------------


def _pr_tables(*prs: tuple[str, str]) -> str:
    return ''.join(
        f'\n[[prs]]\nid = "{pr_id}"\nbranch = "{pr_id}"\nprompt = "p.md"\nphase = "{phase}"\n'
        for pr_id, phase in prs
    )


_THREE_PRS = (('pr-a', 'a'), ('pr-b', 'b'), ('pr-c', 'c'))


def _from_file(check: str, prs: tuple[tuple[str, str], ...] = _THREE_PRS) -> str:
    """A checks-only file with one check carrying *check* and the *prs* tables."""
    head = VALID_TOML.split('[[checks]]')[0]
    checks = f'[[checks]]\nname = "later"\nrun = "true"\nblocking = true\n{check}\n'
    return head + checks + _pr_tables(*prs)


def _resolved(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The one check's phases as the series loader and as the gate loader resolve them."""
    return load_series(text).checks[0].phases, load_gate_spec(text).checks[0].phases


def test_phases_from_stands_for_the_phase_and_every_later_one() -> None:
    assert _resolved(_from_file('phases_from = "b"')) == (('b', 'c'), ('b', 'c'))


def test_phases_from_selects_the_later_prs_and_not_the_earlier_one() -> None:
    series = load_series(_from_file('phases_from = "b"'))
    gated = [pr.id for pr in series.prs if checks_for(series.checks, pr)]
    assert gated == ['pr-b', 'pr-c']


def test_phases_from_follows_the_order_of_the_file_not_of_the_names() -> None:
    prs = (('pr-1', 'zeta'), ('pr-2', 'beta'), ('pr-3', 'alpha'))
    assert _resolved(_from_file('phases_from = "beta"', prs))[0] == ('beta', 'alpha')


def test_phases_from_starts_at_the_first_table_of_the_phase_and_repeats_nothing() -> None:
    prs = (('p1', 'a'), ('p2', 'b'), ('p3', 'c'), ('p4', 'b'), ('p5', 'a'), ('p6', 'c'))
    assert _resolved(_from_file('phases_from = "b"', prs)) == (('b', 'c', 'a'), ('b', 'c', 'a'))


@pytest.mark.parametrize(
    ('listed', 'expected'),
    [
        ('["a"]', ('a', 'b', 'c')),
        ('["c", "a"]', ('c', 'a', 'b')),
        ('["c", "c"]', ('c', 'b')),
    ],
)
def test_phases_from_joins_the_listed_phases_which_come_first(
    listed: str, expected: tuple[str, ...]
) -> None:
    text = _from_file(f'phases = {listed}\nphases_from = "b"')
    assert _resolved(text) == (expected, expected)


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_phases_from_naming_no_phase_is_refused(load: Callable[[str], object]) -> None:
    with pytest.raises(SpecError) as refused:
        load(_from_file('phases_from = "bee"'))
    message = str(refused.value)
    assert "[[checks]] 'later'" in message
    assert "phases_from 'bee'" in message
    assert "declared phases: 'a', 'b', 'c'" in message


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_phases_from_naming_a_pr_id_says_that_pr_s_phase(load: Callable[[str], object]) -> None:
    with pytest.raises(SpecError) as refused:
        load(_from_file('phases_from = "pr-b"'))
    assert "'pr-b' is a PR id, whose phase is 'b'" in str(refused.value)


@pytest.mark.parametrize('prs', ['', 'prs = []\n'])
def test_phases_from_in_a_file_without_prs_is_refused(prs: str) -> None:
    text = prs + _from_file('phases_from = "a"', prs=())
    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)
    message = str(refused.value)
    assert "[[checks]] 'later'" in message
    assert 'the file has no [[prs]]' in message
    assert 'declared phases: none' in message


@pytest.mark.parametrize(
    ('value', 'said'),
    [('3', 'must be a string'), ('["b"]', 'must be a string'), ('"  "', 'must be non-empty')],
)
def test_phases_from_takes_one_non_blank_string(value: str, said: str) -> None:
    for load in (load_series, load_gate_spec):
        with pytest.raises(SpecError, match=said):
            load(_from_file(f'phases_from = {value}'))


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_phases_from_reaching_a_blank_phase_is_refused(load: Callable[[str], object]) -> None:
    """A blank tag cannot stand in ``phases``, and leaving it out would ungate that PR."""
    text = _from_file('phases_from = "a"', (('pr-a', 'a'), ('pr-blank', ' ')))
    with pytest.raises(SpecError, match="'pr-blank' has a blank phase"):
        load(text)


@pytest.mark.parametrize(
    'prs',
    [
        'prs = "soon"\n',
        '[[prs]]\nid = "p"\n',
        '[[prs]]\nphase = "a"\n',
        '[prs]\nphase = "a"\n',
        '[[prs]]\nid = "p"\nphase = "a"\ndepends_on = "q"\n',
        '[[prs]]\nid = "p"\nphase = "a"\ndepends_on = [1]\n',
    ],
)
def test_the_gate_loader_reads_prs_only_for_phases_from(prs: str) -> None:
    head = prs if prs.startswith('prs =') else ''
    tail = '' if head else prs
    plain = head + _from_file('', prs=()) + tail
    assert load_gate_spec(plain).checks[0].phases == ()
    with pytest.raises(SpecError):
        load_gate_spec(head + _from_file('phases_from = "a"', prs=()) + tail)


def test_phases_from_is_dumped_as_the_phases_it_stands_for() -> None:
    series = load_series(_from_file('phases = ["a"]\nphases_from = "c"'))
    dumped = dump_series(series)
    assert 'phases_from' not in dumped
    assert tomllib.loads(dumped)['checks'][0]['phases'] == ['a', 'c']
    assert load_series(dumped) == series


def test_a_dumped_gate_spec_needs_no_prs() -> None:
    spec = load_gate_spec(_from_file('phases_from = "b"'))
    assert spec.checks[0].phases == ('b', 'c')
    assert load_gate_spec(dump_gate_spec(spec)) == spec


def test_phases_from_is_a_key_convoy_reads() -> None:
    text = _from_file('phases_from = "b"')
    assert load_gate_spec(text).advisories == ()
    assert spec_module.unread_key_advisories(text) == ()


# --- pinned files: [[checks]].pins --------------------------------------------------------

_DIGEST = 'a1' * 32
_OTHER_DIGEST = '0f' * 32


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_check_reads_its_pins_and_expands_their_paths(load: Callable) -> None:
    text = _with_env(
        check=(
            f'pins = {{ "${{CONVOY_ORACLES}}/probe.py" = "{_DIGEST}", '
            f'"tests/data.json" = "{_OTHER_DIGEST.upper()}" }}'
        )
    )
    pinned, plain = load(text, env={'CONVOY_ORACLES': '/oracles/proj'}).checks
    assert dict(pinned.pins) == {
        '/oracles/proj/probe.py': _DIGEST,
        'tests/data.json': _OTHER_DIGEST,
    }
    assert dict(plain.pins) == {}


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
@pytest.mark.parametrize(
    'value',
    [
        f'"{_DIGEST[:-1]}"',
        f'"{_DIGEST}0"',
        f'"{_DIGEST[:-1]}g"',
        f'"{_DIGEST[:-1]}\\n"',
        f'"sha256:{_DIGEST}"',
        '""',
        '7',
        f'["{_DIGEST}"]',
    ],
)
def test_a_pin_that_is_no_sha256_is_refused(load: Callable, value: str) -> None:
    with pytest.raises(SpecError) as refused:
        load(_with_env(check=f'pins = {{ "tests/probe.py" = {value} }}'))
    message = str(refused.value)
    assert '[[checks]][0]' in message
    assert "'tests/probe.py'" in message
    assert '64 hexadecimal characters' in message


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_pin_whose_path_was_not_quoted_is_refused_with_the_reason(load: Callable) -> None:
    """A bare ``probe.py = ...`` is the key ``py`` in a table ``probe``."""
    with pytest.raises(SpecError) as refused:
        load(_with_env(check=f'pins.probe.py = "{_DIGEST}"'))
    message = str(refused.value)
    assert "'probe'" in message
    assert 'a path with a dot has to be quoted' in message


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
@pytest.mark.parametrize(
    ('table', 'said'),
    [
        (f'"{_DIGEST}"', 'must be a table'),
        ('[]', 'must be a table'),
        (f'{{ " " = "{_DIGEST}" }}', 'blank path'),
        (f'{{ "${{HOME}}/a.py" = "{_DIGEST}" }}', 'only CONVOY_* variables expand'),
        (f'{{ "${{CONVOY_ABSENT}}/a.py" = "{_DIGEST}" }}', 'CONVOY_ABSENT'),
        (f'{{ "${{CONVOY_BAD}}/a.py" = "{_DIGEST}" }}', 'shell syntax'),
        # Kept as a table, one of the two would go unchecked.
        (f'{{ "${{CONVOY_X}}/a" = "{_DIGEST}", "/x/a" = "{_OTHER_DIGEST}" }}', 'twice'),
    ],
)
def test_pins_that_cannot_be_read_are_refused(load: Callable, table: str, said: str) -> None:
    env = {'HOME': '/h', 'CONVOY_X': '/x', 'CONVOY_BAD': '/x;rm'}
    with pytest.raises(SpecError, match=re.escape(said)) as refused:
        load(_with_env(check=f'pins = {table}'), env=env)
    assert '[[checks]][0]' in str(refused.value)


def test_a_check_with_pins_is_hashable_and_compares_by_them() -> None:
    def check(pins: dict[str, str]) -> Check:
        return Check(name='a', run='x', blocking=True, pins=pins)

    one = check({'a.py': _DIGEST, 'b.py': _OTHER_DIGEST})
    same = check({'b.py': _OTHER_DIGEST, 'a.py': _DIGEST})
    other = check({'a.py': _DIGEST, 'b.py': _DIGEST})
    assert one == same
    assert hash(one) == hash(same)
    assert one != other


def test_pins_is_a_key_convoy_reads_and_the_dump_writes() -> None:
    text = _with_env(check=f'pins = {{ "a.py" = "{_DIGEST}" }}')
    assert load_gate_spec(text).advisories == ()
    assert spec_module.unread_key_advisories(text) == ()
    pinned, plain = tomllib.loads(dump_series(load_series(text)))['checks']
    assert pinned['pins'] == {'a.py': _DIGEST}
    assert 'pins' not in plain
    spec = load_gate_spec(text)
    assert load_gate_spec(dump_gate_spec(spec)) == spec


# --- the environment of the checks: [env] and [[checks]].env ------------------------------

_SECRET = 'zz-planted-value-91c4'
_LOADERS = [load_series, load_gate_spec]


def _with_env(*, top: str = '', check: str = '', tail: str = '') -> str:
    """A full series whose first check carries *check*, with *top* before it and *tail* after."""
    marker = 'run = "python -m pytest -q"\n'
    assert marker in VALID_TOML
    return top + VALID_TOML.replace(marker, marker + check + '\n') + tail


def _envs(loaded: Series | spec_module.GateSpec) -> list[dict[str, str]]:
    return [dict(check.env) for check in loaded.checks]


@pytest.mark.parametrize('load', _LOADERS)
def test_a_check_takes_the_file_s_env_and_then_its_own(load: Callable) -> None:
    text = _with_env(
        check='env = { BOTH = "check", OWN = "own" }',
        tail='\n[env]\nBOTH = "file"\nFILE = "file"\n',
    )
    assert _envs(load(text)) == [
        {'BOTH': 'check', 'FILE': 'file', 'OWN': 'own'},
        {'BOTH': 'file', 'FILE': 'file'},
    ]


@pytest.mark.parametrize('load', _LOADERS)
def test_a_file_without_env_gives_every_check_an_empty_one(load: Callable) -> None:
    assert _envs(load(VALID_TOML)) == [{}, {}]


@pytest.mark.parametrize('load', _LOADERS)
def test_on_linux_a_variable_is_measured_after_its_references_expand(
    load: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(spec_module.sys, 'platform', 'linux')
    text = _with_env(tail='\n[env]\nT = "${CONVOY_LONG}"\n')
    fits = 'q' * (131_072 - 3)
    assert load(text, env={'CONVOY_LONG': fits}).checks[0].env['T'] == fits
    with pytest.raises(SpecError) as refused:
        load(text, env={'CONVOY_LONG': f'{fits}q'})
    message = str(refused.value)
    assert "[env]: 'T'" in message
    assert 'too long' in message
    assert 'qqqq' not in message


@pytest.mark.parametrize('load', _LOADERS)
def test_a_check_s_name_in_another_case_drops_the_file_s_entry(load: Callable) -> None:
    text = _with_env(check='env = { PATH = "check" }', tail='\n[env]\nPath = "file"\n')
    assert _envs(load(text)) == [{'PATH': 'check'}, {'Path': 'file'}]


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize('where', ['top', 'check'])
def test_two_names_of_one_table_differing_in_case_are_refused(load: Callable, where: str) -> None:
    pairs = f'Path = "{_SECRET}-one", PATH = "{_SECRET}-two"'
    if where == 'top':
        text = _with_env(tail=f'\n[env]\n{pairs.replace(", ", chr(10))}\n')
    else:
        text = _with_env(check=f'env = {{ {pairs} }}')
    with pytest.raises(SpecError) as refused:
        load(text)
    message = str(refused.value)
    assert "'Path'" in message
    assert "'PATH'" in message
    assert 'differ only in case' in message
    assert 'different values' in message
    assert _SECRET not in message


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize('where', ['top', 'check'])
def test_two_names_of_one_table_with_one_value_are_both_kept(load: Callable, where: str) -> None:
    """``http_proxy`` with ``HTTP_PROXY``. The values are compared as the process would get them."""
    pairs = 'http_proxy = "${CONVOY_PROXY}", HTTP_PROXY = "proxy:1"'
    if where == 'top':
        text = _with_env(tail=f'\n[env]\n{pairs.replace(", ", chr(10))}\n')
    else:
        text = _with_env(check=f'env = {{ {pairs} }}')

    check = load(text, env={'CONVOY_PROXY': 'proxy:1'}).checks[0]

    assert dict(check.env) == {'HTTP_PROXY': 'proxy:1', 'http_proxy': 'proxy:1'}


@pytest.mark.parametrize('load', _LOADERS)
def test_between_the_tables_a_name_in_another_case_stays_when_the_value_is_the_same(
    load: Callable,
) -> None:
    text = _with_env(check='env = { HTTP_PROXY = "p" }', tail='\n[env]\nhttp_proxy = "p"\n')
    assert _envs(load(text)) == [{'HTTP_PROXY': 'p', 'http_proxy': 'p'}, {'http_proxy': 'p'}]


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize(
    'name', ['1A', 'A-B', 'A B', 'A=B', 'a.b', '', 'A\n', 'A\x00B', '\u00c9T\u00c9']
)
def test_a_name_that_is_not_letters_digits_and_underscores_is_refused(
    load: Callable, name: str
) -> None:
    key = json.dumps(name)
    for text in (
        _with_env(tail=f'\n[env]\n{key} = "{_SECRET}"\n'),
        _with_env(check=f'env = {{ {key} = "{_SECRET}" }}'),
    ):
        with pytest.raises(SpecError) as refused:
            load(text)
        message = str(refused.value)
        assert repr(name) in message
        assert 'name' in message
        assert _SECRET not in message
        assert '\n' not in message


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize(
    ('value', 'said'),
    [
        ('918273645', 'must be a string, got int'),
        ('9182.73645', 'must be a string, got float'),
        (f'["{_SECRET}"]', 'must be a string, got list'),
        (f'{{ inner = "{_SECRET}" }}', 'must be a string, got dict'),
        (f'"{_SECRET}\\u0000"', 'NUL'),
    ],
)
def test_a_value_that_cannot_be_set_is_refused_without_being_quoted(
    load: Callable, value: str, said: str
) -> None:
    for where, text in (
        ('[env]', _with_env(tail=f'\n[env]\nTOKEN = {value}\n')),
        ('[[checks]][0]', _with_env(check=f'env = {{ TOKEN = {value} }}')),
    ):
        with pytest.raises(SpecError) as refused:
            load(text)
        message = str(refused.value)
        assert where in message
        assert 'TOKEN' in message
        assert said in message
        for planted in (_SECRET, '918273645', '9182.73645'):
            assert planted not in ''.join(traceback.format_exception(refused.value))


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize('value', [f'"{_SECRET}"', f'["{_SECRET}"]', '918273645'])
def test_an_env_that_is_not_a_table_is_refused_without_being_quoted(
    load: Callable, value: str
) -> None:
    for text in (
        _with_env(top=f'env = {value}\n'),
        _with_env(check=f'env = {value}'),
    ):
        with pytest.raises(SpecError) as refused:
            load(text)
        message = str(refused.value)
        assert 'env' in message
        assert 'table' in message
        assert _SECRET not in message
        assert '918273645' not in message


@pytest.mark.parametrize('load', _LOADERS)
def test_an_array_of_env_tables_is_refused(load: Callable) -> None:
    with pytest.raises(SpecError, match='table') as refused:
        load(_with_env(tail=f'\n[[env]]\nTOKEN = "{_SECRET}"\n'))
    assert _SECRET not in str(refused.value)


@pytest.mark.parametrize('load', _LOADERS)
def test_a_convoy_reference_expands_and_other_shell_forms_stay(load: Callable) -> None:
    text = _with_env(
        check='env = { PROBE = "${CONVOY_ORACLES}/probe $HOME %HOME% ${ a" }',
        tail='\n[env]\nFROM = "${CONVOY_ORACLES}"\n',
    )
    check = load(text, env={'CONVOY_ORACLES': '/oracles/proj'}).checks[0]
    assert dict(check.env) == {
        'FROM': '/oracles/proj',
        'PROBE': '/oracles/proj/probe $HOME %HOME% ${ a',
    }


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize(
    'value',
    [
        '${HOME}',
        f'head-${{{_SECRET.replace("-", "_")}}}-tail',
        f'${{CONVOY_X:-{_SECRET}}}',
        f'${{{_SECRET}}}',
        '${}',
        '${a${CONVOY_X}}',
        '${convoy_x}',
    ],
)
def test_any_other_reference_is_refused_without_being_quoted(load: Callable, value: str) -> None:
    for text in (
        _with_env(tail=f'\n[env]\nTOKEN = "{value}"\n'),
        _with_env(check=f'env = {{ TOKEN = "{value}" }}'),
    ):
        with pytest.raises(SpecError) as refused:
            load(text, env={'CONVOY_X': 'v', 'HOME': '/h'})
        message = str(refused.value)
        inside = value[value.index('${') + 2 : value.index('}')]
        assert not inside or inside not in message.replace('${CONVOY_*}', '')
        assert 'TOKEN' in message
        assert 'only ${CONVOY_*}' in message


@pytest.mark.parametrize('load', _LOADERS)
def test_an_unset_convoy_reference_names_the_variable_and_no_more(load: Callable) -> None:
    text = _with_env(check=f'env = {{ TOKEN = "{_SECRET}${{CONVOY_ABSENT}}" }}')
    with pytest.raises(SpecError) as refused:
        load(text, env={})
    message = str(refused.value)
    assert 'TOKEN' in message
    assert '${CONVOY_ABSENT}' in message
    assert 'not set' in message
    assert _SECRET not in message


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize('syntax', ['"', "'", '`', '$', '&', '|', '<', '>', '\n'])
def test_a_convoy_value_with_shell_syntax_is_refused_without_being_quoted(
    load: Callable, syntax: str
) -> None:
    text = _with_env(check='env = { TOKEN = "${CONVOY_DIR}" }')
    with pytest.raises(SpecError) as refused:
        load(text, env={'CONVOY_DIR': f'{_SECRET}{syntax}rm'})
    message = str(refused.value)
    assert 'TOKEN' in message
    assert '${CONVOY_DIR}' in message
    assert 'shell syntax' in message
    assert 'into a command' not in message  # an env value goes into no command
    assert _SECRET not in message


@pytest.mark.parametrize('load', _LOADERS)
def test_a_convoy_list_of_folders_is_taken_in_env_and_not_in_run_or_asset(load: Callable) -> None:
    """``;`` separates the folders of a list on Windows; a command would read it as its own."""
    env = {'CONVOY_DIRS': r'C:\tools;C:\more'}

    check = load(_with_env(check='env = { PATH = "${CONVOY_DIRS}" }'), env=env).checks[0]

    assert check.env['PATH'] == r'C:\tools;C:\more'
    for text in (
        VALID_TOML.replace('run = "python -m pytest -q"', 'run = "tool ${CONVOY_DIRS}"'),
        _with_env(check='asset = "${CONVOY_DIRS}"'),
    ):
        with pytest.raises(SpecError, match='shell syntax'):
            load(text, env=env)


@pytest.mark.parametrize('load', _LOADERS)
def test_a_reference_never_reads_a_name_that_env_sets(load: Callable) -> None:
    """Guards that ``${CONVOY_*}`` in ``run``, ``asset`` and ``env`` reads convoy's own
    environment alone, so a file cannot point a check at another oracle through ``[env]``."""
    check = 'env = { PROBE = "${CONVOY_ORACLES}/x" }\nasset = "${CONVOY_ORACLES}/z"'
    text = _with_env(check=check, tail='\n[env]\nCONVOY_ORACLES = "/file"\n').replace(
        'run = "python -m pytest -q"', 'run = "python ${CONVOY_ORACLES}/y"'
    )

    loaded = load(text, env={'CONVOY_ORACLES': '/host'}).checks[0]

    assert (loaded.env['PROBE'], loaded.run, loaded.asset) == (
        '/host/x',
        'python /host/y',
        '/host/z',
    )
    for only in ('env', 'asset', 'run'):
        referring = {
            'env': _with_env(check='env = { PROBE = "${CONVOY_ORACLES}" }'),
            'asset': _with_env(check='asset = "${CONVOY_ORACLES}"'),
            'run': VALID_TOML.replace(
                'run = "python -m pytest -q"', 'run = "python ${CONVOY_ORACLES}"'
            ),
        }[only] + '\n[env]\nCONVOY_ORACLES = "/file"\n'
        with pytest.raises(SpecError, match='not set'):
            load(referring, env={})


@pytest.mark.parametrize('load', _LOADERS)
@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('PATH', f'/{_SECRET}:$PATH'),
        ('PATH', f'/{_SECRET}:${{PATH}}'),
        ('Path', f'{_SECRET};%PATH%'),
        ('path', f'$path:/{_SECRET}'),
        ('PATH', '${CONVOY_LIST}'),
    ],
)
def test_a_path_that_means_to_extend_itself_is_refused(
    load: Callable, name: str, value: str
) -> None:
    env = {'CONVOY_LIST': f'{_SECRET};%Path%'}
    for where, text in (
        ('[env]', _with_env(tail=f"\n[env]\n{name} = '{value}'\n")),
        ('[[checks]][0].env', _with_env(check=f"env = {{ {name} = '{value}' }}")),
    ):
        with pytest.raises(SpecError) as refused:
            load(text, env=env)
        message = str(refused.value)
        assert f'{where}: {name!r}' in message
        assert 'replaces PATH whole' in message
        assert 'run' in message
        assert ("of check 'suite'" in message) is (where != '[env]')
        assert _SECRET not in message


@pytest.mark.parametrize('load', _LOADERS)
def test_what_only_looks_like_a_path_of_itself_loads(load: Callable) -> None:
    text = _with_env(
        check="env = { PATH = '/a:$PATHEXT:%PATHEXT%', MANPATH = '$PATH:%PATH%' }",
    )
    assert load(text).checks[0].env['MANPATH'] == '$PATH:%PATH%'


@pytest.mark.parametrize('load', _LOADERS)
def test_on_linux_a_variable_too_long_to_pass_is_refused_when_the_file_loads(
    load: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name, ``=``, value and the closing NUL in 131072 bytes pass; one byte more does not."""
    monkeypatch.setattr(spec_module.sys, 'platform', 'linux')
    fits = 'q' * (131_072 - 3)
    assert load(_with_env(tail=f'\n[env]\nT = "{fits}"\n')).checks[0].env['T'] == fits
    two_bytes_each = '\u00e9' * 65_535
    for value in (f'{fits}q', two_bytes_each):
        for where, text in (
            ('[env]', _with_env(tail=f'\n[env]\nT = "{value}"\n')),
            ('[[checks]][0].env', _with_env(check=f'env = {{ T = "{value}" }}')),
        ):
            with pytest.raises(SpecError) as refused:
                load(text)
            message = str(refused.value)
            assert f"{where}: 'T'" in message
            assert 'too long' in message
            assert 'qqqq' not in message
            assert '\u00e9' not in message


@pytest.mark.parametrize('load', _LOADERS)
def test_elsewhere_a_long_variable_loads(load: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guards that the limit is Linux's alone."""
    monkeypatch.setattr(spec_module.sys, 'platform', 'win32')
    long = 'q' * 200_000
    assert load(_with_env(tail=f'\n[env]\nT = "{long}"\n')).checks[0].env['T'] == long


@pytest.mark.parametrize('load', _LOADERS)
def test_env_under_series_is_told_with_where_it_is_read(load: Callable) -> None:
    text = VALID_TOML.replace('version = "1"\n', f'version = "1"\nenv = {{ T = "{_SECRET}" }}\n')
    loaded = load(text)
    advisories = (
        loaded.advisories
        if isinstance(loaded, spec_module.GateSpec)
        else spec_module.unread_key_advisories(text)
    )

    [told] = advisories

    assert (told.kind, told.where) == ('spec', '[series]')
    assert "'env'" in told.message
    assert '[env]' in told.message
    assert '[[checks]]' in told.message
    assert _SECRET not in told.message
    assert dict(loaded.checks[0].env) == {}


@pytest.mark.parametrize('load', _LOADERS)
def test_a_value_the_system_cannot_encode_is_refused_when_the_file_loads(
    load: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found at load, so that no run has started an agent, or paid for one, before it is told."""
    real = os.fsencode

    def fsencode(value: str) -> bytes:
        if 'cannot-encode' in value:
            raise UnicodeEncodeError('ascii', value, 0, 1, 'ordinal not in range(128)')
        return real(value)

    monkeypatch.setattr(spec_module.os, 'fsencode', fsencode)
    written = f'"{_SECRET}-cannot-encode"'
    for where, text in (
        ('[env]', _with_env(tail=f'\n[env]\nTOKEN = {written}\n')),
        ('[[checks]][0].env', _with_env(check=f'env = {{ TOKEN = {written} }}')),
        ('[[checks]][0].env', _with_env(check='env = { TOKEN = "${CONVOY_DIR}" }')),
    ):
        with pytest.raises(SpecError) as refused:
            load(text, env={'CONVOY_DIR': f'{_SECRET}-cannot-encode'})
        shown = ''.join(traceback.format_exception(refused.value))
        assert f"{where}: 'TOKEN' cannot be written" in str(refused.value)
        assert _SECRET not in shown
        assert refused.value.__context__ is None


def test_a_toml_error_on_an_env_line_does_not_quote_the_value() -> None:
    """Guards what the TOML reader does today: its error is wrapped as it stands, so a reader
    that quoted the line would put a value in the message."""
    for line in (f'TOKEN = "{_SECRET}', f'TOKEN = {_SECRET}', f'TOKEN = "{_SECRET}" x'):
        for load in _LOADERS:
            with pytest.raises(SpecError) as refused:
                load(_with_env(tail=f'\n[env]\n{line}\n'))
            assert _SECRET not in ''.join(traceback.format_exception(refused.value))


def _planted(load: Callable):
    return load(
        _with_env(
            check=f'env = {{ OWN = "{_SECRET}-own" }}', tail=f'\n[env]\nFILE = "{_SECRET}-file"\n'
        )
    )


@pytest.mark.parametrize('load', _LOADERS)
def test_no_repr_shows_an_env_value(load: Callable) -> None:
    loaded = _planted(load)
    for shown in (loaded, loaded.checks, loaded.checks[0], loaded.checks[0].env):
        for text in (repr(shown), str(shown), f'{shown!r}'):
            assert _SECRET not in text
    assert 'OWN' in repr(loaded.checks[0])


@pytest.mark.parametrize('load', _LOADERS)
def test_a_failed_comparison_shows_no_env_value(load: Callable) -> None:
    loaded = _planted(load)
    other = load(_with_env(tail=f'\n[env]\nFILE = "{_SECRET}-other"\n'))
    for left, right in (
        (loaded.checks[0], other.checks[0]),
        (loaded.checks[0].env, other.checks[0].env),
        (loaded, other),
    ):
        with pytest.raises(AssertionError) as failed:
            assert left == right
        assert _SECRET not in str(failed.value)


def test_a_check_with_an_env_is_hashable_and_compares_by_it() -> None:
    one = Check(name='a', run='x', blocking=True, env={'B': '2', 'A': '1'})
    same = Check(name='a', run='x', blocking=True, env={'A': '1', 'B': '2'})
    other = Check(name='a', run='x', blocking=True, env={'A': '1', 'B': '3'})
    assert one == same
    assert hash(one) == hash(same)
    assert one != other
    assert one != Check(name='a', run='x', blocking=True)


def test_a_check_s_env_cannot_be_changed_through_the_mapping_it_was_built_from() -> None:
    given = {'A': '1'}
    check = Check(name='a', run='x', blocking=True, env=given)
    given['A'] = '2'
    assert dict(check.env) == {'A': '1'}


def test_env_is_a_name_convoy_reads() -> None:
    text = _with_env(check='env = { A = "1" }', tail='\n[env]\nB = "2"\n')
    assert load_gate_spec(text).advisories == ()
    assert spec_module.unread_key_advisories(text) == ()


def test_the_dump_writes_each_check_s_merged_env_with_its_values() -> None:
    series = _planted(load_series)
    dumped = tomllib.loads(dump_series(series))
    assert 'env' not in dumped
    assert [table.get('env') for table in dumped['checks']] == [
        {'FILE': f'{_SECRET}-file', 'OWN': f'{_SECRET}-own'},
        {'FILE': f'{_SECRET}-file'},
    ]
    assert load_series(dump_series(series)) == series
    spec = _planted(load_gate_spec)
    assert load_gate_spec(dump_gate_spec(spec)) == spec
    assert 'env' not in tomllib.loads(dump_series(load_series(VALID_TOML)))['checks'][0]


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_each_check_resolves_its_own_phases_from(
    load: Callable[[str], Series | GateSpec],
) -> None:
    second = '\n[[checks]]\nname = "last"\nrun = "true"\nblocking = true\nphases_from = "c"'
    text = _from_file('phases_from = "b"' + second)

    assert [check.phases for check in load(text).checks] == [('b', 'c'), ('c',)]


# --- phases_from and depends_on: no PR that follows may go ungated --------------------------


def _graph(*prs: tuple[str, str] | tuple[str, str, tuple[str, ...]]) -> str:
    """``[[prs]]`` tables of ``(id, phase)`` or ``(id, phase, depends_on)``."""
    tables = []
    for pr_id, phase, *rest in prs:
        depends_on = ', '.join(f'"{dependency}"' for dependency in (rest[0] if rest else ()))
        tables.append(_pr_tables((pr_id, phase)) + f'depends_on = [{depends_on}]\n')
    return ''.join(tables)


def _graph_file(check: str, *prs: tuple[str, str] | tuple[str, str, tuple[str, ...]]) -> str:
    return _from_file(check, prs=()) + _graph(*prs)


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_pr_that_follows_a_reached_one_without_being_gated_is_refused(
    load: Callable[[str], object],
) -> None:
    """The file puts pr-c first, and a run puts it after pr-b."""
    text = _graph_file('phases_from = "b"', ('pr-c', 'c', ('pr-b',)), ('pr-a', 'a'), ('pr-b', 'b'))

    with pytest.raises(SpecError) as refused:
        load(text)

    message = str(refused.value)
    assert "[[checks]] 'later'" in message
    assert "[[prs]] 'pr-c' (phase 'c')" in message
    assert "follows 'pr-b'" in message
    assert "Move the [[prs]] table of 'pr-c' after that of 'pr-b'" in message
    assert "list 'c' in the check's phases" in message
    assert "drop phases_from and list the wanted tags in 'phases'" in message
    assert "the gate then forgets that PR's phase unless a check lists it" in message
    assert 'or another check keeps phases_from' in message


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
@pytest.mark.parametrize(
    'prs',
    [
        (('pr-d', 'd', ('pr-x',)), ('pr-x', 'x', ('pr-b',)), ('pr-b', 'b')),
        # The PR between them is gated by sharing a later tag; the one after it is not.
        (('pr-d', 'd', ('pr-m',)), ('pr-m', 'c', ('pr-b',)), ('pr-b', 'b'), ('pr-c', 'c')),
    ],
    ids=['through an ungated one', 'through a gated one'],
)
def test_the_refusal_follows_depends_on_through_other_prs(
    load: Callable[[str], object], prs: tuple[tuple[str, str, tuple[str, ...]], ...]
) -> None:
    with pytest.raises(SpecError, match=r"'pr-d' \(phase 'd'\).*follows 'pr-b'"):
        load(_graph_file('phases_from = "b"', *prs))


@pytest.mark.parametrize(
    ('check', 'prs', 'expected'),
    [
        ('phases_from = "b"', (('pr-c', 'c', ('pr-a',)), ('pr-a', 'a'), ('pr-b', 'b')), ('b',)),
        (
            'phases = ["c"]\nphases_from = "b"',
            (('pr-c', 'c', ('pr-b',)), ('pr-a', 'a'), ('pr-b', 'b')),
            ('c', 'b'),
        ),
        (
            'phases_from = "b"',
            (('pr-e', 'c', ('pr-b',)), ('pr-a', 'a'), ('pr-b', 'b'), ('pr-c', 'c')),
            ('b', 'c'),
        ),
        # A reached PR that runs before the named phase: its red is loud.
        (
            'phases_from = "b"',
            (('pr-a', 'a'), ('pr-b', 'b', ('pr-c',)), ('pr-c', 'c')),
            ('b', 'c'),
        ),
    ],
    ids=['follows nothing reached', 'listed', 'shared tag', 'reached runs earlier'],
)
def test_phases_from_loads_when_no_follower_goes_ungated(
    check: str,
    prs: tuple[tuple[str, str] | tuple[str, str, tuple[str, ...]], ...],
    expected: tuple[str, ...],
) -> None:
    assert _resolved(_graph_file(check, *prs)) == (expected, expected)


def test_an_unknown_depends_on_id_is_still_the_series_loader_s_to_refuse() -> None:
    text = _graph_file('phases_from = "b"', ('pr-a', 'a', ('ghost',)), ('pr-b', 'b'))

    with pytest.raises(SpecError, match="depends_on 'ghost' is not a defined PR id"):
        load_series(text)


@st.composite
def _pr_graphs(draw: st.DrawFn) -> tuple[str, str, str]:
    """A file with an acyclic ``[[prs]]`` graph in any file order, and the phase named.

    The third part is what its refusal must say when it has to be refused; a drawn file may
    load or not, so it is empty.
    """
    count = draw(st.integers(min_value=1, max_value=6))
    phases = draw(st.lists(st.sampled_from('abcd'), min_size=count, max_size=count))
    # An edge goes from a lower rank to a higher one, whatever the order of the file.
    rank = draw(st.permutations(range(count)))
    prs = []
    for index in range(count):
        earlier = [f'pr-{other}' for other in range(count) if rank[other] < rank[index]]
        depends_on = draw(st.lists(st.sampled_from(earlier), unique=True)) if earlier else []
        prs.append((f'pr-{index}', phases[index], tuple(depends_on)))
    start = draw(st.sampled_from(phases))
    listed = draw(st.lists(st.sampled_from(phases), unique=True, max_size=2))
    written = ', '.join(f'"{phase}"' for phase in listed)
    return _graph_file(f'phases = [{written}]\nphases_from = "{start}"', *prs), start, ''


@settings(max_examples=300)
@given(_pr_graphs())
# A PR written first that a run puts after a reached one: drawn only by chance.
@example(
    (
        _graph_file('phases_from = "b"', ('pr-0', 'c', ('pr-2',)), ('pr-1', 'a'), ('pr-2', 'b')),
        'b',
        "follows 'pr-2'",
    )
)
def test_no_pr_that_runs_after_the_named_phase_is_ungated(drawn: tuple[str, str, str]) -> None:
    text, start, refusal = drawn
    if refusal:
        with pytest.raises(SpecError, match=refusal):
            load_series(text)
        return
    try:
        series = load_series(text)
    except SpecError:
        return
    run_order = order(series.prs)
    named = next(pr for pr in series.prs if pr.phase == start)

    after = run_order[run_order.index(named) :]

    assert all(checks_for(series.checks, pr) for pr in after)


# --- phases_from: the phases [[prs]] declares are known to the gate -------------------------


def test_a_gate_spec_with_phases_from_knows_the_phases_of_the_prs() -> None:
    spec = load_gate_spec(_from_file('phases_from = "b"'))

    assert spec.pr_phases == ('a', 'b', 'c')
    assert load_series(_from_file('phases_from = "b"')).pr_phases == ('a', 'b', 'c')
    reloaded = load_gate_spec(dump_gate_spec(spec))
    assert reloaded == spec
    assert hash(reloaded) == hash(spec)


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_another_check_with_phases_from_keeps_the_phase_of_a_pr_left_out(
    load: Callable[[str], Series | GateSpec],
) -> None:
    """The check that dropped the key lists 'b' alone, and no check lists 'a'."""
    other = '\n[[checks]]\nname = "last"\nrun = "true"\nblocking = true\nphases_from = "b"'

    assert load(_from_file('phases = ["b"]' + other)).pr_phases == ('a', 'b', 'c')


def test_a_file_without_phases_from_declares_no_phase_through_its_prs() -> None:
    assert load_gate_spec(_from_file('phases = ["b"]')).pr_phases == ()
    assert load_series(_from_file('phases = ["b"]')).pr_phases == ()


def test_a_blank_pr_phase_is_not_a_known_tag() -> None:
    text = _graph_file('phases_from = "b"', ('pr-blank', ' '), ('pr-b', 'b'))

    assert load_gate_spec(text).pr_phases == ('b',)


# --- phases_from: a misspelt tag in another check ------------------------------------------


def _with_a_misspelt_tag(later: str = 'phases_from = "z"') -> str:
    """Three checks and two PRs; ``api-contract`` lists a tag no PR declares."""
    checks = ''.join(
        f'[[checks]]\nname = "{name}"\nrun = "true"\nblocking = true\n{extra}\n'
        for name, extra in (('suite', ''), ('api-contract', 'phases = ["apii"]'), ('later', later))
    )
    head = VALID_TOML.split('[[checks]]')[0]
    return head + checks + _pr_tables(('pr-api', 'api'), ('pr-z', 'z'))


def test_the_gate_loader_refuses_a_tag_no_pr_declares_in_pre_flight_s_words() -> None:
    """The phases of ``[[prs]]`` are known to the gate with ``phases_from``, so asking for
    ``api`` would run ``suite`` alone and be green, the misspelt check never missed."""
    [problem] = check_phases(load_series(_with_a_misspelt_tag()))
    with pytest.raises(SpecError) as refused:
        load_gate_spec(_with_a_misspelt_tag())

    assert str(refused.value) == f"[[checks]] 'api-contract': {problem.message}"
    assert "phases ['apii'] match no [[prs]].phase of this file" in problem.message
    assert 'correct the spelling, or declare a [[prs]] with that phase' in problem.message
    assert "declared phases: 'api', 'z'" in problem.message


@pytest.mark.parametrize(
    ('listed', 'gates_nothing'),
    [('["apii"]', True), ('["apii", "z"]', False)],
    ids=['no phase of the check exists', 'one of them does'],
)
def test_a_check_is_said_to_gate_nothing_only_when_none_of_its_phases_exists(
    listed: str, gates_nothing: bool
) -> None:
    text = _with_a_misspelt_tag(later='phases_from = "z"').replace('["apii"]', listed)

    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)

    assert ('would gate nothing' in str(refused.value)) is gates_nothing


def test_the_phases_in_the_refusal_are_told_apart_by_their_spaces() -> None:
    text = _from_file(
        'phases_from = "z"\n[[checks]]\nname = "api"\nrun = "true"\nblocking = true\n'
        'phases = ["api"]',
        (('pr-api', 'api '), ('pr-z', 'z')),
    )

    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)

    assert "phases ['api'] match no [[prs]].phase" in str(refused.value)
    assert "declared phases: 'api ', 'z'" in str(refused.value)


def test_a_file_without_prs_is_told_so_before_any_tag_is_judged() -> None:
    text = _from_file(
        'phases_from = "api"\n[[checks]]\nname = "contract"\nrun = "true"\nblocking = true\n'
        'phases = ["api"]',
        prs=(),
    )

    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)

    assert "[[checks]] 'later'" in str(refused.value)
    assert 'the file has no [[prs]]' in str(refused.value)


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_misspelt_tag_of_the_check_with_phases_from_is_told_as_such(
    load: Callable[[str], object],
) -> None:
    """Told before the followers: the tag is the fault, not the PR it would leave out."""
    text = _graph_file(
        'phases = ["apii"]\nphases_from = "z"', ('pr-api', 'api', ('pr-z',)), ('pr-z', 'z')
    )

    with pytest.raises(SpecError) as refused:
        load(text)

    message = str(refused.value)
    assert "[[checks]] 'later': phases ['apii'] match no [[prs]].phase" in message
    assert 'would gate nothing' not in message


def test_without_phases_from_the_gate_loader_judges_no_tag_against_the_prs() -> None:
    text = _with_a_misspelt_tag(later='phases = ["z"]')

    assert load_gate_spec(text).checks[1].phases == ('apii',)


# --- phases_from: the graph of [[prs]] is judged first -------------------------------------


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
@pytest.mark.parametrize(
    ('check', 'prs', 'said'),
    [
        (
            'phases_from = "b"',
            (('pr-a', 'a', ('pr-x',)), ('pr-x', 'a', ('pr-a',)), ('pr-b', 'b')),
            "dependency cycle among PRs: ['pr-a', 'pr-x']",
        ),
        (
            'phases_from = "b"',
            (('pr-a', 'a', ('pr-a',)), ('pr-b', 'b')),
            "dependency cycle among PRs: ['pr-a']",
        ),
        (
            'phases_from = "b"',
            (('pr-x', 'x', ('pr-y', 'pr-b')), ('pr-y', 'x', ('pr-x',)), ('pr-b', 'b')),
            "dependency cycle among PRs: ['pr-x', 'pr-y']",
        ),
        ('phases_from = "b"', (('pr-b', 'a'), ('pr-b', 'b')), "duplicate PR id 'pr-b'"),
        # Before anything is resolved: the value of phases_from is not looked at yet.
        (
            'phases_from = "nowhere"',
            (('pr-a', 'a', ('pr-a',)), ('pr-b', 'b')),
            "dependency cycle among PRs: ['pr-a']",
        ),
    ],
    ids=['cycle', 'itself', 'cycle after a reached PR', 'duplicate id', 'before the value'],
)
def test_a_broken_graph_is_refused_before_phases_from_is_resolved(
    load: Callable[[str], object],
    check: str,
    prs: tuple[tuple[str, str] | tuple[str, str, tuple[str, ...]], ...],
    said: str,
) -> None:
    with pytest.raises(SpecError) as refused:
        load(_graph_file(check, *prs))

    assert str(refused.value) == said


def test_a_misspelt_id_in_depends_on_is_refused_by_the_gate_loader() -> None:
    """Read as no dependency, it made a follower invisible and the gate green."""
    text = _graph_file('phases_from = "b"', ('pr-c', 'c', ('pr-bee',)), ('pr-b', 'b'))

    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)

    assert str(refused.value) == "PR 'pr-c': unknown dependency 'pr-bee'"


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_without_phases_from_a_cycle_loads(load: Callable[[str], object]) -> None:
    """A series with one stays a ``dag`` problem of pre-flight; a gate does not look."""
    load(_graph_file('', ('pr-a', 'a', ('pr-b',)), ('pr-b', 'b', ('pr-a',))))


# --- phases_from: what a follower is told, and who it is refused for -----------------------


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_follower_with_a_blank_phase_is_told_to_give_it_one(
    load: Callable[[str], object],
) -> None:
    text = _graph_file('phases_from = "b"', ('pr-blank', ' ', ('pr-b',)), ('pr-b', 'b'))

    with pytest.raises(SpecError) as refused:
        load(text)

    message = str(refused.value)
    assert "[[prs]] 'pr-blank' has a blank phase; give it one" in message
    assert 'Move' not in message
    assert 'list' not in message


@pytest.mark.parametrize('load', [load_series, load_gate_spec])
def test_a_check_that_does_not_block_refuses_no_follower(load: Callable[[str], object]) -> None:
    """A red of it stops no integration, so no PR is left ungated by it."""
    prs = (('pr-c', 'c', ('pr-b',)), ('pr-a', 'a'), ('pr-b', 'b'))
    text = _graph_file('phases_from = "b"', *prs).replace(
        'name = "later"\nrun = "true"\nblocking = true',
        'name = "later"\nrun = "true"\nblocking = false',
    )

    assert load(text).checks[0].phases == ('b',)


# --- the schema stamp ---------------------------------------------------------------------

_STAMP = 'convoy_schema = 1'

# (what goes into the check, what goes after it, the unknown name, the key it was meant to be)
_DEFECTS = [
    pytest.param(
        '', '[governance]\ntimeout_second = 5', 'timeout_second', 'timeout_seconds', id='governance'
    ),
    pytest.param('blockng = true', '', 'blockng', 'blocking', id='check'),
    pytest.param(
        '', '[gouvernance]\ntimeout_seconds = 5', 'gouvernance', 'governance', id='top-level table'
    ),
    pytest.param('', '[[prs]]\nphse = "a"', 'phse', 'phase', id='prs'),
]


@pytest.mark.parametrize(('check', 'tail', 'name', 'near'), _DEFECTS)
def test_a_stamped_gate_file_refuses_an_unknown_name_and_says_the_nearest(
    check: str, tail: str, name: str, near: str
) -> None:
    with pytest.raises(SpecError) as refused:
        load_gate_spec(_gate_file(top=_STAMP, check=check, tail=tail))
    assert repr(name) in str(refused.value)
    assert f'did you mean {near!r}?' in str(refused.value)


@pytest.mark.parametrize('load', [load_gate_spec, load_series])
def test_a_stamped_file_refuses_an_unknown_key_under_series(load: Callable[[str], object]) -> None:
    text = f'{_STAMP}\n{VALID_TOML}'.replace('version = "1"', 'version = "1"\nversio = "2"')
    with pytest.raises(SpecError, match="'versio'.*did you mean 'version'"):
        load(text)


@pytest.mark.parametrize(
    'table',
    ['branches', 'paths', 'review', 'governance', 'governance.budgets', 'governance.tools'],
)
def test_a_stamped_series_refuses_an_unknown_key_in_every_table_the_run_reads(table: str) -> None:
    text = f'{_STAMP}\n{VALID_TOML}'.replace(f'[{table}]\n', f'[{table}]\ncolour = 1\n')
    with pytest.raises(SpecError) as refused:
        load_series(text)
    assert f'[{table}]' in str(refused.value)
    assert "'colour'" in str(refused.value)


@pytest.mark.parametrize(
    'tail',
    ['[extra]\nowner = "me"', '[extra.deep]\nx = 1', '[[extra.list]]\nx = 1', '[[extra]]\nx = 1'],
    ids=['table', 'table in it', 'array in it', 'array of tables'],
)
@pytest.mark.parametrize(
    ('load', 'base'),
    [(load_gate_spec, _gate_file()), (load_series, VALID_TOML)],
    ids=['gate', 'series'],
)
def test_a_stamped_file_keeps_another_tool_s_tables_under_extra(
    load: Callable[[str], object], base: str, tail: str
) -> None:
    assert load(f'{_STAMP}\n{base}\n{tail}\n') == load(base)


@pytest.mark.parametrize('value', ['5', '"text"', 'true', '[]', '[1]'])
@pytest.mark.parametrize(
    ('load', 'base'),
    [(load_gate_spec, _gate_file()), (load_series, VALID_TOML)],
    ids=['gate', 'series'],
)
def test_a_stamped_file_refuses_an_extra_that_is_not_a_table(
    load: Callable[[str], object], base: str, value: str
) -> None:
    with pytest.raises(SpecError, match=re.escape('[extra] is a table')):
        load(f'{_STAMP}\nextra = {value}\n{base}')


_STAMP_PLACE = 'convoy reads the stamp only at the top of the file, above the first table'


def test_a_stamp_under_series_of_an_unstamped_file_is_told_where_it_is_read() -> None:
    text = _gate_file().replace('id = "unread"', f'id = "unread"\n{_STAMP}')
    [line] = _told(text, 'convoy_schema')
    assert line.startswith('[series]: ')
    assert _STAMP_PLACE in line


@pytest.mark.parametrize('load', [load_gate_spec, load_series])
def test_a_stamp_under_series_of_a_stamped_file_is_refused_with_where_it_is_read(
    load: Callable[[str], object],
) -> None:
    text = f'{_STAMP}\n{VALID_TOML}'.replace('version = "1"', f'version = "1"\n{_STAMP}')
    with pytest.raises(SpecError, match=f"'convoy_schema'.*{_STAMP_PLACE}"):
        load(text)


def test_the_names_a_file_s_author_chooses_are_not_unknown_in_a_stamped_file() -> None:
    digest = '0' * 64
    check = f'env = {{ ANY_NAME = "1" }}\npins = {{ "held.py" = "{digest}" }}'
    text = _gate_file(top=f'{_STAMP}\n[env]\nANOTHER = "2"', check=check)
    assert load_gate_spec(text).advisories == ()
    series = VALID_TOML.replace(
        'timeout_seconds = 1800', 'timeout_seconds = 1800\ntier_models = { mine = "m" }'
    )
    load_series(f'{_STAMP}\n{series}')


def test_an_unstamped_gate_file_with_the_three_defects_loads_with_three_advisories() -> None:
    text = _gate_file(
        check='blockng = true',
        tail='[governance]\ntimeout_second = 5\n\n[notes]\nowner = "me"',
    )
    spec = load_gate_spec(text)

    assert spec == load_gate_spec(_gate_file())
    assert [advisory.kind for advisory in spec.advisories] == ['spec', 'spec', 'spec']
    for advisory, name in zip(spec.advisories, ('notes', 'timeout_second', 'blockng'), strict=True):
        assert repr(name) in advisory.message


@pytest.mark.parametrize('load', [load_gate_spec, load_series])
def test_a_file_with_a_newer_stamp_is_refused_with_both_versions(
    load: Callable[[str], object],
) -> None:
    newer = spec_module.CONVOY_SCHEMA + 1
    with pytest.raises(SpecError) as refused:
        load(f'convoy_schema = {newer}\nanything = 1\n{VALID_TOML}')
    assert f'convoy_schema = {newer}' in str(refused.value)
    assert f'up to {spec_module.CONVOY_SCHEMA}' in str(refused.value)


@pytest.mark.parametrize('value', ['0', '-1', 'true', '"1"', '1.0'])
@pytest.mark.parametrize('load', [load_gate_spec, load_series])
def test_a_stamp_that_is_no_version_is_refused(load: Callable[[str], object], value: str) -> None:
    with pytest.raises(SpecError, match='convoy_schema'):
        load(f'convoy_schema = {value}\n{VALID_TOML}')


@pytest.mark.parametrize(
    ('load', 'base'),
    [(load_gate_spec, _gate_file()), (load_series, VALID_TOML)],
    ids=['gate', 'series'],
)
def test_a_key_that_ships_with_the_stamp_is_refused_in_a_file_without_it(
    load: Callable[[str], object], base: str
) -> None:
    with pytest.raises(SpecError) as refused:
        load(f'{base}\n[extra]\nx = 1\n')
    assert "'extra'" in str(refused.value)
    assert f'add the top-level key convoy_schema = {spec_module.CONVOY_SCHEMA}' in str(
        refused.value
    )


@pytest.mark.parametrize('load', [load_gate_spec, load_series])
def test_a_later_key_registered_with_the_stamp_is_refused_in_a_file_without_it(
    load: Callable[[str], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What adding a later key takes: a known name and an entry of the register."""
    known = dict(spec_module._KNOWN_KEYS)
    known['[[checks]]'] = known['[[checks]]'] | {'later'}
    monkeypatch.setattr(spec_module, '_KNOWN_KEYS', known)
    monkeypatch.setattr(
        spec_module, '_STAMPED_KEYS', spec_module._STAMPED_KEYS | {('[[checks]]', 'later')}
    )
    text = VALID_TOML.replace('name = "suite"', 'name = "suite"\nlater = 1')

    with pytest.raises(SpecError, match="'later'.*convoy_schema = 1"):
        load(text)
    load(f'{_STAMP}\n{text}')


# Every key a file without the stamp may hold. The list is closed: see the test below.
# convoy_schema is the stamp itself.
_KEYS_WITHOUT_THE_STAMP = {
    ('', 'convoy_schema'),
    ('', 'series'),
    ('', 'branches'),
    ('', 'paths'),
    ('', 'governance'),
    ('', 'review'),
    ('', 'env'),
    ('', 'checks'),
    ('', 'prs'),
    ('[series]', 'id'),
    ('[series]', 'version'),
    ('[series]', 'spec_path'),
    ('[series]', 'spec_sha256'),
    ('[branches]', 'base'),
    ('[branches]', 'integration'),
    ('[paths]', 'prompts'),
    ('[paths]', 'outputs'),
    ('[governance]', 'effort'),
    ('[governance]', 'permission_mode'),
    ('[governance]', 'timeout_seconds'),
    ('[governance]', 'budgets'),
    ('[governance]', 'tools'),
    ('[governance]', 'model'),
    ('[governance]', 'tier'),
    ('[governance]', 'tier_models'),
    ('[governance.budgets]', 'implementation'),
    ('[governance.budgets]', 'review'),
    ('[governance.budgets]', 'fix'),
    ('[governance.tools]', 'implementation'),
    ('[governance.tools]', 'review'),
    ('[governance.tools]', 'fix'),
    ('[review]', 'blocking'),
    ('[review]', 'max_fix_attempts'),
    ('[[checks]]', 'name'),
    ('[[checks]]', 'run'),
    ('[[checks]]', 'blocking'),
    ('[[checks]]', 'independent'),
    ('[[checks]]', 'asset'),
    ('[[checks]]', 'repair_hint'),
    ('[[checks]]', 'phases'),
    ('[[checks]]', 'phases_from'),
    ('[[checks]]', 'env'),
    ('[[checks]]', 'timeout_seconds'),
    ('[[checks]]', 'pins'),
    ('[[prs]]', 'id'),
    ('[[prs]]', 'branch'),
    ('[[prs]]', 'prompt'),
    ('[[prs]]', 'phase'),
    ('[[prs]]', 'depends_on'),
    ('[[prs]]', 'model'),
    ('[[prs]]', 'tier'),
    ('[[prs]]', 'effort'),
}


def test_no_key_is_added_to_what_a_file_without_the_stamp_may_hold() -> None:
    known = {(table, name) for table, names in spec_module._KNOWN_KEYS.items() for name in names}
    held = known - spec_module._STAMPED_KEYS

    assert held == _KEYS_WITHOUT_THE_STAMP, (
        f'{sorted(held ^ _KEYS_WITHOUT_THE_STAMP)}: a new key goes in _STAMPED_KEYS of '
        'core/spec.py, so that a file without the stamp refuses it, and never in this list'
    )


_CHECK_TABLE = 'name = "lint"\nrun = "x"\nblocking = true'


@pytest.mark.parametrize('header', ['[[check]]', '[check]'])
@pytest.mark.parametrize('top', ['', _STAMP], ids=['unstamped', 'stamped'])
@pytest.mark.parametrize(
    'base',
    [
        _gate_file(),
        '[series]\nid = "none"\n',
        _gate_file(tail='[[prs]]\nid = "p"'),
        '[series]\nid = "none"\n[[prs]]\nid = "p"\n',
        '',
    ],
    ids=['beside checks', 'alone', 'with prs', 'alone with prs', 'nothing else'],
)
def test_the_gate_refuses_a_top_level_check_table_and_names_checks(
    header: str, top: str, base: str
) -> None:
    with pytest.raises(SpecError, match=re.escape('[[checks]]')) as refused:
        load_gate_spec(f'{top}\n{base}\n{header}\n{_CHECK_TABLE}\n')
    assert "'check'" in str(refused.value)


@pytest.mark.parametrize('header', ['[[check]]', '[check]'])
def test_the_run_neither_refuses_nor_tells_a_check_table_without_the_stamp(header: str) -> None:
    text = f'{VALID_TOML}\n{header}\n{_CHECK_TABLE}\n'
    assert load_series(text) == load_series(VALID_TOML)


@pytest.mark.parametrize('header', ['[[check]]', '[check]'])
def test_the_run_refuses_a_check_table_in_a_stamped_file(header: str) -> None:
    with pytest.raises(SpecError, match=re.escape('[[checks]]')):
        load_series(f'{_STAMP}\n{VALID_TOML}\n{header}\n{_CHECK_TABLE}\n')


def test_a_top_level_key_named_check_is_not_a_table() -> None:
    [line] = _told(_gate_file(top='check = 1'), 'check')
    assert 'top-level key' in line


@pytest.mark.parametrize(
    'dumped',
    [dump_gate_spec(load_gate_spec(_gate_file())), dump_series(load_series(VALID_TOML))],
    ids=['gate', 'series'],
)
def test_a_dump_carries_the_stamp(dumped: str) -> None:
    assert tomllib.loads(dumped)['convoy_schema'] == spec_module.CONVOY_SCHEMA


def test_a_file_nested_too_deep_is_a_fault_to_tell_before_the_loaders() -> None:
    nested = 'zz = ' + '[' * 3000 + ']' * 3000

    assert 'nested too deep' in spec_module.gate_file_fault(_gate_file(top=nested))


@pytest.mark.parametrize('load', [load_gate_spec, load_series])
@pytest.mark.parametrize(
    ('line', 'hint'),
    [(_STAMP, _STAMP_PLACE), ('env = { A = "1" }', 'Variables go in the top-level [env] table')],
    ids=['stamp', 'env'],
)
def test_a_hint_of_a_series_key_is_given_only_when_that_key_is_the_one_refused(
    load: Callable[[str], object], line: str, hint: str
) -> None:
    """Of two unknown keys the first by name is the one refused, here ``colour``."""
    text = f'{_STAMP}\n{VALID_TOML}'.replace('version = "1"', f'version = "1"\ncolour = 1\n{line}')
    with pytest.raises(SpecError) as refused:
        load(text)
    assert "'colour'" in str(refused.value)
    assert hint not in str(refused.value)


_CLASS_KEYS = 'requires = ["git", "uv"]\nenvironment_exit_codes = [9, -1]\n'


def _stamped_gate(more: str) -> str:
    return (
        'convoy_schema = 1\n[series]\nid = "s"\n'
        f'[[checks]]\nname = "c"\nrun = "exit 0"\nblocking = true\n{more}'
    )


def test_a_check_states_the_commands_it_needs_and_the_codes_of_the_environment() -> None:
    (check,) = load_gate_spec(_stamped_gate(_CLASS_KEYS), env={}).checks
    assert (check.requires, check.environment_exit_codes) == (('git', 'uv'), (9, -1))
    spec = load_gate_spec(_stamped_gate(_CLASS_KEYS), env={})
    assert load_gate_spec(dump_gate_spec(spec), env={}) == spec


@pytest.mark.parametrize(
    'line',
    [
        'requires = "git"',
        'requires = [""]',
        'requires = [1]',
        'environment_exit_codes = 9',
        'environment_exit_codes = ["9"]',
        'environment_exit_codes = [true]',
    ],
)
def test_a_wrong_value_of_a_class_key_is_refused(line: str) -> None:
    with pytest.raises(SpecError, match=line.split()[0]):
        load_gate_spec(_stamped_gate(line + '\n'), env={})


def test_a_0_among_the_exit_codes_of_the_environment_is_refused() -> None:
    with pytest.raises(SpecError, match=r"'environment_exit_codes'.*a 0 is a green"):
        load_gate_spec(_stamped_gate('environment_exit_codes = [9, 0]\n'), env={})


@pytest.mark.parametrize('line', ['requires = ["git"]', 'environment_exit_codes = [9]'])
def test_a_class_key_is_refused_in_a_file_without_the_stamp(line: str) -> None:
    text = _stamped_gate(line + '\n').replace('convoy_schema = 1\n', '')
    with pytest.raises(SpecError, match='convoy_schema'):
        load_gate_spec(text, env={})


_GATE_TABLE = '[gate]\nrepeat_after_kill = 3\n'


def test_a_file_states_the_repeats_of_a_killed_and_of_an_unsteady_check() -> None:
    spec = load_gate_spec(_stamped_gate('reruns = 2\n' + _GATE_TABLE), env={})
    assert (spec.repeat_after_kill, spec.checks[0].reruns) == (3, 2)
    assert load_gate_spec(dump_gate_spec(spec), env={}) == spec
    bare = load_gate_spec(_stamped_gate(''), env={})
    assert (bare.repeat_after_kill, bare.checks[0].reruns) == (1, 0)
    assert '[gate]' not in dump_gate_spec(bare)


def test_a_series_keeps_its_gate_table_through_a_dump() -> None:
    text = 'convoy_schema = 1\n' + VALID_TOML + _GATE_TABLE
    series = load_series(text)
    assert series.repeat_after_kill == 3
    assert load_series(dump_series(series)) == series


@pytest.mark.parametrize('value', ['4', '-1', 'true', '"1"', '1.5'])
@pytest.mark.parametrize(
    'line', ['reruns = {}\n', '[gate]\nrepeat_after_kill = {}\n'], ids=['reruns', 'repeat']
)
def test_a_number_of_repeats_outside_0_to_3_is_refused(line: str, value: str) -> None:
    with pytest.raises(SpecError, match='from 0 to 3'):
        load_gate_spec(_stamped_gate(line.format(value)), env={})


@pytest.mark.parametrize('more', ['reruns = 1\n', _GATE_TABLE])
def test_a_repeat_key_is_refused_in_a_file_without_the_stamp(more: str) -> None:
    text = _stamped_gate(more).replace('convoy_schema = 1\n', '')
    with pytest.raises(SpecError, match='convoy_schema'):
        load_gate_spec(text, env={})


def test_a_gate_that_is_no_table_is_refused() -> None:
    text = 'convoy_schema = 1\ngate = 1\n' + _stamped_gate('').replace('convoy_schema = 1\n', '')
    with pytest.raises(SpecError, match='gate'):
        load_gate_spec(text, env={})


# --- the judging point, what a check reads, and tasks no check gates ------------------------

_NEW_CHECK_LINES = ["judged_at = 'integration'\n", "reads = ['base']\n"]
_TASK_ROW = "[[prs]]\nid = 'A'\nphase = 'core'\n"


def _judged_gate(*lines: str, run: str = 'exit 0', tail: str = '', stamp: bool = True) -> str:
    head = 'convoy_schema = 1\n' if stamp else ''
    return (
        f"{head}[series]\nid = 's'\n[[checks]]\nname = 'c'\nrun = {json.dumps(run)}\n"
        f'blocking = true\n{"".join(lines)}{tail}'
    )


def test_judged_at_and_reads_are_read_with_their_defaults() -> None:
    plain = load_gate_spec(_judged_gate(), env={}).checks[0]
    set_ = load_gate_spec(
        _judged_gate("judged_at = 'attempt'\n", "reads = ['branch', 'base', 'branch']\n"), env={}
    ).checks[0]

    assert (plain.judged_at, plain.reads) == ('both', ())
    assert (set_.judged_at, set_.reads) == ('attempt', ('branch', 'base'))


@pytest.mark.parametrize(
    ('line', 'key'),
    [
        ("judged_at = 'landing'\n", 'judged_at'),
        ("judged_at = ''\n", 'judged_at'),
        ('judged_at = 1\n', 'judged_at'),
        ('judged_at = "attempt\\u0000"\n', 'judged_at'),
        ("reads = ['tags']\n", 'reads'),
        ('reads = []\n', 'reads'),
        ("reads = 'base'\n", 'reads'),
        ('reads = [1]\n', 'reads'),
        ("reads = ['']\n", 'reads'),
        ('reads = ["base\\u0000"]\n', 'reads'),
    ],
)
def test_a_value_judged_at_or_reads_cannot_take_is_refused(line: str, key: str) -> None:
    with pytest.raises(SpecError, match=rf'{key}.*(not in \{{|must )'):
        load_gate_spec(_judged_gate(line), env={})


@pytest.mark.parametrize(
    ('lines', 'tail', 'key'),
    [
        (("judged_at = 'integration'\n",), '', 'judged_at'),
        (("reads = ['base']\n",), '', 'reads'),
        ((), _TASK_ROW + 'ungated = true\n', 'ungated'),
    ],
    ids=['judged_at', 'reads', 'ungated'],
)
def test_the_new_keys_are_refused_in_a_file_without_the_stamp(
    lines: tuple[str, ...], tail: str, key: str
) -> None:
    with pytest.raises(SpecError, match=rf"'{key}'.*add the top-level key convoy_schema"):
        load_gate_spec(_judged_gate(*lines, tail=tail, stamp=False), env={})


@pytest.mark.parametrize('value', ["'yes'", '1', "''", '[]'])
def test_ungated_is_a_boolean(value: str) -> None:
    text = VALID_TOML.replace('[[prs]]\n', f'[[prs]]\nungated = {value}\n', 1)

    with pytest.raises(SpecError, match='ungated'):
        load_series('convoy_schema = 1\n' + text)


def test_a_command_keeps_the_names_the_gate_fills() -> None:
    run = 'diff ${CONVOY_BASE} ${CONVOY_TASK} ${CONVOY_MEMBER_TASKS}'
    text = _judged_gate("reads = ['base']\n", run=run)

    unset = load_gate_spec(text, env={}).checks[0]
    host = load_gate_spec(text, env={'CONVOY_BASE': 'a', 'CONVOY_TASK': 'b'}).checks[0]

    assert unset.run == run
    assert host.run == run


@pytest.mark.parametrize(
    'used',
    [
        *('${CONVOY_BASE}', '$CONVOY_TASK', '%CONVOY_MEMBER_TASKS%', '${CONVOY_BASE:-HEAD}'),
        *('$env:CONVOY_TASK', '${env:CONVOY_TASK}', '$Env:CONVOY_TASK', '$env:convoy_task'),
        *('${ENV:Convoy_Base}', '%convoy_task%'),
    ],
)
@pytest.mark.parametrize('stamp', [True, False], ids=['stamped', 'unstamped'])
def test_a_command_that_names_one_of_them_must_declare_reads(used: str, stamp: bool) -> None:
    text = _judged_gate(run=f'echo {used}', stamp=stamp)

    with pytest.raises(SpecError, match=r"'c'.*CONVOY_.*reads"):
        load_gate_spec(text, env={'CONVOY_BASE': 'a', 'CONVOY_TASK': 'b'})


def test_a_posix_name_in_another_case_is_any_other_variable() -> None:
    run = 'echo $convoy_base ${env:CONVOY_TASKS}'

    assert load_gate_spec(_judged_gate(run=run), env={}).checks[0].run == run


def test_a_name_that_only_begins_like_one_of_them_is_any_other_variable() -> None:
    check = load_gate_spec(
        _judged_gate(run='echo ${CONVOY_BASEDIR} $CONVOY_TASKS'), env={'CONVOY_BASEDIR': 'd'}
    ).checks[0]

    assert check.run == 'echo d $CONVOY_TASKS'


@pytest.mark.parametrize(
    'lines',
    [
        "asset = '${CONVOY_BASE}/x'\n",
        "env = { X = '${CONVOY_TASK}' }\n",
        "[checks.pins]\n'${CONVOY_MEMBER_TASKS}/x' = '" + 'ab' * 32 + "'\n",
        "[env]\nX = '${CONVOY_BASE}'\n",
        "env = { run = '${CONVOY_TASK}' }\n",
        "[env]\nrun = '${CONVOY_BASE}'\n",
    ],
    ids=['asset', 'env', 'pins', 'file env', 'env named run', 'file env named run'],
)
def test_the_names_the_gate_fills_are_for_run_alone(lines: str) -> None:
    text = _judged_gate("reads = ['base']\n", tail=lines)
    host = {'CONVOY_BASE': 'a', 'CONVOY_TASK': 'b', 'CONVOY_MEMBER_TASKS': 'c'}

    with pytest.raises(SpecError, match=r'CONVOY_.*only in run'):
        load_gate_spec(text, env=host)


def test_a_dumped_spec_keeps_the_new_keys() -> None:
    text = _judged_gate(
        "judged_at = 'integration'\n", "reads = ['history']\n", run='log ${CONVOY_BASE}'
    )
    spec = load_gate_spec(text, env={})

    assert load_gate_spec(dump_gate_spec(spec), env={}) == spec
    series = load_series(
        'convoy_schema = 1\n' + VALID_TOML.replace('[[prs]]\n', '[[prs]]\nungated = true\n', 1)
    )
    assert series.prs[0].ungated
    assert load_series(dump_series(series)) == series


# --- the limit on a silence ------------------------------------------------------------------


def _quiet(value: str) -> str:
    return _stamped_gate(f'silence_seconds = {value}\n')


def test_a_check_may_state_a_limit_on_its_silence() -> None:
    [quiet, *_] = load_gate_spec(_quiet('7'), env={}).checks
    assert quiet.silence_seconds == 7
    assert load_gate_spec(_stamped_gate(''), env={}).checks[0].silence_seconds is None


@pytest.mark.parametrize(
    'value', ['0', '-1', '1.5', 'true', '"5"', '""', '[]', '"\\u0000"', '2592001', '9' * 30]
)
def test_a_wrong_limit_on_a_silence_is_refused_by_name(value: str) -> None:
    with pytest.raises(SpecError, match='silence_seconds') as refused:
        load_gate_spec(_quiet(value), env={})
    assert "[[checks]][0] 'c'" in str(refused.value)


def test_a_limit_on_a_silence_survives_the_dump() -> None:
    spec = load_gate_spec(_quiet('2592000'), env={})
    assert load_gate_spec(dump_gate_spec(spec), env={}) == spec


def test_a_limit_on_a_silence_needs_the_stamp() -> None:
    text = _quiet('5').replace('convoy_schema = 1\n', '')
    with pytest.raises(SpecError, match='silence_seconds.*convoy_schema'):
        load_gate_spec(text, env={})


# --- what no system takes, and what TOML cannot be read ------------------------------------


def _with_a_nul(text: str, key: str) -> str:
    """*text* with a NUL in the *key* of its first check, as TOML writes one."""
    data = tomllib.loads(text)
    data['checks'][0][key] = 'nul\x00here'
    return tomli_w.dumps(data)


@pytest.mark.parametrize('key', ['run', 'asset'])
@pytest.mark.parametrize('top', ['', _STAMP], ids=['unstamped', 'stamped'])
def test_a_gate_refuses_a_nul_naming_the_check_and_the_key(top: str, key: str) -> None:
    text = _with_a_nul(_gate_file(top=top), key)

    with pytest.raises(SpecError) as refused:
        load_gate_spec(text)

    assert str(refused.value).startswith(f"[[checks]] 'suite': {key!r} holds a NUL")
    assert spec_module.gate_file_fault(text) == str(refused.value)


def test_a_nul_in_a_check_without_a_name_is_told_by_its_place() -> None:
    text = '[series]\nid = "a"\n[[checks]]\nrun = "a\\u0000"\nblocking = true\n'
    with pytest.raises(SpecError, match=re.escape("[[checks]][0]: 'run' holds a NUL")):
        load_gate_spec(text)


@pytest.mark.parametrize('key', ['run', 'asset'])
def test_the_loader_of_the_run_takes_a_nul_as_before(key: str) -> None:
    """The run is frozen (ADR-0011); ``validate`` asks for the fault of the gate first."""
    assert '\x00' in getattr(load_series(_with_a_nul(VALID_TOML, key)).checks[0], key)


def test_a_gate_reads_a_file_nested_too_deep_as_no_toml() -> None:
    """The loader of the run, which is frozen (ADR-0011), ends as it did."""
    text = f'{VALID_TOML}\n[zz]\nzz = {"[" * 20_000}{"]" * 20_000}\n'
    with pytest.raises(SpecError, match='invalid TOML: .*nested too deep') as refused:
        load_gate_spec(text)
    assert spec_module.gate_file_fault(text) == str(refused.value)
    with pytest.raises(RecursionError):
        load_series(text)
