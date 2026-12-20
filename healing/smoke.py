import json

import httpx

from healing.adapters import Reads
from healing.catalog import LAB
from healing.config import settings
from healing.db import Asset
from healing.model import OpenClaw, ToolCall


def main():
    config = settings()
    if config.mode != "live":
        raise SystemExit("live smoke requires SH_MODE=live")
    model = OpenClaw(config)
    headers = {"Authorization": "Bearer " + config.vllm_key.get_secret_value()}
    try:
        catalog = model.http.get(config.vllm_url.rstrip("/") + "/models", headers=headers)
        catalog.raise_for_status()
    except httpx.HTTPError as exc:
        raise SystemExit(
            f"Live smoke blocked: vLLM model catalog unavailable ({type(exc).__name__})."
        ) from exc
    checkpoint = config.model_id.removeprefix("vllm/")
    if checkpoint not in {item["id"] for item in catalog.json()["data"]}:
        raise SystemExit("configured checkpoint is absent from vLLM /models")
    context = {
        "incident_id": "live-smoke",
        "asset": "orders",
        "task": "Call read_health exactly once for the orders asset.",
    }
    call, response_id, item = model.turn(context, required="read_health")
    if not isinstance(call, ToolCall) or call.arguments != {"asset_id": "orders"}:
        raise SystemExit("gateway did not return the expected typed Orders read")
    asset = Asset(**LAB[0].model_dump(exclude={"dependencies"}), environment="lab")
    signal = Reads(config).signal(asset).model_dump()
    output = {"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(signal)}
    context["task"] = 'Acknowledge the observation with {"kind":"wait"}.'
    result, _, _ = model.turn(context, (item, output), response_id)
    print(
        json.dumps(
            {
                "mode": "live",
                "checkpoint": checkpoint,
                "call_id": call.call_id,
                "typed_read": signal,
                "continuation": result.model_dump(),
            }
        )
    )


if __name__ == "__main__":
    main()
