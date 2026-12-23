import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from healing.db import (
    Alert,
    Asset,
    Attempt,
    Decision,
    Dependency,
    Evidence,
    Job,
    Pause,
    Plan,
    Probe,
    Reservation,
    now,
)
from healing.domain import audit, enqueue, fingerprint, locked_incident, transition
from healing.policy import OPERATIONS, Blocked, authorization, recovery
from healing.postgres_monitor import ASSET_ID, authenticated_read

log = logging.getLogger(__name__)


def last_plan(db, incident):
    return db.scalar(
        select(Plan).where(Plan.incident_id == incident.id).order_by(Plan.version.desc()).limit(1)
    )


def prior_attempts(db, incident, version):
    return {
        attempt.step_id: attempt
        for attempt in db.scalars(
            select(Attempt).where(Attempt.incident_id == incident.id, Attempt.version == version)
        )
    }


def eligible_operation(config, name, target, *, dispatch=False):
    operation = OPERATIONS.get(name)
    if not operation or operation.target != target:
        return False
    if config.environment == "lab":
        return not dispatch or bool(config.lab_writer_token.get_secret_value())
    if config.rollout == "shadow":
        return not dispatch
    return (
        config.rollout == "active"
        and f"{target}:{name}" in config.write_allowlist
        and bool(config.change_adapter_url and config.change_adapter_token.get_secret_value())
    )


def asset_dependencies(db, target):
    return list(
        db.scalars(
            select(Dependency.dependency_id)
            .where(Dependency.asset_id == target)
            .order_by(Dependency.dependency_id)
        )
    )


def prior_signals(db, incident, needed, max_age):
    records = db.scalars(
        select(Evidence)
        .where(
            Evidence.incident_id == incident.id,
            Evidence.collected_at >= now() - timedelta(seconds=max_age),
            Evidence.kind.in_(["read_health", "read_dependencies", "read_revision"]),
        )
        .order_by(Evidence.collected_at.desc(), Evidence.id.desc())
        .limit(60)
    )
    found = {}
    for record in records:
        for key, signal in record.data.get("signals", {}).items():
            if key in needed and key not in found:
                found[key] = signal, record.id
        missing = record.data.get("asset_id")
        if missing in needed and missing not in found:
            found[missing] = ({"health": "unknown"}, record.id)
    if not needed <= set(found) or any(
        signal["health"] == "unknown" for signal, _ in found.values()
    ):
        raise Blocked("missing_evidence")
    return found


