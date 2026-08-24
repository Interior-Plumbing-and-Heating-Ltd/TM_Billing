"""Live Procore pull (hybrid mode).

When Procore credentials are configured, PMs (and the scheduled auto-pull) can
pull timecards, equipment logs and daily logs directly instead of exporting to
Excel. Uses OAuth 2.0 client-credentials (Data Connection / DMSA service account).

Credentials come ONLY from environment variables — never from the config file,
because data/ syncs to OneDrive/SharePoint:
    PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET     (required, env only)
Non-secret settings may live in data/procore_config.json or env:
    PROCORE_BASE (default https://api.procore.com), PROCORE_COMPANY_ID
See PROCORE_SETUP.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import date, datetime

import httpx
from sqlalchemy.orm import Session

from ..database import DATA_DIR, LOCAL_DIR
from ..models import CostEntry, DailyLog, ImportBatch, PhaseCode
from . import column_maps as cm

# Procore line-item-type code -> our L/M/E/S/O cost category
_LIT_CAT = {"LA": "L", "MA": "M", "SU": "S", "ST": "S", "SC": "S",
            "EC": "E", "ER": "E", "EQ": "E", "FR": "O", "AC": "O", "PL": "O", "OT": "O"}

_CFG = DATA_DIR / "procore_config.json"           # synced (OneDrive) — non-secret only
_LOCAL_CFG = LOCAL_DIR / "procore_creds.json"      # LOCAL, non-synced — safe for the secret
_warned_file_secret = False
# module-level OAuth token cache (one token reused across feeds/projects per run)
_TOKEN = {"access_token": None, "expires_at": 0.0, "key": None}


class ProcoreNotConfigured(RuntimeError):
    pass


def _read_json(path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _clean(v) -> str:
    """Trim whitespace and any stray surrounding quotes a user may have pasted."""
    return str(v or "").strip().strip('"').strip("'").strip()


def _config() -> dict:
    """Resolve Procore settings. Priority: environment vars > local creds file
    (%LOCALAPPDATA%, NOT synced) > synced config file (non-secret only). The
    synced data/ file must never hold a secret (warned below)."""
    global _warned_file_secret
    synced = _read_json(_CFG)     # OneDrive-synced — non-secret only
    local = _read_json(_LOCAL_CFG)  # local machine — safe for the secret
    if not _warned_file_secret and (synced.get("client_secret") or synced.get("client_id")):
        _warned_file_secret = True
        print("WARNING: a Procore client_id/secret is in data/procore_config.json (OneDrive-synced) "
              "and is being IGNORED. Remove it, rotate the secret in Procore, and use the in-app "
              "Connect Procore page instead.", file=sys.stderr)
    return {
        "base": os.environ.get("PROCORE_BASE") or _clean(local.get("base")) or _clean(synced.get("base")) or "https://api.procore.com",
        "company_id": os.environ.get("PROCORE_COMPANY_ID") or _clean(local.get("company_id")) or _clean(synced.get("company_id")) or "",
        "client_id": os.environ.get("PROCORE_CLIENT_ID") or _clean(local.get("client_id")),
        "client_secret": os.environ.get("PROCORE_CLIENT_SECRET") or _clean(local.get("client_secret")),
    }


def is_configured() -> bool:
    c = _config()
    return bool(c.get("client_id") and c.get("client_secret"))


def save_credentials(base="", company_id="", client_id="", client_secret=None) -> None:
    """Save Procore settings to the LOCAL (non-synced) creds file. The secret is only
    overwritten when a new one is supplied (blank leaves the existing secret intact)."""
    cur = _read_json(_LOCAL_CFG)
    cur["base"] = _clean(base) or cur.get("base") or "https://api.procore.com"
    cur["company_id"] = _clean(company_id) or cur.get("company_id", "")
    if _clean(client_id):
        cur["client_id"] = _clean(client_id)
    if client_secret and _clean(client_secret):
        cur["client_secret"] = _clean(client_secret)
    _LOCAL_CFG.parent.mkdir(parents=True, exist_ok=True)
    _LOCAL_CFG.write_text(json.dumps(cur), encoding="utf-8")


def config_status() -> dict:
    c = _config()
    cid = c.get("client_id", "")
    if os.environ.get("PROCORE_CLIENT_SECRET"):
        source = "environment variable"
    elif _clean(_read_json(_LOCAL_CFG).get("client_secret")):
        source = "saved on this machine"
    else:
        source = "not set"
    return {"configured": is_configured(), "base": c["base"], "company_id": c["company_id"],
            "client_id_masked": ("…" + cid[-4:]) if len(cid) >= 4 else ("set" if cid else ""),
            "source": source, "local_path": str(_LOCAL_CFG)}


def test_connection() -> dict:
    """Verify the saved credentials by fetching an OAuth token and listing companies.
    Never returns or logs the secret."""
    cfg = _config()
    if not is_configured():
        return {"ok": False, "message": "No credentials saved yet — enter your Client ID and Secret above."}
    try:
        token = _get_token(cfg, force=True)
        with httpx.Client() as client:
            r = client.get(f"{cfg['base']}/rest/v1.0/companies", headers=_headers(token, cfg), timeout=30)
            r.raise_for_status()
            data = r.json()
        if isinstance(data, list):
            names = ", ".join(str(c.get("name")) for c in data[:3] if c.get("name"))
            return {"ok": True, "message": f"Connected ✓  {len(data)} Procore company account(s) visible"
                    + (f": {names}" if names else "") + "."}
        return {"ok": True, "message": "Connected ✓ (token OK)."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"Connection failed — {type(e).__name__}: {e}"}


# --------------------------------------------------------------------------- #
# HTTP with retry/backoff + cached token
# --------------------------------------------------------------------------- #
def _request_with_retry(make, tries: int = 4):
    """Call make() (returns httpx.Response); retry transient errors with backoff.
    Retries connection errors/timeouts and HTTP 429/502/503/504 (honouring
    Retry-After on 429). Raises on the final attempt."""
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
            "Procore API not configured. Set the PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET "
            "environment variables (see PROCORE_SETUP.md), or use the manual Excel drop-in."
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


def _headers(token: str, cfg: dict) -> dict:
    h = {"Authorization": f"Bearer {token}"}
    if cfg.get("company_id"):
        h["Procore-Company-Id"] = str(cfg["company_id"])
    return h


# --------------------------------------------------------------------------- #
# Public accessors — so sibling modules (e.g. resource_planning) can reuse this
# module's OAuth token cache, retry policy and header/config handling instead of
# re-implementing (or reaching into) any of it.
# --------------------------------------------------------------------------- #
def config() -> dict:
    """Resolved Procore settings (base, company_id, credentials)."""
    return _config()


def get_token(force: bool = False) -> str:
    """A valid bearer token from the shared cache (refreshed when needed)."""
    return _get_token(_config(), force=force)


def auth_headers(cfg: dict | None = None) -> dict:
    """Authorization + Procore-Company-Id headers for a request."""
    cfg = cfg or _config()
    return _headers(_get_token(cfg), cfg)


def request_with_retry(make, tries: int = 4):
    """Run make() -> httpx.Response with this module's transient-error backoff."""
    return _request_with_retry(make, tries=tries)


