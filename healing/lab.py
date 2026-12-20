"""Loopback-only disposable service fixtures and fixed-operation lab control."""

import json
import os
import secrets
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

ASSETS = ("orders", "inventory", "database", "scheduler")
OPERATIONS = {
    "restart_orders": ("orders", {}),
    "restore_orders": ("orders", {"configuration": "stable"}),
    "restart_inventory": ("inventory", {}),
}
ORDERS = "http://127.0.0.1:18081"
INVENTORY = "http://127.0.0.1:18082"


@lru_cache
def database():
    return create_engine(
        os.environ.get("LAB_DATABASE_URL", "postgresql+psycopg://healing@127.0.0.1:55432/workload"),
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 2,
            "options": "-c statement_timeout=2000 -c lock_timeout=1000",
        },
    )


@lru_cache
def http():
    return httpx.Client(timeout=0.9, trust_env=False)


def bootstrap():
    with database().begin() as db:
        db.execute(
            text("""
            CREATE TABLE IF NOT EXISTS lab_state (
                asset text PRIMARY KEY CHECK (asset IN ('orders','inventory','database','scheduler')),
                revision int NOT NULL DEFAULT 0,
                generation int NOT NULL DEFAULT 0,
                fault bool NOT NULL DEFAULT false,
                configuration text NOT NULL DEFAULT 'stable',
                checkout_disabled bool NOT NULL DEFAULT false
            )
        """)
        )
        # A prior database fault renames the table; preserve that fault across process restarts.
        if not db.scalar(text("SELECT to_regclass('lab_orders_offline') IS NOT NULL")):
            db.execute(
                text("""
                CREATE TABLE IF NOT EXISTS lab_orders (
                    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    sku text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            )
        db.execute(
            text("""
            CREATE TABLE IF NOT EXISTS lab_operations (
                key text PRIMARY KEY, operation text NOT NULL, result jsonb NOT NULL
            )
        """)
        )
        db.execute(
            text("""
            CREATE TABLE IF NOT EXISTS lab_events (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, asset text NOT NULL,
                code text NOT NULL
            )
        """)
        )
        db.execute(
            text(
                "INSERT INTO lab_state (asset) VALUES ('orders'), ('inventory'), "
                "('database'), ('scheduler') ON CONFLICT DO NOTHING"
            )
        )


@asynccontextmanager
async def controller_lifespan(_app):
    bootstrap()
    yield


controller = FastAPI(
    title="Disposable lab controller",
    lifespan=controller_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
orders = FastAPI(title="Lab Orders", docs_url=None, redoc_url=None, openapi_url=None)
inventory = FastAPI(title="Lab Inventory", docs_url=None, redoc_url=None, openapi_url=None)


def authorize(request, kind):
    token = os.environ.get(f"LAB_{kind.upper()}_TOKEN", "")
    supplied = request.headers.get("authorization", "")
    if not token or not secrets.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Lab credential required")


def state(asset, db=None):
    query = text("SELECT * FROM lab_state WHERE asset = :asset")
    if db is not None:
        return dict(db.execute(query, {"asset": asset}).mappings().one())
    with database().connect() as connection:
        return state(asset, connection)


def database_ok():
    try:
        with database().connect() as db:
            db.execute(text("SELECT id FROM lab_orders LIMIT 1"))
        return True
    except SQLAlchemyError:
        return False


def inventory_ok():
    try:
        return http().get(INVENTORY + "/stock/lab-widget").is_success
    except httpx.HTTPError:
        return False


def runtime_generation(record):
    return int(os.getenv("LAB_RUNTIME_GENERATION", str(record["generation"])))


@inventory.get("/stock/lab-widget")
def stock(response: Response):
    record = state("inventory")
    generation = runtime_generation(record)
    available = not record["fault"] and generation == record["generation"]
    response.status_code = 200 if available else 503
    return {"available": available, "generation": generation}


def orders_cause(record):
    if record["configuration"] == "broken":
        return "configuration"
    if record["fault"] or runtime_generation(record) != record["generation"]:
        return "local"
    if not inventory_ok():
        return "inventory"
    if not database_ok():
        return "database"
    return "none"


@orders.get("/health")
def orders_health(response: Response):
    record = state("orders")
    cause = orders_cause(record)
    response.status_code = 200 if cause == "none" else 503
    return {
        "cause": cause,
        "generation": runtime_generation(record),
        "configuration": record["configuration"],
    }


@orders.post("/probe/order")
def test_order(request: Request):
    authorize(request, "probe")
    record = state("orders")
    if record["checkout_disabled"] or orders_cause(record) != "none":
        raise HTTPException(503, "Test order unavailable")
    try:
        with database().begin() as db:
            order = db.scalar(
                text("INSERT INTO lab_orders (sku) VALUES ('lab-widget') RETURNING id")
            )
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Test order database write failed") from exc
    return {"committed": True, "order_id": order, "sku": "lab-widget"}


def app_signal(asset, record):
    endpoint = ORDERS + "/health" if asset == "orders" else INVENTORY + "/stock/lab-widget"
    try:
        response = http().get(endpoint)
        data = response.json()
        if asset == "orders":
            cause = data.get("cause", "unknown")
        else:
            cause = "none" if response.is_success else "local"
        return (
            "healthy" if response.is_success else "failed",
            cause,
            data.get("generation", max(0, record["generation"] - 1)),
        )
    except (httpx.HTTPError, ValueError):
        return "failed", "local" if record["fault"] else "unknown", 0


def signal(asset):
    if asset not in ASSETS:
        raise HTTPException(404, "Unknown lab asset")
    record = state(asset)
    generation = record["generation"]
    if asset in {"orders", "inventory"}:
        health, cause, generation = app_signal(asset, record)
    else:
        failed = not database_ok() if asset == "database" else record["fault"]
        health, cause = ("failed", "local") if failed else ("healthy", "none")
    return {
        "asset_id": asset,
        "health": health,
        "cause": cause,
        "configuration": record["configuration"],
        "revision": record["revision"],
        "generation": generation,
    }


@controller.get("/health")
def controller_health():
    return {"environment": "lab"}


@controller.get("/signals/{asset}")
def get_signal(asset: str, request: Request):
    authorize(request, "reader")
    return signal(asset)


@controller.get("/events/{asset}")
def get_events(asset: str, request: Request, limit: int = Query(10, ge=1, le=20)):
    authorize(request, "reader")
    if asset not in ASSETS:
        raise HTTPException(404, "Unknown lab asset")
    with database().connect() as db:
        rows = db.scalars(
            text("SELECT code FROM lab_events WHERE asset = :asset ORDER BY id DESC LIMIT :limit"),
            {"asset": asset, "limit": limit},
        )
        return {"events": [{"code": code} for code in rows]}


@controller.get("/metrics")
def metrics():
    values = ["# TYPE lab_asset_healthy gauge"]
    for asset in ASSETS:
        healthy = int(signal(asset)["health"] == "healthy")
        values.append(f'lab_asset_healthy{{asset_id="{asset}",environment="lab"}} {healthy}')
    return Response("\n".join(values) + "\n", media_type="text/plain; version=0.0.4")


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation: Literal["restart_orders", "restore_orders", "restart_inventory"]
    expected_revision: int = Field(ge=0)
    expected_health: Literal["failed"]
    expected_configuration: Literal["stable", "broken"]
    arguments: dict[str, str]


def record_event(db, asset, code):
    db.execute(
        text("INSERT INTO lab_events (asset, code) VALUES (:asset, :code)"),
        {"asset": asset, "code": code},
    )


def controllable():
    if os.getenv("LAB_ENABLE_WRITES") != "1":
        raise HTTPException(403, "Lab writes disabled")


@controller.post("/operations")
def apply(body: OperationRequest, request: Request):
    authorize(request, "writer")
    controllable()
    asset, args = OPERATIONS[body.operation]
    if args != body.arguments:
        raise HTTPException(422, "Invalid operation arguments")
    with database().begin() as db:
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 3))"), {"key": body.key}
        )
        previous = db.scalar(
            text("SELECT result FROM lab_operations WHERE key = :key"), {"key": body.key}
        )
        if previous:
            return previous
        record = (
            db.execute(
                text("SELECT * FROM lab_state WHERE asset = :asset FOR UPDATE"), {"asset": asset}
            )
            .mappings()
            .one()
        )
        status = "applied"
        if record["revision"] != body.expected_revision:
            status = "revision_conflict"
        elif record["configuration"] != body.expected_configuration or (
            not record["fault"]
            if body.operation.startswith("restart")
            else record["configuration"] != "broken"
        ):
            status = "condition_conflict"
        else:
            db.execute(
                text(
                    "UPDATE lab_state SET revision = revision + 1, "
                    "generation = generation + 1, fault = false, configuration = 'stable' "
                    "WHERE asset = :asset"
                ),
                {"asset": asset},
            )
            record_event(db, asset, "restore" if body.operation == "restore_orders" else "restart")
        result = {
            "key": body.key,
            "status": status,
            "asset": asset,
            "generation": record["generation"] + int(status == "applied"),
        }
        db.execute(
            text(
                "INSERT INTO lab_operations (key, operation, result) "
                "VALUES (:key, :operation, CAST(:result AS jsonb))"
            ),
            {"key": body.key, "operation": body.operation, "result": json.dumps(result)},
        )
        return result


@controller.get("/operations/{key}")
def operation_lookup(key: str, request: Request):
    authorize(request, "writer")
    with database().connect() as db:
        outcome = db.scalar(
            text("SELECT result FROM lab_operations WHERE key = :key"), {"key": key}
        )
        if not outcome:
            raise HTTPException(404, "Operation not recorded")
        return outcome


class FaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal[
        "orders-local",
        "bad-revision",
        "inventory",
        "database",
        "unrelated",
        "checkout-only",
        "clear-orders-symptom",
        "reset",
    ]


def change_fault(db, scenario):
    if scenario == "reset":
        db.execute(text("ALTER TABLE IF EXISTS lab_orders_offline RENAME TO lab_orders"))
        db.execute(
            text(
                "UPDATE lab_state SET fault = false, configuration = 'stable', "
                "checkout_disabled = false, revision = revision + 1, "
                "generation = generation + 1"
            )
        )
        for asset in ASSETS:
            record_event(db, asset, "reset")
        return
    asset, update = {
        "orders-local": ("orders", "fault = true"),
        "bad-revision": ("orders", "configuration = 'broken'"),
        "inventory": ("inventory", "fault = true"),
        "database": ("database", "fault = true"),
        "unrelated": ("scheduler", "fault = true"),
        "checkout-only": ("orders", "checkout_disabled = true"),
        "clear-orders-symptom": ("orders", "fault = false, configuration = 'stable'"),
    }[scenario]
    db.execute(
        text(f"UPDATE lab_state SET {update}, revision = revision + 1 WHERE asset = :asset"),
        {"asset": asset},
    )
    if scenario == "database":
        db.execute(text("ALTER TABLE IF EXISTS lab_orders RENAME TO lab_orders_offline"))
    record_event(db, asset, "fault_set")


@controller.post("/faults")
def faults(body: FaultRequest, request: Request):
    authorize(request, "admin")
    controllable()
    with database().begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(40839123)"))
        change_fault(db, body.scenario)
    return {"scenario": body.scenario, "environment": "lab"}
