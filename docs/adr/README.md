# Architecture Decision Records

Short records of decisions with lasting consequences. Fixed four-section
template, in order: **Status** (`Accepted` / `Proposed` / `Superseded by
ADR-NNNN` / `Deprecated`), **Context**, **Decision**, **Consequences**. Optional
named sections (e.g. *Alternatives considered*) come after the four. One file per
decision: `NNNN-short-slug.md`.

Write the ADR in the same PR as the change when possible. Records 0001–0005
were written retroactively (2026-07-09) for founding decisions already shipped;
0006 records the 2026-07-09 feedback-tracking decision.

| # | Title | Status |
|---|-------|--------|
| [0001](0001-functional-core-imperative-shell.md) | Functional core / imperative shell | Accepted |
| [0002](0002-deterministic-gate-is-the-sole-merge-arbiter.md) | The deterministic gate is the sole merge arbiter | Accepted |
| [0003](0003-append-only-versioned-telemetry.md) | Append-only, versioned telemetry with a consumer-affecting marker | Accepted |
| [0004](0004-credential-only-config-isolation.md) | Credential-only config isolation for scored spawns | Accepted |
| [0005](0005-series-global-governance.md) | Series-global governance (no per-PR overrides) in v1 | Superseded by [ADR-0007](0007-per-pr-governance-overrides.md) |
| [0006](0006-feedback-local-backlog-tracked.md) | Feedback reports are local; the backlog ledger is tracked | Accepted |
| [0007](0007-per-pr-governance-overrides.md) | Per-PR governance overrides with a series fallback | Accepted |
| [0008](0008-phase-scoped-checks.md) | Phase-scoped checks, and a non-blocking advisory channel | Accepted |
| [0009](0009-thin-governed-layer-position-deferred.md) | The thin-governed-layer position, deferred on measurement cost | Accepted — records a deferral |
| [0010](0010-the-artefact-carries-the-lineup.md) | The artefact carries the lineup; the built-in table is a floor | Accepted |
| [0011](0011-the-runner-is-frozen-the-gate-is-the-product.md) | The runner is frozen; the gate is the product | Accepted |
| [0012](0012-the-session-project-is-a-host-neutral-input.md) | The session project is a host-neutral input | Accepted |
| [0013](0013-a-gate-run-leaves-a-folder.md) | A gate run leaves a folder | Accepted |
| [0014](0014-held-out-files-are-pinned-per-check.md) | Held-out files are pinned per check | Accepted |
| [0015](0015-verify-answers-for-a-tree.md) | `convoy verify` answers for a tree | Accepted |
| [0016](0016-one-gate-at-a-time-on-a-machine.md) | One gate at a time on a machine | Accepted |
