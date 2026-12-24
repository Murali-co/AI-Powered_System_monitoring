import math
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select

from healing.db import Asset, Dependency, now
from healing.postgres_monitor import ASSET_ID, JOB, READY_METRIC, STATUS, STATUS_METRIC


class Unavailable(Exception):
    """The requested observation could not be obtained."""


class Signal(BaseModel):
    model_config = ConfigDict(extra="ignore")
    asset_id: str
    health: Literal["healthy", "failed", "degraded", "unknown"]
    revision: int = Field(ge=0)
    configuration: Literal["stable", "broken", "unknown"] = "unknown"
    observed_at: datetime | None = None
    reason: str | None = None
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
    ASSET_ID: "Escalate to Database on-call. Review 30 seconds of readiness failures, "
    "exporter up status, the probe reason and sample time. From the host, check the configured "
    "address with pg_isready and an authenticated connection. Check Docker container status, "
    "published ports and recent logs, then check PostgreSQL connectivity from inside the "
    "container. Host failure with a healthy in-container connection points to the port mapping "
    "or host network. Missing exporter or stale telemetry means database health is unknown. "
    "Require three spaced authenticated SELECT 1 successes with fresh healthy readiness and "
    "any required dependent application probe. No database remediation is registered.",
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
            if asset.environment == "lab" and asset.id == ASSET_ID:
                return self.postgres_signal(asset)
            read = self.lab if asset.environment == "lab" else self.organization
            result = Signal.model_validate(read(f"/signals/{asset.id}"))
            if result.asset_id != asset.id:
                raise Unavailable("missing_evidence")
            return result
        except (httpx.HTTPError, ValidationError, ValueError) as exc:
            raise Unavailable("missing_evidence") from exc

    def prometheus(self, path, **params):
        response = self.http.get(
            self.config.prometheus_url.rstrip("/") + "/api/v1/" + path, params=params
        )
        response.raise_for_status()
        payload = response.json()
        series = payload["data"]["result"]
        if payload["status"] != "success" or not isinstance(series, list):
            raise Unavailable("missing_evidence")
        return series

    def postgres_signal(self, asset):
        def observation(health, reason, timestamp=None):
            return Signal(
                asset_id=asset.id,
                health=health,
                revision=0,
                reason=reason,
                observed_at=datetime.fromtimestamp(timestamp, UTC)
                if timestamp is not None
                else None,
            )

        if not self.config.build_db_monitor_enabled:
            return observation("unknown", "postgres_monitor_disabled")
        if not self.config.prometheus_url:
            return observation("unknown", "prometheus_unconfigured")
        try:
            series = self.prometheus(
                "query",
                query=f'{{__name__=~"up|{STATUS_METRIC}",job="{JOB}",'
                f'asset_id="{asset.id}",environment="{asset.environment}"}}[5m]',
            )
            samples = {}
            for item in series:
                metric = item["metric"]["__name__"]
                if metric in samples:
                    return observation("unknown", "ambiguous_postgres_telemetry")
                timestamp, value = item["values"][-1]
                if not math.isfinite(timestamp):
                    return observation("unknown", "invalid_postgres_telemetry")
                samples[metric] = timestamp, value
            up_at, up = samples.get("up", (None, None))
            clock = now().timestamp()
            if up_at is None or not 0 <= clock - up_at <= 30:
                return observation("unknown", "stale_or_missing_exporter_telemetry", up_at)
            if up == "0":
                return observation("unknown", "postgres_exporter_unreachable", up_at)
            if up != "1":
                return observation("unknown", "invalid_postgres_telemetry", up_at)
            status_at, value = samples.get(STATUS_METRIC, (None, None))
            if status_at is None or not 0 <= clock - status_at <= 30:
                return observation("unknown", "stale_or_missing_postgres_probe", status_at)
            if status_at != up_at:
                return observation(
                    "unknown", "postgres_probe_missing_from_latest_scrape", status_at
                )
            health, reason = STATUS.get(int(value), ("unknown", "invalid_postgres_telemetry"))
            return observation(health, reason, status_at)
        except (
            httpx.HTTPError,
            Unavailable,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            OverflowError,
        ):
            return observation("unknown", "prometheus_query_failed")

    def history(self, asset, minutes):
        if not self.config.prometheus_url:
            raise Unavailable("prometheus_unconfigured")
        stop = now()
        metric = "lab_asset_healthy" if asset.environment == "lab" else "healing_asset_healthy"
        labels = f'asset_id="{asset.id}",environment="{asset.environment}"'
        query = f"{metric}{{{labels}}}"
        if asset.environment == "lab" and asset.id == ASSET_ID:
            labels += f',job="{JOB}"'
            ready, up = f"{READY_METRIC}{{{labels}}}", f"up{{{labels}}}"
            match = "on(job,instance,asset_id,environment)"
            query = (
                f"{ready} and {match} ({up} == 1)"
                f" and {match} (timestamp({ready}) == {match} timestamp({up}))"
                f" and {match} (time() - timestamp({up}) <= 30)"
            )
        try:
            series = self.prometheus(
                "query_range",
                query=query,
                start=(stop - timedelta(minutes=minutes)).timestamp(),
                end=stop.timestamp(),
                step=max(5, minutes * 6),
            )
            if len(series) != 1 or not series[0]["values"]:
                raise Unavailable("missing_evidence")
            values = series[0]["values"][-12:]
            samples = [
                [float(timestamp), value] for timestamp, value in values if value in {"0", "1"}
            ]
            if not samples:
                raise Unavailable("missing_evidence")
            return {"asset_id": asset.id, "samples": samples}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise Unavailable("missing_evidence") from exc

    def events(self, asset, limit):
        if asset.environment == "lab" and asset.id == ASSET_ID:
            raise Unavailable("postgres_logs_require_owner_access")
        try:
            read = self.lab if asset.environment == "lab" else self.organization
            result = read(f"/events/{asset.id}", params={"limit": limit})
            events = [
                {"code": item["code"]}
                for item in result["events"]
                if item.get("code") in {"fault_set", "restart", "restore", "reset"}
            ]
            return {"asset_id": asset.id, "events": events[:limit]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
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
