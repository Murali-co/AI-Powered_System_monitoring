from datetime import timedelta
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select

from healing.db import Asset, Dependency, now


class Unavailable(Exception):
    """The requested observation could not be obtained."""


class Signal(BaseModel):
    model_config = ConfigDict(extra="ignore")
    asset_id: str
    health: Literal["healthy", "failed", "degraded", "unknown"]
    revision: int = Field(ge=0)
    configuration: Literal["stable", "broken", "unknown"] = "unknown"
    generation: int = Field(default=0, ge=0)
    cause: Literal["none", "local", "inventory", "database", "configuration", "unknown"] = "unknown"


class ReadAdapter(Protocol):
    def signal(self, asset: Asset) -> Signal: ...
    def history(self, asset: Asset, minutes: int) -> dict: ...
    def events(self, asset: Asset, limit: int) -> dict: ...

    def traces(self, asset: Asset, limit: int) -> dict: ...


class ChangeAdapter(Protocol):
    def apply(self, operation: dict) -> dict: ...
    def reconcile(self, key: str) -> dict | None: ...


def related_assets(db, incident):
    if not incident.asset_id:
        return {}
    neighbors = select(Dependency.dependency_id).where(Dependency.asset_id == incident.asset_id)
    return {
        asset.id: asset
        for asset in db.scalars(
            select(Asset).where(
                Asset.environment == incident.environment,
                or_(Asset.id == incident.asset_id, Asset.id.in_(neighbors)),
            )
        )
    }


def dependencies(db, asset_id):
    return list(
        db.scalars(
            select(Dependency.dependency_id)
            .where(Dependency.asset_id == asset_id)
            .order_by(Dependency.dependency_id)
        )
    )


RUNBOOKS = {
    "orders": "Inspect Inventory and database before restarting Orders. Check the active "
    "configuration. Restore stable only with healthy upstream dependencies. "
    "Confirm an independent test order after any proposed change.",
    "inventory": "Inspect Inventory health directly. In the lab, restart_inventory is available "
    "for a local Inventory fault. Notify the Inventory on-call if the fault persists.",
    "database": "Inspect database connectivity. Notify the Database on-call to restore its "
    "connection or inspect the lab fault. No database mutation is registered.",
}


class Reads:
    def __init__(self, config, client=None):
        self.config = config
        self.http = client or httpx.Client(timeout=2.0, trust_env=False)

    def lab(self, path, **kwargs):
        if self.config.environment != "lab":
            raise Unavailable("organization_adapter_required")
        response = self.http.get(
            self.config.lab_origin.rstrip("/") + path,
            headers={"Authorization": "Bearer " + self.config.lab_reader_token.get_secret_value()},
            **kwargs,
        )
        response.raise_for_status()
        return response.json()

    def organization(self, path, **kwargs):
        if not self.config.read_adapter_url:
            raise Unavailable("organization_adapter_required")
        response = self.http.get(
            self.config.read_adapter_url.rstrip("/") + path,
            headers={
                "Authorization": "Bearer " + self.config.read_adapter_token.get_secret_value()
            },
            **kwargs,
        )
        response.raise_for_status()
        return response.json()

    def signal(self, asset):
        try:
            read = self.lab if asset.environment == "lab" else self.organization
            result = Signal.model_validate(read(f"/signals/{asset.id}"))
            if result.asset_id != asset.id or result.health == "unknown":
                raise Unavailable("missing_evidence")
            return result
        except (httpx.HTTPError, ValidationError, ValueError) as exc:
            raise Unavailable("missing_evidence") from exc

    def history(self, asset, minutes):
        if not self.config.prometheus_url:
            raise Unavailable("prometheus_unconfigured")
        stop = now()
        metric = "lab_asset_healthy" if asset.environment == "lab" else "healing_asset_healthy"
        try:
            result = self.http.get(
                self.config.prometheus_url.rstrip("/") + "/api/v1/query_range",
                params={
                    "query": f'{metric}{{asset_id="{asset.id}",environment="{asset.environment}"}}',
                    "start": (stop - timedelta(minutes=minutes)).timestamp(),
                    "end": stop.timestamp(),
                    "step": max(5, minutes * 6),
                },
            )
            result.raise_for_status()
            payload = result.json()
            if payload.get("status") != "success":
                raise Unavailable("missing_evidence")
            series = payload["data"]["result"]
            values = series[0]["values"][-12:] if len(series) == 1 else []
            return {
                "asset_id": asset.id,
                "samples": [
                    [float(timestamp), value] for timestamp, value in values if value in {"0", "1"}
                ],
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise Unavailable("missing_evidence") from exc

    def events(self, asset, limit):
        try:
            read = self.lab if asset.environment == "lab" else self.organization
            result = read(f"/events/{asset.id}", params={"limit": limit})
            events = [
                {"code": item["code"]}
                for item in result["events"]
                if item.get("code") in {"fault_set", "restart", "restore", "reset"}
            ]
            return {"asset_id": asset.id, "events": events[:limit]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise Unavailable("missing_evidence") from exc

    def traces(self, asset, limit):
        if asset.environment == "lab":
            raise Unavailable("workload_trace_source_unconfigured")
        try:
            result = self.organization(f"/traces/{asset.id}", params={"limit": limit})
            traces = []
            for item in result["traces"][:limit]:
                latency = item.get("latency_ms")
                outcome = item.get("outcome")
                if (
                    type(latency) in {int, float}
                    and 0 <= latency <= 60000
                    and outcome in {"ok", "error", "timeout"}
                ):
                    traces.append({"latency_ms": latency, "outcome": outcome})
            return {"asset_id": asset.id, "traces": traces}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise Unavailable("missing_evidence") from exc
