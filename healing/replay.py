from healing.model import Escalate, Execute, Propose, RequestedStep, ToolCall, Verify, Wait


class Replay:
    """CPU-only model fixture; runtime evidence is still collected by the real adapters."""

    def turn(self, context, history=(), response_id=None):
        result = self.choose(context, history)
        response_id = f"replay:{context['incident_id']}:{len(history)}"
        original = None
        if isinstance(result, ToolCall):
            import json

            original = {
                "type": "function_call",
                "call_id": result.call_id,
                "name": result.name,
                "arguments": json.dumps(result.arguments),
            }
        return result, response_id, original

    def choose(self, context, history):
        status, trigger = context["status"], context["trigger"]
        next_step = context.get("next_step")
        if status in {"approved", "executing"} and next_step:
            return Execute(kind="execute", **next_step)
        if trigger == "step_complete" or status == "verifying":
            return Verify(kind="verify")
        if status == "awaiting_approval" and trigger != "alert_resolved":
            return Wait(kind="wait")
        asset = context.get("asset")
        if not asset:
            return Escalate(
                kind="escalate", reason="Identify the affected asset with the environment on-call."
            )
        if context["reason"] in {
            "operator_rejected",
            "operator_paused",
            "shadow_mode",
            "expired_approval",
            "verification_failed",
            "unknown_outcome",
        }:
            return Escalate(
                kind="escalate", reason="Review the recorded evidence with the owning on-call."
            )
        sequence = [
            ("read_health", asset),
            ("read_dependencies", asset),
            ("read_revision", asset),
            ("lookup_runbook", asset),
        ]
        calls = [item for item in history if item["type"] == "function_call"]
        if len(calls) < len(sequence):
            name, target = sequence[len(calls)]
            return ToolCall(
                call_id=f"fixture-{len(calls) + 1}", name=name, arguments={"asset_id": target}
            )
        latest = context["signals"]
        health = latest.get(asset, {})
        upstream = [
            name
            for name, item in latest.items()
            if name != asset and item.get("health") != "healthy"
        ]
        if status == "awaiting_approval":
            return Verify(kind="verify") if health.get("health") == "healthy" else Wait(kind="wait")
        if "database" in upstream or health.get("cause") == "database":
            return Escalate(
                kind="escalate",
                reason="Database on-call should restore workload connectivity and retest an order.",
            )
        if "inventory" in upstream and latest["inventory"].get("cause") == "local":
            return self.propose(
                "inventory", "restart_inventory", "Inventory is failing independently of Orders."
            )
        if not health or upstream:
            return Escalate(
                kind="escalate",
                reason="Collect missing dependency evidence with the asset on-call.",
            )
        if asset == "orders" and health.get("configuration") == "broken":
            return self.propose(
                asset, "restore_orders", "Restore the registered compatible stable configuration."
            )
        if health.get("health") == "failed" and health.get("cause") == "local":
            operation = {"orders": "restart_orders", "inventory": "restart_inventory"}.get(asset)
            if operation:
                return self.propose(asset, operation, "The service reports a local failure.")
        if health.get("health") == "healthy":
            return Verify(kind="verify")
        return Escalate(
            kind="escalate", reason="Inspect the service with its registered on-call team."
        )

    @staticmethod
    def propose(target, operation, summary):
        return Propose(
            kind="propose",
            summary=summary,
            steps=[RequestedStep(target=target, operation=operation)],
        )
