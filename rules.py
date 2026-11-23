"""Rules engine: turns stored readings into issues with evidence.

Deterministic thresholds only. The engine never claims a proven root cause:
it records "likely contributing factors" and what it ruled out, so the AI
explanation (Feature 5) and the dashboard can show facts and inferences apart.

Issue types
- memory_pressure  RAM above the warning threshold, sustained (critical above RAM_CRIT_PCT)
- slow_app         simulated collaboration-app response above APP_SLOW_SEC, sustained
- network_trouble  latency or packet loss above threshold, sustained
- low_disk         free disk below DISK_WARN_FREE_PCT
- high_cpu         total CPU above CPU_HIGH_PCT for CPU_SUSTAIN_SEC, with the busiest processes
- long_uptime      not restarted for UPTIME_WARN_DAYS (info: advice only, no automatic action)
- reported_issue   employee feedback with no matching technical signal

An issue stays open until it is fixed (Feature 3) or the condition clears on
its own for CLEAR_SEC, in which case its status becomes "cleared".
"""
import logging
from datetime import datetime
from statistics import mean

import config
import db

log = logging.getLogger("dex.rules")

OPEN_LIKE = ("open", "deferred")  # statuses the engine may clear automatically


# ---------- helpers ----------

def _min_samples(seconds: float) -> int:
    """How many readings a window needs before we trust it (tolerates timing jitter)."""
    return max(2, int(seconds / config.SAMPLE_INTERVAL_SEC * 0.7))


def _sustained_above(signal: str, threshold: float, seconds: float = None) -> list[float] | None:
    """Window values if every reading in the window is above threshold, else None."""
    seconds = seconds or config.SUSTAIN_SEC
    values = db.window_values(signal, seconds)
    if len(values) >= _min_samples(seconds) and all(v > threshold for v in values):
        return values
    return None


def _sustained_below(signal: str, threshold: float, seconds: float = None) -> list[float] | None:
    seconds = seconds or config.SUSTAIN_SEC
    values = db.window_values(signal, seconds)
    if len(values) >= _min_samples(seconds) and all(v < threshold for v in values):
        return values
    return None


def _avg(signal: str, seconds: float = None) -> float | None:
    v = db.average(signal, seconds or config.SUSTAIN_SEC)
    return round(v, 2) if v is not None else None


def _top_process() -> dict | None:
    latest = db.latest_metrics().get("memory_usage")
    procs = (latest or {}).get("detail", {}).get("top_processes") or []
    return procs[0] if procs else None


def _seconds_between(a_iso: str, b_iso: str) -> float:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (datetime.strptime(b_iso, fmt) - datetime.strptime(a_iso, fmt)).total_seconds()


def _growing_process() -> dict | None:
    """The still-running process whose memory grew most over LEAK_WINDOW_SEC, if it grew enough.

    Uses the top-process lists already stored with every memory reading. A process
    that entered the list part-way through is measured from its first sighting, so
    growth is never overstated.
    """
    history = db.get_history("memory_usage", config.LEAK_WINDOW_SEC / 60)
    if len(history) < 2:
        return None
    seen: dict[int, dict] = {}  # pid -> first/last sighting
    for row in history:
        for p in (row.get("detail") or {}).get("top_processes") or []:
            s = seen.setdefault(p["pid"], {"name": p["name"], "first_ts": row["ts"], "first_mb": p["rss_mb"]})
            s.update(last_ts=row["ts"], last_mb=p["rss_mb"])
    running = {p["pid"] for p in (history[-1].get("detail") or {}).get("top_processes") or []}
    best = None
    for pid, s in seen.items():
        if pid not in running or s["first_ts"] == s["last_ts"]:
            continue
        grew = s["last_mb"] - s["first_mb"]
        if grew >= config.LEAK_MIN_GROWTH_MB and (best is None or grew > best["grew_mb"]):
            best = {"pid": pid, "name": s["name"], "grew_mb": round(grew),
                    "over_sec": int(_seconds_between(s["first_ts"], s["last_ts"])),
                    "rss_mb": s["last_mb"]}
    return best


