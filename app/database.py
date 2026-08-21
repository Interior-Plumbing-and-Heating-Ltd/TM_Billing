"""Database engine / session setup (SQLite via SQLAlchemy)."""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

# Project root = two levels up from this file (.../TM_Billing)
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"          # synced (OneDrive): config, uploads, logs — NOT the live DB
DATA_DIR.mkdir(exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

# The live SQLite DB must NOT live in the OneDrive-synced folder — cloud sync of an
# open SQLite file causes "database is locked" errors and conflict-copy corruption,
# which is dangerous for an unattended writer. Default it to a LOCAL (non-synced)
# per-machine path. Override with TM_DB (use a truly local path, never a synced one).
LOCAL_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "IPH" / "TM_Billing"
try:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    LOCAL_DIR = DATA_DIR  # last-resort fallback
DB_PATH = os.environ.get("TM_DB") or str(LOCAL_DIR / "tmbilling.db")
ENGINE = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)

@event.listens_for(ENGINE, "connect")
def _sqlite_pragmas(dbapi_conn, _rec):
    """WAL + a busy timeout so several users can read while one writes, instead of
    hitting 'database is locked'. Safe on a single local disk (never a network share)."""
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


SessionLocal = sessionmaker(bind=ENGINE, autoflush=False, expire_on_commit=False, future=True)


class Base(DeclarativeBase):
    pass


def get_db():
    """FastAPI dependency: yields a session and always closes it."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_columns(conn, table: str, cols: dict[str, str]) -> None:
    """Idempotently ADD COLUMN any missing columns on an existing table. SQLite's
    create_all only creates missing TABLES, not new columns on existing ones, so
    schema additions to a populated table would otherwise need a full DB wipe."""
    existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
    for name, ddl in cols.items():
        if name not in existing:
            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db():
    from . import models  # noqa: F401  (register models)
    Base.metadata.create_all(ENGINE)
    # lightweight migrations for columns added to pre-existing tables
    with ENGINE.begin() as conn:
        _ensure_columns(conn, "projects", {
            "bill_to": "TEXT DEFAULT ''",
            "holdback_pct": "FLOAT DEFAULT 10.0",
            "gst_pct": "FLOAT DEFAULT 5.0",
        })
        _ensure_columns(conn, "daily_logs", {
            "kind": "VARCHAR(20) DEFAULT 'manpower'",
        })
        # shift rotations, added after assignments shipped
        _ensure_columns(conn, "assignments", {
            "shift_mode": "VARCHAR(10) DEFAULT 'week'",
            "rotation_on": "INTEGER DEFAULT 0",
            "rotation_off": "INTEGER DEFAULT 0",
            "rotation_anchor": "DATE",
        })