def paged_get(client: httpx.Client, url: str, headers: dict, params: dict,
              cfg: dict | None = None) -> list:
    """Paginated GET returning a flat list (see _get)."""
    return _get(client, url, headers, params, cfg or _config())


def _get(client: httpx.Client, url: str, headers: dict, params: dict, cfg: dict) -> list:
    """Paginated GET returning a flat list. Pages until an empty/short-circuit
    response (never assumes the server honoured the requested page size), guards
    against non-array payloads, retries transient errors, and refreshes the token
    once on 401. Hard page cap prevents any runaway loop."""
    out: list = []
    page = 1
    refreshed = False
    PER = 100  # a value Procore reliably honours
    while page <= 500:
        p = dict(params, page=page, per_page=PER)
        try:
            r = _request_with_retry(lambda p=p: client.get(url, headers=headers, params=p, timeout=60))
        except httpx.HTTPStatusError as e:
            if getattr(e, "response", None) is not None and e.response.status_code == 401 and not refreshed:
                refreshed = True
                headers["Authorization"] = f"Bearer {_get_token(cfg, force=True)}"
                continue  # retry same page with a fresh token
            raise
        data = r.json()
        if isinstance(data, dict):  # unwrap a known envelope, else it's not a page of rows
            for k in ("data", "manpower_logs", "results", "items"):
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


