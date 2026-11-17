# DEX Pulse - project context for Claude Code

Hackathon prototype (Code Crunch | ExperienceOps, Digital Employee Experience).
A background agent on the employee's laptop that observes device/app signals, detects friction,
explains it with Claude, fixes it with human approval at a sensible moment, and verifies the outcome.
Lifecycle: Observe -> Understand -> Act -> Verify.

## Working agreement
- Build ONE feature at a time. When a feature is finished and tested, stop, summarise it, and
  ask the user for approval before starting the next one.
- Test every feature end to end before reporting it done (use `leaky.py` to create memory pressure;
  thresholds can be lowered with env vars, e.g. `DEX_SAMPLE_INTERVAL=1 DEX_SUSTAIN=4 DEX_RAM_WARN=60`).
- Commit after each approved feature with a message like `Feature N: <name> - <summary>`.
- Keep it Python, simple and cross-platform (the demo laptop is likely Windows).

## Non-negotiable rules (from the hackathon guide)
- Deterministic code decides thresholds, executes actions and computes verdicts. Claude only
  explains, recommends from a fixed list, and summarises measured results.
- Never claim a proven root cause: say "likely contributing factor"; list what was ruled out.
- Every action: allow-list only, dry-run preview first, human Approve/Reject, logged in `actions`
  (time, approver, result, rollback). The chat can propose but NEVER execute.
- Verify with measured before/after signals, never assume success.
- Privacy: performance counters and process names only. No keystrokes, screenshots, window titles,
  message contents, files or browsing data. Pseudonymous device id. Calendar = busy/free only.
- Never commit an API key. `ANTHROPIC_API_KEY` lives only in the gitignored `.env` (or the
  environment); the `api_key` backend in `ai.py` uses it. OAuth paths (WIF, Claude Code) still work.

## Status
- [x] Feature 1: Observe - `db.py`, `collector.py`, `monitor.py`, `leaky.py`, `config.py`
- [x] Feature 2: Detect - `rules.py`, `run_agent.py`
- [x] Feature 3: Act and verify, with AI recommendation and outcome summary - `actions.py`, `verify.py`, `ai.py`, `act.py`
- [x] Feature 4: Dashboard (Streamlit) - `app.py`, `score.py`, `.streamlit/config.toml`
- [x] Feature 5: Chat with tools - `chat.py`, sidebar of `app.py`
- [x] Feature 6: Meeting-aware timing - `timing.py`, `calendar.json`, sidebar demo-meeting buttons

All six planned features are built. Next: demo rehearsal, slides, limitations; optional extras.
- [x] Extra: desktop assistant - `desktop.py`, `desktop_ui/` (pywebview: round always-on-top bot button
  toggles a chat window; Approve/Reject cards). `agent.py`: only one process monitors (localhost port lock).
  Claude backend `api_key` (ANTHROPIC_API_KEY in gitignored `.env`) is tried first.

## Architecture (what exists)
- `config.py` - all settings and thresholds, env-overridable.
- `db.py` - SQLite (WAL). Tables: metrics, feedback, issues, actions, verifications.
  Helpers: insert_metrics, latest_metrics, get_history, average, window_values, insert_feedback,
  recent_feedback, create_issue, update_issue, get_issue, active_issue, list_issues.
  Issue statuses: open, deferred, approved, rejected, improved, unresolved, inconclusive, cleared.
- `collector.py` - psutil snapshot: cpu_usage, memory_usage (detail.top_processes), disk_free,
  network_latency (TCP connect), packet_loss, app_response_time (SIMULATED Teams, rises with RAM), uptime.
- `monitor.py` - background thread, `get_monitor()`, listeners run after each snapshot.
- `rules.py` - memory_pressure (warning/critical), slow_app (with correlation + ruled_out),
  network_trouble, low_disk, reported_issue; auto-clear; `check_my_experience(feedback_text)`.
  Evidence dict: summary, observations, top_process, likely_factors, ruled_out, feedback.
- `run_agent.py` - terminal runner (monitor + rules).

