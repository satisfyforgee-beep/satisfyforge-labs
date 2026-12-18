"""Read-only Alpaca IEX minute bars. Absolutely no order placement.

Free IEX coverage is partial U.S. equity market data (not consolidated SIP).
An Alpaca PAPER account is enough to obtain PAPER_API_KEY/PAPER_API_SECRET.
"""
from __future__ import annotations
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import json
import os
import re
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
                                   slippage_bps, max_age_seconds=60):
    """Gate one quote for future matched-period evidence, never a fill.

    Only a regular-session, fresh, non-crossed Alpaca IEX quote with sizes,
    exchange codes, provider event time, local availability time, and explicit
    cost assumptions is eligible. Even an eligible observation cannot prove
    alpha or authorize any paper/live order.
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
            or isinstance(max_age_seconds, bool) or max_age_seconds <= 0:
        block("INVALID_FRESHNESS_LIMIT")
        return result
    try:
        bid, ask, bid_size, ask_size = map(
            lambda value: Decimal(str(value)),
            (quote["bid"], quote["ask"], quote["bid_size"], quote["ask_size"]),
        )
        fee = Decimal(str(fee_bps))
        slip = Decimal(str(slippage_bps))
        if not all(value.is_finite() for value in (
                bid, ask, bid_size, ask_size, fee, slip)):
            raise ValueError("Finite quote and cost values required")
        quoted_at = quote["asof"]
        available_at = quote["available_at"]
        if not isinstance(quoted_at, datetime) or quoted_at.tzinfo is None \
                or not isinstance(available_at, datetime) \
                or available_at.tzinfo is None:
            raise ValueError("Timezone-aware timestamps required")
        quoted_at = quoted_at.astimezone(timezone.utc)
        available_at = available_at.astimezone(timezone.utc)
    except (InvalidOperation, TypeError, ValueError):
        block("INVALID_OBSERVATION_VALUES")
        return result
    if min(bid, ask, bid_size, ask_size) <= 0 or bid > ask:
        block("INVALID_OR_CROSSED_QUOTE")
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
        "fee_bps": str(fee),
        "slippage_bps": str(slip),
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
