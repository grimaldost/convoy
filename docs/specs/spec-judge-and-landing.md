# A trustworthy judge, a landing step and a serial loop

- **Date:** 2026-12-25, amended on 2026-12-26 and 2026-12-27
- **Status:** accepted for construction; not built. Each section becomes one pull request

Paths and line numbers are relative to the repository root at commit `7e002d5`, release 0.21.0. A section says which part of it that
commit already has. The work starts from that release. Before any code this text was reviewed as a whole and again at each amendment, by readers who did not write it.
The checks that judge this work first ran on `b6bd602`, the commit before the last two fixes of that release: the 16 that
judge the repository as it is were green, and the 18 that hold the new behaviour, one for each section, were red because
it is not there yet. They run again before the first pull request, on the release with this text added.
Parallel tasks, several harnesses in one series, a model router and checks made by a model are out of it: they are decided after
one real series has been driven by what this text delivers, and measured.

## Context

convoy has two halves. The gate (`convoy gate`) runs the checks of a series file against a
workspace and returns a verdict; it is the half in use and in development. The runner
(`convoy run`) drives one agent per task; it is frozen by
`docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md`, serial, and its implementation is
tied to one harness.

A real series used the gate as judge for six days, with a supervising session in place of a machine. These cases came from it.

- The *partial green*: a merge entered on a green verdict that had selected 5 of 33 checks; the held-out checks had never
  run on the joined tree.
- Amendments changed contracts after the held-out checks were sealed, and nothing named the checks
  they touched: all seven held-out checks of one program failed on the next base, most of the
  failing lines because the check was behind the spec.
- A failing check keeps only the last 2,000 characters of its output
  (`src/convoy/interface/gate_runner.py:33`), so two reds could not be read from their verdict.
- One time limit serves every check; two honest runs were killed by it under load.
- A verdict names a commit, not the content of the tree, so equal trees carried verdicts by hand.
- Checks that read the branch name or the base were red on a detached head and on joint branches.

Decisions of the maintainer on 2026-12-25 that bind this text: build the judge and the landing step with a minimal loop first, measure, and
decide the rest later; the loop is a new small package under a new ADR; a check made by a model may observe or park, never block; a held-out
red returns the test author's hint to the implementer; nothing lands on a main
branch without a person but in the repositories a policy file lists; convoy runs on any operating system, Linux servers included; and no rule is hard-wired: every rule is a setting with a documented default.

Two events of that series fit no rule on when to stop: the partial green, and a product change that drifted from the specification with no
amendment written. §15 estimates what its rules would have cost in stops.

Part of this was built before the series: the table says what each merged row leaves to a section.

| Backlog row | Merged as | Section | What it leaves to this spec |
|---|---|---|---|
| CONV-B82, a timed-out check always ends | the kill is bounded, and the text of the result says when a process survived it | §4 | the job object, the control group, and a field that names the mechanism |
| CONV-B83, a folder per gate run with whole outputs and `results.jsonl` (ADR-0013) | the unit of record of §5, each line with a `schema_version` | §5 | a store as the default place, the hook's record, the account file and pruning; the key of §6 |
| CONV-B84, an advisory for an unknown key or table | for `[[checks]]` and top-level tables | §1 | the stamp, the refusals, `[extra]`, and the advisory inside `[governance]`, `[series]` and `[[prs]]` |
| CONV-B85 and CONV-B95, `phases_from`, `--check <name>`, `partial`, each phase judged by itself | another axis than the judging point | §3, §5 | the judging point, the tasks and `reads` |
| CONV-B86, `[env]` and `env` tables, their names and the locale in the envelope | the names of the declared variables | §6 | the key itself |
| CONV-B87, a `pins` table per check (ADR-0014) | the pin, its path rules, and a red apart in the repair brief, addressed to the operator | §8, §2 | the command, the record, `seal_normalise_eol`, the advisory for a held-out check with no pins, the live look by `verify`; the class and the role |
| CONV-B88, the guide on proving a held-out check | prose | §10 | the mechanism |
| CONV-B89 and CONV-B98, the runner's wait after a timeout, and its kill that cannot start | both end, each with a note in ADR-0011 that excepts it | §12 | §12 cites the first note |
| CONV-B90, `convoy verify` (ADR-0015) | answers for the tree of a commit from envelopes; the latest result of each platform decides; a file given by the caller accepts a red, with exit code 5 | §7 | the key, the workspace as it is, the scope, the acceptance record in the store and another rule for two results |
| CONV-B91 and CONV-B97, a slot and a limit per check (ADR-0016) | one slot per account, in arrival order, with the wait recorded; `timeout_seconds` on a check | §4 | the machine-wide folder, `hook_waits_for_slot`, `silence_seconds`, and a hook that ends `busy` when its wait ends |

The build order below is therefore already broken, and §1 says how.

## Goal

A series of PR-sized tasks goes from a specification the owner approved to a series branch that is
ready to enter the main branch, with no human reading the code, one task at a time, where a program
decides each step, a verdict holds for the exact content of a tree, a red says who must act, and
the party being judged cannot change what judges it without that change being seen. How often the
owner is asked during a series is set by two settings (§15), with their estimated cost stated.

## Gate commands

For work in the convoy repository: `uv lock --check`, `uv run ruff check src tests`,
`uv run ruff format --check src tests`, `uv run ty check src`, `uv run pytest`.

## Non-goals

- Writing or judging the specification (a planning tool does that).
- Choosing a model: in both series the harness, model and effort are pinned in the series file.
- Running tasks in parallel, a scheduler with resource classes, a table of several harnesses, a
  model router, LLM checks and the judge-family rule. They are the later series.
- Creating an operating-system account, a GitHub account or a branch rule. convoy records and
  checks which barrier is in place; the operator sets it up.
- Held-out files that exist only in hosted CI. `hosted-ci` is a reserved `barrier` name that §11
  refuses.
- Detecting a product change that drifts from the specification when no amendment is written and
  no check covers it. That is what a spec-conformance LLM check is for, in a later series.
- Running the base's version of the in-tree tests against a task's tree. §16 reports a changed
  test; it does not run the old one.
- A register of work across series and programs, or a status page. convoy writes its own
  versioned records (§5, §14) for such a tool to read.
- Release, tag or publication (the owner's acts).
- Running the loop with the implementer as another operating-system user. In series B the loop
  runs only under barrier `seal` and refuses `separate-user` (§18); a later series does that.
- A security boundary against a hostile agent running as the same OS user. With the default barrier
  the seal gives tamper evidence only: the implementer is the account that judges, and it can write
  that account's verdict store.

## Invariants touched

- The deterministic gate is the sole merge arbiter (ADR-0002). Kept, and `blocking_red` keeps its
  meaning: any blocking check that is not green (§2).
- The runner is frozen (ADR-0011). Kept for series A, which changes one import line of the frozen
  driver (§2) and nothing else in it. Series A still changes what `convoy run` sees through the
  modules both share: the refusal of unknown keys (§1), the refusal of a `run` that names one of the three variables of §3 without `reads`, the class field and the wording of the
  repair brief (§2), how a check is killed and the limit on its silence (§4), and `requires` (§2), which every
  caller honours. The limit per check, a kill that always ends and the pins reached `convoy run` with the merged
  construction, before this series starts, and recording them is not an act of this series.
  `convoy run` repeats nothing: the caller passes the number of repeats, the gate service passes
  the setting, and `convoy run` passes none (§2). It ignores `judged_at` and runs every check its
  phases select, since it judges a task on top of the joined state (§3). Its pre-flight refuses a
  series file whose checks declare `reads` (§3), `covers` (§9) or `new_behaviour` (§10), and names
  `convoy gate` as the caller that honours them; it also refuses a file that sets `feedback =
  "hint"` or `barrier = "separate-user"` (§11). No file that exists today
  declares them, so no existing run changes. What it writes as `independent_red` in
  `gate_complete` narrows to `product` reds, with the telemetry `schema_version` raised (§2). Those
  refusals, that shift and what the shared modules bring fit none of ADR-0011's exceptions (four, and at
  `7e002d5` two more in notes, for the wait of an agent spawn and for its kill that cannot start), so
  the pull request of §1 adds
  one more to that record (§2), whose wording the owner accepted on 2026-12-27. The frozen runner's own
  gates take no slot (§4), take no tree id (§6) and write no store (§5). One limit is stated and not fixed: `convoy run` still spends up to
  `max_fix_attempts` fix spawns on a blocking red of any class, and never merges on one (§2).
  Series B adds a new package beside the frozen runner and needs the ADR of §12 before any of its
  code. That ADR also amends the closing clause of ADR-0011
  (`docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md:166-169`), which stays in force
  for the frozen runner until that runner is retired.
- A run is reproducible from its own file (ADR-0010) and governance is static (ADR-0007, which
  superseded ADR-0005). Kept: no command is consulted at run time for a model.
- Telemetry is append-only and versioned (ADR-0003). Kept, and extended: every record file this
  spec adds (§5, §7, §8, §10, §14) is append-only JSON Lines and is listed in
  `docs/design/02-formats.md`. Its lines carry `schema_version` and, where a run wrote them, its
  id; a line written by a command carries the time and the account.
