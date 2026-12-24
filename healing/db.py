from datetime import UTC, datetime
from functools import lru_cache
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from healing.config import settings


def now():
    return datetime.now(UTC)


def uid():
    return str(uuid4())


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSONB, list: JSONB, datetime: DateTime(timezone=True)}


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    environment: Mapped[str] = mapped_column(String(30))
    service: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(35))
    owner: Mapped[str] = mapped_column(String(100))


class Dependency(Base):
    __tablename__ = "dependencies"
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    dependency_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        Index(
            "uq_open_correlation",
            "correlation",
            unique=True,
            postgresql_where=text("status <> 'resolved' AND correlation IS NOT NULL"),
        ),
        Index("ix_incident_queue", "environment", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    environment: Mapped[str] = mapped_column(String(30))
    asset_id: Mapped[str | None] = mapped_column(ForeignKey("assets.id"))
    service: Mapped[str | None] = mapped_column(String(100))
    severity: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(25), default="open")
    reason: Mapped[str] = mapped_column(String(100), default="reported")
    hypotheses: Mapped[list] = mapped_column(default=list)
    correlation: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now)


class Alert(Base):
    __tablename__ = "alert_events"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    source: Mapped[str] = mapped_column(String(100))
    fingerprint: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(12))
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime] = mapped_column(default=now)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    asset_id: Mapped[str | None] = mapped_column(String(100))
    data: Mapped[dict]
    collected_at: Mapped[datetime] = mapped_column(default=now)


class Plan(Base):
    __tablename__ = "plans"
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    body: Mapped[dict]
    digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(default=now)


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (UniqueConstraint("incident_id", "version", "actor"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    version: Mapped[int]
    actor: Mapped[str] = mapped_column(String(300))
    verdict: Mapped[str] = mapped_column(String(10))
    digest: Mapped[str] = mapped_column(String(64))
    comment: Mapped[str] = mapped_column(Text, default="")
    grant_expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=now)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_ready", "environment", "status", "available_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(250), unique=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    environment: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(20))
    payload: Mapped[dict]
    status: Mapped[str] = mapped_column(String(12), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(default=now)
    lease_until: Mapped[datetime | None]


class AgentProgress(Base):
    __tablename__ = "agent_progress"
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    trigger: Mapped[str] = mapped_column(String(250), primary_key=True)
    iteration: Mapped[int] = mapped_column(default=0)
    response_id: Mapped[str | None] = mapped_column(String(300))
    pending: Mapped[dict | None]
    history: Mapped[list] = mapped_column(default=list)
    completed: Mapped[bool] = mapped_column(default=False)


class Attempt(Base):
    __tablename__ = "step_attempts"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    version: Mapped[int]
    step_id: Mapped[str] = mapped_column(String(40))
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    status: Mapped[str] = mapped_column(String(24))
    result: Mapped[dict] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now)


class Reservation(Base):
    __tablename__ = "target_reservations"
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    attempt_key: Mapped[str] = mapped_column(ForeignKey("step_attempts.key"), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Probe(Base):
    __tablename__ = "probe_results"
    __table_args__ = (UniqueConstraint("incident_id", "version", "sample"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    version: Mapped[int]
    sample: Mapped[int]
    symptom_ok: Mapped[bool]
    functional_ok: Mapped[bool]
    fix_ok: Mapped[bool]
    dependencies_ok: Mapped[bool]
    details: Mapped[dict]
    collected_at: Mapped[datetime] = mapped_column(default=now)


class Audit(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    event: Mapped[str] = mapped_column(String(55))
    actor: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict]
    created_at: Mapped[datetime] = mapped_column(default=now)


class Pause(Base):
    __tablename__ = "environment_pause"
    environment: Mapped[str] = mapped_column(String(30), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    actor: Mapped[str] = mapped_column(String(300))
    updated_at: Mapped[datetime] = mapped_column(default=now)


@lru_cache
def engine():
    return create_engine(
        settings().database_url.get_secret_value(),
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 3,
            "options": "-c statement_timeout=10000 -c lock_timeout=5000",
        },
    )
