# Trading inventory stack integration review — 2026-12-07

This is a review artifact for the existing cash-only, paper-first trading stack.
It adds no scheduler, provider request, credential access, order path, deployment,
paper order, or real-money authority.

## Verdict

The reviewed ancestry is internally consistent and the exact top commit passes
the full offline regression suite. It is **not ready for an independent merge
into `main`** because PR #126 inherits five earlier draft trading PRs. Review
and merge the entire dependency chain in order, or deliberately restack it,
before merging any downstream pull request.

PR #132 is a separate documentation-only protocol branch from `main`; it is
not an ancestor of this trading stack.

## Verified dependency order

| Order | PR | Head commit | Base |
| --- | --- | --- | --- |
| 1 | #119 | `190105c0c7f1a9605cca87ad71be5d1f43876e6f` | `main` at `6ca60a44cb2ae19e0432b54afe4ea9ded15c591e` |
| 2 | #121 | `9e6d12b6ceb5894d017ad3ed8415b914f4c2b13f` | #119 head |
| 3 | #122 | `49703d6d30a0d98d21af611ae713d77495c1ccd2` | #121 head |
| 4 | #123 | `ed1cc192736c0b6fb821e6f7484225d65daa7f6f` | #122 head |
| 5 | #124 | `0ffa3cff983d89c4056b146943d16c9429b8d2a1` | #123 head |
| 6 | #126 | `6e7ce4a0bace45b0c19a1bfa46e836742fbc01c1` | #124 head |
| 7 | #127 | `a8dbd0835386577b54142a3d4c8e64729fbe1d08` | #126 head |
| 8 | #128 | `ae4fc904ae45744d2d54efc467cb7d188ae7f238` | #127 head |
| 9 | #129 | `9c28e03dcace9ca1b4b47e132f430b222c4c8d11` | #128 head |
| 10 | #130 | `f83079350ac57dbf88f61c935f26b61e61f0bea9` | #129 head |
| 11 | #131 | `c47919bc0c7c445338bf666d846c670185039636` | #130 head |
| 12 | #133 | `1fa68c6d6843b7135e9ac84fc651a5259af5b000` | #131 head |

Git ancestry checks passed for every adjacent pair. GitHub reported every listed
PR open, draft, and mergeable at review time. The top commit is 34 commits ahead
of `main` and zero behind its merge base.

## Changed-file ownership and overlap

- #119 and #121–#124 establish point-in-time stock/crypto provenance, crypto
  order validation, and the cash-only multi-asset preflight.
- #126–#127 extend `trading-lab/paper_engine.py` and its tests with the
  sanitized Alpaca inventory normalizer and repeat-account-read fence.
- #128 extends the existing GET-only preflight in `algo-trading`.
- #129–#131 add the sanitized operator probe, durable journal, and read-only
  journal audit.
- #133 adds hostile-fixture regression tests only.
- #132 changes only `docs/INTELLIGENCE_OPTIMIZATION_PROTOCOL.md` on a separate
  branch from `main`.

The repeated edits inside `paper_engine.py`, `alpaca_inventory_probe.py`, and
their tests are intentional sequential ownership, not parallel independent
changes. Downstream PRs must not be merged before their base PRs.

## Exact verification

Connected Mac, isolated detached worktree at
`1fa68c6d6843b7135e9ac84fc651a5259af5b000`:

- repository safety: 3 passed
- trading-lab: 53 passed
- algo-trading: 74 passed
- video-engine: 18 passed, 1 optional FFmpeg integration skipped
- total: 148 passed, 1 skipped
- `python3 -m compileall -q trading-lab algo-trading`: passed
- `git diff --check`: passed
- worktree remained clean

The reviewed source keeps `broker_order_submission_enabled=false`,
`live_money_enabled=false`, and `execution_evidence=false`. These tests are
offline evidence only. They do not establish current Alpaca inventory, historical
Tradier exit reconciliation, broker-paper fills, execution quality, alpha, or
profit.

## Required next review

Review the stack from #119 upward, paying particular attention to the repeated
`paper_engine.py` and inventory-probe changes. Only after that dependency review
should maintainers decide whether to merge in order or restack into a smaller,
reviewable series. A separate authorized GET-only sanitized Alpaca inventory
capture remains required before any paper-submit gate can be reconsidered.
