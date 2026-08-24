"""Database engine / session setup — SQLite by default, Postgres (Supabase) when configured.

WHY THERE ARE TWO BACKENDS
--------------------------
SQLite is the right default for a single-desktop install: no server, no
credentials, nothing to administer. But it is a *file*, and a file lives on one
machine — which is exactly the problem with company-wide planning. Two PMs
opening Resource Planning on two laptops are looking at two different databases,
so "who is spare next week" has a different answer per desk. Pointing everyone at
one Postgres database (Supabase) is what makes the answer shared.

So: same models, same code, either backend. Set ``DATABASE_URL`` and the app uses
Postgres; leave it unset and nothing changes from before.

CONFIGURING SUPABASE
--------------------
The connection string is a **credential** — it contains the database password. It
is read from, in order:

1. ``DATABASE_URL`` (or ``TM_DATABASE_URL``) in the environment, or
2. ``{"url": "..."}`` in ``db.json`` in the LOCAL (non-synced) config dir.

Never commit it, and never put it in the OneDrive-synced ``data/`` folder — that
would sync the production password to every machine and into file history.

In Supabase: Project Settings → Database → Connection string → URI.

    postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:6543/postgres

Port **6543** is the transaction pooler and is the right choice for a web app —
see ``_engine_for`` for the two settings it requires. Port 5432 (session pooler or
direct) also works.

Migrate an existing SQLite database across with ``tools/migrate_to_postgres.py``.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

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


# --------------------------------------------------------------------------- #
# Which backend, and how to reach it
# --------------------------------------------------------------------------- #
def _clean(v) -> str:
    """Trim whitespace and any stray quotes someone pasted around a value."""
    return str(v or "").strip().strip('"').strip("'").strip()


def _url_from_file() -> str:
    """The connection string from the LOCAL creds file, if there is one.

    Local, not synced: this holds the database password, so it must not travel
    with the OneDrive folder.
    """
    for path in (LOCAL_DIR / "db.json", DATA_DIR / "db.json"):
        try:
            if path.exists():
                url = _clean(json.loads(path.read_text(encoding="utf-8")).get("url"))
                if url:
                    return url
        except Exception:  # noqa: BLE001 — a malformed creds file must not stop startup
            pass
    return ""


def normalize_url(url: str) -> str:
    """Make a pasted connection string usable by SQLAlchemy 2 + psycopg 3.

    Providers hand out ``postgres://`` and ``postgresql://``; SQLAlchemy 2 needs
    an explicit driver or it reaches for psycopg2, which we don't ship. Anything
    that isn't Postgres is returned untouched.
    """
    url = _clean(url)
    if not url:
        return ""
    lower = url.lower()
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgresql+asyncpg://"):
        if lower.startswith(prefix):
            return url                      # caller named a driver; respect it
    for prefix in ("postgresql://", "postgres://"):
        if lower.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = normalize_url(os.environ.get("DATABASE_URL")
                             or os.environ.get("TM_DATABASE_URL")
                             or _url_from_file())
IS_POSTGRES = DATABASE_URL.startswith("postgresql")


def safe_url(url: str = "") -> str:
    """The connection string with the password blanked, for logs and status pages.

    Never log or render the raw URL: it carries the database password.
    """
    url = url or DATABASE_URL
    if not url:
        return f"sqlite:///{DB_PATH}"
    try:
        parts = urlsplit(url)
        if parts.password:
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            netloc = f"{parts.username}:***@{host}"
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except Exception:  # noqa: BLE001
        return "(unparseable connection string)"
    return url


def _engine_for(url: str):
    """Build the engine for whichever backend is configured."""
    if not url:
        return create_engine(
            f"sqlite:///{DB_PATH}",
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )

    # Supabase's transaction pooler (port 6543) multiplexes one server connection
    # across many clients, which breaks two things psycopg does by default:
    #
    #   * prepared statements — the pooler may hand the next query to a different
    #     backend that has never seen the prepared name ("prepared statement
    #     _pg3_0 does not exist"), so prepare_threshold=None turns them off; and
    #   * client-side pooling — pooling a pooled connection just holds slots open,
    #     so NullPool lets the pooler do its job.
    #
    # On 5432 (session pooler or a direct connection) neither applies and normal
    # pooling with pool_pre_ping is what you want.
    # A clear message beats a bare ModuleNotFoundError from deep inside SQLAlchemy:
    # this is the one new dependency, and it is only needed once someone actually
    # points the app at Postgres.
    try:
        import psycopg  # noqa: F401
    except ImportError as e:
        raise RuntimeError(
            "A Postgres connection string is configured but the psycopg driver is not "
            "installed. Run:  pip install \"psycopg[binary]>=3.1\"   (or clear "
            "DATABASE_URL / db.json to go back to SQLite)."
        ) from e

    pooled = ":6543" in url
    connect_args = {
        "prepare_threshold": None,
        "connect_timeout": 15,
        "application_name": "iph_tm_billing",
    }
    # Supabase requires TLS, so default to it — but only when nobody has already
    # said otherwise. An sslmode in the URL wins (that is the user being explicit),
    # and a self-hosted or local Postgres with no TLS needs TM_DB_SSLMODE=disable
    # or it can't be reached at all. 'require' rather than 'verify-full' because a
    # Windows desktop has no CA bundle to verify the chain against.
    if "sslmode=" not in url.lower():
        connect_args["sslmode"] = _clean(os.environ.get("TM_DB_SSLMODE")) or "require"
    if pooled:
        return create_engine(url, poolclass=NullPool, connect_args=connect_args,
                             pool_pre_ping=True, future=True)
    return create_engine(url, pool_size=5, max_overflow=5, pool_recycle=1800,
                         pool_pre_ping=True, connect_args=connect_args, future=True)


ENGINE = _engine_for(DATABASE_URL)
DIALECT = ENGINE.dialect.name


@event.listens_for(ENGINE, "connect")
def _sqlite_pragmas(dbapi_conn, _rec):
    """WAL + a busy timeout so several users can read while one writes, instead of
    hitting 'database is locked'. Safe on a single local disk (never a network share).

    SQLite only — PRAGMA is not SQL Postgres understands, and the listener is
    attached to whichever engine got built.
    """
    if DIALECT != "sqlite":
        return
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


def backend_status() -> dict:
    """What backend we're on, for a status page. Never returns the password."""
    return {"dialect": DIALECT, "shared": IS_POSTGRES, "url": safe_url(),
            "db_file": "" if IS_POSTGRES else DB_PATH}


