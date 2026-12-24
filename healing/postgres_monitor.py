"""Readiness telemetry and authenticated recovery for the optional lab PostgreSQL asset."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic

import psycopg
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

ASSET_ID = "healing-build-db"
JOB = ASSET_ID
READY_METRIC = "healing_build_db_ready"
STATUS_METRIC = "healing_build_db_probe_status"
STATUS = {
    0: ("healthy", "postgres_accepting_connections"),
    1: ("failed", "postgres_rejecting_connections"),
    2: ("unknown", "postgres_no_response"),
    3: ("unknown", "readiness_probe_misconfigured"),
    4: ("unknown", "readiness_probe_timed_out"),
}


def probe_environment():
    return {key: os.environ[key] for key in ("PATH", "LANG") if key in os.environ}


def readiness(host, port, user="", database=""):
    if "=" in database or database.startswith(("postgres:", "postgresql:")):
        return 3
    command = ["pg_isready", "-h", host, "-p", str(port), "-t", "2", "-q"]
    if user:
        command.extend(["-U", user])
    if database:
        command.extend(["-d", database])
    try:
        returncode = subprocess.run(
            command,
            env=probe_environment(),
            timeout=3,
            check=False,
        ).returncode
        return returncode if returncode in (0, 1, 2) else 3
    except subprocess.TimeoutExpired:
        return 4
    except OSError:
        return 3


def authenticated_read(config):
    dsn = config.build_db_recovery_url.get_secret_value()
    if not dsn:
        return False, "postgres_recovery_unconfigured"
    try:
        url = make_url(dsn)
        valid = (
            url.get_backend_name() == "postgresql"
            and url.host == config.build_db_host
            and (url.port or 5432) == config.build_db_port
            and url.username
            and url.password
            and url.database
            and not set(url.query) - {"sslmode"}
        )
        if not valid:
            return False, "postgres_recovery_target_mismatch"
        arguments = {
            "host": config.build_db_host,
            "port": config.build_db_port,
            "dbname": url.database,
            "user": url.username,
            "password": url.password,
            "sslmode": url.query.get("sslmode", "prefer"),
        }
        result = subprocess.run(
            [sys.executable, "-m", "healing.postgres_monitor", "--authenticated-read"],
            input=json.dumps(arguments),
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=probe_environment(),
            timeout=5,
            check=False,
        )
    except (ArgumentError, ValueError, TypeError):
        return False, "postgres_recovery_misconfigured"
    except subprocess.TimeoutExpired:
        return False, "postgres_authenticated_select_timed_out"
    except OSError:
        return False, "postgres_recovery_unavailable"
    if result.returncode == 0:
        return True, "postgres_authenticated_select_ok"
    return False, "postgres_authenticated_select_failed"


def select_one(arguments):
    try:
        with psycopg.connect(
            **arguments,
            require_auth="scram-sha-256",
            connect_timeout=2,
            options="-c statement_timeout=2000 -c default_transaction_read_only=on",
        ) as db:
            return db.execute("SELECT 1").fetchone() == (1,)
    except psycopg.Error:
        return False


def main():
    host = os.environ.get("SH_BUILD_DB_HOST", "127.0.0.1")
    port = int(os.environ.get("SH_BUILD_DB_PORT", "55438"))
    exporter_port = int(os.environ.get("SH_BUILD_DB_EXPORTER_PORT", "19187"))
    user = os.environ.get("SH_BUILD_DB_READINESS_USER", "")
    database = os.environ.get("SH_BUILD_DB_READINESS_DATABASE", "")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/-/ready":
                self.send_response(200)
                self.end_headers()
                return
            if self.path != "/metrics":
                self.send_error(404)
                return
            started = monotonic()
            status = readiness(host, port, user, database)
            values = [
                f"# TYPE {STATUS_METRIC} gauge",
                f"{STATUS_METRIC} {status}",
                "# TYPE healing_build_db_probe_duration_seconds gauge",
                f"healing_build_db_probe_duration_seconds {monotonic() - started:.6f}",
                f"# TYPE {READY_METRIC} gauge",
            ]
            if status in (0, 1, 2):
                values.append(f"{READY_METRIC} {int(status == 0)}")
            payload = ("\n".join(values) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", exporter_port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1:] == ["--authenticated-read"]:
        raise SystemExit(0 if select_one(json.load(sys.stdin)) else 1)
    main()
