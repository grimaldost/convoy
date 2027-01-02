# convoy — C1/C3: the formats

> Draft, 2026-07-03. convoy's public formats — the **series spec** it reads, the
> **telemetry** a run writes, the **folder** a gate leaves and the **settings of a machine**. These
> are convoy's own, general-purpose, and
> self-contained: any tool can author a series or consume the telemetry. All are
> versioned; fields are added, never renamed or repurposed.

## The series spec — `series.toml`

Plain TOML value types only (scalars, arrays, tables, arrays-of-tables), so a
spec can be machine-generated and round-tripped losslessly. A series is a DAG of
PR-sized tasks plus the governance and gate that apply to them.

| Section | Fields | Meaning |
|---|---|---|
| `[series]` | `id`, `version`, `spec_path`, `spec_sha256` | Series identity, plus an optional pin naming the spec it was decomposed from |
| `[branches]` | `base`, `integration` | Fixture staged on `base`; integrated result on `integration` |
| `[paths]` | `prompts` (dir), `outputs` (dir) | Asset locations; **absolute paths accepted** so assets can live outside the scored workspace |
| `[governance]` | `model` (or `tier`), `effort`, `permission_mode`, `timeout_seconds`, optional `tier_models` | The default per-spawn governance; a `[[prs]]` table may override `model`/`tier`/`effort` for itself. `tier_models` is the tier-to-model table THIS series carries: it outranks convoy's built-in floor, so the run resolves from its own file rather than from whatever the installed build ships (ADR-0010). Any tier that falls through to the floor raises a pre-flight advisory naming it |
| `[governance.budgets]` | `implementation`, `review`, `fix` | USD ceiling per role |
| `[governance.tools]` | `implementation`, `review`, `fix` | Tool allow-list per role |
| `[review]` | `blocking` (optional), `max_fix_attempts` | `max_fix_attempts` bounds the fix loop; `blocking` is **reserved** for an optional blocking LLM self-review the v1 headless driver does not run — optional, default `false` (the deterministic `[[checks]]` gate is the sole merge arbiter) |
| `[gate]` | `repeat_after_kill` | Optional, and needs the schema stamp. How often the gate repeats a check that a limit killed (see "Settings") |
| `[env]` | any variable name | Optional. Environment variables set for every check, each a string (see "The environment of the checks") |
| `[[checks]]` | `name`, `run`, `blocking`, `independent`, `asset`, `repair_hint`, `phases`, `phases_from`, `timeout_seconds`, `silence_seconds`, `env`, `pins`, `requires`, `environment_exit_codes`, `reruns`, `judged_at`, `reads` | The gate — shell checks; `independent = true` marks an author-supplied, implementer-unreachable check (see [01-gate.md](01-gate.md)); `asset` is an optional absolute out-of-tree path to a blocking independent check's oracle; `repair_hint` is an optional one-line repair recipe (a command or instruction) appended verbatim to the fix brief when THAT check runs and fails (a failed pin leaves it out); `phases` is an optional list of `[[prs]].phase` tags this check gates; `phases_from` is one such tag, standing for it and every later one (below); with neither (the default) the check gates every PR; `timeout_seconds` is an optional limit for this check in place of `[governance] timeout_seconds`, and `silence_seconds` an optional one on how long it prints nothing (both below); `env` is an optional table of variables for this check alone, over `[env]`; `pins` is an optional table from the path of a file the check runs to its SHA-256 (see "Pinned files"); `judged_at` is the judging point of the check ("The judging point"); `reads` says that the check reads the base, the history or the branch name ("What a check reads") |
| `[[prs]]` | `id`, `branch`, `prompt`, `phase`, `depends_on`, `model`, `tier`, `effort`, `ungated` | The PR decomposition as a DAG; `model`/`tier`/`effort` are optional per-PR overrides; `ungated` says to `convoy gate` that no blocking check need gate it |

**Names convoy does not read.** In a file with the schema stamp (below) such a name is
refused. In a file without it, a top-level key or table that is not in the table above, or a
key that convoy does not read in one of those tables, is not refused for that: a file that is
accepted otherwise loads and runs as if it were absent. A top-level `extra` or `gate`, a
check's `requires`, `environment_exit_codes`, `reruns`, `judged_at` or `reads`, and a `[[prs]]`
table's `ungated`, are not such names: each ships with the stamp, and is refused without it
(below). A required table under a mistyped
name and under no right one (`[gouvernance]` for `[governance]` in a series) is refused as
missing, with no suggestion. `convoy gate`, `convoy_gate` and `convoy validate` tell each unread
name in an advisory of kind `spec`, with the nearest known name when one is close. The gate tells those
of the top level, `[series]`, `[governance]`, each `[[checks]]` table and each `[[prs]]` table;
`convoy validate` of a series tells them in `[branches]`, `[paths]`, `[review]`,
`[governance.budgets]` and `[governance.tools]` too, which the gate does not read. The gate
envelope lists them before its `shell` advisories, `convoy gate`
and `convoy validate` print them on stderr, and they change no verdict and no exit code.
The brief envelope, the hook's output and a run's report do not carry them, and neither does a
refusal, whose usage envelope has no advisories. So a check that says `phase = "core"` where
`phases` was meant, in a gate asked for that phase, is answered by the refusal of the phase
alone when nothing else makes the phase known: `convoy gate` has named the key on stderr, and
`convoy_gate` names it nowhere. The phase is known when another check lists it, or when
`[[prs]]` declares it in a file with `phases_from`; the gate then runs, the misspelt check with
it since it is unscoped, and names the key in its advisories. An `env` written inside
`[series]` gets one, which says where it is read. Under `[governance]`, a full series with an
unknown key is refused by `validate` and `run`, stamp or no stamp; `gate` tells it, and so does
`validate` of a gate-only file.
Two other things are told in advisories of the same kind: `[[prs]]` phases that differ only in
case or in end spaces, in a file with `phases_from` (below, under that key), and a key of the
machine's settings file that convoy does not know, which the gate tells and `validate` does
not (under "One gate at a time", below).

**A top-level `check` table is refused, stamp or no stamp.** Written `[[check]]` or `[check]`, it
is `[[checks]]` misspelt, and the checks in it would not run while the gate is green.
`convoy gate`, `convoy gate --trust`, `convoy_gate`, `convoy verify` and `convoy validate` (of a
series too) refuse the file with exit code 3 and name `[[checks]]`; `--trust` then pins nothing,
and the hook judges nothing by the file. `convoy run`,
which reads the file with a loader of its own, neither refuses nor tells it in a file without
the stamp.

`spec_path` / `spec_sha256` are the **spec pin**: the repo-relative path of the spec this
series was decomposed from, and the SHA-256 of its contents at that moment. Optional, and
set together — a path with no hash pins nothing, a hash with no path cannot be resolved.
Repo-relative is enforced: an absolute path is rejected at load, because a series directory
travels by copy and a machine-absolute path in it is wrong on arrival. Pre-flight resolves
the path against the workspace and compares the hash, and **fails the run before the first
spawn is purchased** — the point is that no paid run executes against a spec that has moved
since decomposition. A matching pin is then recorded on the `run_start` line, so the join
key reaches the run record rather than stopping at the series file, and "which version of
which spec produced this run" stays answerable afterwards. A series with no pin behaves
exactly as before the keys existed.

`permission_mode` ∈ {`acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk`,
`plan`} plus the legacy `default`; convoy never *forces* `bypassPermissions` (a caller
may set it; the field is required and passed through unchanged — convoy supplies no
permission mode of its own).

`effort` ∈ {`low`, `medium`, `high`, `xhigh`, `max`}, allow-listed at load like
`permission_mode` and for a sharper reason. The agent CLI *rejects* an unknown permission
mode, so a typo there fails loudly on its own; it only *warns* on an unknown effort and
then runs at its own default. An unvalidated typo therefore produced a run whose series
file and whose ledger both named a level the spawn never used — silent, undetectable
downstream, and corrupting exactly the comparison the ledger exists to support. The
resolved value is now also recorded on each `spawn_complete` line as `effort`, so a
divergence is at least visible after the fact.

Per-PR governance follows four rules:

1. A `[[prs]]` `model`/`tier`/`effort` key wins for that PR; `[governance]` is the
   fallback when the key is absent.
2. A PR that sets `model` **or** `tier` supplies **both** — its `(model, tier)` pair
   replaces the series pair, which is not consulted. So a series `model` never shadows
   a per-PR `tier` (model resolution prefers model over tier, so an independent merge
   would silently pick the wrong one).
3. Both spawns of a PR — implementation and fix — resolve the same value, so a repair
   never runs on a different model than the work it repairs.
4. `[governance]` must still resolve a model even when every PR overrides it: it is the
   fallback and the audit baseline, and the pre-flight resolves it too.

- **`asset`** is the optional out-of-tree path to a blocking independent check's
  oracle. Its isolation is verified **fail-closed at gate time**, not at spec-load:
  a blocking independent check with no `asset`, an `asset` inside the scored
  workspace, or a missing `asset` **fails closed** (a synthetic failing result; the
  check is not run). See [01-gate.md](01-gate.md). It is empty (and omitted from a
  round-tripped spec) for any check that does not use it. That guard is the field's
  **only** consumer, so an `asset` on a check that is not both blocking and independent
  is inert — accepted, round-tripped, and read by nothing. Pre-flight says so with an
  advisory naming the missing flag, rather than rejecting it: the field changes no
  behaviour, so the series is unusual rather than invalid.
- **`run` and `asset` expand `${CONVOY_*}` from the environment at load**, but for
  `${CONVOY_TASK}`, `${CONVOY_MEMBER_TASKS}` and `${CONVOY_BASE}`, which a gate fills in `run`
  alone ("What a check reads"). Only the
  braced form of a `CONVOY_`-prefixed name expands (`$NAME` and `%NAME%` pass through,
  so a command keeps its own shell syntax on either platform; any other `${NAME}` is
  refused — a spec is not a channel for pulling arbitrary variables into a command); an
  unset name is a `SpecError` naming the field and the variable, because a check whose
  path cannot resolve here is not runnable here, and so is a value carrying shell
  syntax (quotes, `$`, `;` and the like): the expansion is textual, into a string a
  shell will read. The
  convention this serves is `${CONVOY_ORACLES}`: a project's held-out oracles live
  out-of-tree under that directory and a check names them without baking one machine's
  path into the spec. `repair_hint` is prose and is never expanded.
- **The gate is series-global by default, and may be scoped by phase.** A check with
  neither `phases` nor `phases_from` runs after **every** PR — the default, so a series
  that scopes nothing behaves as it always did. A check that names `phases` gates only the PRs whose
  `[[prs]].phase` tag is among them, which is what makes an *incremental* series
  runnable: PR1 is not gated on a check belonging to a phase PR4 will land. Scoping
  narrows *which checks run*, never what a red means — whatever is selected is judged
  under the same rules, and a blocking red still blocks (ADR-0008). A PR's checks
  resolve once and the fix re-gate reuses them, so a repair is judged by exactly the
  checks that failed it.
- **`phases_from = "<phase>"` stands for that phase and the ones after it.** It means the
  named phase and the phase of every `[[prs]]` table after the first one carrying it, **in
  the order of the file** (the tables it *reaches*). A run executes PRs in `depends_on` order,
  so a PR written before them may still run after one of them. In a file with the key, both
  loaders first refuse an `id` given twice, a `depends_on` that names no PR and a cycle, any of
  which hides what follows what. Then, when a PR depends, directly or through others, on a
  reached one and a **blocking** check does not gate its phase, it would be integrated without
  the check: the file is refused, naming the check, the PR and the reached PR it follows. Move
  its table after that one or list its phase in `phases`; where leaving it out is meant, list
  the wanted tags in `phases` and drop `phases_from` (the gate then forgets the phase of the PR
  left out, unless a check lists it or another check keeps `phases_from`). A check that does not
  block refuses no follower. A tag the check lists that no `[[prs]]` declares is refused first,
  by both loaders. The opposite case is allowed: a reached PR that `depends_on` runs before the
  named phase is still gated, and is red there if the phase has not landed. A check is selected by
  tag, so an earlier PR carrying the same tag as a later one is gated too. Both loaders resolve
  the key when the file loads, into the check's `phases`: the listed tags first, then the others
  in file order, without repeats. Selection, the envelope and the hook see `phases` alone, and a
  dumped file holds the resolved list. It is also refused, naming the check, when it names no
  `[[prs]].phase` or the file has no `[[prs]]` (the message gives the declared phases and, for a
  PR's `id`, that PR's phase), and when a later table's phase is blank. A gate-only load reads
  the `id`, `phase` and `depends_on` of `[[prs]]` for a file that carries `phases_from` (a table
  without `depends_on` depends on nothing), and otherwise reads their values only for a gate
  asked about a task ("Judging tasks"); the names of their keys are still checked. The key
  therefore needs `[[prs]]`, and `convoy validate` then judges the file as a full series,
  although `convoy gate` runs it.
- **The gate knows the phases of `[[prs]]` in a file with `phases_from`.** Beside the tags the
  checks list, `--phase` (`phases` over MCP) accepts every phase a `[[prs]]` table declares, and
  takes the checks a run takes for it: a tag only `[[prs]]` declares runs the unscoped checks,
  and is refused like any selection when none of them is blocking. The hook's marker does the
  same for a phase it can spell: it is split at commas, ends at `]` and is read without the
  spaces around a tag. The refusal of a phase nobody declares gives each phase in quotes and,
  for one that is not plain ASCII, the escaped form too, `'mаx' ('m\u0430x')`, because letters
  of two alphabets can look alike.
  Without `phases_from` only the tags the checks list are known, and a phase asked for reads
  no value of `[[prs]]`, although the names of its keys are still checked. A
  dumped file holds no `phases_from`, so it no longer declares the others. Phases of
  `[[prs]]` that differ only in case or in spaces at their ends are different phases; in a file
  with the key, the gate's envelope and `convoy validate` name them, and their PRs, in a `spec`
  advisory.
