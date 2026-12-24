import argparse
import json
from functools import partial
from secrets import token_hex
from uuid import uuid4

import httpx

from healing.adapters import Reads, Unavailable
from healing.catalog import lab_assets
from healing.config import settings
from healing.db import Asset
from healing.model import ModelFailure, OpenClaw, ToolCall
from healing.postgres_monitor import ASSET_ID

READ_INSTRUCTIONS = "For this read-only smoke test, call read_health for the requested asset."
ECHO_INSTRUCTIONS = """The read_health tool has finished. From its result, copy the values
of nonce and health exactly. Return only one JSON object with three keys: kind, nonce, health.
Set kind to "wait". Start your reply with { and end it with }. Use no Markdown and call no tools."""


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ModelFailure("invalid_smoke_response")
    return obj


def reject_json_constant(_):
    raise ModelFailure("invalid_smoke_json")


def validate_echo(text, *, nonce, health):
    try:
        echo = json.loads(
            text, object_pairs_hook=unique_fields, parse_constant=reject_json_constant
        )
    except (ValueError, RecursionError) as exc:
        raise ModelFailure("invalid_smoke_json") from exc
    if (
        not isinstance(echo, dict)
        or echo.keys() != {"kind", "nonce", "health"}
        or echo["kind"] != "wait"
    ):
        raise ModelFailure("invalid_smoke_response")
    if echo["nonce"] != nonce:
        raise ModelFailure("wrong_smoke_nonce")
    if echo["health"] != health:
        raise ModelFailure("wrong_smoke_health")
    return echo


def roundtrip(model, reads, asset):
    context = {"incident_id": f"live-smoke-{uuid4().hex}", "asset": asset.id}
    call, response_id, item = model.turn(
        context, required="read_health", instructions=READ_INSTRUCTIONS
    )
    if not isinstance(call, ToolCall) or call.arguments != {"asset_id": asset.id}:
        raise ModelFailure("unexpected_smoke_health_read")
    signal = reads.signal(asset).model_dump(mode="json")
    if signal["health"] != "healthy":
        raise ModelFailure("smoke_asset_unhealthy")
    nonce = token_hex(16)
    output = {
        "type": "function_call_output",
        "call_id": call.call_id,
        "output": json.dumps({**signal, "nonce": nonce}),
    }
    result, _, _ = model.turn(
        context,
        (item, output),
        response_id,
        instructions=ECHO_INSTRUCTIONS,
        final_response_validator=partial(validate_echo, nonce=nonce, health=signal["health"]),
    )
    return {
        "call_id": call.call_id,
        "typed_read": signal,
        "continuation": {
            "kind": result["kind"],
            "health": result["health"],
            "nonce_verified": True,
        },
    }


def main():
    parser = argparse.ArgumentParser(description="Verify a live typed tool roundtrip in the lab.")
    parser.add_argument("--asset", choices=("orders", ASSET_ID), default="orders")
    args = parser.parse_args()
    config = settings()
    if config.mode != "live" or config.environment != "lab":
        raise SystemExit("live smoke requires SH_MODE=live and SH_ENVIRONMENT=lab")
    entry = next((item for item in lab_assets(config) if item.id == args.asset), None)
    if not entry:
        raise SystemExit("database smoke requires SH_BUILD_DB_MONITOR_ENABLED=true")

    model = OpenClaw(config)
    headers = {"Authorization": "Bearer " + config.vllm_key.get_secret_value()}
    try:
        gateway = model.http.get(config.gateway_url.rstrip("/") + "/health")
        gateway.raise_for_status()
    except httpx.HTTPError as exc:
        raise SystemExit(
            f"Live smoke blocked at dedicated gateway /health ({type(exc).__name__})."
        ) from None
    try:
        catalog = model.http.get(config.vllm_url.rstrip("/") + "/models", headers=headers)
        catalog.raise_for_status()
        data = catalog.json()["data"]
        if not isinstance(data, list):
            raise TypeError
        served_ids = {item["id"] for item in data}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"Live smoke blocked at vLLM /models ({type(exc).__name__}).") from None
    checkpoint = config.model_id.removeprefix("vllm/")
    if checkpoint not in served_ids:
        raise SystemExit("Configured checkpoint is absent from vLLM /models.")

    asset = Asset(**entry.model_dump(exclude={"dependencies"}), environment="lab")
    try:
        result = roundtrip(model, Reads(config), asset)
    except ModelFailure as exc:
        if exc.reason == "model_unavailable":
            cause = exc.__cause__
            detail = (
                f"HTTP {cause.response.status_code}"
                if isinstance(cause, httpx.HTTPStatusError)
                else type(cause).__name__
            )
            raise SystemExit(f"Live smoke gateway error for {asset.id} ({detail}).") from None
        raise SystemExit(f"Live smoke failed for {asset.id} ({exc.reason}).") from None
    except Unavailable as exc:
        raise SystemExit(f"Live smoke health read unavailable for {asset.id} ({exc}).") from None
    print(json.dumps({"mode": "live", "checkpoint": checkpoint, **result}))


if __name__ == "__main__":
    main()
