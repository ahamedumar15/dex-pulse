"""Interrupted verifications: an 'approved' issue must never stay stuck.

Runs with `python -m unittest` or pytest.
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import config
import db
import verify


def _iso(seconds_from_now: float) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB_PATH", Path(self.tmp.name) / "test.db"),
            patch.object(config, "VERIFY_WAIT_SEC", 30),
            patch.object(config, "RECOVER_GRACE_SEC", 60),
            patch.object(config, "BEFORE_SEC", 30),
            patch.object(config, "SETTLE_SEC", 3),
            patch.object(config, "SAMPLE_INTERVAL_SEC", 5),
            # no AI calls: the summary step passes the verification straight through
            patch.object(verify, "_add_summary", side_effect=lambda _id, ver: ver),
        ]
        for p in self.patches:
            p.start()
        db.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        db._initialised = False
        self.tmp.cleanup()

    # ---- helpers ----
    def _approved_issue(self, action_age_sec: float | None) -> int:
        """A memory_pressure issue approved action_age_sec ago (None: no executed action)."""
        issue_id = db.create_issue("memory_pressure", "warning", {"summary": "test"})
        db.update_issue(issue_id, status="approved")
        if action_age_sec is not None:
            db.insert_action(issue_id, "end_process", "leaky.py", None, "employee", "executed: ended 1")
            with db.connect() as conn:  # backdate the action
                conn.execute("UPDATE actions SET ts = ? WHERE issue_id = ?", (_iso(-action_age_sec), issue_id))
        return issue_id

    def _ram(self, start_offset: float, end_offset: float, value: float, step: float = 5) -> None:
        t, rows = start_offset, []
        while t < end_offset:
            rows.append({"ts": _iso(t), "signal_type": "memory_usage", "value": value})
            t += step
        db.insert_metrics(rows)

    # ---- tests ----
    def test_stale_issue_is_judged_from_stored_readings(self):
        issue_id = self._approved_issue(action_age_sec=200)
        self._ram(-230, -200, 95)   # before the action
        self._ram(-195, -165, 60)   # after it settled
        self.assertEqual(verify.recover_stale(), [issue_id])
        issue = db.get_issue(issue_id)
        self.assertEqual(issue["status"], "improved")
        [ver] = db.list_verifications(issue_id=issue_id)
        self.assertTrue(ver["after"]["recovered"])
        self.assertIn("interrupted", ver["after"]["reason"])
        # no longer active, so the rules can open a fresh issue next time
        self.assertIsNone(db.active_issue("memory_pressure"))

    def test_stale_issue_without_readings_is_inconclusive(self):
        issue_id = self._approved_issue(action_age_sec=3600)  # laptop was off: no readings
        verify.recover_stale()
        self.assertEqual(db.get_issue(issue_id)["status"], "inconclusive")
        [ver] = db.list_verifications(issue_id=issue_id)
        self.assertIn("not enough readings", ver["after"]["reason"])

    def test_issue_whose_thread_may_still_run_is_left_alone(self):
        issue_id = self._approved_issue(action_age_sec=40)  # inside VERIFY_WAIT + grace
        self.assertEqual(verify.recover_stale(), [])
        self.assertEqual(db.get_issue(issue_id)["status"], "approved")
        self.assertEqual(db.list_verifications(issue_id=issue_id), [])

    def test_approved_issue_without_executed_action_is_inconclusive(self):
        issue_id = self._approved_issue(action_age_sec=None)
        self.assertEqual(verify.recover_stale(), [issue_id])
        self.assertEqual(db.get_issue(issue_id)["status"], "inconclusive")

    def test_late_verification_thread_does_not_overwrite_recovered_verdict(self):
        issue_id = self._approved_issue(action_age_sec=200)
        verify.recover_stale()
        with patch.object(config, "VERIFY_WAIT_SEC", 0):
            result = verify.run(issue_id, {"samples": 5, "ram_pct": 95}, _iso(-200))
        self.assertTrue(result["skipped"])
        self.assertEqual(len(db.list_verifications(issue_id=issue_id)), 1)

    def test_normal_verification_still_works(self):
        issue_id = self._approved_issue(action_age_sec=10)
        self._ram(-6, 0, 55, step=1)
        with patch.object(config, "VERIFY_WAIT_SEC", 0):
            result = verify.run(issue_id, {"samples": 6, "ram_pct": 95}, _iso(-10))
        self.assertEqual(result["verdict"], "improved")
        self.assertEqual(db.get_issue(issue_id)["status"], "improved")

    def test_agent_registers_the_sweep_before_the_rules(self):
        import agent
        import rules
        source = Path(agent.__file__).read_text(encoding="utf-8")
        self.assertLess(source.index("verify.recover_stale"), source.index("rules.on_readings"))
        self.assertTrue(callable(rules.on_readings))


if __name__ == "__main__":
    unittest.main()
