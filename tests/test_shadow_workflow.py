"""Fixture validation for an organization deployment with dispatch disabled."""

import json
from time import monotonic, sleep
from uuid import uuid4

import httpx
import jwt
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from healing import auth
from healing.adapters import Reads
from healing.api import app
from healing.catalog import seed
from healing.config import settings
from healing.db import engine, now
from healing.model import OpenClaw
from healing.remediation import HttpWrites
from healing.worker import once


def test_fixture_shadow_alert_read_recommendation_and_recovery(postgres, tmp_path, monkeypatch):
    name = f"shadow_test_{uuid4().hex}"
    admin = create_engine(postgres.url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    try:
        exercise_shadow(postgres.url.set(database=name), tmp_path, monkeypatch)
    finally:
        engine().dispose()
        engine.cache_clear()
        settings.cache_clear()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        admin.dispose()


def exercise_shadow(url, tmp_path, monkeypatch):
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        json.dumps(
            [
                {
                    "id": "orders",
                    "service": "orders",
                    "kind": "application",
                    "owner": "Orders",
                    "dependencies": ["inventory"],
                },
                {
                    "id": "inventory",
                    "service": "inventory",
                    "kind": "application",
                    "owner": "Inventory",
                },
            ]
        )
    )
    token = "disposable-shadow-adapter-credential"
    values = {
        "SH_ENVIRONMENT": "staging",
        "SH_MODE": "live",
        "SH_ROLLOUT": "shadow",
        "SH_WRITES_ENABLED": "false",
        "SH_DATABASE_URL": url.render_as_string(hide_password=False),
        "SH_INVENTORY_FILE": str(inventory),
        "SH_OIDC_ISSUER": "https://identity.example",
        "SH_OIDC_AUDIENCE": "shadow-fixture",
        "SH_OIDC_JWKS_URL": "https://identity.example/jwks",
        "SH_SERVICE_MONITOR_TOKEN": "disposable-shadow-monitor-credential",
        "SH_GATEWAY_TOKEN": token,
        "SH_READ_ADAPTER_URL": "https://reads.example",
        "SH_READ_ADAPTER_TOKEN": token,
        "SH_CHANGE_ADAPTER_URL": "https://changes.example",
        "SH_CHANGE_ADAPTER_TOKEN": token,
        "SH_PROBE_ADAPTER_URL": "https://probes.example",
        "SH_PROBE_ADAPTER_TOKEN": token,
        "SH_PROBE_INTERVAL": "0.05",
        "SH_PROBE_WINDOW": "10",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    engine.cache_clear()
    settings.cache_clear()
    config = settings()
    command.upgrade(Config("alembic.ini"), "head")
    with Session(engine()) as db, db.begin():
        seed(db, config)

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    from types import SimpleNamespace

    monkeypatch.setattr(
        auth,
        "jwks",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=private.public_key())
        ),
    )
    clock = int(now().timestamp())
    claims = {
        "iss": config.oidc_issuer,
        "aud": config.oidc_audience,
        "sub": "shadow-operator",
        "iat": clock,
        "exp": clock + 60,
        "healing_grants": {"staging": {"read": ["orders"], "approve": ["orders"]}},
    }
    operator = {"Authorization": "Bearer " + jwt.encode(claims, private, algorithm="RS256")}
    monitor = {"Authorization": "Bearer " + config.service_monitor_token.get_secret_value()}

    model_steps = iter(
        [
            ("read_health", {"asset_id": "orders"}),
            ("read_dependencies", {"asset_id": "orders"}),
            ("read_traces", {"asset_id": "orders"}),
            {
                "kind": "propose",
                "summary": "Fixture recommends restart",
                "steps": [{"target": "orders", "operation": "restart_orders"}],
            },
            {"kind": "verify"},
        ]
    )
    model_calls, probe_requests, write_requests = [], [], []
    healthy = False

    def gateway(request):
        item = next(model_steps)
        model_calls.append(json.loads(request.content))
        sequence = len(model_calls)
        if isinstance(item, tuple):
            name, arguments = item
            output = {
                "type": "function_call",
                "name": name,
                "call_id": f"fixture-{sequence}",
                "arguments": json.dumps(arguments),
            }
        else:
            output = {
                "type": "message",
                "content": [{"type": "output_text", "text": json.dumps(item)}],
            }
        return httpx.Response(
            200, json={"status": "completed", "id": f"r-{sequence}", "output": [output]}
        )

    def adapters(request):
        if request.url.host == "changes.example":
            write_requests.append(request)
            return httpx.Response(500)
        if request.url.host == "probes.example":
            probe_requests.append(json.loads(request.content))
            return httpx.Response(200, json={"committed": healthy})
        if request.url.path == "/traces/orders":
            return httpx.Response(503)
        asset = request.url.path.removeprefix("/signals/")
        assert asset in {"orders", "inventory"}
        return httpx.Response(
            200,
            json={
                "asset_id": asset,
                "health": "healthy" if healthy or asset == "inventory" else "failed",
                "cause": "local" if not healthy and asset == "orders" else "none",
                "revision": 1,
                "configuration": "stable",
            },
        )

    with (
        TestClient(app) as api,
        httpx.Client(transport=httpx.MockTransport(gateway)) as model_http,
        httpx.Client(transport=httpx.MockTransport(adapters)) as adapter_http,
    ):
        model, reads, writes = (
            OpenClaw(config, model_http),
            Reads(config, adapter_http),
            HttpWrites(config),
        )
        writes.http = adapter_http
        alert = {
            "status": "firing",
            "fingerprint": uuid4().hex,
            "startsAt": now().isoformat(),
            "labels": {"asset_id": "orders", "environment": "staging"},
        }

        def deliver():
            return (
                api.post("/v1/alerts", json={"alerts": [alert]}, headers=monitor)
                .raise_for_status()
                .json()
            )

        incident_id = deliver()["events"][0]["incident_id"]
        endpoint = f"/v1/incidents/{incident_id}"

        def detail():
            return api.get(endpoint, headers=operator).raise_for_status().json()

        assert once(config, reads, model, writes)
        proposed = detail()
        assert proposed["status"] == "needs_review" and proposed["reason"] == "shadow_mode"
        assert proposed["plans"]
        assert any(
            item["kind"] == "read_health"
            and item["data"]["signals"]["orders"]["health"] == "failed"
            for item in proposed["evidence"]
        )
        assert any(
            item["kind"] == "read_traces" and item["data"]["reason"] == "missing_evidence"
            for item in proposed["evidence"]
        )
        assert (
            api.post(
                endpoint + "/plans/1/decision",
                headers=operator,
                json={"verdict": "approve", "digest": proposed["plans"][0]["digest"]},
            ).status_code
            == 409
        )

        alert.update(status="resolved", endsAt=now().isoformat())
        deliver()
        assert once(config, reads, model, writes)
        assert once(config, reads, model, writes)
        assert detail()["status"] == "verifying" and not detail()["probes"][0]["functional_ok"]
        healthy = True
        deadline = monotonic() + 5
        while detail()["status"] != "resolved" and monotonic() < deadline:
            if not once(config, reads, model, writes):
                sleep(0.03)
        final = detail()
        assert final["status"] == "resolved" and final["mode"] == "live"
        assert len(probe_requests) >= 4
        assert all(
            item["environment"] == "staging" and item["asset_id"] == "orders"
            for item in probe_requests
        )
        assert not final["attempts"] and not write_requests
        print(
            "FIXTURE staging shadow: diagnostic read, evidence gap, three recovery samples, zero writes"
        )
