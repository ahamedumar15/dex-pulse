"""AI health status, monitor-owner label, plural wording and evidence frozen during verification.

Runs with `python -m unittest` or pytest.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import actions
import agent
import ai
import chat
import config
import db
import rules


class _RateLimitError(Exception):
    """Stands in for anthropic.RateLimitError (matched by class name)."""


_RateLimitError.__name__ = "RateLimitError"


class _TempDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(config, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.db_patch.start()
        db.init_db()

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()


class AiStatusTests(_TempDb):
    def test_rules_backend_has_no_health_state(self):
        with patch.object(ai, "backend_name", return_value="rules"):
            s = ai.status()
        self.assertEqual((s["backend"], s["ok"]), ("rules", None))
        self.assertEqual(s["label"], "Rule-based fallback")

    def test_no_call_yet_shows_plain_backend(self):
        with patch.object(ai, "backend_name", return_value="api_key"):
            s = ai.status()
        self.assertIsNone(s["ok"])
        self.assertEqual(s["label"], "Claude API")

    def test_failed_recommend_is_reported_with_reason_and_falls_back(self):
        issue = {"type": "memory_pressure", "severity": "warning", "evidence": {"summary": "x"}}
        with patch.object(ai, "backend_name", return_value="api_key"), \
             patch.object(ai, "_ask", side_effect=_RateLimitError("429 workspace secret-name")):
            rec = ai.recommend(issue)
            s = ai.status()
        self.assertEqual(rec["source"], "rules")
        self.assertIs(s["ok"], False)
        self.assertEqual(s["reason"], "rate limited")
        self.assertIn("unavailable (rate limited)", s["label"])
        self.assertIn("rule-based fallback", s["label"])
        conn = sqlite3.connect(config.DB_PATH)
        try:
            stored = conn.execute("SELECT value FROM app_state WHERE key='ai_status'").fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn("secret-name", stored)  # only the short reason is stored, never error text

    def test_success_after_failure_clears_the_warning(self):
        with patch.object(ai, "backend_name", return_value="api_key"):
            ai.record_call("api_key", TimeoutError("slow"))
            self.assertIs(ai.status()["ok"], False)
            ai.record_call("api_key")
            s = ai.status()
        self.assertIs(s["ok"], True)
        self.assertEqual(s["label"], "Claude API")

    def test_status_from_another_backend_is_ignored(self):
        ai.record_call("wif", _RateLimitError())
        with patch.object(ai, "backend_name", return_value="api_key"):
            self.assertIsNone(ai.status()["ok"])

    def test_chat_failure_is_recorded(self):
        with patch.object(ai, "backend_name", return_value="api_key"), \
             patch.object(chat, "_answer_api", side_effect=_RateLimitError()):
            reply = chat.answer("How is my laptop?")
            s = ai.status()
        self.assertEqual(reply["source"], "rules")
        self.assertEqual(s["reason"], "rate limited")

    def test_failure_reasons(self):
        named = lambda n: type(n, (Exception,), {})()  # noqa: E731
        self.assertEqual(ai.failure_reason(named("AuthenticationError")), "key rejected")
        self.assertEqual(ai.failure_reason(named("APITimeoutError")), "timed out")
        self.assertEqual(ai.failure_reason(named("APIConnectionError")), "no connection")
        self.assertEqual(ai.failure_reason(ValueError("boom")), "error")

    def test_status_write_failure_never_breaks_a_call(self):
        with patch.object(db, "set_state", side_effect=sqlite3.OperationalError("locked")):
            ai.record_call("api_key")  # must not raise

    def test_existing_database_gains_app_state_table(self):
        legacy = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE issues (id INTEGER PRIMARY KEY, ts TEXT, device_id TEXT, type TEXT, "
                     "severity TEXT, evidence_json TEXT, status TEXT, ai_summary_json TEXT, updated_ts TEXT)")
        conn.commit()
        conn.close()
        with patch.object(config, "DB_PATH", legacy):
            db.init_db()
            db.set_state("k", {"a": 1})
            self.assertEqual(db.get_state("k")["a"], 1)


class MonitorOwnerTests(_TempDb):
    def test_owner_role_names_the_process_that_monitors(self):
        db.set_state("monitor_owner", {"role": "terminal agent"})
        self.assertEqual(agent.owner_role(), "terminal agent")
        self.assertEqual(agent.monitor_location(), "the DEX Pulse terminal agent")

    def test_unknown_or_missing_owner_is_neutral(self):
        self.assertIsNone(agent.owner_role())
        self.assertEqual(agent.monitor_location(), "another DEX Pulse window")
        db.set_state("monitor_owner", {"role": "<script>"})
        self.assertEqual(agent.monitor_location(), "another DEX Pulse window")

    def test_start_records_role_when_it_takes_the_lock(self):
        fake = unittest.mock.MagicMock()
        with patch.object(agent, "_acquire_lock", return_value=True), \
             patch.object(agent, "get_monitor", return_value=fake), \
             patch.object(agent.preflight, "require_ready"), \
             patch.object(agent, "_owner_monitor", None):
            _m, owner = agent.start(role="dashboard")
        self.assertTrue(owner)
        self.assertEqual(agent.owner_role(), "dashboard")

    def test_non_owner_does_not_overwrite_the_role(self):
        db.set_state("monitor_owner", {"role": "terminal agent"})
        with patch.object(agent, "_acquire_lock", return_value=False), \
             patch.object(agent.preflight, "require_ready"):
            _m, owner = agent.start(role="dashboard")
        self.assertFalse(owner)
        self.assertEqual(agent.owner_role(), "terminal agent")


class WordingTests(unittest.TestCase):
    def test_count(self):
        self.assertEqual(actions._count(1, "process", "processes"), "1 process")
        self.assertEqual(actions._count(2, "process", "processes"), "2 processes")
        self.assertEqual(actions._count(3, "window"), "3 windows")

    def test_dry_run_uses_plural_for_several_processes(self):
        class P:
            def __init__(self, pid):
                self.pid = pid

            def memory_info(self):
                return type("M", (), {"rss": 100 * 1024 * 1024})()

        with patch.object(config, "SAFE_TO_KILL", {"leaky.py"}), \
             patch.object(actions.ai, "allowed_actions", return_value=("end_process",)), \
             patch.object(actions, "_matching_processes", return_value=[P(1), P(2)]):
            two = actions.dry_run("end_process", "leaky.py")["will"]
        with patch.object(config, "SAFE_TO_KILL", {"leaky.py"}), \
             patch.object(actions.ai, "allowed_actions", return_value=("end_process",)), \
             patch.object(actions, "_matching_processes", return_value=[P(1)]):
            one = actions.dry_run("end_process", "leaky.py")["will"]
        self.assertIn("2 processes", two)
        self.assertIn("(1 process,", one)


class EvidenceFrozenTests(_TempDb):
    def test_evidence_is_kept_while_a_fix_is_being_verified(self):
        original = {"summary": "leaky.py grew by 3000 MB", "top_process": {"name": "leaky.py"}}
        iid = db.create_issue("memory_pressure", "warning", original)
        db.update_issue(iid, status="approved")
        rules._raise_or_refresh("memory_pressure", "critical", {"summary": "vmmemWSL is largest"})
        issue = db.get_issue(iid)
        self.assertEqual(issue["evidence"]["summary"], "leaky.py grew by 3000 MB")
        self.assertEqual(issue["severity"], "warning")

    def test_open_issue_evidence_still_refreshes(self):
        iid = db.create_issue("memory_pressure", "warning", {"summary": "old"})
        rules._raise_or_refresh("memory_pressure", "critical", {"summary": "new"})
        issue = db.get_issue(iid)
        self.assertEqual(issue["evidence"]["summary"], "new")
        self.assertEqual(issue["severity"], "critical")


if __name__ == "__main__":
    unittest.main()
