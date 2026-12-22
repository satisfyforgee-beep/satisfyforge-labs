import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone, tzinfo

from zerocost_bot.alpaca import (
    latest_equity_quotes,
    prospective_quote_observation,
)


AVAILABLE_AT = datetime(2026, 10, 27, 13, 40, 5, tzinfo=timezone.utc)


def regular_session_evidence(*, open_at=None, close_at=None, holiday=False):
    return {
        "calendar": "NYSE",
        "market_calendar_verified": True,
        "trade_date_is_holiday": holiday,
        "session_open": open_at or datetime(
            2026, 10, 27, 13, 30, tzinfo=timezone.utc
        ),
        "session_close": close_at or datetime(
            2026, 10, 27, 20, 0, tzinfo=timezone.utc
        ),
    }


def complete_payload(timestamp="2026-10-27T13:40:00Z"):
    return {
        "quotes": {
            "SOFI": {
                "bp": 14.53,
                "ap": 14.55,
                "bs": 11,
                "as": 9,
                "bx": "V",
                "ax": "V",
                "t": timestamp,
            }
        }
    }


def complete_quote():
    return latest_equity_quotes(
        ["SOFI"],
        "paper-test-key",
        "paper-test-secret",
        lambda request: complete_payload(),
        clock=lambda: AVAILABLE_AT,
    )[0]


