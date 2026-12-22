# ADR-0012 — The session project is a host-neutral input

## Status

**Accepted** (2026-12-22). It extends no earlier record and supersedes none. It concerns the
gate, the half of convoy that [ADR-0011](0011-the-runner-is-frozen-the-gate-is-the-product.md)
keeps open; the runner is not touched.

## Context

The gate uses the *session project*, the folder a coding session was started in, twice. Discovery
tries its `.convoy/gate.toml` when no spec is found at or above the workspace. The trust decision
uses it as the anchor of a linked git worktree, and as a tree to judge by when the nearest spec is
not vouched for.

Until now the only way to name it was `CLAUDE_PROJECT_DIR`, which Claude Code exports to hooks and
to MCP servers. On any other host, and in a CI job, the gate therefore had no session project. The
common layouts do not need one: a spec at or above the workspace, or in the main checkout of a
linked worktree, is found and trusted without it. Four layouts do:

| Layout | With no session project |
|---|---|
| A linked worktree whose sibling worktree is the trusted project, the main checkout untrusted | refused as untrusted |
| A nested spec nobody trusted, inside a trusted project | refused as untrusted |
| A workspace outside the project and outside any repository | no spec found |
| A linked worktree with no spec, where the session worktree's spec and the main checkout's differ | judged by the main checkout's trusted spec |

None of these runs an untrusted spec through `convoy_gate` or the hook. The variable was read in
four places in `interface/gate_service.py` and two in the hook's guard, so a second name added at
each read could miss one, and the discovery path and the trust path would then disagree about
which project the session is in.

## Decision

**`CONVOY_PROJECT_DIR` names the session project on any host.** It is read ahead of
`CLAUDE_PROJECT_DIR`, which stays as the name Claude Code sets; with neither set there is no
session project.

**One resolver reads both names.** `gate_service.session_project` returns the path and the
variable it came from, and every reader takes the project from it. `interface/hook_guard.py`,
which may import nothing from convoy, carries a mirror in the same order.
`tests/test_session_project.py` fails when any other code in the package looks either name up.

**A wrong `CONVOY_PROJECT_DIR` is refused, not walked past.** A relative path, or one that names no
folder, is a usage refusal naming the variable: `error_kind: spec` and exit 3 from `convoy gate`,
the usage envelope from `convoy_gate`, exit 2 with the message from `convoy hook`. The guard hands
such a firing to the full hook. `CONVOY_GATE_SPEC` already behaves this way, for the same reason: a
host that set the variable and got another project's gate would never learn of its mistake.

**`CLAUDE_PROJECT_DIR` keeps its handling.** It is not validated, and each reader resolves it as it
did, so with `CONVOY_PROJECT_DIR` unset every envelope, exit code, message and hook decision is what
it was.

**The variable grants nothing.** It adds a candidate spec and a candidate anchor, and each must
still be on the machine's trust list or vouched for in `CONVOY_TRUSTED_ROOTS`.

## Consequences

- A host, a launcher or a CI job gets the same discovery and trust anchoring as a Claude Code
  session by setting one variable in the environment it starts convoy with.
- A host that sets nothing keeps the outcomes in the table above. They are pinned by tests on both
  surfaces, so a change to them is a decision and not an accident.
- An MCP server's environment is fixed when the host starts it, so its session project cannot
  change within one server process.
- The not-found message names the variable that was taken. The envelopes gain no field.
- The gate still does not check that the session project is related to the workspace, under either
  name. A stale value that names another trusted project can supply the spec; adding that check would
  change what Claude Code sessions get, and is left to a decision of its own.

## Alternatives considered

- **Have each host emulate `CLAUDE_PROJECT_DIR`.** It works, and it still does: the name is read
  when `CONVOY_PROJECT_DIR` is unset. As the only route it would leave convoy's trust logic keyed on
  one host's variable.
- **A `project` argument on `convoy_gate`.** The model would state which project the session is in,
  and the trust decision would rest on it. An explicit `series_file` already covers a caller that
  knows which file it wants.
- **The MCP server's working directory, or the client's roots.** The server's working directory is
  not the caller's, and roots would reach the MCP surface alone.
- **Documentation only.** Two of the four layouts would stay refused with no input that fixes them.
