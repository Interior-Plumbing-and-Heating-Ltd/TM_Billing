"""The manpower workbook: assignments out to Excel, edits back in.

One file, seven sheets, built to IPH brand standards (Mechanical identity — this
is project work):

    Summary            headline numbers, peak week, unfilled requests, how to use
    Assignments        every assignment + request, one row each, filterable
    By Person          person x week hours, double-bookings flagged
    By Project         job x week hours
    Manpower Loading   bodies per job per week, plus a per-trade block
    Requests           unfilled requests — the find-a-body list
    Push-Back          the editable sheet that goes back to Procore
    Lists              (hidden) dropdown sources for Push-Back

Sorting "by person" and "by project" is live in Excel: every data sheet carries
an autofilter, and Assignments is a flat table so a PM can also drop their own
PivotTable on it.

The Push-Back sheet is deliberately the only editable one. Its headers match
:data:`app.rp_io.SHEET_COLUMNS`, so the file that comes back in is the file that
went out. It deliberately carries no shift/rotation column, so a round-trip
cannot lose or scramble a rotation.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .models import Project
from .rp_models import Assignment, ResourcePerson

# ---- IPH brand palette (see the iph-brand-standards skill) ----------------- #
IPH_NAVY = "FF00214B"
IPH_RED = "FFE31937"
IPH_GREY = "FF58595B"
IPH_BAND = "FFF2F2F2"
IPH_BORDER = "FFBFBFBF"
WHITE = "FFFFFFFF"

LOGO = Path(__file__).resolve().parent / "static" / "iph_mechanical.png"  # 1923x501

_thin = Side(style="thin", color=IPH_BORDER)
BORDER = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)
H_FONT = Font(name="Calibri", size=11, bold=True, color=WHITE)
H_FILL = PatternFill("solid", fgColor=IPH_NAVY)
H_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
TITLE_FONT = Font(name="Calibri", size=16, bold=True, color=IPH_NAVY)
SUB_FONT = Font(name="Calibri", size=10, color=IPH_GREY)
BODY_FONT = Font(name="Calibri", size=10, color="FF000000")
BOLD_NAVY = Font(name="Calibri", size=10, bold=True, color=IPH_NAVY)
RED_BOLD = Font(name="Calibri", size=10, bold=True, color=IPH_RED)
BAND_FILL = PatternFill("solid", fgColor=IPH_BAND)
TOTAL_FILL = PatternFill("solid", fgColor=IPH_RED)
TOTAL_FONT = Font(name="Calibri", size=10, bold=True, color=WHITE)

DATE_FMT = "yyyy-mm-dd"
NUM_FMT = "#,##0.0"
INT_FMT = "#,##0"


# --------------------------------------------------------------------------- #
# Sheet scaffolding
# --------------------------------------------------------------------------- #
def _title_zone(ws, title: str, subtitle: str, with_logo: bool = False) -> int:
    """Write the branded title zone. Returns the header row number."""
    if with_logo:
        # Pillow is what openpyxl uses to embed an image. It's in requirements,
        # but a workbook without a logo still beats no workbook — degrade quietly.
        if LOGO.exists():
            try:
                img = XLImage(str(LOGO))
                img.width, img.height = 300, 78      # preserves 1923:501
                ws.add_image(img, "A1")
            except Exception:
                pass
        for r in range(1, 5):
            ws.row_dimensions[r].height = 28
        ws["D2"] = title
        ws["D2"].font = TITLE_FONT
        ws["D3"] = subtitle
        ws["D3"].font = SUB_FONT
        return 6
    ws["A1"] = title
    ws["A1"].font = TITLE_FONT
    ws.row_dimensions[1].height = 22
    ws["A2"] = subtitle
    ws["A2"].font = SUB_FONT
    return 4


def _headers(ws, row: int, headers: list[str], widths: list[int] | None = None) -> None:
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=row, column=i, value=h)
        c.font, c.fill, c.alignment, c.border = H_FONT, H_FILL, H_ALIGN, BORDER
    ws.row_dimensions[row].height = 30
    for i, w in enumerate(widths or [], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = f"A{row + 1}"
    ws.auto_filter.ref = f"A{row}:{get_column_letter(len(headers))}{row}"


def _write_row(ws, row: int, values: list, band: bool, fmts: dict[int, str] | None = None,
               fonts: dict[int, Font] | None = None) -> None:
    for i, v in enumerate(values, start=1):
        c = ws.cell(row=row, column=i, value=v)
        c.font = (fonts or {}).get(i, BODY_FONT)
        c.border = BORDER
        if band:
            c.fill = BAND_FILL
        fmt = (fmts or {}).get(i)
        if fmt:
            c.number_format = fmt
        elif isinstance(v, date):
            c.number_format = DATE_FMT


def _total_row(ws, row: int, values: list, fmts: dict[int, str] | None = None) -> None:
    for i, v in enumerate(values, start=1):
        c = ws.cell(row=row, column=i, value=v)
        c.font, c.fill, c.border = TOTAL_FONT, TOTAL_FILL, BORDER
        fmt = (fmts or {}).get(i)
        if fmt:
            c.number_format = fmt


def _finish(ws, header_row: int, ncols: int, landscape: bool = True) -> None:
    """Autofilter over the real data extent, print setup, navy tab."""
    last = ws.max_row
    if last > header_row:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(ncols)}{last}"
    ws.sheet_properties.tabColor = IPH_NAVY.replace("FF", "", 1)
    if landscape:
        ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.oddFooter.right.text = "Page &P of &N"
    ws.oddFooter.left.text = "IPH Mechanical — manpower planning (DRAFT)"


def _week_bars(ws, first_row: int, last_row: int, first_col: int, last_col: int) -> None:
    """Navy data bars across the weekly columns so the load reads at a glance."""
    if last_row < first_row or last_col < first_col:
        return
    rng = (f"{get_column_letter(first_col)}{first_row}:"
           f"{get_column_letter(last_col)}{last_row}")
    ws.conditional_formatting.add(rng, DataBarRule(
        start_type="num", start_value=0, end_type="max",
        color=IPH_NAVY.replace("FF", "", 1), showValue=True))


def _wk(w: date) -> str:
    return w.strftime("%b %d")


def _span_weeks(a: Assignment) -> float:
    if not a.start_date:
        return 0.0
    end = a.end_date or a.start_date
    return round(((end - a.start_date).days + 1) / 7.0, 1)


# --------------------------------------------------------------------------- #
# Sheets
# --------------------------------------------------------------------------- #
def _sheet_summary(wb: Workbook, data: dict, scope: str) -> None:
    s = data["summary"]
    start, end = data["window"]
    ws = wb.active
    ws.title = "Summary"
    hr = _title_zone(ws, "Manpower Loading & Assignments",
                     f"Procore Resource Planning  ·  {start:%Y-%m-%d} to {end:%Y-%m-%d}  ·  "
                     f"generated {datetime.now():%Y-%m-%d %H:%M}", with_logo=True)
    ws.column_dimensions["A"].width = 4
    ws.column_dimensions["B"].width = 34
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 60

    ws.cell(row=hr, column=2, value="DRAFT — planning figures for review").font = RED_BOLD
    ws.cell(row=hr, column=4, value=scope).font = SUB_FONT

    facts = [
        ("Assignments (people booked)", s["assignments"], "Named people booked to a job in this window"),
        ("Requests", s["requests"], "Manpower asked for, filled or not"),
        ("Unfilled requests", s["unfilled"], "Requests with nobody assigned yet"),
        ("Bodies still needed", s["unfilled_workers"], "Total workers across unfilled requests"),
        ("People assigned", s["people"], "Distinct people with at least one booking"),
        ("Jobs with manpower", s["projects"], "Distinct jobs drawing crew in this window"),
        ("Total planned hours", round(s["total_hours"], 1), "Sum of booked hours in the window"),
        ("Peak week", _wk(s["peak_week"]) if s["peak_week"] else "—",
         f"{s['peak_hours']:,.0f} hrs — the week to watch"),
        ("Double-booked people", len(s["over_allocated"]),
         ", ".join(s["over_allocated"][:8]) or "None — nobody is over a full week"),
        ("Edits waiting to push", s["pending_push"],
         "Rows edited locally and not yet sent to Procore"),
    ]
    r = hr + 2
    ws.cell(row=r - 1, column=2, value="Where the crew stands").font = BOLD_NAVY
    for i, (label, value, note) in enumerate(facts):
        band = i % 2 == 1
        for col, v, font in ((2, label, BOLD_NAVY), (3, value, BODY_FONT), (4, note, SUB_FONT)):
            c = ws.cell(row=r, column=col, value=v)
            c.font, c.border = font, BORDER
            if band:
                c.fill = BAND_FILL
            if col == 3:
                c.alignment = Alignment(horizontal="right")
                if isinstance(v, float):
                    c.number_format = NUM_FMT
        # a real over-allocation or unfilled gap is the thing to act on — flag it red
        if label in ("Unfilled requests", "Double-booked people", "Bodies still needed") and value:
            ws.cell(row=r, column=3).font = RED_BOLD
        r += 1

    r += 1
    ws.cell(row=r, column=2, value="How to use this workbook").font = BOLD_NAVY
    r += 1
    for line in (
        "Sort or filter any sheet with the header arrows — by person, by job, by trade, by status.",
        "By Person shows what each body is committed to, week by week; red means double-booked.",
        "By Project and Manpower Loading show what each job needs, in hours and in bodies.",
        "Requests is the find-a-body list — unfilled manpower, soonest first.",
        "To change the plan: edit the Push-Back sheet only, save, and upload it on the "
        "Resource Planning page. You get a preview of every change before anything is sent.",
        "Pushing writes to Procore Resource Planning — the company record. Review first.",
    ):
        c = ws.cell(row=r, column=2, value="•  " + line)
        c.font = BODY_FONT
        c.alignment = Alignment(wrap_text=False)
        r += 1

    ws.sheet_properties.tabColor = IPH_RED.replace("FF", "", 1)  # summary tab = red accent
    ws.page_setup.orientation = "portrait"


def _sheet_assignments(wb: Workbook, data: dict) -> None:
    ws = wb.create_sheet("Assignments")
    start, end = data["window"]
    hr = _title_zone(ws, "Assignments & Requests",
                     f"One row per booking · {start:%Y-%m-%d} to {end:%Y-%m-%d} · "
                     "filter or pivot this sheet freely")
    headers = ["Row ID", "Procore ID", "Type", "Job #", "Job", "Person", "Job Title",
               "Group", "Status", "Start", "End", "Hrs/Day", "% Alloc", "Workers",
               "Hrs in window", "Weeks", "Filled?", "Sync", "Shift", "Notes"]
    widths = [8, 14, 11, 10, 30, 22, 20, 16, 14, 11, 11, 9, 9, 9, 13, 8, 9, 12, 16, 40]
    _headers(ws, hr, headers, widths)

    weeks, window = data["weeks"], data["window"]
    from . import resource_plan as MP
    r = hr + 1
    for i, a in enumerate(data["rows"]):
        hrs = round(sum(MP.hours_in_week(a, w, window) for w in weeks), 1)
        _write_row(ws, r, [
            a.id, a.external_id or "", a.kind.title(), a.project_number or "",
            a.project_name or "", a.person_name or "", a.job_title or "",
            a.trade_group or "", a.status or "", a.start_date, a.end_date,
            a.hours_per_day, a.percent_allocation, a.workers, hrs, _span_weeks(a),
            "Yes" if a.person_name else "No", a.push_state, MP.cycle_label(a), a.notes or "",
        ], band=i % 2 == 1, fmts={12: NUM_FMT, 13: NUM_FMT, 14: INT_FMT, 15: NUM_FMT, 16: NUM_FMT})
        if not a.person_name:
            ws.cell(row=r, column=17).font = RED_BOLD
        if a.push_state == "pending":
            ws.cell(row=r, column=18).font = RED_BOLD
        r += 1
    _finish(ws, hr, len(headers))


def _grid_sheet(wb: Workbook, name: str, title: str, subtitle: str, grid: list[dict],
                weeks: list[date], tots: dict, first_cols: list[tuple[str, int]],
                row_values, flag_over: bool = False, fmt: str = NUM_FMT,
                total_label: str = "TOTAL") -> None:
    """A generic 'rows x weeks' loading grid sheet."""
    ws = wb.create_sheet(name)
    hr = _title_zone(ws, title, subtitle)
    headers = [h for h, _ in first_cols] + [_wk(w) for w in weeks] + ["Total"]
    widths = [w for _, w in first_cols] + [10] * len(weeks) + [11]
    _headers(ws, hr, headers, widths)

    n_first = len(first_cols)
    r = hr + 1
    for i, g in enumerate(grid):
        vals = row_values(g) + [round(g["weeks"].get(w, 0.0), 1) for w in weeks] + [round(g["total"], 1)]
        fmts = {c: fmt for c in range(n_first + 1, n_first + len(weeks) + 2)}
        _write_row(ws, r, vals, band=i % 2 == 1, fmts=fmts)
        if flag_over and g.get("over"):
            for j, w in enumerate(weeks):
                if g["weeks"].get(w, 0.0) > g.get("capacity", 40.0) + 0.01:
                    ws.cell(row=r, column=n_first + 1 + j).font = RED_BOLD
        r += 1

    if grid:
        vals = [total_label] + [""] * (n_first - 1) + \
               [round(tots["weeks"].get(w, 0.0), 1) for w in weeks] + [round(tots["total"], 1)]
        _total_row(ws, r, vals, fmts={c: fmt for c in range(n_first + 1, n_first + len(weeks) + 2)})
        _week_bars(ws, hr + 1, r - 1, n_first + 1, n_first + len(weeks))
    _finish(ws, hr, len(headers))


def _sheet_by_person(wb: Workbook, data: dict) -> None:
    _grid_sheet(
        wb, "By Person", "Load by Person",
        "Hours committed per person per week — red = booked past a full week (double-booked)",
        data["by_person"], data["weeks"], data["person_totals"],
        [("Person", 24), ("Trade / Group", 18), ("Jobs", 40), ("Bookings", 10), ("Capacity/wk", 12)],
        lambda g: [g["label"], ", ".join(g["trades"]), ", ".join(g["jobs"]),
                   g["rows"], round(g.get("capacity", 40.0), 1)],
        flag_over=True)


def _sheet_by_project(wb: Workbook, data: dict) -> None:
    _grid_sheet(
        wb, "By Project", "Load by Job",
        "Hours of crew each job draws per week",
        data["by_project"], data["weeks"], data["project_totals"],
        [("Job", 38), ("Trades", 22), ("People", 40), ("Bookings", 10)],
        lambda g: [g["label"], ", ".join(g["trades"]), ", ".join(g["people"]), g["rows"]])


def _sheet_loading(wb: Workbook, data: dict) -> None:
    """Bodies (not hours) per job per week, then the same by trade — the shape a
    manpower loading curve is usually read in."""
    ws = wb.create_sheet("Manpower Loading")
    weeks = data["weeks"]
    hr = _title_zone(ws, "Manpower Loading — bodies per week",
                     "Headcount each job needs per week, then the same by trade. "
                     "Requests count as bodies not yet found.")
    headers = ["Job", "Trades"] + [_wk(w) for w in weeks] + ["Peak"]
    widths = [38, 22] + [10] * len(weeks) + [10]
    _headers(ws, hr, headers, widths)

    r = hr + 1
    for i, g in enumerate(data["by_project"]):
        heads = [g["heads"].get(w, 0) for w in weeks]
        _write_row(ws, r, [g["label"], ", ".join(g["trades"])] + heads + [max(heads or [0])],
                   band=i % 2 == 1, fmts={c: INT_FMT for c in range(3, 3 + len(weeks) + 1)})
        r += 1
    if data["by_project"]:
        per_week = [sum(g["heads"].get(w, 0) for g in data["by_project"]) for w in weeks]
        _total_row(ws, r, ["TOTAL BODIES", ""] + per_week + [max(per_week or [0])],
                   fmts={c: INT_FMT for c in range(3, 3 + len(weeks) + 1)})
        _week_bars(ws, hr + 1, r - 1, 3, 2 + len(weeks))
        r += 2

    ws.cell(row=r, column=1, value="By trade / group").font = BOLD_NAVY
    r += 1
    trade_hr = r
    _headers(ws, r, ["Trade / Group", "Jobs"] + [_wk(w) for w in weeks] + ["Peak"], None)
    ws.freeze_panes = f"A{hr + 1}"          # keep the top grid pinned, not this block
    r += 1
    for i, g in enumerate(data["by_trade"]):
        heads = [g["heads"].get(w, 0) for w in weeks]
        _write_row(ws, r, [g["label"], len(g["jobs"])] + heads + [max(heads or [0])],
                   band=i % 2 == 1, fmts={c: INT_FMT for c in range(3, 3 + len(weeks) + 1)})
        r += 1
    if data["by_trade"]:
        _week_bars(ws, trade_hr + 1, r - 1, 3, 2 + len(weeks))
    _finish(ws, hr, len(headers))
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(headers))}{trade_hr - 2}"


def _sheet_requests(wb: Workbook, data: dict) -> None:
    from . import resource_plan as MP
    ws = wb.create_sheet("Requests")
    hr = _title_zone(ws, "Unfilled Requests",
                     "Manpower asked for with nobody assigned yet — soonest start first")
    headers = ["Row ID", "Job #", "Job", "Job Title / Trade", "Workers", "Status",
               "Start", "End", "Weeks", "Hrs/Day", "Shift", "Notes"]
    _headers(ws, hr, headers, [8, 10, 32, 24, 9, 14, 11, 11, 8, 9, 16, 44])
    rows = [a for a in data["rows"] if a.kind == "request" and not a.person_name]
    rows.sort(key=lambda a: (a.start_date or date.max))
    r = hr + 1
    for i, a in enumerate(rows):
        _write_row(ws, r, [a.id, a.project_number or "", a.project_name or "",
                           a.job_title or a.trade_group or "Unspecified", a.workers,
                           a.status or "", a.start_date, a.end_date, _span_weeks(a),
                           a.hours_per_day, MP.cycle_label(a), a.notes or ""],
                   band=i % 2 == 1, fmts={5: INT_FMT, 9: NUM_FMT, 10: NUM_FMT})
        # a request starting inside two weeks with nobody on it is the urgent kind
        if a.start_date and (a.start_date - date.today()).days <= 14:
            ws.cell(row=r, column=7).font = RED_BOLD
        r += 1
    if not rows:
        ws.cell(row=hr + 1, column=1, value="No unfilled requests in this window.").font = BODY_FONT
    _finish(ws, hr, len(headers))


def _sheet_lists(wb: Workbook, people: list[ResourcePerson], projects: list[Project],
                 statuses: list[str]) -> None:
    """Dropdown sources for Push-Back. Hidden — it's plumbing, not content."""
    ws = wb.create_sheet("Lists")
    ws["A1"], ws["B1"], ws["C1"], ws["D1"] = "People", "Jobs", "Statuses", "Types"
    for c in ("A1", "B1", "C1", "D1"):
        ws[c].font = BOLD_NAVY
    for i, p in enumerate(people, start=2):
        ws.cell(row=i, column=1, value=p.name)
    for i, p in enumerate(projects, start=2):
        ws.cell(row=i, column=2, value=p.number)
    for i, s in enumerate(statuses, start=2):
        ws.cell(row=i, column=3, value=s)
    ws["D2"], ws["D3"] = "assignment", "request"
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 20
    ws.sheet_state = "hidden"


