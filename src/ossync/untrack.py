"""Not Tracked folders: write the empty .os-ignore marker into a folder (one click in the menu bar).

Only folders inside the root; never an Area, Projects/, Topics/, Library/ or
_Archived/ folder itself, and never a folder linked to Notion (it has a
.os.json marker). Nothing is overwritten. Logged in the journal; undo = delete
the .os-ignore file.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import Config
from .names import nfc


class UntrackError(RuntimeError):
    pass


def _rel(cfg: Config, path: str) -> str:
    root = Path(cfg.root).expanduser().resolve()
    p = Path(path).expanduser()
    p = (p if p.is_absolute() else root / p)
    try:
        rel = p.resolve().relative_to(root)
    except ValueError:
        raise UntrackError(f"'{path}' is not inside {root}")
    if not rel.parts:
        raise UntrackError("the root folder itself can't be untracked")
    return rel.as_posix()


def untrack(cfg: Config, path: str, apply: bool = True, now: Optional[datetime] = None) -> str:
    """Mark the folder as Not Tracked. Returns its path relative to the root."""
    rel = _rel(cfg, path)
    root = Path(cfg.root).expanduser().resolve()
    p = root / rel
    if p.is_symlink() or not p.is_dir():
        raise UntrackError(f"'{rel}' is not a folder")
    parts = [nfc(x) for x in Path(rel).parts]
    areas = {nfc(a) for a in cfg.area_map}
    grammar = {nfc(cfg.projects_dir), nfc(cfg.topics_dir), nfc(cfg.library_dir), nfc(cfg.archived_dir)}
    if len(parts) == 1 and parts[0] in areas:
        raise UntrackError(f"'{rel}' is an Area folder")
    if parts[-1] in grammar and len(parts) <= 3:
        raise UntrackError(f"'{rel}' is part of the folder structure")
    if (p / cfg.marker_name).exists():
        raise UntrackError(f"'{rel}' is linked to Notion ({cfg.marker_name}); unlink it first")
    marker = p / cfg.untracked_marker
    if marker.exists():
        return rel
    if apply:
        with open(marker, "x", encoding="utf-8"):
            pass
        if cfg.journal_path:
            j = Path(cfg.journal_path).expanduser()
            j.parent.mkdir(parents=True, exist_ok=True)
            with open(j, "a", encoding="utf-8") as fh:
                fh.write(f"\n## {(now or datetime.now().astimezone()):%Y-%m-%d %H:%M}: ossync untrack\n"
                         f"UNTRACK {rel}/{cfg.untracked_marker} (undo: delete that file)\n")
    return rel
