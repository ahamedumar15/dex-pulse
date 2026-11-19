"""Leak evidence (growing process), high_cpu and long_uptime rules.

Runs with `python -m unittest` or pytest.
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import ai
import collector
import config
import db
import rules
import verify


def _iso(seconds_from_now: float) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB_PATH", Path(self.tmp.name) / "test.db"),
            patch.object(config, "SAMPLE_INTERVAL_SEC", 5),
            patch.object(config, "SUSTAIN_SEC", 30),
            patch.object(config, "CLEAR_SEC", 15),
            patch.object(config, "RAM_WARN_PCT", 90),
            patch.object(config, "RAM_CRIT_PCT", 97),
            patch.object(config, "CPU_HIGH_PCT", 90),
            patch.object(config, "CPU_SUSTAIN_SEC", 60),
            patch.object(config, "LEAK_WINDOW_SEC", 120),
            patch.object(config, "LEAK_MIN_GROWTH_MB", 200),
            patch.object(config, "UPTIME_WARN_DAYS", 7),
        ]
        for p in self.patches:
            p.start()
        db.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        db._initialised = False
        self.tmp.cleanup()

    def _memory(self, seconds: int, ram, procs_at) -> None:
        """One memory reading every 5 s over the last `seconds`; procs_at(i) gives top_processes."""
        rows = []
        steps = seconds // 5
        for i in range(steps):
            rows.append({"ts": _iso(-(seconds - 5 * i) + 1), "signal_type": "memory_usage",
                         "value": ram, "detail": {"top_processes": procs_at(i, steps)}})
        db.insert_metrics(rows)

    def _cpu(self, seconds: int, value: float, hogs) -> None:
        db.insert_metrics([{"ts": _iso(-(seconds - 5 * i) + 1), "signal_type": "cpu_usage", "value": value,
                            "detail": {"top_processes": hogs}} for i in range(seconds // 5)])


def _leak_procs(i, steps):
    """chrome.exe is biggest but flat; leaky.py grows 100 -> ~900 MB."""
    return [{"pid": 10, "name": "chrome.exe", "rss_mb": 3000.0, "mem_pct": 18.0},
            {"pid": 20, "name": "leaky.py", "rss_mb": 100.0 + 800.0 * i / (steps - 1), "mem_pct": 5.0}]


class GrowingProcessTests(DbTestCase):
    def test_growing_process_is_found_even_when_not_the_largest(self):
        self._memory(60, 92, _leak_procs)
        g = rules._growing_process()
        self.assertEqual((g["pid"], g["name"], g["grew_mb"]), (20, "leaky.py", 800))
        self.assertGreater(g["over_sec"], 0)

    def test_small_growth_is_not_reported(self):
        self._memory(60, 92, lambda i, n: [{"pid": 20, "name": "app.exe", "rss_mb": 500.0 + i, "mem_pct": 3.0}])
        self.assertIsNone(rules._growing_process())

    def test_process_that_exited_is_not_reported(self):
        def procs(i, n):
            rows = _leak_procs(i, n)
            return rows if i < n - 1 else rows[:1]  # leaky.py gone from the last snapshot
        self._memory(60, 92, procs)
        self.assertIsNone(rules._growing_process())

    def test_memory_issue_names_the_growing_process_first(self):
        self._memory(60, 92, _leak_procs)
        rules.check_memory()
        ev = db.active_issue("memory_pressure")["evidence"]
        self.assertEqual(ev["growing_process"]["name"], "leaky.py")
        self.assertIn("leaky.py grew by 800 MB", ev["summary"])
        self.assertTrue(ev["likely_factors"][0].startswith("leaky.py grew by 800 MB"))
        self.assertIn("chrome.exe is using the most memory", ev["likely_factors"][1])
        self.assertNotIn("proven", " ".join(ev["likely_factors"]).lower())

    def test_fallback_recommendation_targets_the_growing_safe_process(self):
        self._memory(60, 92, _leak_procs)
        rules.check_memory()
        with patch.object(config, "SAFE_TO_KILL", {"leaky.py"}):  # demo-mode allow-list
            rec = ai._rules_recommend(db.active_issue("memory_pressure"))
        self.assertEqual((rec["recommended_action"], rec["action_target"]), ("end_process", "leaky.py"))
        self.assertIn("keeps using more memory", rec["employee_message"])

    def test_without_demo_list_the_largest_closable_app_is_the_fallback(self):
        self._memory(60, 92, _leak_procs)
        rules.check_memory()
        with patch.object(config, "SAFE_TO_KILL", set()), \
             patch.object(config, "SAFE_TO_CLOSE", {"chrome.exe"}):
            rec = ai._rules_recommend(db.active_issue("memory_pressure"))
        self.assertEqual((rec["recommended_action"], rec["action_target"]), ("close_app", "chrome.exe"))
        self.assertIn("is using a lot of memory", rec["employee_message"])  # not "keeps growing"

    def test_fallback_does_not_end_an_unlisted_growing_process(self):
        self._memory(60, 92, lambda i, n: [{"pid": 30, "name": "slack.exe",
                                            "rss_mb": 1000.0 + 50 * i, "mem_pct": 9.0}])
        rules.check_memory()
        rec = ai._rules_recommend(db.active_issue("memory_pressure"))
        self.assertEqual(rec["recommended_action"], "none")
        self.assertIn("slack.exe keeps using more memory", rec["employee_message"])

    def test_fallback_prefers_a_graceful_close_for_safe_to_close_apps(self):
        self._memory(60, 92, lambda i, n: [{"pid": 30, "name": "chrome.exe",
                                            "rss_mb": 1000.0 + 50 * i, "mem_pct": 9.0}])
        rules.check_memory()
        with patch.object(config, "SAFE_TO_CLOSE", {"chrome.exe"}):
            rec = ai._rules_recommend(db.active_issue("memory_pressure"))
        self.assertEqual((rec["recommended_action"], rec["action_target"]), ("close_app", "chrome.exe"))
        self.assertIn("Closing it", rec["employee_message"])


class HighCpuTests(DbTestCase):
    HOGS = [{"pid": 7, "name": "encoder.exe", "cpu_pct": 70.0}, {"pid": 8, "name": "idle.exe", "cpu_pct": 1.0}]

    def test_sustained_cpu_opens_issue_with_busiest_process(self):
        self._cpu(70, 96, self.HOGS)
        rules.check_cpu()
        issue = db.active_issue("high_cpu")
        self.assertEqual(issue["severity"], "warning")
        self.assertEqual(issue["evidence"]["top_cpu_process"]["name"], "encoder.exe")
        self.assertEqual([h["name"] for h in issue["evidence"]["cpu_hogs"]], ["encoder.exe"])  # <5% dropped

    def test_short_spike_is_ignored(self):
        self._cpu(15, 99, self.HOGS)  # far shorter than CPU_SUSTAIN_SEC
        rules.check_cpu()
        self.assertIsNone(db.active_issue("high_cpu"))

    def test_cpu_issue_clears_when_load_drops(self):
        self._cpu(70, 96, self.HOGS)
        rules.check_cpu()
        with db.connect() as conn:
            conn.execute("DELETE FROM metrics")
        self._cpu(20, 30, [])
        rules.check_cpu()
        self.assertIsNone(db.active_issue("high_cpu"))

    def test_cpu_verdicts(self):
        self.assertEqual(verify.decide("high_cpu", {"samples": 5, "cpu_pct": 97},
                                       {"samples": 5, "cpu_pct": 40})[0], "improved")
        self.assertEqual(verify.decide("high_cpu", {"samples": 5, "cpu_pct": 97},
                                       {"samples": 5, "cpu_pct": 95})[0], "unresolved")


class UptimeTests(DbTestCase):
    def _uptime(self, hours):
        db.insert_metrics([{"ts": _iso(0), "signal_type": "uptime", "value": hours}])

    def test_long_uptime_opens_info_issue_with_no_action(self):
        self._uptime(9 * 24)
        rules.check_uptime()
        issue = db.active_issue("long_uptime")
        self.assertEqual(issue["severity"], "info")
        self.assertIn("9 days", issue["evidence"]["summary"])
        rec = ai._rules_recommend(issue)
        self.assertEqual(rec["recommended_action"], "none")
        self.assertIn("restart", rec["employee_message"].lower())

    def test_restart_clears_it(self):
        self._uptime(9 * 24)
        rules.check_uptime()
        self._uptime(2)
        rules.check_uptime()
        self.assertIsNone(db.active_issue("long_uptime"))

    def test_uptime_does_not_explain_away_employee_feedback(self):
        self._uptime(9 * 24)
        with patch.object(rules, "RULES", [rules.check_uptime]):
            result = rules.check_my_experience("Teams is so slow")
        self.assertEqual([i["type"] for i in result["active_issues"]], ["reported_issue"])


class CollectorTests(unittest.TestCase):
    def test_cpu_is_grouped_by_program_name(self):
        procs = [{"pid": i, "name": "chrome.exe", "cpu_pct": 6.0} for i in range(16)]
        procs += [{"pid": 99, "name": "code.exe", "cpu_pct": 20.0}]
        top = collector._top_cpu_by_name(procs)
        self.assertEqual(top[0], {"name": "chrome.exe", "cpu_pct": 96.0, "processes": 16})
        self.assertEqual(top[1]["name"], "code.exe")

    def test_snapshot_records_cpu_per_process(self):
        collector.collect_snapshot()  # first call primes per-process CPU
        readings = {r["signal_type"]: r for r in collector.collect_snapshot()}
        cpu_top = readings["cpu_usage"]["detail"]["top_processes"]
        self.assertTrue(cpu_top)
        self.assertTrue(all({"name", "cpu_pct", "processes"} <= set(p) for p in cpu_top))
        self.assertTrue(all(0 <= p["cpu_pct"] <= 100 for p in cpu_top))
        self.assertNotIn("system idle process", {p["name"].lower() for p in cpu_top})
        self.assertTrue(all("rss_mb" in p for p in readings["memory_usage"]["detail"]["top_processes"]))


if __name__ == "__main__":
    unittest.main()
