# ADR-0013 — A gate run leaves a folder

## Status

**Accepted** (2026-12-25), and amended below (2027-01-01): the default place is the store of the
account and no longer a temporary folder, the hook records too, a command deletes old run folders, and
an account can switch the record off, a named folder included. It extends the gate half of
[ADR-0011](0011-the-runner-is-frozen-the-gate-is-the-product.md) and supersedes no record. The
runner and its telemetry ([ADR-0003](0003-append-only-versioned-telemetry.md)) are not touched.

## Context

The gate's envelope was its only record, and three things were lost with it.

- An envelope keeps about 2,000 characters of what a check said, taken from the end. A failure
  that printed early, before thousands of other lines, could not be read from the verdict, so the
  check was run again by hand with its output redirected.
- The envelope exists only after the last check. A gate that was stopped left nothing of the checks
  that had finished.
- An MCP client may drop a call that lasts long, and then the verdict has no reader. For
  `convoy_run` the answer is `detach` and `convoy_status`; `convoy_gate` has neither.

Convoy writes nothing in the workspace, because a file there changes the tree that is judged and
can end up in a commit. A record therefore needs a place outside it.

## Decision

**Each `convoy gate` and `convoy_gate` run that starts its checks writes a folder of its own.** It
holds the whole output of each check, one line per finished check that is written before the next
one starts, and the full envelope at the end. The lines survive the end of the process, however it
ends, and not a loss of power: convoy does not wait for the disk. The formats document describes the
files.

**The folder is outside the workspace, always.** By default it is a new one in the system's
temporary folder; `--log-dir` (`log_dir` over MCP) names another. A named folder that is the
workspace or lies inside it, or that holds something already, is refused before any check runs.

**Where the default folders are made is a setting of the environment.** `CONVOY_GATE_LOG_ROOT` names
a folder to make them in instead of the temporary one. It exists for a machine whose results are to
stand side by side and stay, where naming a folder in every call would depend on each caller. The
temporary folder stays the default, because a record holds the whole output of every check and
convoy deletes none: without a choice it belongs in the folder many systems clean. (The default is the
store of the account since the amendment below.)

**A named folder can refuse a gate, the default one cannot.** Somebody who names a folder wants the
record there, and running without it would break that silently. Nobody asked for the default one, so
when it cannot be made the gate runs without a record and says so in an advisory. That holds for
`CONVOY_GATE_LOG_ROOT` too: one wrong value in an environment would otherwise stop every gate there.

**Each line of `results.jsonl` carries a version.** It begins with `schema_version`, now 1, because
the lines are read later, by a program that may be older or newer than the convoy that wrote them.
The rule is the telemetry's: a field added later does not change it. The envelope's own check
entries do not carry it, since the envelope names the convoy that produced it.

**The record never decides a verdict.** A file that cannot be written once the checks have started
is named in an advisory. It is no red and changes no exit code.

**The hook leaves no folder** (until the amendment below). It runs at every subagent stop, it has a log of its own, and what it
prints is read by the model, so it has no place to name a folder. The run driver keeps its telemetry
and leaves none either.

**Convoy never deletes a run folder** (no gate does; the amendment below adds a command). It may hold the only copy of a failure, and convoy cannot
know who still reads it.

**The server says nothing on stderr about a gate.** The host of an MCP server owns that pipe and may
never read it. Once it is full a write does not fail, it waits, and the gate with it, before any
check ran. So the CLI prints the folder's path and the advisories, and `convoy_gate` returns them
in the full envelope; the brief one carries neither. The cost is that a caller whose call is
dropped, or who asked for the brief answer, does not learn where a default folder is; one that
needs the record names the folder.

## Amendment of 2027-01-01: the store of an account

Four points of the decision change. The rest stands: a folder for each run, outside the workspace, whole
outputs, a version on each line, no effect on any verdict, and a server that says nothing on stderr.

**The default place is a store that belongs to the account,** `store/` in convoy's per-user
directory, and not a temporary folder. A later question, which checks a tree has passed, is answered
from what gates recorded, and a folder the system cleans at a time nobody chose cannot answer it. The
account's `config.toml` names another place, and `CONVOY_GATE_LOG_ROOT` still does for one process and
wins. What a check prints may be a secret and now stays, so the store convoy makes is for its owner alone
and the documentation says to treat it so. A store that was put in the judged tree is not used, and no
place for a default folder refuses a gate, as before.

**The hook records like any other gate.** Its verdicts are the ones a judge of this machine gave, and the
only ones many projects have. It still prints nothing of the record, since the model reads what it prints:
the line of its log names the folder, and has the advisory when there is none.

**A command deletes old run folders, and no gate does.** `convoy store prune` deletes those older than
`store_keep_days`, 90 days where the account's file does not set it, and only when somebody calls it.
What goes is gone for good and may be the only copy of a failure, so the command says which limit it
used and whether the file or the default gave it, and with a wrong value there it deletes nothing.
It answers the objection of this record, that a wrong rule for what is old destroys evidence: it takes a
folder for a run only by its name and by all it holds, leaves everything else and one that is still being
written, deletes nothing behind a link and says what it left. And it changes no answer of `convoy verify`
([ADR-0015](0015-verify-answers-for-a-tree.md)) for a check on a platform but to "never run", wherever
it is stopped, when `verify` is asked before or after it and not during it. A run folder leaves the store
in one step, by a name that no reader looks at, before anything in it is deleted, and no run goes while an
older one of the same tree stays. So one folder that cannot go keeps the newer runs of
its tree beyond the limit, and the command says which.

**With `record = false` in `config.toml` a gate writes nothing, also not in a folder a caller named.** The
account decides what its machine keeps, and a caller may not know that it did. So a named folder is not
refused then, and not used: an advisory says so, and a record is still never missing in silence. A
`config.toml` that holds an unknown key or a wrong value refuses the gate, since a misspelt `record`
would keep what somebody meant not to keep.

A line of `results.jsonl` is now of one run of a check, and no longer of a check, so the version of the
lines is 2. A repeated check has a line for each run, written when the run ends, and the last one is its
result.

## Consequences

Those marked with (a) changed with the amendment.

- (a) The store grows until somebody prunes it, and holds the whole output of each gate of the account,
  the hook's included, which fires at every stop of a subagent.
- Gates that run often fill the folder they record in. (a) No system cleans the store; `convoy store
  prune` does, and also the folder `CONVOY_GATE_LOG_ROOT` names when it is called with that variable.
- A gate started without the variable records elsewhere, so a reader of the common folder does not
  see it.
- What a check prints is now on disk, outside the repository. The default folder is made for its
  owner alone; a named one gets the permissions its place gives it.
- A folder with `results.jsonl` and no `envelope.json` is a gate that did not reach its end.
- A long gate has an answer that needs no new mechanism: run the CLI in a background shell with
  `--log-dir` and read the folder.
- The envelope gains `log_dir`, and each check entry `output_path` and `output_truncated`. The
  usage envelope gains `log_dir` too.

## Alternatives considered

- **A folder in the project, under `.convoy/`.** Easy to find, and inside the tree that is judged.
- **The whole output in the envelope.** It is read inside a model turn, where thousands of lines
  cost more than they tell.
- **MCP progress notifications.** They may keep a call open, but leave nothing to read once it is
  dropped.
- **Detached gates with a status tool, as `convoy_run` has.** Two more surfaces for what a
  background shell and a folder already give.
- **Deleting old folders.** It needs a rule for what is old, and a wrong one destroys evidence. No
  gate does it. The amendment adds a command with such a rule, which runs only when somebody calls it.
