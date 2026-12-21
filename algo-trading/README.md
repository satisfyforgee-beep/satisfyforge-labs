# SatisfyForge zero-subscription trading lab (paper-only)

**Current status: v0.1 tested research prototype, no connected broker, no persistent
runner, no live-money trading, no profit claim.** This project is not investment advice.
A guarded paper-broker adapter is implemented but has NOT been authenticated or used
to submit even simulated broker orders.

This implementation is original standard-library Python: its inspiration is
the published architectural patterns of event-driven trading frameworks, not
copied proprietary StockHero/Trade Ideas/Option Alpha AI code.

## Why this broker/data stack?
- **Alpaca** supports free paper brokerage accounts and free IEX equity data
  with partial venue coverage, plus documented paper-order and bracket-order
  APIs for a later stage. Documentation: https://docs.alpaca.markets/
- IEX is NOT a consolidated exchange-wide market tape. Do not infer all trades,
  full order-flow, or robust strategy alpha from it.
- This version uses an offline simulator with Alpaca *read-only* historical/latest
  feeds when owner-owned paper credentials are supplied locally.
- An **optional, separately gated** Alpaca paper-broker adapter constructs long-stock
  bracket orders with take-profit/stop-loss instructions. It is not live and not activated.
- No subscription, remote hosted worker, persistent daemon, broker login or
  live-money permission is created by this branch.

## Run with no dependencies, no credentials, no network

```bash
cd algo-trading
python3 -m unittest discover -s tests -v
python3 cli.py --demo --starting-cash 39.41 --output /tmp/sf-paper-demo.json
python3 cli.py --replay your_minute_bars.csv --starting-cash 1000
python3 evaluate.py --demo
python3 evaluate.py --csv your_minute_bars.csv --train-fraction 0.70
```

CSV header: `symbol,time,open,high,low,close,volume`. Time must include timezone.

`evaluate.py` splits one symbol's strictly ordered, nonduplicate OHLCV bars
chronologically, restarts the simulated account on the holdout, and reports
returns, trades, worst observed mark-to-market drawdown and price-only
buy-and-hold changes. Parameters are fixed, **not optimized**, and the sample
demo is entirely synthetic. Real research needs many separate periods,
regimes and known transaction costs before a strategy is considered promising.

The evaluation library can also bind supplied bars to an offline, fully
paginated Alpaca stock-bar capture observed by an explicit research cutoff
after the final captured bar.  The capture must state the IEX feed, adjustment
mode and symbol-mapping `asof` date, and its exact normalized OHLCV content must
match the evaluated bars.  This is an audit control only: it performs no HTTP
request and is not fill, order or alpha evidence.

Captured stock trades can also be checked with the bounded offline
`classify_stock_trade_bar_updates` negative control. It preserves Alpaca's
documented distinction between minute and daily aggregation for prior-reference
and derivatively priced trades, applies the strictest rule when conditions are
combined, and identifies odd lots as volume-only. Unknown conditions or
condition/tape conflicts fail closed. Even a price-eligible aggregation result
is explicitly not executable quote, fill, order, or alpha evidence.

Historical crypto quotes can be bound to a fully captured, offline
`replay_crypto_quotes_as_of` audit. It requires explicit Alpaca location,
requested symbols, interval and entitlement provenance, exhausts the captured
page-token chain, enforces the documented `us-1` coverage start, and rejects
missing-symbol coverage, crossed/duplicate quotes and future leakage. A quote
capture remains research data only and can never be promoted to fill evidence.

## Optional official paper data (read-only)
1. Create an Alpaca **paper account** at https://app.alpaca.markets/paper/dashboard .
2. Put API credentials in LOCAL environment variables, never in Git or chat:
   `ALPACA_PAPER_KEY`, `ALPACA_PAPER_SECRET`.
3. Query a current IEX minute without trading:
   `python3 cli.py --iex-latest SOFI AAL F`
   The testable, read-only `zerocost_bot.alpaca.latest_equity_quotes` helper
   retains provider/feed, bid and ask, sizes, exchange codes, provider event
   time, and local response-availability time. Missing provenance, requested
   symbols, or unexpected response symbols fail closed instead of silently
   producing a partial scan.
   `prospective_quote_observation` additionally requires a fresh quote,
   explicit fee/slippage assumptions, a maximum quoted-spread threshold, a
   minimum displayed bid/ask notional threshold, and verified NYSE open/close
   evidence. Wide or thin quotes fail closed before benchmark capture.
   A caller-supplied `REGULAR` label cannot make a weekend, holiday, or
   post-early-close observation eligible. It records zero fills, never
   authorizes broker submission, and is neither a full-market scan nor alpha.
4. Test historical IEX minute bars (availability depends on account/feed):
   `python3 cli.py --alpaca-history SOFI --from-utc 2026-10-19T13:30:00Z --to-utc 2026-10-19T20:00:00Z --starting-cash 1000`

## Tradier sandbox + Alpaca paper connection preflight

The zero-dependency `data_preflight.py` **never submits orders**. It prints
only status categories, never tokens, names, account numbers or balances:

```bash
python3 algo-trading/data_preflight.py
python3 algo-trading/data_preflight.py --keychain
python3 algo-trading/data_preflight.py --keychain --network
```

