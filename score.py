"""Explainable experience score (prototype assumptions, not an industry standard).

Each component starts at 100 and loses points for every active issue in it:
warning -40, critical -70, info -15 (floor 0). The overall score is a weighted
average of the components. Weights and penalties are visible in the UI.
"""
import db

PENALTY = {"critical": 70, "warning": 40, "info": 15}
WEIGHTS = {"Device": 0.35, "Apps": 0.30, "Network": 0.20, "Your feedback": 0.15}
COMPONENT_OF = {
    "memory_pressure": "Device",
    "low_disk": "Device",
    "high_cpu": "Device",
    "long_uptime": "Device",
    "slow_app": "Apps",
    "network_trouble": "Network",
    "reported_issue": "Your feedback",
}


def experience_score() -> dict:
    components = {name: 100 for name in WEIGHTS}
    reasons = {name: [] for name in WEIGHTS}
    for issue in db.list_issues(since_minutes=240, statuses=db.ACTIVE_STATUSES):
        comp = COMPONENT_OF.get(issue["type"])
        if comp:
            components[comp] = max(0, components[comp] - PENALTY.get(issue["severity"], 0))
            reasons[comp].append(f"{issue['type'].replace('_', ' ')} ({issue['severity']})")
    overall = round(sum(components[c] * w for c, w in WEIGHTS.items()))
    return {"overall": overall, "components": components, "reasons": reasons,
            "weights": WEIGHTS, "penalties": PENALTY}
