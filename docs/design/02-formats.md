# convoy — C1/C3: the formats

> Draft, 2026-07-03. convoy's public formats — the **series spec** it reads, the
> **telemetry** a run writes and the **folder** a gate leaves. These are convoy's own, general-purpose, and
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
| `[env]` | any variable name | Optional. Environment variables set for every check, each a string (see "The environment of the checks") |
| `[[checks]]` | `name`, `run`, `blocking`, `independent`, `asset`, `repair_hint`, `phases`, `phases_from`, `env`, `pins` | The gate — shell checks; `independent = true` marks an author-supplied, implementer-unreachable check (see [01-gate.md](01-gate.md)); `asset` is an optional absolute out-of-tree path to a blocking independent check's oracle; `repair_hint` is an optional one-line repair recipe (a command or instruction) appended verbatim to the fix brief when THAT check runs and fails (a failed pin leaves it out); `phases` is an optional list of `[[prs]].phase` tags this check gates; `phases_from` is one such tag, standing for it and every later one (below); with neither (the default) the check gates every PR; `env` is an optional table of variables for this check alone, over `[env]`; `pins` is an optional table from the path of a file the check runs to its SHA-256 (see "Pinned files") |
| `[[prs]]` | `id`, `branch`, `prompt`, `phase`, `depends_on`, `model`, `tier`, `effort` | The PR decomposition as a DAG; `model`/`tier`/`effort` are optional per-PR overrides |

**Names convoy does not read.** A top-level key or table that is not in the table above, or
a key of a `[[checks]]` table that is not, is not refused for that: a file that is accepted
otherwise loads and runs as if it were absent. A required table under a mistyped name and under
no right one (`[[check]]` with no `[[checks]]`, or `[gouvernance]` for `[governance]` in a
series) is refused as missing, with no suggestion; a `[[check]]` beside `[[checks]]` is not run.
`convoy gate`, `convoy_gate` and `convoy validate` tell each unread name in an advisory
of kind `spec`, with the nearest known name when one is close; for `timeout_seconds` on a
check it says that a check has no limit of its own and that `[governance] timeout_seconds`
sets it for all. The gate envelope lists them before its `shell` advisories, `convoy gate`
and `convoy validate` print them on stderr, and they change no verdict and no exit code.
The brief envelope, the hook's output and a run's report do not carry them, and neither does a
refusal, whose usage envelope has no advisories. So a check that says `phase = "core"` where
`phases` was meant, in a gate asked for that phase, is answered by the refusal of the phase
alone: `convoy gate` has named the key on stderr, and `convoy_gate` names it nowhere. Where
`[[prs]]` declares `core` in a file with `phases_from`, the gate knows the phase and runs, the
misspelt check with it since it is unscoped, and names the key in its advisories. Keys inside
`[series]`, `[branches]`, `[paths]`, `[governance]`, `[review]` and `[[prs]]` get no such
advisory. Under `[governance]`, a full series with an unknown key is refused by `validate` and
`run`; a gate-only file with one is accepted by `validate` and `gate`, and nothing says so.
`gate` ignores it in a full series too.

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
- **`run` and `asset` expand `${CONVOY_*}` from the environment at load.** Only the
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
  the wanted tags in `phases` and drop `phases_from`. A check that does not block refuses no
  follower. The opposite case is allowed: a reached PR that `depends_on` runs before the named
  phase is still gated, and is red there if the phase has not landed. A check is selected by
  tag, so an earlier PR carrying the same tag as a later one is gated too. Both loaders resolve
  the key when the file loads, into the check's `phases`: the listed tags first, then the others
  in file order, without repeats. Selection, the envelope and the hook see `phases` alone, and a
  dumped file holds the resolved list. It is also refused, naming the check, when it names no
  `[[prs]].phase` or the file has no `[[prs]]` (the message gives the declared phases and, for a
  PR's `id`, that PR's phase), and when a later table's phase is blank. A gate-only load reads
  the `id`, `phase` and `depends_on` of `[[prs]]` for a file that carries `phases_from` (a table
  without `depends_on` depends on nothing), and otherwise does not look at them. The key
  therefore needs `[[prs]]`, and `convoy validate` then judges the file as a full series,
  although `convoy gate` runs it.
