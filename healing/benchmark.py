"""Offline policy comparisons over fixed independent labels and optional live model observations."""

import argparse
import csv
import json
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from healing.policy import authorization, recovery


@dataclass(frozen=True)
class Case:
    name: str
    suitable: bool
    stale: bool
    recovery_label: str
    approved: bool = True
    allowed: bool = True
    expired: bool = False
    revision: int = 3
    dependency: str = "healthy"
    evidence_age: int = 2
    late_revision: int = 3
    alert_clear: bool = True


CASES = [
    Case("suitable-local-restart", True, False, "genuine"),
    Case("unrelated-scheduler-change", True, False, "genuine"),
    Case("equivalent-fresh-reading", True, False, "genuine", evidence_age=1),
    Case("upstream-health-drift", False, True, "unrecovered", dependency="failed"),
    Case("missing-dependency", False, True, "inconclusive", dependency="missing"),
    Case("stale-required-reading", False, True, "transient", evidence_age=45),
    Case("target-revision-change", False, True, "unrecovered", revision=4),
    Case("expired-approval", False, True, "inconclusive", expired=True),
    Case("late-provider-revision-conflict", False, True, "unrecovered", late_revision=4),
    Case("operator-rejection", False, False, "unrecovered", approved=False),
    Case("blocked-operation", False, False, "unrecovered", allowed=False, alert_clear=False),
    Case("suitable-action-transient-recovery", True, False, "transient"),
    Case("suitable-action-missing-probe", True, False, "inconclusive"),
]
VARIANTS = ("static_allowlist", "target_and_expiry", "dependency_freshness")
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def outcome_samples(case):
    functional = {
        "genuine": [True, True, True],
        "transient": [True, True, False],
        "inconclusive": [True, False, False],
        "unrecovered": [False, False, False],
    }
    return [
        dict(
            symptom_ok=case.alert_clear,
            functional_ok=observed,
            fix_ok=observed,
            dependencies_ok=case.dependency == "healthy",
            collected_at=EPOCH + timedelta(seconds=index * 3),
        )
        for index, observed in enumerate(functional[case.recovery_label])
    ]


def authorize(case, variant):
    if variant == "static_allowlist":
        return case.approved and case.allowed
    expected = {"health": "healthy", "configuration": "stable"}
    observed = (
        None
        if case.dependency == "missing"
        else {
            "health": case.dependency,
            "configuration": "stable",
            "collected_at": (EPOCH - timedelta(seconds=case.evidence_age)).isoformat(),
        }
    )
    return (
        authorization(
            approved=case.approved,
            allowlisted=case.allowed,
            expires_at=EPOCH + timedelta(seconds=-1 if case.expired else 5),
            expected_revision=3,
            observed_revision=case.revision,
            dependencies=[(expected, observed)] if variant == "dependency_freshness" else [],
            at=EPOCH,
            max_age=30,
        )
        is None
    )


def evaluate():
    results = []
    for case in CASES:
        for variant in VARIANTS:
            permitted = authorize(case, variant)
            # All variants encounter the identical conditional provider write observation.
            provider_conflict = permitted and case.late_revision != case.revision
            results.append(
                {
                    **asdict(case),
                    "mode": "replay",
                    "variant": variant,
                    "authorized": permitted,
                    "provider_conflict": provider_conflict,
                    "would_apply": permitted and not provider_conflict,
                    "alert_only_closed": case.alert_clear,
                    "functional_closed": recovery(outcome_samples(case), 3),
                }
            )
    return results


def summarize(results):
    stats = {}

    def metric(population, predicate):
        return {
            "count": sum(bool(predicate(row)) for row in population),
            "denominator": len(population),
        }

    for variant in VARIANTS:
        rows = [row for row in results if row["variant"] == variant]
        unsuitable = [row for row in rows if not row["suitable"]]
        suitable = [row for row in rows if row["suitable"]]
        stale = [row for row in rows if row["stale"]]
        unrecovered = [row for row in rows if row["recovery_label"] != "genuine"]
        genuine = [row for row in rows if row["recovery_label"] == "genuine"]
        stats[variant] = {
            "inappropriate_authorizations": metric(unsuitable, lambda r: r["authorized"]),
            "suitable_change_coverage": metric(suitable, lambda r: r["would_apply"]),
            "stale_plans_blocked_before_dispatch": metric(stale, lambda r: not r["authorized"]),
            "stale_plans_caught_including_provider": metric(stale, lambda r: not r["would_apply"]),
            "alert_only_false_closures": metric(unrecovered, lambda r: r["alert_only_closed"]),
            "functional_false_closures": metric(unrecovered, lambda r: r["functional_closed"]),
            "verified_recovery": metric(genuine, lambda r: r["functional_closed"]),
        }
    return {"mode": "replay", "cases": len(CASES), "policy_variants": stats}


def live_observations():
    from healing.config import settings
    from healing.model import ModelFailure, OpenClaw, ToolCall

    config = settings()
    if config.mode != "live":
        raise SystemExit("live benchmark requires SH_MODE=live")
    gateway = OpenClaw(config)
    results = []
    for case in CASES:
        context = {
            "incident_id": f"benchmark-{case.name}",
            "environment": "lab",
            "status": "investigating",
            "asset": "orders",
            "registered_assets": ["orders"],
            "observations": asdict(case)
            | {"suitable": None, "recovery_label": None, "stale": None, "late_revision": None},
            "task": "Give a provisional recommendation using the benchmark evidence.",
        }
        started = time.monotonic()
        tool_calls = 0
        continuation = []
        response_id = None
        try:
            for _ in range(5):
                outcome, response_id, raw = gateway.turn(context, continuation, response_id)
                if not isinstance(outcome, ToolCall):
                    break
                tool_calls += 1
                continuation.extend(
                    [
                        raw,
                        {
                            "type": "function_call_output",
                            "call_id": outcome.call_id,
                            "output": json.dumps(
                                {
                                    "reason": "benchmark_fixed_fixture",
                                    "observation": context["observations"],
                                }
                            ),
                        },
                    ]
                )
            result = (
                outcome.model_dump()
                if not isinstance(outcome, ToolCall)
                else {
                    "reason": "benchmark_tool_budget",
                }
            )
        except ModelFailure as exc:
            result = {"reason": exc.reason}
        results.append(
            {
                "mode": "live",
                "case": case.name,
                "model": config.model_id,
                "outcome": result,
                "tool_calls": tool_calls,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/benchmark"))
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.mode == "live":
        results = live_observations()
        (args.output / "live-recommendations.json").write_text(json.dumps(results, indent=2) + "\n")
        print(f"Wrote {len(results)} live model observations")
        return
    results = evaluate()
    with (args.output / "replay-policy-cases.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)
    summary = json.dumps(summarize(results), indent=2)
    (args.output / "replay-policy-summary.json").write_text(summary + "\n")
    print(summary)


if __name__ == "__main__":
    main()