def _cpu_hogs(seconds: float, n: int = 3) -> list[dict]:
    """Programs (grouped by name) with the highest average CPU over the window.

    Samples where a program was not in the top list count as 0, so this never overstates.
    """
    history = db.get_history("cpu_usage", seconds / 60)
    if not history:
        return []
    totals: dict[str, dict] = {}
    for row in history:
        for p in (row.get("detail") or {}).get("top_processes") or []:
            t = totals.setdefault(p["name"], {"name": p["name"], "sum": 0.0, "processes": 0})
            t["sum"] += p.get("cpu_pct") or 0.0
            t["processes"] = max(t["processes"], p.get("processes", 1))
    hogs = [{"name": t["name"], "cpu_pct": round(t["sum"] / len(history), 1), "processes": t["processes"]}
            for t in totals.values()]
    hogs = [h for h in hogs if h["cpu_pct"] >= 5]
    return sorted(hogs, key=lambda h: h["cpu_pct"], reverse=True)[:n]


def _recent_feedback() -> list[str]:
    return [f["text"] for f in db.recent_feedback(config.FEEDBACK_WINDOW_MIN)]


def _snapshot_observations() -> dict:
    """Averages of every signal over the sustain window, with units."""
    return {
        "ram_pct": _avg("memory_usage"),
        "cpu_pct": _avg("cpu_usage"),
        "app_response_sec": _avg("app_response_time"),
        "latency_ms": _avg("network_latency"),
        "packet_loss_pct": _avg("packet_loss"),
        "disk_free_pct": _avg("disk_free"),
        "window_sec": config.SUSTAIN_SEC,
    }


def _raise_or_refresh(issue_type: str, severity: str, evidence: dict) -> int:
    """Create the issue, or refresh evidence (and escalate) on the active one."""
    existing = db.active_issue(issue_type)
    if existing is None:
        issue_id = db.create_issue(issue_type, severity, evidence)
        log.info("New issue #%s %s (%s): %s", issue_id, issue_type, severity, evidence["summary"])
        return issue_id
    if existing["status"] == "approved":
        # A fix was approved on this evidence and is being verified: keep it as it was.
        # (The verdict compares measured before/after readings; it never reads evidence.)
        return existing["id"]
    changes = {"evidence": evidence}
    if severity == "critical" and existing["severity"] != "critical":
        changes["severity"] = "critical"
        log.info("Issue #%s escalated to critical", existing["id"])
    db.update_issue(existing["id"], **changes)
    return existing["id"]


def _clear_if_healthy(issue_type: str, healthy: bool, reason: str) -> None:
    existing = db.active_issue(issue_type)
    if existing and existing["status"] in OPEN_LIKE and healthy:
        evidence = existing["evidence"] or {}
        evidence["cleared_reason"] = reason
        db.update_issue(existing["id"], status="cleared", evidence=evidence)
        log.info("Issue #%s %s cleared on its own: %s", existing["id"], issue_type, reason)


def _ruled_out_for_memory() -> list[str]:
    """Other signals that look normal while memory is high."""
    obs, out = _snapshot_observations(), []
    if obs["cpu_pct"] is not None and obs["cpu_pct"] <= config.CPU_HIGH_PCT:
        out.append(f"CPU is not saturated ({obs['cpu_pct']}%)")
    if obs["latency_ms"] is not None and obs["latency_ms"] <= config.LATENCY_WARN_MS:
        out.append(f"Network looks normal ({obs['latency_ms']} ms)")
    if obs["disk_free_pct"] is not None and obs["disk_free_pct"] >= config.DISK_WARN_FREE_PCT:
        out.append(f"Disk has space ({obs['disk_free_pct']}% free)")
    return out


def _memory_factors(top: dict | None, growing: dict | None) -> list[str]:
    """Growth is stronger evidence than size: a large app is not necessarily leaking."""
    factors = []
    if growing:
        factors.append(f"{growing['name']} grew by {growing['grew_mb']} MB in {growing['over_sec']} s "
                       f"(now {growing['rss_mb']:.0f} MB); steady growth can indicate a memory leak")
    if top and (not growing or top["pid"] != growing["pid"]):
        factors.append(f"{top['name']} is using the most memory ({top['rss_mb']:.0f} MB)")
    return factors


# ---------- rules ----------

