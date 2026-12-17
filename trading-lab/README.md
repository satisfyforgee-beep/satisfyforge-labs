# SatisfyForge Trading Lab — offline signal-to-ledger v0.2

This is an **offline simulation component**, not a broker integration, strategy,
predictor, live scanner or claim of profitability. It deliberately has **no
network calls and no production trading entrypoint**. All quotes are caller-
supplied; the included demo uses fictional symbols and synthetic values.

The companion `../algo-trading/` code contains the historical OHLCV breakout
strategy, a read-only IEX data adapter, and an **unarmed** Alpaca paper broker
adapter. `pipeline.py` now imports the broker-free breakout decision and routes
one equity candidate into this SQLite ledger only. The separately gated Alpaca
adapter is NOT connected to the unified ledger and must remain disabled; only
the SQLite ledger owns the integrated simulated fills.

## What is implemented

- Stocks, long standard 100-share options, and crypto (fractional crypto only).
- Conservative immediate-limit simulation: buy at ask, sell-to-close at bid.
- Cash-only buying power, worst-case exposure/daily-loss caps, order-cost caps,
  quote age, delay and spread rejection, with no naked shorting or margin.
- A persisted account-wide UTC-day realized-loss halt across stocks, options
  and crypto; malformed legacy P/L records fail closed instead of reopening risk.
- Stable client-order IDs with SQLite transactional duplicate protection,
  position cost basis including modeled option fees, realized P&L, and a journal.
- End-to-end **equity-only signal handoff** from chronological completed-minute
  OHLCV bars, with deterministic signal IDs and persisted market quote provenance.
- Automatic safe migration of pre-v0.2 SQLite order journals without losing rows.
- Emergency skip switch: `SF_TRADING_PAUSED=1` on the one-shot signal evaluator.
- A descriptive paper-only performance summary (not a signal or strategy edge).
- Exact decimal accounting and UTC timestamps; no dependencies beyond Python.
- Fail-closed: a limit that cannot fill **is not queued** for later execution.

## Run the synthetic smoke demo

```bash
python trading-lab/demo.py --database /tmp/satisfyforge-synthetic-paper.sqlite3
python trading-lab/integrated_demo.py --database /tmp/sf-integrated-fictional.sqlite3
python -m unittest discover -s trading-lab -p 'test_*.py' -v
```

Rerunning the integrated demo against the same database does not create a
duplicate paper order; it uses one fictional bar/quote set and stable signal ID.
The demo's starting balance and policies are testing values, **not** your live
account figures or standing trading limits.

## One-shot unified signal evaluation (no broker)

From Python, instantiate `PaperEngine` with your synthetic journal path,
`RiskPolicy` and starting cash; pass **chronological, completed, one-minute**
`zerocost_bot.engine.Bar` objects plus a `Quote` and UTC evaluation time to
`pipeline.evaluate_equity_breakout(journal, bars, quote, now)`. The helper
checks that the signal is recent and quote timestamp follows bar close,
calculates a capped whole-share quantity, and records one simulated limit
attempt with a stable signal/client ID. The order is never sent to a broker.

`pipeline.safety_readiness()` reports capability flags and whether data-feed
environment variables are present; it never prints credential values.

The current adapter only automates **underlying equities**. Options and crypto
are available in the *offline manual/synthetic order ledger* but do not have
validated option-chain or exchange-price signal-to-order adapters. This is a
deliberate safety boundary, not a claim that those asset classes are ignored.

`validate_crypto_buy_contract` is a separate, pure offline provider-contract
guard. It accepts only documented crypto market/limit/stop-limit order shapes
with GTC/IOC, exactly one of quantity or notional, captured pair-specific
minimums/increments, an explicit conservative fee, and sufficient cash. It
rejects DAY, stop-market, bracket/OCO/OTO, ambiguous sizing and missing risk
metadata before anything can touch the journal. Its output explicitly forbids
broker submission and is not a fill, signal, adapter, or profit result.

`validate_crypto_account_preflight` adds a second offline boundary around that
contract. It requires complete paper-account, position, and open-order captures;
counts long equity, option, and crypto cost basis together; reserves unfilled
buy orders; and rejects margin-like buying power, shorts, duplicate symbol or
client intent, ambiguous market-order reservations, daily-loss breaches, and
projected cash/exposure/position-cap breaches. It still returns
`broker_submit_allowed=false`: provider GETs and an independent post-order
readback are intentionally absent.

`normalize_alpaca_inventory_capture` is the offline adapter into that boundary.
It accepts only timestamped, sequential `GET` responses from the exact Alpaca
paper host: account before, positions, `status=open` orders, then account again.
Both account reads must match on every field used by the cash-only preflight, so
a changing account cannot be combined with stale inventory. It also enforces the
documented 500-order page limit, rejects live-host/write-method drift, malformed
or slow/stale captures, and strips account numbers, asset IDs, and unrelated
provider fields. The downstream preflight requires this read fence, rechecks
provider/host/freshness, and reserves standard option buys at the 100-share
contract multiplier. Neither function performs a request or authorizes an order.

`alpaca_inventory_probe.py` is the bounded operator bridge between the existing
GET-only capture and that normalizer. It defaults to no credential read and no
network; `--network --keychain` opts into exactly four paper-host GETs and the
two exact Alpaca paper Keychain entries. Raw response bodies never reach stdout.
The report contains only the fenced status, cash-only eligibility category,
position/open-order counts, capture timestamp, and hardcoded disabled execution
flags. A failed, incomplete, stale, changing, margin-like, or short inventory
cannot be promoted to order authorization.

