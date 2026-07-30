"""Render a client LEM sign-off sheet to a PDF (server-side, one-click download).

Pure-Python (fpdf2) — no native dependencies. Mirrors the on-screen LEM:
letterhead, period/meta, Labour/Equipment/Material/Sub/Other tables with
subtotals, grand total, daily-log narrative, and an IPH/Client signature block.
"""
from __future__ import annotations

import io
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

IPH = (0, 33, 75)       # IPH Navy #00214B
GREY = (88, 89, 91)     # IPH Grey #58595B
ACCENT = (227, 25, 55)  # IPH Red  #E31937
LOGO = Path(__file__).resolve().parent / "static" / "iph_mechanical.png"


def _s(x) -> str:
    """Core PDF fonts are latin-1; replace anything outside it (em dash, etc.)."""
    return str(x if x is not None else "").replace("—", "-").replace("–", "-") \
        .replace("’", "'").replace("“", '"').replace("”", '"') \
        .encode("latin-1", "replace").decode("latin-1")


def _money(v) -> str:
    return f"${(v or 0):,.2f}"


def _num(v) -> str:
    return f"{(v or 0):,.1f}"


class _LEM(FPDF):
    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 7)
        self.set_text_color(*GREY)
        self.cell(0, 4, f"IPH T&M Accrual - DRAFT - page {self.page_no()}", align="C")