def propose(db, incident, outcome, config):
    if incident.status not in {"investigating", "needs_review", "awaiting_approval"}:
        raise Blocked("proposal_state_conflict")
    if incident.status == "awaiting_approval":
        raise Blocked("proposal_awaiting_operator")
    scope = {incident.asset_id, *asset_dependencies(db, incident.asset_id)}
    targets = {item.target for item in outcome.steps}
    if len(targets) != len(outcome.steps):
        raise Blocked("duplicate_plan_target")
    steps, all_evidence = [], set()
    high_impact = False
    for index, item in enumerate(outcome.steps, 1):
        if item.target not in scope or not eligible_operation(config, item.operation, item.target):
            raise Blocked("unsupported_or_out_of_scope_operation")
        deps = asset_dependencies(db, item.target)
        evidence = prior_signals(db, incident, {item.target, *deps}, config.evidence_max_age)
        observed = evidence[item.target][0]
        operation = OPERATIONS[item.operation]
        high_impact |= operation.high_impact
        if any(evidence[key][0]["health"] != "healthy" for key in deps):
            raise Blocked("dependency_unhealthy")
        if item.operation.startswith("restart") and (
            observed["health"] != "failed" or observed.get("cause") != "local"
        ):
            raise Blocked("restart_precondition_failed")
        if item.operation == "restore_orders" and observed["configuration"] != "broken":
            raise Blocked("restore_precondition_failed")
        requirements = [
            {
                "asset_id": key,
                "health": evidence[key][0]["health"],
                "configuration": evidence[key][0]["configuration"],
            }
            for key in deps
        ]
        all_evidence.update(record_id for _, record_id in evidence.values())
        steps.append(
            {
                "id": f"step-{index}",
                "operation": item.operation,
                "tool_version": 1,
                "target": item.target,
                "environment": incident.environment,
                "arguments": {"configuration": "stable"}
                if item.operation == "restore_orders"
                else {},
                "revision": observed["revision"],
                "expected_health": observed["health"],
                "expected_cause": observed.get("cause"),
                "expected_configuration": observed["configuration"],
                "generation": observed.get("generation", 0),
                "dependencies": requirements,
                "max_evidence_age": config.evidence_max_age,
                "impact": operation.impact,
                "compensation": None,
            }
        )
    previous = last_plan(db, incident)
    version = previous.version + 1 if previous else 1
    expires = now() + timedelta(seconds=config.plan_ttl)
    summary = "".join(c for c in outcome.summary if c.isprintable())[:500]
    body = {
        "incident_id": incident.id,
        "environment": incident.environment,
        "version": version,
        "high_impact": high_impact,
        "summary": summary,
        "steps": steps,
        "evidence_ids": sorted(all_evidence),
        "expires_at": expires.isoformat(),
        "verification": {
            "window_seconds": config.probe_window,
            "interval_seconds": config.probe_interval,
            "samples": 3,
            "checks": ["symptom", "test order", "fix-specific signal", "dependencies"],
        },
    }
    db.add(
        Plan(
            incident_id=incident.id,
            version=version,
            body=body,
            digest=fingerprint(body),
            expires_at=expires,
        )
    )
    incident.hypotheses = [summary]
    audit(db, incident, "plan_proposed", "agent", version=version, rollout=config.rollout)
    if config.rollout == "shadow":
        audit(
            db, incident, "recommendation_recorded", "agent", reason="shadow_mode", version=version
        )
        transition(db, incident, "needs_review", "shadow_mode", "agent")
    else:
        transition(db, incident, "awaiting_approval", "plan_proposed", "agent")
        enqueue(db, incident, "expire", f"expire:{version}", delay=config.plan_ttl, version=version)


def matching_plan(db, incident, version):
    plan = last_plan(db, incident)
    if not plan or plan.version != version:
        raise Blocked("superseded_plan")
    if (
        fingerprint(plan.body) != plan.digest
        or plan.body["incident_id"] != incident.id
        or plan.body["environment"] != incident.environment
        or plan.body["version"] != version
        or datetime.fromisoformat(plan.body["expires_at"]) != plan.expires_at
    ):
        raise Blocked("altered_plan")
    return plan


def next_step(db, incident, plan, step_id):
    attempts = prior_attempts(db, incident, plan.version)
    for step in plan.body["steps"]:
        attempt = attempts.get(step["id"])
        if attempt and attempt.status == "succeeded":
            continue
        if step["id"] != step_id:
            raise Blocked("step_order_conflict")
        return step
    raise Blocked("all_steps_complete")


def request_step(db, incident, outcome, config):
    if incident.status not in {"approved", "executing"}:
        raise Blocked("approval_required")
    plan = matching_plan(db, incident, outcome.version)
    step = next_step(db, incident, plan, outcome.step_id)
    if config.rollout == "shadow":
        raise Blocked("shadow_mode")
    enqueue(
        db,
        incident,
        "execute",
        f"step:{plan.version}:{step['id']}",
        version=plan.version,
        step_id=step["id"],
    )
    audit(db, incident, "step_requested", "agent", version=plan.version, step_id=step["id"])