def _sheet_pushback(wb: Workbook, data: dict, people: list[ResourcePerson],
                    projects: list[Project], statuses: list[str], blank_rows: int = 40) -> None:
    """The one editable sheet. Its headers are the round-trip contract."""
    ws = wb.create_sheet("Push-Back")
    hr = _title_zone(ws, "Push-Back — edit here, then upload",
                     "Change the white columns only. Leave Row ID alone — it's how each row is "
                     "matched. Type 'skip' in Action to leave a row out. To add a new manpower "
                     "need, use a blank row at the bottom and give it at least a Job # (or "
                     "Procore Project ID), a Person or Job Title, and a Start date. "
                     "Do not type anything below the blank rows.")
    headers = ["Row ID", "Procore ID", "Type", "Job #", "Job", "Procore Project ID",
               "Person", "Job Title", "Group", "Status", "Start", "End",
               "Hrs/Day", "% Alloc", "Workers", "Notes", "Action"]
    widths = [8, 14, 12, 10, 28, 16, 24, 20, 16, 16, 12, 12, 9, 9, 9, 40, 10]
    _headers(ws, hr, headers, widths)

    # columns 1-6 are the identity of the row: read-only. 7-17 are the plan: editable.
    ro_cols = set(range(1, 7))
    edit_cols = set(range(7, 18))
    lock = Protection(locked=True)
    unlock = Protection(locked=False)
    ro_font = Font(name="Calibri", size=10, color=IPH_GREY)

    r = hr + 1
    for i, a in enumerate(data["rows"]):
        vals = [a.id, a.external_id or "", a.kind, a.project_number or "",
                a.project_name or "", a.procore_project_id or "", a.person_name or "",
                a.job_title or "", a.trade_group or "", a.status or "",
                a.start_date, a.end_date, a.hours_per_day, a.percent_allocation,
                a.workers, a.notes or "", ""]
        _write_row(ws, r, vals, band=i % 2 == 1,
                   fmts={13: NUM_FMT, 14: NUM_FMT, 15: INT_FMT},
                   fonts={c: ro_font for c in ro_cols})
        for c in range(1, len(headers) + 1):
            ws.cell(row=r, column=c).protection = unlock if c in edit_cols else lock
        r += 1

    first_blank = r
    for i in range(blank_rows):
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=r, column=c)
            cell.border = BORDER
            cell.font = BODY_FONT
            cell.protection = unlock          # a new need needs every column typeable
            if c in (11, 12):
                cell.number_format = DATE_FMT
        r += 1

    # ---- dropdowns, so a typo can't become a failed push ------------------- #
    last = first_blank + blank_rows - 1
    n_people = max(len(people), 1) + 1
    n_jobs = max(len(projects), 1) + 1
    n_stat = max(len(statuses), 1) + 1
    for col, f1 in (("C", f"=Lists!$D$2:$D$3"),
                    ("D", f"=Lists!$B$2:$B${n_jobs}"),
                    ("G", f"=Lists!$A$2:$A${n_people}"),
                    ("J", f"=Lists!$C$2:$C${n_stat}"),
                    ("Q", '"push,skip"')):
        dv = DataValidation(type="list", formula1=f1, allow_blank=True, showDropDown=False)
        dv.error = "Pick a value from the list (or clear the cell)."
        dv.errorTitle = "Not a known value"
        dv.prompt = None
        ws.add_data_validation(dv)
        dv.add(f"{col}{hr + 1}:{col}{last}")

    for col, lo, hi, msg in (("M", 0.5, 24, "Hours per day must be between 0.5 and 24."),
                             ("N", 1, 100, "Allocation must be between 1 and 100 percent."),
                             ("O", 1, 99, "Workers must be between 1 and 99.")):
        dv = DataValidation(type="decimal", operator="between", formula1=str(lo),
                            formula2=str(hi), allow_blank=True)
        dv.error, dv.errorTitle = msg, "Out of range"
        ws.add_data_validation(dv)
        dv.add(f"{col}{hr + 1}:{col}{last}")

    # Protect the identity columns without getting in the way of planning work:
    # sorting, filtering and typing in the editable cells all stay available.
    ws.protection.sheet = True          # no password — this is guard rails, not security
    ws.protection.sort = False
    ws.protection.autoFilter = False
    ws.protection.formatCells = False
    ws.protection.formatColumns = False
    ws.protection.formatRows = False

    _finish(ws, hr, len(headers))
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(headers))}{first_blank - 1}"
    ws.sheet_properties.tabColor = IPH_RED.replace("FF", "", 1)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def build_workbook(db, data: dict, out_path, scope: str = "") -> Path:
    """Write the manpower workbook for a prepared :func:`app.resource_plan.build` result."""
    people = [p for p in db.query(ResourcePerson).order_by(ResourcePerson.name).all()
              if (p.status or "Active").lower() != "inactive"]
    projects = db.query(Project).filter(Project.status != "Archived").order_by(Project.number).all()
    statuses = sorted({a.status for a in data["rows"] if a.status}) or \
        ["Requested", "Pending", "Confirmed", "Assigned"]

    wb = Workbook()
    _sheet_summary(wb, data, scope)
    _sheet_assignments(wb, data)
    _sheet_by_person(wb, data)
    _sheet_by_project(wb, data)
    _sheet_loading(wb, data)
    _sheet_requests(wb, data)
    _sheet_pushback(wb, data, people, projects, statuses)
    _sheet_lists(wb, people, projects, statuses)

    wb.properties.title = "IPH Manpower Loading & Assignments"
    wb.properties.creator = "IPH Flo Connect — Resource Planning"
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path


def default_filename(start: date, end: date) -> str:
    return f"IPH_Manpower_{start:%Y%m%d}_{end:%Y%m%d}.xlsx"
