"""Procore Resource Planning (formerly Workforce Planning) — read + write.

Pulls **assignments** (a named person booked to a job) and **requests** (a needed
body with no name yet) plus the people and projects behind them, and can push
locally-edited rows back to Procore.

    Procore Resource Planning  --pull-->  assignments table  -->  Excel workbook
                               <--push--  (PM edits in Excel, reviewed, confirmed)

## Self-contained on purpose

This module does its own OAuth rather than calling into `ingest/procore_api.py`,
so the Resource Planning tool is a drop-in: no existing file has to gain a helper
for it to work. It reads exactly the same credentials from exactly the same
places, so connecting Procore once still covers both.

    PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET   (env, or the saved creds file)
    PROCORE_BASE (default https://api.procore.com), PROCORE_COMPANY_ID

## Why the endpoint paths are configurable rather than hardcoded

Procore's Resource Planning API reference is behind their partner/approved-
integration login (``wfp-quickconnect.readme.io``), so the exact paths and field
names for *this* tenant cannot be taken from public documentation. Rather than
guess in code, this module:

1. keeps a list of **candidate** URL templates per entity (``ENDPOINT_CANDIDATES``),
2. **probes** them against the live tenant (:func:`discover`) and remembers the
   one that answers, in a local (non-synced) file, and
3. accepts a **manual override** for any entity, so once IPH has the paths from
   Procore they are typed in once, in the UI, with no code change.

Field names are handled the same way: :func:`_pluck` tries several candidate keys
per logical field, and the first row of every pull is saved next to the database
as ``rp_sample_*.json`` so the real payload shape can be checked and the mapping
tuned.

Nothing here is treated as verified until :func:`discover` has answered against
the tenant — :func:`status` reports which paths are proven and which are assumed.
A push refuses to run against an unconfirmed endpoint rather than guess at a URL.
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from .database import LOCAL_DIR, config_file
from .models import Project
from .rp_io import parse_date, parse_num
from .rp_models import Assignment, AssignmentPush, ResourcePerson


class ProcoreNotConfigured(RuntimeError):
    """No Procore credentials are saved — connect Procore first."""


# --------------------------------------------------------------------------- #
# Credentials + OAuth (client-credentials / Data Connection service account)
#
# Same sources and same precedence as the rest of the app: environment first,
# then the saved creds file, then non-secret settings. The secret is never
# written to a log or returned by status().
# --------------------------------------------------------------------------- #
_TOKEN = {"access_token": None, "expires_at": 0.0, "key": None}


def _read_json(path) -> dict:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a malformed config must not stop a page
        pass
    return {}


def _clean(v) -> str:
    """Trim whitespace and any stray quotes someone pasted around a value."""
    return str(v or "").strip().strip('"').strip("'").strip()


def _config() -> dict:
    creds = _read_json(config_file("procore_creds.json"))
    settings = _read_json(config_file("procore_config.json"))
    return {
        "base": (os.environ.get("PROCORE_BASE") or _clean(creds.get("base"))
                 or _clean(settings.get("base")) or "https://api.procore.com"),
        "company_id": (os.environ.get("PROCORE_COMPANY_ID") or _clean(creds.get("company_id"))
                       or _clean(settings.get("company_id")) or ""),
        "client_id": os.environ.get("PROCORE_CLIENT_ID") or _clean(creds.get("client_id")),
        "client_secret": (os.environ.get("PROCORE_CLIENT_SECRET")
                          or _clean(creds.get("client_secret"))),
    }


def is_configured() -> bool:
    c = _config()
    return bool(c.get("client_id") and c.get("client_secret"))


def _request_with_retry(make, tries: int = 4):
    """Call make() -> httpx.Response, retrying transient failures with backoff.

    Retries connection errors and 429/502/503/504 (honouring Retry-After on 429).
    Raises on the final attempt.
    """
    delay = 1.0
    for attempt in range(tries):
        try:
            r = make()
        except httpx.TransportError:
            if attempt == tries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        if r.status_code in (429, 502, 503, 504) and attempt < tries - 1:
            ra = str(r.headers.get("Retry-After", "")).strip()
            wait = float(ra) if ra.replace(".", "", 1).isdigit() else delay
            time.sleep(min(wait, 60))
            delay = min(delay * 2, 30)
            continue
        r.raise_for_status()
        return r
    raise RuntimeError("unreachable")  # pragma: no cover


def _get_token(cfg: dict, force: bool = False) -> str:
    if not is_configured():
        raise ProcoreNotConfigured(
            "Procore is not connected. Save the Data Connection credentials on the "
            "Connect Procore page, or work from a Resource Planning export instead."
        )
    key = cfg.get("client_id", "")
    now = time.time()
    if (not force and _TOKEN["access_token"] and _TOKEN["key"] == key
            and now < _TOKEN["expires_at"] - 60):
        return _TOKEN["access_token"]
    r = _request_with_retry(lambda: httpx.post(f"{cfg['base']}/oauth/token", data={
        "grant_type": "client_credentials",
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
    }, timeout=30))
    j = r.json()
    _TOKEN.update(access_token=j["access_token"], key=key,
                  expires_at=now + float(j.get("expires_in", 7200) or 7200))
    return _TOKEN["access_token"]


def _auth_headers(cfg: dict | None = None) -> dict:
    cfg = cfg or _config()
    h = {"Authorization": f"Bearer {_get_token(cfg)}"}
    if cfg.get("company_id"):
        h["Procore-Company-Id"] = str(cfg["company_id"])
    return h


def _paged_get(client: httpx.Client, url: str, headers: dict, params: dict,
               cfg: dict) -> list:
    """Paginated GET returning a flat list.

    Pages until a short/empty response rather than trusting the requested page
    size, unwraps a known envelope, refreshes the token once on 401, and caps the
    page count so a misbehaving endpoint can't loop forever.
    """
    out: list = []
    page, refreshed, PER = 1, False, 100
    while page <= 500:
        p = dict(params, page=page, per_page=PER)
        try:
            r = _request_with_retry(
                lambda p=p: client.get(url, headers=headers, params=p, timeout=60))
        except httpx.HTTPStatusError as e:
            if (getattr(e, "response", None) is not None
                    and e.response.status_code == 401 and not refreshed):
                refreshed = True
                headers["Authorization"] = f"Bearer {_get_token(cfg, force=True)}"
                continue
            raise
        data = r.json()
        if isinstance(data, dict):
            for k in ("data", "assignments", "requests", "people", "projects",
                      "results", "items"):
                if isinstance(data.get(k), list):
                    data = data[k]
                    break
            else:
                break
        if not isinstance(data, list) or not data:
            break
        out.extend(data)
        page += 1
    return out


def config_status() -> dict:
    """Whether Procore is connected, for the page. Never returns the secret."""
    c = _config()
    cid = c.get("client_id", "")
    return {"configured": is_configured(), "base": c["base"],
            "company_id": c["company_id"],
            "client_id_masked": ("..." + cid[-4:]) if len(cid) >= 4 else ("set" if cid else "")}


# Where the probed/overridden endpoint map lives. LOCAL (per machine), not the
# OneDrive-synced data/ folder — it is machine state, not shared config.
_MAP_FILE = LOCAL_DIR / "procore_rp_endpoints.json"
_SAMPLE_DIR = LOCAL_DIR

ENTITIES = ("people", "projects", "assignments", "requests")

# Candidate paths, tried in order by discover(). `{company}` is substituted with
# the configured Procore company id. UNVERIFIED — the probe decides which (if
# any) this tenant actually serves; a manual override beats all of them.
ENDPOINT_CANDIDATES: dict[str, list[str]] = {
    "people": [
        "/rest/v1.0/workforce-planning/v2/companies/{company}/people",
        "/rest/v1.0/companies/{company}/workforce-planning/people",
        "/rest/v1.0/companies/{company}/resource_planning/people",
        "/rest/v1.0/companies/{company}/people",
    ],
    "projects": [
        "/rest/v1.0/workforce-planning/v2/companies/{company}/projects",
        "/rest/v1.0/companies/{company}/workforce-planning/projects",
        "/rest/v1.0/companies/{company}/resource_planning/projects",
    ],
    "assignments": [
        "/rest/v1.0/workforce-planning/v2/companies/{company}/assignments",
        "/rest/v1.0/companies/{company}/workforce-planning/assignments",
        "/rest/v1.0/companies/{company}/resource_planning/assignments",
        "/rest/v1.0/companies/{company}/assignments",
    ],
    "requests": [
        "/rest/v1.0/workforce-planning/v2/companies/{company}/requests",
        "/rest/v1.0/workforce-planning/v2/companies/{company}/resource_requests",
        "/rest/v1.0/companies/{company}/workforce-planning/requests",
        "/rest/v1.0/companies/{company}/resource_planning/requests",
    ],
}

# Logical field -> candidate JSON keys, tried in order. Nested {"name": …} /
# {"id": …} objects are unwrapped by _name()/_id().
FIELD_KEYS: dict[str, list[str]] = {
    "id": ["id", "uuid", "assignment_id", "request_id"],
    "project": ["project", "resource_planning_project", "job"],
    "project_id": ["project_id", "procore_project_id", "job_id"],
    "person": ["person", "resource", "employee", "worker", "assignee"],
    "person_id": ["person_id", "resource_id", "employee_id"],
    "job_title": ["job_title", "position", "classification", "role", "craft"],
    "group": ["group", "category", "trade", "team", "cost_code_group"],
    "status": ["status", "assignment_status", "request_status", "state"],
    "start": ["start_date", "start_day", "starts_at", "from_date", "start"],
    "end": ["end_date", "end_day", "ends_at", "to_date", "end"],
    "hours_per_day": ["hours_per_day", "daily_hours", "hours", "duration_hours"],
    "percent": ["percent_allocation", "allocation", "percent", "percentage"],
    "workers": ["quantity", "workers", "num_workers", "requested_count", "count"],
    "notes": ["note", "notes", "description", "comment", "comments"],
    "employee_number": ["employee_number", "employee_id", "payroll_id", "external_id"],
    "name": ["name", "full_name", "display_name", "title", "label"],
    "first_name": ["first_name", "given_name"],
    "last_name": ["last_name", "family_name", "surname"],
    "project_number": ["project_number", "number", "job_number", "code"],
    "active": ["active", "is_active", "status"],
}

# Our field -> the remote field name used when WRITING. Overridable, because a
# write has to use the tenant's real names (see PUSH_FIELD_OVERRIDES in the map
# file / the Resource Planning page).
PUSH_FIELDS: dict[str, str] = {
    "person_external_id": "person_id",
    "procore_project_id": "project_id",
    "start_date": "start_date",
    "end_date": "end_date",
    "hours_per_day": "hours_per_day",
    "percent_allocation": "percent_allocation",
    "status": "status",
    "job_title": "job_title",
    "workers": "quantity",
    "notes": "note",
}

# Fields a PM may change in Excel and push back. Anything outside this list is
# read-only in the workbook and never written to Procore.
PUSHABLE = ("start_date", "end_date", "hours_per_day", "percent_allocation",
            "status", "person_external_id", "person_name", "job_title", "workers", "notes")


class NotDiscovered(RuntimeError):
    """No working endpoint is known for an entity yet — run discovery first."""


# --------------------------------------------------------------------------- #
# Endpoint map: probe once, remember, allow manual override
# --------------------------------------------------------------------------- #
def _load_map() -> dict:
    if _MAP_FILE.exists():
        try:
            return json.loads(_MAP_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_map(m: dict) -> None:
    _MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    _MAP_FILE.write_text(json.dumps(m, indent=2), encoding="utf-8")


def _path(entity: str) -> str:
    """Resolved path template for an entity. Manual override wins, then a probed
    path. Raises NotDiscovered when neither exists — we never fall back to a
    guess, because a guessed write endpoint is how bad data reaches Procore."""
    m = _load_map()
    over = (m.get("overrides") or {}).get(entity)
    if over:
        return over
    found = (m.get("discovered") or {}).get(entity)
    if found:
        return found
    raise NotDiscovered(
        f"No verified Procore Resource Planning endpoint for '{entity}'. Click "
        "'Discover endpoints' on the Resource Planning page (or paste the path "
        "from Procore's Resource Planning API docs into the override box)."
    )


def set_override(entity: str, path: str) -> None:
    """Pin an entity's path by hand (e.g. straight out of Procore's docs)."""
    m = _load_map()
    ov = m.setdefault("overrides", {})
    path = (path or "").strip()
    if path:
        ov[entity] = path
    else:
        ov.pop(entity, None)
    _save_map(m)


def _url(entity: str) -> str:
    cfg = _config()
    return cfg["base"].rstrip("/") + _path(entity).format(company=cfg.get("company_id", ""))


def status() -> dict:
    """What we know about the API surface, for the UI. Never returns secrets."""
    m = _load_map()
    disc, over = m.get("discovered") or {}, m.get("overrides") or {}
    ents = {}
    for e in ENTITIES:
        ents[e] = {
            "path": over.get(e) or disc.get(e) or "",
            "verified": bool(disc.get(e)),      # answered a live probe
            "override": bool(over.get(e)),      # typed in by a human
            "candidates": len(ENDPOINT_CANDIDATES.get(e, [])),
        }
    return {
        "configured": is_configured(),
        "entities": ents,
        "probed_at": m.get("probed_at", ""),
        "ready": all(ents[e]["path"] for e in ("assignments",)),
        "map_file": str(_MAP_FILE),
        "probe_log": m.get("probe_log", []),
    }


def discover(entities: list[str] | None = None) -> dict:
    """Probe each candidate path against the live tenant and remember what works.

    A candidate "works" when it answers 200 with a JSON list (or a recognised
    envelope). 401 aborts (bad credentials); 403/404 just move to the next
    candidate. Read-only — probes are GETs with a 1-row page.
    """
    cfg = _config()
    if not is_configured():
        raise ProcoreNotConfigured(
            "Procore is not connected — save the Data Connection credentials first.")
    headers = _auth_headers(cfg)
    company = cfg.get("company_id", "")
    m = _load_map()
    found = dict(m.get("discovered") or {})
    log: list[dict] = []

    with httpx.Client() as client:
        for entity in (entities or list(ENTITIES)):
            for tmpl in ENDPOINT_CANDIDATES.get(entity, []):
                url = cfg["base"].rstrip("/") + tmpl.format(company=company)
                entry = {"entity": entity, "path": tmpl, "ok": False, "detail": ""}
                try:
                    r = client.get(url, headers=headers, params={"per_page": 1, "page": 1}, timeout=30)
                except httpx.TransportError as e:
                    entry["detail"] = f"network: {type(e).__name__}"
                    log.append(entry)
                    continue
                entry["detail"] = f"HTTP {r.status_code}"
                if r.status_code == 401:
                    entry["detail"] = "HTTP 401 — credentials rejected; fix the connection first"
                    log.append(entry)
                    break
                if r.status_code == 200 and _rows(r) is not None:
                    entry["ok"] = True
                    found[entity] = tmpl
                    log.append(entry)
                    break
                log.append(entry)

    m["discovered"] = found
    m["probe_log"] = log
    m["probed_at"] = datetime.utcnow().isoformat(timespec="seconds")
    _save_map(m)
    return {"found": found, "log": log,
            "missing": [e for e in (entities or list(ENTITIES)) if e not in found]}


def _rows(resp: httpx.Response):
    """Unwrap a response into a list of rows, or None when it isn't a row page."""
    try:
        data = resp.json()
    except Exception:
        return None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("data", "assignments", "requests", "people", "projects", "results", "items"):
            if isinstance(data.get(k), list):
                return data[k]
    return None


