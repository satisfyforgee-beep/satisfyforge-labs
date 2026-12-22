"""Read-only Alpaca IEX minute bars. Absolutely no order placement.

Free IEX coverage is partial U.S. equity market data (not consolidated SIP).
An Alpaca PAPER account is enough to obtain PAPER_API_KEY/PAPER_API_SECRET.
"""
from __future__ import annotations
from datetime import datetime, time, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import json
import os
import re
from zoneinfo import ZoneInfo
from .engine import Bar

BASE = "https://data.alpaca.markets"
_RFC3339_TIMESTAMP = re.compile(
    r"^(?P<whole>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d+))?(?P<zone>Z|[+-]\d{2}:\d{2})$"
)


def _parse_rfc3339_timestamp(value):
    """Parse provider RFC3339 timestamps on Python 3.9 through current Python.

    Alpaca emits nanosecond precision, while Python 3.9 fromisoformat only
    accepts up to six fractional digits. Truncating to microseconds preserves
    ordering at the runtime precision. A timezone remains mandatory.
    """
    match = _RFC3339_TIMESTAMP.fullmatch(str(value))
    if not match:
        raise ValueError("Expected a timezone-aware RFC3339 timestamp")
    fraction = match.group("fraction")
    normalized = match.group("whole")
    if fraction:
        normalized += "." + fraction[:6]
    zone = match.group("zone")
    normalized += "+00:00" if zone == "Z" else zone
    timestamp = datetime.fromisoformat(normalized)
    if timestamp.tzinfo is None:
        raise ValueError("RFC3339 timestamp must carry timezone")
    return timestamp


def latest_equity_quotes(symbols, api_key=None, api_secret=None,
                         transport=None, clock=None):
    """Fetch provenance-complete, read-only IEX top-of-book quotes.

    IEX is partial single-exchange coverage, not consolidated SIP. Provider
    event time and local response-availability time are both retained. Missing
    prices, sizes, exchange codes, or future timestamps fail closed.
    `transport` and `clock` are optional test-only callables.
    """
    from decimal import Decimal, InvalidOperation

    key = api_key or os.getenv("ALPACA_PAPER_KEY")
    secret = api_secret or os.getenv("ALPACA_PAPER_SECRET")
    if not key or not secret:
        raise RuntimeError("Missing Alpaca paper data credentials")
    names = sorted(set(str(s).upper() for s in symbols))
    if not 1 <= len(names) <= 10 or any(
            not re.fullmatch(r"[A-Z]{1,6}", symbol) for symbol in names):
        raise ValueError("Expected 1–10 simple U.S. equity symbols")
    url = BASE + "/v2/stocks/quotes/latest?" + urlencode({
        "symbols": ",".join(names), "feed": "iex",
    })
    request = Request(url, headers={
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
    })
    if transport is None:
        with urlopen(request, timeout=8) as response:
            payload = json.load(response)
    else:
        payload = transport(request)
    available_at = clock() if clock is not None else datetime.now(timezone.utc)
    if available_at.tzinfo is None or available_at.utcoffset() is None:
        raise ValueError("Availability timestamp must carry timezone")
    available_at = available_at.astimezone(timezone.utc)

    quotes = payload.get("quotes", {})
    if not isinstance(quotes, dict):
        raise ValueError("Expected an Alpaca quote mapping")
    if set(quotes) != set(names):
        raise ValueError("Incomplete or unexpected IEX symbol coverage")
    output = []
    for symbol in names:
        row = quotes.get(symbol)
        if not row:
            continue
        required = {"bp", "ap", "bs", "as", "bx", "ax", "t"}
        if not isinstance(row, dict) or not required.issubset(row):
            raise ValueError("Incomplete IEX quote provenance")
        try:
            bid = Decimal(str(row["bp"]))
            ask = Decimal(str(row["ap"]))
            bid_size = Decimal(str(row["bs"]))
            ask_size = Decimal(str(row["as"]))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Invalid IEX quote economics")
        bid_exchange = row["bx"]
        ask_exchange = row["ax"]
        timestamp = _parse_rfc3339_timestamp(row["t"]).astimezone(timezone.utc)
        if min(bid, ask, bid_size, ask_size) <= 0 or bid > ask:
            raise ValueError("Invalid or crossed IEX quote")
        if not all(
                isinstance(code, str)
                and re.fullmatch(r"[A-Z0-9]{1,8}", code)
                for code in (bid_exchange, ask_exchange)):
            raise ValueError("Missing or invalid IEX exchange code")
        if timestamp > available_at:
            raise ValueError("IEX quote timestamp is in the future")
        output.append({
            "symbol": symbol,
            "provider": "ALPACA",
            "feed": "IEX",
            "source": "ALPACA_IEX",
            "bid": str(bid),
            "ask": str(ask),
            "bid_size": str(bid_size),
            "ask_size": str(ask_size),
            "bid_exchange": bid_exchange,
            "ask_exchange": ask_exchange,
            "asof": timestamp,
            "available_at": available_at,
            "delayed": False,
        })
    return output