- **The gate knows the phases of `[[prs]]` in a file with `phases_from`.** Beside the tags the
  checks list, `--phase` (`phases`, and the hook's marker) accepts every phase a `[[prs]]`
  table declares, and takes the checks a run takes for it: a tag only `[[prs]]` declares runs
  the unscoped checks, and is refused like any selection when none of them is blocking.
  Without `phases_from` only the tags the checks list are known, and `[[prs]]` is not read. A
  dumped file holds no `phases_from`, so it no longer declares the others.
- **A `phases` tag no PR declares is a load-time-adjacent pre-flight error.** A typo
  would reduce the check to gating nothing, and a check that never runs is worse than a
  missing one, because the series still looks gated. In a file with `phases_from` the gate
  loader refuses it too, in the same words, since the gate then knows the phases of `[[prs]]`
  and would run the other checks for the tag that was meant. A PR that *no blocking check*
  gates is allowed — it integrates unverified, which is a legitimate authoring choice —
  and pre-flight reports it as a non-blocking **advisory**, not a problem.
- **A tag `--phase` would refuse is advised by `convoy validate`.** When at least one check is
  scoped, each PR whose phase the gate does not know gets an advisory of kind `gate`: a phase
  in no check's `phases`, in a file without `phases_from`. The unscoped checks gate the PR in
  a run all the same. A PR that no blocking check gates has its own advisory and is not named
  twice. `validate` alone says this; `convoy run`, its dry run and the `run_start` line do not.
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
run by `convoy validate` and by `convoy run` before any mutation — not `load_series`'s.
Anything that touches
the filesystem — do `[paths]` exist, and does a blocking `independent` check's
asset live **outside the scored workspace and exist**, does a pinned file hold the bytes it
was pinned with — is a **shell** concern (`fs_probe.py`, `pin_probe.py`), fed back into the pure verdict as data. convoy verifies workspace
containment (the asset is outside the scored tree) and existence; it does **not**
verify write permissions. `spec.py` never reads the disk.

## The telemetry — `spawns.jsonl`

An **append-only JSON-lines** file under `[paths].outputs`. One object per line.
This is convoy's economy record and its primary observability surface — designed
so *any* external consumer (a dashboard, a cost report, a blind scorer) can join
on it without convoy knowing about that consumer.

Every line carries `schema_version` and an `event`. v1 defines five events:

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
- **These two events are additive.** `schema_version` stays `1`; a consumer keys on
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
{"schema_version": 1, "event": "run_start", "run_id": "20260703T142210Z-a1", "series_id": "add-comparison-ops", "advisories": []}
{"schema_version": 1, "event": "spawn_complete", "run_id": "20260703T142210Z-a1", "pr_id": "pr-1-lexer", "role": "implementation", "exit_code": 0, "input_tokens": 18422, "output_tokens": 3110, "num_turns": 9, "duration_s": 74.2, "cost_usd": 0.11, "effective_model": "claude-sonnet-5"}
{"schema_version": 1, "event": "spawn_complete", "run_id": "20260703T142210Z-a1", "pr_id": "pr-1-lexer", "role": "fix", "exit_code": 0, "input_tokens": 9004, "output_tokens": 1520, "num_turns": 4, "duration_s": 38.9, "cost_usd": 0.05, "effective_model": "claude-sonnet-5"}
{"schema_version": 1, "event": "run_complete", "run_id": "20260703T142210Z-a1", "outcome": "completed", "integrated": true}
```

A **blocked** two-PR run (`pr-1-lexer` → `pr-2-parser`). The initial gate is red on
a blocking independent check; the bounded fix loop is exhausted and still red, so
`pr-1-lexer` never integrates and its dependent `pr-2-parser` is never processed.
(Fix spawns and intermediate re-gates elided for brevity; the final `gate_complete`
is still `blocking_red`.)

```json
{"schema_version": 1, "event": "run_start", "run_id": "20260703T160102Z-b7", "series_id": "add-comparison-ops", "advisories": []}
{"schema_version": 1, "event": "spawn_complete", "run_id": "20260703T160102Z-b7", "pr_id": "pr-1-lexer", "role": "implementation", "exit_code": 0, "input_tokens": 17330, "output_tokens": 2980, "num_turns": 8, "duration_s": 69.5, "cost_usd": 0.10, "effective_model": "claude-sonnet-5"}
{"schema_version": 1, "event": "gate_complete", "run_id": "20260703T160102Z-b7", "pr_id": "pr-1-lexer", "attempt": 2, "blocking_red": true, "independent_red": true, "checks": [{"name": "suite", "passed": true, "blocking": true, "independent": false, "detail": "12 passed"}, {"name": "type-contract", "passed": false, "blocking": true, "independent": true, "detail": "type_probe: expected Ordering, got object"}]}
{"schema_version": 1, "event": "pr_skipped", "run_id": "20260703T160102Z-b7", "pr_id": "pr-2-parser", "reason": "series halted at pr-1-lexer (blocked) before this PR started"}
{"schema_version": 1, "event": "run_complete", "run_id": "20260703T160102Z-b7", "outcome": "blocked", "integrated": false}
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

## Choosing what a gate runs

`convoy gate` and `convoy_gate` run every check of the file unless the caller narrows it, by
phase tag (`--phase`, `phases`) or by check name (`--check <name>`, repeatable; `checks` over
MCP). The tags it knows are those the checks list and, in a file with `phases_from`, those
`[[prs]]` declares; any other is refused. Named checks run in the order the file declares them, each once, with the isolation
guard and the refusals of any gate. A name no check has, and a name together with a phase tag,
are usage refusals (exit `3`, `error_kind: spec`) before any check runs; so is a selection with
no blocking check. An empty `checks` list names nothing, as an empty `phases` list does.

The full envelope and the brief one carry `partial`: true exactly when the checks were selected
by name, also when the names cover every check. `outcome`, `ok` and the exit code keep their
meaning for the checks that ran. `partial: false` does not say that the whole gate ran: a run
narrowed by phase answers false too, and the full envelope's `phases` and `counts` show it (the
brief one has neither). In plain text `convoy gate` says on stderr that the run was partial and
how many of the file's checks ran. The usage envelope has no `partial`.