# --------------------------------------------------------------------------- #
# Pull
# --------------------------------------------------------------------------- #
def pull(db: Session, project_id: int, procore_project_id: str, kinds: list[str],
         start: date | None = None, end: date | None = None, imported_by: str = "") -> list[ImportBatch]:
    """Pull the requested kinds ('time','equipment','dailylog') from Procore.
    Returns one ImportBatch per non-empty kind. Field mapping mirrors Procore
    v1.0 shapes; verify against your tenant's payloads on first run."""
    cfg = _config()
    token = _get_token(cfg)
    headers = _headers(token, cfg)
    base = cfg["base"]
    # These project endpoints honour PLAIN start_date/end_date (not filters[...],
    # which Procore ignores here), and manpower_logs returns nothing at all without
    # a date range — so always send one. Default wide when the caller leaves it
    # blank, and never let end_date run past today (Procore 422s on a future date).
    today = date.today()
    e_eff = min(end or today, today)
    s_eff = start or date(2015, 1, 1)
    params = {"start_date": s_eff.isoformat(), "end_date": e_eff.isoformat()}

    batches: list[ImportBatch] = []
    with httpx.Client() as client:
        if "time" in kinds:
            rows = _get(client, f"{base}/rest/v1.0/projects/{procore_project_id}/timecard_entries",
                        headers, params, cfg)
            batches.append(_ingest_time(db, project_id, rows, imported_by))
        if "equipment" in kinds:
            rows = _get(client, f"{base}/rest/v1.0/projects/{procore_project_id}/equipment_logs",
                        headers, params, cfg)
            batches.append(_ingest_equipment(db, project_id, rows, imported_by))
        if "dailylog" in kinds:
            # Daily-log sub-logs live directly under /projects/{id}/{type} (NOT under
            # a /daily_logs/ segment). Pull crew + note + delay + delivery so the LEM
            # narrative is complete. Isolate each so a sub-log tool that's off for this
            # project (404) just skips instead of killing the whole daily feed.
            combined = []
            for kind, ep in (("manpower", "manpower_logs"), ("note", "notes_logs"),
                             ("delay", "delay_logs"), ("delivery", "delivery_logs")):
                try:
                    for r in _get(client, f"{base}/rest/v1.0/projects/{procore_project_id}/{ep}",
                                  headers, params, cfg):
                        if isinstance(r, dict):
                            r["_kind"] = kind
                            combined.append(r)
                except httpx.HTTPStatusError:
                    continue
            batches.append(_ingest_dailylogs(db, project_id, combined, imported_by))
    return batches


# --------------------------------------------------------------------------- #
# Cost codes (phase codes)
# --------------------------------------------------------------------------- #
def _cat_from_lits(lits: list) -> str:
    """Map a Procore cost code's line_item_types to our single L/M/E/S/O category.
    A code can carry several types (e.g. Equipment Owned + Rental); we pick by
    priority Labour > Material > Equipment > Sub > Other. Empty -> '' (unknown)."""
    cats = []
    for t in lits or []:
        c = _LIT_CAT.get(_clean(t.get("code")).upper())
        if c:
            cats.append(c)
    for pri in ("L", "M", "E", "S", "O"):
        if pri in cats:
            return pri
    return ""


def pull_cost_codes(db: Session, project_id: int, procore_project_id: str) -> dict:
    """Pull the project's cost-code list from Procore and create PhaseCode rows.

    Cost category is inferred from each code's line_item_types (LA/MA/EC.. ->
    L/M/E/S/O). Budget cost is enriched from budget line items when Procore holds
    a budget (often $0 for T&M jobs, which is fine). Top-level divisions (codes
    without a '-') are skipped. Existing codes are left untouched; only new ones
    are added. Returns {created, skipped, total}."""
    cfg = _config()
    token = _get_token(cfg)
    headers = _headers(token, cfg)
    base = cfg["base"]

    with httpx.Client() as client:
        rows = _get(client, f"{base}/rest/v1.0/cost_codes", headers,
                    {"project_id": procore_project_id}, cfg)
        # Optional budget enrichment — never let a budget failure block the codes.
        budget: dict[str, float] = {}
        try:
            for b in _get(client, f"{base}/rest/v1.0/budget_line_items", headers,
                          {"project_id": procore_project_id}, cfg):
                cc = _clean((b.get("cost_code") or {}).get("full_code"))
                amt = _num(b.get("original_budget_amount"))
                if not amt:
                    amt = _num(b.get("revised_budget"))
                if cc:
                    budget[cc] = budget.get(cc, 0.0) + amt
        except Exception:
            pass

    existing = {p.code for p in
                db.query(PhaseCode.code).filter(PhaseCode.project_id == project_id)}
    created = skipped = 0
    for cc in rows:
        code = _clean(cc.get("full_code"))
        if not code or "-" not in code:  # skip divisions / top-level parents
            continue
        if code in existing:
            skipped += 1
            continue
        existing.add(code)
        db.add(PhaseCode(
            project_id=project_id,
            code=code,
            description=_clean(cc.get("name")),
            cost_category=_cat_from_lits(cc.get("line_item_types")) or "L",
            budget_cost=round(budget.get(code, 0.0), 2),
            billing_type="TM",
        ))
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped, "total": len(rows)}


