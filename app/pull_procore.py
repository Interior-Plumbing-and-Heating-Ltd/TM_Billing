"""Unattended Procore pull — for scheduled/automatic sync.

Run manually:
    python -m app.pull_procore [--days 14] [--project 26-1036]
or on a schedule via schedule_procore_pull.ps1 (Windows Task Scheduler).

Pulls timecards, equipment logs and daily logs for every project that has a
Procore project id, into the app database. Safe to run repeatedly (imports
dedupe). Each feed is isolated so one failing endpoint does not stop the rest.

SECURITY:
  * Credentials come from environment variables PROCORE_CLIENT_ID /
    PROCORE_CLIENT_SECRET (see PROCORE_SETUP.md). They are NEVER written to the
    log, and NEVER put in data/procore_config.json (that folder is OneDrive-synced).
  * This script only reads from Procore; it writes only to the local app DB.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta

from .database import DATA_DIR, SessionLocal, init_db
from .ingest import procore_api
from .models import Project

LOG = DATA_DIR / "procore_pull.log"
FEEDS = ("time", "equipment", "dailylog")


def _log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Automatic Procore pull into the T&M app.")
    ap.add_argument("--days", type=int, default=14, help="lookback window in days (default 14)")
    ap.add_argument("--project", default="", help="limit to one project number (e.g. 26-1036)")
    args = ap.parse_args()

    init_db()
    if not procore_api.is_configured():
        _log("Procore is NOT configured (set PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET "
             "env vars — see PROCORE_SETUP.md). Nothing pulled.")
        return 2

    db = SessionLocal()
    try:
        if args.project:
            # distinguish "wrong number" from "exists but not mapped" so a targeted
            # test run doesn't look like a global no-op
            proj = db.query(Project).filter(Project.number == args.project).first()
            if not proj:
                _log(f"Project '{args.project}' not found. Nothing to pull.")
                return 3
            if not proj.procore_project_id:
                _log(f"Project '{args.project}' has no Procore project id set (not mapped). Nothing to pull.")
                return 3
            projects = [proj]
        else:
            projects = db.query(Project).filter(Project.procore_project_id != "").all()
            if not projects:
                _log("No projects have a Procore project id set. Nothing to pull.")
                return 0

        end = date.today()
        start = end - timedelta(days=max(args.days, 1))
        _log(f"Starting pull for {len(projects)} project(s), {start} to {end}.")
        grand = failures = 0
        for p in projects:
            for feed in FEEDS:
                try:
                    batches = procore_api.pull(db, p.id, p.procore_project_id, [feed],
                                               start, end, imported_by="auto-pull")
                    n = sum(b.row_count for b in batches)
                    grand += n
                    _log(f"  {p.number}: {feed} -> {n} new row(s)")
                except procore_api.ProcoreNotConfigured as e:
                    db.rollback()
                    _log(f"  {p.number}: {feed} skipped — {e}")
                    failures += 1
                except Exception as e:  # noqa: BLE001 — isolate per feed; roll back partial writes; log type only, never the secret
                    db.rollback()
                    _log(f"  {p.number}: {feed} FAILED — {type(e).__name__}: {e}")
                    failures += 1
        _log(f"Pull complete: {grand} new row(s) total, {failures} feed failure(s).")
        return 1 if failures else 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
