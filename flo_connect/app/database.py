"""Database engine / session setup — SQLite by default, Postgres (Supabase) when configured.

THREE SEPARATE LOCATIONS
------------------------
The app is deliberately split so that updating the code can never touch the
data. Each part has its own root and its own environment variable:

  1. CODE         this repo (ROOT).            Replaceable wholesale — git pull,
                  copy over, delete and re-clone. Holds nothing you can't rebuild.
  2. DATA         TM_DATA_DIR -> the SQLite    Never inside the code folder.
                  database (+ its -wal/-shm).
  3. ATTACHMENTS  TM_FILES_DIR -> uploaded     Never inside the code folder.
                  invoice PDFs, LEM packages.

Defaults keep a single-machine install working with no configuration, but on a
server set all of them explicitly (deploy/serve.ps1 does this) so the code
directory is disposable.

  TM_DATA_DIR   folder for the database        default %LOCALAPPDATA%\\IPH\\TM_Billing
  TM_FILES_DIR  folder for attachments         default <TM_DATA_DIR>\\files
  TM_DB         full path to the .db file      default <TM_DATA_DIR>\\tmbilling.db
                (overrides TM_DATA_DIR for the database only; used by the tests)

Both data locations must be on LOCAL disk — never a network share or a
cloud-synced folder. Cloud-syncing an open SQLite file causes lock errors and
conflict-copy corruption; SQLite's locking is not reliable over SMB.

A SHARED DATABASE (SUPABASE)
----------------------------
Everything above describes SQLite, which is a *file* — and a file lives on one
machine. That is the right default for a single-desktop install, but it means two
people running their own copy are looking at two different databases. For
anything company-wide (Resource Planning above all: "who is spare next week"
must not have a different answer per desk) point everyone at one Postgres
database instead:

  DATABASE_URL        the connection string, or put {"url": "..."} in db.json
                      in the DATA dir (see config_file). Unset = SQLite, exactly
                      as before.
  TM_DB_SSLMODE       override the TLS mode; default 'require'. A self-hosted
                      Postgres with no TLS needs 'disable'.

Same models, same code, either backend. The connection string contains the
database password, so it is never logged — safe_url() masks it — and db.json
belongs in the DATA dir, never in the code folder that gets copied around.

Migrate an existing SQLite database across with tools/migrate_to_postgres.py.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

# ---- 1. CODE ---------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent          # .../TM_Billing (the repo)
CONFIG_DIR = ROOT / "data"                             # non-secret config that ships with the code
CONFIG_DIR.mkdir(exist_ok=True)
DATA_DIR = CONFIG_DIR                                  # back-compat alias (config lookups)


def _clean(v) -> str:
    """Trim whitespace and any stray quotes someone pasted around a value."""
    return str(v or "").strip().strip('"').strip("'").strip()


def _resolve_dir(env_name: str, default: Path) -> Path:
    """Use the env var if set, else the default. Falls back to the default if the
    configured path can't be created, so a typo can't stop the app booting."""
    raw = _clean(os.environ.get(env_name))
    candidate = Path(raw) if raw else default
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    except Exception:
        default.mkdir(parents=True, exist_ok=True)
        return default


_LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
_DEFAULT_DATA = _LOCALAPPDATA / "IPH" / "TM_Billing"

# ---- 2. DATA (the database) ------------------------------------------------
LOCAL_DIR = _resolve_dir("TM_DATA_DIR", _DEFAULT_DATA)
DB_PATH = _clean(os.environ.get("TM_DB")) or str(LOCAL_DIR / "tmbilling.db")
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

# ---- 3. ATTACHMENTS -------------------------------------------------------
UPLOAD_DIR = _resolve_dir("TM_FILES_DIR", LOCAL_DIR / "files")

# ---- config + logs ---------------------------------------------------------
LOG_DIR = _resolve_dir("TM_LOG_DIR", LOCAL_DIR / "logs")


def config_file(name: str) -> Path:
    """Where a settings file lives.

    Settings the user entered (Procore config, SharePoint root, column-map
    overrides) belong with the DATA, not the code — otherwise replacing the code
    folder to update would wipe them. Reads prefer the data dir but fall back to
    the code dir so installs made before the split keep working; writes should
    always go to the returned path.
    """
    current = LOCAL_DIR / name
    if current.exists():
        return current
    legacy = CONFIG_DIR / name
    if legacy.exists():
        return legacy
    return current            # doesn't exist yet -> create it in the data dir


# --------------------------------------------------------------------------- #
# Which backend, and how to reach it
# --------------------------------------------------------------------------- #
def _url_from_file() -> str:
    """The connection string from db.json, if there is one.

    Uses config_file(), so it lands in the DATA dir with the other settings — it
    holds the database password and must not travel with the code folder.
    """
    try:
        path = config_file("db.json")
        if path.exists():
            return _clean(json.loads(path.read_text(encoding="utf-8")).get("url"))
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
            return urlunsplit((parts.scheme, f"{parts.username}:***@{host}", parts.path, "", ""))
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
        "application_name": "iph_flo_connect",
    }
    # Supabase requires TLS, so default to it — but only when nobody has already
    # said otherwise. An sslmode in the URL wins (that is the user being explicit),
    # and a self-hosted Postgres with no TLS needs TM_DB_SSLMODE=disable or it
    # can't be reached at all. 'require' rather than 'verify-full' because a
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

    SQLite only — PRAGMA is not SQL Postgres understands.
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
#: rp_models.ensure_tables() uses the same one, so the two can't create at once.
_DDL_LOCK_KEY = 5411991


@contextmanager
def serialized_ddl():
    """Run schema DDL with every other process holding off. See init_db().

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


