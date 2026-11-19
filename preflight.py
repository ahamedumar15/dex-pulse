"""Production startup checks for the local DEX Pulse agent."""
import os
from pathlib import Path

import config


VALID_BACKENDS = {"auto", "api_key", "wif", "claude_cli", "rules"}


def checks() -> list[tuple[str, bool, str]]:
    """Return explicit readiness checks without changing application state."""
    results: list[tuple[str, bool, str]] = []
    results.append((
        "database location",
        config.DB_PATH.parent.exists(),
        f"parent directory does not exist: {config.DB_PATH.parent}"
        if not config.DB_PATH.parent.exists() else str(config.DB_PATH),
    ))
    results.append((
        "database writable",
        os.access(config.DB_PATH.parent, os.W_OK),
        f"not writable: {config.DB_PATH.parent}"
        if not os.access(config.DB_PATH.parent, os.W_OK) else "writable",
    ))
    results.append((
        "sample interval",
        config.SAMPLE_INTERVAL_SEC > 0,
        f"{config.SAMPLE_INTERVAL_SEC:g} seconds",
    ))
    results.append((
        "memory thresholds",
        0 < config.RAM_WARN_PCT < config.RAM_CRIT_PCT <= 100,
        f"warning {config.RAM_WARN_PCT:g}%, critical {config.RAM_CRIT_PCT:g}%",
    ))
    cli_outside_demo = config.AI_BACKEND == "claude_cli" and not config.DEMO_MODE
    results.append((
        "AI backend setting",
        config.AI_BACKEND in VALID_BACKENDS and not cli_outside_demo,
        "claude_cli (Claude Code CLI) is development-only: set DEX_DEMO=1 or choose api_key, wif or rules"
        if cli_outside_demo else config.AI_BACKEND,
    ))
    unsafe_names = [
        name for name in config.SAFE_TO_KILL
        if not name or Path(name).name != name or name in {".", ".."}
    ]
    results.append((
        "safe process allow-list",
        not unsafe_names,
        "must contain process names only, not paths" if unsafe_names
        else "configured: " + (", ".join(sorted(config.SAFE_TO_KILL)) or "(empty: end_process disabled)"),
    ))
    demo_only = sorted((config.SAFE_TO_KILL | config.SAFE_TO_CLOSE) & config.DEMO_ONLY_PROCESSES)
    results.append((
        "demo-only processes",
        config.DEMO_MODE or not demo_only,
        f"{', '.join(demo_only)} may only be allow-listed in demo mode (DEX_DEMO=1)"
        if demo_only and not config.DEMO_MODE else ("demo mode" if config.DEMO_MODE else "none allow-listed"),
    ))
    close_bad = [n for n in config.SAFE_TO_CLOSE if Path(n).name != n or n in {".", ".."}]
    results.append((
        "safe-to-close allow-list",
        not close_bad,
        "must contain process names only, not paths" if close_bad
        else "configured: " + (", ".join(sorted(config.SAFE_TO_CLOSE)) or "(empty: close_app disabled)"),
    ))
    protected = sorted((config.SAFE_TO_KILL | config.SAFE_TO_CLOSE) & config.PROTECTED_PROCESSES)
    results.append((
        "protected processes",
        not protected,
        f"system processes must never be allow-listed: {', '.join(protected)}" if protected
        else "none allow-listed",
    ))
    results.append((
        "network probe hosts",
        bool(config.LATENCY_HOSTS),
        ", ".join(f"{h}:{p}" for h, p in config.LATENCY_HOSTS) or "DEX_LATENCY_HOSTS is empty",
    ))
    results.append((
        "verification settings",
        config.BEFORE_SEC > 0 and config.VERIFY_WAIT_SEC > 0 and config.SETTLE_SEC >= 0,
        f"before {config.BEFORE_SEC:g}s, wait {config.VERIFY_WAIT_SEC:g}s, "
        f"settle {config.SETTLE_SEC:g}s",
    ))
    return results


def failures() -> list[tuple[str, str]]:
    """Return failed checks as (name, detail) pairs."""
    return [(name, detail) for name, ok, detail in checks() if not ok]


def require_ready() -> None:
    """Stop startup with all actionable configuration failures."""
    failed = failures()
    if failed:
        details = "; ".join(f"{name}: {detail}" for name, detail in failed)
        raise RuntimeError(f"DEX Pulse preflight failed: {details}")


def main() -> int:
    """Print a human-readable preflight report for release and support checks."""
    for name, ok, detail in checks():
        print(f"[{'OK' if ok else 'FAIL'}] {name}: {detail}")
    return 1 if failures() else 0


if __name__ == "__main__":
    raise SystemExit(main())
