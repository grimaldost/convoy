"""The series spec — convoy's public input format (pure; no I/O).

Parses, validates, and serializes ``series.toml`` (see ``docs/design/02-formats.md``).
``load_series`` takes TOML *text*, never a path: reading a file is a shell concern.
Validation is purely structural — field presence, types, ``depends_on`` resolution,
and the per-PR governance rule: ``model``/``tier``/``effort`` are optional on a
``[[prs]]`` table and layer over ``[governance]``, while ``budget``/``budgets`` are
rejected. Anything touching the filesystem (do ``[paths]`` exist, is an independent
check's asset out-of-tree) lives elsewhere.

A file may carry a schema stamp, the top-level ``convoy_schema``. In one that does, a name no
loader reads is refused. In one that does not, ``convoy gate`` and ``convoy validate`` tell it in
an advisory and the run says nothing of it, except that it refuses an unknown key of
``[governance]``.
"""

import difflib
import os
import re
import sys
import tomllib
from collections.abc import ItemsView, Iterator, KeysView, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, cast

import tomli_w

from convoy.core.advisory import Advisory
from convoy.core.graph import DagError, dependency_order

# The permission modes the agent CLI accepts. ``default`` is legacy — absent from the CLI's
# own advertised choice list but still accepted — and is kept because existing series files
# set it. The other six are the advertised set; convoy's earlier four-value list rejected
# three modes the CLI supports, which is a spec that refuses valid input.
PERMISSION_MODES = frozenset(
    {'default', 'acceptEdits', 'auto', 'bypassPermissions', 'manual', 'dontAsk', 'plan'}
)

# The effort levels the agent CLI accepts. Allow-listed for a sharper reason than
# ``permission_mode``: the CLI REJECTS an unknown permission mode, so a typo there fails
# loudly on its own. An unknown ``--effort`` value only prints a warning and runs at the
# CLI's default — so an unvalidated typo produces a run whose series file and whose ledger
# both claim a level the spawn never used. For a tool whose product is comparable
# measurement that is the worst failure shape available: silent, undetectable downstream,
# and it corrupts exactly the comparison the ledger exists to support.
EFFORT_LEVELS = frozenset({'low', 'medium', 'high', 'xhigh', 'max'})

# Budgets are PER-ROLE (``Budgets(implementation, review, fix)``, read via
# ``getattr(governance.budgets, role)``), so a per-PR scalar ``budget`` has no role to
# bind to — a different axis, not a narrower version of the same thing. The series-wide
# repair bound stays ``[review].max_fix_attempts`` (02-formats.md).
_FORBIDDEN_PR_KEYS = ('budget', 'budgets')

# Every key ``_parse_governance`` reads. The run REJECTS a ``[governance]`` table carrying
# anything else rather than ignoring it: a spec written against a newer convoy would otherwise
# load, have the unread key dropped, and run on whatever the built-in floor resolves --
# a wrong run with plausible telemetry and no signal anywhere. An allow-list rather than
# a blocklist, because the failure is always the key nobody thought to forbid.
_KNOWN_GOVERNANCE_KEYS = frozenset(
    {
        'effort',
        'permission_mode',
        'timeout_seconds',
        'budgets',
        'tools',
        'model',
        'tier',
        'tier_models',
    }
)

# The points a tree is judged at: a task's own tree, and the tree that results from joining the
# task to the base. A check says with ``judged_at`` where it is judged, at one or at both.
ATTEMPT = 'attempt'
INTEGRATION = 'integration'
BOTH = 'both'
JUDGED_AT = frozenset({ATTEMPT, INTEGRATION, BOTH})
# What besides the tree a check may say it ``reads``.
READS = frozenset({'base', 'history', 'branch'})
# The variables a gate fills for a check that says what it reads. Their braced form in ``run``
# is left as written at load.
TASK_VARIABLE = 'CONVOY_TASK'
MEMBERS_VARIABLE = 'CONVOY_MEMBER_TASKS'
BASE_VARIABLE = 'CONVOY_BASE'
GATE_VARIABLES = (TASK_VARIABLE, MEMBERS_VARIABLE, BASE_VARIABLE)
_GATE_NAME = '(CONVOY_(?:TASK|MEMBER_TASKS|BASE))'
# One of them as a command names it: for PowerShell (``$env:``, braced or not) and ``cmd.exe``,
# which on Windows read a name in either case, or for a POSIX shell, which does not.
_GATE_REFERENCE = re.compile(
    rf'(?i:\$\{{?env:{_GATE_NAME})(?![A-Za-z0-9_])'
    rf'|\$\{{?{_GATE_NAME}(?![A-Za-z0-9_])'
    rf'|%(?i:{_GATE_NAME})(?=[%:])'
)

# The newest schema stamp, the top-level ``convoy_schema``, that this engine reads.
CONVOY_SCHEMA = 1
# What a stamp written under [series] is told: there it reads as one and is none.
_STAMP_PLACE = 'convoy reads the stamp only at the top of the file, above the first table'
# What the refusal of a key of [series] adds, when that key is the one refused.
_SERIES_HINTS: Mapping[str, str] = MappingProxyType(
    {
        'convoy_schema': f' Here {_STAMP_PLACE}.',
        'env': ' Variables go in the top-level [env] table or in the env of a [[checks]] table.',
    }
)

_KNOWN_TOP_LEVEL_KEYS = frozenset(
    {
        'convoy_schema',
        'extra',
        'series',
        'branches',
        'paths',
        'governance',
        'review',
        'env',
        'gate',
        'checks',
        'prs',
    }
)
_KNOWN_CHECK_KEYS = frozenset(
    {
        'name',
        'run',
        'blocking',
        'independent',
        'asset',
        'repair_hint',
        'phases',
        'phases_from',
        'env',
        'timeout_seconds',
        'silence_seconds',
        'pins',
        'requires',
        'environment_exit_codes',
        'reruns',
        'judged_at',
        'reads',
    }
)
_KNOWN_ROLE_KEYS = frozenset({'implementation', 'review', 'fix'})

# The keys of every table of the series file that has a fixed set of them, by what the
# documentation calls the table; '' is the top level. In a file with the stamp a loader refuses
# any other key of a table it reads. In one without it such a key is told in an advisory
# (``_unread_keys``), ``[governance]`` apart for the run, which refuses it. The names inside
# ``[env]``, a check's ``env`` and ``pins``,
# ``tier_models`` and ``[extra]`` are the author's, so they are not here. A key added to a
# loader is added here and to the lists of docs/design/02-formats.md, which
# tests/test_documented_keys.py compares.
_KNOWN_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        '': _KNOWN_TOP_LEVEL_KEYS,
        '[series]': frozenset({'id', 'version', 'spec_path', 'spec_sha256'}),
        '[branches]': frozenset({'base', 'integration'}),
        '[paths]': frozenset({'prompts', 'outputs'}),
        '[governance]': _KNOWN_GOVERNANCE_KEYS,
        '[governance.budgets]': _KNOWN_ROLE_KEYS,
        '[governance.tools]': _KNOWN_ROLE_KEYS,
        '[review]': frozenset({'blocking', 'max_fix_attempts'}),
        '[gate]': frozenset({'repeat_after_kill'}),
        '[[checks]]': _KNOWN_CHECK_KEYS,
        '[[prs]]': frozenset(
            {'id', 'branch', 'prompt', 'phase', 'depends_on', 'model', 'tier', 'effort', 'ungated'}
        ),
    }
)
# The tables ``load_gate_spec`` reads; ``load_series`` reads every one of ``_KNOWN_KEYS``.
_GATE_TABLES = frozenset({'', '[series]', '[governance]', '[gate]', '[[checks]]', '[[prs]]'})
# The keys that ship with the stamp or after it, each as its table and name: a file without the
# stamp that holds one is refused. Whoever adds a key to a loader adds it here too.
_STAMPED_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ('', 'extra'),
        ('', 'gate'),
        ('[gate]', 'repeat_after_kill'),
        ('[[checks]]', 'requires'),
        ('[[checks]]', 'environment_exit_codes'),
        ('[[checks]]', 'reruns'),
        ('[[checks]]', 'judged_at'),
        ('[[checks]]', 'reads'),
        ('[[checks]]', 'silence_seconds'),
        ('[[prs]]', 'ungated'),
    }
)
# The most repeats a file may ask for, of either kind.
MAX_REPEATS = 3
# How often a check killed by a limit is repeated when the file does not say.
DEFAULT_REPEAT_AFTER_KILL = 1


class SpecError(ValueError):
    """A series spec failed validation."""


@dataclass(frozen=True)
class Budgets:
    implementation: float
    review: float
    fix: float


@dataclass(frozen=True)
class Tools:
    implementation: tuple[str, ...]
    review: tuple[str, ...]
    fix: tuple[str, ...]


@dataclass(frozen=True)
class Governance:
    effort: str
    permission_mode: str
    timeout_seconds: int
    budgets: Budgets
    tools: Tools
    model: str | None = None
    tier: str | None = None
    # The tier-to-model table THIS series carries, resolved by whoever authored it and
    # written into the artefact rather than looked up at run time. It outranks convoy's
    # built-in floor and is outranked by an explicit ``model``.
    #
    # Why it lives in the artefact: the lineup is owned somewhere convoy cannot reach --
    # this repository installs and runs for someone who has never heard of whatever
    # maintains it. An import or a lookup would break that; a value the run's own file
    # carries does not, and it makes the run reproducible from the file alone. Empty
    # rather than ``None`` so every reader asks the same question of every series and
    # "inherited the floor" is a value, not a missing case.
    tier_models: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Frozen dataclasses are compared and hashed by field; a dict would make the
        # series unhashable and mutable through a shared reference.
        object.__setattr__(self, 'tier_models', MappingProxyType(dict(self.tier_models)))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Governance):
            return NotImplemented
        return (self.effort, self.permission_mode, self.timeout_seconds) == (
            other.effort,
            other.permission_mode,
            other.timeout_seconds,
        ) and (
            self.budgets,
            self.tools,
            self.model,
            self.tier,
            dict(self.tier_models),
        ) == (other.budgets, other.tools, other.model, other.tier, dict(other.tier_models))


