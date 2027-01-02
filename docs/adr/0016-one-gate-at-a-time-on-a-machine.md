# ADR-0016 — One gate at a time on a machine

## Status

**Accepted** (2026-12-25), and amended below: a run that timed out is now repeated, the slots can be
those of every account of the machine, and a hook whose wait ends runs no gate. It extends
the gate half of
[ADR-0011](0011-the-runner-is-frozen-the-gate-is-the-product.md) and supersedes no record. The run
driver takes no slot and is not touched.

## Context

A gate ends a check that runs past its limit, and the limit is written for a machine that does
nothing else. Several agents on one machine finish at about the same time, so several suites ran at
once, each several times slower than alone, and checks that pass alone timed out. The verdict then
said something about the machine and not about the work, and the repair brief sent an agent after a
defect that was not there. Raising the limits only moves the point at which this happens, and lets a
hung check run longer.

The gates that meet this way have nothing in common but the machine: they come from different
projects, from a command line, from MCP servers and from the hook, and no one of them starts the
others.

## Decision

**A gate runs its checks inside a slot of the machine, and there is one slot by default.** How many
suites a machine can carry side by side is known to its owner alone. A default of one is right on
every machine and costs time; a larger one would be wrong on some and cost verdicts. The number is a
setting of the machine, in convoy's per-user directory or in the environment, and never of a series
file: two series on one machine could disagree, and neither of them knows the machine. Gates take a
slot in the order they came.

**A gate waits without a limit unless the machine says otherwise.** A wait that ended by itself would
run two gates at once, which is what the slot is there to avoid. Whoever started `convoy gate` can
see that it waits and can interrupt it. The caller of `convoy_gate` cannot see it, since the call is
silent until its answer, so a server nobody watches sets `wait_seconds`. The hook has a limit from
its host, so it waits only for part of what the limits of its file's checks leave, and then runs
(it ends `busy` since the second amendment below).

**A slot is a lock of the operating system on an open file.** The system frees it when the process
that holds it ends, whether it finished, crashed or was killed, so no gate has to decide whether
another one is still alive. A file with a process id in it needs that decision, and a process id is
reused. `flock` on POSIX and `msvcrt.locking` on Windows sit behind one small module; on POSIX the
lock belongs to the opening of the file, so two gates of one process are two. The child processes of
a check do not inherit the file, so one that outlives its gate keeps no slot. What a lock does not
tell is that a waiting gate was suspended. So a waiting gate also dates its file every few seconds,
and one that has not for half a minute is passed over. A wrong guess costs the order and no slot.

**A gate inside a gate does not wait.** A check may run a gate itself, and the outer one would then
wait for a check that waits for the outer one. Each gate tells its checks, in one variable, the path
of a file it keeps locked while it runs. A value that names no locked file means nothing, so one
that is left over or made up lets nobody past. One copied from a gate that still runs is believed.

**The queue fails open.** A folder that cannot be made, a file another program holds, a file system
without locks: the gate runs without a slot and an advisory says why. The slot protects a verdict
from a busy machine. If a fault of the queue could stop a gate or turn it red, the queue would be a
worse source of wrong answers than the load it is there to prevent.

## Consequences

- A gate that starts while another runs takes longer to answer, and the answer says so in
  `waited_s`. Over MCP the wait counts towards what a client allows a call.
- A gate that hangs holds the others of its user until its checks reach their limits, one that is
  suspended with a slot until it goes on, and a `convoy_gate` call cancelled after its turn had come
  until its checks end. `wait_seconds` bounds that. On Windows the time the machine sleeps counts
  towards it.
- A gate that asked for a slot and got none may again have shared the machine. It says so in an
  advisory of kind `slot`. The gate it ran beside is not told, so `waited_s` 0 does not prove that a
  gate ran alone, and a timeout in either is worth a second look.
- The limit is per user, and per machine on a home that several machines mount. Two users of one
  machine do not wait for each other (they do since the second amendment below, where the machine has
  its folder). The machine is known by its network name, which a server keeps
  from its first gate on. So a change of that name splits the queue until the servers that had run a
  gate are restarted.
- The number of slots holds for the gate that reads it. One set to fewer does not see a gate that
  holds a higher slot, as after the number was lowered.
- Only gates take turns. A suite started by hand, a build or a `convoy run` still slows them.
- The hook may leave its waits less time than before, since its plan now also counts the time to end
  each check that passes its limit. A firing that finds the machine busy for longer than that runs
  beside the other gate (it ends `busy` since the second amendment below). Many short checks can leave no time at all, which `convoy validate` says of
  a gate-only file.