def check_memory() -> None:
    hot = _sustained_above("memory_usage", config.RAM_WARN_PCT)
    if hot:
        critical = _sustained_above("memory_usage", config.RAM_CRIT_PCT, seconds=config.SAMPLE_INTERVAL_SEC * 2)
        top = _top_process()
        growing = _growing_process()
        avg_ram = round(mean(hot), 1)
        summary = f"RAM averaged {avg_ram}% for {int(config.SUSTAIN_SEC)} s"
        if growing:
            summary += f"; {growing['name']} grew by {growing['grew_mb']} MB in {growing['over_sec']} s"
        elif top:
            summary += f"; top process {top['name']} uses {top['rss_mb']:.0f} MB"
        _raise_or_refresh("memory_pressure", "critical" if critical else "warning", {
            "summary": summary,
            "observations": _snapshot_observations(),
            "threshold": {"ram_warn_pct": config.RAM_WARN_PCT, "ram_crit_pct": config.RAM_CRIT_PCT},
            "top_process": top,
            "growing_process": growing,
            "likely_factors": _memory_factors(top, growing),
            "ruled_out": _ruled_out_for_memory(),
            "feedback": _recent_feedback(),
        })
    else:
        clear_line = config.RAM_WARN_PCT - config.HYSTERESIS_PCT
        _clear_if_healthy("memory_pressure",
                          bool(_sustained_below("memory_usage", clear_line, config.CLEAR_SEC)),
                          f"RAM stayed below {clear_line}% for {int(config.CLEAR_SEC)} s")


def check_slow_app() -> None:
    slow = _sustained_above("app_response_time", config.APP_SLOW_SEC)
    if slow:
        obs = _snapshot_observations()
        factors, ruled_out = [], []
        # Correlate with the other signals: what moved with the slowdown, what didn't.
        if obs["ram_pct"] is not None and obs["ram_pct"] > config.RAM_WARN_PCT - config.HYSTERESIS_PCT:
            factors.append(f"Memory pressure (RAM {obs['ram_pct']}%)")
        if obs["cpu_pct"] is not None and obs["cpu_pct"] > config.CPU_HIGH_PCT:
            factors.append(f"High CPU ({obs['cpu_pct']}%)")
        net_bad = ((obs["latency_ms"] or 0) > config.LATENCY_WARN_MS
                   or (obs["packet_loss_pct"] or 0) > config.LOSS_WARN_PCT)
        if net_bad:
            factors.append(f"Network (latency {obs['latency_ms']} ms, loss {obs['packet_loss_pct']}%)")
        elif obs["latency_ms"] is not None:
            ruled_out.append(f"Network looks normal (latency {obs['latency_ms']} ms, "
                             f"loss {obs['packet_loss_pct']}%)")
        summary = (f"{config.SIM_APP_NAME} response averaged {round(mean(slow), 2)} s "
                   f"(slow above {config.APP_SLOW_SEC} s)")
        _raise_or_refresh("slow_app", "warning", {
            "summary": summary,
            "app": config.SIM_APP_NAME,
            "simulated": True,
            "observations": obs,
            "top_process": _top_process(),
            "growing_process": _growing_process(),
            "likely_factors": factors,
            "ruled_out": ruled_out,
            "feedback": _recent_feedback(),
        })
    else:
        _clear_if_healthy("slow_app",
                          bool(_sustained_below("app_response_time", config.APP_SLOW_SEC, config.CLEAR_SEC)),
                          f"{config.SIM_APP_NAME} responded under {config.APP_SLOW_SEC} s for {int(config.CLEAR_SEC)} s")


def check_network() -> None:
    lat = _sustained_above("network_latency", config.LATENCY_WARN_MS)
    loss = _sustained_above("packet_loss", config.LOSS_WARN_PCT)
    if lat or loss:
        obs = _snapshot_observations()
        _raise_or_refresh("network_trouble", "warning", {
            "summary": f"Latency {obs['latency_ms']} ms, packet loss {obs['packet_loss_pct']}% "
                       f"for {int(config.SUSTAIN_SEC)} s",
            "observations": obs,
            "likely_factors": ["Network path or Wi-Fi quality"],
            "ruled_out": [],
            "feedback": _recent_feedback(),
        })
    else:
        healthy = (_sustained_below("network_latency", config.LATENCY_WARN_MS, config.CLEAR_SEC)
                   and _sustained_below("packet_loss", config.LOSS_WARN_PCT, config.CLEAR_SEC))
        _clear_if_healthy("network_trouble", bool(healthy), "latency and packet loss back to normal")


def check_disk() -> None:
    latest = db.latest_metrics().get("disk_free")
    if latest and latest["value"] is not None and latest["value"] < config.DISK_WARN_FREE_PCT:
        _raise_or_refresh("low_disk", "warning", {
            "summary": f"Only {latest['value']}% disk free ({latest['detail'].get('free_gb')} GB)",
            "observations": _snapshot_observations(),
            "likely_factors": ["Temporary files and caches", "Large downloads"],
            "ruled_out": [],
            "feedback": _recent_feedback(),
        })
    elif latest and latest["value"] is not None:
        _clear_if_healthy("low_disk", latest["value"] > config.DISK_WARN_FREE_PCT + config.HYSTERESIS_PCT,
                          "free disk back above threshold")