```bash
python3 trading-lab/alpaca_inventory_probe.py
python3 trading-lab/alpaca_inventory_probe.py --network --keychain
python3 trading-lab/alpaca_inventory_probe.py --network --keychain \
  --journal /private/path/alpaca-inventory-sanitized.jsonl
python3 trading-lab/alpaca_inventory_probe.py \
  --audit-journal /private/path/alpaca-inventory-sanitized.jsonl
```

`--journal` is optional and never stores raw provider bodies. It validates the
exact sanitized report schema, locks the local JSONL file, forces mode `0600`,
rejects symlinks or malformed prior rows, computes a stable SHA-256 observation
ID, and skips duplicates durably. The parent directory must already exist. No
scheduler, upload, alert, order, or account mutation is added.

`--audit-journal` is a separate read-only mode. It requires an exact private
regular file, revalidates every sanitized row and SHA-256 observation ID under a
shared lock, rejects duplicates and non-monotonic captures, and classifies only
the latest row as `FRESH_FENCED`, `STALE_FENCED`, `LATEST_NOT_FENCED`, or
`EMPTY_JOURNAL`. Even a fresh fenced result keeps broker submission and live
money hard-disabled; it is evidence for operator review, never order authority.

## Offline research evidence controls

`research_controls.py` contains advisory, broker-free volatility sizing,
multi-market ranking, cash and frozen risk-matched benchmarks, journal reporting,
and execution-cost stress testing. `stress_execution_costs` accepts only
sequential sourced round trips with complete non-crossed entry and exit
bid/ask evidence. It prices buys from the captured ask and sells from the
captured bid, then applies caller-declared fee and adverse-slippage scenarios.
A scenario that cannot fund every fixed trade from the supplied cash stops as
`INSUFFICIENT_CASH`; it never drops a trade to improve the result.

The stress report includes trade counts, gross P&L before added costs, added
execution cost, net P&L/return and closed-trade drawdown. It explicitly excludes
market impact, queue position, unmodeled latency gaps and intratrade drawdown.
It cannot submit orders and is not a forecast or permission to trade.

`journal_sourced_round_trips` is the fail-closed bridge from the existing
SQLite paper journal to that evaluator. New order rows durably retain the
instrument multiplier. The bridge exports only exact sequential equity/crypto
buy-then-sell pairs whose fills equal the captured executable ask/bid and whose
non-delayed quote evidence is complete. It excludes a final open position and
blocks the entire export on scaling, overlap, partial exits, options, fees,
legacy rows without multipliers, malformed quotes, or unmatched exits. This
prevents a synthetic close or understated option cost from becoming reported
performance.

For a real multi-position journal, `journal_sourced_execution_events` preserves
the fixed chronological fill sequence, including overlapping long instruments,
scaling, partial exits, contract multipliers and captured fees.
`stress_execution_event_costs` replays that sequence through one cash pool
under additional fee/slippage scenarios. It rejects duplicates, future or
delayed quote evidence, executable-side mismatches, oversells, multiplier
changes and insufficient cash. If any inventory remains open, the report
returns `OPEN_POSITIONS_UNMARKED` and withholds P&L, return and drawdown rather
than inventing a mark. Closed-book drawdown is computed only at verified flat
inventory checkpoints.

`audit_legacy_forward_qa` verifies the existing version-1 private forward-QA
document without importing it into a new fill ledger. It recomputes every
virtual debit, credit, captured fee, realized result and final cash balance,
requires every event to remain explicitly simulated, and rejects future quote
timestamps, oversells, mismatched positions or altered totals. A closed ledger
can report verified arithmetic, but its missing provider name and independent
aligned buy-and-hold/risk-matched marks remain blockers; the audit therefore
sets `alpha_claim_allowed=false` and never labels those events broker fills.

`benchmark_coverage_report` is the next review-only gate. It accepts a fixed
closed execution list and independently sourced benchmark bid/ask marks only
when provider identity, exact period boundaries, quote/availability timestamps,
freshness, costs and exposure all match. Missing providers or marks, delayed or
future quotes, lookahead availability, altered periods, fabricated verification,
and unmatched costs/exposure block the entire comparison. A fully covered report
may show matched-period arithmetic, but still keeps
`alpha_claim_allowed=false`; it cannot establish statistical edge, deployment
readiness or future profit.

The checked-in
`fixtures/prospective_benchmark_observation.synthetic.json` file is a fictional
external-contract example for future capture tooling. Its provider and source
values are deliberately prefixed `SYNTHETIC_` / `synthetic://`, and its test
asserts those labels before exercising the gate. It is not a real quote, fill,
benchmark result, profit observation or permission to submit an order.

## Important boundaries and roadmap

1. No broker API keys in this public GitHub repository or test logs. Future
   sandbox adapters must use separate secret storage, verified account identity
   and an explicit paper-mode credential allowlist. Never fall back to live.
2. Tradier sandbox data is 15 minutes delayed; those quotes fail this engine's
   immediate-entry freshness policy by design. Paper *order API* testing can be
   done separately from time-sensitive market-signal evaluation.
3. Authenticated IEX quotes are read-only and single-venue, not a whole-market
   consolidated quote. Until actual authorized credentials and data are verified,
   no current feed is connected to this signal handoff.
4. Historical/live quote feeds, actual event-driven monitoring, option contract
   metadata (especially adjusted multipliers), corporate actions, exchange
   calendars, fills/partial fills, real fee schedules, slippage and assignment
   risk are **not** implemented. Never infer deployability from passing tests.
5. Historical holdout evaluation is available in `../algo-trading/evaluate.py`.
   Next are sourced data validation, multi-session comparisons, proper open
   position exits, realistic option/crypto contracts, independent statistical
   evidence, and approved multi-week paper-forward evaluation before any live
   deployment discussion.
