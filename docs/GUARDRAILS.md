# Guardrails

Non-negotiable invariants for every change. Each rule names what enforces it —
a rule without a mechanical enforcer is marked as review-enforced and is a
candidate for mechanization, not an aspiration.

### The core stays pure

`src/convoy/core/` may not import from `src/convoy/interface/` (no I/O, no
subprocess, no filesystem in core).

*Why:* the engine's decisions — spec validity, DAG order, gate verdicts,
governance, pricing — must be testable without a git repo, a spawned agent, or a
filesystem, and reusable behind any surface.

*Enforced by:* `tests/test_architecture.py` (AST walk over `core/`; fails on any
`convoy.interface` import).

### Every text boundary pins UTF-8

Subprocess output, file reads, and the entry-point std streams decode/encode
UTF-8 explicitly (with `replace` where degrading beats halting) — never the
platform locale default.

*Why:* the locale default is cp1252 on Windows; one agent-produced byte in
`{0x81, 0x8D, 0x8F, 0x90, 0x9D}` killed a production run after its green PRs.

*Enforced by:* the `PLW1514` (unspecified-encoding) ruff rule in `pyproject.toml`;
one decode policy — `TEXT_ENCODING`/`TEXT_ERRORS`, defined in `interface/proc.py`,
with `tests/test_proc.py::test_the_decode_policy_is_spelled_once` failing on a
`'replace'` literal respelled anywhere outside `proc.py` and `streams.py`;
`interface/streams.py::harden_std_streams` at both entry points, with
`tests/test_streams.py` and the ≥0x80-byte regression tests.

### No test reaches a real spawn or seat probe

The unit suite must never launch a real coding-agent subprocess or spend money,
on any machine.

*Why:* a live seat silently turned five CLI tests into five real spawns per suite
pass; on a seatless CI runner the same tests failed. Runtime is a regression
signal, but read it through `--durations`, not a wall-clock ceiling: the total is
too noisy to threshold — 359 tests took 54 s, 57 s, 70 s and 73 s across four
runs of one clean commit (2026-07-25, warm developer machine). The "~28 s, a jump
to ~70 s" this file carried was measured at 0.1.2 and the suite outgrew it, so
the alarm value fell inside the normal band: the last of those clean runs would
have tripped it. A leaked spawn is instead a **single** test taking seconds to
minutes, obvious in `uv run pytest --durations=12` against a suite whose slowest
cases are the deliberate subprocess-timeout tests at ~1–3 s (the one that runs a whole
gate past its limit also waits out a real 5 s drain). Re-measure the band
when quoting it; a bare number here rots as the suite grows.

*Enforced by:* two autouse guards in `tests/conftest.py`. The real seat probe is
unreachable by default (wiring tests override it explicitly), and a
`HeadlessSpawn` left on the default `claude` binary raises instead of launching —
a test that exercises the subprocess path points the spawn at a stub executable,
which the guard passes through. The guard's own red proof lives in
`tests/test_headless_spawn.py`.

### A test that proves a boundary sits on the hard side of it

A fail-closed guard states the question it protects, not a proxy for it, and its
tests assert the wrong-answer case — not only the degenerate one. A test whose
subject is "these two surfaces agree" invokes both surfaces; it never recomputes
one from the other. A fixture cited as proof of a boundary is built from the case
that sits *just across* it, not comfortably inside it.

*Why:* four defects reached a green, pushed, CI-passing PR on the gate-only surface
because each guard tested cardinality (is the selection empty?) instead of the
question the caller actually asked, and the tests — sharing an author with the
guard — asserted the intended semantics rather than the adversarial ones: a typo'd
`--phase` silently selected nothing and reported green; an uncaught `OSError`
exited `1`, which is `EXIT_BLOCKED`; the MCP tool raised instead of returning an
envelope; an unbacked isolation asset carried `independent_red: true` for a spec
defect no repair can fix. `test_convoy_gate_matches_the_cli_envelope` was named and
docstring'd as the CLI/MCP parity check and recomputed its expectation from the
same `gate_service` layer the MCP tool calls, so it could never fail on the
CLI-side divergence it existed to catch. And `scripts/changelog_gate.py` shipped
three behavioural claims in three review rounds running — whitespace edits do not
record, a merge commit is charged with its own resolution, an octopus charge is
sound — each proved by a fixture built from the easy side of its own boundary (an
all-whitespace blob instead of a trailing space on an existing line; a clean merge
of two *different* files instead of the same one; two different files again for
the octopus case), and each caught only by a reviewer, after it shipped. Three
independent failure modes, one root: a green suite certifying the semantics its
own author assumed rather than the ones an adversary, or a boundary, would
actually probe.

