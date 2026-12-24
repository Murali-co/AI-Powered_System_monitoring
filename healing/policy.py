from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Operation:
    target: str
    impact: str
    high_impact: bool = False


OPERATIONS = {
    "restart_orders": Operation("orders", "Single Orders instance restarts"),
    "restore_orders": Operation(
        "orders", "Switch Orders to its compatible stable configuration", high_impact=True
    ),
    "restart_inventory": Operation("inventory", "Single Inventory instance restarts"),
}


class Blocked(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def authorization(
    *,
    approved,
    allowlisted,
    expires_at,
    expected_revision,
    observed_revision,
    dependencies,
    at,
    max_age,
):
    if not approved:
        return "approval_required"
    if not allowlisted:
        return "operation_disabled"
    if expires_at <= at:
        return "expired_approval"
    if observed_revision is None:
        return "missing_evidence"
    if observed_revision != expected_revision:
        return "target_revision_changed"
    for requirement, observation in dependencies:
        if not observation or observation.get("health") == "unknown":
            return "missing_required_dependency_evidence"
        observed = datetime.fromisoformat(observation["collected_at"])
        age = (at - observed).total_seconds()
        if age < 0 or age > max_age:
            return "stale_dependency_evidence"
        if observation["health"] != requirement["health"]:
            return "dependency_drift"
        if observation["configuration"] != requirement["configuration"]:
            return "dependency_drift"
    return None


def recovery(samples, interval):
    if len(samples) < 3:
        return False
    last = samples[-3:]
    measures = ("symptom_ok", "functional_ok", "fix_ok", "dependencies_ok")
    return all(all(sample[key] for key in measures) for sample in last) and all(
        (later["collected_at"] - earlier["collected_at"]).total_seconds() >= interval * 0.9
        for earlier, later in zip(last, last[1:])
    )
