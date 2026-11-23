"""Ask DEX Pulse: chat that answers only from logged data.

The chat can READ the device state through the tools below and can PREPARE a
fix (dry run). It can never execute one: that only happens through the
Approve button, so every change stays approved and logged.

Backends (same selection as ai.py):
  api_key /
  wif        real tool calling: Claude chooses which tools to call
  claude_cli the backend runs every read-only tool and passes the results as a
             "context bundle" (Claude Code's own tools stay disabled)
  rules      keyword matching over the same tool results
"""
import contextvars
import json
import logging
import re
from datetime import datetime, timezone

import actions
import ai
import collector
import config
import db
import rules

log = logging.getLogger("dex.chat")

SYSTEM = f"""You are DEX Pulse, a friendly IT assistant on the employee's laptop.
Answer ONLY from the tool results / data provided. If the data does not answer the question, say so.
Separate what was measured (facts with numbers and times) from what is likely (inference); give confidence.
Never claim a proven root cause; say "likely contributing factor".
You cannot change anything on the device. To fix something, call propose_fix: the chat then shows the
employee a card with a preview and Approve / Reject buttons. Only their click runs the fix; never say you ran it.
If the employee describes a problem in their own words (e.g. "Teams keeps freezing"), call check_my_experience
with their words so it is logged as feedback and the device is re-checked right away.
{f"{config.SIM_APP_NAME} response times are simulated for the demo; say so if you mention them."
 if config.SIMULATE_APP else "App response time is not measured on this device; never guess it."}
Keep answers short: 2-5 sentences or a few bullets. Plain language, no jargon. Times are UTC."""


# ---------------- tools (read-only, plus one dry-run preparer) ----------------

def get_status() -> dict:
    """Latest reading of every signal plus open issues."""
    latest = db.latest_metrics()
    status = {k: {"value": v["value"], "unit": v["unit"], "at": v["ts"]} for k, v in latest.items()}
    if "app_response_time" in status:
        status["app_response_time"]["note"] = "simulated (demo)" if config.SIMULATE_APP else "not measured"
    active = db.list_issues(since_minutes=240, statuses=db.ACTIVE_STATUSES)
    return {"signals": status,
            "open_issues": [{"id": i["id"], "type": i["type"], "severity": i["severity"],
                             "status": i["status"], "summary": i["evidence"]["summary"]} for i in active]}


def top_processes(n: int = 5) -> list[dict]:
    """Processes using the most memory right now."""
    return collector.top_processes(max(1, min(int(n), 10)))


def get_history(signal: str = "memory_usage", minutes: int = 10) -> dict:
    """Min/avg/max and the last values of one signal over recent minutes."""
    rows = db.get_history(signal, max(1, min(int(minutes), 120)))
    vals = [r["value"] for r in rows if r["value"] is not None]
    if not vals:
        return {"signal": signal, "readings": 0}
    return {"signal": signal, "minutes": minutes, "readings": len(vals),
            "min": round(min(vals), 2), "avg": round(sum(vals) / len(vals), 2), "max": round(max(vals), 2),
            "first_at": rows[0]["ts"], "last_at": rows[-1]["ts"], "last_values": vals[-5:]}


def list_issues(since_minutes: int = 120) -> list[dict]:
    """Issues with evidence, recommendation and verdict."""
    out = []
    for i in db.list_issues(since_minutes=max(1, int(since_minutes))):
        rec = (i.get("ai_summary") or {}).get("recommendation") or {}
        outcome = (i.get("ai_summary") or {}).get("outcome") or {}
        out.append({
            "id": i["id"], "type": i["type"], "severity": i["severity"], "status": i["status"],
            "detected_at": i["ts"], "summary": i["evidence"].get("summary"),
            "likely_factors": i["evidence"].get("likely_factors"), "ruled_out": i["evidence"].get("ruled_out"),
            "feedback": i["evidence"].get("feedback"),
            "recommended_action": rec.get("recommended_action"), "action_target": rec.get("action_target"),
            "explanation": rec.get("explanation"), "outcome": outcome.get("text"),
            "cleared_reason": i["evidence"].get("cleared_reason"),
            "timing": (i.get("ai_summary") or {}).get("timing"),
            # set while the same fix, already run for another issue, is being verified
            "rechecking_after_fix_for": actions.covered_by(i),
        })
    return out


