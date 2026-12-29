import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.config import settings

logger = logging.getLogger(__name__)

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if "sqlite" in settings.database_url else {}
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """Dependency for FastAPI routes"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def backup_sqlite(database_engine):
    """Copy a SQLite database file next to itself and return the copy's path"""
    path = database_engine.url.database
    if database_engine.dialect.name != "sqlite" or not path or path == ":memory:":
        return None

    backup_path = f"{path}.before-upgrade-{datetime.utcnow():%Y%m%d%H%M%S}"
    # The copy contains bank tokens, so only its owner may read it.
    os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup_path)) as target:
        source.backup(target)
    logger.info("Backed up database to %s before upgrading it", backup_path)
    return backup_path


def init_db(bind=None):
    """Initialize database tables"""
    database_engine = bind or engine
    Base.metadata.create_all(bind=database_engine)

    columns = {
        column["name"]
        for column in inspect(database_engine).get_columns("imported_transactions")
    }
    missing = {
        name: column_type
        for name, column_type in {
            "transaction_details": "JSON",
            "firefly_transaction_id": "VARCHAR",
            "firefly_account_id": "VARCHAR",
            "error_message": "TEXT",
            "outcome": "VARCHAR",
        }.items()
        if name not in columns
    }
    if missing:
        backup_sqlite(database_engine)
        with database_engine.begin() as connection:
            for name, column_type in missing.items():
                connection.execute(text(
                    f"ALTER TABLE imported_transactions ADD COLUMN {name} {column_type}"
                ))
