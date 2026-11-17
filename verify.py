"""Verify: measure whether an approved action actually helped.

Before = averages over the BEFORE_SEC before the action.
After  = averages of readings taken from SETTLE_SEC after the action until
         VERIFY_WAIT_SEC has passed.
The verdict is computed here, in code, from those numbers. Claude only writes
the plain-language summary of the result.

Verdicts
  improved      the signal that defined the issue clearly recovered
  unresolved    no meaningful change, or still above the threshold
  inconclusive  not enough data, or a partial change that proves nothing
"""
import logging
import time
from statistics import mean

import ai
import config
import db

log = logging.getLogger("dex.verify")

SIGNALS = {
    "ram_pct": "memory_usage",
    "app_response_sec": "app_response_time",
    "cpu_pct": "cpu_usage",
    "disk_free_pct": "disk_free",
    "latency_ms": "network_latency",
}


def _avg(values: list[float]) -> float | None:
    return round(mean(values), 2) if values else None


def capture_before() -> dict:
    out = {k: _avg(db.window_values(sig, config.BEFORE_SEC)) for k, sig in SIGNALS.items()}
    out["samples"] = len(db.window_values("memory_usage", config.BEFORE_SEC))
    return out


def capture_after(action_ts: str) -> dict:
    since = db.iso_plus_seconds(action_ts, config.SETTLE_SEC)
    out = {k: _avg(db.values_since(sig, since)) for k, sig in SIGNALS.items()}
    out["samples"] = len(db.values_since("memory_usage", since))
    return out


def decide(issue_type: str, before: dict, after: dict) -> tuple[str, str]:
    """Return (verdict, reason). Pure function, easy to test."""
    if before.get("samples", 0) < 2 or after.get("samples", 0) < 2:
        return "inconclusive", "not enough readings before or after the action"

    if issue_type in ("memory_pressure", "slow_app"):
        b_ram, a_ram = before.get("ram_pct"), after.get("ram_pct")
        b_app, a_app = before.get("app_response_sec"), after.get("app_response_sec")
        if issue_type == "memory_pressure":
            if b_ram is None or a_ram is None:
                return "inconclusive", "memory readings missing"
            drop = b_ram - a_ram
            app_ok = a_app is None or b_app is None or b_app < config.APP_SLOW_SEC or a_app < config.APP_SLOW_SEC
            if a_ram < config.RAM_WARN_PCT - config.HYSTERESIS_PCT and drop >= config.IMPROVE_MIN_DROP_PCT and app_ok:
                return "improved", f"RAM fell {drop:.1f} points to {a_ram}%"
            if drop < 5 or a_ram >= config.RAM_WARN_PCT:
                return "unresolved", f"RAM changed only {drop:.1f} points (now {a_ram}%)"
            return "inconclusive", f"RAM fell {drop:.1f} points; not enough to call it fixed"
        # slow_app
        if b_app is None or a_app is None:
            return "inconclusive", "app response readings missing"
        if a_app < config.APP_SLOW_SEC and b_app - a_app >= 0.5:
            return "improved", f"{config.SIM_APP_NAME} response fell from {b_app} s to {a_app} s"
        if a_app >= config.APP_SLOW_SEC:
            return "unresolved", f"{config.SIM_APP_NAME} still slow at {a_app} s"
        return "inconclusive", "app response changed too little to judge"

    if issue_type == "low_disk":
        b, a = before.get("disk_free_pct"), after.get("disk_free_pct")
        if b is None or a is None:
            return "inconclusive", "disk readings missing"
        if a > config.DISK_WARN_FREE_PCT or a - b >= 1:
            return "improved", f"free disk rose from {b}% to {a}%"
        return "unresolved", f"free disk only {a}%"

    return "inconclusive", f"no verification rule for {issue_type}"


def run(issue_id: int, before: dict, action_ts: str) -> dict:
    """Wait, measure, decide, store, and add a plain-language summary."""
    time.sleep(config.VERIFY_WAIT_SEC)
    after = capture_after(action_ts)
    issue = db.get_issue(issue_id)
    verdict, reason = decide(issue["type"], before, after)
    after["reason"] = reason
    db.insert_verification(issue_id, before, after, verdict)
    db.update_issue(issue_id, status=verdict)
    log.info("Issue #%s verified: %s (%s)", issue_id, verdict, reason)

    verification = {"verdict": verdict, "reason": reason, "before": before, "after": after}
    try:
        summary = ai.summarise_outcome(issue, verification)
    except Exception as exc:  # summary is nice-to-have; the verdict is already stored
        summary = {"text": f"Verdict: {verdict}. {reason}.", "source": "rules", "error": str(exc)}
    ai_summary = (db.get_issue(issue_id).get("ai_summary") or {})
    ai_summary["outcome"] = summary
    db.update_issue(issue_id, ai_summary=ai_summary)
    verification["summary"] = summary
    return verification
