"""Start the background agent (monitor + rules + timing + proposals) once per device.

The dashboard (app.py), the desktop assistant (desktop.py) and run_agent.py can all
run at the same time. Whichever starts first owns monitoring; the others only read
and write the shared database, so readings are never taken twice.

Ownership is a localhost socket held for the life of the process: the operating
system frees it automatically when that process exits.
"""
import atexit
import logging
import socket

import actions
import config
import db
import preflight
import rules
import timing
import verify
from monitor import Monitor, get_monitor

log = logging.getLogger("dex.agent")

_lock: socket.socket | None = None
_owner_monitor: Monitor | None = None
_shutdown_registered = False


def _acquire_lock() -> bool:
    global _lock
    if _lock is not None:
        return True
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no other process may share the port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", config.AGENT_LOCK_PORT))
    except OSError:
        sock.close()
        return False
    _lock = sock
    return True


ROLES = ("dashboard", "desktop app", "terminal agent")


def owner_role() -> str | None:
    """Which DEX Pulse process holds the monitor, e.g. 'terminal agent' (from the shared db)."""
    try:
        state = db.get_state("monitor_owner") or {}
    except Exception:
        state = {}
    role = state.get("role")
    return role if role in ROLES else None


def monitor_location() -> str:
    """Where monitoring runs, ready for a sentence: 'the DEX Pulse terminal agent'."""
    role = owner_role()
    return f"the DEX Pulse {role}" if role else "another DEX Pulse window"


def start(extra_listeners=(), role: str = "terminal agent") -> tuple[Monitor, bool]:
    """Start monitoring here unless another DEX Pulse process already does.

    Returns (monitor, owner). When owner is False the monitor is not started in this
    process; another one is taking readings into the same database. `role` names this
    process so the others can say where monitoring runs.
    """
    global _owner_monitor, _shutdown_registered
    preflight.require_ready()
    db.init_db()
    m = get_monitor()
    if not _acquire_lock():
        log.info("Monitoring already runs in %s; this one only reads the data", monitor_location())
        return m, False
    try:
        db.set_state("monitor_owner", {"role": role if role in ROLES else "terminal agent"})
    except Exception as exc:  # the label is cosmetic; never block monitoring on it
        log.warning("Could not record the monitor owner: %s", exc)
    for fn in extra_listeners:
        m.add_listener(fn)
    m.add_listener(verify.recover_stale)   # finish verifications lost when a process exited
    m.add_listener(rules.on_readings)      # detection after every snapshot
    m.add_listener(timing.apply)           # hold disruptive prompts during meetings
    m.add_listener(actions.auto_propose)   # new issues get a recommendation
    m.start()
    _owner_monitor = m
    if not _shutdown_registered:
        atexit.register(stop)
        _shutdown_registered = True
    return m, True


def stop(monitor: Monitor | None = None, owner: bool | None = None) -> None:
    """Stop owned monitoring and release the localhost lock explicitly."""
    global _lock, _owner_monitor
    if owner is False:
        return
    owned = owner if owner is not None else monitor is not None and monitor is _owner_monitor
    if not owned:
        return
    m = monitor or _owner_monitor
    if m is not None:
        m.stop()
    if _lock is not None:
        _lock.close()
        _lock = None
    if m is _owner_monitor:
        _owner_monitor = None
