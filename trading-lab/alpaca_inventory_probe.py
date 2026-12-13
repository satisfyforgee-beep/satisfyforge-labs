#!/usr/bin/env python3
"""Sanitized GET-only bridge from Alpaca capture to the offline inventory fence.

This operator tool never submits, cancels, or replaces an order.  Raw provider
responses stay in memory and are passed directly to the existing normalizer;
stdout contains only coarse status, counts, and safety flags.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError


_ALGO_PATH = Path(__file__).resolve().parents[1] / "algo-trading"
if str(_ALGO_PATH) not in sys.path:
    sys.path.insert(0, str(_ALGO_PATH))

from data_preflight import (  # noqa: E402
    capture_alpaca_inventory,
    classify_alpaca_cash_only_eligibility,
    load_credentials,
)
from paper_engine import normalize_alpaca_inventory_capture  # noqa: E402


_REPORT_FIELDS = {
    "mode", "network_attempted", "keychain_opted_in", "inventory_status",
    "cash_only_eligibility", "position_count", "open_order_count",
    "captured_at", "broker_order_submission_enabled", "live_money_enabled",
    "raw_provider_data_displayed",
}
_INVENTORY_STATES = {
    "NOT_ATTEMPTED", "MISSING_CREDENTIAL", "INCOMPLETE_CREDENTIAL_PAIR",
    "FENCED", "AUTH_FAILED", "HTTP_ERROR", "NETWORK_ERROR",
    "HALT_INVENTORY_UNVERIFIED",
}
_ELIGIBILITY_STATES = {"UNKNOWN", "BLOCKED", "REVIEW_REQUIRED"}
_AUDIT_STATES = {
    "FRESH_FENCED", "STALE_FENCED", "LATEST_NOT_FENCED", "EMPTY_JOURNAL",
}
_HEALTH_STATES = {
    "EMPTY_JOURNAL", "LATEST_NOT_FENCED", "STALE_LATEST",
    "INSUFFICIENT_CAPTURE_EVIDENCE", "OBSERVED_DEGRADED",
    "SPARSE_CAPTURE_EVIDENCE", "OBSERVED_STABLE_FENCED_BLOCKED",
    "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED",
    "OBSERVED_STABLE_MIXED_ELIGIBILITY",
}
_HEALTH_ALERT_SEVERITY = {
    "EMPTY_JOURNAL": "WARNING",
    "LATEST_NOT_FENCED": "CRITICAL",
    "STALE_LATEST": "CRITICAL",
    "INSUFFICIENT_CAPTURE_EVIDENCE": "WARNING",
    "OBSERVED_DEGRADED": "CRITICAL",
    "SPARSE_CAPTURE_EVIDENCE": "WARNING",
    "OBSERVED_STABLE_FENCED_BLOCKED": "BLOCKER",
    "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED": "WARNING",
    "OBSERVED_STABLE_MIXED_ELIGIBILITY": "WARNING",
}
_HEALTH_ALERT_REASON = {
    "EMPTY_JOURNAL": "NO_PROVIDER_OBSERVATIONS",
    "LATEST_NOT_FENCED": "LATEST_PROVIDER_CAPTURE_FAILED",
    "STALE_LATEST": "LATEST_PROVIDER_CAPTURE_STALE",
    "INSUFFICIENT_CAPTURE_EVIDENCE": "INSUFFICIENT_SAMPLED_EVIDENCE",
    "OBSERVED_DEGRADED": "SAMPLED_PROVIDER_CAPTURE_DEGRADED",
    "SPARSE_CAPTURE_EVIDENCE": "SAMPLED_PROVIDER_CAPTURE_GAPS",
    "OBSERVED_STABLE_FENCED_BLOCKED": "CASH_ONLY_ELIGIBILITY_BLOCKED",
    "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED":
        "CASH_ONLY_ELIGIBILITY_REVIEW_REQUIRED",
    "OBSERVED_STABLE_MIXED_ELIGIBILITY":
        "CASH_ONLY_ELIGIBILITY_INCONSISTENT",
}


def _base_report(*, network_attempted: bool, keychain_opted_in: bool) -> dict:
    return {
        "mode": "ALPACA_PAPER_GET_ONLY_INVENTORY_FENCE",
        "network_attempted": network_attempted,
        "keychain_opted_in": keychain_opted_in,
        "inventory_status": "NOT_ATTEMPTED",
        "cash_only_eligibility": "UNKNOWN",
        "position_count": None,
        "open_order_count": None,
        "captured_at": None,
        "broker_order_submission_enabled": False,
        "live_money_enabled": False,
        "raw_provider_data_displayed": False,
    }


def check_alpaca_inventory(*, network: bool = False,
                           allow_keychain: bool = False,
                           transport=None, clock=None) -> dict:
    """Capture, normalize, and summarize current paper inventory safely.

    Credential access and provider GETs are both opt-in through ``network``.
    The result deliberately excludes symbols, balances, account/order IDs,
    credential values, and exception details.  Any uncertain capture fails
    closed without returning the raw response.
    """
    report = _base_report(
        network_attempted=bool(network),
        keychain_opted_in=bool(network and allow_keychain),
    )
    if not network:
        return report

    credentials = load_credentials(allow_keychain=allow_keychain)
    api_key = credentials["ALPACA_PAPER_KEY"]
    api_secret = credentials["ALPACA_PAPER_SECRET"]
    if not api_key and not api_secret:
        report["inventory_status"] = "MISSING_CREDENTIAL"
        return report
    if not api_key or not api_secret:
        report["inventory_status"] = "INCOMPLETE_CREDENTIAL_PAIR"
        return report

    now = clock or (lambda: datetime.now(timezone.utc))
    try:
        capture = capture_alpaca_inventory(
            api_key=api_key,
            api_secret=api_secret,
            transport=transport,
            clock=now,
        )
        observed_at = now()
        snapshot = normalize_alpaca_inventory_capture(
            capture,
            observed_at=observed_at,
        )
        has_short_exposure = any(
            position.get("side") != "long"
            for position in snapshot["positions"]
        )
        report.update({
            "inventory_status": "FENCED",
            "cash_only_eligibility": classify_alpaca_cash_only_eligibility(
                snapshot["account"],
                has_short_exposure=has_short_exposure,
            ),
            "position_count": len(snapshot["positions"]),
            "open_order_count": len(snapshot["open_orders"]),
            "captured_at": snapshot["captured_at"],
        })
    except HTTPError as exc:
        report["inventory_status"] = (
            "AUTH_FAILED" if exc.code in {401, 403} else "HTTP_ERROR"
        )
    except (URLError, TimeoutError, OSError):
        report["inventory_status"] = "NETWORK_ERROR"
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        report["inventory_status"] = "HALT_INVENTORY_UNVERIFIED"
    return report


def _validated_sanitized_report(report: dict) -> dict:
    """Return a canonical sanitized report or reject it before persistence."""
    if not isinstance(report, dict) or set(report) != _REPORT_FIELDS:
        raise ValueError("Exact sanitized inventory report fields are required")
    if report["mode"] != "ALPACA_PAPER_GET_ONLY_INVENTORY_FENCE":
        raise ValueError("Unexpected inventory report mode")
    if report["inventory_status"] not in _INVENTORY_STATES \
            or report["cash_only_eligibility"] not in _ELIGIBILITY_STATES:
        raise ValueError("Unexpected inventory status category")
    for name in ("network_attempted", "keychain_opted_in"):
        if not isinstance(report[name], bool):
            raise ValueError("Inventory attempt flags must be boolean")
    for name in (
            "broker_order_submission_enabled", "live_money_enabled",
            "raw_provider_data_displayed"):
        if report[name] is not False:
            raise ValueError("Unsafe inventory report cannot be persisted")
    for name in ("position_count", "open_order_count"):
        value = report[name]
        if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ValueError("Inventory counts must be nonnegative integers")
    captured_at = report["captured_at"]
    if captured_at is not None:
        if not isinstance(captured_at, str):
            raise ValueError("Capture time must be an RFC3339 string")
        try:
            parsed = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Capture time must be an RFC3339 string") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Capture time must include a timezone")
    if report["inventory_status"] == "FENCED":
        if not report["network_attempted"] or captured_at is None:
            raise ValueError("Fenced inventory requires a timestamped network capture")
        if report["cash_only_eligibility"] == "UNKNOWN" or any(
                report[name] is None
                for name in ("position_count", "open_order_count")):
            raise ValueError("Fenced inventory requires classified counts")
    elif captured_at is not None or any(
            report[name] is not None
            for name in ("position_count", "open_order_count")) \
            or report["cash_only_eligibility"] != "UNKNOWN":
        raise ValueError("Unfenced inventory cannot carry capture evidence")
    return dict(report)


def _read_validated_journal(journal_path: Path) -> list[dict]:
    """Read a private sanitized journal under a shared lock and verify hashes."""
    path = Path(journal_path)
    if not path.name or path.is_symlink():
        raise ValueError("Journal requires a regular non-symlink path")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError("Journal could not be opened safely") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("Journal must be a private regular file with mode 0600")
        with os.fdopen(descriptor, "r", encoding="utf-8") as journal:
            descriptor = -1
            fcntl.flock(journal.fileno(), fcntl.LOCK_SH)
            records = []
            seen = set()
            previous_capture = None
            for number, line in enumerate(journal, start=1):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Malformed sanitized journal row {number}",
                    ) from exc
                if not isinstance(record, dict) or set(record) != {
                        "observation_id", "report"}:
                    raise ValueError(
                        f"Malformed sanitized journal row {number}",
                    )
                report = _validated_sanitized_report(record["report"])
                canonical = json.dumps(
                    report, sort_keys=True, separators=(",", ":"),
                )
                expected = "sha256:" + hashlib.sha256(
                    canonical.encode("utf-8"),
                ).hexdigest()
                if record["observation_id"] != expected:
                    raise ValueError(f"Sanitized journal hash mismatch at row {number}")
                if expected in seen:
                    raise ValueError(f"Duplicate sanitized journal row {number}")
                seen.add(expected)
                if report["captured_at"] is not None:
                    captured = datetime.fromisoformat(
                        report["captured_at"].replace("Z", "+00:00"),
                    )
                    if previous_capture is not None and captured <= previous_capture:
                        raise ValueError(
                            f"Non-monotonic sanitized capture at row {number}",
                        )
                    previous_capture = captured
                records.append({"observation_id": expected, "report": report})
            return records
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def audit_sanitized_journal(journal_path: Path, *, observed_at: datetime,
                            max_age: timedelta) -> dict:
    """Return a fail-closed, read-only health summary for sanitized evidence."""
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("Audit time must include a timezone")
    if max_age <= timedelta(0):
        raise ValueError("Maximum journal age must be positive")
    records = _read_validated_journal(journal_path)
    summary = {
        "mode": "ALPACA_PAPER_SANITIZED_JOURNAL_AUDIT",
        "status": "EMPTY_JOURNAL",
        "row_count": len(records),
        "latest_inventory_status": None,
        "latest_cash_only_eligibility": None,
        "latest_position_count": None,
        "latest_open_order_count": None,
        "latest_captured_at": None,
        "max_age_seconds": int(max_age.total_seconds()),
        "broker_order_submission_enabled": False,
        "live_money_enabled": False,
        "raw_provider_data_displayed": False,
    }
    if not records:
        return summary
    latest = records[-1]["report"]
    summary.update({
        "latest_inventory_status": latest["inventory_status"],
        "latest_cash_only_eligibility": latest["cash_only_eligibility"],
        "latest_position_count": latest["position_count"],
        "latest_open_order_count": latest["open_order_count"],
        "latest_captured_at": latest["captured_at"],
    })
    if latest["inventory_status"] != "FENCED":
        summary["status"] = "LATEST_NOT_FENCED"
        return summary
    captured = datetime.fromisoformat(
        latest["captured_at"].replace("Z", "+00:00"),
    )
    age = observed_at.astimezone(timezone.utc) - captured.astimezone(timezone.utc)
    summary["status"] = (
        "FRESH_FENCED" if timedelta(0) <= age <= max_age else "STALE_FENCED"
    )
    if summary["status"] not in _AUDIT_STATES:
        raise AssertionError("Unexpected audit status")
    return summary


def summarize_sanitized_observation_history(
        journal_path: Path, *, observed_at: datetime, max_age: timedelta,
        max_gap: timedelta) -> dict:
    """Summarize sampled inventory evidence without claiming continuous uptime."""
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("Observation time must include a timezone")
    if max_age <= timedelta(0) or max_gap <= timedelta(0):
        raise ValueError("Health age and gap limits must be positive")

    records = _read_validated_journal(journal_path)
    summary = {
        "mode": "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH",
        "status": "EMPTY_JOURNAL",
        "row_count": len(records),
        "fenced_observation_count": 0,
        "failed_observation_count": 0,
        "blocked_observation_count": 0,
        "review_required_observation_count": 0,
        "observation_success_rate": None,
        "first_captured_at": None,
        "latest_captured_at": None,
        "latest_age_seconds": None,
        "max_observed_gap_seconds": None,
        "max_age_seconds": int(max_age.total_seconds()),
        "max_gap_seconds": int(max_gap.total_seconds()),
        "latest_inventory_status": None,
        "latest_cash_only_eligibility": None,
        "sampled_observations_only": True,
        "continuous_uptime_claimed": False,
        "broker_order_submission_enabled": False,
        "live_money_enabled": False,
        "raw_provider_data_displayed": False,
    }
    if not records:
        return summary

    captures = []
    for record in records:
        report = record["report"]
        if report["inventory_status"] == "FENCED":
            summary["fenced_observation_count"] += 1
            captures.append(datetime.fromisoformat(
                report["captured_at"].replace("Z", "+00:00"),
            ).astimezone(timezone.utc))
        else:
            summary["failed_observation_count"] += 1
        if report["cash_only_eligibility"] == "BLOCKED":
            summary["blocked_observation_count"] += 1
        elif report["cash_only_eligibility"] == "REVIEW_REQUIRED":
            summary["review_required_observation_count"] += 1

    summary["observation_success_rate"] = format(
        Decimal(summary["fenced_observation_count"]) / Decimal(len(records)),
        ".6f",
    )
    if captures:
        summary["first_captured_at"] = captures[0].isoformat()
        summary["latest_captured_at"] = captures[-1].isoformat()
        if len(captures) > 1:
            gaps = [
                int((current - previous).total_seconds())
                for previous, current in zip(captures, captures[1:])
            ]
            summary["max_observed_gap_seconds"] = max(gaps)

    latest = records[-1]["report"]
    summary["latest_inventory_status"] = latest["inventory_status"]
    summary["latest_cash_only_eligibility"] = latest["cash_only_eligibility"]
    if latest["inventory_status"] != "FENCED":
        summary["status"] = "LATEST_NOT_FENCED"
        return summary

    latest_capture = datetime.fromisoformat(
        latest["captured_at"].replace("Z", "+00:00"),
    ).astimezone(timezone.utc)
    age = observed_at.astimezone(timezone.utc) - latest_capture
    summary["latest_age_seconds"] = int(age.total_seconds())
    if age < timedelta(0) or age > max_age:
        summary["status"] = "STALE_LATEST"
        return summary
    if len(captures) < 2:
        summary["status"] = "INSUFFICIENT_CAPTURE_EVIDENCE"
        return summary
    if summary["failed_observation_count"]:
        summary["status"] = "OBSERVED_DEGRADED"
        return summary
    if summary["max_observed_gap_seconds"] > int(max_gap.total_seconds()):
        summary["status"] = "SPARSE_CAPTURE_EVIDENCE"
        return summary

    eligibility = {
        record["report"]["cash_only_eligibility"]
        for record in records
        if record["report"]["inventory_status"] == "FENCED"
    }
    if eligibility == {"BLOCKED"}:
        summary["status"] = "OBSERVED_STABLE_FENCED_BLOCKED"
    elif eligibility == {"REVIEW_REQUIRED"}:
        summary["status"] = "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED"
    else:
        summary["status"] = "OBSERVED_STABLE_MIXED_ELIGIBILITY"
    return summary


def build_provider_health_alert(health: dict) -> dict:
    """Build a non-transmitting, deduplicable alert decision from health evidence.

    The decision is intentionally inert: it neither sends a notification nor
    changes broker state.  A stable key lets a separate, explicitly approved
    delivery path suppress repeated reports of the same unresolved condition.
    """
    if not isinstance(health, dict):
        raise ValueError("Provider health summary must be a mapping")
    required = {
        "mode", "status", "latest_inventory_status",
        "latest_cash_only_eligibility", "sampled_observations_only",
        "continuous_uptime_claimed", "broker_order_submission_enabled",
        "live_money_enabled", "raw_provider_data_displayed",
    }
    if not required.issubset(health):
        raise ValueError("Provider health summary is missing required fields")
    if health["mode"] != "ALPACA_PAPER_SANITIZED_OBSERVATION_HEALTH":
        raise ValueError("Unexpected provider health mode")
    status = health["status"]
    if status not in _HEALTH_STATES:
        raise ValueError("Unexpected provider health status")
    inventory = health["latest_inventory_status"]
    eligibility = health["latest_cash_only_eligibility"]
    if status == "EMPTY_JOURNAL":
        if inventory is not None or eligibility is not None:
            raise ValueError("Empty health cannot carry latest evidence")
    elif status == "LATEST_NOT_FENCED":
        if inventory in (None, "FENCED") or eligibility != "UNKNOWN":
            raise ValueError("Latest failure requires unfenced evidence")
    else:
        if inventory != "FENCED" or eligibility not in {
                "BLOCKED", "REVIEW_REQUIRED"}:
            raise ValueError("Observed health requires fenced eligibility evidence")
    if status == "OBSERVED_STABLE_FENCED_BLOCKED" \
            and eligibility != "BLOCKED":
        raise ValueError("Blocked health requires blocked eligibility")
    if status == "OBSERVED_STABLE_FENCED_REVIEW_REQUIRED" \
            and eligibility != "REVIEW_REQUIRED":
        raise ValueError("Review health requires review eligibility")
    if health["sampled_observations_only"] is not True \
            or health["continuous_uptime_claimed"] is not False:
        raise ValueError("Provider health must remain sampled evidence")
    for field in (
            "broker_order_submission_enabled", "live_money_enabled",
            "raw_provider_data_displayed"):
        if health[field] is not False:
            raise ValueError("Unsafe provider health cannot produce an alert")

    evidence = {
        "status": status,
        "latest_inventory_status": health["latest_inventory_status"],
        "latest_cash_only_eligibility":
            health["latest_cash_only_eligibility"],
    }
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    return {
        "mode": "ALPACA_PAPER_PROVIDER_HEALTH_ALERT_DECISION",
        "severity": _HEALTH_ALERT_SEVERITY[status],
        "reason": _HEALTH_ALERT_REASON[status],
        "health_status": status,
        "deduplication_key": "sha256:" + hashlib.sha256(
            canonical.encode("utf-8"),
        ).hexdigest(),
        "action": "KEEP_BROKER_ORDERS_DISABLED",
        "notification_delivery_authorized": False,
        "notification_sent": False,
        "broker_order_submission_enabled": False,
        "live_money_enabled": False,
        "raw_provider_data_displayed": False,
    }


def _validated_provider_health_alert(alert: dict) -> dict:
    fields = {
        "mode", "severity", "reason", "health_status",
        "deduplication_key", "action", "notification_delivery_authorized",
        "notification_sent", "broker_order_submission_enabled",
        "live_money_enabled", "raw_provider_data_displayed",
    }
    if not isinstance(alert, dict) or set(alert) != fields:
        raise ValueError("Exact provider health alert fields are required")
    status = alert["health_status"]
    if status not in _HEALTH_STATES:
        raise ValueError("Unexpected provider health alert status")
    if alert["mode"] != "ALPACA_PAPER_PROVIDER_HEALTH_ALERT_DECISION" \
            or alert["severity"] != _HEALTH_ALERT_SEVERITY[status] \
            or alert["reason"] != _HEALTH_ALERT_REASON[status] \
            or alert["action"] != "KEEP_BROKER_ORDERS_DISABLED":
        raise ValueError("Provider health alert classification is inconsistent")
    key = alert["deduplication_key"]
    if not isinstance(key, str) or not key.startswith("sha256:") \
            or len(key) != 71:
        raise ValueError("Provider health alert deduplication key is invalid")
    try:
        int(key[7:], 16)
    except ValueError as exc:
        raise ValueError(
            "Provider health alert deduplication key is invalid",
        ) from exc
    for field in (
            "notification_delivery_authorized", "notification_sent",
            "broker_order_submission_enabled", "live_money_enabled",
            "raw_provider_data_displayed"):
        if alert[field] is not False:
            raise ValueError("Unsafe provider health alert cannot be recorded")
    return dict(alert)


def record_provider_health_alert_decision(
        alert: dict, journal_path: Path, *, observed_at: datetime) -> dict:
    """Record only alert-state transitions in a locked private local journal."""
    sanitized = _validated_provider_health_alert(alert)
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("Alert observation time must include a timezone")
    observed = observed_at.astimezone(timezone.utc).isoformat()
    path = Path(journal_path)
    if not path.name or not path.parent.is_dir() or path.is_symlink():
        raise ValueError("Alert journal requires a safe path")
    canonical = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
    decision_id = "sha256:" + hashlib.sha256(
        (observed + "\n" + canonical).encode("utf-8"),
    ).hexdigest()
    record = {
        "decision_id": decision_id,
        "observed_at": observed,
        "alert": sanitized,
    }

    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ValueError("Alert journal could not be opened safely") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("Alert journal must be a private regular file")
        with os.fdopen(descriptor, "r+", encoding="utf-8") as journal:
            descriptor = -1
            fcntl.flock(journal.fileno(), fcntl.LOCK_EX)
            journal.seek(0)
            previous = None
            previous_time = None
            for number, line in enumerate(journal, start=1):
                try:
                    candidate = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Malformed alert journal row {number}",
                    ) from exc
                if not isinstance(candidate, dict) or set(candidate) != {
                        "decision_id", "observed_at", "alert"}:
                    raise ValueError(f"Malformed alert journal row {number}")
                prior_alert = _validated_provider_health_alert(
                    candidate["alert"],
                )
                try:
                    prior_time = datetime.fromisoformat(
                        candidate["observed_at"].replace("Z", "+00:00"),
                    )
                except (AttributeError, ValueError) as exc:
                    raise ValueError(
                        f"Malformed alert journal time at row {number}",
                    ) from exc
                if prior_time.tzinfo is None or prior_time.utcoffset() is None:
                    raise ValueError(
                        f"Malformed alert journal time at row {number}",
                    )
                prior_time = prior_time.astimezone(timezone.utc)
                if previous_time is not None and prior_time <= previous_time:
                    raise ValueError(
                        f"Non-monotonic alert journal time at row {number}",
                    )
                prior_observed = prior_time.isoformat()
                prior_canonical = json.dumps(
                    prior_alert, sort_keys=True, separators=(",", ":"),
                )
                expected = "sha256:" + hashlib.sha256(
                    (prior_observed + "\n" + prior_canonical).encode("utf-8"),
                ).hexdigest()
                if candidate["decision_id"] != expected:
                    raise ValueError(
                        f"Alert journal hash mismatch at row {number}",
                    )
                previous = candidate
                previous_time = prior_time

            if previous_time is not None \
                    and observed_at.astimezone(timezone.utc) <= previous_time:
                raise ValueError("Alert observation time must be monotonic")
            if previous is not None and previous["alert"][
                    "deduplication_key"] == sanitized["deduplication_key"]:
                return {
                    "status": "DUPLICATE_SUPPRESSED",
                    "decision_id": previous["decision_id"],
                    "deduplication_key": sanitized["deduplication_key"],
                    "notification_sent": False,
                }

            journal.seek(0, os.SEEK_END)
            journal.write(json.dumps(record, sort_keys=True) + "\n")
            journal.flush()
            os.fsync(journal.fileno())
            return {
                "status": "NEW_TRANSITION_RECORDED",
                "decision_id": decision_id,
                "deduplication_key": sanitized["deduplication_key"],
                "notification_sent": False,
            }
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def append_sanitized_observation(report: dict, journal_path: Path) -> dict:
    """Durably append one deduplicated sanitized observation with mode 0600.

    The caller chooses an existing directory.  Symlinks, malformed prior rows,
    unsafe report fields, and duplicate observations all fail closed or produce
    a no-op.  Raw provider responses never enter this function.
    """
    sanitized = _validated_sanitized_report(report)
    path = Path(journal_path)
    if not path.name or not path.parent.is_dir() or path.is_symlink():
        raise ValueError("Journal requires a regular path in an existing directory")
    canonical = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
    observation_id = "sha256:" + hashlib.sha256(
        canonical.encode("utf-8"),
    ).hexdigest()
    record = {"observation_id": observation_id, "report": sanitized}

    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ValueError("Journal could not be opened safely") from exc
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "r+", encoding="utf-8") as journal:
            descriptor = -1
            fcntl.flock(journal.fileno(), fcntl.LOCK_EX)
            journal.seek(0)
            for number, line in enumerate(journal, start=1):
                try:
                    previous = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Malformed sanitized journal row {number}",
                    ) from exc
                if not isinstance(previous, dict) or set(previous) != {
                        "observation_id", "report"}:
                    raise ValueError(
                        f"Malformed sanitized journal row {number}",
                    )
                _validated_sanitized_report(previous["report"])
                if previous["observation_id"] == observation_id:
                    return {
                        "status": "DUPLICATE_NOT_APPENDED",
                        "observation_id": observation_id,
                        "raw_provider_data_persisted": False,
                    }
            journal.seek(0, os.SEEK_END)
            journal.write(json.dumps(record, sort_keys=True) + "\n")
            journal.flush()
            os.fsync(journal.fileno())
            return {
                "status": "APPENDED",
                "observation_id": observation_id,
                "raw_provider_data_persisted": False,
            }
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read and fence Alpaca paper inventory without trading",
    )
    parser.add_argument(
        "--network", action="store_true",
        help="Opt in to four fixed authenticated GET-only paper requests",
    )
    parser.add_argument(
        "--keychain", action="store_true",
        help="With --network, opt in to exact Alpaca paper Keychain items",
    )
    parser.add_argument(
        "--journal", type=Path,
        help="Append only the sanitized report to a locked local JSONL journal",
    )
    parser.add_argument(
        "--audit-journal", type=Path,
        help="Read and verify an existing sanitized journal without provider access",
    )
    parser.add_argument(
        "--health-journal", type=Path,
        help="Summarize sampled sanitized observations without claiming uptime",
    )
    parser.add_argument(
        "--alert-journal", type=Path,
        help="Build an inert deduplicable alert decision from sampled evidence",
    )
    parser.add_argument(
        "--alert-decision-journal", type=Path,
        help="With --alert-journal, record only private alert-state transitions",
    )
    parser.add_argument(
        "--max-age-seconds", type=int, default=1800,
        help="Maximum age for a fenced journal capture during read-only audit",
    )
    parser.add_argument(
        "--max-gap-seconds", type=int, default=108000,
        help="Largest acceptable gap between sampled health observations",
    )
    args = parser.parse_args()
    if args.alert_decision_journal is not None \
            and args.alert_journal is None:
        parser.error("--alert-decision-journal requires --alert-journal")
    read_only_journals = sum(
        path is not None for path in (
            args.audit_journal, args.health_journal, args.alert_journal,
        )
    )
    if read_only_journals:
        if read_only_journals != 1 or args.network or args.keychain \
                or args.journal is not None:
            parser.error(
                "Choose exactly one read-only journal mode without capture options",
            )
        now = datetime.now(timezone.utc)
        if args.audit_journal is not None:
            audit = audit_sanitized_journal(
                args.audit_journal,
                observed_at=now,
                max_age=timedelta(seconds=args.max_age_seconds),
            )
            print(json.dumps({"audit": audit}, indent=2))
        else:
            journal = (
                args.health_journal
                if args.health_journal is not None else args.alert_journal
            )
            health = summarize_sanitized_observation_history(
                journal,
                observed_at=now,
                max_age=timedelta(seconds=args.max_age_seconds),
                max_gap=timedelta(seconds=args.max_gap_seconds),
            )
            output = {"health": health}
            if args.alert_journal is not None:
                output["alert"] = build_provider_health_alert(health)
                if args.alert_decision_journal is not None:
                    output["alert_decision_journal"] = (
                        record_provider_health_alert_decision(
                            output["alert"],
                            args.alert_decision_journal,
                            observed_at=now,
                        )
                    )
            print(json.dumps(output, indent=2))
        return 0
    report = check_alpaca_inventory(
        network=args.network,
        allow_keychain=args.keychain,
    )
    output = {"report": report}
    if args.journal is not None:
        output["journal"] = append_sanitized_observation(report, args.journal)
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