def _n_procs(hog: dict) -> str:
    return f" ({hog['processes']} processes)" if hog.get("processes", 1) > 1 else ""


def check_cpu() -> None:
    hot = _sustained_above("cpu_usage", config.CPU_HIGH_PCT, config.CPU_SUSTAIN_SEC)
    if hot:
        hogs = _cpu_hogs(config.CPU_SUSTAIN_SEC)
        obs = _snapshot_observations()
        summary = f"CPU averaged {round(mean(hot), 1)}% for {int(config.CPU_SUSTAIN_SEC)} s"
        if hogs:
            summary += f"; {hogs[0]['name']} averaged {hogs[0]['cpu_pct']}%"
        ruled_out = []
        if obs["ram_pct"] is not None and obs["ram_pct"] < config.RAM_WARN_PCT:
            ruled_out.append(f"Memory is not under pressure ({obs['ram_pct']}%)")
        _raise_or_refresh("high_cpu", "warning", {
            "summary": summary,
            "observations": obs,
            "top_cpu_process": hogs[0] if hogs else None,
            "cpu_hogs": hogs,
            "likely_factors": [f"{h['name']}{_n_procs(h)} averaged {h['cpu_pct']}% of total CPU" for h in hogs],
            "ruled_out": ruled_out,
            "feedback": _recent_feedback(),
        })
    else:
        clear_line = config.CPU_HIGH_PCT - config.HYSTERESIS_PCT
        _clear_if_healthy("high_cpu", bool(_sustained_below("cpu_usage", clear_line, config.CLEAR_SEC)),
                          f"CPU stayed below {clear_line}% for {int(config.CLEAR_SEC)} s")


def check_uptime() -> None:
    latest = db.latest_metrics().get("uptime")
    if not latest or latest["value"] is None:
        return
    days = latest["value"] / 24
    if days >= config.UPTIME_WARN_DAYS:
        _raise_or_refresh("long_uptime", "info", {
            "summary": f"Not restarted for {days:.0f} days",
            "observations": {"uptime_days": round(days, 1), "threshold_days": config.UPTIME_WARN_DAYS},
            "likely_factors": ["Updates often wait for a restart, and background processes and memory "
                               "use tend to build up over a long uptime"],
            "ruled_out": [],
            "feedback": [],
        })
    else:
        _clear_if_healthy("long_uptime", True, "device was restarted")


RULES = [check_memory, check_slow_app, check_network, check_disk, check_cpu, check_uptime]


def evaluate() -> None:
    """Run every rule once. Safe to call after each snapshot."""
    for rule in RULES:
        try:
            rule()
        except Exception:
            log.exception("Rule %s failed", rule.__name__)


def on_readings(_readings: list[dict]) -> None:
    """Monitor listener: re-evaluate after each stored snapshot."""
    evaluate()


# ---------- employee-initiated check ----------

def check_my_experience(feedback_text: str | None = None) -> dict:
    """'Check my digital experience' button: store feedback, evaluate now, report.

    If the employee reports a problem but no rule finds a technical signal,
    a 'reported_issue' is opened anyway, saying honestly that signals look normal.
    """
    if feedback_text:
        db.insert_feedback(feedback_text)
    evaluate()
    active = db.list_issues(since_minutes=60, statuses=db.ACTIVE_STATUSES)
    # long_uptime is advice, not a measurement of the slowness the employee reports
    technical = [i for i in active if i["type"] not in ("reported_issue", "long_uptime")]
    if feedback_text and not technical:
        obs = _snapshot_observations()
        issue_id = _raise_or_refresh("reported_issue", "info", {
            "summary": f"Employee reported: \"{feedback_text}\". No technical signal crossed a threshold.",
            "observations": obs,
            "likely_factors": [],
            "ruled_out": ["Memory, CPU, network and disk are within normal ranges"],
            "feedback": _recent_feedback(),
        })
        active = [db.get_issue(issue_id)]
    elif technical:
        # A real signal explains the report; the feedback is already attached as evidence.
        active = technical
    return {"observations": _snapshot_observations(), "active_issues": active}
