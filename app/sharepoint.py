"""Save LEM packages + invoice backup into the synced SharePoint project folder.

The IPH 'Mechanical - Documents' library syncs to the local filesystem, so the
app just writes files into the project's folder and OneDrive syncs them up.

Config (first that resolves wins):
  * env TM_SP_ROOT
  * data/sharepoint_config.json  -> {"root": "..."}
  * default: %USERPROFILE%\\Interior Plumbing & Heating LTD\\Mechanical - Documents
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from .database import DATA_DIR

_CFG = DATA_DIR / "sharepoint_config.json"
# where LEMs land inside a project folder
LEM_SUBPATH = ("1 Contract and Progressing", "T&M LEMs")


def mechanical_root() -> Path | None:
    root = os.environ.get("TM_SP_ROOT", "")
    if not root and _CFG.exists():
        try:
            root = json.loads(_CFG.read_text(encoding="utf-8")).get("root", "")
        except Exception:
            root = ""
    if not root:
        root = str(Path(os.path.expanduser("~")) / "Interior Plumbing & Heating LTD" / "Mechanical - Documents")
    p = Path(root)
    return p if p.exists() else None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def find_project_folder(tokens: list[str], max_depth: int = 3) -> str | None:
    """Search the synced library for a folder whose name contains a project token."""
    root = mechanical_root()
    if not root:
        return None
    toks = [_norm(t) for t in tokens if t and len(_norm(t)) >= 4]
    if not toks:
        return None
    base = len(root.parts)
    for dirpath, dirnames, _files in os.walk(root):
        depth = len(Path(dirpath).parts) - base
        if depth >= max_depth:
            dirnames[:] = []
            continue
        for d in list(dirnames):
            n = _norm(d)
            if any(t in n for t in toks):
                return str(Path(dirpath) / d)
    return None


def resolve_folder(project) -> str | None:
    """Return the project's folder (cached on the project, else auto-matched)."""
    if project.folder_path and Path(project.folder_path).exists():
        return project.folder_path
    return find_project_folder([project.spectrum_job, project.number, project.name])


def save_package(project, ticket, package_bytes: bytes, package_name: str,
                 attachments: list[dict]) -> dict:
    """Write the merged package PDF + raw backup files into the project's T&M LEMs
    folder. Returns {ok, path, folder, error}."""
    folder = resolve_folder(project)
    if not folder:
        return {"ok": False, "error": "project_folder_not_found",
                "root": str(mechanical_root() or "(sync root not found)")}
    ticket_dir = Path(folder).joinpath(*LEM_SUBPATH, _safe(ticket.ticket_number or "ticket"))
    ticket_dir.mkdir(parents=True, exist_ok=True)
    pkg_path = ticket_dir / package_name
    pkg_path.write_bytes(package_bytes)
    # copy raw backup files alongside (so the originals are in the folder too)
    if attachments:
        bdir = ticket_dir / "backup"
        bdir.mkdir(exist_ok=True)
        for a in attachments:
            src = a.get("path", "")
            if src and Path(src).exists():
                name = _safe(f"{a.get('reference') or a.get('vendor') or 'doc'}_{a.get('filename')}")
                try:
                    shutil.copyfile(src, bdir / name)
                except Exception:
                    pass
    return {"ok": True, "path": str(pkg_path), "folder": str(ticket_dir)}


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", str(name)).strip() or "file"
