"""Resource Planning tables — assignments, requests, and the people who fill them.

Kept in their own module rather than added to models.py so that the Resource
Planning tool is a purely additive drop-in: nothing pre-existing has to change
for it to work, and removing it means deleting files, not unpicking edits.

The tables register on the same declarative Base as everything else, so
`init_db()` creates them with the rest — but only if this module was imported
before it ran, and that depends on the entry point. The web app imports it (via
the router); a CLI command or the scheduled Procore pull imports `models` and
`database` and never touches `routes/`, so for those it would not be registered
in time. :func:`ensure_tables` closes that hole on demand.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


# --------------------------------------------------------------------------- #
# Resource Planning (Procore Workforce/Resource Planning) — assignments,
# assignment requests, and the people who can fill them.
#
# This is forward-looking manpower: who is booked (or requested) on which job,
# for which dates. It feeds the manpower-loading grid and the Excel round-trip
# that pushes changes back to Procore. It is NOT cost — nothing here bills.
# --------------------------------------------------------------------------- #
ASSIGNMENT_KINDS = {"assignment": "Assignment", "request": "Request"}
# Local push lifecycle for a row that a PM edited in Excel
PUSH_STATES = {
    "synced": "In sync with Procore",
    "pending": "Edited locally — not yet pushed",
    "pushed": "Pushed to Procore",
    "error": "Push failed",
    "local": "Local only — never pushed",
}


class ResourcePerson(Base):
    """A person in Procore Resource Planning who can be assigned to a job.

    Deliberately minimal personal data (BC PIPA): name, employee number, job
    title, group and status — what manpower planning needs and nothing more.
    No contact details, no pay, no performance data.
    """
    __tablename__ = "resource_people"
    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(120), default="", index=True)  # Procore person id
    name: Mapped[str] = mapped_column(String(150), index=True)
    employee_number: Mapped[str] = mapped_column(String(50), default="")
    job_title: Mapped[str] = mapped_column(String(120), default="")   # Journeyman Plumber, Foreman …
    trade_group: Mapped[str] = mapped_column(String(120), default="")  # Plumbing / HVAC / Sprinkler …
    status: Mapped[str] = mapped_column(String(30), default="Active")
    hours_per_day: Mapped[float] = mapped_column(Float, default=8.0)  # capacity basis for FTE
    source: Mapped[str] = mapped_column(String(30), default="procore_rp")
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    assignments = relationship("Assignment", back_populates="person")


class Assignment(Base):
    """One Resource Planning row: an assignment (a named person booked to a job)
    or a request (a needed body — a job title/trade with no name yet).

    Project is stored twice on purpose: `project_id` links to a local T&M project
    when one is mapped, and `procore_project_*` always carries what Procore
    reported, so jobs that aren't set up locally still appear in the sheet.
    """
    __tablename__ = "assignments"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), default="assignment", index=True)
    external_id: Mapped[str] = mapped_column(String(120), default="", index=True)  # Procore id ('' = local)

    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    procore_project_id: Mapped[str] = mapped_column(String(50), default="", index=True)
    project_number: Mapped[str] = mapped_column(String(50), default="")
    project_name: Mapped[str] = mapped_column(String(255), default="")

    person_id: Mapped[int | None] = mapped_column(ForeignKey("resource_people.id"), nullable=True, index=True)
    person_external_id: Mapped[str] = mapped_column(String(120), default="")
    person_name: Mapped[str] = mapped_column(String(150), default="", index=True)  # '' on an unfilled request
    job_title: Mapped[str] = mapped_column(String(120), default="")
    trade_group: Mapped[str] = mapped_column(String(120), default="")

    status: Mapped[str] = mapped_column(String(40), default="", index=True)  # Procore status label
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    hours_per_day: Mapped[float] = mapped_column(Float, default=8.0)
    percent_allocation: Mapped[float] = mapped_column(Float, default=100.0)
    workers: Mapped[int] = mapped_column(Integer, default=1)   # a request can need N bodies
    # Mon-Sun working-day pattern, '1'=works. Weekends off by default. Used when
    # shift_mode == 'week'.
    work_days: Mapped[str] = mapped_column(String(7), default="1111100")
    # --- shift rotations ------------------------------------------------- #
    # A 14-on/7-off rotation is a 21-day cycle, which a 7-day Mon-Sun pattern
    # simply cannot express. 'rotation' switches to a cycle anchored on a date:
    #   day is ON when ((day - rotation_anchor).days % (on + off)) < on
    # The anchor is what lets two crews cover one job — give crew B an anchor 14
    # days after crew A and they alternate instead of overlapping.
    shift_mode: Mapped[str] = mapped_column(String(10), default="week")  # week | rotation
    rotation_on: Mapped[int] = mapped_column(Integer, default=0)         # days on, e.g. 14
    rotation_off: Mapped[int] = mapped_column(Integer, default=0)        # days off, e.g. 7
    # First day of an ON block. Defaults to the assignment's start date.
    rotation_anchor: Mapped[date | None] = mapped_column(Date, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(30), default="procore_rp")  # procore_rp / excel / manual

    # --- round-trip / push tracking -------------------------------------- #
    push_state: Mapped[str] = mapped_column(String(12), default="synced", index=True)
    push_action: Mapped[str] = mapped_column(String(10), default="")   # create / update
    push_diff: Mapped[str] = mapped_column(Text, default="")           # JSON {field: [old, new]}
    push_error: Mapped[str] = mapped_column(Text, default="")
    edited_by: Mapped[str] = mapped_column(String(120), default="")
    edited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    project = relationship("Project")
    person = relationship("ResourcePerson", back_populates="assignments")

    @property
    def label(self) -> str:
        """Who this row is for — a name, or the requested trade/title."""
        if self.person_name:
            return self.person_name
        want = self.job_title or self.trade_group or "Unspecified"
        return f"(Request) {want}" + (f" ×{self.workers}" if self.workers > 1 else "")

    @property
    def job_label(self) -> str:
        num = self.project_number or self.procore_project_id or ""
        name = self.project_name or ""
        return f"{num} — {name}".strip(" —") or "(Unassigned job)"


class AssignmentPush(Base):
    """Audit trail: one attempt to write one assignment/request to Procore.

    Every push — including dry runs — lands here so there is a record of what
    left the building, what Procore said, and who authorised it.
    """
    __tablename__ = "assignment_pushes"
    id: Mapped[int] = mapped_column(primary_key=True)
    assignment_id: Mapped[int | None] = mapped_column(ForeignKey("assignments.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(10), default="update")   # create / update
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    endpoint: Mapped[str] = mapped_column(String(255), default="")
    payload: Mapped[str] = mapped_column(Text, default="")             # JSON sent (or that would be)
    status: Mapped[str] = mapped_column(String(12), default="ok")      # ok / error / skipped
    http_status: Mapped[int] = mapped_column(Integer, default=0)
    response: Mapped[str] = mapped_column(Text, default="")            # trimmed response / error text
    external_id: Mapped[str] = mapped_column(String(120), default="")  # id Procore returned on create
    pushed_by: Mapped[str] = mapped_column(String(120), default="")
    pushed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# --------------------------------------------------------------------------- #
# On-demand table creation
# --------------------------------------------------------------------------- #
_READY = False


def ensure_tables() -> None:
    """Create the Resource Planning tables if they are missing. Idempotent.

    Serialised against other processes, because ``create_all(checkfirst=True)`` is
    a check followed by a CREATE: two processes starting together can both decide
    a table is missing and both create it. On SQLite that leaves two entries of
    the same name in sqlite_master, which shifts every later rootpage and corrupts
    the file; on Postgres the concurrent CREATEs deadlock. Do not "simplify" this
    to a bare create_all.

    Works on either backend, and on a Flo Connect whose ``database.py`` has not
    been upgraded: if that module exports ``serialized_ddl`` we use it, otherwise
    we take the right lock ourselves off the engine's dialect. That keeps this
    drop-in additive — Postgres support here needs no edit to ``database.py``.

    Called once per process, lazily, from the router — not at import time, so
    importing this module never touches the database.
    """
    global _READY
    if _READY:
        return
    from . import database as DB
    tables = [ResourcePerson.__table__, Assignment.__table__, AssignmentPush.__table__]

    lock = getattr(DB, "serialized_ddl", None)
    if lock is not None:
        with lock() as conn:
            Base.metadata.create_all(conn, tables=tables, checkfirst=True)
        _READY = True
        return

    with DB.ENGINE.connect() as conn:
        if DB.ENGINE.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN EXCLUSIVE")
        else:
            from sqlalchemy import text
            # Transaction-scoped: released at COMMIT/ROLLBACK below, whichever wins.
            # Same key as database.serialized_ddl so the two can't create at once.
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 5411991})
        try:
            Base.metadata.create_all(conn, tables=tables, checkfirst=True)
            conn.exec_driver_sql("COMMIT")
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            raise
    _READY = True
