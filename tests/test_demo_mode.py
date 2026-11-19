"""Demo mode (DEX_DEMO=1) gates every demo-only piece; production never fakes a signal.

Runs with `python -m unittest` or pytest. The defaults are checked in a fresh Python
process, because config reads the environment once at import.
"""
import json
import os
import subprocess
import sys
import tempfile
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
import timing

ROOT = Path(__file__).resolve().parent.parent

PROBE = """
import json, config, ai
print(json.dumps({
    "demo": config.DEMO_MODE,
    "safe_to_kill": sorted(config.SAFE_TO_KILL),
    "simulate_app": config.SIMULATE_APP,
    "calendar": str(config.CALENDAR_PATH) if config.CALENDAR_PATH else None,
    "actions": list(ai.allowed_actions()),
    "prompt_has_sim": "simulated_restart_app" in ai.recommend_system(),
    "schema_actions": ai.recommend_schema()["properties"]["recommended_action"]["enum"],
}))
"""


def _defaults(demo: str | None) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("DEX_") and k != "ANTHROPIC_API_KEY"}
    env["DEX_DEMO"] = demo if demo is not None else ""  # set even when "off", so a local .env can't win
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=60, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


class DefaultsTests(unittest.TestCase):
    def test_production_defaults_have_no_demo_pieces(self):
        d = _defaults(None)
        self.assertFalse(d["demo"])
        self.assertEqual(d["safe_to_kill"], [])
        self.assertFalse(d["simulate_app"])
        self.assertIsNone(d["calendar"])
        self.assertNotIn("simulated_restart_app", d["actions"])
        self.assertNotIn("simulated_restart_app", d["schema_actions"])
        self.assertFalse(d["prompt_has_sim"])

    def test_demo_mode_turns_them_on(self):
        d = _defaults("1")
        self.assertTrue(d["demo"])
        self.assertEqual(d["safe_to_kill"], ["leaky.py"])
        self.assertTrue(d["simulate_app"])
        self.assertTrue(d["calendar"].endswith("calendar.json"))
        self.assertIn("simulated_restart_app", d["actions"])
        self.assertTrue(d["prompt_has_sim"])

    def test_other_values_do_not_enable_demo(self):
        self.assertFalse(_defaults("0")["demo"])
        self.assertFalse(_defaults("")["demo"])


class PreflightTests(unittest.TestCase):
    def test_leaky_on_the_allow_list_fails_outside_demo_mode(self):
        with patch.object(config, "DEMO_MODE", False), patch.object(config, "SAFE_TO_KILL", {"leaky.py"}):
            self.assertIn("demo-only processes", {n for n, _ in preflight.failures()})
        with patch.object(config, "DEMO_MODE", True), patch.object(config, "SAFE_TO_KILL", {"leaky.py"}):
            self.assertNotIn("demo-only processes", {n for n, _ in preflight.failures()})

    def test_empty_force_end_list_is_fine(self):
        with patch.object(config, "SAFE_TO_KILL", set()):
            self.assertNotIn("safe process allow-list", {n for n, _ in preflight.failures()})

    def test_claude_cli_backend_fails_outside_demo_mode(self):
        with patch.object(config, "DEMO_MODE", False), patch.object(config, "AI_BACKEND", "claude_cli"):
            self.assertIn("AI backend setting", {n for n, _ in preflight.failures()})
            self.assertEqual(ai.backend_name(), "rules")  # never falls through to the CLI


class BackendTests(unittest.TestCase):
    def _auto(self, demo: bool) -> str:
        with patch.object(config, "DEMO_MODE", demo), patch.object(config, "AI_BACKEND", "auto"), \
             patch.object(ai, "_api_key_configured", return_value=False), \
             patch.object(ai, "_wif_configured", return_value=False), \
             patch.object(ai, "_cli_path", return_value="C:/fake/claude.exe"):
            return ai.backend_name()

    def test_claude_code_cli_is_only_auto_selected_in_demo_mode(self):
        self.assertEqual(self._auto(False), "rules")
        self.assertEqual(self._auto(True), "claude_cli")


class SignalTests(unittest.TestCase):
    def test_app_response_is_unavailable_not_faked_in_production(self):
        with patch.object(config, "SIMULATE_APP", False):
            r = {x["signal_type"]: x for x in collector.collect_snapshot()}["app_response_time"]
        self.assertIsNone(r["value"])
        self.assertIn("unavailable", r["detail"])
        self.assertNotEqual(r["source"], "app-probe-simulated")

    def test_app_response_is_simulated_and_labelled_in_demo_mode(self):
        with patch.object(config, "SIMULATE_APP", True):
            r = {x["signal_type"]: x for x in collector.collect_snapshot()}["app_response_time"]
        self.assertIsNotNone(r["value"])
        self.assertTrue(r["detail"]["simulated"])


class ProductionBehaviourTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = [patch.object(config, "DB_PATH", Path(self.tmp.name) / "t.db"),
                  patch.object(config, "DEMO_MODE", False), patch.object(config, "SIMULATE_APP", False),
                  patch.object(config, "CALENDAR_PATH", None)]
        for p in self.p:
            p.start()
        db.init_db()

    def tearDown(self):
        for p in reversed(self.p):
            p.stop()
        db._initialised = False
        self.tmp.cleanup()

    def test_no_slow_app_issue_without_a_real_signal(self):
        db.insert_metrics([{"ts": db._iso_minutes_ago(i / 12), "signal_type": "app_response_time", "value": None}
                           for i in range(10)])
        rules.check_slow_app()
        self.assertIsNone(db.active_issue("slow_app"))

    def test_validator_drops_the_simulated_restart(self):
        rec = ai.validate({"recommended_action": "simulated_restart_app", "action_target": None})
        self.assertEqual(rec["recommended_action"], "none")

    def test_fallback_never_suggests_the_simulated_restart(self):
        rec = ai._rules_recommend({"type": "slow_app", "evidence": {"summary": "x", "likely_factors": []}})
        self.assertEqual(rec["recommended_action"], "none")

    def test_no_calendar_means_never_busy_and_demo_meeting_refused(self):
        status = timing.calendar_status()
        self.assertFalse(status["configured"])
        self.assertFalse(status["busy_now"])
        with self.assertRaises(RuntimeError):
            timing.start_demo_meeting()
        with self.assertRaises(RuntimeError):
            timing.end_meeting_now()
        self.assertEqual(timing.decide({"severity": "warning", "type": "memory_pressure"})[0], "ask_now")

    def test_approve_cannot_run_a_demo_action(self):
        issue_id = db.create_issue("slow_app", "warning", {"summary": "x"})
        db.update_issue(issue_id, ai_summary={"recommendation": {
            "recommended_action": "simulated_restart_app", "action_target": None}})
        res = actions.approve(issue_id, approver="test")
        self.assertFalse(res["executed"])
        self.assertIn("not an allowed action", res["reason"])


if __name__ == "__main__":
    unittest.main()
