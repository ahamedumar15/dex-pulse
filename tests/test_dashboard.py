"""Dashboard flows rendered with Streamlit's AppTest (no browser, nothing runs on the device).

The dashboard is started as a non-owner (another process "monitors"), on a temporary
database seeded with issues, so no readings are taken and no real fix can run.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import actions
import agent
import config
import db

APP = str(Path(__file__).resolve().parent.parent / "app.py")


def _rec(action="end_process", target="dex_not_allowed.exe", allowed=True):
    return {"recommended_action": action, "action_target": target, "source": "rules", "confidence": "medium",
            "explanation": "RAM high", "employee_message": "Ending it should help.",
            "created_ts": db.now_iso(), "ai_reason": "rate limited",
            "ai_error": "429 rate limit in workspace SECRET-WS",
            "dry_run": {"allowed": allowed, "will": f"End {target} (1 process, about 900 MB of memory).",
                        "warnings": ["Any unsaved work will be lost."], "rollback": "Restart it."}}


def _evidence(summary="RAM averaged 93% for 30 s"):
    return {"summary": summary, "observations": {}, "likely_factors": ["x grew"], "ruled_out": ["CPU ok"]}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB_PATH", Path(self.tmp.name) / "ui.db"),
            patch.object(agent, "_acquire_lock", return_value=False),   # never monitor from the test
            patch.object(agent.preflight, "require_ready"),
        ]
        for p in self.patches:
            p.start()
        db.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _issue(self, itype="memory_pressure", rec=None, status="open", severity="warning"):
        iid = db.create_issue(itype, severity, _evidence(), status=status)
        if rec is not None:
            db.update_issue(iid, ai_summary={"recommendation": rec})
        return iid

    def _run(self):
        at = AppTest.from_file(APP, default_timeout=60).run()
        self.assertFalse(at.exception, [e.value for e in at.exception])
        return at

    def _texts(self, at):
        return " ".join(m.value for m in at.markdown) + " " + " ".join(c.value for c in at.caption)

    def test_issue_card_needs_a_confirm_step_before_anything_runs(self):
        iid = self._issue(rec=_rec())
        with patch.object(actions, "approve", wraps=actions.approve) as approve:
            at = self._run()
            at.button(key=f"approve_ov_{iid}").click().run()
            approve.assert_not_called()                      # the first click only asks
            self.assertIn("Run this fix now?", self._texts(at))
            at.button(key=f"yes_ov_{iid}").click().run()
            approve.assert_called_once_with(iid, approver="employee")
        # the target is not allow-listed, so the real approve() blocks it without side effects
        self.assertIn("Fix not run", " ".join(e.value for e in at.error))
        self.assertEqual(db.get_issue(iid)["status"], "open")

    def test_cancel_leaves_everything_unchanged(self):
        iid = self._issue(rec=_rec())
        with patch.object(actions, "approve") as approve:
            at = self._run()
            at.button(key=f"approve_ov_{iid}").click().run()
            at.button(key=f"cancel_ov_{iid}").click().run()
            approve.assert_not_called()
        self.assertNotIn("Run this fix now?", self._texts(at))
        self.assertEqual(db.get_issue(iid)["status"], "open")

    def test_successful_approve_shows_what_happens_next(self):
        iid = self._issue(rec=_rec())
        fake = {"executed": True, "result": "ended 1 process named x", "action_id": 1, "verification": "scheduled"}
        with patch.object(actions, "approve", return_value=fake):
            at = self._run()
            at.button(key=f"approve_ov_{iid}").click().run()
            at.button(key=f"yes_ov_{iid}").click().run()
        self.assertTrue(any("Measuring" in s.value for s in at.success))

    def test_reject_from_the_card_is_logged_and_changes_nothing(self):
        iid = self._issue(rec=_rec())
        at = self._run()
        at.button(key=f"reject_ov_{iid}").click().run()
        self.assertEqual(db.get_issue(iid)["status"], "rejected")
        self.assertTrue(any(a["approved_by"] == "employee" for a in db.list_actions(issue_id=iid)))

    def test_duplicate_fix_shows_once(self):
        first = self._issue(rec=_rec())
        second = self._issue(itype="slow_app", rec=_rec())
        at = self._run()
        keys = {b.key for b in at.button}
        self.assertIn(f"approve_ov_{first}", keys)
        self.assertNotIn(f"approve_ov_{second}", keys)
        self.assertIn(f"Same fix as #{first}", self._texts(at))

    def test_issue_fixed_by_a_running_fix_shows_rechecking_not_open(self):
        first = self._issue(rec=_rec(), status="approved")        # leak fix is being verified
        second = self._issue(itype="slow_app", rec=_rec())        # same fix proposed for slow Teams
        at = self._run()
        keys = {b.key for b in at.button}
        self.assertNotIn(f"approve_ov_{second}", keys)
        self.assertNotIn(f"reject_ov_{second}", keys)
        self.assertIn(f"Re-checking after the fix for #{first}", self._texts(at))
        self.assertNotIn("Teams is responding slowly", " ".join(
            m.value for m in at.markdown if "class=\"status" in m.value))

    def test_blocked_fix_offers_no_approve_button(self):
        iid = self._issue(rec=_rec(allowed=False))
        at = self._run()
        keys = {b.key for b in at.button}
        self.assertNotIn(f"approve_ov_{iid}", keys)
        self.assertNotIn(f"approve_rf_{iid}", keys)

    def test_raw_ai_error_is_never_shown(self):
        self._issue(rec=_rec())
        at = self._run()
        everything = self._texts(at)
        self.assertIn("rate limited", everything)
        self.assertNotIn("SECRET-WS", everything)

    def test_outcome_shows_verdict_tiles_and_chart(self):
        iid = self._issue(rec=_rec(), status="improved")
        act_ts = db.now_iso()
        db.insert_action(iid, "end_process", "x", {"will": "x"}, "employee", "executed: ended 1 process", "r")
        db.insert_verification(iid, {"ram_pct": 94.0, "samples": 5}, {"ram_pct": 72.5, "samples": 5,
                                                                      "reason": "RAM fell 21.5 points"}, "improved")
        db.insert_metrics([{"ts": act_ts, "device_id": "d", "signal_type": "memory_usage", "value": 80.0,
                            "unit": "%", "detail": None, "source": "test"}])
        at = self._run()
        self.assertIn("Improved", self._texts(at))
        self.assertTrue(any(m.label == "Memory" for m in at.metric))


if __name__ == "__main__":
    unittest.main()
