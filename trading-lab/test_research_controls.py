import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from research_controls import (
    audit_legacy_forward_qa, benchmark_coverage_report, compare_equity,
    journal_report,
    journal_sourced_execution_events, journal_sourced_round_trips,
    rank_markets, risk_matched_hold, size_long, stress_execution_costs,
    stress_execution_event_costs,
)

class ResearchControlsTests(unittest.TestCase):
    def args(self):
        return dict(equity=500,cash=500,exposure=0,symbol_exposure=0,reserved_cash=0,
                    price=100,stop_distance=5,quantity_step=".01",inventory_verified=True)
    def test_risk_budget(self):
        r=size_long(**self.args())
        self.assertGreater(Decimal(r["quantity"]),0)
        self.assertLessEqual(Decimal(r["modeled_risk"]),Decimal("2.5"))
        self.assertFalse(r["broker_submit_allowed"])
    def test_unknown_inventory_and_loss(self):
        for change in [dict(inventory_verified=False),dict(daily_loss=5),dict(weekly_loss=15),
                       dict(drawdown=".05"),dict(cash=1000),dict(price="NaN"),dict(reserved_cash=501)]:
            self.assertEqual(size_long(**(self.args()|change))["quantity"],"0")
    def test_exposure_and_reservations(self):
        r=size_long(**(self.args()|dict(cash=100,exposure=400,symbol_exposure=250)))
        self.assertEqual(r["quantity"],"0")
        r=size_long(**(self.args()|dict(reserved_cash=499)))
        self.assertLessEqual(Decimal(r.get("modeled_debit",0)),1)
    def test_scan(self):
        now=datetime(2026,1,1,tzinfo=timezone.utc)
        bars=[]
        for i in range(101):
            t=now-timedelta(days=100-i)
            p=100+i+(i%3)*.2
            bars.append(dict(close_at=t,available_at=t,open=p,high=p+1,low=p-1,close=p))
        result=rank_markets([dict(symbol="AAA",verified=True,source="fixture",bars=bars),
                             dict(symbol="BBB",verified=False,source="fixture",bars=bars)],cutoff=now)
        self.assertEqual(result["ranked"][0]["symbol"],"AAA")
        self.assertEqual(len(result["rejected"]),1)
        self.assertFalse(result["broker_submit_allowed"])
        bars[-1]["available_at"]=now+timedelta(seconds=1)
        self.assertFalse(rank_markets([dict(symbol="AAA",verified=True,source="fixture",bars=bars)],cutoff=now)["ranked"])
    def test_compare(self):
        rows=[dict(time="2026-01-01T00:00:00Z",equity=500,hold_equity=500),
              dict(time="2026-01-02T00:00:00Z",equity=550,hold_equity=600),
              dict(time="2026-01-03T00:00:00Z",equity=495,hold_equity=500)]
        r=compare_equity(rows)
        self.assertEqual(Decimal(r["strategy"]["drawdown"]),Decimal(".1"))
        self.assertEqual(Decimal(r["cash"]["return"]),0)
        self.assertEqual(Decimal(r["allocation_matched_hold"]["drawdown"]),Decimal(1)-Decimal(500)/550)
        with self.assertRaises(ValueError): compare_equity(rows+[rows[-1]])
    def test_frozen_calibration(self):
        t=datetime(2026,1,1,tzinfo=timezone.utc)
        rows=[dict(time=t+timedelta(days=i),equity=e,hold_equity=h) for i,(e,h) in enumerate(
              [(500,500),(510,530),(505,510),(520,550),(515,540),(530,590)])]
        r=risk_matched_hold(rows,3)
        self.assertEqual(r["start"],rows[3]["time"].isoformat())
        self.assertLessEqual(Decimal(r["allocation"]),1)
        rows[-1]["equity"]=300
        self.assertEqual(risk_matched_hold(rows,3)["allocation"],r["allocation"])
    def journal_rows(self):
        return [
            dict(
                client_id="entry", status="FILLED", symbol="AAA",
                asset="equity", side="buy", quantity="2", multiplier="1",
                timestamp="2026-01-01T14:30:10Z", quote_asof="2026-01-01T14:30:05Z",
                quote_bid="99", quote_ask="100", fill_price="100", fee="0",
                quote_source="captured entry", quote_delayed=0,
            ),
            dict(
                client_id="exit", status="FILLED", symbol="AAA",
                asset="equity", side="sell", quantity="2", multiplier="1",
                timestamp="2026-01-01T15:30:10Z", quote_asof="2026-01-01T15:30:05Z",
                quote_bid="104", quote_ask="105", fill_price="104", fee="0",
                quote_source="captured exit", quote_delayed=0,
            ),
        ]

    def journal_export(self, rows):
        class Engine:
            def orders(self):
                return rows
        return journal_sourced_round_trips(Engine())

    def test_journal_round_trips_feed_cost_stress_without_invented_marks(self):
        exported = self.journal_export(self.journal_rows())
        self.assertEqual(exported["status"], "READY")
        self.assertEqual(exported["round_trip_count"], 1)
        report = stress_execution_costs(
            exported["round_trips"],
            [dict(name="base", fee_bps=0, slippage_bps=0)],
            initial_cash=500,
        )
        self.assertEqual(report["trade_count"], 1)
        self.assertEqual(report["scenarios"][0]["net_pnl"], "8")
        self.assertFalse(exported["broker_submit_allowed"])

    def test_journal_round_trip_export_excludes_final_open_position(self):
        rows = self.journal_rows() + [
            {**self.journal_rows()[0], "client_id": "still-open",
             "symbol": "BBB", "timestamp": "2026-01-02T14:30:10Z",
             "quote_asof": "2026-01-02T14:30:05Z"},
        ]
        exported = self.journal_export(rows)
        self.assertEqual(exported["status"], "READY_WITH_OPEN_POSITION_EXCLUDED")
        self.assertEqual(exported["round_trip_count"], 1)
        self.assertTrue(exported["open_position_excluded"])

    def test_journal_round_trip_export_fails_closed_on_unsafe_evidence(self):
        cases = []
        delayed = self.journal_rows()
        delayed[0]["quote_delayed"] = 1
        cases.append(delayed)
        missing_multiplier = self.journal_rows()
        missing_multiplier[0]["multiplier"] = None
        cases.append(missing_multiplier)
        partial_exit = self.journal_rows()
        partial_exit[1]["quantity"] = "1"
        cases.append(partial_exit)
        overlap = [self.journal_rows()[0],
                   {**self.journal_rows()[0], "client_id": "second-entry",
                    "symbol": "BBB", "timestamp": "2026-01-01T14:40:10Z",
                    "quote_asof": "2026-01-01T14:40:05Z"}]
        cases.append(overlap)
        for rows in cases:
            with self.subTest(rows=rows):
                exported = self.journal_export(rows)
                self.assertEqual(exported["status"], "BLOCKED_UNSAFE_JOURNAL")
                self.assertEqual(exported["round_trips"], [])
                self.assertTrue(exported["blockers"])

    def portfolio_rows(self):
        rows = [
            ("stock-entry", "AAA", "equity", "buy", "2", "1",
             "99", "100", "100", "0"),
            ("option-entry", "AAA261218C00100000", "option", "buy", "1", "100",
             ".48", ".50", ".50", ".65"),
            ("stock-partial", "AAA", "equity", "sell", "1", "1",
             "104", "105", "104", "0"),
            ("option-exit", "AAA261218C00100000", "option", "sell", "1", "100",
             ".40", ".42", ".40", ".65"),
            ("stock-exit", "AAA", "equity", "sell", "1", "1",
             "105", "106", "105", "0"),
        ]
        result = []
        start = datetime(2026, 1, 1, 14, 30, 10, tzinfo=timezone.utc)
        for index, (client_id, symbol, asset, side, quantity, multiplier,
                    bid, ask, fill, fee) in enumerate(rows):
            executed = start + timedelta(minutes=index * 10)
            quoted = executed - timedelta(seconds=5)
            result.append(dict(
                client_id=client_id, status="FILLED", symbol=symbol,
                asset=asset, side=side, quantity=quantity,
                multiplier=multiplier,
                timestamp=executed.isoformat(),
                quote_asof=quoted.isoformat(),
                quote_bid=bid, quote_ask=ask, fill_price=fill, fee=fee,
                quote_source="captured fixture", quote_delayed=0,
            ))
        return result

    def event_export(self, rows):
        class Engine:
            def orders(self):
                return rows
        return journal_sourced_execution_events(Engine())

    def test_portfolio_event_replay_handles_overlap_partial_exit_and_option_fee(self):
        exported = self.event_export(self.portfolio_rows())
        self.assertEqual(exported["status"], "READY_CLOSED_BOOK")
        self.assertEqual(exported["event_count"], 5)
        report = stress_execution_event_costs(
            exported["events"],
            [
                dict(name="captured", fee_bps=0, slippage_bps=0),
                dict(name="stressed", fee_bps=10, slippage_bps=25),
            ],
            initial_cash=500,
        )
        captured, stressed = report["scenarios"]
        self.assertEqual(captured["status"], "COMPLETE")
        self.assertEqual(Decimal(captured["gross_pnl_before_costs"]), Decimal("-1"))
        self.assertEqual(Decimal(captured["captured_fees"]), Decimal("1.30"))
        self.assertEqual(Decimal(captured["net_pnl"]), Decimal("-2.30"))
        self.assertEqual(captured["processed_event_count"], 5)
        self.assertLess(
            Decimal(stressed["net_pnl"]), Decimal(captured["net_pnl"])
        )
        self.assertFalse(report["broker_submit_allowed"])

    def test_portfolio_event_replay_never_marks_open_inventory(self):
        exported = self.event_export(self.portfolio_rows()[:-1])
        self.assertEqual(exported["status"], "READY_OPEN_POSITIONS_UNMARKED")
        self.assertEqual(len(exported["open_positions"]), 1)
        result = stress_execution_event_costs(
            exported["events"],
            [dict(name="captured", fee_bps=0, slippage_bps=0)],
            initial_cash=500,
        )["scenarios"][0]
        self.assertEqual(result["status"], "OPEN_POSITIONS_UNMARKED")
        self.assertNotIn("net_pnl", result)
        self.assertNotIn("net_return", result)

    def test_portfolio_event_export_fails_closed_on_bad_journal(self):
        cases = []
        oversell = self.portfolio_rows()
        oversell[-1]["quantity"] = "2"
        cases.append(oversell)
        negative_fee = self.portfolio_rows()
        negative_fee[0]["fee"] = "-1"
        cases.append(negative_fee)
        delayed = self.portfolio_rows()
        delayed[0]["quote_delayed"] = 1
        cases.append(delayed)
        duplicate = self.portfolio_rows()
        duplicate[1]["client_id"] = duplicate[0]["client_id"]
        cases.append(duplicate)
        out_of_order = self.portfolio_rows()
        out_of_order[1]["timestamp"] = "2026-01-01T14:20:10Z"
        out_of_order[1]["quote_asof"] = "2026-01-01T14:20:05Z"
        cases.append(out_of_order)
        for rows in cases:
            with self.subTest(rows=rows):
                exported = self.event_export(rows)
                self.assertEqual(exported["status"], "BLOCKED_UNSAFE_JOURNAL")
                self.assertEqual(exported["events"], [])
                self.assertTrue(exported["blockers"])

    def test_portfolio_event_stress_stops_on_cash_or_inventory_mismatch(self):
        events = self.event_export(self.portfolio_rows())["events"]
        cash = stress_execution_event_costs(
            events,
            [dict(name="too-small", fee_bps=0, slippage_bps=0)],
            initial_cash=50,
        )["scenarios"][0]
        self.assertEqual(cash["status"], "INSUFFICIENT_CASH")
        self.assertEqual(cash["processed_event_count"], 0)
        self.assertNotIn("net_pnl", cash)

        unmatched = stress_execution_event_costs(
            [events[2]],
            [dict(name="base", fee_bps=0, slippage_bps=0)],
            initial_cash=500,
        )["scenarios"][0]
        self.assertEqual(unmatched["status"], "INVENTORY_MISMATCH")
        self.assertNotIn("net_pnl", unmatched)

        invalid = [dict(event) for event in events]
        invalid[0]["fill"] = "99.50"
        with self.assertRaisesRegex(ValueError, "executable"):
            stress_execution_event_costs(
                invalid,
                [dict(name="base", fee_bps=0, slippage_bps=0)],
                initial_cash=500,
            )

    def legacy_forward_document(self):
        return {
            "version": 1,
            "initial_cash": "150.00",
            "cash": "150.36",
            "entries": 2,
            "positions": {},
            "events": [
                {
                    "action": "BUY", "symbol": "AAA", "quantity": 1,
                    "virtual_price": "10.00", "fee": "0.01",
                    "virtual_debit": "10.01", "policy": {"test": True},
                    "checked_at": "2026-10-27T14:00:00Z",
                    "quote_at": "2026-10-27T13:45:00Z",
                    "simulated_not_broker_fill": True,
                },
                {
                    "action": "BUY", "symbol": "BBB", "quantity": 1,
                    "virtual_price": "20.00", "fee": "0.01",
                    "virtual_debit": "20.01", "policy": {"test": True},
                    "checked_at": "2026-10-27T14:00:00Z",
                    "quote_at": "2026-10-27T13:45:00Z",
                    "simulated_not_broker_fill": True,
                },
                {
                    "action": "SELL", "symbol": "AAA", "quantity": 1,
                    "virtual_price": "10.50", "fee": "0.01",
                    "realized_pnl": "0.48", "reason": "TARGET",
                    "checked_at": "2026-10-27T16:00:00Z",
                    "quote_at": "2026-10-27T15:45:00Z",
                    "simulated_not_broker_fill": True,
                },
                {
                    "action": "SELL", "symbol": "BBB", "quantity": 1,
                    "virtual_price": "19.90", "fee": "0.01",
                    "realized_pnl": "-0.12", "reason": "SESSION_END",
                    "checked_at": "2026-10-27T19:50:00Z",
                    "quote_at": "2026-10-27T19:35:00Z",
                    "simulated_not_broker_fill": True,
                },
            ],
        }

    def test_legacy_forward_audit_reconciles_cash_fees_and_fills(self):
        report = audit_legacy_forward_qa(self.legacy_forward_document())
        self.assertEqual(
            report["status"], "ACCOUNTING_VERIFIED_BENCHMARKS_MISSING")
        self.assertEqual(report["simulated_fill_count"], 4)
        self.assertEqual(report["closed_round_trip_count"], 2)
        self.assertEqual(Decimal(report["final_cash"]), Decimal("150.36"))
        self.assertEqual(Decimal(report["net_simulated_pnl"]), Decimal(".36"))
        self.assertEqual(
            Decimal(report["net_simulated_return"]), Decimal(".0024"))
        self.assertEqual(Decimal(report["total_captured_fees"]), Decimal(".04"))
        self.assertEqual(report["broker_paper_fill_count"], 0)
        self.assertEqual(
            report["benchmarks"]["buy_hold"]["status"],
            "MISSING_INDEPENDENT_ALIGNED_MARKS")
        self.assertFalse(report["alpha_claim_allowed"])

    def test_legacy_forward_audit_fails_closed_on_tampering(self):
        cases = []
        wrong_cash = self.legacy_forward_document()
        wrong_cash["cash"] = "151"
        cases.append(("FINAL_CASH_MISMATCH", wrong_cash))
        future_quote = self.legacy_forward_document()
        future_quote["events"][0]["quote_at"] = "2026-10-27T14:00:01Z"
        cases.append(("INVALID_EVENT_ORDER_OR_PROVENANCE", future_quote))
        fake_broker_fill = self.legacy_forward_document()
        fake_broker_fill["events"][0]["simulated_not_broker_fill"] = False
        cases.append(("INVALID_EVENT_ORDER_OR_PROVENANCE", fake_broker_fill))
        wrong_pnl = self.legacy_forward_document()
        wrong_pnl["events"][-1]["realized_pnl"] = "9"
        cases.append(("REALIZED_PNL_MISMATCH", wrong_pnl))
        for reason, document in cases:
            with self.subTest(reason=reason):
                report = audit_legacy_forward_qa(document)
                self.assertEqual(report["status"], "BLOCKED_UNSAFE_LEGACY_LEDGER")
                self.assertEqual(report["blocker"], reason)
                self.assertNotIn("net_simulated_pnl", report)

    def test_legacy_forward_audit_withholds_open_inventory_results(self):
        document = self.legacy_forward_document()
        document["events"] = document["events"][:-1]
        document["cash"] = "130.47"
        document["positions"] = {"BBB": {"quantity": 1}}
        report = audit_legacy_forward_qa(document)
        self.assertEqual(report["status"], "OPEN_POSITIONS_UNMARKED")
        self.assertEqual(report["simulated_fill_count"], 3)
        self.assertNotIn("net_simulated_pnl", report)
        self.assertNotIn("net_simulated_return", report)
        self.assertFalse(report["alpha_claim_allowed"])

    def benchmark_execution(self):
        return {
            "trade_id": "AAA-1",
            "symbol": "AAA",
            "opened_at": "2026-01-01T14:30:10Z",
            "closed_at": "2026-01-01T15:30:10Z",
            "entry_quote_at": "2026-01-01T14:30:05Z",
            "exit_quote_at": "2026-01-01T15:30:05Z",
            "entry_provider": "paper-feed",
            "exit_provider": "paper-feed",
            "quantity": "1",
            "entry_price": "100",
            "exit_price": "105",
            "fee_bps": "10",
            "slippage_bps": "5",
            "exposure_fraction": ".5",
            "cost_model_verified": True,
            "quote_delayed": False,
        }

    def benchmark_mark(self):
        return {
            "trade_id": "AAA-1",
            "symbol": "AAA",
            "opened_at": "2026-01-01T14:30:10Z",
            "closed_at": "2026-01-01T15:30:10Z",
            "start_mark_at": "2026-01-01T14:30:05Z",
            "end_mark_at": "2026-01-01T15:30:05Z",
            "start_available_at": "2026-01-01T14:30:07Z",
            "end_available_at": "2026-01-01T15:30:07Z",
            "start_ask": "100",
            "end_bid": "103",
            "fee_bps": "10",
            "slippage_bps": "5",
            "exposure_fraction": ".5",
            "provider": "independent-feed",
            "source": "fixture://independent-feed/AAA",
            "independently_verified": True,
            "quote_delayed": False,
            "cost_model_verified": True,
        }

    def test_synthetic_prospective_fixture_exercises_external_contract(self):
        path = (
            Path(__file__).with_name("fixtures")
            / "prospective_benchmark_observation.synthetic.json"
        )
        fixture = json.loads(path.read_text())
        self.assertIs(fixture["synthetic_fixture"], True)
        self.assertIn("Fictional integration fixture", fixture["warning"])
        self.assertTrue(all(
            row["entry_provider"].startswith("SYNTHETIC_")
            and row["exit_provider"].startswith("SYNTHETIC_")
            for row in fixture["executions"]
        ))
        self.assertTrue(all(
            row["provider"].startswith("SYNTHETIC_")
            and row["source"].startswith("synthetic://")
            for row in fixture["benchmark_marks"]
        ))
        report = benchmark_coverage_report(
            fixture["executions"], fixture["benchmark_marks"])
        self.assertEqual(report["status"], "BENCHMARK_COVERAGE_VERIFIED")
        self.assertTrue(report["benchmark_comparison_allowed"])
        self.assertFalse(report["alpha_claim_allowed"])
        self.assertFalse(report["broker_submit_allowed"])

    def test_benchmark_coverage_allows_only_matched_independent_periods(self):
        report = benchmark_coverage_report(
            [self.benchmark_execution()], [self.benchmark_mark()])
        self.assertEqual(report["status"], "BENCHMARK_COVERAGE_VERIFIED")
        self.assertTrue(report["benchmark_comparison_allowed"])
        self.assertEqual(report["covered_period_count"], 1)
        self.assertFalse(report["alpha_claim_allowed"])
        self.assertGreater(
            Decimal(report["comparisons"][0]["difference"]), Decimal(0))

    def test_benchmark_coverage_blocks_provenance_freshness_and_lookahead(self):
        cases = []

        missing_provider = self.benchmark_execution()
        missing_provider["entry_provider"] = ""
        cases.append((
            missing_provider, self.benchmark_mark(),
            "MISSING_EXECUTION_PROVIDER_IDENTITY",
        ))

        delayed_execution = self.benchmark_execution()
        delayed_execution["quote_delayed"] = True
        cases.append((
            delayed_execution, self.benchmark_mark(),
            "DELAYED_EXECUTION_QUOTE",
        ))

        stale_execution = self.benchmark_execution()
        stale_execution["entry_quote_at"] = "2026-01-01T14:28:00Z"
        cases.append((
            stale_execution, self.benchmark_mark(),
            "STALE_OR_DELAYED_EXECUTION_QUOTE",
        ))

        future_execution = self.benchmark_execution()
        future_execution["exit_quote_at"] = "2026-01-01T15:30:11Z"
        cases.append((
            future_execution, self.benchmark_mark(),
            "FUTURE_EXECUTION_QUOTE",
        ))

        delayed_mark = self.benchmark_mark()
        delayed_mark["quote_delayed"] = True
        cases.append((
            self.benchmark_execution(), delayed_mark,
            "DELAYED_BENCHMARK_MARK",
        ))

        fabricated_mark = self.benchmark_mark()
        fabricated_mark["independently_verified"] = False
        cases.append((
            self.benchmark_execution(), fabricated_mark,
            "UNVERIFIED_OR_FABRICATED_BENCHMARK",
        ))

        unmatched_period = self.benchmark_mark()
        unmatched_period["closed_at"] = "2026-01-01T15:31:10Z"
        cases.append((
            self.benchmark_execution(), unmatched_period,
            "UNMATCHED_BENCHMARK_PERIOD",
        ))

        lookahead = self.benchmark_mark()
        lookahead["start_available_at"] = "2026-01-01T14:30:11Z"
        cases.append((
            self.benchmark_execution(), lookahead,
            "LOOKAHEAD_BENCHMARK_AVAILABILITY",
        ))

        for execution, mark, reason in cases:
            with self.subTest(reason=reason):
                report = benchmark_coverage_report([execution], [mark])
                self.assertEqual(
                    report["status"], "BLOCKED_BENCHMARK_COVERAGE")
                self.assertFalse(report["benchmark_comparison_allowed"])
                self.assertFalse(report["alpha_claim_allowed"])
                self.assertIn(
                    reason, [item["reason"] for item in report["blockers"]])
                self.assertNotIn("comparisons", report)

    def test_benchmark_coverage_blocks_missing_marks_costs_and_exposure(self):
        missing = benchmark_coverage_report(
            [self.benchmark_execution()], [])
        self.assertIn(
            "MISSING_ALIGNED_BENCHMARK",
            [item["reason"] for item in missing["blockers"]],
        )

        wrong_costs = self.benchmark_mark()
        wrong_costs["fee_bps"] = "11"
        costs = benchmark_coverage_report(
            [self.benchmark_execution()], [wrong_costs])
        self.assertIn(
            "UNMATCHED_COST_ASSUMPTIONS",
            [item["reason"] for item in costs["blockers"]],
        )

        wrong_exposure = self.benchmark_mark()
        wrong_exposure["exposure_fraction"] = ".6"
        exposure = benchmark_coverage_report(
            [self.benchmark_execution()], [wrong_exposure])
        self.assertIn(
            "UNMATCHED_EXPOSURE",
            [item["reason"] for item in exposure["blockers"]],
        )

    def cost_trades(self):
        return [
            dict(
                trade_id="one", symbol="AAA",
                opened_at="2026-01-01T14:30:00Z",
                closed_at="2026-01-01T15:30:00Z",
                quantity="2", entry_bid="99", entry_ask="100",
                exit_bid="104", exit_ask="105", source="captured fixture",
            ),
            dict(
                trade_id="two", symbol="BBB",
                opened_at="2026-01-02T14:30:00Z",
                closed_at="2026-01-02T15:30:00Z",
                quantity="1", entry_bid="99", entry_ask="100",
                exit_bid="95", exit_ask="96", source="captured fixture",
            ),
        ]

    def test_execution_cost_stress_uses_executable_sides(self):
        report = stress_execution_costs(
            self.cost_trades(),
            [
                dict(name="spread_only", fee_bps=0, slippage_bps=0),
                dict(name="stressed", fee_bps=10, slippage_bps=25),
            ],
            initial_cash=500,
        )
        baseline, stressed = report["scenarios"]
        self.assertEqual(baseline["gross_pnl_before_added_costs"], "3")
        self.assertEqual(baseline["net_pnl"], "3")
        self.assertGreater(
            Decimal(stressed["added_execution_cost"]),
            Decimal(baseline["added_execution_cost"]),
        )
        self.assertLess(
            Decimal(stressed["net_pnl"]),
            Decimal(baseline["net_pnl"]),
        )
        self.assertEqual(stressed["completed_trade_count"], 2)
        self.assertFalse(report["broker_submit_allowed"])

    def test_execution_cost_stress_fails_closed(self):
        report = stress_execution_costs(
            self.cost_trades(),
            [dict(name="too_large", fee_bps=10, slippage_bps=5)],
            initial_cash=50,
        )
        scenario = report["scenarios"][0]
        self.assertEqual(scenario["status"], "INSUFFICIENT_CASH")
        self.assertEqual(scenario["completed_trade_count"], 0)
        self.assertNotIn("net_pnl", scenario)

        invalid = self.cost_trades()
        invalid[1]["opened_at"] = "2026-01-01T15:00:00Z"
        with self.assertRaisesRegex(ValueError, "overlapping"):
            stress_execution_costs(
                invalid,
                [dict(name="base", fee_bps=0, slippage_bps=0)],
                initial_cash=500,
            )

        crossed = self.cost_trades()
        crossed[0]["entry_bid"] = "101"
        with self.assertRaisesRegex(ValueError, "quote evidence"):
            stress_execution_costs(
                crossed,
                [dict(name="base", fee_bps=0, slippage_bps=0)],
                initial_cash=500,
            )

    def test_journal(self):
        class Engine:
            def orders(self):
                return [dict(client_id="one",status="FILLED",fee="1",realized_pnl="3"),
                        dict(client_id="two",status="REJECTED",reason="cash")]
        r=journal_report(Engine(),[])
        self.assertEqual(r["fees"],"1")
        self.assertEqual(r["realized_pnl"],"3")
        self.assertIsNone(r["valuation_report"])
        self.assertEqual(len(r["rejected_orders"]),1)

if __name__=="__main__":
    unittest.main()
