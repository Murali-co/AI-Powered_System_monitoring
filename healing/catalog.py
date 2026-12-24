import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert

from healing.db import Asset, Dependency
from healing.postgres_monitor import ASSET_ID

AssetKind = Literal[
    "application",
    "deployment",
    "database",
    "network",
    "dns",
    "host",
    "certificate",
    "scheduled_work",
    "identity",
    "queue",
    "container",
]


class AssetEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")
    service: str = Field(min_length=1, max_length=100)
    kind: AssetKind
    owner: str = Field(min_length=1, max_length=100)
    dependencies: list[str] = Field(default_factory=list, max_length=12)


LAB = [
    AssetEntry(id="laptop", service="laptop", kind="host", owner="Laptop operator"),
    AssetEntry(
        id="orders",
        service="orders",
        kind="application",
        owner="Orders on-call",
        dependencies=["inventory", "database"],
    ),
    AssetEntry(id="inventory", service="inventory", kind="application", owner="Inventory on-call"),
    AssetEntry(id="database", service="database", kind="database", owner="Database on-call"),
    AssetEntry(id="scheduler", service="scheduler", kind="scheduled_work", owner="Batch on-call"),
]


BUILD_DB = AssetEntry(id=ASSET_ID, service=ASSET_ID, kind="database", owner="Database on-call")


def lab_assets(config):
    return [*LAB, BUILD_DB] if config.build_db_monitor_enabled else LAB


def seed(db, config):
    assets = (
        lab_assets(config)
        if config.environment == "lab"
        else [
            AssetEntry.model_validate(item)
            for item in json.loads(Path(config.inventory_file).read_text())
        ]
    )
    asset_ids = {asset.id for asset in assets}
    if len(assets) != len(asset_ids) or any(
        asset.id in asset.dependencies or not set(asset.dependencies) <= asset_ids
        for asset in assets
    ):
        raise ValueError("inventory contains duplicate IDs or invalid dependencies")
    for asset in assets:
        existing = db.get(Asset, asset.id)
        if existing and existing.environment != config.environment:
            raise ValueError("asset ID collides with another environment")
        db.execute(
            insert(Asset)
            .values(**asset.model_dump(exclude={"dependencies"}), environment=config.environment)
            .on_conflict_do_nothing()
        )
    for asset in assets:
        for dependency in asset.dependencies:
            db.execute(
                insert(Dependency)
                .values(asset_id=asset.id, dependency_id=dependency)
                .on_conflict_do_nothing()
            )
