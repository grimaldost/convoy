# ADR-0014 — Held-out files are pinned per check

## Status

**Accepted** (2026-12-25), and amended below: the red is the check author's, no longer the
operator's. It extends the gate of
[ADR-0002](0002-deterministic-gate-is-the-sole-merge-arbiter.md) and supersedes no record.

## Context

A held-out check usually runs more than the file its command names: a helper module, a fixture, an
expected output. One of them can change while the check keeps its name and its command, and the gate
then reports the verdict of another check under the old name.

Isolation does not notice it. It asks where a check's `asset` lies and whether it exists, not what it
holds, and it knows one file. Trust does not either: it pins the gate file, whose text has not
changed.

One seal over a whole series was used in practice, a digest of every held-out file taken together. It
went red whenever any of them changed, for checks that do not run that file too, and a seal that is
red for unrelated reasons is taken again without being read.

## Decision

**A check pins the files it rests on.** `pins` on a `[[checks]]` table maps a path to the SHA-256 the
file's bytes must have. The gate hashes them just before that check's command, so a file an earlier
check changed is seen too.

**A pin that fails is a red of that check, and its command does not run.** Convoy refuses a gate it
cannot answer, as for unbacked isolation, and a refusal gives no verdict on any check. A changed
helper makes one check unanswerable and leaves the others as good as they were, so the others run. A
blocking check that did not run is not green, so it blocks.

**The red is marked as no evidence about the work.** `pin_failed` tells it from any other red. It does
not count towards `independent_red`, which tells a repair loop that a red can be trusted, and the
repair brief lists it for the check author, apart from what the implementer repairs.

**The implementer has one thing to do about it: to put back a file it changed itself.** A pinned file
may lie in the workspace, for instance a fixture that is to stay as it is, and when the implementer
changed it, putting it back is what turns the check green. The brief says so, in its first line when
no other red is there, and says that the implementer never edits the pin.

**`convoy validate` looks at the files outside the workspace, and a run does not.** Those do not
change with the work. When the check blocks, a drifted one makes the gate red whatever the work is, so
it is a problem; when the check does not, the gate can still pass, so it is an advisory. It looks
before any check runs, so a file that an earlier check of the gate writes is told too, though the gate
may pass. A pinned file inside the workspace may still have to be written by the work and is judged at
gate time alone. A run finds a drifted file at its gate, after the spawn before it was paid for: the
runner is frozen ([ADR-0011](0011-the-runner-is-frozen-the-gate-is-the-product.md)), and a new refusal
at its start is a new behaviour and not a fix.

## Consequences

- `blocked` no longer implies that the work is bad. A caller that repairs on a red reads `pin_failed`
  or `independent_red`, or hands on the brief, which says it.
- A file that has drifted, before a run or in the middle of it, is a blocking red, and the run's fix
  loop, which reads `blocking_red`, spends attempts on it. One can settle it when the implementer
  changed the file, and none can when something else did. `convoy validate` before the run catches the
  case that is already there.
- A file that is a check's `asset` and pinned too keeps the isolation guard first: missing at the
  start it refuses the whole gate, as it does without a pin.
- A pin says that a file is the one its author saw. It covers only the files listed, and it is worth
  as much as the file that holds it: whoever can edit the gate file can pin anything. `convoy_gate`
  and the hook refuse a discovered gate file whose trusted hash changed; `convoy gate` runs it with a
  note.
- The bytes are judged just before the command, and a change after that is not seen. Hashing again
  after it would make `pin_failed` true of a check that ran.
- The bytes are those on disk, and git may convert line endings in any checkout, that of a held-out
  folder included. Pinned files kept in one are marked `-text` and, when they were there before the
  mark, deleted and checked out again before the digest is taken, or a pin made on Windows is red on
  Linux.
- The brief shows the implementer a held-out file's path and both digests, because the check author
  needs them. A digest does not show the content, but it confirms a guess at a short or predictable one.
- A file shared by several checks is listed in each of them, and changing it on purpose means new
  digests in each. That is the cost of naming what each check rests on.

## Alternatives considered

- **One seal per series or per folder.** Less to write, and red for checks the changed file has
  nothing to do with.
- **A usage refusal, as for unbacked isolation.** One changed helper would cost the verdict of every
  check.
- **Finding a check's files without a list.** It means following what a command imports or opens, in
  any language; what is missed would be missed in silence.
- **An advisory beside a normal run.** The verdict would still be that of a changed check, and a
  caller that reads the exit code alone would not see it.

## Amendment: every red has a class, and a failed pin's is the check author's

This record told a failed pin apart from every other red and handed it to the operator. Every red now
carries a class that says who acts ([01-gate.md](../design/01-gate.md), "The class of a red"), and a
failed pin is the first path of that rule generalised: its class is `seal`, and it is for the check
author. The operator keeps what belongs to the machine (a program that is missing, a shell that does
not start, a check killed by its limit), and a file that is not the one its author sealed is not
among it: only whoever wrote the check can say whether the change was meant.

What this record says of a pinned file in the workspace stands. The implementer that changed it puts
it back, and never edits the pin. The brief now says so only of a file that does lie in the
workspace, and names it. `pin_failed` stays in every record, beside `class`. The hook asks for no fix
when no red is `product`, not only when every red is a failed pin.
