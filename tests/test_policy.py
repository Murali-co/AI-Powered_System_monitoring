from datetime import timedelta

import pytest

from healing.db import now
from healing.policy import authorization, recovery


@pytest.mark.parametrize(
    "change,wanted",
    [
        ("none", None),
        ("equivalent", None),
        ("drift", "dependency_drift"),
        ("missing", "missing_required_dependency_evidence"),
        ("stale", "stale_dependency_evidence"),
        ("revision", "target_revision_changed"),
        ("expired", "expired_approval"),
        ("unapproved", "approval_required"),
    ],
)
def test_dependency_aware_policy(change, wanted):
    at = now()
    requirement = {"health": "healthy", "configuration": "stable"}
    evidence = {**requirement, "collected_at": at.isoformat()}
    if change == "equivalent":
        evidence["collected_at"] = (at - timedelta(seconds=2)).isoformat()
    if change == "drift":
        evidence["health"] = "degraded"
    if change == "stale":
        evidence["collected_at"] = (at - timedelta(seconds=40)).isoformat()
    assert (
        authorization(
            approved=change != "unapproved",
            allowlisted=True,
            expires_at=at + timedelta(seconds=-1 if change == "expired" else 60),
            expected_revision=10,
            observed_revision=11 if change == "revision" else 10,
            dependencies=[(requirement, evidence if change != "missing" else None)],
            at=at,
            max_age=30,
        )
        == wanted
    )


def test_recovery_requires_separate_sustained_functional_samples():
    start = now()
    samples = [
        dict(
            symptom_ok=True,
            functional_ok=True,
            fix_ok=True,
            dependencies_ok=True,
            collected_at=start + timedelta(seconds=3 * i),
        )
        for i in range(3)
    ]
    assert recovery(samples, 3)
    assert not recovery(samples[:2], 3)
    samples[1]["functional_ok"] = False
    assert not recovery(samples, 3)