*Enforced by:* review — no instance of this class has yet proven itself reachable
by a general mechanism, the way `test_the_names_being_pinned_are_actually_discovered`
does for `test_doc_claims.py` (mechanization candidate). Worked examples, so none
of the above is re-derived: the four `run_gate` refusals fixed in
`interface/gate_service.py`, `test_convoy_gate_matches_the_cli_envelope`
(`tests/test_mcp_server.py`), and the three `scripts/changelog_gate.py` rounds (the script
and its tests, `tests/test_changelog_gate.py`, were deleted when `railform changelog-gate`
replaced them; they stay in the git history).

### Every subprocess is hermetic

No child inherits the caller's stdin — `stdin=DEVNULL` at every subprocess site
except the agent spawn, which gets a dedicated pipe closed at launch, and the plugin hook
guard's delegate, which gets the event bytes on a dedicated pipe — and every
git invocation carries the hermetic flags (`core.fsmonitor=false`,
`maintenance.auto=false`, `gc.auto=0`).

*Why:* under a stdio MCP server, a child that inherits the JSON-RPC stdin — or a
git background daemon holding an inherited pipe — hangs the client forever.

*Enforced by:* per-site discipline in each module that starts a child (`interface/proc.py`
for gate checks, the kill helper and the `tasklist` query, `interface/git.py`,
`interface/tree_probe.py`, `interface/scaffold.py`, `interface/headless_spawn.py`,
`interface/hook_guard.py`, and `interface/detached.py` for the run a server starts and
leaves). Gate checks, git, the tree probe and the scaffold are verified end-to-end by
`tests/test_mcp_stdio_integration.py`, which drives the tools over a real stdio server
subprocess and asserts they return. It calls `convoy_run` only as a dry run, so it reaches
no agent spawn and no detached run, and no check in it times out, so it reaches no kill
helper: that one and the `tasklist` query are held by review. For the detached run,
`tests/test_detached.py` reads the arguments of its launch. For the spawn,
`tests/test_headless_spawn.py` runs a stub agent that reads its stdin to the end and
asserts that it finishes; the spawn itself asserts that the pipe is there before it closes
it. The guard runs as a hook script, not under the server, and `tests/test_hook_guard.py`
runs the script as a subprocess through to a real `convoy hook` and checks the exact bytes
a delegate process reads from its stdin pipe.

### Scored spawns run under config isolation

A spawned agent runs with a credential-only configuration by default — the
operator's hooks, memory, and skills must not leak into a scored run. Memory has a
second route: the CLI reads `CLAUDE.md` in every directory above its working directory,
whatever the config dir says. So under isolation each spawn also gets a `--settings`
layer whose `claudeMdExcludes` lists those files, and the claude.ai connectors are off.

*Why:* the run's economy and gate outcomes are measurements; an operator-local
config contaminates them and makes runs non-reproducible across machines.

*Enforced by:* `interface/config_isolation.py` + `tests/test_config_isolation.py`, and
`interface/headless_spawn.py` + `tests/test_headless_spawn.py` for the settings layer;
disabling it is an explicit, per-run flag (`--no-config-isolation` /
`config_isolation=false`).

### The hook executes a project's checks only where the operator said so

