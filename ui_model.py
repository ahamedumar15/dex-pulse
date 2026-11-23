"""Display logic for the dashboard, kept free of Streamlit so it can be unit-tested.

Nothing here decides thresholds, runs actions or computes verdicts: it only shapes data
that db.py / actions.py / verify.py already produced for the screens in app.py.
"""
from datetime import datetime, timedelta, timezone

import config

ACTIVE_FIX = ("open", "deferred")

# (key in before/after, label, unit, lower_is_better)
COMPARE = [
    ("ram_pct", "Memory", "%", True),
    ("app_response_sec", f"{config.SIM_APP_NAME} response", " s", True),
    ("cpu_pct", "CPU", "%", True),
    ("latency_ms", "Network latency", " ms", True),
    ("disk_free_pct", "Free disk", "%", False),
]


def _parse(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _rec(issue: dict) -> dict | None:
    return ((issue or {}).get("ai_summary") or {}).get("recommendation")


def runnable(issue: dict) -> bool:
    """True when the issue awaits a decision and its prepared fix can actually run."""
    rec = _rec(issue)
    return bool(issue and issue["status"] in ACTIVE_FIX and rec and rec["recommended_action"] != "none"
                and (rec.get("dry_run") or {}).get("allowed"))


def duplicate_of(issue: dict, others: list[dict]) -> int | None:
    """The id of another waiting issue that proposes exactly the same fix, if any.

    The lowest id wins, so exactly one card in a group keeps its Approve button.
    """
    if not runnable(issue):
        return None
    rec = _rec(issue)
    key = (rec["recommended_action"], (rec.get("action_target") or "").lower())
    for other in sorted(others, key=lambda i: i["id"]):
        if other["id"] >= issue["id"] or not runnable(other):
            continue
        orec = _rec(other)
        if (orec["recommended_action"], (orec.get("action_target") or "").lower()) == key:
            return other["id"]
    return None


def progress_steps(issue: dict, verification: dict | None) -> list[dict]:
    """The issue's journey: Detected -> Fix ready -> Approved -> Measuring -> Verdict.

    Each step: {"label", "state": "done" | "current" | "todo" | "stopped", "detail"}.
    """
    status = issue["status"]
    rec = _rec(issue)
    ai_summary = issue.get("ai_summary") or {}
    steps = [{"label": "Detected", "state": "done", "detail": issue.get("ts")},
             {"label": "Fix ready", "state": "todo", "detail": None},
             {"label": "Approved", "state": "todo", "detail": None},
             {"label": "Measuring", "state": "todo", "detail": None},
             {"label": "Verdict", "state": "todo", "detail": None}]

    if rec:
        steps[1].update(state="done", detail=rec.get("created_ts"))
    else:
        steps[1]["state"] = "current"
        return steps

    if status in ("open", "deferred"):
        steps[2]["state"] = "current"
        if status == "deferred":
            steps[2]["detail"] = f"held until {(ai_summary.get('timing') or {}).get('until', 'the meeting ends')}"
        return steps
    if status == "rejected":
        steps[2].update(state="stopped", detail="rejected, nothing changed")
        return steps
    if status == "cleared":
        steps[2].update(state="stopped", detail="cleared on its own")
        return steps

    steps[2]["state"] = "done"
    if status == "approved" and not verification:
        steps[3]["state"] = "current"
        return steps
    steps[3]["state"] = "done"
    steps[4].update(state="done", detail=(verification or {}).get("verdict") or status)
    return steps


def compare_rows(before: dict, after: dict) -> list[dict]:
    """Before/after pairs that were both measured, with direction-aware 'better'."""
    rows = []
    for key, label, unit, lower_better in COMPARE:
        b, a = before.get(key), after.get(key)
        if b is None or a is None:
            continue
        change = round(a - b, 2)
        better = None if abs(change) < 1e-9 else (change < 0) == lower_better
        rows.append({"key": key, "label": label, "unit": unit, "before": b, "after": a,
                     "change": change, "better": better, "lower_is_better": lower_better})
    return rows


def verify_windows(action_ts: str) -> dict:
    """Where the verdict's numbers came from, as ISO times for chart shading."""
    t = _parse(action_ts)
    return {
        "before_start": _iso(t - timedelta(seconds=config.BEFORE_SEC)),
        "before_end": action_ts,
        "after_start": _iso(t + timedelta(seconds=config.SETTLE_SEC)),
        "after_end": _iso(t + timedelta(seconds=config.VERIFY_WAIT_SEC)),
        # the chart shows a margin around both windows
        "view_start": _iso(t - timedelta(seconds=max(120, config.BEFORE_SEC * 3))),
        "view_end": _iso(t + timedelta(seconds=max(120, config.VERIFY_WAIT_SEC * 3))),
    }


def ai_note(rec: dict) -> str | None:
    """A short, safe line when the rules stood in for Claude (never the raw error text)."""
    if not rec or rec.get("source") != "rules" or not (rec.get("ai_reason") or rec.get("ai_error")):
        return None
    reason = rec.get("ai_reason") or "unavailable"
    return f"Claude was unavailable ({reason}), so DEX Pulse used its rule-based explanation."
