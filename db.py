"""SQLite storage for DEX Pulse: schema plus small helper functions.

Each call opens its own short-lived connection, so the background monitor
thread and the Streamlit UI can use the database at the same time safely.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    device_id   TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    value       REAL,
    unit        TEXT,
    detail      TEXT,
    source      TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_signal_ts ON metrics(signal_type, ts);

CREATE TABLE IF NOT EXISTS feedback (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    device_id TEXT NOT NULL,
    category  TEXT,
    text      TEXT,
    severity  TEXT
);

CREATE TABLE IF NOT EXISTS issues (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT NOT NULL,
    device_id       TEXT NOT NULL,
    type            TEXT NOT NULL,
    severity        TEXT NOT NULL,
    evidence_json   TEXT,
    status          TEXT NOT NULL,
    ai_summary_json TEXT,
    updated_ts      TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    INTEGER,
    ts          TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT,
    dry_run     TEXT,
    approved_by TEXT,
    result      TEXT,
    rollback    TEXT
);

CREATE TABLE IF NOT EXISTS verifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    INTEGER NOT NULL,
    ts          TEXT NOT NULL,
    before_json TEXT,
    after_json  TEXT,
    verdict     TEXT NOT NULL
);

-- Small shared status values (e.g. last AI call outcome, which process monitors).
-- CREATE IF NOT EXISTS doubles as the migration for databases made before it existed.
CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT,
    ts    TEXT NOT NULL
);
"""


def now_iso() -> str:
    """Current UTC time as an ISO 8601 string, e.g. 2026-11-11T09:15:00Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_minutes_ago(minutes: float) -> str:
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


_initialised = False


@contextmanager
def connect():
    global _initialised
    if not _initialised:  # create tables on first use, whoever touches the db first
        _initialised = True
        init_db()
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """Create tables if they do not exist. Safe to call many times."""
    global _initialised
    _initialised = True
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")  # lets readers and the writer work together
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def reset_db() -> None:
    """Delete all data (used before a clean demo run)."""
    with connect() as conn:
        for table in ("metrics", "feedback", "issues", "actions", "verifications"):
            conn.execute(f"DELETE FROM {table}")


# ---------- shared status values ----------

def set_state(key: str, value: dict) -> None:
    """Store a small JSON status value shared by the agent, dashboard and desktop app."""
    with connect() as conn:
        conn.execute("INSERT INTO app_state (key, value, ts) VALUES (?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, ts = excluded.ts",
                     (key, json.dumps(value), now_iso()))


def get_state(key: str) -> dict | None:
    """The stored value plus its 'ts', or None if never set."""
    with connect() as conn:
        row = conn.execute("SELECT value, ts FROM app_state WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["value"]) or {}
    except (TypeError, ValueError):
        return None
    return {**value, "ts": row["ts"]}


# ---------- metrics ----------

def insert_metrics(readings: list[dict]) -> None:
    """Store a batch of readings. Each dict needs signal_type and value."""
    rows = [
        (
            r.get("ts", now_iso()),
            r.get("device_id", config.DEVICE_ID),
            r["signal_type"],
            r.get("value"),
            r.get("unit"),
            json.dumps(r["detail"]) if isinstance(r.get("detail"), (dict, list)) else r.get("detail"),
            r.get("source", "endpoint-agent"),
        )
        for r in readings
    ]
    with connect() as conn:
        conn.executemany(
            "INSERT INTO metrics (ts, device_id, signal_type, value, unit, detail, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _row_to_metric(row: sqlite3.Row) -> dict:
    d = dict(row)
    if d.get("detail"):
        try:
            d["detail"] = json.loads(d["detail"])
        except (json.JSONDecodeError, TypeError):
            pass
    return d


def latest_metrics() -> dict:
    """The most recent reading of every signal, keyed by signal_type."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT m.* FROM metrics m
            JOIN (SELECT signal_type, MAX(id) AS max_id FROM metrics GROUP BY signal_type) last
              ON m.id = last.max_id
            """
        ).fetchall()
    return {r["signal_type"]: _row_to_metric(r) for r in rows}


def get_history(signal_type: str, minutes: float = 10) -> list[dict]:
    """All readings of one signal in the last N minutes, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM metrics WHERE signal_type = ? AND ts >= ? ORDER BY id",
            (signal_type, _iso_minutes_ago(minutes)),
        ).fetchall()
    return [_row_to_metric(r) for r in rows]


def average(signal_type: str, seconds: float) -> float | None:
    """Average value of one signal over the last N seconds (None if no data)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT AVG(value) AS avg FROM metrics WHERE signal_type = ? AND ts >= ? AND value IS NOT NULL",
            (signal_type, _iso_minutes_ago(seconds / 60)),
        ).fetchone()
    return row["avg"] if row and row["avg"] is not None else None


# ---------- feedback ----------

def insert_feedback(text: str, category: str = "app_performance", severity: str = "warning") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO feedback (ts, device_id, category, text, severity) VALUES (?, ?, ?, ?, ?)",
            (now_iso(), config.DEVICE_ID, category, text, severity),
        )


def recent_feedback(minutes: float = 30) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM feedback WHERE ts >= ? ORDER BY id DESC", (_iso_minutes_ago(minutes),)
        ).fetchall()
    return [dict(r) for r in rows]


def window_values(signal_type: str, seconds: float) -> list[float]:
    """Non-null values of one signal from the last N seconds, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT value FROM metrics WHERE signal_type = ? AND ts >= ? AND value IS NOT NULL ORDER BY id",
            (signal_type, _iso_minutes_ago(seconds / 60)),
        ).fetchall()
    return [r["value"] for r in rows]


# ---------- issues ----------

ACTIVE_STATUSES = ("open", "deferred", "approved")


