"""Client (accounts-receivable) month-end invoicing.

Builds an Application-for-Payment snapshot from the SOV roll-up: per-SOV progress
this period, plus a separate Travel/LOA line, builders-lien holdback and GST, and
a supporting T&M-ticket list for reference. All amounts are DRAFT pending PM /
accounting review — holdback and GST treatment must be verified against the
contract and current CRA rules (see notes below).
"""
from __future__ import annotations

import re

from . import billing as B
from .models import ClientInvoice, TMTicket


def next_invoice_number(db, project_id, prefix: str) -> str:
    """Next sequential client-invoice number for a project, e.g. 251052-INV-001.
    Mirrors the ticket numbering: only the {prefix}NNN sequence advances it."""
    existing = [(i.number or "").strip() for i in
                db.query(ClientInvoice.number).filter(ClientInvoice.project_id == project_id).all()]
    pat = re.compile(r"^" + re.escape(prefix) + r"0*(\d+)$", re.I)
    seq = [int(m.group(1)) for tn in existing for m in [pat.match(tn)] if m]
    nxt = (max(seq) + 1) if seq else 1
    taken = set(existing)
    while f"{prefix}{nxt:03d}" in taken:
        nxt += 1
    return f"{prefix}{nxt:03d}"


def clamp_pcts(holdback_pct: float, gst_pct: float) -> tuple[float, float]:
    """Percentages are non-negative; holdback is 0-100 (so net can't go negative).
    Central so the preview, the stored invoice and the PDF all agree."""
    return (min(100.0, max(0.0, holdback_pct or 0.0)), max(0.0, gst_pct or 0.0))


def compute_totals(subtotal: float, holdback_pct: float, gst_pct: float) -> dict:
    """Invoice math. GST is charged on the amount payable now (net of holdback);
    GST on the holdback portion is billed when the holdback is released. Confirm
    this treatment with accounting for the specific contract."""
    holdback_pct, gst_pct = clamp_pcts(holdback_pct, gst_pct)
    subtotal = round(subtotal or 0.0, 2)
    holdback = round(subtotal * holdback_pct / 100.0, 2)
    net = round(subtotal - holdback, 2)
    gst = round(net * gst_pct / 100.0, 2)
    return {"subtotal": subtotal, "holdback": holdback, "net": net, "gst": gst,
            "total_due": round(net + gst, 2), "holdback_pct": holdback_pct, "gst_pct": gst_pct}


def build_invoice_data(db, project_id, start=None, end=None, ticket_id=None) -> dict:
    """Snapshot for a client invoice over a period / ticket filter.

    Returns:
      sov        - progress-claim rows (scheduled / prev billed / this period / to-date / %)
      loa        - {amount, worker_days, per_day} travel/LOA billed this period
      subtotal   - amount billed this period that lands on the invoice = SOV this-period + LOA
      tm_backup  - supporting T&M tickets partitioning the period's LEM billing (reference)
      unmapped   - {billed, phases} billed this period NOT on any SOV line (a warning; NOT invoiced)
    """
    roll = B.rollup_to_sov(db, project_id, start, end, ticket_id)
    sov = roll["sov"]
    loa = roll.get("loa_travel") or {"amount": 0.0, "worker_days": 0, "per_day": 0.0}
    # only bill what lands on the SOV (+ separate LOA); unmapped costs are surfaced
    # as a warning, never silently invoiced.
    subtotal = round(sum(r["this_period"] for r in sov) + (loa.get("amount") or 0.0), 2)

    # supporting T&M tickets: partition the period's billable LEM billing by ticket
    ctx = B.rate_context(db, project_id)
    nb = B.excluded_billing_phases(db, project_id)
    by_ticket: dict = {}
    for e in B._entries_query(db, project_id, start, end, ticket_id).all():
        if e.phase_code in nb:
            continue
        by_ticket[e.ticket_id or 0] = by_ticket.get(e.ticket_id or 0, 0.0) + B.bill_entry(ctx, e)[1]
    tmap = {t.id: t for t in db.query(TMTicket).filter(TMTicket.project_id == project_id).all()}
    tm_backup = []
    for tid, amt in by_ticket.items():
        if round(amt, 2) == 0:
            continue
        t = tmap.get(tid)
        tm_backup.append({
            "ref": t.ticket_number if t else "Unassigned",
            "title": t.title if t else "(entries not on a ticket)",
            "period": (f"{t.period_start} → {t.period_end}" if t and t.period_start else ""),
            "status": t.status if t else "",
            "amount": round(amt, 2),
        })
    tm_backup.sort(key=lambda r: (r["ref"] == "Unassigned", r["ref"]))

    return {"sov": sov, "loa": loa, "subtotal": subtotal,
            "tm_backup": tm_backup, "unmapped": roll.get("unmapped")}