- **A `phases` tag no PR declares is a load-time-adjacent pre-flight error.** A typo
  would reduce the check to gating nothing, and a check that never runs is worse than a
  missing one, because the series still looks gated. In a file with `phases_from` the gate
  loader refuses it too, in the same words, since the gate then knows the phases of `[[prs]]`
  and would run the other checks for the tag that was meant. A PR that *no blocking check*
  gates is allowed — it integrates unverified, which is a legitimate authoring choice —
  and pre-flight reports it as a non-blocking **advisory**, not a problem. A gate asked about
  that task refuses it unless its table states `ungated` ("Judging tasks"), which is for the gate
  alone: pre-flight advises such a PR all the same.
- **A tag `--phase` would refuse is advised by `convoy validate`.** When at least one check is
  scoped, each PR whose phase the gate does not know gets an advisory of kind `gate`: a phase
  in no check's `phases`, in a file without `phases_from`. The unscoped checks gate the PR in
  a run all the same. A PR that no blocking check gates has its own advisory and is not named
  twice. `validate` alone says this; `convoy run`, its dry run and the `run_start` line do not.
- **`timeout_seconds` on a check is the limit of that check.** It is a whole number above 0
  and at most 2592000 (30 days, less than the longest wait that works on every system), as
  `[governance] timeout_seconds` is, and replaces that value for the check, in a run as in a gate.
  Anything else is refused at load. Each check entry of the envelope has `timeout_seconds`, the
  limit that applied, and the `detail` of a check that ran past it begins `timed out after
  <limit>s`. The hook, and `convoy validate` for a gate-only file, add up the limits of all the
  checks of the file that a hook may run, those judged at `attempt` with no `reads`, to know how
  long its gate can take. A convoy older than the key does not read it: the check has the limit of
  the file.
- **`silence_seconds` on a check ends it when it prints nothing for that long.** It has the range of
  `timeout_seconds`, needs the schema stamp, and counts from the last output on either stream, or
  from the start. It is off unless a check states it, since a suite that keeps its output until it
  ends, as many do when they write to a pipe, is silent and well. The time limit applies beside it,
  so a `silence_seconds` above that has no effect. `convoy run` honours it too.
- **`[governance.budgets]` and `[governance.tools]` each require all three roles**
  — `implementation`, `review`, and `fix`. A missing role is a load-time error. The
  **`review` role is reserved**: the v1 headless driver spawns only `implementation` and
  `fix`, so a `review` budget and tool allow-list are required for forward-compatibility
  but have no effect in v1 — the same reserved status as `[review].blocking`.
- **Every budget must be `> 0`.** A `0` (or negative) budget is rejected at load;
  a `0` budget would otherwise silently disable the spawn's `--max-budget-usd` cap
  (unlimited spend), so it is a footgun convoy refuses.
- **`budget`/`budgets` are rejected per PR.** Budgets are per-role
  (`implementation`/`review`/`fix`), so a per-PR scalar `budget` has no role to bind
  to — a different axis, not a narrower version of the per-PR `model`/`tier`/`effort`
  override. A `[[prs]]` table carrying either key is a load-time error.
- **"Phase" has two unrelated meanings.** The governance **role**
  (`implementation` / `review` / `fix`) — what `[governance.budgets]`,
  `[governance.tools]`, and the spawn resolution key on — is distinct from the
  `[[prs]].phase` grouping tag on the DAG. PR execution order is
  determined by `depends_on`; the `phase` tag imposes no cross-phase ordering. The
  distinction matters more now that the tag is load-bearing: `[[checks]].phases`
  selects on the **grouping tag**, never on the role, and renaming a PR's phase
  changes which checks gate it.

### Worked example

```toml
[series]
id = "add-comparison-ops"
version = "1"

[branches]
base = "convoy/base"
integration = "convoy/integration"

[paths]
prompts = "/abs/series/prompts"        # the series root holds prompts/, oracles/,
outputs = "/abs/series/outputs"        # outputs/ — and the scored workspace/ as a subdir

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
repair_hint = "regenerate fixtures with scripts/gen_fixtures.py before rerunning"  # optional

[[checks]]
name = "type-contract"
run = "python /abs/series/oracles/type_probe.py"   # author-supplied, in the series root's oracles/
asset = "/abs/series/oracles/type_probe.py"        # committable, yet outside the scored workspace/
blocking = true
independent = true

[[prs]]
id = "pr-1-lexer"
branch = "convoy/pr-1"
prompt = "01-lexer.md"
phase = "core"
depends_on = []
tier = "weak"                          # this PR overrides the series tier for itself

[[prs]]
id = "pr-2-parser"
branch = "convoy/pr-2"
prompt = "02-parser.md"
phase = "core"
depends_on = ["pr-1-lexer"]            # no per-PR governance: inherits [governance]
```

### Validation (pure) vs. probing (shell)

`spec.py` validates *structure* purely (required fields, types, `depends_on`
references resolve; per-PR governance keys are optional, `budget`/`budgets` are
rejected); DAG acyclicity and duplicate-id
detection are the pure pre-flight's job (`core/preflight.check_dag` via `dag.order`),
run by `convoy validate` and by `convoy run` before any mutation — not `load_series`'s, except
in a file with `phases_from`: there both loaders judge the graph at load, and a fault of it is
a spec error and no `dag` problem. Anything that touches
the filesystem — do `[paths]` exist, and does a blocking `independent` check's
asset live **outside the scored workspace and exist**, does a pinned file hold the bytes it
was pinned with — is a **shell** concern (`fs_probe.py`, `pin_probe.py`), fed back into the pure verdict as data. convoy verifies workspace
containment (the asset is outside the scored tree) and existence; it does **not**
verify write permissions. `spec.py` never reads the disk.

`convoy run` has one refusal of its own in pre-flight, a check that declares `reads` (`reads`
problem): `validate` accepts that file.

### The schema stamp

`convoy_schema = 1` at the top of the file, above its first table, says which schema the file
is written for. It is not `[series].version`, which is the series' own version. In a file that
carries it:

- A name no loader reads is **refused**, in every table a loader reads. The gate's loader reads
  the top level, `[series]`, `[governance]`, `[gate]`, `[[checks]]` and `[[prs]]`; the run's reads
  those and `[branches]`, `[paths]`, `[review]`, `[governance.budgets]` and `[governance.tools]`. The
  refusal names the key, the one it was likely meant to be when one is close, and the known ones.
- `[extra]` is reserved: convoy never reads it, and another tool keeps what it needs there. A
  table of your own that is in the file already moves under it. An `extra` that is not a table
  is refused.
- The names inside `[env]`, a check's `env` and `pins`, and `[governance] tier_models` are the
  author's, and none of them is unknown.

