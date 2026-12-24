import logging
import signal
from time import sleep

from prometheus_client import start_http_server
from sqlalchemy import text
from sqlalchemy.orm import Session

from healing.adapters import Reads
from healing.agent import handoff, run_agent
from healing.config import settings
from healing.db import Job, engine
from healing.domain import audit, locked_incident
from healing.jobs import claim, finish, postpone, release
from healing.model import ModelFailure, OpenClaw
from healing.policy import Blocked
from healing.remediation import HttpWrites, agent_outcome, expire_plan, run_probe, run_step
from healing.replay import Replay
from healing.telemetry import JOB_EVENTS, configure, span

log = logging.getLogger(__name__)


def once(config, reads, model, writes):
    with engine().connect() as connection:
        claimed = claim(connection, config.environment)
        if not claimed:
            return False
        job_id, incident_id = claimed
        try:
            with Session(connection) as db:
                kind = db.get(Job, job_id).kind
            with span("worker.job", incident_id=incident_id, kind=kind):
                if kind == "agent":
                    run_agent(connection, job_id, config, reads, agent_outcome, model)
                elif kind == "execute":
                    run_step(connection, job_id, config, reads, writes)
                with Session(connection) as db, db.begin():
                    job = db.get(Job, job_id)
                    if kind in {"expire", "verify"}:
                        incident = locked_incident(db, incident_id)
                        if kind == "expire":
                            expire_plan(db, job, incident)
                        else:
                            run_probe(db, job, incident, reads, config)
                    finish(db, job)
            JOB_EVENTS.labels(kind, "complete").inc()
        except (ModelFailure, Blocked) as exc:
            with Session(connection) as db, db.begin():
                job = db.get(Job, job_id)
                incident = locked_incident(db, incident_id)
                if isinstance(exc, ModelFailure) and job.attempts < 3:
                    audit(
                        db,
                        incident,
                        "agent_retry",
                        "worker",
                        reason=exc.reason,
                        attempt=job.attempts,
                    )
                    postpone(db, job, 2**job.attempts)
                else:
                    handoff(
                        db,
                        incident,
                        exc.reason,
                        "Review the recorded condition and contact the owning on-call.",
                    )
                    finish(db, job)
            JOB_EVENTS.labels(kind, "policy_or_model_error").inc()
        except Exception:
            log.exception(
                "Worker job failed incident_id=%s job_id=%s mode=%s",
                incident_id,
                job_id,
                config.mode,
            )
            with Session(connection) as db, db.begin():
                job = db.get(Job, job_id)
                incident = locked_incident(db, incident_id)
                if job.attempts < 3:
                    audit(
                        db,
                        incident,
                        "worker_retry",
                        "worker",
                        reason="worker_failure",
                        attempt=job.attempts,
                    )
                    postpone(db, job, 2**job.attempts)
                else:
                    handoff(
                        db,
                        incident,
                        "worker_failure",
                        "Inspect the durable attempt and reconcile with the provider before retry.",
                    )
                    finish(db, job)
            JOB_EVENTS.labels(kind, "failure").inc()
        finally:
            release(connection, incident_id)
    return True


def main():
    configure()
    config = settings()
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    with engine().connect() as connection:
        connection.execute(text("SELECT id FROM jobs LIMIT 1"))
    if config.worker_metrics_port:
        start_http_server(config.worker_metrics_port, addr=config.worker_metrics_host)
    reads = Reads(config)
    model = Replay() if config.mode == "replay" else OpenClaw(config)
    writes = HttpWrites(config)
    log.info(
        "Worker running mode=%s environment=%s rollout=%s",
        config.mode,
        config.environment,
        config.rollout,
    )
    while running:
        try:
            if not once(config, reads, model, writes):
                sleep(0.35)
        except Exception:
            log.exception("Worker queue unavailable mode=%s", config.mode)
            sleep(2)


if __name__ == "__main__":
    main()
