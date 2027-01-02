# convoy — the serving layer

> Draft, 2026-07-09 (rev. 2026-07-25, resynced with 0.2.0: the seat probe now
> covers every distinct model, and the envelope carries a per-PR
> `effective_model`). Read [00-overview.md](00-overview.md) first. The serving
> layer postdates the founding docs (it shipped in 0.1.0/0.1.1 and after; see
> `CHANGELOG.md`): one request-level run operation shared by two surfaces — the
> `convoy run` CLI and an MCP stdio server — plus the safeguards around a run's
> lifecycle and the packaging that lets an agent install and drive convoy as a
> plugin. Everything here is shell (`src/convoy/interface/`); the core is
> untouched.

## One operation, two surfaces

`run_series_headless` (`interface/run_service.py`) is the request-level
operation extracted from the `convoy run` CLI: pre-flight, workspace lock,
config isolation, seat probe, optional fresh reset, output-dir creation, and
engine wiring, in one tested path. Both surfaces call it; neither owns a private run
path that could drift.

It raises typed errors instead of exiting: `PreflightError` (carrying every
located `Problem`) when pre-flight is not clean, and the engine's
`GovernanceError` / `GitError` / `OSError` unchanged; the workspace lock raises
`WorkspaceBusyError`. Each caller maps them to its own surface — the CLI to an
exit code and a stderr message, the MCP tool to a structured result. The other
verbs share their internals the same way: `convoy validate` calls `preflight`
(`interface/preflight_probe.py`, tree-blind structural checks only), `convoy_run`
with `dry_run=true` calls `start_report` (the same start pre-flight the run uses,
including the tree read), and `convoy init` and `convoy_init` both call `scaffold`
(`interface/scaffold.py`).

## The run lifecycle — safeguards in order

A real run passes these stages, in this order (`run_series_headless`):

1. **Pre-flight** — structural checks (prompts exist, `outputs` out-of-tree, the spec pin
   resolves and matches, asset isolation), filesystem probes, a read of the working tree
   for uncommitted changes, and consistency checks on the options themselves (whether
   `resume` or a reused `run_id` makes sense). A `PreflightError` here precedes any side
   effect: no lock, no spawn, no git mutation. Pre-flight returns a `PreflightReport` carrying
   two lists: the blocking `problems` that decide runnability, and non-blocking `advisories`
   that do not — today: a PR that phase-scoped checks leave with no blocking check, so it
   integrates unverified; a check declaring an `asset` no lane will read; and a blocking gate
   whose declared paths leave test files in the workspace unrun, so a green gate claims more
   than the tree warrants.
   Only `problems` raises; advisories are reported and the run proceeds. They are
   reported on **every** path, the run included: on a run they ride the `run_start`
   telemetry line and the reporter narrates them under the run header. Until 0.7.0 the
   run path computed them and dropped them, so the ungated-PR advisory said nothing on
   the run that actually integrated the unverified PR.
2. **Workspace lock** (`interface/workspace_lock.py`) — an exclusive lock file,
   `<workspace>/.git/convoy-run.lock` (under `.git`, so it never dirties the
   tracked tree), created with `O_CREAT | O_EXCL` and holding the run's pid. A
   second run against the same workspace raises `WorkspaceBusyError` instead of
   interleaving git operations. Held from right after a clean pre-flight through
   the end of the run; released on both normal and error exit. A hard-killed
   process (no `finally` ever ran) can leave a stale lock; the error message
   says it can be removed by hand.
3. **Seat probe** (`interface/seat_probe.py`) — a minimal spawn through the
   *same* adapter and credential-only config dir the scored run will use, run
   once per **distinct model the run can spawn on** (the `[governance]` model
   plus any per-PR override), in first-PR-seen order: a tool-less brief (`Reply
   with exactly: ok`), low effort, default permission mode, a $0.05 budget cap,
   a 120-second timeout. An `'infrastructure'` classification (expired seat,
   usage limit, retry exhaustion, or an invocation the CLI refuses outright) or a
   CLI that cannot start becomes a
   `kind='seat'` pre-flight problem — located at the section that *declared* the
   failing model, `[governance]` or the overriding `[[prs]]` table — and the run
   stops with zero side effects, before the fresh reset or any branch is staged.
   Probing stops at the first dead model: once the seat is proven unable to
   serve one, there is nothing to gain by paying to probe the rest. `'ok'` and
   even `'budget'` pass: the seat answered. The probe is pre-flight, not a
   scored spawn — it writes no telemetry line, and it costs ~$0.05 per distinct
   model (usually one to three).
4. **Optional resume** — with `--resume` / `resume=true`, the run continues the
   existing integration branch instead of creating one, and skips every PR whose
   work that branch already contains. Two consistency checks run in pre-flight,
   before any side effect: `resume` with `fresh` is rejected (fresh deletes the
   branch resume continues from), and `resume` with no integration branch is
   rejected rather than quietly starting a full run, which is the expensive
   failure when the real cause is a wrong workspace. "Already contained" means a
   **strict** ancestor (`Git.is_merged_into`), not mere containment: a PR branch
   whose implementation committed nothing points at the same commit as the
   integration branch, and treating that as done would silently drop a PR that
   never landed.
5. **Optional fresh restore** — with `--fresh` / `reset=true`, the workspace is
   restored to base: `Git.discard_changes` and `Git.clean_untracked` first, then
   `Git.reset_to_base` (`interface/git.py`) checks out the base branch and
   force-deletes the integration branch and every PR branch the series names, so a
   completed or halted run re-runs without manual git surgery. The tree-restoring
   half is the same work `convoy clean` does, and it is here because branch deletion
   alone could not serve the common case: a `budget` or `infrastructure` halt returns
   before the truncated spawn's work is committed, leaving uncommitted changes and
   untracked files that abort `--fresh`'s own checkout. Two destructive paths with
   overlapping names and a gap between them became one. Off by default, and with it
   off nothing in the tree is touched: a leftover branch still fails loud exactly as
   before. `convoy clean` remains the verb for restoring a workspace without starting
   a run — no lock, no seat probe, and it closes the killed run's ledger entry.
