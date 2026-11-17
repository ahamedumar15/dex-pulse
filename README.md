# DEX Pulse

Background IT agent that spots digital friction, explains it, fixes it with approval, and proves the result.

## Status
- [x] Feature 1: Observe (database, collector, background monitor, demo leak)
- [x] Feature 2: Detect (rules engine, correlation, auto-clear, employee reports)
- [x] Feature 3: Act and verify (AI recommendation, dry run, approve/reject, audit log, before/after verdict)
- [x] Feature 4: Dashboard (Streamlit: Overview, Investigation, Recommended fix, Outcome)
- [x] Feature 5: Chat (sidebar "Ask DEX Pulse", answers only from logged data, prepares but never runs fixes)
- [x] Feature 6: Meeting-aware timing (warning prompts held during busy blocks, released after; critical interrupts)
- [x] Desktop assistant: floating bot button on the screen, chat window with Approve/Reject cards

## Desktop assistant (no browser needed)
```bash
python desktop.py
```
A round bot button appears in the bottom-right corner of the screen, always on top of other
windows. Click it to open or close the chat window (the dashboard is not opened). Drag it to move it;
right-click it to quit. An amber badge shows how many fixes are waiting for approval.
The chat works like the dashboard chat: "fix it" shows a card with the preview and **Approve** /
**Reject**; only that click runs the fix (logged as `employee (via desktop chat)`).

Only one process monitors at a time: whichever of `desktop.py`, `streamlit run app.py` or
`run_agent.py` starts first takes the readings (it holds localhost port 47821), and the others
just use the same database. So you can run the desktop assistant and the dashboard together.

## Setup
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Before starting the desktop agent or dashboard, run the production preflight:
```bash
python preflight.py
```
It validates the local database location, thresholds, AI backend setting, safe process
allow-list, and verification timing. Startup stops with the failed checks if any are invalid.

### Build the Windows desktop release
Install the development/build dependencies, then run the checked packaging script from
PowerShell:
```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\build_windows.ps1
```
The packaged desktop assistant is written to `dist\DEXPulse\DEXPulse.exe`.

### Run production checks
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Try Feature 1
Terminal 1 - start the monitor (prints a reading every 5 s):
```bash
python monitor.py
```
Terminal 2 - start the demo leak and watch RAM and simulated Teams response rise:
```bash
python leaky.py            # grows ~100 MB/s until system RAM hits 93%, Ctrl+C to stop
```

Settings (interval, latency host, simulated app model) are in `config.py`.
Readings are stored in `dex_pulse.db` (SQLite).

## Try Feature 2
```bash
python run_agent.py        # monitor + rules; issues are announced as they open and clear
python leaky.py            # in a second terminal
```
You should see a `memory_pressure` issue (critical above 97% RAM) and a `slow_app` issue whose
evidence names memory as the likely factor and rules out the network. Stop `leaky.py` and both
clear on their own. Thresholds are in `config.py` and can be overridden with environment variables,
e.g. `DEX_RAM_WARN=70` if your laptop has lots of free RAM.

## Run the dashboard
```bash
streamlit run app.py       # opens http://localhost:8501 (monitors too, unless desktop.py already does)
python leaky.py            # second terminal: create memory pressure for the demo
```
It can run alongside `desktop.py` (they share one monitor and one database).
Overview shows live vitals and the experience score; Investigation shows evidence, what was ruled
out and the AI explanation; Recommended fix shows the preview with Approve/Reject; Outcome shows
the measured verdict, a memory chart marking when the fix ran, and the audit log.

### Meeting-aware timing
Click **Start 2-minute demo meeting** in the sidebar, then run `leaky.py`. Warning-level issues are
held ("You're in a meeting until 11:32, so I'll ask you after it") and come back automatically when the
meeting ends; critical issues and issues you report yourself are raised immediately. You can still
choose **Fix now anyway**. Holds and releases appear in the audit log, and the chat can answer
"Why did you wait?". `calendar.json` stores busy/free blocks only (no titles or attendees).

### Chat
Click **Ask DEX Pulse** (bottom right; it shows "1 fix waiting" when a fix is ready) to slide the
assistant in from the right. Ask "Why is my laptop slow?", "What's using my memory?", "What did you
fix today?", or "Fix it". "Fix it" prepares the fix and shows a card with the preview, warnings and
undo note plus **Approve** / **Reject** buttons. Only that click runs the fix (logged as
`employee (via chat)`), and the card then shows the measured verdict. Describing a problem
("Teams keeps freezing") logs it as feedback and re-checks the device.
- api_key / Path A: Claude calls the tools itself (status, processes, history, issues, audit log,
  calendar, check_my_experience, propose_fix = dry run only).
- Path B: the backend runs those tools and passes the results to Claude (its own tools stay disabled).
- Without Claude: keyword answers built from the same data.

## Try Feature 3 from the terminal
Terminal 1: `python run_agent.py`   Terminal 2: `python leaky.py`
When the memory issue appears, in terminal 3:
```bash
python act.py list         # issues and the recommended action
python act.py show 1       # evidence, AI explanation, dry run, rollback note
python act.py approve 1    # ends leaky.py, waits ~30 s, prints the verdict and summary
python act.py log          # audit log
```

### AI backend
Picked automatically and shown when `run_agent.py` starts:
- **api_key** if `ANTHROPIC_API_KEY` is set. Put it in a `.env` file in the project folder
  (copy `.env.example`; `.env` is gitignored and loaded by `config.py`). Uses `DEX_CLAUDE_MODEL`
  (default `claude-sonnet-5-5`) and `DEX_CLAUDE_EFFORT` (default `low`). The chat uses real tool
  calling with read-only tools only.
- **claude_cli (Path B)** if the `claude` command is installed: run `claude` once and sign in.
  Calls use `claude -p` with all of Claude Code's tools disabled (`--tools ""`), so Claude can
  only explain and recommend; it cannot touch the device. Local/demo use only.
- **wif (Path A)** if the federation IDs in `.env.example` are set (needs `anthropic`, `azure-identity`).
- **rules** otherwise, and automatically whenever Claude fails or times out.
Every recommendation is validated: actions off the allow-list and processes not in
`SAFE_TO_KILL` (config.py, default `leaky.py`) become "none".

## Privacy
Only performance counters and process names are collected. No keystrokes, screenshots,
window titles, file contents or browsing data. The device id is a pseudonymous hash.
