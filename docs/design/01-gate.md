# convoy — C2: the gate

> Draft, 2026-07-03 (rev. after a blind panel). Read
> [00-overview.md](00-overview.md) first. This revises an earlier draft that
> over-claimed oracle independence as the product's centerpiece; the panel
> (and the evidence) demoted it to a bounded, opt-in property. This doc reflects
> that.

## What the gate does

A series declares `[[checks]]` — each a `name`, a `run` command, and a `blocking`
flag. After a PR is implemented, convoy runs that PR's checks against the workspace
— every check by default, or the subset a check's optional `phases` (or `phases_from`,
resolved into it at load) selects
(`core.gate.checks_for`; see [02-formats.md](02-formats.md) and ADR-0008). A gate run without
a PR may instead name its checks (`core.gate.checks_for_names`); it then says it was partial.
It may ask for a phase the checks list or, in a file with `phases_from`, one `[[prs]]`
declares (`core.gate.known_phases`). With the key, a file is refused at load when the graph of
`[[prs]]` is broken, when a blocking check's `phases_from` would leave ungated a PR that
depends on one it reaches, and, by the gate, when a check lists a tag no `[[prs]]` declares.
Scoping
decides *which* checks run and nothing else; everything below applies unchanged to
whatever is selected. A gate run without a PR also judges at one point and may name its tasks
("The judging point and the tasks of a gate" below).
**A blocking check that is red blocks the merge — full stop, and fail-loud**
(nonzero exit, the PR is not integrated). convoy never emits a green exit over a
red. That is the whole safety contract, and it holds regardless of anything
below.

## Independence — a bounded, opt-in property

A gate made only of the implementer's own tests can pass the implementer's own
defective code: the agent that wrote the code also wrote the check, and shares
its blind spots. So a check may be marked `independent = true`, meaning it was
supplied by the series author, not by the implementing agent, and the
implementing agent cannot reach it.

This is worth **offering**, but convoy is deliberately honest about its weight:

- The evidence for independence mattering is narrow — one task family, a weak
  model, a confounded magnitude — and it is **null at the strong/default tier**,
  where a capable model self-verifies. On a normal project with a default model,
  an independent check is a backstop, not a quality lever.
- "Independence" as convoy can enforce it is **best-effort**, not a guarantee
  (see "What convoy does not guarantee"). It is one optional lane, not a
  taxonomy: a single boolean, no `provenance × lane` matrix. If you want lane
  labels for reporting, they are free-form telemetry tags, not types the verdict
  branches on.

### What convoy's own measurement shows

The claim above was inherited from an external study. convoy has since measured
it in-house, and the result agrees on every count. The setup: a blind-implementer
trial on one multi-module task — the implementing agent sees only the spec, and a
held-out acceptance suite it cannot reach is the gate — run at two model tiers
and against a no-gate control, three trials per cell.

| condition | gate red | `fix` spawns | no-gate control |
|---|---|---|---|
| weak tier, blind implementer | 3/3 | 3 | 0/3 green — shipped failing trees as done |
| strong tier, blind implementer | 0/3 | 0 | 2/3 green |
| acceptance tests visible in the workspace | 0/3 | 0 | 3/3 green |

convoy reached green in all three cells. Three things follow, and the third is
the one this doc did not previously state:

1. **At the weak tier the mechanism is real and observable.** The ledger shows
   exactly three `fix`-role spawns, all in that cell, so the repair is visible as
   spend rather than inferred from an outcome difference. It cost about $0.04 per
   trial.
2. **At the strong tier the gate never fired.** No red, no fix spawn. The
   arm-level difference against the control in that row has **no gate mechanism
   behind it** and must not be cited as evidence for the lane. "Null at the
   strong/default tier" stands.
3. **With the tests visible, the gate is *redundant* — not vacuous.** The
   implementer runs the suite itself and self-corrects, and so does the control.
   The gate is still correct and still blocking; it is simply not adding
   correctness anyone else was going to miss.

So the usage condition, plainly: **an independent check earns its correctness
value when the implementer cannot see the acceptance criteria it is judged
against.** Give the implementer the tests and the lane degrades to a backstop
against a spawn that skips running them — worth keeping, not a quality lever.

Three trials per cell is enough to watch a mechanism fire or stay silent, and not
enough to size an effect. Read the table as mechanism evidence, not effect size.