A file with a newer stamp than the engine reads is refused, and the message names both; `convoy
gate --trust` refuses it too, as any stamp convoy cannot read, and pins nothing. A file
without a stamp loads as before, with the advisories above. A key that ships with the stamp or
after it (`[extra]`, the `[gate]` table and its `repeat_after_kill`, a check's `requires`,
`environment_exit_codes`, `reruns`, `judged_at`, `reads` and `silence_seconds`, and a `[[prs]]`
table's `ungated`)
is refused there, with the instruction to add the stamp: an old file keeps working, and a new key
is never dropped in silence. A `convoy_schema` written under
`[series]` is no stamp: convoy reads it only at the top of the file, above the first table, and
says so in the advisory, or in the refusal of a file that has a real one too. `convoy init` and
`convoy gate --init` write the stamp. `machine.toml` may carry it too; nothing written there
refuses a gate.

The three lists below name every key of the series file, with the values it takes and the
default convoy applies, and a fourth those of `machine.toml`; `tests/test_documented_keys.py` holds
them to what reads each file. A key of a
check is written alone, any other with its table. `required` means that a file without the key
is refused by `convoy run`, and `none` that the key then has no value of its own.

### Settings

Keys that choose a rule.

| Key | Values | Default | What it sets |
|---|---|---|---|
| `[governance] timeout_seconds` | a whole number from `1` to `2592000` (30 days) | `300`, the gate's; `convoy run` requires the key | the limit of a check, and of a spawn |
| `timeout_seconds` | a whole number from `1` to `2592000` | none: the `[governance]` value applies | the limit of one check |
| `silence_seconds` | a whole number from `1` to `2592000` | none: a check may be silent for any time | how long one check may print nothing before it is ended |
| `blocking` | `true`, `false` | required | whether a red of the check fails the gate |
| `environment_exit_codes` | a list of whole numbers other than 0 | `[]` | the exit codes that make a red of the check one of class `environment` |
| `[gate] repeat_after_kill` | `0`, `1`, `2`, `3` | `1` | how often the gate repeats a check that a limit killed ("Repeats" below) |
| `reruns` | `0`, `1`, `2`, `3` | `0` | how often the gate repeats a `product` red of the check, where one green run makes it green |
| `judged_at` | `attempt`, `integration`, `both` | `both` | the judging point of the check ("The judging point" below) |
| `[[prs]] ungated` | `true`, `false` | `false` | for the gate: that the task needs no blocking check to gate it; the pre-flight of `convoy run` and `validate` advises it all the same |
| `[governance] model` | a model id | none: `tier` then names one | the model of a spawn |
| `[governance] tier` | a tier name | none | the tier a model is resolved from |
| `[governance] tier_models` | a table of tier = "model" | `{}` | the series' own table from tier to model |
| `[governance] effort` | `low`, `medium`, `high`, `xhigh`, `max` | required | the effort of a spawn |
| `[governance] permission_mode` | `default`, `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk`, `plan` | required | the permission mode of a spawn |
| `[governance.budgets] implementation` | a number above 0, in USD | required | the ceiling of an implementation spawn |
| `[governance.budgets] review` | a number above 0, in USD | required | reserved |
| `[governance.budgets] fix` | a number above 0, in USD | required | the ceiling of a fix spawn |
| `[governance.tools] implementation` | a list of tool names | required | what an implementation spawn may use |
| `[governance.tools] review` | a list of tool names | required | reserved |
| `[governance.tools] fix` | a list of tool names | required | what a fix spawn may use |
| `[review] blocking` | `true`, `false` | `false` | reserved |
| `[review] max_fix_attempts` | a whole number | required | how many repairs a red may get |
| `[[prs]] model` | a model id | none: the `[governance]` value applies | the model of one PR |
| `[[prs]] tier` | a tier name | none | the tier of one PR |
| `[[prs]] effort` | `low`, `medium`, `high`, `xhigh`, `max` | none: the `[governance]` value applies | the effort of one PR |

#### Settings of the machine, `machine.toml`

The keys of `machine.toml`, which is no series file and whose keys no series file takes ("One gate
at a time" below). Nothing written in it refuses a gate: a key convoy does not know, or a value that
is none of these, is told in an advisory, and the default applies.

| Key | Values | Default | What it sets |
|---|---|---|---|
| `convoy_schema` top level | `1` | none | the schema stamp |
| `[gate] slots` | a whole number, 0 or more; 0 is no limit | `1` | how many gates run their checks at once |
| `[gate] wait_seconds` | a whole number, 0 or more | none: a gate waits without a limit | how long a gate waits for a slot |
| `[gate] hook_waits_for_slot` | `true`, `false` | `true` | whether a gate of the hook takes a slot at all |

#### Settings of the account, `config.toml`

The keys of `config.toml` in convoy's per-user directory (`CONVOY_HOME`, default `~/.convoy`), one
file for each operating-system account. It is no series file, and no series file takes its keys. It
refuses what it does not take, stamp or no stamp: an unknown key, a wrong value, a file that cannot
be read, is no regular file or is no TOML. Each is a usage refusal, naming the file and the key, of every command that
reads it: `convoy gate`, `convoy_gate`, `convoy store prune`, and the hook, which answers as it does
to a gate file that does not load. Without the file the defaults apply.

| Key | Values | Default | What it sets |
|---|---|---|---|
| `convoy_schema` top level | `1` | none | the schema stamp |
| `record` top level | `true`, `false` | `true` | whether the gates of the account leave a record |
| `store` top level | a folder | `store/` beside this file | where they leave it ("The store" below) |
| `store_keep_days` top level | a whole number of days, 1 or more, or `"forever"` | `90` | the age past which `convoy store prune` deletes a run folder ("Pruning the store" below) |
| `series_state` top level | a folder | `series/` beside this file | where a series keeps its records; nothing in this version reads it |
| `notice_command` top level | a command | none | how a notice is delivered; nothing in this version reads it |

A folder is absolute, begins with `~` for the user's home folder, or is relative to the folder of this
file, whatever directory convoy was started in. Nothing else in it is expanded. On Windows a path is
easiest to write in single quotes, where TOML reads a `\` as it stands.

### Declarations

Keys of a check that state a fact about it.

| Key | Values | Default | What it states |
|---|---|---|---|
| `independent` | `true`, `false` | `false` | that the implementer cannot reach the check |
| `asset` | a path | `""` | the held-out file of a blocking independent check |
| `repair_hint` | a text | `""` | how to repair a red of the check |
| `phases` | a list of phase tags | `[]` | the PRs the check gates; an empty list is every PR |
| `phases_from` | a phase tag | none | the phase the check holds from |
| `env` | a table of name = "value" | `{}` | the variables the check runs with |
| `pins` | a table of path = SHA-256 | `{}` | the bytes of the files the check runs |
| `requires` | a list of commands | `[]` | the commands the check needs on the `PATH` |
| `reads` | a list of `base`, `history`, `branch` | `[]` | that the tree alone does not determine the check ("What a check reads" below) |

### Structural keys

Keys that say where something is, or what it is called.

| Key | Values | Default | What it is |
|---|---|---|---|
| `convoy_schema` top level | `1` | none | the schema stamp |
| `[env]` top level | a table of name = "value" | `{}` | variables of every check |
| `[extra]` top level | any table, in a file with the stamp | none | what another tool keeps in the file |
| `[series] id` | a text | required | the name of the series |
| `[series] version` | a text | required | the series' own version |
| `[series] spec_path` | a relative path | `""` | the spec the series was decomposed from |
| `[series] spec_sha256` | a SHA-256 | `""` | the bytes of that spec |
| `[branches] base` | a branch name | required | where the work starts |
| `[branches] integration` | a branch name | required | where it is integrated |
| `[paths] prompts` | a folder | required | the prompts of the PRs |
| `[paths] outputs` | a folder | required | where a run writes |
| `name` | a text | required | the name of a check |
| `run` | a command | required | what a check runs |
| `[[prs]] id` | a text | required | the name of a PR |
| `[[prs]] branch` | a branch name | required | its branch |
| `[[prs]] prompt` | a file under the prompts folder | required | its prompt |
| `[[prs]] phase` | a phase tag | required | its phase |
| `[[prs]] depends_on` | a list of PR ids | `[]` | what has to be integrated before it |

## The telemetry — `spawns.jsonl`

An **append-only JSON-lines** file under `[paths].outputs`. One object per line.
This is convoy's economy record and its primary observability surface — designed
so *any* external consumer (a dashboard, a cost report, a blind scorer) can join
on it without convoy knowing about that consumer.

Every line carries `schema_version`, now `2`, and an `event`. v1 defines five events:

| `event` | Emitted | Required fields |
|---|---|---|
| `run_start` | once per `convoy run` | `schema_version`, `event`, `run_id`, `series_id`, `advisories` (list of `{kind, where, message}`; `[]` when pre-flight had nothing to say), `spec_path`, `spec_sha256` |
| `spawn_start` | once per agent spawn, immediately before it launches | `schema_version`, `event`, `run_id`, `pr_id`, `role` |
| `spawn_complete` | once per agent spawn | `schema_version`, `event`, `run_id`, `pr_id`, `role`, `exit_code`, `input_tokens`, `output_tokens`, `num_turns`, `duration_s`, `cost_usd`, `effective_model`, `effort`, `classification`, `budget_cap_usd`, `budget_nearing`, `external_writes` |
| `gate_complete` | after every gate evaluation of a PR | `schema_version`, `event`, `run_id`, `pr_id`, `attempt`, `blocking_red`, `independent_red`, `checks` |
| `pr_skipped` | for each PR the run never processed because an earlier PR halted the series | `schema_version`, `event`, `run_id`, `pr_id`, `reason` |
| `run_complete` | once per `convoy run` | `schema_version`, `event`, `run_id`, `outcome`, `integrated`, `halt` |
| `run_abandoned` | by the recovery path, for a killed run that recorded no outcome | `schema_version`, `event`, `run_id`, `reason` |

- **`run_id`** — a lexicographically-sortable stamp (`%Y%m%dT%H%M%SZ` + short
  suffix) grouping one invocation's events; a reused `outputs` dir stays safe
  because a consumer selects the most-recent `run_id`.
- **`role`** ∈ {`implementation`, `review`, `fix`}.
- **`gate_complete.attempt`** is `0` for the initial gate and `1..N` after the Nth
  fix re-gate. **`checks`** is a list of objects `{name, passed, blocking,
  independent, detail}` — one per check, in run order — so a blocked run is
  self-explaining: a consumer sees which check failed and why.
- **`pr_skipped.reason`** is free-form (e.g. `series halted at pr-1 (blocked) before
  this PR started`): it states *why the series stopped*, not a claim of a direct
  dependency edge to the halted PR. A **resumed** run reuses the same event with a
  different reason — `already integrated before this resume` — for a PR it deliberately
  did not re-process because the integration branch already contains its work. The two
  are opposite outcomes (done, versus never ran), so a consumer folding a resumed run
  must branch on the reason rather than treat every `pr_skipped` as a casualty.
- **`classification`** (additive) — the adapter's verdict on why a spawn ended:
  `ok` | `infrastructure` | `budget`. It drove the run's control flow from the start but
  was never recorded, so a consumer had to infer it from `exit_code` plus the shape of
  `output_tail` — an inference that is wrong exactly when it matters, since a budget cut
  and an auth failure can both exit `1`.
- **`run_complete.halt`** (additive) — `null` on a `completed` run; on any halt, a nested
  object `{pr_id, phase, role, spend_usd, cap_usd}` locating why the run stopped. `role`
  is the spawn role that hit it (`implementation` / `fix`) or `gate` when the bounded fix
  loop was exhausted. `spend_usd` / `cap_usd` are the spawn's cost against the ceiling it
  hit and are populated **only** for a `budget` outcome — they stay `null` for `blocked`
  and `infrastructure`, where no ceiling caused the halt and naming one would point the
  reader at the wrong fix. Before this the terminal record said only *that* a run stopped,
  so "which PR, in which phase, how close to which cap" meant hand-reading the ledger.
- **`effective_model` is never blank.** On a killed or partial spawn it falls back
  to the requested model, so an economy consumer always has a model to attribute
  the row to.
- **`output_tail`** (additive) — the last 2 KB of the spawn's combined stdout+stderr,
  populated only on a non-`ok` classification (`''` on ok lines), so an infrastructure
  or budget halt is diagnosable from telemetry alone (an expired seat's
  `Not logged in`, a usage-limit message) instead of demanding a manual re-run.
- **`budget_cap_usd` / `budget_nearing`** (additive) — the ceiling this spawn ran under
  (the resolved `[governance.budgets].<role>` value, so a `fix` line reports the fix cap,
  not the implementation cap it repairs) and whether the spend reached 90% of it.
  `budget_cap_usd` is `null` only for an uncapped spawn, and `budget_nearing` is then
  always `false`. The hard cap is unchanged — a bust still truncates the spawn and halts
  the PR, which is the feature. What moves is *when* the ceiling becomes visible: before
  this, the halt was the first thing that mentioned a cap, and by then the run was already
  forfeit. Two of ten terminal runs on disk halted on overshoots of 0.3% and 0.4%,
  forfeiting five downstream PRs between them. A monitor tailing the ledger can now raise
  the cap or stage recovery on the spawn before the busting one; the same moment is
  narrated on stderr as a `near cap` line.
- **`spawn_complete.external_writes`** (additive) — the commands this spawn issued that
  write outside the workspace, in stream order, `[]` when there were none (and read as `[]`
  from a line an older engine wrote without the key). Each is `{kind, command, target,
  failed}`. A run integrates locally and never pushes, so a remote ref or a PR a spawn
  creates is outside what the run governs and outside what its gate judged; in one recorded
  run an implementer opened a branch and a PR in a repository the workspace depends on, and
  the orchestrator learned of it from a commit body. This records it. It does not enforce:
  no outcome, exit code or integration changes. `kind` is one of:
  - `git_push` — a `git ... push ...`, global options before `push` included
    (`git -C <dir> push`); `target` is the `-C` directory when present, then the remote
    (a `--repo` value counts as the remote) and refspec tokens. Redirections (`2>&1`,
    `> out.txt`) are not part of it.
  - `gh_pr_create` — a `gh pr create`; `target` is the `-R` / `--repo` value (empty: the
    current repository), then the `--head` / `-H` value when present.
  - `gh_repo_write` — any other `gh` command that names a repository with `-R` / `--repo`
    and whose verb writes: `archive`, `close`, `comment`, `create`, `delete`, `edit`, `fork`,
    `merge`, `ready`, `reopen`, `review`, `transfer`, `upload`. `target` is the repository.
    A read against a named repository (`gh pr view -R x`) is not recorded, and neither is a
    writing verb with no `-R`, which acts on the current repository: of those, only
    `gh pr create` is recorded.

  `command` is the simple command as issued — the shell command split on newline, `;`,
  `&&`, `||`, `|` and a background `&` outside quotes, with a leading compound keyword
  (`do`, `then`, `else`, `if`, `!`, ...) kept — with its whitespace collapsed and cut to 300
  characters. What is data rather than commands is not scanned: a `#` comment, a heredoc
  body (`<<EOF` ... `EOF`), and a PowerShell here-string body (`@'` ... `'@`). A quote that
  never closes is read as a literal character, so a stray apostrophe does not hide the
  commands after it. `failed` is `true` when the paired tool result reported an error,
  `false` when it did not, and `null` when the stream carries no result for it. **The scan
  reads the spawn's own stream**: the `tool_use` blocks whose `input.command` is a string
  (the Bash and PowerShell tools, without keying on a tool name), paired by id with their
  `tool_result`. It cannot see a push made by a script the agent ran (`./release.sh`), by a
  tool without a `command` input, or by a process that outlived the spawn; and of the
  commands the agent did type, it records only the three patterns above, so a write such as
  `gh api -X POST ...` or a `gh repo create` / `gh repo fork` that names its repository
  positionally is not recorded. It is a record of matching commands the agent typed, not of
  the network. The result envelope lifts these to a top-level
  `external_writes` list — each finding plus its `pr_id`, `role` and `attempt` (`0` for the
  implementation spawn, `n` for the nth fix spawn of that PR in the run, counted from ledger
  order, the numbering `gate_complete.attempt` uses) — and adds one advisory per finding to
  the envelope's `advisories`, with `kind: "external_write"`, `where` naming the PR and role
  (`[[prs]] 'pr-1' implementation`), and a one-line `message` naming the command and target
  and saying it was not gated by this run. The run narrates the same line on stderr when the
  spawn finishes, and `convoy status` counts them.
- **`run_start.spec_path` / `spec_sha256`** (additive) — the spec pin from `[series]`, `""` when the series carries none. A pin that reaches the ledger is a **verified** one: pre-flight resolved the path and matched the hash before the run was allowed to start, so a consumer joining a run to a spec version is reading a checked fact rather than an authoring claim.
- **`spawn_start`** (additive) — written immediately before a spawn launches, carrying no
  economy because nothing has been spent yet. The ledger recorded only completions, so a PR
  in progress was indistinguishable from one the run had not reached, and "which PR is it
  working on" was unanswerable for the 30–90 minutes a spawn takes. Pair it with
  `spawn_complete` on `(run_id, pr_id, role)`: a start with no completion is a spawn in
  flight, which is also what tells a driver that is alive but stuck from one that is gone.
  The result envelope folds this into a per-PR `in_flight` field (the role in flight, else
  `null`).
- **`run_abandoned`** (additive) — the one event a run does not write about itself. A hard
  kill leaves no terminal line, so the ledger reported the run `running` for ever; the
  recovery path (`convoy clean`, when it clears a stale workspace lock) closes the entry
  instead. It has to be written *then*: the lock names the process that owned the run, and
  a pid is reusable once that process is gone, so the fact stops being establishable the
  moment the lock is cleared. `reason` is free-form provenance about how the abandonment
  was established. There is deliberately no `halt` and no `integrated` — the writer was not
  there for the run. A consumer reconstructing the outcome reads it as
  `outcome: "abandoned"`, `integrated: false`, and the infrastructure exit code: outside
  the work, and re-runnable with `--resume`.
- **These two events are additive.** They left `schema_version` as it was; a consumer keys on
  `event` + `schema_version` and ignores unknown events, so an older reader that
  only knows `run_start` / `spawn_complete` / `run_complete` skips `gate_complete`
  and `pr_skipped` lines without breaking.
- **`outcome`** ∈ {`completed`, `blocked`, `infrastructure`, `budget`} on a `run_complete`
  line — task success, a gate-blocked merge, an infra halt (auth/quota/retry) that is
  re-runnable, or a spend-cap truncation. On `budget` the PR is halted and its
  partial work is **not** integrated. A reconstructed outcome adds `abandoned`, which no
  `run_complete` line ever carries: it comes from a `run_abandoned` line, and the
  distinction is that the engine reported the first four about its own run while the fifth
  is a third party's account of a run that never reported anything.
- **`schema_version` `2`.** `independent_red` of a `gate_complete` line counts only the reds of
  class `product` ("The class of a red" below), where `1` also counted a check killed by its
  limit and an isolation that nothing backed. The field has the same name and another meaning, so
  the version is raised; one constant stamps every line, so every line carries it. The line does
  not carry the class.
- **Per-spawn granularity is mandatory.** A run-total-only file cannot be joined
  per spawn and is useless for economy analysis. Each spawn is one line.
- **`cost_usd` is the provider's number, always.** `cost_estimated` is retired and
  permanently `false`: it once marked a line priced from a local table when the
  provider reported `0.0`, a branch measured dead over 76 production spawns. The key
  stays in the schema because a consumer reads it — a removed key breaks more than a
  frozen one. A future zero-cost provider gets `cost_usd: null`, not a price table.

### Worked example

The lines below are dated 2026-07-03 (see the `run_id`) and show the model that served
then; the `model` in the series example above is the current floor, not what these runs used.

```json
{"schema_version": 2, "event": "run_start", "run_id": "20260703T142210Z-a1", "series_id": "add-comparison-ops", "advisories": []}
{"schema_version": 2, "event": "spawn_complete", "run_id": "20260703T142210Z-a1", "pr_id": "pr-1-lexer", "role": "implementation", "exit_code": 0, "input_tokens": 18422, "output_tokens": 3110, "num_turns": 9, "duration_s": 74.2, "cost_usd": 0.11, "effective_model": "claude-sonnet-5"}
{"schema_version": 2, "event": "spawn_complete", "run_id": "20260703T142210Z-a1", "pr_id": "pr-1-lexer", "role": "fix", "exit_code": 0, "input_tokens": 9004, "output_tokens": 1520, "num_turns": 4, "duration_s": 38.9, "cost_usd": 0.05, "effective_model": "claude-sonnet-5"}
{"schema_version": 2, "event": "run_complete", "run_id": "20260703T142210Z-a1", "outcome": "completed", "integrated": true}
```

A **blocked** two-PR run (`pr-1-lexer` → `pr-2-parser`). The initial gate is red on
a blocking independent check; the bounded fix loop is exhausted and still red, so
`pr-1-lexer` never integrates and its dependent `pr-2-parser` is never processed.
(Fix spawns and intermediate re-gates elided for brevity; the final `gate_complete`
is still `blocking_red`.)

```json
{"schema_version": 2, "event": "run_start", "run_id": "20260703T160102Z-b7", "series_id": "add-comparison-ops", "advisories": []}
{"schema_version": 2, "event": "spawn_complete", "run_id": "20260703T160102Z-b7", "pr_id": "pr-1-lexer", "role": "implementation", "exit_code": 0, "input_tokens": 17330, "output_tokens": 2980, "num_turns": 8, "duration_s": 69.5, "cost_usd": 0.10, "effective_model": "claude-sonnet-5"}
{"schema_version": 2, "event": "gate_complete", "run_id": "20260703T160102Z-b7", "pr_id": "pr-1-lexer", "attempt": 2, "blocking_red": true, "independent_red": true, "checks": [{"name": "suite", "passed": true, "blocking": true, "independent": false, "detail": "12 passed"}, {"name": "type-contract", "passed": false, "blocking": true, "independent": true, "detail": "type_probe: expected Ordering, got object"}]}
{"schema_version": 2, "event": "pr_skipped", "run_id": "20260703T160102Z-b7", "pr_id": "pr-2-parser", "reason": "series halted at pr-1-lexer (blocked) before this PR started"}
{"schema_version": 2, "event": "run_complete", "run_id": "20260703T160102Z-b7", "outcome": "blocked", "integrated": false}
```

### Exit codes

`convoy run` maps its outcome to a process exit code, so a caller can branch
without parsing telemetry:

| Code | Meaning |
|---|---|
| `0` | completed — every PR passed the gate and integrated |
| `1` | blocked — a blocking check stayed red after the bounded fix loop |
| `2` | infrastructure — an auth / quota / retry / timeout halt, re-runnable |
| `3` | usage — a bad spec, an unreadable file, or a pre-flight problem |
| `4` | budget — a spawn hit its `--max-budget-usd` cap |

`convoy gate` ends with `0`, `1` or `3`. `convoy verify` ends with `0`, `1`, `3` or `5`, its own
code for checks that are covered by an accepted red ("Which checks a tree has passed" below).
Every code is a constant of `convoy.core.exit_codes`. `convoy hook` speaks the hook protocol's
codes instead: `0` and `2`.

## Choosing what a gate runs

`convoy gate` and `convoy_gate` run every check of the judging point (`attempt` unless asked
otherwise) unless the caller narrows it, by tasks named ("Judging tasks" below), by
phase tag (`--phase`, `phases`) or by check name (`--check <name>`, repeatable; `checks` over
MCP). The tags it knows are those the checks list and, in a file with `phases_from`, those
`[[prs]]` declares; any other is refused first, and that refusal names only the unknown ones.
Each tag asked for is then judged by itself: a tag no blocking check covers is refused by name,
also beside tags that are covered. A check named that is not judged at the point asked for is
refused by name too ("The judging point"). The hook reads each tag of its `[convoy-phase: <tag>]` marker
without the spaces at its ends, so a marker cannot ask for a phase that has them, and a tag left
empty counts for none. Named checks run in the order the file declares them, each once, with the
isolation guard and the refusals of any gate. A name no check has, and a name together with a phase tag, are usage refusals (exit `3`,
`error_kind: spec`) before any check runs; so is a selection with no blocking check. An empty `checks` list names nothing, as an empty `phases` list does.

How the judging point and the tasks named combine with `--phase` and `--check` is said under
"Judging tasks" below.

The full envelope and the brief one carry `partial`: true exactly when the checks were selected
by name, also when the names cover every check. `outcome`, `ok` and the exit code keep their
meaning for the checks that ran. `partial: false` does not say that the whole gate ran: a run
narrowed by phase answers false too, and the full envelope's `phases` and `counts` show it (the
brief one has neither). In plain text `convoy gate` says on stderr that the run was partial and
how many of the file's checks ran. The usage envelope has no `partial`.

In plain text, and beside `--brief`, `convoy gate` also says on stderr what did not run, each line
only when there is something to say: `not run, left out by the selection:` with the checks a
`--phase`, `--check`, `--task` or `--members` left out, `not run, judged at <the other point>:`
with those of the other judging point, and `no check ran` where that is so.

### The judging point

A gate judges at one of two points: `attempt`, a task's own tree, or `integration`, the tree that
results from joining the task to the current base. A check says with `judged_at` where it is
judged: `attempt`, `integration` or `both`, the default. `convoy gate` judges at `attempt` unless
`--at integration` (`at` over MCP) says otherwise, and the hook judges at `attempt`. A check of the
other point is not run, and the envelope names it in `not_applicable`. A check of the other
point that is named with `--check` (`checks`) is a usage refusal that names it, whatever else is
named and also where the task states `ungated`: its verdict was asked for, and a green without it
would not be one. `convoy run` ignores `judged_at`: it judges each task on top of the joined
state, and runs every check the task's phase selects.

### Judging tasks

`--task <id>` at `attempt`, or `--members <ids>` at `integration` (`task` and `members` over MCP),
names tables of `[[prs]]`, of which the gate reads `id`, `phase`, `depends_on` and `ungated`.
`--members` is a set of ids separated by commas, the tasks joined so far and the one being joined:
order and repetition change nothing, and the option may be repeated. A task's phase selects the
checks that gate it, those with no `phases` and those whose `phases` hold it, also a phase that no
check lists. The selections combine in this order:

1. The checks of the judging point.
2. Of those, with `--task` or `--members`, the checks that gate one of the tasks.
3. Of those, with `--phase` or `--check`, the checks it selects. The two are not given together.

So that no green hides a task that was named, each task is judged by itself at step 2: one that no
blocking check of the point gates is refused by name, whatever gates the others and whatever a
check of the other point says, unless its table states `ungated = true`. What step 3 leaves needs a
blocking check, and so does each tag of `--phase`, unless every task named states `ungated`: then
the gate may run advising checks alone, or none, and is `completed`. A check named with `--check`
that gates none of the tasks is refused, since the two selections would not agree on what is asked,
and so is one that is not judged at the point ("The judging point").

Refused as usage (exit `3`) before any check runs: a value of `--at` other than the two; `--task`
at `integration` or `--members` at `attempt`; either one against a file with no `[[prs]]`, or whose
`[[prs]]` tables cannot be read or ordered; an id no table has; an empty list of `--members`; a
second `--task` with another id; a check named that is not judged at the point.
Without `--task` and `--members` no table is read for a task, and `ungated` has no effect on a
gate.

### What a check reads

A check whose result depends on more than the tree says so with `reads`, a list among `base`,
`history` and `branch`. Rather than leave it to read the branch name, the gate gives it three
variables, in its environment and where its `run` names them in braces:

| Variable | What it holds | When |
|---|---|---|
| `CONVOY_BASE` | the full id of the commit of `--base` (`base`), which takes anything git resolves to one commit | always |
| `CONVOY_TASK` | the id of `--task` | at `attempt` |
| `CONVOY_MEMBER_TASKS` | the ids of `--members`, in file order, separated by commas | at `integration` |

```toml
[[checks]]
name = "scope"
run = "python ${CONVOY_ORACLES}/scope.py ${CONVOY_BASE}"
blocking = true
reads = ["base"]
```

- A gate with a `reads` check in scope and without `--base`, without `--task` at `attempt` or
  without `--members` at `integration` is a usage refusal that names the check and the argument.
- A command that names a variable with no value at the point, such as `${CONVOY_TASK}` at
  `integration`, is refused, naming the check.
- With a `reads` check in scope, each task id given has to be made of ASCII letters, digits,
  `.`, `_`, `/` and `-`, not be empty and not start with `-` or `/`: it is written into a command
  that nothing quotes, where a space, a `^`, a `%`, a `#`, a leading `-` or a leading `/` would
  change what the check is asked. A `/` further in, as in `core/api`, is allowed, and some commands
  built into `cmd.exe`, such as `dir`, read that one as a switch too. Any other id is refused,
  naming the check and the id. A comma is out too, since it separates the ids of
  `CONVOY_MEMBER_TASKS`. Without a `reads` check an id may be any text.
- A load leaves the three braced names in `run` as written, set or not. A `run` that names one of
  the three, in a check that declares no `reads`, is refused at load, in a file with the stamp or
  without it; in `asset`, `env` or `pins` the braced names are refused. In a `run`, a name counts
  as `${NAME}` or `$NAME`, in the case written here, and as `%NAME%`, `$env:NAME` or
  `${env:NAME}`, in any case, since `cmd.exe` and PowerShell on Windows read it so. A variable of
  your own needs another name.
- A value of one of the three in the environment convoy is started with never reaches a check of a
  gate. A check that declares `reads` gets the gate's values over what its file sets; one that does
  not gets what its file sets, and nothing else.
- A hook has no base and no task, so it does not run a `reads` check.
- `convoy run` gives a check none of this, and its pre-flight refuses a file with a `reads` check,
  naming `convoy gate`. `convoy validate` accepts the file.

The full envelope says what was asked:

| Field | What it says |
|---|---|
| `at` | `attempt` or `integration` |
| `task` | the id of `--task`, or `null` |
| `members` | the ids of `--members`, in file order; `[]` without it |
| `base` | the full id of the commit of `--base`, or `null` |
| `not_applicable` | the names of the checks of the other judging point, never cut |

## The environment of the checks

A check runs with the host's environment less the launcher variables `VIRTUAL_ENV`,
`VIRTUAL_ENV_PROMPT` and `UV_PROJECT`, and in a gate less `CONVOY_TASK`, `CONVOY_MEMBER_TASKS`
and `CONVOY_BASE`, which the gate sets itself for a check that declares `reads` ("What a check
reads" above); then with what the series file sets: the top-level
`[env]` table, for every check, and then the check's own `env` table, the later one winning.
Both loaders merge the two into the check, so `convoy run` and `convoy gate` give a check the
same environment, but for one variable: a gate sets `CONVOY_GATE_RUN` last, over the file, and a
run does not (see "One gate at a time"), and for the three of a check that declares `reads`.
`env_names` has `CONVOY_GATE_RUN` only when the file sets it too, and that value is dropped. What the file sets is applied after the removal, so an author's own
`VIRTUAL_ENV` stands.

```toml
[env]
LC_ALL = "C.UTF-8"

[[checks]]
name = "suite"
run = "python -m pytest -q"
blocking = true
env = { PYTHONHASHSEED = "0" }
```

The table sets and never removes, and `""` sets an empty variable. To take one away from a
command, do it in `run`: `env -u NAME command` on POSIX, `set "NAME=" && command` on Windows.

- **Names** are ASCII letters, digits and `_`, not starting with a digit.
- **Case.** Windows reads names without case and POSIX does not. On Windows a file's `Path`
  replaces the host's `PATH`; on POSIX they are two variables and both are set. Two names of
  one table that differ only in case, as `http_proxy` and `HTTP_PROXY`, are accepted with one
  value and refused with two, on every platform, and Windows is given one of the spellings. A
  check's name that differs only in case from one of `[env]` drops that entry when its value
  differs, and both stay when it is the same. On POSIX, where the entry is dropped, the check
  sees the host's variable of that name again, if there is one.
- **`PATH`** is replaced whole. A `PATH` that holds `$PATH`, `${PATH}` or `%PATH%`, the name in
  any case, is refused, since nothing expands it there. Extend it in `run`:
  `export PATH="/opt/tools/bin:$PATH" && command` on POSIX,
  `set "PATH=C:\tools;%PATH%" && command` on Windows.
- **Values** are TOML strings without a NUL character. `${CONVOY_*}` expands in them as it
  does in `run`, with the same refusals, an unset name and a variable that carries shell
  syntax, except that `;`, which separates the folders of a list on Windows, is taken, and
  that the three names the gate fills (see "What a check reads") are refused. It
  reads the environment convoy was started in, never a name that `[env]` sets; a project spec
  has `CONVOY_ORACLES` filled in by the gate, the hook, `verify` and, for a gate-only file,
  `validate` ([03-serving.md](03-serving.md)). `verify`, `status`, `clean`,
  `unlock` and `convoy_status` load the file too, so they need the same `${CONVOY_*}` variables.
  `$NAME` and `%NAME%` stay as written, since no shell reads the value when it is set. Any
  other `${...}` is refused.
- **Messages.** A refused table is a `SpecError` that names the key and what is wrong, and
  never the value. It may name the `${CONVOY_*}` variable a value refers to, and quotes no
  other part of the value; a `${...}` that is not one is not quoted, since it may be part of a
  secret.
- **What is recorded.** Each check entry of the envelope, and so each line of `results.jsonl`,
  has `env_names`: the names the file set for that check, both spellings where it wrote two
  with one value, sorted by code point, empty when none. The hook's log has them per check
  when a check that ran has any; the records of `convoy run` hold no `env_names`. The values are in
  no envelope field, record file, message or printed form that convoy writes. The one exception is a
  series file convoy writes from a loaded one, which holds each check's merged `env` with its
  values.
- **Secrets.** Do not keep a secret in the file. What a command prints is outside the promise
  above: a check that prints its own environment puts the values in `detail`, `output_tail`,
  `repair_brief`, the logs of the run folder, the hook log and a run's telemetry.
- **The host's locale.** `environment` reports the host's `LANG`, `LC_ALL` and `LC_CTYPE`,
  each `null` when unset. What the file sets shows in `env_names` alone.
- **Trust.** Over `convoy_gate` and the hook, a discovered file that this machine does not
  trust runs nothing and applies nothing. `convoy gate` runs the spec it discovers, with its
  note, and applies its `env`.
- **The WSL `bash` advisory** is judged by the `PATH` each check runs with, the file's where
  the file sets one; a folder that comes from the file is named by its kind, never quoted.
  A `PATH` changed inside `run` is not seen by it. `environment.bash` stays the host's.
- **What the system can hold.** A value that its encoding cannot write, which takes a POSIX
  locale that is not UTF-8, and on Linux a variable over 131072 bytes, its name, `=` and
  closing NUL included (what Linux passes with 4 KiB pages), are refused when the file
  loads, as a `SpecError` that names the variable, so that nothing has run.

## Pinned files

A held-out check rests on more files than the one its command names, and one of them can change
while the check keeps its name and its command. `pins` on a check lists the files it runs, helpers
included, each with the SHA-256 its bytes must have
([ADR-0014](../adr/0014-held-out-files-are-pinned-per-check.md)):

```toml
[[checks]]
name = "contract"
run = "python ${CONVOY_ORACLES}/contract.py"
blocking = true
independent = true
asset = "${CONVOY_ORACLES}/contract.py"

[checks.pins]
"${CONVOY_ORACLES}/contract.py" = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
"${CONVOY_ORACLES}/helper.py" = "60303ae22b998861bce3b28f33eec1be758a213c86c93c076dbe9f558c11c752"
```

- **Paths.** `${CONVOY_*}` expands as it does in `asset`. An absolute path stands as written, and a
  relative one resolves against the workspace. A path with a dot has to be quoted, or TOML reads it
  as a table inside a table. A blank path is refused at load, and so are two that have the same
  text once expanded; two other spellings of one file are two pins.
- **Digests** are 64 hexadecimal characters in either case. Anything else is a `SpecError` that names
  the path. Only the files listed are looked at: convoy does not find out what a command opens. This
  prints one on every system (`python3` where Python has that name):

  ```
  python -c "import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], 'rb').read()).hexdigest())" <file>
  ```
- **The bytes are hashed as they are on disk.** A pinned file belongs outside the workspace, where the
  implementer does not reach it. Git may convert line endings in any checkout, that of a held-out
  folder included, so a pin made on Windows can be red on Linux: mark such files `-text` in the
  `.gitattributes` of their repository, or keep them in a folder that is no checkout, as the default
  one of `CONVOY_ORACLES` is. The mark does not rewrite a file that is checked out already: delete
  such files, check them out again, and only then take the digests.
- **What a pin is worth.** It protects only as far as the file that holds it is out of reach, or
  trusted by hash where the hash is enforced: over `convoy_gate` and the hook, for a file they
  discover, and not in `convoy gate`, which runs a changed file with a note, nor for a `series_file`
  a caller names. Whoever can edit the gate file can pin other bytes. After a pin changes in a file
  trusted by hash, run `convoy gate --trust` again.
- **When.** Just before the check's command, after its isolation guard. A change after that is not
  seen, one the command itself makes included. When a file is missing, is
  not a file, cannot be read or has another digest, the command does not run and the check is red,
  with `pin_failed` true and a `detail` that begins with `pin failed` and names each such file with
  the digest it should have and the one it has, or why it has none; for a relative path it says where
  convoy looked. The other checks run.
- **A pinned `asset`.** For a blocking independent check, an `asset` that is missing when the gate
  starts stays a refusal of the whole gate, pinned or not, and one removed while the gate runs is a
  red of its isolation and not of its pin.
- **What the red means.** It is about the check and not about the work, and its class is `seal`. A
  blocking check that is red for it blocks the gate like any red. It does not count towards
  `independent_red`, and `repair_brief` lists it for the check author, apart from what the
  implementer repairs. The check author restores the file, or pins it again when the change was
  meant. The exception is a file the implementer changed itself, as it can one inside the workspace:
  the brief names it and tells the implementer that changed it to put that file back as it was, and
  never to edit the pin. It says so of no file outside the workspace. Either way the implementer is
  shown a pinned file's path and both digests, which the check author needs. They do not show the content, but whoever can
  guess it, as with a short or predictable file, can confirm the guess.
- **In the logs.** A line of the hook's log has `pin_failed` for each check when one of those its
  gate selected has pins, and no such key otherwise. A run's telemetry does not carry `pin_failed`;
  the check's `detail` says it there.
- **Before a run.** `convoy validate` reports a pin that fails on a file outside the workspace, with
  kind `pins`: a problem when the check blocks, an advisory when it does not. It looks before any
  check runs, so a file that an earlier check of the gate writes is reported although the gate may
  pass. One on a file inside the workspace is judged at gate time alone. The pre-flight of
  `convoy run`, its dry run included, does not look at pins: a run finds a drifted file at its gate.

## The record of a gate — the run folder

A gate of `convoy gate`, `convoy_gate` or the hook that starts its checks writes a folder of its own,
outside the workspace ([ADR-0013](../adr/0013-a-gate-run-leaves-a-folder.md)): a new one,
`convoy-gate-…`, in the store of the account ("The store" below). `--log-dir DIR` (`log_dir` over
MCP) names another for one run of the first two; it is created with its parents, and a relative path
resolves against the working directory of the process. The CLI prints the path on stderr before the
first check starts; over MCP only the full answer has it, in `log_dir`; the hook writes it to its log
alone. No gate deletes a folder. With `record = false` in the account's `config.toml` no gate of the
account writes one, not even one that `--log-dir` names, and an advisory of kind `record` says so.
`convoy run` writes none.

| File | What it holds |
|---|---|
| `checks/<NN>-<name>.log` | The whole output of a check whose command ran: a line `stdout:` and that stream, then a line `stderr:` and that stream |
| `checks/<NN>-<name>.run<K>.log` | The same for the K-th run, from 2, of a check the gate repeated |
| `results.jsonl` | One line per finished run of a check, and one for a check whose command did not run ("A line of `results.jsonl`" below). Each is written before anything else starts |
| `envelope.json` | The full envelope, also when the caller asked for the brief one or for no JSON. It appears whole or not at all, once the gate has ended |
| `running.lock` | In a folder with the name of a run folder ("Pruning the store" below), a named one included, and in no other: locked while the gate writes there, and gone once it has ended. One that a stopped gate left is locked by nobody |

- `NN` is the check's position in the selection, from `01`. The name keeps ASCII letters, digits,
  `.`, `_` and `-`, has every other character replaced by `_`, and is cut at 60 characters.
- The names convoy makes have a longest length, whatever a check is called and however often it is
  repeated. The name of a run folder in the store has 20 characters, and that of a log never more than
  80, for which the check's name is cut further if need be. So no path in the store is more than
  109 characters longer than that of the store, in a folder that is being pruned neither. One that the
  system does not take all the same, as Windows takes none of 260 or more unless long paths are switched
  on, is a file that could not be written: a `record` advisory names it and says how long its path is.
- All three are UTF-8 with `\n` line endings on every platform. A check's output is decoded as
  UTF-8 with replacement, `\r\n` and `\r` are read as `\n`, and it is otherwise unaltered; a stdout
  that ends inside a line gets a line break before `stderr:`. For a check that timed out, the file
  holds what convoy had read when it stopped waiting.
- A check that finished without its command running, as for a failed pin or a required command
  that is missing, has its line in `results.jsonl` and no log file. It still counts in `NN`. "A check whose command did not run"
  below says what its fields mean.
- `results.jsonl` has the lines of every finished check, also past the number at which the envelope
  cuts its `checks` list.
- A folder with `results.jsonl` and no `envelope.json` belongs to a gate that is still running, was
  stopped, was ended by an error, or could not write it. Its lines are the runs that finished. The
  last one may be partial when the gate was ended while it was being written: a last line without
  its line break is to be ignored.
- What was written survives the end of the convoy process, however it ends. It is not made to survive
  a loss of power: convoy does not wait for the disk.

**A line of `results.jsonl`** has these fields, in this order:

| Field | What it says |
|---|---|
| `schema_version` | `2`. It follows the telemetry's rule: a field added later does not change it, and a reader ignores the fields it does not know. The entries of the envelope itself do not have it |
| `run_id` | The name of the run folder, the same on every line |
| `ts` | When the run of the check ended, ISO 8601 in UTC |
| the fields of the envelope's entry of the check | Those of this run: its `passed`, `class`, `exit_code`, `killed_by`, `output_path` and so on. `runs` holds the runs of the check so far, this one last, so their number is the number of the run |
| `key` | `null`. Room for what will tie a result to the tree it was computed on |

- The lines of one check follow each other, and the last is its result. It equals the entry in the
  envelope, with one exception: a repeat that was tried and ran no command has no line, and the line
  before it was written without the `not_repeated`, and the words at the end of `detail`, that the
  entry has for it.
- A line of `schema_version` `1`, which convoy wrote up to 0.21, is that of a check and not of a run: a
  repeated check has one, for its last run, and the line has no `run_id`, `ts` or `key`.

In the envelope, `log_dir` is the absolute path of the folder and `run_id` its name, both `null` for a
gate that ran without one. A line of the hook log that tells of a gate has both too, `null` when the
gate left none. In a check's entry, `output_path` is the absolute path of its log, that of its last run, or `null`,
each of its `runs` has the one of that run, and
`output_truncated` is true when `output_tail` leaves out any of the output convoy read, surrounding
blank space aside. The envelope's `truncated` is another thing: the checks its list leaves out. The
usage envelope always has `log_dir`: the path when an error ended a gate whose folder existed, and
`null` otherwise. The brief envelope has none of these.

**A check whose command did not run.** Its entry in the envelope, and its line in `results.jsonl`, has
the keys of any other, and here a `null`, a `false` or an empty text is no result of a command:

| Key | Value | What it says |
|---|---|---|
| `passed` | `false` | The check is not green. It says nothing about the work |
| `pin_failed` | `true` | A pinned file is why the command did not run. `false` for any other reason, and for every command that ran |
| `killed_by`, `survivor` | `null` | No limit ended a command. A command that ended by itself has `null` too |
| `class` | `seal` or `environment` | Why the command did not run, as "The class of a red" says: `seal` for a failed pin or an asset that went away, `environment` for a required command that is missing or a shell that could not be started |
| `runs` | `[]` | The command had no run. A repeat that runs no command makes no such entry: the entry stays that of the last run, and `not_repeated` says why |
| `exit_code` | `null` | There was no command to exit. A command a limit ended has `null` too, with the `class` `cap` or `silent` |
| `timed_out` | `false` | No time limit ran out. A check its silence ended has `false` too |
| `timeout_seconds` | a number | The limit the command would have had |
| `duration_s` | `null` | No command ran. For one that ran, one a limit ended included, it is a number: this is the key that tells the two apart |
| `output_tail` | `""` | There was no output to keep. A command that printed nothing has `""` too |
| `output_truncated` | `false` | Nothing was left out, since nothing was printed |
| `output_path` | `null` | No log was written. A command that ran has `null` too in a gate without a folder, or when its log could not be written |
| `detail` | a text | For a person to read: `pin failed: …` with the files and both digests, `not on the PATH: …` with the commands, or what the system said of the shell |

`command`, `env_names` and the keys that describe the check say what would have run. `pin_failed`
`false` alone does not say that a check has pins or that they matched: `false` with a number in
`duration_s` says that every pin the file set for the check matched just before its command. An entry
without the key was written before convoy read pins. The other reasons a command does not run are a
command the check `requires` that is not on the `PATH`, a shell that cannot be started, and unbacked
isolation, which `convoy gate` and `convoy_gate` refuse before the first check; `pin_failed` is
`false` for each. An `asset` removed after that refusal gives an entry of class `seal` whose `detail`
begins with `isolation failed`.

A named folder that is the workspace or lies inside it, that is not empty, that has the name of a
pruned run ("Pruning the store" below), or that cannot be made is
a usage refusal before any check runs (exit `3`, `error_kind: spec`), and a gate that is refused for
any other reason leaves no folder. The one exception is a gate that ends while it waits for its
slot, or a firing of the hook that ends `busy`: its folder stays, with an empty `results.jsonl` and no
envelope, so nobody can read a result in it. The store refuses nothing (below). Outside the
workspace is not outside the repository: a folder that `--log-dir` names inside the repository that
holds the workspace shows up in its status.

A named folder, `CONVOY_GATE_LOG_ROOT` and a folder of `config.toml` may begin with `~`, the home
folder of the user convoy runs as, alone or before a separator. When that is not known the folder is
one that cannot be made. Convoy expands nothing else, and `./~` counts as `~`: over MCP, in
`CONVOY_GATE_LOG_ROOT` and in `config.toml`, `$NAME`, `%NAME%` and `~name` are taken literally, while
on Windows the command-line parser expands `~name`, `$NAME`, `%NAME%` and wildcards in every argument
before convoy sees them.

An advisory of kind `record`, which the CLI repeats on stderr, says why a gate ran without a folder, or which
files of the folder are missing or incomplete, because a write failed or because a check removed or
changed a log. Neither changes a verdict or an exit code. A check whose log could not be written has
`output_path` `null`. An `envelope.json` that could not be written is said on stderr alone by the CLI,
over MCP by a `record` advisory in the answer, and by the hook in its log line, as the others. The
brief envelope has no advisories.

### The store

The store is the folder that holds the run folders, and belongs to one account. Every command that
reads or writes it finds it by one rule, the first of these that is set:

1. `CONVOY_GATE_LOG_ROOT`, in the environment convoy is started with. An empty value counts as unset,
   and a relative path resolves as one of `--log-dir` does.
2. `store` in the account's `config.toml`.
3. `store/` in convoy's per-user directory: `~/.convoy/store` on a fresh install, on every system
   (`%USERPROFILE%\.convoy\store` on Windows), and under `CONVOY_HOME` where that is set.

- **It holds what the checks print, and that may be a secret.** Treat it so. On POSIX convoy makes the
  store, and every run folder in it, for its owner alone. On Windows a run folder is its owner's
  alone too, and the store has the rights of the folder it lies in.
- It is created with its parents when absent. `--log-dir` moves the folder of one run and not the
  store. `convoy verify` reads the folder that `--results` names, which may be the store.
- **It refuses no gate.** When it cannot be made or written in, or the per-user directory is not known,
  the gate runs without a record and the advisory says why. The same holds for a store that the variable or the
  file puts in the tree that is judged, the workspace or the repository that holds it: a record there
  would change that tree. The default one is left unused in the workspace alone; where the per-user
  directory lies in the repository git has to ignore it anyway ("The settings" of the slots below).
- A server that keeps its results apart sets the variable, to a folder outside every repository. A
  gate started without the variable records elsewhere, so whoever reads the common folder does not
  see it.

### Pruning the store

No gate deletes anything, so a store grows until `convoy store prune [--json]` is run. It deletes, for
good and not to a bin, each run folder that is older than `store_keep_days` of the account's
`config.toml`. Nothing calls it by itself.

- **The limit** is 90 days where the file or the key is absent. The command says on stderr which limit
  it used, and whether the file or the default gave it. With `"forever"` every run stays.
- **The age** of a run is that of the newest `ts` in its `results.jsonl`, else, as for lines of an
  earlier version or for none, that of the folder's own modification time.
- **No answer changes but to "never run".** What `convoy verify` answers from the store for a check on a
  platform is the same after a pruning, or nothing is left that answers it. That holds wherever the
  command stops, and by two rules, the next two. Ask `verify` before or after a pruning, not during one.
  It is a promise for the store that is pruned: where that store lies inside another one, pruning it by
  itself can change an answer from the outer one.
- **A run goes whole or not at all.** Right before its turn a folder is looked at again, and one that is no
  longer older than the limit is kept. Then its `envelope.json` is renamed to `envelope.json.tmp` and the
  folder to `convoy-gone-` with the same eight letters, or others where that name is taken. From there on
  it is no run: no command of convoy reads it, and an earlier version, which reads every `.json` file in the
  store, finds none. Its content is deleted after that. What cannot be deleted stays under that name, is
  told with its path, and is deleted by the next pruning whatever its age and the limit. A folder that
  cannot be renamed, as on Windows while a program has a file in it open or works in it, is tried a few times
  within half a second and then stays as it was. A command that is killed between the two renames leaves a
  run without an envelope, which answers nothing.
- **What stays holds back the newer runs of its tree.** The runs go in the order in which they ended, of
  two that ended in the same instant the green one first, and none goes while something in the store stays
  that has a result of the same tree that is older or of that instant: a run that could
  not be renamed, one that the next two rules leave, a young one, a folder or a `.json` file of another name,
  or what a link leads to. A file or folder that cannot be opened may have a result of any tree, and so may a
  link whose target is away, as on a drive that is not connected. It holds back every newer run, and every
  one when its age is not known either. The command names with each run
  that it leaves so the folder that holds it back. A run without an envelope, or whose envelope names no
  tree, answers nothing: it holds back no other and is not held back. One thing no order settles: two runs of one
  tree that ended in the same instant, each with a red of a check that is green in the other. When the
  command is stopped between them, or only the first can go, the check that was red in that one is green.
- **A run folder** is one a gate made: it lies directly in the store, has the name `convoy-gate-` with
  eight letters, digits or `_` after it, and holds `results.jsonl` and nothing else than the files
  listed above. Whatever else is in the store stays, whatever its age: a file, a folder of another
  name, a run folder that holds another file, one with a line that cannot be read, so that its age is
  not known, and one that a gate is still writing, however old its last line. A folder that cannot be
  read at all has no known age either.
- **An empty folder** of that name goes too once its modification time is older than the limit. A younger
  one stays, since a gate may be starting in it. A gate that begins in an old one before it is renamed keeps
  it, and one that comes later makes a new folder.
- **One pruning at a time** works in a store. It holds the lock of `prune.lock` there, a file that is gone
  when it ends, and another waits for it and says so. One that is killed gives the lock back.
- **Links and other accounts.** Nothing behind a link or a junction is deleted or changed: one
  in the store stays, and so does a run folder of which a part is one. A folder or a part that belongs
  to another account, and neither to this one nor to the system's own, stays too.
- **What refuses the whole command**, with nothing deleted: a store that is a link or a junction
  itself, through which gates do record (name the folder it leads to), belongs to another account,
  is no folder, or cannot be read or written; a `config.toml` that cannot be used, as for a wrong limit or a misspelt key; and a per-user directory
  that is not known, where that file may keep every run. A store that is not there yet is no fault.

It prints `pruned`, and on stderr the limit and where it came from, each folder as soon as it is deleted
or left, with the reason, so that a command that is stopped has told what is gone, but for the one it was
at, which the next one deletes and tells. At the end it says how many run folders the
limit keeps. Exit codes: `0`, also when nothing was old enough or something could not be deleted; `3`
for a refusal. `--json` prints one object: `ok`, `outcome` (`pruned`, or `usage` with `error`),
`store`, `store_keep_days` (a number or `"forever"`), `removed` (the folders deleted, by absolute
path, in the order they went), `kept` (how many run folders are within the limit), `left` (each
`{path, reason}`) and `exit_code`. Each file and folder of the store is in one of the
three, but for a `prune.lock` that stayed behind, which is in none.

## The class of a red

A red of any class fails a blocking check: `blocking_red` and the verdict do not look at the class.
It says who acts ([01-gate.md](01-gate.md), "The class of a red", for the rules and the roles).

| Where | Field | What it says |
|---|---|---|
| each check entry of the envelope, so each line of `results.jsonl` | `class` | `product`, `seal`, `environment`, `cap` or `silent`; `null` for a green |
| each check entry of the envelope, so each line of `results.jsonl` | `killed_by` | What ended the command at a limit: `job object`, `control group`, `process group`, or `process tree` where Windows can make no job object and the tree is ended by its parents ([01-gate.md](01-gate.md), "What ends a check at its limit"). `null` when nothing was killed |
| each check entry of the envelope, so each line of `results.jsonl` | `survivor` | `true` when a process of the command is known to have outlived that, `false` when the means proves that none did (`job object`, `control group`), `null` when nobody can say, and for a command no limit ended |
| each check entry of the envelope, so each line of `results.jsonl` | `runs` | One object for each run of the command, in order: `passed`, `class`, `exit_code`, `duration_s`, `killed_by`, `survivor` and `output_path`, the log of that run. On a line of `results.jsonl` the runs so far. `[]` when the command did not run |
| each check entry of the envelope, so each line of `results.jsonl` | `not_repeated` | A text that says why a repeat that was due did not run, as `not repeated: <reason>`, which the `detail` says too: no time left, or what stopped it before its command, such as a failed pin or a shell that could not be started. The rest of the entry stays that of the last run. Else `null` |
| the brief envelope | `classes` | An object from the name of each blocking check that is not green to its class |
| each check of a line of the hook log | `class` | As in the envelope |
| each check of a line of the hook log in which a limit ended one | `killed_by`, `survivor` | As in the envelope |
| a line of the hook log with a verdict or `not_judged` | `left_out` | Each check the hook did not run, as `{name, reason}`, for whatever reason: another judging point, `reads`, another phase; `[]` when it ran them all |
| a line of the hook log | `outcome` `busy` | No check ran, since the wait for a slot or for the judge lock of the tree ended. `waited_for` says which, `slot` or `tree`, and `error` how long it waited |
| a line of the hook log | `outcome` `not_judged` | A stop the hook let through without a verdict, with a `reason`: no red was the work's; the wait for a slot or for the judge lock ended on the retry too, which the line says with `waited_for` and no `checks`; or nothing was left to judge, which it says with `nothing_left` `true` and an empty `checks` |

A field or a class added later does not change the `schema_version` of `results.jsonl`: a reader
takes a class it does not know for one that is not the implementer's.

`requires` and `environment_exit_codes` of a check say when a red is `environment`. A file needs the
schema stamp to use them. They are not part of a check's `definition`. On Windows an exit code is
unsigned, so a negative number in the list, such as `-1`, never matches there.

**Repeats.** `[gate] repeat_after_kill` and a check's `reruns` say how often the gate runs a check
again ([01-gate.md](01-gate.md), "Repeats"), and need the schema stamp too. A repeat starts only
when it and the checks still to run fit before a caller's deadline, so under the hook a killed
check may not be run again; a gate without a deadline may take longer than the sum of its limits.
The entry's `timeout_seconds` is the limit of one run and its `duration_s` the time of the last one.
`convoy run` repeats nothing.

## The tree a gate judged

An envelope says which tree its verdicts belong to, so that they can be read again later. The full
envelope has these fields, that of a hook's run folder too; the brief one has none of them, and
neither has the hook log.

| Field | What it says |
|---|---|
| `tree` | The git tree hash of `HEAD` for the whole repository the workspace belongs to; `null` where `head` is |
| `path_in_tree` | The workspace's folder in that repository, with forward slashes; empty for the top one, `null` where `tree` is |
| `clean` | `true` when git reported no change before the first check and none after the last, with `HEAD` still the same commit; `false` when either look showed one, when `HEAD` had moved, and when the workspace is no folder of that tree, as an ignored copy is not; otherwise `null`: when git could not say, as where there is no commit yet, and when at either look a tracked file was marked "assume unchanged" or "skip worktree" (a sparse checkout), since git then does not look at it |
| `left_out` | The checks of the judging point that this run did not select, in file order, each `{name, blocking, phases}`; empty when all were selected, and never cut. A check of the other point is in `not_applicable` and not here ("The judging point") |
| `environment.platform` | Python's name for the system the gate ran on, `sys.platform`: `linux`, `win32` |
| `definition`, on a check entry and so on each line of `results.jsonl` | A SHA-256, in hexadecimal, over the five things below that the file says of the check |

- **A change** is one to a tracked file, staged or not, or an untracked file that is not ignored,
  anywhere in the repository, submodules included. A setting that hides untracked files, such as
  `status.showUntrackedFiles`, does not apply. **Ignored files are not looked at**, whichever rule
  ignores them, the user's own ignore file included. A record folder inside the repository, or a
  file there that takes the `--json` output, is such an untracked file: put it outside, or where git
  ignores it.
- The looks write nothing, the index included, and a git that fails or takes longer than 30 seconds
  to answer changes no verdict. In a hook all the questions of one look have 10 seconds together, the end
  of a git that hangs included, and the second look ends by the deadline of the firing too; what is not
  answered by then is `null`. They, and `head`, are about the repository the workspace lies in,
  also when a git hook that started the gate names another in `GIT_DIR` or a variable like it; where
  only such variables name a repository, all are `null`. The checks still inherit those variables.
  git is told to fetch nothing, so what a partial clone lacks leaves the answer open; a git too old
  to know `--no-lazy-fetch` may fetch it.
- **`definition`** covers `run`, `independent`, `asset`, `pins` and the names the file writes for
  the check's environment, each as the file writes it, before `${CONVOY_*}` expands, and nothing
  else. Every name of `[env]` and of the check's `env` counts, also one of a pair in two cases that
  the check is not given, since which is given depends on the values. Two machines that write their
  paths as such variables therefore give one check one definition. Of `pins` it takes each path and
  digest; their order and the case of a digest change nothing, and an empty table is none. A series
  file convoy writes from a loaded one holds expanded values, so a check with a variable in its
  `run`, `asset` or `pins` has another definition there. The values of the environment are not in it,
  because a digest of a short secret can be guessed.

## Which checks a tree has passed — `convoy verify`

`convoy verify [SERIES] --results DIR [--commit REV] [--accepted FILE] [--pass-accepted]
[--platform NAME] [--phase TAG]... [-w DIR] [--json]` answers, for the tree of one commit and for
each blocking check, whether a recorded gate shows it passed
([ADR-0015](../adr/0015-verify-answers-for-a-tree.md)). It runs no command of the series, so it asks
for no trust, and it writes nothing.

**The question** is about one tree and a set of checks.

- `SERIES` is found and read as `convoy gate` does, from disk and not from `REV`. Given, it is the
  caller's statement of what has to pass. Omitted, it is the project's own file, as a rule the one in
  the folder asked about, which whoever wrote the branch may have changed. The report names it, with the
  SHA-256 of its bytes (`spec_sha256`).
- `REV` defaults to `HEAD` of the workspace. Two commits with one tree have one answer, and
  uncommitted work plays no part, except in the series file itself.
- `--phase` selects as it does for `convoy gate`. Without it every blocking check of the file counts.
  For one task, ask about its own commit with its phase; for the tree that joins the tasks, ask about
  that commit without one.
- `verify` has no judging point: a check judged at `integration` alone is asked about like any other,
  and is `never_run` until a gate at `integration` records it. A check that a gate names in
  `not_applicable` was not run by it, as one it names in `left_out`. One that declares `reads` is
  `never_run` where the hook is the only gate, since the hook does not run it.

**What counts.** Every file ending in `.json`, in any case, under `DIR` is read, at any depth, so a
folder of run folders is read as it is. One counts when it is a full envelope with the `outcome`
`completed` or `blocked`, the `series_id` of the file, the `tree` asked about, the `path_in_tree` of the
workspace `verify` is asked in, since the commands of a check run there, `clean` true, a `finished_at`
with an offset and a `platform`. Any other is left aside and reported with its reason, and so are a
folder with `results.jsonl` and no `envelope.json`, whose lines name no tree, and a folder or link that
cannot be opened. An envelope that contradicts itself is left aside as well: one that lists a check
twice, and one whose list is whole and whose `outcome` does not fit it, since `blocked` goes with a
blocking entry that did not pass and `completed` with none. Apart from `results.jsonl`, a file of
another name is neither read nor reported.

**The answer is of what `DIR` holds now.** A result that was deleted is not missed: where a later red is
gone and an older green of the same tree stays, the tree is `covered`. `convoy store prune` takes care
that this does not happen by it, in the store: it deletes no run while an older one of the same tree
stays ("Pruning the store" above). A red that it deletes no longer stands beside a green of another
platform, as a platform without results does not count. What lies in a folder that a pruning took out of
the store and has yet to delete, `convoy-gone-` and eight letters, digits or `_`, is neither read nor
reported.

In an envelope that counts, an entry is evidence for the check of the same `name` and `definition`, with
two exceptions. Its command did not run (`duration_s` `null`), as after a failed pin. Or the check did
not block then (`blocking` false), so that its isolation was not enforced. Neither counts, red or not:
it hides no earlier result and none of another platform, it cannot be accepted, and the check's `note`
tells it: how many there were, and how many of them were red and on which platforms. One envelope
present twice under `DIR` counts as two results. That changes no state, unless its list was cut and one
copy lacks the `results.jsonl`: what that copy cut is then a lost result, as follows.

An envelope lists at most 50 checks. It cut its list when `truncated` says so, and also when it lists
fewer than `counts.selected` or has no such number. The lines of a `results.jsonl` beside it are then
read instead, the last line of each check for the check, if they have the `schema_version` `2`, or all
of them `1`, and are its own: of its `run_id`, of as many checks as `counts.selected`, each entry it
lists the one such a line gives, no check in two places, and the `outcome` one that fits them. With
them the list is whole: a check that neither they nor `left_out` name was not in the file of that gate.
Other lines are reported and not used, and the envelope still counts. A check that it does not list
then, and that `left_out` does not name, is a **lost result**. On that platform no older result, red or
green, stands in for it until a later gate there gives one that counts.

**The state of a check**

| State | When |
|---|---|
| `green` | On every platform that gave evidence, the latest result, by `finished_at`, passed, and none is lost |
| `red` | On one of them it is a red nobody accepted, or an accepted one while the result of another platform is lost. Of two that ended at the same time the red one decides |
| `accepted` | On one of them it is a red, each platform where it is has an acceptance of its own, and no result is lost |
| `never_run` | There is no evidence, or a result is lost and no other platform is red. Its command may have run all the same, in a gate that does not count |

A later green on Linux does not hide a red on Windows that counts. A timeout is a red like any other,
and a later result on the same platform takes its place. `--platform NAME` lets only the results of that
platform count. Every file left aside is listed in `left_aside` and changes no state, however new it is.
When it was left aside only because `clean` was not true, the check's `note` tells a red in it, and when
that ended, if the red would have counted on a clean tree and ended after the result that decided, for
the check or on its own platform. The `note` tells in the same way an envelope that was left aside
because it contradicts itself and that lists the check, red or not.

**Exit codes**, with the word plain mode prints alone on stdout:

| Code | Word | Meaning |
|---|---|---|
| `0` | `covered` | Every blocking check asked about is green |
| `1` | `uncovered` | At least one is `red` or `never_run` |
| `5` | `accepted` | None is `red` or `never_run`, and at least one is `accepted` |
| `3` | `usage` | The question has no answer: no `--results`, a `DIR` that is no folder, a commit git does not know or whose tree it cannot read, as in a partial clone that lacks it, a workspace that is no folder of that tree, an unknown phase, no blocking check, a series or acceptance file that cannot be used. `--json` prints the usage envelope of `convoy gate` |

A command line that cannot be read, such as an option without its value, never becomes a question: it
exits with 2 and prints no word.

An accepted red is a decision somebody signed and not a green, so a caller has to ask for code 5 to
pass on it. `--pass-accepted` asks for a caller that reads only success or failure: the exit code is
`0` where it would be `5`, and nothing else changes. It is an option of the command line alone; no
file turns it on.

**The acceptance file** is TOML, apart from the series file, so that accepting a red does not change
what is judged:

```toml
[[accepted]]
check = "suite"
tree = "9f2c…"        # the full hash
definition = "41d0…"  # this and platform as the report prints them for the check
platform = "win32"
by = "the person who decided"
reason = "why the red may stand"
```

Each value is a non-empty string. A missing key, an unknown one, a check the series file does not
declare, or two tables for one check, tree, definition and platform is a usage refusal. An acceptance
that changed nothing is reported as unused. A check that is `never_run` cannot be accepted.

**The report.** In plain mode stderr has a line for each check, with its state and platforms; for a
red one also the `tree`, `definition` and `platform` an acceptance would need. A line for each of the
`unasked_reds` follows them. `--json` prints one object:

- `ok` (true only for `covered`), `outcome`, `exit_code` (the code the process ends with),
  `series_file`, `spec_sha256`, `series_id`, `commit`, `tree`, `phases`, `platform_asked` (`null`
  without `--platform`) and `convoy_version`;
- `checks`, one object for each blocking check asked about: `name`, `state`, `independent`, `phases`,
  `definition`, `platform`, `finished_at`, `source`, `accepted_by`, `accepted_reason`, `results` and
  `red_results` (how many results counted, and how many of them were red, so that a green after a red
  is seen), `platforms` and `note`. `source` is the path of the envelope under `DIR`, with forward
  slashes. `platforms` has one object for each platform that gave evidence: `platform`, `state`,
  `finished_at`, `source`, `accepted_by` and `accepted_reason`. The check's own five are those of the
  result that decided, `null` for `never_run`: the latest red without an acceptance, else the latest
  red, else the latest;
- `not_asked`, the names of the blocking checks `--phase` left out;
- `unasked_reds`, each `{name, platform, finished_at, source, definition, reason, same_definition}`: a
  red of a check that was not asked about. It changes neither `outcome` nor `exit_code`, and whoever
  merges should know it. It is, in the envelopes that count, the latest result of that name on that
  platform, of those whose command ran and that blocked then, whatever their definition. Where that is
  no red, the latest of all that blocked is told when it is the red of a command that did not run, as
  after a failed pin. `reason` says why it was not asked about (the file has no check of that name, the
  check does not block now, or it belongs to another phase) and, for such a one, that its command did
  not run. `same_definition` names the check the file has now with that `definition`, or is `null`;
  another name there is, as a rule, the new one of a renamed check;
- `left_aside`, each `{path, reason}`;
- `unused_acceptances`, each `{check, tree, definition, platform, reason}`, where `reason` says why it
  changed nothing.

**What it does not notice.** An answer rests on the tree, the folder, the `definition` and the name of
the platform. A verdict can depend on more, and none of this is noticed:

- a changed limit, `[governance] timeout_seconds` or a check's own `timeout_seconds` or
  `silence_seconds`, and a changed value of the environment, the file's or the host's;
- a changed `reruns` of a check, or `[gate] repeat_after_kill`, which are outside the `definition` too:
  a green that took a repeat counts like one of the first run;
- what a check reads from git and not from the files: the commit and its message, the history, a branch,
  a tag. The result of one commit counts for every other with its tree;
- what a check reads from a remote, a service, the network or the clock;
- another version of a tool, an interpreter or a package that a check uses, another machine with the
  same `platform`, and another version of convoy than the one that asks;
- which other checks ran in that gate, and what one of them left for the next, as in an ignored file;
- a clock that is wrong: which result is the latest rests on each machine's own clock;
- a platform with no result that counts: it is not told as missing, and `--platform NAME` asks for it;
- a red that was not asked about and that its envelope cut from the list, when no lines beside it can be
  used: the `outcome` of the envelope is `blocked`, and the report does not tell the red;
- a tracked file that one check changed and a later one put back, since git is asked before the first
  check and after the last, and not between;
- a changed ignored file, a submodule that is not checked out, a file git does not look at inside one,
  and a difference git does not call a change, such as line endings it was set to convert;
- the content of a file outside the repository that a check uses, an `asset` included, unless `pins`
  lists it: other bytes need another digest there, which is another definition. The `note` of a check
  says so of an `asset` whose path, once expanded, is not that of a pin;
- a pinned file that has changed since the gate while its pin has not. No file of a check is opened, and
  the result stands for the bytes that were pinned;
- a changed value of a `${CONVOY_*}` variable, since `run` is compared as written;
- a changed `judged_at` or `reads`, and the base and the tasks a `reads` check was given: a result
  counts for the tree whichever they were, so a green taken against one base stands for the tree
  also when another was meant. The `note` of a `green` or `accepted` check that declares `reads`
  says that they were not compared.

**Coverage, not authorship.** Any program of the same user can write such a file. Whoever merges runs
the gate on the merged tree, or takes only envelopes a judge wrote where the implementer cannot. The
same holds for the acceptance file: with `--pass-accepted`, whoever can write it can pass a red. And it
holds for the series file, since a check that is not in it is not asked about: whoever merges passes as
`SERIES` a copy the implementer cannot write, or compares `spec_sha256` with the one expected. A copy
that uses `${CONVOY_ORACLES}` and lies in no `.convoy` folder needs that variable set, or `SERIES` left
out and its path in `$CONVOY_GATE_SPEC`. The hook records like any gate, so its verdict on a clean
tree is evidence here too, when `DIR` is the store it records in.

## One gate at a time — the slots of a machine

Gates that run side by side slow each other, until a limit ends a check that would have passed
alone. So `convoy gate`, `convoy_gate` and `convoy hook` run their checks inside a **slot** of the
machine, one gate at a time unless its settings say otherwise
([ADR-0016](../adr/0016-one-gate-at-a-time-on-a-machine.md)). `convoy run` takes no slot.

A gate refuses what it has to refuse and makes its run folder first, and then waits for another gate
to end. The wait comes before `started_at`, and is no part of `duration_s` or of the limits of the
gate's own checks. The envelope has `waited_s`: the seconds the gate waited, `0` when a slot was
free, `null` when it ran without taking one. The brief envelope does not have it. `convoy gate` says
on stderr when a wait begins, with who holds the slot (process, machine, series, workspace, since
when), and when it ends. `convoy_gate` and the hook print nothing about it.

### The settings

They are read from one `machine.toml`, whichever way convoy was started, and from two variables of
the environment it was started with, which win over the file. An empty variable counts as unset. The
file is that of the folder the accounts of the machine share ("The folder of the machine" below).
Where there is none, or none that a gate takes, it is the account's own, in its per-user directory (`CONVOY_HOME`, default
`~/.convoy`). The two are never mixed: with a folder of the machine the account's file is not read,
also for a key the other does not set, and a wrong value there gives the default. A `CONVOY_HOME`
inside the repository a gate judges has to be ignored by git, or the files of the queue make `clean`
false.

```toml
[gate]
slots = 1
wait_seconds = 600
hook_waits_for_slot = true
```

| Setting | What it decides | Default, and why | What another machine would set |
|---|---|---|---|
| `[gate] slots`, `CONVOY_GATE_SLOTS` | How many gates may run their checks at once. A whole number; `0` is no limit | `1`: how many suites a machine can run side by side is known to its owner alone, and a gate that waited says the same as one that ran alone | One with the memory and processors for several suites: that number. One whose gates are short and small: `0` |
| `[gate] wait_seconds`, `CONVOY_GATE_WAIT_SECONDS` | How long a gate waits for a slot. When that passes, `convoy gate` and `convoy_gate` run without one, and the hook ends `busy`. A whole number; `0` is not at all | No limit: running anyway is what the slot is there to avoid, and whoever started `convoy gate` can see that it waits and interrupt it. The caller of `convoy_gate` sees a silent call until the answer, so a server may want a limit here | A server nobody watches, or one that runs many gates: the longest wait it can afford, such as `600`, so that a gate that hangs holds up the others for that long at most |
| `[gate] hook_waits_for_slot` | Whether a gate of the hook takes a slot. With `false` it runs at once beside whatever holds one, with `waited_s` `null` and an advisory of kind `slot` that says so | `true`: a gate of the hook loads the machine like any other, and its wait comes out of the one deadline of the hook | `false` where a subagent must be judged rather than wait: a machine whose gates are long, when the hook's own are short |

- **Who sets it.** The machine's owner in the file, or whoever starts convoy in a variable. No key
  of a series file does, since two series of one machine could disagree, and a file's `[env]` has no
  effect on the gate that reads the file. A gate that one of its checks starts does read the
  variables from there.
- **Different numbers.** The number holds for the gate that reads it. A gate chooses among the slots
  from 1 to its own number, and does not see one that holds a higher slot or that runs with `0`. So
  after the number was lowered, or where two callers set different ones, more gates may run at once
  than the smaller number says, and none of them is told.
- **A wrong value.** In a variable it is a usage refusal before any check (exit `3`; from the hook
  exit `2`, after which it lets the agent stop on the retry). The file refuses no gate: a wrong
  value counts as absent, and so does the whole file when it cannot be read or is no TOML, each with
  an advisory of kind `slot` that names the file and the key. A key convoy does not know gets one of
  kind `spec` that names the file. The file is read, and these are told, also when variables set
  both values. In the envelope they are the last of `advisories`; `convoy gate` prints them on
  stderr too, and the hook writes them to its log alone.
- **When the wait ends without a slot,** `convoy gate` and `convoy_gate` run their checks beside the
  others, and the hook runs none (below). For the two, `waited_s` is
  `null` and an advisory of kind `slot` says how long it waited. Only that gate is told. One that
  holds a slot then, or takes one after it, may run beside it, and `waited_s` `0` without an
  advisory does not prove that a gate ran alone. The gate repeats a killed check once by default, and
  a check that timed out every time is worth a second look
  there too. The hook always has a limit: the shorter of the setting and its part of what its own
  timeout leaves ([03-serving.md](03-serving.md)). When it passes the hook ends `busy`: no check
  runs, `waited_s` is `null`, and its log line has `waited_for` `slot` and, in `error`, the seconds.
  The first such stop of a subagent is refused with exit 2; at the next one the subagent may stop,
  recorded as `not_judged`, and a messenger that finds that line exits 2. `convoy verify` counts the
  checks of such a stop as never run, as it does every check with no result: the run folder such a
  firing leaves holds no line and no envelope. The clock of the wait goes on while a Windows
  machine sleeps, and stands still while a Linux one does, so on Windows a limit may be over when
  the machine wakes.
- **For whom it holds.** For every account, when the machine has its folder: the queue is then the
  `slots/` in it. Where it has none that a gate takes the queue is a folder of the per-user directory,
  `gate-slots/<machine>-<system>/`, so the limit is per user of a machine: gates of two users, or of
  two `CONVOY_HOME`, do not wait for each other, and each gate that asks for a slot says so in an
  advisory of kind `slot`. On a home that several machines mount, each has its
  own slots, and its `machine.toml` holds for all of them; one that needs other values sets the
  variables or gets a folder of its own. A Linux that runs inside Windows counts as another machine. `<machine>` is the name the
  machine has on the network. A process reads it when it runs its first gate, and keeps it. So after
  that name has changed, the queue is split for as long as a server lives that had run a gate before:
  a new process reads the new name, and gates of both run side by side with `waited_s` `0` and no
  advisory. Restart those servers after the change.

### The folder of the machine

`convoy machine init` makes one folder for the gates of every account, and nothing else does: a gate
that finds none makes none. An administrator runs it once (on Windows from a prompt with the
administrator's rights), with `--json` for one JSON object (`outcome`, `folder`, `unread_file`, `ok`,
`exit_code`). The folder is `%ProgramData%\convoy` on Windows, `/var/lib/convoy` on Linux and `/Library/Application Support/convoy` on macOS, or the one
`CONVOY_MACHINE_DIR` names in the environment convoy is started with; a process that is given
another one waits for none of the others.

| Part | What it is | Who may do what |
|---|---|---|
| the folder | | every account reads it; only the account that made it writes in it, so nobody else replaces the file |
| `machine.toml` | the settings of every gate of the machine | every account reads it; only the account that made it writes it |
| `slots/` | the files of the queue | every account makes, opens and locks files in it; only the account that made it renames, moves or deletes the folder itself. On Linux and macOS it is sticky, and a file gets its rights from convoy and not from the umask of the account that makes it, so each account can open those of the others |

- **Outcome.** `created` when a part was missing and was made; `exists` when none was, and then
  nothing is changed. Both exit 0. A folder that cannot be made is a usage refusal (exit 3).
  When a part is made, the rights of all of them are set as above, also of one that was made by hand;
  what such a file says is kept, so read it.
- **What another account left.** On Windows any account may make a folder in `%ProgramData%`. So the
  command first asks of the folder, of `machine.toml` and of `slots/`, each that is there, also when
  nothing is missing, whether it is a link or a junction and whether it belongs to another account
  than the one that runs it and the system's own (root; on Windows the system and the group of the
  administrators). Either is a usage refusal (exit 3) that names the path and says which, and nothing
  is changed. So is a `machine.toml` with a second name (a hard link) when a part is missing, since
  its rights would be set.
