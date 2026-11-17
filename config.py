"""Central settings for DEX Pulse. Change values here, not in the modules."""
import hashlib
import os
import socket
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from .env into the environment. Real env vars win.

    Keeps secrets such as ANTHROPIC_API_KEY out of the code; .env is gitignored.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value:
            os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")

# Where all readings, issues and the audit log are stored.
DB_PATH = Path(os.environ.get("DEX_DB_PATH", BASE_DIR / "dex_pulse.db"))

# How often the background monitor takes a reading, in seconds.
SAMPLE_INTERVAL_SEC = float(os.environ.get("DEX_SAMPLE_INTERVAL", "5"))

# Host used to measure network latency with a TCP connect (works on Windows,
# macOS and Linux without admin rights, unlike ICMP ping).
LATENCY_HOST = os.environ.get("DEX_LATENCY_HOST", "1.1.1.1")
LATENCY_PORT = int(os.environ.get("DEX_LATENCY_PORT", "443"))
LATENCY_TIMEOUT_SEC = 2.0

# How many top processes to record with each reading.
TOP_PROCESS_COUNT = 5

# Simulated collaboration-app response time. Real Teams telemetry is not
# available on a laptop without admin APIs, so this probe models the app
# getting slower as memory pressure rises. It is clearly labelled "simulated".
SIM_APP_NAME = "Teams"
SIM_APP_BASE_SEC = 0.8        # response time when the device is healthy
SIM_APP_RAM_KNEE = 70.0       # RAM % where slowdown starts
SIM_APP_SEC_PER_PCT = 0.15    # extra seconds per RAM % above the knee


def pseudonymous_device_id() -> str:
    """A stable, non-identifying device id such as DEV-3F9A (no hostname stored)."""
    digest = hashlib.sha256(socket.gethostname().encode()).hexdigest()
    return f"DEV-{digest[:4].upper()}"


DEVICE_ID = os.environ.get("DEX_DEVICE_ID", pseudonymous_device_id())


# ---------------- Detection thresholds (prototype assumptions) ----------------
# Override any of these with environment variables for testing.
def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


RAM_WARN_PCT = _f("DEX_RAM_WARN", 90)          # memory pressure (warning)
RAM_CRIT_PCT = _f("DEX_RAM_CRIT", 97)          # critical memory
APP_SLOW_SEC = _f("DEX_APP_SLOW", 3.0)         # collaboration app considered slow
LATENCY_WARN_MS = _f("DEX_LATENCY_WARN", 200)  # network trouble
LOSS_WARN_PCT = _f("DEX_LOSS_WARN", 5)
DISK_WARN_FREE_PCT = _f("DEX_DISK_WARN", 10)   # low disk
CPU_HIGH_PCT = _f("DEX_CPU_HIGH", 90)          # high_cpu issue; also a contributing factor
CPU_SUSTAIN_SEC = _f("DEX_CPU_SUSTAIN", 60)    # CPU must stay high this long (short spikes are normal)
UPTIME_WARN_DAYS = _f("DEX_UPTIME_WARN_DAYS", 7)  # long_uptime issue: suggest a restart
# Leak evidence: a process that grew by at least LEAK_MIN_GROWTH_MB within
# LEAK_WINDOW_SEC is named as the likely factor ahead of the merely largest one.
LEAK_WINDOW_SEC = _f("DEX_LEAK_WINDOW", 120)
LEAK_MIN_GROWTH_MB = _f("DEX_LEAK_MIN_GROWTH_MB", 200)

SUSTAIN_SEC = _f("DEX_SUSTAIN", 30)            # a condition must hold this long
CLEAR_SEC = _f("DEX_CLEAR", 15)                # healthy this long -> issue cleared on its own
HYSTERESIS_PCT = 5                             # must drop this far below a threshold to clear
FEEDBACK_WINDOW_MIN = 15                       # feedback this recent is attached as evidence


# ---------------- Actions and verification ----------------
# Only processes with these names may ever be ended. Add apps you trust via
# DEX_SAFE_TO_KILL="leaky.py,notepad.exe". System processes must never be listed.
SAFE_TO_KILL = {
    name.strip().lower()
    for name in os.environ.get("DEX_SAFE_TO_KILL", "leaky.py").split(",")
    if name.strip()
}
BEFORE_SEC = _f("DEX_BEFORE", 30)        # "before" average window
VERIFY_WAIT_SEC = _f("DEX_VERIFY_WAIT", 30)  # wait after the action before judging
SETTLE_SEC = _f("DEX_SETTLE", 3)         # ignore readings this soon after the action
# An "approved" issue with no verdict this long after VERIFY_WAIT_SEC lost its verification
# thread (the process exited); the agent then judges it from stored readings.
RECOVER_GRACE_SEC = _f("DEX_RECOVER_GRACE", 60)
IMPROVE_MIN_DROP_PCT = 15                # RAM must fall at least this many points
TEMP_MIN_AGE_HOURS = 24                  # clear_temp only removes files older than this

# ---------------- AI (Claude) ----------------
# Backend is picked automatically: "api_key" if ANTHROPIC_API_KEY is set (env or .env),
# else "wif" (Path A) if federation IDs are set, else "claude_cli" (Path B) if the
# claude command exists, else "rules".
# Force one with DEX_AI_BACKEND=api_key|wif|claude_cli|rules.
AI_BACKEND = os.environ.get("DEX_AI_BACKEND", "auto")
CLAUDE_MODEL = os.environ.get("DEX_CLAUDE_MODEL", "claude-sonnet-5-5")   # api_key and Path A
CLAUDE_EFFORT = os.environ.get("DEX_CLAUDE_EFFORT", "low")               # low|medium|high|xhigh|max
# Server-side refusal fallback for single-shot calls ("default" = API picks the model;
# set DEX_CLAUDE_FALLBACKS= to turn it off, e.g. for a model that does not support it).
CLAUDE_FALLBACKS = os.environ.get("DEX_CLAUDE_FALLBACKS", "default")
CLAUDE_CLI_MODEL = os.environ.get("DEX_CLAUDE_CLI_MODEL", "sonnet")      # Path B
CLAUDE_CLI_PATH = os.environ.get("DEX_CLAUDE_CLI", "")  # optional full path to claude
ENTRA_SCOPE = os.environ.get("DEX_ENTRA_SCOPE", "")     # e.g. api://<APP_ID>/.default
AI_TIMEOUT_SEC = _f("DEX_AI_TIMEOUT", 90)


# ---------------- Meeting-aware timing ----------------
# Busy/free blocks only (no titles, attendees or content). See calendar.json.
CALENDAR_PATH = Path(os.environ.get("DEX_CALENDAR_PATH", BASE_DIR / "calendar.json"))
DEMO_MEETING_MIN = _f("DEX_DEMO_MEETING_MIN", 2)   # length of the sidebar "demo meeting"


# ---------------- Processes ----------------
# Only one process monitors at a time (agent.py holds this localhost port while it runs).
AGENT_LOCK_PORT = int(os.environ.get("DEX_AGENT_LOCK_PORT", "47821"))
DASHBOARD_URL = os.environ.get("DEX_DASHBOARD_URL", "http://localhost:8501")