The `independent` marker changes exactly two things — **which failures are safe
to auto-repair against**, and **telemetry legibility**. It never changes whether
a red blocks the merge.

## Interface — pure verdict, shell execution and probing

```python
# src/convoy/core/spec.py — pure, no I/O
@dataclass(frozen=True)
class Check:
    name: str
    run: str  # the shell command run against the workspace
    blocking: bool
    independent: bool = False  # supplied by the author, unreachable by the implementer
    asset: str = ''  # out-of-tree oracle path; isolation verified fail-closed at gate time
    pins: tuple[tuple[str, str], ...] = ()  # (path, SHA-256) of each file the check runs
    judged_at: str = 'both'  # attempt, integration or both; convoy run ignores it
    reads: tuple[str, ...] = ()  # base, history, branch: the tree alone does not decide it
```

```python
# src/convoy/core/gate.py — pure, no I/O
from dataclasses import dataclass
from collections.abc import Sequence


@dataclass(frozen=True)
class CheckResult:
    check: Check
    passed: bool
    detail: str
    pin_failed: bool = False  # the command did not run, because a pinned file changed
    outcome_class: str | None = None  # of a red: product, seal, environment or cap


@dataclass(frozen=True)
class GateVerdict:
    results: tuple[CheckResult, ...]

    @property
    def blocking_red(self) -> bool:
        "Any blocking check failed. A red is a red — this drives the merge/exit."
        return any(not r.passed and r.check.blocking for r in self.results)

    @property
    def independent_red(self) -> bool:
        "A blocking *independent* check failed — a trustworthy signal to auto-fix."
        return any(
            not r.passed and r.check.blocking and r.check.independent
            and r.outcome_class == 'product'
            for r in self.results
        )


def decide(results: Sequence[CheckResult]) -> GateVerdict:
    return GateVerdict(results=tuple(results))
```

```python
# src/convoy/interface/gate_runner.py — shell
class GateRunner(Protocol):
    def run(self, workspace: Path, checks: Sequence[Check]) -> tuple[CheckResult, ...]: ...


# src/convoy/interface/fs_probe.py — shell (a free function, not a Protocol)
def isolation_result(workspace: Path, check: Check) -> CheckResult | None:
    "For a blocking independent check, verify its asset is outside the scored"
    'workspace and exists. convoy checks workspace containment and existence; '
    'it does NOT verify write permissions. On violation (no asset, in-tree '
    'asset, or missing asset), return a synthetic FAILING CheckResult so the '
    'pure verdict fails closed; otherwise return None. I/O lives here, never '
    'in gate.decide.'
    ...


# src/convoy/interface/pin_probe.py — shell
def pin_result(workspace: Path, check: Check) -> CheckResult | None:
    'Hash the files the check pins. A failing CheckResult when one is not as pinned.'
    ...
```

The pure `decide` receives independence and isolation status **as data**. All
filesystem work — running commands, resolving paths, writability probes — is
shell. `gate.decide` can never accidentally reach the filesystem.

`detail` on a red carries a bounded, labelled tail of **each** stream the command wrote to,
never one stream chosen ahead of the other: choosing by channel meant any content at all on
stderr discarded stdout, and a subset-scoped suite reports its coverage-floor failure on
stdout while stderr carries only a launcher warning. One budget covers both, split so
neither crowds the other out and a short stream donates its unused share. The cut lands on a
line boundary and is marked `...`, because a tail that begins mid-word reads as though the
fragment were the failure — and `detail` is what the fix loop below re-briefs a paid spawn
with, so a misleading one is expensive.

### What ends a check at its limit

A check that runs past its limit, its own `timeout_seconds` or else the file's, is killed with its
whole process tree, and its `detail` is `timed out after <limit>s`. So is one that prints nothing for
as long as its `silence_seconds`, when it states that: its `detail` is `printed nothing for
<limit>s, the limit on its silence`. Either may then be run again, as
"Repeats" below says. A gate waits for other gates
of the machine before its checks start, so that wait is not part of a limit
([ADR-0016](../adr/0016-one-gate-at-a-time-on-a-machine.md)). The time a machine sleeps during a
check may count towards its limits, and is not made up for.

What ends the tree depends on the system, and `killed_by` names it:

| `killed_by` | Where | What it misses |
|---|---|---|
| `job object` | Windows | Nothing the check started: each process is in the job of the one that started it, for good. The system says when the job is empty, so `survivor` is `false` |
| `control group` | Linux, where the account convoy runs as may make a control group (version 2) below its own, as in a systemd service or scope of that user | The same, also for a process that started a session of its own |
| `process group` | Linux elsewhere, and macOS | A process that started a session or a group of its own |
| `process tree` | Windows, where no job object can be made | A process whose parent has already exited |

The first two hold what the check itself started. A process that another program starts because the
check asked it to, as a service manager or a container engine does, is in none of them, and a
process that moves itself to another control group leaves that one. In a job a program cannot start
another one outside it, so a command that insists on that fails where it did not before.

The last two can miss a process, and do not prove that nothing is left: `survivor` is then `true`
when one was noticed and `null` otherwise. The kill of a `process tree` is a command of the system.
When that cannot start, the check's own process is ended
directly and what it had started is missed; when it starts and fails, that process may live on too,
and is told as a survivor. A process that was missed may keep the check's output open for as long as
it lives, so the gate does not wait for it. It gives the kill command 10 s and the output 5 s more to
end, keeps what was printed by then, adds to the `detail` that a process survived, and runs the next
check. It does not look for the survivor and does not end it, so one may still be working in the
workspace while the later checks run. Under `convoy run` more than checks comes next, and a commit
takes the whole tree (`git add -A`), whatever a survivor wrote there included: after a blocking red with repair
attempts left, that of a repair spawn; after a green gate (the check that timed out does not
block), that of the next PR, which works in the same tree once the branch is integrated.

Of what a `process group` or a `process tree` misses, only the check's own process and one that holds
the check's output are noticed: a
process that sent its output elsewhere can survive too, and the `detail` is then the plain one,
so a plain timeout does not show that nothing is left, and `survivor` `null` says so. A command that
ends by itself is not followed: a process it leaves running stays. A command that exits while a process it
started holds its output open has not ended: it is waited for until the limit and then reported
as timed out.

## The judging point and the tasks of a gate

A gate-only invocation judges at `attempt`, a task's own tree, or at `integration`, the tree that
results from joining the task to the base. A check says with `judged_at` where it is judged, and
one of the other point is not applicable: it is named as such and not run, and a caller that
names it is refused rather than answered without it. A caller may name the
task it judges, or the tasks joined, and the gate then runs the checks that gate their phases. The
rule that keeps a green from hiding a task is per task and per point: each named task needs a
blocking check judged there, before any other selection narrows, unless its `[[prs]]` table says
`ungated`, which is the author's statement to the gate that none needs to; the run's pre-flight
does not read it.

A check whose result depends on the base, the history or the branch name says so with `reads`, and
is handed the base commit and the task or tasks as `CONVOY_BASE`, `CONVOY_TASK` and
`CONVOY_MEMBER_TASKS` rather than left to work them out from the repository. Those values come
from the caller alone: one in the environment convoy is started with reaches no check of a gate.
A hook has none to give, so it judges the other checks and lists this one as not run; when that
leaves no blocking check, it writes a `not_judged` line and refuses nothing. `convoy run` judges
on top of the joined state, ignores `judged_at`, and refuses in pre-flight a file with a `reads`
check. How the selections combine, and every refusal, is in [02-formats.md](02-formats.md),
"Choosing what a gate runs".

## Repeats

A check a limit killed (class `cap` or `silent`) is run again by the gate itself, up to `[gate]
repeat_after_kill` times (0 to 3, default 1), in the slot the gate already holds: a suite that was
killed on a busy machine says nothing about the work. A check that states `reruns` (0 to 3, default
0) is run again the same way after a `product` red, and one green run among them makes it green for
that gate. The two counts are separate, a red of any other class is not repeated, and each run goes
through the isolation guard, the pins and `requires` anew. The result of a check is that of its last
run, so `cap` and `silent` mean a kill after the last repeat. A repeat that stops at one of these, or at a shell
that cannot be started, is no run: the result stays that of the run before it, whole, so a red is
not lost to what kept the second run from happening, and it says `not repeated: <reason>`. The
envelope lists every run, and the run folder keeps the output of each and a line of `results.jsonl` for
it, written as the run ends.