- Four records of the merged construction, each amended by the pull request that changes what it decides:
  ADR-0013 (the default place is temporary, the hook leaves no folder, convoy deletes none, and a folder named by the caller is always written) by §5;
  ADR-0014 (a failed pin is the operator's, and the implementer may put back a file it changed) by §2,
  which gives it to the check author and keeps that exception; ADR-0015 (the latest result of each
  platform decides, read from envelopes) by §7, which keeps that a red of another platform counts, and what its digest covers by §6; ADR-0016 (the
  machine file belongs to one user, a hook whose wait ends runs without a slot, and a run that timed
  out is not repeated) by §4 and, for the repeat, by §2.
- The position of the thin governed layer is deferred (ADR-0009). That ADR asks a reading only of
  a successor that adopts or rejects its position; the ADR of §12 does neither, and says so.
- "Convoy writes nothing" in the gate's documentation and tool descriptions. Changed by the merged
  construction (ADR-0013: the gate writes a folder per run) and extended by §5 and §7: the standalone
  gate writes a verdict store.
- The gate's modules never load the loop package or the frozen driver. New as a test: today
  `tests/test_architecture.py` checks only that `core/` does not import `convoy.interface`, and
  the gate service imports its exit codes from the frozen driver
  (`src/convoy/interface/gate_service.py:69`), which §2 moves.
- The exit code of a harness never counts as proof. Kept.

Three rules are invariants and not settings, and the maintainer accepted them as such
(Open questions): a
verdict is a program's and never a model's; a blocking check with no valid result is not green; a
result counts only for the content it was computed on.

## Enforcement status

| Invariant | Status | Gate/mechanism |
|---|---|---|
| verdict-holds-for-one-tree | absent | planned: result key (§6), `verify` by that key (§7); at `7e002d5` `verify` answers for the tree of a commit |
| no-verdict-is-not-green | review-only | planned: `verify` lists never-run checks (§7; at `7e002d5` it does for the tree of a commit); landing requires it (§13) |
| judge-out-of-reach | absent | planned: seal (§8; its `pins` are built at `7e002d5`), barrier record (§11), contract (§15), protected paths (§16) |
| a-red-names-who-acts | absent | planned: outcome classes (§2); at `7e002d5` a failed pin alone is told apart |
| gate-does-not-import-loop | planned | a test that imports the gate service in a fresh interpreter and reads the loaded modules (§2, §13) |
| runs-on-any-os | review-only | planned: a CI leg per operating system (§1) and an OS adapter tested on each (§4) |
| every-rule-is-a-setting | review-only | planned: the three lists below, compared both ways with what each loader accepts (§1) |
| records-are-versioned | absent | planned: a test that every record line carries `schema_version` and every record file is in the formats document (§5, §7, §8, §10, §14) |

## Concept → module map

| Concept introduced/changed | Module / file it lives in |
|---|---|
| Schema stamp, unknown-key refusal, key lists | `src/convoy/core/spec.py` |
| Outcome classes, repair brief wording, the wording of the hook | `src/convoy/core/gate.py`, `src/convoy/interface/gate_service.py`, `src/convoy/interface/hook.py` |
| Exit codes | `src/convoy/core/exit_codes.py` (to be created) |
| Judging point, which checks a task has, the values given to a `reads` check | `src/convoy/core/spec.py`, `src/convoy/core/gate.py`, `src/convoy/interface/gate_service.py`, `src/convoy/interface/gate_runner.py`, `src/convoy/interface/cli.py`, `src/convoy/interface/mcp/server.py` |
| Per-check limits, repeats, lookup of `requires` | `src/convoy/interface/gate_runner.py`, `src/convoy/core/spec.py`, `src/convoy/interface/gate_service.py` |
| Slot and its settings, as merged | `src/convoy/interface/gate_slot.py`, `src/convoy/interface/file_lock.py` |
| Machine-wide folder and file | `src/convoy/interface/machine.py` (to be created) |
| Process-tree control per operating system | `src/convoy/interface/proc.py` |
| Run folder, as merged | `src/convoy/interface/gate_record.py` |
| Verdict store, kept output, account file | `src/convoy/interface/verdict_store.py` (to be created), `src/convoy/interface/gate_service.py`, `src/convoy/interface/gate_runner.py`, `src/convoy/interface/hook.py`, `src/convoy/interface/cli.py` |
| Result key | `src/convoy/core/verdict.py` (to be created) |
| `verify`, acceptance record | `src/convoy/core/coverage.py` and `src/convoy/interface/verify_service.py`, `src/convoy/interface/gate_service.py`, `src/convoy/interface/cli.py` |
| Pins, as merged | `src/convoy/interface/pin_probe.py` |
| The seal command and the seal record | `src/convoy/interface/seal.py` (to be created) |
| Requirement link, stale checks | `src/convoy/core/requirements.py` (to be created) |
| Proof of red, proof record | `src/convoy/interface/proof.py` (to be created) |
| Feedback surfaces, barrier record | `src/convoy/core/gate.py`, `src/convoy/interface/gate_service.py`, `src/convoy/interface/hook.py` |
| `convoy land`, the closing run | `src/convoy/loop/landing.py` (to be created), `src/convoy/interface/cli.py` |
| Series records, waiting items, answers, the writers of the additions record, notice | `src/convoy/loop/records.py` (to be created), `src/convoy/interface/cli.py` |
| Series contract, roles, amendments, the reader that says which additions count | `src/convoy/core/contract.py` (to be created), `src/convoy/core/spec.py` |
| Policy file and its loader (§15) | `src/convoy/core/policy.py` (to be created) |
| Protected paths and the other landing rules (§16) | `src/convoy/core/policy.py` (to be created), `src/convoy/loop/landing.py` (to be created) |
| What a harness returns, the tables `[harness]` and `[loop]` | `src/convoy/loop/harness.py` (to be created), `src/convoy/core/spec.py` |
| Serial loop | `src/convoy/loop/serial.py` (to be created), `src/convoy/core/spec.py`, `src/convoy/interface/cli.py` |
## Settings

Every rule of this spec that is a choice, with its default and the reason for it. Four files hold
them. "Series" is the series file, and "`[gate]`" and "`[loop]`" are two new tables in it. "Machine"
is `machine.toml`, one per machine, outside any repository, or the account's own where the machine has
none (§4). "Account" is `config.toml` in
convoy's home folder, one per operating-system account (§5). "Policy" is the policy file of the
contract (§15). The three invariants above are the only rules without a row. Two more lists
follow the table: the declarations, keys that state a fact about one check and choose no rule,
and the structural keys, which say where something is and choose no rule either.

| Rule | Setting, where | Values | Default | Reason for the default |
|---|---|---|---|---|
| Where a check runs | `judged_at`, check, series | `attempt`, `integration`, `both` | `both` | a check nobody placed runs everywhere |
| A task that no blocking check gates | `ungated`, task, series | true, false | false | a landing with nothing judged is the 5-of-33 case |
| Time limit of a check | `timeout_seconds`, check or `[governance]`, series | seconds, a whole number from 1 to 2592000 (30 days) | the `[governance]` value | today's behaviour |
| Silence limit of a check | `silence_seconds`, check, series | seconds or absent | absent | buffered suites are silent honestly |
| Exit codes that mean the command could not run | `environment_exit_codes`, check, series | list | empty | under a shell a missing command and a deleted script of the product exit alike; `requires` carries the class instead |
| Repeats after a kill | `repeat_after_kill`, `[gate]`, series | 0 to 3 | 1 | two honest runs were killed under load |
| Repeats of a product red | `reruns`, check, series | 0 to 3 | 0 | a red is a red unless the author says the check is unsteady |
| Gates at once on the machine | `slots` in `[gate]`, machine; the variable `CONVOY_GATE_SLOTS` wins over it | 0 or more; 0 is no limit | 1 | three gates at once produced the reds under load |
| How long a gate waits for a slot (merged with CONV-B91) | `wait_seconds` in `[gate]`, machine; the variable `CONVOY_GATE_WAIT_SECONDS` wins over it | seconds, 0 for no wait, or absent | absent, no limit | a wait is not a verdict: when it ends the gate runs without a slot and says so; a hook ends `busy` (§4) |
| Hook gates wait for the slot | `hook_waits_for_slot`, machine | true, false | true | a hook gate loads the machine like any other; the wait draws on the hook's one deadline (§4). With false the hook takes no slot, and its verdict says so |
| Whether a gate records its run | `record`, account | true, false | true | `verify` reads nothing else; with false `convoy land` ends `refused` (§13) |
| Store location | `store`, account | a folder | `store/` under convoy's home folder | outside every judged tree, in the folder convoy already keeps per account |
| Store retention | `store_keep_days`, account | days or `forever` | 90 | whole outputs grow; only `convoy store prune` deletes |
| Untracked files in the tree id | `untracked`, `[gate]`, series | `include`, `refuse` | `include` | a gate usually judges uncommitted work |
| Untracked files that never enter the tree id | `leftovers`, `[gate]`, series | globs; a list given replaces the default | the list of §6 | tools write caches and coverage files that a project may not ignore, and such a file is not what a gate judges |
| Seal hashing | `seal_normalise_eol`, check, series | true, false | false | raw bytes catch a one-byte edit |
| `covers` when the fingerprint file is missing or cannot be read (§9) | `missing_fingerprints`, `[gate]`, series | `advisory`, `usage` | `advisory` | no planning tool emits the file yet; `usage` is for a series that relies on stale detection |
| A proof that is only a missing module | `import_only_proof`, `[gate]`, series | `unproven`, `advisory` | `unproven` | a test with no assertion meets such a proof |
| What a held-out red returns | `feedback`, check or `[gate]`, series | `hint`, `full` | `full` in the gate and hook; `hint` when the loop drives | `hint` is measured in the first series the loop drives before it changes the gate's default |
| Barrier | `barrier`, `[gate]`, series | `seal`, `separate-user` | `seal` | works on any installation; the loop of series B runs only under `seal` (§18) |
| The implementer's account | `implementer_account`, `[gate]`, series | an account name | the current account | needed only under `separate-user` |
| Which files are in-tree tests | `tests`, policy | globs | the list of §16 | editable, shipped as an example |
| Changed or deleted in-tree tests | `base_tests`, policy | `report`, `park`, `off` | `report` | the in-tree suite is a blocking judge |
| Protected paths | `protected`, policy | globs and file-and-key pairs | the list of §16 | editable, shipped as an example; a touched path always waits for the owner; an empty list turns the rule off |
| What an amendment that changes a requirement does | `amendments`, policy | `park`, `notify`, `proceed` | `park` | a change of requirement is a decision; the cost is estimated in §15 |
| What a change to a check in force, or its removal, does, except a new seal of a check that is `stale` | `check_changes`, policy | `park`, `notify` | `park` | the same reason; the cost is estimated in §15 |
| Whether a task with an accepted red lands, its check then staying accepted for that series (§16) | `land_accepted`, policy | true, false | false | an accepted red is still red |
| When new waiting items reach the owner | `notice`, policy | `each`, `daily` | `daily` | one message, not fifty |
| How a notice is delivered | `notice_command`, account | a command template or absent | absent | convoy names no channel; with none, the notice is the record and `convoy waiting` |
| Where a series keeps its records | `series_state`, account | a folder; under `separate-user` the accounts of the owner, the check author and the operator set the same one (§14) | `series/` under convoy's home folder | outside every clone the implementer works in |
| What follows a green closing run, before the series closes | `landing`, policy, a `[landing]` table from remote URL to value | `local`, `pr`, `auto-merge` | `local`, also for a repository not listed | needs no push credential |
| `pr` and `auto-merge` under barrier `seal` | `allow_push_under_seal`, policy | true, false | false | the agent could reach the credential |
| Attempts per task | `attempts`, `[loop]`, series | 1 or more | 3 | a starting value, unmeasured |
| "Cannot be done as specified" per task | `cannot_claims`, `[loop]`, series | 0 or more | 2 | a starting value, unmeasured |
| Wait on a usage limit | `usage_wait_hours`, `[loop]`, series | hours | 5 | one subscription window |
| Re-joins and conflicts per task | `rejoins`, `[loop]`, series | 0 or more | 3 | a starting value, unmeasured |
| Interrupted attempts per task | `interruptions`, `[loop]`, series | 0 or more | 3 | a starting value, unmeasured |
| Time limit of one harness session | `session_seconds`, `[loop]`, series | seconds | 7200 | a starting value, unmeasured |
| Silence limit of one harness session | `session_silence_seconds`, `[loop]`, series | seconds or absent | 1800 | a starting value, unmeasured |
| Series time cap | `series_hours`, `[loop]`, series | hours of running time | 24 | a starting value, unmeasured |
| Series spend cap | `spend_cap`, `[loop]`, series, per currency | amount | 0 | no billed spend without a stated amount: a start with `cost_reporting = "billed"` and 0 is refused (§18) |
| A harness that reports no cost | `unmetered_harness`, `[loop]`, series | `refuse`, `time-only` | `time-only` | such a harness is still bounded by `series_hours` |

Declarations: keys of a check in the series file that state a fact about it. Each is optional, and
absent means the check declares nothing of the kind. The keys a check has at `7e002d5` (`phases_from`, `env`, `independent`,
`asset`, `repair_hint`, `phases`) keep their meaning.

| Declaration | Section | What it states |
|---|---|---|
| `reads` | §3 | that the check reads the base, the history or the branch name |
| `requires` | §2 | the commands the check needs on the path |
| `platform_neutral` | §6 | that a result computed on one operating system, or under one line-ending configuration, holds on another |
| `pins` | §8 | the digest of each held-out file the check executes |
| `covers` | §9 | the requirement ids the check judges, with their fingerprints at sealing |
| `new_behaviour`, `red_when`, `good_ref`, `stub_ref` | §10 | that the check judges behaviour the task creates, what its expected failure looks like with its `kind` (`behaviour` or `import-only`, which is also what no `kind` means), a commit on which it passes, and a commit on which the module exists without the behaviour |

Structural keys: keys of the series file that say where something is or who someone is. A file
that lacks a required one is refused by the command that needs it, and the refusal names the key.

| Key | Section | Required | What it is |
|---|---|---|---|
| `convoy_schema`, top level | §1 | by any file that uses a key of this spec | the schema stamp, an integer |
| `[extra]` | §1 | no | a reserved table convoy never reads |
| `[gate]` | §2 | no | the table of the gate-wide settings above |
| `[requirements] fingerprints` | §9 | no; without it `missing_fingerprints` applies | the path of the fingerprint file, relative to the series file |
| `[roles] owner`, `[roles] check_author` | §15 | to start the loop | the accounts of the two roles of the contract; a command given a series file with this table is under a contract |
| `[policy] file` | §15 | no; without it the shipped defaults apply | the path of the policy file, relative to the series file; a named file that is missing is a refusal |
| `[in_force] series_file`, `policy_file` | §15 | never in a file a person writes | written only by convoy, in the series file in force it puts in the run folder: the paths the series file and the policy file have in the tree |
| `[harness] command`, `model`, `effort`, `cost_reporting` | §17 | to start the loop | how the harness is launched, and what the cost it reports is |
| `[loop]` | §17, §18 | no | the table of the loop's settings above; §17 adds `session_seconds`, `session_silence_seconds`, `spend_cap` and `unmetered_harness`, §18 the others |
| `[paths] prompts` | §18 | to start the loop | the folder that holds each task's `prompt`; the key exists today, and for the loop it is relative to the series file and read at the contract's commit, and an absolute path refuses the start |

## Numbered sections

Series A is §1 to §11 (the judge; fits ADR-0011). Series B is §12 to §18 (landing and the serial
loop; starts with a new ADR). Sections are in build order, and each acceptance criterion uses only
its own section and earlier ones; §1 says where the merged construction has already broken that order.

### §1 Schema stamp and refusal of unknown keys
Changes `src/convoy/core/spec.py`, and adds to ADR-0011 the exception paragraph that §2 describes,
since this is the first pull request that changes what `convoy run` does. The series file gains a schema stamp: `convoy_schema`, a
top-level integer. It is not `[series].version`, which is the series' own version, is already
required by the loader, and keeps its meaning. In a file that carries the stamp, every table the
gate loader reads refuses an unknown key, `[[checks]]` and `[governance]` included (today only
the run loader refuses in `[governance]`, `src/convoy/core/spec.py:56-67`), and an unknown
top-level table is refused, except the reserved table `[extra]`, which convoy never reads and
where another tool keeps what it needs in the file. The names inside `[env]`, a check's `env` and its
`pins` are the author's, and none of them is unknown. A refusal names the key and the nearest known
one. A file whose stamp is newer than the engine is refused with the versions named. A file with
no stamp loads as it does today, with an advisory naming each unknown key or table, and a key that
ships with or after the stamp is refused there with the instruction to add the stamp: an old file
keeps working and a new key is never dropped in silence. One unknown table is refused with no stamp too: a
top-level `check`, written `[[check]]` or `[check]`. It is `[[checks]]` misspelt, and the checks in it would not
run while the gate is green. The reason names `[[checks]]`. It is refused by `convoy gate`, its tool and its hook,
`convoy verify`, `convoy validate` (for a full series too) and every later command that reads a gate file.
`convoy run`, which has a loader of its own, neither refuses nor tells it in a file with no stamp. The dump of a spec keeps every field it
reads, the stamp included. The other three settings files (machine, account and policy) carry the
stamp from their first release. The account and policy files always refuse an unknown key the same
way. Nothing written in the machine file refuses a gate, since one typing error there would stop every
gate of the machine: an unknown key or a wrong value in it is an advisory that names the file and
the key, and the default applies.

The Settings table, the declarations and the structural keys ship in the documentation, and each
section adds its own rows when it ships; this section ships the rows of the keys that exist at its
release. A test compares documentation and loader both ways, over key, values and default: it
fails for a key a loader accepts that the documentation lacks, and for a documented key no loader
accepts. It covers the series file here; each other settings file joins it in the section that
creates the file (§4, §5, §15).

Order: this section was meant to ship before any new key. A key that shipped before it, with the merged
construction, counts as known to an unstamped file from its own release, and this section's release
notes list such keys; from this release on no key ships before its refusal exists. At `7e002d5` they
are the top-level table `[env]` and, on a check, `phases_from`, `env`, `pins` and its own limit. The
advisory for `[[checks]]` keys and top-level tables is there too (CONV-B84), so what remains here is
the stamp, the refusals, the advisory for keys inside `[governance]`, `[series]` and `[[prs]]`,
the table `[extra]` and the test.

The suite runs on Linux and on Windows in CI (`.github/workflows/ci.yml:19`), and in this series "Linux" means
that hosted run.
**Acceptance criterion:** a stamped gate file with a misspelt `[governance]` key, an unknown
`[[checks]]` key or an unknown top-level table is refused with the name and the nearest known key,
and one with an `[extra]` table loads; an unstamped file with the same three defects loads with
three advisories and the verdict it had before; a gate file with a top-level `check` table is refused, stamped or not, with `[[checks]]` named; a key registered as shipping with the stamp is
refused in an unstamped file with the instruction to add it; a file with a newer stamp is refused;
the two-way test fails when the series loader accepts an undocumented key and when a documented
series key is accepted by no loader; CI runs the suite on Linux and on Windows. Blast radius, to be
listed in the release notes: none for a file without the stamp, except one that holds a top-level `check` table (a hook whose file holds one judges nothing until the file is corrected and trusted again), and one that already uses a
name this spec adds (`[gate]`, `[policy]`, `[roles]`, `[harness]`, `[loop]`, `[requirements]`, or
a check key such as `covers`) for something of its own, which is refused from the
release of the section that adds the name; a file that adds the stamp moves
tables of its own under `[extra]`.

### §2 Outcome classes, and where the exit codes live
Changes `src/convoy/core/gate.py`, `src/convoy/core/spec.py`,
`src/convoy/interface/gate_runner.py`, `src/convoy/interface/gate_service.py`,
`src/convoy/interface/hook.py`, `src/convoy/interface/cli.py`,
`src/convoy/interface/verify_service.py` and `src/convoy/core/telemetry.py`; creates
`src/convoy/core/exit_codes.py`. `blocking_red` keeps its meaning: any blocking check that is not
green (`src/convoy/core/gate.py:127-129`), so a red of any class gives the verdict `blocked`. Every
such result also carries one class, assigned by rule, which decides who acts and nothing else.

| Class | Assigned when | Who acts | In the repair brief | Loop (§18) |
|---|---|---|---|---|
| `product` | the command ran to its own exit and failed | implementer | listed to repair | starts a repair attempt |
| `seal` | a pinned file is missing, unreadable or differs from its pin (§8) | check author | listed apart, not to be repaired | parks the task |
| `stale` | a requirement the check covers changed since sealing (§9) | check author | same | parks the task |
| `unproven` | a check of new behaviour has no valid proof (§10) | check author | same | parks the task |
| `tree-changed` | the judged tree changed while the check ran (§6) | check author | same | parks the task |
| `environment` | the shell could not be started; a command the check `requires` is not on the path; or the exit code is in `environment_exit_codes` | operator | same | parks the series |
| `cap`, `silent` | the check was killed by its time limit or by its silence limit (§4) | operator | same | parks the task |

A result is *completed* when the command ran to its own exit and was judged by it: it is green or
`product`. A result of any other class is not completed. "Who acts" names a role of §15; outside
a contract every role is the person who runs the gate.

A usage refusal is not a class, and an isolation failure of a held-out check stays what it is
today: in the gate service a usage refusal before any check runs, exit 3
(`src/convoy/interface/gate_service.py:1009-1015`), and in `convoy run` a failing result, which
carries no class (`src/convoy/interface/gate_runner.py:145-152`) and which the brief lists under the second
heading below, for the operator.

One gate may hold several classes, and the verdict lists each check's own. `repair_brief` lists
the `product` reds as it does today and, apart from them, the reds of every other class under a
second heading, which names the role of each class and says that these reds are not to be repaired
and that the implementer edits neither the check nor its files. At `7e002d5` a
list apart exists for a pin failure alone, addressed to the operator (CONV-B87); this section gives
one to every class but `product`, and addresses it to the role of the class. One thing ADR-0014 allows
stays: a pinned file that lies in the workspace is put back by the implementer that changed it. For such a
file the heading names the path and says so, and says that the pin itself is never the implementer's to edit. `independent_red` counts only `product` reds. Both legs of the hook, the judge at the
subagent's stop and the messenger to the orchestrator (`src/convoy/interface/hook.py:5`,
`src/convoy/interface/hook.py:15`, `src/convoy/interface/hook.py:760-843`), ask for a fix only when some red is `product`; otherwise
each names the red, its class and the role that acts, as the hook's refusal addressed to the
operator does today (`_refuse_for_operator`, `src/convoy/interface/hook.py:1038`): the judge exits
with the feedback code once; at the subagent's next stop the gate runs again, as it does today
(`src/convoy/interface/hook.py:696`), and when its blocking reds are again all of other classes
the judge lets the stop go, recorded as unjudged; the
messenger exits with the feedback code so the orchestrator hears it.
The loop repairs only when every blocking
red of the gate is `product`; otherwise it takes the step of the other class, a class that parks
the series before one that parks the task.

The frozen runner is not changed, and that is a stated limit: `convoy run` spawns a fix on any
blocking red, up to `max_fix_attempts` (`src/convoy/interface/drivers/headless.py:471-485`), so it
may spend those attempts on a red the brief tells the agent not to repair. It never merges on a
blocked verdict (`src/convoy/interface/drivers/headless.py:547`).

A check killed by a limit is repeated by the gate itself, up to `repeat_after_kill` times, in the
slot the gate already holds (§4). A check that states `reruns` is repeated the same way after a
`product` red, up to `reruns` times, and one green among its runs makes the check green for that
gate; every run is listed in the envelope and stored (§5). The caller passes the number of repeats
of either kind to the gate runner: the gate service passes the settings, and `convoy run` passes
none, so it repeats nothing. A repeat of either kind starts only when the check's time limit fits
in what is left of the caller's deadline, if it has one (§4); otherwise the result says "not
repeated: no time left". The result of a check is that of its last run, so `cap` or `silent` means
a kill after the last repeat. There is no `load` class: nothing measures load, and the recorded
wait (§4) with `cap` answers the two killed runs. A check that is itself wrong has no class a
program can assign; it enters through the implementer's "cannot be done as specified" claim (§18).

