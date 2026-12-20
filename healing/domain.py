import hashlib
import json
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from healing.db import Audit, Incident, Job, now

log = logging.getLogger("healing")
TRANSITIONS = {
    "open": {"investigating", "escalated", "needs_review"},
    "investigating": {"awaiting_approval", "verifying", "escalated", "needs_review"},
    "awaiting_approval": {"approved", "investigating", "verifying", "needs_review", "escalated"},
    "approved": {"executing", "needs_review", "escalated"},
    "executing": {"verifying", "needs_review", "escalated"},
    "verifying": {"resolved", "investigating", "needs_review", "escalated"},
    "needs_review": {"investigating", "awaiting_approval", "escalated"},
    "escalated": {"investigating"},
    "resolved": set(),
}


def fingerprint(body):
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def audit(db, incident, event, actor, **detail):
    db.add(Audit(incident_id=incident.id, event=event, actor=actor, detail=detail))
    log.info(
        json.dumps(
            {
                "incident_id": incident.id,
                "mode": incident.mode,
                "event": event,
                "actor": actor,
                "reason": detail.get("reason"),
            }
        )
    )


def transition(db, incident, state, reason, actor="worker"):
    old = incident.status
    if old != state and state not in TRANSITIONS[old]:
        raise ValueError(f"Illegal incident transition {old} -> {state}")
    incident.status, incident.reason, incident.updated_at = state, reason, now()
    audit(db, incident, "transition", actor, prior=old, status=state, reason=reason)


def enqueue(db, incident, kind, key, *, delay=0, **payload):
    db.execute(
        insert(Job)
        .values(
            key=f"{incident.id}:{key}",
            incident_id=incident.id,
            environment=incident.environment,
            kind=kind,
            payload=payload,
            status="pending",
            attempts=0,
            available_at=now() + timedelta(seconds=delay),
        )
        .on_conflict_do_nothing(index_elements=[Job.key])
    )


def locked_incident(db, incident_id):
    return db.scalar(select(Incident).where(Incident.id == incident_id).with_for_update())


def fields(row, omit=()):
    return {
        column.key: getattr(row, column.key)
        for column in row.__table__.columns
        if column.key not in omit
    }
