import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from zerocost_bot.alpaca import (
    latest_equity_quotes,
    prospective_quote_observation,
)


AVAILABLE_AT = datetime(2026, 10, 27, 13, 40, 5, tzinfo=timezone.utc)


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


if __name__ == "__main__":
    unittest.main()
