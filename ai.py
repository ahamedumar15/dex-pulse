"""AI layer: Claude explains evidence, recommends an allow-listed action and
summarises measured outcomes. It never executes anything.

Backends (picked automatically, see config.AI_BACKEND):
  api_key    Claude API with ANTHROPIC_API_KEY (set in the environment or the gitignored .env).
  wif        Path A - Claude API via Workload Identity Federation (Microsoft Entra ID). No API key.
  claude_cli Path B - Claude Code signed in with OAuth, called headless with ALL its tools disabled.
  rules      Deterministic fallback, also used whenever Claude fails or times out.

Every AI answer is validated: an action that is not on the allow-list, or a
process that is not in SAFE_TO_KILL, is replaced by "none".
"""
import json
import logging
import os
import re
import shutil
import subprocess

import config

log = logging.getLogger("dex.ai")

ALL_ACTIONS = ("end_process", "close_app", "clear_temp", "empty_recycle_bin", "simulated_restart_app", "none")
DEMO_ACTIONS = frozenset({"simulated_restart_app"})  # exist only in demo mode


def allowed_actions() -> tuple[str, ...]:
    """The action allow-list for the current mode (demo actions only with DEX_DEMO=1)."""
    return tuple(a for a in ALL_ACTIONS if config.DEMO_MODE or a not in DEMO_ACTIONS)


def recommend_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "explanation": {"type": "string"},
            "contributing_factors": {"type": "array", "items": {"type": "string"}},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "alternatives": {"type": "array", "items": {"type": "string"}},
            "recommended_action": {"type": "string", "enum": list(allowed_actions())},
            "action_target": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "employee_message": {"type": "string"},
        },
        "required": ["explanation", "contributing_factors", "evidence", "confidence",
                     "alternatives", "recommended_action", "action_target", "employee_message"],
        "additionalProperties": False,
    }


_DEMO_PROMPT_LINE = "- simulated_restart_app: simulated restart of the collaboration app (demo only).\n"


def recommend_system() -> str:
    return RECOMMEND_SYSTEM.replace(_DEMO_PROMPT_LINE, "" if not config.DEMO_MODE else _DEMO_PROMPT_LINE)


RECOMMEND_SYSTEM = """You are DEX Pulse, an IT assistant that improves employees' digital experience.
Use ONLY the evidence JSON you are given. Never invent numbers.
Never claim a proven root cause: say "likely contributing factor". Mention what was ruled out.
Recommend exactly one action from this allow-list:
- end_process: force-end one process. action_target MUST be a name from safe_to_kill AND running.
- close_app: ask one app to close normally (it may prompt to save; never forced).
  action_target MUST be a name from safe_to_close AND running. Prefer it over end_process when both fit.
- clear_temp: remove old temporary files (only for low disk).
- empty_recycle_bin: permanently empty the Recycle Bin (only for low disk; Windows).
- simulated_restart_app: simulated restart of the collaboration app (demo only).
- none: no safe automatic action; explain what the employee or IT should check.
If evidence.growing_process is present, it grew steadily during the window: treat it as a stronger
likely factor than the merely largest process (top_process).
If the process you would act on is in neither safe_to_kill nor safe_to_close, choose "none" and suggest
the employee closes it themselves.
For high_cpu, the busiest processes are in evidence.cpu_hogs.
For long_uptime, choose "none" and suggest restarting at a convenient time (save work first).
employee_message: one or two friendly sentences for the employee, no jargon.
Respond with JSON only, matching the schema. No markdown."""

OUTCOME_SYSTEM = """You are DEX Pulse. Summarise the measured result of an IT action for an employee
in 2-3 plain sentences. Use ONLY the numbers given; state the verdict honestly
(improved, unresolved or inconclusive). Do not claim certainty about causes. No markdown."""


# ---------------- backend selection ----------------

def _cli_path() -> str | None:
    return config.CLAUDE_CLI_PATH or shutil.which("claude")


def _wif_configured() -> bool:
    return all(os.environ.get(k) for k in (
        "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_SERVICE_ACCOUNT_ID"))


# ---------------- health of the AI backend ----------------
# The last call's outcome is shared through the database, so the dashboard and desktop
# app show the truth even when the agent process made the call. Only a short reason is
# stored, never the error text (it can name the account or echo request details).

BACKEND_LABEL = {"claude_cli": "Claude (via Claude Code)", "wif": "Claude API", "api_key": "Claude API",
                 "rules": "Rule-based fallback"}
_FAILURE_REASON = {
    "RateLimitError": "rate limited", "AuthenticationError": "key rejected",
    "PermissionDeniedError": "access denied", "APITimeoutError": "timed out", "TimeoutExpired": "timed out",
    "APIConnectionError": "no connection", "InternalServerError": "service error",
    "OverloadedError": "service busy",
}


