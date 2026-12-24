from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from healing.auth import Principal, authenticate, require
from healing.config import settings
from healing.db import (
    Alert,
    Asset,
    Attempt,
    Audit,
    Decision,
    Dependency,
    Evidence,
    Incident,
    Job,
    Pause,
    Plan,
    Probe,
    engine,
    now,
)
from healing.domain import audit, enqueue, fields, fingerprint, locked_incident, transition
from healing.telemetry import INGEST_LAG, QUEUE_AGE, REQUESTS, VERIFY_AGE, configure, span


@asynccontextmanager
async def lifespan(_app):
    configure()
    yield


app = FastAPI(title="Self-Healing Infrastructure AI", lifespan=lifespan)


@app.middleware("http")
async def instrument(request, call_next):
    with span("api.request", method=request.method) as trace:
        response = await call_next(request)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        trace.set_attribute("http.route", route)
        trace.set_attribute("http.status_code", response.status_code)
        REQUESTS.labels(route, str(response.status_code)).inc()
        response.headers["Cache-Control"] = "no-store"
        return response


class Report(BaseModel):
    environment: str = Field(max_length=30)
    asset_id: str | None = Field(default=None, max_length=100)
    severity: str = Field(default="warning", pattern="^(info|warning|critical)$")
    summary: str = Field(min_length=1, max_length=1000)


class IncomingAlert(BaseModel):
    status: str = Field(pattern="^(firing|resolved)$")
    labels: dict[str, str] = Field(max_length=35)
    annotations: dict[str, str] = Field(default_factory=dict, max_length=30)
    fingerprint: str = Field(min_length=1, max_length=200)
    startsAt: datetime
    endsAt: datetime | None = None


class AlertBatch(BaseModel):
    alerts: list[IncomingAlert] = Field(min_length=1, max_length=50)


