"""Terminal control for Feature 3 (the dashboard replaces this in Feature 4).

    python act.py list               open issues with their recommended action
    python act.py show 3             evidence, AI explanation and dry run for issue 3
    python act.py propose 3          (re)generate the recommendation for issue 3
    python act.py approve 3          approve: run the action, then verify after ~30 s
    python act.py reject 3           reject: log it, change nothing
    python act.py log                audit log of proposals, approvals and verdicts

Keep `python run_agent.py` running in another terminal so readings continue
during verification.
"""
import json
import logging
import sys

import actions
import ai
import db


def _rec(issue):
    return (issue.get("ai_summary") or {}).get("recommendation")


def cmd_list():
    issues = db.list_issues(since_minutes=240)
    if not issues:
        print("No issues yet.")
    for i in issues:
        rec = _rec(i)
        act = f"{rec['recommended_action']} {rec.get('action_target') or ''}".strip() if rec else "(no proposal yet)"
        print(f"#{i['id']:<3} {i['type']:16} {i['severity']:8} {i['status']:12} -> {act}")
        print(f"     {i['evidence']['summary']}")


def cmd_show(issue_id):
    i = db.get_issue(issue_id)
    if not i:
        print("Not found.")
        return
    print(f"Issue #{i['id']} {i['type']} ({i['severity']}, {i['status']})")
    ev = i["evidence"]
    print("Observed:", ev["summary"])
    print("Likely factors:", ev.get("likely_factors") or "-")
    print("Ruled out:", ev.get("ruled_out") or "-")
    rec = _rec(i)
    if rec:
        print(f"\nRecommendation (source: {rec['source']}, confidence: {rec['confidence']})")
        print(" ", rec["explanation"])
        print("  Alternatives:", rec.get("alternatives") or "-")
        print("  For the employee:", rec.get("employee_message"))
        if rec.get("validation_note"):
            print("  Validator:", rec["validation_note"])
        d = rec["dry_run"]
        print(f"\nDry run: {d['will']}")
        for w in d.get("warnings", []):
            print("  Warning:", w)
        print("  Rollback:", d.get("rollback"))
    outcome = (i.get("ai_summary") or {}).get("outcome")
    for v in db.list_verifications(issue_id=issue_id)[:1]:
        print(f"\nVerification: {v['verdict']} ({v['after'].get('reason')})")
        print("  before:", {k: v['before'][k] for k in ('ram_pct', 'app_response_sec')})
        print("  after: ", {k: v['after'][k] for k in ('ram_pct', 'app_response_sec')})
    if outcome:
        print(f"  Summary ({outcome['source']}): {outcome['text']}")


def cmd_log():
    for a in reversed(db.list_actions(since_minutes=240)):
        print(f"{a['ts']}  issue #{a['issue_id']}  {a['action']:22} {a['target'] or '':12} "
              f"by {a['approved_by'] or 'system':9} {a['result']}")
    for v in reversed(db.list_verifications(since_minutes=240)):
        print(f"{v['ts']}  issue #{v['issue_id']}  verdict {v['verdict']}: {v['after'].get('reason')}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)-12s %(message)s", datefmt="%H:%M:%S")
    db.init_db()
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd, arg = sys.argv[1], (int(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(f"[AI backend: {ai.backend_name()}]")
    if cmd == "list":
        cmd_list()
    elif cmd == "show":
        cmd_show(arg)
    elif cmd == "propose":
        print(json.dumps(actions.propose(arg), indent=2))
    elif cmd == "approve":
        print("Approving and verifying (about", int(actions.config.VERIFY_WAIT_SEC), "s)...")
        res = actions.approve(arg, approver="employee", wait_for_verdict=True)
        print(json.dumps({k: v for k, v in res.items() if k != "verification"}, indent=2))
        if isinstance(res.get("verification"), dict):
            cmd_show(arg)
    elif cmd == "reject":
        actions.reject(arg)
        print("Rejected.")
    elif cmd == "log":
        cmd_log()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