def prospective_quote_observation(quote, *, session, fee_bps,
                                   slippage_bps, max_spread_bps,
                                   min_displayed_notional,
                                   session_evidence=None,
                                   max_age_seconds=60):
    """Gate one quote for future matched-period evidence, never a fill.

    Only a fresh, non-crossed Alpaca IEX quote with sizes, exchange codes,
    provider event time, local availability time, explicit costs, and verified
    NYSE session evidence is eligible. A caller-provided REGULAR label is never
    sufficient. Even an eligible observation cannot prove alpha or authorize
    any paper/live order.
    """
    from decimal import Decimal, InvalidOperation

    result = {
        "paper_only": True,
        "broker_submit_allowed": False,
        "simulated_fill_count": 0,
        "alpha_claim_allowed": False,
        "benchmark_capture_eligible": False,
        "status": "BLOCKED_PROSPECTIVE_OBSERVATION",
        "blockers": [],
    }

    def block(reason):
        if reason not in result["blockers"]:
            result["blockers"].append(reason)

    required = {
        "symbol", "provider", "feed", "source", "bid", "ask",
        "bid_size", "ask_size", "bid_exchange", "ask_exchange",
        "asof", "available_at", "delayed",
    }
    if not isinstance(quote, dict) or set(quote) != required:
        block("INVALID_QUOTE_SCHEMA")
        return result
    if not isinstance(quote["symbol"], str) or not re.fullmatch(
            r"[A-Z]{1,6}", quote["symbol"]):
        block("INVALID_SYMBOL")
    if session not in {"REGULAR", "PREMARKET", "AFTER_HOURS", "CLOSED"}:
        block("INVALID_SESSION")
    elif session != "REGULAR":
        block("INELIGIBLE_SESSION")
    if (quote["provider"], quote["feed"], quote["source"]) != (
            "ALPACA", "IEX", "ALPACA_IEX"):
        block("UNVERIFIED_PROVIDER_OR_FEED")
    if quote["delayed"] not in (False, 0):
        block("DELAYED_QUOTE")
    if not isinstance(max_age_seconds, (int, float)) \
            or isinstance(max_age_seconds, bool) \
            or not float("-inf") < float(max_age_seconds) < float("inf") \
            or max_age_seconds <= 0:
        block("INVALID_FRESHNESS_LIMIT")
        return result
    try:
        bid, ask, bid_size, ask_size = map(
            lambda value: Decimal(str(value)),
            (quote["bid"], quote["ask"], quote["bid_size"], quote["ask_size"]),
        )
        fee = Decimal(str(fee_bps))
        slip = Decimal(str(slippage_bps))
        spread_limit = Decimal(str(max_spread_bps))
        depth_limit = Decimal(str(min_displayed_notional))
        if not all(value.is_finite() for value in (
                bid, ask, bid_size, ask_size, fee, slip,
                spread_limit, depth_limit)):
            raise ValueError("Finite quote and cost values required")
        quoted_at = quote["asof"]
        available_at = quote["available_at"]
        if not isinstance(quoted_at, datetime) or quoted_at.tzinfo is None \
                or quoted_at.utcoffset() is None \
                or not isinstance(available_at, datetime) \
                or available_at.tzinfo is None \
                or available_at.utcoffset() is None:
            raise ValueError("Timezone-aware timestamps required")
        quoted_at = quoted_at.astimezone(timezone.utc)
        available_at = available_at.astimezone(timezone.utc)
    except (InvalidOperation, TypeError, ValueError):
        block("INVALID_OBSERVATION_VALUES")
        return result
    ny = ZoneInfo("America/New_York")
    evidence_required = {
        "calendar", "market_calendar_verified", "trade_date_is_holiday",
        "session_open", "session_close",
    }
    if not isinstance(session_evidence, dict) \
            or set(session_evidence) != evidence_required:
        block("MARKET_SESSION_UNVERIFIED")
        session_view = None
    else:
        session_open = session_evidence["session_open"]
        session_close = session_evidence["session_close"]
        if session_evidence["trade_date_is_holiday"] is True:
            block("MARKET_HOLIDAY")
        valid_times = (
            isinstance(session_open, datetime)
            and session_open.tzinfo is not None
            and session_open.utcoffset() is not None
            and isinstance(session_close, datetime)
            and session_close.tzinfo is not None
            and session_close.utcoffset() is not None
        )
        if valid_times:
            open_ny = session_open.astimezone(ny)
            close_ny = session_close.astimezone(ny)
            same_trade_date = open_ny.date() == close_ny.date()
            supported_hours = (
                open_ny.timetz().replace(tzinfo=None) == time(9, 30)
                and close_ny.timetz().replace(tzinfo=None)
                in {time(13, 0), time(16, 0)}
            )
        else:
            open_ny = close_ny = None
            same_trade_date = supported_hours = False
        verified = (
            session_evidence["calendar"] == "NYSE"
            and session_evidence["market_calendar_verified"] is True
            and session_evidence["trade_date_is_holiday"] is False
            and valid_times
            and same_trade_date
            and supported_hours
            and open_ny.weekday() < 5
            and session_open < session_close
        )
        if not verified:
            block("MARKET_SESSION_UNVERIFIED")
        if valid_times and not session_open <= available_at < session_close:
            block("OUTSIDE_REGULAR_SESSION")
        if valid_times and not session_open <= quoted_at < session_close:
            block("QUOTE_OUTSIDE_REGULAR_SESSION")
        session_view = {
            "calendar": session_evidence["calendar"],
            "market_calendar_verified":
                session_evidence["market_calendar_verified"],
            "trade_date_is_holiday":
                session_evidence["trade_date_is_holiday"],
            "session_open": (session_open.astimezone(timezone.utc).isoformat()
                             if valid_times else None),
            "session_close": (session_close.astimezone(timezone.utc).isoformat()
                              if valid_times else None),
        }

    if min(bid, ask, bid_size, ask_size) <= 0 or bid > ask:
        block("INVALID_OR_CROSSED_QUOTE")
        spread_bps = minimum_depth = None
    else:
        midpoint = (bid + ask) / Decimal("2")
        spread_bps = (ask - bid) / midpoint * Decimal("10000")
        minimum_depth = min(bid * bid_size, ask * ask_size)
        if spread_limit <= 0 or spread_limit > Decimal("10000") \
                or depth_limit <= 0:
            block("INVALID_LIQUIDITY_ASSUMPTIONS")
        else:
            if spread_bps > spread_limit:
                block("SPREAD_TOO_WIDE")
            if minimum_depth < depth_limit:
                block("INSUFFICIENT_DISPLAYED_DEPTH")
    if not all(
            isinstance(quote[field], str)
            and re.fullmatch(r"[A-Z0-9]{1,8}", quote[field])
            for field in ("bid_exchange", "ask_exchange")):
        block("MISSING_EXCHANGE_PROVENANCE")
    if quoted_at > available_at:
        block("FUTURE_QUOTE")
    elif (available_at - quoted_at).total_seconds() > max_age_seconds:
        block("STALE_QUOTE")
    if min(fee, slip) < 0 or max(fee, slip) > 1000:
        block("INVALID_COST_ASSUMPTIONS")

    result["observation"] = {
        "provider": quote["provider"],
        "feed": quote["feed"],
        "source": quote["source"],
        "symbol": quote["symbol"],
        "bid": str(bid),
        "ask": str(ask),
        "bid_size": str(bid_size),
        "ask_size": str(ask_size),
        "bid_exchange": quote["bid_exchange"],
        "ask_exchange": quote["ask_exchange"],
        "quote_at": quoted_at.isoformat(),
        "available_at": available_at.isoformat(),
        "session": session,
        "session_evidence": session_view,
        "fee_bps": str(fee),
        "slippage_bps": str(slip),
        "spread_bps": (str(spread_bps)
                       if spread_bps is not None else None),
        "max_spread_bps": str(spread_limit),
        "minimum_displayed_notional": (
            str(minimum_depth) if minimum_depth is not None else None
        ),
        "min_displayed_notional": str(depth_limit),
    }
    if result["blockers"]:
        return result
    result.update({
        "status": "PROVENANCE_COMPLETE",
        "benchmark_capture_eligible": True,
        "warning": (
            "One quote observation only. Not a fill, benchmark period, alpha "
            "result, deployment gate, or order authorization."
        ),
    })
    return result