The plugin's hooks (`SubagentStop`, `PostToolUse`) run a project's `.convoy/gate.toml`
only when the project root is on this machine's trust list with the spec's hash
(`CONVOY_HOME/hook-trust.toml`, default `~/.convoy/`, written by `convoy gate
--trust`) or named in `CONVOY_TRUSTED_ROOTS` by the process that launched Claude
Code. A linked git worktree runs on its anchor's entry (the trusted session project,
else git's main checkout) only while its spec matches the anchor's pinned one: the
worktree cannot arm a different gate by itself. It can disarm one, as a main checkout
can by deleting its spec: rewriting its `.git` file, deleting its own spec, or working
in a directory that carries a `.convoy/gate.toml` of its own changes which spec and
tree are judged, and an untrusted result runs nothing. An
untrusted project executes nothing and gets no file written into it; a spec
that changed since it was trusted is refused loudly. `convoy_gate` with no explicit
series file holds the discovered spec to the same standard.

*Why:* the hooks fire automatically around subagent dispatch; without the list,
cloning a repository that carries a gate file would run arbitrary commands with no
operator act between the clone and the execution, and without the pin the implementer
could rewrite the gate it is judged by. An explicit `convoy gate` is unaffected — the
operator's command is the act. The claim is only as strong as the environment the
hook runs in: a project's own `.claude/settings.json` can set `CONVOY_HOME`,
`CONVOY_TRUSTED_ROOTS`, `CONVOY_PROJECT_DIR` or `CLAUDE_PROJECT_DIR`, which is Claude
Code's project-trust model to enforce, not this guardrail's. The last two only name
the session project: `convoy_gate` and the hook still require trust of a spec or an
anchor found through them, while `convoy gate` runs the spec it discovers, as above.

*Enforced by:* `interface/hook.py` (`trust_status` before any load or run) +
`tests/test_hook.py` (an untrusted spec with a side-effecting check leaves no trace and
no log; a changed spec is refused) + `tests/test_hook_guard.py` (the plugin's guard,
`interface/hook_guard.py`, skips a firing only where `hook.decide` is silent and writes
nothing, and delegates every trusted or changed spec to `convoy hook`) + autouse fixture
`_no_real_convoy_home` (in `tests/conftest.py`), which prevents tests from writing live trust entries into
the real `~/.convoy/hook-trust.toml`.

### Telemetry is append-only and versioned

`spawns.jsonl` is only ever appended, carries `schema_version`, and any addition
to a protocol a consumer keys on — exit codes, `outcome`/`error_kind` values,
events, fields, series.toml keys — gets the **(consumer-affecting)** CHANGELOG
marker even when additive.

*Why:* consumers reconstruct runs from the ledger after the fact; a silent
protocol addition mis-handles instead of failing loud.

*Enforced by:* convention in `docs/design/02-formats.md` + the PR checklist
(review-enforced; mechanization candidate).

### A shipped document does not contradict the shipped engine

The names the code publishes — the MCP tools, the CLI verbs, the `convoy_run`
arguments — appear in the documents that promise to list them, a stated tool count
matches the real one, and a document listing "the gate" lists every command CI runs,
in CI's order.

*Why:* the manual said "there is no resume" for three releases after `--resume`
shipped and was documented 300 lines above it; `convoy_status` was registered but
unadvertised in `marketplace.json` for three releases; `convoy clean` appeared zero
times in the manual, which cost two operators a hand-deleted branch the engine
already deletes; and `CONTRIBUTING.md` said "CI runs the same set" over four of the
six steps CI runs, omitting the one whose position that same file calls load-bearing.
The class recurred four times and both early fixes were prose.

*Enforced by:* `tests/test_doc_claims.py` — deliberately narrow, pinning only the
claims that have actually drifted, and carrying its own non-vacuity guard. The
conflict rule itself ("if docs and code diverge, code wins") stays review-enforced
in `AGENTS.md`; this fails on the part of it that is mechanical.

### The repo stays self-contained

No references to any other tool or project in code or docs; feedback reports and
triage passes stay untracked (`docs/feedback/.gitignore`), while decisions
(`docs/adr/`) and the improvement ledger (`docs/backlog.md`) are tracked. The one
exception is the generated block of work-unit nouns in `AGENTS.md` and `CLAUDE.md`:
it names `keel vocabulary`, the command that writes it, and is not edited by hand.

*Why:* convoy is general-purpose infrastructure; names of surrounding tools are
coupling, and raw reflection streams are session noise that rots — the promoted
output is what deserves history.

*Enforced by:* `docs/feedback/.gitignore` for the tracking split; the PR checklist
for the no-references rule (review-enforced).