- **Which folder a gate takes.** One that `CONVOY_MACHINE_DIR` names is taken as it is: whoever runs
  the gate chose it. One in the system's place is taken only when the same is true of it, asked by the
  account that runs the gate: the folder, `slots/` and `machine.toml`, when there is one, belong to
  that account or to the system's own, and none is a link. Otherwise, and when one of them cannot be
  examined, it counts as no folder: the gate uses the slots and the file of its account, and the
  advisory of kind `slot` names the path and the reason.
- **Made without an administrator's rights,** which Windows allows, the folder is taken by the
  gates of the account that made it alone, and the command says so on stderr. A folder or part in
  the system's place counts for other accounts only when it belongs to the system or to the group of
  the administrators, as one made from an elevated prompt does; one that belongs to any single
  account, an administrator's own included, is taken by that account alone. On POSIX that owner is
  root.
- **From then on** the file is used in place of the `machine.toml` of every account that takes the
  folder, which the command says on stderr. It names the one of the account that runs it, when there
  is one (`unread_file`): move what it sets.
- **A folder that lacks a part.** One with no `slots/` counts as none. One with no `machine.toml` has
  the defaults.
- On Windows another administrator takes the file over before changing it, since only its maker may
  write it.
- **What it does not prevent.** An account that may take a slot may keep it. On Windows one may also
  turn `slots/` into a junction while it is empty; in the system's place a gate then finds a link, and
  takes turns with the gates of its own account alone until an administrator removes it and runs the command again.
  Any account may also put a folder, or a file that others may not open, where a slot's lock file
  goes. A gate that comes to it may then run without a slot, and says so in an advisory.