def build_lem_pdf(p, lem, t, logs, start, end, rate_types) -> bytes:
    pdf = _LEM(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(True, margin=16)
    pdf.set_margins(15, 12, 15)
    pdf.add_page()
    usable = pdf.w - 30

    # ---- letterhead (IPH Mechanical logo) ----
    logo_ok = False
    try:
        pdf.image(str(LOGO), x=15, y=12, w=74)   # 1923:501 aspect -> ~19mm tall
        pdf.set_y(12 + 20)
        logo_ok = True
    except Exception:
        logo_ok = False
    if not logo_ok:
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

    pdf.set_text_color(*IPH)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 6, "Labour, Equipment & Material - T&M Daily/Weekly Accrual",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.set_text_color(*ACCENT)
    pdf.set_font("Helvetica", "B", 9)
    label = "DRAFT - for client sign-off"
    if t and getattr(t, "revision", 0):
        label += f"   -   REVISION {t.revision}"
    pdf.cell(0, 5, label, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.ln(2)

    # ---- meta ----
    def kv(label, value, nl):
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*IPH)
        pdf.cell(24, 5, _s(label))
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(usable / 2 - 24, 5, _s(value),
                 new_x=(XPos.LMARGIN if nl else XPos.RIGHT), new_y=(YPos.NEXT if nl else YPos.TOP))

    # Project on its own full-width line (names are long)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(*IPH)
    pdf.cell(24, 5, "Project")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(usable - 24, 5, _s(f"{p.number} - {p.name}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    kv("Client/GC", p.client or p.gc or "-", False)
    kv("Rate set", (lem["rate_set"].name if lem.get("rate_set") else "-"), True)
    kv("Period", f"{start or '-'}  to  {end or '-'}", False)
    kv("Ticket", (f"{t.ticket_number} {t.title}" if t else "-"), True)
    if t and t.description:
        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(16, 5, "Scope")
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(usable - 16, 5, _s(t.description))
    pdf.ln(2)

    # ---- section tables ----
    def section(title, headers, widths, aligns, rows, subtotal):
        if not rows:
            return
        pdf.ln(1)
        pdf.set_text_color(*IPH)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 5, _s(title), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 8)
        scale = usable / sum(widths)
        cw = [w * scale for w in widths]
        with pdf.table(col_widths=cw, text_align=aligns, line_height=5,
                       first_row_as_headings=True, borders_layout="MINIMAL") as table:
            hr = table.row()
            for h in headers:
                hr.cell(_s(h))
            for r in rows:
                tr = table.row()
                for c in r:
                    tr.cell(_s(c))
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*IPH)
        pdf.cell(0, 5, f"{_s(title)} subtotal:  {_money(subtotal)}",
                 new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="R")
        pdf.set_text_color(0, 0, 0)

    sec = lem["sections"]
    tot = lem["totals"]

    section("Labour",
            ["Date", "Worker", "Classification", "Type", "Hours", "Rate/hr", "Amount"],
            [15, 30, 33, 14, 13, 20, 21],
            ("LEFT", "LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "RIGHT"),
            [[str(x["e"].work_date or "-"), x["e"].resource, x["e"].class_name or "-",
              rate_types.get(x["e"].rate_type, x["e"].rate_type), _num(x["e"].quantity),
              (_money(x["rate"]) if x.get("rate") else "-"),
              _money(x["billed"])] for x in sec["L"]], tot["L"])

    section("Equipment",
            ["Date", "Equipment", "Qty", "Unit", "Amount"],
            [18, 60, 16, 14, 22], ("LEFT", "LEFT", "RIGHT", "LEFT", "RIGHT"),
            [[str(x["e"].work_date or "-"), x["e"].resource or x["e"].class_name,
              _num(x["e"].quantity), x["e"].unit or "hr", _money(x["billed"])] for x in sec["E"]], tot["E"])

    section("Material",
            ["Date", "Description", "Qty", "Vendor / PO", "Amount"],
            [18, 52, 16, 36, 22], ("LEFT", "LEFT", "RIGHT", "LEFT", "RIGHT"),
            [[str(x["e"].work_date or "-"), x["e"].description or x["e"].resource,
              f"{_num(x['e'].quantity)} {x['e'].unit}".strip(),
              f"{x['e'].vendor} {x['e'].reference}".strip(), _money(x["billed"])] for x in sec["M"]], tot["M"])

    for code, label in (("S", "Subcontract"), ("O", "Other")):
        section(label,
                ["Date", "Description", "Vendor / Ref", "Amount"],
                [18, 60, 40, 22], ("LEFT", "LEFT", "LEFT", "RIGHT"),
                [[str(x["e"].work_date or "-"), x["e"].description or x["e"].resource,
                  f"{x['e'].vendor} {x['e'].reference}".strip(), _money(x["billed"])] for x in sec[code]], tot[code])

    # ---- travel & LOA (separate-mode rate sets) ----
    lt = lem.get("loa_travel") or {}
    if lt.get("amount"):
        section("Travel & LOA",
                ["Item", "Worker-days", "Rate/day", "Amount"],
                [60, 22, 22, 22], ("LEFT", "RIGHT", "RIGHT", "RIGHT"),
                [["Living-out allowance & travel", str(lt["worker_days"]),
                  _money(lt["per_day"]), _money(lt["amount"])]], lt["amount"])

    # ---- grand total ----
    pdf.ln(3)
    pdf.set_draw_color(*IPH)
    pdf.set_line_width(0.5)
    y = pdf.get_y()
    pdf.line(15, y, pdf.w - 15, y)
    pdf.ln(1.5)
    pdf.set_text_color(*IPH)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 7, f"Total this accrual (excl. GST):   {_money(lem['grand'])}",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="R")
    pdf.set_text_color(0, 0, 0)

    # ---- daily logs ----
    if logs:
        pdf.ln(2)
        pdf.set_text_color(*IPH)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 5, "Work performed (daily logs)", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 8)
        _LBL = {"manpower": "Crew", "note": "Note", "delay": "Delay", "delivery": "Delivery"}
        for l in logs:
            label = _LBL.get(getattr(l, "kind", "") or "", (getattr(l, "kind", "") or "Log").capitalize())
            crew = f" - {l.manpower} crew" if (getattr(l, "kind", "") == "manpower" and l.manpower) else ""
            body = f" - {l.notes}" if l.notes else ""
            who = f"  ({l.author})" if l.author else ""
            pdf.multi_cell(usable, 4.2, _s(f"{l.log_date or '-'} - {label}{crew}{body}{who}"))
            pdf.ln(0.5)

    # ---- signature block ----
    pdf.ln(12)
    gap = 12
    colw = (usable - gap) / 2
    y = pdf.get_y()
    pdf.set_draw_color(60, 60, 60)
    pdf.set_line_width(0.3)
    pdf.line(15, y, 15 + colw, y)
    pdf.line(15 + colw + gap, y, 15 + colw + gap + colw, y)
    pdf.set_xy(15, y + 1)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*GREY)
    pdf.cell(colw, 4, "IPH Representative - Name / Signature / Date")
    pdf.set_xy(15 + colw + gap, y + 1)
    pdf.cell(colw, 4, "Client Representative - Name / Signature / Date")
    pdf.ln(8)
    pdf.set_font("Helvetica", "", 7)
    pdf.multi_cell(usable, 3.6, _s(
        "Client sign-off acknowledges the labour, equipment and material recorded above for this period. "
        "Rates per the applicable T&M rate schedule. Amounts in CAD, exclude GST. Draft - subject to final review."))

    return bytes(pdf.output())


def _image_to_pdf(path: str, label: str = "") -> bytes:
    """Wrap an image (invoice scan / photo) as a single Letter PDF page."""
    pdf = FPDF(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    if label:
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*GREY)
        pdf.cell(0, 6, _s(label), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    try:
        pdf.image(path, x=12, y=pdf.get_y() + 2, w=pdf.w - 24)
    except Exception:
        pass
    return bytes(pdf.output())


def merge_package(lem_bytes: bytes, attachments: list[dict]) -> bytes:
    """Combine the LEM PDF with backup docs into one PDF.

    attachments: [{path, filename, label}]. PDFs are appended as-is; images are
    wrapped one-per-page. Unreadable files are skipped.
    """
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(lem_bytes)))
    for a in attachments:
        path = a.get("path", "")
        ext = Path(path).suffix.lower()
        try:
            if ext == ".pdf":
                writer.append(PdfReader(path))
            elif ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp"):
                writer.append(PdfReader(io.BytesIO(_image_to_pdf(path, a.get("label", "")))))
        except Exception:
            continue
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