@dataclass(frozen=True)
class Review:
    blocking: bool
    max_fix_attempts: int


class CheckEnv:
    """The variables a file sets for one check: unchangeable, and its text shows no value.

    Its ``repr`` shows the names alone. It reads like a mapping, ``dict(env)`` included, and is
    deliberately not a ``Mapping``: a comparison that knows one, such as a test runner's report
    of a failed ``==``, lists its items, values and all. It hashes, so :class:`Check` does.
    """

    __slots__ = ('_values',)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = dict(sorted((values or {}).items()))

    def keys(self) -> KeysView[str]:
        return self._values.keys()

    def items(self) -> ItemsView[str, str]:
        return self._values.items()

    def __getitem__(self, name: str) -> str:
        return self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CheckEnv):
            return self._values == other._values
        if isinstance(other, Mapping):
            return self._values == dict(other)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(tuple(self._values.items()))

    def __repr__(self) -> str:
        return f'CheckEnv(names={list(self._values)})'


@dataclass(frozen=True)
class CheckText:
    """What a file says a check is, before ``${CONVOY_*}`` expands: the same on every machine."""

    run: str
    asset: str = ''
    # As ``Check.pins``, with each path as written.
    pins: tuple[tuple[str, str], ...] = ()
    # Every name the file writes for the check, in ``[env]`` and in its own ``env``, sorted.
    env_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Check:
    name: str
    run: str
    blocking: bool
    independent: bool = False
    # Out-of-tree path to an independent check's oracle asset. Isolation is
    # enforced at gate time (fail-closed), not at spec-load; empty when unused.
    asset: str = ''
    # Repo-declared repair recipe for THIS check — a command or one-line instruction
    # appended verbatim to the fix brief when the check runs and fails. The repo knows its
    # regeneration recipes; without a declared one, whether a fix spawn infers the
    # right command from the failure text is luck. Empty when unused.
    repair_hint: str = ''
    # The ``[[prs]].phase`` tags this check gates. EMPTY MEANS EVERY PR — the
    # series-global default, so a series that never sets it behaves exactly as before
    # this field existed. Naming phases narrows the check to PRs carrying one of them,
    # which is what makes an incremental series runnable: an early PR is not gated on
    # a later phase's tests. Selection is ``core.gate.checks_for``; an entry no PR
    # declares is a pre-flight problem, since a typo would silently disable the check.
    # A file's ``phases_from`` is resolved into this at load, so nothing else reads it.
    phases: tuple[str, ...] = ()
    # What the file sets in this check's environment: its ``env`` over the file's ``[env]``,
    # merged at load. Always a :class:`CheckEnv`, whose text shows no value: a plain
    # mapping given here is copied into one.
    env: CheckEnv = field(default_factory=CheckEnv)
    # The seconds this check may take, in place of ``[governance] timeout_seconds``; ``None``
    # for a check that sets none.
    timeout_seconds: int | None = None
    # The files this check rests on, each path (expanded) with the SHA-256 its bytes must have,
    # in lower case; sorted, since a table has no order, and pairs so that the check hashes. A
    # plain mapping given here is read into them. The files are hashed at gate time
    # (``interface.pin_probe``).
    pins: tuple[tuple[str, str], ...] = ()
    # The commands that must be on the PATH for this check: a missing one is an
    # ``environment`` red, and the command does not run.
    requires: tuple[str, ...] = ()
    # The exit codes that mean the command could not run here, which make its red
    # ``environment`` rather than ``product``.
    environment_exit_codes: tuple[int, ...] = ()
    # How often a ``product`` red of this check is repeated by the gate, where one green run
    # makes it green. ``convoy run`` repeats nothing.
    reruns: int = 0
    # The judging point of the check: ``ATTEMPT``, ``INTEGRATION`` or ``BOTH``. ``convoy run``
    # ignores it.
    judged_at: str = BOTH
    # What besides the tree decides its result, among ``READS``. Such a check is given the
    # ``GATE_VARIABLES``; a hook does not run it, and ``convoy run`` refuses its file.
    reads: tuple[str, ...] = ()
    # The seconds this check may print nothing before it is ended; ``None`` for any time.
    silence_seconds: int | None = None
    # The text of the file this check was loaded from; ``None`` for one built without a file.
    # Two checks that run alike are equal, so it takes no part in that. It is what
    # ``core.coverage.definition`` reads, so a field added there is added here.
    written: CheckText | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'env', CheckEnv(dict(self.env)))
        object.__setattr__(self, 'pins', tuple(sorted(dict(self.pins).items())))


# What a gate-only invocation waits on a check for when the file names no timeout.
# ``SubprocessGateRunner``'s own default, restated as data so the subset loader and the
# runner cannot drift apart silently (test-pinned against the runner's signature).
DEFAULT_GATE_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class Task:
    """One ``[[prs]]`` table as a gate asked about tasks reads it."""

    id: str
    phase: str
    depends_on: tuple[str, ...] = ()
    # That no blocking check need gate the task.
    ungated: bool = False


@dataclass(frozen=True)
class GateSpec:
    """The subset of a series a gate-only invocation needs: identity, checks, timeout.

    Loaded by :func:`load_gate_spec`, which accepts either a full series.toml (the same
    file that drives ``run``) or a minimal checks-only file — the framework's gate is
    usable without the orchestration around it.
    """

    id: str
    checks: tuple[Check, ...]
    timeout_seconds: int
    # In a file without the stamp, the names convoy does not read in the tables the gate reads
    # (``unread_key_advisories``); with ``phases_from``, stamp or not, look-alike phases too.
    # Remarks about the text, not part of the gate, so two specs that gate alike are equal.
    advisories: tuple[Advisory, ...] = field(default=(), compare=False)
    # The ``[[prs]].phase`` tags, when a check carries ``phases_from``; empty otherwise. The gate
    # knows them beside the tags its checks list (``core.gate.known_phases``). Outside equality
    # because a dumped spec holds neither ``phases_from`` nor ``[[prs]]``.
    pr_phases: tuple[str, ...] = field(default=(), compare=False)
    # ``[gate] repeat_after_kill``: how often the gate repeats a check a limit killed.
    repeat_after_kill: int = DEFAULT_REPEAT_AFTER_KILL
    # The ``[[prs]]`` tables, for a gate asked about tasks. ``tasks_fault`` says why they cannot
    # be read, and is told to such a gate alone.
    tasks: tuple[Task, ...] = field(default=(), compare=False)
    tasks_fault: str = field(default='', compare=False)

    @property
    def worst_case_seconds(self) -> int:
        """How long all the checks take when each one uses the whole of its limit, once.

        Repeats are not counted: one starts only in what is left of a caller's deadline.
        """
        return sum(
            self.timeout_seconds if check.timeout_seconds is None else check.timeout_seconds
            for check in self.checks
        )


@dataclass(frozen=True)
class Branches:
    base: str
    integration: str


@dataclass(frozen=True)
class Paths:
    prompts: str
    outputs: str


@dataclass(frozen=True)
class PR:
    id: str
    branch: str
    prompt: str
    phase: str
    depends_on: tuple[str, ...] = ()
    # This PR's own governance, layered over [governance] by
    # ``core.governance.effective_governance``; absent means inherit the series value.
    model: str | None = None
    tier: str | None = None
    effort: str | None = None
    # That no blocking check need gate it, which a gate asked about it takes. Pre-flight does
    # not read it.
    ungated: bool = False


@dataclass(frozen=True)
class Series:
    id: str
    version: str
    branches: Branches
    paths: Paths
    governance: Governance
    review: Review
    checks: tuple[Check, ...]
    prs: tuple[PR, ...]
    # The spec this series was decomposed from: its repo-relative path in the scored
    # workspace, and the SHA-256 of its contents at decomposition time. Optional and set
    # together — a path without a hash pins nothing, a hash without a path cannot be
    # resolved. Empty for a series that carries no pin, which is every series written
    # before the key existed. Repo-relative by construction: an absolute path is rejected
    # at load, because a series directory travels by copy and a machine-absolute path in
    # it is wrong on arrival.
    spec_path: str = ''
    spec_sha256: str = ''
    # As ``GateSpec.pr_phases``, for what ``validate`` says of a tag the gate would refuse.
    pr_phases: tuple[str, ...] = field(default=(), compare=False)
    # As ``GateSpec.repeat_after_kill``. The run repeats nothing; it is kept for the dump.
    repeat_after_kill: int = DEFAULT_REPEAT_AFTER_KILL


# --- validation helpers ------------------------------------------------------
#
# Each raises SpecError with a located message. bool is excluded from the int
# check because ``bool`` is an ``int`` subclass in Python and the two are never
# interchangeable in this format.


