"""Phase 2 Notion writes: Local Path / Local Folder only.

Takes the ``set_local`` actions of a plan and sends them, one PATCH per
page, through a NotionClient whose WritePolicy allows nothing else. Each
write is logged in the journal right after Notion accepts it.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from .config import Config
from .model import Action, Plan
from .notion import NotionClient, local_props_body

WOULD_SEND, SENT, FAILED = "would send", "sent", "failed"


def apply_local(plan: Plan, cfg: Config, client: Optional[NotionClient], apply: bool = False,
                now: Optional[datetime] = None) -> List[Tuple[Action, str, str]]:
    now = now or datetime.now().astimezone()
    n = cfg.notion
    out: List[Tuple[Action, str, str]] = []
    started = False
    for a in (x for x in plan.actions if x.code == "set_local"):
        if not apply:
            out.append((a, WOULD_SEND, ""))
            continue
        body = local_props_body(cfg, a.payload.get(n.prop_local_path), a.payload.get(n.prop_local_folder))
        try:
            client.request("PATCH", f"pages/{a.notion_id}", body)
        except Exception as exc:  # report and continue; nothing is retried blindly
            out.append((a, FAILED, str(exc)[:200]))
            continue
        out.append((a, SENT, ""))
        if cfg.journal_path:
            p = Path(cfg.journal_path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as fh:
                if not started:
                    fh.write(f"\n## {now:%Y-%m-%d %H:%M}: ossync set-local (Notion: Local Path / Local Folder)\n")
                    started = True
                fh.write(f"NOTION SET {a.title[len('Notion '):]}\n")
    return out


def apply_text(results: List[Tuple[Action, str, str]], applied: bool) -> str:
    head = "ossync set-local: " + ("APPLIED" if applied else "dry run (nothing sent; add --apply to send)")
    lines = [head, ""]
    for status in (SENT, WOULD_SEND, FAILED):
        group = [(a, err) for a, s, err in results if s == status]
        if group:
            lines.append(f"{status.capitalize()} ({len(group)})")
            lines += [f"  - {a.title}" + (f"   [{err}]" if err else "") for a, err in group]
            lines.append("")
    if not results:
        lines.append("Notion is already up to date.")
    return "\n".join(lines).rstrip() + "\n"
