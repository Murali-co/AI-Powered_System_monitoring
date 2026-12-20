from datetime import timedelta

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from healing.db import Job, now


def claim(connection, environment):
    with Session(connection) as db, db.begin():
        clock = now()
        candidate_ids = db.execute(
            select(Job.id, Job.incident_id)
            .where(
                Job.environment == environment,
                Job.available_at <= clock,
                or_(
                    Job.status == "pending", (Job.status == "running") & (Job.lease_until <= clock)
                ),
            )
            .order_by(Job.available_at, Job.id)
            .limit(30)
        ).all()
        for job_id, incident_id in candidate_ids:
            if not db.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), {"key": incident_id}
            ):
                continue
            job = db.scalar(
                select(Job)
                .where(
                    Job.id == job_id,
                    Job.available_at <= clock,
                    or_(
                        Job.status == "pending",
                        (Job.status == "running") & (Job.lease_until <= clock),
                    ),
                )
                .with_for_update(skip_locked=True)
            )
            if job:
                job.status = "running"
                job.attempts += 1
                job.lease_until = clock + timedelta(seconds=45)
                return job_id, incident_id
            db.execute(
                text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), {"key": incident_id}
            )
    return None


def release(connection, incident_id):
    try:
        connection.execute(
            text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), {"key": incident_id}
        )
        connection.commit()
    except Exception:
        connection.invalidate()
        raise


def finish(db, job):
    job.status, job.lease_until = "done", None


def postpone(db, job, delay):
    job.status, job.lease_until = "pending", None
    job.available_at = now() + timedelta(seconds=delay)