def get_audit_log(since_minutes: int = 240) -> dict:
    """Every proposed, approved, rejected action and every verification verdict."""
    mins = max(1, int(since_minutes))
    return {
        "actions": [{"at": a["ts"], "issue": a["issue_id"], "action": a["action"], "target": a["target"],
                     "by": a["approved_by"] or "system", "result": a["result"]}
                    for a in db.list_actions(since_minutes=mins)],
        "verifications": [{"at": v["ts"], "issue": v["issue_id"], "verdict": v["verdict"],
                           "reason": v["after"].get("reason"),
                           "before": {k: v["before"].get(k) for k in ("ram_pct", "app_response_sec")},
                           "after": {k: v["after"].get(k) for k in ("ram_pct", "app_response_sec")}}
                          for v in db.list_verifications(since_minutes=mins)],
    }


def get_calendar_status() -> dict:
    """Whether the employee is in a meeting (busy/free only), and until when."""
    try:
        import timing  # Feature 6
        return timing.calendar_status()
    except ImportError:
        return {"configured": False, "note": "Meeting-aware timing is not set up yet."}


# Issue ids prepared by propose_fix during the current answer() call (the UI shows a card for each).
_prepared: contextvars.ContextVar[list | None] = contextvars.ContextVar("prepared_fixes", default=None)


def propose_fix(issue_id: int) -> dict:
    """Prepare (dry run) the recommended fix for an issue. Does NOT run it."""
    issue = db.get_issue(int(issue_id))
    if not issue:
        return {"error": f"issue {issue_id} not found"}
    if issue["status"] not in ("open", "deferred"):
        return {"error": f"issue {issue_id} is {issue['status']}; nothing to approve"}
    cover = actions.covered_by(issue)
    if cover:
        return {"error": f"issue {issue_id} is being re-checked after the same fix ran for issue {cover}; "
                         "nothing to approve"}
    rec = (issue.get("ai_summary") or {}).get("recommendation") or actions.propose(int(issue_id))
    prepared = _prepared.get()
    if prepared is not None and issue["id"] not in prepared:
        prepared.append(issue["id"])
    return {"issue": issue["id"], "action": rec["recommended_action"], "target": rec.get("action_target"),
            "preview": rec["dry_run"]["will"], "warnings": rec["dry_run"].get("warnings"),
            "next_step": "The employee now sees a card with Approve and Reject buttons in the chat."}


def check_my_experience(feedback: str = "") -> dict:
    """Log what the employee says is wrong (if anything) as feedback and re-check the device now.
    Use when the employee reports a problem in their own words or asks for a fresh check."""
    result = rules.check_my_experience((feedback or "").strip() or None)
    return {"logged_feedback": bool((feedback or "").strip()),
            "observations": result["observations"],
            "active_issues": [{"id": i["id"], "type": i["type"], "severity": i["severity"],
                               "status": i["status"], "summary": i["evidence"].get("summary")}
                              for i in result["active_issues"]]}


TOOLS = {
    "get_status": get_status, "top_processes": top_processes, "get_history": get_history,
    "list_issues": list_issues, "get_audit_log": get_audit_log,
    "get_calendar_status": get_calendar_status, "propose_fix": propose_fix,
    "check_my_experience": check_my_experience,
}

TOOL_SCHEMAS = [
    {"name": "get_status", "description": get_status.__doc__, "input_schema": {"type": "object", "properties": {}}},
    {"name": "top_processes", "description": top_processes.__doc__,
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 10}}}},
    {"name": "get_history", "description": get_history.__doc__ + " Signals: memory_usage, cpu_usage, "
     "app_response_time, network_latency, packet_loss, disk_free.",
     "input_schema": {"type": "object", "properties": {
         "signal": {"type": "string", "enum": ["memory_usage", "cpu_usage", "app_response_time",
                                               "network_latency", "packet_loss", "disk_free"]},
         "minutes": {"type": "integer", "minimum": 1, "maximum": 120}}, "required": ["signal"]}},
    {"name": "list_issues", "description": list_issues.__doc__,
     "input_schema": {"type": "object", "properties": {"since_minutes": {"type": "integer"}}}},
    {"name": "get_audit_log", "description": get_audit_log.__doc__,
     "input_schema": {"type": "object", "properties": {"since_minutes": {"type": "integer"}}}},
    {"name": "get_calendar_status", "description": get_calendar_status.__doc__,
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "propose_fix", "description": propose_fix.__doc__,
     "input_schema": {"type": "object", "properties": {"issue_id": {"type": "integer"}}, "required": ["issue_id"]}},
    {"name": "check_my_experience", "description": check_my_experience.__doc__,
     "input_schema": {"type": "object", "properties": {
         "feedback": {"type": "string", "description": "The employee's own words, e.g. 'Teams is slow'."}}}},
]


def run_tool(name: str, args: dict | None = None):
    if name not in TOOLS:
        return {"error": f"unknown tool {name}"}
    try:
        return TOOLS[name](**(args or {}))
    except Exception as exc:
        log.exception("Tool %s failed", name)
        return {"error": str(exc)}


