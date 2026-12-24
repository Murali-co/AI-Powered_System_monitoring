import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from healing import lab
from healing.adapters import Reads
from healing.catalog import BUILD_DB
from healing.config import Settings
from healing.db import Asset, now
from healing.postgres_monitor import ASSET_ID, STATUS_METRIC, authenticated_read, readiness
from healing.remediation import application_probe


@pytest.mark.parametrize(
    "up,status,age,lag,health,reason",
    [
        ("1", "0", 1, 0, "healthy", "postgres_accepting_connections"),
        ("1", "1", 1, 0, "failed", "postgres_rejecting_connections"),
        ("1", "2", 1, 0, "unknown", "postgres_no_response"),
        ("1", "3", 1, 0, "unknown", "readiness_probe_misconfigured"),
        ("1", "4", 1, 0, "unknown", "readiness_probe_timed_out"),
        ("0", "0", 1, 0, "unknown", "postgres_exporter_unreachable"),
        ("1", "0", 31, 0, "unknown", "stale_or_missing_exporter_telemetry"),
        ("1", "0", 1, 10, "unknown", "postgres_probe_missing_from_latest_scrape"),
    ],
)
def test_postgres_health_uses_only_its_own_fresh_monitor(up, status, age, lag, health, reason):
    at = now().timestamp() - age

    def prometheus(request):
        assert request.url.path == "/api/v1/query"
        query = request.url.params["query"]
        assert 'asset_id="healing-build-db"' in query and 'environment="lab"' in query
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "result": [
                        {"metric": {"__name__": "up"}, "values": [[at, up]]},
                        {"metric": {"__name__": STATUS_METRIC}, "values": [[at - lag, status]]},
                    ]
                },
            },
        )

    config = Settings(build_db_monitor_enabled=True, prometheus_url="http://prometheus")
    asset = Asset(**BUILD_DB.model_dump(exclude={"dependencies"}), environment="lab")
    reads = Reads(config, httpx.Client(transport=httpx.MockTransport(prometheus)))
    signal = reads.signal(asset)
    assert (signal.asset_id, signal.health, signal.reason) == (ASSET_ID, health, reason)
    assert signal.observed_at is not None
    assert json.loads(signal.model_dump_json())["reason"] == reason


def test_missing_probe_command_and_timeout_are_unknown(monkeypatch):
    def fail(*_, **__):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", fail)
    assert readiness("127.0.0.1", 55438) == 3

    def timeout(*_, **__):
        raise subprocess.TimeoutExpired("pg_isready", 3)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert readiness("127.0.0.1", 55438) == 4


def test_recovery_rejects_connection_to_other_instance():
    config = Settings(build_db_recovery_url="postgresql://probe:placeholder@127.0.0.1:55432/db")
    assert authenticated_read(config) == (False, "postgres_recovery_target_mismatch")


def test_required_app_probe_uses_scoped_adapter_and_rejects_malformed_result():
    incident = SimpleNamespace(asset_id=ASSET_ID, id="test", environment="lab")

    def respond(request):
        assert request.url == "https://probe.example/probe"
        assert json.loads(request.content)["asset_id"] == ASSET_ID
        return httpx.Response(200, json=["committed"])

    reads = SimpleNamespace(http=httpx.Client(transport=httpx.MockTransport(respond)))
    assert not application_probe(reads, incident, None, Settings())
    config = Settings(probe_adapter_url="https://probe.example", probe_adapter_token="fixture")
    assert not application_probe(reads, incident, None, config)


def test_workload_metrics_survive_database_unavailability(monkeypatch):
    class Offline:
        def connect(self):
            raise OperationalError("fixture", None, Exception("offline"))

    monkeypatch.setattr(lab, "database", Offline)
    assert 'asset_id="database",environment="lab"} NaN' in lab.metrics().body.decode()
    assert lab.signal("database")["health"] == "unknown"