## The environment of the checks

A check runs with the host's environment less the launcher variables `VIRTUAL_ENV`,
`VIRTUAL_ENV_PROMPT` and `UV_PROJECT`, then with what the series file sets: the top-level
`[env]` table, for every check, and then the check's own `env` table, the later one winning.
Both loaders merge the two into the check, so `convoy run` and `convoy gate` give a check the
same environment. What the file sets is applied after the removal, so an author's own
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

- **Names** are ASCII letters, digits and `_`, not starting with a digit.
- **Case.** Windows reads names without case and POSIX does not. On Windows a file's `Path`
  replaces the host's `PATH`; on POSIX they are two variables and both are set. Two names of
  one table that differ only in case are refused on every platform, and when a check's table
  repeats an `[env]` name in another case, the file's entry is dropped on every platform.
- **Values** are TOML strings without a NUL character. `${CONVOY_*}` expands in them as it
  does in `run`, with the same refusals: an unset name, and a variable that carries shell
  syntax. It reads the environment convoy was started in, never a name that `[env]` sets.
  `$NAME` and `%NAME%` stay as written, since no shell reads the value when it is set. Any other
  `${...}` is refused.
- **Messages.** A refused table is a `SpecError` that names the key and what is wrong, and
  never the value. It may name the `${CONVOY_*}` variable a value refers to, and quotes no
  other part of the value; a `${...}` that is not one is not quoted, since it may be part of a
  secret.
- **What is recorded.** Each check entry of the envelope, and so each line of `results.jsonl`,
  has `env_names`: the names the file set for that check, sorted by code point, empty when
  none. The values are in no envelope field, record file, message or printed form that convoy
  writes. The one exception is a series file convoy writes from a loaded one, which holds each
  check's merged `env` with its values.
- **Secrets.** Do not keep a secret in the file. What a command prints is outside the promise
  above: a check that prints its own environment puts the values in `detail`, `output_tail`,
  `repair_brief`, the logs of the run folder, the hook log and a run's telemetry.
- **The host's locale.** `environment` reports the host's `LANG`, `LC_ALL` and `LC_CTYPE`,
  each `null` when unset. What the file sets shows in `env_names` alone.
