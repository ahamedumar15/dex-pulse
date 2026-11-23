"""close_app, empty_recycle_bin, protected processes, and the multi-host network probe.

Runs with `python -m unittest` or pytest. The close_app test opens a small real window
(Windows + tkinter) and closes it the way the agent would.
"""
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import actions
import ai
import collector
import config
import db
import preflight
import rules
import winapi

try:
    import tkinter  # noqa: F401
    HAS_TK = True
except ImportError:
    HAS_TK = False


class TempDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = patch.object(config, "DB_PATH", Path(self.tmp.name) / "test.db")
        self._db.start()
        db.init_db()

    def tearDown(self):
        self._db.stop()
        db._initialised = False
        self.tmp.cleanup()


class ProtectedProcessTests(unittest.TestCase):
    def test_protected_process_is_blocked_even_if_allow_listed(self):
        with patch.object(config, "SAFE_TO_KILL", {"explorer.exe"}), \
             patch.object(config, "SAFE_TO_CLOSE", {"explorer.exe"}):
            for action in ("end_process", "close_app"):
                preview = actions.dry_run(action, "explorer.exe")
                self.assertFalse(preview["allowed"])
                self.assertIn("protected system process", preview["will"])

    def test_preflight_fails_when_a_protected_process_is_allow_listed(self):
        with patch.object(config, "SAFE_TO_CLOSE", {"lsass.exe"}):
            self.assertIn("protected processes", {name for name, _ in preflight.failures()})

    def test_close_app_requires_the_safe_to_close_list(self):
        preview = actions.dry_run("close_app", "leaky.py")  # safe to kill, not safe to close
        self.assertFalse(preview["allowed"])
        self.assertIn("safe-to-close list", preview["will"])

    def test_validator_rejects_protected_and_unlisted_close_targets(self):
        with patch.object(config, "SAFE_TO_CLOSE", {"svchost.exe"}):
            rec = ai.validate({"recommended_action": "close_app", "action_target": "svchost.exe"})
        self.assertEqual(rec["recommended_action"], "none")
        self.assertIn("protected", rec["validation_note"])
        rec = ai.validate({"recommended_action": "close_app", "action_target": "slack.exe"})
        self.assertEqual(rec["recommended_action"], "none")


@unittest.skipUnless(winapi.IS_WINDOWS and HAS_TK, "needs Windows and tkinter")
class CloseAppTests(unittest.TestCase):
    def test_close_app_closes_a_real_window_without_forcing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "dex_close_me.py"
        script.write_text(textwrap.dedent("""
            import tkinter as tk
            root = tk.Tk(); root.geometry("200x80+50+50"); tk.Label(root, text="DEX test").pack()
            root.after(30000, root.destroy)  # safety net
            root.mainloop()
        """), encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(script)])
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        with patch.object(config, "SAFE_TO_CLOSE", {"dex_close_me.py"}), \
             patch.object(config, "CLOSE_WAIT_SEC", 10):
            preview = {"allowed": False}
            for _ in range(50):  # wait for the process to start
                preview = actions.dry_run("close_app", "dex_close_me.py")
                if preview["allowed"]:
                    break
                time.sleep(0.2)
            self.assertTrue(preview["allowed"])
            self.assertIn("never forced", preview["will"])
            time.sleep(2)  # let tkinter show its window
            result = actions._execute("close_app", "dex_close_me.py")
        self.assertRegex(result, r"asked \d+ windows? of dex_close_me\.py to close")
        self.assertNotIn("(s)", result)
        self.assertIn("exited", result)
        self.assertIsNotNone(proc.wait(5))


class RecycleBinTests(unittest.TestCase):
    def test_dry_run_reports_without_deleting(self):
        preview = actions.dry_run("empty_recycle_bin", None)  # real query, never empties
        if winapi.IS_WINDOWS:
            self.assertTrue(preview["allowed"] or "already empty" in preview["will"])
        else:
            self.assertIn("only be emptied on Windows", preview["will"])

    def test_execute_reports_what_was_removed(self):
        with patch.object(winapi, "recycle_bin_info", return_value={"items": 12, "size_mb": 700}), \
             patch.object(winapi, "empty_recycle_bin") as empty:
            result = actions._execute("empty_recycle_bin", None)
        empty.assert_called_once()
        self.assertIn("12 items", result)

    def test_low_disk_recommends_whichever_frees_more(self):
        issue = {"type": "low_disk", "evidence": {"summary": "Only 5% disk free"}}
        with patch.object(winapi, "recycle_bin_info", return_value={"items": 40, "size_mb": 3000}), \
             patch.object(actions, "_old_temp_files", return_value=[("a", 50 * 1024 * 1024)]):
            rec = ai._rules_recommend(issue)
        self.assertEqual(rec["recommended_action"], "empty_recycle_bin")
        self.assertIn("50 MB", rec["alternatives"][0])
        with patch.object(winapi, "recycle_bin_info", return_value={"items": 1, "size_mb": 10}), \
             patch.object(actions, "_old_temp_files", return_value=[("a", 500 * 1024 * 1024)]):
            rec = ai._rules_recommend(issue)
        self.assertEqual(rec["recommended_action"], "clear_temp")


class NetworkProbeTests(TempDb):
    HOSTS = [("blocked.example", 443), ("ok.example", 443)]

    def setUp(self):
        super().setUp()
        self._hosts = patch.object(config, "LATENCY_HOSTS", self.HOSTS)
        self._hosts.start()
        collector._preferred = None

    def tearDown(self):
        self._hosts.stop()
        collector._preferred = None
        super().tearDown()

    def test_blocked_first_host_is_not_counted_as_loss(self):
        with patch.object(collector, "_connect_ms", side_effect=lambda h, p: None if h == "blocked.example" else 20.0):
            latency, loss, detail = collector.measure_latency()
        self.assertEqual((latency, loss, detail["host"]), (20.0, 0.0, "ok.example:443"))

    def test_working_host_is_tried_first_next_time(self):
        calls = []
        def fake(h, p):
            calls.append(h)
            return None if h == "blocked.example" else 20.0
        with patch.object(collector, "_connect_ms", side_effect=fake):
            collector.measure_latency()
            calls.clear()
            collector.measure_latency()
        self.assertNotIn("blocked.example", calls)

    def test_never_reachable_probe_is_unavailable_not_loss(self):
        with patch.object(collector, "_connect_ms", return_value=None):
            latency, loss, detail = collector.measure_latency()
        self.assertEqual((latency, loss), (None, None))
        self.assertIn("unavailable", detail)

    def test_outage_after_earlier_success_is_full_loss(self):
        db.insert_metrics([{"signal_type": "network_latency", "value": 30.0}])
        with patch.object(collector, "_connect_ms", return_value=None):
            latency, loss, _ = collector.measure_latency()
        self.assertEqual((latency, loss), (None, 100.0))

    def test_unavailable_probe_raises_no_network_issue(self):
        rows = [{"ts": db._iso_minutes_ago(i / 12), "signal_type": s, "value": None}
                for i in range(10) for s in ("network_latency", "packet_loss")]
        db.insert_metrics(rows)
        rules.check_network()
        self.assertIsNone(db.active_issue("network_trouble"))

    def test_host_list_parsing(self):
        self.assertEqual(config._hosts("1.1.1.1, intranet.example.com:8443,x"),
                         [("1.1.1.1", 443), ("intranet.example.com", 8443), ("x", 443)])


if __name__ == "__main__":
    unittest.main()
