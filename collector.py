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


def top_processes(n: int = config.TOP_PROCESS_COUNT) -> list[dict]:
    """The n processes using the most memory."""
    procs = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info", "memory_percent"]):
        try:
            info = p.info
            if info.get("memory_info") is None:
                continue
            procs.append({
                "pid": info["pid"],
                "name": _process_label(info),
                "rss_mb": round(info["memory_info"].rss / 1024 / 1024, 1),
                "mem_pct": round(info.get("memory_percent") or 0.0, 1),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    procs.sort(key=lambda x: x["rss_mb"], reverse=True)
    return procs[:n]


def measure_latency(attempts: int = 3) -> tuple[float | None, float]:
    """TCP-connect latency in ms (median of successes) and loss % over attempts."""
    times = []
    for _ in range(attempts):
        start = time.perf_counter()
        try:
            with socket.create_connection(
                (config.LATENCY_HOST, config.LATENCY_PORT), timeout=config.LATENCY_TIMEOUT_SEC
            ):
                times.append((time.perf_counter() - start) * 1000)
        except OSError:
            pass
    loss_pct = round(100 * (attempts - len(times)) / attempts, 1)
    if not times:
        return None, loss_pct
    times.sort()
    return round(times[len(times) // 2], 1), loss_pct


def simulated_app_response(ram_pct: float) -> float:
    """Model of collaboration-app response time that worsens with memory pressure."""
    extra = max(0.0, ram_pct - config.SIM_APP_RAM_KNEE) * config.SIM_APP_SEC_PER_PCT
    return round(config.SIM_APP_BASE_SEC + extra, 2)


def collect_snapshot() -> list[dict]:
    """Take one set of readings in the shared event format."""
    ts = db.now_iso()
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage(os.path.abspath(os.sep))
    latency_ms, loss_pct = measure_latency()
    uptime_h = (time.time() - psutil.boot_time()) / 3600

    def reading(signal, value, unit, detail=None, source="endpoint-agent"):
        return {"ts": ts, "signal_type": signal, "value": value, "unit": unit,
                "detail": detail, "source": source}

    return [
        reading("cpu_usage", psutil.cpu_percent(interval=None), "%"),
        reading("memory_usage", mem.percent, "%",
                {"used_gb": round(mem.used / 1024**3, 2),
                 "total_gb": round(mem.total / 1024**3, 2),
                 "top_processes": top_processes()}),
        reading("disk_free", round(100 - disk.percent, 1), "%",
                {"free_gb": round(disk.free / 1024**3, 1)}),
        reading("network_latency", latency_ms, "ms",
                {"host": config.LATENCY_HOST, "packet_loss_pct": loss_pct}, source="network-probe"),
        reading("packet_loss", loss_pct, "%", source="network-probe"),
        reading("app_response_time", simulated_app_response(mem.percent), "s",
                {"app": config.SIM_APP_NAME, "simulated": True}, source="app-probe-simulated"),
        reading("uptime", round(uptime_h, 2), "h"),
    ]


if __name__ == "__main__":
    import json
    print(json.dumps(collect_snapshot(), indent=2))
