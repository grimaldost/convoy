# Authoring doctrine

<!-- Word budget: 1,200 words. Set at the file's birth, per the rule that a document
only acquires a cap while someone still remembers what it is for. A promotion into
this file that would breach the budget names what it displaces — a clause folded,
tightened, or retired — and the budget itself moves only by a deliberate edit to this
header, not by drift. Current scope: gate granularity, separability, and the one-PR-series pattern.
The full authoring-doctrine fold (gate-scope rules, budget sizing, prompt hygiene)
lands here when it is built; until then the skill and the design docs carry it. -->

Advice for people and agents composing convoy with work that happens outside it. The
schema reference is [design/02-formats.md](design/02-formats.md); the manual is
[skills/convoy/SKILL.md](../skills/convoy/SKILL.md). This document carries doctrine —
the judgment calls the schema cannot state.

## The gate is separable from the run

Convoy is two capabilities with one wire format, and they are adopted separately:

- **The runner** — decompose a plan into a series, spawn an implementation per PR,
  gate, repair, integrate. Buy it when the plan is already PR-shaped and nobody
  intends to sit through the hours.
- **The gate** — `convoy gate` / `convoy_gate`: run declared `[[checks]]` against a
  workspace once, with fail-closed independence, and read back a verdict envelope.
  Buy it whenever the implementation happens *elsewhere* — direct agent turns,
  subagent dispatch, a colleague's branch — and "done" should not be the
  implementer's own claim.

The dispatch mistake this section exists to prevent: evaluating convoy as
all-or-nothing, rejecting the runner on its merits, and discarding the gate with it.

**Judge before defendant.** Write the independent checks before dispatching any
implementer. The asset that decides such a check, its oracle, has to be out of the
implementer's reach, and fail-closed isolation refuses one inside the tree. Keep it under
`CONVOY_ORACLES` and name it `${CONVOY_ORACLES}/<file>`;
`convoy gate --init --independent <name>` scaffolds a placeholder, red until written, with a
whole new gate file: it takes one name and refuses an existing file, in which you declare the
check by hand. Then prove the checks. Run them on the base, where each is red or is named as
an invariant (something that already holds and must keep holding); a red with `pin_failed`
true did not run, and proves nothing ("Pinned files" in the schema reference). Run them again
on a correct version written another way, where each is green. A clause on a value accepts
the literal or the value the repository declares, so reading a limit from the project's
settings passes like typing the number. Prefer behaviour to wording: count the retries, not
the words of a log line. Write a fixture whose bytes matter with `write_bytes`, since text
mode on Windows turns `\n` into `\r\n`. The project's own suite, which `convoy gate --init`
scaffolds, is only a regression gate: the implementer can satisfy it by self-report.

The adoption has a condition. A gate whose checks are the implementer's own suite
goes green on work an independent oracle fails — measured, repeatedly, not
theorised — so taking on the gate surface without a check the implementer cannot
reach leaves you exactly where you started. The surface is not the oracle.

A gate-only file needs two sections:

```toml
[series]
id = "my-gate"

[[checks]]
name = "suite"
run = "uv run pytest -q"
blocking = true
independent = false
```

A full series.toml works unchanged — the same file that drives `run` gates
standalone, so a repo that has a series keeps one set of checks, not two. A repo
that has no series keeps its gate at `.convoy/gate.toml` — the minimal shape — and
`convoy gate` / `convoy_gate` find it there with no argument, from the workspace or
any directory under it (the nearest spec wins; when the walk finds none, the session
project's is the fallback — `$CONVOY_PROJECT_DIR`, which any host can set, else the
`$CLAUDE_PROJECT_DIR` Claude Code sets — then a linked worktree's main checkout's).

What the gate framework adds over running the same commands by hand:

- **Fail-closed independence.** A check marked `independent = true` with an
  out-of-tree `asset` is refused — not skipped, refused — when its isolation cannot
  be backed. An implementer-unreachable oracle is the one gate a self-serving
  implementation cannot quietly satisfy, and the framework makes wiring one safe
  rather than an act of discipline. Name the oracle as `${CONVOY_ORACLES}/<file>` —
  `run` and `asset` expand `${NAME}` at load — and keep the oracles under that
  directory, outside every checkout the implementer can reach.
- **A machine verdict.** One envelope with per-check structured results, an exit
  code an orchestrator can branch on, and a failure `detail` (plus the check's
  declared `repair_hint`) written to re-brief a fix attempt.
- **Refusals instead of vacuous greens.** A typo'd phase tag, a selection with no
  blocking check, or an unbacked oracle each come back as `usage`, never as a green
  that looks like assurance.

## Gate granularity

Run the gate at the smallest unit the workflow has (per PR, per subagent; the hook's
`SubagentStop` judge has that shape); a repair brief that names one PR's reds beats one
that names five.

The limits: this rests on one measured wave, with one defect class, in CONV-B53
(`docs/backlog.md`). Iteration 2 is pending and needs a held-out group with a second
defect class before it can claim more. The figures and the arms stay in CONV-B53; this
section states only the gate-choice principle.

## The one-PR-series pattern

When work arrives one task at a time but should still run governed — implemented by
a spawned agent, gated, budgeted, metered — author a **series of one PR** and run it
with the ordinary engine. This is a supported pattern, not a workaround: an external
harness has driven dozens of single-PR series in production measurement runs, one
`convoy run` per task, collecting the same telemetry a long series yields.

Use it instead of gate-only composition when you want convoy to *own the spawn* —
config isolation, budget caps, the fix loop, and per-spawn economy — and gate-only
composition when the orchestration already exists and only the verification is
missing. The decision is about who owns the implementation spawn; the gate semantics
are identical in both.

Practical notes for the single-PR shape:

- The DAG is trivial, but the schema still wants the section complete: one `[[prs]]`
  entry, `depends_on = []`.
- Budget to the task, not to a wave: with one PR there is no cross-PR amortization,
  so the per-role caps are the whole ceiling.
- `resume` still works and still matters — a killed driver resumes without
  re-purchasing the implementation if it already gated green.