def failure_reason(exc: BaseException) -> str:
    """A short, secret-free reason for an AI failure, e.g. 'rate limited'."""
    for cls in type(exc).__mro__:
        if cls.__name__ in _FAILURE_REASON:
            return _FAILURE_REASON[cls.__name__]
    return "error"


def record_call(backend: str, exc: BaseException | None = None) -> None:
    """Remember whether the last Claude call worked. Never raises."""
    try:
        import db  # local import: db is not needed for the rules-only path
        db.set_state("ai_status", {"backend": backend, "ok": exc is None,
                                   "reason": None if exc is None else failure_reason(exc)})
    except Exception as err:  # a status write must never break a recommendation
        log.debug("Could not record AI status: %s", err)


def status() -> dict:
    """The configured backend and how its last call went.

    {"backend", "label", "ok": True | False | None (no call yet or rules), "reason", "ts"}
    """
    backend = backend_name()
    result = {"backend": backend, "label": BACKEND_LABEL.get(backend, backend), "ok": None,
              "reason": None, "ts": None}
    if backend == "rules":
        return result
    try:
        import db
        last = db.get_state("ai_status")
    except Exception:
        last = None
    if last and last.get("backend") == backend:
        result.update(ok=bool(last.get("ok")), reason=last.get("reason"), ts=last.get("ts"))
        if not result["ok"]:
            result["label"] = (f"{result['label']} unavailable ({result['reason']}), "
                               "using rule-based fallback")
    return result


def _api_key_configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def backend_name() -> str:
    """The backend to use. Path B (claude_cli) is development-only: demo mode, never production."""
    if config.AI_BACKEND == "claude_cli" and not config.DEMO_MODE:
        return "rules"  # preflight refuses this setting; never fall through to the CLI
    if config.AI_BACKEND in ("api_key", "wif", "claude_cli", "rules"):
        return config.AI_BACKEND
    if _api_key_configured():
        return "api_key"
    if _wif_configured():
        return "wif"
    if config.DEMO_MODE and _cli_path():
        return "claude_cli"
    return "rules"


# ---------------- Path A: Workload Identity Federation ----------------

_wif_client = None


def wif_client():
    """The shared Path A client (created on first use)."""
    global _wif_client
    if _wif_client is None:
        import anthropic  # imported lazily so Path B / rules need no extra packages
        from anthropic import WorkloadIdentityCredentials
        from azure.identity import DefaultAzureCredential

        if not config.ENTRA_SCOPE:
            raise RuntimeError("Set DEX_ENTRA_SCOPE to api://<APP_ID>/.default for Path A")
        azure_cred = DefaultAzureCredential()
        _wif_client = anthropic.Anthropic(
            credentials=WorkloadIdentityCredentials(
                identity_token_provider=lambda: azure_cred.get_token(config.ENTRA_SCOPE).token,
                federation_rule_id=os.environ["ANTHROPIC_FEDERATION_RULE_ID"],
                organization_id=os.environ["ANTHROPIC_ORGANIZATION_ID"],
                service_account_id=os.environ["ANTHROPIC_SERVICE_ACCOUNT_ID"],
                workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID"),
            ),
            timeout=config.AI_TIMEOUT_SEC,
        )
    return _wif_client


# ---------------- API key ----------------

_key_client = None


def api_client():
    """The shared Claude API client for the active backend (api_key or wif)."""
    global _key_client
    if backend_name() == "wif":
        return wif_client()
    if _key_client is None:
        import anthropic  # imported lazily so Path B / rules need no extra packages

        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("Set ANTHROPIC_API_KEY in the environment or in .env")
        _key_client = anthropic.Anthropic(api_key=key, timeout=config.AI_TIMEOUT_SEC)
    return _key_client


def _api_complete(system: str, user: str, schema: dict | None = None) -> str:
    """One Messages API call (api_key or wif). Returns the text (JSON text if schema given)."""
    output_config = {"effort": config.CLAUDE_EFFORT}
    if schema:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    kwargs = dict(model=config.CLAUDE_MODEL, max_tokens=16000, system=system,
                  messages=[{"role": "user", "content": user}], output_config=output_config)
    client = api_client()
    if config.CLAUDE_FALLBACKS:
        msg = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                          fallbacks=config.CLAUDE_FALLBACKS, **kwargs)
    else:
        msg = client.messages.create(**kwargs)
    if msg.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined the request ({getattr(msg.stop_details, 'category', None)})")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("Claude's answer was cut off (max_tokens)")
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


# ---------------- Path B: Claude Code headless ----------------