def request_verify(db, incident, config):
    plan = last_plan(db, incident)
    if incident.status == "verifying":
        return
    if incident.status not in {"investigating", "awaiting_approval", "executing"}:
        raise Blocked("verification_state_conflict")
    version = 0
    verification = {
        "window_seconds": config.probe_window,
        "interval_seconds": config.probe_interval,
    }
    if incident.status == "executing":
        if not plan or len(plan.body["steps"]) != len(
            [
                item
                for item in prior_attempts(db, incident, plan.version).values()
                if item.status == "succeeded"
            ]
        ):
            raise Blocked("approved_steps_incomplete")
        version = plan.version
        verification = plan.body["verification"]
    sample = db.scalar(
        select(Probe.sample)
        .where(Probe.incident_id == incident.id, Probe.version == version)
        .order_by(Probe.sample.desc())
        .limit(1)
    )
    first_sample = 0 if sample is None else sample + 1
    transition(db, incident, "verifying", "independent_probe_requested", "agent")
    enqueue(
        db,
        incident,
        "verify",
        f"verify:{version}:{first_sample}",
        version=version,
        sample=first_sample,
        first_sample=first_sample,
        deadline=(now() + timedelta(seconds=verification["window_seconds"])).isoformat(),
        interval=verification["interval_seconds"],
    )


def agent_outcome(db, incident, outcome, config):
    if outcome.kind == "propose":
        propose(db, incident, outcome, config)
    elif outcome.kind == "execute":
        request_step(db, incident, outcome, config)
    elif outcome.kind == "verify":
        request_verify(db, incident, config)
    else:
        raise Blocked("invalid_model_outcome")


def pause_incident(db, incident, reason, version):
    audit(db, incident, "execution_paused", "worker", reason=reason, version=version)
    if incident.status in {"approved", "executing", "awaiting_approval"}:
        transition(db, incident, "needs_review", reason)
        enqueue(db, incident, "agent", f"paused:{version}:{reason}", trigger="execution_paused")


def approval_deadline(db, incident, plan):
    reviews = list(
        db.scalars(
            select(Decision).where(
                Decision.incident_id == incident.id,
                Decision.version == plan.version,
                Decision.digest == plan.digest,
            )
        )
    )
    if any(review.verdict == "reject" for review in reviews):
        raise Blocked("operator_rejected")
    deadlines = sorted(
        min(review.grant_expires_at or plan.expires_at, plan.expires_at)
        for review in reviews
        if review.verdict == "approve"
    )
    needed = 2 if plan.body["high_impact"] else 1
    if len(deadlines) < needed:
        raise Blocked("approval_required")
    return deadlines[-needed]


class HttpWrites:
    def __init__(self, config):
        is_lab = config.environment == "lab"
        self.url = (config.lab_origin if is_lab else config.change_adapter_url).rstrip("/")
        credential = config.lab_writer_token if is_lab else config.change_adapter_token
        self.headers = {"Authorization": "Bearer " + credential.get_secret_value()}
        self.http = httpx.Client(timeout=3, trust_env=False)

    def apply(self, operation):
        response = self.http.post(self.url + "/operations", json=operation, headers=self.headers)
        response.raise_for_status()
        return response.json()

    def reconcile(self, key):
        response = self.http.get(self.url + f"/operations/{key}", headers=self.headers)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()


def observe(reads, asset):
    from healing.adapters import Unavailable

    try:
        return {**reads.signal(asset).model_dump(mode="json"), "collected_at": now().isoformat()}
    except Unavailable:
        return None


def authorize_dispatch(db, incident, plan, step, config, reads):
    pause = db.get(Pause, incident.environment)
    if pause and pause.enabled:
        raise Blocked("operator_paused")
    if not config.writes_enabled or config.rollout == "shadow":
        raise Blocked("shadow_mode" if config.rollout == "shadow" else "writes_disabled")
    if (
        config.environment != incident.environment
        or config.mode != incident.mode
        or step["environment"] != incident.environment
        or not eligible_operation(config, step["operation"], step["target"], dispatch=True)
    ):
        raise Blocked("operation_disabled")
    if step["tool_version"] != 1:
        raise Blocked("unsupported_tool_version")
    deadline = approval_deadline(db, incident, plan)
    if deadline <= now():
        raise Blocked("expired_approval")
    target = db.get(Asset, step["target"])
    if not target or target.environment != incident.environment:
        raise Blocked("target_scope_denied")
    required = step["dependencies"]
    if sorted(item["asset_id"] for item in required) != asset_dependencies(db, target.id):
        raise Blocked("dependency_catalog_changed")
    checks, signals = [], {}
    for requirement in required:
        asset = db.get(Asset, requirement["asset_id"])
        if not asset or asset.environment != incident.environment:
            raise Blocked("dependency_scope_denied")
        observation = observe(reads, asset)
        signals[asset.id] = observation or {"health": "unknown"}
        checks.append((requirement, observation))
    observed = observe(reads, target)
    signals[target.id] = observed or {"health": "unknown"}
    db.add(
        Evidence(
            incident_id=incident.id,
            asset_id=target.id,
            kind="precondition",
            data={"signals": signals, "version": plan.version, "step": step["id"]},
        )
    )
    reason = authorization(
        approved=True,
        allowlisted=True,
        expires_at=deadline,
        expected_revision=step["revision"],
        observed_revision=observed["revision"]
        if observed and observed["health"] != "unknown"
        else None,
        dependencies=checks,
        at=now(),
        max_age=step["max_evidence_age"],
    )
    if reason:
        raise Blocked(reason)
    if (observed["health"], observed["cause"], observed["configuration"]) != (
        step["expected_health"],
        step["expected_cause"],
        step["expected_configuration"],
    ):
        raise Blocked("target_condition_changed")
    return deadline


