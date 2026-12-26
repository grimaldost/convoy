# ADR-0015 — `convoy verify` answers for a tree

## Status

**Accepted** (2026-12-25). It rests on the envelopes of
[ADR-0013](0013-a-gate-run-leaves-a-folder.md) and extends the gate half of
[ADR-0011](0011-the-runner-is-frozen-the-gate-is-the-product.md). That the gate alone decides a merge
([ADR-0002](0002-deterministic-gate-is-the-sole-merge-arbiter.md)) does not change.

## Context

A gate can run some of a file's checks, by phase or by name, and different machines run different
ones. Whether a commit had passed all of them was then worked out by hand from several envelopes, and
the hand made the mistakes one expects: it counted a green on work nobody had committed, a green of a
check that had changed since, or a green on one system beside a red on another. A red that somebody had
decided to live with was written down nowhere, or in a file that changed what was judged.

## Decision

**The answer is for a tree, not for a commit.** What a check judges is files. Two commits with one tree
hold the same files, so a rebase or a merge that ends in the same tree loses no evidence, and a
commit message changes nothing. An envelope counts only when git reported no change before the first
check and none after the last, because the verdict otherwise belongs to files no tree names. It counts
only for the folder it judged, because commands such as `pytest` look at the folder they run in.

**A result belongs to the check as it was.** Each entry carries a digest of what the file says the check
is, its pins included, before variables expand. When `run` changes, older results stop counting without
anybody deleting them, and two machines with their own paths still agree. A digest of the whole series
file would void every result at each edit of one check. Whether the check blocks is not in the digest,
since making one advisory should not end its results; a result from before it blocked is refused by the
entry instead, because its isolation was not enforced.

**The latest result of each platform decides, and every platform counts.** A later green on one system
says nothing of a red on another. A result an envelope cut from its list is lost and not merely absent,
so no older green stands in for it. Lines that disagree with the envelope beside them are another gate's.
A red on a changed tree is ordinary while somebody works, so it does not undo a green; the note tells it.

**An accepted red has an exit code of its own, 5.** Accepting is one person's act. With 0, automation
would read it as a green; with 1, nobody could build on it. The caller that wants to pass on it says so,
by reading 5 or with `--pass-accepted`, which no file can turn on. An acceptance names the check, its
definition, the tree and the platform, so it ends by itself when any of them changes.

**It is no proof of authorship.** The envelopes and the acceptance file are plain files, and any program
of the same user can write one. The command says what was recorded, and the documents say that whoever
merges runs the gate on the merged tree or takes only envelopes a judge wrote where the implementer
cannot.

**Nothing is passed over in silence.** A file that is no evidence, a folder that cannot be opened and an
acceptance that changed nothing are each reported with a reason. The command runs nothing and writes
nothing, so it needs no trust.

## Consequences

- The full envelope gains `tree`, `path_in_tree`, `clean` and `left_out`, `environment` gains
  `platform`, and each check entry `definition`. Envelopes of earlier versions name no tree and do not
  count.
- A gate on uncommitted work is as useful as before to the one who runs it, and is no evidence.
- Exit code 5 is new and belongs to this command alone.
- What the tree and the definition do not hold is not noticed: values of the environment, ignored files,
  a submodule that is not checked out, another version of convoy, the content of a held-out file that no
  pin covers ([ADR-0014](0014-held-out-files-are-pinned-per-check.md)). The formats document lists it.
- There is no MCP tool: the caller is a person or an automation that decides on a merge, not the agent
  whose work is judged.

## Alternatives considered

- **An answer for a commit.** Simpler to say, and it throws away every result at each rebase.
- **Exit 0 for an accepted red.** No caller would need a new code, and none could tell it from a green.
- **Acceptances in the series file.** Accepting a red would change the file that says what is judged.
- **Signed envelopes.** They need keys the implementer cannot reach, and whoever has such a place can
  keep the envelopes there.
- **The state of the tree on each line of `results.jsonl`.** A gate that did not end cannot say whether
  the tree was still unchanged at its end.
