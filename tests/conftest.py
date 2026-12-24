import os

import pytest
from fastapi.testclient import TestClient

from healing.api import app
from healing.catalog import seed
from healing.config import settings
from healing.db import engine


@pytest.fixture
def operator():
    return {"Authorization": "Bearer local-operator-demo"}


@pytest.fixture
def postgres(monkeypatch):
    url = os.getenv("HEALING_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set HEALING_TEST_DATABASE_URL to a disposable PostgreSQL database")
    monkeypatch.setenv("SH_DATABASE_URL", url)
    settings.cache_clear()
    engine.cache_clear()
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    command.upgrade(Config("alembic.ini"), "head")
    db_engine = engine()
    with Session(db_engine) as db, db.begin():
        seed(db, settings())
    yield db_engine
    db_engine.dispose()
    engine.cache_clear()
    settings.cache_clear()


@pytest.fixture
def client(postgres):
    with TestClient(app) as test_client:
        yield test_client