def latest_bars(symbols, api_key=None, api_secret=None):
    key = api_key or os.getenv("ALPACA_PAPER_KEY")
    secret = api_secret or os.getenv("ALPACA_PAPER_SECRET")
    if not key or not secret:
        raise RuntimeError("Missing Alpaca paper API keys; use --demo or --replay offline")
    symbols = sorted(set(s.upper() for s in symbols))
    if not symbols or len(symbols) > 10:
        raise ValueError("expected 1-10 symbols")
    url = BASE + "/v2/stocks/bars/latest?" + urlencode({"symbols": ",".join(symbols), "feed": "iex"})
    request = Request(url, headers={"APCA-API-KEY-ID": key,
                                    "APCA-API-SECRET-KEY": secret,
                                    "Accept": "application/json"})
    with urlopen(request, timeout=8) as response:
        data = json.load(response)
    out = []
    for symbol, row in data.get("bars", {}).items():
        dt = _parse_rfc3339_timestamp(row["t"])
        out.append(Bar(symbol, dt, float(row["o"]), float(row["h"]),
                       float(row["l"]), float(row["c"]), int(row["v"])))
    return out


def get_historical_bars(symbol, start, end, api_key=None, api_secret=None):
    key = api_key or os.getenv("ALPACA_PAPER_KEY")
    secret = api_secret or os.getenv("ALPACA_PAPER_SECRET")
    if not key or not secret:
        raise RuntimeError("Missing Alpaca paper API keys")
    symbol = symbol.upper()
    if not symbol.isalpha() or len(symbol) > 6:
        raise ValueError("invalid ticker")
    bars = []
    page = None
    while True:
        params = {"timeframe":"1Min", "start":start, "end":end,
                  "feed":"iex", "limit":"1000", "adjustment":"split"}
        if page:
            params["page_token"] = page
        url = BASE + "/v2/stocks/" + symbol + "/bars?" + urlencode(params)
        request = Request(url, headers={"APCA-API-KEY-ID":key,
                                        "APCA-API-SECRET-KEY":secret,
                                        "Accept":"application/json"})
        with urlopen(request, timeout=10) as response:
            result=json.load(response)
        for row in result.get("bars", []):
            dt=_parse_rfc3339_timestamp(row["t"])
            bars.append(Bar(symbol,dt,float(row["o"]),float(row["h"]),
                            float(row["l"]),float(row["c"]),int(row["v"])))
        page=result.get("next_page_token")
        if not page:
            break
    return bars
