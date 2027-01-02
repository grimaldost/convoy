<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/convoy-hero-dark.svg">
  <img alt="convoy" src="assets/convoy-hero-light.svg" width="100%">
</picture>

[![ci](https://img.shields.io/github/actions/workflow/status/grimaldost/convoy/ci.yml?style=flat-square&labelColor=2A3238&label=ci)](https://github.com/grimaldost/convoy/actions/workflows/ci.yml)
[![version](https://img.shields.io/github/v/tag/grimaldost/convoy?style=flat-square&labelColor=2A3238&color=7F4400&label=version)](CHANGELOG.md)
[![python](https://img.shields.io/badge/python-3.14%2B-7F4400?style=flat-square&labelColor=2A3238)](pyproject.toml)
[![license](https://img.shields.io/badge/license-Apache--2.0-7F4400?style=flat-square&labelColor=2A3238)](LICENSE)

**convoy** decomposes work into a series of PR-sized tasks, drives a coding
agent to implement each one, gates every result against deterministic checks,
integrates the green branches, and records what each step cost.

The gate is the part under development. The runner is frozen: it takes only security fixes,
fixes for defects that corrupt data or a workspace, the replacement of a legacy floor model
id, the removal of its parts, two defects in how a spawn ends at its timeout, and what one
series of gate work changes in the run, and it is
retired only after an end-to-end run in which the gate's judge fires for agents the
Workflow tool starts ([ADR-0011](docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md)).

## Quick start

Requirements: git, [uv](https://docs.astral.sh/uv/), and a co-located
authenticated Claude Code seat — convoy spawns `claude -p` per PR, so a real
run spends real money (`validate` and `dry_run` are free).

```sh
uv tool install git+https://github.com/grimaldost/convoy

convoy init demo                 # scaffold a runnable starter series
cd demo/workspace
convoy validate ../series.toml   # free preflight: spec, DAG, paths, assets
convoy run ../series.toml        # the real thing: spawns one agent, gates, integrates
```

The starter series implements one trivial PR under a $1 budget with one
blocking check, so the first run costs cents. Afterwards, look at
`demo/outputs/spawns.jsonl` — the telemetry ledger (economy + gate events) —
and the workspace's `integration` branch, the merged result.

`convoy run` and `convoy validate` use the current directory as the scored
workspace — run them from the workspace, pointing at the series file — or name
it explicitly with `--workspace <dir>` (`-w`) to drive a tree your shell is not
sitting in.

To drive convoy from an agent instead, install it as a **Claude Code plugin**:

```sh
claude plugin marketplace add grimaldost/convoy
claude plugin install convoy@convoy
```

Either CLI route installs the `convoy` command, aliased `cvy` (clone and
`uv sync` for development); the plugin route installs the MCP tools and two hooks
(`SubagentStop`, `PostToolUse`) that run a project's gate around every subagent
dispatch — armed only where the project has opted in with `.convoy/gate.toml` and
this machine has trusted it with `convoy gate --trust`. To have the gate judge agents a Claude Code
Workflow script starts, follow [the Workflow gate recipe](docs/recipes/workflow-gate.md).

## How it works

**Governed** — model, effort, permission mode, per-role budgets and tool
allow-lists are pinned once per series, so every spawn runs under the same
audited rules.

**Gated** — deterministic checks (lint, types, tests, your own oracles) are
the sole merge arbiter; a blocking red triggers a bounded fix loop, never a
silent merge.

**Measurable** — an append-only telemetry ledger records per-spawn cost,
tokens, turns, and per-check gate outcomes, so a run can be audited and
reconstructed after the fact.

A run, step by step:

1. **Preflight.** The series file, DAG, paths, and check assets are validated
   (free); a real run then probes that the agent seat is authenticated — a
   cents-bounded, unmetered micro-spawn — before anything is staged.
2. **Stage.** The workspace checks out the `base` branch and creates the
   `integration` branch.
3. **Per PR, in dependency order:** create the PR branch, spawn a coding agent
   (`claude -p`) with that PR's prompt under the series governance, commit the
   result, and run the gate.
4. **Gate red (blocking check failed):** a fix spawn is briefed with the
   failing checks' output (and each check's declared `repair_hint`, if any),
   then the gate re-runs — up to `max_fix_attempts` times.
5. **Gate green:** the PR branch is merged onto the integration branch, and
   the next PR starts from it.
6. **Halt (budget / infrastructure / blocked):** the run stops loud, skips the
   remaining PRs with an explicit reason, and reports the outcome; green PRs
   already integrated stay on the integration branch.

Everything the run did — spawns, costs, gate verdicts, skips, outcome — is in
`outputs/spawns.jsonl`.

## The series file

A correct, copyable series file (`convoy init` emits a close variant). Trimmed:

```toml
prs = [
    { id = "pr-1", branch = "pr-1", prompt = "implement.md", phase = "core", depends_on = [] },
]

[series]
id = "starter"
version = "1"

[branches]
base = "base"
integration = "integration"

[paths]
prompts = ".../prompts"    # per-PR prompt files (authored by you)
outputs = ".../outputs"    # telemetry lands here, out-of-tree

[governance]               # pinned once, applies to every spawn
effort = "low"
permission_mode = "acceptEdits"
timeout_seconds = 1800
tier = "weak"              # or an explicit model = "<api model id>"

[governance.budgets]       # USD caps per role
implementation = 1.0
review = 0.5
fix = 0.5

[governance.tools]         # allow-lists per role
implementation = ["Read", "Edit", "Write", "Bash"]
review = ["Read", "Grep", "Glob"]
fix = ["Read", "Edit", "Write", "Bash"]

[review]
blocking = false           # reserved; deterministic checks are the merge arbiter
max_fix_attempts = 1

[[checks]]
name = "greeting"
run = "python .../oracles/greeting_check.py"
blocking = true
independent = true         # oracle must live out-of-tree; verified fail-closed at gate time
asset = ".../oracles/greeting_check.py"
```

PRs form a DAG via `depends_on`; checks can be `independent` (their `asset`
must live outside the scored workspace — convoy verifies that fail-closed
before the check runs), may pin the files they run by SHA-256 (`pins`), and may declare a
`repair_hint` briefed to fix spawns.
The full schema, budget-calibration guidance, and authoring reference live in
[skills/convoy/SKILL.md](skills/convoy/SKILL.md); the formal format and
versioning discipline in
[docs/design/02-formats.md](docs/design/02-formats.md).

## Agent surface (MCP tools)

The plugin exposes four tools so a coding agent can drive a series — or run the
gate standalone — without shelling out:

- **`convoy_init(directory)`** — scaffold the starter series and return the
  paths.
- **`convoy_gate(workspace, series_file=None, phases=[], brief=false, log_dir=None, checks=[], at=None, task=None, members=None, base=None)`** — run the
  series' `[[checks]]`, or the ones `checks` names or the tasks named have, against a workspace once and return the gate envelope: per-check
  verdicts with structured failure facts (`exit_code`, `timed_out`, `pin_failed`, the `class`
  that says who acts on a red, and `killed_by` and `survivor` for a check a limit ended), details, and a
  record of what ran (`command`, `duration_s`, `output_tail`, plus the run's
  `started_at`, `finished_at`, `head`, `tree`, `path_in_tree` and `clean`), `blocking_red` / `independent_red`, a `repair_brief` ready to append to an
  implementer's brief (the same section convoy briefs its own fix spawn with),
  `convoy_version`, and the CLI-equivalent exit code. Gates of one machine take turns, so a call may
  first wait for another gate, without a limit unless the machine sets `wait_seconds`; `waited_s`
  says how long, and a check may have a `timeout_seconds` and a `silence_seconds` of its own ([the
  settings](docs/design/02-formats.md#one-gate-at-a-time--the-slots-of-a-machine)).
  Each run leaves a folder outside the workspace, named in `log_dir`, with the whole output of each
  check: in the store of the account, `~/.convoy/store` unless its `config.toml` says otherwise ([the
  store](docs/design/02-formats.md#the-store)). The gate standalone, for verifying work produced outside convoy; no spawn, no git
  mutation, no telemetry. Accepts a full series.toml or a minimal `[series] id` +
  `[[checks]]` file. A result for named checks says `partial: true`. A gate judges at one point,
  `attempt` or `integration` (`at`), may name the tasks it judges (`task`, `members`) and gives a
  check that declares `reads` the `base` and those tasks ([the
  rules](docs/design/02-formats.md#choosing-what-a-gate-runs)). An invocation that cannot answer — an unknown phase tag, check name or task, a
  selection or a task with no blocking check, unbacked isolation — returns a `usage`
  envelope, never a narrowed green.
- **`convoy_run(series_file, workspace, dry_run=false, config_isolation=true,
  reset=false, resume=false, detach=false)`** — run a series and return a
  structured summary: outcome, exit code, per-spawn economy totals, a per-PR gate
  view, and any push or PR a spawn made outside the workspace, with the full trace
  referenced by path. `dry_run=true` preflights for
  free; `reset=true` resets the workspace to base first (CLI: `--fresh`);
  `resume=true` continues a halted run's integration branch (CLI: `--resume`).
- **`convoy_status(series_file, run_id='', workspace='')`** — report a run's state and economy so
  far from the ledger alone, including a run still in progress and one this server
  never started. Spends nothing and writes nothing. `workspace` is optional and read
  for exactly one thing: the run lock there names its owner process, which is what tells
  `dead` apart from `running`.

`convoy_run` blocks for the whole series (minutes to hours). For a long or
autonomous run, either pass `detach=true` — which starts the run as a child that
outlives the server and returns the `run_id` to poll — or use the CLI in a
background shell, same engine. Either way, follow it with `convoy status` /
`convoy_status`. Every argument, the result envelope, cost and latency, and when
*not* to use convoy: [skills/convoy/SKILL.md](skills/convoy/SKILL.md).

## CLI reference

| Verb | What | Notable flags |
|------|------|---------------|
| `convoy validate <series.toml>` | Free preflight (no git mutation, no spawn). A gate-only file — just `[series] id` + `[[checks]]` — is validated as the gate it is: the selection must contain a blocking check and every blocking independent check must back its isolation, then stdout says `ok (gate-only)`. A file with any orchestration section is validated as the full series it is. In both, a pinned file outside the workspace that changed is a problem for a check that blocks and an advisory for one that does not, and a check that names no `requires` gets an advisory | `--workspace <dir>` / `-w` (default: cwd) |
| `convoy gate [series.toml]` | Run the series' `[[checks]]` against the workspace once — the gate standalone, for verifying work produced outside convoy. No spawn, no branch, no merge; the same fail-closed independence guard and verdict rules as a run. Gates of one machine run one at a time by default (those of one account, until `convoy machine init` was run there), so it may first wait for another gate, and says so on stderr ([the settings](docs/design/02-formats.md#one-gate-at-a-time--the-slots-of-a-machine)). Accepts a full series.toml or a minimal `[series] id` + `[[checks]]` file; with no argument it runs the project spec — `$CONVOY_GATE_SPEC` when set, then `.convoy/gate.toml` in the workspace and its parents, nearest first, then the session project's (`$CONVOY_PROJECT_DIR`, else `$CLAUDE_PROJECT_DIR`), then the main checkout's when the workspace is a linked git worktree (none found is a usage failure naming where it looked; a set `$CONVOY_GATE_SPEC` that names no file, or a set `$CONVOY_PROJECT_DIR` that is not the absolute path of an existing folder, is refused). Exit 0 green / 1 blocking red / 3 usage — an invocation that cannot answer (an unknown phase tag, check name or task, a name together with a phase tag or naming a check that gates none of the tasks or is not judged at the point, a selection or a named task with no blocking check, a check that declares `reads` without what it needs, unbacked isolation) is refused as usage, never narrowed to a green | `--workspace <dir>` / `-w` (default: cwd; discovery starts here), `--phase <tag>` (repeatable; run what a PR carrying the tag would be gated on), `--check <name>` (repeatable; run the named checks alone, and say the run was partial), `--at attempt\|integration` (the judging point; a check of the other is listed as not applicable, and naming one with `--check` is refused), `--task <id>` / `--members <ids>` (the `[[prs]]` tasks judged at attempt / at integration; the checks that gate them run), `--base <commit>` (what a check that declares `reads` is given as `CONVOY_BASE`), `--json` (print the gate envelope — usage paths included — to stdout as one JSON object), `--brief` (print the compact `{ok, outcome, repair_brief, partial, classes, convoy_version}` envelope instead), `--log-dir <dir>` (the folder for the run's record: each check's whole output, a line per finished run of a check and the envelope; must be empty or absent and outside the workspace; default: a new folder in the store, which is what `$CONVOY_GATE_LOG_ROOT` names, else `store` in `~/.convoy/config.toml`, else `~/.convoy/store`, named on stderr), `--init` (scaffold `.convoy/gate.toml` from the toolchain found in the workspace — the project's own suite as blocking checks — and exit; refuses to overwrite), `--independent <name>` (with `--init`: also scaffold a held-out oracle under `CONVOY_ORACLES` and declare it as a blocking independent check), `--trust` (arm the hook for this project: record its root and the spec's hash in `CONVOY_HOME/hook-trust.toml`, default `~/.convoy/`; re-run it to accept a changed spec. `--init` does not trust the project it scaffolds) |
| `convoy verify [series.toml] --results <dir>` | Say which blocking checks the tree of a commit has passed, from the envelopes gates left under a folder. A result counts only when it was recorded in that tree and in the folder of the workspace, clean before the first check and after the last, the command ran (after a failed pin it does not), the check blocked then, and its `run`, `independent`, `asset`, `pins` and environment names are still the same; the latest one on each platform decides. Another time limit, environment value or tool version is not noticed. A red of a check the file no longer asks about is told beside the answer. Runs nothing of the series and writes nothing. Exit 0 covered / 1 uncovered (one `red` or `never_run`) / 5 accepted (no red but those somebody signed for) / 3 usage. The answer is coverage, not authorship: whoever merges passes a series file and takes envelopes the implementer cannot write. The rules, and what else is not noticed, are in [docs/design/02-formats.md](docs/design/02-formats.md) | `--commit <rev>` (default: `HEAD`), `--phase <tag>` (repeatable; ask only about what a PR carrying the tag is gated on), `--platform <name>` (count only that platform's results), `--accepted <file>` (TOML, the reds somebody signed for), `--pass-accepted` (exit 0 where it would be 5), `--workspace <dir>` / `-w`, `--json` |
| `convoy run <series.toml>` | Run the series against the workspace. Refuses to start on a tree with uncommitted changes, since a run commits with `git add -A` | `--workspace <dir>` / `-w` (default: cwd), `--json` (print the run summary to stdout as one JSON object), `--resume` (continue the integration branch, skipping PRs already merged into it), `--fresh` (reset to base, delete prior series branches first), `--run-id <id>` (pin the run id instead of minting one), `--quiet`, `--no-config-isolation` |
| `convoy clean <series.toml>` | **Destructive** recovery after a halted or killed run: discard uncommitted changes, delete untracked files, return to base, delete the series' branches, remove a stale run lock | `--dry-run` / `-n` (print the plan, change nothing), `--workspace <dir>` / `-w` |
| `convoy unlock <series.toml>` | Release a stale run lock and nothing else — the safe half of `clean`. No discarded changes, no deleted branches; what `status` recommends for a `dead` run you mean to `--resume`, since `--resume` needs the branches `clean` would delete. Refuses when the lock's owner is still alive — this is `stale`, not `clean` | `--workspace <dir>` / `-w`, `--force` (release it anyway) |
| `convoy hook` | Run the project gate as a Claude Code hook around subagent dispatch. Reads the hook event on stdin. On `SubagentStop` (the judge) a blocking red exits 2 with the repair brief on stderr, which the subagent receives as the reason it may not stop yet — one repair round, then it may stop; read-only subagents are not gated. On `PostToolUse` for `Agent`/`Task` (the messenger, synchronous dispatch) the judge's verdict is reused from the log of the tree the messenger finds (a worktree agent's verdict is logged in its anchor, the session project) and a residual red exits 2 with the brief shown to the orchestrator, its cue to dispatch a fix subagent (when no blocking red is of class `product`, one from a command that ran and failed, neither leg asks for a fix: each says who acts); with no judge verdict there, the messenger runs a full gate of its own in that tree, up to the gate budget per dispatch. Silent (exit 0) when no `.convoy/gate.toml` is found or the gate is green, except one stderr line, outside the model's context, when the judged tree is not the agent's; exit 2 with a one-line reason when the gate cannot run, which includes waiting out its bound for another firing gating the same tree: up to 600 s, less when the limits of the checks a hook may run need the time (firings take turns on `.convoy/judge.lock`; concurrent writers need a worktree each). Before that it waits for a slot of the machine, for part of what its own timeout leaves, and gives up the same way when none came free, unless the machine says `hook_waits_for_slot = false`; a subagent whose next stop ends so again is let through, logged `not_judged`. A `[convoy-phase: <tag>]` marker in the subagent's brief scopes the gate. The hook judges at `attempt` and has no base or task, so it does not run a check judged at `integration` or one that declares `reads`; when that leaves no blocking check it writes a `not_judged` line and exits 0. The spec is the nearest `.convoy/gate.toml` above the event's `cwd` (then the session project's: `$CONVOY_PROJECT_DIR`, else `$CLAUDE_PROJECT_DIR`; then a linked worktree's main checkout's), and a worktree-isolated subagent is judged in its worktree: by the worktree's own spec when it carries one its anchor's pinned entry vouches for, otherwise by the anchor's trusted spec run in the worktree (a spec untracked in the main checkout, an anchor trusted only through `CONVOY_TRUSTED_ROOTS` or an unpinned entry); a blocked verdict names the tree it judged. A differing worktree spec, or an anchor spec changed since it was trusted, is refused once and then let through, reported by the messenger. A worktree spec nothing trusted vouches for, under a trusted checkout with no spec of its own, is not run, and says so on stderr and in that checkout's `hook.log`. One JSON line per firing goes to `.convoy/hook.log`. Runs a project's checks only where this machine trusts the project and its spec is the one that was trusted (`convoy gate --trust` pins the hash; a linked git worktree runs on its anchor's entry — the trusted session project, else git's main checkout — while its spec matches the trusted one, line endings aside, and one that differs is refused once and let through on the retry, recorded); an untrusted spec executes nothing and leaves no file, a changed one is refused loudly. A payload that is not a hook event (empty, malformed, or not a JSON object on stdin) exits 2 with a one-line reason, like a gate that cannot run. Orchestrator feedback needs a synchronous dispatch (`run_in_background: false`); the default asynchronous dispatch is judged at the subagent's stop only. Exit codes are the hook protocol's, not convoy's | (the plugin's `hooks/hooks.json` wires it behind a standard-library guard, `src/convoy/interface/hook_guard.py`, which exits 0 without starting `convoy` when no spec is found or its project is not trusted, and hands every other firing to `convoy hook` with the same stdin; a project can wire `convoy hook` itself in its own `.claude/settings.json`) |
| `convoy status <series.toml>` | Report a run's state and economy so far — including one still in progress. Reads the ledger only; spends nothing | `--run-id` (default: the latest run), `--json` |
| `convoy init <dir>` | Scaffold the starter series | |
| `convoy store prune` | Delete for good the run folders that the gates of this account left in its store (`~/.convoy/store` by default) and that are older than `store_keep_days` in `~/.convoy/config.toml`, 90 days by default; stderr says which limit it used and where that came from. No gate deletes any, and they hold whatever the checks printed. Leaves everything that is not a run folder, and each run while an older one of the same tree stays, and says what it left and why. Exit 3, with nothing deleted, for a file or a store it cannot use ([the rules](docs/design/02-formats.md#pruning-the-store)) | `--json` |
| `convoy machine init` | Make the folder that the gates of every account of this machine share: `machine.toml`, their settings, and the slots they take turns on. An administrator runs it once; without it the gates of one account take turns alone. Exit 3 when what is there is a link or belongs to another account, which the gates of other accounts do not take in the system's place either. `CONVOY_MACHINE_DIR` moves the folder ([where it is, and who may write in it](docs/design/02-formats.md#the-folder-of-the-machine)) | `--json` |

Scored spawns run under **credential-only config isolation** by default: the
operator's hooks, memory, and skills don't leak into the run — the plugin's own
hooks included, so they never fire inside a governed run; a hook a project wires in
its own `.claude/settings.json` survives isolation, which is why the hook refuses a
workspace a run holds the lock on (the workspace's
own agent instructions still apply — they live in the repo). Opt out with
`--no-config-isolation` or `CONVOY_NO_CONFIG_ISOLATION=1`. Exit codes and the
telemetry protocol are documented in
[docs/design/02-formats.md](docs/design/02-formats.md).

## Adopting convoy in an existing project

An adopting repo commits **nothing**: no fixture, no config. A series and its
prompt files are authored on demand and can live out-of-tree alongside
`outputs`; the scored agent inherits the project's conventions from the
workspace's own agent instruction files through the spawned `claude -p`, not
from any convoy-side injection. Deliberate non-features: no prompt-injection
assembly, no consumer hook API inside a run (the plugin's hooks are the gate on the
orchestrator's side, outside any run), and telemetry is economy + gate
outcomes — not
reflection journals. See the adoption section in
[skills/convoy/SKILL.md](skills/convoy/SKILL.md).

## Architecture

Functional core / imperative shell: `src/convoy/core/` is pure (spec, DAG,
gate verdict, governance, telemetry model, pricing) and imports nothing from
`src/convoy/interface/`, where the spawn, gate-runner, and reporter seams are
`typing.Protocol` ports alongside concrete git and telemetry-writer adapters,
plus the CLI and the MCP server — both thin surfaces over one shared run
service.

## Documentation

- [docs/README.md](docs/README.md) — docs map and reading order.
- [docs/design/](docs/design/) — design docs: overview, gate, formats, serving.
- [docs/adr/](docs/adr/README.md) — decision records.
- [docs/GUARDRAILS.md](docs/GUARDRAILS.md) — non-negotiable invariants.
- [skills/convoy/SKILL.md](skills/convoy/SKILL.md) — driving convoy from an
  agent: tools, series.toml schema, result envelope.
- [assets/README.md](assets/README.md) — brand assets and usage.

## Development

```sh
uv sync
uv run ruff check src tests && uv run ruff format --check src tests
uv run ty check src
uv run pytest
```

Workflow, release discipline, and the feedback→backlog loop:
[CONTRIBUTING.md](CONTRIBUTING.md). Agent playbook: [AGENTS.md](AGENTS.md).
Improvement ledger: [docs/backlog.md](docs/backlog.md). History:
[CHANGELOG.md](CHANGELOG.md).

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
