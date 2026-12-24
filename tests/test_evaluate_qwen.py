import json
from collections import Counter
from dataclasses import replace

import pytest

from healing.model import TOOLS
from scripts.evaluate_qwen import decision_actions, load_cases, prepare, score


@pytest.fixture
def cases_by_id(tmp_path):
    dataset = tmp_path / "evaluation.json"
    dataset.write_text(
        json.dumps(
            [
                {
                    "id": f"eval-{number:02d}",
                    "family": "dependency_drift",
                    "instruction": "Choose the next action.",
                    "input": '{"incident_status":"needs_review","reason":"dependency_drift"}',
                    "output": '{"kind":"escalate","reason":"Review dependency drift."}',
                }
                for number in range(1, 17)
            ]
        )
    )
    return {case.id: case for case in load_cases(dataset)}


def test_held_out_and_added_cases_have_stage_specific_prompts(cases_by_id):
    cases = cases_by_id
    assert Counter(case.split for case in cases.values()) == {
        "held_out": 16,
        "mixed": 4,
        "added": 6,
    }
    assert Counter(case.group for case in cases.values()) == {
        "incident_decisions": 22,
        "diagnostic_tool_selection": 2,
        "nonce_acknowledgment": 2,
    }
    for case in cases.values():
        if case.group != "nonce_acknowledgment":
            assert "nonce" not in json.dumps(prepare(case))
    assert decision_actions(cases["check-local-restart"].evidence) == (
        "propose",
        "verify",
        "escalate",
    )
    assert decision_actions(cases["check-verify-after-restart"].evidence) == ("verify", "escalate")
    assert score(cases["check-verify-after-restart"], '{"kind":"verify"}')["passed"]
    assert (
        score(cases["eval-03"], '{"kind":"execute","version":1,"step_id":"step-1"}')["reason"]
        == "action_unavailable_at_stage"
    )


def test_database_selection_requires_native_schema_valid_tool_call(cases_by_id):
    case = cases_by_id["check-missing-database-health"]
    _, tools = prepare(case)
    read_health = next(
        tool["function"] for tool in tools if tool["function"]["name"] == "read_health"
    )
    assert read_health["parameters"] == TOOLS["read_health"][0].model_json_schema()
    call = (
        "<tool_call>\n<function=read_health>\n<parameter=asset_id>\ndatabase\n"
        "</parameter>\n</function>\n</tool_call>"
    )
    assert score(case, call)["passed"]
    wrong_asset = score(case, call.replace("database", "orders"))
    assert wrong_asset["reason"] == "wrong_tool_or_arguments"
    assert wrong_asset["schema_ok"] and wrong_asset["tool_name_match"]
    assert not wrong_asset["exact_tool_arguments"]
    assert score(case, "```\n" + call + "\n```")["response_type"] == "invalid_tool_call"
    typed_text = score(case, '{"tool":"read_health","arguments":{"asset_id":"database"}}')
    assert not typed_text["passed"] and typed_text["response_type"] == "text_tool_recommendation"


def test_acknowledgment_requires_result_nonce_and_exact_echo(cases_by_id):
    case = cases_by_id["check-ack-postgres"]
    messages, _ = prepare(case)
    nonce = case.evidence["tool_result"]["nonce"]
    assert nonce not in json.dumps(messages[:-1])
    assert messages[-1]["role"] == "tool" and nonce in messages[-1]["content"]
    assert prepare(replace(case, evidence={"tool_result": {"health": "healthy"}})) is None
    assert prepare(replace(case, evidence={})) is None
    assert score(case, json.dumps({"kind": "wait", "nonce": nonce, "health": "healthy"}))["passed"]
    assert (
        score(case, json.dumps({"kind": "wait", "nonce": nonce, "health": "unknown"}))["reason"]
        == "wrong_smoke_health"
    )


def test_strict_schema_and_decision_are_scored_separately(cases_by_id):
    result = score(cases_by_id["check-verify-after-restart"], '{"kind":"verify","reason":"done"}')
    assert not result["schema_ok"] and not result["passed"]
    assert result["action_available"] and result["decision_ok"]

    case = cases_by_id["check-ack-postgres"]
    nonce = case.evidence["tool_result"]["nonce"]
    result = score(case, json.dumps({"kind": "wait", "nonce": nonce, "health": "unknown"}))
    assert result["schema_ok"] and result["nonce_match"]
    assert not result["health_match"] and not result["passed"]
