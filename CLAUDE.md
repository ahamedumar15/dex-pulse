# DEX Pulse - project context for Claude Code

DEX Pulse is a Digital Employee Experience agent that runs **locally on each employee's laptop**.
It observes device and app signals, detects friction, explains it with Claude, fixes it with human
approval at a sensible moment, and verifies the outcome.
Lifecycle: Observe -> Understand -> Act -> Verify.

**Stage: moving from hackathon prototype to production.** The six prototype features work end to
end. The job now is hardening: tests, CI, safety, reliability, packaging and a clear split between
production behaviour and demo-only code. Production code must meet the bar below, not the
hackathon bar.

## Production decisions (agreed)
- **Deployment: local, one device per install.** The agent, dashboard and desktop assistant all run
  on the employee's own laptop. Data stays on the device. There is no central server, no fleet
  telemetry and no outbound data except the Claude API call. Don't add networked services or remote
  data collection without an explicit decision.
- **Demo code stays, behind demo mode.** It is off by default and on only with `DEX_DEMO=1`.
  See "Demo mode" below.
- **Claude backends in production: `api_key` and Entra Workload Identity Federation (Path A)**, plus
  the rule-based fallback. The Claude Code CLI backend (Path B) is for development only and must
  not be selectable in a production build.
- **Testing: pytest and CI.** Every change ships with automated tests that run in CI.
  Agent and UI flows also get a manual end-to-end check.

## Working agreement
- Work on one change at a time. Plan it, build it, test it, then summarise it and ask for approval
  before starting the next one.
- Every change needs:
  - pytest tests covering the new behaviour and its failure paths (unit tests, plus an integration
    test when it crosses modules: monitor -> rules -> actions -> verify);
  - a passing local test run (`pytest`) before it is reported as done;
  - a manual end-to-end check for agent, dashboard or desktop changes (demo mode with `leaky.py`
    is fine for that; see Testing).
- Report outcomes honestly. If a test fails or a step was skipped, say so with the output.
- Git: Claude does not stage, commit or push (see the global rules). When a change is ready,
  suggest a commit message (`<type>: <summary>`, e.g. `feat: add retry to api_key backend`) and a
  branch name (`feature/<slug>`, `fix/<slug>`). The user commits.
- Keep it Python, simple and cross-platform. **Windows is the primary target**, then macOS and Linux.
- Don't widen scope. Prefer small, reviewable diffs over rewrites.

## Non-negotiable rules
These carry over from the hackathon guide and still apply in production.
- Deterministic code decides thresholds, executes actions and computes verdicts. Claude only
  explains, recommends from a fixed list, and summarises measured results.
- Never claim a proven root cause: say "likely contributing factor" and list what was ruled out.
- Every action is allow-list only, gets a dry-run preview first, needs a human Approve/Reject, and is
  logged in `actions` (time, approver, result, rollback). The chat can propose but NEVER execute.
  Reject any action Claude suggests that is not on the allow-list.
- Verify with measured before/after signals. Never assume success.
- Privacy: performance counters and process names only. No keystrokes, screenshots, window titles,
  message contents, files or browsing data. Use a pseudonymous device id. Calendar is busy/free only.
  Don't send anything to Claude beyond what the evidence dict needs.
- Secrets: never commit an API key. `ANTHROPIC_API_KEY` lives only in the environment or the
  gitignored `.env`. Prefer Entra WIF (no static key) for managed deployments.
  Never log secrets or tokens.

## Production quality bar
- **Safety first.** `SAFE_TO_KILL` must never include system or security processes. In production
  (demo mode off) `leaky.py` must not be on the allow-list. `clear_temp` touches the user temp
  dir only. Every new action needs a dry run, a rollback note and tests that prove unsafe
  input is blocked without side effects.
- **Fail safe.** Any AI error or timeout falls back to the rule-based path. Any collector error
  skips that signal and records it as missing ("inconclusive" beats a wrong verdict). The monitor
  thread must survive exceptions in its listeners.
- **Config.** All settings live in `config.py`, can be overridden by env vars, and are validated at
  startup (the preflight check). Invalid config fails loudly with a clear message.
- **Logging.** Use the `logging` module (no `print` in library code). Include no secrets and no
  personal data beyond what the privacy rules allow.