- With more than one slot, a firing that waits for the judge lock of its tree keeps its slot, for at
  most ten minutes, while no check of it runs.
- A `convoy_gate` call that waits keeps a thread of its server, and one that finds no thread is not
  in the queue yet (CONV-B93).
- A check that clears its environment and starts a gate waits for its own outer gate until
  `wait_seconds` or its limit.
- A `convoy gate` that a check of `convoy run` starts waits inside that check's limit and can make
  it red. The `env` of the check can set either variable to prevent that.

## Alternatives considered

- **A limit that grows with the load.** It needs a measure of the load that means the same on every
  system, and a check that hangs would hang longer on a busy machine.
- **A run that timed out is repeated.** It doubles the load at the moment there is too much of it.
  Adopted since, inside the slot: see the amendment below.
- **A lock file with a process id, as the workspace lock has.** It has to be cleared after a kill,
  and a gate has no owner who would do that.
- **A background service that hands out turns.** One more program to start, watch and update, for
  what an open file already gives.
- **Refusing a gate when the queue is broken.** Every gate of the user would stop for one bad
  folder.

## Amendment: a killed check is repeated inside its slot

This record rejected repeating a run that timed out, because it doubles the load when there is too
much of it. The gate now does it, once by default (`[gate] repeat_after_kill`, 0 to 3), and also
repeats a red of a check its author marks unsteady (`reruns`); see
[01-gate.md](../design/01-gate.md), "Repeats". What the objection meant is kept by where the repeat
runs: in the slot the gate already holds, so it adds no gate to the machine and runs no suite beside
another one of this queue. It makes the gate longer, not the machine busier. And the slot does not
remove every kill: a suite started by hand, a build or a `convoy run` still slows a gate, as above.
A second run of the check is the cheapest thing that tells such a kill from a check that hangs.

A repeat starts only when it and the checks still to run fit before the caller's deadline, each with
its limit and the time a kill takes, so the hook, which its host kills without a word, gives none it
has no room for by that measure. `convoy run` repeats nothing. What this record says of the slot, the wait and the queue stands.

## Amendment: the slots of every account, and a hook that ends `busy`

Two things this record decided have changed.

**The settings and the queue can be the machine's.** They were one user's, because convoy had no
place that two accounts share and no account that should make one unasked. Where agents run under
accounts of their own, the gates that slow each other are then the ones that do not wait for each
other. `convoy machine init`, run once by an administrator, makes one folder with `machine.toml` and
`slots/`. A gate that finds it uses it in place of the account's own, whole and not key by key, so
that no account sets a value for itself that the machine has set; a variable of the environment
still wins. A gate that finds none makes none: what every account trusts should not be made by
whoever came first. It takes turns with the gates of its own account, as before, and each verdict
says so, because a green that ran beside another suite looks like any other.

Windows lets any account come first: each may make a folder where the system keeps such data. So a
gate takes one there only when it, its file and its `slots/` belong to the account of the gate or to
the system's own, and none is a link; any other counts as none, and the verdict says which path and
why. `convoy machine init` refuses such a folder, also one that lacks nothing, and changes nothing in
it: what it reported as ready would be settings that another account writes, and setting rights
through a link would open whatever the link leads to. What is made on Windows with an administrator's
rights is given to the administrators' group, by which the gates of other accounts know it. A folder that `CONVOY_MACHINE_DIR`
names is not asked about, since whoever starts a gate with it has chosen it.

Only the account that made the folder writes the file, and every account writes in `slots/`, which
only that account moves or deletes. That keeps the settings from being changed by an account they
bind. It is no barrier against one that wants to stop the others: an account that may take a slot
may keep it.

**A hook whose wait for a slot ends runs no check.** It ran its gate beside the other one. The
verdict then came from the busy machine the slot is there to avoid, and the agent was sent after
reds that were the machine's. Now the firing ends `busy`, as it does when its tree stays locked: the
agent is stopped once, and at its next stop let go as `not_judged`, which the messenger tells the
orchestrator and which leaves the checks never run for `convoy verify`. An agent that was not judged
and is known not to be is better than one judged by load. The price is that a machine whose slot is
taken for long lets agents go unjudged, more often with a short `wait_seconds` or with limits that
leave little of the hook's timeout. `hook_waits_for_slot = false` chooses the other price: the hook
takes no slot and judges beside whatever holds one. `convoy gate` and `convoy_gate` keep running
without a slot when their `wait_seconds` passes, since whoever set it asked for that.

A queue that cannot be used still decides nothing: that gate runs without a slot, the hook's too.
