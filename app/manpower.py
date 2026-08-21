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

import json
from datetime import date, datetime, timedelta

from sqlalchemy import func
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
    # A request whose bodies have all been placed carries workers=0 and stops
    # loading the job — the assignments created to fill it carry that load now.
    if a.kind == "request" and (a.workers or 0) == 0:
        return 0.0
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
    # Cheap enough to include here: the page's first question is usually "who is
    # spare?", and the answer belongs next to the rest of the headline numbers.
    try:
        spare = len(unassigned(db, window[0], window[1])["free"])
    except Exception:  # noqa: BLE001 — a headline number must not break the page
        spare = 0
    return {
        "unassigned_people": spare,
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


# --------------------------------------------------------------------------- #
# Working-day arithmetic
#
# "Stop" can be given two ways: an end date, or a duration. A duration in
# construction means working days — "three weeks" is 15 shifts, not 21 sleeps —
# so the count walks the calendar and only counts days the crew actually works
# (Mon-Fri unless the pattern says otherwise).
# --------------------------------------------------------------------------- #
WEEKDAYS_ONLY = "1111100"


def _pattern(work_days: str | None) -> str:
    return work_days if (work_days and len(work_days) == 7) else WEEKDAYS_ONLY


def is_working_day(d: date, work_days: str | None = None) -> bool:
    return _pattern(work_days)[d.weekday()] == "1"


def working_days_between(start: date, end: date, work_days: str | None = None) -> int:
    """How many working days fall in [start, end] inclusive."""
    if end < start:
        return 0
    pat = _pattern(work_days)
    n, d = 0, start
    while d <= end:
        if pat[d.weekday()] == "1":
            n += 1
        d += timedelta(days=1)
    return n


def end_from_duration(start: date, count: float, unit: str = "days",
                      work_days: str | None = None) -> date | None:
    """The end date that gives `count` working days (or weeks) starting at `start`.

    The start day counts as day one when it is a working day; a start landing on
    a day off rolls forward to the next working day. Returns None for a
    non-positive count, so a blank duration box simply means "no end yet".
    """
    pat = _pattern(work_days)
    if "1" not in pat:
        return None
    days = count * 5 if unit.startswith("week") else count
    days = int(round(days))
    if days <= 0:
        return None
    d = start
    while pat[d.weekday()] != "1":          # roll a weekend start onto Monday
        d += timedelta(days=1)
    counted, last = 0, d
    while counted < days:
        if pat[d.weekday()] == "1":
            counted += 1
            last = d
        if counted < days:
            d += timedelta(days=1)
    return last


def resolve_stop(start: date, end: date | None, duration: float = 0.0,
                 unit: str = "days", work_days: str | None = None) -> date | None:
    """Settle the stop date from whichever the user gave.

    An explicit end date wins — it is the more specific statement. Otherwise a
    duration is converted to working days. Neither means an open-ended booking.
    """
    if end:
        return end
    return end_from_duration(start, duration, unit, work_days)


# --------------------------------------------------------------------------- #
# Who have we got, and who isn't on anything
# --------------------------------------------------------------------------- #
def people_pool(db: Session) -> list[dict]:
    """Everyone this app knows about, from every place a name appears.

    Resource Planning alone under-reports the crew: a hand who books time every
    week but was never entered in Procore's people list would look like nobody.
    So the pool is the union of

      * Resource Planning people (the authoritative list, when it's synced),
      * whoever books time in this app (timesheets), and
      * labour names on imported cost entries (Procore timecards, Spectrum).

    `last_seen` is the most recent date that name appears anywhere, which is what
    tells a scheduler "this person is real and current" versus "this is a name
    from a job that finished in 2024".
    """
    pool: dict[str, dict] = {}

    def note(name: str, source: str, seen: date | None = None,
             job_title: str = "", trade: str = "", emp_no: str = ""):
        key = (name or "").strip().lower()
        if not key:
            return
        p = pool.get(key)
        if p is None:
            p = pool[key] = {"name": name.strip(), "job_title": "", "trade_group": "",
                             "employee_number": "", "sources": set(), "last_seen": None,
                             "person_id": None, "external_id": ""}
        p["sources"].add(source)
        p["job_title"] = p["job_title"] or job_title
        p["trade_group"] = p["trade_group"] or trade
        p["employee_number"] = p["employee_number"] or emp_no
        if seen and (p["last_seen"] is None or seen > p["last_seen"]):
            p["last_seen"] = seen

    for rp in db.query(ResourcePerson).all():
        if (rp.status or "Active").lower() == "inactive":
            continue
        note(rp.name, "Resource Planning", None, rp.job_title, rp.trade_group,
             rp.employee_number)
        key = (rp.name or "").strip().lower()
        if key in pool:
            pool[key]["person_id"] = rp.id
            pool[key]["external_id"] = rp.external_id

    # Timesheets and labour cost entries are optional tables from this module's
    # point of view — a fresh install may have neither, and a missing one must
    # not take the whole page down.
    try:
        from .models import TimesheetDay
        for name, last in (db.query(TimesheetDay.person, func.max(TimesheetDay.work_date))
                           .group_by(TimesheetDay.person).all()):
            note(name, "Timesheets", last)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .models import CostEntry
        q = (db.query(CostEntry.resource, func.max(CostEntry.work_date))
             .filter(CostEntry.category == "L", CostEntry.resource != "")
             .group_by(CostEntry.resource).all())
        for name, last in q:
            note(name, "Timecards", last)
    except Exception:  # noqa: BLE001
        pass

    out = list(pool.values())
    for p in out:
        p["sources"] = sorted(p["sources"])
    out.sort(key=lambda p: p["name"].lower())
    return out


def _covered_days(assignments: list[Assignment], start: date, end: date) -> set[date]:
    """Every working day in the window this person is booked on something."""
    days: set[date] = set()
    for a in assignments:
        if not a.start_date:
            continue
        lo = max(a.start_date, start)
        hi = min(a.end_date or a.start_date, end)
        d = lo
        while d <= hi:
            if _works(a, d):
                days.add(d)
            d += timedelta(days=1)
    return days


def _runs(days: list[date]) -> list[tuple[date, date, int]]:
    """Collapse a sorted list of days into (from, to, count) runs, ignoring the
    weekend break between two otherwise-consecutive working weeks."""
    out: list[tuple[date, date, int]] = []
    for d in days:
        if out and (d - out[-1][1]).days <= 3:      # Fri -> Mon is a 3-day hop
            f, _t, c = out[-1]
            out[-1] = (f, d, c + 1)
        else:
            out.append((d, d, 1))
    return out


def unassigned(db: Session, start: date, end: date, min_gap: int = 3,
               work_days: str | None = None, stale_days: int = 365) -> dict:
    """Who isn't working, and who has a hole in their schedule.

    Returns ``{"free": [...], "gaps": [...], "window_days": n, "ignored_stale": n}``.

    * **free**  — nobody has them booked anywhere in the window at all.
    * **gaps**  — booked for part of it, with at least `min_gap` working days
      loose. These are the reassignments a scheduler can actually make.

    Names not seen anywhere in `stale_days` are left out: a list padded with
    people who left two years ago is a list nobody reads.
    """
    pool = people_pool(db)
    booked: dict[str, list[Assignment]] = {}
    for a in db.query(Assignment).all():
        if a.person_name and overlaps(a, start, end):
            booked.setdefault(a.person_name.strip().lower(), []).append(a)

    window = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    window = [d for d in window if is_working_day(d, work_days)]
    total = len(window)
    today = date.today()

    free, gaps, stale = [], [], 0
    for p in pool:
        key = p["name"].strip().lower()
        mine = booked.get(key, [])
        if not mine:
            # Only skip a never-booked person for staleness; someone with no
            # history at all (a new hire just added) still belongs on the list.
            if p["last_seen"] and (today - p["last_seen"]).days > stale_days:
                stale += 1
                continue
            free.append({**p, "free_days": total, "jobs": []})
            continue
        covered = _covered_days(mine, start, end)
        loose = [d for d in window if d not in covered]
        if len(loose) < min_gap:
            continue
        runs = _runs(loose)
        biggest = max(runs, key=lambda r: r[2]) if runs else None
        gaps.append({
            **p,
            "free_days": len(loose),
            "booked_days": len(covered),
            "jobs": sorted({a.job_label for a in mine}),
            "runs": [{"from": f, "to": t, "days": c} for f, t, c in runs],
            "next_free": biggest[0] if biggest else None,
            "biggest_run": biggest[2] if biggest else 0,
        })

    free.sort(key=lambda p: ((p["last_seen"] or date.min), p["name"]), reverse=True)
    gaps.sort(key=lambda p: -p["biggest_run"])
    return {"free": free, "gaps": gaps, "window_days": total, "ignored_stale": stale}


def open_requests(db: Session, start: date, end: date) -> list[Assignment]:
    """Unfilled requests in the window — the other half of a quick assignment."""
    rows = [a for a in db.query(Assignment).all()
            if a.kind == "request" and not a.person_name and overlaps(a, start, end)]
    rows.sort(key=lambda a: (a.start_date or date.max))
    return rows


# --------------------------------------------------------------------------- #
# Quick assign — put bodies on work without leaving the page
# --------------------------------------------------------------------------- #
def quick_assign(db: Session, people: list[str], start: date,
                 request_id: int | None = None, project_id: int | None = None,
                 end: date | None = None, duration: float = 0.0, unit: str = "days",
                 job_title: str = "", trade_group: str = "", status: str = "",
                 hours_per_day: float = 8.0, percent_allocation: float = 100.0,
                 work_days: str = WEEKDAYS_ONLY, comment: str = "",
                 created_by: str = "") -> dict:
    """Assign one or several people, either onto an open request or onto a job.

    The stop date comes from `end` if given, else from `duration` counted in
    working days (see :func:`resolve_stop`) — so "start Monday, three weeks" and
    "start Monday, end the 21st" are both one field away.

    Filling a request does not delete it: the request's outstanding body count
    drops by however many people were placed, so a request for three that got
    two still shows one to find. When the last body is placed the request stops
    loading the job and is marked Filled.

    Every row created or changed here is staged (``push_state='pending'``) — it
    goes to Procore only through the same reviewed, confirmed push as any other
    change. Nothing is sent from this function.
    """
    from .models import Project

    names = [n.strip() for n in people if n and n.strip()]
    res: dict = {"created": [], "request": None, "problems": []}
    if not names:
        res["problems"].append("Pick at least one person.")
        return res
    if not start:
        res["problems"].append("A start date is required.")
        return res

    stop = resolve_stop(start, end, duration, unit, work_days)
    if stop and stop < start:
        res["problems"].append(f"The end date {stop} is before the start {start}.")
        return res
    if not (0 < (hours_per_day or 0) <= 24):
        res["problems"].append("Hours per day must be between 0 and 24.")
        return res
    if not (0 < (percent_allocation or 0) <= 100):
        res["problems"].append("Allocation must be between 1 and 100 percent.")
        return res

    req = db.get(Assignment, request_id) if request_id else None
    if request_id and req is None:
        res["problems"].append("That request no longer exists — reload the page.")
        return res

    # Where the work is. A request already knows its job; otherwise the caller
    # picked one. Without a Procore project id the row can't be pushed later, so
    # say that now rather than at push time.
    if req is not None:
        proj_id = req.project_id
        ppid, pnum, pname = req.procore_project_id, req.project_number, req.project_name
        job_title = job_title or req.job_title
        trade_group = trade_group or req.trade_group
    else:
        p = db.get(Project, project_id) if project_id else None
        if p is None:
            res["problems"].append("Pick a job, or an open request to fill.")
            return res
        proj_id, ppid, pnum, pname = p.id, p.procore_project_id, p.number, p.name
    if not ppid:
        res["problems"].append(
            f"{pnum or pname} has no Procore project id, so this can be planned here "
            "but not pushed to Procore until the job is mapped.")

    known = {(rp.name or "").strip().lower(): rp for rp in db.query(ResourcePerson).all()}
    for name in names:
        rp = known.get(name.lower())
        a = Assignment(
            kind="assignment", external_id="",
            project_id=proj_id, procore_project_id=ppid,
            project_number=pnum, project_name=pname,
            person_name=name,
            person_id=rp.id if rp else None,
            person_external_id=rp.external_id if rp else "",
            job_title=job_title or (rp.job_title if rp else ""),
            trade_group=trade_group or (rp.trade_group if rp else ""),
            status=status or "Assigned",
            start_date=start, end_date=stop,
            hours_per_day=hours_per_day, percent_allocation=percent_allocation,
            workers=1, work_days=work_days, notes=comment,
            source="manual",
            push_state="pending", push_action="create",
            edited_by=created_by, edited_at=datetime.utcnow(),
        )
        db.add(a)
        db.flush()
        res["created"].append(a)

    if req is not None:
        before = int(req.workers or 1)
        after = max(before - len(names), 0)
        diff = {"workers": [before, after]}
        req.workers = after
        if after == 0:
            old_status = req.status
            req.status = "Filled"
            if old_status != "Filled":
                diff["status"] = [old_status, "Filled"]
        req.push_state = "pending"
        req.push_action = "update" if req.external_id else "create"
        req.push_diff = json.dumps(diff, default=str)
        req.edited_by, req.edited_at = created_by, datetime.utcnow()
        res["request"] = {"id": req.id, "still_needed": after,
                          "filled": after == 0, "label": req.job_label}

    db.commit()
    return res
