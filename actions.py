"""Act: allow-listed actions with dry run, human approval and an audit log.

Flow for an issue:
  propose(issue_id)   AI (or rules) recommends one allow-listed action; a dry run
                      previews it. Logged as "proposed". Nothing changes yet.
  approve(issue_id)   A person approves. The action is re-checked, executed and
                      logged; "before" readings are saved and verification is
                      scheduled (verify.py).
  reject(issue_id)    A person rejects. Logged; nothing changes.

Nothing in this module runs unless a person calls approve().
"""
import logging
import os
import tempfile
import threading
import time

import psutil

import ai
import collector
import config
import db
import verify
import winapi

log = logging.getLogger("dex.actions")

ACTION_LABEL = {"end_process": "End {target}", "close_app": "Close {target}",
                "clear_temp": "Clear old temporary files", "empty_recycle_bin": "Empty the Recycle Bin",
                "simulated_restart_app": f"Restart {config.SIM_APP_NAME} (simulated)",
                "none": "No automatic fix"}

ROLLBACK = {
    "end_process": "Restart the program from its shortcut. Unsaved work in it may be lost.",
    "close_app": "Open the app again from its shortcut. Browsers offer to restore your tabs.",
    "clear_temp": "Not reversible; only temporary files older than 24 hours were removed.",
    "empty_recycle_bin": "Not reversible: deleted items can no longer be restored.",
    "simulated_restart_app": "Nothing to roll back (simulated, no change made).",
    "none": "Nothing to roll back.",
}


# ---------------- helpers ----------------

def _count(n: int, word: str, plural: str | None = None) -> str:
    """'1 process', '2 processes', '3 windows'."""
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def _matching_processes(name: str) -> list[psutil.Process]:
    """Running processes whose readable name matches (e.g. 'leaky.py')."""
    found = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if collector._process_label(p.info).lower() == name.lower() and p.pid != os.getpid():
                found.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def _old_temp_files() -> list[tuple[str, int]]:
    cutoff = time.time() - config.TEMP_MIN_AGE_HOURS * 3600
    files = []
    for root, _dirs, names in os.walk(tempfile.gettempdir()):
        for n in names:
            path = os.path.join(root, n)
            try:
                st = os.stat(path)
                if st.st_mtime < cutoff:
                    files.append((path, st.st_size))
            except OSError:
                continue
    return files


# ---------------- dry run ----------------

def dry_run(action: str, target: str | None) -> dict:
    """Preview exactly what an action would do. Changes nothing."""
    preview = {"action": action, "target": target, "allowed": False, "will": "", "details": {},
               "warnings": [], "rollback": ROLLBACK.get(action, "")}
    if action not in ai.allowed_actions():
        preview["will"] = f"Blocked: '{action}' is not an allowed action."
        return preview

    if action in ("end_process", "close_app"):
        allowed_names = config.SAFE_TO_KILL if action == "end_process" else config.SAFE_TO_CLOSE
        list_name = "safe-to-end" if action == "end_process" else "safe-to-close"
        if not target or target.lower() in config.PROTECTED_PROCESSES:
            preview["will"] = f"Blocked: '{target}' is a protected system process."
            return preview
        if target.lower() not in allowed_names:
            preview["will"] = f"Blocked: '{target}' is not on the {list_name} list."
            return preview
        procs = _matching_processes(target)
        if not procs:
            preview["will"] = f"Nothing to do: '{target}' is not running."
            return preview
        mem_mb = 0.0
        for p in procs:
            try:
                mem_mb += p.memory_info().rss / 1024 / 1024
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        details = {"pids": [p.pid for p in procs], "memory_mb": round(mem_mb)}
        n_procs = _count(len(procs), "process", "processes")
        if action == "end_process":
            preview.update(allowed=True, details=details,
                           will=f"End {target} ({n_procs}, about {mem_mb:.0f} MB of memory).")
            preview["warnings"].append(f"Any unsaved work in {target} will be lost.")
        else:
            preview.update(allowed=True, details=details,
                           will=f"Ask {target} to close normally, like clicking X ({n_procs}, "
                                f"about {mem_mb:.0f} MB of memory). It is never forced.")
            preview["warnings"].append(f"{target} may ask you to save your work first; "
                                       "if you cancel, it stays open.")

    elif action == "empty_recycle_bin":
        info = winapi.recycle_bin_info()
        if info is None:
            preview["will"] = "Not available: the Recycle Bin can only be emptied on Windows."
            return preview
        if not info["items"]:
            preview["will"] = "Nothing to do: the Recycle Bin is already empty."
            return preview
        preview.update(allowed=True, details=info,
                       will=f"Permanently delete {info['items']} items in the Recycle Bin "
                            f"(about {info['size_mb']} MB).")
        preview["warnings"].append("Items in the Recycle Bin can't be restored afterwards.")

    elif action == "clear_temp":
        files = _old_temp_files()
        size_mb = sum(s for _, s in files) / 1024 / 1024
        preview.update(allowed=True,
                       will=f"Delete {len(files)} temporary files older than "
                            f"{config.TEMP_MIN_AGE_HOURS} h (about {size_mb:.0f} MB).",
                       details={"files": len(files), "size_mb": round(size_mb)})
        preview["warnings"].append("Files in use are skipped automatically.")

    elif action == "simulated_restart_app":
        preview.update(allowed=True,
                       will=f"Simulate restarting {config.SIM_APP_NAME} (demo only, nothing changes).")

    elif action == "none":
        preview["will"] = "No automatic action. Follow the recommendation manually."
    return preview