# --------------------------------------------------------------------------- #
# Schema creation and small migrations
# --------------------------------------------------------------------------- #
#: Arbitrary but fixed key for the Postgres advisory lock used to serialise DDL.
_DDL_LOCK_KEY = 5411991


@contextmanager
def serialized_ddl():
    """Run schema DDL with every other process holding off.

    Two writers running ``create_all`` at once is not harmless. On SQLite it can
    duplicate ``sqlite_master`` entries and corrupt the file; on Postgres, several
    workers booting together deadlock against each other in ``CREATE TABLE``. So
    both get a real lock: ``BEGIN EXCLUSIVE`` on SQLite, a transaction-scoped
    advisory lock on Postgres (released automatically at COMMIT or ROLLBACK).

    Yields a Connection. Commits on success, rolls back on any exception.
    """
    with ENGINE.connect() as conn:
        if DIALECT == "sqlite":
            conn.exec_driver_sql("BEGIN EXCLUSIVE")
        else:
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _DDL_LOCK_KEY})
        try:
            yield conn
            conn.exec_driver_sql("COMMIT")
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            raise


def _existing_columns(conn, table: str) -> set[str]:
    """Column names on an existing table, whichever backend we're on."""
    if DIALECT == "sqlite":
        return {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
    rows = conn.execute(
        text("SELECT column_name FROM information_schema.columns "
             "WHERE table_schema = current_schema() AND table_name = :t"),
        {"t": table},
    )
    return {r[0] for r in rows}


def _ensure_columns(conn, table: str, cols: dict[str, str]) -> None:
    """Idempotently ADD COLUMN any missing columns on an existing table.

    ``create_all`` only creates missing TABLES, not new columns on existing ones,
    so schema additions to a populated table would otherwise need a full DB wipe.
    A table that doesn't exist yet is skipped — ``create_all`` has just made it
    with the columns already in place.

    The DDL fragments in ``init_db`` are deliberately plain
    (``TEXT``/``FLOAT``/``INTEGER``/``VARCHAR(n)``/``DATE`` with a literal
    default), which both SQLite and Postgres accept unchanged.
    """
    existing = _existing_columns(conn, table)
    if not existing:
        return
    for name, ddl in cols.items():
        if name not in existing:
            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db():
    from . import models  # noqa: F401  (register models)
    with serialized_ddl() as conn:
        Base.metadata.create_all(conn, checkfirst=True)
        # lightweight migrations for columns added to pre-existing tables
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