#: SQLite is famously relaxed about column types; Postgres is not. These two
#: appear in the migrations below and are the only translations needed.
_PG_DDL = (
    # SQLite stores booleans as 0/1 and accepts DEFAULT 0 on a BOOLEAN column.
    # Postgres rejects it outright: "column ... is of type boolean but default
    # expression is of type integer".
    (re.compile(r"\bBOOLEAN(\s+DEFAULT\s+)0\b", re.I), r"BOOLEAN\1false"),
    (re.compile(r"\bBOOLEAN(\s+DEFAULT\s+)1\b", re.I), r"BOOLEAN\1true"),
    # DATETIME is a SQLite/MySQL spelling; Postgres wants TIMESTAMP.
    (re.compile(r"\bDATETIME\b", re.I), "TIMESTAMP"),
)


def portable_ddl(ddl: str) -> str:
    """Translate a column DDL fragment for the current backend.

    The fragments in init_db are written the SQLite way (that is how they have
    always been written, and rewriting them all would be a bigger change than
    this function). On Postgres they are adjusted on the way past.
    """
    if DIALECT == "sqlite":
        return ddl
    for pattern, repl in _PG_DDL:
        ddl = pattern.sub(repl, ddl)
    return ddl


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

    create_all only creates missing TABLES, not new columns on existing ones, so
    schema additions to a populated table would otherwise need a full DB wipe.
    A table that isn't there at all is skipped — create_all has just made it with
    these columns already in place, and on Postgres an ALTER against a missing
    table would abort the whole transaction rather than just erroring.
    """
    existing = _existing_columns(conn, table)
    if not existing:
        return
    for name, ddl in cols.items():
        if name not in existing:
            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {portable_ddl(ddl)}")


def init_db():
    """Create any missing tables/columns. Safe to call from every process start.

    MUST be serialised. create_all(checkfirst=True) does "does this table exist?"
    then "CREATE TABLE" as two separate steps, so two processes starting at the
    same moment can both decide a table is missing and both create it. On SQLite
    that leaves TWO entries with the same name in sqlite_master, which shifts
    every later rootpage and scrambles the file — tables start reading each
    other's pages and the database is unrecoverable. It has happened on this app;
    do not remove the lock. (The app server, the scheduled Procore pull and any
    CLI command all call this on startup, so concurrent starts are normal, not
    hypothetical.) On Postgres the failure is different but no more welcome: the
    concurrent CREATEs deadlock against each other.

    So both backends take a real cross-process lock, through the database itself,
    with no lock file or OS-specific code: BEGIN EXCLUSIVE on SQLite, a
    transaction-scoped advisory lock on Postgres. Losers of the race block, then
    find the tables already there.
    """
    from . import models  # noqa: F401  (register models)
    with serialized_ddl() as conn:
        # create_all MUST run on this same connection — passing ENGINE would
        # open a second one and deadlock against the lock we just took.
        Base.metadata.create_all(conn, checkfirst=True)
        # lightweight migrations for columns added to pre-existing tables
        _ensure_columns(conn, "projects", {
            "bill_to": "TEXT DEFAULT ''",
            "holdback_pct": "FLOAT DEFAULT 10.0",
            "gst_pct": "FLOAT DEFAULT 5.0",
            "labour_billing_mode": "VARCHAR(10) DEFAULT 'actual'",
            "po_number": "VARCHAR(80) DEFAULT ''",
            "kojo_job_codes": "VARCHAR(200) DEFAULT ''",
            "timesheet_toggles": "VARCHAR(300) DEFAULT ''",
        })
        _ensure_columns(conn, "client_invoices", {
            "po_number": "VARCHAR(80) DEFAULT ''",
        })
        _ensure_columns(conn, "daily_logs", {
            "kind": "VARCHAR(20) DEFAULT 'manpower'",
        })
        _ensure_columns(conn, "cost_entries", {
            "bill_rate_override": "FLOAT DEFAULT 0.0",
            "sov_posted": "BOOLEAN DEFAULT 0",
        })
        _ensure_columns(conn, "kojo_orders", {
            "job_code": "VARCHAR(30) DEFAULT ''",
            "ordered_by": "VARCHAR(120) DEFAULT ''",
        })
        _ensure_columns(conn, "kojo_deliveries", {
            "received_by": "VARCHAR(120) DEFAULT ''",
        })
        _ensure_columns(conn, "jha_docs", {
            "signoffs": "TEXT DEFAULT ''",
        })
        _ensure_columns(conn, "vendor_invoice_docs", {
            "review_status": "VARCHAR(40) DEFAULT 'Pending'",
            "reviewed_by": "VARCHAR(80) DEFAULT ''",
            "reviewed_at": "DATETIME",
        })


def integrity_report() -> dict:
    """Cheap health check: schema duplicates + the backend's own integrity check.

    Run by the startup check and available for a scheduled task, because the
    corruption above is silent until something tries to read the affected table.

    On Postgres the duplicate-name check is the same question asked of the
    catalog; there is no equivalent of PRAGMA integrity_check, so a connectivity
    probe stands in — a managed Postgres is not going to hand back a scrambled
    page file the way a cloud-synced SQLite file will.
    """
    out: dict = {"ok": True, "problems": [], "dialect": DIALECT}
    try:
        with ENGINE.connect() as conn:
            if DIALECT == "sqlite":
                dupes = conn.exec_driver_sql(
                    "SELECT type, name, COUNT(*) c FROM sqlite_master "
                    "GROUP BY type, name HAVING c > 1"
                ).fetchall()
                if dupes:
                    out["problems"].append(
                        "duplicate schema entries: "
                        + ", ".join(f"{d[0]} {d[1]} x{d[2]}" for d in dupes))
                res = [r[0] for r in conn.exec_driver_sql("PRAGMA integrity_check").fetchall()]
                if res != ["ok"]:
                    out["problems"].append("integrity_check: " + "; ".join(res[:5]))
            else:
                dupes = conn.execute(text(
                    "SELECT table_name, COUNT(*) c FROM information_schema.tables "
                    "WHERE table_schema = current_schema() "
                    "GROUP BY table_name HAVING COUNT(*) > 1")).fetchall()
                if dupes:
                    out["problems"].append(
                        "duplicate schema entries: "
                        + ", ".join(f"table {d[0]} x{d[1]}" for d in dupes))
                conn.execute(text("SELECT 1")).scalar_one()
    except Exception as e:  # a malformed schema raises here rather than returning rows
        out["problems"].append(f"{type(e).__name__}: {e}")
    out["ok"] = not out["problems"]
    return out
