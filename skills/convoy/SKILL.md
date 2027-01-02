---
description: >-
  Two separable capabilities, dispatched separately. (1) Execute an already-settled plan of
  two or more PR-sized changes as a governed, measured series — a coding agent driven
  through each task in dependency order under a per-role budget, each result gated
  deterministically, repaired on a red gate, the green branches integrated, and a per-spawn
  economy plus gate summary read back. The trigger is the plan, not convoy's own file: use
  when a spec, plan or PR manifest already names two or more PR-sized changes; when a wave
  is about to be implemented PR by PR and someone will want to price or audit it; when the
  work is hours nobody intends to sit through; when a series.toml exists, or wants
  scaffolding with `convoy_init`. (2) The deterministic gate STANDALONE — `convoy gate` /
  `convoy_gate` run a series' checks against a workspace once, no spawn, no orchestration:
  use whenever work is implemented outside convoy (direct agents, subagent dispatch, a
  hand-written branch) and its verification should not be the implementer's own
  self-report — judge and defendant must differ. Rejecting the runner does not mean
  rejecting the gate; evaluate the two separately before dispatching around convoy
  entirely. Not for a single quick edit or one-shot task with no verification stakes —
  that is a direct agent turn; not for human-in-the-loop PR review — that is the normal
  Claude Code workflow; not for writing the spec or deciding what to build — convoy
  executes a plan, never authors one.
---

# convoy

This document describes convoy `0.21.0`, locked to `.claude-plugin/plugin.json` by
`tests/test_manifest.py::test_versions_are_locked` — a served-versus-installed skew
then costs a glance at this line rather than a walk through the plugin cache.

convoy runs a **governed, measurable multi-PR series**. You give it a series
(PR-sized tasks with dependencies, a base branch, per-role budgets, and a
quality gate); it drives a coding agent to implement each PR in dependency order
under budget, gates the result against the series' checks, repairs on a blocking
failure, integrates the green branches, and records **per-spawn economy** (tokens,
turns, cost, duration) as an append-only, versioned trace. It is headless —
fire-and-walk-away, no human checkpoints.

The gate is the half under development. The runner is frozen: it works as documented here and
takes only security fixes, fixes for defects that corrupt data or a workspace, the replacement
of a legacy floor model id, the removal of its parts, two defects in how a spawn ends at its
timeout, and what one series of gate work changes in the run
([ADR-0011](../../docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md)).

The plugin exposes four MCP tools:

- **`convoy_run`** — run a series (or, with `dry_run`, pre-flight it for free; or,
  with `detach`, start it and get a handle back at once).
- **`convoy_gate`** — run the series' `[[checks]]` against a workspace once, no
  spawn and no git mutation: the deterministic gate standalone, for verifying work
  produced outside convoy (see "The gate without the run" below).
- **`convoy_init`** — scaffold a runnable starter series to adapt or smoke-test.
- **`convoy_status`** — ask a run how it is doing, including one still in progress
  and one this server never started. Reads the ledger only: no spend, no state, no
  touch on the workspace, so polling is cheap and safe.

A run **spends real model budget** and takes minutes to hours — it spawns a
subprocess `claude -p` per PR. Always `dry_run` first (free, no side effects),
then drop it for the real run. Because a real run is that long, do not hold a
blocking `convoy_run` open for it: pass `detach: true` and poll `convoy_status`
with the `run_id` it returns.

## Arguments

### `convoy_run`

- `series_file` (required) — absolute path to the series.toml to run.
- `workspace` (required) — absolute path to the git repository to operate in (the
  scored tree). The series is staged on its base branch here; each PR's branch and
  the integration branch are created in this repo. It must be an existing git repo
  whose current/base branch matches the series' `[branches].base`. **Do not write to
  this repository while the run is live**: convoy moves `HEAD` between branches for the
  duration, so a commit made from another session lands on whichever branch is checked
  out at that instant rather than the one you meant.
- `dry_run` (default `false`) — when `true`, only pre-flight the series (structure,
  model resolution, paths, gate isolation, a clean working tree, and the `reset` /
  `resume` options as passed) and return `{ok, outcome, problems, advisories}`. No git
  mutation, no agent spawn, no spend. Do this before every real run.
- `config_isolation` (default `true`) — run the scored agent under a credential-only
  `CLAUDE_CONFIG_DIR` so the operator's settings, hooks, plugins, and memory never
  leak into the run. Internally convoy makes a fresh temp config dir per run, copies
  **only** your Claude credential into it (so auth still works), and removes it when the
  run ends. Turn it off only to deliberately run under your full operator config dir
  unchanged.
- `reset` (default `false`) — **DESTRUCTIVE**, opt-in workspace restore before staging:
  discard uncommitted changes to tracked files, delete untracked files and directories,
  check out `base`, and delete the `integration` branch and every PR branch the series
  names — so a completed or halted run can be re-run without a "branch already exists"
  failure. These are the same steps `convoy clean` performs, deliberately: a `budget` or
  `infrastructure` halt returns *before* the truncated spawn's work is committed, so it
  leaves exactly the debris branch deletion cannot clear, which then aborts the reset's own
  checkout. Off by default, and with it off nothing in the tree is touched — a leftover
  branch fails loud exactly as without the flag. Run `convoy clean --dry-run` first if you
  want to see what it will remove. CLI equivalent: `convoy run --fresh`.
- `resume` (default `false`) — **the cheap way to recover a halted run.** Continue the
  existing `integration` branch instead of creating one, skipping every PR whose work it
  already contains and re-attempting the rest. After a halt that branch holds every PR
  that gated green, so re-running without this pays a second time for work already on
  disk. Each skipped PR is recorded as `pr_skipped` with the reason `already integrated
  before this resume` — distinct from the halt reasons on purpose, since "done" and "never
  ran" are opposite outcomes. Mutually exclusive with `reset`, and resuming when no
  `integration` branch exists is a pre-flight problem rather than a silent full run (a
  first run takes neither flag). Resuming also refuses a working tree with uncommitted
  changes, which after a halt is the truncated spawn's debris; the problem names the
  cleanup that touches only the tree, `git reset --hard` and then `git clean -fd`, which keeps
  every branch. Not `convoy clean`: it deletes the `integration` branch this continues
  from. CLI equivalent: `convoy run --resume`.
- `detach` (default `false`) — **start the run and return at once** instead of blocking
  for the whole series. The result is a handle, not a result: `{ok: true, outcome:
  "started", state: "running", run_id, pid, telemetry_path, result_path, log_path,
  next}`. Follow it with `convoy_status` using that `run_id`. The run is a detached
  child process, so it survives this server exiting — though a host that confines its
  children to a kill-on-close job object still takes it down, which shows up as a run
  that stops advancing. Pre-flight still runs before the launch, so a malformed series
  is refused immediately rather than discovered by polling; the seat probe, the
  workspace lock and git are the child's to hit, and land in `result_path`. `dry_run`
  takes precedence: a pre-flight is free and instant, so there is nothing to detach.
  CLI equivalent: `convoy run` in a background shell.

### `convoy_gate`

- `series_file` (optional; without it the project's `.convoy/gate.toml` is judged, if this
  machine trusts it) — absolute path to the file holding the `[[checks]]` to run: a full
  series.toml, or a minimal file carrying only `[series] id` and `[[checks]]`.
- `workspace` (required) — absolute path to the tree to gate — the checks run there.
  Convoy writes nothing in it, unless `CONVOY_HOME` lies there, creates no branch and does not
  lock it.
- `phases`, `checks` (default `[]`) — what to run; both empty runs every check of the judging
  point (`at`, below), or of the tasks named. Phase
  tags run what a PR carrying them would be gated on; each must be covered by a blocking check,
  scoped to it or unscoped. Check names (CLI `--check`, repeatable)
  run those alone, each once, in file order, with the same guards, and the result says
  `partial: true`. An unknown tag or name, or a name with a tag, is a usage refusal.
- `at` (`attempt`, the default, or `integration`; CLI `--at`) — the judging point: a task's own
  tree, or the tree that results from joining the task to the base. A check whose `judged_at`
  names the other point is not run and is listed in `not_applicable`; naming it in `checks` is a
  usage refusal.
- `task` (at `attempt`; CLI `--task`) or `members` (at `integration`; CLI `--members a,b`) — the
  `[[prs]]` ids judged. The checks that gate their phases run, which `phases` or `checks` narrow
  (a check named that gates none of them is a usage refusal, and `task` is one id). Each task
  needs a blocking check at
  that point, whatever gates the others, unless its table states `ungated = true`.
- `base` (CLI `--base`) — the base commit, as git resolves it. A check that declares `reads`
  needs it, with `task` or `members`, and gets them as `CONVOY_BASE`, `CONVOY_TASK` and
  `CONVOY_MEMBER_TASKS`, in its environment and where its `run` names them as `${...}`.
