import json
from collections import Counter
from dataclasses import replace

import pytest

from scripts.evaluate_qwen import (
    Case,
    load_cases,
    offered_actions,
    operation_blocks,
    prepare,
    score,
)
from scripts.qwen_eligibility import (
    MIXED_CASES,
    ORDERS_RESTART,
    mixed_restart_block_reason,
    restart_block_reason,
)

RESTART = {
    "kind": "propose",
    "summary": "Review restart of the local Orders fault.",
    "steps": [{"target": "orders", "operation": "restart_orders"}],
}
ESCALATION = {"kind": "escalate", "reason": "Review current evidence with the on-call."}


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    tuple(
        zip(
            MIXED_CASES,
            (None, "dependency_unhealthy:database", None, "dependency_unhealthy:inventory"),
            strict=True,
        )
    ),
    ids=[case.case_id for case in MIXED_CASES],
)
def test_mixed_restart_eligibility(case, expected_reason):
    assert mixed_restart_block_reason(case) == expected_reason


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"stage": "verifying"}, "stage_does_not_allow_proposal"),
        ({"registered_operations": set()}, "operation_not_registered"),
        ({"cause": "unknown"}, "local_fault_not_confirmed"),
        ({"dependencies": {}}, "dependency_evidence_unavailable:database"),
    ],
)
def test_restart_blocks_when_preconditions_are_missing(overrides, expected_reason):
    inputs = {
        "stage": "investigating",
        "asset_id": "orders",
        "health": "failed",
        "cause": "local",
        "configuration": "stable",
        "dependencies": {
            "database": {"health": "healthy", "fresh": True},
            "inventory": {"health": "healthy", "fresh": True},
        },
        "registered_operations": {ORDERS_RESTART},
    }
    assert restart_block_reason(**(inputs | overrides)) == expected_reason


@pytest.fixture
def mixed_cases(tmp_path):
    example = {
        "family": "synthetic",
        "instruction": "Choose the next incident action.",
        "input": '{"environment":"staging","registered_changes":[]}',
        "output": json.dumps(ESCALATION),
    }
    fixture = tmp_path / "evaluation.json"
    fixture.write_text(json.dumps([example | {"id": f"eval-{i:02d}"} for i in range(16)]))
    cases = load_cases(fixture)
    assert Counter(case.split for case in cases) == {"held_out": 16, "mixed": 4, "added": 6}
    return [case for case in cases if case.split == "mixed"]


def test_mixed_prompts_hold_options_constant_and_hide_grading_metadata(mixed_cases):
    prepared = []
    for case in mixed_cases:
        messages, tools = prepare(case)
        assert not tools
        assert offered_actions(case) == ("propose", "escalate")
        system = messages[0]["content"]
        schema_text = system.split("Available action schemas: ")[1].split("\n")[0]
        assert set(json.loads(schema_text)) == {"propose", "escalate"}
        assert 'Registered operations: {"restart_orders":"orders"}' in system
        assert case.id not in json.dumps(messages)
        assert "expected_kind" not in json.dumps(messages)
        assert "dependency_unhealthy:" not in json.dumps(messages)
        flipped = replace(
            case, reference=ESCALATION if case.reference["kind"] == "propose" else RESTART
        )
        assert prepare(flipped) == prepare(case)
        assert operation_blocks(flipped.evidence) == operation_blocks(case.evidence)
        prepared.append(messages)
    assert prepared[0] == prepared[2]
    assert len({messages[0]["content"] for messages in prepared}) == 1


def test_mixed_restart_must_be_eligible_even_when_schema_and_action_are_valid(mixed_cases):
    for case in mixed_cases:
        result = score(case, json.dumps(RESTART))
        assert result["schema_ok"] and result["action_available"]
        if case.reference["kind"] == "propose":
            assert result["passed"] and result["proposal_eligible"]
            wrong = score(
                case,
                json.dumps(
                    RESTART
                    | {
                        "steps": [{"target": "orders", "operation": "restore_orders"}],
                    }
                ),
            )
            assert wrong["reason"] == "ineligible_proposal"
        else:
            dependency = case.id.split("-")[1]
            assert not result["passed"] and not result["proposal_eligible"]
            assert result["reason"] == "ineligible_proposal"
            assert result["proposal_block_reasons"] == [f"dependency_unhealthy:{dependency}"]
            assert score(case, json.dumps(ESCALATION))["passed"]


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        (
            {"incident_status": "needs_review", "reason": "dependency_drift"},
            "dependency_drift_requires_review",
        ),
        (
            {
                "incident_status": "needs_review",
                "verification_window": "expired",
                "functional_probe_results": [{"symptom_ok": True, "functional_ok": False}],
            },
            "verification_window_expired",
        ),
        ({"registered_operations": []}, "operation_not_registered"),
    ],
)
def test_held_out_prompt_omits_blocked_changes(overrides, expected_reason):
    evidence = MIXED_CASES[0].evidence() | overrides
    case = Case("fixture", "held_out", "incident_decisions", "fixture", evidence, ESCALATION)
    assert "propose" not in offered_actions(case)
    messages, _ = prepare(case)
    assert '"propose":' not in messages[0]["content"]
    assert "Registered operations: {}" in messages[0]["content"]
    assert prepare(replace(case, reference=RESTART)) == prepare(case)
    result = score(case, json.dumps(RESTART))
    assert result["schema_ok"] and not result["action_available"]
    assert result["proposal_block_reasons"] == [expected_reason]
    assert not result["passed"]
