import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.config import settings
from app.secret_store import encrypt_saved_secrets

logger = logging.getLogger(__name__)

BACKUPS_KEPT = 7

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


def sqlite_path(database_engine):
    """The SQLite database file, or None for other databases"""
    path = database_engine.url.database
    return path if database_engine.dialect.name == "sqlite" and path and path != ":memory:" else None


def copy_sqlite(path, backup_path):
    """Copy a SQLite database, even while it is in use, and check the copy"""
    # The copy contains bank data, so only its owner may read it.
    os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup_path)) as target:
        source.backup(target)
        result = target.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"The database copy is damaged: {result}")


def daily_backups(database_engine=None):
    """The daily backup files, oldest first"""
    path = sqlite_path(database_engine or engine)
    return sorted((Path(path).parent / "backups").glob(f"{Path(path).stem}-????-??-??.db")) if path else []


def back_up_daily(database_engine=None):
    """Make today's backup unless there is one, and keep the newest BACKUPS_KEPT"""
    database_engine = database_engine or engine
    path = sqlite_path(database_engine)
    if not path:
        return
    folder = Path(path).parent / "backups"
    backup = folder / f"{Path(path).stem}-{datetime.utcnow():%Y-%m-%d}.db"
    if backup.exists():
        return
    unfinished = backup.with_suffix(".unfinished")
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        unfinished.unlink(missing_ok=True)
        copy_sqlite(path, unfinished)
        unfinished.rename(backup)
        # Only after a good copy, so a damaged database never pushes out the good backups
        for old in daily_backups(database_engine)[:-BACKUPS_KEPT]:
            old.unlink()
        logger.info("Backed up the database to %s", backup)
    except Exception:
        logger.exception("Could not back up the database")


def backup_sqlite(database_engine):
    """Copy a SQLite database file next to itself and return the copy's path"""
    path = sqlite_path(database_engine)
    if not path:
        return None

    backup_path = f"{path}.before-upgrade-{datetime.utcnow():%Y%m%d%H%M%S}"
    copy_sqlite(path, backup_path)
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
    encrypt_saved_secrets(database_engine)