def _require_table(data: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:
    if key not in data:
        raise SpecError(f'{where}: missing required section [{key}]')
    value = data[key]
    if not isinstance(value, Mapping):
        raise SpecError(f'{where}: [{key}] must be a table, got {type(value).__name__}')
    return value


def _require_str(data: Mapping[str, Any], key: str, where: str) -> str:
    if key not in data:
        raise SpecError(f'{where}: missing required field {key!r}')
    value = data[key]
    if not isinstance(value, str):
        raise SpecError(f'{where}: {key!r} must be a string, got {type(value).__name__}')
    return value


def _require_int(data: Mapping[str, Any], key: str, where: str) -> int:
    if key not in data:
        raise SpecError(f'{where}: missing required field {key!r}')
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise SpecError(f'{where}: {key!r} must be an integer, got {type(value).__name__}')
    return value


# The longest limit a file may set: 30 days. Windows counts the wait for a process in 32 bits of
# milliseconds, so one above 4294967 s ends early, and above 9223372036 s the wait for a thread
# raises on every system, when the command has started already.
MAX_TIMEOUT_SECONDS = 30 * 24 * 60 * 60


def _require_timeout_seconds(
    data: Mapping[str, Any], where: str, key: str = 'timeout_seconds'
) -> int:
    """The ``timeout_seconds`` of a table, above 0 and at most ``MAX_TIMEOUT_SECONDS``.

    *key* is another limit of a check, which has the same range.

    ``timeout_seconds = 0`` loads as "every check times out instantly", which reads as
    a full red gate — a one-character typo masquerading as a code failure. The same
    posture ``_require_positive_float`` already takes for budgets.
    """
    value = _require_int(data, key, where)
    if value <= 0:
        raise SpecError(f'{where}: {key!r} must be positive, got {value}')
    if value > MAX_TIMEOUT_SECONDS:
        # The value stays out of the message: it may have hundreds of digits.
        raise SpecError(f'{where}: {key!r} must be at most {MAX_TIMEOUT_SECONDS} (30 days)')
    return value


def _optional_commands(data: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    commands = _optional_str_tuple(data, key, where)
    if any(not command.strip() for command in commands):
        raise SpecError(f'{where}: {key!r} entries must be non-empty')
    return commands


def _optional_int_tuple(data: Mapping[str, Any], key: str, where: str) -> tuple[int, ...]:
    values = data.get(key, [])
    if not isinstance(values, list) or any(type(value) is not int for value in values):
        raise SpecError(f'{where}: {key!r} must be an array of integers')
    return tuple(values)


def _environment_exit_codes(data: Mapping[str, Any], where: str) -> tuple[int, ...]:
    codes = _optional_int_tuple(data, 'environment_exit_codes', where)
    if 0 in codes:
        raise SpecError(f"{where}: 'environment_exit_codes' may not hold 0: a 0 is a green")
    return codes


def _optional_repeats(data: Mapping[str, Any], key: str, where: str, *, default: int) -> int:
    value = data.get(key, default)
    if type(value) is not int or not 0 <= value <= MAX_REPEATS:
        raise SpecError(f'{where}: {key!r} must be a whole number from 0 to {MAX_REPEATS}')
    return value


def _require_float(data: Mapping[str, Any], key: str, where: str) -> float:
    if key not in data:
        raise SpecError(f'{where}: missing required field {key!r}')
    value = data[key]
    # Accept int too; TOML numbers like ``budget = 1`` are valid USD ceilings.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpecError(f'{where}: {key!r} must be a number, got {type(value).__name__}')
    return float(value)


def _require_positive_float(data: Mapping[str, Any], key: str, where: str) -> float:
    """A required float that must be strictly positive.

    A budget is a spend ceiling; a zero or negative ceiling is meaningless — and a ``0.0``
    budget silently disables the spawn's ``--max-budget-usd`` cap (unlimited spend), a
    footgun. Reject it at load so a mistake surfaces as a clear ``SpecError``.
    """
    value = _require_float(data, key, where)
    if value <= 0:
        raise SpecError(f'{where}: {key!r} must be > 0, got {value:g}')
    return value


def _require_bool(data: Mapping[str, Any], key: str, where: str) -> bool:
    if key not in data:
        raise SpecError(f'{where}: missing required field {key!r}')
    value = data[key]
    if not isinstance(value, bool):
        raise SpecError(f'{where}: {key!r} must be a boolean, got {type(value).__name__}')
    return value


def _optional_bool(data: Mapping[str, Any], key: str, where: str, *, default: bool) -> bool:
    """An optional boolean; ``default`` when absent, type-checked when present."""
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, bool):
        raise SpecError(f'{where}: {key!r} must be a boolean, got {type(value).__name__}')
    return value


def _optional_str(data: Mapping[str, Any], key: str, where: str) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str):
        raise SpecError(f'{where}: {key!r} must be a string, got {type(value).__name__}')
    return value


def _optional_nonempty_str(data: Mapping[str, Any], key: str, where: str) -> str | None:
    """An optional string that, when present, must be non-blank.

    An empty ``model`` would resolve to an empty ``effective_model`` (never-blank is a
    telemetry contract); an empty ``tier`` is unresolvable; an empty per-PR ``effort``
    would blank a value ``[governance]`` requires. Reject all of them at load so the
    mistake surfaces as a clear ``SpecError`` — caught by ``convoy validate`` and the run
    pre-flight — rather than as a blank field or a runtime error.
    """
    value = _optional_str(data, key, where)
    if value is not None and not value.strip():
        raise SpecError(f'{where}: {key!r} must be non-empty when set')
    return value


def _in_choices(value: str, key: str, where: str, allowed: frozenset[str]) -> str:
    """``value`` if it is in ``allowed``, else a located :class:`SpecError` naming the set."""
    if value not in allowed:
        choices = ', '.join(sorted(allowed))
        raise SpecError(f'{where}: {key} {value!r} not in {{{choices}}}')
    return value


def _require_choice(data: Mapping[str, Any], key: str, where: str, allowed: frozenset[str]) -> str:
    """A required string field constrained to ``allowed``."""
    return _in_choices(_require_str(data, key, where), key, where, allowed)


def _optional_choice(
    data: Mapping[str, Any], key: str, where: str, allowed: frozenset[str]
) -> str | None:
    """An optional string field constrained to ``allowed`` when present."""
    value = _optional_nonempty_str(data, key, where)
    return None if value is None else _in_choices(value, key, where, allowed)


