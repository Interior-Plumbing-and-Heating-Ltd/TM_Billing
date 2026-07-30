"""Render a client month-end invoice (Application for Payment) to a branded PDF.

Pure-Python (fpdf2). IPH Mechanical letterhead, SOV progress claim, Travel/LOA
line, holdback + GST totals, and a supporting T&M-ticket reference list. Built
from the frozen ClientInvoice snapshot so it never shifts with later costs.
Marked DRAFT — a human reviews and sends; amounts pending accounting review.
"""
from __future__ import annotations

from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

IPH = (0, 33, 75)       # IPH Navy #00214B
GREY = (88, 89, 91)     # IPH Grey #58595B
ACCENT = (227, 25, 55)  # IPH Red  #E31937
LOGO = Path(__file__).resolve().parent / "static" / "iph_mechanical.png"


def _s(x) -> str:
    return str(x if x is not None else "").replace("—", "-").replace("–", "-") \
        .replace("’", "'").replace("“", '"').replace("”", '"') \
        .encode("latin-1", "replace").decode("latin-1")


def _money(v) -> str:
    v = v or 0
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


class _INV(FPDF):
    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 7)
        self.set_text_color(*GREY)
        self.cell(0, 4, f"IPH client invoice - DRAFT - page {self.page_no()}", align="C")