# --------------------------------------------------------------------------- #
# Ingest helpers
# --------------------------------------------------------------------------- #
def _d(v):
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v)[:10]).date()
    except Exception:
        return None


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        try:
            return float(str(v).strip())
        except (TypeError, ValueError):
            return 0.0


def _ext(prefix: str, rid, parts: list) -> str:
    """Stable external id. Uses the Procore row id when present; otherwise a
    content hash so distinct id-less rows don't collapse onto one sentinel."""
    if rid not in (None, "", 0):
        return f"{prefix}{rid}"
    h = hashlib.md5("|".join(str(x) for x in parts).encode("utf-8", "replace")).hexdigest()[:16]
    return f"{prefix}h-{h}"


def _new_batch(db, project_id, source, kind, by):
    b = ImportBatch(project_id=project_id, source=source, kind=kind,
                    filename="(Procore API)", imported_by=by, status="ok")
    db.add(b)
    db.flush()
    return b


def _finish(db, b, made, skip, noid):
    notes = f"{made} imported, {skip} dup" + (f", {noid} no-id" if noid else "")
    b.row_count, b.skipped, b.notes = made, skip, notes
    if made == 0:
        db.delete(b)          # don't clutter import history with empty auto-pull batches
    db.commit()               # expire_on_commit=False keeps b.row_count readable after delete
    return b


def _ingest_time(db, project_id, rows, by) -> ImportBatch:
    b = _new_batch(db, project_id, "procore_time", "time", by)
    seen = {e.external_id for e in db.query(CostEntry.external_id).filter(
        CostEntry.project_id == project_id, CostEntry.source == "procore_time").all() if e.external_id}
    made = skip = 0
    for r in rows:
        cost_code = (r.get("cost_code") or {}).get("full_code", "") if isinstance(r.get("cost_code"), dict) else str(r.get("cost_code") or "")
        resource = r.get("employee_name") or (r.get("party") or {}).get("name", "")
        qty = _num(r.get("hours"))
        ext = _ext("pc-tc-", r.get("id"), [r.get("date"), cost_code, resource, qty])
        if ext in seen:
            skip += 1
            continue
        seen.add(ext)
        # Procore carries the time type in `timecard_time_type` (dict); older/other
        # shapes may use `time_type`. Read abbreviated (REG/OVE/DBL) then full name.
        tt = r.get("timecard_time_type") or r.get("time_type") or {}
        if isinstance(tt, dict):
            label = str(tt.get("abbreviated_time_type") or tt.get("time_type") or tt.get("name") or "")
        else:
            label = str(tt)
        _TT = {"reg": "ST", "regular": "ST", "regular time": "ST", "st": "ST", "straight time": "ST",
               "ove": "OT", "ot": "OT", "overtime": "OT", "over time": "OT",
               "dbl": "DT", "dt": "DT", "double": "DT", "double time": "DT", "doubletime": "DT"}
        rate_type = _TT.get(label.strip().lower(), "ST")
        # Procore carries the labour classification in `work_classification`
        # (a dict, e.g. {"abbreviation":"J1","name":"Journeyman"}), also on the
        # party. Use the full name so it matches the rate-set class; without it
        # the billing engine can't find a rate and the LEM line is blank.
        wc = r.get("work_classification") or (r.get("party") or {}).get("work_classification") or {}
        classification = (wc.get("name") or wc.get("abbreviation") or "") if isinstance(wc, dict) else str(wc or "")
        class_name = str(r.get("classification") or classification or r.get("cost_code_class") or "")
        db.add(CostEntry(
            project_id=project_id, batch_id=b.id, category="L", rate_type=rate_type,
            cost_basis="estimated", source="procore_time", work_date=_d(r.get("date")),
            phase_code=cost_code, resource=resource, class_name=class_name,
            quantity=qty, unit="hr", cost_amount=0.0, external_id=ext, billable=True,
        ))
        made += 1
    return _finish(db, b, made, skip, 0)