def operation_result(connection, incident_id, key, response):
    with Session(connection) as db, db.begin():
        incident = locked_incident(db, incident_id)
        attempt = db.get(Attempt, key)
        status = response.get("status") if isinstance(response, dict) else None
        if (
            not isinstance(response, dict)
            or response.get("key") != key
            or status not in ("applied", "revision_conflict", "condition_conflict")
        ):
            attempt.status, attempt.result = "uncertain", {"reason": "unknown_outcome"}
            attempt.updated_at = now()
            audit(
                db,
                incident,
                "step_uncertain",
                "worker",
                attempt_key=key,
                reason="unknown_outcome",
                step_id=attempt.step_id,
            )
            if incident.status != "escalated":
                transition(db, incident, "escalated", "unknown_outcome")
            return
        attempt.status = "succeeded" if status == "applied" else "blocked"
        attempt.result, attempt.updated_at = response, now()
        reservation = db.get(Reservation, attempt.asset_id)
        if reservation and reservation.attempt_key == key:
            db.delete(reservation)
        audit(
            db,
            incident,
            "step_result",
            "worker",
            attempt_key=key,
            step_id=attempt.step_id,
            status=status,
        )
        if status == "applied" and incident.status in {"approved", "executing"}:
            plan = db.get(Plan, (incident.id, attempt.version))
            remaining = {step["id"] for step in plan.body["steps"]} - {
                item.step_id
                for item in prior_attempts(db, incident, attempt.version).values()
                if item.status == "succeeded"
            }
            enqueue(
                db,
                incident,
                "agent",
                f"result:{key}",
                trigger="step_result" if remaining else "step_complete",
            )
        elif status != "applied":
            pause_incident(db, incident, status, attempt.version)


def reconcile(writes, key):
    try:
        return writes.reconcile(key)
    except (httpx.HTTPError, ValueError, TypeError):
        return None


def lock_rollout(connection, environment, lock):
    function = "pg_advisory_lock_shared" if lock else "pg_advisory_unlock_shared"
    connection.execute(text(f"SELECT {function}(hashtextextended(:key, 2))"), {"key": environment})
    connection.commit()


def run_step(connection, job_id, config, reads, writes):
    lock_rollout(connection, config.environment, True)
    try:
        dispatch_step(connection, job_id, config, reads, writes)
    finally:
        lock_rollout(connection, config.environment, False)