capture_alpaca_inventory reuses the same no-redirect, paper-host-only
preflight transport to collect the four timestamped GET envelopes required by
the trading-lab account read fence: account, positions, open orders, then
account again. It accepts only the exact paper host and complete open-order
query, keeps credentials out of the returned capture, and has no POST, logging,
or persistence path. The raw response may still contain private account fields;
pass it directly to normalize_alpaca_inventory_capture and never print it.

- The default performs **no network calls or Keychain reads** and checks only
  for existing `TRADIER_SANDBOX_TOKEN`, `ALPACA_PAPER_KEY`, and
  `ALPACA_PAPER_SECRET` environment variables.
- `--keychain` optionally checks **only three named macOS Keychain items**;
  Keychain may ask the logged-in owner for permission. Environment variables
  take precedence. There is no filesystem search for other passwords.
- `--network` opts into fixed authenticated **GET-only** URLs:
  `https://sandbox.tradier.com/v1/user/profile` and
  `https://paper-api.alpaca.markets/v2/account`. If Alpaca paper identity
  succeeds, it requests only a SOFI top-of-book IEX quote from
  `https://data.alpaca.markets/v2/stocks/quotes/latest`. Redirects and all
  non-allowlisted endpoints are blocked. Network/permission failures produce
  sanitized statuses, not exception details or private data.
- Tradier sandbox prices are delayed 15 minutes, so they are unsuitable for
  deciding immediate entries. Alpaca Basic IEX is single-exchange data,
  **not** consolidated market coverage. An API handshake is not proof of a
  profitable or broker-ready strategy.

### One-time secure setup on the owner's Mac

Only the account owner should retrieve their sandbox token from
https://web.tradier.com/user/api and their **paper-only** Alpaca keys from
https://app.alpaca.markets/paper/dashboard . Never paste them into GitHub,
chat, shell arguments, or scripts. From macOS Terminal, these commands ask
for each secret interactively; the secret is not part of shell history:

```bash
security add-generic-password -U -a satisfyforge -s com.satisfyforge.tradier.sandbox -w
security add-generic-password -U -a satisfyforge -s com.satisfyforge.alpaca.paper.key -w
security add-generic-password -U -a satisfyforge -s com.satisfyforge.alpaca.paper.secret -w
```

Mac `security` explicitly documents that `-w` **as the last argument** prompts
for the password. Only enter a sandbox or paper key into its corresponding
item; never use live brokerage credentials. A provider login and possible
Keychain access confirmation are owner actions. There is no paid requirement
and no persistent watcher is installed.

## Optional paper-broker integration (NOT activated)
- **Read-only preflight:** `python3 paper_executor.py --symbol SOFI` once a paper
  account's credentials are locally configured. It fetches IEX minute bars and
  checks account/position/market status when a signal appears.
- **Paper-only order mode** is dual-gated: the explicit `--paper-submit` flag AND
  `SF_PAPER_ORDER_ENABLE=PAPER_ONLY_APPROVED`; do not enable either before user
  specifically approves connecting the paper account and testing paper orders.
  The adapter has the hardcoded host `https://paper-api.alpaca.markets`.
- No live broker endpoint, short selling, options trading, persistent launcher,
  schedule, or background polling is supplied. Dry-run is the default.
- No account has been connected and no Alpaca paper orders have been placed.

## What v0.1 does
- Ingest timestamped OHLCV bars.
- Find a volume-backed breakout using only completed bars.
- Simulate a **next-bar entry**, fee/slippage estimates, allocation cap, stop
  losses, take profit, session liquidation, cooldown and max round trips/day.
- Reject out-of-order duplicate bars.
- Log every simulated entry/exit with timestamp and realized P/L.
- Show win rate AND net return, not misleading hit rate by itself.

## Strict limits
- **No option contracts**, no short sales, no fractional shares, no leverage.
- The connected `../trading-lab/pipeline.py` has its own cash-only SQLite
  simulator and only supports equity breakouts; it does **not** call this
  directory's unarmed paper broker adapter.
- **No orders have been submitted**; the broker adapter is prepared for optional
  Alpaca paper-order tests but not enabled. Local demo/replay never sends orders.
- Synthetic demo data is a wiring demonstration, **not a backtest result**.
- OHLC stop/target collision assumes worst-case stop first. Market gaps and
  slippage can exceed modeled assumptions, and real bracket orders aren't
  guaranteed.
- Backtesting a strategy on data used to choose it overfits. The fixed-settings
  chronological holdout is an initial check, **not** a statistically sufficient
  walk-forward study, real spread execution or a paper-forward test.
- No guarantee of 90% wins, profits, or instant fills.
- At $39.41, the default 20% allocation is insufficient to buy a single
  ~$14 SOFI share, deliberately preventing unsuitable oversized entries.
  Do not increase size just to force a trade.

## Planned gates (all remain disabled)
1. Broker-authorized Alpaca paper account connection; separate paper-only keys.
2. Streaming completed IEX bars, staleness/market-hours gates, reconnection and
   deduplicated orders.
3. Simulated paper-broker parity, rejected orders, manual shutdown, hard daily
   loss cap, max order value and kill switch; no unattended run before tests.
4. Walk-forward performance and days/weeks of paper-forward verification;
   compare with a buy-and-hold baseline.
5. Only then evaluate **specific approval** for a real-broker integration,
   funding and live trading, including exchange/regulatory account limits.

Never place brokerage secrets or account numbers in the public GitHub repo.