def build_invoice_pdf(p, inv) -> bytes:
    lines = list(inv.lines)
    sov = [l for l in lines if l.line_type == "sov"]
    loa = [l for l in lines if l.line_type == "loa"]
    tm = [l for l in lines if l.line_type == "tm"]

    pdf = _INV(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(15, 12, 15)
    pdf.add_page()
    usable = pdf.w - 30

    # ---- letterhead ----
    try:
        pdf.image(str(LOGO), x=15, y=12, w=74)
        pdf.set_y(12 + 20)
    except Exception:
        pdf.set_text_color(*IPH)
        pdf.set_font("Helvetica", "B", 15)
        pdf.cell(0, 7, "Interior Plumbing & Heating Ltd.", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_text_color(*GREY)
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(0, 4, "782 Laval Crescent, Kamloops BC V2C 5P3   |   T 250-372-3441   |   www.iphltd.com",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(1.5)
    pdf.set_draw_color(*IPH)
    pdf.set_line_width(0.6)
    y = pdf.get_y()
    pdf.line(15, y, pdf.w - 15, y)
    pdf.ln(3)

    # ---- title ----
    pdf.set_text_color(*IPH)
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 7, "INVOICE - Application for Payment", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.set_text_color(*ACCENT)
    pdf.set_font("Helvetica", "B", 9)
    status = (inv.status or "Draft")
    label = "DRAFT - for internal review before sending" if status == "Draft" else f"{status.upper()}"
    pdf.cell(0, 5, label, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.ln(2)

    # ---- meta (two columns) ----
    def kv(label, value, w1, w2, nl):
        pdf.set_font("Helvetica", "B", 9); pdf.set_text_color(*IPH)
        pdf.cell(w1, 5, _s(label))
        pdf.set_text_color(0, 0, 0); pdf.set_font("Helvetica", "", 9)
        pdf.cell(w2, 5, _s(value),
                 new_x=(XPos.LMARGIN if nl else XPos.RIGHT), new_y=(YPos.NEXT if nl else YPos.TOP))

    period = f"{inv.period_start or '-'}  to  {inv.period_end or '-'}"
    kv("Invoice #", inv.number, 24, usable / 2 - 24, False)
    kv("Date", str(inv.invoice_date or "-"), 20, usable / 2 - 20, True)
    kv("Project", f"{p.number} - {p.name}", 24, usable / 2 - 24, False)
    kv("Period", period, 20, usable / 2 - 20, True)

    # bill-to block
    pdf.ln(1)
    pdf.set_font("Helvetica", "B", 9); pdf.set_text_color(*IPH)
    pdf.cell(24, 5, "Bill to")
    pdf.set_text_color(0, 0, 0); pdf.set_font("Helvetica", "", 9)
    billto = (inv.bill_to or p.client or p.gc or "-")
    pdf.multi_cell(usable - 24, 5, _s(billto))
    pdf.ln(2)

    # ---- SOV progress table ----
    pdf.set_text_color(*IPH); pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 5, "Schedule of Values - progress this period", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_text_color(0, 0, 0); pdf.set_font("Helvetica", "", 8)
    widths = [14, 52, 26, 26, 26, 26, 16]
    scale = usable / sum(widths)
    cw = [w * scale for w in widths]
    aligns = ("LEFT", "LEFT", "RIGHT", "RIGHT", "RIGHT", "RIGHT", "RIGHT")
    with pdf.table(col_widths=cw, text_align=aligns, line_height=4.6,
                   first_row_as_headings=True, borders_layout="MINIMAL") as table:
        hr = table.row()
        for h in ["SOV", "Description", "Scheduled", "Prev. billed", "This period", "To date", "%"]:
            hr.cell(_s(h))
        for l in sov:
            r = table.row()
            r.cell(_s(l.ref)); r.cell(_s(l.description))
            r.cell(_money(l.scheduled_value)); r.cell(_money(l.previously_billed))
            r.cell(_money(l.this_period)); r.cell(_money(l.billed_to_date))
            r.cell(f"{l.pct_complete:.0f}%")
        for l in loa:  # travel / LOA as its own progress-less row
            r = table.row()
            r.cell(""); r.cell(_s(l.description))
            r.cell("-"); r.cell("-"); r.cell(_money(l.this_period)); r.cell("-"); r.cell("-")

    # ---- totals ----
    pdf.ln(2)
    pdf.set_draw_color(*IPH); pdf.set_line_width(0.4)
    y = pdf.get_y(); pdf.line(pdf.w - 15 - 90, y, pdf.w - 15, y); pdf.ln(1)

    def total_row(label, value, bold=False, accent=False):
        pdf.set_font("Helvetica", "B" if bold else "", 10 if bold else 9)
        pdf.set_text_color(*(ACCENT if accent else IPH if bold else GREY))
        pdf.cell(usable - 40, 5.5, _s(label), align="R")
        pdf.set_text_color(0, 0, 0)
        pdf.cell(40, 5.5, _money(value), new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="R")

    total_row("Work completed this period", inv.subtotal)
    total_row(f"Less holdback ({inv.holdback_pct:g}%)", -inv.holdback_amount)
    total_row("Subtotal", round(inv.subtotal - inv.holdback_amount, 2), bold=True)
    total_row(f"GST ({inv.gst_pct:g}%)", inv.gst_amount)
    pdf.ln(0.5)
    total_row("TOTAL DUE (CAD)", inv.total_due, bold=True, accent=True)

    # ---- supporting T&M tickets ----
    if tm:
        pdf.ln(3)
        pdf.set_text_color(*IPH); pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 5, "Supporting T&M tickets (reference)", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0); pdf.set_font("Helvetica", "", 8)
        w2 = [26, 90, 30]
        sc = usable / sum(w2)
        with pdf.table(col_widths=[w * sc for w in w2], text_align=("LEFT", "LEFT", "RIGHT"),
                       line_height=4.6, first_row_as_headings=True, borders_layout="MINIMAL") as table:
            hr = table.row()
            for h in ["Ticket", "Description", "Amount"]:
                hr.cell(_s(h))
            for l in tm:
                r = table.row()
                r.cell(_s(l.ref)); r.cell(_s(l.description)); r.cell(_money(l.this_period))

    # ---- notes ----
    if inv.notes:
        pdf.ln(2)
        pdf.set_text_color(*IPH); pdf.set_font("Helvetica", "B", 9)
        pdf.cell(0, 5, "Notes", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0); pdf.set_font("Helvetica", "", 8)
        pdf.multi_cell(usable, 4.2, _s(inv.notes))

    # ---- terms ----
    pdf.ln(3)
    pdf.set_font("Helvetica", "", 7); pdf.set_text_color(*GREY)
    pdf.multi_cell(usable, 3.6, _s(
        "Amounts in CAD. Holdback retained per the contract / BC Builders Lien Act; GST on the "
        "holdback portion is invoiced on release. Payment terms per the contract. "
        "DRAFT - subject to IPH management and accounting review before issue."))
    return bytes(pdf.output())
