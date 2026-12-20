from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from healing.catalog import seed
from healing.config import settings
from healing.db import engine

if __name__ == "__main__":
    command.upgrade(Config("alembic.ini"), "head")
    with Session(engine()) as db, db.begin():
        seed(db, settings())
