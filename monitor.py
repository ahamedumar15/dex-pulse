"""Background monitor: takes a snapshot every few seconds and stores it.

Other features register a listener (e.g. the rules engine) that runs after
each snapshot is saved. One failing listener never stops the monitor.
"""
import logging
import threading
import time
from typing import Callable

import collector
import config
import db

log = logging.getLogger("dex.monitor")

Listener = Callable[[list[dict]], None]


class Monitor:
    def __init__(self, interval: float = config.SAMPLE_INTERVAL_SEC):
        self.interval = interval
        self._listeners: list[Listener] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.tick_count = 0
        self.last_tick_ts: str | None = None
        self.last_error: str | None = None
        db.init_db()  # tables exist even if tick() is called without start()

    def add_listener(self, fn: Listener) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dex-monitor", daemon=True)
        self._thread.start()
        log.info("Monitor started (every %ss, device %s)", self.interval, config.DEVICE_ID)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 5)

    def tick(self) -> list[dict]:
        """Take, store and broadcast one snapshot. Usable without the thread."""
        readings = collector.collect_snapshot()
        db.insert_metrics(readings)
        self.tick_count += 1
        self.last_tick_ts = readings[0]["ts"]
        for fn in list(self._listeners):
            try:
                fn(readings)
            except Exception as exc:  # a listener bug must not kill monitoring
                log.exception("Listener %s failed", getattr(fn, "__name__", fn))
                self.last_error = f"{getattr(fn, '__name__', 'listener')}: {exc}"
        return readings

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.tick()
            except Exception as exc:
                log.exception("Snapshot failed")
                self.last_error = str(exc)
            # wait the remainder of the interval, waking immediately on stop()
            self._stop.wait(max(0.0, self.interval - (time.monotonic() - started)))


_monitor: Monitor | None = None
_lock = threading.Lock()


def get_monitor() -> Monitor:
    """The single shared monitor for this process."""
    global _monitor
    with _lock:
        if _monitor is None:
            _monitor = Monitor()
        return _monitor


if __name__ == "__main__":
    # Run the monitor on its own and print a one-line summary of each snapshot.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    m = get_monitor()

    def print_summary(readings):
        v = {r["signal_type"]: r["value"] for r in readings}
        top = readings[1]["detail"]["top_processes"][0]
        print(f"{readings[0]['ts']}  CPU {v['cpu_usage']:5.1f}%  RAM {v['memory_usage']:5.1f}%  "
              f"disk free {v['disk_free']:5.1f}%  latency {v['network_latency']} ms  "
              + (f"{config.SIM_APP_NAME} {v['app_response_time']} s (sim)  " if config.SIMULATE_APP else "")
              + f"top: {top['name']} {top['rss_mb']} MB")

    m.add_listener(print_summary)
    m.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        m.stop()