def dispatch_step(connection, job_id, config, reads, writes):
    operation = None
    with Session(connection) as db, db.begin():
        job = db.get(Job, job_id)
        incident = locked_incident(db, job.incident_id)
        incident_id = incident.id
        version, step_id = job.payload["version"], job.payload["step_id"]
        key = fingerprint([incident.id, version, step_id])
        existing = db.get(Attempt, key)
        if existing and existing.status in {"succeeded", "blocked", "uncertain"}:
            return
        needs_reconciliation = existing and existing.status == "dispatching"
        if not needs_reconciliation:
            try:
                if incident.status not in {"approved", "executing"}:
                    raise Blocked("approval_required")
                plan = matching_plan(db, incident, version)
                step = next_step(db, incident, plan, step_id)
                deadline = authorize_dispatch(db, incident, plan, step, config, reads)
                attempt = Attempt(
                    key=key,
                    incident_id=incident.id,
                    version=version,
                    step_id=step_id,
                    asset_id=step["target"],
                    status="dispatching",
                )
                db.add(attempt)
                db.flush()
                grabbed = db.scalar(
                    insert(Reservation)
                    .values(asset_id=step["target"], attempt_key=key)
                    .on_conflict_do_nothing()
                    .returning(Reservation.asset_id)
                )
                if not grabbed:
                    db.delete(attempt)
                    raise Blocked("target_reserved")
                transition(db, incident, "executing", "approved_step_dispatched")
                audit(
                    db,
                    incident,
                    "step_attempt_started",
                    "worker",
                    attempt_key=key,
                    step_id=step_id,
                    version=version,
                    target=step["target"],
                )
                operation = {
                    "key": key,
                    "operation": step["operation"],
                    "expected_revision": step["revision"],
                    "expected_health": step["expected_health"],
                    "expected_configuration": step["expected_configuration"],
                    "arguments": step["arguments"],
                }
            except Blocked as exc:
                pause_incident(db, incident, exc.reason, version)
                return
    if needs_reconciliation:
        response = reconcile(writes, key)
    elif now() >= deadline:
        with Session(connection) as db, db.begin():
            incident = locked_incident(db, incident_id)
            attempt = db.get(Attempt, key)
            attempt.status, attempt.result = "blocked", {"reason": "expired_approval"}
            reservation = db.get(Reservation, attempt.asset_id)
            if reservation and reservation.attempt_key == key:
                db.delete(reservation)
            pause_incident(db, incident, "expired_approval", version)
        return
    else:
        try:
            response = writes.apply(operation)
        except (httpx.HTTPError, ValueError):
            response = reconcile(writes, key)
    operation_result(connection, incident_id, key, response)


def expire_plan(db, job, incident):
    plan = last_plan(db, incident)
    if (
        plan
        and plan.version == job.payload["version"]
        and plan.expires_at <= now()
        and incident.status in {"awaiting_approval", "approved"}
    ):
        pause_incident(db, incident, "expired_approval", plan.version)


def application_probe(reads, incident, plan, config):
    if config.environment == "lab" and incident.asset_id != ASSET_ID:
        endpoint = config.lab_orders_url.rstrip("/") + "/probe/order"
        token, payload = config.lab_probe_token, None
    elif config.probe_adapter_url:
        endpoint = config.probe_adapter_url.rstrip("/") + "/probe"
        token = config.probe_adapter_token
        payload = {
            "asset_id": incident.asset_id,
            "incident_id": incident.id,
            "environment": incident.environment,
            "plan_version": plan.version if plan else 0,
        }
    else:
        return False
    if not token.get_secret_value():
        return False
    try:
        result = reads.http.post(
            endpoint, json=payload, headers={"Authorization": "Bearer " + token.get_secret_value()}
        )
        if result.is_success:
            data = result.json()
            return isinstance(data, dict) and data.get("committed") is True
    except (httpx.HTTPError, ValueError):
        pass
    return False


