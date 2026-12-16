"""Offline research controls. No broker calls, orders, or scheduler.

Use the existing paper engine as the sole fill writer. These functions return
research evidence only; never interpret a suggested size as authorization.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from datetime import datetime, timezone
from math import isfinite, sqrt
from statistics import stdev


def dec(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a number")
    d = Decimal(str(value))
    if not d.is_finite():
        raise ValueError("Nonfinite number")
    return d


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timezone required")
    return value.astimezone(timezone.utc)


def size_long(*, equity, cash, exposure, symbol_exposure, reserved_cash,
              price, stop_distance, quantity_step, fee_bps=10, slip_bps=5,
              daily_loss=0, weekly_loss=0, drawdown=0, inventory_verified=False):
    """Advisory cap in units; existing order engine must independently recheck.
    Exposure includes pending buys; reserved_cash is unavailable for new orders.
    stop_distance is a modeled price distance, not a guaranteed loss.
    """
    result = {"quantity": "0", "broker_submit_allowed": False, "paper_only": True}
    if inventory_verified is not True:
        return dict(result, reason="UNVERIFIED_INVENTORY")
    try:
        e,c,x,s,r,p,d,q,f,b,dl,wl,dd = map(dec,(equity,cash,exposure,symbol_exposure,
            reserved_cash,price,stop_distance,quantity_step,fee_bps,slip_bps,
            daily_loss,weekly_loss,drawdown))
        if min(e,p,d,q)<=0 or min(c,x,s,r,f,b,dl,wl,dd)<0 or s>x or r>c or c>e or c-r+x>e or d>=p or max(f,b)>1000:
            raise ValueError("Invalid cash-only inventory")
        if dl>=e*Decimal(".01") or wl>=e*Decimal(".03") or dd>=Decimal(".05"):
            return dict(result, reason="LOSS_REVIEW")
        # Budget entry costs and adverse exit costs; gap losses can exceed it.
        buy=p*(1+b/10000)*(1+f/10000)
        sell=(p-d)*(1-b/10000)*(1-f/10000)
        unit_risk=buy-sell
        budget=min(c-r, e*Decimal(".50")-s, e*Decimal(".80")-x)
        qty=min(budget/buy,e*Decimal(".005")/unit_risk)
        qty=max(Decimal(0),(qty/q).to_integral_value(rounding=ROUND_FLOOR)*q)
        return dict(result,quantity=str(qty),reason="RESEARCH_SIZE" if qty else "INSUFFICIENT_BUDGET",
                    modeled_risk=str(qty*unit_risk),modeled_debit=str(qty*buy))
    except (ValueError,ArithmeticError,TypeError):
        return dict(result,reason="INVALID_INPUT")


def rank_markets(captures, *, cutoff, max_age_seconds=172800):
    """Rank completed, caller-verified daily bars by volatility-scaled momentum.
    Not a return forecast. No cross-market cash allocation or order submission.
    Each capture includes source, verified=True, and chronological bars with
    close_at, available_at, open/high/low/close; no silent forward fill.
    """
    now=utc(cutoff)
    if not isfinite(max_age_seconds) or max_age_seconds<=0:
        raise ValueError("Invalid freshness limit")
    accepted=[]; rejected=[]; seen=set()
    for item in captures:
        symbol=item.get("symbol")
        if not isinstance(symbol,str) or not symbol or symbol in seen:
            raise ValueError("Missing or duplicate market")
        seen.add(symbol)
        try:
            if item.get("verified") is not True or not item.get("source"):
                raise ValueError("UNVERIFIED_SOURCE")
            bars=item["bars"]
            if len(bars)<101:
                raise ValueError("INSUFFICIENT_HISTORY")
            times=[]; prices=[]; prev_available=None
            for bar in bars:
                t=utc(bar["close_at"]); a=utc(bar["available_at"])
                o,h,l,c=map(float,(bar["open"],bar["high"],bar["low"],bar["close"]))
                if not all(isfinite(v) and v>0 for v in (o,h,l,c)) or l>min(o,c) or h<max(o,c) or h<l:
                    raise ValueError("BAD_OHLC")
                if t>a or a>now or (times and t<=times[-1]) or (prev_available and a<prev_available):
                    raise ValueError("FUTURE_OR_UNORDERED_DATA")
                times.append(t); prices.append(c); prev_available=a
            if (now-times[-1]).total_seconds()>max_age_seconds:
                raise ValueError("STALE_DATA")
            recent=prices[-21:]
            returns=[b/a-1 for a,b in zip(recent,recent[1:])]
            vol=stdev(returns)
            mom=prices[-1]/prices[-21]-1
            trend=prices[-1]>sum(prices[-100:])/100
            if vol<=0 or mom<=0 or not trend:
                raise ValueError("NO_QUALIFIED_TREND")
            accepted.append({"symbol":symbol,"score":mom/(vol*sqrt(20)),
                             "momentum_20":mom,"daily_volatility":vol,
                             "source":item["source"],"asof":times[-1].isoformat()})
        except (ValueError,ArithmeticError,TypeError,KeyError,OverflowError) as exc:
            rejected.append({"symbol":symbol,"reason":str(exc)})
    accepted.sort(key=lambda row:(-row["score"],row["symbol"]))
    return {"ranked":accepted,"rejected":rejected,"broker_submit_allowed":False,
            "paper_only":True}


def compare_equity(observations, *, allocation="0.5", annual_cash_rate="0"):
    """Independent valuation report on aligned, chronological observations.
    Each row has time, equity, hold_equity. Cash and a fixed ex-ante allocated
    hold benchmark start at the same capital. Allocation matching is NOT
    realized volatility matching. Hold series must already include its costs.
    """
    w=dec(allocation); rate=dec(annual_cash_rate)
    if not 0<=w<=1 or rate!=0:
        raise ValueError("Allocation must be 0..1; cash benchmark is zero interest")
    if len(observations)<2:
        raise ValueError("Need at least two aligned valuations")
    e=[]; h=[]; times=[]
    for row in observations:
        t=utc(row["time"]); v=dec(row["equity"]); b=dec(row["hold_equity"])
        if min(v,b)<=0 or (times and t<=times[-1]):
            raise ValueError("Invalid or duplicate valuation")
        times.append(t); e.append(v); h.append(b)
    if e[0]!=h[0]:
        raise ValueError("Benchmark starting equity mismatch")
    base=e[0]
    def stats(values):
        peak=values[0]; dd=Decimal(0)
        for v in values:
            peak=max(peak,v); dd=max(dd,1-v/peak)
        return {"final":str(values[-1]),"return":str(values[-1]/base-1),"drawdown":str(dd)}
    fixed=[base*(1-w)+w*v for v in h]
    return {"strategy":stats(e),"cash":stats([base]*len(e)),
            "buy_hold":stats(h),"allocation_matched_hold":stats(fixed),
            "allocation":str(w),"start":times[0].isoformat(),"end":times[-1].isoformat(),
            "paper_only":True,"benchmark_note":"Ex-ante allocation match, not volatility matched"}


def journal_sourced_round_trips(engine):
    """Export only complete, sequential paper round trips with quote evidence.

    The paper engine remains the sole fill writer.  Rejected and unfilled
    attempts are ignored, but any malformed filled row, overlapping inventory,
    unsupported contract multiplier, or unmatched exit blocks the entire
    export.  A final open position is reported and excluded rather than
    fabricated into a close.
    """
    rows = engine.orders()
    seen = set()
    completed = []
    open_entry = None
    blockers = []

    def block(reason, row=None):
        blockers.append({
            "reason": reason,
            "client_id": row.get("client_id") if isinstance(row, dict) else None,
        })

    for row in rows:
        if not isinstance(row, dict):
            block("NON_MAPPING_JOURNAL_ROW")
            break
        client_id = row.get("client_id")
        if not isinstance(client_id, str) or not client_id or client_id in seen:
            block("MISSING_OR_DUPLICATE_CLIENT_ID", row)
            break
        seen.add(client_id)
        if row.get("status") != "FILLED":
            continue
        try:
            symbol = row["symbol"]
            asset = row["asset"]
            side = row["side"]
            quantity = dec(row["quantity"])
            multiplier = dec(row["multiplier"])
            timestamp = utc(row["timestamp"])
            quote_asof = utc(row["quote_asof"])
            bid = dec(row["quote_bid"])
            ask = dec(row["quote_ask"])
            fill = dec(row["fill_price"])
            fee = dec(row["fee"])
            source = row["quote_source"]
        except (ArithmeticError, KeyError, TypeError, ValueError):
            block("INCOMPLETE_FILLED_ORDER_EVIDENCE", row)
            break
        if not isinstance(symbol, str) or not symbol or asset not in {
                "equity", "crypto"} or side not in {"buy", "sell"}:
            block("UNSUPPORTED_FILLED_ORDER", row)
            break
        if quantity <= 0 or multiplier != 1 or fee != 0:
            block("UNSUPPORTED_MULTIPLIER_OR_FEE", row)
            break
        if bid <= 0 or ask <= 0 or bid > ask or quote_asof > timestamp \
                or row.get("quote_delayed") not in (0, False) \
                or not isinstance(source, str) or not source:
            block("INVALID_EXECUTABLE_QUOTE_EVIDENCE", row)
            break
        expected_fill = ask if side == "buy" else bid
        if fill != expected_fill:
            block("FILL_NOT_ON_EXECUTABLE_QUOTE_SIDE", row)
            break

        evidence = {
            "client_id": client_id,
            "symbol": symbol,
            "asset": asset,
            "timestamp": timestamp,
            "quantity": quantity,
            "bid": bid,
            "ask": ask,
            "source": source,
        }
        if side == "buy":
            if open_entry is not None:
                block("OVERLAPPING_OR_SCALED_INVENTORY", row)
                break
            open_entry = evidence
            continue
        if open_entry is None:
            block("UNMATCHED_EXIT", row)
            break
        if (symbol, asset, quantity) != (
                open_entry["symbol"], open_entry["asset"], open_entry["quantity"]):
            block("EXIT_DOES_NOT_CLOSE_EXACT_ENTRY", row)
            break
        if timestamp <= open_entry["timestamp"]:
            block("NON_CHRONOLOGICAL_ROUND_TRIP", row)
            break
        completed.append({
            "trade_id": f'{open_entry["client_id"]}|{client_id}',
            "symbol": symbol,
            "opened_at": open_entry["timestamp"].isoformat(),
            "closed_at": timestamp.isoformat(),
            "quantity": str(quantity),
            "entry_bid": str(open_entry["bid"]),
            "entry_ask": str(open_entry["ask"]),
            "exit_bid": str(bid),
            "exit_ask": str(ask),
            "source": (
                f'entry:{open_entry["source"]};exit:{source}'
            ),
        })
        open_entry = None

    if blockers:
        status = "BLOCKED_UNSAFE_JOURNAL"
        completed = []
    elif completed:
        status = (
            "READY_WITH_OPEN_POSITION_EXCLUDED"
            if open_entry is not None else "READY"
        )
    else:
        status = "NO_COMPLETE_SOURCED_ROUND_TRIPS"
    return {
        "paper_only": True,
        "broker_submit_allowed": False,
        "status": status,
        "round_trip_count": len(completed),
        "round_trips": completed,
        "open_position_excluded": open_entry is not None,
        "blockers": blockers,
        "warning": (
            "Only exact sequential equity/crypto paper closes are exported; "
            "options, fees, scaling, overlap, partial exits, missing multipliers, "
            "and malformed evidence fail closed."
        ),
    }


def journal_sourced_execution_events(engine):
    """Export verified filled events for multi-position cash replay.

    Unlike the strict sequential round-trip bridge, this preserves chronological
    scaling, overlapping symbols, partial exits, contract multipliers and
    captured fees.  It never invents a closing mark: open inventory is reported
    explicitly and prevents complete performance attribution.
    """
    rows = engine.orders()
    events = []
    blockers = []
    seen = set()
    positions = {}
    multipliers = {}
    previous_key = None

    def block(reason, row=None):
        blockers.append({
            "reason": reason,
            "client_id": row.get("client_id") if isinstance(row, dict) else None,
        })

    for row in rows:
        if not isinstance(row, dict):
            block("NON_MAPPING_JOURNAL_ROW")
            break
        event_id = row.get("client_id")
        if not isinstance(event_id, str) or not event_id or event_id in seen:
            block("MISSING_OR_DUPLICATE_CLIENT_ID", row)
            break
        seen.add(event_id)
        if row.get("status") != "FILLED":
            continue
        try:
            symbol = row["symbol"]
            asset = row["asset"]
            side = row["side"]
            executed_at = utc(row["timestamp"])
            quote_asof = utc(row["quote_asof"])
            quantity = dec(row["quantity"])
            multiplier = dec(row["multiplier"])
            bid = dec(row["quote_bid"])
            ask = dec(row["quote_ask"])
            fill = dec(row["fill_price"])
            captured_fee = dec(row["fee"])
            source = row["quote_source"]
        except (ArithmeticError, KeyError, TypeError, ValueError):
            block("INCOMPLETE_FILLED_ORDER_EVIDENCE", row)
            break
        order_key = (executed_at, event_id)
        if previous_key is not None and order_key <= previous_key:
            block("NON_CHRONOLOGICAL_EVENT_ORDER", row)
            break
        previous_key = order_key
        if not isinstance(symbol, str) or not symbol or asset not in {
                "equity", "crypto", "option"} or side not in {"buy", "sell"}:
            block("UNSUPPORTED_FILLED_ORDER", row)
            break
        if quantity <= 0 or multiplier <= 0 or captured_fee < 0:
            block("INVALID_QUANTITY_MULTIPLIER_OR_FEE", row)
            break
        if bid <= 0 or ask <= 0 or bid > ask or quote_asof > executed_at \
                or row.get("quote_delayed") not in (0, False) \
                or not isinstance(source, str) or not source:
            block("INVALID_EXECUTABLE_QUOTE_EVIDENCE", row)
            break
        if fill != (ask if side == "buy" else bid):
            block("FILL_NOT_ON_EXECUTABLE_QUOTE_SIDE", row)
            break

        instrument = (symbol, asset)
        if instrument in multipliers and multipliers[instrument] != multiplier:
            block("INSTRUMENT_MULTIPLIER_CHANGED", row)
            break
        multipliers[instrument] = multiplier
        held = positions.get(instrument, Decimal(0))
        if side == "sell" and quantity > held:
            block("EXIT_EXCEEDS_VERIFIED_LONG_INVENTORY", row)
            break
        positions[instrument] = (
            held + quantity if side == "buy" else held - quantity
        )
        if positions[instrument] == 0:
            del positions[instrument]
        events.append({
            "event_id": event_id,
            "symbol": symbol,
            "asset": asset,
            "side": side,
            "executed_at": executed_at.isoformat(),
            "quantity": str(quantity),
            "multiplier": str(multiplier),
            "bid": str(bid),
            "ask": str(ask),
            "fill": str(fill),
            "captured_fee": str(captured_fee),
            "source": source,
        })

    if blockers:
        status = "BLOCKED_UNSAFE_JOURNAL"
        events = []
        positions = {}
    elif not events:
        status = "NO_SOURCED_EXECUTION_EVENTS"
    elif positions:
        status = "READY_OPEN_POSITIONS_UNMARKED"
    else:
        status = "READY_CLOSED_BOOK"
    open_positions = [
        {
            "symbol": symbol,
            "asset": asset,
            "quantity": str(quantity),
            "multiplier": str(multipliers[(symbol, asset)]),
        }
        for (symbol, asset), quantity in sorted(positions.items())
    ]
    return {
        "paper_only": True,
        "broker_submit_allowed": False,
        "status": status,
        "event_count": len(events),
        "events": events,
        "open_positions": open_positions,
        "blockers": blockers,
        "warning": (
            "Sourced fills only. Open positions remain unmarked; no return or "
            "profit may be inferred until the fixed event sequence closes them."
        ),
    }


def stress_execution_event_costs(events, scenarios, *, initial_cash):
    """Replay a fixed sourced event sequence through one cash-only portfolio.

    Supports overlapping long instruments, scaling and partial exits without
    rerunning signals. Captured fixed fees are preserved; each scenario adds
    caller-declared notional fees and symmetric adverse slippage. Performance
    is reported only when all inventory is closed.
    """
    starting_cash = dec(initial_cash)
    if starting_cash <= 0 or not isinstance(events, (list, tuple)) \
            or not events or not isinstance(scenarios, (list, tuple)) \
            or not scenarios:
        raise ValueError("Events, scenarios, and positive cash are required")

    required = {
        "event_id", "symbol", "asset", "side", "executed_at", "quantity",
        "multiplier", "bid", "ask", "fill", "captured_fee", "source",
    }
    parsed_events = []
    seen_events = set()
    previous_key = None
    for row in events:
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("Exact sourced execution-event fields are required")
        event_id, symbol, asset = row["event_id"], row["symbol"], row["asset"]
        side, source = row["side"], row["source"]
        if not all(isinstance(value, str) and value for value in (
                event_id, symbol, asset, side, source)) \
                or event_id in seen_events or asset not in {
                    "equity", "crypto", "option"} \
                or side not in {"buy", "sell"}:
            raise ValueError("Invalid execution-event identity")
        executed_at = utc(row["executed_at"])
        key = (executed_at, event_id)
        if previous_key is not None and key <= previous_key:
            raise ValueError("Execution events must be strictly ordered")
        previous_key = key
        quantity, multiplier, bid, ask, fill, captured_fee = map(
            dec, (
                row["quantity"], row["multiplier"], row["bid"], row["ask"],
                row["fill"], row["captured_fee"],
            ),
        )
        if quantity <= 0 or multiplier <= 0 or captured_fee < 0 \
                or min(bid, ask, fill) <= 0 or bid > ask \
                or fill != (ask if side == "buy" else bid):
            raise ValueError("Invalid executable execution-event evidence")
        seen_events.add(event_id)
        parsed_events.append({
            "event_id": event_id,
            "instrument": (symbol, asset),
            "side": side,
            "quantity": quantity,
            "multiplier": multiplier,
            "fill": fill,
            "captured_fee": captured_fee,
        })

    parsed_scenarios = []
    seen_scenarios = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict) or set(scenario) != {
                "name", "fee_bps", "slippage_bps"}:
            raise ValueError("Exact cost scenario fields are required")
        name = scenario["name"]
        fee_bps = dec(scenario["fee_bps"])
        slippage_bps = dec(scenario["slippage_bps"])
        if not isinstance(name, str) or not name or name in seen_scenarios \
                or min(fee_bps, slippage_bps) < 0 \
                or max(fee_bps, slippage_bps) > 1000:
            raise ValueError("Invalid or duplicate cost scenario")
        seen_scenarios.add(name)
        parsed_scenarios.append((name, fee_bps, slippage_bps))

    results = []
    for name, fee_bps, slippage_bps in parsed_scenarios:
        cash = starting_cash
        positions = {}
        multipliers = {}
        flat_peak = starting_cash
        maximum_flat_drawdown = Decimal(0)
        raw_cash_flow = Decimal(0)
        captured_fees = Decimal(0)
        added_execution_cost = Decimal(0)
        processed = 0
        status = "COMPLETE"
        fee_fraction = fee_bps / Decimal(10000)
        slip_fraction = slippage_bps / Decimal(10000)

        for event in parsed_events:
            instrument = event["instrument"]
            multiplier = event["multiplier"]
            if instrument in multipliers and multipliers[instrument] != multiplier:
                status = "MULTIPLIER_MISMATCH"
                break
            multipliers[instrument] = multiplier
            held = positions.get(instrument, Decimal(0))
            quantity = event["quantity"]
            if event["side"] == "sell" and quantity > held:
                status = "INVENTORY_MISMATCH"
                break
            raw_notional = event["fill"] * quantity * multiplier
            if event["side"] == "buy":
                adjusted_notional = raw_notional * (Decimal(1) + slip_fraction)
                scenario_fee = adjusted_notional * fee_fraction
                debit = adjusted_notional + event["captured_fee"] + scenario_fee
                if debit > cash:
                    status = "INSUFFICIENT_CASH"
                    break
                cash -= debit
                positions[instrument] = held + quantity
                raw_cash_flow -= raw_notional
                added_execution_cost += adjusted_notional - raw_notional + scenario_fee
            else:
                adjusted_notional = raw_notional * (Decimal(1) - slip_fraction)
                scenario_fee = adjusted_notional * fee_fraction
                cash += adjusted_notional - event["captured_fee"] - scenario_fee
                remaining = held - quantity
                if remaining:
                    positions[instrument] = remaining
                else:
                    positions.pop(instrument, None)
                raw_cash_flow += raw_notional
                added_execution_cost += raw_notional - adjusted_notional + scenario_fee
            captured_fees += event["captured_fee"]
            processed += 1
            if not positions:
                flat_peak = max(flat_peak, cash)
                maximum_flat_drawdown = max(
                    maximum_flat_drawdown,
                    Decimal(1) - cash / flat_peak,
                )

        if status == "COMPLETE" and positions:
            status = "OPEN_POSITIONS_UNMARKED"
        result = {
            "name": name,
            "status": status,
            "requested_event_count": len(parsed_events),
            "processed_event_count": processed,
            "open_position_count": len(positions),
            "fee_bps": str(fee_bps),
            "slippage_bps": str(slippage_bps),
            "broker_submit_allowed": False,
        }
        if status == "OPEN_POSITIONS_UNMARKED":
            result.update({
                "remaining_cash": str(cash),
                "captured_fees": str(captured_fees),
                "added_execution_cost": str(added_execution_cost),
            })
        elif status == "COMPLETE":
            net_pnl = cash - starting_cash
            result.update({
                "final_cash": str(cash),
                "gross_pnl_before_costs": str(raw_cash_flow),
                "captured_fees": str(captured_fees),
                "added_execution_cost": str(added_execution_cost),
                "net_pnl": str(net_pnl),
                "net_return": str(net_pnl / starting_cash),
                "max_flat_book_drawdown": str(maximum_flat_drawdown),
                "positive_after_costs": net_pnl > 0,
            })
        results.append(result)
    return {
        "paper_only": True,
        "broker_submit_allowed": False,
        "initial_cash": str(starting_cash),
        "event_count": len(parsed_events),
        "scenarios": results,
        "warning": (
            "Fixed sourced event replay only; open inventory is never marked. "
            "Excludes market impact, queue position, unmodeled latency and "
            "intratrade drawdown. Not a forecast or execution authority."
        ),
    }


def stress_execution_costs(round_trips, scenarios, *, initial_cash):
    """Stress fixed, sourced round trips with executable-side costs.

    Buys start from the captured ask and sells from the captured bid.  Each
    scenario adds symmetric adverse slippage and notional fees.  Trades must be
    sequential because this bounded evaluator models one cash pool and refuses
    to invent intratrade marks.  It does not rerun or tune strategy signals.
    """
    starting_cash = dec(initial_cash)
    if starting_cash <= 0 or not isinstance(round_trips, (list, tuple)) \
            or not round_trips or not isinstance(scenarios, (list, tuple)) \
            or not scenarios:
        raise ValueError("Trades, scenarios, and positive cash are required")

    trades = []
    seen_trades = set()
    previous_close = None
    required = {
        "trade_id", "symbol", "opened_at", "closed_at", "quantity",
        "entry_bid", "entry_ask", "exit_bid", "exit_ask", "source",
    }
    for row in round_trips:
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("Exact sourced round-trip fields are required")
        trade_id = row["trade_id"]
        symbol = row["symbol"]
        source = row["source"]
        if not isinstance(trade_id, str) or not trade_id \
                or trade_id in seen_trades or not isinstance(symbol, str) \
                or not symbol or not isinstance(source, str) or not source:
            raise ValueError("Trade identity, symbol, and source are required")
        opened = utc(row["opened_at"])
        closed = utc(row["closed_at"])
        quantity, entry_bid, entry_ask, exit_bid, exit_ask = map(
            dec, (
                row["quantity"], row["entry_bid"], row["entry_ask"],
                row["exit_bid"], row["exit_ask"],
            ),
        )
        if quantity <= 0 or min(entry_bid, entry_ask, exit_bid, exit_ask) <= 0 \
                or entry_bid > entry_ask or exit_bid > exit_ask \
                or opened >= closed or (
                    previous_close is not None and opened < previous_close):
            raise ValueError("Invalid or overlapping executable quote evidence")
        seen_trades.add(trade_id)
        previous_close = closed
        trades.append({
            "trade_id": trade_id,
            "symbol": symbol,
            "opened_at": opened,
            "closed_at": closed,
            "quantity": quantity,
            "entry_ask": entry_ask,
            "exit_bid": exit_bid,
            "source": source,
        })

    parsed_scenarios = []
    seen_scenarios = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict) or set(scenario) != {
                "name", "fee_bps", "slippage_bps"}:
            raise ValueError("Exact cost scenario fields are required")
        name = scenario["name"]
        fee = dec(scenario["fee_bps"])
        slippage = dec(scenario["slippage_bps"])
        if not isinstance(name, str) or not name or name in seen_scenarios \
                or min(fee, slippage) < 0 or max(fee, slippage) > 1000:
            raise ValueError("Invalid or duplicate cost scenario")
        seen_scenarios.add(name)
        parsed_scenarios.append((name, fee, slippage))

    results = []
    for name, fee_bps, slippage_bps in parsed_scenarios:
        cash = starting_cash
        peak = starting_cash
        maximum_drawdown = Decimal(0)
        gross_pnl = Decimal(0)
        execution_cost = Decimal(0)
        completed = 0
        status = "COMPLETE"
        for trade in trades:
            slip = slippage_bps / Decimal(10000)
            fee = fee_bps / Decimal(10000)
            quantity = trade["quantity"]
            raw_buy = trade["entry_ask"] * quantity
            raw_sell = trade["exit_bid"] * quantity
            buy_notional = raw_buy * (Decimal(1) + slip)
            sell_notional = raw_sell * (Decimal(1) - slip)
            buy_fee = buy_notional * fee
            sell_fee = sell_notional * fee
            debit = buy_notional + buy_fee
            credit = sell_notional - sell_fee
            if debit > cash:
                status = "INSUFFICIENT_CASH"
                break
            cash = cash - debit + credit
            gross_pnl += raw_sell - raw_buy
            execution_cost += (
                buy_notional - raw_buy + raw_sell - sell_notional
                + buy_fee + sell_fee
            )
            completed += 1
            peak = max(peak, cash)
            maximum_drawdown = max(
                maximum_drawdown,
                Decimal(1) - cash / peak,
            )
        result = {
            "name": name,
            "status": status,
            "requested_trade_count": len(trades),
            "completed_trade_count": completed,
            "fee_bps": str(fee_bps),
            "slippage_bps": str(slippage_bps),
            "broker_submit_allowed": False,
        }
        if status == "COMPLETE":
            net_pnl = cash - starting_cash
            result.update({
                "final_cash": str(cash),
                "gross_pnl_before_added_costs": str(gross_pnl),
                "added_execution_cost": str(execution_cost),
                "net_pnl": str(net_pnl),
                "net_return": str(net_pnl / starting_cash),
                "max_closed_trade_drawdown": str(maximum_drawdown),
                "positive_after_costs": net_pnl > 0,
            })
        results.append(result)
    return {
        "paper_only": True,
        "broker_submit_allowed": False,
        "initial_cash": str(starting_cash),
        "trade_count": len(trades),
        "scenarios": results,
        "warning": (
            "Fixed sourced round trips only; excludes market impact, queue "
            "position, latency gaps beyond supplied slippage, and intratrade "
            "drawdown. This is not a profit forecast or execution authority."
        ),
    }


def audit_legacy_forward_qa(document):
    """Verify the existing delayed-quote virtual ledger without inventing alpha.

    This adapter is deliberately narrow: it recognizes the version-1 private
    forward-QA document, recomputes every debit, credit, fee and realized P&L,
    and proves that the reported cash is arithmetically consistent. The legacy
    document has quote timestamps but no provider name or aligned benchmark
    marks, so those gaps remain explicit and prohibit any alpha claim.
    """
    blocked = {
        "paper_only": True,
        "broker_submit_allowed": False,
        "broker_paper_fill_count": 0,
        "status": "BLOCKED_UNSAFE_LEGACY_LEDGER",
    }

    def fail(reason):
        return dict(blocked, blocker=reason)

    if not isinstance(document, dict) or set(document) != {
            "version", "initial_cash", "cash", "entries", "positions", "events"}:
        return fail("INVALID_DOCUMENT_SCHEMA")
    if document.get("version") != 1 or type(document.get("entries")) is not int \
            or document["entries"] < 0 or not isinstance(document.get("positions"), dict) \
            or not isinstance(document.get("events"), list):
        return fail("INVALID_DOCUMENT_HEADER")
    try:
        initial_cash = dec(document["initial_cash"])
        reported_cash = dec(document["cash"])
    except (ArithmeticError, TypeError, ValueError):
        return fail("INVALID_CASH")
    if initial_cash <= 0 or reported_cash < 0 or not document["events"]:
        return fail("INVALID_CASH_OR_EMPTY_EVENTS")

    common = {
        "action", "symbol", "quantity", "virtual_price", "fee",
        "checked_at", "quote_at", "simulated_not_broker_fill",
    }
    buy_fields = common | {"virtual_debit", "policy"}
    sell_fields = common | {"realized_pnl", "reason"}
    cash = initial_cash
    inventory = {}
    buy_count = 0
    sell_count = 0
    total_fees = Decimal(0)
    realized_total = Decimal(0)
    previous_checked = None
    lags = []

    for event in document["events"]:
        if not isinstance(event, dict):
            return fail("NON_MAPPING_EVENT")
        action = event.get("action")
        expected = buy_fields if action == "BUY" else sell_fields if action == "SELL" else None
        if expected is None or set(event) != expected:
            return fail("INVALID_EVENT_SCHEMA")
        symbol = event.get("symbol")
        if not isinstance(symbol, str) or not symbol or any(
                char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-"
                for char in symbol):
            return fail("INVALID_SYMBOL")
        try:
            quantity = dec(event["quantity"])
            price = dec(event["virtual_price"])
            fee = dec(event["fee"])
            checked = utc(event["checked_at"])
            quoted = utc(event["quote_at"])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            return fail("INVALID_EVENT_VALUES")
        if quantity <= 0 or price <= 0 or fee < 0 \
                or event.get("simulated_not_broker_fill") is not True \
                or quoted > checked \
                or (previous_checked is not None and checked < previous_checked):
            return fail("INVALID_EVENT_ORDER_OR_PROVENANCE")
        previous_checked = checked
        lags.append(Decimal(str((checked - quoted).total_seconds())))
        held, basis = inventory.get(symbol, (Decimal(0), Decimal(0)))
        total_fees += fee

        if action == "BUY":
            try:
                debit = dec(event["virtual_debit"])
            except (ArithmeticError, TypeError, ValueError):
                return fail("INVALID_BUY_DEBIT")
            if debit != price * quantity + fee or debit > cash:
                return fail("BUY_CASH_MISMATCH")
            cash -= debit
            inventory[symbol] = (held + quantity, basis + debit)
            buy_count += 1
        else:
            if quantity > held:
                return fail("SELL_EXCEEDS_INVENTORY")
            try:
                reported_pnl = dec(event["realized_pnl"])
            except (ArithmeticError, TypeError, ValueError):
                return fail("INVALID_REALIZED_PNL")
            proceeds = price * quantity - fee
            released_basis = basis * quantity / held
            calculated_pnl = proceeds - released_basis
            if reported_pnl != calculated_pnl:
                return fail("REALIZED_PNL_MISMATCH")
            cash += proceeds
            realized_total += reported_pnl
            remaining = held - quantity
            if remaining:
                inventory[symbol] = (
                    remaining, basis - released_basis,
                )
            else:
                inventory.pop(symbol, None)
            sell_count += 1

    if buy_count != document["entries"]:
        return fail("ENTRY_COUNT_MISMATCH")
    if bool(inventory) != bool(document["positions"]):
        return fail("POSITION_STATE_MISMATCH")
    if cash != reported_cash:
        return fail("FINAL_CASH_MISMATCH")
    if inventory:
        return {
            "paper_only": True,
            "broker_submit_allowed": False,
            "broker_paper_fill_count": 0,
            "status": "OPEN_POSITIONS_UNMARKED",
            "simulated_fill_count": len(document["events"]),
            "open_position_count": len(inventory),
            "remaining_cash": str(cash),
            "total_captured_fees": str(total_fees),
            "alpha_claim_allowed": False,
            "warning": (
                "Legacy delayed-quote simulation remains open. No mark, P&L, "
                "return, drawdown or benchmark result is reported."
            ),
        }
    if realized_total != cash - initial_cash or buy_count != sell_count:
        return fail("CLOSED_BOOK_ACCOUNTING_MISMATCH")

    return {
        "paper_only": True,
        "broker_submit_allowed": False,
        "broker_paper_fill_count": 0,
        "status": "ACCOUNTING_VERIFIED_BENCHMARKS_MISSING",
        "simulated_fill_count": len(document["events"]),
        "closed_round_trip_count": sell_count,
        "initial_cash": str(initial_cash),
        "final_cash": str(cash),
        "net_simulated_pnl": str(realized_total),
        "net_simulated_return": str(realized_total / initial_cash),
        "total_captured_fees": str(total_fees),
        "quote_lag_seconds": {
            "minimum": str(min(lags)),
            "maximum": str(max(lags)),
        },
        "source_provenance": "PROVIDER_NAME_NOT_RECORDED_IN_LEGACY_LEDGER",
        "benchmarks": {
            "cash": {
                "status": "AVAILABLE",
                "final": str(initial_cash),
                "return": "0",
            },
            "buy_hold": {"status": "MISSING_INDEPENDENT_ALIGNED_MARKS"},
            "risk_matched_hold": {
                "status": "MISSING_INDEPENDENT_ALIGNED_MARKS",
            },
        },
        "alpha_claim_allowed": False,
        "warning": (
            "Arithmetic verification of delayed-quote virtual fills only. "
            "These are not broker-paper fills. Missing provider provenance and "
            "aligned benchmark marks prohibit any alpha or profit claim."
        ),
    }



def benchmark_coverage_report(executions, benchmark_marks, *,
                              max_quote_lag_seconds=60):
    """Audit whether fixed executions have independently aligned benchmarks.

    This is a coverage gate, not a strategy evaluator.  It accepts only closed,
    pre-existing paper execution periods and independent executable-side marks
    that were available by the same period boundaries.  Costs and exposure must
    match exactly.  Any gap blocks comparison and withholds returns rather than
    filling or backfilling evidence.
    """
    report = {
        "paper_only": True,
        "broker_submit_allowed": False,
        "benchmark_comparison_allowed": False,
        "alpha_claim_allowed": False,
        "status": "BLOCKED_BENCHMARK_COVERAGE",
        "execution_count": 0,
        "covered_period_count": 0,
        "blockers": [],
    }

    def block(reason, trade_id=None):
        item = {"reason": reason}
        if trade_id is not None:
            item["trade_id"] = trade_id
        if item not in report["blockers"]:
            report["blockers"].append(item)

    if isinstance(max_quote_lag_seconds, bool) or not isfinite(
            max_quote_lag_seconds) or max_quote_lag_seconds <= 0:
        block("INVALID_FRESHNESS_LIMIT")
        return report
    if not isinstance(executions, (list, tuple)) or not executions:
        block("NO_FIXED_EXECUTIONS")
        return report
    if not isinstance(benchmark_marks, (list, tuple)):
        block("INVALID_BENCHMARK_COLLECTION")
        return report

    execution_fields = {
        "trade_id", "symbol", "opened_at", "closed_at", "entry_quote_at",
        "exit_quote_at", "entry_provider", "exit_provider", "quantity",
        "entry_price", "exit_price", "fee_bps", "slippage_bps",
        "exposure_fraction", "cost_model_verified", "quote_delayed",
    }
    mark_fields = {
        "trade_id", "symbol", "opened_at", "closed_at", "start_mark_at",
        "end_mark_at", "start_available_at", "end_available_at", "start_ask",
        "end_bid", "fee_bps", "slippage_bps", "exposure_fraction",
        "provider", "source", "independently_verified", "quote_delayed",
        "cost_model_verified",
    }

    parsed = {}
    for row in executions:
        trade_id = row.get("trade_id") if isinstance(row, dict) else None
        if not isinstance(row, dict) or set(row) != execution_fields:
            block("INVALID_EXECUTION_SCHEMA", trade_id)
            continue
        if not isinstance(trade_id, str) or not trade_id:
            block("MISSING_EXECUTION_ID")
            continue
        if trade_id in parsed:
            block("DUPLICATE_EXECUTION_ID", trade_id)
            continue
        symbol = row["symbol"]
        providers = (row["entry_provider"], row["exit_provider"])
        if not isinstance(symbol, str) or not symbol:
            block("MISSING_EXECUTION_SYMBOL", trade_id)
            continue
        if not all(isinstance(value, str) and value for value in providers):
            block("MISSING_EXECUTION_PROVIDER_IDENTITY", trade_id)
        if row["quote_delayed"] not in (False, 0):
            block("DELAYED_EXECUTION_QUOTE", trade_id)
        if row["cost_model_verified"] is not True:
            block("UNVERIFIED_EXECUTION_COST_MODEL", trade_id)
        try:
            opened = utc(row["opened_at"])
            closed = utc(row["closed_at"])
            entry_quote = utc(row["entry_quote_at"])
            exit_quote = utc(row["exit_quote_at"])
            quantity, entry_price, exit_price, fee_bps, slippage_bps, exposure = map(
                dec, (
                    row["quantity"], row["entry_price"], row["exit_price"],
                    row["fee_bps"], row["slippage_bps"],
                    row["exposure_fraction"],
                ),
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            block("INVALID_EXECUTION_VALUES", trade_id)
            continue
        if opened >= closed:
            block("INVALID_EXECUTION_PERIOD", trade_id)
        if entry_quote > opened or exit_quote > closed:
            block("FUTURE_EXECUTION_QUOTE", trade_id)
        elif max(
                (opened - entry_quote).total_seconds(),
                (closed - exit_quote).total_seconds(),
        ) > max_quote_lag_seconds:
            block("STALE_OR_DELAYED_EXECUTION_QUOTE", trade_id)
        if quantity <= 0 or min(entry_price, exit_price) <= 0 \
                or min(fee_bps, slippage_bps) < 0 \
                or max(fee_bps, slippage_bps) > 1000 \
                or not Decimal(0) < exposure <= Decimal(1):
            block("INVALID_EXECUTION_ECONOMICS", trade_id)
        parsed[trade_id] = {
            "symbol": symbol,
            "opened": opened,
            "closed": closed,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "fee_bps": fee_bps,
            "slippage_bps": slippage_bps,
            "exposure": exposure,
        }

    report["execution_count"] = len(parsed)
    marks = {}
    for row in benchmark_marks:
        trade_id = row.get("trade_id") if isinstance(row, dict) else None
        if not isinstance(row, dict) or set(row) != mark_fields:
            block("INVALID_BENCHMARK_SCHEMA", trade_id)
            continue
        if not isinstance(trade_id, str) or not trade_id:
            block("MISSING_BENCHMARK_ID")
            continue
        if trade_id in marks:
            block("DUPLICATE_BENCHMARK_ID", trade_id)
            continue
        marks[trade_id] = row

    for extra_id in sorted(set(marks) - set(parsed)):
        block("BENCHMARK_WITHOUT_EXECUTION", extra_id)

    comparisons = []
    for trade_id, execution in parsed.items():
        row = marks.get(trade_id)
        if row is None:
            block("MISSING_ALIGNED_BENCHMARK", trade_id)
            continue
        if row["symbol"] != execution["symbol"]:
            block("BENCHMARK_SYMBOL_MISMATCH", trade_id)
            continue
        try:
            opened = utc(row["opened_at"])
            closed = utc(row["closed_at"])
            start_mark_at = utc(row["start_mark_at"])
            end_mark_at = utc(row["end_mark_at"])
            start_available = utc(row["start_available_at"])
            end_available = utc(row["end_available_at"])
            start_ask, end_bid, fee_bps, slippage_bps, exposure = map(
                dec, (
                    row["start_ask"], row["end_bid"], row["fee_bps"],
                    row["slippage_bps"], row["exposure_fraction"],
                ),
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            block("INVALID_BENCHMARK_VALUES", trade_id)
            continue
        if opened != execution["opened"] or closed != execution["closed"]:
            block("UNMATCHED_BENCHMARK_PERIOD", trade_id)
            continue
        if not isinstance(row["provider"], str) or not row["provider"] \
                or not isinstance(row["source"], str) or not row["source"]:
            block("MISSING_BENCHMARK_PROVENANCE", trade_id)
        if row["independently_verified"] is not True:
            block("UNVERIFIED_OR_FABRICATED_BENCHMARK", trade_id)
        if row["quote_delayed"] not in (False, 0):
            block("DELAYED_BENCHMARK_MARK", trade_id)
        if row["cost_model_verified"] is not True:
            block("UNVERIFIED_BENCHMARK_COST_MODEL", trade_id)
        if start_mark_at > opened or end_mark_at > closed:
            block("FUTURE_BENCHMARK_MARK", trade_id)
        if start_available < start_mark_at \
                or end_available < end_mark_at \
                or start_available > opened or end_available > closed:
            block("LOOKAHEAD_BENCHMARK_AVAILABILITY", trade_id)
        if max(
                (opened - start_mark_at).total_seconds(),
                (closed - end_mark_at).total_seconds(),
        ) > max_quote_lag_seconds:
            block("STALE_BENCHMARK_MARK", trade_id)
        if min(start_ask, end_bid) <= 0 \
                or min(fee_bps, slippage_bps) < 0 \
                or max(fee_bps, slippage_bps) > 1000 \
                or not Decimal(0) < exposure <= Decimal(1):
            block("INVALID_BENCHMARK_ECONOMICS", trade_id)
        if fee_bps != execution["fee_bps"] \
                or slippage_bps != execution["slippage_bps"]:
            block("UNMATCHED_COST_ASSUMPTIONS", trade_id)
        if exposure != execution["exposure"]:
            block("UNMATCHED_EXPOSURE", trade_id)
        if any(item.get("trade_id") == trade_id for item in report["blockers"]):
            continue

        fee = fee_bps / Decimal(10000)
        slip = slippage_bps / Decimal(10000)
        strategy_buy = execution["entry_price"] * (1 + slip) * (1 + fee)
        strategy_sell = execution["exit_price"] * (1 - slip) * (1 - fee)
        benchmark_buy = start_ask * (1 + slip) * (1 + fee)
        benchmark_sell = end_bid * (1 - slip) * (1 - fee)
        strategy_return = (strategy_sell / strategy_buy - 1) * exposure
        benchmark_return = (benchmark_sell / benchmark_buy - 1) * exposure
        comparisons.append({
            "trade_id": trade_id,
            "symbol": execution["symbol"],
            "opened_at": opened.isoformat(),
            "closed_at": closed.isoformat(),
            "strategy_net_return_at_matched_exposure": str(strategy_return),
            "benchmark_net_return_at_matched_exposure": str(benchmark_return),
            "difference": str(strategy_return - benchmark_return),
            "provider": row["provider"],
            "source": row["source"],
        })

    report["covered_period_count"] = len(comparisons)
    if report["blockers"]:
        report["warning"] = (
            "Coverage gaps block benchmark comparison. No missing mark is "
            "backfilled and no strategy advantage or alpha may be reported."
        )
        return report
    report.update({
        "status": "BENCHMARK_COVERAGE_VERIFIED",
        "benchmark_comparison_allowed": True,
        "comparisons": comparisons,
        "warning": (
            "Matched-period arithmetic only. Statistical alpha, deployability "
            "and future profit remain unproven; alpha_claim_allowed stays false."
        ),
    })
    return report


def journal_report(engine, observations):
    """Read existing SQLite paper journal; no separate fill ledger.
    Valuations must be independently supplied; never invent marks or drawdown.
    """
    orders=engine.orders()
    ids=set(); fees=Decimal(0); pnl=Decimal(0); rejects=[]; fills=0
    for row in orders:
        key=row["client_id"]
        if key in ids:
            raise ValueError("Duplicate journal order")
        ids.add(key)
        if row["status"]=="FILLED":
            fees+=dec(row["fee"]); pnl+=dec(row["realized_pnl"]); fills+=1
        elif row["status"] in ("REJECTED","NOT_FILLED"):
            rejects.append({"client_id":key,"reason":row["reason"],"status":row["status"]})
    return {"paper_only":True,"fills":fills,"fees":str(fees),"realized_pnl":str(pnl),
            "rejected_orders":rejects,"valuation_report":compare_equity(observations) if observations else None,
            "warning":"Separate reads; use quiescent journal, not atomic live snapshot"}


def risk_matched_hold(observations, calibration_count):
    """Choose a frozen volatility-matched hold weight using calibration only.
    Evaluate untouched later rows rebased to the same capital. No leverage.
    Requires regularly spaced aligned observations and no tuning on holdout.
    """
    compare_equity(observations)
    if type(calibration_count) is not int or not 3<=calibration_count<=len(observations)-2:
        raise ValueError("Insufficient calibration or holdout")
    dates=[utc(r["time"]) for r in observations]
    gaps=[(b-a).total_seconds() for a,b in zip(dates,dates[1:])]
    if len(set(gaps))!=1:
        raise ValueError("Volatility match requires regular observation spacing")
    e=[dec(r["equity"]) for r in observations]; h=[dec(r["hold_equity"]) for r in observations]
    def vol(xs):
        return stdev([float(b/a-1) for a,b in zip(xs,xs[1:])])
    hv=vol(h[:calibration_count])
    if hv<=0:
        raise ValueError("Zero benchmark calibration volatility")
    w=min(1.0,vol(e[:calibration_count])/hv)
    start=calibration_count
    base=e[start]
    rows=[{"time":r["time"],"equity":str(e[i]),"hold_equity":str(base*h[i]/h[start])}
          for i,r in enumerate(observations) if i>=start]
    out=compare_equity(rows,allocation=str(w))
    out["benchmark_note"]="Weight frozen from prior calibration return volatility; approximate, no daily rebalancing; holdout volatility may differ."
    out["calibration_end"]=dates[start-1].isoformat()
    return out
