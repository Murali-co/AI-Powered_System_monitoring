import json
import logging
import re
from time import monotonic

from sqlalchemy import select
from sqlalchemy.orm import Session

from healing.adapters import RUNBOOKS, Unavailable, dependencies, related_assets
from healing.db import AgentProgress, Attempt, Evidence, Job, Plan
from healing.domain import audit, locked_incident, transition
from healing.model import TOOLS, Escalate, ModelFailure, OpenClaw, ToolCall, Wait
from healing.replay import Replay

MAX_TOOLS = 8
log = logging.getLogger(__name__)


def sanitize(value):
    value = re.sub(r"(?i)(bearer\s+|(?:password|token|secret)[=:]\s*)\S+", r"\1[redacted]", value)
    return "".join(char for char in value if char.isprintable())[:500]


def latest_plan(db, incident_id):
    return db.scalar(
        select(Plan).where(Plan.incident_id == incident_id).order_by(Plan.version.desc()).limit(1)
    )


def pending_step(db, incident, plan):
    if not plan:
        return None
    done = set(
        db.scalars(
            select(Attempt.step_id).where(
                Attempt.incident_id == incident.id,
                Attempt.version == plan.version,
                Attempt.status == "succeeded",
            )
        )
    )
    return next(
        (
            {"version": plan.version, "step_id": item["id"]}
            for item in plan.body["steps"]
            if item["id"] not in done
        ),
        None,
    )


def choose_context(db, incident, trigger, progress):
    evidence = db.scalars(
        select(Evidence)
        .where(Evidence.incident_id == incident.id)
        .order_by(Evidence.collected_at.desc(), Evidence.id.desc())
        .limit(40)
    )
    signals = {}
    for item in evidence:
        if item.kind in {"read_health", "read_dependencies", "read_revision", "precondition"}:
            for key, signal in item.data.get("signals", {}).items():
                if key not in signals:
                    signals[key] = {
                        **signal,
                        "evidence_id": item.id,
                        "collected_at": item.collected_at.isoformat(),
                    }
    # A failed fresh read invalidates the previous observation in the model's context.
    for item in reversed(progress.history):
        if item["type"] != "function_call_output":
            continue
        output = json.loads(item["output"])
        if output.get("reason") and output.get("asset_id") in signals:
            signals[output["asset_id"]] = {"health": "unknown", "reason": output["reason"]}
            break
    plan = latest_plan(db, incident.id)
    assets = related_assets(db, incident)
    return {
        "incident_id": incident.id,
        "mode": incident.mode,
        "environment": incident.environment,
        "status": incident.status,
        "reason": incident.reason,
        "trigger": trigger,
        "severity": incident.severity,
        "reported_summary": sanitize(incident.summary),
        "asset": incident.asset_id,
        "registered_assets": sorted(assets),
        "owners": {asset_id: asset.owner for asset_id, asset in assets.items()},
        "signals": signals,
        "next_step": pending_step(db, incident, plan),
        "plan": (
            {"version": plan.version, "steps": plan.body["steps"]}
            if plan and incident.status in {"awaiting_approval", "approved", "executing"}
            else None
        ),
    }


def diagnostic(db, incident, read, call):
    schema, _ = TOOLS[call.name]
    args = schema.model_validate(call.arguments)
    assets = related_assets(db, incident)
    asset = assets.get(args.asset_id)
    if not asset:
        raise ModelFailure("tool_scope_denied")
    try:
        if call.name in {"read_health", "read_revision"}:
            return {"signals": {asset.id: read.signal(asset).model_dump()}}
        if call.name == "read_dependencies":
            signals = {}
            for dep in dependencies(db, asset.id):
                if dep not in assets:
                    signals[dep] = {"health": "unknown", "reason": "dependency_outside_scope"}
                    continue
                try:
                    signals[dep] = read.signal(assets[dep]).model_dump()
                except Unavailable:
                    signals[dep] = {"health": "unknown", "reason": "missing_evidence"}
            return {"signals": signals}
        if call.name == "read_metric":
            return read.history(asset, args.minutes)
        if call.name == "read_logs":
            return read.events(asset, args.limit)
        if call.name == "read_traces":
            return read.traces(asset, args.limit)
        return {
            "owner": asset.owner,
            "runbook": RUNBOOKS.get(
                asset.id, "Contact the asset owner for the organization-specific runbook."
            ),
        }
    except Unavailable as exc:
        return {"asset_id": asset.id, "reason": str(exc)}