class Review(BaseModel):
    verdict: str = Field(pattern="^(approve|reject)$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    comment: str = Field(default="", max_length=1000)


class PauseRequest(BaseModel):
    enabled: bool


def get_asset(db, asset_id, environment):
    if asset_id is None:
        return None
    asset = db.get(Asset, asset_id)
    if not asset or asset.environment != environment:
        raise HTTPException(422, "Asset is outside the registered environment")
    return asset


def get_incident(db, incident_id, principal):
    incident = db.get(Incident, incident_id)
    if not incident:
        raise HTTPException(404, "Incident not found")
    require(principal, "read", incident.environment, incident.asset_id)
    return incident


def add_report(db, report, asset, principal, correlation=None):
    incident = Incident(
        environment=report.environment,
        asset_id=report.asset_id,
        service=asset.service if asset else None,
        severity=report.severity,
        summary=report.summary,
        mode=settings().mode,
        correlation=correlation,
    )
    db.add(incident)
    db.flush()
    audit(db, incident, "incident_created", principal.subject, reason="reported")
    return incident


@app.post("/v1/incidents", status_code=201)
def report(body: Report, principal: Principal = Depends(authenticate)):
    require(principal, "report", body.environment, body.asset_id)
    with Session(engine()) as db, db.begin():
        asset = get_asset(db, body.asset_id, body.environment)
        incident = add_report(db, body, asset, principal)
        enqueue(db, incident, "agent", "report", trigger="report")
        return fields(incident)


@app.post("/v1/alerts", status_code=202)
def receive_alerts(body: AlertBatch, principal: Principal = Depends(authenticate)):
    result = [None] * len(body.alerts)
    with Session(engine()) as db, db.begin():
        prepared = []
        for index, alert in enumerate(body.alerts):
            environment = alert.labels.get("environment", "")
            asset_id = alert.labels.get("asset_id", "")
            require(principal, "alert", environment, asset_id)
            asset = get_asset(db, asset_id, environment)
            correlation = fingerprint([principal.subject, environment, asset_id, alert.fingerprint])
            occurred = alert.endsAt if alert.status == "resolved" else alert.startsAt
            if (
                occurred is None
                or occurred.utcoffset() is None
                or alert.startsAt.utcoffset() is None
                or occurred < alert.startsAt
            ):
                raise HTTPException(422, "Alert event time is invalid")
            prepared.append((correlation, asset, alert, occurred, index))
        # Lock in stable order for webhook batches with overlapping correlations.
        for correlation in sorted({item[0] for item in prepared}):
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 1))"),
                {"key": correlation},
            )
        for correlation, asset, alert, occurred, index in sorted(
            prepared, key=lambda item: (item[3], item[2].status)
        ):
            key = fingerprint([correlation, alert.status, occurred.timestamp()])
            prior = db.get(Alert, key)
            if prior:
                result[index] = {"incident_id": prior.incident_id, "duplicate": True}
                continue
            incident = db.scalar(
                select(Incident)
                .where(Incident.correlation == correlation, Incident.status != "resolved")
                .with_for_update()
            )
            if not incident and alert.status == "resolved":
                result[index] = {"incident_id": None, "reason": "no_open_incident"}
                continue
            if not incident:
                severity = alert.labels.get("severity", "warning")
                report = Report(
                    environment=asset.environment,
                    asset_id=asset.id,
                    summary=alert.annotations.get("summary", "Monitoring alert")[:1000]
                    or "Monitoring alert",
                    severity=severity if severity in {"info", "warning", "critical"} else "warning",
                )
                incident = add_report(db, report, asset, principal, correlation)
            if alert.status == "resolved":
                latest = db.scalar(
                    select(Alert.occurred_at)
                    .where(Alert.incident_id == incident.id, Alert.status == "firing")
                    .order_by(Alert.occurred_at.desc())
                    .limit(1)
                )
                if latest and (occurred < latest or alert.startsAt < latest):
                    result[index] = {"incident_id": incident.id, "reason": "stale_resolution"}
                    continue
            db.add(
                Alert(
                    key=key,
                    incident_id=incident.id,
                    source=principal.subject,
                    fingerprint=alert.fingerprint,
                    status=alert.status,
                    occurred_at=occurred,
                )
            )
            db.add(
                Evidence(
                    incident_id=incident.id,
                    kind="alert",
                    asset_id=asset.id,
                    data={
                        "status": alert.status,
                        "environment": asset.environment,
                        "asset_id": asset.id,
                        "alertname": alert.labels.get("alertname", "")[:100],
                        "fingerprint": alert.fingerprint,
                        "occurred_at": occurred.isoformat(),
                    },
                )
            )
            INGEST_LAG.observe(max(0, (now() - occurred).total_seconds()))
            audit(db, incident, f"alert_{alert.status}", principal.subject, alert_key=key)
            enqueue(db, incident, "agent", f"alert:{key}", trigger=f"alert_{alert.status}")
            db.flush()
            result[index] = {"incident_id": incident.id, "duplicate": False}
    return {"events": result}