- `log_dir` (default: a new folder in the store of the account: `$CONVOY_GATE_LOG_ROOT`, else `store`
  in `~/.convoy/config.toml`, else `~/.convoy/store`) — absolute path of the folder for the run's
  record. It must be empty or absent, and outside the workspace, or the gate is refused. Where that
  file says `record = false` nothing is written, here neither, and a `record` advisory says so; an
  unknown key or a wrong value in it is a usage refusal for the operator.

Each check is bounded by its own `timeout_seconds`, else by the file's
`[governance] timeout_seconds`; one that reads `timed out after <n>s` ran past it, and its class is
`cap`. One that states `silence_seconds` is also ended when it prints nothing for that long, with
the class `silent`. `killed_by` names what ended either with all its processes, and `survivor` is
`false` when that proves that none is left, `true` when one is known to be, and `null` when nobody
can say. With `waited_s`
`null` the gate may have shared the machine, and so may any gate whose `slot` advisory says that the
machine has no folder for its slots, or that it is not used (a part of it is a link, belongs to
another account or cannot be examined), with one of another account: run it again before an operator
raises that key. When it adds that a process survived and the command had already ended, a longer
limit does not help: the command must end what it starts, or send that process's output elsewhere. A
call may first wait for another gate of the machine: gates
run one at a time by default (those of every account once an administrator ran `convoy machine
init`, those of one account before), and `waited_s` says how long it was
([docs/design/02-formats.md](../../docs/design/02-formats.md), "One gate at a time", has the
settings).
The hook's 1800 s timeout does not bound a file given only to
`convoy_gate`, but an MCP client may drop a call that long: when the checks can sum past 30
minutes, counting twice each one that a limit kills, since it is repeated once by default, run
`convoy gate --log-dir <dir>` in a background shell. A dropped or stopped gate leaves a line for each
finished run of a check in `results.jsonl` in that folder; pass `log_dir` to a call that may be dropped
or is `brief`, because otherwise only the full answer names the folder.

### `convoy_status`

- `series_file` (required) — absolute path to the series.toml whose run you want the
  state of. Its `[paths].outputs` is where the ledger lives, and that is all this reads.
- `run_id` (default `""`) — which run to report. Defaults to the most recent run in the
  ledger, which is usually what a poller means; pass an explicit id to follow one run in
  an outputs dir that accumulates several — including the id a `detach` launch returned.
- `workspace` (default `""`) — absolute path to the run's git repository. Optional, and
  read for exactly one thing: the run lock there names the process that owns the run,
  which is what tells `dead` apart from `running`. Nothing is written. Omit it and a run
  with no terminal record reads `running`, as before — so pass it whenever you want to
  know that a run has died.

