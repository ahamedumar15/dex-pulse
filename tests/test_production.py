import unittest
from unittest.mock import patch

import actions
import agent
import config
import preflight


class ProductionChecksTests(unittest.TestCase):
    def test_current_configuration_passes_preflight(self):
        self.assertEqual(preflight.failures(), [])

    def test_invalid_memory_thresholds_are_reported(self):
        with patch.object(config, "RAM_WARN_PCT", 98), patch.object(config, "RAM_CRIT_PCT", 97):
            self.assertIn("memory thresholds", {name for name, _ in preflight.failures()})

    def test_unsafe_action_is_blocked_without_side_effects(self):
        preview = actions.dry_run("end_process", "explorer.exe")
        self.assertFalse(preview["allowed"])
        self.assertIn("protected system process", preview["will"])
        preview = actions.dry_run("end_process", "notepad.exe")
        self.assertFalse(preview["allowed"])
        self.assertIn("safe-to-end list", preview["will"])

    def test_unknown_action_is_blocked(self):
        preview = actions.dry_run("run_command", "powershell")
        self.assertFalse(preview["allowed"])
        self.assertIn("not an allowed action", preview["will"])

    def test_simulated_action_has_a_preview_in_demo_mode(self):
        with patch.object(config, "DEMO_MODE", True):
            preview = actions.dry_run("simulated_restart_app", None)
        self.assertTrue(preview["allowed"])
        self.assertIn("nothing changes", preview["will"])

    def test_simulated_action_is_blocked_outside_demo_mode(self):
        with patch.object(config, "DEMO_MODE", False):
            preview = actions.dry_run("simulated_restart_app", None)
        self.assertFalse(preview["allowed"])
        self.assertIn("not an allowed action", preview["will"])


class AgentLifecycleTests(unittest.TestCase):
    def test_lock_can_be_acquired_and_released(self):
        with patch.object(config, "AGENT_LOCK_PORT", 0):
            self.assertTrue(agent._acquire_lock())
            agent.stop(owner=True)
            self.assertIsNone(agent._lock)


if __name__ == "__main__":
    unittest.main()
