"""DEX Pulse dashboard.

    streamlit run app.py

Starts the background monitor (readings + rules + AI proposals) unless the desktop
app (desktop.py) already runs it, then shows five screens: Overview, Investigation, Recommended fix, Outcome, and Friction Replay.
"""
import html
from datetime import datetime, timezone

import altair as alt
import pandas as pd
import streamlit as st

import actions
import agent
import ai
import chat
import config
import db
import rules
import score
import timing

st.set_page_config(page_title="DEX Pulse", page_icon="🩺", layout="wide")

INK, TEAL, AMBER, RED, GREEN, MIST = "#1F2A37", "#0F6E6E", "#B26A00", "#B42318", "#2E7D32", "#EEF2F5"
REFRESH = max(2.0, config.SAMPLE_INTERVAL_SEC)

st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:wght@400;700&display=swap');
html, body, [class*="css"], .stMarkdown, .stButton button, input, textarea {{
  font-family: 'Atkinson Hyperlegible', system-ui, -apple-system, 'Segoe UI', sans-serif; }}
.block-container {{ padding-top: 3.2rem; max-width: 1180px; }}
.status {{ font-size: 2rem; font-weight: 700; line-height: 1.2; margin: 0 0 .25rem; color: {INK}; }}
.status.warn {{ color: {AMBER}; }} .status.crit {{ color: {RED}; }} .status.ok {{ color: {GREEN}; }}
.sub {{ font-size: 1.05rem; color: #46566A; margin-bottom: .8rem; max-width: 70ch; }}
.pill {{ display: inline-block; padding: .1rem .55rem; border-radius: 999px; font-size: .85rem;
  font-weight: 700; border: 1px solid currentColor; }}
.pill.improved {{ color: {GREEN}; }} .pill.unresolved {{ color: {RED}; }} .pill.inconclusive {{ color: {AMBER}; }}
.pill.open, .pill.deferred {{ color: {AMBER}; }} .pill.approved {{ color: {TEAL}; }}
.pill.rejected, .pill.cleared {{ color: #6B7785; }}
.quiet {{ color: #5B6B7E; font-size: .92rem; }}
.preview {{ background: {MIST}; border-left: 4px solid {TEAL}; padding: .8rem 1rem; border-radius: 6px; }}
.replay-marker {{ font-size: 1.65rem; line-height: 1; margin-bottom: .15rem; }}
.replay-marker.complete {{ color: {TEAL}; }} .replay-marker.pending {{ color: #9AA7B5; }}

/* ---- assistant: floating bot button + right slide-over panel ---- */
.st-key-chat_fab {{ position: fixed; right: 24px; bottom: 24px; z-index: 999992; width: auto !important; }}
.st-key-chat_fab button {{ min-height: 52px; padding: .65rem 1.25rem; border-radius: 999px; border: none;
  background: {TEAL}; color: #fff; font-weight: 700; box-shadow: 0 8px 24px rgba(15,110,110,.35);
  transition: transform .15s ease-out, box-shadow .15s ease-out, background-color .15s ease-out; }}
.st-key-chat_fab button:hover {{ background: #0B5858; color: #fff; transform: translateY(-2px);
  box-shadow: 0 12px 28px rgba(15,110,110,.40); }}
.st-key-chat_fab button:active {{ transform: translateY(0); }}
.st-key-chat_fab button:focus-visible, .st-key-chat_panel button:focus-visible {{
  outline: 3px solid {INK}; outline-offset: 3px; }}
.st-key-chat_panel {{ position: fixed; top: 0; right: 0; bottom: 0; width: min(420px, 100vw);
  z-index: 999991; background: #fff; border-left: 1px solid #D5DDE5;
  box-shadow: -16px 0 40px rgba(31,42,55,.16); padding: 1rem 1rem .9rem;
  display: flex; flex-direction: column; flex-wrap: nowrap; gap: .6rem;
  animation: dex-slide-in .22s cubic-bezier(.2,.8,.2,1); }}
@keyframes dex-slide-in {{ from {{ transform: translateX(100%); opacity: .6; }} to {{ transform: none; opacity: 1; }} }}
.st-key-chat_panel .chat-title {{ font-size: 1.15rem; font-weight: 700; color: {INK}; margin: 0; }}
.st-key-chat_panel .chat-sub {{ font-size: .85rem; color: #5B6B7E; margin: 0; }}
/* the message list fills the space between header and input and scrolls on its own */
.st-key-chat_panel > div:has(> .st-key-chat_msgs) {{ flex: 1 1 0 !important; min-height: 0 !important; }}
.st-key-chat_msgs {{ height: 100% !important; min-height: 0; overflow-y: auto; padding-right: .25rem;
  display: flex; flex-direction: column-reverse; justify-content: flex-start !important; }}
.st-key-chat_msgs > div {{ flex: 0 0 auto; }}
.st-key-chat_head {{ flex-wrap: nowrap; }}
.st-key-chat_chips button {{ border-radius: 999px; font-size: .88rem; min-height: 40px; }}
[class*="st-key-fixcard_"] {{ background: {MIST}; border-left: 4px solid {TEAL} !important; border-radius: 8px; }}
[class*="st-key-fixcard_"] .fix-title {{ font-weight: 700; color: {INK}; }}
[class*="st-key-fixcard_"] .fix-body {{ font-size: .92rem; color: #33445A; margin: .2rem 0 0; }}
@media (prefers-reduced-motion: reduce) {{
  .st-key-chat_panel {{ animation: none; }}
  .st-key-chat_fab button {{ transition: none; }} }}
</style>
""", unsafe_allow_html=True)


# ---------------- monitor (started once per device, see agent.py) ----------------

@st.cache_resource
def start_agent():
    return agent.start(role="dashboard")  # (monitor, owner): another window may already be monitoring


monitor, owns_monitor = start_agent()

SOURCE_LABEL = {"claude_cli": "Claude (via Claude Code)", "wif": "Claude API",
                "api_key": "Claude API",
                "rules": "Rule-based fallback"}
HEADLINE = {
    "memory_pressure": "Your laptop is running short on memory",
    "slow_app": f"{config.SIM_APP_NAME} is responding slowly",
    "network_trouble": "Your network connection is unstable",
    "low_disk": "Your disk is nearly full",
    "high_cpu": "Your processor has been very busy",
    "long_uptime": "Your laptop hasn't been restarted in a while",
    "reported_issue": "You reported a problem; your device signals look normal",
}
# a likely factor (memory) leads the headline over its symptom (slow app)
PRIORITY = {"memory_pressure": 0, "high_cpu": 1, "low_disk": 2, "network_trouble": 3, "slow_app": 4,
            "reported_issue": 5, "long_uptime": 6}
ACTION_LABEL = actions.ACTION_LABEL


def local_time(iso: str | None) -> str:
    if not iso:
        return "-"
    return (datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            .astimezone().strftime("%H:%M:%S"))


def pill(text: str) -> str:
    return f'<span class="pill {text}">{text}</span>'


def rec_of(issue: dict | None) -> dict | None:
    return ((issue or {}).get("ai_summary") or {}).get("recommendation")


def history_df(signal: str, minutes: float = 5) -> pd.DataFrame:
    rows = db.get_history(signal, minutes)
    if not rows:
        return pd.DataFrame(columns=["time", "value"])
    df = pd.DataFrame(rows)[["ts", "value"]].dropna()
    df["time"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(None)
    return df


def sparkline(signal: str, threshold: float | None, color: str, invert: bool = False):
    df = history_df(signal)
    if df.empty:
        st.caption("Waiting for readings…")
        return
    line = alt.Chart(df).mark_line(color=color, strokeWidth=2).encode(
        x=alt.X("time:T", axis=None), y=alt.Y("value:Q", axis=None, scale=alt.Scale(zero=False)))
    layers = [line]
    if threshold is not None:
        layers.append(alt.Chart(pd.DataFrame({"y": [threshold]})).mark_rule(
            color=RED if not invert else AMBER, strokeDash=[4, 3], opacity=.6).encode(y="y:Q"))
    st.altair_chart(alt.layer(*layers).properties(height=56), width="stretch")


def selected_issue() -> dict | None:
    iid = st.session_state.get("selected_issue")
    return db.get_issue(iid) if iid else None


# ---------------- header: status sentence + vitals strip ----------------

@st.fragment(run_every=REFRESH)
def header():
    active = db.list_issues(since_minutes=240, statuses=db.ACTIVE_STATUSES)
    verifying = [i for i in active if i["status"] == "approved"]
    waiting = [i for i in active if i["status"] in ("open", "deferred")]
    if verifying:
        cls, title = "", "Checking whether the fix worked…"
        sub = f"Measuring for {int(config.VERIFY_WAIT_SEC)} seconds after the fix before giving a verdict."
    elif waiting:
        top = sorted(waiting, key=lambda i: (i["severity"] != "critical", PRIORITY.get(i["type"], 9), -i["id"]))[0]
        cls = "crit" if top["severity"] == "critical" else "warn"
        title = HEADLINE.get(top["type"], top["evidence"]["summary"])
        rec = rec_of(top)
        sub = rec["employee_message"] if rec else top["evidence"]["summary"]
        tnote = (top.get("ai_summary") or {}).get("timing") or {}
        if top["status"] == "deferred":
            sub = (f"You're in a meeting until {tnote.get('until', 'it ends')}, so I'll ask you after it. "
                   + sub)
    else:
        cls, title = "ok", "Your laptop is running smoothly"
        sub = "DEX Pulse checks memory, CPU, disk, network and app response every few seconds."
    st.markdown(f'<div class="status {cls}">{title}</div><div class="sub">{sub}</div>',
                unsafe_allow_html=True)

    latest = db.latest_metrics()
    val = lambda k: (latest.get(k) or {}).get("value")
    vitals = [
        ("Memory", "memory_usage", "%", config.RAM_WARN_PCT, TEAL, False),
        ("CPU", "cpu_usage", "%", None, "#5B6B7E", False),
        ("Network latency", "network_latency", " ms", config.LATENCY_WARN_MS, "#5B6B7E", False),
        ("Free disk", "disk_free", "%", config.DISK_WARN_FREE_PCT, "#5B6B7E", True),
    ]
    if config.SIMULATE_APP:  # demo mode only: the simulated collaboration-app signal
        vitals.insert(1, (f"{config.SIM_APP_NAME} response*", "app_response_time", " s",
                          config.APP_SLOW_SEC, TEAL, False))
    cols = st.columns(len(vitals))
    for col, (label, sig, unit, thr, color, invert) in zip(cols, vitals):
        with col:
            v = val(sig)
            # "-" before the first reading; "Not measured" when a reading came back empty
            shown = "-" if sig not in latest else "Not measured" if v is None else f"{v:g}{unit}"
            st.metric(label, shown)
            sparkline(sig, thr, color, invert)
    st.caption((f"*{config.SIM_APP_NAME} response is simulated from memory pressure (demo mode). "
                if config.SIMULATE_APP else "") + "Dashed lines are thresholds.")

    # issue picker shared by the screens below
    issues = db.list_issues(since_minutes=240)
    if issues:
        ids = [i["id"] for i in issues]
        current = st.session_state.get("selected_issue")
        if current not in ids:
            active_now = sorted([i for i in issues if i["status"] in db.ACTIVE_STATUSES],
                                key=lambda i: (i["severity"] != "critical", PRIORITY.get(i["type"], 9), -i["id"]))
            preferred = [i["id"] for i in active_now] or ids
            st.session_state["selected_issue"] = preferred[0]
        by_id = {i["id"]: i for i in issues}
        picked = st.selectbox(
            "Issue",
            ids,
            index=ids.index(st.session_state["selected_issue"]),
            format_func=lambda i: f"#{i}  {HEADLINE.get(by_id[i]['type'], by_id[i]['type'])}  ({by_id[i]['status']}, "
                                  f"{local_time(by_id[i]['ts'])})",
        )
        st.session_state["selected_issue"] = picked
    else:
        st.session_state["selected_issue"] = None


# ---------------- screen 1: overview ----------------

@st.fragment(run_every=REFRESH)
def overview():
    left, right = st.columns([3, 2], gap="large")
    with left:
        st.subheader("Open issues")
        active = db.list_issues(since_minutes=240, statuses=db.ACTIVE_STATUSES)
        if not active:
            st.write("No open issues. If something feels slow, tell DEX Pulse below.")
        for i in active:
            rec = rec_of(i)
            fix = (ACTION_LABEL[rec["recommended_action"]].format(target=rec.get("action_target"))
                   if rec else "Preparing a recommendation…")
            if i["status"] == "deferred":
                fix += f" (held until your meeting ends at {((i.get('ai_summary') or {}).get('timing') or {}).get('until', '-')})"
            st.markdown(f"**#{i['id']} {HEADLINE.get(i['type'], i['type'])}** {pill(i['status'])}  \n"
                        f"<span class='quiet'>{i['evidence']['summary']}. Suggested: {fix}.</span>",
                        unsafe_allow_html=True)

        st.subheader("Check my digital experience")
        with st.form("check", clear_on_submit=True, border=False):
            text = st.text_input("What feels wrong? (optional)", placeholder="e.g. Teams is running slowly")
            if st.form_submit_button("Check now", type="primary"):
                result = rules.check_my_experience(text.strip() or None)
                n = len(result["active_issues"])
                st.success(f"Checked. {n} open issue{'s' if n != 1 else ''}." if n
                           else "Checked. Everything looks normal right now.")

    with right:
        s = score.experience_score()
        st.subheader("Experience score")
        st.markdown(f"<div class='status'>{s['overall']}<span class='quiet'> / 100</span></div>",
                    unsafe_allow_html=True)
        for part, value in s["components"].items():
            why = ", ".join(s["reasons"][part]) or "no open issues"
            st.progress(value / 100, text=f"{part}: {value}  ·  {why}")
        st.caption("Each part starts at 100: an open warning costs 40 points, critical 70, a report 15. "
                   "Overall = Device 35% + Apps 30% + Network 20% + Your feedback 15%. "
                   "Prototype weights, not an industry standard.")


# ---------------- screen 2: investigation ----------------

@st.fragment(run_every=REFRESH)
def investigation():
    issue = selected_issue()
    if not issue:
        st.write("No issue selected yet. Issues appear here as soon as DEX Pulse detects one.")
        return
    ev = issue["evidence"]
    st.markdown(f"### #{issue['id']} {HEADLINE.get(issue['type'], issue['type'])} {pill(issue['status'])}",
                unsafe_allow_html=True)
    st.caption(f"Detected {local_time(issue['ts'])} · severity {issue['severity']}")
    a, b = st.columns(2, gap="large")
    with a:
        st.markdown("**What we measured**")
        obs = ev.get("observations") or {}
        labels = {"ram_pct": ("Memory", "%"), "app_response_sec": (f"{config.SIM_APP_NAME} response (sim.)", " s"),
                  "cpu_pct": ("CPU", "%"), "latency_ms": ("Network latency", " ms"),
                  "packet_loss_pct": ("Packet loss", "%"), "disk_free_pct": ("Free disk", "%")}
        rows = [{"Signal": l, f"Average over {int(obs.get('window_sec', 30))} s": f"{obs[k]:g}{u}"}
                for k, (l, u) in labels.items() if obs.get(k) is not None]
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        growing = ev.get("growing_process")
        if growing:
            st.markdown(f"Growing process: **{growing['name']}** (+{growing['grew_mb']} MB in "
                        f"{growing['over_sec']} s, now {growing['rss_mb']:.0f} MB)")
        top = ev.get("top_process")
        if top and (not growing or top["pid"] != growing["pid"]):
            st.markdown(f"Heaviest process: **{top['name']}** ({top['rss_mb']:.0f} MB)")
        cpu = ev.get("top_cpu_process")
        if cpu:
            st.markdown(f"Busiest process: **{cpu['name']}** ({cpu['cpu_pct']:g}% of total CPU)")
        st.markdown("**What probably contributes**")
        st.write("\n".join(f"- {f}" for f in ev.get("likely_factors") or ["Nothing specific identified"]))
        st.markdown("**What we ruled out**")
        st.write("\n".join(f"- {r}" for r in ev.get("ruled_out") or ["Nothing ruled out yet"]))
        if ev.get("feedback"):
            st.markdown("**What you told us**")
            st.write("\n".join(f"- “{f}”" for f in ev["feedback"]))
    with b:
        rec = rec_of(issue)
        st.markdown("**Explanation**")
        if not rec:
            st.info("Preparing an explanation…")
            return
        st.caption(f"Source: {SOURCE_LABEL.get(rec['source'], rec['source'])} · confidence {rec['confidence']}"
                   f" · prepared {local_time(rec.get('created_ts'))}")
        st.write(rec["explanation"])
        if rec.get("contributing_factors"):
            st.markdown("Likely contributing factors")
            st.write("\n".join(f"- {f}" for f in rec["contributing_factors"]))
        if rec.get("alternatives"):
            st.markdown("Other possible explanations")
            st.write("\n".join(f"- {f}" for f in rec["alternatives"]))
        if rec.get("ai_error"):
            st.caption(f"Claude was unavailable, so rules were used: {rec['ai_error'][:140]}")
        st.caption("DEX Pulse reports likely contributing factors, not proven causes.")


# ---------------- screen 3: recommended fix ----------------

@st.fragment(run_every=REFRESH)
def recommended_fix():
    issue = selected_issue()
    if not issue:
        st.write("No issue selected yet.")
        return
    rec = rec_of(issue)
    if not rec:
        st.info("Preparing a recommendation…")
        return
    d = rec["dry_run"]
    label = ACTION_LABEL[rec["recommended_action"]].format(target=rec.get("action_target"))
    st.markdown(f"### {label}")
    st.write(rec["employee_message"])
    if rec.get("validation_note"):
        st.warning(f"The suggested fix was replaced by a safe option: {rec['validation_note']}.")
    st.markdown(f"<div class='preview'><b>Preview:</b> {d['will']}"
                + "".join(f"<br>⚠ {w}" for w in d.get("warnings", []))
                + f"<br><span class='quiet'>Undo: {d.get('rollback', '-')}</span></div>",
                unsafe_allow_html=True)
    st.write("")

    status = issue["status"]
    tnote = (issue.get("ai_summary") or {}).get("timing") or {}
    if status == "deferred":
        st.info(f"Held until your meeting ends at {tnote.get('until', '-')}, so you aren't interrupted. "
                "The prompt comes back automatically, or you can fix it now anyway.")
    elif tnote.get("decision") == "released":
        st.caption("This was held during a meeting and released when it ended.")
    if status in ("open", "deferred"):
        approver = st.radio("Approving as", ["Employee", "IT administrator"], horizontal=True,
                            key=f"approver_{issue['id']}")
        c1, c2, c3, _ = st.columns([1.3, 0.7, 1.4, 2])
        if d.get("allowed") and rec["recommended_action"] != "none":
            label = "Fix now anyway" if status == "deferred" else "Approve and run fix"
            if c1.button(label, type="primary", key=f"approve_{issue['id']}"):
                res = actions.approve(issue["id"], approver=approver.lower())
                if res["executed"]:
                    st.success(f"Fix approved and run: {res['result']}. "
                               f"Checking the result in {int(config.VERIFY_WAIT_SEC)} s.")
                else:
                    st.error(f"Fix not run: {res['reason']}")
        if c2.button("Reject" if rec["recommended_action"] != "none" else "Dismiss",
                     key=f"reject_{issue['id']}"):
            actions.reject(issue["id"], approver=approver.lower())
            st.info("Rejected. Nothing was changed on your device.")
        if c3.button("Refresh recommendation", key=f"repropose_{issue['id']}"):
            with st.spinner("Asking for a new recommendation…"):
                actions.propose(issue["id"])
            st.rerun(scope="fragment")
    elif status == "approved":
        st.info("Fix approved and run. Checking the result…")
    else:
        st.markdown(f"This issue is {pill(status)}. See the Outcome tab for details.", unsafe_allow_html=True)


# ---------------- screen 4: outcome ----------------

@st.fragment(run_every=REFRESH)
def outcome():
    issue = selected_issue()
    if not issue:
        st.write("No issue selected yet.")
        return
    vers = db.list_verifications(issue_id=issue["id"])
    if issue["status"] == "approved" and not vers:
        st.info(f"Measuring the result. The verdict appears about {int(config.VERIFY_WAIT_SEC)} s after the fix.")
    elif not vers:
        st.write("No fix has been run for this issue yet.")
    if vers:
        v = vers[0]
        st.markdown(f"### Verdict: {pill(v['verdict'])}", unsafe_allow_html=True)
        st.write(v["after"].get("reason", ""))
        out = (issue.get("ai_summary") or {}).get("outcome")
        if out:
            st.markdown(f"> {out['text']}")
            st.caption(f"Summary by {SOURCE_LABEL.get(out['source'], out['source'])}. "
                       "The verdict itself is calculated from the measurements, not by AI.")
        rows = []
        for key, label, unit in [("ram_pct", "Memory", "%"),
                                 ("app_response_sec", f"{config.SIM_APP_NAME} response (sim.)", " s"),
                                 ("cpu_pct", "CPU", "%"), ("disk_free_pct", "Free disk", "%")]:
            b, a = v["before"].get(key), v["after"].get(key)
            if b is not None and a is not None:
                rows.append({"Signal": label, "Before": f"{b:g}{unit}", "After": f"{a:g}{unit}",
                             "Change": f"{a - b:+.2f}{unit}"})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    # memory around the fix
    acts = [a for a in db.list_actions(issue_id=issue["id"]) if a["result"].startswith("executed")]
    df = history_df("memory_usage", minutes=10)
    if not df.empty:
        chart = alt.Chart(df).mark_line(color=TEAL, strokeWidth=2).encode(
            x=alt.X("time:T", title=None), y=alt.Y("value:Q", title="Memory %", scale=alt.Scale(domain=[0, 100])))
        layers = [chart, alt.Chart(pd.DataFrame({"y": [config.RAM_WARN_PCT]})).mark_rule(
            color=RED, strokeDash=[4, 3]).encode(y="y:Q")]
        if acts:
            t = pd.to_datetime(acts[0]["ts"], utc=True).tz_convert(None)
            layers.append(alt.Chart(pd.DataFrame({"t": [t]})).mark_rule(color=INK, strokeWidth=2).encode(x="t:T"))
        st.altair_chart(alt.layer(*layers).properties(height=220), width="stretch")
        st.caption("Memory over the last 10 minutes. Dashed red: warning threshold. Solid line: when the fix ran.")

    st.markdown("**Audit log**")
    log = db.list_actions(since_minutes=240)
    if log:
        st.dataframe(pd.DataFrame([{
            "Time": local_time(a["ts"]), "Issue": f"#{a['issue_id']}", "Action": a["action"],
            "Target": a["target"] or "", "By": a["approved_by"] or "system", "Result": a["result"],
            "Undo": a["rollback"] or "",
        } for a in log]), hide_index=True, width="stretch")
    else:
        st.caption("Every proposed, approved and rejected action is recorded here.")


# ---------------- screen 5: friction replay ----------------

@st.fragment(run_every=REFRESH)
def friction_replay():
    issue = selected_issue()
    if not issue:
        st.write("No issue selected yet.")
        return

    evidence = issue["evidence"]
    recommendation = rec_of(issue)
    actions_for_issue = sorted(db.list_actions(issue_id=issue["id"]), key=lambda a: a["ts"])
    executed = [a for a in actions_for_issue if (a.get("result") or "").startswith("executed")]
    verifications = db.list_verifications(issue_id=issue["id"])
    verification = verifications[0] if verifications else None

    st.markdown(f"### #{issue['id']} {HEADLINE.get(issue['type'], issue['type'])} "
                f"{pill(issue['status'])}", unsafe_allow_html=True)
    st.caption("A measured story of this issue. Stages marked pending have not happened yet.")

    events = [{
        "stage": "Observe",
        "time": issue["ts"],
        "title": "Device friction detected",
        "body": evidence.get("summary", "A device signal crossed a configured threshold."),
        "detail": f"Severity: {issue['severity']}. "
                  f"Observed at {local_time(issue['ts'])}.",
    }]
    if recommendation:
        factors = ", ".join(recommendation.get("contributing_factors") or [])
        events.append({
            "stage": "Understand",
            "time": recommendation.get("created_ts") or issue["ts"],
            "title": "Evidence-based explanation prepared",
            "body": recommendation.get("employee_message") or recommendation.get("explanation", ""),
            "detail": (f"Likely contributing factors: {factors}. " if factors else "")
                      + f"Confidence: {recommendation.get('confidence', '-')}.",
        })
    else:
        events.append({
            "stage": "Understand",
            "time": None,
            "title": "Explanation pending",
            "body": "DEX Pulse is still preparing an explanation from the measured data.",
            "detail": "",
        })

    if executed:
        action = executed[-1]
        action_label = ACTION_LABEL.get(action["action"], action["action"])
        events.append({
            "stage": "Act",
            "time": action["ts"],
            "title": action_label.format(target=action.get("target") or ""),
            "body": action.get("result") or "The approved action was executed.",
            "detail": f"Approved by {action.get('approved_by') or 'system'}.",
        })
    else:
        events.append({
            "stage": "Act",
            "time": None,
            "title": "Waiting for human approval",
            "body": "No allow-listed action has been executed for this issue.",
            "detail": "Preview the recommendation before approving any change.",
        })

    if verification:
        verdict = verification["verdict"]
        before_ram = verification["before"].get("ram_pct")
        after_ram = verification["after"].get("ram_pct")
        change = ""
        if before_ram is not None and after_ram is not None:
            change = f" Memory changed from {before_ram:.1f}% to {after_ram:.1f}%."
        events.append({
            "stage": "Verify",
            "time": verification["ts"],
            "title": f"Measured verdict: {verdict}",
            "body": verification["after"].get("reason") or "Before/after signals were recorded.",
            "detail": change.strip(),
        })
    elif executed:
        events.append({
            "stage": "Verify",
            "time": None,
            "title": "Measuring the outcome",
            "body": f"DEX Pulse is waiting about {int(config.VERIFY_WAIT_SEC)} seconds "
                    "before judging the result.",
            "detail": "The verdict will be calculated from measured signals.",
        })
    else:
        events.append({
            "stage": "Verify",
            "time": None,
            "title": "Pending action",
            "body": "Verification starts only after an approved action runs.",
            "detail": "",
        })

    for event in events:
        complete = event["time"] is not None
        marker = "●" if complete else "○"
        marker_class = "complete" if complete else "pending"
        with st.container(border=True):
            left, right = st.columns([1, 5], gap="medium")
            with left:
                st.markdown(f"<div class='replay-marker {marker_class}'>{marker}</div>"
                            f"<div class='quiet'>{event['stage']}</div>",
                            unsafe_allow_html=True)
            with right:
                st.markdown(f"**{event['title']}**")
                st.write(event["body"])
                if event["detail"]:
                    st.caption(event["detail"])
                st.caption(local_time(event["time"]) if event["time"] else "Not yet")


# ---------------- sidebar ----------------

with st.sidebar:
    st.markdown("### DEX Pulse")
    if config.DEMO_MODE:
        st.warning("**Demo mode** (DEX_DEMO=1): simulated signals and demo controls are on.",
                   icon=":material/science:")
    st.caption(f"Device {config.DEVICE_ID}")
    ai_status = ai.status()
    if ai_status["ok"] is False:
        st.warning(f"AI: {ai_status['label']}.", icon=":material/cloud_off:")
    else:
        st.write(f"AI: {ai_status['label']}")
    if owns_monitor:
        st.write(f"Monitor: {'running' if monitor.running else 'stopped'}, every {config.SAMPLE_INTERVAL_SEC:g} s")
        if monitor.last_error:
            st.error(f"Monitor error: {monitor.last_error}")
        elif monitor.last_tick_ts:
            st.caption(f"Last reading: {local_time(monitor.last_tick_ts)}")
    else:
        st.write(f"Monitor: running in the DEX Pulse {agent.owner_role()}")
    if config.DEMO_MODE:
        with st.expander("Demo readiness", expanded=False):
            ai_ready = ai_status["backend"] != "rules" and ai_status["ok"] is not False
            monitor_ok = monitor.running or not owns_monitor
            checks = [
                ("Python dependencies", True, "Installed"),
                ("Monitor", monitor_ok, ("Running" if monitor.running else "Stopped") if owns_monitor
                 else f"Running in the {agent.owner_role()}"),
                ("Database", config.DB_PATH.parent.exists(), str(config.DB_PATH)),
                ("AI backend", ai_ready, ai_status["label"]),
            ]
            for label, ready, detail in checks:
                icon = "✅" if ready else "⚠️"
                st.markdown(f"{icon} **{label}**: {detail}")
            if ai_status["backend"] == "rules":
                st.caption("The app still works with deterministic rule-based explanations. "
                           "Add ANTHROPIC_API_KEY to .env and restart Streamlit for Claude.")
            elif not ai_ready:
                st.caption("The last Claude call failed, so the app is using rule-based explanations. "
                           "Check the key and its workspace limits in the Anthropic Console.")
            st.markdown("**Guided demo**")
            st.caption("1. Keep this dashboard running. 2. In a second terminal, start the leak. "
                       "3. Wait for an issue, preview the fix, then approve it.")
            st.code(
                "cd \"C:\\Personal Projects\\dex-pulse\"\n"
                ".venv\\Scripts\\Activate.ps1\n"
                "python leaky.py --target 91 --rate 200",
                language="powershell",
            )
            st.caption("Stop the demo with Ctrl+C, or approve the allow-listed fix from the app.")
    st.caption("Collected: performance counters and process names only. "
               "No keystrokes, screenshots, messages, files or browsing data.")
    cal = timing.calendar_status()
    if not cal["configured"]:
        st.write("Calendar: not connected (fixes are offered straight away)")
    elif cal["busy_now"]:
        st.write(f"Calendar: in a meeting until {cal['busy_until']}")
        if config.DEMO_MODE and st.button("End meeting now"):
            timing.end_meeting_now()
            st.rerun()
    else:
        st.write("Calendar: free" + (f" (next busy {cal['next_busy_start']})" if cal["next_busy_start"] else ""))
    if config.DEMO_MODE and not cal["busy_now"]:
        if st.button(f"Start {config.DEMO_MEETING_MIN:g}-minute demo meeting"):
            timing.start_demo_meeting()
            st.rerun()
    if config.DEMO_MODE and st.button("Clear demo data"):
        db.reset_db()
        st.session_state["selected_issue"] = None
        st.session_state["chat"] = []
        st.rerun()



# ---------------- assistant: bot button, slide-over chat, fix cards ----------------

QUICK_PROMPTS = [
    ("Why is my laptop slow?", ":material/speed:"),
    ("Check my laptop now", ":material/monitor_heart:"),
    ("Fix it for me", ":material/build:"),
    ("What did you fix today?", ":material/history:"),
]
BOT_AVATAR, USER_AVATAR = ":material/smart_toy:", ":material/person:"
CHAT_APPROVER = "employee (via chat)"


fixes_waiting = actions.fixes_waiting


def say(text: str, **extra) -> None:
    st.session_state.setdefault("chat", []).append({"role": "assistant", "content": text, **extra})


@st.fragment(run_every=REFRESH)
def chat_fab():
    if st.session_state.get("chat_open"):
        return
    n = len(fixes_waiting())
    label = "Ask DEX Pulse" if not n else f"Ask DEX Pulse · {n} fix{'es' if n > 1 else ''} waiting"
    if st.button(label, icon=BOT_AVATAR, key="chat_fab",
                 help="Open the DEX Pulse assistant. It explains what's wrong and prepares fixes for you."):
        st.session_state["chat_open"] = True
        st.rerun(scope="app")


@st.fragment(run_every=REFRESH)
def fix_card(issue_id: int, idx: str):
    """Preview of a prepared fix with Approve / Reject. Only a click here (a person) runs it."""
    issue = db.get_issue(issue_id)
    rec = rec_of(issue)
    if not issue or not rec:
        st.caption("This fix is no longer available.")
        return
    d, action = rec["dry_run"], rec["recommended_action"]
    status = issue["status"]
    with st.container(border=True, key=f"fixcard_{idx}"):
        title = ACTION_LABEL[action].format(target=rec.get("action_target"))
        st.markdown(f"<div class='fix-title'>{title} &nbsp;{pill(status)}</div>"
                    f"<p class='fix-body'>{d['will']}</p>"
                    + "".join(f"<p class='fix-body'>⚠ {w}</p>" for w in d.get("warnings", []))
                    + f"<p class='fix-body quiet'>Undo: {d.get('rollback', '-')}</p>",
                    unsafe_allow_html=True)
        if status in ("open", "deferred") and action != "none" and d.get("allowed"):
            c1, c2 = st.columns(2)
            go = "Fix now" if status == "deferred" else "Approve"
            if c1.button(go, type="primary", icon=":material/check:", key=f"chat_ok_{idx}", width="stretch"):
                res = actions.approve(issue_id, approver=CHAT_APPROVER)
                if res["executed"]:
                    say(f"Done: {res['result']}. I'm measuring for {int(config.VERIFY_WAIT_SEC)} s "
                        "to check whether it actually helped.", source="system", proposals=[issue_id])
                else:
                    say(f"I didn't run it: {res['reason']}", source="system")
                st.rerun(scope="app")
            if c2.button("Reject", icon=":material/close:", key=f"chat_no_{idx}", width="stretch"):
                actions.reject(issue_id, approver=CHAT_APPROVER, reason="rejected in chat")
                say("OK, I won't change anything. It's logged as rejected.", source="system")
                st.rerun(scope="app")
        elif status in ("open", "deferred"):
            st.caption("No safe automatic fix for this one; follow the advice above.")
        elif status == "approved":
            st.caption(f"Fix ran. Measuring the result (about {int(config.VERIFY_WAIT_SEC)} s)…")
        else:
            outcome = ((issue.get("ai_summary") or {}).get("outcome") or {}).get("text")
            if outcome:
                st.caption(outcome)


def chat_panel():
    msgs = st.session_state.setdefault("chat", [])
    with st.container(key="chat_panel"):
        # horizontal container (not st.columns) so the header stays one row on phones
        with st.container(key="chat_head", horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown("<p class='chat-title'>DEX Pulse assistant</p>"
                        f"<p class='chat-sub'>{html.escape(ai.status()['label'])} · "
                        "measured data only</p>", unsafe_allow_html=True, width="stretch")
            if st.button("Clear", type="tertiary", icon=":material/delete_sweep:", key="chat_clear",
                         help="Start a new conversation", disabled=not msgs):
                st.session_state["chat"] = []
                st.rerun()
            if st.button("Close", type="tertiary", icon=":material/close:", key="chat_close",
                         help="Close the assistant"):
                st.session_state["chat_open"] = False
                st.rerun()

        # chat_msgs scrolls (column-reverse keeps it pinned to the newest message);
        # everything goes into the single inner block so the visual order stays top-to-bottom
        with st.container(key="chat_msgs"):
            box = st.container(key="chat_inner")
        with box:
            if not msgs:
                with st.chat_message("assistant", avatar=BOT_AVATAR):
                    n = len(fixes_waiting())
                    st.markdown("Hi! I watch your laptop's performance and can explain slowdowns. "
                                "I can prepare a fix, but nothing runs until you press **Approve**."
                                + (f"\n\n**{n} fix{'es are' if n > 1 else ' is'} waiting for you.** "
                                   "Say *fix it* to see it." if n else ""))
            for idx, m in enumerate(msgs):
                avatar = BOT_AVATAR if m["role"] == "assistant" else USER_AVATAR
                with st.chat_message(m["role"], avatar=avatar):
                    st.markdown(m["content"])
                    if m.get("source") and m["source"] != "system":
                        st.caption(SOURCE_LABEL.get(m["source"], m["source"]))
                    if m["role"] == "assistant":
                        for iid in m.get("proposals") or []:
                            fix_card(iid, f"{idx}_{iid}")

        prompt = None
        if not msgs:
            with st.container(key="chat_chips", horizontal=True, gap="small"):
                for text, icon in QUICK_PROMPTS:
                    if st.button(text, icon=icon, key=f"chip_{text}"):
                        prompt = text
        prompt = st.chat_input('Ask about your laptop, or say "fix it"', key="chat_input") or prompt
        if prompt:
            history = list(msgs)
            msgs.append({"role": "user", "content": prompt})
            with box:
                with st.chat_message("user", avatar=USER_AVATAR):
                    st.markdown(prompt)
                with st.chat_message("assistant", avatar=BOT_AVATAR):
                    with st.spinner("Checking your device data…"):
                        reply = chat.answer(prompt, history)
                        # save before any further st call: a new message sent meanwhile
                        # interrupts this run at the next st call, and the reply must survive that
                        msgs.append({"role": "assistant", "content": reply["text"], "source": reply["source"],
                                     "proposals": reply.get("proposals") or []})
            st.rerun()


# ---------------- layout ----------------

header()
tab1, tab2, tab3, tab4, tab5 = st.tabs(
    ["Overview", "Investigation", "Recommended fix", "Outcome", "Friction Replay"])
with tab1:
    overview()
with tab2:
    investigation()
with tab3:
    recommended_fix()
with tab4:
    outcome()
with tab5:
    friction_replay()

if st.session_state.get("chat_open"):
    chat_panel()
chat_fab()