Traps the pre-flight catches (so `dry_run` reports them instead of a half-run):
`[paths]` that don't resolve to an existing prompts dir or that name missing prompt
files (note: absoluteness itself is not checked — a relative path resolves against the
engine's working directory, so use absolute paths); an `outputs` dir
**inside** the workspace (telemetry writes would dirty the git tree and abort a
checkout — keep it out-of-tree); a working tree with uncommitted changes — modified,
staged, or untracked and not ignored — which a run's `git add -A` would commit into the
first PR (`reset` skips this check, since it discards them); a blocking independent
check whose `asset` is in-tree (isolation fails closed); a `[[checks]].phases` tag that
no PR declares (the check would gate nothing); a check that declares `reads`, which the run
cannot give what it reads (`convoy gate` can, and `convoy validate` accepts the file); and a
governance block that resolves to neither a `model` nor a known `tier`.

The dry run also returns **`advisories`** — located `{kind, where, message}` remarks
that do **not** make the series invalid, so they never change `ok` or `outcome` (and on
the CLI, `convoy validate` prints them to stderr and still exits `0`, adding one for each
name in the file it tells as unread (`env` under `[series]` among them), one of kind `requires`
for each check that names no `requires`, one for each check that
does not block and pins a file outside the workspace that changed, when a check is scoped one for
each PR whose tag `--phase` would refuse, and with `phases_from` one for `[[prs]]` phases that differ
only in case or end spaces, all of which the dry run leaves out). Today
there are four: a PR that no blocking check gates, which therefore integrates unverified; a check
declaring an `asset` on a lane that will never read it; a blocking gate that is
path-scoped away from test files present in the workspace, so a green gate is a narrower
claim than the tree warrants; and a model resolved through convoy's built-in tier table
rather than from the series file (kind `lineup`, naming the table's `LINEUP_RECONCILED`
date). Read them; they are the things that are legal and probably
not what you meant.

### `convoy_init`

- `directory` (required) — where to scaffold the starter series. Must not already
  contain the starter files; it refuses to overwrite rather than clobber.

## What comes back

Every tool returns a single JSON object.

**`convoy_run`, real run** — the run summary, aggregated from telemetry:

- `ok` (bool) — `true` only when `outcome` is `completed`.
- `outcome` — `completed` (every PR gated green and integrated), `blocked` (a blocking
  check stayed red after the fix loop), `infrastructure` (an auth / quota / retry / timeout
  halt — re-runnable), or `budget` (a spawn hit its budget cap; its partial work is not
  integrated).
- `integrated` (bool) — whether the **whole series'** work reached the integration branch
  (`true` only with outcome `completed`). After a mid-series halt this is `false` even
  though the PRs already gated green remain merged on the integration branch.
- `exit_code` — `0` completed · `1` blocked · `2` infrastructure · `3` usage · `4` budget.
- `run_id`, `series_id` — run identity.
- `economy` — `{ total_cost_usd, cost_estimated, input_tokens, output_tokens,
  num_turns, spawn_count }`. The token counts and `num_turns` are **summed across every
  spawn** in the run; `spawn_count` is how many spawns ran. `cost_estimated` is `true` if
  any spawn's cost was substituted from a token estimate (the provider reported `0.0`),
  making `total_cost_usd` approximate. Per-spawn `duration` is not summarized here — it is
  in the telemetry trace.
- `prs` — one entry per PR, in processing order: `{ pr_id, spawns, effective_model, gate,
  skipped, skip_reason, in_flight }`. `in_flight` names the role of a spawn that started and
  has not completed (`null` otherwise) — on a live run, what convoy is doing right now; on a
  killed run, the PR the money was going into. `gate` is `null` if the PR never gated, else `{ attempt,
  blocking_red, independent_red, failing_checks }` for the **latest** attempt
  (`failing_checks` lists the names of the blocking checks that were red). `attempt` is
  `0` for the initial gate and `1..N` after each fix re-gate; `blocking_red` and
  `independent_red` are booleans. A PR halted-past has `skipped: true` and a `skip_reason`.
  `spawns` is the **count** of agent spawns for that PR. `effective_model` is the model the
  PR's **implementation** spawn actually ran under, and is `null` if the PR never spawned
  (skipped). A PR's spawns normally share one model; on the rare divergence — a fix spawn
  served a different model than the implementation spawn — this reports the implementation
  spawn's, with the per-spawn breakdown in `telemetry_path`. The list is capped at 50 PRs;
  overflow is reported in `truncated`.
- `telemetry_path` — the append-only `spawns.jsonl` on disk. The **complete**
  per-line trace (every spawn, every gate attempt, every skip) lives here; read it
  for detail the summary caps or collapses — the per-spawn model and cost breakdown behind
  a PR's folded `effective_model`, for one. Each line is a JSON object tagged with
  `schema_version` and `event` (`run_start` / `spawn_complete` / `gate_complete` /
  `pr_skipped` / `run_complete`). A `spawn_complete` line carries `run_id`, `pr_id`, `role`
  (`implementation` / `fix`), `exit_code`, `classification` (`ok` / `infrastructure` /
  `budget`), `input_tokens`, `output_tokens`, `num_turns`,
  `duration_s`, `cost_usd`, `effective_model`, `cost_estimated`, `external_writes`; the full
  telemetry contract is in `docs/design/02-formats.md`.
- `halt` — `null` on a clean run; on any halt, `{ pr_id, phase, role, spend_usd, cap_usd }`
  saying where the run stopped. `role` is the spawn role that hit it (`implementation` /
  `fix`) or `gate` when the bounded fix loop was exhausted. `spend_usd` / `cap_usd` are
  populated **only** for `outcome: "budget"` — the spawn's cost against the ceiling it hit;
  they are `null` for `blocked` and `infrastructure`, where no ceiling caused the halt.
  Read this first on a non-`completed` run: it answers which PR and how close to which cap
  without opening the trace.
- `advisories` — always present, empty when there is nothing to say. Two sources, in this
  order: what pre-flight remarked on without stopping the run (for example a PR no blocking
  check gates, which therefore integrated **unverified**, or a model that came from the
  built-in tier table), recorded on the run's `run_start` telemetry line; then one
  `external_write` advisory per command a spawn issued that writes outside the workspace,
  naming the PR and role, the command and its target, and saying the run did not gate it. `convoy_status` reports both. They never affect `ok` or `outcome`.
- `external_writes` — always present, `[]` when there were none: every `git push`,
  `gh pr create`, or writing `gh` command against a named repository (`-R` / `--repo`) a
  spawn issued, scanned from its own stream, as `{ pr_id, role, attempt, kind, command,
  target, failed }`. A run never pushes, so these were sent to a remote outside the run and
  its gate — review them with the run. `failed` is `true` when the command reported an
  error, `false` when it did not, `null` when no result was seen; `attempt` is `0` for the
  implementation spawn and `n` for the nth fix. The scan sees only those three patterns among
  the commands the agent typed, not a push a script made for it (the full limits are in
  `docs/design/02-formats.md`). Recorded only: nothing is blocked or undone.
- `truncated` — `{ any, prs }`: how many PRs the `prs` list dropped past its cap. If
  `any` is `true`, read `telemetry_path` for the full set.

**`convoy_run`, `dry_run: true`** — `{ ok, outcome, series_id, problems, advisories }`,
where `outcome` is `validated` (clean, `ok: true`) or `usage` (problems found, `ok:
false`), and `problems` is a list of `{ kind, where, message }` (empty when clean; `kind`
is one of `governance`, `dag`, `paths`, `prompt`, `isolation`, `phases`, `reads`, `resume`,
`run_id`, `seat`, `workspace`, and `where` locates the offending section or entry, e.g.
`[[prs]] 'pr-2'`; a `workspace` problem — uncommitted changes in the tree — is located at
the workspace path). `advisories` is a list of the same shape, always present and often
empty; it is **non-blocking** and never affects `ok` or `outcome` (`kind` is `gate` or
`lineup`). Four producers: a PR that phase scoping leaves with no blocking check; a check
declaring an `asset` while not being both `blocking` and `independent` — the isolation
guard is that field's only consumer, so anywhere else it is accepted and read by nothing;
test files in the workspace that no blocking check runs; and (`lineup`) a model resolved
through convoy's built-in tier table rather than from the series file.

**`convoy_run`, could-not-start** — a real run returns this same `outcome: "usage"`
(`ok: false`) shape if it cannot start, never a raised exception. It carries `problems` (a
located `{ kind, where, message }` list, same as `dry_run`) for a structure or pre-flight
failure, or `error` (a message string) with an `error_kind` (`spec` | `governance` | `git`
| `busy` | `filesystem`) for an unreadable / invalid spec, a runtime git / filesystem
failure, or another run holding the workspace lock (`busy`). So
`usage` is the one `outcome` a real-run call can return **besides** the four engine outcomes
above.

**`convoy_run`, `detach: true`** — `{ ok: true, outcome: "started", state: "running",
run_id, pid, telemetry_path, result_path, log_path, next }`. `ok` reports the *launch*
here, since the run has no verdict yet, and `outcome: "started"` is the one outcome only
this call returns. A failed launch is the ordinary `outcome: "usage"` shape above.

**`convoy_status`** — the same envelope `convoy_run` returns, plus a **`state`** to
branch on first: `running` (no `run_complete` line yet, so `outcome` / `integrated` /
`exit_code` are `null` and `economy` is a partial running total — the useful thing to
watch), `dead` (the same null terminal fields, plus the fact that the process which would
have filled them is gone, so the economy is final rather than partial; `message` says how
to recover), `finished` (the terminal fields are meaningful, `halt` included), or
`unknown` (nothing recorded under that id — not an error, just a run that has not written
its first line). A detached run that died before writing to the ledger reports `finished`
with its own could-not-start envelope, read from `result_path`.

`dead` needs the optional `workspace` argument: the run lock in that repo names the
process that owns the run, and that pid is the only thing separating a run still going
from one that was killed. Without it a run with no terminal record reads `running`, as it
always did. The claim is made only on positive evidence — a lock naming a process that no
longer exists — so asking from a tree that holds no lock never yields a false `dead`.

Once `convoy clean` has cleared that lock the run reads `finished` with a fifth `outcome`,
`abandoned`, carrying the infrastructure exit code — `clean` closes the killed run's ledger
entry on its way past, because a pid is reusable and the fact stops being establishable
after that. `integrated` is `false` and `halt` is `null`: the process that recorded it was
not there for the run.

**`convoy_init`** — `{ ok, created, series_file, workspace, next }`: the paths
written, and the `series_file` / `workspace` to hand straight to `convoy_run`.

**`convoy_gate`** — the gate envelope: `ok`, `outcome` (`completed` | `blocked` |
`usage`), `series_id`, `workspace` (resolved absolute), `phases`, `partial` (true exactly
when check names chose what ran; `outcome` and `exit_code` speak for those alone), `at`, `task`,
`members`, `base` (what was asked: the judging point, the tasks named and the full id of the base
commit; `null` and `[]` for what was not given), `checks` (one
`{name, passed, blocking, independent, phases, exit_code, timed_out, timeout_seconds,
pin_failed, class, killed_by, survivor, runs, not_repeated, detail, command, definition, env_names, duration_s, output_tail, output_truncated, output_path}` per selected check:
`pin_failed` (a pinned file changed, so the command did not run and the red is not about the
work), `class` (of a red, who acts on it; `null` on a green: "The class of a red" below), `killed_by` and `survivor` (what ended a command at a limit,
and whether a process of it is left; `null` when no limit ended it), `runs`
(one object for each run of the command, each with its `output_path`), `not_repeated` (why a repeat did not run), `detail` (the failure tail a repair can be briefed with), and the record of what
ran: `command` (the check's `run`), `definition` (a digest of its `run`, `independent`, `asset`,
`pins` and environment names), `env_names` (the names the file set, never a value), `duration_s`
(wall seconds, `null` for a command that did not run), `output_tail` (the labelled, bounded tails of
its output, kept on a pass as on a red), `output_truncated` (that tail leaves output out: read the
file instead) and `output_path` (the file with all of it, or `null`); the list is capped at 50 with
a `truncated` report), `log_dir` (the run's folder, outside the workspace, or `null`: those files
under `checks/`, `results.jsonl` with a line for every finished run of a check and `envelope.json`. No
gate deletes one; the operator does, with `convoy store prune`. It holds all that the checks
printed, which may be a secret: quote the lines you need, and do not copy it into the repository; see
[docs/design/02-formats.md](../../docs/design/02-formats.md)), `run_id` (the folder's name),
`blocking_red`,
`independent_red` (a blocking independent check has a `product` red), `repair_brief` (the
failing-checks section ready to append to an
implementer's brief — the same text convoy briefs its own fix spawn with, `''` when the
gate is green), `counts` (`{total, selected, passed, failed}`), `environment`
(`{shell, bash, lang, lc_all, lc_ctype, platform}`: the shell the checks run under — `COMSPEC` on
Windows, `/bin/sh` elsewhere — the host's `bash`, `LANG`, `LC_ALL` and `LC_CTYPE`, `null`
when absent or unset, and its system: `linux`, `win32`), `advisories`
(always present, empty when there is nothing to say; located `{kind, where, message}` items:
`spec` about a name convoy does not read (a misspelt key, `env` under `[series]`, or a key of
`machine.toml`, for instance) or,
in a file with `phases_from`, about `[[prs]]` phases that differ only in case or end spaces, which
changes no verdict; on Windows `shell` for a `bash` that resolves to the WSL launcher (judged by the
host's `PATH`, or by the one the file sets for the check) and for a check whose command opens with
`sh `, `bash ` or `env `; `record` for why
the run has no folder, `record = false` among it, or which of its files are missing; `slot` for a machine without the folder
its accounts share, or with one the gate does not take, naming the path and why, for a gate that
asked for a slot of the machine and got none, for one that a gate started by its checks cannot
recognise, and for a wrong value in the machine's settings), `waited_s` (the seconds it waited
for another gate, 0 when it did not, `null` when it ran without a slot),
`started_at` and `finished_at` (ISO 8601, UTC, around the checks' execution), `head`
(the workspace's `HEAD` commit at gate time, not a claim that the working tree was clean), `tree`
(its tree hash), `path_in_tree` (the workspace's folder in it, empty for the top) and `clean`
(no change before the first check or after the last, `HEAD` unmoved), all `null` when git cannot
say or, for `clean`, was told not to look at a file, `not_applicable` (the names of the checks of
the other judging point), `left_out` (the checks of this point that this run did not
select), the CLI-equivalent `exit_code` (0 green — a non-blocking red advises without blocking — 1
blocking red), and `convoy_version` (the engine that produced the envelope). A refused
invocation returns the usage envelope instead: `{ok: false, outcome: "usage", error_kind,
error, exit_code: 3, log_dir, series_id?}`. The CLI twin `convoy gate --json` prints these same
objects, usage paths included. `brief=true` (CLI `--brief`) returns only `{ok, outcome,
repair_brief, partial, classes, convoy_version}` — for reading the verdict inside a model turn
with nothing else in it; `classes` gives the class of each blocking check that is not green. `series_file` is optional: omitted, the project spec is used and must be
trusted on this machine (`convoy gate --trust`), the same standard the hook holds —
`$CONVOY_GATE_SPEC` when the launching process set it (a missing file is refused, never
walked past), then `.convoy/gate.toml` in the workspace and its parents, nearest first,
then the session project's (`$CONVOY_PROJECT_DIR`, which any host can set, else
`$CLAUDE_PROJECT_DIR`; a `$CONVOY_PROJECT_DIR` that is relative or names no folder is refused
too), then a linked worktree's main checkout's —
and a project spec loads with `CONVOY_ORACLES` defaulted to
`~/.convoy/oracles/<project dir name>`; none found is a usage result naming where it looked.

## The gate without the run

The deterministic gate is separable from the orchestration: `convoy_gate` (CLI:
`convoy gate`) runs a series' `[[checks]]` against a workspace **once**, with the same
runner, the same fail-closed independence guard, and the same verdict rules the run
applies after every PR — and nothing else. No agent spawns, no branch, no merge, no
telemetry, no spend beyond the check commands themselves.

Use it when the implementation is produced outside convoy but the verification should
not be self-reported: an externally orchestrated multiagent build, a hand-written
branch, a diff another tool produced. The implementer's own "done" is not a verdict —
judge and defendant must differ — and this tool is the judge without buying the whole
courtroom. The `[[checks]]` semantics are identical to a run's, so a series file
authored for `convoy_run` gates the same way standalone, and a minimal file carrying
only `[series] id` and `[[checks]]` is enough when no run is ever intended — a project
keeps that file at `.convoy/gate.toml`, where both surfaces find it without an argument.
`convoy
validate` accepts such a file too: it applies the refusals that stay decidable without a
run — the selection must contain a blocking check, every blocking independent check
must back its isolation, and a file outside the workspace that a blocking check pins must be
as pinned (kind `pins`; of a full series too; a run's pre-flight does not look, its gate does) —
and prints `ok (gate-only)`, which is how you learn a gate file is sound before its check commands
cost anything. A file carrying `[branches]`, `[paths]`,
`[review]` or `[[prs]]` is a full series and is validated as one, so a series that lost a
section is never answered with a gate's narrower yes.

**The per-project gate.** `convoy gate --init` (CLI) scaffolds `.convoy/gate.toml` from
the toolchain it finds in the workspace — Python: the uv lockfile check, ruff lint and
format, the type checker the pyproject names, pytest; Node: the `lint`, `typecheck` and
`test` scripts; else a placeholder check that stays red until you declare the checks —
as blocking, non-independent checks, plus a `.gitignore` for the hook log. That default
gate is the project's own suite: it catches regressions, and it is exactly what an
implementer can satisfy by self-report. The class of defect the gate exists for needs
an independent check — a held-out oracle the implementer cannot reach — which `--init
--independent <name>` scaffolds as a placeholder under `CONVOY_ORACLES` (default
`~/.convoy/oracles/<project dir name>/`), declared through `${CONVOY_ORACLES}` so the
spec stays portable; the placeholder is red until written. Write it before dispatching
any implementer: the judge is appointed before the defendant. Only `${CONVOY_*}`
names expand, and a value carrying shell syntax is refused at load.

**The hook: the gate the orchestrator never has to think about.** Installing the plugin
registers `convoy hook`, behind a guard (below), on two events. `SubagentStop` is the judge: when a subagent
tries to finish, the gate runs in the tree the spec governs; a blocking red exits 2 with
the repair brief on stderr, which Claude Code hands to the *subagent* as the reason it
may not stop yet — the implementer repairs its own work, the same shape as a governed
run's fix spawn — once; on the retry a residual red is recorded and the subagent may
stop, and so is a gate that could not run. A subagent whose transcript shows only
read-only tool use (Read, Grep, Glob, web fetches) is not gated; any tool the hook does
not know — an MCP writer, a nested dispatch — counts as a write. `PostToolUse` on
`Agent` (and its older name `Task`) is the messenger, for **synchronous** dispatch only:
when the dispatch returns completed, the hook reuses the judge's verdict for that
subagent from `.convoy/hook.log` (same session, same agent, within the hour; a read-only
verdict is reused as silence) and on a residual red exits 2 with the brief, which Claude
Code shows to the *orchestrator* as feedback on the completed tool call — its cue to
dispatch a fix subagent. When no blocking red is of class `product`, neither leg asks for a
fix: each names the reds, their classes and who acts. The judge still blocks the first stop; at
the next one it runs the gate again and, with still no `product` red, lets the agent stop with
`outcome` `not_judged`, which the messenger reports to the orchestrator. The Agent tool dispatches asynchronously when
`run_in_background` is unset (observed, not documented): the tool returns
`async_launched` before the subagent has done anything, the messenger records it and
gates nothing, and the orchestrator hears of a residual red only through the
subagent's own final message and the log. **An orchestrator that wants the feedback
dispatches with `run_in_background: false`.**

The hook judges at `attempt` and has no base or task to give, so it does not run a check judged
at `integration` or one that declares `reads`: it lists them in the line's `left_out` and judges
the others. When that leaves no blocking check, it refuses nothing, writes a `not_judged` line and
both legs exit 0.

A payload that is not a hook event — empty, malformed, or not a JSON object on stdin — exits
2 with a one-line reason on stderr, the same code as a gate that could not run; it is never
read as silence. An error that convoy did not foresee exits 2 as well. When the gate could not run
at the next stop either, whatever the reason, the agent may stop, recorded as `not_judged`, which the
messenger reports to the orchestrator.

Three switches, all before anything executes. The project spec is the per-project
switch — `$CONVOY_GATE_SPEC`, then `.convoy/gate.toml` from the event's `cwd` upward,
nearest first, then the session project's (`$CONVOY_PROJECT_DIR`, else
`$CLAUDE_PROJECT_DIR`), then a linked worktree's main
checkout's — and with none found the hook exits 0
silently, so installing the plugin arms nothing until a project opts in. The plugin's
handler runs a standard-library guard (`src/convoy/interface/hook_guard.py`) before
`convoy hook`: when no spec is found, or one is found in a project this machine does not
trust, it exits 0 without starting `convoy`, so a firing with nothing to gate costs uv's
start-up and one short Python run (over five back-to-back pairs on one Windows 11 machine,
a median of 173-233 ms, against 501-687 ms for v0.16.1's handler, which started `convoy hook`
on every firing; `scripts/hook_latency.py` measures it). Everything else, including anything the guard does
not understand, goes to `convoy hook` unchanged. The operator's
trust is the per-machine switch: `convoy gate --trust` records the project root **and
the spec's hash** in `CONVOY_HOME/hook-trust.toml` (default `~/.convoy/`); an untrusted
project is recorded in the hook's own process and nothing is written into it, and a spec
that changed since it was trusted is refused loudly (exit 2) — the implementer edits the
tree the spec lives in, and a gate it can rewrite is no gate; re-run `--trust` to accept
the change. `convoy gate --init` does not trust the project it scaffolds: the scaffold is
red until edited, so arming is a second, deliberate act. A harness that stages a fresh
workspace vouches for it with `CONVOY_TRUSTED_ROOTS` (path-separated roots) on the
process that launches Claude Code, carrying no pin because its spec lives outside the
tree; the claim is only as strong as that environment, which a project's own settings
can also set — that is Claude Code's trust model, not convoy's. A workspace a `convoy
run` is driving (its lock exists) is refused loudly too.

Every firing appends one JSON line to `.convoy/hook.log` — the leg (`judge` /
`messenger`), the event, the verdict and the hook's own exit code, the subagent's id,
type and dated model (read from its transcript on the judge leg), the phases, the retry
flag, per-check facts (`exit_code`, `timed_out`, `class`, `detail`, `killed_by` and `survivor` when
a limit ended one, `pin_failed` when a selected
check has pins, and `env_names` when one has variables), `left_out` (the checks the hook did not
run, with why), the gate's wall-clock, `log_dir` and `run_id` (the run folder it left in the store
of the account, which the hook names nowhere else), its `waited_s` and its `record` and `slot`
`advisories`, the spec's path and hash, the workspace — so an experiment counts firings from the log;
count the judge's lines, not both legs. Put `[convoy-phase: <tag>]` in a subagent's
brief to scope the gate to that tag's checks (a tag the gate does not know is reported, not
narrowed). Exit codes are the hook protocol's (0 silent, 2 feedback), not convoy's. Gate
cost: the judge runs the gate once per writing subagent stop (twice when it blocks), with the
repeats of its checks inside it;
the messenger reuses that verdict and runs the gate itself only when no judge record
exists for that agent and session, or the record is older than an hour; for an agent
dispatched with `isolation: "worktree"` and no judge record it runs no gate (that tree is
the orchestrator's checkout, not the agent's) and says on stderr that the agent was not judged. The hook's
timeout is 1800 s; each check is bounded by its `timeout_seconds` or the spec's, and a gate
whose checks together exceed the hook timeout is killed by Claude Code — the one path on
which nothing is said. Only the checks a hook may run count, those judged at `attempt` with no
`reads`. Keep their sum within 1500 s, the gate budget, which leaves 30 s for
the hook itself (on an armed firing uv starts twice: once for the guard, once for `convoy
hook`), 20 s for what it asks git about the tree, 15 s a check to end one that passes its limit, and the rest for a firing to wait its
turns (below). `convoy gate --init` scaffolds inside it, and for a gate-only file, not for a full
series, `convoy validate` warns past it or when a firing has less than 60 s to wait. Plugin hooks live under the config directory, and convoy's own spawns run under config isolation, so the plugin's
hooks never fire inside a governed run; a hook a project wires in its own
`.claude/settings.json` survives isolation and would fire inside one — the lock
refusal above is what keeps it from gating a driven tree.

A firing takes two turns, a slot of the machine as any gate and then the tree. The two waits share
what the 1800 s leave after the margin, those 20 s for git, the limits of all the file's checks a hook may run,
whatever a marker selects, and those 15 s a check; the tree is left
270 s of it, or half when there is not twice as much. So a gate of one 300 s check waits almost
twenty minutes for a slot, or `wait_seconds` when that is less, one of five checks about a minute
and a half, and one whose file fills the timeout takes only one that is free at once. For the tree, a
firing holds `.convoy/judge.lock` from just before its gate until
its log line is written, and another waits for it at most 600 s. A firing whose wait for either ends
runs no check and exits 2 like a gate that
could not run, recorded as `busy`, with `waited_for` `slot` or `tree`. When the judge's retry ends so
too, the subagent stops without a verdict,
recorded as `not_judged` with a `reason`, which the messenger reports to the orchestrator; count
those lines, leaving out the ones with `nothing_left`, to see how often a subagent was let through
unjudged. A short `wait_seconds`, or limits that leave little of the timeout, make that frequent;
`hook_waits_for_slot = false` in `machine.toml` has the hook judge beside whatever holds the slot
instead. A lock left by a killed firing is taken over once the
process it names is gone, or, when it names none, once it is ten seconds old. So is a pipe or a dead
link in its place, which the hook never opens; a folder there is a gate that could not run, until it
is removed by hand. The lock orders judges. It does not make
concurrent writers safe: subagents that edit at the same time need a tree each (a worktree
per agent), because each gate judges whatever the others have half-written.

A worktree agent is judged in its own worktree. When the worktree carries the spec (it is
committed on the branch the worktree checks out), the judge walks up from the agent's `cwd`,
stops at that spec, and runs it on its anchor's trust entry — the session project when it is
trusted and the worktree lies in it or shares its repository, else git's main checkout — while
that entry is pinned, the anchor's spec still matches the pin, and the worktree's spec matches
the anchor's (line endings aside). When the worktree has no spec (it is untracked in the main
checkout), or its copy cannot be vouched for (the anchor is trusted only through
`CONVOY_TRUSTED_ROOTS` or by an entry with no pin), the anchor's trusted spec is run in the
worktree instead (`gate_service.gated_tree`). Either way the verdict is logged in the anchor's
`.convoy/hook.log`, where the orchestrator's messenger reuses it, and the oracles default to
the anchor's (`gate_service.anchor_of`).

The cases in which the worktree's work is not judged:

- The worktree's spec differs from the anchor's, or the anchor's spec changed since it was
  trusted: refused once, addressed to the operator; the subagent may stop on the retry, and
  the messenger reports the refusal to the orchestrator.
- The worktree carries a spec nothing trusted vouches for, and the trusted checkout it is made
  from has no spec of its own: nothing runs; one exit-0 stderr line and an `untrusted` line in
  that checkout's `hook.log` say so.
- The agent works in a separate repository nested in the project, not a worktree of it: the
  project is judged, and the verdict says so (an exit-0 stderr line on a green, which Claude
  Code keeps out of the model's context, and `tree_mismatch: true` in `hook.log`).
- The orchestrator dispatched the agent with `isolation: "worktree"` and the judge left no
  record (for example the judge could not run at the agent's stop): the messenger runs no gate
  in its own checkout; an exit-0 stderr line saying the agent was not judged, and a `skipped`
  line in `hook.log`. Isolation declared in an agent's definition rather than in the call is
  not recognised.

Commit the spec and trust it with a pin before relying on worktree isolation, and never run
`convoy gate --trust` inside an agent's worktree.

On a red gate `repair_brief`
carries the failing-checks section — each blocking red's name, `detail` and declared
`repair_hint` — in the exact form convoy appends to its own fix spawn's brief. A red of any class
but `product` is listed apart, with the role that acts on it, and is not to be repaired. When there
is nothing else, the brief's first line says so: dispatch a fix only for a pinned file in the
workspace that the brief names, to the implementer that changed it, which puts it back.
`convoy_version` names the
engine that judged, which is what makes a stored verdict still interpretable once the shape grows.

**Which checks a tree has passed.** `convoy verify [SERIES] --results DIR` (CLI) says from the
envelopes under a folder which blocking checks the tree of a commit (`--commit`, default `HEAD`)
passed: exit 0 `covered`, 1 `uncovered` (one is `red` or `never_run`), 5 `accepted` (no red but
those signed for in `--accepted FILE`; `--pass-accepted` makes it 0), 3 `usage`. Gate committed
work, and ask from the folder that was gated, with the store as `DIR` or the folder that holds your
`--log-dir` ones. What the hook recorded counts too: a result on a
changed tree, of another folder, of a check whose `run` changed, or whose command did not run (a
failed pin) does not count. A red on another platform stands; a platform without results is not told
(`--platform` asks for it), nor is a changed timeout, environment value or tool. `unasked_reds`
lists reds of checks the file does not ask about. It is coverage, not authorship: any program of the
same user can write such a file, the acceptance file too. Whoever merges gates the merged tree, or
takes a judge's envelopes and `SERIES` from where the implementer cannot write (or checks
`spec_sha256`). Rules and report: [docs/design/02-formats.md](../../docs/design/02-formats.md).

Some rules differ from a run, all deliberate, with one thread: a gate-only caller
asked a question, and an invocation that cannot produce a meaningful answer is refused
(`outcome: "usage"`) rather than answered. The refusals, beside that of a `log_dir` that
cannot be used: a phase tag or check name the gate does not know (a typo must not silently
narrow the gate and go green); a check name with a phase tag (neither selection would say
which one decided); a selection with no blocking check, or a tag or a named task of it that
none covers at the judging point (nothing can say no, so `completed`
would assure nothing — inside a series the same condition is the author's declared
choice and pre-flight merely advises), unless every task named states `ungated`; an empty
selection, with the same exception; `task` at `integration` or `members` at `attempt`, an id no
`[[prs]]` table has, a task argument against a file with no `[[prs]]`, a check named that gates
none of the tasks named or is not judged at the point, and a `base` git finds no commit for; a
check that declares `reads` without `base` and `task` or `members`, whose command names a
variable that has no value at the point, or given a task id that is not made of ASCII letters,
digits, `.`, `_`, `/` and `-` (or is empty, or starts with `-` or `/`); and a blocking independent
check whose isolation is not backed (the run reports that identical defect at
pre-flight — calling it a red would point a repair loop keyed on `independent_red` at
a spec misconfiguration no repair can fix).

A gate that a check starts knows the gate around it by a variable, and does not wait for it. In a
check that clears its environment, and in one of `convoy run`, it waits, until `wait_seconds` or the
check's limit; `CONVOY_GATE_SLOTS = "0"` in the `env` of the latter prevents that.

No workspace lock is taken. Convoy itself writes nothing to the tree, unless `CONVOY_HOME` lies in
it — but the check commands run in it and routinely do (caches, build output), so never gate a
workspace a `convoy_run` is actively driving: beyond gating whatever that driver has
checked out at that instant, the run's commit step stages the whole tree and can
commit a concurrent gate's artifacts into a scored branch.

When to compose which way — gate-only over external orchestration versus a series of
one PR with the engine owning the spawn — is doctrine, not schema:
[docs/authoring-series.md](../../docs/authoring-series.md).

## Authoring a series.toml

`convoy_init` writes a complete, labelled, runnable example — the fastest way to a
correct series is to scaffold one and adapt it. The authoritative field reference is
[docs/design/02-formats.md](../../docs/design/02-formats.md); the schema below is the
whole of it. All sections but `[env]` are required, and `[[checks]]` and `[[prs]]` each need
at least one entry.

| Section | Fields | Notes |
|---|---|---|
| `[series]` | `id`, `version` (strings), and optionally `spec_path` + `spec_sha256` | series identity, plus the spec pin |
| `[branches]` | `base`, `integration` (strings) | the workspace is staged on `base`; the integrated result lands on `integration` |
| `[paths]` | `prompts`, `outputs` (dir paths) | use **absolute** paths; `outputs` must be **out-of-tree** (outside the workspace) |
| `[governance]` | `model` **or** `tier`, `effort`, `permission_mode`, `timeout_seconds` | one of `model`/`tier` required; `effort`, `permission_mode`, `timeout_seconds` all required (no defaults); see below |
| `[governance.budgets]` | `implementation`, `review`, `fix` (USD numbers) | all three required; each must be **> 0** (a `0` budget is rejected — it would disable the spend cap) |
| `[governance.tools]` | `implementation`, `review`, `fix` (arrays of tool names) | all three required; the per-role tool allow-list |
| `[review]` | `blocking` (bool, optional, default `false`), `max_fix_attempts` (int) | `max_fix_attempts` bounds the repair loop (`0` = a blocking red halts immediately); `blocking` is reserved and optional — see "What blocks a merge" below |
| `[env]` | any variable name (string values) | optional: set for every check, a check's own `env` winning; it sets and never removes |
| `[[checks]]` | `name`, `run` (shell command), `blocking` (bool), `independent` (bool, default `false`), `asset` (optional path), `repair_hint` (optional string), `phases` (optional array of phase tags), `phases_from` (optional phase tag), `timeout_seconds` (optional whole number, in place of `[governance]`'s), `silence_seconds` (optional whole number: how long it may print nothing), `env` (optional table of strings, over a top-level `[env]`), `pins` (optional table of path to SHA-256), `requires` (optional list of programs), `environment_exit_codes` (optional list of exit codes), `reruns` (optional, 0 to 3), `judged_at` (optional: `attempt`, `integration` or `both`), `reads` (optional list of `base`, `history`, `branch`) | the gate; a check runs after **every** PR unless `phases` or `phases_from` scopes it — see "Scoping checks by phase" |
| `[[prs]]` | `id`, `branch`, `prompt` (file under `[paths].prompts`), `phase` (tag), `depends_on` (array of PR ids, default `[]`), `model` / `tier` / `effort` (optional, inherit `[governance]`), `ungated` (bool, default `false`: to `convoy gate`, no blocking check need gate it) | the PR DAG |

- **The schema stamp.** `convoy_schema = 1` at the top of the file, above its first table,
  makes convoy refuse a key it does not read, and reserves `[extra]` for what another tool keeps
  in the file. Without the stamp, `convoy gate` and `convoy validate` tell such a key and it
  changes nothing; `convoy run` does not tell it, except that it refuses an unknown key of
  `[governance]`, as `validate` of a full series does. An `extra` at the top level is refused
  without the stamp by all of them. A top-level `check` table (`[[checks]]` misspelt) is refused
  either way by the gate and by `validate`. `convoy_init` writes the stamp.
- **`model` vs `tier`, and where the lineup comes from.** Resolution order, strongest
  first: an explicit `model` (an API model id); the `[governance.tier_models]`
  table **this series carries**; then convoy's built-in table. The first two live in the
  artefact, so the run is reproducible from its own file. The third is a **floor** —
  `DEFAULT_TIER_MODELS` in `src/convoy/core/governance.py`, carried so convoy runs for
  someone with no access to whatever maintains a lineup, only as fresh as the release you
  installed, and it says so: any tier it resolves raises a pre-flight advisory of kind
  `lineup` naming the model and the table's `LINEUP_RECONCILED` date. That is advice, not
  a refusal. To check whether a series' models come from its own file or from the
  floor before spending, run `convoy validate` or `convoy_run` with `dry_run: true`: a
  floor-resolved model appears in the `lineup` advisory, while an explicit or series-table
  model is the one written in the file and produces no advisory. After a real run each PR's
  `effective_model` reports what its spawn ran under. This manual names no model ids, because a copy in prose goes stale
  between releases; the reasoning is in
  [ADR-0010](../../docs/adr/0010-the-artefact-carries-the-lineup.md). `model` wins if both
  are set. A
  `[[prs]]` table may set its own `model` / `tier` / `effort`, falling back to
  `[governance]` when absent; a PR that sets `model` or `tier` supplies both (the series
  pair is not consulted), and both spawns of a PR — implementation and fix — resolve the
  same value. A per-PR `budget` / `budgets` key is still rejected at load, because budgets
  are **per-role** (`implementation` / `review` / `fix`) and a per-PR scalar has no role
  to bind to.
- **`spec_path` / `spec_sha256`** (optional, set together) — the **spec pin**: the
  repo-relative path of the spec this series was decomposed from, and the SHA-256 of its
  contents at that moment. Pre-flight resolves the path against the workspace and compares
  the hash, and refuses the run if it does not match, so no paid run executes against a spec
  that has moved since decomposition. A matching pin is recorded on the `run_start` telemetry
  line, which is what makes "which version of which spec produced this run" answerable
  afterwards. The path must be relative — a series directory travels by copy, so an absolute
  path is wrong on arrival, and it is rejected at load. Omit both for a series with no spec
  behind it; nothing changes.
- **`permission_mode`** ∈ `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk`,
  `plan`, plus the legacy `default`. convoy passes it through but never *forces* an
  auto-approve mode.
- **`effort`** ∈ `low`, `medium`, `high`, `xhigh`, `max`. Required (no convoy-side default),
  passed through to the spawn, and rejected at load if it is not one of those — the agent
  CLI only *warns* on a level it does not know and then runs at its own default, so an
  unchecked typo would leave the series file and the ledger both naming a level nothing ran
  at. The resolved value is recorded on each `spawn_complete` line.
- **Required vs optional.** Every field in the table is required except these, which
  default: `[[checks]].independent` (`false`), `[[checks]].asset` (`''`, unused),
  `[[checks]].repair_hint` (`''`, no hint), `[[checks]].phases` (`[]`, gates every PR),
  `[[checks]].phases_from` (unset), `[[checks]].timeout_seconds` (unset, `[governance]`'s),
  `[[checks]].silence_seconds` (unset, no limit),
  `[[checks]].env` and `.pins` (`{}`), `[[checks]].requires`, `.environment_exit_codes` and
  `.reads` (`[]`), `[[checks]].reruns` (`0`), `[[checks]].judged_at` (`both`),
  `[[prs]].depends_on` (`[]`), `[[prs]].model` / `.tier` / `.effort` (unset, inherit
  `[governance]`), `[[prs]].ungated` (`false`), and `[review].blocking` (`false`, reserved).
  `[[checks]].name`/`run`/`blocking` are all required.
  `[series].version` is any string (the example uses `"1"`); PR `id`s must be unique (they
  are what `depends_on` references). The exhaustive per-field types and the full telemetry
  line schema live in
  [docs/design/02-formats.md](../../docs/design/02-formats.md), which ships with the plugin.
- **Calibrating `[governance.budgets]`.** The `fix` budget scales with the complexity of
  the repair, not with the implementation estimate — a legitimate fix (e.g. updating a
  contract or fingerprint test the change invalidates) can cost more than the
  implementation spawn did. An under-set `fix` cap halts the whole series (outcome
  `budget`; the truncated work is not integrated); the recovery is to raise the cap and
  re-run. A budget halt leaves the truncated spawn's work uncommitted, and a run refuses
  a dirty tree: to keep the PRs already integrated, clear it with
  `git reset --hard` and then `git clean -fd` (every branch kept) and `resume` (`--resume`); to
  start over, `reset` (`--fresh`) clears it itself. See "Limits and re-runs".
- **`[governance.tools]`** entries are host Claude Code tool names (e.g. `Read`, `Edit`,
  `Write`, `Bash`, `Grep`, `Glob`); convoy passes the per-role allow-list through to the
  spawn unchanged.
- **`timeout_seconds`** (at most 2592000, on a check too) bounds each agent spawn and each gate check
  without one of its own; a spawn that times out is classified as an `infrastructure` halt.
- **`silence_seconds`** on a check (at most 2592000 too; needs the schema stamp) ends one that
  prints nothing for that long, which finds a hang sooner than the whole limit does. Leave it out
  for a suite that keeps its output until it ends: it is silent and well.
- **Checks** run as shell commands with the **workspace as their working directory**; a
  non-zero exit code is a red. The shell is the platform's: `cmd.exe` (through `COMSPEC`) on
  Windows, `/bin/sh` elsewhere, so a POSIX script is called through an explicit interpreter
  path (Git's `bash.exe` by its full path on Windows), not as `sh x`, `env x` or a bare
  `bash`: `cmd.exe` finds `sh` and `env` only when Git's `usr/bin` is on PATH, and may
  resolve `bash` to the WSL launcher. The `convoy_gate` envelope's `environment` and `shell`
  advisories say which shell ran and flag these. A check's environment is the host's less
  `VIRTUAL_ENV`, `VIRTUAL_ENV_PROMPT` and `UV_PROJECT`, then the file's `[env]`, then its own
  `env`; only the names reach the envelope, and no secret belongs in the file (the formats
  document has the rules). A
  check may declare `repair_hint = "..."` — a one-line repair recipe (e.g. the project's
  regeneration command for a generated-artifact freshness check) appended verbatim to
  the fix spawn's brief when that check runs and fails (a failed pin leaves it out), so the
  repair does not depend on inferring the recipe from the failure text.
- **An `independent` check** is one the implementing agent did not author and cannot
  reach — its `asset` (the oracle it runs) must live **out-of-tree**. Isolation is
  enforced fail-closed at gate time: a blocking independent check with an in-tree or
  missing `asset` fails closed (a synthetic red; the check does not run). `independent`
  changes only the repair path, never whether a red blocks the merge. `asset` is
  read **only** for a blocking independent check. `run`, `asset` and a pinned path expand
  `${CONVOY_*}` from the environment at load (an unset name refuses the spec), so a
  check can name its oracle as `${CONVOY_ORACLES}/probe.py` and keep the spec portable —
  `CONVOY_ORACLES` is the conventional out-of-tree home for a project's held-out oracles.
  **When it is worth setting.** An independent check adds correctness only when the
  implementing agent cannot see the acceptance criteria it is judged against. If your
  prompts hand the agent the tests, it runs them and self-corrects, and the independent
  lane becomes a backstop against a spawn that skips them rather than a quality lever.
  Measured strongest at weak model tiers and null at the default tier — see
  `docs/design/01-gate.md`.
- **The class of a red.** `blocked` means a blocking check is not green; the class says who acts:
  `product` (the command ran and failed: the implementer), `seal` (a pinned file is not as
  pinned: the check author), `environment` (the shell could not be started, a command in
  `requires` is missing, or the exit code is in `environment_exit_codes`: the operator), `cap`
  (killed by its time limit: the operator), `silent` (killed by the limit on its silence: the
  operator). Without a contract between people, each role is
  whoever runs the gate. Under `convoy run` a fix spawn is still paid for a red of any class.
- **Repeats.** The gate runs a check a limit killed again, `[gate] repeat_after_kill` times (0 to
  3, default 1), and a `product` red of a check as often as its `reruns` (0 to 3, default 0),
  where one green run makes it green. `runs` lists every run. A repeat starts only when it and
  the checks still to run fit before the hook's deadline, or else the result says `not repeated:
  no time left`; `convoy gate` and `convoy_gate` have no deadline, so a call may take longer than
  the sum of the limits.
  A repeat that runs no command (a pin the first run broke, a missing command, a shell that
  cannot be started) leaves the result of the run before it, and `not_repeated` says why.
  `convoy run` repeats nothing. Both keys need the schema stamp.
- **`requires`** lists the programs a check needs: `requires = ["uv", "git"]`. Each is looked up
  on the `PATH` the check runs with (on Windows by its `PATHEXT`), and a missing one is
  `environment` with no run. A shell
  builtin is no program. Without it a missing program exits like any failure, so `convoy
  validate` advises each check that has none.
  **`environment_exit_codes`** is a list of exit codes that mean the command could not run
  (empty by default). Both need the schema stamp.
- **`pins`** holds a check to the files it runs, helpers included:
  `pins = { "${CONVOY_ORACLES}/probe.py" = "<sha256>" }`. They are hashed just before the
  check; when one changed, that check is a red without running and the others run. Pin files
  outside the workspace, and only from a gate file the implementer cannot edit; re-run `--trust`
  after. In a git checkout, which may convert line endings, mark them `-text`, then delete them and
  check them out again before you take the digest.
- **Scoping checks by phase.** By default every check runs after every PR, which makes
  an *incremental* series impossible: if PR1 lands a core slice and PR4 completes it,
  the full suite is red until PR4, so PR1 cannot pass its own gate. Give a check
  `phases` to scope it to the PRs carrying those `[[prs]].phase` tags:

  ```toml
  [[checks]]
  name = "core-suite"
  run = "python -m pytest tests/core -q"
  blocking = true
  phases = ["core"]        # gates only PRs whose phase is "core"

  [[checks]]
  name = "full-suite"
  run = "python -m pytest -q"
  blocking = true
  phases_from = "extras"   # "extras" and the phase of every [[prs]] table after its first
  ```

  `phases_from` follows the order of the file and adds to any `phases`. It needs `[[prs]]`,
  whose phases `--phase` then knows, with unique ids and no cycle; a blocking check with the
  key must also gate every PR that depends on a reached one, or the file is refused. Omit both
  and the check gates everything. Scoping changes which checks run, never what a red means — a
  blocking red still blocks, and a fix re-gate reuses that PR's own checks. Two things to know: a
  `phases` tag that no PR declares is a **pre-flight error** (a typo would silently make the
  check gate nothing; with `phases_from` in the file the gate refuses it too), and a PR that
  ends up with no blocking check is **allowed but advised** —
  `convoy validate` prints an advisory naming it and still exits `0`, because that PR
  integrates unverified. It also advises a PR whose tag `--phase` would refuse.
- **Judging points, and checks that read more than the tree.** `judged_at` says whether a check
  is judged on a task's own tree (`attempt`), on the joined tree (`integration`) or both (the
  default). A check whose result depends on the base, the history or the branch name declares
  `reads`, and uses the variables the gate gives it instead of working them out:
  `run = "python ${CONVOY_ORACLES}/scope.py ${CONVOY_BASE}"` with `reads = ["base"]`. A `run`
  that names `CONVOY_BASE`, `CONVOY_TASK` or `CONVOY_MEMBER_TASKS` without `reads` is refused at
  load, so a variable of your own needs another name. `convoy run` ignores `judged_at` and
  refuses a file with `reads`. These two keys and `ungated` need the schema stamp. How they
  combine with `--task`, `--members`, `--phase` and `--check`:
  [docs/design/02-formats.md](../../docs/design/02-formats.md), "Choosing what a gate runs".
- **What blocks a merge.** The deterministic `[[checks]]` gate is the sole arbiter: a
  check with `blocking = true` that goes red blocks the merge and drives the bounded fix
  loop. `[review].blocking` is a reserved switch for an optional blocking LLM self-review
  that v1's headless driver does **not** run, so in v1 it has no effect on whether a PR
  merges (the scaffold leaves it `false`); the field that matters in `[review]` is
  `max_fix_attempts`.
- **The `review` role is reserved.** `[governance.budgets].review` and
  `[governance.tools].review` are required, but v1's headless driver spawns only
  `implementation` and `fix` — so the `review` budget and tool allow-list have no effect in
  v1 (reserved for the same optional blocking self-review lane as `[review].blocking`). Set
  them to any valid values; the scaffold uses small placeholders.
- **Two meanings of "phase".** The governance **role** (`implementation` / `review` /
  `fix`) that budgets and tools key on is unrelated to the free-form `[[prs]].phase`
  grouping tag. Execution order comes from `depends_on`, not from `phase`.

A minimal single-PR series:

```toml
[series]
id = "demo"
version = "1"
[branches]
base = "base"
integration = "integration"
[paths]
prompts = "/abs/demo/prompts"
outputs = "/abs/demo/outputs"
[governance]
tier = "weak"
effort = "low"
permission_mode = "acceptEdits"
timeout_seconds = 1800
[governance.budgets]
implementation = 1.0
review = 0.5
fix = 0.5
[governance.tools]
implementation = ["Read", "Edit", "Write", "Bash"]
review = ["Read", "Grep", "Glob"]
fix = ["Read", "Edit", "Write", "Bash"]
[review]
blocking = false
max_fix_attempts = 1
[[checks]]
name = "suite"
run = "python -m pytest -q"
blocking = true
independent = false
[[prs]]
id = "pr-1"
branch = "pr-1"
prompt = "implement.md"
phase = "core"
depends_on = []
```

`tier = "weak"` names no model. With no `[governance.tier_models]` table in the file it
resolves through convoy's built-in floor, so a dry run of this series prints a `lineup`
advisory naming the model it picked. Add a `[governance.tier_models]` table, or replace
`tier` with an explicit `model`, to make the run reproducible from its own file.

## Limits and re-runs

v1 is headless and sequential: PRs run one at a time in dependency order. Start each run
from a clean `base` branch in the workspace: a run refuses a tree with uncommitted
changes (a `workspace` pre-flight problem naming them), and a leftover `integration` or
PR branch from a prior run can collide. The prompts named in `[[prs]].prompt` must exist
under `[paths].prompts` before the run; `dry_run` reports any that are missing.

After a halt there are two ways forward, and they are not interchangeable.

**`resume: true` (CLI: `convoy run --resume`) is the cheap one.** It continues the existing
`integration` branch and skips every PR whose work that branch already contains, so the PRs
that gated green are not paid for twice. A PR branch that exists but never merged is a
partial or gate-failed attempt: it is **deleted** and re-attempted from the current
integration state rather than built on. Resuming when no `integration` branch exists is a
pre-flight problem, not a silent full run. So is resuming on a dirty tree: a halt returns
before the truncated spawn's work is committed, and the resumed run would commit that
debris into the next PR. The problem names the cleanup,
`git reset --hard` and then `git clean -fd`: it restores tracked and staged files to `HEAD` and
removes untracked ones, and keeps every branch and every ignored file. After a killed
run, `convoy unlock` comes first.

**A stop at a PR boundary plus an edited series file is how a gate is repaired mid-run.**
`resume` re-reads the series file, so `[[checks]]` added, widened, or re-`phases`-scoped
between two PRs govern every PR the resumed run still has to execute, while the PRs already
integrated are skipped rather than re-gated under the new rules. That is a supported
pattern, not an accident of implementation: stop the driver at a boundary, fix the gate that
turned out to be too narrow, resume. In one production night it let five added checks and
one widened check govern the remaining PRs of a seven-PR series without re-paying for the
four already integrated. The converse holds too, and is the reason it is not free: a check
added mid-series never ran against the PRs that landed before it.

**`reset: true` (CLI: `convoy run --fresh`) starts over, and is DESTRUCTIVE.** Before
staging, convoy discards uncommitted changes to tracked files, deletes untracked files and
directories, checks out `base`, and deletes the `integration` branch and every PR branch the
series names — then runs as normal, re-spending the whole series with no partial credit for a
prior attempt. Those are the same steps **`convoy clean <series.toml>`** performs, and they
are here because a `budget` or `infrastructure` halt returns *before* the truncated spawn's
work is committed: branch deletion alone cannot clear that debris, and the debris aborts the
reset's own checkout. So one destructive path, one mental model. `convoy clean` remains the
verb for restoring a workspace **without** starting a run (it takes no lock, pays for no seat
probe, and closes the killed run's ledger entry); run `convoy clean --dry-run` first to see
exactly what either will remove. It is the cleanup before starting over, never before a
resume: it deletes the `integration` branch `--resume` continues from, so a resume's
cleanup is the tree-only `git reset --hard` and then `git clean -fd` above. Deleting a halted PR's
branch by hand is not necessary; `--resume` already does it.

`outputs/spawns.jsonl` is
append-only **across** runs — each run's lines carry a unique `run_id` (a sortable
`%Y%m%dT%H%M%SZ` stamp plus a short random suffix, e.g. `20260705T140000Z-a1b2c3d4`, so
two runs in the same second stay distinct), so a reader selects the latest `run_id`; a `convoy_run` summary
already scopes to the run it just executed. Sharing one workspace between two concurrent
runs is not supported.

## Cost & latency

Cost is the sum of the nested `claude -p` spawns — one implementation spawn per PR,
plus up to `max_fix_attempts` fix spawns when a gate goes red. It scales with the
**model tier** (an Opus run costs far more than Haiku), effort, brief size, and PR
count. The gate checks themselves are local commands (near-free).

- **Cost (MEASURED):** roughly **0.04 USD per spawn** at the `weak` tier, `effort = low`, on
  small briefs (13 spawns totalled ~0.54 USD in a dogfooding run on the model the `weak` tier
  resolved to in v0.1.0, July 2026; not re-measured since). A
  clean single-implementation PR is about one spawn; budget a few spawns per PR if
  the fix loop engages. A stronger tier multiplies this by a lot.
- **Latency (ESTIMATE):** each spawn is a full headless agent run — tens of seconds
  to a few minutes at low effort / small tasks, longer at higher effort or larger
  tasks. v1 runs PRs **sequentially** in dependency order (no parallelism), so
  wall-clock is roughly the sum of the spawns plus the gate commands.
- **Long or autonomous runs:** `convoy_run` blocks for the entire series (minutes to
  hours) unless you pass `detach: true`, which is what to do. Detached, it returns a
  handle at once and you poll `convoy_status` with the returned `run_id`. The other
  supported pattern is the CLI in a background shell: `convoy run <series.toml>` from the
  workspace directory (the CLI uses the current directory as the workspace) with output
  redirected — `convoy status <series.toml>` reports on that run too, since it reads only
  the ledger. `outputs/spawns.jsonl` is appended line by line as the run proceeds. The CLI
  and the MCP tool drive the same engine, so the run and its telemetry are identical.
- **Seat probe (per real run):** before any git mutation, convoy runs one minimal,
  tool-less, budget-capped (0.05 USD) probe spawn per distinct model the run can spawn on
  — the `[governance]` model plus any per-PR override, usually 1-3 in total — so an
  expired seat, an exhausted usage limit, or a model the seat cannot access fails the
  run clean (a `kind: "seat"` pre-flight problem) instead of at that PR after branches
  were staged. It stops at the first dead model. `dry_run` never spawns, probe included.

Per-role budgets are hard caps: a spawn cut off by its `--max-budget-usd` is treated
as truncated, untrustworthy work — the run halts `budget` (exit 4) rather than gating
a partial result. Set budgets with headroom.

## When not to use it

- **A single quick edit or one-shot task** — a direct agent turn does it without the
  DAG, gate, and telemetry overhead. convoy earns its keep across several PR-sized
  steps, not one.
- **Interactive, human-in-the-loop PR review** — v1 is headless and autonomous, with
  no checkpoints. If you want to review each step as it lands, that is the normal
  Claude Code workflow, not convoy.
- **You still need to decide what to build or write the spec** — convoy runs a series
  you already have (v1 does not decompose or author one). Author the series.toml +
  prompts first (start from `convoy_init`).
- **A latency-sensitive path** — anything a user is waiting on live. A run is minutes
  to hours.
- **No co-located authenticated `claude` seat** — the per-PR `claude -p` spawns can't
  run without one.
- **No git workspace or relative `[paths]`** — pre-flight does not verify either
  (a missing repo fails at staging; a relative path resolves against the engine's
  working directory). Set up the repo and absolute `[paths]` first.
- **You need PRs to run in parallel** — v1 is strictly sequential by dependency order.

## Adopting convoy in an existing project

An adopting repo commits nothing for the runner: no fixture, no config file, no convoy
section anywhere in the tree. (The standalone gate is the one opt-in: a project that
wants it commits `.convoy/gate.toml`, scaffolded by `convoy gate --init`, and keeps its
held-out oracles out-of-tree under `CONVOY_ORACLES`.) A series.toml and its per-PR
prompt files are authored on demand for the job
at hand, and since `[paths]` are absolute they can live entirely out-of-tree alongside
`outputs`. The scored agent inherits the workspace's own conventions — its AGENTS.md /
CLAUDE.md — through the spawned `claude -p`, which runs with the workspace as its working
directory; convoy injects nothing of its own (config isolation strips the *operator's*
config dir, never the workspace's files).

The boundaries are deliberate scope decisions, not gaps:

- **No prompt-injection assembly.** A PR's brief is the authored prompt file, passed to
  the spawn verbatim; convoy composes nothing around it (the fix brief's appended
  failing-checks section, above, is the one exception).
- **No consumer or stage hook mechanism inside a run.** There are no pre/post callbacks
  to register in a series; the deterministic `[[checks]]` gate is the only project code
  a run executes around the spawns. (The plugin's hooks — `SubagentStop` and
  `PostToolUse` — are that same gate on the *orchestrator's* side: they run in the
  operator's session, never inside a scored spawn, which config isolation keeps free of
  plugin hooks.)
- **Telemetry is economy plus gate outcomes** — tokens, turns, cost, duration, verdicts.
  It is not a reflection journal; there is no qualitative self-report channel.

One calibration datum for the small end: a three-small-PR series has shipped 3/3
attempt-0 for ~3.18 USD and ~8 minutes of agent time — the per-series overhead is small
enough that a series pays off even for small jobs.

## Setup (first run)

If the `convoy_run` / `convoy_init` tools aren't available yet, install the plugin —
**no clone needed** (`uv` must be installed):

1. **Install from GitHub** as a pinned plugin:
   `claude plugin marketplace add grimaldost/convoy`, then
   `claude plugin install convoy@convoy`. The plugin runs from its own cache clone;
   local edits never perturb it. It launches the server with
   `uv run --project ${CLAUDE_PLUGIN_ROOT} python -m convoy.interface.mcp`.
   A plugin install does not put `convoy` on PATH, so the CLI verbs this skill names
   (`convoy validate`, `convoy gate`, ...) need one of two forms:
   `uv tool install git+https://github.com/grimaldost/convoy` (on PATH, at the tool's own
   pin) or `uvx --from ${CLAUDE_PLUGIN_ROOT} convoy ...` (the copy the MCP server runs).
2. **Co-located `claude` seat** — `convoy_run` spawns `claude -p` per PR, so run on a
   machine with an authenticated Claude Code seat (`claude --version`).
3. **A series to run** — a git workspace plus a series.toml whose `[paths]` are
   absolute and whose `outputs` dir is out-of-tree. `convoy_init "/abs/dir"` writes a
   correct, runnable example (series.toml, a prompt, an out-of-tree oracle for a
   blocking independent check, and a git-initialized `workspace/` on the base branch).
4. **Verify with no spend:** call `convoy_run` with `dry_run: true` — a clean series
   returns `{ "ok": true, "outcome": "validated" }`.

## Example

Scaffold a starter series, then validate it for free before spending:

> Call `convoy_init` with directory "/abs/demo". Then call `convoy_run` with
> series_file "/abs/demo/series.toml", workspace "/abs/demo/workspace", and
> dry_run true.

When the dry run returns `outcome: "validated"`, drop `dry_run` for the real run and
read the result's `economy` and `prs` — and `telemetry_path` for the full per-spawn
trace.