### The queue

- **Order.** Gates take a slot in the order they began to wait. One that ended, was killed or gave
  up holds nobody back for more than a few seconds. Nor does one that was suspended: a waiting gate
  dates its file every few seconds, and one whose date is more than half a minute off is passed over
  until it goes on, when it has its place again. A clock that was set, or a machine that slept, may
  upset the order for a moment. A suspended gate that has a slot keeps it, and `wait_seconds` bounds
  the wait for it.
- **A slot ends with its gate.** It is a lock the operating system frees when the process ends,
  however that happens, and a process a check left behind does not keep it. Two gates of one
  process, as in the MCP server, are two. A waiting gate's file that nobody locks is taken for
  one its gate left behind when its time is more than a few seconds from now, before or after.
- **A gate inside a gate does not wait.** A gate that a check starts, at any depth, runs at once
  while the gates around it still run, with `waited_s` `null` and no advisory; once the nearest has
  ended, it waits like any other. It knows by `CONVOY_GATE_RUN`, which a gate sets for its checks,
  also with `slots = 0` and after a wait that ended without a slot. The value is the path of a file
  the outer gate keeps locked until it ends. A value whose file nobody keeps locked, left over or
  made up, is ignored, and that gate waits like any other; one copied from a gate that still runs is
  believed, and that gate runs at once. A check that starts its command with a cleared environment
  loses the variable: a gate inside it then waits for its own outer gate, until `wait_seconds` or
  the limit of the check. A gate that cannot make that file tries for a few seconds, and then sets
  no variable and says so in an advisory of kind `slot`. When a fault has already cost it the slot
  it tries once, and if the fault is the same the one advisory speaks for both. A gate inside
  another passes that one's value on instead.