- **Data.** SQLite (WAL) in a per-user location. Schema changes need a migration path for existing
  databases, and retention/pruning so the DB doesn't grow without bound.
- **Single instance.** Only one process monitors (localhost port lock in `agent.py`). Keep it that way.
- **Dependencies.** Pin versions in `requirements.txt`. Dev-only tools (pytest, pyinstaller, lint)
  go in `requirements-dev.txt`.
- **Packaging.** Windows build with PyInstaller (`DEXPulse.spec`). The build must not include
  `.env`, the database, `leaky.py` or Path B.

## Demo mode (`DEX_DEMO=1`)
Demo-only pieces must be gated by demo mode, clearly labelled in the UI, and absent from the
default production behaviour:
- `leaky.py` (memory-leak generator) and its place in `SAFE_TO_KILL`;
- the simulated Teams `app_response_time` signal (`collector.simulated_app_response`);
- the `simulated_restart_app` action;
- `calendar.json` as a stand-in for a real busy/free calendar source;
- the sidebar demo-meeting buttons, "Demo readiness", "Guided demo" and "Clear demo data";
- the Claude Code CLI backend (Path B), which is development only.

In production, a signal that isn't measured is reported as unavailable, never faked.

## Production gaps (to do)
Done items get ticked here.
- [x] `DEX_DEMO` flag in `config.py`; gate every demo piece listed above.
- [x] Remove Path B from production backend selection (dev/demo only).
- [ ] Move tests to pytest (currently `unittest` in `tests/test_production.py`); add pytest to
      `requirements-dev.txt`; cover rules, actions (allow-list, dry run, approve/reject), verify
      verdicts, ai fallback and validation, timing, chat (propose-only), db.
- [ ] CI (GitHub Actions): install deps, run pytest on Windows (plus Linux), fail on test failure.
- [ ] Real calendar busy/free source (e.g. Microsoft Graph free/busy), still busy/free only.
- [ ] Real app-responsiveness signal to replace the simulated one, or report it as unavailable.
- [ ] Per-user data directory for the DB; schema migrations; data retention.
- [ ] Structured logging; replace `print` calls in library code.
- [ ] Autostart at login and a clean shutdown for the agent; packaged Windows build verified.
- [ ] Pin dependency versions.

## Architecture (what exists)
- `config.py` - all settings and thresholds, env-overridable; loads `.env` (real env vars win).
  `DEMO_MODE` (DEX_DEMO=1) drives every demo piece: SAFE_TO_KILL default (`leaky.py`, else empty),
  `SIMULATE_APP` (else app_response_time is recorded as None/unavailable, so no slow_app issue),
  CALENDAR_PATH (calendar.json, else None unless DEX_CALENDAR_PATH is set), `ai.allowed_actions()`
  (simulated_restart_app only in demo), Path B auto-selection, and the dashboard's demo controls.
  Preflight fails on leaky.py or DEX_AI_BACKEND=claude_cli outside demo mode.
- `db.py` - SQLite (WAL). Tables: metrics, feedback, issues, actions, verifications.
  Issue statuses: open, deferred, approved, rejected, improved, unresolved, inconclusive, cleared.
- `collector.py` - psutil snapshot: cpu_usage (detail.top_processes: CPU summed per program name,
  normalised to the whole machine), memory_usage (detail.top_processes per pid), disk_free,
  network_latency + packet_loss (TCP connect to DEX_LATENCY_HOSTS, first host that answers; if no
  host has answered within PROBE_TRUST_HOURS both are None = unavailable, not 100% loss),
  app_response_time (simulated, demo only), uptime.
- `monitor.py` - background sampling thread, `get_monitor()`, listeners run after each snapshot.
  Listener order: `verify.recover_stale` -> `rules.on_readings` -> `timing.apply` -> `actions.auto_propose`.
- `rules.py` - memory_pressure (warning/critical), slow_app (with correlation and ruled_out),
  network_trouble, low_disk, high_cpu (CPU_SUSTAIN_SEC, busiest programs), long_uptime (info,
  advice only), reported_issue; auto-clear; `check_my_experience(feedback_text)`.
  Evidence dict: summary, observations, top_process, growing_process, likely_factors, ruled_out,
  feedback (high_cpu: top_cpu_process, cpu_hogs). `growing_process` = the still-running process
  that grew most (>= LEAK_MIN_GROWTH_MB over LEAK_WINDOW_SEC); it leads the likely factors and is
  preferred over the merely largest process when picking what to end.
