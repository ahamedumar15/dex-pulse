"""Collect one snapshot of device, network and app signals.

Only performance counters and process names are read. No keystrokes,
screenshots, window titles, file contents or browsing data.
"""
import os
import socket
import time

import psutil

import config
import db

# The first cpu_percent() call always returns 0.0, so prime it once at import.
psutil.cpu_percent(interval=None)


def _process_label(info: dict) -> str:
    """Readable name; for Python scripts show the script, e.g. 'leaky.py'."""
    name = info.get("name") or "unknown"
    cmdline = info.get("cmdline") or []
    if name.lower().startswith("python"):
        for part in cmdline[1:]:
            if part.endswith(".py"):
                return os.path.basename(part)
    return name


_CPU_COUNT = psutil.cpu_count() or 1
_IDLE_NAMES = {"system idle process", "idle"}  # not real load


def _all_processes(with_cpu: bool = False) -> list[dict]:
    """Name, memory and (optionally) CPU of every readable process.

    Per-process CPU comes from psutil's cached Process objects: each value covers the
    time since the previous call, so the first call after start-up reads 0. It is
    divided by the core count so 100% means the whole machine, like cpu_usage.
    """
    attrs = ["pid", "name", "cmdline", "memory_info", "memory_percent"] + (["cpu_percent"] if with_cpu else [])
    procs = []
    for p in psutil.process_iter(attrs):
        try:
            info = p.info
            if info.get("memory_info") is None:
                continue
            row = {
                "pid": info["pid"],
                "name": _process_label(info),
                "rss_mb": round(info["memory_info"].rss / 1024 / 1024, 1),
                "mem_pct": round(info.get("memory_percent") or 0.0, 1),
            }
            if with_cpu:
                idle = info["pid"] == 0 or row["name"].lower() in _IDLE_NAMES
                row["cpu_pct"] = 0.0 if idle else round((info.get("cpu_percent") or 0.0) / _CPU_COUNT, 1)
            procs.append(row)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return procs


def top_processes(n: int = config.TOP_PROCESS_COUNT) -> list[dict]:
    """The n processes using the most memory."""
    return sorted(_all_processes(), key=lambda x: x["rss_mb"], reverse=True)[:n]


def _top(procs: list[dict], key: str, n: int = config.TOP_PROCESS_COUNT) -> list[dict]:
    return sorted(procs, key=lambda x: x[key], reverse=True)[:n]


def _top_cpu_by_name(procs: list[dict], n: int = config.TOP_PROCESS_COUNT) -> list[dict]:
    """CPU summed per program name: browsers and Teams spread load over many processes.

    Grouping by name also matches end_process, which ends every process with that name.
    """
    groups: dict[str, dict] = {}
    for p in procs:
        g = groups.setdefault(p["name"], {"name": p["name"], "cpu_pct": 0.0, "processes": 0})
        g["cpu_pct"] += p["cpu_pct"]
        g["processes"] += 1
    for g in groups.values():
        g["cpu_pct"] = round(min(g["cpu_pct"], 100.0), 1)
    return _top(list(groups.values()), "cpu_pct", n)


def _connect_ms(host: str, port: int) -> float | None:
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=config.LATENCY_TIMEOUT_SEC):
            return (time.perf_counter() - start) * 1000
    except OSError:
        return None


_preferred: tuple[str, int] | None = None  # the last host that answered


def _probe_trusted() -> bool:
    """Has any probe host answered recently? If not, failures can't be told apart from a block."""
    return bool(db.window_values("network_latency", config.PROBE_TRUST_HOURS * 3600))


def measure_latency(attempts: int = 3) -> tuple[float | None, float | None, dict]:
    """TCP-connect latency in ms (median of successes), loss % over attempts, and detail.

    The first host that answers is used for all attempts, so one blocked host is not
    counted as loss. If no host answers and none has answered within PROBE_TRUST_HOURS,
    the probe is reported unavailable (None, None) instead of as 100% loss.
    """
    global _preferred
    hosts = list(config.LATENCY_HOSTS)
    if _preferred in hosts:
        hosts.remove(_preferred)
        hosts.insert(0, _preferred)
    host, first = None, None
    for h in hosts:
        first = _connect_ms(*h)
        if first is not None:
            host = h
            break
    if host is None:
        detail = {"hosts": [f"{h}:{p}" for h, p in config.LATENCY_HOSTS], "reachable": False}
        if _probe_trusted():
            return None, 100.0, {**detail, "packet_loss_pct": 100.0}
        return None, None, {**detail, "unavailable": "no probe host has answered yet "
                                                     "(blocked on this network, or offline)"}
    _preferred = host
    times = [first] + [t for t in (_connect_ms(*host) for _ in range(attempts - 1)) if t is not None]
    loss_pct = round(100 * (attempts - len(times)) / attempts, 1)
    times.sort()
    return round(times[len(times) // 2], 1), loss_pct, {"host": f"{host[0]}:{host[1]}",
                                                        "packet_loss_pct": loss_pct}


def simulated_app_response(ram_pct: float) -> float:
    """Demo mode only: model of collaboration-app response time that worsens with memory pressure."""
    extra = max(0.0, ram_pct - config.SIM_APP_RAM_KNEE) * config.SIM_APP_SEC_PER_PCT
    return round(config.SIM_APP_BASE_SEC + extra, 2)


def collect_snapshot() -> list[dict]:
    """Take one set of readings in the shared event format."""
    ts = db.now_iso()
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage(os.path.abspath(os.sep))
    latency_ms, loss_pct, net_detail = measure_latency()
    uptime_h = (time.time() - psutil.boot_time()) / 3600
    procs = _all_processes(with_cpu=True)

    def reading(signal, value, unit, detail=None, source="endpoint-agent"):
        return {"ts": ts, "signal_type": signal, "value": value, "unit": unit,
                "detail": detail, "source": source}

    return [
        reading("cpu_usage", psutil.cpu_percent(interval=None), "%",
                {"top_processes": _top_cpu_by_name(procs)}),
        reading("memory_usage", mem.percent, "%",
                {"used_gb": round(mem.used / 1024**3, 2),
                 "total_gb": round(mem.total / 1024**3, 2),
                 "top_processes": [{k: p[k] for k in ("pid", "name", "rss_mb", "mem_pct")}
                                   for p in _top(procs, "rss_mb")]}),
        reading("disk_free", round(100 - disk.percent, 1), "%",
                {"free_gb": round(disk.free / 1024**3, 1)}),
        reading("network_latency", latency_ms, "ms", net_detail, source="network-probe"),
        reading("packet_loss", loss_pct, "%", source="network-probe"),
        reading("app_response_time", simulated_app_response(mem.percent), "s",
                {"app": config.SIM_APP_NAME, "simulated": True}, source="app-probe-simulated")
        if config.SIMULATE_APP else
        reading("app_response_time", None, "s",
                {"unavailable": "no app-responsiveness probe yet (simulated only in demo mode)"},
                source="app-probe"),
        reading("uptime", round(uptime_h, 2), "h"),
    ]


if __name__ == "__main__":
    import json
    print(json.dumps(collect_snapshot(), indent=2))