def _cli_complete(system: str, user: str, schema: dict | None = None):
    """Run `claude -p` with all built-in tools and MCP servers disabled."""
    cmd = [
        _cli_path(), "-p", user,
        "--output-format", "json",
        "--system-prompt", system,      # replaces Claude Code's coding prompt
        "--tools", "",                  # no Bash, Edit, Read... Claude cannot touch the device
        "--strict-mcp-config",          # and no MCP servers
        "--no-session-persistence",
        "--model", config.CLAUDE_CLI_MODEL,
    ]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    # Keep Path B on the OAuth login: an API key in the environment would override it.
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=config.AI_TIMEOUT_SEC,
                          encoding="utf-8", env=env)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
    if proc.returncode != 0 or data.get("is_error"):
        # e.g. "Not logged in - Please run /login": run `claude` once and sign in
        raise RuntimeError(f"claude error: {str(data.get('result'))[:300]}")
    if schema and isinstance(data.get("structured_output"), dict):
        return data["structured_output"]
    return data.get("result", "")


# ---------------- shared helpers ----------------

def _parse_json(text) -> dict:
    if isinstance(text, dict):
        return text
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    return json.loads(cleaned[start:end + 1])


def _ask(system: str, user: str, schema: dict | None = None):
    backend = backend_name()
    if backend in ("api_key", "wif"):
        return _api_complete(system, user, schema)
    if backend == "claude_cli":
        return _cli_complete(system, user, schema)
    raise RuntimeError("no AI backend")


def _running_names() -> set[str]:
    import collector  # local import keeps ai.py light
    return {p["name"].lower() for p in collector.top_processes(50)}


def validate(rec: dict) -> dict:
    """Force the recommendation onto the allow-list. AI output is never trusted blindly."""
    action = rec.get("recommended_action")
    target = rec.get("action_target")
    note = None
    if action not in allowed_actions():
        note, action, target = f"Suggested action '{action}' is not allowed", "none", None
    elif action in ("end_process", "close_app"):
        name = (target or "").lower()
        allowed = config.SAFE_TO_KILL if action == "end_process" else config.SAFE_TO_CLOSE
        if name in config.PROTECTED_PROCESSES:
            note, action, target = f"'{target}' is a protected system process", "none", None
        elif name not in allowed:
            note, action, target = f"'{target}' is not on the {action} allow-list", "none", None
        elif name not in _running_names():
            note, action, target = f"'{target}' is not running any more", "none", None
    else:
        target = None
    rec["recommended_action"], rec["action_target"] = action, target
    if note:
        rec["validation_note"] = note
        log.warning("Recommendation changed by validator: %s", note)
    return rec


# ---------------- rule-based fallback ----------------

_VERB = {"close_app": "Closing", "end_process": "Ending"}


def _process_action(name: str) -> str | None:
    """The gentlest allowed action for a process name: close_app before end_process."""
    n = (name or "").lower()
    if not n or n in config.PROTECTED_PROCESSES:
        return None
    if n in config.SAFE_TO_CLOSE:
        return "close_app"
    if n in config.SAFE_TO_KILL:
        return "end_process"
    return None