The limits of the file count each check once, and so do `convoy validate`, the gate budget and the
time plan of the hook, the last three over the checks a hook may run: those judged at `attempt`
with no `reads`. A repeat starts only in what is left: with a caller's deadline, as the hook
has, only when what is left before it holds the limit of this check and of every selected check
after it, blocking or not, each with its own limit, for each of them the time a kill takes, and in a
hook the 10 s it keeps to ask git about the tree after the last check;
otherwise the result says `not repeated: no time left`. A repeat therefore takes no time that a
first run of a later check may need. A gate the hook does not run has no deadline, so its repeats
always start, and it may take that much longer than the sum of its limits.

The gate service asks for both kinds. `convoy run` asks for neither, so it repeats nothing
(ADR-0011).

## Repair — fix-on-red, provenance routes the repair only

- **Green** → integrate.
- **`blocking_red`** → the merge is blocked, always, whatever the class of the red ("The class of a
  red" below). A red of another class than `product` is not repaired: its class says who acts.
  For a `product` red:
  - **`independent_red`** (a blocking independent check failed) → the signal is
    trustworthy (the implementer can't have gamed a check it can't reach) → run
    the bounded fix loop: re-brief with the failing check's `detail` (plus its
    declared `repair_hint`, when the series provides one — the repo's own repair
    recipe beats inference from failure text), re-run the gate, up to
    `max_fix_attempts`.
  - **red only on implementer checks** → still blocked (fail-loud), but
    auto-fixing against a self-authored red risks chasing the blind spot that
    produced it. convoy attempts the bounded fix if configured, and **surfaces**
    the run as needing judgment rather than silently converging. It never exits
    green.
- **No dynamic model escalation.** If ever added, it triggers on repeated
  independent-red after fix exhaustion — never a first red, never a self-authored
  red.

The correction from the earlier draft: provenance decides *how to repair*, not
*whether to block*. A red always blocks. (The earlier "advisory / low-independence
gate that surfaces reds without blocking" was a foot-gun that could ship
known-failing code.)

## The class of a red

`blocking_red` means any blocking check that is not green, so a red of every class gives the verdict
`blocked`. Each red also carries one class, assigned by rule, which decides who acts and nothing
else.

| Class | Assigned when | Who acts |
|---|---|---|
| `product` | the command ran to its own exit and failed | implementer |
| `seal` | a pinned file is missing, unreadable or differs from its pin, or the asset of a held-out check went away during the gate | check author |
| `environment` | the shell could not be started; a command the check `requires` is not on the `PATH`; or the exit code is in its `environment_exit_codes` | operator |
| `cap` | the check was killed by its time limit, on its last run | operator |
| `silent` | the check was killed by the limit on its silence, on its last run | operator |

A role names a part and not a person: where nobody has divided the parts, each is whoever runs the
gate. A check that is itself wrong has no class a program can assign.

