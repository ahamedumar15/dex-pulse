"""Dashboard display logic (ui_model.py): progress steps, duplicate fixes, before/after, windows."""
import unittest
from unittest.mock import patch

import config
import ui_model


def _issue(iid, status="open", action="end_process", target="leaky.py", allowed=True, rec=True, **extra):
    summary = {}
    if rec:
        summary["recommendation"] = {"recommended_action": action, "action_target": target,
                                     "created_ts": "2026-11-23T10:00:05Z", "source": "rules",
                                     "dry_run": {"allowed": allowed, "will": "x"}}
    return {"id": iid, "status": status, "ts": "2026-11-23T10:00:00Z", "ai_summary": summary, **extra}


def _states(steps):
    return [s["state"] for s in steps]


class ProgressStepsTests(unittest.TestCase):
    def test_waiting_for_a_recommendation(self):
        self.assertEqual(_states(ui_model.progress_steps(_issue(1, rec=False), None)),
                         ["done", "current", "todo", "todo", "todo"])

    def test_fix_ready_waits_for_approval(self):
        self.assertEqual(_states(ui_model.progress_steps(_issue(1), None)),
                         ["done", "done", "current", "todo", "todo"])

    def test_deferred_says_until_when(self):
        i = _issue(1, status="deferred")
        i["ai_summary"]["timing"] = {"until": "16:52"}
        steps = ui_model.progress_steps(i, None)
        self.assertEqual(steps[2]["state"], "current")
        self.assertIn("16:52", steps[2]["detail"])

    def test_measuring_after_approval(self):
        self.assertEqual(_states(ui_model.progress_steps(_issue(1, status="approved"), None)),
                         ["done", "done", "done", "current", "todo"])

    def test_verdict_is_the_last_step(self):
        steps = ui_model.progress_steps(_issue(1, status="improved"), {"verdict": "improved"})
        self.assertEqual(_states(steps), ["done"] * 5)
        self.assertEqual(steps[4]["detail"], "improved")

    def test_rejected_and_cleared_stop_the_journey(self):
        for status in ("rejected", "cleared"):
            steps = ui_model.progress_steps(_issue(1, status=status), None)
            self.assertEqual(_states(steps), ["done", "done", "stopped", "todo", "todo"], status)


class DuplicateTests(unittest.TestCase):
    def test_later_issue_with_same_fix_points_to_the_first(self):
        a, b = _issue(1), _issue(2, target="LEAKY.PY")
        self.assertIsNone(ui_model.duplicate_of(a, [a, b]))
        self.assertEqual(ui_model.duplicate_of(b, [a, b]), 1)

    def test_different_fix_is_not_a_duplicate(self):
        a, b = _issue(1), _issue(2, action="close_app", target="chrome.exe")
        self.assertIsNone(ui_model.duplicate_of(b, [a, b]))

    def test_handled_or_blocked_issues_do_not_hide_the_buttons(self):
        for first in (_issue(1, status="rejected"), _issue(1, status="approved"), _issue(1, allowed=False)):
            b = _issue(2)
            self.assertIsNone(ui_model.duplicate_of(b, [first, b]))

    def test_no_action_is_never_a_duplicate(self):
        a, b = _issue(1, action="none", target=None), _issue(2, action="none", target=None)
        self.assertIsNone(ui_model.duplicate_of(b, [a, b]))


class CompareTests(unittest.TestCase):
    def test_direction_aware_and_skips_missing(self):
        rows = ui_model.compare_rows({"ram_pct": 94.0, "disk_free_pct": 40.0, "cpu_pct": None},
                                     {"ram_pct": 72.5, "disk_free_pct": 45.0, "cpu_pct": 10.0})
        by = {r["key"]: r for r in rows}
        self.assertNotIn("cpu_pct", by)
        self.assertEqual(by["ram_pct"]["change"], -21.5)
        self.assertTrue(by["ram_pct"]["better"])
        self.assertTrue(by["ram_pct"]["lower_is_better"])
        self.assertTrue(by["disk_free_pct"]["better"])  # more free disk is better
        self.assertFalse(by["disk_free_pct"]["lower_is_better"])

    def test_worse_and_unchanged(self):
        rows = {r["key"]: r for r in ui_model.compare_rows({"ram_pct": 70, "cpu_pct": 20}, {"ram_pct": 80, "cpu_pct": 20})}
        self.assertFalse(rows["ram_pct"]["better"])
        self.assertIsNone(rows["cpu_pct"]["better"])


class WindowTests(unittest.TestCase):
    def test_windows_match_the_verification_settings(self):
        with patch.object(config, "BEFORE_SEC", 30), patch.object(config, "SETTLE_SEC", 3), \
             patch.object(config, "VERIFY_WAIT_SEC", 30):
            w = ui_model.verify_windows("2026-11-23T10:00:00Z")
        self.assertEqual(w["before_start"], "2026-11-23T09:59:30Z")
        self.assertEqual(w["before_end"], "2026-11-23T10:00:00Z")
        self.assertEqual(w["after_start"], "2026-11-23T10:00:03Z")
        self.assertEqual(w["after_end"], "2026-11-23T10:00:30Z")
        self.assertLess(w["view_start"], w["before_start"])
        self.assertGreater(w["view_end"], w["after_end"])


class AiNoteTests(unittest.TestCase):
    def test_note_uses_the_short_reason_never_the_raw_error(self):
        rec = {"source": "rules", "ai_error": "429 workspace OneGlobalPortal ...", "ai_reason": "rate limited"}
        note = ui_model.ai_note(rec)
        self.assertIn("rate limited", note)
        self.assertNotIn("OneGlobalPortal", note)

    def test_old_records_without_a_reason_stay_generic(self):
        note = ui_model.ai_note({"source": "rules", "ai_error": "secret detail"})
        self.assertIn("unavailable", note)
        self.assertNotIn("secret", note)

    def test_no_note_when_claude_answered_or_rules_were_chosen(self):
        self.assertIsNone(ui_model.ai_note({"source": "api_key"}))
        self.assertIsNone(ui_model.ai_note({"source": "rules"}))


if __name__ == "__main__":
    unittest.main()
