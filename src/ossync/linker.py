"""``ossync link``: write the .os.json marker into folders that belong to a page.

Dry run unless ``apply=True``. Rules:
  * only pairs the plan made by exact name, plus suggested pairs you approve
    by path; nothing else is ever linked;
  * a marker is created, never overwritten (O_EXCL); an existing marker
    for the same page counts as done, a different one is reported;
  * every marker written is appended to the journal at once, so a batch
    stopped halfway can still be undone by hand;
  * running it twice changes nothing the second time.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional

from .config import Config
from .model import Plan, dashed
from .scanner import read_marker

WOULD_WRITE = "would write"
WRITTEN = "written"
ALREADY = "already linked"
CONFLICT = "different marker present"
SKIPPED = "skipped"


@dataclass
class LinkItem:
    path: str
    kind: str
    notion_id: str
    notion_name: str
    how: str
    status: str = ""
    note: str = ""


@dataclass
class LinkResult:
    applied: bool
    items: List[LinkItem] = field(default_factory=list)
    journal: Optional[str] = None

    def count(self, status: str) -> int:
        return sum(i.status == status for i in self.items)


def marker_payload(item: LinkItem, now: datetime, by: str = "ossync link") -> dict:
    return {
        "notion_page_id": dashed(item.notion_id),
        "kind": item.kind,
        "notion_url": f"https://www.notion.so/{item.notion_id}",
        "linked_at": now.isoformat(timespec="seconds"),
        "linked_by": by,
    }


def write_marker(folder: Path, item: LinkItem, cfg: Config, now: datetime, by: str = "ossync link") -> bool:
    """Create the marker; never overwrite one. False if a marker is already there."""
    data = json.dumps(marker_payload(item, now, by), ensure_ascii=False, indent=2) + "\n"
    try:
        fd = os.open(folder / cfg.marker_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return True


def _inside(child: Path, root: Path) -> bool:
    try:
        child.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def link(plan: Plan, cfg: Config, apply: bool = False, only: Iterable[str] = (),
         approve: Iterable[str] = (), now: Optional[datetime] = None) -> LinkResult:
    now = now or datetime.now().astimezone()
    only_set = {p.strip("/") for p in only}
    approve_set = {p.strip("/") for p in approve}
    root = Path(cfg.root)
    res = LinkResult(applied=apply, journal=str(cfg.journal_path) if cfg.journal_path else None)
    journal_started = False

    for pair in plan.pairs:
        if only_set and pair.path not in only_set:
            continue
        item = LinkItem(pair.path, pair.kind, pair.notion_id, pair.notion_name, pair.how)
        res.items.append(item)
        if pair.how == "marker":
            item.status = ALREADY
            continue
        if pair.how == "suggested" and pair.path not in approve_set:
            item.status = SKIPPED
            item.note = "close name only; pass --approve with this path to link it"
            continue

        folder = root / pair.path
        if folder.is_symlink() or not folder.is_dir() or not _inside(folder, root):
            item.status = SKIPPED
            item.note = "folder not found (or a link) at link time"
            continue
        existing = read_marker(folder, cfg)
        if existing is not None:
            if existing.notion_page_id == pair.notion_id:
                item.status = ALREADY
            else:
                item.status = CONFLICT
                item.note = f"{cfg.marker_name} points to {existing.notion_page_id or existing.error}; left untouched"
            continue
        if not apply:
            item.status = WOULD_WRITE
            continue

        if cfg.journal_path and not journal_started:
            _journal(cfg.journal_path, f"\n## {now:%Y-%m-%d %H:%M}: ossync link (markers)\n")
            journal_started = True
        if not write_marker(folder, item, cfg, now):
            item.status = CONFLICT
            item.note = "a marker appeared while linking; left untouched"
            continue
        item.status = WRITTEN
        if cfg.journal_path:
            _journal(cfg.journal_path,
                     f"MARKER {pair.path}/{cfg.marker_name} -> {dashed(pair.notion_id)} ({pair.notion_name})\n")
    return res


def _journal(path: Path, line: str) -> None:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)


def link_text(res: LinkResult) -> str:
    head = "ossync link: " + ("APPLIED" if res.applied else "dry run (nothing written; add --apply to write)")
    lines = [head, ""]
    order = (WRITTEN, WOULD_WRITE, ALREADY, CONFLICT, SKIPPED)
    for status in order:
        items = [i for i in res.items if i.status == status]
        if not items:
            continue
        lines.append(f"{status.capitalize()} ({len(items)})")
        for i in items:
            lines.append(f"  - {i.path}  ->  {i.notion_name}" + (f"   [{i.note}]" if i.note else ""))
        lines.append("")
    if res.applied and res.count(WRITTEN):
        lines.append(f"Journal: {res.journal}" if res.journal else "Journal: off (no journal_path set)")
    if not res.items:
        lines.append("Nothing to link.")
    return "\n".join(lines).rstrip() + "\n"