- **A gate inside `convoy run` waits.** A run takes no slot and sets no variable. So a `convoy gate`
  that a check of a run starts waits for a slot like any other, inside the limit of that check, and
  the wait can make the check red. `CONVOY_GATE_SLOTS = "0"` in the `env` of that check lets the
  gate run at once, and `CONVOY_GATE_WAIT_SECONDS` there bounds the wait.
- **A fault of it decides no verdict.** It is not a wait that ended, and the hook's gate runs too.
  When a folder or a file cannot be made, the file system has
  no locks or fails on the name of a file of the queue, or such a file cannot be opened because
  another program holds it, which is tried again for a few seconds, the gate runs without a slot and
  an advisory of kind `slot` says why. No exit code changes. The look a waiting gate takes at its own
  file is not tried again: one passing error there ends its wait. A per-user directory that cannot be
  determined is such a fault only for a gate that needs it for nothing else. One that needs it for
  the default of `CONVOY_ORACLES` or for the list of trusted projects, as a project's own gate does
  as a rule, is refused and says to set `CONVOY_HOME`: usage, and under the hook exit 2 at the first
  stop.
- **A firing of the hook has two waits,** the slot first, unless `hook_waits_for_slot` is `false`,
  and the judge lock of its tree after it,
  and it keeps the slot while it waits for the lock, for at most 600 s. With two slots, two firings
  that gate one tree may hold both of them while one gate runs. `waited_s` counts the wait for the
  slot alone.