def _rules_recommend(issue: dict) -> dict:
    ev = issue.get("evidence") or {}
    top = ev.get("top_process") or {}
    top_name = (top.get("name") or "").lower()
    factors = ev.get("likely_factors", [])
    facts = [ev.get("summary", "")] + [f"Ruled out: {r}" for r in ev.get("ruled_out", [])]
    rec = {
        "explanation": ev.get("summary", ""),
        "contributing_factors": factors,
        "evidence": [f for f in facts if f],
        "confidence": "medium",
        "alternatives": [],
        "recommended_action": "none",
        "action_target": None,
        "employee_message": "We noticed something affecting your device and are looking into it.",
    }
    growing = ev.get("growing_process") or {}
    memory_related = issue["type"] == "memory_pressure" or any("Memory" in f for f in factors)
    if issue["type"] in ("memory_pressure", "slow_app") and memory_related and (top_name or growing):
        # a process that kept growing is the stronger lead; the largest one is the fallback
        suspects = [p for p in (growing, top) if p.get("name")]
        safe = next((p for p in suspects if _process_action(p["name"])), None)
        def how(p):
            return "keeps using more memory" if p is growing else "is using a lot of memory"
        if safe:
            action = _process_action(safe["name"])
            rec.update(recommended_action=action, action_target=safe["name"],
                       employee_message=f"{safe['name']} {how(safe)}. {_VERB[action]} it should speed things up.")
        else:
            lead = suspects[0]
            rec["employee_message"] = f"{lead['name']} {how(lead)}. Consider saving your work and closing it."
        rec["alternatives"] = ["Another background app may be contributing",
                               "The app itself may be slow on the server side"]
    elif issue["type"] == "high_cpu":
        hog = ev.get("top_cpu_process") or {}
        if hog.get("name") and _process_action(hog["name"]):
            action = _process_action(hog["name"])
            rec.update(recommended_action=action, action_target=hog["name"],
                       employee_message=f"{hog['name']} is keeping the processor busy. {_VERB[action]} it should help.")
        elif hog.get("name"):
            rec["employee_message"] = (f"{hog['name']} is keeping the processor busy. "
                                       "If you don't need it right now, save your work and close it.")
        else:
            rec["employee_message"] = "Your processor has been very busy for a while."
        rec["alternatives"] = ["A scheduled scan or update may be running briefly"]
    elif issue["type"] == "long_uptime":
        rec["employee_message"] = ("Your laptop hasn't been restarted in a while. Restarting at a convenient "
                                   "time (after saving your work) lets updates finish and frees resources.")
    elif issue["type"] == "slow_app" and "simulated_restart_app" in allowed_actions():
        rec.update(recommended_action="simulated_restart_app",
                   employee_message="Restarting the app may help.")
    elif issue["type"] == "low_disk":
        # recommend whichever frees more space, measured now (both are previewed before approval)
        import actions  # local import: actions imports ai
        temp_mb = actions.dry_run("clear_temp", None)["details"].get("size_mb", 0)
        bin_preview = actions.dry_run("empty_recycle_bin", None)
        bin_mb = bin_preview["details"].get("size_mb", 0) if bin_preview["allowed"] else 0
        if bin_mb > temp_mb:
            rec.update(recommended_action="empty_recycle_bin",
                       employee_message=f"Your disk is nearly full. Emptying the Recycle Bin frees about {bin_mb} MB "
                                        "(deleted items can't be restored afterwards).")
            rec["alternatives"] = [f"Clearing old temporary files would free about {temp_mb} MB"]
        else:
            rec.update(recommended_action="clear_temp",
                       employee_message="Your disk is nearly full. Clearing old temporary files will free space.")
            if bin_mb:
                rec["alternatives"] = [f"Emptying the Recycle Bin would free about {bin_mb} MB"]
    elif issue["type"] == "network_trouble":
        rec["employee_message"] = "Your network connection looks unstable. Try moving closer to Wi-Fi or using a cable."
    return rec


# ---------------- public API ----------------

def recommend(issue: dict) -> dict:
    """Explanation + one allow-listed action for an issue. Always returns a validated dict."""
    payload = {
        "issue_type": issue["type"],
        "severity": issue["severity"],
        "evidence": issue.get("evidence"),
        "safe_to_kill": sorted(config.SAFE_TO_KILL),
        "safe_to_close": sorted(config.SAFE_TO_CLOSE),
        "allowed_actions": list(allowed_actions()),
    }
    backend = backend_name()
    if backend != "rules":
        try:
            raw = _ask(recommend_system(), json.dumps(payload), recommend_schema())
            record_call(backend)
            rec = _parse_json(raw)
            rec["source"] = backend
            return validate(rec)
        except Exception as exc:
            record_call(backend, exc)
            log.warning("AI recommend failed (%s), using rules: %s", backend, exc)
            rec = _rules_recommend(issue)
            rec["source"] = "rules"
            rec["ai_error"] = str(exc)[:300]
            rec["ai_reason"] = failure_reason(exc)  # short and safe to show on screen
            return validate(rec)
    rec = _rules_recommend(issue)
    rec["source"] = "rules"
    return validate(rec)


def summarise_outcome(issue: dict, verification: dict) -> dict:
    """Plain-language summary of a measured before/after result."""
    payload = {"issue_type": issue["type"], "verdict": verification["verdict"],
               "before": verification["before"], "after": verification["after"]}
    backend = backend_name()
    if backend != "rules":
        try:
            text = _ask(OUTCOME_SYSTEM, json.dumps(payload))
            record_call(backend)
            return {"text": str(text).strip(), "source": backend}
        except Exception as exc:
            record_call(backend, exc)
            log.warning("AI summary failed (%s), using template: %s", backend, exc)
    b, a, v = verification["before"], verification["after"], verification["verdict"]
    parts = []
    if b.get("ram_pct") is not None and a.get("ram_pct") is not None:
        parts.append(f"RAM went from {b['ram_pct']}% to {a['ram_pct']}%")
    if b.get("app_response_sec") is not None and a.get("app_response_sec") is not None:
        parts.append(f"{config.SIM_APP_NAME} response from {b['app_response_sec']} s to {a['app_response_sec']} s")
    if b.get("disk_free_pct") is not None and a.get("disk_free_pct") is not None and issue["type"] == "low_disk":
        parts.append(f"free disk from {b['disk_free_pct']}% to {a['disk_free_pct']}%")
    measured = "; ".join(parts) or "no comparable readings were available"
    return {"text": f"Verdict: {v}. Measured after the action: {measured}.", "source": "rules"}