## Feature 6 (built) notes
- `timing.apply` is a monitor listener between `rules.on_readings` and `actions.auto_propose`.
- Timing note lives in `issues.ai_summary_json['timing']` (evidence is overwritten by rule refreshes).
- Holds/releases logged as `defer_prompt` / `release_prompt` actions.
- Testing tip: don't `pkill -f leaky.py` inside a shell command that itself contains that text.

## Feature 4 (built) notes
- Each screen is an `@st.fragment(run_every=...)`; the monitor starts once via `@st.cache_resource`.
- Issue picker: plain selectbox with `index=` from `st.session_state['selected_issue']` (a keyed widget reset when labels changed).
- Visual check done with Playwright screenshots; design: Atkinson Hyperlegible, slate/teal/amber/red/green.

## Feature 3 (built) notes
- Path B flags verified on Claude Code 2.1.x: `--tools ""`, `--system-prompt`, `--json-schema`,
  `--strict-mcp-config`, `--no-session-persistence`. Success JSON may carry `structured_output`; else parse `result`.
- `actions.auto_propose` is a monitor listener; `actions.approve(..., wait_for_verdict=False)` verifies in a thread.

## Feature 3 spec (original): Act and verify (+ AI)
Files: `actions.py`, `verify.py`, `ai.py`.
- `actions.py`
  - `SAFE_TO_KILL` allow-list (at least `leaky.py`; never system processes).
  - Actions: `end_process` (real, only allow-listed names), `clear_temp` (user temp dir only, stretch),
    `simulated_restart_app` (logged as simulated).
  - `dry_run(issue_id, action, target)` -> preview dict (what will happen, memory used, unsaved-work warning).
  - `approve(issue_id, approver)` / `reject(issue_id, approver)`; approve executes, logs to `actions`
    with result and rollback note, records "before" averages, and schedules verification.
  - Reject any action not in the allow-list, including ones Claude suggests.
- `verify.py`
  - Before = 30 s average before the action; wait ~30 s; After = 30 s average.
  - improved: RAM < 85% and >= 15 points lower (and app response < 3 s if measured);
    unresolved: no meaningful change (reopen issue); inconclusive: missing data / confounded.
  - Store in `verifications`; update issue status.
- `ai.py` - one interface, auto-selects a backend:
  1. Path A (Workload Identity Federation via Microsoft Entra ID) if `ANTHROPIC_FEDERATION_RULE_ID`
     etc. are set: `anthropic.Anthropic(credentials=WorkloadIdentityCredentials(...))` with
     `azure.identity.DefaultAzureCredential` token provider, scope `api://<APP_ID>/.default`.
  2. Path B (Claude Code signed in with OAuth) if the `claude` CLI is available:
     `claude -p <prompt> --output-format json --append-system-prompt <system> --model sonnet`,
     with Claude Code's own tools DISABLED (check `claude --help` for the flags). Demo/local use only.
  3. Rule-based fallback otherwise (and on any error/timeout ~30-60 s).
  - `recommend(issue)` -> JSON: explanation, contributing_factors, evidence, confidence, alternatives,
    recommended_action (allow-list name or "none"), action_target. Validate against the allow-list.
  - `summarise_outcome(issue, verification)` -> plain-language result grounded in the numbers.
  - Store the recommendation in `issues.ai_summary_json`.
- Test: leak -> issue -> recommendation -> dry run -> approve -> leaky.py ended -> verdict improved.

## Later features (short)
- Feature 4 Streamlit `app.py`: Overview (live numbers, score with components, meeting status, issues,
  feedback box + "Check my digital experience"), AI Investigation, Recommended Action (Preview,
  Approve/Reject), Verified Outcome + audit log, sidebar chat. Start the monitor once with
  `@st.cache_resource`.
- Feature 5 chat tools: get_status, top_processes, get_history, list_issues, get_audit_log,
  get_calendar_status, propose_fix (dry run only). Path B: pass tool results as a context bundle.
- Feature 6: `calendar.json` busy blocks; warning issues during a busy block -> status `deferred`,
  prompt when the block ends; critical -> ask now.

## Run
```
pip install -r requirements.txt
python run_agent.py      # terminal 1
python leaky.py          # terminal 2
```