- `actions.py` - allow-list, `dry_run`, `approve`/`reject`, audit log; `approve(...,
  wait_for_verdict=False)` verifies in a thread. Actions: `close_app` (graceful, like clicking X,
  never forced; SAFE_TO_CLOSE, default browsers), `end_process` (force; SAFE_TO_KILL, default
  leaky.py), `clear_temp`, `empty_recycle_bin` (Windows), `simulated_restart_app` (demo).
  `config.PROTECTED_PROCESSES` (system/security processes) can never be closed or ended; preflight
  fails if either allow-list names one. The rules fallback picks the gentlest allowed action.
- `winapi.py` - ctypes helpers: WM_CLOSE to a process's windows (matched by pid; titles never
  read), Recycle Bin query/empty.
- `verify.py` - 30 s before/after averages. Verdicts: improved (RAM < 85% and >= 15 points lower,
  app response < 3 s if measured), unresolved (reopens the issue), inconclusive.
  `recover_stale` finishes verifications whose thread died with its process (an `approved` issue
  older than VERIFY_WAIT + RECOVER_GRACE), judging them from stored readings; `_finalise` stores
  a verdict only once.
- `ai.py` - `recommend(issue)` and `summarise_outcome(issue, verification)`. Backends: `api_key`
  (tried first), Path A Entra WIF, Path B Claude Code CLI (dev only), rule-based fallback. Output is
  validated against the allow-list and stored in `issues.ai_summary_json`.
- `timing.py` - meeting-aware timing. During a busy block, warning issues are `deferred` and
  re-prompted when it ends; critical issues ask now. The timing note lives in
  `issues.ai_summary_json['timing']`. Holds/releases are logged as `defer_prompt` /
  `release_prompt` actions.
- `chat.py` - chat tools: get_status, top_processes, get_history, list_issues, get_audit_log,
  get_calendar_status, propose_fix (dry run only).
- `score.py` - experience score with components.
- `app.py` - Streamlit dashboard. Each screen is an `@st.fragment(run_every=...)`; the monitor
  starts once via `@st.cache_resource`.
- `desktop.py`, `desktop_ui/` - pywebview desktop assistant: round always-on-top bot button
  toggles a chat window with Approve/Reject cards.
- `agent.py` - single-instance agent entry point (localhost port lock).
- `run_agent.py` - terminal runner (monitor + rules). `act.py` - CLI for act/verify.
- `leaky.py` - demo memory-leak generator (demo mode only).
- `tests/` - production checks (preflight, blocked actions, lock). `DEXPulse.spec` - PyInstaller.

## Implementation notes (gotchas)
- Path B flags (Claude Code 2.1.x): `--tools ""`, `--system-prompt`, `--json-schema`,
  `--strict-mcp-config`, `--no-session-persistence`. Success JSON may carry `structured_output`;
  otherwise parse `result`. Path B strips `ANTHROPIC_API_KEY` from its env to stay on OAuth.
- Streamlit issue picker: plain selectbox with `index=` from `st.session_state['selected_issue']`
  (a keyed widget reset itself when the labels changed).
- Evidence is overwritten on every rule refresh, so put anything that must persist in
  `ai_summary_json`.
- UI design: Atkinson Hyperlegible; slate/teal/amber/red/green. Visual checks via Playwright
  screenshots.

## Testing
```
pip install -r requirements-dev.txt
pytest                                   # must pass before any change is reported done
```
Manual end-to-end check in demo mode, with thresholds lowered for speed:
```
DEX_DEMO=1 DEX_SAMPLE_INTERVAL=1 DEX_SUSTAIN=4 DEX_RAM_WARN=60 python run_agent.py   # terminal 1
python leaky.py                                                                      # terminal 2
```
Expected: leak -> issue -> recommendation -> dry run -> approve -> leaky.py ended -> verdict improved.
Tip: don't `pkill -f leaky.py` inside a shell command that itself contains that text.

## Run
```
pip install -r requirements.txt
python agent.py          # agent (single instance)
streamlit run app.py     # dashboard
python desktop.py        # desktop assistant
```
