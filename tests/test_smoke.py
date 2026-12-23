import json
import re

import httpx
import pytest

from healing.adapters import Reads
from healing.config import Settings
from healing.db import Asset
from healing.model import ModelFailure, OpenClaw
from healing.smoke import roundtrip


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("echo", None),
        ("wrong_nonce", "wrong_smoke_nonce"),
        ("repeat_read_health", "repeated_tool_call"),
        ("invalid_json", "invalid_smoke_json"),
        ("wrong_health", "wrong_smoke_health"),
        ("extra_field", "invalid_smoke_response"),
        ("duplicate_key", "invalid_smoke_response"),
        ("gateway_400", "model_unavailable"),
        ("gateway_500", "model_unavailable"),
    ],
)
def test_live_smoke_validates_the_correlated_result(scenario, error):
    requests = []
    nonces = []
    tool = {
        "type": "function_call",
        "name": "read_health",
        "call_id": "original-health-call",
        "arguments": '{"asset_id":"orders"}',
    }

    def gateway(request):
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) % 2:
            assert payload["tool_choice"] == {"type": "function", "name": "read_health"}
            assert "previous_response_id" not in payload
            return httpx.Response(
                200, json={"status": "completed", "id": "first", "output": [tool]}
            )

        assert payload["previous_response_id"] == "first"
        assert "tool_choice" not in payload
        assert payload["instructions"] != requests[-2]["instructions"]
        assert 'Set kind to "wait"' in payload["instructions"]
        [output] = payload.pop("input")
        assert output["type"] == "function_call_output"
        assert output["call_id"] == tool["call_id"]
        observation = json.loads(output["output"])
        assert observation["asset_id"] == "orders" and observation["health"] == "healthy"
        nonce = observation["nonce"]
        assert re.fullmatch(r"[0-9a-f]{32}", nonce)
        assert nonce not in json.dumps(requests[-2])
        assert nonce not in json.dumps(payload)
        assert nonce not in nonces
        nonces.append(nonce)

        if scenario.startswith("gateway_"):
            return httpx.Response(int(scenario.removeprefix("gateway_")))
        if scenario == "repeat_read_health":
            item = tool
        else:
            echo = {"kind": "wait", "nonce": nonce, "health": observation["health"]}
            if scenario == "wrong_nonce":
                echo["nonce"] = "nonce-from-another-run"
            elif scenario == "wrong_health":
                echo["health"] = "degraded"
            elif scenario == "extra_field":
                echo["extra"] = True
            text = json.dumps(echo)
            if scenario == "invalid_json":
                text = f"```json\n{text}\n```"
            elif scenario == "duplicate_key":
                text = text.replace('{"kind":', '{"kind": "verify", "kind":', 1)
            item = {"type": "message", "content": [{"type": "output_text", "text": text}]}
        return httpx.Response(200, json={"status": "completed", "id": "second", "output": [item]})

    def read(request):
        assert request.url.path == "/signals/orders"
        return httpx.Response(200, json={"asset_id": "orders", "health": "healthy", "revision": 7})

    config = Settings(gateway_token="fixture")
    asset = Asset(id="orders", service="orders", environment="lab", kind="application")
    with (
        httpx.Client(transport=httpx.MockTransport(gateway)) as gateway_http,
        httpx.Client(transport=httpx.MockTransport(read)) as read_http,
    ):
        model = OpenClaw(config, gateway_http)
        reads = Reads(config, read_http)
        if error:
            with pytest.raises(ModelFailure, match=f"^{error}$") as caught:
                roundtrip(model, reads, asset)
            if scenario.startswith("gateway_"):
                assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)
            assert len(requests) == 2
        else:
            for _ in range(2):
                result = roundtrip(model, reads, asset)
                assert result["call_id"] == tool["call_id"]
                assert result["typed_read"]["revision"] == 7
                assert result["continuation"] == {
                    "kind": "wait",
                    "health": "healthy",
                    "nonce_verified": True,
                }
                assert nonces[-1] not in json.dumps(result)
            assert len(requests) == 4
