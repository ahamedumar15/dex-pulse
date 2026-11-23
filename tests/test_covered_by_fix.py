"""An issue whose fix already ran for another issue is re-checked, not shown as waiting.

Scenario: leaky.py causes memory_pressure (#1) and, through it, slow_app (#2). Both
propose "end leaky.py". Approving #1 ends it; #2 needs CLEAR_SEC of healthy readings
before the rules clear it, and must not look like a fix still waiting in the meantime.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import actions
import config
import db


def _rec(action="end_process", target="leaky.py", allowed=True):
    return {"recommended_action": action, "action_target": target, "source": "rules",
            "dry_run": {"allowed": allowed, "will": "x"}}


class CoveredByFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(config, "DB_PATH", Path(self.tmp.name) / "t.db")
        self.p.start()
        db.init_db()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def _issue(self, itype, status="open", rec=None):
        iid = db.create_issue(itype, "warning", {"summary": itype}, status=status)
        db.update_issue(iid, ai_summary={"recommendation": rec or _rec()})
        return iid

    def test_same_fix_being_verified_covers_the_other_issue(self):
        mem = self._issue("memory_pressure", status="approved")
        slow = self._issue("slow_app")
        self.assertEqual(actions.covered_by(db.get_issue(slow)), mem)
        self.assertNotIn(slow, [i["id"] for i in actions.fixes_waiting()])

    def test_target_match_ignores_case(self):
        mem = self._issue("memory_pressure", status="approved", rec=_rec(target="LEAKY.PY"))
        slow = self._issue("slow_app")
        self.assertEqual(actions.covered_by(db.get_issue(slow)), mem)

    def test_once_the_verdict_is_in_the_issue_waits_again(self):
        self._issue("memory_pressure", status="improved")
        slow = self._issue("slow_app")
        self.assertIsNone(actions.covered_by(db.get_issue(slow)))
        self.assertIn(slow, [i["id"] for i in actions.fixes_waiting()])

    def test_a_different_fix_does_not_cover(self):
        self._issue("memory_pressure", status="approved", rec=_rec(action="close_app", target="chrome.exe"))
        slow = self._issue("slow_app")
        self.assertIsNone(actions.covered_by(db.get_issue(slow)))

    def test_no_action_never_covers(self):
        self._issue("memory_pressure", status="approved", rec=_rec(action="none", target=None))
        slow = self._issue("slow_app", rec=_rec(action="none", target=None))
        self.assertIsNone(actions.covered_by(db.get_issue(slow)))

    def test_only_waiting_issues_can_be_covered(self):
        self._issue("memory_pressure", status="approved")
        for status in ("approved", "rejected", "cleared"):
            other = self._issue("slow_app", status=status)
            self.assertIsNone(actions.covered_by(db.get_issue(other)), status)

    def test_chat_does_not_offer_the_same_fix_again(self):
        import chat
        mem = self._issue("memory_pressure", status="approved")
        slow = self._issue("slow_app")
        self.assertIn("re-checked", chat.propose_fix(slow)["error"])
        listed = {i["id"]: i for i in chat.list_issues()}
        self.assertEqual(listed[slow]["rechecking_after_fix_for"], mem)
        self.assertIsNone(listed[mem]["rechecking_after_fix_for"])

    def test_covered_issue_still_clears_through_the_rules(self):
        """Covering is display only: the rules engine stays in charge of clearing."""
        import rules
        self._issue("memory_pressure", status="approved")
        slow = self._issue("slow_app")
        with patch.object(rules, "_sustained_above", return_value=None), \
             patch.object(rules, "_sustained_below", return_value=[1.1, 1.2]):
            rules.check_slow_app()
        self.assertEqual(db.get_issue(slow)["status"], "cleared")


if __name__ == "__main__":
    unittest.main()
