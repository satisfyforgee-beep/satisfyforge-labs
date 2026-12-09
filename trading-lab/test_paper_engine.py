import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from paper_engine import (
    AccountInventoryPolicy, CryptoOrderRules, Instrument, PaperEngine,
    PaperOrder, Quote, RiskPolicy, amount, normalize_alpaca_inventory_capture,
    validate_crypto_account_preflight,
    validate_crypto_buy_contract,
)


NOW = datetime(2026, 10, 27, 14, 0, tzinfo=timezone.utc)
STOCK = Instrument("EXAMPLE", "equity")
OPTION = Instrument("EXAMPLE261030C00020000", "option", D("100"))
CRYPTO = Instrument("DEMO/USD", "crypto")
CRYPTO_RULES = CryptoOrderRules(
    min_quantity=D("0.0001"), quantity_increment=D("0.0001"),
    min_notional=D("1"), price_increment=D("0.01"),
    taker_fee_fraction=D("0.0025"),
)


class PaperEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "paper.sqlite3"
        self.policy = RiskPolicy(D("70"), D("100"), D("100"),
                                 max_spread_fraction=D("0.15"))
        self.engine = PaperEngine(self.path, D("100"), self.policy)

    def quote(self, inst=STOCK, bid="10", ask="10.02", asof=NOW, delayed=False):
        return Quote(inst, D(bid), D(ask), asof, "UNIT_TEST_SYNTHETIC", delayed)

    def order(self, client_id="order-1", inst=STOCK, side="buy", qty="1", limit="11"):
        return PaperOrder(client_id, inst, side, D(qty), D(limit))

    def test_stock_fill_uses_ask_not_last_and_is_cash_only(self):
        result = self.engine.submit(self.order(), self.quote(), NOW)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(result["fill_price"], "10.02")
        self.assertEqual(D(self.engine.snapshot()["cash"]), D("89.98"))

    def test_replay_same_order_has_no_second_effect(self):
        first = self.engine.submit(self.order(), self.quote(), NOW)
        second_engine = PaperEngine(self.path, D("9999"), self.policy)
        second = second_engine.submit(self.order(), self.quote(), NOW)
        self.assertEqual(first, second)
        self.assertEqual(len(second_engine.orders()), 1)
        self.assertEqual(D(second_engine.snapshot()["cash"]), D("89.98"))

    def test_client_id_reuse_with_modified_order_is_rejected(self):
        self.engine.submit(self.order(), self.quote(), NOW)
        with self.assertRaisesRegex(ValueError, "Client ID reused"):
            self.engine.submit(self.order(qty="2"), self.quote(), NOW)

    def test_non_executable_limit_is_not_queued(self):
        result = self.engine.submit(self.order(limit="9"), self.quote(), NOW)
        self.assertEqual(result["status"], "NOT_FILLED")
        self.assertEqual(self.engine.snapshot()["positions"], [])

    def test_delayed_stale_and_future_quotes_are_rejected(self):
        quotes = [self.quote(delayed=True),
                  self.quote(asof=NOW - timedelta(seconds=16)),
                  self.quote(asof=NOW + timedelta(seconds=1))]
        for idx, quote in enumerate(quotes):
            result = self.engine.submit(self.order(client_id=f"quote-{idx}"), quote, NOW)
            self.assertEqual(result["status"], "REJECTED")

    def test_wide_spread_is_rejected(self):
        result = self.engine.submit(self.order(), self.quote(bid="8", ask="10"), NOW)
        self.assertIn("spread", result["reason"])

    def test_cash_and_order_risk_limits(self):
        self.assertIn("Per-order", self.engine.submit(
            self.order(qty="8", limit="11"), self.quote(), NOW)["reason"])
        tiny = PaperEngine(Path(self.tmp.name) / "tiny.sqlite3", D("5"), self.policy)
        self.assertIn("Cash-only", tiny.submit(self.order(), self.quote(), NOW)["reason"])

    def test_exposure_budget_counts_existing_positions(self):
        engine = PaperEngine(Path(self.tmp.name) / "exposure.sqlite3", D("300"), self.policy)
        engine.submit(self.order("one", qty="6"), self.quote(), NOW)
        result = engine.submit(self.order("two", qty="5"), self.quote(), NOW)
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("exposure", result["reason"])

    def test_option_premium_and_fees_use_contract_multiplier(self):
        order = self.order(inst=OPTION, limit="0.50")
        result = self.engine.submit(order, self.quote(OPTION, bid="0.48", ask="0.50"), NOW)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(D(self.engine.snapshot()["cash"]), D("49.35"))
        sell = self.order("exit", OPTION, "sell", limit="0.40")
        closed = self.engine.submit(sell, self.quote(OPTION, bid="0.40", ask="0.42"), NOW)
        self.assertEqual(closed["status"], "FILLED")
        self.assertEqual(D(closed["realized_pnl"]), D("-11.30"))
        self.assertEqual(D(self.engine.snapshot()["cash"]), D("88.70"))
        summary = self.engine.performance()
        self.assertEqual(summary["closed_exits"], 1)
        self.assertEqual(D(summary["realized_pnl"]), D("-11.30"))
        self.assertEqual(summary["win_rate"], "0")
        self.assertEqual(
            [row["multiplier"] for row in self.engine.orders()],
            ["100", "100"],
        )

    def test_fractional_crypto_and_no_shorting(self):
        order = self.order(inst=CRYPTO, qty="0.05", limit="500")
        self.assertEqual(self.engine.submit(order, self.quote(CRYPTO, "499", "500"), NOW)["status"], "FILLED")
        sell_too_much = self.order("sell-too-much", CRYPTO, "sell", qty="0.06", limit="499")
        result = self.engine.submit(sell_too_much, self.quote(CRYPTO, "499", "500"), NOW)
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(D(self.engine.snapshot()["positions"][0]["quantity"]), D("0.05"))

    def test_loss_budget_blocks_new_risk_after_loss(self):
        strict = RiskPolicy(D("70"), D("100"), D("50"))
        engine = PaperEngine(Path(self.tmp.name) / "strict.sqlite3", D("100"), strict)
        engine.submit(self.order("in", qty="4"), self.quote(), NOW)
        engine.submit(self.order("out", side="sell", qty="4", limit="8"),
                      self.quote(bid="8", ask="8.02"), NOW)
        result = engine.submit(self.order("another", qty="5"), self.quote(), NOW)
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("daily risk", result["reason"])

    def test_account_wide_realized_loss_halt_persists_and_resets_by_utc_day(self):
        self.engine.submit(self.order("option-in", OPTION, limit="0.50"),
                           self.quote(OPTION, bid="0.48", ask="0.50"), NOW)
        self.engine.submit(self.order("option-out", OPTION, "sell", limit="0.40"),
                           self.quote(OPTION, bid="0.40", ask="0.42"), NOW)

        strict = RiskPolicy(D("70"), D("100"), D("10"))
        restarted = PaperEngine(self.path, D("9999"), strict)
        state = restarted.daily_risk_state(NOW)
        self.assertTrue(state["halted"])
        self.assertEqual(D(state["gross_realized_loss"]), D("11.30"))
        self.assertEqual(D(state["net_realized_pnl"]), D("-11.30"))

        blocked = restarted.submit(self.order("blocked-after-loss"),
                                   self.quote(), NOW)
        self.assertEqual(blocked["status"], "REJECTED")
        self.assertIn("realized-loss limit", blocked["reason"])

        tomorrow = NOW + timedelta(days=1)
        reset = restarted.daily_risk_state(tomorrow)
        self.assertFalse(reset["halted"])
        self.assertEqual(D(reset["gross_realized_loss"]), D("0"))

    def test_malformed_realized_pnl_fails_closed(self):
        for index, malformed in enumerate(("not-a-number", "NaN")):
            path = Path(self.tmp.name) / f"malformed-{index}.sqlite3"
            engine = PaperEngine(path, D("100"), self.policy)
            with engine._connect() as conn:
                conn.execute("""INSERT INTO orders
                    (client_id, fingerprint, timestamp, symbol, asset, side, quantity,
                     status, reason, realized_pnl)
                     VALUES ('legacy-bad-pnl', 'x', ?, 'EXAMPLE', 'equity', 'sell',
                             '1', 'FILLED', 'legacy capture', ?)""",
                             (NOW.isoformat(), malformed))
            state = engine.daily_risk_state(NOW)
            self.assertTrue(state["halted"])
            self.assertIsNone(state["gross_realized_loss"])
            blocked = engine.submit(self.order(f"blocked-bad-{index}"),
                                    self.quote(), NOW)
            self.assertEqual(blocked["status"], "REJECTED")
            self.assertIn("fail-closed", blocked["reason"])

    def test_invalid_prices_quantities_multiplier_and_timestamps(self):
        with self.assertRaises(ValueError):
            amount(float("nan"))
        with self.assertRaises(ValueError):
            amount("Infinity")
        with self.assertRaises(ValueError):
            Instrument("INVALID", "option", D("10"))
        with self.assertRaises(ValueError):
            self.order(qty="0.5")
        with self.assertRaises(ValueError):
            self.quote(asof=datetime(2026, 10, 27))