def _row_to_issue(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key in ("evidence_json", "ai_summary_json"):
        if d.get(key):
            d[key.replace("_json", "")] = json.loads(d[key])
        else:
            d[key.replace("_json", "")] = None
        d.pop(key, None)
    return d


def create_issue(issue_type: str, severity: str, evidence: dict, status: str = "open") -> int:
    ts = now_iso()
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO issues (ts, device_id, type, severity, evidence_json, status, updated_ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, config.DEVICE_ID, issue_type, severity, json.dumps(evidence), status, ts),
        )
        return cur.lastrowid


def update_issue(issue_id: int, **fields) -> None:
    """Update any of: severity, evidence (dict), status, ai_summary (dict)."""
    cols, vals = [], []
    for key, value in fields.items():
        if key in ("evidence", "ai_summary"):
            cols.append(f"{key}_json = ?")
            vals.append(json.dumps(value) if value is not None else None)
        elif key in ("severity", "status"):
            cols.append(f"{key} = ?")
            vals.append(value)
        else:
            raise ValueError(f"cannot update issue field {key}")
    cols.append("updated_ts = ?")
    vals.append(now_iso())
    with connect() as conn:
        conn.execute(f"UPDATE issues SET {', '.join(cols)} WHERE id = ?", (*vals, issue_id))


def get_issue(issue_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    return _row_to_issue(row) if row else None


def active_issue(issue_type: str) -> dict | None:
    """The newest unresolved issue of this type, if any."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT * FROM issues WHERE type = ? AND status IN ({','.join('?' * len(ACTIVE_STATUSES))}) "
            "ORDER BY id DESC LIMIT 1",
            (issue_type, *ACTIVE_STATUSES),
        ).fetchone()
    return _row_to_issue(row) if row else None


def issues_with_status(status: str) -> list[dict]:
    """Every issue in one status, however old, oldest first."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM issues WHERE status = ? ORDER BY id", (status,)).fetchall()
    return [_row_to_issue(r) for r in rows]


def list_issues(since_minutes: float = 60, statuses: tuple[str, ...] | None = None) -> list[dict]:
    """Issues created or updated in the last N minutes, newest first."""
    sql = "SELECT * FROM issues WHERE updated_ts >= ?"
    params: list = [_iso_minutes_ago(since_minutes)]
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        params += list(statuses)
    with connect() as conn:
        rows = conn.execute(sql + " ORDER BY id DESC", params).fetchall()
    return [_row_to_issue(r) for r in rows]


def values_since(signal_type: str, since_iso: str) -> list[float]:
    """Non-null values of one signal recorded at or after a timestamp."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT value FROM metrics WHERE signal_type = ? AND ts >= ? AND value IS NOT NULL ORDER BY id",
            (signal_type, since_iso),
        ).fetchall()
    return [r["value"] for r in rows]


def history_between(signal_type: str, start_iso: str, end_iso: str) -> list[dict]:
    """Readings ({ts, value}) of one signal with start <= ts < end, oldest first (for charts)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts, value FROM metrics WHERE signal_type = ? AND ts >= ? AND ts < ? AND value IS NOT NULL "
            "ORDER BY id",
            (signal_type, start_iso, end_iso),
        ).fetchall()
    return [dict(r) for r in rows]


def values_between(signal_type: str, start_iso: str, end_iso: str) -> list[float]:
    """Non-null values of one signal with start <= ts < end, oldest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT value FROM metrics WHERE signal_type = ? AND ts >= ? AND ts < ? AND value IS NOT NULL "
            "ORDER BY id",
            (signal_type, start_iso, end_iso),
        ).fetchall()
    return [r["value"] for r in rows]


def iso_plus_seconds(iso: str, seconds: float) -> str:
    t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- actions (audit log) ----------

def insert_action(issue_id: int | None, action: str, target: str | None, dry_run: dict | None,
                  approved_by: str | None, result: str, rollback: str | None = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO actions (issue_id, ts, action, target, dry_run, approved_by, result, rollback) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (issue_id, now_iso(), action, target, json.dumps(dry_run) if dry_run else None,
             approved_by, result, rollback),
        )
        return cur.lastrowid


def last_executed_action(issue_id: int) -> dict | None:
    """The newest action for an issue that actually ran (result starts with 'executed')."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM actions WHERE issue_id = ? AND result LIKE 'executed%' ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
    return dict(row) if row else None


def list_actions(since_minutes: float = 120, issue_id: int | None = None) -> list[dict]:
    sql, params = "SELECT * FROM actions WHERE ts >= ?", [_iso_minutes_ago(since_minutes)]
    if issue_id is not None:
        sql += " AND issue_id = ?"
        params.append(issue_id)
    with connect() as conn:
        rows = conn.execute(sql + " ORDER BY id DESC", params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["dry_run"] = json.loads(d["dry_run"]) if d.get("dry_run") else None
        out.append(d)
    return out


# ---------- verifications ----------

def insert_verification(issue_id: int, before: dict, after: dict, verdict: str) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO verifications (issue_id, ts, before_json, after_json, verdict) VALUES (?, ?, ?, ?, ?)",
            (issue_id, now_iso(), json.dumps(before), json.dumps(after), verdict),
        )
        return cur.lastrowid


def list_verifications(since_minutes: float = 120, issue_id: int | None = None) -> list[dict]:
    sql, params = "SELECT * FROM verifications WHERE ts >= ?", [_iso_minutes_ago(since_minutes)]
    if issue_id is not None:
        sql += " AND issue_id = ?"
        params.append(issue_id)
    with connect() as conn:
        rows = conn.execute(sql + " ORDER BY id DESC", params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["before"] = json.loads(d.pop("before_json") or "{}")
        d["after"] = json.loads(d.pop("after_json") or "{}")
        out.append(d)
    return out