# --------------------------------------------------------------------------- #
# Tolerant field extraction
# --------------------------------------------------------------------------- #
def _pluck(row: dict, field: str):
    """First non-empty value among the candidate keys for a logical field."""
    for k in FIELD_KEYS.get(field, [field]):
        if k in row:
            v = row[k]
            if v not in (None, "", [], {}):
                return v
    return None


def _name(v) -> str:
    """Text out of a value that may be a string, or a nested object, or a list."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, dict):
        for k in ("name", "full_name", "display_name", "title", "label", "abbreviation"):
            if v.get(k):
                return str(v[k]).strip()
        first, last = v.get("first_name"), v.get("last_name")
        if first or last:
            return f"{first or ''} {last or ''}".strip()
        return ""
    if isinstance(v, list):
        return ", ".join(x for x in (_name(i) for i in v) if x)
    return str(v).strip()


def _id(v) -> str:
    """Identifier out of a value that may be a scalar id or a nested object."""
    if v is None:
        return ""
    if isinstance(v, dict):
        for k in ("id", "uuid", "external_id"):
            if v.get(k) not in (None, ""):
                return str(v[k])
        return ""
    if isinstance(v, list):
        return _id(v[0]) if v else ""
    return str(v).strip()


def _save_sample(kind: str, rows: list) -> None:
    """Keep the first row of a pull so the real payload shape can be verified
    (and the field mapping tuned) without a debugger. Local dir only."""
    if not rows:
        return
    try:
        _SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
        (_SAMPLE_DIR / f"rp_sample_{kind}.json").write_text(
            json.dumps(rows[0], indent=2, default=str), encoding="utf-8")
    except Exception:
        pass  # a sample file is a convenience, never a reason to fail a pull


# --------------------------------------------------------------------------- #
# Read
# --------------------------------------------------------------------------- #
def _fetch(entity: str, params: dict | None = None) -> list:
    cfg = _config()
    headers = _auth_headers(cfg)
    url = _url(entity)
    with httpx.Client() as client:
        rows = _paged_get(client, url, headers, dict(params or {}), cfg)
    _save_sample(entity, rows)
    return rows


def fetch_people() -> list[dict]:
    out = []
    for r in _fetch("people"):
        if not isinstance(r, dict):
            continue
        name = _name(_pluck(r, "name")) or _name(r)
        if not name:
            first, last = _pluck(r, "first_name"), _pluck(r, "last_name")
            name = f"{_name(first)} {_name(last)}".strip()
        if not name:
            continue
        active = _pluck(r, "active")
        out.append({
            "external_id": _id(_pluck(r, "id")),
            "name": name,
            "employee_number": _name(_pluck(r, "employee_number")),
            "job_title": _name(_pluck(r, "job_title")),
            "trade_group": _name(_pluck(r, "group")),
            "status": ("Active" if active is True else
                       "Inactive" if active is False else (_name(active) or "Active")),
        })
    return out


def fetch_projects() -> list[dict]:
    out = []
    for r in _fetch("projects"):
        if not isinstance(r, dict):
            continue
        out.append({
            "external_id": _id(_pluck(r, "id")),
            "number": _name(_pluck(r, "project_number")),
            "name": _name(_pluck(r, "name")),
        })
    return out


def _row_to_assignment(r: dict, kind: str) -> dict:
    """One Procore Resource Planning row -> our flat assignment shape."""
    proj = _pluck(r, "project")
    person = _pluck(r, "person")
    start = parse_date(_name(_pluck(r, "start")))
    end = parse_date(_name(_pluck(r, "end")))
    hpd = parse_num(_name(_pluck(r, "hours_per_day")))
    pct = parse_num(_name(_pluck(r, "percent")))
    workers = int(parse_num(_name(_pluck(r, "workers"))) or 1)
    return {
        "kind": kind,
        "external_id": _id(_pluck(r, "id")),
        "procore_project_id": _id(proj) or _name(_pluck(r, "project_id")),
        "project_number": _name(proj.get("project_number") if isinstance(proj, dict) else "")
                          or _name(_pluck(r, "project_number")),
        "project_name": _name(proj),
        "person_external_id": _id(person) or _name(_pluck(r, "person_id")),
        "person_name": _name(person),
        "job_title": _name(_pluck(r, "job_title")),
        "trade_group": _name(_pluck(r, "group")),
        "status": _name(_pluck(r, "status")),
        "start_date": start,
        "end_date": end,
        "hours_per_day": hpd or 8.0,
        "percent_allocation": pct or 100.0,
        "workers": max(workers, 1),
        "notes": _name(_pluck(r, "notes")),
    }


def fetch_assignments(start: date | None = None, end: date | None = None,
                      kinds: tuple[str, ...] = ("assignment", "request")) -> list[dict]:
    """Assignments and/or requests overlapping the date window."""
    params = {}
    if start:
        params["start_date"] = start.isoformat()
    if end:
        params["end_date"] = end.isoformat()
    out: list[dict] = []
    for kind in kinds:
        entity = "assignments" if kind == "assignment" else "requests"
        for r in _fetch(entity, params):
            if isinstance(r, dict):
                out.append(_row_to_assignment(r, kind))
    return out


# --------------------------------------------------------------------------- #
# Pull -> local rows
# --------------------------------------------------------------------------- #
def _project_index(db: Session) -> dict[str, Project]:
    """Local projects keyed by Procore project id, for linking pulled rows."""
    return {p.procore_project_id.strip(): p
            for p in db.query(Project).all() if (p.procore_project_id or "").strip()}


def pull(db: Session, start: date | None = None, end: date | None = None,
         with_people: bool = True) -> dict:
    """Pull people + assignments + requests into the local tables.

    Upserts on Procore's row id. A row a PM has edited locally but not yet
    pushed (``push_state == 'pending'``) is **left alone** — a scheduled pull
    must never silently discard someone's unpushed manpower plan. Those rows are
    counted in ``held`` so the UI can say so.
    """
    counts = {"people": 0, "assignments": 0, "requests": 0, "updated": 0,
              "held": 0, "errors": []}

    if with_people:
        try:
            people = fetch_people()
            existing = {p.external_id: p for p in db.query(ResourcePerson).all() if p.external_id}
            for row in people:
                p = existing.get(row["external_id"])
                if p is None:
                    p = ResourcePerson(external_id=row["external_id"])
                    db.add(p)
                    existing[row["external_id"]] = p
                    counts["people"] += 1
                p.name = row["name"] or p.name
                p.employee_number = row["employee_number"] or p.employee_number
                p.job_title = row["job_title"] or p.job_title
                p.trade_group = row["trade_group"] or p.trade_group
                p.status = row["status"] or p.status
                p.synced_at = datetime.utcnow()
            db.flush()
        except (NotDiscovered, httpx.HTTPError) as e:
            counts["errors"].append(f"people: {type(e).__name__}: {e}")

    try:
        rows = fetch_assignments(start, end)
    except (NotDiscovered, httpx.HTTPError) as e:
        counts["errors"].append(f"assignments: {type(e).__name__}: {e}")
        db.commit()
        return counts

    projects = _project_index(db)
    people_by_ext = {p.external_id: p for p in db.query(ResourcePerson).all() if p.external_id}
    existing = {(a.kind, a.external_id): a for a in db.query(Assignment).all() if a.external_id}

    for row in rows:
        key = (row["kind"], row["external_id"])
        a = existing.get(key) if row["external_id"] else None
        if a is not None and a.push_state == "pending":
            counts["held"] += 1
            continue
        new = a is None
        if new:
            a = Assignment(kind=row["kind"], external_id=row["external_id"])
            db.add(a)
            if row["external_id"]:
                existing[key] = a
        for f in ("procore_project_id", "project_number", "project_name",
                  "person_external_id", "person_name", "job_title", "trade_group",
                  "status", "start_date", "end_date", "hours_per_day",
                  "percent_allocation", "workers", "notes"):
            setattr(a, f, row[f])
        a.project_id = getattr(projects.get(row["procore_project_id"]), "id", None)
        person = people_by_ext.get(row["person_external_id"])
        a.person_id = person.id if person else None
        if person and not a.trade_group:
            a.trade_group = person.trade_group
        a.source = "procore_rp"
        a.push_state, a.push_action, a.push_diff, a.push_error = "synced", "", "", ""
        a.synced_at = datetime.utcnow()
        if new:
            counts["requests" if row["kind"] == "request" else "assignments"] += 1
        else:
            counts["updated"] += 1

    db.commit()
    return counts


# --------------------------------------------------------------------------- #
# Write (push back)
# --------------------------------------------------------------------------- #
def _push_field_map() -> dict:
    m = _load_map()
    out = dict(PUSH_FIELDS)
    out.update((m.get("push_fields") or {}))
    return out


def set_push_field(ours: str, theirs: str) -> None:
    """Rename one outgoing field (the tenant may call it something else)."""
    m = _load_map()
    pf = m.setdefault("push_fields", {})
    theirs = (theirs or "").strip()
    if theirs:
        pf[ours] = theirs
    else:
        pf.pop(ours, None)
    _save_map(m)


def build_payload(a: Assignment, action: str) -> dict:
    """The JSON body for creating/updating one assignment or request.

    On an update only the fields the PM actually changed are sent (from
    ``push_diff``), so a push can't clobber a field nobody touched.
    """
    fmap = _push_field_map()
    if action == "create":
        fields = ["procore_project_id", "start_date", "end_date", "hours_per_day",
                  "percent_allocation", "status", "job_title", "notes"]
        if a.kind == "request":
            fields.append("workers")
        else:
            fields.append("person_external_id")
    else:
        try:
            changed = list(json.loads(a.push_diff or "{}").keys())
        except Exception:
            changed = []
        fields = [f for f in changed if f in PUSHABLE]
        # person_name is display-only; the id is what Procore keys on
        if "person_name" in fields:
            fields = [f for f in fields if f != "person_name"]
            if a.person_external_id and "person_external_id" not in fields:
                fields.append("person_external_id")

    body: dict = {}
    for f in fields:
        remote = fmap.get(f)
        if not remote:
            continue
        v = getattr(a, f, None)
        if isinstance(v, date):
            v = v.isoformat()
        if v in (None, ""):
            continue
        body[remote] = v
    return body


def staged(db: Session, assignment_ids: list[int] | None = None) -> list[Assignment]:
    """Rows waiting to go to Procore (edited locally, or a previous push failed)."""
    q = db.query(Assignment).filter(Assignment.push_state.in_(("pending", "error")))
    if assignment_ids:
        q = q.filter(Assignment.id.in_(assignment_ids))
    return q.order_by(Assignment.id).all()


def plan_item(a: Assignment) -> dict:
    """What this row would send, and whether it can be sent. No writes, no I/O
    beyond reading the endpoint map — safe to call on every page render."""
    action = a.push_action or ("create" if not a.external_id else "update")
    entity = "assignments" if a.kind == "assignment" else "requests"
    item = {"id": a.id, "kind": a.kind, "action": action, "who": a.label,
            "job": a.job_label, "ok": False, "detail": "", "endpoint": "",
            "payload": {}, "unverified_endpoint": False}
    try:
        item["changes"] = json.loads(a.push_diff or "{}")
    except Exception:
        item["changes"] = {}
    item["payload"] = build_payload(a, action)
    try:
        item["endpoint"] = _url(entity) + (f"/{a.external_id}" if action == "update" else "")
    except NotDiscovered as e:
        cand = (ENDPOINT_CANDIDATES.get(entity) or [f"/{entity}"])[0]
        item["endpoint"] = f"(not confirmed — would be {cand})"
        item["unverified_endpoint"] = True
        item["detail"] = str(e)
        return item
    if not item["payload"]:
        item["detail"] = "nothing to send — no mapped field actually changed"
        return item
    # A reassignment Procore can't act on is worse than no push at all: it would
    # quietly change the status and leave the body unassigned. Procore keys people
    # by id, and a drop-in export usually carries no person id — so block it and
    # say why instead of sending half the change.
    person_field = _push_field_map().get("person_external_id")
    if "person_name" in item["changes"] and not (person_field and person_field in item["payload"]):
        item["detail"] = (f"'{a.person_name}' has no Procore person id, so the reassignment can't "
                          "be sent. Pull people from Procore (Resource Planning → pull) so the id "
                          "is known, then re-stage this row.")
        return item
    item["ok"] = True
    return item


def preview(db: Session, assignment_ids: list[int] | None = None) -> list[dict]:
    """The change set a human reviews before authorising a push. Writes nothing."""
    return [plan_item(a) for a in staged(db, assignment_ids)]


def _coerce(field: str, value):
    """Turn a value stored in push_diff back into the model's type."""
    if field in ("start_date", "end_date"):
        return parse_date(value)
    if field in ("hours_per_day", "percent_allocation"):
        return parse_num(value)
    if field == "workers":
        return int(parse_num(value) or 1)
    return "" if value is None else str(value)