# ---------------- execute ----------------

def _close_gracefully(target: str) -> str:
    """Ask every process named target to close (WM_CLOSE on Windows, SIGTERM elsewhere). Never forces."""
    procs = _matching_processes(target)
    if winapi.IS_WINDOWS:
        asked = winapi.post_close_to_windows({p.pid for p in procs})
        if not asked:
            return f"{target} has no open window to close; nothing was done"
        how = f"asked {_count(asked, 'window')} of {target} to close"
    else:
        for p in procs:
            try:
                p.terminate()  # SIGTERM: the app's normal shutdown path
            except psutil.NoSuchProcess:
                pass
        how = f"asked {_count(len(procs), 'process', 'processes')} of {target} to quit"
    _gone, alive = psutil.wait_procs(procs, timeout=config.CLOSE_WAIT_SEC)
    if alive:
        return f"{how}; {len(alive)} of {_count(len(procs), 'process', 'processes')} still running (not forced)"
    if len(procs) == 1:
        return f"{how}; it exited"
    return f"{how}; all {len(procs)} processes exited"


def _execute(action: str, target: str | None) -> str:
    if action == "end_process":
        procs = _matching_processes(target)
        for p in procs:
            p.terminate()
        _gone, alive = psutil.wait_procs(procs, timeout=5)
        for p in alive:
            p.kill()
        return f"ended {_count(len(procs), 'process', 'processes')} named {target}"
    if action == "close_app":
        return _close_gracefully(target)
    if action == "empty_recycle_bin":
        before = winapi.recycle_bin_info() or {}
        winapi.empty_recycle_bin()
        return f"emptied the Recycle Bin ({before.get('items', 0)} items, about {before.get('size_mb', 0)} MB)"
    if action == "clear_temp":
        removed, freed = 0, 0
        for path, size in _old_temp_files():
            try:
                os.remove(path)
                removed, freed = removed + 1, freed + size
            except OSError:
                continue
        return f"removed {removed} files, freed {freed / 1024 / 1024:.0f} MB"
    if action == "simulated_restart_app":
        return f"simulated restart of {config.SIM_APP_NAME} (no change made)"
    raise ValueError(f"cannot execute '{action}'")


# ---------------- public API ----------------

def propose(issue_id: int) -> dict:
    """Get a recommendation and dry run for an issue. Changes nothing on the device."""
    issue = db.get_issue(issue_id)
    if issue is None:
        raise ValueError(f"issue {issue_id} not found")
    rec = ai.recommend(issue)
    rec["dry_run"] = dry_run(rec["recommended_action"], rec.get("action_target"))
    rec["created_ts"] = db.now_iso()
    summary = issue.get("ai_summary") or {}
    summary["recommendation"] = rec
    db.update_issue(issue_id, ai_summary=summary)
    db.insert_action(issue_id, rec["recommended_action"], rec.get("action_target"), rec["dry_run"],
                     approved_by=None, result=f"proposed by {rec['source']}")
    log.info("Issue #%s proposal (%s): %s %s", issue_id, rec["source"],
             rec["recommended_action"], rec.get("action_target") or "")
    return rec


