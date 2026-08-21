"""Manpower loading: turn assignments into a week-by-week load.

An assignment is a span ("Dave Klassen, Hillside DC, Sep 8 – Oct 17, 8 hrs/day").
Loading spreads that span across calendar weeks so a PM can see, per week:

* how many hours / bodies each **job** needs,
* what each **person** is committed to (and where they are double-booked),
* which **requests** are still unfilled — the hiring / reassignment list.

Weeks start Monday. Weekend days are excluded unless the assignment's
``work_days`` pattern says otherwise (e.g. a 6-10s shutdown crew).

Nothing here is money — no rates, no cost. This is planning only.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy.orm import Session

from .models import Assignment, ResourcePerson

DAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# A body is "over-allocated" past this many hours in a week (2 × 8 × 5 would be
# two full-time bookings; a single 10-hr 6-day shutdown week is legitimately 60).
DEFAULT_WEEK_CAPACITY = 40.0


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_starts(start: date, end: date) -> list[date]:
    """Every Monday from the week containing `start` to the week containing `end`."""
    if end < start:
        start, end = end, start
    out, w = [], monday(start)
    last = monday(end)
    while w <= last:
        out.append(w)
        w += timedelta(days=7)
    return out


def _works(a: Assignment, d: date) -> bool:
    pattern = a.work_days if (a.work_days and len(a.work_days) == 7) else "1111100"
    return pattern[d.weekday()] == "1"


def daily_hours(a: Assignment) -> float:
    """Hours this assignment consumes on one working day, allocation applied.

    A request for N bodies loads N × the per-body hours — that is the whole
    point of a request: it is manpower the job needs but doesn't have.
    """
    hpd = a.hours_per_day if a.hours_per_day and a.hours_per_day > 0 else 8.0
    pct = a.percent_allocation if a.percent_allocation and a.percent_allocation > 0 else 100.0
    return hpd * (pct / 100.0) * max(int(a.workers or 1), 1)


def hours_in_week(a: Assignment, wk: date, window: tuple[date, date] | None = None) -> float:
    """Hours this assignment lands in the week beginning `wk` (Mon–Sun)."""
    if not a.start_date:
        return 0.0
    a_end = a.end_date or a.start_date
    lo, hi = wk, wk + timedelta(days=6)
    if window:
        lo, hi = max(lo, window[0]), min(hi, window[1])
    lo, hi = max(lo, a.start_date), min(hi, a_end)
    if hi < lo:
        return 0.0
    per_day = daily_hours(a)
    d, total = lo, 0.0
    while d <= hi:
        if _works(a, d):
            total += per_day
        d += timedelta(days=1)
    return total


def overlaps(a: Assignment, start: date, end: date) -> bool:
    if not a.start_date:
        return False
    return a.start_date <= end and (a.end_date or a.start_date) >= start


# --------------------------------------------------------------------------- #
# Querying
# --------------------------------------------------------------------------- #
def fetch(db: Session, start: date, end: date, kind: str = "", person: str = "",
          project_id: int | None = None, job: str = "", trade: str = "",
          status: str = "", unfilled_only: bool = False) -> list[Assignment]:
    """Assignments overlapping [start, end], newest planning first, filtered.

    Text filters are case-insensitive 'contains' so a PM can type "hillside" or
    "klass" and get what they meant.
    """
    q = db.query(Assignment)
    if kind:
        q = q.filter(Assignment.kind == kind)
    if project_id:
        q = q.filter(Assignment.project_id == project_id)
    if status:
        q = q.filter(Assignment.status == status)
    rows = q.all()

    def hit(hay: str, needle: str) -> bool:
        return needle.strip().lower() in (hay or "").lower()

    out = []
    for a in rows:
        if not overlaps(a, start, end):
            continue
        if person and not hit(a.person_name, person):
            continue
        if job and not (hit(a.project_name, job) or hit(a.project_number, job)
                        or hit(a.procore_project_id, job)):
            continue
        if trade and not (hit(a.trade_group, trade) or hit(a.job_title, trade)):
            continue
        if unfilled_only and a.person_name:
            continue
        out.append(a)
    out.sort(key=lambda a: ((a.project_number or a.project_name or "~"),
                            a.start_date or date.max, a.person_name or "~"))
    return out


# --------------------------------------------------------------------------- #
# Loading grids
# --------------------------------------------------------------------------- #
def _grid(rows: list[Assignment], weeks: list[date], key, label,
          window: tuple[date, date]) -> list[dict]:
    """Group assignments by `key(a)` and sum hours into each week."""
    groups: dict = {}
    for a in rows:
        k = key(a)
        g = groups.get(k)
        if g is None:
            g = groups[k] = {"key": k, "label": label(a), "weeks": {w: 0.0 for w in weeks},
                             "total": 0.0, "heads": {w: 0 for w in weeks},
                             "jobs": set(), "people": set(), "trades": set(), "rows": 0}
        g["rows"] += 1
        if a.project_number or a.project_name:
            g["jobs"].add(a.job_label)
        if a.person_name:
            g["people"].add(a.person_name)
        if a.trade_group:
            g["trades"].add(a.trade_group)
        for w in weeks:
            h = hours_in_week(a, w, window)
            if h:
                g["weeks"][w] += h
                g["total"] += h
                g["heads"][w] += max(int(a.workers or 1), 1)
    out = list(groups.values())
    for g in out:
        g["jobs"] = sorted(g["jobs"])
        g["people"] = sorted(g["people"])
        g["trades"] = sorted(g["trades"])
    out.sort(key=lambda g: (-g["total"], str(g["label"])))
    return out


def by_person(db: Session, rows: list[Assignment], weeks: list[date],
              window: tuple[date, date]) -> list[dict]:
    """Per-person weekly load, with double-booking flagged.

    Only named rows — an unfilled request has no person to load.
    """
    named = [a for a in rows if a.person_name]
    grid = _grid(named, weeks, lambda a: (a.person_name or "").lower(),
                 lambda a: a.person_name, window)
    cap = {}
    for p in db.query(ResourcePerson).all():
        cap[(p.name or "").lower()] = (p.hours_per_day or 8.0) * 5
    for g in grid:
        c = cap.get(g["key"], DEFAULT_WEEK_CAPACITY) or DEFAULT_WEEK_CAPACITY
        g["capacity"] = c
        # a week is over-allocated when booked hours exceed a full week's capacity
        g["over_weeks"] = sorted(w for w, h in g["weeks"].items() if h > c + 0.01)
        g["over"] = bool(g["over_weeks"])
        g["peak"] = max(g["weeks"].values()) if g["weeks"] else 0.0
    return grid


def by_project(rows: list[Assignment], weeks: list[date],
               window: tuple[date, date]) -> list[dict]:
    return _grid(rows, weeks, lambda a: (a.project_number or a.procore_project_id
                                         or a.project_name or "").lower(),
                 lambda a: a.job_label, window)


def by_trade(rows: list[Assignment], weeks: list[date],
             window: tuple[date, date]) -> list[dict]:
    return _grid(rows, weeks, lambda a: (a.trade_group or a.job_title or "Unspecified").lower(),
                 lambda a: a.trade_group or a.job_title or "Unspecified", window)


def totals(grid: list[dict], weeks: list[date]) -> dict:
    """Column totals for a grid, plus the peak week."""
    per_week = {w: round(sum(g["weeks"].get(w, 0.0) for g in grid), 2) for w in weeks}
    peak_w = max(per_week, key=lambda w: per_week[w]) if per_week else None
    return {"weeks": per_week, "total": round(sum(per_week.values()), 2),
            "peak_week": peak_w, "peak_hours": per_week.get(peak_w, 0.0) if peak_w else 0.0}


def summary(db: Session, rows: list[Assignment], weeks: list[date],
            window: tuple[date, date]) -> dict:
    """Headline numbers for the page and the workbook cover."""
    people = by_person(db, rows, weeks, window)
    projects = by_project(rows, weeks, window)
    requests = [a for a in rows if a.kind == "request"]
    unfilled = [a for a in requests if not a.person_name]
    pending = [a for a in rows if a.push_state == "pending"]
    hours = totals(projects, weeks)
    return {
        "assignments": sum(1 for a in rows if a.kind == "assignment"),
        "requests": len(requests),
        "unfilled": len(unfilled),
        "unfilled_workers": sum(max(int(a.workers or 1), 1) for a in unfilled),
        "people": len(people),
        "projects": len(projects),
        "over_allocated": [g["label"] for g in people if g["over"]],
        "pending_push": len(pending),
        "total_hours": hours["total"],
        "peak_week": hours["peak_week"],
        "peak_hours": hours["peak_hours"],
        "window": window,
        "weeks": weeks,
    }


def build(db: Session, start: date, end: date, **filters) -> dict:
    """Everything the page and the workbook need, in one call."""
    rows = fetch(db, start, end, **filters)
    weeks = week_starts(start, end)
    window = (start, end)
    people = by_person(db, rows, weeks, window)
    projects = by_project(rows, weeks, window)
    trades = by_trade(rows, weeks, window)
    return {
        "rows": rows, "weeks": weeks, "window": window,
        "by_person": people, "by_project": projects, "by_trade": trades,
        "person_totals": totals(people, weeks),
        "project_totals": totals(projects, weeks),
        "trade_totals": totals(trades, weeks),
        "summary": summary(db, rows, weeks, window),
    }