- **Trust.** Over `convoy_gate` and the hook, a discovered file that this machine does not
  trust runs nothing and applies nothing. `convoy gate` runs the spec it discovers, with its
  note, and applies its `env`.
- **The WSL `bash` advisory** speaks from the host's `PATH`, so it is not given when every
  selected check sets its own `PATH`, in any spelling. `environment.bash` stays the host's.
- **What the system can hold.** A value that its encoding cannot write, which takes a POSIX
  locale that is not UTF-8, is refused when the file loads, as a `SpecError` that names the
  variable, so that nothing has run. Linux limits one variable, name and value together, to
  128 KiB, and Windows does not at that size: a longer one loads, and stops the gate when its
  check starts.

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
  one of `CONVOY_ORACLES` is.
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
- **What the red means.** It is about the check and not about the work. A blocking check that is red
  for it blocks the gate like any red. It does not count towards `independent_red`, and
  `repair_brief` lists it for the operator, apart from what the implementer repairs. The operator
  restores the file, or pins it again when the change was meant. The exception is a file the
  implementer changed itself, as it can one inside the workspace: the brief tells it to put that
  file back as it was, and never to edit the pin. Either way the implementer is shown a pinned file's
  path and both digests, which the operator needs and which give no content.
- **In the logs.** The hook's log has `pin_failed` for each check of a gate in which some check has
  pins, and no such key otherwise. A run's telemetry does not carry `pin_failed`; the check's `detail`
  says it there.
- **Before a run.** `convoy validate` reports a pin that fails on a file outside the workspace, with
  kind `pins`: a problem when the check blocks, an advisory when it does not. One on a file inside it
  is judged at gate time alone. The pre-flight of `convoy run`, its dry run included, does not look at
  pins: a run finds a drifted file at its gate.

## The record of a gate — the run folder

A `convoy gate` or `convoy_gate` run that starts its checks writes a folder of its own, outside the
workspace ([ADR-0013](../adr/0013-a-gate-run-leaves-a-folder.md)). `--log-dir DIR` (`log_dir` over
MCP) names it; it is created with its parents, and a relative path resolves against the working
directory of the process. Without it the folder is a new one, `convoy-gate-…`, in the system's
temporary folder or in the one `CONVOY_GATE_LOG_ROOT` names. The CLI prints the path on stderr before
the first check starts; over MCP only the full answer has it, in `log_dir`. Convoy never deletes the
folder. The hook and `convoy run` write none.

| File | What it holds |
|---|---|
| `checks/<NN>-<name>.log` | The whole output of a check whose command ran: a line `stdout:` and that stream, then a line `stderr:` and that stream |
| `results.jsonl` | One line per finished check: `schema_version`, then the fields of the object the envelope's `checks` list holds for it. Each is written before the next check starts |
| `envelope.json` | The full envelope, also when the caller asked for the brief one or for no JSON. It appears whole or not at all, once the gate has ended |

- `NN` is the check's position in the selection, from `01`. The name keeps ASCII letters, digits,
  `.`, `_` and `-`, has every other character replaced by `_`, and is cut at 60 characters.
- All three are UTF-8 with `\n` line endings on every platform. A check's output is decoded as
  UTF-8 with replacement, `\r\n` and `\r` are read as `\n`, and it is otherwise unaltered; a stdout
  that ends inside a line gets a line break before `stderr:`. For a check that timed out, the file
  holds what convoy had read when it stopped waiting.
- `schema_version` is the first field of each line of `results.jsonl`, now `1`. It follows the
  telemetry's rule: a field added later does not change it, and a reader ignores the fields it does
  not know. The entries of the envelope itself do not have it.
- A check that finished without its command running, which a failed pin does, has its line in
  `results.jsonl` and no log file. It still counts in `NN`. "A check whose command did not run"
  below says what its fields mean.
- `results.jsonl` has a line for every finished check, also past the number at which the envelope
  cuts its `checks` list.
- A folder with `results.jsonl` and no `envelope.json` belongs to a gate that is still running, was
  stopped, was ended by an error, or could not write it. Its lines are the checks that finished. The
  last one may be partial when the gate was ended while it was being written: a last line without
  its line break is to be ignored.
