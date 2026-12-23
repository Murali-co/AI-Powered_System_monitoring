from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from healing.auth import Principal
from healing.db import Job, now
from healing.jobs import claim, finish, release

pytestmark = pytest.mark.postgres


def test_manual_report_scope_and_queue(client, postgres, operator):
    assert client.get("/health/ready").json()["mode"] == "replay"
    assert client.get("/v1/incidents").status_code == 401
    assert client.get("/v1/incidents?environment=production", headers=operator).status_code == 403
    response = client.post(
        "/v1/incidents", headers=operator, json={"environment": "lab", "summary": "Unknown cause"}
    )
    assert response.status_code == 201
    incident = response.json()
    assert incident["asset_id"] is None
    assert client.get(f"/v1/incidents/{incident['id']}", headers=operator).status_code == 200
    with Session(postgres) as db:
        job = db.scalar(select(Job).where(Job.incident_id == incident["id"]))
        assert job.status == "pending"
    with postgres.begin() as connection, pytest.raises(DBAPIError, match="immutable incident"):
        connection.execute(
            text("DELETE FROM audit_events WHERE incident_id = :id"), {"id": incident["id"]}
        )


def test_alert_retries_and_resolved_evidence(client, operator):
    monitor = {"Authorization": "Bearer local-monitor-demo"}
    alert = {
        "status": "firing",
        "fingerprint": str(uuid4()),
        "startsAt": now().isoformat(),
        "labels": {"asset_id": "orders", "environment": "lab"},
    }
    assert client.post("/v1/alerts", headers=operator, json={"alerts": [alert]}).status_code == 403

    def fire():
        result = client.post("/v1/alerts", headers=monitor, json={"alerts": [alert]})
        assert result.status_code == 202
        return result.json()["events"][0]

    with ThreadPoolExecutor(2) as pool:
        events = list(pool.map(lambda _: fire(), range(2)))
    assert sum(item["duplicate"] for item in events) == 1
    incident_id = events[0]["incident_id"]
    assert incident_id == events[1]["incident_id"]
    alert.update(status="resolved", endsAt=now().isoformat())
    assert fire()["incident_id"] == incident_id
    incident = client.get(f"/v1/incidents/{incident_id}", headers=operator).json()
    assert incident["status"] == "open"
    assert {item["data"]["status"] for item in incident["evidence"]} == {"firing", "resolved"}


def test_concurrent_queue_claims_skip_active_incident(client, postgres, operator):
    incident_id = client.post(
        "/v1/incidents",
        headers=operator,
        json={"environment": "lab", "summary": "Queue serialization"},
    ).json()["id"]
    with postgres.begin() as db:
        db.execute(
            text(
                "UPDATE jobs SET available_at = now() + interval '1 hour' "
                "WHERE incident_id <> :id AND status = 'pending'"
            ),
            {"id": incident_id},
        )
    with postgres.connect() as first, postgres.connect() as second:
        job_id, active_id = claim(first, "lab")
        try:
            assert active_id == incident_id
            assert claim(second, "lab") is None
            with Session(first) as db, db.begin():
                finish(db, db.get(Job, job_id))
        finally:
            release(first, active_id)


def test_oidc_scope_shape():
    principal = Principal("oidc:example", "staging", {"read": ["orders"]})
    assert principal.permits("read", "staging", "orders")
    assert not principal.permits("approve", "staging", "orders")
    assert not principal.permits("read", "production", "orders")


def test_expired_plan_cannot_enqueue_execution(client, postgres, operator):
    from datetime import timedelta

    from healing.db import Incident, Plan
    from healing.domain import fingerprint

    result = (
        client.post(
            "/v1/incidents",
            headers=operator,
            json={"environment": "lab", "asset_id": "orders", "summary": "Expired approval"},
        )
        .raise_for_status()
        .json()
    )
    incident_id = result["id"]
    body = {"steps": [{"target": "orders"}], "high_impact": False}
    digest = fingerprint(body)
    with Session(postgres) as db, db.begin():
        db.get(Incident, incident_id).status = "awaiting_approval"
        db.add(
            Plan(
                incident_id=incident_id,
                version=1,
                body=body,
                digest=digest,
                expires_at=now() - timedelta(seconds=1),
            )
        )
    decision_url = f"/v1/incidents/{incident_id}/plans/1/decision"
    denied = client.post(
        decision_url, headers=operator, json={"verdict": "approve", "digest": digest}
    )
    assert denied.status_code == 409
    assert denied.json()["detail"] == "expired_approval"
    timeline = client.get(f"/v1/incidents/{incident_id}/timeline", headers=operator).json()
    assert any(item["detail"].get("reason") == "expired_approval" for item in timeline["events"])
    with Session(postgres) as db:
        assert (
            db.scalar(select(Job).where(Job.incident_id == incident_id, Job.kind == "execute"))
            is None
        )


def test_alert_batch_processes_firing_before_resolution_and_rejects_older_episode(client, operator):
    monitor = {"Authorization": "Bearer local-monitor-demo"}
    start = now()
    firing = {
        "status": "firing",
        "fingerprint": uuid4().hex,
        "startsAt": start.isoformat(),
        "labels": {"environment": "lab", "asset_id": "orders"},
    }
    resolved = {
        **firing,
        "status": "resolved",
        "endsAt": (start + timedelta(seconds=1)).isoformat(),
    }
    batch = client.post("/v1/alerts", headers=monitor, json={"alerts": [resolved, firing]})
    first, second = batch.raise_for_status().json()["events"]
    assert first["incident_id"] == second["incident_id"]
    newer = {**firing, "startsAt": (start + timedelta(seconds=2)).isoformat()}
    late = {**resolved, "endsAt": (start + timedelta(seconds=3)).isoformat()}
    result = client.post("/v1/alerts", headers=monitor, json={"alerts": [newer, late]})
    assert result.raise_for_status().json()["events"][1]["reason"] == "stale_resolution"
    detail = client.get(f"/v1/incidents/{first['incident_id']}", headers=operator).json()
    assert len([item for item in detail["evidence"] if item["kind"] == "alert"]) == 3