class CryptoOrderContractTests(unittest.TestCase):
    def valid(self, **changes):
        payload = {
            "symbol": "BTC/USD", "side": "buy", "type": "market",
            "time_in_force": "gtc", "qty": "0.0010",
            "client_order_id": "sf-crypto-contract-1",
        }
        payload.update(changes)
        return payload

    def check(self, payload, *, cash="100", reference="50000",
              rules=CRYPTO_RULES):
        return validate_crypto_buy_contract(
            payload, rules=rules, available_cash=D(cash),
            reference_price=D(reference))

    def test_documented_order_types_and_time_in_force_validate_offline(self):
        cases = [
            self.valid(type="market", time_in_force="gtc"),
            self.valid(type="limit", time_in_force="ioc",
                       limit_price="49000.00"),
            self.valid(type="stop_limit", time_in_force="gtc",
                       limit_price="51000.00", stop_price="50500.00"),
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                result = self.check(payload)
                self.assertEqual(result["type"], payload["type"])
                self.assertFalse(result["execution_evidence"])
                self.assertFalse(result["broker_submit_allowed"])

    def test_day_stop_market_and_bracket_oco_oto_fail_closed(self):
        cases = [
            self.valid(time_in_force="day"),
            self.valid(type="stop", stop_price="49000"),
            self.valid(order_class="bracket"),
            self.valid(take_profit={"limit_price": "60000"}),
            self.valid(oco=True),
            self.valid(oto=True),
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    self.check(payload)

    def test_qty_and_notional_are_mutually_exclusive_and_positive(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.check(self.valid(notional="50"))
        payload = self.valid()
        del payload["qty"]
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.check(payload)
        payload["notional"] = "50"
        result = self.check(payload)
        self.assertEqual(result["notional"], "50")
        self.assertEqual(result["estimated_gross"], "50")

    def test_asset_minimums_and_increments_are_required_and_enforced(self):
        bad_rules = [
            ("min_quantity", "0"), ("quantity_increment", "0"),
            ("min_notional", "0"), ("price_increment", "0"),
            ("taker_fee_fraction", "0"),
        ]
        values = {
            "min_quantity": D("0.0001"), "quantity_increment": D("0.0001"),
            "min_notional": D("1"), "price_increment": D("0.01"),
            "taker_fee_fraction": D("0.0025"),
        }
        for field, invalid in bad_rules:
            with self.subTest(field=field):
                changed = dict(values)
                changed[field] = D(invalid)
                with self.assertRaises(ValueError):
                    CryptoOrderRules(**changed)
        with self.assertRaisesRegex(ValueError, "below asset minimum"):
            self.check(self.valid(qty="0.00001"))
        with self.assertRaisesRegex(ValueError, "quantity violates"):
            self.check(self.valid(qty="0.00015"))
        with self.assertRaisesRegex(ValueError, "price violates"):
            self.check(self.valid(type="limit", limit_price="49000.001"))
        payload = self.valid()
        del payload["qty"]
        payload["notional"] = "0.99"
        with self.assertRaisesRegex(ValueError, "notional is below"):
            self.check(payload)

    def test_fee_is_included_before_cash_acceptance(self):
        payload = self.valid(qty="0.0020")
        with self.assertRaisesRegex(ValueError, "exceeds cash"):
            self.check(payload, cash="100")
        result = self.check(payload, cash="100.25")
        self.assertEqual(result["estimated_gross"], "100.0000")
        self.assertEqual(result["estimated_taker_fee"], "0.25000000")
        self.assertEqual(result["estimated_total_debit"], "100.25000000")

    def test_rejected_contract_never_mutates_paper_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            engine = PaperEngine(Path(temp) / "paper.sqlite3", D("100"),
                                 RiskPolicy(D("70"), D("100"), D("100")))
            before = engine.snapshot()
            with self.assertRaises(ValueError):
                self.check(self.valid(time_in_force="day"))
            self.assertEqual(engine.snapshot(), before)
            self.assertEqual(engine.orders(), [])


class CryptoAccountPreflightTests(unittest.TestCase):
    POLICY = AccountInventoryPolicy(D("500"), D("50"), 5)
    NOW = datetime(2026, 11, 25, 15, 0, 10, tzinfo=timezone.utc)

    def contract(self, **changes):
        value = {
            "symbol": "BTC/USD", "client_order_id": "sf-crypto-new-1",
            "estimated_total_debit": "100", "broker_submit_allowed": False,
            "execution_evidence": False,
        }
        value.update(changes)
        return value

    def snapshot(self, **changes):
        value = {
            "provider": "alpaca",
            "paper_base_url": "https://paper-api.alpaca.markets",
            "captured_at": "2026-11-25T15:00:05+00:00",
            "paper_endpoint_verified": True,
            "account_fenced": True,
            "positions_complete": True,
            "open_orders_complete": True,
            "account": {
                "status": "ACTIVE", "crypto_status": "PAPER_ONLY",
                "trading_blocked": False, "account_blocked": False,
                "trade_suspended_by_user": False, "multiplier": "1",
                "cash": "400", "buying_power": "400", "equity": "490",
                "last_equity": "500",
            },
            "positions": [
                {"symbol": "AAPL", "asset_class": "us_equity", "side": "long",
                 "qty": "1", "cost_basis": "100"},
                {"symbol": "ETH/USD", "asset_class": "crypto", "side": "long",
                 "qty": "0.1", "cost_basis": "50"},
            ],
            "open_orders": [
                {"id": "order-1", "client_order_id": "existing-1",
                 "symbol": "MSFT", "asset_class": "us_equity", "side": "buy",
                 "status": "new", "type": "limit", "qty": "1",
                 "notional": None, "limit_price": "75"},
            ],
        }
        value.update(changes)
        return value

    def check(self, snapshot=None, contract=None, policy=None):
        return validate_crypto_account_preflight(
            snapshot or self.snapshot(), contract=contract or self.contract(),
            policy=policy or self.POLICY, observed_at=self.NOW)

    def test_multi_asset_inventory_and_open_buy_are_reserved_offline(self):
        result = self.check()
        self.assertEqual(result["existing_positions"], 2)
        self.assertEqual(result["existing_exposure"], "150")
        self.assertEqual(result["reserved_open_buys"], "75")
        self.assertEqual(result["projected_exposure"], "325")
        self.assertFalse(result["broker_submit_allowed"])
        self.assertFalse(result["execution_evidence"])

    def test_incomplete_or_margin_like_account_snapshot_fails_closed(self):
        for snapshot in (
            self.snapshot(positions_complete=False),
            self.snapshot(account={**self.snapshot()["account"], "multiplier": "4"}),
            self.snapshot(account={**self.snapshot()["account"],
                                   "buying_power": "401"}),
        ):
            with self.subTest(snapshot=snapshot):
                with self.assertRaises(ValueError):
                    self.check(snapshot=snapshot)

    def test_short_duplicate_and_ambiguous_open_market_buy_fail_closed(self):
        short = self.snapshot()["positions"][:]
        short[0] = {**short[0], "side": "short"}
        duplicate = self.snapshot()["open_orders"][:]
        duplicate[0] = {**duplicate[0], "symbol": "BTC/USD"}
        market = self.snapshot()["open_orders"][:]
        market[0] = {**market[0], "type": "market", "limit_price": None}
        for snapshot in (
            self.snapshot(positions=short),
            self.snapshot(open_orders=duplicate),
            self.snapshot(open_orders=market),
        ):
            with self.subTest(snapshot=snapshot):
                with self.assertRaises(ValueError):
                    self.check(snapshot=snapshot)

    def test_daily_loss_position_count_cash_and_exposure_caps_block(self):
        loss_account = {**self.snapshot()["account"], "equity": "450"}
        tight_count = AccountInventoryPolicy(D("500"), D("50"), 2)
        tight_exposure = AccountInventoryPolicy(D("300"), D("50"), 5)
        for snapshot, contract, policy in (
            (self.snapshot(account=loss_account), None, None),
            (self.snapshot(), None, tight_count),
            (self.snapshot(), None, tight_exposure),
            (self.snapshot(), self.contract(estimated_total_debit="326"), None),
        ):
            with self.subTest(snapshot=snapshot, policy=policy):
                with self.assertRaises(ValueError):
                    self.check(snapshot=snapshot, contract=contract,
                               policy=policy)

    def test_stale_future_or_wrong_provider_snapshot_fails_closed(self):
        for snapshot in (
            self.snapshot(captured_at="2026-11-25T14:59:00Z"),
            self.snapshot(captured_at="2026-11-25T15:00:11Z"),
            self.snapshot(paper_base_url="https://api.alpaca.markets"),
        ):
            with self.subTest(snapshot=snapshot):
                with self.assertRaises(ValueError):
                    self.check(snapshot=snapshot)

    def test_option_open_buy_reserves_standard_contract_multiplier(self):
        option = [{
            "id": "option-order", "client_order_id": "option-existing",
            "symbol": "AAPL261218C00150000", "asset_class": "us_option",
            "side": "buy", "status": "new", "type": "limit", "qty": "1",
            "notional": None, "limit_price": "2",
        }]
        result = self.check(snapshot=self.snapshot(open_orders=option))
        self.assertEqual(result["reserved_open_buys"], "200")

    def test_open_sells_cannot_exceed_or_bypass_long_inventory(self):
        sell = {
            "id": "sell-order", "client_order_id": "sell-existing",
            "symbol": "AAPL", "asset_class": "us_equity", "side": "sell",
            "status": "new", "type": "limit", "qty": "1",
            "notional": None, "limit_price": "95",
        }
        result = self.check(snapshot=self.snapshot(open_orders=[sell]))
        self.assertEqual(result["reserved_open_buys"], "0")
        for orders in (
            [{**sell, "qty": "2"}],
            [sell, {**sell, "id": "sell-order-2",
                    "client_order_id": "sell-existing-2"}],
            [{**sell, "symbol": "MISSING"}],
            [{**sell, "qty": None, "notional": "95"}],
        ):
            with self.subTest(orders=orders):
                with self.assertRaises(ValueError):
                    self.check(snapshot=self.snapshot(open_orders=orders))

    def test_option_notional_buy_is_rejected(self):
        option = [{
            "id": "option-order", "client_order_id": "option-existing",
            "symbol": "AAPL261218C00150000", "asset_class": "us_option",
            "side": "buy", "status": "new", "type": "limit", "qty": None,
            "notional": "2", "limit_price": "2",
        }]
        with self.assertRaises(ValueError):
            self.check(snapshot=self.snapshot(open_orders=option))


class AlpacaInventoryNormalizerTests(unittest.TestCase):
    NOW = datetime(2026, 11, 25, 15, 0, 10, tzinfo=timezone.utc)

    def envelope(self, path, body, *, query=None, requested=0, received=1):
        base = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
        return {
            "method": "GET", "path": path, "query": query or {},
            "status_code": 200,
            "requested_at": (base + timedelta(seconds=requested)).isoformat(),
            "received_at": (base + timedelta(seconds=received)).isoformat(),
            "body": body,
        }

    def capture(self, **changes):
        account = {
            "status": "ACTIVE", "crypto_status": "ACTIVE",
            "trading_blocked": False, "account_blocked": False,
            "trade_suspended_by_user": False, "multiplier": "1",
            "cash": "400", "buying_power": "400", "equity": "500",
            "last_equity": "500", "account_number": "must-not-be-copied",
        }
        positions = [{
            "symbol": "AAPL", "asset_class": "us_equity", "side": "long",
            "qty": "1", "cost_basis": "100", "asset_id": "not-copied",
        }]
        orders = [{
            "id": "order-1", "client_order_id": "existing-1",
            "symbol": "MSFT", "asset_class": "us_equity", "side": "buy",
            "status": "new", "type": "limit", "qty": "1",
            "notional": None, "limit_price": "75", "legs": None,
        }]
        value = {
            "provider": "alpaca",
            "base_url": "https://paper-api.alpaca.markets",
            "account_before": self.envelope("/v2/account", account),
            "positions": self.envelope("/v2/positions", positions,
                                       requested=1, received=2),
            "open_orders": self.envelope(
                "/v2/orders", orders, requested=2, received=3,
                query={"status": "open", "limit": 500, "nested": False,
                       "direction": "asc"}),
            "account_after": self.envelope(
                "/v2/account", account, requested=3, received=4),
        }
        value.update(changes)
        return value

    def test_normalizes_exact_read_only_paper_capture_without_sensitive_fields(self):
        result = normalize_alpaca_inventory_capture(
            self.capture(), observed_at=self.NOW)
        self.assertEqual(result["provider"], "alpaca")
        self.assertTrue(result["account_fenced"])
        self.assertEqual(result["account"]["crypto_status"], "ACTIVE")
        self.assertNotIn("account_number", result["account"])
        self.assertNotIn("asset_id", result["positions"][0])
        self.assertNotIn("legs", result["open_orders"][0])
        validated = validate_crypto_account_preflight(
            result,
            contract=CryptoAccountPreflightTests().contract(),
            policy=CryptoAccountPreflightTests.POLICY,
            observed_at=self.NOW,
        )
        self.assertFalse(validated["broker_submit_allowed"])

    def test_live_host_write_method_bad_query_and_stale_capture_fail_closed(self):
        live = self.capture(base_url="https://api.alpaca.markets")
        write = self.capture()
        write["account_before"] = {
            **write["account_before"], "method": "POST"}
        query = self.capture()
        query["open_orders"] = {
            **query["open_orders"], "query": {"status": "closed"}}
        stale = self.capture()
        stale["open_orders"] = self.envelope(
            "/v2/orders", [], requested=2, received=3,
            query={"status": "open", "limit": 500, "nested": False,
                   "direction": "asc"})
        with self.assertRaises(ValueError):
            normalize_alpaca_inventory_capture(live, observed_at=self.NOW)
        with self.assertRaises(ValueError):
            normalize_alpaca_inventory_capture(write, observed_at=self.NOW)
        with self.assertRaises(ValueError):
            normalize_alpaca_inventory_capture(query, observed_at=self.NOW)
        with self.assertRaises(ValueError):
            normalize_alpaca_inventory_capture(
                stale, observed_at=self.NOW + timedelta(minutes=1))

    def test_full_order_page_slow_capture_and_missing_fields_fail_closed(self):
        full = self.capture()
        full["open_orders"] = {**full["open_orders"], "body": [
            {**full["open_orders"]["body"][0], "id": f"order-{index}",
             "client_order_id": f"client-{index}"}
            for index in range(500)
        ]}
        slow = self.capture()
        slow["open_orders"] = self.envelope(
            "/v2/orders", [], requested=2, received=20,
            query={"status": "open", "limit": 500, "nested": False,
                   "direction": "asc"})
        missing = self.capture()
        missing["account_before"] = {
            **missing["account_before"],
            "body": {name: value for name, value in missing["account_before"]["body"].items()
                     if name != "multiplier"},
        }
        for capture in (full, slow, missing):
            with self.subTest(capture=capture):
                with self.assertRaises(ValueError):
                    normalize_alpaca_inventory_capture(
                        capture, observed_at=self.NOW)

    def test_account_change_overlap_and_missing_fence_fail_closed(self):
        changed = self.capture()
        changed["account_after"] = {
            **changed["account_after"],
            "body": {**changed["account_after"]["body"], "cash": "399"},
        }
        overlap = self.capture()
        overlap["positions"] = {
            **overlap["positions"],
            "requested_at": "2026-11-25T15:00:00.500000+00:00",
        }
        missing = self.capture()
        del missing["account_after"]
        for capture in (changed, overlap, missing):
            with self.subTest(capture=capture):
                with self.assertRaises(ValueError):
                    normalize_alpaca_inventory_capture(
                        capture, observed_at=self.NOW)

    def test_downstream_preflight_requires_account_fence(self):
        result = normalize_alpaca_inventory_capture(
            self.capture(), observed_at=self.NOW)
        result["account_fenced"] = False
        with self.assertRaises(ValueError):
            validate_crypto_account_preflight(
                result,
                contract=CryptoAccountPreflightTests().contract(),
                policy=CryptoAccountPreflightTests.POLICY,
                observed_at=self.NOW,
            )


if __name__ == "__main__":
    unittest.main()
