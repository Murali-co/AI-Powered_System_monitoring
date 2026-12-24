import os
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from healing.db import now

pytestmark = pytest.mark.lab
API = f"http://127.0.0.1:{os.getenv('HEALING_API_PORT', '18080')}"
LAB = f"http://127.0.0.1:{os.getenv('LAB_CONTROLLER_PORT', '18083')}"
ORDERS = f"http://127.0.0.1:{os.getenv('LAB_ORDERS_PORT', '18081')}"
OPERATOR = {"Authorization": "Bearer local-operator-demo"}
SECOND = {"Authorization": "Bearer local-second-demo"}
ADMIN = {"Authorization": "Bearer local-admin-demo"}
READER = {"Authorization": "Bearer local-reader-demo"}
PROBE = {"Authorization": "Bearer local-probe-demo"}
MONITOR = {"Authorization": "Bearer local-monitor-demo"}


def wait_for(callback, timeout=26):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        try:
            last = callback()
            if last:
                return last
        except (httpx.ConnectError, httpx.ReadError):
            pass
        sleep(0.2)
    pytest.fail(f"condition did not become true after {timeout} seconds; last={last}")


def fault(client, scenario):
    response = client.post(LAB + "/faults", json={"scenario": scenario}, headers=ADMIN)
    response.raise_for_status()


def signal(client, asset):
    return client.get(LAB + f"/signals/{asset}", headers=READER).raise_for_status().json()


def incident(client, ident):
    return client.get(API + f"/v1/incidents/{ident}", headers=OPERATOR).raise_for_status().json()


def wait_status(client, ident, *status):
    last = {}

    def check():
        last.update(incident(client, ident))
        return last if last["status"] in status else None

    try:
        return wait_for(check)
    except pytest.fail.Exception:
        pytest.fail(
            f"expected {status}; actual status={last.get('status')}, "
            f"reason={last.get('reason')}, attempts={last.get('attempts')}, "
            f"evidence={last.get('evidence')}, plans={last.get('plans')}"
        )


def review(client, detail, verdict="approve", who=OPERATOR, digest=None):
    plan = detail["plans"][0]
    return client.post(
        API + f"/v1/incidents/{detail['id']}/plans/{plan['version']}/decision",
        headers=who,
        json={"verdict": verdict, "digest": digest or plan["digest"]},
    )


def report(client, title):
    response = client.post(
        API + "/v1/incidents",
        headers=OPERATOR,
        json={"environment": "lab", "asset_id": "orders", "summary": title},
    )
    return response.raise_for_status().json()["id"]


def events(client, ident):
    return (
        client.get(API + f"/v1/incidents/{ident}/timeline", headers=OPERATOR)
        .raise_for_status()
        .json()["events"]
    )


@pytest.fixture
def lab():
    if os.getenv("HEALING_LAB_TEST") != "1":
        pytest.skip("start the isolated native lab and set HEALING_LAB_TEST=1")
    with httpx.Client(timeout=4, trust_env=False) as client:
        fault(client, "reset")
        client.put(
            API + "/v1/control/pause", json={"enabled": False}, headers=OPERATOR
        ).raise_for_status()
        wait_for(lambda: client.get(ORDERS + "/health").status_code == 200)
        yield client


@pytest.mark.parametrize(
    "fault_name,operation,target",
    [
        ("orders-local", "restart_orders", "orders"),
        ("bad-revision", "restore_orders", "orders"),
        ("inventory", "restart_inventory", "inventory"),
    ],
)
def test_recovery_scenarios(lab, fault_name, operation, target):
    fault(lab, fault_name)
    before = signal(lab, target)
    ident = report(lab, fault_name)
    detail = wait_status(lab, ident, "awaiting_approval")
    assert detail["plans"][0]["body"]["steps"][0]["operation"] == operation
    assert detail["plans"][0]["body"]["steps"][0]["target"] == target
    assert review(lab, detail, who=MONITOR).status_code == 403
    assert review(lab, detail, digest="0" * 64).status_code == 409
    if fault_name == "orders-local":
        fault(lab, "unrelated")
    first = review(lab, detail).raise_for_status().json()
    assert review(lab, detail).raise_for_status().json()["duplicate"]
    if fault_name == "bad-revision":
        assert first["required"] == 2 and first["status"] == "awaiting_approval"
        assert signal(lab, target)["revision"] == before["revision"]
        assert review(lab, detail, who=SECOND).raise_for_status().json()["status"] == "approved"
    final = wait_status(lab, ident, "resolved")
    assert final["mode"] == "replay"
    assert len(final["attempts"]) == 1
    assert final["attempts"][0]["status"] == "succeeded"
    assert len(final["probes"]) >= 3
    assert all(sample["functional_ok"] for sample in final["probes"][:3])
    assert signal(lab, target)["generation"] == before["generation"] + 1
    assert lab.post(ORDERS + "/probe/order", headers=PROBE).json()["committed"]