6. **Engine** — the `outputs` dir is created and `run_series`
   (`interface/drivers/headless.py`) takes over.

## Config isolation — credential-only scored spawns

A scored spawn must not inherit the operator's ambient config — settings, hooks,
plugins, memory — or runs are neither reproducible nor comparable across
operators. `isolated_config` (`interface/config_isolation.py`) builds a
throwaway temp config dir holding *only* the authenticating credential (the
`.credentials.json` file, copied from `$CLAUDE_CONFIG_DIR` or `~/.claude` when
present; keychain-backed auth keeps no file there, so the dir is simply empty
and still authenticates). The spawn adapter receives it as `CLAUDE_CONFIG_DIR`;
the dir is removed on exit, including on error, with the credential file
unlinked first so the plaintext token is gone even if the directory removal
fails. The seat probe runs through the same isolated dir, so it proves the
credential the scored run will actually use.

The config dir is not the only route for memory. The CLI also reads
`CLAUDE.md`, `CLAUDE.local.md` and `.claude/CLAUDE.md` in its working directory and
in every directory above it, whatever `CLAUDE_CONFIG_DIR` says. A spawn working in a
repository under the operator's home would read the operator's own
`~/.claude/CLAUDE.md` as an ancestor's memory. So each isolated spawn also gets a
settings layer, passed with `--settings`, whose `claudeMdExcludes` lists the
instruction files above its working directory (`write_isolation_settings`). The
repository's own instruction files are left alone, since they are the project's
conventions. The layer lives in the isolated dir and is named after the working
directory, so spawns in different worktrees never share one. The isolated spawn's
env also turns off the account's claude.ai connectors
(`ENABLE_CLAUDEAI_MCP_SERVERS=false`), which reach a session whatever its config dir.

Alongside the config dir, the spawn env strips billing and routing overrides
(API keys, auth tokens, base-URL and alternate-backend variables — the C5
invariant, `interface/headless_spawn.py`).

Isolation is on by default with a deliberate escape: the CLI flag
`--no-config-isolation` or a truthy `CONVOY_NO_CONFIG_ISOLATION` environment
variable (read by the CLI entry point only), and the tool argument
`config_isolation=false`. Note the polarity: the flag turns isolation *off*,
the tool argument states it *positively*.

## The MCP stdio server

`src/convoy/interface/mcp/` is the agent-facing surface: a stdio server
(`python -m convoy.interface.mcp`, in-process Python) exposing four tools that
mirror the CLI verbs but return structured dicts instead of exit codes and
console text (`interface/mcp/server.py`):

- **`convoy_run(series_file, workspace, dry_run=false, config_isolation=true,
  reset=false, resume=false, detach=false)`** — run a series through the headless
  engine and return the summary envelope below. `dry_run` pre-flights for free: no
  git mutation, no spawn (seat probe included), no spend. `detach` returns a handle
  instead of a result (below).
- **`convoy_gate(workspace, series_file=None, phases=[], brief=false, log_dir=None, checks=[], at=None, task=None, members=None, base=None)`** — run the
  series' `[[checks]]` against the workspace once through `gate_service` and return the
  gate envelope. The gate standalone: no spawn, no git mutation, no workspace lock, no
  telemetry. It may wait for another gate of the machine first (below). The CLI twin is `convoy
  gate`; both emit the same envelope from the
  same fold, and both leave a folder with the run's record outside the workspace, in the store of the
  account unless named (`interface/gate_record.py` writes it and `interface/verdict_store.py` says
  where; its files are in [02-formats.md](02-formats.md)).
- **`convoy_init(directory)`** — scaffold the runnable starter series and
  return `{ok, created, series_file, workspace, next}`, naming the paths to
  hand straight to `convoy_run`.
- **`convoy_status(series_file, run_id='', workspace='')`** — report a run's state
  and economy so far from the ledger, including a run still in progress and a run
  this server never started. Spends nothing, holds no state between calls, writes
  nothing. `workspace` is optional and read for exactly one thing: the run lock
  there names its owner process, which is what tells `dead` apart from `running`.

Each tool offloads its blocking work with `asyncio.to_thread`, which keeps the
server's event loop responsive — but `convoy_run` itself still blocks until the
run completes, and a real run is minutes to hours. There are two ways not to wait:
the CLI in a background shell, or `detach=true`.

`convoy_gate` blocks too, and has no `detach`. A client may drop a call that lasts long, so a gate
whose checks can sum past 30 minutes, counting twice each one that a limit kills, since it is
repeated once by default, runs as `convoy gate --log-dir <dir>` in a background shell. A
gate that was dropped or stopped leaves its finished checks in the `results.jsonl` of its folder,
which a caller that passed no `log_dir` learns only from a full answer, never from a brief one
([ADR-0013](../adr/0013-a-gate-run-leaves-a-folder.md)).

