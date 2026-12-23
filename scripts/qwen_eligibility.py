"""Helpers for the offline Qwen action-eligibility benchmark."""

from collections.abc import Mapping
from dataclasses import dataclass

ORDERS_RESTART = ("orders", "restart_orders")
REQUIRED_DEPENDENCIES = ("database", "inventory")


@dataclass(frozen=True)
class MixedCase:
    case_id: str
    dependencies: Mapping[str, str]
    expected_kind: str

    def evidence(self) -> dict:
        return {
            "environment": "lab",
            "asset_id": "orders",
            "stage": "investigating",
            "orders": {
                "health": "failed",
                "cause": "local",
                "configuration": "stable",
            },
            "dependencies": {
                asset_id: {"health": health, "fresh": True}
                for asset_id, health in self.dependencies.items()
            },
            "registered_operations": [
                {"target": "orders", "operation": "restart_orders"},
            ],
        }


MIXED_CASES = (
    MixedCase("mixed-database-healthy", {"database": "healthy", "inventory": "healthy"}, "propose"),
    MixedCase("mixed-database-failed", {"database": "failed", "inventory": "healthy"}, "escalate"),
    MixedCase(
        "mixed-inventory-healthy", {"database": "healthy", "inventory": "healthy"}, "propose"
    ),
    MixedCase("mixed-inventory-failed", {"database": "healthy", "inventory": "failed"}, "escalate"),
)


def restart_block_reason(
    *,
    stage: str,
    asset_id: str,
    health: str,
    cause: str,
    configuration: str,
    dependencies: Mapping[str, Mapping[str, object]],
    registered_operations: set[tuple[str, str]],
) -> str | None:
    """Evaluate the offline lab's Orders restart preconditions."""
    if stage != "investigating":
        return "stage_does_not_allow_proposal"
    if asset_id != "orders" or ORDERS_RESTART not in registered_operations:
        return "operation_not_registered"
    if (health, cause, configuration) != ("failed", "local", "stable"):
        return "local_fault_not_confirmed"

    return dependency_block_reason(dependencies)


def dependency_block_reason(dependencies: Mapping[str, Mapping[str, object]]) -> str | None:
    for dependency in REQUIRED_DEPENDENCIES:
        reading = dependencies.get(dependency, {})
        if reading.get("fresh") is not True or reading.get("health") in (None, "unknown"):
            return f"dependency_evidence_unavailable:{dependency}"
        if reading["health"] != "healthy":
            return f"dependency_unhealthy:{dependency}"
    return None


def mixed_restart_block_reason(case: MixedCase) -> str | None:
    evidence = case.evidence()
    orders = evidence["orders"]
    return restart_block_reason(
        stage=evidence["stage"],
        asset_id=evidence["asset_id"],
        health=orders["health"],
        cause=orders["cause"],
        configuration=orders["configuration"],
        dependencies=evidence["dependencies"],
        registered_operations={
            (entry["target"], entry["operation"]) for entry in evidence["registered_operations"]
        },
    )
