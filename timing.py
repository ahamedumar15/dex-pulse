"""Meeting-aware timing: don't interrupt a meeting with a disruptive fix.

Rule (deterministic):
  critical issue                -> ask now, even in a meeting
  employee-reported issue       -> ask now (the employee asked)
  warning issue, calendar busy  -> status "deferred" until the busy block ends
  warning issue, calendar free  -> ask now
When the busy block ends, deferred issues go back to "open" so the approval
prompt appears. Both moves are written to the audit log.

The employee can still choose "Fix now anyway" on a deferred issue.
calendar.json holds busy blocks only: no titles, attendees or content.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import config
import db

log = logging.getLogger("dex.timing")

NEVER_DEFER = {"reported_issue"}


# ---------------- calendar ----------------

def _parse(ts: str) -> datetime:
    """ISO time; naive values are treated as local time."""
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.astimezone()  # attach the local timezone
    return dt


def load_blocks() -> list[tuple[datetime, datetime]]:
    if config.CALENDAR_PATH is None:  # no calendar source configured (production default)
        return []
    try:
        data = json.loads(config.CALENDAR_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    blocks = []
    for b in data.get("busy", []):
        try:
            start, end = _parse(b["start"]), _parse(b["end"])
            if end > start:
                blocks.append((start, end))
        except (KeyError, ValueError, TypeError):
            log.warning("Ignoring bad calendar block: %s", b)
    return sorted(blocks)


def calendar_status(now: datetime | None = None) -> dict:
    """Is the employee busy right now, and until when (local times)."""
    now = now or datetime.now(timezone.utc)
    blocks = load_blocks()
    current = next(((s, e) for s, e in blocks if s <= now < e), None)
    upcoming = next(((s, e) for s, e in blocks if s > now), None)
    fmt = lambda d: d.astimezone().strftime("%H:%M")
    return {
        "configured": config.CALENDAR_PATH is not None and config.CALENDAR_PATH.exists(),
        "busy_now": current is not None,
        "busy_until": fmt(current[1]) if current else None,
        "busy_until_utc": current[1].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if current else None,
        "minutes_left": round((current[1] - now).total_seconds() / 60, 1) if current else 0,
        "next_busy_start": fmt(upcoming[0]) if upcoming else None,
        "note": "Busy/free blocks only; no meeting details are read.",
    }


def start_demo_meeting(minutes: float = None) -> dict:
    """Write a busy block from now for the demo (dashboard button). Demo mode only."""
    _require_demo_calendar()
    minutes = minutes or config.DEMO_MEETING_MIN
    now = datetime.now().astimezone().replace(microsecond=0)
    data = {"_comment": "Demo meeting created by DEX Pulse. Busy blocks only.",
            "busy": [{"start": now.isoformat(), "end": (now + timedelta(minutes=minutes)).isoformat()}]}
    config.CALENDAR_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    log.info("Demo meeting until %s", (now + timedelta(minutes=minutes)).strftime("%H:%M:%S"))
    return calendar_status()


def end_meeting_now() -> None:
    _require_demo_calendar()
    config.CALENDAR_PATH.write_text(json.dumps({"busy": []}, indent=2), encoding="utf-8")


def _require_demo_calendar() -> None:
    """The demo buttons write the calendar file; never touch a real calendar source."""
    if not config.DEMO_MODE or config.CALENDAR_PATH is None:
        raise RuntimeError("demo meetings are only available in demo mode (DEX_DEMO=1)")


# ---------------- decisions ----------------

def decide(issue: dict, status: dict | None = None) -> tuple[str, str]:
    """Return ("ask_now" | "defer", reason). Pure apart from reading the calendar."""
    status = status or calendar_status()
    if issue["severity"] == "critical":
        return "ask_now", "critical issues are raised immediately, even during a meeting"
    if issue["type"] in NEVER_DEFER:
        return "ask_now", "you reported this yourself"
    if status["busy_now"]:
        return "defer", f"you're in a meeting until {status['busy_until']}"
    return "ask_now", "you're not in a meeting"


def _set_timing(issue: dict, note: dict) -> None:
    summary = issue.get("ai_summary") or {}
    summary["timing"] = note
    db.update_issue(issue["id"], ai_summary=summary)


def apply(_readings=None) -> None:
    """Monitor listener (runs after the rules): defer or release prompts."""
    status = calendar_status()
    for issue in db.list_issues(since_minutes=240, statuses=("open", "deferred")):
        verdict, reason = decide(issue, status)
        timing_note = (issue.get("ai_summary") or {}).get("timing")
        if issue["status"] == "open" and verdict == "defer":
            db.update_issue(issue["id"], status="deferred")
            note = {"decision": "deferred", "reason": reason, "until": status["busy_until"],
                    "until_utc": status["busy_until_utc"], "at": db.now_iso()}
            _set_timing(db.get_issue(issue["id"]), note)
            db.insert_action(issue["id"], "defer_prompt", None, None, "system",
                             f"deferred: {reason}")
            log.info("Issue #%s deferred: %s", issue["id"], reason)
        elif issue["status"] == "deferred" and verdict == "ask_now":
            db.update_issue(issue["id"], status="open")
            why = "meeting ended" if "meeting" in reason else reason
            _set_timing(db.get_issue(issue["id"]), {"decision": "released", "reason": why, "at": db.now_iso(),
                                                    "was_deferred_until": (timing_note or {}).get("until")})
            db.insert_action(issue["id"], "release_prompt", None, None, "system", f"released: {why}")
            log.info("Issue #%s released: %s", issue["id"], why)
        elif issue["status"] == "deferred" and not timing_note:
            # a concurrent write dropped the note; restore it
            _set_timing(issue, {"decision": "deferred", "reason": reason, "until": status["busy_until"],
                                "until_utc": status["busy_until_utc"], "at": db.now_iso()})