A check's command runs through the platform's shell (`src/convoy/interface/proc.py:287`), so a
command that does not exist is not a failure to start: measured on Windows on 2026-12-25, it
exits 127 under `sh` and 1 under `cmd.exe`, the
code of an ordinary failure, and a script of the product that a task deleted exits the same way.
So by default no exit code means `environment`, and a check lists in `requires` the commands it
needs: before the run the gate looks each one up, on any shell, in the environment the check will
run with, and a missing one is `environment` with no run. Every caller honours `requires`,
`convoy run` included. `convoy validate` gives an advisory for a check that names no `requires`.

The class is written to the envelope, the brief envelope, the stored result (§5) and the hook log
record. It is not added to the telemetry line `gate_complete`, which the frozen driver writes and
ADR-0011 closes to new fields. The value that line carries as `independent_red`
(`src/convoy/interface/drivers/headless.py:173-174`) narrows with this section, since it now counts
only `product` reds. That is a semantic shift of an existing field, so the telemetry
`schema_version` is raised and the formats document says so
(`docs/design/02-formats.md:1049-1053`); one constant stamps every telemetry line
(`src/convoy/core/telemetry.py:16`), so every line carries the new number.

Series A changes what `convoy run` does in two ways, and ADR-0011 excepts neither
(`docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md:104-114`). In the runner's own path
there are three things: that shift, the pre-flight refusal §3 builds, and the keys §9, §10 and §11
add to it. Through the gate modules the runner shares there is the list in Invariants touched:
the refusal of unknown keys and that of §3 on the three variables, the class and the wording of the brief, how a check is killed and its
silence limit, and `requires`. The limit per check, a kill that always ends, `pins` and an
`independent_red` that leaves out failed pins reached `convoy run` with the merged construction, so the
paragraph does not cover them. The first of the list lands with §1, so the pull request
of §1 adds one exception paragraph to ADR-0011 that names both lists, and the owner accepted its
wording on 2026-12-27 (the third open question). The rest of what `convoy run` does not honour is stated
and not built: it takes no tree id (§6), so none of its results is `tree-changed`, and it honours
no `[gate]` setting. Two of those settings would weaken what the file promises if they were lost
in silence, `feedback = "hint"` and `barrier = "separate-user"`, and §11 adds them to the
pre-flight refusal; the others (slot, store, `untracked`) only describe the gate service.

The exit-code constants move from the frozen driver to `core/exit_codes.py`. The frozen driver
imports them from there, which is its only change, and `railform.toml` adds the new module to its
contract surfaces, where the driver is listed today. The code 5 of `convoy verify` (§7) exists at `7e002d5` in
`src/convoy/interface/verify_service.py`, which imports from the driver too, and moves with the
five in use (0 to 4, `docs/design/02-formats.md:459-465`), and the formats document lists it. In
series B `convoy land` (§13) adds one more, 6, for a result that waits for an answer; the formats
document lists the codes of each command.
**Acceptance criterion:** a one-check series whose check sleeps past its limit is not merged by
`convoy run` and exits non-zero; a gate with one `product` red and one `environment` red lists
the first to repair and the second apart, and `independent_red` is false when the only red of a
held-out check is not `product`; a hook gate whose only red is `environment` asks for no fix on
either leg, and each names the class and the role that acts: the judge exits with the feedback
code at the first stop, runs the gate again at the second and lets it through when no red is
`product`, and the messenger exits with the feedback
code; on both operating systems a check that
`requires` a command absent from the path is `environment` and does not run, a check whose command
exits 1 is `product`, and a check that calls a script the tree no longer holds is `product`; a
check with `reruns = 2` that fails once and then passes is green, with both runs listed in the
envelope; with a caller's deadline that leaves less than a second run, a killed check is recorded
as not repeated; importing the gate service in a fresh interpreter does not load the frozen
driver.

### §3 The judging point, and which checks a task has
Changes `src/convoy/core/spec.py`, `src/convoy/core/gate.py`,
`src/convoy/interface/gate_service.py`, `src/convoy/interface/cli.py`,
`src/convoy/interface/gate_runner.py`, `src/convoy/interface/hook.py`,
`src/convoy/interface/mcp/server.py` and `src/convoy/interface/run_service.py`. A check states
`judged_at`: on a task's own tree (`attempt`), on the tree that results from joining the task to
the current base (`integration`), or `both`, the default. An unknown value is refused. The
standalone gate and the hook judge at `attempt`; `convoy gate --at integration` and the landing
step (§13) judge at `integration`. `convoy run` ignores `judged_at` and runs every check its
phases select, since it judges a task on top of the joined state.

Which checks a task has is decided as it is today: a check with no `phases` gates every task, and
a check with `phases` gates the tasks whose `phase` is among them
(`src/convoy/core/gate.py:216-231`). The commands that take tasks (`convoy gate --task`, `verify
--tasks` of §7, `convoy land` of §13) read `id`, `phase` and `depends_on` of the `[[prs]]` tables;
`convoy land` also reads `branch`. The plain gate loader goes on loading a file with no `[[prs]]`,
and a task argument against such a file is a usage refusal. A scope in which no blocking check runs
is refused, as the gate refuses an empty selection today
(`src/convoy/interface/gate_service.py:939-945`), unless every task in it states `ungated = true`. At `7e002d5`
a phase asked for is refused by itself when no blocking check covers it, whatever covers the others
(`src/convoy/interface/gate_service.py:873-900`); a task a caller names is held to the same rule
at the point being judged: some blocking check judged there gates it, unless it states `ungated`, whatever
gates the other tasks and before `--phase` or `--check` narrow the scope. So no green hides a task that was
named and that nothing judges at that point. A caller that narrows the scope itself with `--phase` or `--check`
is told in the answer which checks that left out. A landing
(§13) names every landed task, so a change that takes the last blocking check of a landed task away
makes later landings refuse until a check covers it again.

A check may also state `reads`, a list among `base`, `history` and `branch`: such a check is not
determined by the tree alone. Instead of leaving it to read the branch name, the gate passes it
three documented environment variables: `CONVOY_TASK` at `attempt`; `CONVOY_MEMBER_TASKS` at
`integration`, the tasks joined so far and the one being joined; and `CONVOY_BASE`. `convoy gate`
takes them as `--task <id>`, `--members <ids>` and `--base <commit>`, and the `convoy_gate` tool
takes the same three values as `task`, `members` and `base`, and the judging point as `at`. A
gate with a `reads` check in scope
and no `--base`, no `--task` at `attempt` or no `--members` at `integration` is a usage refusal
that names the check and the argument. For such a check the base commit and the
task, or the member set, join the key (§6). The loader expands a braced `${CONVOY_*}` name in
`run` when it loads the file, and an unset one is an error
(`src/convoy/core/spec.py:644-684`). These three names are the exception: the loader leaves
`${CONVOY_TASK}`, `${CONVOY_MEMBER_TASKS}` and `${CONVOY_BASE}` as written, the gate fills them
just before the check runs, and a hook gate loads the file without them. The loader refuses a
check whose `run` names one of the three and that declares no `reads`. The gate refuses, naming
the check, when the point it judges at gives a name the check uses no value, as `${CONVOY_TASK}`
has none at `integration`.

A hook gate has no base and no task to give, so a check that declares `reads` is outside its
scope: the hook lists it as not run, as it does a check of another judging point, and judges the
others; `verify` (§7) counts it as never run. When that leaves a hook gate with no blocking check
to run, the hook does not refuse: it writes a "not judged" line to the hook log, which names the
checks left out, and lets the stop go. The pre-flight of `convoy run` refuses a series file
whose checks declare `reads`, and names `convoy gate` as the caller that honours it. This section
builds that refusal. Each later section that adds something `convoy run` cannot honour adds it to
the refusal, with a line in its own criterion: `covers` (§9), `new_behaviour` (§10), and `feedback
= "hint"` and `barrier = "separate-user"` (§11). No file that exists today declares any of them,
so no existing run changes. The refusal is `convoy run`'s own, made in
`src/convoy/interface/run_service.py`: `convoy validate`, which shares most of
that pre-flight (`src/convoy/interface/cli.py:438`,
`src/convoy/interface/run_service.py:220-227`), still accepts such a file. Blast radius, for the release notes: a file that already writes one of the
three names in a `run`, filled until now from the environment convoy is started with, is refused at load from
this release. A variable of its own needs another name.
**Acceptance criterion:** a check with `judged_at = "integration"` is listed as not applicable at
`attempt` and runs at `integration`; an unstamped file that sets `judged_at` is refused with the
instruction to add the stamp, and an unknown value is refused; a scope check that reads the base
is green in a fresh clone on a detached joined commit when given the variables, and the same gate
without `--base` is refused with the check named; a file whose check runs a command with
`${CONVOY_BASE}` in it loads with the variable unset, a check that names it without declaring
`reads` is refused at load, and a gate at `integration` refuses a `reads` check that uses
`${CONVOY_TASK}`, with the check named; a hook gate with that check in its file lists it
as not run and judges the others, and one whose only blocking check declares `reads` writes a "not
judged" line and does not refuse; `convoy run` runs an `integration`-only check for a task,
refuses a file whose check declares `reads` with `convoy gate` named, and `convoy validate`
accepts that file; `--task` against a file with no `[[prs]]` is a usage refusal; a
task none of whose checks block is refused unless it states `ungated`.

### §4 A limit per check, slots for the machine, process control per operating system
Changes `src/convoy/interface/gate_runner.py`, `src/convoy/core/spec.py`,
`src/convoy/interface/proc.py`, `src/convoy/interface/gate_service.py`,
`src/convoy/interface/hook.py` and `src/convoy/interface/cli.py`; creates
`src/convoy/interface/machine.py`. *Delivered in part at `7e002d5`: the limit per check, slots for
each account (one by default) in arrival order, with the wait recorded and bounded by `wait_seconds`
when that is set, a kill that always ends, and on POSIX the kill
of the group. There a hook whose wait for a slot ends runs its gate without one, and this section ends
it `busy`. Its settings are in a `machine.toml` of the account, in `CONVOY_HOME`, and in two variables
(`CONVOY_GATE_SLOTS`, `CONVOY_GATE_WAIT_SECONDS`), and all of them stay: a variable wins over both files,
and the machine-wide file, where there is one, is used in place of the account's and not mixed with it. What remains: the machine-wide folder,
its command and the advisory for its absence, `hook_waits_for_slot`, `silence_seconds`, the job object,
the control group, the mechanism named in the result, and the "not judged" line.*

A check may state its own `timeout_seconds` and opt into `silence_seconds`. Suspended time is not
handled: a machine that sleeps during a check may see that check killed, a stated limit of this
series.

The machine file. `slots`, `wait_seconds` and `hook_waits_for_slot` live in `machine.toml`, never in a series
file, so two series cannot disagree. The file sits in one machine-wide folder:
`%ProgramData%\convoy` on Windows, `/var/lib/convoy` on Linux and
`/Library/Application Support/convoy` on macOS; the variable `CONVOY_MACHINE_DIR` moves it.
`convoy machine init`, run once by an administrator, creates the folder; the file, which every
account can read and only its creator can write; and a `slots` subfolder that every account using
convoy can write, where the lock files of the slots live (taking a lock creates and writes a
file, `src/convoy/interface/gate_slot.py:442-460`). When the folder does not exist the gate
creates nothing: it uses the slots of the account, one unless its own `machine.toml` under convoy's
home folder, which takes the same three keys, says otherwise, with the locks there, and
every verdict carries an advisory that says so. The machine file joins §1's two-way test.

The slot. The standalone gate, the hook and the landing step take a slot through the gate
service; the frozen runner's own gates take none (ADR-0011). Gates wait in arrival order, the
wait is recorded for the gate and never counts against a limit, and a gate started from inside a
slot does not wait for a second one. A repeat (§2) runs in the slot its gate holds.

The hook's deadline. Claude Code kills a hook that outlasts 1,800 s without a word. So a hook has
one deadline: 1,800 s less the 30 s margin, counted from its start
(`src/convoy/interface/gate_service.py:104-128`). The wait for the per-tree judge lock that exists
today (up to 600 s, `src/convoy/interface/hook.py:178-182`, bounded at
`src/convoy/interface/hook.py:433-459`), the wait for the machine slot, the checks and the repeats
all draw on it. Both waits together last at most what the deadline leaves after the sum of the
checks' limits. When `hook_waits_for_slot` is false the hook takes no slot:
its gate runs beside whatever holds the slot, and the verdict records that it ran without one.
`convoy validate` goes on comparing that sum with 1,500 s. A repeat starts only when it fits in
what is left (§2). A gate not run by the hook has no deadline, so its repeats always start.

A hook gate that ends `busy` twice writes a "not judged" line to the hook log. On a synchronous
dispatch it also tells the orchestrator; an asynchronous dispatch is recorded and not gated
(`src/convoy/interface/hook.py:26`), so there the log line is the whole notice. In both cases
`verify` counts its checks as never run, as it does every check with no stored result.

Killing a check takes its process tree: by a job object on Windows and by the process group on
POSIX. The POSIX guarantee has a stated limit: a child that starts its own session leaves the
group. Where the system offers a control group the account may use, the adapter runs the check
in one and kills that; elsewhere only a survivor that still holds the check's output is noticed
and reported, as CONV-B82 does, and otherwise the result says that the group mechanism cannot
prove that nothing is left. The result always says which mechanism held.

Paths of the store and of working trees are bounded in length.

Blast radius, for the release notes. Until this section a hook whose wait for a slot ended ran its gate beside
the other one. From here on it ends `busy`, and at the second stop the subagent ends unjudged; `verify` reports
its checks as never run, so nothing turns green by it. It happens when the slot stays taken for as long as the
hook may wait: a short `wait_seconds` makes that frequent, and so does a file whose limits leave little of the
deadline. `hook_waits_for_slot = false` judges beside whatever holds the slot. A machine-wide file, once made, is
used in place of the file of every account: `convoy machine init` says so, and names the file of the account
that runs it when there is one.
**Acceptance criterion:** on both operating systems, with `slots = 1`, a second gate waits,
its wait is recorded and its checks are not killed for it, and killing the holder frees the slot;
on a machine with no machine folder two gates of one account still wait for each other and the
verdict carries the advisory; after `convoy machine init` the permissions of `machine.toml` deny
writing to other accounts; a check with `timeout_seconds = 5` is killed at 5 s with class `cap`;
on Windows a killed check that spawned a grandchild leaves no process; on POSIX a killed check
whose grandchild stayed in the group leaves no process, and one whose child started its own
session and still holds the check's output leaves none where a control group held and is reported
as survived elsewhere, the result naming the mechanism; a hook gate whose limits sum to 1,500 s
still waits for a slot that is held for a short time; a subagent stopped twice while another
project holds the slot leaves a "not judged" line in the hook log.

### §5 The whole output is kept, and the envelope says what was left out
Creates `src/convoy/interface/verdict_store.py`; changes `src/convoy/interface/gate_service.py`,
`src/convoy/interface/gate_runner.py`, `src/convoy/interface/hook.py` and
`src/convoy/interface/cli.py`. *Delivered in part at `7e002d5`: the folder per run, the whole output
of each check, lines written as each check ends, with a `schema_version`, and the list of what the
invocation left out. What remains: the store as the default place in place of a temporary folder, the
hook's record, a stored outcome for each run of a repeated check, the account file and
`convoy store prune`; the first two and the pruning change what ADR-0013 records.* Each gate run writes one folder of its own in a verdict store
outside the judged tree: a file for each run of a check, with its whole stdout and stderr, and
`results.jsonl`, one line for each finished run of a check, written as it ends, so a stopped gate
leaves what it finished. Each line carries `schema_version`, the id
of the run folder, the check's result and class, the path of its output file, and room for the
key of §6. The file names, the fields and the version are listed in `docs/design/02-formats.md`
under the discipline of ADR-0003, so a reader outside convoy can rely on them. The store is the
folder that holds the run folders: `verify` (§7) reads every `results.jsonl` under it and never
an envelope, which stops at 50 checks.

A store belongs to one account. Its default is `store/` under convoy's home folder
(`src/convoy/interface/gate_service.py:330-345`), which is per account. The account file,
`config.toml` in that home folder, holds `record`, `store`, `store_keep_days`, `series_state` and
`notice_command`, and joins §1's two-way test. `convoy gate`, the `convoy_gate` tool and the hook
record unless `record` is false, each in the store of the account that runs it; with `record`
false a gate writes nothing and `verify` finds its checks never run. The landing step always
records, in the same store, and refuses to start when `record` is false (§13). The frozen
runner's own gates do not record (ADR-0011). The hook log keeps its own format and gains the
class (§2) and, except where `feedback` is `hint` (§11), the path of the run folder. The
documentation says that test output may carry secrets and the store is to be treated so. A gate
never deletes from the store: `convoy store prune` does, by `store_keep_days`, and only when
called. The envelope keeps a summary and the path of each output, lists the checks the invocation
did not select, with their phases, and marks a cut tail.
**Acceptance criterion:** a check that prints 100,000 characters and fails on its first line keeps
that line in the stored output; a gate stopped after two of three checks leaves two lines in
`results.jsonl`, each with `schema_version`; a check with `reruns = 2` that fails once and then
passes has two stored outcomes; an invocation that selects 5 of 33 checks lists the other 28 by
name; a fresh install on Linux and on Windows writes the store where the
documentation says; a hook gate leaves a run folder in the store of the account that ran it, and
with `record = false` a gate leaves none; `convoy store prune` removes a run folder older than
the limit, and a gate removes none.

