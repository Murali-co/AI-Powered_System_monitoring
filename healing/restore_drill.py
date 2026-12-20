"""Backup and restore disposable execution state, then reconcile an interrupted step."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from healing.catalog import seed
from healing.config import settings
from healing.db import Attempt, Incident, Job, Plan, Reservation, engine, now, uid
from healing.domain import fingerprint
from healing.remediation import run_step


class ProviderFixture:
    def __init__(self, ledger):
        self.ledger = ledger
        self.lookups = 0

    def reconcile(self, key):
        self.lookups += 1
        return self.ledger.get(key)

    def apply(self, operation):
        raise AssertionError(f"restored execution attempted a second dispatch: {operation['key']}")


def open_database(url):
    previous = os.environ.get("SH_DATABASE_URL")
    os.environ["SH_DATABASE_URL"] = url.render_as_string(hide_password=False)
    current = engine()
    current.dispose()
    engine.cache_clear()
    settings.cache_clear()
    if previous is not None and previous == os.environ["SH_DATABASE_URL"]:
        raise RuntimeError("drill database must differ from the application database")
    return engine()


def libpq_command(program, url, *args):
    password = url.password
    parameters = {"host": url.host, "port": url.port or 5432, "user": url.username}
    with TemporaryDirectory(prefix="healing-pgpass-") as location:
        env = {**os.environ}
        if password:
            path = Path(location) / "pgpass"
            fields = [url.host, str(parameters["port"]), url.database, url.username, password]
            value = ":".join(field.replace("\\", "\\\\").replace(":", "\\:") for field in fields)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(value + "\n")
            env["PGPASSFILE"] = str(path)
        subprocess.run(
            [
                program,
                "--no-password",
                "--host",
                parameters["host"],
                "--port",
                str(parameters["port"]),
                "--username",
                parameters["user"],
                "--dbname",
                url.database,
                *args,
            ],
            env=env,
            check=True,
        )


def exercise(admin_url):
    from alembic import command
    from alembic.config import Config

    origin = make_url(admin_url)
    if origin.host not in {"127.0.0.1", "localhost", "::1"} or settings().environment != "lab":
        raise SystemExit(
            "The restore drill requires a disposable loopback PostgreSQL server in lab mode"
        )
    nonce = uid().replace("-", "")[:12]
    source, target = (
        origin.set(database=f"healing_drill_{label}_{nonce}") for label in ("source", "target")
    )
    created = []
    dsn = origin.set(drivername="postgresql").render_as_string(hide_password=False)
    provider = ProviderFixture({})
    with psycopg.connect(dsn, autocommit=True) as admin:
        try:
            for url in (source, target):
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(url.database)))
                created.append(url.database)
            source_db = open_database(source)
            command.upgrade(Config("alembic.ini"), "head")
            with Session(source_db) as db, db.begin():
                seed(db, settings())
                incident = Incident(
                    environment="lab",
                    asset_id="orders",
                    service="orders",
                    severity="warning",
                    summary="Interrupted restore drill",
                    mode="replay",
                    status="executing",
                )
                db.add(incident)
                db.flush()
                key = fingerprint([incident.id, 1, "step-1"])
                plan = {"steps": [{"id": "step-1"}]}
                db.add(
                    Plan(
                        incident_id=incident.id,
                        version=1,
                        body=plan,
                        digest=fingerprint(plan),
                        expires_at=now(),
                    )
                )
                db.add(
                    Attempt(
                        key=key,
                        incident_id=incident.id,
                        version=1,
                        step_id="step-1",
                        asset_id="orders",
                        status="dispatching",
                    )
                )
                db.flush()
                db.add(Reservation(asset_id="orders", attempt_key=key))
                job = Job(
                    key=f"{incident.id}:step:1:step-1",
                    incident_id=incident.id,
                    environment="lab",
                    kind="execute",
                    payload={"version": 1, "step_id": "step-1"},
                )
                db.add(job)
                db.flush()
                job_id = job.id
            provider.ledger[key] = {"key": key, "status": "applied", "generation": 1}
            with TemporaryDirectory(prefix="healing-restore-") as directory:
                dump = str(Path(directory) / "backup.dump")
                libpq_command("pg_dump", source, "--format=custom", "--file", dump)
                libpq_command("pg_restore", target, "--exit-on-error", dump)
            restored = open_database(target)
            with restored.connect() as connection:
                run_step(connection, job_id, settings(), reads=None, writes=provider)
                run_step(connection, job_id, settings(), reads=None, writes=provider)
            with Session(restored) as db:
                assert db.get(Attempt, key).status == "succeeded"
                assert db.get(Reservation, "orders") is None
                assert provider.lookups == 1
            return {
                "mode": "replay",
                "backup": "pg_dump",
                "restore": "pg_restore",
                "reconciliations": provider.lookups,
                "write_dispatches_after_restore": 0,
                "status": "passed",
            }
        finally:
            engine().dispose()
            for name in reversed(created):
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def main():
    url = os.environ.get("HEALING_DRILL_ADMIN_URL")
    if not url:
        raise SystemExit("Set HEALING_DRILL_ADMIN_URL to the disposable PostgreSQL admin URL.")
    print(json.dumps(exercise(url)))


if __name__ == "__main__":
    main()
