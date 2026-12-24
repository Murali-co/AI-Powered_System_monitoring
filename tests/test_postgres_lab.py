"""Native database monitoring test with clusters owned by the test."""

import os
import shutil
import signal
import socket
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

import httpx
import psycopg
import pytest
from streamlit.testing.v1 import AppTest

from healing.postgres_monitor import ASSET_ID

pytestmark = pytest.mark.lab
OPERATOR = {"Authorization": "Bearer local-operator-demo"}


def wait_for(check, timeout=40):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            if result := check():
                return result
        except httpx.TransportError:
            pass
        sleep(0.25)
    pytest.fail(f"{check.__name__} did not succeed in {timeout} seconds")


def available_ports(names):
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in names]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
        return {key: str(listener.getsockname()[1]) for key, listener in zip(names, listeners)}


def postgres_command(binary):
    on_path = shutil.which(binary)
    if on_path:
        return on_path
    pg16 = Path("/usr/lib/postgresql/16/bin") / binary
    if pg16.is_file():
        return str(pg16)
    pytest.fail(f"PostgreSQL executable {binary} is required")


class Cluster:
    def __init__(self, parent, label, port):
        self.data = parent / label
        self.log = parent / f"{label}.log"
        self.port = port
        self.options = f"-h 127.0.0.1 -p {port} -k {parent}"
        password = parent / f"{label}.password"
        password.write_text("disposable-lab-admin\n")
        password.chmod(0o600)
        subprocess.run(
            [
                postgres_command("initdb"),
                "-D",
                self.data,
                "-U",
                "healing",
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
                f"--pwfile={password}",
            ],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=20,
        )
        password.unlink()

    def ctl(self, *args, check=True):
        return subprocess.run(
            [postgres_command("pg_ctl"), "-D", self.data, *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=check,
            timeout=20,
        ).returncode

    def start(self):
        self.ctl("start", "-l", self.log, "-o", self.options, "-t", "15")

    def connect(self, database="postgres"):
        return psycopg.connect(
            host=str(self.data.parent),
            port=self.port,
            user="healing",
            dbname=database,
            autocommit=True,
        )


@pytest.fixture
def monitored_lab(tmp_path):
    if os.getenv("HEALING_POSTGRES_MONITOR_TEST") != "1":
        pytest.skip("set HEALING_POSTGRES_MONITOR_TEST=1 to launch disposable monitoring lab")
    names = (
        "HEALING_API_PORT",
        "LAB_ORDERS_PORT",
        "LAB_INVENTORY_PORT",
        "LAB_CONTROLLER_PORT",
        "SH_WORKER_METRICS_PORT",
        "HEALING_STREAMLIT_PORT",
        "HEALING_PROMETHEUS_PORT",
        "HEALING_ALERTMANAGER_PORT",
        "SH_BUILD_DB_EXPORTER_PORT",
        "SH_BUILD_DB_PORT",
        "TEST_CONTROL_PORT",
    )
    ports = available_ports(names)
    control = Cluster(tmp_path, "control", ports["TEST_CONTROL_PORT"])
    target = Cluster(tmp_path, "target", ports["SH_BUILD_DB_PORT"])
    with ExitStack() as stack:
        for cluster in (control, target):
            stack.callback(cluster.ctl, "stop", "-m", "immediate", "-t", "5", check=False)
            cluster.start()
        with control.connect() as db:
            db.execute("CREATE DATABASE healing")
            db.execute("CREATE DATABASE workload")
        with target.connect() as db:
            db.execute("CREATE DATABASE monitored")
            db.execute("CREATE ROLE healing_probe LOGIN PASSWORD 'disposable-probe'")
            db.execute("REVOKE ALL ON DATABASE monitored FROM PUBLIC")
            db.execute("GRANT CONNECT ON DATABASE monitored TO healing_probe")
        control_origin = (
            f"postgresql+psycopg://healing:disposable-lab-admin@127.0.0.1:{control.port}"
        )
        env = {
            **os.environ,
            **ports,
            "HEALING_MONITOR_STATE_DIR": str(tmp_path / "monitor"),
            "SH_DATABASE_URL": control_origin + "/healing",
            "LAB_DATABASE_URL": control_origin + "/workload",
            "SH_ENVIRONMENT": "lab",
            "SH_ROLLOUT": "lab",
            "SH_MODE": "replay",
            "SH_WRITES_ENABLED": "false",
            "SH_LAB_OPERATOR_TOKEN": "local-operator-demo",
            "SH_LAB_MONITOR_TOKEN": "local-monitor-demo",
            "SH_BUILD_DB_MONITOR_ENABLED": "true",
            "SH_BUILD_DB_HOST": "127.0.0.1",
            "SH_BUILD_DB_READINESS_USER": "healing_probe",
            "SH_BUILD_DB_READINESS_DATABASE": "monitored",
            "SH_BUILD_DB_RECOVERY_URL": (
                f"postgresql://healing_probe:disposable-probe@127.0.0.1:{target.port}/monitored"
            ),
            "SH_PROBE_INTERVAL": "1",
            "SH_PROBE_WINDOW": "65",
        }
        yield env, control, target


def stop(process, sig=signal.SIGTERM):
    if process.poll() is None:
        process.send_signal(sig)
        process.wait(timeout=15)


def test_native_postgres_monitor_alert_recovery_and_restart(monitored_lab, tmp_path, monkeypatch):
    env, control, target = monitored_lab
    cmd = [sys.executable, "scripts/native.py", "--monitoring"]
    api = "http://127.0.0.1:" + env["HEALING_API_PORT"]
    prometheus = "http://127.0.0.1:" + env["HEALING_PROMETHEUS_PORT"]
    exporter = "http://127.0.0.1:" + env["SH_BUILD_DB_EXPORTER_PORT"]
    controller = "http://127.0.0.1:" + env["LAB_CONTROLLER_PORT"]
    ui = "http://127.0.0.1:" + env["HEALING_STREAMLIT_PORT"]
    log = tmp_path / "native.log"
    listeners = [
        int(env[key])
        for key in (
            "HEALING_API_PORT",
            "LAB_ORDERS_PORT",
            "LAB_INVENTORY_PORT",
            "LAB_CONTROLLER_PORT",
            "SH_WORKER_METRICS_PORT",
            "HEALING_STREAMLIT_PORT",
            "HEALING_PROMETHEUS_PORT",
            "HEALING_ALERTMANAGER_PORT",
            "SH_BUILD_DB_EXPORTER_PORT",
        )
    ]

    def assert_ports_released():
        for port in listeners:
            with socket.socket() as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", port))

    with ExitStack() as stack:
        output = stack.enter_context(log.open("w+"))
        client = stack.enter_context(httpx.Client(timeout=5, trust_env=False))

        def wait_startup():
            wait_for(lambda: "Native lab started in REPLAY mode" in log.read_text(), timeout=45)
            assert client.get(ui + "/_stcore/health").is_success

        def launch(command=cmd, *, overrides=None):
            process = subprocess.Popen(
                command, env={**env, **(overrides or {})}, stdout=output, stderr=output
            )
            stack.callback(stop, process)
            return process

        def instant(query):
            result = client.get(prometheus + "/api/v1/query", params={"query": query})
            return result.raise_for_status().json()["data"]["result"]

        def up(value):
            return bool(instant(f'up{{job="{ASSET_ID}"}} == {value}'))

        def incidents():
            response = client.get(
                api + "/v1/incidents", headers=OPERATOR, params={"service": ASSET_ID}
            )
            return response.raise_for_status().json()["incidents"]

        def detail(ident):
            return (
                client.get(api + f"/v1/incidents/{ident}", headers=OPERATOR)
                .raise_for_status()
                .json()
            )

        def match_alert(alertname):
            for item in incidents():
                incident = detail(item["id"])
                if any(
                    evidence["data"].get("alertname") == alertname
                    for evidence in incident["evidence"]
                ):
                    return incident

        def has_signal(ident, reason, health):
            return any(
                item["data"].get("signals", {}).get(ASSET_ID, {}).get("reason") == reason
                and item["data"]["signals"][ASSET_ID]["health"] == health
                for item in detail(ident)["evidence"]
            )

        def assert_recovery(ident, alertname):
            def resolved():
                value = detail(ident)
                return value if value["status"] == "resolved" else None

            final = wait_for(resolved)
            alerts = [entry["data"] for entry in final["evidence"] if entry["kind"] == "alert"]
            assert {item["status"] for item in alerts} == {"firing", "resolved"}
            assert {
                (item["environment"], item["asset_id"], item["alertname"]) for item in alerts
            } == {("lab", ASSET_ID, alertname)}
            assert final["mode"] == "replay" and not final["attempts"]
            samples = final["probes"][:3]
            assert len(samples) == 3
            assert all(
                sample["symptom_ok"]
                and sample["functional_ok"]
                and sample["details"]["postgres_authenticated_read"]
                and sample["details"]["signal"]["asset_id"] == ASSET_ID
                for sample in samples
            )
            times = [datetime.fromisoformat(sample["collected_at"]) for sample in reversed(samples)]
            assert all(
                (later - earlier).total_seconds() >= 1 for earlier, later in zip(times, times[1:])
            )
            print(f"REPLAY {alertname}: {ident}, three authenticated samples, zero attempts")
            return final

        bad_state = tmp_path / "not-a-directory"
        bad_state.touch()
        partial = launch(overrides={"HEALING_MONITOR_STATE_DIR": str(bad_state)})
        assert partial.wait(timeout=45) != 0
        assert "FileExistsError" in log.read_text()
        assert "UniqueViolation" not in log.read_text()
        assert_ports_released()
        native = launch()
        wait_startup()
        wait_for(lambda: up(1))
        assert "healing_build_db_ready 1" in client.get(exporter + "/metrics").text
        assert not incidents()

        collision = subprocess.run(cmd, env=env, capture_output=True, timeout=8)
        assert collision.returncode != 0
        assert "API cannot bind" in collision.stderr.decode()
        assert native.poll() is None and client.get(api + "/health/ready").is_success

        # Represents an unavailable Orders workload without stopping the optional monitored DB.
        with control.connect() as db:
            db.execute("ALTER DATABASE workload ALLOW_CONNECTIONS false")
            try:
                assert (
                    'asset_id="database",environment="lab"} NaN'
                    in client.get(controller + "/metrics").text
                )
                assert "healing_build_db_ready 1" in client.get(exporter + "/metrics").text
            finally:
                db.execute("ALTER DATABASE workload ALLOW_CONNECTIONS true")

        held = target.connect("monitored")
        try:
            target.ctl("stop", "-m", "smart", "-W")
            wait_for(lambda: bool(instant("healing_build_db_probe_status == 1")))
            first_failed = monotonic()
            failed = wait_for(lambda: match_alert("HealingBuildDbNotReady"), timeout=65)
            assert monotonic() - first_failed >= 27
            ident = failed["id"]
            wait_for(lambda: has_signal(ident, "postgres_rejecting_connections", "failed"))
            wait_for(
                lambda: any(item["kind"] == "lookup_runbook" for item in detail(ident)["evidence"])
            )
            assert any(
                item["kind"] == "read_metric" and any(v == "0" for _, v in item["data"]["samples"])
                for item in detail(ident)["evidence"]
            )
            monkeypatch.setenv("HEALING_API_URL", api)
            page = AppTest.from_file(Path.cwd() / "healing/dashboard.py")
            page.session_state["operator_token"] = "local-operator-demo"
            page.session_state["view"] = "Incident detail"
            page.session_state["selected_incident"] = ident
            page.run()
            assert not page.exception
            assert any("lookup_runbook · healing-build-db" in item.label for item in page.expander)
            assert any("postgres_rejecting_connections" in str(item.value) for item in page.json)
            assert any(item.label == "Inference" and item.value == "REPLAY" for item in page.metric)
        finally:
            held.close()

        wait_for(lambda: target.ctl("status", check=False) != 0)
        target.start()
        with target.connect() as db:
            db.execute("ALTER ROLE healing_probe NOLOGIN")
            wait_for(
                lambda: any(
                    sample["symptom_ok"] and not sample["functional_ok"]
                    for sample in detail(ident)["probes"]
                ),
                timeout=40,
            )
            assert detail(ident)["status"] == "verifying"
            db.execute("ALTER ROLE healing_probe LOGIN")
        assert_recovery(ident, "HealingBuildDbNotReady")

        proc = Path("/proc") / str(native.pid)
        child_pids = (proc / "task" / str(native.pid) / "children").read_text().split()
        exporter_pid = next(
            int(pid)
            for pid in child_pids
            if b"healing.postgres_monitor"
            in (Path("/proc") / pid / "cmdline").read_bytes().split(b"\0")
        )
        os.kill(exporter_pid, signal.SIGTERM)
        wait_for(lambda: up(0))
        lost = wait_for(lambda: match_alert("HealingBuildDbExporterUnreachable"), timeout=50)["id"]
        wait_for(lambda: has_signal(lost, "postgres_exporter_unreachable", "unknown"))
        assert native.poll() is None
        replacement = launch([sys.executable, "-m", "healing.postgres_monitor"])
        wait_for(lambda: up(1))
        assert_recovery(lost, "HealingBuildDbExporterUnreachable")

        stop(replacement)
        stop(native, signal.SIGINT)
        assert native.returncode == 0
        assert_ports_released()
        output.flush()
        output.seek(0)
        output.truncate()
        restarted = launch()
        wait_startup()
        wait_for(lambda: up(1))
        groups = (
            client.get(prometheus + "/api/v1/rules").raise_for_status().json()["data"]["groups"]
        )
        assert {"HealingBuildDbNotReady", "HealingBuildDbExporterUnreachable"} <= {
            rule["name"] for group in groups for rule in group["rules"]
        }
        assert {ident, lost} <= {item["id"] for item in incidents() if item["status"] == "resolved"}
        stop(restarted)
        assert_ports_released()
