"""Low-level readers: turn a CSV or XLSX file into a list of dict rows,
plus tolerant date / number parsing used across all importers."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook


def read_rows(path: str | Path, sheet: str | None = None) -> list[dict]:
    """Return list of {header: value} dicts from a .csv/.xlsx/.xlsm file.

    First non-empty row is treated as the header. Header names are stripped.
    """
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm", ".xltx"):
        return _read_xlsx(path, sheet)
    return _read_csv(path)


def _read_csv(path: Path) -> list[dict]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        sample = f.read()
    # sniff delimiter, fall back to comma
    try:
        dialect = csv.Sniffer().sniff(sample.splitlines()[0] if sample else ",", delimiters=",;\t|")
    except Exception:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(sample), dialect=dialect)
    rows = []
    for r in reader:
        rows.append({(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in r.items()})
    return rows


def _read_xlsx(path: Path, sheet: str | None) -> list[dict]:
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet] if sheet else wb.active
    it = ws.iter_rows(values_only=True)
    headers: list[str] = []
    for row in it:
        if row and any(c is not None and str(c).strip() for c in row):
            headers = [str(c).strip() if c is not None else "" for c in row]
            break
    rows = []
    for row in it:
        if row is None or all(c is None or str(c).strip() == "" for c in row):
            continue
        rows.append({headers[i]: row[i] for i in range(min(len(headers), len(row)))})
    wb.close()
    return rows


def parse_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%Y/%m/%d",
                "%b %d, %Y", "%d-%b-%Y", "%m-%d-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_num(value) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("$", "").replace(",", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("%", "")
    try:
        n = float(s)
    except ValueError:
        return 0.0
    return -n if neg else n


def pick(row: dict, candidates: list[str]) -> str:
    """Case-insensitive header lookup. Returns first matching value as str ('' if none)."""
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for cand in candidates:
        v = lowered.get(cand.strip().lower())
        if v is not None and str(v).strip() != "":
            return str(v).strip() if isinstance(v, str) else v
    return ""