def discard_staged(db: Session, assignment_ids: list[int] | None = None) -> dict:
    """Undo staged edits: revert changed fields from ``push_diff``, and delete
    rows that only ever existed locally (a 'create' that was never sent — there
    is nothing in Procore for it to revert to)."""
    res = {"reverted": 0, "deleted": 0}
    for a in staged(db, assignment_ids):
        if not a.external_id:
            db.delete(a)
            res["deleted"] += 1
            continue
        try:
            diff = json.loads(a.push_diff or "{}")
        except Exception:
            diff = {}
        for field, pair in diff.items():
            if field in PUSHABLE and isinstance(pair, list) and len(pair) == 2:
                setattr(a, field, _coerce(field, pair[0]))
        a.push_state, a.push_action = "synced", ""
        a.push_diff, a.push_error = "", ""
        res["reverted"] += 1
    db.commit()
    return res


def push(db: Session, assignment_ids: list[int] | None = None, dry_run: bool = True,
         pushed_by: str = "") -> dict:
    """Push pending rows to Procore.

    ``dry_run=True`` (the default) sends nothing to Procore: it builds the exact
    payload and endpoint and records them for review. A real push happens only
    when a human has seen the change set and confirmed it. Every attempt — dry
    run included — is written to ``assignment_pushes`` as an audit record. Rows
    are never deleted in Procore by this app.

    For the read-only change set a UI shows before asking for that confirmation,
    use :func:`preview` — it touches nothing at all.
    """
    rows = staged(db, assignment_ids)
    res = {"dry_run": dry_run, "attempted": 0, "ok": 0, "failed": 0, "items": []}
    if not rows:
        return res

    headers = None
    client = None
    if not dry_run:
        cfg = _config()
        headers = _auth_headers(cfg)
        headers["Content-Type"] = "application/json"
        client = httpx.Client()

    try:
        for a in rows:
            item = plan_item(a)
            action, payload, url = item["action"], item["payload"], item["endpoint"]
            res["attempted"] += 1

            if not item["ok"]:
                # Either no confirmed endpoint (never guess at someone else's
                # system of record) or nothing mapped actually changed.
                res["failed"] += 1
                db.add(AssignmentPush(assignment_id=a.id, action=action, dry_run=dry_run,
                                      endpoint=url, payload=json.dumps(payload),
                                      status="skipped", response=item["detail"],
                                      pushed_by=pushed_by))
                res["items"].append(item)
                continue

            if dry_run:
                item["detail"] = "preview only — nothing sent"
                res["ok"] += 1
                db.add(AssignmentPush(assignment_id=a.id, action=action, dry_run=True,
                                      endpoint=url, payload=json.dumps(payload),
                                      status="ok", response="dry run", pushed_by=pushed_by))
                res["items"].append(item)
                continue

            try:
                method = client.post if action == "create" else client.patch
                r = _request_with_retry(
                    lambda m=method, u=url, p=payload: m(u, headers=headers, json=p, timeout=60))
                body = r.text[:2000]
                new_ext = ""
                try:
                    j = r.json()
                    if isinstance(j, dict):
                        new_ext = _id(_pluck(j, "id"))
                except Exception:
                    pass
                if action == "create" and new_ext:
                    a.external_id = new_ext
                a.push_state, a.push_action = "pushed", ""
                a.push_diff, a.push_error = "", ""
                a.synced_at = datetime.utcnow()
                item["detail"] = f"HTTP {r.status_code}"
                res["ok"] += 1
                db.add(AssignmentPush(assignment_id=a.id, action=action, dry_run=False,
                                      endpoint=url, payload=json.dumps(payload), status="ok",
                                      http_status=r.status_code, response=body,
                                      external_id=new_ext, pushed_by=pushed_by))
            except httpx.HTTPStatusError as e:
                code = e.response.status_code if e.response is not None else 0
                detail = (e.response.text[:2000] if e.response is not None else str(e))
                a.push_state, a.push_error = "error", f"HTTP {code}: {detail[:500]}"
                item["ok"], item["detail"] = False, f"HTTP {code}"
                res["failed"] += 1
                db.add(AssignmentPush(assignment_id=a.id, action=action, dry_run=False,
                                      endpoint=url, payload=json.dumps(payload), status="error",
                                      http_status=code, response=detail, pushed_by=pushed_by))
            except Exception as e:  # noqa: BLE001 — one bad row must not kill the batch
                a.push_state, a.push_error = "error", f"{type(e).__name__}: {e}"
                item["ok"], item["detail"] = False, a.push_error
                res["failed"] += 1
                db.add(AssignmentPush(assignment_id=a.id, action=action, dry_run=False,
                                      endpoint=url, payload=json.dumps(payload), status="error",
                                      response=str(e)[:2000], pushed_by=pushed_by))
            res["items"].append(item)
    finally:
        if client is not None:
            client.close()
        db.commit()
    return res


# --------------------------------------------------------------------------- #
# Convenience for the UI / scheduled pull
# --------------------------------------------------------------------------- #
def default_window(weeks_back: int = 2, weeks_ahead: int = 12) -> tuple[date, date]:
    """The planning window PMs actually care about: a little history, a lot of
    look-ahead (manpower planning is a forward-looking exercise)."""
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    return monday - timedelta(weeks=weeks_back), monday + timedelta(weeks=weeks_ahead)