No exit code means `environment` unless the file lists it. A command runs through the platform's
shell, so a program that is not installed does not fail to start: it exits 127 under `sh` and 1
under `cmd.exe`, the code of an ordinary failure, and a script of the product that was deleted exits
the same way. A check therefore lists in `requires` the programs it needs. Before the run each is
looked up on the `PATH` the check will run with, a relative folder of it read from the workspace (on
Windows the workspace is looked in first, as `cmd.exe` does, and the extensions tried are those of
the check's `PATHEXT`), and a missing one is `environment` with no run. A builtin of a shell is no program. A workspace that is gone is no class but a usage
refusal. `convoy validate` gives an advisory for a check that names no `requires`.

`repair_brief` lists the `product` reds to repair and, apart from them, the reds of every other
class, naming the role of each and saying that they are not to be repaired. `independent_red` counts
only `product` reds. Both legs of the hook ask for a fix only when some red is `product`. Under
`convoy run`, an isolation that nothing backs is a red with no class, listed for the operator; the
gate-only surfaces refuse it before any check runs.

The frozen run reads `blocking_red` alone (ADR-0011): it may spend its fix attempts on a red the
brief tells the agent not to repair, and it never merges on one.

## What convoy does *not* guarantee

Independence enforced by asset isolation is a proxy for the property that
actually matters (the implementer's code cannot influence the check's judgment),
and the proxy leaks. State this plainly rather than imply a guarantee:

- **Asset-independence ≠ input-independence.** convoy checks where the check
  *lives* (out-of-tree and present — containment and existence, not write
  permissions). A check whose `run` reads an in-tree
  fixture, or imports the implementer's module, is reachable through its inputs
  even though its asset is isolated. convoy isolates the asset; it does not
  isolate everything the asset reads.
- **Shared fixtures / monorepos.** When the independent check and the suite share
  a `conftest.py`, factories, or golden files, the implementer editing a shared
  fixture changes what the "independent" check sees. Path isolation passes;
  independence is gone.
- **Semantic independence is unverifiable.** convoy cannot know whether the
  implementer's training or context already contained the check's logic. It
  verifies filesystem isolation, not epistemic independence.

So the honest name for what convoy enforces is **workspace isolation of a
check's assets** — valuable, cheap, and worth having, but not a guarantee of
true independence.

## Guarding isolation (fail-closed)

For a **blocking** independent check, isolation must hold or the gate degrades
silently to self-grading — the exact thing the marker was for. So `isolation_result`
runs before execution and, if a blocking independent check declares no asset, or
its asset resolves inside the scored workspace, or its asset does not exist,
injects a failing `CheckResult` — the gate **fails closed** rather than running a
check whose independence it cannot back. Whether the asset is inside is asked of the
folders and not only of the text of the paths, so a second name of the workspace,
such as its `\\?\` form on Windows, is refused like the first. (Non-blocking or
non-independent checks run normally.) convoy verifies workspace containment and
existence, not write permissions. This is cheap and it protects the one property the
marker claims.

## Pinned files (a red that is not about the work)

Isolation asks where a check's asset lies, not what it holds. `pins` on a check lists the files it
runs with their SHA-256, and `pin_result` hashes them just before the command, after the isolation
guard ([02-formats.md](02-formats.md), ADR-0014). When one is not as pinned the command does not run
and the result is a red of that check, with `pin_failed` true; the other checks run.

So a blocking red may now mean that a held-out file drifted, and not that the work is wrong. Such a
red is of class `seal`: it does not count towards `independent_red`, and `repair_brief` hands it to
the check author, so the implementer edits neither the file nor the pin. The exception is a pinned
file that lies in the workspace, which the brief names and tells the implementer that changed it to
put back. A gate-only caller tells such a red by `class` and `pin_failed`, and the hook asks for no
fix when no red is `product`. The run's fix loop reads `blocking_red` alone. When its own spawn
changed the file, an attempt can put it back; when something else did, before the run or during it,
the attempts are spent on a file that is not theirs to settle. The run does not look
at pins before it starts, because it is frozen (ADR-0011): `convoy validate` finds a file outside the
workspace that has drifted already.

Unbacked isolation stays a usage refusal in the gate-only surfaces. A drifted helper is not one,
because a refusal would cost the verdict of every other check too.

## Escape telemetry — a research direction, not a v1 mechanism

An earlier draft framed "the gate improves over time" as a mechanism: record when
an independent check catches a defect the suite missed, and use it to strengthen
checks. That loop needs a **downstream source of ground-truth escapes** (CI
failures, human review, field bugs) to know the suite missed something — and the
headless walk-away flow has no such later signal. So this is an **untested
research direction**, explicitly not a v1 feature: at most an optional
`gate_escape` event, off by default, useful only when convoy is wired to ingest a
downstream escape signal it does not model today.

## Testing the gate

- **Mutation testing as a wiring / regression check** (not thesis validation):
  seed known defect classes into a fixture and assert each check catches what it
  should — with an explicit per-check baseline (the class it MUST catch, and for
  an independent check the class the suite MUST miss) so the test discriminates
  rather than passing vacuously. This proves the checks are wired correctly, not
  that independence generalizes; that is an external, blind, interleaved
  replication, not convoy's own fixture.
- **Property tests** for `decide`: a blocking failure always implies
  `blocking_red`; an independent blocking failure implies both `blocking_red` and
  `independent_red` when its class is `product`; independence never suppresses `blocking_red`.
- **Isolation fail-closed** gets its own tests, including the negative: a blocking
  independent check placed in-tree must fail closed.

## Open decisions

1. **Committable isolation** — *resolved*: the committable `oracles/` convention
   under the series root shipped (scaffold + skill); isolation remains
   containment+existence fail-closed, not a permission/read-only mount.
   Resolution note in [02-formats.md](02-formats.md). (Overview open-decision 2.)
2. **On-ramp checks** — ship a small library of ready-made generic independent
   checks (by defect class) a user opts into by name, so first value needs no
   check authoring and there is a concrete exemplar. (Overview open-decision 4.)