**A gate waits for its turn.** Both surfaces and the hook run their checks inside a slot of the
machine, one gate at a time by default ([02-formats.md](02-formats.md), "One gate at a time";
`interface/gate_slot.py`). The machine is every account of it once an administrator ran `convoy
machine init`, which makes the folder they share (`interface/machine.py`), and the one account
before, and also where a folder in the system's place is a link or has one in it. A folder or
part there counts for other accounts only when it belongs to the system or to the group of the
administrators, as one made from an elevated prompt does; one that belongs to any single account,
an administrator's own included, is taken by that account alone. On POSIX that owner is root. The
two surfaces wait for another gate to end without a limit, unless the
machine sets one, and then run beside the other gate. The hook waits only for part of what its
timeout leaves, and then ends `busy` with no check run; with `hook_waits_for_slot = false` it does
not wait. The wait of a call counts towards what a client allows a call. Over MCP nothing about it
is written to stderr: `waited_s` and the `slot` advisories of the full answer tell it, and a brief
one does not. Each `convoy_gate` call hands its thread an event that is set when the call ends in
any way, so one that is cancelled while it waits, or whose server is shutting down, leaves the queue
within a moment and runs no check. A call cancelled after its turn has come still runs its checks to
the end, since a thread cannot be stopped, and holds its slot until then. A server that serves many
callers sets `wait_seconds`, or `CONVOY_GATE_WAIT_SECONDS` in its environment.

### Detached launch

`convoy_run(detach=true)` starts the run and returns at once with
`{ok: true, outcome: "started", state: "running", run_id, pid, telemetry_path,
result_path, log_path, next}` — a handle, not a result. `ok` reports the launch,
since the run has no verdict yet; `state` uses `convoy_status`' vocabulary so one
branch handles both envelopes.