def probe_sample(reads, db, incident, plan, config):
    asset = db.get(Asset, incident.asset_id) if incident.asset_id else None
    signal = observe(reads, asset) if asset else None
    deps = {}
    targets = {}
    if asset:
        for asset_id in asset_dependencies(db, asset.id):
            deps[asset_id] = observe(reads, db.get(Asset, asset_id))
    if plan:
        for step in plan.body["steps"]:
            target = step["target"]
            targets[target] = (
                signal if asset and asset.id == target else observe(reads, db.get(Asset, target))
            )
            for item in step["dependencies"]:
                if item["asset_id"] not in deps:
                    dep = db.get(Asset, item["asset_id"])
                    deps[dep.id] = observe(reads, dep)
    fix_ok = (
        all(
            targets[step["target"]]
            and (
                targets[step["target"]]["configuration"] == "stable"
                if step["operation"] == "restore_orders"
                else targets[step["target"]]["generation"] > step["generation"]
            )
            for step in plan.body["steps"]
        )
        if plan
        else bool(signal and signal["health"] == "healthy")
    )
    database_checks = {}
    monitoring_ok = True
    if config.environment == "lab" and incident.asset_id == ASSET_ID:
        db_ok, reason = authenticated_read(config)
        application_required = config.build_db_application_probe_required or bool(
            db.scalar(
                select(Asset.id)
                .join(Dependency, Dependency.asset_id == Asset.id)
                .where(
                    Dependency.dependency_id == ASSET_ID,
                    Asset.kind == "application",
                    Asset.environment == incident.environment,
                )
                .limit(1)
            )
        )
        app_ok = application_probe(reads, incident, plan, config) if application_required else None
        functional_ok = db_ok and (not application_required or app_ok)
        if incident.correlation:
            latest = db.scalar(
                select(Alert.status)
                .where(Alert.incident_id == incident.id)
                .order_by(Alert.occurred_at.desc(), Alert.status.desc())
                .limit(1)
            )
            monitoring_ok = latest == "resolved"
        database_checks = {
            "postgres_authenticated_read": db_ok,
            "postgres_probe_reason": reason,
            "application_probe_required": application_required,
            "application_probe_ok": app_ok,
            "monitoring_alert_clear": monitoring_ok,
        }
    else:
        functional_ok = application_probe(reads, incident, plan, config)
    return {
        "symptom_ok": bool(monitoring_ok and signal and signal["health"] == "healthy"),
        "functional_ok": functional_ok,
        "fix_ok": fix_ok,
        "dependencies_ok": bool(
            asset and all(item and item["health"] == "healthy" for item in deps.values())
        ),
        "details": {"signal": signal, "dependencies": deps, "targets": targets, **database_checks},
    }


def run_probe(db, job, incident, reads, config):
    if incident.status != "verifying":
        return
    payload = job.payload
    version, sample, interval = payload["version"], payload["sample"], payload["interval"]
    plan = db.get(Plan, (incident.id, version)) if version else None
    if version and not plan:
        transition(db, incident, "needs_review", "missing_verification_plan")
        return
    observation = db.scalar(
        select(Probe).where(
            Probe.incident_id == incident.id, Probe.version == version, Probe.sample == sample
        )
    )
    if not observation:
        observation = Probe(
            incident_id=incident.id,
            version=version,
            sample=sample,
            **probe_sample(reads, db, incident, plan, config),
        )
        db.add(observation)
        db.flush()
        audit(
            db,
            incident,
            "recovery_probe",
            "verifier",
            sample=sample,
            version=version,
            functional_ok=observation.functional_ok,
            symptom_ok=observation.symptom_ok,
        )
    recent = list(
        db.scalars(
            select(Probe)
            .where(
                Probe.incident_id == incident.id,
                Probe.version == version,
                Probe.sample >= payload.get("first_sample", 0),
            )
            .order_by(Probe.sample.desc())
            .limit(3)
        )
    )
    samples = [
        dict(
            symptom_ok=item.symptom_ok,
            functional_ok=item.functional_ok,
            fix_ok=item.fix_ok,
            dependencies_ok=item.dependencies_ok,
            collected_at=item.collected_at,
        )
        for item in reversed(recent)
    ]
    deadline = datetime.fromisoformat(payload["deadline"])
    if now() <= deadline and recovery(samples, interval):
        transition(db, incident, "resolved", "functional_recovery_verified", "verifier")
    elif deadline <= now():
        transition(db, incident, "needs_review", "verification_failed", "verifier")
        enqueue(
            db,
            incident,
            "agent",
            f"verification_failed:{version}:{payload.get('first_sample', 0)}",
            trigger="verification_failed",
        )
    else:
        enqueue(
            db,
            incident,
            "verify",
            f"verify:{version}:{sample + 1}",
            delay=interval,
            **{**payload, "sample": sample + 1},
        )