- **A caller that left.** A `convoy_gate` call that is cancelled while it waits, or whose server is
  shutting down, leaves the queue and runs no check. One cancelled once its turn has come runs its
  checks to the end and holds its slot until then, so a repeated call may wait behind it.
- **A call that has not begun.** A server runs its calls on a limited number of threads. A call that
  finds none free is not in the queue yet, and neither `waited_s` nor `wait_seconds` counts that
  time.
- The files of the queue are convoy's own, and what they hold may change in any version. Do not
  delete their folder while gates run: POSIX allows it, and the next gate then makes a slot anew and
  runs beside the one that holds the old file. A waiting gate whose own file was deleted makes it
  again and keeps its place; one that finds the folder gone runs without a slot, with an advisory.

## Versioning discipline

`schema_version` is present on every line from day one. Evolution is
**additive**: a new optional field bumps nothing; a breaking change (rename,
retype, semantic shift of an existing field) bumps `schema_version` and is
documented here. A consumer keys on `event` + `schema_version` and can ignore
unknown fields. This is what lets convoy's telemetry stay a stable contract
without convoy knowing who reads it.

**Additive can still be consumer-affecting.** A new telemetry event, a new
optional field, a new `outcome` value, a new `error_kind` value, a new process
exit code, or a new series.toml key is additive — it bumps no `schema_version` and an older reader keeps
working — but a consumer that *branches on* the taxonomy (an exit code → a retry
policy, an `outcome` → a scoring rule) silently mis-handles the new value until it
is taught about it. So every such addition is called out in `CHANGELOG.md` as
**consumer-affecting**, and any engine-agnostic contract that mirrors this taxonomy
is updated in lockstep — the addition is an explicit signal to sync downstream
engines, not a silent superset they must notice on their own. The `outcome="budget"`
/ exit `4` addition is the worked example: additive here, yet a driving consumer that
only knew codes 0–3 had to learn code 4 before it could classify a spend-cap halt.