def _require_str_tuple(data: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    if key not in data:
        raise SpecError(f'{where}: missing required field {key!r}')
    return _as_str_tuple(data[key], key, where)


def _optional_str_tuple(data: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    if key not in data:
        return ()
    return _as_str_tuple(data[key], key, where)


def _as_str_tuple(value: Any, key: str, where: str) -> tuple[str, ...]:
    # str is a Sequence; reject it so a bare string is never read as a char array.
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise SpecError(f'{where}: {key!r} must be an array of strings, got {type(value).__name__}')
    items: list[str] = []
    for element in value:
        if not isinstance(element, str):
            raise SpecError(
                f'{where}: {key!r} must contain only strings, got {type(element).__name__}'
            )
        items.append(element)
    return tuple(items)


def _require_table_array(data: Mapping[str, Any], key: str, where: str) -> list[Mapping[str, Any]]:
    if key not in data:
        raise SpecError(f'{where}: missing required section [[{key}]]')
    value = data[key]
    if isinstance(value, Mapping) or not isinstance(value, Sequence):
        raise SpecError(f'{where}: [[{key}]] must be an array of tables')
    tables: list[Mapping[str, Any]] = []
    for index, element in enumerate(value):
        if not isinstance(element, Mapping):
            raise SpecError(f'{where}: [[{key}]][{index}] must be a table')
        # TOML table keys are always strings; the isinstance narrowing loses that
        # (Mapping is invariant in its key), so restate it for the checker.
        tables.append(cast('Mapping[str, Any]', element))
    return tables


# --- section parsers ---------------------------------------------------------


def _parse_budgets(data: Mapping[str, Any]) -> Budgets:
    where = '[governance.budgets]'
    return Budgets(
        implementation=_require_positive_float(data, 'implementation', where),
        review=_require_positive_float(data, 'review', where),
        fix=_require_positive_float(data, 'fix', where),
    )


def _parse_tools(data: Mapping[str, Any]) -> Tools:
    where = '[governance.tools]'
    return Tools(
        implementation=_require_str_tuple(data, 'implementation', where),
        review=_require_str_tuple(data, 'review', where),
        fix=_require_str_tuple(data, 'fix', where),
    )


def _nearest(name: str, known: frozenset[str]) -> str | None:
    """The known key ``name`` was most likely meant to be, or None if nothing is close.

    A bare 'unknown field' sends the author hunting through a schema doc for a name they
    already almost typed, so the rejection carries the candidate.
    """
    matches = difflib.get_close_matches(name, sorted(known), n=1, cutoff=0.7)
    return matches[0] if matches else None


def reject_unknown_keys(
    data: Mapping[str, Any],
    known: frozenset[str],
    where: str,
    hint: str = '',
    hints: Mapping[str, str] | None = None,
) -> None:
    """Raise on any key outside ``known``. See :data:`_KNOWN_GOVERNANCE_KEYS`.

    *hint* ends the message; *hints* holds what is added for a key when it is the one named.
    """
    for name in sorted(k for k in data if k not in known):
        near = _nearest(str(name), known)
        meant = f'; did you mean {near!r}?' if near else ''
        raise SpecError(
            f'{where}: unknown field {name!r}{meant} '
            f'(known: {", ".join(sorted(known))}). '
            'Convoy rejects rather than ignores it: a key this engine does not read '
            f'would otherwise change nothing while the author believes it did.{hint}'
            f'{(hints or {}).get(name, "")}'
        )


def stamp_fault(value: object) -> str:
    """What is wrong with a ``convoy_schema`` of *value*; ``''`` for one this engine reads."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 'convoy_schema must be a whole number, 1 or more'
    if value <= CONVOY_SCHEMA:
        return ''
    # A number of thousands of digits cannot be written out.
    stamp = f'convoy_schema = {value}' if value.bit_length() <= 64 else 'this convoy_schema'
    return f'{stamp} is newer than this convoy reads (up to {CONVOY_SCHEMA}); upgrade convoy'


def _stamp_refusal(data: Mapping[str, Any]) -> str:
    """What a loader says of a stamp in *data* that this engine cannot read; else ``''``."""
    if 'convoy_schema' in data and (fault := stamp_fault(data['convoy_schema'])):
        return f'series.toml: {fault}'
    return ''


def _has_stamp(data: Mapping[str, Any]) -> bool:
    """Whether *data* carries the schema stamp; a stamp this engine cannot read is refused."""
    if fault := _stamp_refusal(data):
        raise SpecError(fault)
    return 'convoy_schema' in data


def _is_table(value: object) -> bool:
    """Whether *value* is what a table, or an array of tables, loads as."""
    return isinstance(value, Mapping) or (
        isinstance(value, list) and bool(value) and all(isinstance(item, Mapping) for item in value)
    )


def _check_table_fault(data: Mapping[str, Any]) -> str:
    """Why a gate cannot take *data* when it has a top-level ``check`` table; else ``''``."""
    if not _is_table(data.get('check')):
        return ''
    return (
        "top level: a 'check' table, written [[check]] or [check], is not read: it is "
        '[[checks]] misspelt, and the checks in it would not run while the gate is green. '
        'Write [[checks]]'
    )


def _nul_fault(data: Mapping[str, Any]) -> str:
    """Why a gate cannot take *data* when a check's ``run`` or ``asset`` holds a NUL; else ``''``.

    No system takes one in a command or a path, and each says so in its own way, late. A value
    that a ``${CONVOY_*}`` brings in holds none (``_SHELL_SYNTAX``).
    """
    tables = data.get('checks')
    for index, table in enumerate(tables if isinstance(tables, list) else ()):
        for key in ('run', 'asset') if _is_table(table) else ():
            value = table.get(key)
            if isinstance(value, str) and '\x00' in value:
                name = table.get('name')
                where = f'[[checks]] {name!r}' if isinstance(name, str) else f'[[checks]][{index}]'
                return f'{where}: {key!r} holds a NUL character, which no command or path can'
    return ''


def gate_file_fault(text: str) -> str:
    """Why a gate refuses *text* where the loader of a run does not; else ``''``.

    For a text nested too deep to be read, its stamp, a top-level ``check`` table or a NUL in a
    check, in this order. It is for ``validate``, since the run's loader ends at the first and says
    nothing of the last two in a file without the stamp, and for ``--trust``, which loads nothing.
    The stamp is told in the words of a loader. ``''`` too for a text that is no TOML.
    """
    try:
        data = tomllib.loads(text)
    except ValueError:
        return ''
    except RecursionError:
        return _TOO_DEEP
    return _stamp_refusal(data) or _check_table_fault(data) or _nul_fault(data)


def _tables(
    data: Mapping[str, Any], read: frozenset[str]
) -> Iterator[tuple[str, str, Mapping[str, Any]]]:
    """``(table, where, keys)`` for each table of *data* that is among *read*.

    *table* is its name in ``_KNOWN_KEYS`` and *where* what a message calls this one of it. A
    value of another shape than the table's is passed over: its loader judges it, or ignores it.
    """
    for label in _KNOWN_KEYS:
        if label not in read:
            continue
        if not label:
            yield label, 'top level', data
            continue
        value: Any = data
        for part in label.strip('[]').split('.'):
            value = value.get(part) if isinstance(value, Mapping) else None
        if not label.startswith('[['):
            if isinstance(value, Mapping):
                yield label, label, value
            continue
        for index, table in enumerate(value if isinstance(value, list) else ()):
            if not isinstance(table, Mapping):
                continue
            name = table.get('name') if label == '[[checks]]' else None
            yield (
                label,
                f'{label} {name!r}' if isinstance(name, str) else f'{label}[{index}]',
                table,
            )


def _refuse_by_the_stamp(data: Mapping[str, Any], read: frozenset[str]) -> None:
    """Refuse what the stamp of a file, or its absence, does not allow in the tables *read*."""
    if not _has_stamp(data):
        for label, where, table in _tables(data, read):
            for name in table:
                if (label, name) in _STAMPED_KEYS:
                    raise SpecError(
                        f'{where}: {name!r} is read only in a file with the schema stamp; add '
                        f'the top-level key convoy_schema = {CONVOY_SCHEMA} to the file, above '
                        'its first table'
                    )
        return
    # Before the unknown names, so that the reason names [[checks]].
    if fault := _check_table_fault(data):
        raise SpecError(fault)
    if 'extra' in data and not _is_table(data['extra']):
        # The value stays out of the message: it is another tool's, and may be a secret.
        raise SpecError(
            'top level: [extra] is a table, where another tool keeps what it needs; got '
            f'{type(data["extra"]).__name__}'
        )
    for label, where, table in _tables(data, read):
        hint = ''
        if not label:
            hint = ' A table of another tool goes under [extra].'
        elif label == '[[prs]]':
            _refuse_a_budget(table, where)
        hints = _SERIES_HINTS if label == '[series]' else None
        reject_unknown_keys(table, _KNOWN_KEYS[label], where, hint, hints)


def _parse_tier_models(data: Mapping[str, Any], where: str) -> dict[str, str]:
    """The optional ``tier_models`` sub-table: tier name to model, all strings.

    A number or an empty string here would resolve to a model that cannot be spawned,
    and the failure would surface as a provider error mid-run rather than at load.
    """
    raw = data.get('tier_models')
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SpecError(f'{where}.tier_models must be a table of tier = "model"')
    table: dict[str, str] = {}
    for tier, model in raw.items():
        if not isinstance(model, str) or not model.strip():
            raise SpecError(
                f'{where}.tier_models: {tier!r} must map to a non-empty model string, got {model!r}'
            )
        table[str(tier)] = model
    return table


def _parse_governance(data: Mapping[str, Any]) -> Governance:
    where = '[governance]'
    reject_unknown_keys(data, _KNOWN_GOVERNANCE_KEYS, where)
    return Governance(
        tier_models=_parse_tier_models(data, where),
        effort=_require_choice(data, 'effort', where, EFFORT_LEVELS),
        permission_mode=_require_choice(data, 'permission_mode', where, PERMISSION_MODES),
        timeout_seconds=_require_timeout_seconds(data, where),
        budgets=_parse_budgets(_require_table(data, 'budgets', where)),
        tools=_parse_tools(_require_table(data, 'tools', where)),
        model=_optional_nonempty_str(data, 'model', where),
        tier=_optional_nonempty_str(data, 'tier', where),
    )


def _parse_review(data: Mapping[str, Any]) -> Review:
    where = '[review]'
    # ``blocking`` is reserved for an optional blocking LLM self-review that the v1 headless
    # driver does not run; it is optional (default False) so authors are not forced to set a
    # field with no v1 effect. The merge-blocking gate is ``[[checks]]``, not this flag.
    return Review(
        blocking=_optional_bool(data, 'blocking', where, default=False),
        max_fix_attempts=_require_int(data, 'max_fix_attempts', where),
    )


def _parse_repeat_after_kill(data: Mapping[str, Any]) -> int:
    """``repeat_after_kill`` of the ``[gate]`` table of the file *data*, which may have none."""
    gate = _require_table(data, 'gate', 'series.toml') if 'gate' in data else {}
    return _optional_repeats(gate, 'repeat_after_kill', '[gate]', default=DEFAULT_REPEAT_AFTER_KILL)


def _parse_branches(data: Mapping[str, Any]) -> Branches:
    where = '[branches]'
    return Branches(
        base=_require_str(data, 'base', where),
        integration=_require_str(data, 'integration', where),
    )


def _parse_paths(data: Mapping[str, Any]) -> Paths:
    where = '[paths]'
    return Paths(
        prompts=_require_str(data, 'prompts', where),
        outputs=_require_str(data, 'outputs', where),
    )


_ENV_REF = re.compile('[$][{]([A-Za-z_][A-Za-z0-9_]*)[}]')
# What an expanded value may not carry into a command a shell will read: quotes, the
# shell's own expansion and control characters. A value is a path, not syntax.
_SHELL_SYNTAX = re.compile('[\x00-\x1f"\'`$;&|<>]')
# The same for a value of ``env``, which no shell reads as it is set, less ``;``: it separates
# the folders of a list on Windows.
_ENV_VALUE_SYNTAX = re.compile('[\x00-\x1f"\'`$&|<>]')


def expand_env(
    value: str,
    env: Mapping[str, str],
    where: str,
    key: str,
    *,
    refused: re.Pattern[str] = _SHELL_SYNTAX,
    at_gate: bool = False,
    leave_gate_names: bool = False,
) -> str:
    """Expand ``${CONVOY_*}`` in a check's ``run`` or ``asset``, an ``env`` value or a pinned path.

    Only the braced form of a ``CONVOY_``-prefixed name expands; ``$NAME`` and ``%NAME%``
    pass through untouched, so a command keeps its own shell syntax on either platform,
    and any other ``${NAME}`` is refused rather than read from the environment at large —
    a spec is not a channel for pulling arbitrary variables into a command. The
    convention this serves is ``${CONVOY_ORACLES}``: a project's held-out oracles live
    out-of-tree under that directory, and a check names them without baking one
    machine's path into the spec. An unset name is a ``SpecError`` naming the field and
    the variable, and so is a value carrying shell syntax (quotes, ``$``, ``;`` and the
    like): the expansion is textual, into a string a shell reads or may read, so the value must
    be a path and nothing more. *refused* is that syntax; a value of ``env`` takes ``;``.

    The ``GATE_VARIABLES`` are no part of the environment. A load leaves them as written in
    ``run``, and says so with *leave_gate_names*, and refuses them anywhere else; the gate
    fills them just before the check runs, and says so with *at_gate*, which expands them
    from *env* like any other.
    """

    def _resolve(match: re.Match[str]) -> str:
        name = match.group(1)
        if not name.startswith('CONVOY_'):
            raise SpecError(
                f'{where}: {key!r} references ${{{name}}}; only CONVOY_* variables expand'
            )
        if name in GATE_VARIABLES and not at_gate:
            if leave_gate_names:
                return match.group(0)
            raise SpecError(
                f'{where}: {key!r} references ${{{name}}}, which the gate fills only in run'
            )
        if name not in env:
            raise SpecError(
                f'{where}: {key!r} references ${{{name}}}, which is not set in the environment'
            )
        resolved = env[name]
        if refused.search(resolved):
            raise SpecError(
                f'{where}: {key!r}: ${{{name}}} carries shell syntax, which no expanded value '
                f'may hold'
            )
        return resolved

    return _ENV_REF.sub(_resolve, value)


# A name in ``[env]`` or in a check's ``env``. ASCII letters only, matched in full.
_ENV_NAME = re.compile('[A-Za-z_][A-Za-z0-9_]*')
# Any ``${...}``, so that one which is not a ``${CONVOY_*}`` reference is seen.
_ANY_REFERENCE = re.compile('[$][{]([^}]*)[}]')
# ``PATH`` named inside a ``PATH``, in the forms a shell would expand and convoy does not.
_PATH_OF_ITSELF = re.compile(r'\$\{PATH\}|\$PATH(?![A-Za-z0-9_])|%PATH%', re.IGNORECASE)
# The most convoy takes in one variable on Linux: name, ``=``, value and the closing NUL, in
# bytes. It is what Linux passes with 4 KiB pages, 32 of them; larger pages pass more.
_LINUX_VARIABLE_BYTES = 131_072


def _encodable(value: str) -> bool:
    """Whether the system can write *value* into an environment.

    Only a POSIX locale that is not UTF-8 cannot. Asked at load, since a check that could not
    start would end a run after its agent was paid for. The error is not kept: it holds the
    value.
    """
    try:
        os.fsencode(value)
    except UnicodeError:
        return False
    return True


def _refuse_a_path_of_itself(name: str, value: str, who: str) -> None:
    """Refuse a ``PATH`` that means to add to the host's, which it would replace instead."""
    if name.upper() == 'PATH' and _PATH_OF_ITSELF.search(value):
        raise SpecError(
            f'{who} holds a reference to PATH, which is not expanded there: the file replaces '
            'PATH whole, so extend it in run'
        )


def _parse_env(
    data: Mapping[str, Any],
    env: Mapping[str, str],
    where: str,
    table: str,
    check: str | None = None,
) -> dict[str, str]:
    """The ``env`` table of *data*, checked and expanded; ``{}`` when it has none.

    *table* is what the file calls it, for messages, and *check* the name of the check it is
    on. A value may be a secret, so no message quotes one or a part of one: it names the key
    and what is wrong, and at most the name of a ``CONVOY_`` variable. Any other ``${...}`` is
    refused, not left to stand as ``run`` leaves the forms a shell reads, and not quoted, since
    it may be part of a secret. Two names that differ only in case are one variable on Windows,
    so they are taken with one value and refused with two, on every platform.
    """
    if 'env' not in data:
        return {}
    values = data['env']
    if not isinstance(values, Mapping):
        raise SpecError(
            f'{where}: {"env"!r} must be a table of name = "value", got {type(values).__name__}'
        )
    parsed: dict[str, str] = {}
    spelled: dict[str, tuple[str, str]] = {}
    for name, value in cast('Mapping[str, Any]', values).items():
        if not _ENV_NAME.fullmatch(name):
            raise SpecError(
                f'{table}: {name!r} is not a variable name: ASCII letters, digits and _, '
                'not starting with a digit'
            )
        who = f'{table}: {name!r}' + ('' if check is None else f' of check {ascii(check)}')
        if not isinstance(value, str):
            raise SpecError(f'{table}: {name!r} must be a string, got {type(value).__name__}')
        if '\x00' in value:
            raise SpecError(
                f'{table}: {name!r} holds a NUL character, which no environment variable can'
            )
        # Before the references are looked at, so that ``${PATH}`` is told what to do instead,
        # and again after, for what a ``${CONVOY_*}`` variable brought in.
        _refuse_a_path_of_itself(name, value, who)
        for inside in _ANY_REFERENCE.findall(value):
            if not (_ENV_NAME.fullmatch(inside) and inside.startswith('CONVOY_')):
                raise SpecError(
                    f'{table}: {name!r} holds a reference that is not expanded; only '
                    '${CONVOY_*} variables are'
                )
        expanded = expand_env(value, env, table, name, refused=_ENV_VALUE_SYNTAX)
        _refuse_a_path_of_itself(name, expanded, who)
        if not _encodable(expanded):
            raise SpecError(f'{table}: {name!r} cannot be written in the encoding of this system')
        # Found at load for the reason ``_encodable`` is: the check could not start.
        size = len(os.fsencode(name)) + len(os.fsencode(expanded)) + 2
        if sys.platform == 'linux' and size > _LINUX_VARIABLE_BYTES:
            raise SpecError(
                f'{who} is too long: convoy takes at most {_LINUX_VARIABLE_BYTES} bytes in one '
                'variable on Linux, its name, = and closing NUL included, which is what '
                'Linux passes with 4 KiB pages'
            )
        other, held = spelled.setdefault(name.upper(), (name, expanded))
        if held != expanded:
            raise SpecError(
                f'{table}: {other!r} and {name!r} differ only in case and hold different '
                'values; Windows reads them as one variable, so give one value or keep one name'
            )
        parsed[name] = expanded
    return parsed


def _merged_env(shared: Mapping[str, str], own: Mapping[str, str]) -> dict[str, str]:
    """A check's ``env`` over the file's ``[env]``.

    A name the check repeats in another case with another value drops the file's entry, on
    every platform, so that one file gives a check the same variables everywhere. With the same
    value both stay.
    """
    said = {name.upper(): value for name, value in own.items()}
    kept = {name: value for name, value in shared.items() if said.get(name.upper(), value) == value}
    return {**kept, **own}


_SHA256 = re.compile('[0-9A-Fa-f]{64}')


def _parse_pins(data: Mapping[str, Any], env: Mapping[str, str], where: str) -> dict[str, str]:
    """The ``pins`` table of a check: each path expanded, each digest in lower case."""
    if 'pins' not in data:
        return {}
    table = data['pins']
    if not isinstance(table, Mapping):
        raise SpecError(
            f'{where}: {"pins"!r} must be a table of "path" = "sha256", got {type(table).__name__}'
        )
    pins: dict[str, str] = {}
    for written, digest in cast('Mapping[str, Any]', table).items():
        if not (isinstance(digest, str) and _SHA256.fullmatch(digest)):
            raise SpecError(
                f'{where}: the pin of {written!r} must be a SHA-256 digest, 64 hexadecimal '
                + (
                    'characters, got a table; a path with a dot has to be quoted'
                    if isinstance(digest, Mapping)
                    else f'characters, got {digest!r}'
                )
            )
        path = expand_env(written, env, where, 'pins')
        if not path.strip():
            raise SpecError(f'{where}: {"pins"!r} has a blank path')
        if path in pins:
            # A table holds one of the two, so the other digest would go unchecked.
            raise SpecError(f'{where}: {"pins"!r} names {path!r} twice once expanded')
        pins[path] = digest.lower()
    return pins


def _written_pins(data: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """The ``pins`` table of a check :func:`_parse_pins` has accepted, its paths as written."""
    table = cast('Mapping[str, str]', data.get('pins', {}))
    return tuple(sorted((path, digest.lower()) for path, digest in table.items()))


def gate_variables_in(run: str) -> tuple[str, ...]:
    """The ``GATE_VARIABLES`` that the command *run* names, each once, in order."""
    found = (next(filter(None, match.groups())).upper() for match in _GATE_REFERENCE.finditer(run))
    return tuple(dict.fromkeys(found))


def _parse_reads(data: Mapping[str, Any], where: str) -> tuple[str, ...]:
    if 'reads' not in data:
        return ()
    reads = _optional_str_tuple(data, 'reads', where)
    if not reads:
        raise SpecError(
            f'{where}: {"reads"!r} must name at least one of {", ".join(sorted(READS))}'
        )
    for each in reads:
        _in_choices(each, 'reads', where, READS)
    return tuple(dict.fromkeys(reads))


def _parse_check(
    data: Mapping[str, Any], index: int, env: Mapping[str, str], shared: Mapping[str, str]
) -> Check:
    where = f'[[checks]][{index}]'
    blocking = _require_bool(data, 'blocking', where)
    independent = _require_bool(data, 'independent', where) if 'independent' in data else False
    # A blocking independent check is allowed: its independence is enforced
    # fail-closed at gate time by asset isolation, not forbidden here.
    written = CheckText(
        run=_require_str(data, 'run', where), asset=_optional_str(data, 'asset', where) or ''
    )
    # ``repair_hint`` is prose shown to a model; a ``${...}`` in it stays literal.
    repair_hint = _optional_str(data, 'repair_hint', where)
    phases = _optional_str_tuple(data, 'phases', where)
    for phase in phases:
        # A blank phase tag matches no PR, so it would silently narrow the check to
        # nothing. Reject at load, like the other never-blank spec values.
        if not phase.strip():
            raise SpecError(f'{where}: {"phases"!r} entries must be non-empty')
    name = _require_str(data, 'name', where)
    judged_at = _optional_choice(data, 'judged_at', where, JUDGED_AT) or BOTH
    reads = _parse_reads(data, where)
    if not reads and (named := gate_variables_in(written.run)):
        raise SpecError(
            f'[[checks]] {name!r}: run names {named[0]}, which the gate fills only for a check '
            f'that declares reads; declare reads, in a file with convoy_schema = {CONVOY_SCHEMA}, '
            'or give a variable of your own another name'
        )
    run = expand_env(written.run, env, where, 'run', leave_gate_names=True)
    asset = expand_env(written.asset, env, where, 'asset')
    own = _parse_env(data, env, where, f'{where}.env', check=name)
    check = Check(
        name=name,
        run=run,
        blocking=blocking,
        independent=independent,
        asset=asset,
        repair_hint='' if repair_hint is None else repair_hint,
        phases=phases,
        env=CheckEnv(_merged_env(shared, own)),
        timeout_seconds=(
            _require_timeout_seconds(data, where) if 'timeout_seconds' in data else None
        ),
        pins=tuple(_parse_pins(data, env, where).items()),
        requires=_optional_commands(data, 'requires', where),
        environment_exit_codes=_environment_exit_codes(data, where),
        reruns=_optional_repeats(data, 'reruns', where, default=0),
        judged_at=judged_at,
        reads=reads,
        silence_seconds=(
            _require_timeout_seconds(data, f'{where} {name!r}', 'silence_seconds')
            if 'silence_seconds' in data
            else None
        ),
    )
    # The names as the file writes them, not the merged ones: whether a pair in two cases is
    # kept or one of it dropped depends on the expanded values, which differ by machine.
    written = replace(written, pins=_written_pins(data), env_names=tuple(sorted({*shared, *own})))
    return replace(check, written=written)


def _refuse_a_budget(data: Mapping[str, Any], where: str) -> None:
    for forbidden in _FORBIDDEN_PR_KEYS:
        if forbidden in data:
            raise SpecError(
                f'{where}: per-PR {forbidden!r} is not allowed; '
                'budgets are per-role, set [governance.budgets]'
            )


def _parse_pr(data: Mapping[str, Any], index: int) -> PR:
    where = f'[[prs]][{index}]'
    _refuse_a_budget(data, where)
    return PR(
        id=_require_str(data, 'id', where),
        branch=_require_str(data, 'branch', where),
        prompt=_require_str(data, 'prompt', where),
        phase=_require_str(data, 'phase', where),
        depends_on=_optional_str_tuple(data, 'depends_on', where),
        model=_optional_nonempty_str(data, 'model', where),
        tier=_optional_nonempty_str(data, 'tier', where),
        effort=_optional_choice(data, 'effort', where, EFFORT_LEVELS),
        ungated=_optional_bool(data, 'ungated', where, default=False),
    )


# What ``phases_from`` needs of one ``[[prs]]`` table: ``(id, phase, depends_on)``.
_PRRow = tuple[str, str, tuple[str, ...]]


def _pr_rows(data: Mapping[str, Any]) -> list[_PRRow]:
    """A row for each ``[[prs]]`` table, in file order; empty for a file with none."""
    if 'prs' not in data:
        return []
    return [
        (
            _require_str(table, 'id', f'[[prs]][{index}]'),
            _require_str(table, 'phase', f'[[prs]][{index}]'),
            _optional_str_tuple(table, 'depends_on', f'[[prs]][{index}]'),
        )
        for index, table in enumerate(_require_table_array(data, 'prs', 'series.toml'))
    ]


def _read_tasks(data: Mapping[str, Any]) -> tuple[tuple[Task, ...], str]:
    """The tasks of the ``[[prs]]`` tables of *data*, or why they cannot be read.

    Not raised: a gate asked about no task does not read them, and loads the file all the same.
    """
    try:
        rows = _pr_rows(data)
        _dependency_ordered(rows)
        tables = data.get('prs', [])
        tasks = tuple(
            Task(*row, _optional_bool(table, 'ungated', f'[[prs]][{index}]', default=False))
            for index, (row, table) in enumerate(zip(rows, tables, strict=True))
        )
    except SpecError as exc:
        return (), str(exc)
    return tasks, ''


def _pr_tags(prs: Sequence[_PRRow]) -> tuple[str, ...]:
    """The phase tags of *prs*, in file order, without repeats and without blank ones."""
    return tuple(dict.fromkeys(phase for _, phase, _ in prs if phase.strip()))


def _dependency_ordered(prs: Sequence[_PRRow]) -> list[_PRRow]:
    """*prs* in the order a run takes them, a fault of their graph as a ``SpecError``.

    Judged before ``phases_from`` is resolved: an unknown id or a cycle hides which PR
    follows which, and a PR that seems to follow nothing would be left ungated in silence.
    """
    try:
        positions = dependency_order([(pr_id, depends_on) for pr_id, _, depends_on in prs])
    except DagError as exc:
        raise SpecError(str(exc)) from exc
    return [prs[position] for position in positions]


def spelled(name: str) -> str:
    """*name* in quotes, followed by its ``ascii`` form when it is not plain ASCII.

    Two alphabets share letters that look alike, and a refusal that shows one word twice says
    nothing. The first form is for reading, with its accents; the second tells the two apart.
    """
    shown, exact = repr(name), ascii(name)
    return shown if shown == exact else f'{shown} ({exact})'


def unmatched_phases(listed: Sequence[str], declared: Set[str]) -> str:
    """What is wrong with a check's *listed* tags when some are in no ``[[prs]]``; else ``''``.

    The words of pre-flight (``core.preflight.check_phases``), which the loaders say too for
    a file whose check carries ``phases_from``. *listed* is every tag the check has, so that
    it is said to gate nothing only when none of them exists.
    """
    unknown = [phase for phase in listed if phase not in declared]
    if not unknown:
        return ''
    told, known = (', '.join(map(spelled, each)) for each in (unknown, sorted(declared)))
    nothing = ', so this check would gate nothing' if len(unknown) == len(listed) else ''
    return (
        f'phases [{told}] match no [[prs]].phase of this file{nothing}; correct the spelling, '
        f'or declare a [[prs]] with that phase (declared phases: {known or "(none)"})'
    )


def _refuse_a_tag_no_pr_declares(checks: Sequence[Check], prs: Sequence[_PRRow]) -> None:
    """Refuse a check that lists a tag no ``[[prs]]`` declares, as pre-flight would.

    With ``phases_from`` the gate knows the phases of ``[[prs]]``, so asking for one that a
    misspelt tag was meant to be would run the other checks and be green. *checks* have their
    ``phases_from`` resolved, so that one which is wrong in itself has been told first.
    """
    declared = {phase for _, phase, _ in prs}
    for check in checks:
        if fault := unmatched_phases(check.phases, declared):
            raise SpecError(f'[[checks]] {check.name!r}: {fault}')


def _resolve_phases_from(
    tables: Sequence[Mapping[str, Any]],
    checks: Sequence[Check],
    prs: Sequence[_PRRow],
    ordered: Sequence[_PRRow],
) -> tuple[Check, ...]:
    """*checks* with each ``phases_from`` of their *tables* written into their ``phases``.

    *prs* are in the order of the file, *ordered* the same in the order of a run.
    """
    return tuple(
        replace(check, phases=_phases_from(table, check, prs, ordered))
        if 'phases_from' in table
        else check
        for table, check in zip(tables, checks, strict=True)
    )


def _phases_from(
    table: Mapping[str, Any], check: Check, prs: Sequence[_PRRow], ordered: Sequence[_PRRow]
) -> tuple[str, ...]:
    """The phases *check* lists, then those its ``phases_from`` stands for, without repeats.

    ``phases_from`` stands for the phase it names and the phase of every ``[[prs]]`` table
    after the first one carrying it, in the order of the file (not in ``depends_on`` order).
    """
    where = f'[[checks]] {check.name!r}'
    start = _require_str(table, 'phases_from', where)
    if not start.strip():
        raise SpecError(f'{where}: {"phases_from"!r} must be non-empty')
    phases = [phase for _, phase, _ in prs]
    if start not in phases:
        declared = ', '.join(map(spelled, dict.fromkeys(phases))) or 'none'
        why = ''
        if not prs:
            why = ', and the file has no [[prs]]'
        elif (own := next((phase for pr_id, phase, _ in prs if pr_id == start), None)) is not None:
            why = f' ({start!r} is a PR id, whose phase is {own!r})'
        raise SpecError(
            f'{where}: phases_from {spelled(start)} names no [[prs]].phase{why}; '
            f'declared phases: {declared}'
        )
    first = phases.index(start)
    reached = prs[first:]
    for pr_id, phase, _ in reached:
        if not phase.strip():
            # A blank tag cannot stand in ``phases``, and dropping it would ungate that PR.
            raise SpecError(
                f'{where}: phases_from {start!r} reaches a later table, and [[prs]] {pr_id!r} '
                'has a blank phase; give it one'
            )
    gated = tuple(dict.fromkeys((*check.phases, *(phase for _, phase, _ in reached))))
    # Before the followers: a misspelt tag is the fault, not the PR it would leave out.
    if fault := unmatched_phases(gated, set(phases)):
        raise SpecError(f'{where}: {fault}')
    # A red of a check that does not block stops no integration: no PR is left ungated by it.
    if check.blocking:
        _refuse_an_ungated_follower(where, start, gated, prs, first, ordered)
    return gated


def _refuse_an_ungated_follower(
    where: str,
    start: str,
    gated: Sequence[str],
    prs: Sequence[_PRRow],
    first: int,
    ordered: Sequence[_PRRow],
) -> None:
    """Refuse a PR that ``depends_on`` puts after a reached one and the check does not gate.

    ``phases_from`` cuts by the order of the file and a run follows ``depends_on``, so such a
    PR would be integrated after the check began to hold, without it and without a word. The
    reached PRs are ``prs[first:]``; only a table before them can be left out. The graph has
    been judged (:func:`_dependency_ordered`), and *ordered* is *prs* in its order.
    """
    # For each id that follows a reached PR, or is one: the reached PR it follows. In the
    # order of a run a PR is looked at after everything it depends on.
    follows = {pr_id: pr_id for pr_id, _, _ in prs[first:]}
    for pr_id, _, depends_on in ordered:
        found = next((follows[other] for other in depends_on if other in follows), None)
        if found is not None:
            follows.setdefault(pr_id, found)
    for pr_id, phase, depends_on in prs[:first]:
        followed = next((follows[other] for other in depends_on if other in follows), None)
        if followed is None or phase in gated:
            continue
        if not phase.strip():
            # It can be neither listed nor moved after the other until it has a phase.
            raise SpecError(
                f'{where}: phases_from {start!r} leaves out a PR that follows {followed!r}, '
                f'and [[prs]] {pr_id!r} has a blank phase; give it one'
            )
        raise SpecError(
            f'{where}: phases_from {start!r} leaves [[prs]] {pr_id!r} (phase {phase!r}) '
            f'ungated: it follows {followed!r}, which the check gates, and phases_from goes '
            f'by the order of the file. Move the [[prs]] table of {pr_id!r} after that of '
            f"{followed!r}, or list {phase!r} in the check's phases; to leave that PR out on "
            "purpose, drop phases_from and list the wanted tags in 'phases' (the gate then "
            "forgets that PR's phase unless a check lists it or another check keeps phases_from)"
        )


_SHA256_HEX_LENGTH = 64


def _parse_spec_pin(data: Mapping[str, Any]) -> tuple[str, str]:
    """``(spec_path, spec_sha256)`` from ``[series]`` — both set, or both empty.

    Validated here rather than left to the pre-flight so a malformed pin is a located
    ``SpecError`` at load, on every surface, before anything reads the filesystem:

    - **Set together.** A path with no hash pins nothing; a hash with no path cannot be
      resolved. One without the other is an author mid-edit, not a pin.
    - **Relative, never absolute.** A series directory travels by copy — it is untracked by
      the consuming project — so a machine-absolute path is wrong the moment it arrives on
      another machine. Repo-relative is what makes the pin portable.
    - **A real SHA-256 digest.** 64 hex characters. A truncated or half-pasted hash would
      otherwise fail the pre-flight comparison for a reason that looks like spec drift,
      which is the wrong diagnosis to hand someone.
    """
    where = '[series]'
    spec_path = _optional_nonempty_str(data, 'spec_path', where)
    spec_sha256 = _optional_nonempty_str(data, 'spec_sha256', where)
    if (spec_path is None) != (spec_sha256 is None):
        raise SpecError(
            f'{where}: spec_path and spec_sha256 must be set together '
            '(a path with no hash pins nothing; a hash with no path cannot be resolved)'
        )
    if spec_path is None or spec_sha256 is None:
        return '', ''
    if PurePosixPath(spec_path).is_absolute() or PureWindowsPath(spec_path).is_absolute():
        raise SpecError(
            f'{where}: spec_path {spec_path!r} must be repo-relative, not absolute — '
            'a series directory travels by copy, so an absolute path is wrong on arrival'
        )
    digest = spec_sha256.lower()
    if len(digest) != _SHA256_HEX_LENGTH or any(c not in '0123456789abcdef' for c in digest):
        raise SpecError(
            f'{where}: spec_sha256 must be a {_SHA256_HEX_LENGTH}-character SHA-256 hex '
            f'digest, got {spec_sha256!r}'
        )
    return spec_path, digest


# --- public API --------------------------------------------------------------


def _read_toml(text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(f'invalid TOML: {exc}') from exc
    except ValueError as exc:
        # From ``int``, whose own words are advice on a setting of Python.
        raise SpecError('invalid TOML: a number has more digits than Python reads') from exc


_TOO_DEEP = 'invalid TOML: a value is nested too deep to be read'


def _read_gate_toml(text: str) -> dict[str, Any]:
    """:func:`_read_toml`, and a refusal of its kind for a text nested too deep to be read."""
    try:
        return _read_toml(text)
    except RecursionError:
        raise SpecError(_TOO_DEEP) from None


def load_series(text: str, *, env: Mapping[str, str] | None = None) -> Series:
    """Parse and validate TOML *text* into a ``Series``.

    Raises ``SpecError`` on any invalid input, including malformed TOML.
    """
    data = _read_toml(text)
    _refuse_by_the_stamp(data, frozenset(_KNOWN_KEYS))

    series_table = _require_table(data, 'series', 'series.toml')
    branches = _parse_branches(_require_table(data, 'branches', 'series.toml'))
    paths = _parse_paths(_require_table(data, 'paths', 'series.toml'))
    governance = _parse_governance(_require_table(data, 'governance', 'series.toml'))
    review = _parse_review(_require_table(data, 'review', 'series.toml'))

    check_tables = _require_table_array(data, 'checks', 'series.toml')
    resolved_env = os.environ if env is None else env
    shared = _parse_env(data, resolved_env, 'series.toml', '[env]')
    checks = tuple(
        _parse_check(table, i, resolved_env, shared) for i, table in enumerate(check_tables)
    )

    pr_tables = _require_table_array(data, 'prs', 'series.toml')
    prs = tuple(_parse_pr(table, i) for i, table in enumerate(pr_tables))

    # Rule 4: every depends_on id must resolve to a defined PR id.
    defined_ids = {pr.id for pr in prs}
    for pr in prs:
        for dependency in pr.depends_on:
            if dependency not in defined_ids:
                raise SpecError(
                    f'[[prs]] {pr.id!r}: depends_on {dependency!r} is not a defined PR id'
                )

    pr_phases: tuple[str, ...] = ()
    if any('phases_from' in table for table in check_tables):
        rows = [(pr.id, pr.phase, pr.depends_on) for pr in prs]
        checks = _resolve_phases_from(check_tables, checks, rows, _dependency_ordered(rows))
        pr_phases = _pr_tags(rows)

    spec_path, spec_sha256 = _parse_spec_pin(series_table)
    return Series(
        id=_require_str(series_table, 'id', '[series]'),
        version=_require_str(series_table, 'version', '[series]'),
        spec_path=spec_path,
        spec_sha256=spec_sha256,
        branches=branches,
        paths=paths,
        governance=governance,
        review=review,
        checks=checks,
        prs=prs,
        pr_phases=pr_phases,
        repeat_after_kill=_parse_repeat_after_kill(data),
    )


def _unread_keys(data: Mapping[str, Any], read: frozenset[str]) -> tuple[Advisory, ...]:
    """One ``spec`` advisory for each name no loader reads in the tables of *data* among *read*.

    None for a file with the stamp, whose loader has refused each of them.
    """
    found: list[Advisory] = []
    for label, where, table in _tables(data, read):
        for name, value in table.items():
            if label == '[series]' and name == 'env':
                # Said in words of its own: written under ``id``, a table of variables reads
                # as set, and nothing is.
                message = (
                    "convoy does not read the key 'env' there: it reads the top-level [env] "
                    'table and the env of a [[checks]] table'
                )
                found.append(Advisory(kind='spec', where=where, message=message))
            elif label == '[series]' and name == 'convoy_schema':
                message = f"convoy does not read the key 'convoy_schema' there: {_STAMP_PLACE}"
                found.append(Advisory(kind='spec', where=where, message=message))
            elif name not in _KNOWN_KEYS[label]:
                what = 'key'
                if not label:
                    what = f'top-level {"table" if _is_table(value) else "key"}'
                found.append(_unread(where, what, name, _KNOWN_KEYS[label]))
    return tuple(found)


def _unread(where: str, what: str, name: str, known: frozenset[str]) -> Advisory:
    """The advisory for one unread *name*, with the nearest known name when one is close."""
    message = f'convoy does not read the {what} {name!r}'
    near = _nearest(name, known)
    if near is not None:
        message += f'; did you mean {near!r}?'
    return Advisory(kind='spec', where=where, message=message)


def unread_key_advisories(text: str) -> tuple[Advisory, ...]:
    """The names of *text* that convoy does not read, in every table of a series file.

    *text* is a file a loader has accepted. A gate spec carries the same list
    (``GateSpec.advisories``) for the tables the gate reads; this is for a caller of
    :func:`load_series`, which keeps it off the series and so off a run's report.
    """
    return _unread_keys(tomllib.loads(text), frozenset(_KNOWN_KEYS))


def lookalike_phase_advisories(prs: Sequence[tuple[str, str]]) -> tuple[Advisory, ...]:
    """A ``spec`` advisory for each set of phases that differ only in case or in end spaces.

    *prs* is ``(id, phase)`` of each ``[[prs]]`` in file order. For a file whose check carries
    ``phases_from``: the gate then knows each spelling as a phase of its own, so one written
    for another passes with the checks that do not name a phase, and nothing else says so.
    A gate spec carries these after the unread names; ``convoy validate`` asks here.
    """
    spellings: dict[str, dict[str, list[str]]] = {}
    for pr_id, phase in prs:
        if phase.strip():
            alike = spellings.setdefault(phase.strip().casefold(), {})
            alike.setdefault(phase, []).append(pr_id)
    found: list[Advisory] = []
    for alike in spellings.values():
        if len(alike) < 2:
            continue
        named = ' and '.join(
            f'{phase!r} (PR {", ".join(map(repr, ids))})' for phase, ids in alike.items()
        )
        message = (
            f'phases {named} differ only in case or in the spaces at their ends, and are '
            'taken as different phases: a check that lists only one of them does not gate '
            'the other'
        )
        found.append(Advisory(kind='spec', where='[[prs]]', message=message))
    return tuple(found)


def load_gate_spec(text: str, *, env: Mapping[str, str] | None = None) -> GateSpec:
    """Parse TOML *text* into the subset a gate-only invocation needs.

    Accepts a full series.toml unchanged — ``[[checks]]``, ``[env]`` and ``[governance]
    timeout_seconds`` are read, the value of every *orchestration* field is ignored — and equally a
    minimal file carrying only ``[series] id`` and ``[[checks]]``. One exception: when a
    check carries ``phases_from``, the ``id``, ``phase`` and ``depends_on`` of each
    ``[[prs]]`` table are read to resolve it, and the phases are kept as
    ``GateSpec.pr_phases``. A fault of that graph is then refused here, and so is a check
    that lists a tag no ``[[prs]]`` declares. Without the key, a fault in the values of
    ``[[prs]]`` refuses no load: the tables are kept as ``GateSpec.tasks``, and why they cannot
    be read as ``GateSpec.tasks_fault``, for a gate asked about a task. The names of their keys
    are checked all the same.

    The check tables go through the same parser as :func:`load_series`, so a check means
    exactly the same thing to ``gate`` as to ``run``. Raises ``SpecError`` on any invalid input,
    including malformed TOML, a missing id, an empty or absent ``[[checks]]``, a
    ``[governance]`` that is present but not a table (ignoring orchestration fields is
    deliberate; silently accepting a malformed section is not), and — one place this
    loader is STRICTER than :func:`load_series` — duplicate check names, because the
    gate envelope keys per-check results by name and a hand-authored gate-only file
    meets no pre-flight that would catch the collision.

    In a file without the schema stamp, a name that no loader reads at the top level, in
    ``[series]``, ``[governance]``, a ``[[checks]]`` table or a ``[[prs]]`` table is not
    refused: it is told on the result's ``advisories`` (:func:`unread_key_advisories`). In a
    file with the stamp it is refused. A top-level ``check`` table is refused either way, and so
    is a NUL in the ``run`` or the ``asset`` of a check, which :func:`load_series` takes. A text
    nested too deep to be read is refused as malformed TOML, where that one raises the
    ``RecursionError``.
    """
    data = _read_gate_toml(text)
    _refuse_by_the_stamp(data, _GATE_TABLES)
    # Without the stamp too: the checks of such a table would not run while the gate is green.
    if fault := _check_table_fault(data) or _nul_fault(data):
        raise SpecError(fault)

    series_table = _require_table(data, 'series', 'series.toml')
    check_tables = _require_table_array(data, 'checks', 'series.toml')
    if not check_tables:
        raise SpecError('series.toml: [[checks]] must declare at least one check')
    resolved_env = os.environ if env is None else env
    shared = _parse_env(data, resolved_env, 'series.toml', '[env]')
    checks = tuple(
        _parse_check(table, i, resolved_env, shared) for i, table in enumerate(check_tables)
    )
    seen: set[str] = set()
    for check in checks:
        if check.name in seen:
            raise SpecError(
                f'[[checks]]: duplicate check name {check.name!r} — the gate envelope '
                f'reports results by name, so a collision is silently ambiguous'
            )
        seen.add(check.name)
    pr_phases: tuple[str, ...] = ()
    alike: tuple[Advisory, ...] = ()
    if any('phases_from' in table for table in check_tables):
        rows = _pr_rows(data)
        ordered = _dependency_ordered(rows)
        checks = _resolve_phases_from(check_tables, checks, rows, ordered)
        _refuse_a_tag_no_pr_declares(checks, rows)
        pr_phases = _pr_tags(rows)
        alike = lookalike_phase_advisories([(pr_id, phase) for pr_id, phase, _ in rows])

    timeout = DEFAULT_GATE_TIMEOUT_SECONDS
    if 'governance' in data:
        governance = _require_table(data, 'governance', 'series.toml')
        if 'timeout_seconds' in governance:
            timeout = _require_timeout_seconds(governance, '[governance]')

    tasks, tasks_fault = _read_tasks(data)
    return GateSpec(
        tasks=tasks,
        tasks_fault=tasks_fault,
        id=_require_str(series_table, 'id', '[series]'),
        checks=checks,
        timeout_seconds=timeout,
        advisories=(*_unread_keys(data, _GATE_TABLES), *alike),
        pr_phases=pr_phases,
        repeat_after_kill=_parse_repeat_after_kill(data),
    )


def _check_table(check: Check) -> dict[str, Any]:
    """One ``[[checks]]`` table for ``dump_series``.

    ``asset``, ``repair_hint``, ``phases``, ``env``, ``pins``, ``requires``, ``reads`` and
    ``environment_exit_codes`` are omitted when empty, ``reruns`` when 0, ``judged_at`` when
    ``both``, and ``timeout_seconds`` and ``silence_seconds`` when unset (each re-parses as its own
    default), so a check that never used them round-trips to the same minimal table. ``phases`` is
    the resolved list, so no ``phases_from`` is written. ``env`` is the merged one, values included,
    so no ``[env]`` is written: the dump is a series file, not a record.
    """
    table: dict[str, Any] = {
        'name': check.name,
        'run': check.run,
        'blocking': check.blocking,
        'independent': check.independent,
    }
    if check.asset:
        table['asset'] = check.asset
    if check.repair_hint:
        table['repair_hint'] = check.repair_hint
    if check.phases:
        table['phases'] = list(check.phases)
    if check.env:
        table['env'] = dict(check.env)
    if check.timeout_seconds is not None:
        table['timeout_seconds'] = check.timeout_seconds
    if check.pins:
        table['pins'] = dict(check.pins)
    if check.requires:
        table['requires'] = list(check.requires)
    if check.environment_exit_codes:
        table['environment_exit_codes'] = list(check.environment_exit_codes)
    if check.reruns:
        table['reruns'] = check.reruns
    if check.judged_at != BOTH:
        table['judged_at'] = check.judged_at
    if check.reads:
        table['reads'] = list(check.reads)
    if check.silence_seconds is not None:
        table['silence_seconds'] = check.silence_seconds
    return table


def dump_gate_spec(spec: GateSpec) -> str:
    """Serialize a gate-only spec: the schema stamp, ``[series] id``, ``[[checks]]``, and the
    timeout and ``[gate]`` when set.

    ``[governance] timeout_seconds`` is written only when it differs from the default, so
    a spec that never set it round-trips to the same minimal file. A spec whose checks
    were expanded at load dumps the expanded values, so the dump is a record of what ran,
    not a copy of what was written.
    """
    data: dict[str, Any] = {'convoy_schema': CONVOY_SCHEMA, 'series': {'id': spec.id}}
    if spec.timeout_seconds != DEFAULT_GATE_TIMEOUT_SECONDS:
        data['governance'] = {'timeout_seconds': spec.timeout_seconds}
    if spec.repeat_after_kill != DEFAULT_REPEAT_AFTER_KILL:
        data['gate'] = {'repeat_after_kill': spec.repeat_after_kill}
    data['checks'] = [_check_table(check) for check in spec.checks]
    return tomli_w.dumps(data)


def _pr_table(pr: PR) -> dict[str, Any]:
    """One ``[[prs]]`` table for ``dump_series``.

    ``model``, ``tier`` and ``effort`` are omitted when unset (each re-parses as its
    ``None`` default), and ``ungated`` when false, so a PR that inherits ``[governance]``
    round-trips to the same minimal table.
    """
    table: dict[str, Any] = {
        'id': pr.id,
        'branch': pr.branch,
        'prompt': pr.prompt,
        'phase': pr.phase,
        'depends_on': list(pr.depends_on),
    }
    if pr.model is not None:
        table['model'] = pr.model
    if pr.tier is not None:
        table['tier'] = pr.tier
    if pr.effort is not None:
        table['effort'] = pr.effort
    if pr.ungated:
        table['ungated'] = True
    return table


def dump_series(series: Series) -> str:
    """Serialize a ``Series`` back to TOML text.

    Round-trips: ``load_series(dump_series(s)) == s`` for every valid ``s``, with one
    exception: a value that expanded into another ``${...}`` (``$${CONVOY_X}`` where the
    variable holds ``{a}``), which the dump writes as expanded and a load reads again.
    Optional ``None`` fields — on ``[governance]`` and on each ``[[prs]]`` table — are
    omitted (``tomli_w`` cannot encode ``None``) and re-parse as their ``None`` default.
    """
    governance: dict[str, Any] = {
        'effort': series.governance.effort,
        'permission_mode': series.governance.permission_mode,
        'timeout_seconds': series.governance.timeout_seconds,
    }
    if series.governance.model is not None:
        governance['model'] = series.governance.model
    if series.governance.tier is not None:
        governance['tier'] = series.governance.tier
    # Omitted when empty, like the other optional governance fields, so a series that
    # carries no table round-trips to the same minimal file. Taught here deliberately:
    # the dumper builds this dict key by key, so a field it does not know is dropped,
    # and any read-modify-write would erase the lineup the artefact carried.
    if series.governance.tier_models:
        governance['tier_models'] = dict(series.governance.tier_models)
    governance['budgets'] = {
        'implementation': series.governance.budgets.implementation,
        'review': series.governance.budgets.review,
        'fix': series.governance.budgets.fix,
    }
    governance['tools'] = {
        'implementation': list(series.governance.tools.implementation),
        'review': list(series.governance.tools.review),
        'fix': list(series.governance.tools.fix),
    }

    # ``spec_path`` / ``spec_sha256`` are omitted when unset (each re-parses as its empty
    # default), so a series that carries no pin round-trips to the same minimal table.
    series_table: dict[str, Any] = {'id': series.id, 'version': series.version}
    if series.spec_path:
        series_table['spec_path'] = series.spec_path
        series_table['spec_sha256'] = series.spec_sha256

    document: dict[str, Any] = {
        'convoy_schema': CONVOY_SCHEMA,
        'series': series_table,
        'branches': {'base': series.branches.base, 'integration': series.branches.integration},
        'paths': {'prompts': series.paths.prompts, 'outputs': series.paths.outputs},
        'governance': governance,
        'review': {
            'blocking': series.review.blocking,
            'max_fix_attempts': series.review.max_fix_attempts,
        },
        'checks': [_check_table(check) for check in series.checks],
        'prs': [_pr_table(pr) for pr in series.prs],
    }
    if series.repeat_after_kill != DEFAULT_REPEAT_AFTER_KILL:
        document['gate'] = {'repeat_after_kill': series.repeat_after_kill}

    return tomli_w.dumps(document)