### §6 A result bound to what determined it
Creates `src/convoy/core/verdict.py`; changes `src/convoy/interface/gate_service.py`,
`src/convoy/interface/gate_runner.py` and `src/convoy/interface/verdict_store.py`. *Delivered in part at
`7e002d5`: the envelope holds the tree of `HEAD`, the folder judged in it, whether the tree was clean, and
the platform, and each check a `definition`, a digest of five things that leaves out the time limit. What
remains is the key. `definition` keeps its name and takes the hash described here, so a check has one
digest and not two; its meaning changes, so the version of the records that hold it is raised, and results
and accepted reds from before stop matching. `src/convoy/core/coverage.py`, `src/convoy/core/spec.py` and
`src/convoy/interface/gate_record.py` change with it.* Each check result records a key: the id of the judged tree;
the hash of the check's definition; the engine version; the platform and the line-ending configuration, unless the check declares
`platform_neutral = true`; the folder judged, as its place in the tree; the names of the variables the series file sets for the check (its
`[env]` table and the check's `env`); and,
for a check that declares `reads` (§3), the base commit and the task or the member set. The definition is the
table's keys and values as parsed, hashed before any `${CONVOY_*}` is expanded, so comments,
spacing and key order do not enter it; the content of held-out files enters through
`pins`. The variables the series file sets for a check, in its `[env]` and in the check's own `env`,
enter that hash by their names and never by their values, since the digest of a short secret can be
guessed. The definition itself keeps them. So a changed value alone changes no hash of a definition,
no proof (§10) and no contract hash (§15), and the formats document says so. A check's `pins` (§8) and the fingerprints of what it `covers` (§9) are part of its
definition from the release of those sections.

The tree id is computed from a copy of the real index, never from an empty one, so a clean
checkout gives the commit's own tree id. Untracked files that are not ignored are added to that
copy and so enter the id; ignored files stay out of it. With `untracked = "refuse"` the gate
declines a tree that has such files, which is a usage refusal and not a class. The id is taken
once before the first check, and every result of the gate carries it in its key (§5). The state
of the tree is taken again after each check. If tracked content changed, or an untracked file
that is in the id changed or went away, or a new untracked file appeared that would enter the
id, the check that just ran has class `tree-changed`, no later check runs, and the gate ends
blocked, also when that check does not block: `blocking_red` then stays false, and the brief lists the check under
its second heading (§2). The gate compares states and cannot tell a check's
own write from anyone else's, and a result counts only for the content it was computed on.

Two kinds of untracked file never enter the id, so that the same tree gives the same id to the
next gate and to `verify`. The first is what convoy itself writes in the workspace under
`.convoy/`: the hook log and the judge lock (`src/convoy/interface/hook.py:412`). The second is a
file that matches `leftovers`, a list of globs in `[gate]` for what tools write and a project may
not ignore, as checks routinely do (`src/convoy/interface/gate_service.py:13-14`). Its default
is `.coverage`, `.coverage.*`, `coverage.xml`, `htmlcov/**`, `**/__pycache__/**`,
`.pytest_cache/**`, `.mypy_cache/**`, `.ruff_cache/**`, `.hypothesis/**`, `.tox/**` and
`**/*.egg-info/**`, and `.claude/worktrees/**`, where the worktrees of isolated agents sit inside a
project. A list given in the series file replaces the default. A check may create,
rewrite or remove a file of either kind with no effect on the id or on its class, and with
`untracked = "refuse"` such a file does not count as an untracked file. Git's ignore rules and
this list are the only two ways a file that a check writes stays out of the id. The gate keeps
no record of which files a check created, so an id depends on the tree and on that list and on
nothing a gate did before. A `tree-changed` red names the file, says that the check or another
process may have written it, and for an untracked file prints
the `leftovers` line to paste, with the list in force and the file added: ignoring the file in git, or
adding it to `leftovers`, ends it. The red says that this line is only for a file a tool leaves
behind: when another process wrote a source file, the answer is to judge again once that
process has stopped, or to give it a tree of its own. Blast radius, for the release notes: a gate that is green
today and whose check creates or rewrites an untracked file that git does not ignore and
`leftovers` does not match is `tree-changed` from this release, at its first run. So is a gate
that runs while another process edits the same tree, as several subagents in one worktree do
(`src/convoy/interface/hook.py:86-88`): today it gives a verdict, and from this release such a
subagent stops unjudged after the hook's second firing (§2).

Where the workspace is not a git tree, or git is absent, the gate runs as it does today
(`tests/test_gate_service.py:414-419`), stores no key, and `verify` answers never run. It stores no key either
where the id would not notice an edit: when git ignores the judged folder, and when a submodule, or another
repository that lies in the tree, holds changes of its own (measured on Windows on 2026-12-26 and 2026-12-27: the id stays the same).
The gate looks at this before the first check and again after each one: a check after which such a repository
holds changes has no key, nor has any check after it, and `verify` answers never run while there are any. A
repository in the tree that is no submodule always counts as holding changes, unless git ignores it or
`leftovers` matches it, as the worktrees under `.claude/worktrees/`: those never enter the id. An advisory says why. The copy of
the index is made with the assume-unchanged bit cleared, and with the skip-worktree bit cleared
for every file that exists on disk (a sparse checkout sets that bit on files that are absent on
purpose, and those keep it), so a tracked file edited under one of them changes the id; this is
not measured, and the criterion below is its first run.

Measured on Windows on 2026-12-25: the id from a
copy of the index equals `git rev-parse HEAD^{tree}` on a clean checkout holding an executable
script and a CRLF file, with `core.autocrlf` on and off, on a detached head and under attributes
that force LF, and the id from an empty index differs in every one of those cases. Not measured
on Linux; the criterion below is its first run there.
**Acceptance criterion:** on both operating systems a clean checkout's id equals `git rev-parse
HEAD^{tree}`, including a repository with an executable script and a file with CRLF endings; with
one untracked module, editing it changes the key; changing one tracked file, the check's command
or the line-ending setting each changes the key, the last one unless the check is `platform_neutral`; a check that rewrites a tracked file is
`tree-changed` and the check after it does not run; a check that leaves a new untracked file that git ignores or
`leftovers` matches keeps its result, and one that leaves any other new file is `tree-changed`,
with the file and the `leftovers` line to paste named; a check that rewrites a `.coverage` file
left by a run by hand keeps its result, and the file is in no id; a check that rewrites an
untracked module that was there before the gate started is `tree-changed`, with the file named;
a file written by another process while a check runs gives `tree-changed` with that file named;
a worktree added under `.claude/worktrees/` while a check runs does not;
with the series file outside the judged tree, a comment added inside a `[[checks]]` table, or its
keys put in another order, leaves the check's key as it was (inside the tree the edit changes the
tree id, like any other);
a `leftovers` list given in the series file replaces the default; with `untracked = "refuse"` a
tree whose only untracked files are those convoy writes under `.convoy/` or match `leftovers` is not refused; a clean
sparse checkout gives the commit's own tree id; the key of a result computed on Windows differs from the
Linux key of the same tree unless the check declares `platform_neutral`; for a check with
`reads`, another base or another member set gives another key; a check that writes a `.coverage` file git
does not ignore gets the same id from a second gate, which is green and not `tree-changed`; a growing `.convoy/hook.log` does not change the id;
a tracked file edited under the skip-worktree bit changes the id; outside a git tree the gate
runs and stores no key; two accounts whose
`${CONVOY_ORACLES}` folders differ get the same key for the same check and tree.

### §7 `convoy verify`, and recorded acceptances
Changes `src/convoy/core/coverage.py`, `src/convoy/interface/verify_service.py`,
`src/convoy/interface/gate_service.py` and `src/convoy/interface/cli.py`. *Delivered in part at
`7e002d5` (CONV-B90, ADR-0015): `convoy verify` answers for the tree of a commit (`--commit`, `HEAD` by
default), from the envelopes of a folder it must be given (`--results`), with "never run" for a check no
result covers; `--phase` and `--platform` narrow it; a red listed in a file (`--accepted`) is accepted, with
exit code 5, or 0 with `--pass-accepted`; and the latest result of each platform decides. The owner
decided on 2026-12-25 that the command ships so, and that the rule of this section comes later, with this
section and a note to whoever reads its answers. These options stay beside those below, but `--commit` loses
its default: with none given the workspace is judged as it is, and with `--tree` or `--run` it is a usage
refusal. A landing (§13) passes no `--accepted`. What remains: the key, the workspace as it is, the scope, `--run`, `--tree`,
`convoy accept`, results read from `results.jsonl` in place of envelopes, a default for `--results`, which
is what names a store, and the rule for two results. That rule is stricter for a green and a `product` red with
one key, which stay red. It is looser where a killed run follows a green and where a check states `reruns`. Two guards
of the merged command stay: a red of another platform counts, below, and a green counts only for the folder that
was judged, through the key (§6).*

`convoy verify <series file> [--workspace <dir>] [--tree <id>] [--results <folder> | --run <folder>]
[--at <point>] [--tasks <ids>] [--base <commit>] [--members <ids>]` answers, for every blocking
check in scope, one of: green, red, accepted, never run. It computes the tree id of the workspace
(the current folder by default) as §6 does; `--tree`, when given, must equal it. The scope is one
judging point (`attempt` by default) and the tasks given (every task by default), read as §3
says. In a file with no `[[prs]]` every blocking check is in scope at its judging points, whatever
its `phases`, so `verify` never calls one not applicable there. In a file with `[[prs]]`, a
blocking check none of whose `phases` any task declares is a usage refusal that names the check,
in `verify` and in every command that takes tasks (§3), `convoy land` included, as `convoy
validate` refuses it today (`src/convoy/core/preflight.py:106`).
A blocking check outside the scope is "not applicable": it is named in the answer and does
not count. `--base` and `--members` are needed exactly when the gate needs them (§3). `--results`
reads every run folder of a store, the account's own by default; `--run` reads exactly one run
folder, which is how a landing counts only what it produced (§13). With `--run` it computes no id
from a workspace: `--tree` is then required and must equal the tree id that the lines of that run
folder carry (§6), a folder with no line answers never run, and a landing passes the joined commit's own tree id. In a workspace the id leaves
out the two kinds of file §6 names, so a cache or a coverage file a check left
behind does not turn a green into never run. With `--run`, `--workspace` still names the tree in
which the relative paths of pins (§8) and the line-ending configuration are read, and a landing
passes its disposable clone (§13). `--run` limits the results only:
acceptances and proofs (§10) are still read from the account's store. The key of a check that
declares `reads` holds the task at `attempt` (§3), so there `verify` looks for one result of that
check per task in scope.

For each check in scope it recomputes the key of §6 and looks for completed results (§2) with
that key. With none, the check is never run, and the class of its last result that was not
completed, if it has one, is given as the reason. With only green ones it is green; with only
`product` ones it is red. With both it is red until the tree or the check changes, unless the
check states `reruns`, in which case one green makes it green. A result that is not completed
never conflicts with a completed one, whichever came first. A red of another platform counts too: when the
results that carry another platform, whatever their line-ending configuration, and every other part of this key
are red by the same rule, and not accepted, the check is red and the answer names the platform. A green of another platform
makes nothing green. `--platform <name>` asks about that platform alone, and a `platform_neutral` result counts for any. For the
platform of this machine the key is compared whole. For another one the results count whatever line-ending
configuration they hold, since the one of this machine says nothing of it. Each later section that adds a live
condition makes `verify` test it again, whatever is stored: a failing pin is red with class
`seal` (§8), a changed requirement is red with class `stale` (§9), a missing proof is red with
class `unproven` (§10). Until §6 lands `verify` compares only the trees of commits, and results stored
without a key count as never run from then on.

`convoy accept <series file> <check> --reason <text>`, with the same scope arguments as `verify`,
records an acceptance of a red bound to that key, one line for each key that makes the check red, those of another platform included, in `acceptances.jsonl` in the store (versioned
as §5 says), with the time and the account that wrote it. With `--run <folder>` it uses the keys
stored in that run folder, a landing's (§13), and computes none, because the joined tree has no
workspace. An accepted check is reported as accepted and never as green. The command serves outside
a contract (§15), where one account holds every role. Under a contract the acceptance is the owner's
`land` answer (§14) and not a line written by this command; §16 says how `convoy land` counts it and
how long it holds.

`verify` exits 0 only when every check in scope is green, 5 when every one is green or accepted,
and 1 otherwise; a usage refusal exits 3, as `convoy gate` does today. It proves coverage and not
authorship.
**Acceptance criterion:** a `cap` result followed by a green one with the same key is green and
both are listed, and so is a green one followed by a `cap`; a green and a `product` result with
one key are red, and green when the check states `reruns`; with two tasks, one `both` check that is
green and one `attempt`-only check, `verify` at `integration` for the first task exits 0 and names
the second check as not applicable, and with the `attempt`-only check alone the scope is refused
with the usage code, as §3 says; `--tree` with another id than the workspace's is refused; after
a gate whose check left a `.coverage` file git does not ignore, `verify` in that workspace answers
green, and
a second gate there is green; `verify --run` with no `--tree`, or with another id than the lines
of the folder carry, is refused; `verify --run` started from a folder whose `core.autocrlf` differs from the
clone's, with the clone as `--workspace`, finds the results; an
accepted red exits 5 and is listed as accepted, also when `verify` is given `--run`; the partial
green of Context (an envelope that selected 5 of 33 checks) is reported as 28 never run; in a file with
no `[[prs]]`, with one untagged green check and one check with `phases` that never ran, `verify`
names the second as never run and does not exit 0; in a file with `[[prs]]`, a blocking check
whose `phases` no task declares makes `verify` and `convoy gate --task` end in a usage refusal
that names the check.

### §8 Seal of held-out checks
Creates `src/convoy/interface/seal.py`; changes `src/convoy/core/spec.py`,
`src/convoy/interface/gate_runner.py` and `src/convoy/interface/cli.py`. A check is *held-out* when it sets `independent = true`,
the key that exists today (`src/convoy/core/spec.py:217`); `asset` keeps its meaning and its
isolation guard. A held-out check states `pins`, a table from path to SHA-256 for every file it
executes, its asset and its helpers included. *Delivered in part at `7e002d5` (CONV-B87, ADR-0014): the
table, the hash of each file before the command, and the red apart in the brief, these three in
`convoy run` too, and a hook that asks for no fix. What remains: the class, `seal_normalise_eol`, the advisory for a check
with no `pins`, `convoy seal`, its record, and the live look of `verify`.* The rules of the table: `${CONVOY_*}` expands in a path as it does for `asset`, a relative path resolves
against the workspace, a digest is 64 hexadecimal characters, and bytes are hashed as they are on
disk, unless the check opts into `seal_normalise_eol`. A held-out check with no `pins` gets an advisory; a helper nobody pinned is not
protected, and the documentation says so. Just before a check runs, after its isolation guard,
the gate hashes each pinned file; a missing, unreadable or different one is class `seal`, the
file is named with the digest expected and the one found, and the command does not run. Restoring
the bytes makes the check run again. Every caller honours the pins, `convoy run` included, since the
probe sits where the isolation guard does, in the gate runner they share
(`src/convoy/interface/gate_runner.py:145-152`). `verify` probes the pins of each check in scope
(§7). The pins are part of the check's definition, so sealing again changes the key of §6.

`convoy seal <series file> <check> [--file <path>]... [--reason <text>] [--write]` computes the
digests and prints the `pins` table. It pins the check's `asset`, the paths already in `pins`, and
each `--file`, kept as the author wrote it. §15 adds `--during-series`, which writes the seal as a
line of the additions record instead of changing the file. With `--write` it replaces that check's
`pins` table in the series file and changes no other byte of the file: a `${CONVOY_*}` reference
stays as written, and so do comments and order. When it cannot do that it refuses and prints the
table to paste. It says when the file is one the hook trusts by hash
(`src/convoy/interface/gate_service.py:513-521`), since such a file has to be trusted again. It
appends a line to the seal record, `seals.jsonl` in the store (versioned as §5 says), with the time,
the account and the reason, if one was given. That record is a log for people; no command reads it
to decide anything.

The pins live in the series file. In series A they protect only as far as that file is out of
the implementer's reach: with an explicit series file, or a discovered one in a root trusted
without a hash, a pinned file edited together with its pin passes, which is a stated limit; a
discovered file trusted by hash is refused after such an edit until it is trusted again. In
series B the loop reads the pins from the contract's commit and from the lines of the additions
record that count (§15).
**Acceptance criterion:** editing one byte of a pinned file, a carriage return included, gives
class `seal`, names the file and runs nothing, the hook asks for no fix, and restoring the byte
runs the check; with a pinned file changed and the tree unchanged `verify` reports the check red
with class `seal`, and once the check is sealed again a result stored before counts as never run;
a difference in a file only another check pins leaves this check's result valid; `convoy seal
--write` on a check that declares no `covers`, with its two helpers given with `--file`, writes three
pins and one line in the seal record, and the file differs from its earlier bytes only inside that
table, with a `${CONVOY_ORACLES}` path of another check left as written; a held-out check with no
`pins` gets an advisory.

### §9 Requirement link and stale checks
Creates `src/convoy/core/requirements.py`; changes `src/convoy/core/spec.py`,
`src/convoy/interface/gate_service.py`, `src/convoy/interface/seal.py` and
`src/convoy/interface/cli.py`. A check may declare `covers`, the requirement ids it
judges, each with the fingerprint it had at sealing; they are part of the check's definition
(§6). Current fingerprints come from a fingerprint file in a documented format: a first line with
the path and the hash of the register it was made from and the hash of the register's text that
lies outside every requirement (the lines that belong to no requirement, in order, with blank
lines left out), then one line per requirement id with the
hash of its text. `convoy fingerprint <register> --out <fingerprint file> [--id-pattern <pattern>]
[--outside-ok]` writes it from a register whose ids open list items, so series A does not wait for the specification tool; having a planning tool emit it is a close-out
act. The series file names the file in `[requirements] fingerprints`. An id is recognised only at the start of a list item,
after its bullet, by the pattern the command takes as `--id-pattern`, a regular expression (by
default capital letters,
a hyphen and digits, as in `RR-05`), which the first line of the fingerprint file records too;
with no `--id-pattern` the command uses the pattern an existing file records, and the default
only when there is no file. A register in which the pattern finds no id is a refusal. An
id anywhere else is text, and a register in another shape is fingerprinted by the specification
tool, whose file records no pattern. An id that opens two list items is a refusal that names both
lines, so an amendment written
as a new dated item that opens with the id is refused and not skipped. The text of a requirement
runs from the line that holds its id to the line before the first of: the next id, the next list
item of the same or a higher level, the next blank line, the next heading. An item nested under a
requirement is therefore part of its text. The register's hash, the hash of the text outside every
requirement and each fingerprint are taken
with CRLF and CR read as LF, so a checkout with other line endings gives the same ones. A
requirement is amended by editing that text: a note
or a dated line added as an item of the same level, or as a paragraph of its own, changes no
fingerprint. So `convoy fingerprint` exits non-zero, naming the register and saying that text
outside every requirement changed, whenever that outside hash is not the one the fingerprint
file records, whether or not a fingerprint moved in the same edit; a requirement added or
removed is a change like any other. It then leaves the fingerprint file as it was; with
`--outside-ok` it writes the file with the new hashes. When the file does not exist yet,
the command writes it and exits 0. `convoy amend` (§15) applies the
same rule in series B. When the register at the
recorded path can be read and its hash differs from the recorded one, the gate, `verify` and
`convoy seal` take the current fingerprints from the register itself, with the reader `convoy
fingerprint` uses, and
name the register; the checks whose requirement changed are then `stale` although nobody wrote the
file again. `missing_fingerprints` applies when the fingerprint file is missing or cannot be read,
since the register's path is known only from that file. When the file can be read and the register
cannot, the fingerprints of the file are used.
A register that opens but that the reader refuses, for an id that opens two list items or for no
id found, is not one that cannot be read: the gate, `verify` and `convoy seal` end in a usage
refusal that names the register and the lines. When the fingerprint file records no pattern,
another tool wrote it, and a register whose hash differs is a usage refusal that says to run that
tool again.
Under a contract (a series file with `[roles]`, §15) none of them reads the register: the
fingerprints are the contract's plus the amendments that count, whichever copy of the series file
the command is given.
The recorded path is relative to the fingerprint file, and `[requirements] fingerprints` is
relative to the series file. The fingerprint file the loop writes during a
series (§15) records no register, so nothing is compared there: in a series the loop drives, a
change of requirement reaches the checks only through `convoy amend`, and a register edited with
no `convoy amend` changes nothing the loop reads. A
check whose requirement changed is class `stale` and is reported before any run; the checks that
are not stale still run, and `verify` tests staleness again (§7). A check that covers an id the
fingerprint file does not hold is `stale` too. `convoy seal` (§8) records, along with the pins, the
current fingerprints of the ids the check covers, which is how a stale check becomes current. From
this section on, `--write` replaces that check's `pins` and `covers` tables, and no other byte of
the file. A check with no `covers` is an advisory and its verdict does not change. With `covers`
declared and the fingerprint file missing or unreadable the result follows `missing_fingerprints`. This section adds `covers` to
the pre-flight refusal of `convoy run` that §3 builds, which changes
`src/convoy/interface/run_service.py`.

In series A the fingerprint file is read from where the series file names it and is only as safe
as that file. In series B the current fingerprints are those of the contract's commit, changed
only by the amendments of the additions record that count (§15): that record is how a requirement
changes during a series the loop drives.
**Acceptance criterion:** changing the text of one requirement marks exactly the checks that cover
it as `stale` without running them, and the others run; sealing a stale check again makes it run,
and `--write` changes no byte outside that check's `pins` and `covers` tables; a requirement
edited in the register after the fingerprint file was written, with the file left as it was, marks
the checks that cover it `stale` under the defaults, with the register named, and `convoy seal`
then records the fingerprint of the edited text; a dated line added as an item of its own after
the last requirement, or as a paragraph under another, changes no fingerprint and makes `convoy
fingerprint` exit non-zero with the register named and the fingerprint file unchanged, and with
`--outside-ok` the file is written; the same line added in one edit with a change to another
requirement's text makes it exit non-zero too, with the file unchanged; on a checkout of the same
commit with CRLF line endings `convoy fingerprint` exits 0; a requirement whose id
follows a list bullet is fingerprinted, and one named only inside a sentence is not; an id that
opens two list items is refused with both lines named, and the same register, with the
fingerprint file left as it was, makes the gate end in a usage refusal that names them; a second
run with no `--id-pattern` uses the pattern the file records; editing an item nested under a requirement
changes its fingerprint; a requirement added to the register is written with no `--outside-ok`;
with no file at `--out` the command writes it and exits 0; `convoy run` refuses a file whose check declares `covers`; a
check that covers an id the fingerprint file does not hold is `stale`; a scaffolded gate file with
no `covers` gives the same verdict as before; `covers` with no fingerprint file is an advisory by
default and a usage refusal when set so.

### §10 Proof of red
Creates `src/convoy/interface/proof.py`; changes `src/convoy/core/spec.py`,
`src/convoy/interface/gate_service.py` and `src/convoy/interface/cli.py`. Last of series A and the first section to cut if the
series must shrink: no case of Context came from a missing proof. A check of new behaviour declares
`new_behaviour = true` and `red_when`, the exit code or output pattern that counts as its
expected failure; a result that matches `red_when` is `product` whatever `environment_exit_codes`
says. `red_when` also carries `kind`, which the author states: `behaviour`, or `import-only` when
the expected failure is the absence of the module the task creates. With no `kind` the proof counts
as `import-only`, since the engine sees an exit code and text and cannot tell the two apart. `convoy
prove <series file> <check> --workspace <dir> [--commit <commit>]` runs the check on that tree, a base on which the
behaviour does not exist yet, and appends a line to `proofs.jsonl` in the store (versioned as §5
says) with the time, the account, the base commit (the workspace's `HEAD`, or the commit given), the tree id, the hash of
the check's definition, whether it failed as declared, and the kind of proof. With `--commit` the
command judges in a disposable clone of the workspace's repository at that commit and leaves the
workspace's files alone; the loop always calls it so (§18). For a check that declares `reads` it
takes `--base`, `--task` and `--members` as `convoy gate` does (§3). A test with no
assertion meets an import-only proof. So by default (`import_only_proof = "unproven"`) such a proof
counts only together with `stub_ref`: a commit on which the module exists without the behaviour,
where the check must be red as well. `good_ref`, which is optional, is a commit on which the check
must pass; a check that fails there is refused as defective. `convoy prove` judges `stub_ref` and
`good_ref` each in a disposable clone at that commit, made from the repository that holds the
workspace. `good_ref` names a reference solution, so
it must not be reachable from what an implementer is given: the documentation says so, `convoy
validate` gives an advisory when it is reachable from `[branches] base`, and the loop's attempt
clones hold only the series branch and the task's branch (§18). This section adds `new_behaviour` to the
pre-flight refusal of `convoy run` that §3 builds, which changes
`src/convoy/interface/run_service.py`.

A blocking check of new behaviour with no valid proof in the store of the account that judges is
class `unproven`, and `verify` tests it again (§7). So under `separate-user` the proof is taken by
the account that judges: a proof in the check author's store does not count for a landing that
another account runs. A proof is valid while the hash of the
check's definition, its pins included, is the one the proof recorded. Proofs live in the store and
never in the series file. Under `separate-user` (§11) nothing an implementer can edit carries one;
under `seal` the implementer is the same account and can write the store, as the Non-goals say. The
loop takes each proof itself (§18): at the base of the first task the check gates, before that task
starts, with no stop. When a task the check gates has already landed and the check has no earlier proof, whether it
came from the additions record or from the contract, that base is the first parent of the join
commit of the earliest landed of those tasks on the series branch, and the loop takes the proof
before the check is next judged, a landing of another task and the closing run included.
A change to the check's definition, a new seal included, voids its proof, and
`convoy prove --commit` takes it again at the base commit the earlier proof recorded. The loop does so before
the check is next judged, whether or not its task has landed.
**Acceptance criterion:** a held-out check of a module that does not exist yet, declared with the
import failure as `red_when` and with no `kind`, is recorded as `import-only` and is `unproven`
without `stub_ref`; with a `stub_ref` on which the check passes, as a test with no assertion does,
it is `unproven`, and with one on which it is red the proof is valid; with
`import_only_proof = "advisory"` the first case is proven, with an advisory; a check that passes on
the base is `unproven`; with `good_ref` set, a check that fails on the good tree is refused as a
defective check; with `--commit` the proof records that commit and no file of the workspace
changes; `convoy run` refuses a file whose check declares `new_behaviour`; `convoy
validate` gives an advisory for a `good_ref` reachable from the base branch; after the check's command changes, the stored proof no longer counts; a check
sealed again after its proof is `unproven` until `convoy prove` takes the proof again at the base
commit the earlier one recorded.

### §11 What returns to the implementer, and the barrier on record
Changes `src/convoy/core/gate.py`, `src/convoy/interface/gate_service.py`,
`src/convoy/interface/hook.py` and `src/convoy/interface/run_service.py`. `feedback` decides what a red of a held-out check (§8) returns on
every surface the implementer can read: the repair brief, the envelope
(`src/convoy/interface/gate_service.py:1097-1221`) and its brief form, standard error and the hook
log in the project tree. Its values are `hint` and `full`. Under `hint` those surfaces carry the
check's name, its `repair_hint` and the requirement ids it covers, and leave out the command, the
output and the path of the stored output; the full text stays in the store. The hook log then leaves
out the path of the run folder (§5) as well, since that folder holds the output. The value that
applies is the check's own, else the one in `[gate]`, else the caller's default: `full` for the
gate and the hook, `hint` when the loop drives. `convoy validate`, and the loop when it starts,
refuse a held-out check with no `repair_hint` where the value that applies is `hint`. No count of
failures is promised: the engine sees an exit code and text. A check that is not held-out always
returns its output.

`barrier` is what keeps held-out files from the implementer. It accepts `seal` and
`separate-user`; `hosted-ci` is a reserved name and is refused with the reason. Each value says
who runs held-out checks:

| `barrier` | Who runs held-out checks | A hook gate | Landing |
|---|---|---|---|
| `seal` | any gate; the implementer and the judge are one account | runs them | runs them |
| `separate-user` | only a gate run by an account other than `implementer_account` | run by the implementer's account, skips them and lists them as not run | runs them, as the judging account |

A held-out check the hook gate skips under `separate-user` is outside its scope, like a check that
is not applicable: it does not make that gate blocked, and only the judging account's `verify`
counts it as never run. A hook gate left with no blocking check to run writes a "not judged" line
and lets the stop go, as §3 says.

Under `separate-user` three things hold. A gate that is about to run held-out checks refuses when
`implementer_account` can read the folder `${CONVOY_ORACLES}` names, the `asset` of a held-out check
or a pinned file outside the workspace, or the store of the judging account. That is a usage refusal
before any check runs, exit 3, and not a class (§2). The operating-system adapter of §4 answers
whether an account can read a path, and where it cannot answer the gate refuses and says so. A gate
refuses the same way when `implementer_account` can write the machine file (§4). And a hook
gate, run by the implementer's account, records in that account's own store (§5), which the judging
account's `verify` and landing never read. convoy creates no account. `convoy run` honours neither
setting, so this section adds `feedback = "hint"` and `barrier = "separate-user"` to the pre-flight
refusal that §3 builds. The verdict names the
barrier it ran under. Under barrier `seal` nothing is refused, and
the seal gives tamper evidence only.
**Acceptance criterion:** under `hint`, a held-out red leaves no line of the test's output, no
command and no output path in the brief, the `--json` envelope or the hook log, and no run folder
path in the hook log, and a red of a check that is not held-out returns its output; a held-out check
with no `repair_hint` is refused by `convoy validate` when `[gate]` sets `feedback = "hint"` and
accepted under the default; a verdict names its barrier; `barrier = "hosted-ci"` is refused; under
`separate-user`, with the adapter's answer supplied by the test, a held-out root or a held-out
check's `asset` the implementer's account can read makes the gate refuse with exit 3 before any
check runs, and a hook gate run as the implementer's account lists the held-out checks as not run
and is not blocked by them; `convoy run` refuses a file that sets `feedback = "hint"` or `barrier =
"separate-user"`; on each operating system one test asks the real adapter about a path whose permissions the test
set.

### §12 The ADR for the loop
A document task, first of series B. A new ADR records: that the loop is a new package beside the
frozen runner and independent of any one harness; that ADR-0011 stays in force for the old
runner; what becomes of each frozen piece (driver, spawn port, isolation, seat probe, `convoy
run`, the run and status tools) and which file a consumer reads for cost per spawn; that the gate
writes a store and the loop a state folder, with their record files under ADR-0003; that it
neither adopts nor rejects the position ADR-0009 defers, so the reading that ADR asks of a
successor is not owed, and why; that ADR-0002, ADR-0007 and ADR-0010 are kept as they are in this
series; and that the repository names no other tool of the owner in code. It also amends
ADR-0011's clause on what reopens that record
(`docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md:166-169`): the loop is built
beside the frozen runner, and ADR-0011 stays in force for that runner until it is retired. One
thing it cites and does not register: the exception for the runner's unbounded wait after a timeout,
which a note at the head of ADR-0011 records at `7e002d5`.
**Acceptance criterion:** the ADR is accepted by the owner before any code of §13 to §18 merges.

### §13 `convoy land`
Creates `src/convoy/loop/landing.py` and registers the command in `src/convoy/interface/cli.py`.
A command a session can call by itself, before any loop
exists; it is the answer to the partial green of Context.

`convoy land <series file> <task> --workspace <repository>` lands one task. The series file is an
argument, read from where the caller keeps it and never from the task's branch or the joined
tree. The series branch is the `integration` branch the series file already names, and it lives
in one repository: the one `--workspace` names, which is the operator's clone. It is created from
`[branches].base` when absent, and the command then records where this series starts, in the same
repository: the ref `refs/convoy/<series id>/start`, at the commit the branch was created from. A
series branch that exists with no such ref for this series id ends the command `refused`; the
reason gives the `git update-ref` line that adopts the branch at a commit, which is the
operator's act. The series id and each task id name a ref and are split in a trailer, so the
command refuses one that is not a single valid ref component with no slash, and names it. Every clone below is made from that repository. The task's branch is
the `branch` of its `[[prs]]` table, and that repository has to hold it. A task counts as landed
when a join commit on the first-parent line of the series branch, after the start commit, carries
the series id and its id in a trailer, `Convoy-Task: <series id>/<task id>`. An earlier series
that used the same branch name and the same task ids therefore marks nothing as landed here.
"Landed" means that and nothing else, and later tasks take the series
branch as their base.

The steps, in order: read the old value of the series branch; refuse if that branch is checked
out in the repository or in a linked working tree of it, since moving a checked-out branch leaves
its files behind; make a disposable clone, never a linked working tree, checked out on a named
branch at the old value; join the task's branch there; run, on the joined tree, the checks judged
at `integration` or `both` of this task and of the tasks already landed, with those tasks as
members and the old value as base (§3); call `verify --run` on the folder this landing just
wrote, with the clone as `--workspace` and the joined commit's own tree id as `--tree` (§7), at `integration`, with `--tasks` set to this task and the tasks
already landed and with the same members and base; fetch the join commit into the repository; and
move the series branch only if it still has the old value. The clone is deleted only after
`verify` has answered and the join commit is fetched. The move is `git update-ref
refs/heads/<integration> <new> <old>`, with the full name of the branch. Measured on Windows on
2026-12-25: it moves the branch when the old value
matches, fails and leaves the branch alone when it does not, and a checked-out branch can be
detected beforehand. Not measured on Linux; the criterion below is its first run there. A landing
always writes its run folder, since it counts only what that folder holds, so the command does not
start when `record` is false (§5).

`${CONVOY_ORACLES}` is resolved once, when the command starts, and passed to every gate it runs
in a clone, because the default held-out folder is keyed by the folder name of the project
(`src/convoy/interface/gate_service.py:348-361`), which a clone does not share. The command
refuses to start when a check names the variable and nothing resolves it.

The command ends in one of five results, each with its exit code:

| Result | Exit code | When |
|---|---|---|
| `landed` | 0 | the series branch holds the join |
| `returned` | 1 | a conflict, or a `product` red at integration, which goes back to the implementer |
| `waiting` | 6 | a red of any other class, which follows §2's table, or a stop of §16 that waits for the owner; §15 adds a pending line of the additions record that parks the task |
| `moved` | 4 | the branch changed between judging and the move; the caller joins again |
| `refused` | 3 | a usage refusal, given with its reason: the series branch is checked out, or exists with no start recorded for this series, `${CONVOY_ORACLES}` resolves to nothing, the task's `branch` is not in the repository, `record` is false, or the gate the landing runs refuses; §15 and §18 add, for a landing that would make the run, a contract that `[branches].base` does not hold and additions of the last run that the contract does not hold |

An accepted red never lands here; §16 adds the setting that lets it.

`convoy land <series file> --close --workspace <repository>` is the closing run. On the final
tree of the series branch it runs every check judged at `integration` or `both` of every landed
task, names the `attempt`-only checks as not applicable, and calls `verify` the same way, with
`--tasks` set to the landed tasks. The base it passes is the start commit that
`refs/convoy/<series id>/start` records. With no landed task, as when every task was dropped, it
judges nothing, applies no `landing` and reports closed. It reports closed, with exit code 0, or not closed, with exit code 1 and the reason. After a
closing run that is green it applies `landing` (§16); with `local`, the default, it changes no
branch.
**Acceptance criterion:** the partial green of Context reproduced end to end: a task green on its own branch
whose held-out checks never ran on the joined tree is not landed until they run there, and is
`returned` when they are red; of two tasks, the first lands without the second's absence counting
as red, and the second's base is the series branch after the first; on both operating systems
two `convoy land` processes started on the same old value land one task and report `moved` for
the other; a commit inside a task's branch that carries another task's trailer does not make that
other task landed; in a repository where an earlier series landed a task `pr-1` on a branch of the
same name, a new series with a task `pr-1` is `refused` until its start is recorded, and after
that its `pr-1` is not landed; a series id with a slash in it is refused, with the id named;
`--close` on a series with no landed task reports closed and applies no `landing`; a landing
started from a folder whose `core.autocrlf` differs from the repository's lands a green task; a series
branch checked out in the repository, a task whose `branch` the
repository does not hold and `record = false` each end `refused` with exit code 3 and the reason;
a series file changed on the task's branch does not change what is judged; `--close` on a series
with one `attempt`-only check names it as not applicable; importing the gate service in a fresh
interpreter does not load `src/convoy/loop/`, and a test that follows imports fails if
`src/convoy/loop/` loads the frozen driver.

### §14 Records of a series, and what waits for an answer
Creates `src/convoy/loop/records.py` and registers its two commands in
`src/convoy/interface/cli.py`. This section builds the files and two commands; the loop
that drives them is §18. A series has one state folder per run, outside every clone the
implementer works in: `<series_state>/<series id>/<run id>/`, where `series_state` is `series/`
under convoy's home folder unless the account file moves it, the series id is made safe for a
path, and the run id is made when the series first starts. The records are append-only JSON Lines
files, each with one writing role. The loop's two files are in the run folder. Each role that
answers has a folder of its own beside the run folders, `<series_state>/<series id>/roles/<role>/`,
for `owner`, `check_author` and `operator`: it is made once for the series, and its lines say
which run they belong to. Every line carries `schema_version`, `run_id`, `event`
and the time; the first two are the stamps of ADR-0003. The files, fields and versions are listed
in `docs/design/02-formats.md`.

| File | One line per | Written by |
|---|---|---|
| `journal.jsonl` | step of the loop: series started (with the contract hash, the commit of `[branches].base` it was read at (§15), the operator's account, the barrier and, when the loop started it, the value of `--logins`, §18), task started, proof taken, harness launched (with the process id, its start time and its group or job), harness returned (with the cost it reported and the `cost_reporting` value, §17), gate judged (with the run folder of §5), landed, report, intent to apply an answer, notice sent, series paused, series resumed (with the value of `--logins`), additions dropped (§18), series closed | the operator's account, which runs the loop |
| `waiting.jsonl` | event of a waiting item: `opened`, `applied` or `withdrawn` | the same account |
| `roles/<role>/answers.jsonl`, one for each of `owner`, `check_author` and `operator` | answer to a waiting item that names that role | the account of that role, through `convoy answer` |
| `roles/check_author/additions.jsonl` | check added, sealed again, changed or removed, and requirement amended (§15) | the account of the role `check_author`, through the commands of §15 |

Appends take a lock on the file, as appends to the hook log do
(`src/convoy/interface/hook.py:1056-1076`). The lock file is made in the folder of the file it
guards, so an account needs to create files only where it may write.

A waiting item is how a task or a series is parked. Its `opened` line carries an id that is
unique in the run, the task, what it blocks, its kind, the question in one plain paragraph
written from a template per kind, the answers it accepts, the role that may answer, and pointers
to the evidence (run folders, paths, requirement ids). An item of kind `seal` also names the pinned files. One of kind `attempts` names the
head commit of the task's branch and the checks that are red; one of kind `protected` or
`base-tests` names that commit and the paths; one of kind `amendment` or `check-change` names the
id of the additions line it is about (§15). The kinds are a closed list:

| Kind | Opened when | Blocks | Who answers | Answers, and what the loop then does |
|---|---|---|---|---|
| `seal` | a red of that class (§2) | the task | check author | `retry`: judge again; `return`, offered only when a pinned file the red names lies in the tree and is not as the series branch has it: a new attempt whose brief names that file, for the implementer to put back; `drop`: drop the task |
| `stale`, `unproven`, `tree-changed` | a red of that class (§2); for `unproven` also a proof that is not valid before a launch (§18) | the task | check author | `retry`: judge again, or, when the item opened before a launch, take the proof again and launch when it is valid, and otherwise the answer is applied and a new `unproven` item opens; `drop`: drop the task |
| `killed` | `cap` or `silent` after the last repeat (§2) | the task | operator | `retry`; `return`: a new attempt whose brief names the limit; `drop` |
| `environment` | a red of that class (§2); a usage refusal of a gate or of `convoy land` (§18); a push that failed at the close (§16) | the series | operator | `resume`; `stop` |
| `attempts`, `claims`, `rejoins`, `interruptions` | that count ran out for the task (§18) | the task | owner | `more`: the count of the setting again; `drop`; for `attempts` also `land` when `land_accepted` is true (§16): the answer is the acceptance of the checks the item lists, at the commit it names, and the loop calls `convoy land` |
| `disputed` | a cannot-as-specified claim names a check (§17) | the task | check author | `uphold`: the claim is counted and a new attempt starts; `changed`: after the check was changed (§15), judge the task's commit again, or start a new attempt when the claim came with no commit; `drop` |
| `amendment` | a requirement is amended under `amendments = "park"` or `"notify"` (§15) | under `park` the tasks whose checks cover it; under `notify` nothing | owner | under `park` `accept` and `refuse`; under `notify` only `refuse` |
| `check-change` | a check in force is changed or removed under `check_changes = "park"` or `"notify"` (§15) | under `park` the tasks the check gates; under `notify` nothing | owner | under `park` `accept` and `refuse`; under `notify` only `refuse` |
| `protected`, `base-tests` | a task touched a protected path, or in-tree tests under `base_tests = "park"` (§16) | the task | owner | `allow`: call `convoy land` again, which lets the listed paths through at the named commit (§16); `return`: a new attempt whose brief names the paths; `drop` |
| `close-red` | the closing run is not green (§13) and does not count as closed (§16) | the series | owner | `retry`; `stop` |
| `limit` | `series_hours`, `spend_cap` or a usage wait ran out (§18) | the series | owner | `more`: the amount of the setting again; `stop` |
| `resume` | a process of the previous run could not be ended (§18) | the series | operator | `resume`; `stop` |
| `merged-tree` | after `auto-merge` the tree of `[branches].base` on the remote differs from the judged one (§16) | the series | owner | `stop` |

The operator's account is the one writer of `waiting.jsonl`. The loop opens items at each step
boundary and on resume. `convoy land` run by hand opens the item itself when it returns `waiting`.
It reads the answers of, and writes to, the newest run of the series that is not closed; with none
it makes a run folder first, with its "series started" line. A line of the additions record that
needs an item (§15) gets it from the loop at its next step boundary or on resume. With no loop
running it gets it from `convoy land` run by hand, which opens the items that pending lines need
before it judges, and returns `waiting` for a task such a line parks.

The state of an item follows from its lines: `open` after `opened`; `answered` once
the `answers.jsonl` of the role it names holds an answer for it; then `applied`; or `withdrawn`.
An answer in the folder of another role does not count. The only moves are open
to answered, open to withdrawn, and answered to applied. An item is withdrawn only when its cause
went away before anyone answered (the check was sealed again, say) or when the series is closed;
a paused series keeps its items open (§18).

`convoy waiting <series file>` lists the items of the newest run and their states, as text or
JSON: it is the list of what waits for an answer, and a status page kept by another tool reads it
or the files. It also lists each pending line of the additions record that has no item yet.
`convoy answer <series file> <item> --choice <answer> [--reason <text>]` appends
the answer, in the folder of the role the item names, with the account that wrote it. It refuses
an item that is not open, a choice the item does not accept and, under a contract, an account that
is not the one of the role the item names.
The answer reaches the loop as a record and not as a message: the loop reads the answers at each
step boundary and on resume, writes its intent to the journal, acts, and appends `applied`; an
intent with no `applied` after it is finished on resume, from git and the store. So no process
has to be alive for an answer to be given.

Four roles appear in these files. `owner` and `check_author` are the two accounts the contract
names (§15); the operator is the account that runs the loop; the implementer is
`implementer_account` (§11). The records module takes the accounts of the roles and the value of
`notice` as arguments; §15 and §16 connect them to their files. Under barrier `seal` all four are
usually one account, a role is recorded and not proven, and the loop makes the role folders. Under
`separate-user` the run folders can be written only by the operator's account, and each role's
folder only by the account of that role; those three accounts can read all of it, and the
implementer's account reaches none of it. An ordinary account cannot hand a folder to another
account, so under `separate-user` the role folders of a series are made once by whoever
administers the machine, as the implementer's user is. Each of the three accounts sets the same `series_state` in its own
`config.toml`, a folder all three can reach. A command that finds other permissions refuses.
In this series that layout serves `convoy answer`, the commands of §15 and a landing by hand: the
loop itself runs only under barrier `seal` (§18).

`notice` says when the owner is told about new items: at `each` one, or in one `daily` digest of
the open ones at the first step boundary of a day. Under both values a notice also goes out
whenever the series pauses or closes, with the reason and every open item not yet told.
`notice_command` says how: a command template run with the items as JSON on standard input. With
none set, the notice is the record itself and `convoy waiting`. A notice command that fails is
recorded in the journal and never stops the loop. convoy writes these files and no other
register: which tool keeps a view across series and programs is outside this spec, and such a
tool needs only the paths and versions above.
**Acceptance criterion:** through the records module and the two commands, with no loop: an item
opened for a protected path leaves one `opened` line whose question names the path, and `convoy
waiting` lists it as open; `convoy answer` with an accepted choice makes it answered, and a
second answer is refused, as is a choice the item does not accept; with the accounts of the roles
given by the test, under `separate-user` an answer by the check author's account to a `stale` item
is accepted and is in `roles/check_author/`, and the same answer from the operator's account is refused;
a withdrawn item refuses an answer; with `notice_command` set to a command that saves its input,
`daily` saves one input for three items opened on one day and `each` saves three, and a pause
saves one more, with its reason; every line of the record files carries `schema_version`, `run_id`
and `event`; a test fails when a file this section writes is missing from the formats document.

### §15 The series contract, its roles, and changes during a series
Creates `src/convoy/core/contract.py` and `src/convoy/core/policy.py`, and adds `[roles]`,
`[policy]` and `[in_force]` to the known tables in `src/convoy/core/spec.py`; changes
`src/convoy/interface/gate_service.py`, `src/convoy/interface/cli.py`,
`src/convoy/interface/seal.py`, `src/convoy/interface/proof.py` and
`src/convoy/loop/landing.py`. `policy.py` holds the loader of the
policy file that `[policy] file` names, here with two keys, `amendments` and `check_changes`; §16
adds the others. The contract of a series is one hash. It covers the whole of the tables `[gate]`,
`[harness]`, `[loop]`, `[requirements]`, `[roles]` and `[branches]`; `[governance]
timeout_seconds`; the fields of each `[[prs]]` table that §18 reads; every `[[checks]]` table by its
definition as §6 hashes it, pins and declarations included; and the content of the fingerprint file (§9), of the
policy file and of each task's prompt file. File contents are hashed with CRLF and CR read as LF,
as the gate hashes a series file today (`src/convoy/interface/gate_service.py:383`), so a checkout
gives the hash of the commit. Proofs are not part of it (§10).
`convoy contract show <series file>` prints it. The owner approves it once, before the series
starts; approval is the contract being on the main branch at the commit recorded when the series
starts.
The main branch is `[branches].base` as the repository that `--workspace` names holds it. Its
commit is written on the "series started" line (§14), and a series file that this commit
does not hold, at its path in the tree, refuses the start, and under a contract refuses a
`convoy land` that would make the run.
The loop reads everything it trusts from that commit: a task's branch never supplies
the series file, the policy or a pin. A command is under a contract when the series file it is
given has a `[roles]` table.

`[roles] owner` and `[roles] check_author` name two accounts. The owner approves the contract and
answers what is parked. The check author writes, seals, proves and amends held-out
checks, and is never the task's implementer. Under barrier `seal` a role cannot be proven, only
recorded (§14). Under `separate-user` a command under a contract refuses when either role is
`implementer_account`; under `seal` that rule is only recorded.

Changes during the series are lines of `additions.jsonl` (§14), outside the task clones, and the
loop judges with the contract plus the lines that count. At each step boundary it writes the
series, policy and fingerprint files in force, which are the contract's commit plus those lines, to
the run folder, and passes that series file to every gate, `verify` and `convoy land`. The file
in force is written as text, with every `${CONVOY_*}` reference as the author wrote it, so no
definition hash and no proof changes. It differs from the contract's file in three things only:
the checks that the lines that count added, changed or removed; `[policy] file` and
`[requirements] fingerprints`, which name the copies in the run folder; and a table that only
convoy writes, `[in_force]`, whose keys `series_file` and `policy_file` hold the paths the series
file and the policy file have in the tree, which are the paths §16 protects; `policy_file` is
absent when the contract names no policy file. A file with no `[in_force]` table is the contract's own
file, and a series is never started from a file that has one. Under a contract every command that
takes a series file judges with the definitions in force: `convoy gate`, the hook, `verify`,
`convoy land`, `convoy prove`, `convoy seal --during-series` and `convoy accept` apply the lines
that count themselves when they are given the contract's own file, so a landing by hand judges
with the same checks, and the same fingerprints (§9), as the loop. For that they read the
additions record, the answers and the open items of the newest run of the series. The reader that
decides which lines count lives in `src/convoy/core/contract.py`, which the gate service and the
loop both use, so the gate's modules still load nothing of `src/convoy/loop/`;
`src/convoy/loop/records.py` keeps the writers. A command whose account cannot read the state
folder, as the implementer's hook gate cannot under `separate-user`, judges with the contract
alone and says so in its verdict; so does any command that judges when the series has no run that
is not closed. A command that writes an additions line refuses when there is no such run: before
the first run a check is changed in the series file itself. A command that judges, lands or
writes an additions line, given the contract's own
file, compares its contract hash with the one on the "series started" line of that run and
refuses, naming both, when they differ. A `[policy] file` that is named and missing is a refusal. The check
author's commands write the lines and leave the series file alone: `convoy check add <series file>
<file>`, `convoy check change <series file> <check> <file>`, `convoy check remove <series file>
<check>`, and `convoy seal` (§8) with `--during-series` (a check sealed again, with its
new pins and the current fingerprints of what it covers). `<file>` holds one `[[checks]]` table.
An add or change line carries the whole definition of the check, pins and declarations included,
and the account that wrote it. `convoy amend <series file>
<register> [--outside-ok]` appends one amendment line for each requirement id whose fingerprint in
the register differs from the last one written for that id: the new fingerprint on the last
amendment line that names the id, whether that line counts, is pending or was refused, or the
contract's fingerprint when no line names it. So running the command again with nothing new
writes nothing, also while a line is pending and after one was refused. A line carries the
fingerprint in force, the new one and the hash of the register. A new line for an id whose earlier
line is still pending replaces that line, and its item is withdrawn. A line whose new fingerprint
is the one in force, as when the old text is put back, counts at once under every value of
`amendments`, opens no item, and withdraws the item of the pending line it replaces. An id added
to or removed from the register is a difference too: its line carries `none` as the fingerprint
in force or as the new one, and a check that covers a removed id is `stale` once the line counts
(§9). Only the lines of the run that is not closed are read, here and when deciding which lines
count; what the lines of a closed run ordered or left pending is not lost in silence, since the next start is
refused while the new contract does not hold it (§18). Each line of the additions
record carries an id unique in the series, and an `amendment` or `check-change` item names the id
of its line. Each amendment line also carries the hash of the register's text outside every requirement (§9).
`convoy amend` finds the ids as §9 says, with the pattern the contract's fingerprint file records.
When that file is absent or records no pattern, as one another tool wrote does (§9), the command
is a usage refusal that says so and writes nothing.
The command compares that hash with the one on the last amendment line, or, with none, with the
one the contract's fingerprint file records. When it differs, text outside every requirement
changed: the command exits non-zero and writes nothing, whatever lines it had to write, as
`convoy fingerprint` does (§9), unless `--outside-ok` is given. With it the command writes its
lines and, when it has none to write, one line that names no id and carries the new hashes; that
line counts at once and changes no fingerprint. No label is trusted: an amendment is a change of requirement exactly when a
fingerprint changes, and it counts for the ids it names.

Whether a line counts is decided by a program:

| Line | Rule |
|---|---|
| a new check under a name no check in force has | counts at once |
| a new seal of a check that is `stale` when it is sealed | counts at once |
| any other change to a check in force, from the contract or from a line that counts, or its removal, whatever its direction | follows `check_changes`: under `park` a `check-change` item is opened and the line counts when the owner accepts; under `notify` the same item is opened, blocks nothing and accepts only `refuse`, and the line counts at once |
| an amendment whose new fingerprint is the one in force, or that names no id | counts at once and opens no item |
| any other amendment | follows `amendments`: under `park` an `amendment` item is opened and the line counts when the owner accepts; under `notify` the same item is opened, blocks nothing and accepts only `refuse`, and the line counts at once, the check author's writing being the ruling; under `proceed` it counts at once and is only recorded |

While a line is pending, the tasks whose checks cover the requirement, or that the check gates,
are parked on its item, and the other tasks go on. With no loop running, `convoy land` run by hand
opens that item and returns `waiting` for such a task (§14). When an amendment counts, the current
fingerprint of its requirement changes, so the checks that cover it are `stale` (§9) until the
check author seals them again, which counts at once. A refused line never counts: the old
fingerprint or the old check stands, in the loop and in a command run by hand alike, since under a
contract no command reads the register (§9). Under `notify` the owner may still refuse a line afterwards
with `convoy answer`; it stops counting from then on, and the item lists the tasks landed under
it. While the item is unanswered the line counts, and the item stays open until the series closes,
which withdraws it. An amendment whose requirement no check covers changes nothing a program can
see: it is recorded with an advisory in the journal and in the notice, and is the drift named in
the Non-goals. A task already landed is not reopened by an amendment; the check sealed again judges
the final tree in the closing run (§13).

The cost of the two defaults, estimated on one real series whose specification was amended often: with `park` for both, the owner is asked about
eight times a day, six of them for amendments. The estimate counted amendment lines and loosened gates only; this rule parks per requirement and in
both directions, so the numbers are an estimate. The shipped default stays `park`, and
a series may set both to `notify`.
**Acceptance criterion:** with no loop: `convoy contract show` gives another hash when a pin, a
role, the value of `barrier`, a task's prompt file or a byte of the policy file changes, and the
same hash after a proof is taken; over a fixture of additions lines, for which the records module
opens the items, the rule table gives its answers: a new check counts, a raised time
limit and a changed command of a contract check each open a `check-change` item, pending under
`park` and counted at once under `notify`, where the item blocks nothing and accepts only
`refuse`, a later change to a check the additions record added follows the same rule, and a new
seal of a `stale` check counts while a second seal of the same check, no longer `stale`, follows
`check_changes`; `convoy waiting` lists a pending line that has no item yet; `convoy check change`
writes one line with the whole definition and leaves the series file as it was; `convoy amend` on
a register with one changed requirement writes one line with both fingerprints, and under the three
values of `amendments` that line is pending, counted with an item open, or counted with none; a
refused amendment leaves the fingerprint as it was, and one refused after it counted under `notify` stops counting; over a synthetic fixture of amendments, some that change
the text of a requirement and some that only add a note as an item or a paragraph of its own, the
fingerprint rule marks exactly the first kind; `convoy amend` on a register whose only change is
such a note exits non-zero and writes no line, with `--outside-ok` it writes one line that names
no id, and a second `convoy amend` with nothing new then exits 0 and writes none; the definition
hash of a check that names `${CONVOY_ORACLES}` is the same in the contract's file and in the file
in force; `convoy gate` given the contract's own file runs a check that an additions line added,
and one run by an account that cannot read the state folder says in its verdict that it judged
with the contract alone; a series file with an `[in_force]` table is refused as a contract;
`convoy amend` after one edit that changes a requirement's text and appends a dated line outside
every requirement writes nothing without `--outside-ok`;
`convoy amend` run again with nothing new writes no line while the first line is pending, and
none after it was refused; a second amendment of one requirement while the first is pending
leaves one open item, which names the id of the newer line; `convoy gate` given a contract's file
whose hash is not the open run's is refused with both hashes named, and one given the contract's
file from a checkout with `core.autocrlf` on is not; after a refused or a pending amendment,
putting the old text back and running `convoy amend` leaves no open item and parks no task; a
requirement removed from the register gives a line with `none` as its new fingerprint; `convoy check change` with no
open run is refused; a
refused amendment whose edited text is still in the register leaves the checks that cover it
current in a gate run by hand.

### §16 Policy and protected paths
Changes `src/convoy/core/policy.py`, created in §15, which gains the other policy keys, and
`src/convoy/loop/landing.py`, which gains the rules below. The policy is a data
file in the contract, named by `[policy] file`; with none, the shipped defaults apply. It carries
the stamp, refuses an unknown key and joins the two-way test (§1). `convoy land` reads it from
the caller's copy, as it reads the series file (§13).

`protected` is a list of path globs and of file-and-key pairs, shipped as an editable default:
the series file and the policy file where they are in the tree; pinned files inside the tree (by
hash, not by diff); CI configuration; hook and harness settings folders; the keys of
`pyproject.toml` that configure lint, types, the test runner and coverage; the standalone files
that do the same (`ruff.toml`, `.ruff.toml`, `mypy.ini`, `pytest.ini`, `tox.ini`, `setup.cfg`);
and the `scripts` table of `package.json`, from which convoy's own scaffold builds blocking
checks. A task whose diff against its base touches one gets the result `waiting` with kind
`protected` from `convoy land`, whatever its verdict. Entries that no program can apply, such as
"code that decides permissions", are not in the list; the operator adds the paths. A lockfile
change is not protected by itself.

The answer `allow` to a `protected` or `base-tests` item (§14) covers the paths the item lists, at
the head commit of the task's branch the item names. `convoy land` reads it from the answers; with
any other commit or path the result is `waiting` again. The checks are still judged and must be
green.

`tests` is the list of globs that says which files are in-tree tests, fixtures and `conftest.py`
files included, with an editable default: `tests/**`, `test/**`, `**/test_*.py`, `**/*_test.py`,
`**/conftest.py`, `**/*.test.*`, `**/*.spec.*`, `**/__tests__/**` and `**/fixtures/**`.
`base_tests` covers them: the in-tree suite is a
blocking judge the implementer can edit, so a file that matches `tests`, existed at the task's
base and was changed or deleted is, as set, reported (in a field of the landing result, which
the loop copies to a journal line), parked (kind `base-tests`) or ignored.

`land_accepted` says whether a task with an accepted red may land (§7). When it is false, an
accepted red does not land. When it is true, who holds the roles decides what counts as the
acceptance. Under a contract it is the owner's `land` answer to an `attempts` item (§14), which
names the head commit of the task's branch and the checks the item lists. `convoy land` then joins,
judges at `integration`, counts a red of those checks on the joined tree of that commit as
accepted, returns the task for any red the item did not list, and records in the store the key the
acceptance was applied to. Outside a contract, where one account holds every role, it is a line
that `convoy accept` wrote (§7) for the joined tree's key; `convoy accept --run <folder>` takes the
keys from the run folder of an earlier landing. Under a contract a line that `convoy accept` wrote
does not count, and the command says so when the series file has a `[roles]` table.

An accepted check of a landed task stays accepted for that series while its definition is
unchanged: later landings and the closing run list it as accepted, and a closing run with only
green and accepted checks (`verify` exits 5) counts as closed. The mechanism is the store: for
each later joined tree, and for the final one, `convoy land` writes an acceptance line under that
tree's key which names the first one, so `verify` finds it under the key it computes. The limit of
this is stated: the
acceptance is of the check, so a different failure of the same check on a later tree is not seen.

`landing` says what follows a closing run that is green or counts as closed (§13). It is a
`[landing]` table of the policy file from remote URL to value, with `local` for any repository not
listed: `local` leaves the series branch in that repository, with its verdict, for the operator to
push; `pr` pushes it and opens one pull request; `auto-merge` merges it. `convoy land --close`
applies the value, and the series is recorded as closed only after that. `pr` and `auto-merge` act
only after such a closing run, and need a push credential, so under barrier `seal` they are refused
unless `allow_push_under_seal` is set. `auto-merge` is refused where the remote offers no way to merge
only an up-to-date branch (a rule that requires it, or a plain non-forced push); after a merge
the tree id of `[branches].base` as the remote then holds it, fetched for this, is compared with
the judged one. A difference, or a push that failed,
makes `--close` report not closed, and the series pauses before it closes: on a `merged-tree` item
for the difference, on an `environment` item for the push.
**Acceptance criterion:** through `convoy land`: a task that loosens the test runner's options in
`pyproject.toml`, or edits `ruff.toml`, gets `waiting` with kind `protected` and the path named,
and one that adds a dependency lands; a landing given the file in force gets `waiting` with kind
`protected` for a task that edits the series file in the tree, and for one that edits the policy
file in the tree; with no loop running, a check
changed under `check_changes = "park"` gets its item from `convoy land`, which returns `waiting`
for the task the check gates, and the change counts after `accept`; after `allow` that first task lands when its checks are green,
is `returned` when one is red, and is `waiting` again once its branch has another commit; a task
that replaces the body of an existing test, or
edits a `conftest.py`, lands with the file in the report under the default, and gets `waiting`
under `base_tests = "park"`; over an `attempts` item the records module opened, a task with an
accepted red lands only with `land_accepted` true and the owner's `land` answer, and is `returned`
when a check the item did not list is red; the next task then lands and `--close` reports closed,
both listing that check as accepted; with no policy file the defaults apply, and a closed
series stays `local` with no credential used, as does one whose remote the `[landing]` table does
not list; `pr` under barrier `seal` is refused without
`allow_push_under_seal`; `auto-merge` against a repository whose rule is not strict is refused;
`pr` after a closing run that was not green does nothing, and a push that fails reports not closed;
a policy file with an unknown key is refused.

### §17 What a harness must return
Creates `src/convoy/loop/harness.py`. Outside `src/convoy/loop/` it changes only
`src/convoy/core/spec.py`, which gains `[harness]` and `[loop]` among the known tables, with the
`[loop]` keys this section reads: `session_seconds`, `session_silence_seconds`, `spend_cap` and
`unmetered_harness`. The loop
launches one harness per series through the `[harness]` table of the series file: `command`, a
launch command template; `model` and `effort`, passed to it; and `cost_reporting`, which says
what the cost the harness reports is. Its values are `billed`, money charged; `equivalent`, a
list-price figure for a subscription seat, which is what the installed Claude CLI returns as
`total_cost_usd` (`src/convoy/core/telemetry.py:320-327`); and `none`. It has no default: a
series file without it does not start, and the refusal names the key. No harness is named in
code. The harness gets a brief, a clone and its limits. It must return, in a documented format:
commits on the task's branch; an event stream used as a sign of life; a final claim among done,
cannot-as-specified (with the check it disputes, if any) and gave-up; its cost, as
`cost_reporting` says; and a usage-limit signal with a reset time, when it has one. Only a
`billed` cost counts against `spend_cap`. An `equivalent` figure is recorded in the journal and
counts against nothing. A harness with `none` follows `unmetered_harness`. One session is bounded
by `session_seconds` and `session_silence_seconds`, under the process control of §4.

| What the harness returned | Next step |
|---|---|
| done, with commits | judge at `attempt` |
| done, or exit code 0, with no commit | "no artifact": the attempt is spent and a new one starts |
| cannot-as-specified that names a check | the attempt is spent, and a `disputed` item (§14); the claim is counted only when the answer is `uphold` |
| cannot-as-specified that names none | the attempt is spent, the claim is counted and a new attempt starts; when `cannot_claims` runs out, a `claims` item |
| gave-up, or the process ended with none of these | the attempt is spent and a new one starts |
| killed by `session_seconds` or `session_silence_seconds` | the attempt is spent and a new one starts |
| a usage-limit signal | wait until the reset time, at most `usage_wait_hours`, with no attempt spent; after that, a `limit` item |

**Acceptance criterion:** with a fake harness driven through this module: one that commits and
reports no cost under `cost_reporting = "none"` runs under `time-only` and is refused under
`refuse`; a series file with no `cost_reporting` is refused with the key named; an `equivalent`
cost of any size leaves a `spend_cap` of 0 untouched, and a `billed` cost above the cap is
reported as over it; exit code 0 with no commit is recorded as "no artifact"; a session silent
past its limit is killed and reported so; each row of the table gives its named next step;
`convoy gate` still loads a stamped series file that has a `[harness]` and a `[loop]` table.

### §18 The serial loop
Creates `src/convoy/loop/serial.py`, and adds the other keys of `[loop]` to
`src/convoy/core/spec.py`. One task at a time, in dependency order, each based on the
series branch. `convoy loop <series file> --workspace <repository> [--logins removed|watched]
[--drop-additions]`
starts a series or resumes it.

What it reads. From the series file at the contract's commit (§15): `convoy_schema`; `[series]
id` and the spec pin; `[branches] base` and `integration`; of each `[[prs]]` table `id`,
`branch`, `prompt`, `phase`, `depends_on` and `ungated`; `[paths] prompts`, the folder that holds
each `prompt`, relative to the series file and read at the contract's commit; `[[checks]]`;
`[governance] timeout_seconds`; and the tables `[gate]`, `[requirements]`, `[roles]`, `[policy]`,
`[harness]` and `[loop]`. It ignores `[paths] outputs`, the other `[governance]` keys, the `model`,
`tier` and `effort` of a task, and `[review]` with its `max_fix_attempts`: those stay the frozen
runner's, `attempts` is the loop's count, and `convoy validate` says so for a file that sets both.
A file that has a `[harness]` table may omit the keys the loop ignores; the loop and `convoy
validate` accept it without them, which changes `src/convoy/interface/cli.py`. One file does not
serve both drivers: the `convoy_run` tool asks for absolute `[paths]`
(`src/convoy/interface/mcp/server.py:334-337`), and the loop refuses them, because it reads the
prompts at the contract's commit. A missing required key refuses the start and names the key. The
start is also refused when the contract is not on
the main branch (§15), when the barrier is `separate-user` (see Credentials below), when a
blocking check has `phases` that no task declares (§7), when a task
that does not state `ungated` has no blocking check judged at `integration` or `both`, with the
task named, since its landing would be refused (§3), when the series branch exists with no start
recorded for this series id, with the `git update-ref` line that adopts it (§13), when the
start makes a new run and the contract's fingerprint file records a register that can be read and
whose hash is not the one
recorded, with the register named (§9; a resume makes no such test, since an amendment edits the
register), when
`[paths] prompts` is an absolute path, when a held-out check has no `repair_hint` under `hint`
(§11), when `${CONVOY_ORACLES}` is named and nothing resolves it (§13), when `cost_reporting` is
`billed` and `spend_cap` is 0, when barrier `seal` is set and `--logins` is not given, and when
another loop holds the lock of this series: one loop per series. The lock file is in
`<series_state>/<series id>/`, above the run folders, and is taken before a run is chosen or made.

Starting. The loop resumes the newest run of this series id when that run is not closed and has
this contract's hash. When the run is not closed and has another contract hash, the start is
refused, naming both hashes, until the operator closes the run with `convoy loop <series file>
--workspace <repository> --close-run`. Otherwise the loop makes a new run folder (§14).
A start that makes a new run reads the additions record of the newest earlier run of this series id
(§15) and takes, for each check name and each requirement id, the last line that counted there
or, when a later line was still pending as the run closed, that line, since closing withdraws
its item; one run is enough, because its own start held or dropped what came before it. The start
is refused while one of those lines has an effect the new contract does not
hold: a check added, changed or sealed again whose definition, pins included, is not the
contract's; a check removed that the contract still has; an amendment whose new fingerprint is
not the one in the contract's fingerprint file. The refusal names each check and each
requirement id, and `--close-run` prints the same list when it closes a run, against the
contract at the current commit of `[branches].base` (§15). With
`--drop-additions` the start goes on and the journal records the list as dropped.
Where `convoy land` run by hand would make the run (§14), the same test applies: this section
changes `src/convoy/loop/landing.py` so that `convoy land` takes `--drop-additions` and, without
it, ends `refused` with the list. Before the first proof it creates
the series branch, when that is absent, and its start ref, with the function `convoy land` uses
(§13).

For each task: take the proofs the task needs (§10), with `convoy prove --commit` at the current
commit of the series branch, from the repository `--workspace` names and never from an attempt
clone;
a check with no proof, one of whose tasks has already landed, is proven where and when §10 says;
when a proof is not valid, open the `unproven` item (§14) before any harness is launched,
with no attempt spent; launch the harness and read its return
(§17); judge at `attempt`. A task with no blocking check judged at `attempt` skips that gate and
goes to `convoy land`. When every red is `product`, start a new attempt with the repair
brief. On a red of another class, follow §2's table. On green, call `convoy land` (§13, §16) and
act on its result: `landed`; `returned`, a new attempt, which also counts against `rejoins`;
`moved`, a new join, which counts against `rejoins`; `waiting`, an item of that kind; `refused`, an
`environment` item. A usage refusal of a gate or of `convoy land` pauses the series on an
`environment` item whose question carries the refusal text; no attempt is spent on it. When the
definition of a check of new behaviour changes, its proof is void, and the loop takes it again at
the base commit the earlier proof recorded, before the check is next judged, whether or not its
task has landed. The next step is always decided by these tables; a model's opinion of a red is a
label in the report. A task whose dependency is parked is not started and is listed as waiting on
that task; the question of an item that offers `drop` names the
tasks that depend on the task, and they are dropped with it.

Where an attempt works. Each attempt works in a new clone made from the repository, on the task's
`branch`. The clone holds only the series branch and the task's branch. It is made by fetching
those two branches through git's transport, never by copying or linking the object store, so a
commit reachable from neither, such as a `good_ref` (§10), is not in it; this is not measured, and
the criterion below is its first run. Under barrier `seal` the implementer can still read the
operator's repository, as the Non-goals say. A repair attempt starts from the previous attempt's commits. An attempt after a conflict
starts from the current series branch, with the task's branch available. When the harness returns
commits, the loop fetches them into the repository as the task's `branch`, replacing it, and the
gate judges that commit in a new disposable clone at it, never in the harness's own clone, so a
file the harness left uncommitted is not judged; the documentation says that a check must be able
to prepare itself in a clean clone. The value of `${CONVOY_ORACLES}` resolved when the loop
starts is passed to that gate and to every proof, as `convoy land` passes it to the gates it
runs (§13), since the default held-out folder is named after the workspace folder.

What counts. An attempt is spent when its harness session starts, wherever the red before it
appeared, except one that is interrupted or stopped by a usage limit. A claim also spends its
attempt, and a disputed claim is counted only on `uphold`. A count runs out when it would pass the
setting, and the task is then parked on the item of that count (§14).

Pausing and closing. The series pauses when no task can start; when `series_hours` of running
time, counted across resumes, `spend_cap` or a usage wait runs out; or on
`convoy loop <series file> --pause`, which leaves a request file in the run folder that the loop
reads at the next step boundary. The spend cap is tested between sessions, so one session may pass
it, and the answer `more` to a `limit` item grants the setting's amount again.
A paused series keeps its items open, sends a notice (§14), ends its process, and resumes when
the loop is started again. The series closes when every task is landed or dropped, the
closing run (§13) is green or counts as closed (§16) and `landing` has been applied, or when an
answer is `stop`; the "series closed" line is written then, or by `--close-run`, and closing withdraws the open
items.
`--close-run` closes a run as well: it first does to the processes still alive and to the
interrupted attempt's clone what a resume does (below), then writes the "series closed" line and
withdraws the open items. It takes the lock of the series first and is refused while a loop holds
it; when it cannot end a process it names the process, exits non-zero and leaves the run open.
`spend_cap` and `series_hours` count over every run of the series id,
as the records of the earlier runs hold them, so a new run starts with what those runs spent.
A series with no landed task closes with nothing judged and no `landing` applied (§13). Any other closing run pauses the series on a `close-red` item, and a failed push or a
difference after a merge pauses it on the item §16 names. The result reports the work on the
series branch also when the series paused early.

Resuming. Each harness session runs under the process control of §4, tied to the loop, and its
journal line records the process id, the start time and the group or job (§14), because a
process id alone can be reused (`src/convoy/interface/proc.py:102-115`). On resume the loop reads
git, the store and the journal, which holds what those two cannot tell. It ends any process of
the previous run that is still alive, and pauses on a `resume` item when it cannot. It deletes
the interrupted attempt's clone and takes none of its commits. It records that attempt as
interrupted, which spends no attempt and counts against `interruptions`. Then it opens a new
clone.

Credentials. With the defaults (barrier `seal`, `local`) the loop needs no credential and starts
on an ordinary installation. In this series the loop runs only under barrier `seal`: a start with
`barrier = "separate-user"` is refused, and the refusal says so. The gate, the hook, `verify` and a
landing by hand do work under `separate-user` (§11), but nothing here makes the loop start the
harness as `implementer_account`, checks which account the harness runs as, says who owns the
attempt clone, fetches from a clone another account owns, or ends another account's process. A
verdict that named `separate-user` while the harness ran as the operator would claim a barrier
that was not there. That work is a later series (Non-goals), and the implementer's user is its precondition. Under barrier `seal` the implementer runs as the operator's account
and can use any login of that account that is within its reach; convoy does not detect that. So
an unwatched run under barrier `seal` has a stated precondition, which the "series started" or "series resumed" line of each start of
the loop records as the operator declared it: the logins of that account that can push or publish are
removed for the run, or someone watches it. The operator declares the first with `--logins
removed` and the second with `--logins watched`. Running unwatched with a push credential within
reach is not offered by this series. It waits for the later series that runs the loop under
`separate-user`, and for two things not built here, a separate
operating-system user for the implementer and a machine account for pushes.
**Acceptance criterion:** with a fake harness, deterministic tests cover: a red-then-green repair
that starts from the first attempt's commits and lands; exhausted attempts opening an `attempts`
item, and `more` given through `convoy answer` granting them again on resume; a task parked by a
protected path that lands after `allow`, and one that is dropped together with its dependent after
`drop`, each item ending `applied`; an implementer that always answers cannot-as-specified ending on
a `claims` item; a gate with one `product` red and one `seal` red parking the task with no
repair attempt; kill-and-resume during an implementation, on both operating systems, with no
second writer in a clone, the earlier process ended and the attempt recorded as interrupted; a second loop on the
same series refused, also when both make their first start at once; an amendment made with `convoy
amend` during the series under `park`, where the task whose check covers it parks, `accept` makes
that check `stale`, sealing it again voids its proof, the loop takes the proof again with no stop,
and the task resumes and lands, while a task that covers nothing went on meanwhile; a gate that
ends in a usage refusal pausing the series on an `environment` item with the refusal text and no
attempt spent; a start refused under barrier `separate-user`, under barrier `seal` without `--logins`, for a task whose only blocking check is judged at `attempt`, with a `billed` harness
and a `spend_cap` of 0, with an absolute `[paths] prompts`, and with a series branch that exists
with no start recorded, and with a register edited after the contract's fingerprint file was
written; a series paused after an amendment resuming with the edited register in place; the
series branch and its start ref present before the first proof; the proof of the
second task's check recording the commit of the series branch after the first landing, while the
repository has another branch checked out; a start after `--close-run` refused, with the check
named, when a check added during the closed run is not in the new contract, and going on with
`--drop-additions`; a task whose check of new behaviour already passes on the base opening an
`unproven` item with no harness session started, and `retry` on that item, after the check is
corrected, taking the proof and starting the first session; a check added and then sealed again
during a closed run, whose last definition is in the new contract, starting with no
`--drop-additions`, and a check added and then removed, absent from the contract, too; `convoy
land` that would make the run refused on the same list; a check change left pending when the run
was closed named at the next start; with a `billed` fake harness, what was spent before
`--close-run` counted against the cap of the next run; an answered `retry` whose proof is still
not valid opening a new `unproven` item; a check of new behaviour added after its first task
landed proven at the first parent of that task's join commit, before the closing run when no
task is left to start; a resume writing a "series
resumed" line with the value of `--logins`; a fake harness that leaves a needed file
uncommitted getting a red at `attempt`; a disputed claim with no commit answered `changed`
starting a new attempt; a start with `base = "convoy/base"` and the contract only on another
branch refused; a
task whose only blocking check is judged at `integration` going to `convoy land` with no gate at
`attempt`; in an attempt clone, `git cat-file -t` failing for a commit reachable from neither
branch; a changed cap or `cost_reporting` giving another contract hash, and the
start refused with both hashes named until `--close-run`; `--pause` read at the next step boundary;
with no policy file and no credential, a series that closes to a local series branch, its "series
closed" line written after `landing` was applied; and a series paused by `series_hours` that sends
a notice and resumes with its items open. Running a past wave again is a
measurement under a plan frozen beforehand, not an acceptance criterion.

## Requirements ledger

| Order | Requirement | Disposition |
|---|---|---|
| RR-01 | convoy is the tool for long development that no human reviews, led by deterministic gates and open to several models | §1 to §18 for one task at a time and one harness per series; DEFERRED for several models in one cycle — the later series, decided after the measured series |
| RR-02 | the gate stays usable on its own by any harness | §1 to §11; invariant gate-does-not-import-loop |
| RR-03 | the machine that drives unattended development is taken up again | §12, §13, §14, §18; the scheduler is DEFERRED — the later series |
| RR-04 | harnesses plug into it | §17 (a launch command template and a documented return format, no harness named in code); the table of harnesses is DEFERRED — the later series |
| RR-05 | one cycle can use several harnesses and several models | DEFERRED — the later series |
| RR-06 | gates are mainly deterministic, with room for checks made by a model where they fit | §2 to §11 for the deterministic gate; LLM checks are DEFERRED — a later series, with authority observe or park |
| RR-07 | the set of gates is open: a new one can be added when it is needed | §10 (a new check arrives with its proof), §15 (a new check enters through the additions record) |
| RR-08 | whether convoy ships a set of standard, configurable gates | DEFERRED — a default catalogue is not built by these two series; it waits for the later series that adds LLM checks, and until then `convoy gate --init` scaffolds what it does today |
| RR-09 | the planning tool helps where it can | §9 (the fingerprint file; a planning tool may emit it, later) |
| RR-10 | judges of different model families, against bias | DEFERRED — the judge-family rule is a setting of the LLM checks' series |
| RR-11 | it runs on any operating system; Windows is no limit | §4 (OS adapter, CI on both systems, the machine folder per operating system), §5 (a store per account, in a documented place per system), §6 (platform in the key) |
| RR-12 | a rule is configurable, with the recommended value as its documented default | the Settings table and the two lists after it, checked by §1's test; three invariants listed apart |

## PR ↔ section manifest

One PR per section, in build order. "In part" marks a section of which the merged construction
(released in 0.21.0) delivered a piece that its own text states; what remains is the task, and no section left
the series.

| PR | Implements section | One concern? |
|---|---|---|
| A-01 | §1 (in part) | yes |
| A-02 | §2 (in part) | yes |
| A-03 | §3 | yes |
| A-04 | §4 (in part) | yes |
| A-05 | §5 (in part) | yes |
| A-06 | §6 (in part) | yes |
| A-07 | §7 (in part) | yes |
| A-08 | §8 (in part) | yes |
| A-09 | §9 | yes |
| A-10 | §10 | yes |
| A-11 | §11 | yes |
| B-01 | §12 | yes |
| B-02 | §13 | yes |
| B-03 | §14 | yes |
| B-04 | §15 | yes |
| B-05 | §16 | yes |
| B-06 | §17 | yes |
| B-07 | §18 | yes |

## Close-out acts

| Act | Execution | Step | Precondition |
|---|---|---|---|
| Accept the ADR of §12, which also amends the closing clause of ADR-0011 | owner | operator | series A merged |
| Accept the three invariants that are not settings | owner | operator | done: accepted on 2026-12-25 (Open questions) |
| Accept the exception paragraph series A adds to ADR-0011 (§2), in its full wording | owner | operator | done: accepted in its full wording on 2026-12-27 (Open questions, 3); the exception itself was accepted on 2026-12-25 (Open questions) |
| Emit requirement fingerprints from the planning tool | owner | operator | §9's file format documented |
| Run `convoy machine init` on each machine | owner | operator | §4 released |
| Declare, with `convoy loop --logins removed` or `--logins watched`, that the account's push logins are removed or that someone watches the run (§18) | owner | operator | each start of the loop under barrier `seal` |
| Create the machine account for pushes, and list the repositories where `auto-merge` is allowed in the `[landing]` table of the policy file (§16) | owner | operator | before `pr` or `auto-merge` is used |

## Definition of Done (this spec)

- Series A is accepted when the cases of Context its sections name are reproduced against the built
  gate, re-expressed with this spec's keys: §2 (a
  killed check is never merged, and a red that is not `product` is not the implementer's to
  repair), §3 (a scope check green on a joined commit), §4 (a gate that waits for the slot is not
  killed for the wait), §5 (a first-line failure stays readable), §6 (equal trees give one key),
  §7 (5 of 33), §8 (a seal difference, re-expressed with `pins`, is class `seal`), §9 (an
  amendment marks its checks stale).
- Series B is accepted by §13's end-to-end criterion, §14's records criterion and §18's
  deterministic tests; the live wave is a measurement with a plan frozen before it runs.
- Every criterion that names an operating-system mechanism passes on Linux and on Windows.
- Generated or mirrored artifacts downstream: the series-file documentation and its three lists,
  the scaffold defaults, the MCP tool descriptions and the parameters of the `convoy_gate` tool
  (§3), the skill text and the workflow recipe that describe what the gate writes, the envelope's
  brief form, the hook log record, the contract surfaces of `railform.toml`, and the formats
  document's lists of record files and exit codes.
- The repository's own release conditions (changelog entry and release notes in the wave).

## Open questions

Answered by the maintainer on 2026-12-25:

1. What happens during a series when a requirement is amended (`amendments`) and when a check in force is changed or removed
   (`check_changes`), both in §15: the shipped default of both is `park`, and `notify` is there for a series that prefers to be told once a
   day and to refuse afterwards. The estimated cost is in §15.
2. The three invariants that are not settings are accepted.
3. ADR-0011 gains one more exception, for what series A changes in the frozen runner (§2, §3 and Invariants touched). Its full wording
   was accepted on 2026-12-27.
4. An unknown key or a wrong value in the machine file is an advisory; of the three files beside the series file, only the account and
   policy files refuse (§1).
5. Of the environment a series file declares, only the names enter the key and the hash of a check's definition. A changed value that is no
   secret, such as a locale, then goes unnoticed too (§6).
6. `convoy verify` ships first with the rule released in 0.21.0, and §7 makes it stricter later.

Decided on 2026-12-27 during the work, and open to the maintainer's veto:

7. Two guards of the merged `convoy verify` stay: a green counts only for the folder that was judged, and a red on one platform is not hidden by
   a green on another (§6, §7).
8. A gate file with a top-level `check` table is refused, stamped or not (§1).