def approve(issue_id: int, approver: str = "employee", wait_for_verdict: bool = False) -> dict:
    """A person approved: re-check, execute, log, and schedule verification."""
    issue = db.get_issue(issue_id)
    rec = ((issue or {}).get("ai_summary") or {}).get("recommendation")
    if not rec:
        raise ValueError("propose() must run before approve()")
    if issue["status"] not in ("open", "deferred"):
        raise ValueError(f"issue {issue_id} is '{issue['status']}', not awaiting approval")

    action, target = rec["recommended_action"], rec.get("action_target")
    preview = dry_run(action, target)  # re-check now: the situation may have changed
    if not preview["allowed"]:
        db.insert_action(issue_id, action, target, preview, approver, f"blocked: {preview['will']}",
                         preview["rollback"])
        return {"executed": False, "reason": preview["will"]}

    before = verify.capture_before()
    try:
        result = _execute(action, target)
    except Exception as exc:
        db.insert_action(issue_id, action, target, preview, approver, f"failed: {exc}", preview["rollback"])
        log.exception("Action failed for issue #%s", issue_id)
        return {"executed": False, "reason": str(exc)}

    action_id = db.insert_action(issue_id, action, target, preview, approver, f"executed: {result}",
                                 preview["rollback"])
    action_ts = db.now_iso()
    db.update_issue(issue_id, status="approved")
    log.info("Issue #%s approved by %s: %s", issue_id, approver, result)

    if wait_for_verdict:
        verdict = verify.run(issue_id, before, action_ts)
        return {"executed": True, "result": result, "action_id": action_id, "verification": verdict}
    threading.Thread(target=verify.run, args=(issue_id, before, action_ts),
                     name=f"verify-{issue_id}", daemon=True).start()
    return {"executed": True, "result": result, "action_id": action_id,
            "verification": f"scheduled in {int(config.VERIFY_WAIT_SEC)} s"}


def reject(issue_id: int, approver: str = "employee", reason: str = "") -> None:
    issue = db.get_issue(issue_id)
    rec = ((issue or {}).get("ai_summary") or {}).get("recommendation") or {}
    db.insert_action(issue_id, rec.get("recommended_action", "none"), rec.get("action_target"),
                     rec.get("dry_run"), approver, f"rejected{': ' + reason if reason else ''}")
    db.update_issue(issue_id, status="rejected")
    log.info("Issue #%s rejected by %s", issue_id, approver)


def _fix_key(issue: dict) -> tuple[str, str] | None:
    """(action, target) of an issue's prepared fix, or None when there is nothing to run."""
    rec = (issue.get("ai_summary") or {}).get("recommendation")
    if not rec or rec["recommended_action"] == "none":
        return None
    return rec["recommended_action"], (rec.get("action_target") or "").lower()


def covered_by(issue: dict, verifying: list[dict] | None = None) -> int | None:
    """The id of an issue whose identical fix already ran and is being verified now.

    Example: leaky.py causes memory_pressure and slow_app, both proposing to end it.
    Once the memory fix runs, slow_app is no longer a fix waiting for a decision; the
    rules clear it after CLEAR_SEC of healthy readings, or it waits again after the
    verdict if it is still slow. This only changes how the issue is presented.
    """
    if issue.get("status") not in ("open", "deferred"):
        return None
    key = _fix_key(issue)
    if key is None:
        return None
    if verifying is None:
        verifying = db.issues_with_status("approved")
    for other in verifying:
        if other["id"] != issue["id"] and other["status"] == "approved" and _fix_key(other) == key:
            return other["id"]
    return None


def fixes_waiting() -> list[dict]:
    """Open/deferred issues whose prepared fix can run (what the bot buttons count)."""
    verifying = db.issues_with_status("approved")
    out = []
    for i in db.list_issues(since_minutes=240, statuses=("open", "deferred")):
        rec = (i.get("ai_summary") or {}).get("recommendation")
        if (rec and rec["recommended_action"] != "none" and rec["dry_run"].get("allowed")
                and covered_by(i, verifying) is None):
            out.append(i)
    return out


# ---------------- automatic proposals ----------------

_in_flight: set[int] = set()
_lock = threading.Lock()


def auto_propose(_readings=None) -> None:
    """Monitor listener: prepare a proposal for every new open issue, in the background."""
    for issue in db.list_issues(since_minutes=60, statuses=("open", "deferred")):
        has_rec = (issue.get("ai_summary") or {}).get("recommendation")
        with _lock:
            if has_rec or issue["id"] in _in_flight:
                continue
            _in_flight.add(issue["id"])

        def worker(issue_id=issue["id"]):
            try:
                propose(issue_id)
            except Exception:
                log.exception("Auto-propose failed for issue #%s", issue_id)
            finally:
                with _lock:
                    _in_flight.discard(issue_id)

        threading.Thread(target=worker, name=f"propose-{issue['id']}", daemon=True).start()