- What was written survives the end of the convoy process, however it ends. It is not made to survive
  a loss of power: convoy does not wait for the disk.

In the envelope, `log_dir` is the absolute path of the folder, or `null` for a gate that ran without
one. In a check's entry, `output_path` is the absolute path of its log, or `null`, and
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
| `exit_code` | `null` | There was no command to exit. A timeout has `null` too, with `timed_out` `true` |
| `timed_out` | `false` | No time limit ran out |
| `duration_s` | `null` | No command ran. For one that ran, a timeout included, it is a number: this is the key that tells the two apart |
| `output_tail` | `""` | There was no output to keep. A command that printed nothing has `""` too |
| `output_truncated` | `false` | Nothing was left out, since nothing was printed |
| `output_path` | `null` | No log was written. A command that ran has `null` too in a gate without a folder, or when its log could not be written |
| `detail` | `pin failed: …` | The files, with both digests, for a person to read |

`command`, `env_names` and the keys that describe the check say what would have run. `pin_failed`
`false` alone does not say that a check has pins or that they matched: `false` with a number in
`duration_s` says that every pin the file set for the check matched just before its command. An entry
without the key was written before convoy read pins. The one other reason a command does not run is
unbacked isolation, which `convoy gate` and `convoy_gate` refuse before the first check. An `asset`
removed after that gives an entry with the values above, except that `pin_failed` is `false` and
`detail` begins with `isolation failed`.

A named folder that is the workspace or lies inside it, that is not empty, or that cannot be made is
a usage refusal before any check runs (exit `3`, `error_kind: spec`), and a gate that is refused for
any other reason leaves no folder. The default folder refuses nothing: when it would lie inside the
workspace or cannot be made, the gate runs without a record. Outside the workspace is not outside
the repository: a folder named inside the repository that holds the workspace shows up in its status.

A named folder and `CONVOY_GATE_LOG_ROOT` may begin with `~`, the home folder of the user convoy runs
as, alone or before a separator. When that is not known the folder is one that cannot be made.
Convoy expands nothing else, and `./~` counts as `~`: over MCP, and in `CONVOY_GATE_LOG_ROOT`,
`$NAME`, `%NAME%` and `~name` are taken literally, while on Windows the command-line parser
expands `~name`, `$NAME`, `%NAME%` and wildcards in every argument before convoy sees them.

`CONVOY_GATE_LOG_ROOT`, in the environment convoy is started with, names the folder in which the
default folders are made, so that the records of many runs stand side by side:

- It is created with its parents when absent, and a relative path resolves as one of `--log-dir`
  does. An empty value counts as unset, and it has no say when `--log-dir` names the folder. It turns
  no recording on: the hook and `convoy run` still write none.
- Unset, the default is the system's temporary folder. A record holds the whole output of every
  check and convoy deletes none, so without a choice it belongs there: many systems clean that
  folder, and Windows does not by itself.
- A server that keeps its results sets the variable, to a folder outside every workspace, and cleans
  that folder itself. A gate started without the variable records elsewhere, so whoever reads the
  common folder does not see it.
- It refuses no gate. When the folder it names is the workspace or lies inside it, is a file, or
  cannot be made, the gate runs without a record and the advisory names the variable.

An advisory of kind `record`, which the CLI repeats on stderr, says why a gate ran without a folder, or which
files of the folder are missing or incomplete, because a write failed or because a check removed or
changed a log. Neither changes a verdict or an exit code. A check whose log could not be written has
`output_path` `null`. An `envelope.json` that could not be written is said on stderr alone by the CLI,
and over MCP by a `record` advisory in the answer. The brief envelope has no advisories.

## The tree a gate judged

An envelope says which tree its verdicts belong to, so that they can be read again later. The full
envelope has these fields; the brief one has none of them, and the hook does not look.

