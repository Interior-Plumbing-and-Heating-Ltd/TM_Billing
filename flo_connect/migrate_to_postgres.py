"""Copy an existing SQLite database into Postgres (Supabase).

    python migrate_to_postgres.py --check
    python migrate_to_postgres.py --dry-run
    python migrate_to_postgres.py

Reads the source SQLite file and the target connection string from the same
places the app does (``TM_DB`` / ``TM_DATA_DIR``, and ``DATABASE_URL`` / ``db.json`` in the data dir), so
if the app can reach Supabase, so can this.

WHAT IT DOES, AND WHAT IT REFUSES TO DO
---------------------------------------
Creates the schema on the target, then copies every table in foreign-key-safe
order and resets each id sequence past the highest id copied — miss that last
step and the first row the app inserts collides with an existing primary key.

It **will not** write into a target that already holds rows unless you say which
way you mean it:

    --truncate   empty the target tables first (destructive, and it says so)
    --append     add to what's there (ids must not collide)

and it never touches the source. The SQLite file is left exactly as it was, so a
failed run costs nothing but the time — you still have the original to retry from.

Run ``--check`` first: it connects to both ends, reports row counts, and writes
nothing at all.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import create_engine, func, insert, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import models  # noqa: E402,F401  — registers Flo Connect's tables on Base

# The Resource Planning tables live in their own module and are only registered on
# Base when it is imported. Without this they are absent from Base.metadata and the
# migration would quietly skip every assignment and request — a silent data loss,
# not an error. Tolerated if the drop-in isn't installed on this machine.
try:
    from app import rp_models  # noqa: E402,F401
except ImportError:
    pass
from app.database import (  # noqa: E402
    DATABASE_URL,
    DB_PATH,
    Base,
    safe_url,
    serialized_ddl,
)

#: Rows per INSERT. Big enough to be quick over the wire, small enough that a
#: failure doesn't roll back an hour of work.
BATCH = 500


def _source_engine(path: str):
    if not Path(path).exists():
        raise SystemExit(f"No SQLite database at {path} — nothing to migrate.\n"
                         "Set TM_DB to the file you mean.")
    return create_engine(f"sqlite:///{path}", future=True)


def _target_engine(url: str):
    if not url:
        raise SystemExit(
            "No Postgres connection string configured.\n"
            "Set DATABASE_URL, or put {\"url\": \"postgresql://...\"} in db.json in the\n"
            "data dir (Supabase: Project Settings -> Database -> Connection string).")
    if not url.startswith("postgresql"):
        raise SystemExit(f"Target is not Postgres: {safe_url(url)}")
    # Same connect args the app uses, so "it migrated" and "it runs" can't disagree.
    from app.database import _engine_for
    return _engine_for(url)


def _counts(engine, tables) -> dict[str, int]:
    out: dict[str, int] = {}
    with engine.connect() as conn:
        for t in tables:
            try:
                out[t.name] = conn.execute(select(func.count()).select_from(t)).scalar_one()
            except Exception:
                out[t.name] = -1        # table not there yet
    return out


def _reset_sequence(conn, table) -> None:
    """Move the id sequence past the highest id we just inserted.

    Copied rows carry their original ids, which the sequence knows nothing about —
    without this the next insert tries to reuse id 1.
    """
    pk = list(table.primary_key.columns)
    if len(pk) != 1 or not pk[0].autoincrement:
        return
    col = pk[0].name
    conn.execute(text(
        f"SELECT setval(pg_get_serial_sequence('{table.name}', '{col}'), "
        f"COALESCE((SELECT MAX({col}) FROM {table.name}), 0) + 1, false)"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true",
                    help="connect to both ends, report row counts, write nothing")
    ap.add_argument("--dry-run", action="store_true",
                    help="create the schema on the target but copy no rows")
    ap.add_argument("--truncate", action="store_true",
                    help="empty the target tables first (destructive)")
    ap.add_argument("--append", action="store_true",
                    help="add to whatever the target already holds")
    ap.add_argument("--source", default=DB_PATH, help=f"SQLite file (default {DB_PATH})")
    args = ap.parse_args()

    src = _source_engine(args.source)
    dst = _target_engine(DATABASE_URL)
    tables = list(Base.metadata.sorted_tables)          # parents before children

    print(f"source  {args.source}")
    print(f"target  {safe_url(DATABASE_URL)}")
    print(f"tables  {len(tables)}\n")

    src_counts = _counts(src, tables)
    total = sum(n for n in src_counts.values() if n > 0)

    if args.check:
        dst_counts = _counts(dst, tables)
        print(f"{'table':28} {'source':>10} {'target':>10}")
        for t in tables:
            s, d = src_counts[t.name], dst_counts[t.name]
            print(f"{t.name:28} {('-' if s < 0 else s):>10} {('absent' if d < 0 else d):>10}")
        print(f"\n{total} row(s) to copy. Nothing written.")
        return 0

    with serialized_ddl() as conn:
        Base.metadata.create_all(conn, checkfirst=True)
    print("schema ready on target")

    if args.dry_run:
        print(f"dry run — schema created, {total} row(s) NOT copied")
        return 0

    # Guard: a target with rows in it needs an explicit decision.
    dst_counts = _counts(dst, tables)
    occupied = {n: c for n, c in dst_counts.items() if c > 0}
    if occupied and not (args.truncate or args.append):
        print("Target already holds rows:", file=sys.stderr)
        for n, c in sorted(occupied.items()):
            print(f"  {n}: {c}", file=sys.stderr)
        print("\nRe-run with --truncate (empty them first, destructive) or "
              "--append (add to them).", file=sys.stderr)
        return 2

    if args.truncate and occupied:
        names = ", ".join(t.name for t in tables)
        with dst.begin() as conn:
            # One statement so FK order doesn't matter; CASCADE covers dependents.
            conn.execute(text(f"TRUNCATE TABLE {names} RESTART IDENTITY CASCADE"))
        print(f"truncated {len(tables)} table(s) on target")

    copied = 0
    with Session(src) as s_sess, dst.begin() as d_conn:
        for t in tables:
            n = src_counts.get(t.name, 0)
            if n <= 0:
                continue
            rows = [dict(r._mapping) for r in s_sess.execute(select(t))]
            for i in range(0, len(rows), BATCH):
                d_conn.execute(insert(t), rows[i:i + BATCH])
            _reset_sequence(d_conn, t)
            copied += len(rows)
            print(f"  {t.name:28} {len(rows):>8} copied")

    print(f"\ncopied {copied} row(s)")
    after = _counts(dst, tables)
    bad = [t.name for t in tables
           if src_counts.get(t.name, 0) > 0 and after.get(t.name, 0) < src_counts[t.name]]
    if bad:
        print(f"WARNING: fewer rows on the target than the source for: {', '.join(bad)}",
              file=sys.stderr)
        return 1
    print("row counts match. Point the app at DATABASE_URL and restart.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
