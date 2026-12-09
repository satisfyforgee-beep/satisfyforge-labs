import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from research_controls import (
    compare_equity, journal_report, journal_sourced_round_trips,
    rank_markets, risk_matched_hold, size_long, stress_execution_costs,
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