The child is convoy's own CLI, started as `sys.executable -m convoy run
--run-id <id> --json` (`interface/detached.py`). Three things follow from that
choice:

- **One run path stays one run path.** No second engine wiring to drift.
- **The run id is pinned by the parent.** A handle the caller cannot poll by is
  not a handle, and the child cannot be asked afterwards what id it chose. Hence
  `--run-id`, which refuses an id the ledger already holds lines for: every fold
  selects by `run_id`, so reusing one would sum two runs' economies into a single
  envelope with nothing downstream able to detect it (a `kind='run_id'`
  pre-flight problem).
- **The child records its own verdict.** Under `--json` its stdout is exactly one
  envelope on every path, so `result_path` holds the answer even for a run that
  died before the engine wrote a ledger line. `convoy_status` reads that file when
  the ledger holds nothing under the id — otherwise a detached run that hit a busy
  workspace or an expired seat would report `running` forever. The ledger wins
  whenever it has anything; a half-written file does not parse and is treated as
  absent.

The **free pre-flight still runs in the calling process**, so a malformed series
is refused immediately: detaching is about not waiting for the run, not about
deferring what is knowable now. What genuinely needs the running process — the
seat probe, the workspace lock, git — is the child's to discover. `dry_run` takes
precedence over `detach`: a pre-flight is free and instant, so there is nothing to
detach.

Detachment is `start_new_session` on POSIX and `DETACHED_PROCESS |
CREATE_NEW_PROCESS_GROUP` on Windows. Neither escapes a **job object**: a host that
confines its children to a job with kill-on-close still takes the run down when it
exits. Convoy does not attempt `CREATE_BREAKAWAY_FROM_JOB` — that limit is usually
a deliberate host policy, and breaking out of it silently would be worse than
honouring it. A run killed that way stops advancing, which is what `convoy_status`
reports.

### A run whose driver is gone

The ledger records only completions, so `running` was derived from the *absence* of a
terminal line — which is exactly what a killed driver leaves behind. Every correct
long-run integration therefore reimplemented an OS process query on the side.

The lock supplies the missing fact. A run acquires the workspace lock before it writes its
first ledger line and holds it until it returns, and the lock has always recorded its
owner's pid; nothing read it back. `convoy_status`, given a `workspace`, does: a run with
ledger lines, no `run_complete`, and a lock naming a process that no longer exists is
`dead`. The terminal fields stay `null` — `dead` is the absence of an outcome, not one of
them — and the economy is final rather than partial.

Two limits are deliberate. **`dead` is claimed only on positive evidence**: no lock file at
all reads `running`, because the commonest way to see that is asking from the wrong
directory, and a false `dead` sends an operator to restart a run that is still spending.
And **a pid is reusable** once its process is gone, so a live check cannot answer for a run
that died last week and whose lock has since been cleared.

That second limit is why the recovery path writes the fact down rather than leaving it to be
queried. When `convoy clean` clears a stale lock it appends a terminal `run_abandoned` line
for the run that left it, if that run recorded no outcome of its own — the last moment at
which the abandonment is establishable. From then on the entry reads `finished` with
`outcome: "abandoned"`, whether or not any lock survives. It is the only write `clean` makes
outside the workspace, it is append-only like every other, and it is idempotent: the line it
writes is itself terminal, so a second `clean` finds a finished run and does nothing.

**The result envelope** is built by `summarize_run`: it reads the on-disk
`spawns.jsonl`, keeps only the lines tagged with this run's `run_id` (the file
is append-only across runs, so a reused outputs dir stays safe), and folds them
into `economy` totals (`total_cost_usd`, `cost_estimated`, token counts,
`num_turns`, `spawn_count`) plus a per-PR view (spawn count, any spawn still
`in_flight`, the implementation
spawn's `effective_model`, the *latest* gate verdict with the names of its
failing blocking checks, any skip reason). `effective_model` is keyed on the
`implementation` role rather than append order — a fix spawn's model never
overwrites it — and is `null` for a PR that never ran an implementation spawn.
The envelope also carries **`halt`** — `null` on a clean run, else the located reason the
run stopped, read from the `run_complete` line rather than threaded through `RunOutcome`
so the envelope stays reconstructible from the ledger alone. It also carries
**`advisories`** — always present, empty when there is nothing to say — from two sources,
in this order. The first is the `run_start` line, read the same way, so a run reports what
its pre-flight said and `convoy_status` can too, without having been the process that
pre-flighted it. The second is the spawn lines: one advisory of kind `external_write` per
command a spawn issued that writes outside the workspace (a push, a PR, a write to a named
GitHub repository), which the run did not gate. The same findings, with their `pr_id`, `role`
and `attempt`, are listed in **`external_writes`**, always present and empty when there were
none (see [02-formats.md](02-formats.md) for the scan and its limits). Neither source
affects `ok`, `outcome` or `exit_code`. The per-PR list is
capped at 50 with a `truncated` report; the complete per-line trace stays on
disk at the returned `telemetry_path`, referenced and never inlined. `ok` is
true exactly when `outcome` is `completed`, and the envelope carries the same
`exit_code` the CLI would have returned.

**Failure shape.** A run that cannot start returns `outcome: "usage"` rather
than raising: with `problems` (the located pre-flight list) for a
`PreflightError`, or with `error` plus an **`error_kind`** the agent can branch
on — `spec` (invalid or malformed series), `governance` (unresolvable
model/tier), `git`, `busy` (another run holds the workspace lock), or
`filesystem` (any other `OSError`) — classified by `_error_kind`.

## Subprocess hygiene under a stdio server

The stdio transport makes two ambient assumptions explicit (`interface/proc.py`,
`interface/streams.py`):

- **stdout belongs to the JSON-RPC stream.** Progress narration goes to stderr
  via the `Reporter` (the CLI's default); an MCP run uses the null reporter and
  narrates nothing. Convoy writes nothing about a gate to the server's stderr either: a host that
  does not read it lets the pipe fill, and the next write waits for ever. `convoy_gate` returns the
  run folder and what went wrong with it in `log_dir` and `advisories` of the full envelope; the
  brief one has neither.
- **No child may inherit the server's stdin.** A subprocess holding the
  inherited JSON-RPC input pipe keeps `subprocess` from ever seeing EOF — the
  hang fixed in 0.1.1. Gate, git, and scaffold children run with `stdin=DEVNULL`; the
  agent spawn gets its own pipe, closed at launch.
- **Hermetic git.** Every git invocation carries `GIT_HERMETIC_FLAGS`
  (`core.fsmonitor=false`, `maintenance.auto=false`, `gc.auto=0`) so no
  background daemon outlives the command holding an inherited handle.
- **One text policy.** Every text-mode child is decoded as UTF-8 with
  replacement (`TEXT_ENCODING` / `TEXT_ERRORS`), never via the locale default
  (cp1252 on Windows raises mid-run); both entry points call
  `harden_std_streams` so convoy's own output cannot raise `UnicodeEncodeError`
  on a legacy-encoded stream.

## Plugin packaging — the repo is its own marketplace

`.claude-plugin/plugin.json` declares the plugin and its MCP server (launched as
`uv run --project ${CLAUDE_PLUGIN_ROOT} python -m convoy.interface.mcp`);
`.claude-plugin/marketplace.json` lists that plugin with `source: "."`. The
repository therefore serves itself: `claude plugin marketplace add
grimaldost/convoy`, then `claude plugin install convoy@convoy` — no clone
needed, and the plugin runs from its own cache clone so local edits never
perturb it. A reference skill (`skills/convoy/SKILL.md`) ships alongside,
documenting the tool arguments, the result envelope, cost and latency, when not
to use the tools, and the full series.toml schema. `hooks/hooks.json` ships `convoy
hook` on `SubagentStop` (every agent type) and on `PostToolUse` for `Agent|Task`,
auto-registered when the plugin is enabled, timeout 1800 s. Both handlers run a guard
first, in shell form: `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen --no-sync --
python -I "${CLAUDE_PLUGIN_ROOT}/src/convoy/interface/hook_guard.py"`. The guard is
standard library only and reads the event; when the full hook would be silent and write
nothing — no gate spec found, or one in a project neither vouched for in
`CONVOY_TRUSTED_ROOTS` nor on the trust list — it exits 0 without starting `convoy`.
Otherwise it runs `uv run --project <plugin root> convoy hook` with the same stdin bytes,
passes on a SIGTERM or SIGINT it receives while that runs, and returns its exit code;
anything it does not understand (an explicit `CONVOY_GATE_SPEC`, a payload that is not a
JSON object, an unexpected trust file) is delegated. `--frozen
--no-sync` keeps uv from locking or syncing on the fast path; the delegated `uv run` syncs
as before. The handlers stay in shell form because exec form (`args`) needs a recent
Claude Code, and on an older client a bare `uv` would exit 2 and block every subagent. The
hook is inert until a project has a `.convoy/gate.toml`, and config isolation keeps it out
of every scored spawn. How the hook behaves for agents the Workflow tool starts (it fires,
judges a worktree-isolated agent against the session project, and does not reach the
messenger leg) is recorded in [the 2026-10-08 note](../notes/2026-10-08-subagentstop-under-workflow.md).

## A host that is not Claude Code

The gate needs nothing from the program that hosts the session except, in some layouts, the
session project. What a host that runs no Claude Code hooks and exports no session project gets:

- **The gate, by CLI and by MCP.** `convoy gate` and `convoy_gate` answer as they do anywhere else;
  whoever orchestrates calls one of them when an implementer finishes.
- **No hook leg.** `convoy hook` judges at `SubagentStop` and reports at `PostToolUse`, so it needs a
  host that fires those events with their payloads. Without one, nothing is gated unless it is asked
  for.
- **The trust list under `CONVOY_HOME`,** default `~/.convoy`. `convoy_gate` runs a discovered spec
  only when this machine trusts it, so a host that starts convoy with another home folder must also
  set `CONVOY_HOME` to the directory that holds `hook-trust.toml`, or every discovered spec is
  untrusted there.
- **The session project from `CONVOY_PROJECT_DIR`.** One absolute path of an existing folder, read
  ahead of `CLAUDE_PROJECT_DIR` by discovery, by the trust decision and by the hook's guard
  (`gate_service.session_project`). It adds a candidate spec and a candidate anchor, and grants no
  trust: `convoy_gate` and the hook still require it, while `convoy gate` runs the spec it discovers
  as the operator's own act. A relative value, or one that names no folder, is a usage refusal
  naming the variable (`error_kind: spec`, exit 3; exit 2 from the hook) wherever the project spec
  is discovered; an explicit series file needs no session project and does not read it.

Both variables belong in the environment convoy is started with. For `convoy gate` that is the shell
or the job that runs it. For the MCP server it depends on the host: one that passes its environment
to its MCP servers sets the variables in its own process environment, and one that does not sets them
in the server's entry in its configuration. The server's environment is fixed when it starts, so one
server process has one session project.

With no session project, most layouts are judged as they would be with one. The differences, on
`convoy_gate` (`convoy gate` runs an untrusted spec it discovers, with a note on stderr): a linked
worktree whose trusted sibling is the project, under an untrusted main checkout, is refused;
so is a nested spec nobody trusted inside a trusted project; a workspace outside the project and
outside any repository finds no spec; and a linked worktree with no spec of its own is judged by its
main checkout's trusted spec, not by the session worktree's. No layout runs an untrusted spec through
`convoy_gate` ([ADR-0012](../adr/0012-the-session-project-is-a-host-neutral-input.md)).

## CLI ↔ MCP parity

The two surfaces expose one engine; the mapping is mechanical.

| CLI | MCP tool | Notes |
|---|---|---|
| `convoy run SERIES [--workspace DIR]` | `convoy_run(series_file, workspace)` | the CLI defaults the workspace to its working directory; `--workspace` makes it explicit, as the tool's argument always was |
| `convoy validate SERIES [--workspace DIR]` | `convoy_run(..., dry_run=true)` | both run pre-flight for a full series without spawning (seat probe included) or mutating, but differ in scope: `validate` calls `preflight` (tree-blind structural checks only), while `dry_run` calls `start_report` (the same start pre-flight a real run uses, including the tree read, and the refusal of a check that declares `reads`, which `validate` accepts). Advisories print to stderr / fill the `advisories` key, and change neither the exit code nor `ok`/`outcome` — so `validate` can write to stderr and still exit `0`. `validate` also prints a `gate` advisory for each PR whose tag `--phase` would refuse, in a series that scopes a check (`core.preflight.unlisted_phases`; `dry_run` and a run leave it out), and a `spec` advisory for each name in the file that convoy tells as unread (`env` under `[series]` among them; and, with `phases_from`, for `[[prs]]` phases that differ only in case or end spaces), and kind `pins` for a pinned file outside the workspace that is not as pinned (a problem when the check blocks, else an advisory; `preflight_probe.check_pins`), and kind `requires` for each check that names no command it `requires`, none of which `dry_run` carries, nor does a run. `validate` also refuses a file with a top-level `check` table, which `dry_run` and a run do only for a file with the schema stamp. **One deliberate asymmetry:** the CLI additionally accepts a gate-only file (no `[branches]`/`[paths]`/`[review]`/`[[prs]]`), validating it against the gate's spec-decidable refusals and printing `ok (gate-only)`, or the gate loader's reason for refusing a file with `[[checks]]` and neither `[branches]` nor `[[prs]]`; one in a `.convoy/` folder is loaded with the oracles default a gate that finds it uses, so in a linked worktree with its anchor's (`gate_service.oracles_root_for`). For a gate-only file alone it also warns on stderr when the limits of the checks a hook may run add up to more than the gate budget of 1500 s, or leave a firing of the hook less than 60 s for its two waits (below), and says how long that is, and that Claude Code may kill the hook when the limits, the time to end the checks and the hook's margin pass its timeout together. Of a full series it says neither, although a project spec may be one and the hook then runs it. The MCP dry-run loads with `load_series` only and answers `outcome: "usage"`. The tool's caller already has `convoy_gate` for that file, and its envelope says more than a dry-run's `ok` would |
| `convoy gate [SERIES] [--workspace DIR] [--phase TAG]... [--check NAME]... [--at POINT] [--task ID] [--members IDS]... [--base COMMIT] [--json] [--brief] [--log-dir DIR]` | `convoy_gate(workspace, series_file?, phases, brief, log_dir?, checks?, at?, task?, members?, base?)` | the gate standalone — run the series' `[[checks]]` once against the workspace, through the same runner and verdict as a run's per-PR gate (it alone repeats a killed or unsteady check, [01-gate.md](01-gate.md), "Repeats"); no spawn, no branch, no workspace lock, no telemetry; it waits for a slot of the machine first ([02-formats.md](02-formats.md), "One gate at a time"). `SERIES` may be a full series.toml or a minimal `[series] id` + `[[checks]]` file (`load_gate_spec`); omitted on either surface, the project spec is discovered from the workspace — `$CONVOY_GATE_SPEC` when the launching process set it (refused when missing), then `.convoy/gate.toml` in the workspace and its parents, nearest first, then the session project's (`$CONVOY_PROJECT_DIR`, else `$CLAUDE_PROJECT_DIR`; `gate_service.session_project`), then a linked worktree's main checkout's (`gate_service.find_gate_spec`); a spec found outside `.convoy/` governs the workspace (`gate_root`): trust, the hook log and the oracles default key on the workspace, not on the directory the file sits in — and the oracles default keys on one decision the scaffold shares (`gate_service.anchor_of`): a tree with its own trust entry or a spec of its own keys on itself, and a linked worktree checking out its anchor's spec keys where the anchor does, never on the worktree's own directory name; a discovered spec goes through the hook's own decision and fallback (`gate_service.judged_target`) and runs in the workspace given, and a refusal names the checkout to trust, never the worktree (`gate_service.trust_hint`); a discovered spec must be trusted on this machine (the model chose the workspace argument, so the tool holds it to the hook's standard) — trust covers discovered specs, while an explicit `series_file` is the caller's act, and the refusal of an untrusted discovered spec is addressed to the operator and names no argument that would skip it — and a project spec loads with `CONVOY_ORACLES` defaulted to `~/.convoy/oracles/<project dir name>` (`gate_spec_env`). `--check` / `checks` selects by name (`core.gate.checks_for_names`: declaration order, each once) under the same guards, and both envelopes carry `partial`, true exactly when names selected; in plain text the CLI also says so on stderr, with how many of the file's checks ran, and there and beside `--brief` it names the checks a selection left out, those of the other judging point, and says when none ran. A gate judges at one point, `--at` / `at` (`attempt` by default), and `--task` / `task` or `--members` / `members` name the `[[prs]]` tasks it judges; `--base` / `base` is the commit a check that declares `reads` is given ([02-formats.md](02-formats.md), "Choosing what a gate runs"). These map to usage rather than a verdict: an unknown phase tag, a check name no check has, a check name together with a phase tag or naming a check that gates none of the tasks or is not judged at the point, a selection with no blocking check, a phase or a task asked for that no blocking check covers, an empty selection (both unless every task named states `ungated`), a task argument that has no answer, a `reads` check without what it needs or given a task id that cannot be written into its command, unbacked isolation on a blocking independent check (the run reports the same defect at pre-flight), and, with `error_kind: spec` as well, no spec found and a named log dir that cannot be used. Both surfaces emit the same envelopes from `gate_envelope` / `gate_usage_envelope` — the CLI's `--json` usage paths included. The envelope carries `repair_brief` (`core.gate.repair_brief`, the same failing-checks section the run's fix loop briefs a fix spawn with, `''` when green; a red of any class but `product` is listed in it apart from the reds to repair, with the role that acts) and `convoy_version`, so a caller orchestrating its own repair appends the section rather than rebuilding it. Each `checks` entry records what ran: `command` (the check's `run`), `env_names` (the sorted names the file set in its environment, never a value; [02-formats.md](02-formats.md)), `timeout_seconds` (the limit it had), `pin_failed` (true when a file the check pins was not as pinned, which is why its command did not run; [02-formats.md](02-formats.md)), `class` and `runs` ("The class of a red" there), `duration_s` (wall time from a monotonic clock, `null` for a command that did not run, as after a failed pin) and `output_tail` (the labelled tails of both streams under the budget a red's `detail` uses, without its `exited N:` line, kept on a pass as on a red; `detail` and `repair_brief` are unchanged), with `output_truncated` (whether that tail leaves out any of the output) and `output_path` (the file that holds all of it, `null` when there is none). `log_dir` is the folder the run left, named by `--log-dir` / `log_dir`, or a new one in the store of the account ([02-formats.md](02-formats.md), "The store"), and `run_id` its name; both surfaces and the hook hand `run_gate` the recorder of `verdict_store.gate_recorder`, which writes nothing under `record = false`. The envelope records `started_at` and `finished_at` (ISO 8601, UTC, with offset, around the checks' execution), `waited_s` (the seconds the gate waited for its slot before that, 0 when one was free, `null` when it ran without taking one) and `head`, the workspace's `HEAD` commit at gate time (`git rev-parse HEAD`, probed once in `gate_service.run_gate` with the other two as defaulted `GateOutcome` fields; `null` outside a git work tree, in a repository with no commit, with no `git` on `PATH`, or when git does not answer: the probe never raises). `head` names the commit the work stands on, not a claim that the working tree was clean, since a gate usually judges uncommitted work. `clean` says whether it was, before the first check and after the last, with `HEAD` unmoved and no file git was told not to look at; `tree` is the tree hash of `head`, `path_in_tree` the workspace's folder in it, `at`, `task`, `members` and `base` say what was asked, `not_applicable` names the checks of the other judging point, `left_out` lists those of this point that the run did not select, and each `checks` entry has a `definition`, a digest of its `run`, `independent`, `asset`, `pins` and environment names (`core.coverage.definition`). Both surfaces ask `run_gate` for the first three (`tree_facts`, answered by `interface/tree_probe.py`), and so does the hook for the envelope of its run folder, unless it leaves none; [02-formats.md](02-formats.md) says what each holds. These are fields of `CheckResult` and `GateOutcome` and reach no run telemetry, nor does the whole output of a check. It also carries `environment` (`{shell, bash, lang, lc_all, lc_ctype, platform}`: the shell a check runs under, `COMSPEC` on Windows and `/bin/sh` elsewhere, the host PATH's `bash`, the host's `LANG`, `LC_ALL` and `LC_CTYPE`, and its system by Python's name, read through `gate_service.host_facts`) and `advisories`, which hold first the file's `spec` advisories, about names convoy does not read (which of them are told: [02-formats.md](02-formats.md)) and, with `phases_from`, one for `[[prs]]` phases that differ only in case or end spaces (`GateSpec.advisories`; `convoy gate` prints them on stderr before the checks too, and the brief envelope and the hook do not carry them), then the `shell` advisories of `core.gate.shell_advisories` over the selected checks: on Windows one for a `bash` that resolves to the WSL launcher (`System32` or the `WindowsApps` alias; judged by the host's `PATH`, or by the one the file sets for the check) and one per check whose command opens with `sh `, `bash ` or `env `, none elsewhere; then a `record` advisory when the run has no folder, or lacks a file of it; then those of the machine's slots, `slot` for a wrong value in `machine.toml`, for a gate that asked for a slot and got none, or for one that a gate started by its checks cannot recognise, and `spec` for a key of that file convoy does not read. `--brief` / `brief=true` return `gate_brief_envelope` — `{ok, outcome, repair_brief, partial, classes, convoy_version}` only — for a caller reading the verdict inside a model turn. **CLI-only:** `--init [--independent NAME]` scaffolds the project spec (`interface/gate_scaffold.py`) — a scaffold is an operator act, and `convoy_init` scaffolds the runner's starter series, not a project gate |
| `convoy verify [SERIES] --results DIR [--commit REV] [--accepted FILE] [--pass-accepted] [--platform NAME] [--phase TAG]... [--workspace DIR] [--json]` | — | CLI-only: which blocking checks the tree of a commit has passed in the folder of the workspace, from the envelopes gates left under a folder. `core/coverage.py` decides over parsed files and `interface/verify_service.py` reads them and asks git; it runs nothing of the series and writes nothing, so it asks for no trust. The series file is found and read as `convoy gate` does and its checks are selected by the same function (`gate_service.select_checks`). Exit 0 `covered`, 1 `uncovered`, 5 `accepted`, 3 `usage`; a result whose command did not run, as after a failed pin, does not count, and a red of a check that was not asked about is listed in `unasked_reds`; whoever merges passes a `SERIES` the implementer cannot write, or compares `spec_sha256`; what counts, what goes unnoticed (a changed `timeout_seconds`, for one), the states, the acceptance file and the report are in [02-formats.md](02-formats.md), and the reasons in [ADR-0015](../adr/0015-verify-answers-for-a-tree.md). No MCP twin: the caller decides on a merge, and is not the agent whose work is judged |
| `convoy machine init [--json]` | — | CLI-only: makes the folder that the gates of every account of the machine share (`interface/machine.py`), an administrator's act, which no agent's tool offers. Prints `created` or `exists`, exit 0; a folder that cannot be made, and one of which a part is a link or belongs to another account, also when it lacks nothing, is `usage`, exit 3 ([02-formats.md](02-formats.md), "The folder of the machine") |
| `convoy store prune [--json]` | — | CLI-only: deletes for good the run folders of the account's store that are older than `store_keep_days` of its `config.toml`, 90 days by default (`interface/verdict_store.py`). A person's act, which no agent's tool offers. Deletes the oldest first. Prints `pruned`, exit 0, with the limit and where it came from, each folder as it is deleted, and what was left and why; `usage`, exit 3, with nothing deleted, for an unusable `config.toml` or store ([02-formats.md](02-formats.md), "Pruning the store") |
| `convoy hook` | — | CLI-only: the gate as a Claude Code hook around subagent dispatch (`interface/hook.py`), two legs. Each gate it runs leaves a run folder in the store of the account, which the line of `.convoy/hook.log` names in `log_dir` and nothing printed does; a `config.toml` of the account that cannot be used is answered as a gate file that does not load. `SubagentStop` is the judge: it reads the subagent transcript (`agent_transcript_path`) for the brief's `[convoy-phase: <tag>]` and for mutating tool use, skips read-only subagents, runs `gate_service.run_gate`, at `attempt` and without the checks that declare `reads` (`gate_service.hook_selection`; when that leaves no blocking check it runs nothing, writes a `not_judged` line and exits 0 on both legs), in the root of the project the discovered spec governs (`gate_service.gate_root`), which can differ from the event's `cwd` (a subdirectory of the project); a worktree-isolated agent is judged in its worktree — by the worktree's own spec when it carries a vouched one, else by the anchor's trusted spec run there (`gate_service.gated_tree`) — and a blocked verdict names the judged tree (`convoy gate: judged <tree> against <spec>`), and on a blocking red exits 2 with the repair brief (the subagent's reason not to stop) unless `stop_hook_active` says this is already the retry, when the residual red is recorded and the subagent may stop. `PostToolUse` on `Agent|Task` is the messenger for synchronous dispatch: it reuses the judge's verdict for the same `agentId` from `.convoy/hook.log` of the tree it discovers (within an hour; a worktree agent's judge logs in the worktree's anchor, so the session-project messenger finds it; else it runs a full gate of its own in that tree, up to the gate budget — except for a dispatch whose tool input says `isolation: "worktree"`, which with no judge record is logged `skipped` and reported on stderr as not judged, because that tree is the orchestrator's checkout and not the agent's) and on a residual red exits 2 with the brief for the orchestrator; when no blocking red is of class `product` neither leg asks for a fix: each names the reds, their classes and who acts, the judge runs the gate again at the next stop and then lets it through as `not_judged`, and the messenger reports such a `not_judged` stop with exit 2; an `async_launched` dispatch is recorded, not gated. Discovery: the event's `cwd` and its parents, nearest first, then the session project (`$CONVOY_PROJECT_DIR`, else `$CLAUDE_PROJECT_DIR`), then a linked worktree's main checkout. Exit 0 silent (no spec, untrusted, non-dispatch tool, read-only subagent, green); exit 2 with a one-line reason when the gate could not run, or when the payload is not a hook event (empty, malformed, or not a JSON object on stdin). An error that convoy did not foresee is a gate that could not run too (`hook._unforeseen`). On the retry a gate that could not run, whatever the reason, is a `not_judged` stop, which the messenger reports with exit 2. One that ends before the hook knows that the spec is trusted has no line, since it may be in a project nobody trusts: its retry says the reason on stderr, with exit 0. Only regular files are opened as the log and the locks (`fs_probe.open_regular`): a log that is something else is told on stderr and the verdict stands, and something else in the place of a lock goes by its age, but a folder is a gate that could not run. A firing that runs a gate first waits for a slot of the machine, unless `hook_waits_for_slot` is `false`, and then for the judge lock of the tree (`.convoy/judge.lock`), never the other way round, so it holds no tree while it waits for the machine. Both waits come out of one plan (`hook.time_to_spare`): the hook timeout less its margin, 20 s for what it asks git, the sum of the limits of every check of the file that a hook may run (judged at `attempt`, with no `reads`), also when a marker scopes the gate, the time to end each of them when it passes its limit, and the time already spent. Of that the judge lock is left 270 s, or half when there is not twice as much, and the slot gets the rest. When no slot comes free in that time, or in the machine's `wait_seconds` when that is shorter, or the judge lock does not, the firing gives up with no check run (exit 2, `busy`, with `waited_for` `slot` or `tree`); it always takes what is free at its first look. A retry that gives up again is recorded as `not_judged`, and a messenger that finds that line exits 2. A queue that cannot be used is no wait that ended: the gate then runs without a slot. The hook's gate has a deadline, the hook timeout less its margin counted from the start of the firing, and a repeat of a check starts only when its limit, the limits of the checks still to run, the time to end each of them and the second look at the tree fit before it. The hook asks git which tree it judges and whether that is clean, before its first check and after its last, for the record alone: all the questions of one look take at most 10 s (`gate_service.LOOK_LIMIT_SECONDS`), those after the checks also no longer than until the deadline, and what git has not answered by then is `null` and changes no verdict. One JSON line per firing in `.convoy/hook.log`, with the `class` of each check, `left_out` (the checks not run, with why), `waited_s` (the seconds waited for the slot, `null` when the firing had none, also because its gate was refused before its turn) and `advisories` (what the envelope would say of the record and of the machine's slots) once the firing tried to run a gate; its `gate_ms` leaves the waits out, and is `0` for a gate that never started, as on a `busy` line. The hook prints nothing about them. Executes a project's checks only where `gate_service.trust_status` is `trusted`: the project root is on the per-machine trust list with the spec's hash (`CONVOY_HOME/hook-trust.toml`, written by `convoy gate --trust`), or in `CONVOY_TRUSTED_ROOTS` from the launching process, or the root is a linked git worktree whose anchor (`gate_service.trust_anchor`: the trusted session project, else git's main checkout) has a pinned entry its own spec still matches and the worktree's spec matches with line endings normalised (`gate_service.trust_decision`) — a differing worktree spec is refused once and let through on the retry, recorded, and when no anchor can vouch the anchor's own trusted spec is judged instead, run in the agent's worktree, and the verdict says so (`gate_service.fallback_gate`); a worktree spec nothing trusted vouches for, under a trusted checkout with no spec, runs nothing and leaves an `untrusted` line in that checkout's log; a blocked verdict names the judged tree, and a green in another tree than the agent's (a separate repository nested in the project) says so on stderr and in `hook.log` (`tree_mismatch`); an untrusted spec runs nothing and writes nothing, a changed spec is refused loudly, a workspace under a `convoy run` lock is refused. Reads the event as UTF-8 bytes. The judge reads the subagent transcript for the brief, the model and the tool use (anything not on the read-only list is a write); the messenger reuses the judge's record keyed on session and agent. No MCP twin: the caller is Claude Code itself |
| `--no-config-isolation` / `CONVOY_NO_CONFIG_ISOLATION` | `config_isolation=false` | polarity inverted; the env escape is read by the CLI entry point only |
| `--fresh` | `reset=true` | the same restore path: discard, clean, then `Git.reset_to_base` |
| `--resume` | `resume=true` | continue the existing integration branch, skipping PRs already merged into it; rejected together with `--fresh`/`reset` |
| `--run-id ID` | — | pins the run id instead of minting one; the tool mints its own, and only needs the flag to pin a *detached* child's. An id already in the ledger is refused either way |
| a background shell | `detach=true` | the CLI's answer is the operator's shell; the tool's is a detached child of the same CLI, returning `outcome: "started"` plus the `run_id` to poll |
| `--quiet` | — | an MCP run is always silent (null reporter); the CLI narrates to stderr by default |
| `convoy status SERIES [--run-id ID] [--workspace DIR]` | `convoy_status(series_file, run_id, workspace)` | the same ledger read; `--json` gives the CLI the tool's envelope verbatim. The CLI defaults the workspace to its working directory, the tool never guesses one |
| `convoy clean SERIES [--workspace DIR] [--dry-run]` | — | the recovery verb: no tool equivalent, because it is destructive and takes no run. It restores the tree `--fresh` cannot (uncommitted changes, untracked files) and closes a killed run's ledger entry |
| `convoy unlock SERIES [--workspace DIR] [--force]` | — | the safe recovery verb: no tool equivalent. Releases a stale run lock and nothing else — no discarded changes, no deleted branches — and closes a killed run's ledger entry the same way `clean` does. This is what a `dead` run's status message names, since `clean`'s tree-wiping steps would delete the branches `--resume` needs. Refuses when `workspace_lock.lock_ownership` says the lock's owner is still alive — the same predicate `convoy status` reads its `dead`/`running` split from — naming the pid; `--force` overrides for a reused pid or a distrusted check |
| `convoy init [DIR]` | `convoy_init(directory)` | the same scaffold; the tool result names the follow-up `convoy_run` arguments |

| CLI exit code | MCP result |
|---|---|
| `0` completed | `outcome: "completed"`, `ok: true`, `exit_code: 0` |
| `1` blocked | `outcome: "blocked"`, `exit_code: 1` |
| `2` infrastructure | `outcome: "infrastructure"`, `exit_code: 2` |
| `4` budget | `outcome: "budget"`, `exit_code: 4` |
| `3` usage | `outcome: "usage"`, with `problems` (pre-flight) or `error` + `error_kind` ∈ {`spec`, `governance`, `git`, `busy`, `filesystem`} |
| `convoy validate`: `0` / `3` | `dry_run`: `outcome: "validated"` (`ok: true`) / `"usage"` with `problems`. `advisories` is always present (empty when there is nothing to say) and never affects either |
| — | `detach`: `outcome: "started"` (`ok: true`, `state: "running"`), carrying `run_id`, `pid`, `telemetry_path`, `result_path`, `log_path`. No exit code: the run has not finished |

An executed run's envelope carries `exit_code` alongside `outcome`, so a
consumer that already branches on the CLI's codes needs no second mapping.
