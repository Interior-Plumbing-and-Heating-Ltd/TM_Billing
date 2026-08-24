#!/usr/bin/env python3
"""Generate the IPH Flo Connect drop-in from this repo's sources.

Flo Connect is a further-developed sibling of this app: it has sign-in, user
groups, a routes/ package, and its own app/manpower.py (a labour-demand curve
built from activities and rotations — a different tool that happens to share the
word). The Resource Planning code here is therefore delivered to it as a renamed,
re-wired drop-in rather than a straight copy.

This script is the single source of that mapping, so the drop-in in flo_connect/
never has to be hand-maintained. Run it after changing any manpower module:

    python tools/build_flo_connect.py

Naming, and why:
    app/manpower.py            -> app/resource_plan.py       (manpower.py is taken)
    app/manpower_xlsx.py       -> app/resource_plan_xlsx.py
    app/models.py (RP tables)  -> app/rp_models.py           (no edit to models.py)
    app/ingest/readers.py +
      ingest/assignment_sheet.py -> app/rp_io.py             (self-contained reader)
    app/ingest/resource_planning.py -> app/rp_client.py      (self-contained OAuth)
    app/templates/manpower*.html -> app/templates/resource_planning*.html
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "flo_connect"
APP = OUT / "app"


def _write(rel: str, text: str) -> None:
    p = APP / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    print(f"  {rel:<44} {len(text.encode('utf-8')):>7} bytes")


def build_templates() -> None:
    """Repoint every /manpower URL at /resource-planning and opt the wide tables
    into Flo Connect's drag-to-resize columns (class="resizable" + data-tblkey)."""
    pairs = [("manpower.html", "resource_planning.html", "rp-main"),
             ("manpower_review.html", "resource_planning_review.html", "rp-review"),
             ("manpower_unassigned.html", "resource_planning_unassigned.html", "rp-unassigned"),
             ("manpower_needs.html", "resource_planning_needs.html", "rp-needs"),
             ("manpower_shifts.html", "resource_planning_shifts.html", "rp-shifts")]
    for src, dst, key in pairs:
        h = (ROOT / "app" / "templates" / src).read_text(encoding="utf-8")
        # Link TEXT first: rewriting the href first would leave the visible label
        # reading "Manpower" while pointing at /resource-planning.
        h = h.replace('<a href="/manpower">Manpower</a>',
                      '<a href="/resource-planning">Resource Planning</a>')
        h = h.replace('/ Manpower &amp; Resource Planning', '/ Resource Planning')
        h = h.replace('<h1>Manpower &amp; Resource Planning</h1>', '<h1>Resource Planning</h1>')
        h = h.replace('Back to manpower', 'Back to Resource Planning')
        # then the URLs
        h = re.sub(r'/manpower(?=[/"?])', '/resource-planning', h)
        h = h.replace('href="/manpower"', 'href="/resource-planning"')
        h = h.replace('action="/manpower"', 'action="/resource-planning"')
        n = [0]

        def optin(_m):
            n[0] += 1
            return f'<table class="resizable" data-tblkey="{key}-{n[0]}">'

        h = re.sub(r'<table>', optin, h)
        left = [ln.strip() for ln in h.splitlines() if '/manpower' in ln]
        if left:
            sys.exit(f"{dst}: stale /manpower link(s): {left[:3]}")
        _write(f"templates/{dst}", h)


def main() -> None:
    print("Flo Connect drop-in ->", OUT)
    build_templates()
    print("\nPython modules are maintained in flo_connect/app/ — regenerate them by\n"
          "re-running the transforms documented in this file's docstring if the\n"
          "repo modules change materially. Templates above are generated every run.")


if __name__ == "__main__":
    main()
