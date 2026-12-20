import json

import httpx
import pytest

from healing.config import Settings
from healing.model import ModelFailure, OpenClaw, ToolCall, Wait


def test_typed_gateway_roundtrip():
    outgoing = []

    def handle(request):
        outgoing.append(json.loads(request.content))
        assert request.url.path == "/v1/responses"
        assert request.headers["x-openclaw-model"] == "vllm/Qwen/Qwen3.5-9B"
        if len(outgoing) == 1:
            item = {
                "type": "function_call",
                "name": "read_health",
                "call_id": "call_1",
                "arguments": '{"asset_id":"orders"}',
            }
        else:
            item = {
                "type": "message",
                "content": [{"type": "output_text", "text": '{"kind":"wait"}'}],
            }
        return httpx.Response(200, json={"status": "completed", "id": "resp_1", "output": [item]})

    adapter = OpenClaw(
        Settings(gateway_token="fixture"), httpx.Client(transport=httpx.MockTransport(handle))
    )
    context = {"incident_id": "test"}
    call, response_id, item = adapter.turn(context)
    assert isinstance(call, ToolCall)
    output = {"type": "function_call_output", "call_id": call.call_id, "output": "{}"}
    assert isinstance(adapter.turn(context, (item, output), response_id)[0], Wait)
    assert outgoing[1]["previous_response_id"] == response_id
    assert outgoing[1]["input"] == [output]


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("timeout", "model_unavailable"),
        ("command", "unsupported_tool"),
        ("malformed", "invalid_model_output"),
    ],
)
def test_model_errors_are_structured(mode, reason):
    def handle(request):
        if mode == "timeout":
            raise httpx.ReadTimeout("fixture timeout")
        item = {
            "type": "function_call",
            "name": "shell" if mode == "command" else "read_health",
            "call_id": "call_1",
            "arguments": '{"command":"uname"}',
        }
        return httpx.Response(200, json={"status": "completed", "id": "resp_1", "output": [item]})

    adapter = OpenClaw(Settings(), httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(ModelFailure, match=reason):
        adapter.turn({"incident_id": "test"})
