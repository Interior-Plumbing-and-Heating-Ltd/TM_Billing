"""SQLAlchemy data model for the IPH T&M Material Billing app.

Cost flow:
    Procore timecards / equipment / daily logs  ─┐
    Excel drop-ins (Spectrum, Kojo, BuildCentrix)─┤─► cost entries (L/M/E/S/O)
                                                   │
    phase code ──(PhaseSOVMap)──► SOV line ────────┘
    cost + markup / charge-out rate ──► billed ──► T&M ticket / billing package
    budget vs committed vs actual vs forecast ──► budget & projections

Rates live in a RateSet (e.g. "HVC Industrial 2026"), loaded from IPH's rate
builder workbooks. A Project bills under one RateSet; if none is assigned the
default RateSet is used.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base

COST_CATEGORIES = {
    "L": "Labour", "M": "Material", "E": "Equipment", "S": "Subcontract", "O": "Other",
}
# Labour rate types for T&M hours
RATE_TYPES = {"ST": "Regular", "OT": "Overtime", "DT": "Double-time", "BL": "Blended 12-hr"}


class RateSet(Base):
    """A named set of charge-out rates + markups (per client / division / year)."""
    __tablename__ = "rate_sets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    division: Mapped[str] = mapped_column(String(60), default="")     # Mechanical / Service / HVC …
    client: Mapped[str] = mapped_column(String(120), default="")
    basis: Mapped[str] = mapped_column(String(60), default="")        # Industrial / Commercial …
    labour_hours_per_day: Mapped[float] = mapped_column(Float, default=8.0)   # OT threshold
    equip_hours_per_day: Mapped[float] = mapped_column(Float, default=10.0)   # hr→day conversion
    pickup_day_rate: Mapped[float] = mapped_column(Float, default=0.0)
    # LOA & travel: "included" (baked into labour rate) or "separate" (billed as its own line)
    loa_travel_mode: Mapped[str] = mapped_column(String(12), default="included")
    loa_per_day: Mapped[float] = mapped_column(Float, default=0.0)      # per worker-day
    travel_per_day: Mapped[float] = mapped_column(Float, default=0.0)   # per worker-day
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    through_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    source_file: Mapped[str] = mapped_column(String(255), default="")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    labor_rates = relationship("LaborRate", back_populates="rate_set", cascade="all, delete-orphan")
    equipment_rates = relationship("EquipmentRate", back_populates="rate_set", cascade="all, delete-orphan")
    markup_rules = relationship("MarkupRule", back_populates="rate_set", cascade="all, delete-orphan")


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    gc: Mapped[str] = mapped_column(String(255), default="")
    client: Mapped[str] = mapped_column(String(255), default="")
    procore_project_id: Mapped[str] = mapped_column(String(50), default="")
    spectrum_job: Mapped[str] = mapped_column(String(50), default="")
    status: Mapped[str] = mapped_column(String(30), default="Active")
    contract_value: Mapped[float] = mapped_column(Float, default=0.0)
    rate_set_id: Mapped[int | None] = mapped_column(ForeignKey("rate_sets.id"), nullable=True)
    folder_path: Mapped[str] = mapped_column(String(500), default="")  # synced SharePoint project folder
    # Client-invoice defaults (month-end billing). Verify holdback/GST against the
    # contract + accounting; holdback per BC Builders Lien Act is typically 10%.
    bill_to: Mapped[str] = mapped_column(Text, default="")            # client billing name/address block
    holdback_pct: Mapped[float] = mapped_column(Float, default=10.0)
    gst_pct: Mapped[float] = mapped_column(Float, default=5.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    rate_set = relationship("RateSet")
    sov_items = relationship("SOVItem", back_populates="project", cascade="all, delete-orphan")
    phase_codes = relationship("PhaseCode", back_populates="project", cascade="all, delete-orphan")
    entries = relationship("CostEntry", back_populates="project", cascade="all, delete-orphan")
    daily_logs = relationship("DailyLog", back_populates="project", cascade="all, delete-orphan")
    tickets = relationship("TMTicket", back_populates="project", cascade="all, delete-orphan")
    invoices = relationship("ClientInvoice", back_populates="project", cascade="all, delete-orphan")


class SOVItem(Base):
    __tablename__ = "sov_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    sov_number: Mapped[str] = mapped_column(String(50))
    description: Mapped[str] = mapped_column(String(255))
    scheduled_value: Mapped[float] = mapped_column(Float, default=0.0)
    billed_to_date: Mapped[float] = mapped_column(Float, default=0.0)  # posted/approved progress
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    project = relationship("Project", back_populates="sov_items")
    maps = relationship("PhaseSOVMap", back_populates="sov_item", cascade="all, delete-orphan")


class PhaseCode(Base):
    __tablename__ = "phase_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    code: Mapped[str] = mapped_column(String(50))
    description: Mapped[str] = mapped_column(String(255), default="")
    cost_category: Mapped[str] = mapped_column(String(1), default="L")
    budget_hours: Mapped[float] = mapped_column(Float, default=0.0)
    budget_cost: Mapped[float] = mapped_column(Float, default=0.0)
    billable: Mapped[bool] = mapped_column(Boolean, default=True)  # False = tracked but never billed
    # 'TM' = billed on LMEs (cost+markup/rates); 'LS' = lump sum (off the LME, cost still tracked)
    billing_type: Mapped[str] = mapped_column(String(2), default="TM", index=True)

    __table_args__ = (UniqueConstraint("project_id", "code", name="uq_phase_project_code"),)

    project = relationship("Project", back_populates="phase_codes")
    maps = relationship("PhaseSOVMap", back_populates="phase_code", cascade="all, delete-orphan")


class PhaseSOVMap(Base):
    __tablename__ = "phase_sov_map"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    phase_code_id: Mapped[int] = mapped_column(ForeignKey("phase_codes.id"), index=True)
    sov_item_id: Mapped[int] = mapped_column(ForeignKey("sov_items.id"), index=True)
    # Optional category filter: "" = applies to all categories of this phase;
    # L/M/E/S/O = applies only to entries of that cost category (so one phase can
    # bill to different SOV lines by category, e.g. Sprinkler MA vs LA).
    cost_category: Mapped[str] = mapped_column(String(1), default="")
    allocation_pct: Mapped[float] = mapped_column(Float, default=100.0)

    phase_code = relationship("PhaseCode", back_populates="maps")
    sov_item = relationship("SOVItem", back_populates="maps")


class LaborRate(Base):
    """Labour charge-out by class within a RateSet. bill_rate = Regular (ST)."""
    __tablename__ = "labor_rates"
    id: Mapped[int] = mapped_column(primary_key=True)
    rate_set_id: Mapped[int] = mapped_column(ForeignKey("rate_sets.id"), index=True)
    class_name: Mapped[str] = mapped_column(String(100), index=True)
    cost_rate: Mapped[float] = mapped_column(Float, default=0.0)   # loaded ST cost / hr
    bill_rate: Mapped[float] = mapped_column(Float, default=0.0)   # Regular sell / hr
    ot_rate: Mapped[float] = mapped_column(Float, default=0.0)
    dt_rate: Mapped[float] = mapped_column(Float, default=0.0)
    blended_rate: Mapped[float] = mapped_column(Float, default=0.0)
    effective_date: Mapped[date] = mapped_column(Date, default=date.today)

    rate_set = relationship("RateSet", back_populates="labor_rates")


class EquipmentRate(Base):
    """Equipment charge-out by description within a RateSet. bill_rate = daily."""
    __tablename__ = "equipment_rates"
    id: Mapped[int] = mapped_column(primary_key=True)
    rate_set_id: Mapped[int] = mapped_column(ForeignKey("rate_sets.id"), index=True)
    class_name: Mapped[str] = mapped_column(String(150), index=True)
    category: Mapped[str] = mapped_column(String(60), default="")
    unit: Mapped[str] = mapped_column(String(20), default="day")
    cost_rate: Mapped[float] = mapped_column(Float, default=0.0)
    bill_rate: Mapped[float] = mapped_column(Float, default=0.0)    # daily charge-out
    daily_rate: Mapped[float] = mapped_column(Float, default=0.0)
    weekly_rate: Mapped[float] = mapped_column(Float, default=0.0)
    four_week_rate: Mapped[float] = mapped_column(Float, default=0.0)

    rate_set = relationship("RateSet", back_populates="equipment_rates")


class MarkupRule(Base):
    """Markup % applied to cost by category within a RateSet."""
    __tablename__ = "markup_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    rate_set_id: Mapped[int] = mapped_column(ForeignKey("rate_sets.id"), index=True)
    cost_category: Mapped[str] = mapped_column(String(1))
    markup_pct: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (UniqueConstraint("rate_set_id", "cost_category", name="uq_markup_set_cat"),)

    rate_set = relationship("RateSet", back_populates="markup_rules")


class ImportBatch(Base):
    __tablename__ = "import_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(50))
    kind: Mapped[str] = mapped_column(String(20))
    filename: Mapped[str] = mapped_column(String(255), default="")
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="ok")
    notes: Mapped[str] = mapped_column(Text, default="")
    imported_by: Mapped[str] = mapped_column(String(120), default="")
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CostEntry(Base):
    __tablename__ = "cost_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"), nullable=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tm_tickets.id"), nullable=True, index=True)

    category: Mapped[str] = mapped_column(String(1), index=True)
    rate_type: Mapped[str] = mapped_column(String(2), default="ST")  # ST/OT/DT/BL (labour)
    # 'estimated' = cost derived from a rate (e.g. Procore hours × loaded rate, pending payroll);
    # 'actual' = cost came from accounting/invoice (Spectrum, Kojo, PO). Drives job-cost accuracy.
    cost_basis: Mapped[str] = mapped_column(String(10), default="actual", index=True)
    source: Mapped[str] = mapped_column(String(50), default="")
    work_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)

    phase_code: Mapped[str] = mapped_column(String(50), default="", index=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    resource: Mapped[str] = mapped_column(String(150), default="")
    class_name: Mapped[str] = mapped_column(String(150), default="")

    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    unit: Mapped[str] = mapped_column(String(20), default="")
    cost_rate: Mapped[float] = mapped_column(Float, default=0.0)
    cost_amount: Mapped[float] = mapped_column(Float, default=0.0)

    vendor: Mapped[str] = mapped_column(String(150), default="")
    reference: Mapped[str] = mapped_column(String(120), default="")
    external_id: Mapped[str] = mapped_column(String(120), default="", index=True)
    billable: Mapped[bool] = mapped_column(Boolean, default=True)
    # estimated cost line whose actual has arrived (excluded from job cost, still bills its hours)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    project = relationship("Project", back_populates="entries")
    ticket = relationship("TMTicket", back_populates="entries")


class DailyLog(Base):
    __tablename__ = "daily_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    log_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="manpower")  # manpower/note/delay/delivery
    author: Mapped[str] = mapped_column(String(150), default="")
    manpower: Mapped[int] = mapped_column(Integer, default=0)
    weather: Mapped[str] = mapped_column(String(120), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(50), default="procore")
    external_id: Mapped[str] = mapped_column(String(120), default="", index=True)

    project = relationship("Project", back_populates="daily_logs")


class TMTicket(Base):
    __tablename__ = "tm_tickets"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    ticket_number: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="Draft")
    signed_by: Mapped[str] = mapped_column(String(150), default="")
    revision: Mapped[int] = mapped_column(Integer, default=0)      # bumped on correction
    revision_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    project = relationship("Project", back_populates="tickets")
    entries = relationship("CostEntry", back_populates="ticket")


class Attachment(Base):
    """Backup document (supplier invoice PDF, packing slip, photo) for a project /
    T&M ticket. Tag with a PO / invoice reference so it lines up with cost entries."""
    __tablename__ = "attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tm_tickets.id"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(30), default="invoice")  # invoice / slip / photo / other
    reference: Mapped[str] = mapped_column(String(120), default="")   # PO / invoice #
    vendor: Mapped[str] = mapped_column(String(150), default="")
    description: Mapped[str] = mapped_column(String(255), default="")
    filename: Mapped[str] = mapped_column(String(255))
    stored_path: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str] = mapped_column(String(100), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_by: Mapped[str] = mapped_column(String(120), default="")
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Projection(Base):
    __tablename__ = "projections"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    phase_code: Mapped[str] = mapped_column(String(50), index=True)
    as_of_date: Mapped[date] = mapped_column(Date, default=date.today)
    cost_to_date: Mapped[float] = mapped_column(Float, default=0.0)
    committed: Mapped[float] = mapped_column(Float, default=0.0)
    est_to_complete: Mapped[float] = mapped_column(Float, default=0.0)     # cost to complete ($)
    cost_at_completion: Mapped[float] = mapped_column(Float, default=0.0)  # forecast final cost ($)
    hours_to_complete: Mapped[float] = mapped_column(Float, default=0.0)   # labour
    hours_at_completion: Mapped[float] = mapped_column(Float, default=0.0)  # labour
    rate_per_hour: Mapped[float] = mapped_column(Float, default=0.0)       # manual $/hr override
    rate_basis: Mapped[str] = mapped_column(String(10), default="auto")    # auto/budget/actual/manual
    pct_complete: Mapped[float] = mapped_column(Float, default=0.0)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ClassAlias(Base):
    """Maps a source labour classification (as it arrives from Procore/imports,
    e.g. 'Supervisor Level 2' or 'J1') to a rate-set class name ('Foreman',
    'Journeyman') for rate matching. Global across projects; matched case-insensitively.
    Display keeps the original classification; only rate lookup uses the alias."""
    __tablename__ = "class_aliases"
    id: Mapped[int] = mapped_column(primary_key=True)
    from_name: Mapped[str] = mapped_column(String(150), index=True)
    to_class: Mapped[str] = mapped_column(String(150))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("from_name", name="uq_class_alias_from"),)


class ClientInvoice(Base):
    """A month-end invoice billed OUT to the client (accounts receivable) — an
    Application for Payment against the SOV, with builders-lien holdback and GST.
    A frozen snapshot: its lines/amounts are captured at generation and do not
    change when later costs post. DRAFT until reviewed; verify with accounting."""
    __tablename__ = "client_invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    number: Mapped[str] = mapped_column(String(60))                 # {project.number}-INV-001
    invoice_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="Draft", index=True)  # Draft/Issued/Paid/Void
    bill_to: Mapped[str] = mapped_column(Text, default="")          # snapshot of client billing block
    notes: Mapped[str] = mapped_column(Text, default="")
    ticket_filter: Mapped[str] = mapped_column(String(60), default="")  # ticket id filter, if any (info)
    # frozen money snapshot
    subtotal: Mapped[float] = mapped_column(Float, default=0.0)     # work this period (SOV + LOA/travel)
    holdback_pct: Mapped[float] = mapped_column(Float, default=0.0)
    holdback_amount: Mapped[float] = mapped_column(Float, default=0.0)
    gst_pct: Mapped[float] = mapped_column(Float, default=0.0)
    gst_amount: Mapped[float] = mapped_column(Float, default=0.0)
    total_due: Mapped[float] = mapped_column(Float, default=0.0)
    # whether generation advanced SOVItem.billed_to_date (so a void can reverse it)
    posted_to_sov: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("project_id", "number", name="uq_invoice_project_number"),)

    project = relationship("Project", back_populates="invoices")
    lines = relationship("ClientInvoiceLine", back_populates="invoice",
                         cascade="all, delete-orphan", order_by="ClientInvoiceLine.sort_order")


class ClientInvoiceLine(Base):
    """One line on a client invoice — a frozen snapshot. line_type: 'sov' (progress
    claim row), 'loa' (travel/LOA), or 'tm' (supporting T&M ticket, reference only)."""
    __tablename__ = "client_invoice_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("client_invoices.id"), index=True)
    line_type: Mapped[str] = mapped_column(String(4), default="sov")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    ref: Mapped[str] = mapped_column(String(80), default="")        # SOV # or ticket #
    description: Mapped[str] = mapped_column(String(300), default="")
    scheduled_value: Mapped[float] = mapped_column(Float, default=0.0)
    previously_billed: Mapped[float] = mapped_column(Float, default=0.0)
    this_period: Mapped[float] = mapped_column(Float, default=0.0)
    billed_to_date: Mapped[float] = mapped_column(Float, default=0.0)
    pct_complete: Mapped[float] = mapped_column(Float, default=0.0)
    sov_item_id: Mapped[int | None] = mapped_column(ForeignKey("sov_items.id"), nullable=True)  # for void reversal

    invoice = relationship("ClientInvoice", back_populates="lines")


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
