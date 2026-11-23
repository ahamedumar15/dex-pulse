"""Run DEX Pulse in the terminal: background monitor + rules engine.

    python run_agent.py

Prints a reading every interval and announces issues when they open,
escalate or clear. The dashboard (Feature 4) will replace this view.
"""
import logging
import time

import agent
import ai
import config
import db


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)-12s %(message)s",
                        datefmt="%H:%M:%S")

    def print_reading(readings):
        v = {r["signal_type"]: r["value"] for r in readings}
        app = f"{config.SIM_APP_NAME} {v['app_response_time']} s (sim)  " if config.SIMULATE_APP else ""
        print(f"  RAM {v['memory_usage']:5.1f}%  CPU {v['cpu_usage']:5.1f}%  {app}"
              f"latency {v['network_latency']} ms  disk free {v['disk_free']}%")

    m, owner = agent.start(extra_listeners=[print_reading], role="terminal agent")
    if not owner:
        print(f"DEX Pulse is already monitoring in {agent.monitor_location()}. Exiting.")
        return
    mode = "  [DEMO MODE]" if config.DEMO_MODE else ""
    print(f"DEX Pulse running on {config.DEVICE_ID} (AI: {ai.status()['label']}).{mode} Ctrl+C to stop.")
    print("Use `python act.py list` / `show N` / `approve N` in another terminal.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nOpen issues:")
        for issue in db.list_issues(since_minutes=120, statuses=db.ACTIVE_STATUSES):
            print(f"  #{issue['id']} {issue['type']} ({issue['severity']}): {issue['evidence']['summary']}")
    finally:
        agent.stop(m, owner)


if __name__ == "__main__":
    main()