def handoff(db, incident, reason, message):
    asset = related_assets(db, incident).get(incident.asset_id)
    audit(
        db,
        incident,
        "agent_handoff",
        "agent",
        reason=reason,
        owner=asset.owner if asset else f"{incident.environment} on-call",
        message=sanitize(message),
    )
    if incident.status not in {"resolved", "escalated"}:
        transition(db, incident, "escalated", reason, "agent")


def run_agent(connection, job_id, config, read, apply_outcome, model=None):
    model = model or (Replay() if config.mode == "replay" else OpenClaw(config))
    start = monotonic()
    while monotonic() - start < 65:
        with Session(connection) as db, db.begin():
            job = db.get(Job, job_id)
            incident = locked_incident(db, job.incident_id)
            if incident.status == "resolved":
                return
            if incident.mode != config.mode:
                handoff(db, incident, "mode_mismatch", "Resume with the incident's original mode.")
                return
            if incident.status == "open":
                transition(db, incident, "investigating", "triage_started", "agent")
            progress = db.get(AgentProgress, job.key)
            if not progress:
                progress = AgentProgress(
                    incident_id=incident.id,
                    trigger=job.key,
                    iteration=0,
                    history=[],
                    completed=False,
                )
                db.add(progress)
            if progress.completed:
                return
            audit_details = {"job_key": job.key}
            if progress.pending:
                call = ToolCall.model_validate(progress.pending["call"])
                data = diagnostic(db, incident, read, call)
                evidence = Evidence(
                    incident_id=incident.id,
                    kind=call.name,
                    asset_id=call.arguments["asset_id"],
                    data=data,
                )
                db.add(evidence)
                db.flush()
                output = {
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": json.dumps({"evidence_id": evidence.id, **data}),
                }
                progress.history = [*progress.history, progress.pending["item"], output]
                progress.pending = None
                audit(
                    db,
                    incident,
                    "tool_result",
                    "agent",
                    **audit_details,
                    tool=call.name,
                    call_id=call.call_id,
                    evidence_id=evidence.id,
                    reason=data.get("reason"),
                )
            context = choose_context(db, incident, job.payload["trigger"], progress)
            model_args = progress.history, progress.response_id
            budget = progress.iteration
        outcome, response_id, item = model.turn(context, *model_args)
        with Session(connection) as db, db.begin():
            incident = locked_incident(db, context["incident_id"])
            progress = db.get(AgentProgress, audit_details["job_key"])
            if incident.status == "resolved":
                return
            if isinstance(outcome, ToolCall):
                if budget >= MAX_TOOLS or len(json.dumps(item)) > 2400:
                    raise ModelFailure("tool_budget_exceeded")
                if any(previous.get("call_id") == outcome.call_id for previous in progress.history):
                    raise ModelFailure("duplicate_tool_call_id")
                progress.response_id = response_id
                progress.pending = {"call": outcome.model_dump(), "item": item}
                progress.iteration += 1
                audit(
                    db,
                    incident,
                    "tool_requested",
                    "agent",
                    **audit_details,
                    tool=outcome.name,
                    call_id=outcome.call_id,
                    provider_response_id=response_id,
                )
                continue
            if isinstance(outcome, Escalate):
                if config.rollout == "shadow":
                    audit(
                        db,
                        incident,
                        "recommendation_recorded",
                        "agent",
                        reason="shadow_mode",
                        message=sanitize(outcome.reason),
                    )
                handoff(db, incident, "agent_escalation", outcome.reason)
            elif isinstance(outcome, Wait):
                if incident.status != "awaiting_approval":
                    raise ModelFailure("unexpected_wait")
                audit(db, incident, "agent_waiting", "agent", reason="awaiting_operator")
            else:
                apply_outcome(db, incident, outcome, config)
            progress.response_id, progress.completed = response_id, True
            audit(
                db,
                incident,
                "agent_completed",
                "agent",
                **audit_details,
                outcome=outcome.kind,
                provider_response_id=response_id,
            )
            return
    raise ModelFailure("agent_time_budget_exceeded")