class QuoteDataTests(unittest.TestCase):
    def test_iex_quote_read_only_schema(self):
        called = []

        def fake_request(req):
            called.append(req)
            return complete_payload()

        rows = latest_equity_quotes(
            ["sofi"],
            "paper-test-key",
            "paper-test-secret",
            fake_request,
            clock=lambda: AVAILABLE_AT,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            set(rows[0]),
            {
                "symbol",
                "provider",
                "feed",
                "source",
                "bid",
                "ask",
                "bid_size",
                "ask_size",
                "bid_exchange",
                "ask_exchange",
                "asof",
                "available_at",
                "delayed",
            },
        )
        self.assertEqual(rows[0]["provider"], "ALPACA")
        self.assertEqual(rows[0]["feed"], "IEX")
        self.assertEqual(rows[0]["source"], "ALPACA_IEX")
        self.assertEqual(rows[0]["bid"], "14.53")
        self.assertEqual(rows[0]["ask"], "14.55")
        self.assertEqual(rows[0]["bid_size"], "11")
        self.assertEqual(rows[0]["ask_size"], "9")
        self.assertEqual(rows[0]["bid_exchange"], "V")
        self.assertEqual(rows[0]["ask_exchange"], "V")
        self.assertEqual(rows[0]["asof"].tzinfo, timezone.utc)
        self.assertEqual(rows[0]["available_at"], AVAILABLE_AT)
        self.assertFalse(rows[0]["delayed"])
        self.assertIn("feed=iex", called[0].full_url)
        self.assertEqual(called[0].get_method(), "GET")

    def test_missing_credentials_and_bad_symbols_fail_closed(self):
        with self.assertRaises(RuntimeError):
            latest_equity_quotes(
                ["SOFI"], "", "", transport=lambda request: {}
            )
        with self.assertRaises(ValueError):
            latest_equity_quotes(
                ["SOFI/USD"], "test", "test", lambda request: {}
            )

    def test_incomplete_quote_provenance_fails_closed(self):
        payload = complete_payload()
        del payload["quotes"]["SOFI"]["bs"]
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            latest_equity_quotes(
                ["SOFI"],
                "test",
                "test",
                lambda request: payload,
                clock=lambda: AVAILABLE_AT,
            )

    def test_missing_or_unexpected_symbol_coverage_fails_closed(self):
        missing = complete_payload()
        missing["quotes"] = {}
        with self.assertRaisesRegex(ValueError, "symbol coverage"):
            latest_equity_quotes(
                ["SOFI"],
                "test",
                "test",
                lambda request: missing,
                clock=lambda: AVAILABLE_AT,
            )

        unexpected = complete_payload()
        unexpected["quotes"]["AAPL"] = deepcopy(
            unexpected["quotes"]["SOFI"]
        )
        with self.assertRaisesRegex(ValueError, "symbol coverage"):
            latest_equity_quotes(
                ["SOFI"],
                "test",
                "test",
                lambda request: unexpected,
                clock=lambda: AVAILABLE_AT,
            )

        partial = complete_payload()
        with self.assertRaisesRegex(ValueError, "symbol coverage"):
            latest_equity_quotes(
                ["SOFI", "AAPL"],
                "test",
                "test",
                lambda request: partial,
                clock=lambda: AVAILABLE_AT,
            )

    def test_iex_nanosecond_timestamp_is_supported_on_python_39(self):
        rows = latest_equity_quotes(
            ["SOFI"],
            "test",
            "test",
            lambda request: complete_payload(
                "2026-10-27T13:39:58.009248866Z"
            ),
            clock=lambda: AVAILABLE_AT,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["asof"].microsecond, 9248)
        self.assertEqual(rows[0]["asof"].tzinfo, timezone.utc)

    def test_bad_quote_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            latest_equity_quotes(
                ["SOFI"],
                "test",
                "test",
                lambda request: complete_payload(
                    "2026-10-27T13:40:00"
                ),
                clock=lambda: AVAILABLE_AT,
            )

    def test_provenance_complete_observation_remains_non_trading(self):
        result = prospective_quote_observation(
            complete_quote(),
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertEqual(result["status"], "PROVENANCE_COMPLETE")
        self.assertTrue(result["benchmark_capture_eligible"])
        self.assertFalse(result["broker_submit_allowed"])
        self.assertFalse(result["alpha_claim_allowed"])
        self.assertEqual(result["simulated_fill_count"], 0)
        self.assertEqual(result["observation"]["bid_size"], "11")
        self.assertEqual(result["observation"]["bid_exchange"], "V")
        self.assertEqual(result["observation"]["fee_bps"], "10")
        self.assertEqual(result["observation"]["slippage_bps"], "5")

    def test_observation_mutations_fail_closed(self):
        base = complete_quote()
        cases = []

        cases.append(("INELIGIBLE_SESSION", base, {"session": "PREMARKET"}))

        delayed = deepcopy(base)
        delayed["delayed"] = True
        cases.append(("DELAYED_QUOTE", delayed, {}))

        future = deepcopy(base)
        future["asof"] = future["available_at"] + timedelta(seconds=1)
        cases.append(("FUTURE_QUOTE", future, {}))

        stale = deepcopy(base)
        stale["asof"] = stale["available_at"] - timedelta(seconds=61)
        cases.append(("STALE_QUOTE", stale, {}))

        crossed = deepcopy(base)
        crossed["bid"] = "15"
        crossed["ask"] = "14"
        cases.append(("INVALID_OR_CROSSED_QUOTE", crossed, {}))

        zero_size = deepcopy(base)
        zero_size["bid_size"] = "0"
        cases.append(("INVALID_OR_CROSSED_QUOTE", zero_size, {}))

        provider = deepcopy(base)
        provider["feed"] = "SIP"
        cases.append(("UNVERIFIED_PROVIDER_OR_FEED", provider, {}))

        exchange = deepcopy(base)
        exchange["ask_exchange"] = ""
        cases.append(("MISSING_EXCHANGE_PROVENANCE", exchange, {}))

        cases.append(("INVALID_COST_ASSUMPTIONS", base, {"fee_bps": 1001}))

        nonfinite = deepcopy(base)
        nonfinite["bid"] = "NaN"
        cases.append(("INVALID_OBSERVATION_VALUES", nonfinite, {}))

        for expected, quote, overrides in cases:
            with self.subTest(expected=expected):
                args = {
                    "session": "REGULAR",
                    "fee_bps": 10,
                    "slippage_bps": 5,
                    "max_spread_bps": 25,
                    "min_displayed_notional": 100,
                    "session_evidence": regular_session_evidence(),
                }
                args.update(overrides)
                result = prospective_quote_observation(quote, **args)
                self.assertEqual(
                    result["status"], "BLOCKED_PROSPECTIVE_OBSERVATION"
                )
                self.assertIn(expected, result["blockers"])
                self.assertFalse(result["benchmark_capture_eligible"])
                self.assertFalse(result["broker_submit_allowed"])
                self.assertFalse(result["alpha_claim_allowed"])
                self.assertEqual(result["simulated_fill_count"], 0)

    def test_spread_and_displayed_depth_fail_closed(self):
        wide = complete_quote()
        wide["ask"] = "14.80"
        wide_result = prospective_quote_observation(
            wide,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn("SPREAD_TOO_WIDE", wide_result["blockers"])

        thin = complete_quote()
        thin["ask_size"] = "1"
        thin_result = prospective_quote_observation(
            thin,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn(
            "INSUFFICIENT_DISPLAYED_DEPTH", thin_result["blockers"]
        )

        invalid_result = prospective_quote_observation(
            complete_quote(),
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=-1,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn(
            "INVALID_LIQUIDITY_ASSUMPTIONS",
            invalid_result["blockers"],
        )
        for result in (wide_result, thin_result, invalid_result):
            self.assertFalse(result["benchmark_capture_eligible"])
            self.assertFalse(result["broker_submit_allowed"])
            self.assertEqual(result["simulated_fill_count"], 0)

    def test_nonfinite_freshness_symbol_and_timezone_fail_closed(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(max_age_seconds=value):
                result = prospective_quote_observation(
                    complete_quote(),
                    session="REGULAR",
                    fee_bps=10,
                    slippage_bps=5,
                    max_spread_bps=25,
                    min_displayed_notional=100,
                    session_evidence=regular_session_evidence(),
                    max_age_seconds=value,
                )
                self.assertIn(
                    "INVALID_FRESHNESS_LIMIT", result["blockers"]
                )
                self.assertFalse(result["benchmark_capture_eligible"])

        invalid_symbol = complete_quote()
        invalid_symbol["symbol"] = "SOFI/USD"
        result = prospective_quote_observation(
            invalid_symbol,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn("INVALID_SYMBOL", result["blockers"])

        naive = complete_quote()
        naive["asof"] = naive["asof"].replace(tzinfo=None)
        result = prospective_quote_observation(
            naive,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn("INVALID_OBSERVATION_VALUES", result["blockers"])

        class Offsetless(tzinfo):
            def utcoffset(self, dt):
                return None

            def dst(self, dt):
                return None

        offsetless = complete_quote()
        offsetless["available_at"] = offsetless["available_at"].replace(
            tzinfo=Offsetless()
        )
        result = prospective_quote_observation(
            offsetless,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(),
        )
        self.assertIn("INVALID_OBSERVATION_VALUES", result["blockers"])

    def test_quote_event_and_arrival_must_belong_to_regular_session(self):
        evidence = regular_session_evidence()
        opening = evidence["session_open"]
        # A fresh premarket quote arriving after the bell is not a
        # regular-session benchmark observation.
        for seconds, eligible in ((-1, False), (0, True), (1, True)):
            with self.subTest(seconds_from_open=seconds):
                quote = complete_quote()
                quote["asof"] = opening + timedelta(seconds=seconds)
                quote["available_at"] = opening + timedelta(seconds=2)
                result = prospective_quote_observation(
                    quote,
                    session="REGULAR",
                    fee_bps=10,
                    slippage_bps=5,
                    max_spread_bps=25,
                    min_displayed_notional=100,
                    session_evidence=evidence,
                )
                self.assertEqual(result["benchmark_capture_eligible"], eligible)
                self.assertEqual(
                    "QUOTE_OUTSIDE_REGULAR_SESSION" in result["blockers"],
                    not eligible,
                )
                self.assertFalse(result["broker_submit_allowed"])
                self.assertFalse(result["alpha_claim_allowed"])
                self.assertEqual(result["simulated_fill_count"], 0)

    def test_calendar_evidence_blocks_weekend_holiday_and_early_close(self):
        missing = prospective_quote_observation(
            complete_quote(),
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
        )
        self.assertIn("MARKET_SESSION_UNVERIFIED", missing["blockers"])

        saturday_at = datetime(
            2026, 12, 19, 15, 0, tzinfo=timezone.utc
        )
        saturday = complete_quote()
        saturday["asof"] = saturday_at - timedelta(seconds=5)
        saturday["available_at"] = saturday_at
        saturday_result = prospective_quote_observation(
            saturday,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(
                open_at=datetime(
                    2026, 12, 19, 14, 30, tzinfo=timezone.utc
                ),
                close_at=datetime(
                    2026, 12, 19, 21, 0, tzinfo=timezone.utc
                ),
            ),
        )
        self.assertIn(
            "MARKET_SESSION_UNVERIFIED", saturday_result["blockers"]
        )

        holiday_at = datetime(
            2026, 11, 26, 15, 0, tzinfo=timezone.utc
        )
        holiday = complete_quote()
        holiday["asof"] = holiday_at - timedelta(seconds=5)
        holiday["available_at"] = holiday_at
        holiday_result = prospective_quote_observation(
            holiday,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(
                open_at=datetime(
                    2026, 11, 26, 14, 30, tzinfo=timezone.utc
                ),
                close_at=datetime(
                    2026, 11, 26, 21, 0, tzinfo=timezone.utc
                ),
                holiday=True,
            ),
        )
        self.assertIn("MARKET_HOLIDAY", holiday_result["blockers"])

        after_close = datetime(
            2026, 11, 27, 18, 0, 1, tzinfo=timezone.utc
        )
        early_close = complete_quote()
        early_close["asof"] = after_close - timedelta(seconds=1)
        early_close["available_at"] = after_close
        early_close_result = prospective_quote_observation(
            early_close,
            session="REGULAR",
            fee_bps=10,
            slippage_bps=5,
            max_spread_bps=25,
            min_displayed_notional=100,
            session_evidence=regular_session_evidence(
                open_at=datetime(
                    2026, 11, 27, 14, 30, tzinfo=timezone.utc
                ),
                close_at=datetime(
                    2026, 11, 27, 18, 0, tzinfo=timezone.utc
                ),
            ),
        )
        self.assertIn(
            "OUTSIDE_REGULAR_SESSION", early_close_result["blockers"]
        )
        for result in (
            missing, saturday_result, holiday_result, early_close_result
        ):
            self.assertFalse(result["benchmark_capture_eligible"])
            self.assertFalse(result["broker_submit_allowed"])
            self.assertFalse(result["alpha_claim_allowed"])
            self.assertEqual(result["simulated_fill_count"], 0)


if __name__ == "__main__":
    unittest.main()
