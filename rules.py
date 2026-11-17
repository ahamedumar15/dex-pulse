"""Rules engine: turns stored readings into issues with evidence.

Deterministic thresholds only. The engine never claims a proven root cause:
it records "likely contributing factors" and what it ruled out, so the AI
explanation (Feature 5) and the dashboard can show facts and inferences apart.

Issue types
- memory_pressure  RAM above the warning threshold, sustained (critical above RAM_CRIT_PCT)
- slow_app         simulated collaboration-app response above APP_SLOW_SEC, sustained
- network_trouble  latency or packet loss above threshold, sustained
- low_disk         free disk below DISK_WARN_FREE_PCT
- reported_issue   employee feedback with no matching technical signal

An issue stays open until it is fixed (Feature 3) or the condition clears on
its own for CLEAR_SEC, in which case its status becomes "cleared".
"""
import logging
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


# ---------- rules ----------

def check_memory() -> None:
    hot = _sustained_above("memory_usage", config.RAM_WARN_PCT)
    if hot:
        critical = _sustained_above("memory_usage", config.RAM_CRIT_PCT, seconds=config.SAMPLE_INTERVAL_SEC * 2)
        top = _top_process()
        avg_ram = round(mean(hot), 1)
        summary = f"RAM averaged {avg_ram}% for {int(config.SUSTAIN_SEC)} s"
        if top:
            summary += f"; top process {top['name']} uses {top['rss_mb']:.0f} MB"
        _raise_or_refresh("memory_pressure", "critical" if critical else "warning", {
            "summary": summary,
            "observations": _snapshot_observations(),
            "threshold": {"ram_warn_pct": config.RAM_WARN_PCT, "ram_crit_pct": config.RAM_CRIT_PCT},
            "top_process": top,
            "likely_factors": [f"{top['name']} is using the most memory"] if top else [],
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


RULES = [check_memory, check_slow_app, check_network, check_disk]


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
    technical = [i for i in active if i["type"] != "reported_issue"]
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