| Field | What it says |
|---|---|
| `tree` | The git tree hash of `HEAD` for the whole repository the workspace belongs to; `null` where `head` is |
| `path_in_tree` | The workspace's folder in that repository, with forward slashes; empty for the top one, `null` where `tree` is |
| `clean` | `true` when git reported no change before the first check and none after the last, with `HEAD` still the same commit; `false` when either look showed one, when `HEAD` had moved, and when the workspace is no folder of that tree, as an ignored copy is not; otherwise `null`: when git could not say, as where there is no commit yet, and when at either look a tracked file was marked "assume unchanged" or "skip worktree" (a sparse checkout), since git then does not look at it |
| `left_out` | The checks of the file this run did not select, in file order, each `{name, blocking, phases}`; empty when all were selected, and never cut |
| `environment.platform` | Python's name for the system the gate ran on, `sys.platform`: `linux`, `win32` |
| `definition`, on a check entry and so on each line of `results.jsonl` | A SHA-256, in hexadecimal, over the five things below that the file says of the check |

- **A change** is one to a tracked file, staged or not, or an untracked file that is not ignored,
  anywhere in the repository, submodules included. A setting that hides untracked files, such as
  `status.showUntrackedFiles`, does not apply. **Ignored files are not looked at**, whichever rule
  ignores them, the user's own ignore file included. A record folder inside the repository, or a
  file there that takes the `--json` output, is such an untracked file: put it outside, or where git
  ignores it.
- The looks write nothing, the index included, and a git that fails or takes longer than 30 seconds
  to answer changes no verdict. They, and `head`, are about the repository the workspace lies in,
  also when a git hook that started the gate names another in `GIT_DIR` or a variable like it; where
  only such variables name a repository, all are `null`. The checks still inherit those variables.
  git is told to fetch nothing, so what a partial clone lacks leaves the answer open; a git too old
  to know `--no-lazy-fetch` may fetch it.
- **`definition`** covers `run`, `independent`, `asset`, `pins` and the names the file sets in the
  check's environment, each as the file writes it, before `${CONVOY_*}` expands, and nothing else.
  Two machines that write their paths as such variables therefore give one check one definition. Of
  `pins` it takes each path and digest; their order and the case of a digest change nothing, and an
  empty table is none. A series file convoy writes from a loaded one holds expanded values, so a
  check with a variable in its `run`, `asset` or `pins` has another definition there. The values of
  the environment are not in it, because a digest of a short secret can be guessed.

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

In an envelope that counts, an entry is evidence for the check of the same `name` and `definition`, with
two exceptions. Its command did not run (`duration_s` `null`), as after a failed pin. Or the check did
not block then (`blocking` false), so that its isolation was not enforced. Neither counts, red or not:
it hides no earlier result and none of another platform, it cannot be accepted, and the check's `note`
tells it: how many there were, and how many of them were red and on which platforms. One envelope
present twice under `DIR` counts as two results. That changes no state, unless its list was cut and one
copy lacks the `results.jsonl`: what that copy cut is then a lost result, as follows.

An envelope lists at most 50 checks. It cut its list when `truncated` says so, and also when it lists
fewer than `counts.selected` or has no such number. The lines of a `results.jsonl` beside it are then
read instead, if each has the `schema_version` `1` and they are its own: as many as `counts.selected`,
each entry it lists equal to one of them, no check twice, and the `outcome` one that fits them. With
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
the check or on its own platform.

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
  platform, of those whose command ran and that blocked then, whatever their definition. `reason` says
  why it was not asked about: the file has no check of that name, the check does not block now, or it
  belongs to another phase. `same_definition` names the check the file has now with that `definition`, or
  is `null`; another name there is, as a rule, the new one of a renamed check;
- `left_aside`, each `{path, reason}`;
- `unused_acceptances`, each `{check, tree, definition, platform, reason}`, where `reason` says why it
  changed nothing.

**What it does not notice.** An answer rests on the tree, the folder, the `definition` and the name of
the platform. A verdict can depend on more, and none of this is noticed:

- a changed `[governance] timeout_seconds`, and a changed value of the environment, the file's or the
  host's;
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
- a changed value of a `${CONVOY_*}` variable, since `run` is compared as written.

**Coverage, not authorship.** Any program of the same user can write such a file. Whoever merges runs
the gate on the merged tree, or takes only envelopes a judge wrote where the implementer cannot. The
same holds for the acceptance file: with `--pass-accepted`, whoever can write it can pass a red. And it
holds for the series file, since a check that is not in it is not asked about: whoever merges passes as
`SERIES` a copy the implementer cannot write, or compares `spec_sha256` with the one expected. The hook
writes no envelope, so its verdicts are no evidence here.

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