@app.get("/v1/incidents")
def list_incidents(
    principal: Principal = Depends(authenticate),
    status: str | None = None,
    environment: str | None = None,
    severity: str | None = None,
    service: str | None = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    environment = environment or principal.environment
    grants = principal.grants.get("read", [])
    if principal.environment != environment or not grants:
        raise HTTPException(403, "Scope denied")
    stmt = select(Incident).where(Incident.environment == environment)
    if "*" not in grants:
        stmt = stmt.where(Incident.asset_id.in_(grants))
    for column, value in [
        (Incident.status, status),
        (Incident.severity, severity),
        (Incident.service, service),
    ]:
        if value:
            stmt = stmt.where(column == value)
    with Session(engine()) as db:
        rows = list(
            db.scalars(
                stmt.order_by(Incident.created_at.desc(), Incident.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
        return {
            "mode": settings().mode,
            "incidents": [fields(row) for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None,
        }


def by_incident(db, table, incident_id, order, limit=200):
    return [
        fields(row)
        for row in db.scalars(
            select(table).where(table.incident_id == incident_id).order_by(*order).limit(limit)
        )
    ]


@app.get("/v1/incidents/{incident_id}")
def detail(incident_id: str, principal: Principal = Depends(authenticate)):
    with Session(engine()) as db:
        incident = get_incident(db, incident_id, principal)
        asset = db.get(Asset, incident.asset_id) if incident.asset_id else None
        deps = db.scalars(
            select(Asset)
            .join(Dependency, Asset.id == Dependency.dependency_id)
            .where(
                Dependency.asset_id == incident.asset_id, Asset.environment == incident.environment
            )
            .order_by(Asset.id)
        )
        return {
            **fields(incident),
            "asset": fields(asset) if asset else None,
            "dependencies": [fields(dep) for dep in deps],
            "evidence": by_incident(
                db, Evidence, incident_id, [Evidence.collected_at.desc(), Evidence.id.desc()]
            ),
            "plans": by_incident(db, Plan, incident_id, [Plan.version.desc()]),
            "decisions": by_incident(db, Decision, incident_id, [Decision.created_at, Decision.id]),
            "attempts": by_incident(db, Attempt, incident_id, [Attempt.created_at, Attempt.key]),
            "probes": by_incident(db, Probe, incident_id, [Probe.id.desc()]),
        }


@app.post("/v1/incidents/{incident_id}/plans/{version}/decision")
def decide(
    incident_id: str, version: int, body: Review, principal: Principal = Depends(authenticate)
):
    with Session(engine()) as db, db.begin():
        incident = locked_incident(db, incident_id)
        if not incident:
            raise HTTPException(404, "Incident not found")
        if not principal.permits("approve", incident.environment, incident.asset_id):
            audit(db, incident, "decision_denied", principal.subject, reason="scope_denied")
            return JSONResponse({"detail": "Scope denied"}, 403)
        plan = db.get(Plan, (incident.id, version))
        targets = {step["target"] for step in plan.body["steps"]} if plan else set()
        if plan and any(
            not principal.permits("approve", incident.environment, asset) for asset in targets
        ):
            audit(db, incident, "decision_denied", principal.subject, reason="scope_denied")
            return JSONResponse({"detail": "Scope denied"}, 403)
        prior = db.scalar(
            select(Decision).where(
                Decision.incident_id == incident.id,
                Decision.version == version,
                Decision.actor == principal.subject,
            )
        )
        latest = db.scalar(select(func.max(Plan.version)).where(Plan.incident_id == incident.id))
        reason = None
        if not plan or latest != version:
            reason = "superseded_plan"
        elif plan.expires_at <= now():
            reason = "expired_approval"
        elif plan.digest != body.digest or fingerprint(plan.body) != plan.digest:
            reason = "altered_plan"
        elif prior and (prior.verdict, prior.digest, prior.comment) == (
            body.verdict,
            body.digest,
            body.comment,
        ):
            return {"status": incident.status, "duplicate": True}
        elif prior or incident.status != "awaiting_approval":
            reason = "decision_closed"
        if reason:
            audit(
                db, incident, "decision_denied", principal.subject, reason=reason, version=version
            )
            if reason == "expired_approval" and incident.status == "awaiting_approval":
                transition(db, incident, "needs_review", reason, principal.subject)
                enqueue(db, incident, "agent", f"expired:{version}", trigger=reason)
            return JSONResponse({"detail": reason}, 409)
        decision = Decision(
            incident_id=incident.id,
            version=version,
            actor=principal.subject,
            verdict=body.verdict,
            digest=body.digest,
            comment=body.comment,
            grant_expires_at=principal.expires_at,
        )
        db.add(decision)
        db.flush()
        audit(
            db,
            incident,
            "decision_recorded",
            principal.subject,
            verdict=body.verdict,
            version=version,
            digest=body.digest,
        )
        needed = 2 if plan.body["high_impact"] else 1
        approvals = db.scalar(
            select(func.count())
            .select_from(Decision)
            .where(
                Decision.incident_id == incident.id,
                Decision.version == version,
                Decision.verdict == "approve",
                (Decision.grant_expires_at.is_(None) | (Decision.grant_expires_at > now())),
            )
        )
        if body.verdict == "reject":
            transition(db, incident, "needs_review", "operator_rejected", principal.subject)
        elif approvals >= needed:
            transition(db, incident, "approved", "operator_approved", principal.subject)
        else:
            audit(
                db,
                incident,
                "approval_pending",
                principal.subject,
                reason="second_approval_required",
                version=version,
            )
        enqueue(db, incident, "agent", f"decision:{decision.id}", trigger="decision")
        return {"status": incident.status, "approvals": approvals, "required": needed}


@app.get("/v1/incidents/{incident_id}/timeline")
def timeline(
    incident_id: str, after: int = Query(0, ge=0), principal: Principal = Depends(authenticate)
):
    with Session(engine()) as db:
        incident = get_incident(db, incident_id, principal)
        rows = list(
            db.scalars(
                select(Audit)
                .where(Audit.incident_id == incident.id, Audit.id > after)
                .order_by(Audit.id)
                .limit(501)
            )
        )
        return {
            "mode": incident.mode,
            "events": [fields(row) for row in rows[:500]],
            "next_after": rows[499].id if len(rows) > 500 else None,
        }


@app.get("/v1/control/pause")
def pause_status(principal: Principal = Depends(authenticate)):
    require(principal, "pause", principal.environment)
    with Session(engine()) as db:
        record = db.get(Pause, principal.environment)
        return {"enabled": record.enabled if record else False, "rollout": settings().rollout}


@app.put("/v1/control/pause")
def set_pause(body: PauseRequest, principal: Principal = Depends(authenticate)):
    require(principal, "pause", principal.environment)
    with Session(engine()) as db, db.begin():
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 2))"),
            {"key": principal.environment},
        )
        db.merge(
            Pause(
                environment=principal.environment,
                enabled=body.enabled,
                actor=principal.subject,
                updated_at=now(),
            )
        )
        return {"enabled": body.enabled, "rollout": settings().rollout}


@app.get("/health/live")
def live():
    return {"status": "live"}


@app.get("/health/ready")
def ready():
    config = settings()
    try:
        with engine().connect() as connection:
            if (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
                != "0002"
            ):
                return JSONResponse({"status": "migration_required"}, 503)
    except Exception:
        return JSONResponse({"status": "database_unavailable"}, 503)
    result = {"status": "ready", "database": "ready", "mode": config.mode, "agent": "replay"}
    if config.mode == "live":
        try:
            response = httpx.get(
                f"{config.gateway_url.rstrip('/')}/health", timeout=2, follow_redirects=False
            )
            response.raise_for_status()
            result["agent"] = "gateway_reachable"
        except httpx.HTTPError:
            result.update(status="degraded", agent="gateway_unavailable")
            return JSONResponse(result, 503)
    return result


@app.get("/metrics", include_in_schema=False)
def metrics():
    try:
        with Session(engine()) as db:
            first = db.scalar(
                select(func.min(Job.available_at)).where(
                    Job.status.in_(["pending", "running"]),
                    Job.available_at <= now(),
                    Job.environment == settings().environment,
                )
            )
            verify = db.scalar(
                select(func.min(Incident.updated_at)).where(
                    Incident.status == "verifying",
                    Incident.environment == settings().environment,
                )
            )
        QUEUE_AGE.set((now() - first).total_seconds() if first else 0)
        VERIFY_AGE.set((now() - verify).total_seconds() if verify else 0)
    except Exception:
        return Response(status_code=503)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/assets")
def assets(principal: Principal = Depends(authenticate)):
    grants = principal.grants.get("read", [])
    if not grants:
        raise HTTPException(403, "Scope denied")
    query = select(Asset).where(Asset.environment == principal.environment).order_by(Asset.id)
    if "*" not in grants:
        query = query.where(Asset.id.in_(grants))
    with Session(engine()) as db:
        return {
            "environment": principal.environment,
            "assets": [fields(asset) for asset in db.scalars(query)],
        }