def context_bundle() -> dict:
    """All read-only tool results at once (Path B and the rules fallback)."""
    return {
        "now_utc": db.now_iso(),
        "status": get_status(),
        "top_processes": top_processes(5),
        "memory_last_10_min": get_history("memory_usage", 10),
        "app_response_last_10_min": get_history("app_response_time", 10),
        "issues": list_issues(240),
        "audit_log": get_audit_log(240),
        "calendar": get_calendar_status(),
    }


# ---------------- backends ----------------

def _history_text(history: list[dict], limit: int = 6) -> str:
    turns = history[-limit:]
    return "\n".join(f"{'Employee' if m['role'] == 'user' else 'DEX Pulse'}: {m['content']}" for m in turns)


def _answer_api(question: str, history: list[dict]) -> str:
    client = ai.api_client()
    messages = [{"role": m["role"], "content": m["content"]} for m in history[-6:]]
    while messages and messages[0]["role"] != "user":  # the API needs a user turn first
        messages.pop(0)
    messages.append({"role": "user", "content": question})
    for _ in range(6):  # tool-use loop
        resp = client.messages.create(model=config.CLAUDE_MODEL, max_tokens=16000, system=SYSTEM,
                                      tools=TOOL_SCHEMAS, messages=messages,
                                      output_config={"effort": config.CLAUDE_EFFORT})
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude declined the question")
        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if b.type == "text").strip()
        messages.append({"role": "assistant", "content": resp.content})
        results = [{"type": "tool_result", "tool_use_id": b.id,
                    "content": json.dumps(run_tool(b.name, b.input), default=str)}
                   for b in resp.content if b.type == "tool_use"]
        messages.append({"role": "user", "content": results})
    return "I looked at a lot of data but couldn't finish an answer. Please ask a narrower question."


def _answer_cli(question: str, history: list[dict]) -> str:
    bundle = context_bundle()
    lower = question.lower()
    if any(w in lower for w in ("fix it", "fix this", "do it", "end it", "prepare")):
        waiting = [i for i in bundle["issues"] if i["status"] in ("open", "deferred")
                   and not i.get("rechecking_after_fix_for")]
        if waiting:
            bundle["prepared_fix"] = propose_fix(waiting[0]["id"])
    prompt = (f"Device data (JSON, from DEX Pulse tools):\n{json.dumps(bundle, default=str)}\n\n"
              f"Conversation so far:\n{_history_text(history)}\n\nEmployee: {question}\n\nDEX Pulse:")
    return str(ai._cli_complete(SYSTEM, prompt)).strip()


def _has(text: str, *phrases: str) -> bool:
    """Whole-word / whole-phrase match (so 'ok' does not match 'joke')."""
    return any(re.search(rf"\b{re.escape(p)}\b", text) for p in phrases)


def _t(iso: str | None) -> str:
    """UTC ISO timestamp -> local HH:MM:SS."""
    if not iso:
        return "-"
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M:%S")


def _fmt_issue(i: dict) -> str:
    line = f"#{i['id']} {i['type'].replace('_', ' ')} ({i['status']}): {i['summary']}."
    if i.get("likely_factors"):
        line += f" Likely factor: {', '.join(i['likely_factors'])}."
    if i.get("ruled_out"):
        line += f" Ruled out: {', '.join(i['ruled_out'])}."
    return line