**The install requirement is versioned too.** The emitted surface is not the only
contract the version number carries. A change to what convoy requires of the
environment it is installed into — a dependency's major version, or a swap in the
transitive runtime closure — is a **minor** even when every envelope, tool descriptor
and telemetry line is provably unchanged. A patch should be safe to take without
thinking; an installer who takes one and gets a forced major upgrade has been misled
by the number. The `mcp` 1.x → 2.x migration in 0.15.0 is the worked example, and it
is the inverse of the one above: it left all four MCP tool descriptors and their
envelopes byte-identical (established by dumping both and comparing), so by the
preceding paragraph alone it was a patch — and it still forced a major SDK bump,
replaced `httpx` with `httpx2`, dropped `pydantic-settings`, and added
`opentelemetry-api` to what the plugin process loads.

## Open decisions

1. **`model` vs `tier` — resolved: accept either, resolved during governance.**
   `[governance]` (and now each `[[prs]]` table) accepts a concrete `model` string or
   an abstract `tier` (weak/mid/strong/frontier); `model` wins if both are set, a `tier`
   resolves to a model during governance resolution, and the resolved model is recorded
   as `effective_model` in telemetry. The vocabulary is load-bearing per PR: a per-PR
   `tier` routes that PR through the tier→model table independently of the series.
2. **Independent-check asset home — resolved: a committable `oracles/` directory.**
   The scaffold (`convoy init`, `interface/scaffold.py`) and the reference skill
   place oracle assets in an `oracles/` directory under the series root, a sibling
   of the scored `workspace/` subdirectory — so the oracle commits and travels
   with the series' own assets while still living outside the scored workspace,
   and the fail-closed containment check holds unchanged. The worked example
   above follows this layout. Isolation is still enforced by containment and
   existence (see [01-gate.md](01-gate.md)), not by a read-only mount or a
   permission exclusion, and absolute out-of-tree paths anywhere remain accepted
   (the scaffold itself records the oracle's absolute path in the emitted
   `series.toml`).
