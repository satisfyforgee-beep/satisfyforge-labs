import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from unittest import mock

from alpaca_inventory_probe import (
    append_sanitized_observation,
    audit_sanitized_journal,
    build_provider_health_alert,
    check_alpaca_inventory,
    record_provider_health_alert_decision,
    summarize_sanitized_observation_history,
)


class AlpacaInventoryProbeTests(unittest.TestCase):
    START = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)

    @staticmethod
    def account(*, multiplier="1"):
        return {
            "id": "private-account-id",
            "account_number": "private-account-number",
            "status": "ACTIVE",
            "crypto_status": "ACTIVE",
            "trading_blocked": False,
            "account_blocked": False,
            "trade_suspended_by_user": False,
            "multiplier": multiplier,
            "cash": "543.21",
            "buying_power": "543.21",
            "equity": "543.21",
            "last_equity": "543.21",
        }

    def clock(self):
        ticks = iter(
            self.START + timedelta(milliseconds=250 * index)
            for index in range(9)
        )
        return lambda: next(ticks)

    def test_no_network_mode_reads_no_credentials_or_provider(self):
        with mock.patch("alpaca_inventory_probe.load_credentials") as load:
            result = check_alpaca_inventory(
                network=False,
                allow_keychain=True,
                transport=lambda request: self.fail("unexpected GET"),
            )
        load.assert_not_called()
        self.assertEqual(result["inventory_status"], "NOT_ATTEMPTED")
        self.assertFalse(result["network_attempted"])
        self.assertFalse(result["keychain_opted_in"])
        self.assertFalse(result["broker_order_submission_enabled"])

    def test_missing_or_partial_credentials_make_no_provider_request(self):
        cases = (
            (None, None, "MISSING_CREDENTIAL"),
            ("key", None, "INCOMPLETE_CREDENTIAL_PAIR"),
            (None, "secret", "INCOMPLETE_CREDENTIAL_PAIR"),
        )
        for key, secret, expected in cases:
            with self.subTest(expected=expected), mock.patch(
                    "alpaca_inventory_probe.load_credentials",
                    return_value={
                        "TRADIER_SANDBOX_TOKEN": None,
                        "ALPACA_PAPER_KEY": key,
                        "ALPACA_PAPER_SECRET": secret,
                    }):
                result = check_alpaca_inventory(
                    network=True,
                    transport=lambda request: self.fail("unexpected GET"),
                )
            self.assertEqual(result["inventory_status"], expected)

    def test_fenced_report_exposes_only_counts_and_safety_state(self):
        requests = []
        account = self.account()
        positions = [{
            "symbol": "PRIVATE-SYMBOL",
            "asset_class": "us_equity",
            "side": "long",
            "qty": "1",
            "cost_basis": "100",
            "asset_id": "private-asset-id",
        }]
        orders = [{
            "id": "private-order-id",
            "client_order_id": "private-client-order-id",
            "symbol": "PRIVATE-ORDER-SYMBOL",
            "asset_class": "us_equity",
            "side": "buy",
            "status": "new",
            "type": "limit",
            "qty": "1",
            "notional": None,
            "limit_price": "876.54",
        }]

        def transport(request):
            requests.append(request)
            if request.full_url.endswith("/v2/positions"):
                return positions
            if "/v2/orders?" in request.full_url:
                return orders
            return account

        credentials = {
            "TRADIER_SANDBOX_TOKEN": None,
            "ALPACA_PAPER_KEY": "private-key",
            "ALPACA_PAPER_SECRET": "private-secret",
        }
        with mock.patch(
                "alpaca_inventory_probe.load_credentials",
                return_value=credentials):
            result = check_alpaca_inventory(
                network=True,
                allow_keychain=True,
                transport=transport,
                clock=self.clock(),
            )

        self.assertEqual(result["inventory_status"], "FENCED")
        self.assertEqual(result["cash_only_eligibility"], "REVIEW_REQUIRED")
        self.assertEqual(result["position_count"], 1)
        self.assertEqual(result["open_order_count"], 1)
        self.assertEqual(len(requests), 4)
        self.assertTrue(all(request.get_method() == "GET" for request in requests))
        self.assertTrue(all(
            request.full_url.startswith("https://paper-api.alpaca.markets/")
            for request in requests
        ))
        printed = json.dumps(result)
        for private in (
                "private-key", "private-secret", "private-account-id",
                "private-account-number", "PRIVATE-SYMBOL",
                "private-order-id", "private-client-order-id", "543.21",
                "876.54"):
            self.assertNotIn(private, printed)
        self.assertFalse(result["raw_provider_data_displayed"])
        self.assertFalse(result["live_money_enabled"])

    def test_margin_or_short_exposure_blocks_cash_only_eligibility(self):
        for multiplier, side in (("4", "long"), ("1", "short")):
            with self.subTest(multiplier=multiplier, side=side):
                account = self.account(multiplier=multiplier)

                def transport(request):
                    if request.full_url.endswith("/v2/positions"):
                        return [{
                            "symbol": "PRIVATE", "asset_class": "us_equity",
                            "side": side, "qty": "1", "cost_basis": "100",
                        }]
                    if "/v2/orders?" in request.full_url:
                        return []
                    return account

                with mock.patch(
                        "alpaca_inventory_probe.load_credentials",
                        return_value={
                            "TRADIER_SANDBOX_TOKEN": None,
                            "ALPACA_PAPER_KEY": "key",
                            "ALPACA_PAPER_SECRET": "secret",
                        }):
                    result = check_alpaca_inventory(
                        network=True,
                        transport=transport,
                        clock=self.clock(),
                    )
                self.assertEqual(result["inventory_status"], "FENCED")
                self.assertEqual(result["cash_only_eligibility"], "BLOCKED")

    def test_provider_and_capture_failures_are_sanitized(self):
        credentials = {
            "TRADIER_SANDBOX_TOKEN": None,
            "ALPACA_PAPER_KEY": "private-key",
            "ALPACA_PAPER_SECRET": "private-secret",
        }

        def denied(request):
            raise HTTPError(
                request.full_url, 401, "private provider message", {},
                io.BytesIO(b"private response body"),
            )

        def malformed(request):
            if request.full_url.endswith("/v2/positions"):
                return {"not": "a list"}
            if "/v2/orders?" in request.full_url:
                return []
            return self.account()

        with mock.patch(
                "alpaca_inventory_probe.load_credentials",
                return_value=credentials):
            auth = check_alpaca_inventory(
                network=True, transport=denied, clock=self.clock())
            bad = check_alpaca_inventory(
                network=True, transport=malformed, clock=self.clock())
        self.assertEqual(auth["inventory_status"], "AUTH_FAILED")
        self.assertEqual(bad["inventory_status"], "HALT_INVENTORY_UNVERIFIED")
        printed = json.dumps({"auth": auth, "bad": bad})
        self.assertNotIn("private provider message", printed)
        self.assertNotIn("private response body", printed)
        self.assertNotIn("private-key", printed)

    def test_sanitized_journal_is_private_durable_and_deduplicated(self):
        report = check_alpaca_inventory(network=False)
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            first = append_sanitized_observation(report, journal)
            second = append_sanitized_observation(report, journal)
            self.assertEqual(first["status"], "APPENDED")
            self.assertEqual(second["status"], "DUPLICATE_NOT_APPENDED")
            self.assertEqual(first["observation_id"], second["observation_id"])
            self.assertFalse(first["raw_provider_data_persisted"])
            self.assertEqual(stat.S_IMODE(os.stat(journal).st_mode), 0o600)
            with open(journal, encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["report"], report)

    def test_journal_rejects_unsafe_reports_symlinks_and_malformed_history(self):
        report = check_alpaca_inventory(network=False)
        unsafe = {**report, "broker_order_submission_enabled": True}
        injected = {**report, "account_id": "private"}
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            with self.assertRaises(ValueError):
                append_sanitized_observation(unsafe, journal)
            with self.assertRaises(ValueError):
                append_sanitized_observation(injected, journal)

            target = os.path.join(directory, "target.jsonl")
            link = os.path.join(directory, "link.jsonl")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("")
            os.symlink(target, link)
            with self.assertRaises(ValueError):
                append_sanitized_observation(report, link)

            with open(journal, "w", encoding="utf-8") as handle:
                handle.write("not-json\n")
            with self.assertRaises(ValueError):
                append_sanitized_observation(report, journal)
            with open(journal, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "not-json\n")

    def test_journal_audit_distinguishes_fresh_stale_and_unfenced(self):
        fresh = {
            **check_alpaca_inventory(network=False),
            "network_attempted": True,
            "inventory_status": "FENCED",
            "cash_only_eligibility": "REVIEW_REQUIRED",
            "position_count": 0,
            "open_order_count": 0,
            "captured_at": self.START.isoformat(),
        }
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(fresh, journal)
            current = audit_sanitized_journal(
                journal,
                observed_at=self.START + timedelta(minutes=10),
                max_age=timedelta(minutes=30),
            )
            stale = audit_sanitized_journal(
                journal,
                observed_at=self.START + timedelta(hours=1),
                max_age=timedelta(minutes=30),
            )
            self.assertEqual(current["status"], "FRESH_FENCED")
            self.assertEqual(stale["status"], "STALE_FENCED")
            self.assertFalse(current["broker_order_submission_enabled"])

            failure = check_alpaca_inventory(network=False)
            append_sanitized_observation(failure, journal)
            latest = audit_sanitized_journal(
                journal,
                observed_at=self.START + timedelta(minutes=11),
                max_age=timedelta(minutes=30),
            )
            self.assertEqual(latest["status"], "LATEST_NOT_FENCED")
            self.assertEqual(latest["latest_inventory_status"], "NOT_ATTEMPTED")

    def test_journal_audit_rejects_tampering_permissions_and_time_regression(self):
        def report(at):
            return {
                **check_alpaca_inventory(network=False),
                "network_attempted": True,
                "inventory_status": "FENCED",
                "cash_only_eligibility": "REVIEW_REQUIRED",
                "position_count": 0,
                "open_order_count": 0,
                "captured_at": at.isoformat(),
            }

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(report(self.START), journal)
            os.chmod(journal, 0o644)
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    journal, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )
            os.chmod(journal, 0o600)
            with open(journal, "r+", encoding="utf-8") as handle:
                row = json.loads(handle.readline())
                row["report"]["position_count"] = 1
                handle.seek(0)
                handle.write(json.dumps(row) + "\n")
                handle.truncate()
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    journal, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )

            os.remove(journal)
            append_sanitized_observation(
                report(self.START + timedelta(minutes=1)), journal,
            )
            append_sanitized_observation(report(self.START), journal)
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    journal, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )


    def test_journal_audit_rejects_duplicate_symlink_and_malformed_rows(self):
        report = {
            **check_alpaca_inventory(network=False),
            "network_attempted": True,
            "inventory_status": "FENCED",
            "cash_only_eligibility": "REVIEW_REQUIRED",
            "position_count": 0,
            "open_order_count": 0,
            "captured_at": self.START.isoformat(),
        }
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(report, journal)
            with open(journal, encoding="utf-8") as handle:
                row = handle.read()
            with open(journal, "a", encoding="utf-8") as handle:
                handle.write(row)
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    journal, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )

            os.remove(journal)
            append_sanitized_observation(report, journal)
            link = os.path.join(directory, "audit-link.jsonl")
            os.symlink(journal, link)
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    link, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )

            malformed = os.path.join(directory, "malformed.jsonl")
            with open(malformed, "w", encoding="utf-8") as handle:
                handle.write("{}\\n")
            os.chmod(malformed, 0o600)
            with self.assertRaises(ValueError):
                audit_sanitized_journal(
                    malformed, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )

    def test_observation_health_reports_sampled_stability_without_uptime_claim(self):
        def fenced(at, eligibility="BLOCKED"):
            return {
                **check_alpaca_inventory(network=False),
                "network_attempted": True,
                "inventory_status": "FENCED",
                "cash_only_eligibility": eligibility,
                "position_count": 0,
                "open_order_count": 0,
                "captured_at": at.isoformat(),
            }

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(fenced(self.START), journal)
            append_sanitized_observation(
                fenced(self.START + timedelta(days=1)), journal,
            )
            result = summarize_sanitized_observation_history(
                journal,
                observed_at=self.START + timedelta(days=1, minutes=5),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=25),
            )
            self.assertEqual(
                result["status"], "OBSERVED_STABLE_FENCED_BLOCKED",
            )
            self.assertEqual(result["fenced_observation_count"], 2)
            self.assertEqual(result["observation_success_rate"], "1.000000")
            self.assertEqual(result["max_observed_gap_seconds"], 86400)
            self.assertTrue(result["sampled_observations_only"])
            self.assertFalse(result["continuous_uptime_claimed"])
            self.assertFalse(result["broker_order_submission_enabled"])

    def test_observation_health_fails_closed_on_degradation_and_sparse_samples(self):
        def fenced(at):
            return {
                **check_alpaca_inventory(network=False),
                "network_attempted": True,
                "inventory_status": "FENCED",
                "cash_only_eligibility": "REVIEW_REQUIRED",
                "position_count": 0,
                "open_order_count": 0,
                "captured_at": at.isoformat(),
            }

        with tempfile.TemporaryDirectory() as directory:
            degraded = os.path.join(directory, "degraded.jsonl")
            append_sanitized_observation(fenced(self.START), degraded)
            append_sanitized_observation(
                check_alpaca_inventory(network=False), degraded,
            )
            append_sanitized_observation(
                fenced(self.START + timedelta(hours=1)), degraded,
            )
            result = summarize_sanitized_observation_history(
                degraded,
                observed_at=self.START + timedelta(hours=1, minutes=5),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=2),
            )
            self.assertEqual(result["status"], "OBSERVED_DEGRADED")
            self.assertEqual(result["failed_observation_count"], 1)
            self.assertEqual(result["observation_success_rate"], "0.666667")

            sparse = os.path.join(directory, "sparse.jsonl")
            append_sanitized_observation(fenced(self.START), sparse)
            append_sanitized_observation(
                fenced(self.START + timedelta(days=2)), sparse,
            )
            result = summarize_sanitized_observation_history(
                sparse,
                observed_at=self.START + timedelta(days=2, minutes=5),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=25),
            )
            self.assertEqual(result["status"], "SPARSE_CAPTURE_EVIDENCE")

    def test_observation_health_distinguishes_latest_failure_and_staleness(self):
        fenced = {
            **check_alpaca_inventory(network=False),
            "network_attempted": True,
            "inventory_status": "FENCED",
            "cash_only_eligibility": "REVIEW_REQUIRED",
            "position_count": 0,
            "open_order_count": 0,
            "captured_at": self.START.isoformat(),
        }
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(fenced, journal)
            insufficient = summarize_sanitized_observation_history(
                journal,
                observed_at=self.START + timedelta(minutes=5),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=1),
            )
            self.assertEqual(
                insufficient["status"], "INSUFFICIENT_CAPTURE_EVIDENCE",
            )
            stale = summarize_sanitized_observation_history(
                journal,
                observed_at=self.START + timedelta(hours=2),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=1),
            )
            self.assertEqual(stale["status"], "STALE_LATEST")

            append_sanitized_observation(
                check_alpaca_inventory(network=False), journal,
            )
            latest = summarize_sanitized_observation_history(
                journal,
                observed_at=self.START + timedelta(minutes=6),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=1),
            )
            self.assertEqual(latest["status"], "LATEST_NOT_FENCED")

    def test_provider_health_alert_blocks_without_sending_and_deduplicates(self):
        def fenced(at):
            return {
                **check_alpaca_inventory(network=False),
                "network_attempted": True,
                "inventory_status": "FENCED",
                "cash_only_eligibility": "BLOCKED",
                "position_count": 0,
                "open_order_count": 0,
                "captured_at": at.isoformat(),
            }

        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(fenced(self.START), journal)
            append_sanitized_observation(
                fenced(self.START + timedelta(hours=1)), journal,
            )
            health = summarize_sanitized_observation_history(
                journal,
                observed_at=self.START + timedelta(hours=1, minutes=5),
                max_age=timedelta(minutes=30),
                max_gap=timedelta(hours=2),
            )
            first = build_provider_health_alert(health)
            repeated = build_provider_health_alert({**health, "row_count": 999})

        self.assertEqual(first["severity"], "BLOCKER")
        self.assertEqual(first["reason"], "CASH_ONLY_ELIGIBILITY_BLOCKED")
        self.assertEqual(first["deduplication_key"], repeated["deduplication_key"])
        self.assertEqual(first["action"], "KEEP_BROKER_ORDERS_DISABLED")
        self.assertFalse(first["notification_delivery_authorized"])
        self.assertFalse(first["notification_sent"])
        self.assertFalse(first["broker_order_submission_enabled"])
        self.assertFalse(first["live_money_enabled"])

    def test_provider_health_alert_escalates_failures_and_warns_on_gaps(self):
        base = {
            "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
            "status": "OBSERVED_DEGRADED",
            "latest_inventory_status": "FENCED",
            "latest_cash_only_eligibility": "REVIEW_REQUIRED",
            "sampled_observations_only": True,
            "continuous_uptime_claimed": False,
            "broker_order_submission_enabled": False,
            "live_money_enabled": False,
            "raw_provider_data_displayed": False,
        }
        critical = (
            {**base, "status": "LATEST_NOT_FENCED",
             "latest_inventory_status": "NETWORK_ERROR",
             "latest_cash_only_eligibility": "UNKNOWN"},
            {**base, "status": "STALE_LATEST"},
            {**base, "status": "OBSERVED_DEGRADED"},
        )
        for health in critical:
            with self.subTest(status=health["status"]):
                decision = build_provider_health_alert(health)
                self.assertEqual(decision["severity"], "CRITICAL")
        warnings = (
            {**base, "status": "EMPTY_JOURNAL",
             "latest_inventory_status": None,
             "latest_cash_only_eligibility": None},
            {**base, "status": "INSUFFICIENT_CAPTURE_EVIDENCE"},
            {**base, "status": "SPARSE_CAPTURE_EVIDENCE"},
        )
        for health in warnings:
            with self.subTest(status=health["status"]):
                decision = build_provider_health_alert(health)
                self.assertEqual(decision["severity"], "WARNING")

    def test_provider_health_alert_rejects_malformed_or_unsafe_input(self):
        health = {
            "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
            "status": "EMPTY_JOURNAL",
            "latest_inventory_status": None,
            "latest_cash_only_eligibility": None,
            "sampled_observations_only": True,
            "continuous_uptime_claimed": False,
            "broker_order_submission_enabled": False,
            "live_money_enabled": False,
            "raw_provider_data_displayed": False,
        }
        for unsafe in (
                None,
                {key: value for key, value in health.items() if key != "status"},
                {**health, "status": "UNRECOGNIZED"},
                {**health, "status": "OBSERVED_STABLE_FENCED_BLOCKED",
                 "latest_inventory_status": "FENCED",
                 "latest_cash_only_eligibility": "REVIEW_REQUIRED"},
                {**health, "broker_order_submission_enabled": True},
                {**health, "continuous_uptime_claimed": True}):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(ValueError):
                    build_provider_health_alert(unsafe)

    def test_alert_decision_journal_records_once_and_suppresses_duplicate(self):
        health = {
            "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
            "status": "OBSERVED_STABLE_FENCED_BLOCKED",
            "latest_inventory_status": "FENCED",
            "latest_cash_only_eligibility": "BLOCKED",
            "sampled_observations_only": True,
            "continuous_uptime_claimed": False,
            "broker_order_submission_enabled": False,
            "live_money_enabled": False,
            "raw_provider_data_displayed": False,
        }
        alert = build_provider_health_alert(health)
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "alerts.jsonl")
            first = record_provider_health_alert_decision(
                alert, journal, observed_at=self.START,
            )
            repeat = record_provider_health_alert_decision(
                alert, journal,
                observed_at=self.START + timedelta(minutes=1),
            )
            with open(journal, encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle]

            self.assertEqual(first["status"], "NEW_TRANSITION_RECORDED")
            self.assertEqual(repeat["status"], "DUPLICATE_SUPPRESSED")
            self.assertEqual(first["decision_id"], repeat["decision_id"])
            self.assertFalse(first["notification_sent"])
            self.assertFalse(repeat["notification_sent"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(stat.S_IMODE(os.stat(journal).st_mode), 0o600)
            self.assertNotIn("account", json.dumps(rows).lower())

    def test_alert_decision_journal_records_changes_and_recurrence(self):
        base = {
            "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
            "status": "OBSERVED_STABLE_FENCED_BLOCKED",
            "latest_inventory_status": "FENCED",
            "latest_cash_only_eligibility": "BLOCKED",
            "sampled_observations_only": True,
            "continuous_uptime_claimed": False,
            "broker_order_submission_enabled": False,
            "live_money_enabled": False,
            "raw_provider_data_displayed": False,
        }
        blocked = build_provider_health_alert(base)
        review = build_provider_health_alert({
            **base,
            "status": "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED",
            "latest_cash_only_eligibility": "REVIEW_REQUIRED",
        })
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "alerts.jsonl")
            results = [
                record_provider_health_alert_decision(
                    blocked, journal, observed_at=self.START,
                ),
                record_provider_health_alert_decision(
                    review, journal,
                    observed_at=self.START + timedelta(minutes=1),
                ),
                record_provider_health_alert_decision(
                    blocked, journal,
                    observed_at=self.START + timedelta(minutes=2),
                ),
            ]
            with open(journal, encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle]

        self.assertEqual(
            [result["status"] for result in results],
            ["NEW_TRANSITION_RECORDED"] * 3,
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            rows[0]["alert"]["deduplication_key"],
            rows[2]["alert"]["deduplication_key"],
        )
        self.assertNotEqual(
            rows[0]["alert"]["deduplication_key"],
            rows[1]["alert"]["deduplication_key"],
        )

    def test_alert_decision_journal_rejects_unsafe_or_tampered_state(self):
        health = {
            "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
            "status": "EMPTY_JOURNAL",
            "latest_inventory_status": None,
            "latest_cash_only_eligibility": None,
            "sampled_observations_only": True,
            "continuous_uptime_claimed": False,
            "broker_order_submission_enabled": False,
            "live_money_enabled": False,
            "raw_provider_data_displayed": False,
        }
        alert = build_provider_health_alert(health)
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "alerts.jsonl")
            with self.assertRaises(ValueError):
                record_provider_health_alert_decision(
                    {**alert, "notification_sent": True},
                    journal, observed_at=self.START,
                )
            with self.assertRaises(ValueError):
                record_provider_health_alert_decision(
                    alert, journal, observed_at=self.START.replace(tzinfo=None),
                )

            target = os.path.join(directory, "target.jsonl")
            link = os.path.join(directory, "link.jsonl")
            with open(target, "w", encoding="utf-8"):
                pass
            os.chmod(target, 0o600)
            os.symlink(target, link)
            with self.assertRaises(ValueError):
                record_provider_health_alert_decision(
                    alert, link, observed_at=self.START,
                )

            record_provider_health_alert_decision(
                alert, journal, observed_at=self.START,
            )
            os.chmod(journal, 0o644)
            with self.assertRaises(ValueError):
                record_provider_health_alert_decision(
                    alert, journal,
                    observed_at=self.START + timedelta(minutes=1),
                )
            os.chmod(journal, 0o600)
            with open(journal, "r+", encoding="utf-8") as handle:
                row = json.loads(handle.readline())
                row["decision_id"] = "sha256:" + ("0" * 64)
                handle.seek(0)
                handle.write(json.dumps(row) + "\n")
                handle.truncate()
            with self.assertRaises(ValueError):
                record_provider_health_alert_decision(
                    alert, journal,
                    observed_at=self.START + timedelta(minutes=1),
                )

    def test_journal_audit_future_capture_is_stale_without_network(self):
        future = {
            **check_alpaca_inventory(network=False),
            "network_attempted": True,
            "inventory_status": "FENCED",
            "cash_only_eligibility": "REVIEW_REQUIRED",
            "position_count": 0,
            "open_order_count": 0,
            "captured_at": (self.START + timedelta(seconds=1)).isoformat(),
        }
        with tempfile.TemporaryDirectory() as directory:
            journal = os.path.join(directory, "inventory.jsonl")
            append_sanitized_observation(future, journal)
            with mock.patch(
                    "alpaca_inventory_probe.load_credentials",
                    side_effect=AssertionError("credential read attempted"),
            ), mock.patch(
                    "alpaca_inventory_probe.capture_alpaca_inventory",
                    side_effect=AssertionError("provider request attempted"),
            ):
                result = audit_sanitized_journal(
                    journal, observed_at=self.START,
                    max_age=timedelta(minutes=30),
                )
            self.assertEqual(result["status"], "STALE_FENCED")
            self.assertFalse(result["broker_order_submission_enabled"])
            self.assertFalse(result["live_money_enabled"])
            self.assertFalse(result["raw_provider_data_displayed"])


if __name__ == "__main__":
    unittest.main()