def _answer_rules(question: str, history: list[dict]) -> str:
    q = question.lower()
    b = context_bundle()
    sig = b["status"]["signals"]
    val = lambda k: (sig.get(k) or {}).get("value")
    open_issues = [i for i in b["issues"] if i["status"] in ("open", "deferred", "approved")]
    if not sig:
        return "I don't have any readings yet. Monitoring starts within a few seconds of opening DEX Pulse."

    if _has(q, "fix it", "fix this", "do it", "end it", "kill", "prepare"):
        waiting = [i for i in open_issues if i["status"] in ("open", "deferred")
                   and not i.get("rechecking_after_fix_for")]
        if not waiting:
            return "There is nothing waiting for a fix right now."
        p = propose_fix(waiting[0]["id"])
        if "error" in p:
            return p["error"]
        return (f"I've prepared it: {p['preview']} {' '.join(p.get('warnings') or [])} "
                "I can't run it myself: use Approve on the card below if you want it done.")

    if _has(q, "meeting", "wait", "waited", "calendar"):
        cal = b["calendar"]
        held = [i for i in b["issues"] if (i.get("timing") or {}).get("decision") in ("deferred", "released")]
        parts = []
        for i in held:
            t = i["timing"]
            if t["decision"] == "deferred":
                parts.append(f"I'm holding issue #{i['id']} ({i['type'].replace('_', ' ')}) because {t['reason']}; "
                             "I'll ask you when it ends. Say \"fix it\" if you want to do it now anyway.")
            else:
                parts.append(f"Issue #{i['id']} was held during your meeting and released when it ended, "
                             "so you weren't interrupted.")
        if cal.get("busy_now"):
            parts.append(f"Your calendar shows you busy until {cal['busy_until']}.")
        elif not parts:
            parts.append("You're not in a meeting, so fixes are offered straight away. "
                         "Only critical issues interrupt a meeting.")
        return " ".join(parts)

    if _has(q, "fixed", "fix", "did you", "today", "happened", "changed", "log", "history", "approved"):
        log_ = b["audit_log"]
        executed = [a for a in log_["actions"] if a["result"].startswith("executed")]
        if not executed and not log_["verifications"]:
            return "No fixes have been run yet. Issues so far:\n" + (
                "\n".join(f"- {_fmt_issue(i)}" for i in b["issues"][:5]) or "- none")
        lines = [f"- {_t(a['at'])}: {a['action']} {a['target'] or ''} approved by {a['by']} ({a['result']})"
                 for a in reversed(executed)]
        lines += [f"- {_t(v['at'])}: issue #{v['issue']} verdict {v['verdict']} ({v['reason']})"
                  for v in reversed(log_["verifications"])]
        return "Here's what was done (measured, from the audit log):\n" + "\n".join(lines)

    if _has(q, "memory", "ram", "using", "process", "processes", "app") and not _has(q, "slow"):
        procs = "\n".join(f"- {p['name']}: {p['rss_mb']:.0f} MB" for p in b["top_processes"])
        return f"Memory is at {val('memory_usage')}%. The heaviest processes right now:\n{procs}"

    if _has(q, "network", "wifi", "wi-fi", "internet", "connection"):
        if val("network_latency") is None and val("packet_loss") is None:
            return ("Network quality can't be measured right now: none of the probe hosts has answered "
                    "(they may be blocked on this network, or the device is offline).")
        if val("network_latency") is None:
            return "No probe host is answering at the moment, so the connection looks down (100% packet loss)."
        return (f"Network latency is {val('network_latency')} ms with {val('packet_loss')}% packet loss "
                f"(warning above {config.LATENCY_WARN_MS:g} ms or {config.LOSS_WARN_PCT:g}% loss).")

    if _has(q, "disk", "storage", "space"):
        return f"Free disk space is {val('disk_free')}% (warning below {config.DISK_WARN_FREE_PCT:g}%)."

    if _has(q, "slow", "why", "status", "how is", "health", "problem", "wrong", "ok", "okay", "laggy", "lag"):
        if open_issues:
            sim = f" {config.SIM_APP_NAME} response is simulated." if config.SIMULATE_APP else ""
            return ("Here's what I measured:\n" + "\n".join(f"- {_fmt_issue(i)}" for i in open_issues)
                    + f"\n(Likely factors, not proven causes.{sim})")
        app = (f", {config.SIM_APP_NAME} {val('app_response_time')} s (simulated)" if config.SIMULATE_APP else "")
        net = f"network {val('network_latency')} ms" if val("network_latency") is not None else "network not measured"
        return (f"Nothing is above a threshold right now: memory {val('memory_usage')}%, CPU {val('cpu_usage')}%, "
                f"{net}{app}. "
                "If it still feels slow, use Check now on the Overview tab so I can log it.")

    return ("I can answer questions about your device from what I've measured, for example: "
            "\"Why is my laptop slow?\", \"What's using my memory?\", \"What did you fix today?\" "
            "or \"Fix it\" to prepare a fix for you to approve.")


def answer(question: str, history: list[dict] | None = None) -> dict:
    """Reply to the employee. Returns {"text", "source", "proposals", "error"?}.

    proposals: ids of issues whose fix was prepared (dry run) during this answer;
    the dashboard shows an Approve / Reject card for each. Nothing is executed here.
    """
    history = history or []
    token = _prepared.set([])
    try:
        reply = _answer(question, history)
        reply["proposals"] = list(_prepared.get() or [])
        return reply
    finally:
        _prepared.reset(token)


def _answer(question: str, history: list[dict]) -> dict:
    backend = ai.backend_name()
    if backend != "rules":
        try:
            fn = _answer_api if backend in ("api_key", "wif") else _answer_cli
            text = fn(question, history)
            ai.record_call(backend)
            return {"text": text, "source": backend}
        except Exception as exc:
            ai.record_call(backend, exc)
            log.warning("Chat via %s failed, using rules: %s", backend, exc)
            return {"text": _answer_rules(question, history), "source": "rules", "error": str(exc)[:200]}
    return {"text": _answer_rules(question, history), "source": "rules"}