def test_database_fault_escalates_to_owner_without_write(lab):
    fault(lab, "database")
    assert lab.post(ORDERS + "/probe/order", headers=PROBE).status_code == 503
    ident = report(lab, "Database dependency down")
    detail = wait_status(lab, ident, "escalated")
    assert not detail["attempts"]
    assert any(
        "Database on-call" in item["detail"].get("message", "") for item in events(lab, ident)
    )


def test_dependency_drift_stops_original_step(lab):
    fault(lab, "orders-local")
    ident = report(lab, "Dependency drift")
    original = wait_status(lab, ident, "awaiting_approval")
    revision = signal(lab, "orders")["revision"]
    fault(lab, "inventory")
    review(lab, original).raise_for_status()
    wait_for(
        lambda: any(
            event["detail"].get("reason") == "dependency_drift" for event in events(lab, ident)
        )
    )
    wait_for(lambda: len(incident(lab, ident)["plans"]) >= 2)
    assert signal(lab, "orders")["revision"] == revision
    assert not incident(lab, ident)["attempts"]
    assert review(lab, original).status_code == 409


def test_alert_clear_with_failed_checkout_stays_open(lab):
    fault(lab, "checkout-only")
    received = now().isoformat()
    alert = {
        "status": "firing",
        "fingerprint": uuid4().hex,
        "startsAt": received,
        "labels": {"environment": "lab", "asset_id": "orders"},
        "annotations": {"summary": "Checkout symptoms"},
    }
    event = lab.post(API + "/v1/alerts", headers=MONITOR, json={"alerts": [alert]})
    ident = event.raise_for_status().json()["events"][0]["incident_id"]
    alert.update(status="resolved", endsAt=now().isoformat())
    lab.post(API + "/v1/alerts", headers=MONITOR, json={"alerts": [alert]}).raise_for_status()
    final = wait_status(lab, ident, "needs_review", "escalated")
    assert any(sample["symptom_ok"] and not sample["functional_ok"] for sample in final["probes"])
    assert any(item["data"].get("status") == "resolved" for item in final["evidence"])
    assert not final["attempts"]


@pytest.mark.parametrize("decision", ["reject", "pause"])
def test_operator_rejection_and_pause_block_writes(lab, decision):
    fault(lab, "orders-local")
    ident = report(lab, decision)
    plan = wait_status(lab, ident, "awaiting_approval")
    before = signal(lab, "orders")["revision"]
    if decision == "pause":
        lab.put(
            API + "/v1/control/pause", headers=OPERATOR, json={"enabled": True}
        ).raise_for_status()
    review(lab, plan, verdict="reject" if decision == "reject" else "approve").raise_for_status()
    end = wait_status(lab, ident, "needs_review", "escalated")
    assert not end["attempts"]
    assert signal(lab, "orders")["revision"] == before


def test_native_prometheus_alertmanager_webhook(lab):
    from healing.adapters import Reads
    from healing.config import Settings
    from healing.db import Asset

    if os.getenv("HEALING_MONITOR_TEST") != "1":
        pytest.skip("start native monitoring and set HEALING_MONITOR_TEST=1")
    monitor = f"http://127.0.0.1:{os.getenv('HEALING_PROMETHEUS_PORT', '19090')}"
    assert lab.get(monitor + "/-/ready").is_success
    assert lab.get(
        f"http://127.0.0.1:{os.getenv('HEALING_ALERTMANAGER_PORT', '19093')}/-/ready"
    ).is_success
    assert "lab_asset_healthy" in lab.get(LAB + "/metrics").text
    assert (
        "healing_worker_jobs"
        in lab.get(f"http://127.0.0.1:{os.getenv('SH_WORKER_METRICS_PORT', '18084')}/metrics").text
    )

    def matching():
        data = lab.get(API + "/v1/incidents", headers=OPERATOR).raise_for_status().json()
        return next(
            (
                incident
                for incident in data["incidents"]
                if incident["correlation"]
                and incident["summary"] == "Orders service health is failing"
                and incident["status"] == "awaiting_approval"
            ),
            None,
        )

    fault(lab, "orders-local")
    incident = wait_for(matching, timeout=35)
    read = Reads(Settings(prometheus_url=monitor))
    asset = Asset(
        id="orders", environment="lab", service="orders", kind="application", owner="Orders on-call"
    )
    assert any(value == "0" for _, value in read.history(asset, 1)["samples"])
    detail_url = API + f"/v1/incidents/{incident['id']}"
    fault(lab, "clear-orders-symptom")

    def resolved_alert():
        detail = lab.get(detail_url, headers=OPERATOR).raise_for_status().json()
        return any(
            item["kind"] == "alert" and item["data"]["status"] == "resolved"
            for item in detail["evidence"]
        )

    assert wait_for(resolved_alert, timeout=35)
    final = wait_status(lab, incident["id"], "resolved")
    assert not final["attempts"]
    assert len(final["probes"]) >= 3
