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
import sys
from datetime import datetime, timezone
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
    return dict(report)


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
    args = parser.parse_args()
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