def _ingest_equipment(db, project_id, rows, by) -> ImportBatch:
    b = _new_batch(db, project_id, "procore_equipment", "equipment", by)
    seen = {e.external_id for e in db.query(CostEntry.external_id).filter(
        CostEntry.project_id == project_id, CostEntry.source == "procore_equipment").all() if e.external_id}
    made = skip = 0
    for r in rows:
        resource = r.get("equipment_name") or (r.get("equipment") or {}).get("name", "")
        qty = _num(r.get("hours_operated") if r.get("hours_operated") is not None else r.get("hours"))
        ext = _ext("pc-eq-", r.get("id"), [r.get("date") or r.get("log_date"), resource, qty])
        if ext in seen:
            skip += 1
            continue
        seen.add(ext)
        db.add(CostEntry(
            project_id=project_id, batch_id=b.id, category="E", cost_basis="estimated",
            source="procore_equipment", work_date=_d(r.get("date") or r.get("log_date")),
            phase_code=str(r.get("cost_code") or ""), resource=resource,
            quantity=qty, unit="hr", external_id=ext, billable=True,
        ))
        made += 1
    return _finish(db, b, made, skip, 0)


def _ingest_dailylogs(db, project_id, rows, by) -> ImportBatch:
    b = _new_batch(db, project_id, "procore_dailylog", "dailylog", by)
    seen = {d.external_id for d in db.query(DailyLog.external_id).filter(
        DailyLog.project_id == project_id, DailyLog.source == "procore_dailylog").all() if d.external_id}
    made = skip = 0
    for r in rows:
        kind = r.get("_kind", "manpower")
        author = (r.get("created_by") or {}).get("name", "") if isinstance(r.get("created_by"), dict) else str(r.get("created_by") or "")
        log_date = _d(r.get("date") or r.get("log_date"))
        loc = (r.get("location") or {}).get("name", "") if isinstance(r.get("location"), dict) else ""
        workers = 0
        if kind == "manpower":
            workers = int(_num(r.get("num_workers") if r.get("num_workers") is not None else r.get("workers")))
            hours = _num(r.get("num_hours") if r.get("num_hours") is not None else r.get("man_hours"))
            notes = r.get("notes") or r.get("comments") or ""
            # manpower logs frequently have no free-text note — compose from crew/hours
            if not notes and (workers or hours):
                notes = f"{workers} worker(s), {hours:g} hrs"
        else:
            # note / delay / delivery — the free text is in `comment` (seen on this
            # tenant), with `notes`/`description` as fallbacks. Prepend type/source.
            text = str(r.get("comment") or r.get("notes") or r.get("comments") or r.get("description") or "").strip()
            parts = []
            if kind == "delay":
                dt = r.get("delay_type")
                dt = dt.get("name") if isinstance(dt, dict) else dt
                dur = r.get("duration") or r.get("time") or r.get("hours")
                if dt:
                    parts.append(str(dt))
                if dur:
                    parts.append(f"{_num(dur):g} hr")
            elif kind == "delivery":
                frm = r.get("delivery_from") or r.get("received_from") or r.get("vendor")
                frm = frm.get("name") if isinstance(frm, dict) else frm
                if frm:
                    parts.append(f"from {frm}")
            head = " ".join(str(x) for x in parts if x)
            notes = (f"{head}: {text}" if head and text else (head or text))
            if loc:
                notes = f"[{loc}] {notes}".strip()
        ext = _ext(f"pc-dl-{kind}-", r.get("id"), [kind, log_date, author, notes[:40]])
        if ext in seen:
            skip += 1
            continue
        seen.add(ext)
        db.add(DailyLog(
            project_id=project_id, log_date=log_date, kind=kind,
            author=author, manpower=workers, notes=notes,
            source="procore_dailylog", external_id=ext,
        ))
        made += 1
    return _finish(db, b, made, skip, 0)
