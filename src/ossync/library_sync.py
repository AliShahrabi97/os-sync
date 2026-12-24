"""Phase 5: carry out the safe actions of a LibraryPlan (dry run unless ``apply``).

  * ``add_library_relation``: re-reads the reading's page, then sets
    Project / Area/Topic to (what is there now) + (what Zotero says). Only
    additions; a LibraryPolicy refuses any body that would drop a relation,
    touch another property, or write to a page outside the Library data
    sources in ``notion.allow_library_writes_to``.
  * ``write_index``: writes Library/_OS_index.md (renaming the old _index.md first) (temporary file, then rename),
    only if the file is missing or was written by the app, and only when the
    content changed.
Every change goes to the journal.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from .config import Config
from .executor import BLOCKED, DONE, FAILED, SKIPPED, WOULD, Item, SyncError, SyncResult, _Stop
from .library import LIB_ORDER, LibraryPlan, written_by_app
from .model import ASK, AUTO, FLAG, NotionSnapshot, dashed, norm_id
from .notion import NotionClient, _PAGE


class LibraryPolicy:
    """PATCH pages/<reading> with Project and/or Area/Topic relations that only grow."""

    def __init__(self, pages: Iterable[str], props: Iterable[str], targets: Iterable[str]):
        self.pages = {norm_id(p) for p in pages}
        self.props = set(props)
        self.targets = {norm_id(t) for t in targets}
        self.current: Dict[str, Dict[str, Set[str]]] = {}   # page -> prop -> ids read just before the write

    def allows(self, method: str, path: str, body: Optional[dict]) -> bool:
        m = _PAGE.fullmatch(path)
        if method.upper() != "PATCH" or not m or not isinstance(body, dict) or set(body) != {"properties"}:
            return False
        pid = norm_id(m.group(1))
        props = body["properties"]
        if pid not in self.pages or pid not in self.current or not isinstance(props, dict) or not props:
            return False
        for name, val in props.items():
            if name not in self.props or not isinstance(val, dict) or set(val) != {"relation"}:
                return False
            rel = val["relation"]
            if not isinstance(rel, list) or not all(isinstance(r, dict) and set(r) == {"id"} for r in rel):
                return False
            ids = {norm_id(r["id"]) for r in rel}
            have = self.current[pid].get(name, set())
            if not have <= ids:                     # would drop a relation
                return False
            if not (ids - have) <= self.targets:    # adds something that is not a linked page
                return False
        return True


def library_sync(plan: LibraryPlan, ns: NotionSnapshot, cfg: Config, client: Optional[NotionClient] = None,
                 apply: bool = False, codes: Iterable[str] = (), now: Optional[datetime] = None) -> SyncResult:
    return _LibExecutor(plan, ns, cfg, client, apply, set(codes), now).run()


class _LibExecutor:
    def __init__(self, plan, ns, cfg, client, apply, codes, now):
        self.plan, self.ns, self.cfg, self.client, self.apply, self.codes = plan, ns, cfg, client, apply, codes
        self.now = now or datetime.now().astimezone()
        self.root = Path(cfg.root)
        self.n = cfg.notion
        self.res = SyncResult(applied=apply, journal=str(cfg.journal_path) if cfg.journal_path else None)
        self._journal_started = False
        self.lib_ok = norm_id(self.n.library) in {norm_id(x) for x in self.n.allow_library_writes_to}
        self.policy: Optional[LibraryPolicy] = None

    def run(self) -> SyncResult:
        acts = [a for a in self.plan.actions if a.severity == AUTO and a.code in LIB_ORDER]
        if self.codes:
            acts = [a for a in acts if a.code in self.codes]
        self.res.review = [a for a in self.plan.actions if a.severity == ASK]
        self.res.flags = [a for a in self.plan.actions if a.severity == FLAG]
        if self.apply and self.lib_ok and any(a.code == "add_library_relation" for a in acts):
            self._preflight()
        for code in LIB_ORDER:
            for a in (x for x in acts if x.code == code):
                try:
                    status, note = getattr(self, "_" + code)(a)
                except _Stop as exc:
                    status, note = FAILED, str(exc)
                except Exception as exc:
                    status, note = FAILED, f"{exc.__class__.__name__}: {str(exc)[:200]}"
                if status == FAILED:
                    self._journal(f"FAILED {a.title}: {note}\n")
                self.res.items.append(Item(a, status, note))
        return self.res

    def _journal(self, line: str) -> None:
        if not (self.apply and self.cfg.journal_path):
            return
        p = Path(self.cfg.journal_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            if not self._journal_started:
                fh.write(f"\n## {self.now:%Y-%m-%d %H:%M}: ossync library\n")
                self._journal_started = True
            fh.write(line)

    def _preflight(self) -> None:
        if self.client is None:
            raise SyncError("--apply needs live Notion (a token), not a saved snapshot.")
        n = self.n
        try:
            schema = self.client.request("GET", f"data_sources/{n.library}").get("properties") or {}
        except Exception as exc:
            raise SyncError(f"can't read the Library schema: {exc}")
        for name in (n.prop_item_project, n.prop_item_area_topic):
            got = (schema.get(name) or {}).get("type")
            if got != "relation":
                raise SyncError(f"Library: property '{name}' should be relation, found {got or 'nothing'}")
        targets = {t.page_id for t in self.plan.targets.values()}
        self.policy = LibraryPolicy([i.id for i in self.ns.library_items],
                                    (n.prop_item_project, n.prop_item_area_topic), targets)
        self.client.write_policy = self.policy

    # ----------------------------------------------------------- notion

    def _add_library_relation(self, a) -> tuple:
        if not self.lib_ok:
            return BLOCKED, "the Library is not in notion.allow_library_writes_to"
        if not self.apply:
            return WOULD, ""
        n = self.n
        page = self.client.request("GET", f"pages/{a.notion_id}")
        parent = page.get("parent") or {}
        if norm_id(parent.get("data_source_id")) != norm_id(n.library):
            raise _Stop("the page is not in the Library data source; nothing changed")
        if page.get("in_trash") or page.get("archived"):
            return SKIPPED, "the reading is in the trash"
        body: Dict[str, dict] = {}
        added: List[str] = []
        cur: Dict[str, Set[str]] = {}
        for prop, key in ((n.prop_item_project, "project"), (n.prop_item_area_topic, "area_topic")):
            have = [norm_id(x) for x in self.client.relation_ids(page, prop)]
            cur[prop] = set(have)
            new = [x for x in a.payload.get(key) or [] if x not in cur[prop]]
            if new:
                body[prop] = {"relation": [{"id": dashed(x)} for x in have + new]}
                added += [f"{prop} + {dashed(x)}" for x in new]
        if not body:
            return SKIPPED, "already there"
        self.policy.current[norm_id(a.notion_id)] = cur
        self.client.request("PATCH", f"pages/{a.notion_id}", {"properties": body})
        self._journal(f"NOTION ADD Reading '{a.notion_name}' ({dashed(a.notion_id)}): {'; '.join(added)} "
                      f"(undo: remove it in Notion)\n")
        return DONE, ""

    # ----------------------------------------------------------- desktop

    def _write_index(self, a) -> tuple:
        content = self.plan.indexes.get(a.path)
        if content is None:
            raise _Stop("no content for this index")
        p = self.root / a.path
        if ".." in Path(a.path).parts or not p.parent.is_dir() or p.parent.is_symlink():
            raise _Stop(f"'{Path(a.path).parent.as_posix()}/' does not exist")
        old = None
        prev = (a.payload or {}).get("from")
        if prev:   # the app's own index under its earlier name: rename it, then update it
            q = self.root / prev
            if ".." in Path(prev).parts or q.parent != p.parent:
                raise _Stop("the old index is not beside the new one")
            if p.exists() or p.is_symlink():
                raise _Stop(f"'{p.name}' already exists; the old '{q.name}' is left as it is")
            if q.is_symlink() or not q.is_file():
                raise _Stop(f"'{q.name}' is not a plain file; left untouched")
            if not written_by_app(q.read_text(encoding="utf-8", errors="replace")):
                raise _Stop(f"'{q.name}' was not written by the app; left untouched")
            if not self.apply:
                return WOULD, f"renames {q.name}"
            os.rename(q, p)
            self._journal(f"RENAME {prev} -> {a.path} (the app's index, new name; undo: rename it back)\n")
            if p.read_text(encoding="utf-8", errors="replace") == content:
                return DONE, "renamed"
        if p.exists():
            if p.is_symlink() or not p.is_file():
                raise _Stop("not a plain file; left untouched")
            old = p.read_text(encoding="utf-8", errors="replace")
            if not written_by_app(old):
                raise _Stop("this file was not written by the app; left untouched")
            if old == content:
                return SKIPPED, "unchanged"
        if not self.apply:
            return WOULD, ""
        tmp = p.parent / f".{p.name}.ossync-tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, p)
        self._journal(f"INDEX {'updated' if old else 'written'} {a.path} (generated; safe to delete)\n")
        return DONE, ""


_LABELS = {"add_library_relation": "Readings: Project / Topic added in Notion",
           "write_index": "Library/_OS_index.md written"}


def library_text(res: SyncResult, plan: Optional[LibraryPlan] = None) -> str:
    head = "ossync library: " + ("APPLIED" if res.applied else "dry run (nothing changed; add --apply to act)")
    lines = [head, ""]
    for status in (DONE, WOULD, BLOCKED, SKIPPED, FAILED):
        group = [i for i in res.items if i.status == status]
        if not group:
            continue
        lines.append(f"{status.capitalize()} ({len(group)})")
        for code in LIB_ORDER:
            sub = [i for i in group if i.action.code == code]
            if sub:
                lines.append(f"  {_LABELS[code]} ({len(sub)})")
                for i in sub:
                    lines.append(f"    - {i.action.title}" + (f"   [{i.note}]" if i.note else ""))
                    if i.action.code == "add_library_relation" and i.action.detail:
                        lines.append(f"        {i.action.detail}")
        lines.append("")
    if not res.items:
        lines += ["Nothing to do: every safe action is done.", ""]
    if res.review:
        lines.append(f"Review list ({len(res.review)}): nothing was done for these")
        for a in res.review:
            lines.append(f"  - {a.title}")
            if a.detail:
                lines.append(f"      {a.detail}")
        lines.append("")
    if res.flags:
        lines.append(f"Flags ({len(res.flags)}): your decision; the app does nothing")
        for a in res.flags:
            lines.append(f"  - {a.title}")
            if a.detail:
                lines.append(f"      {a.detail}")
        lines.append("")
    if plan is not None:
        infos = [a for a in plan.actions if a.severity == "info"]
        if infos:
            by: Dict[str, List] = {}
            for a in infos:
                by.setdefault(a.code, []).append(a)
            lines.append(f"For the record ({len(infos)})")
            for code, lst in sorted(by.items()):
                lines.append(f"  {code} ({len(lst)})")
                lines += [f"    - {a.title}" for a in lst[:15]]
                if len(lst) > 15:
                    lines.append(f"    … and {len(lst) - 15} more")
            lines.append("")
    if res.applied and any(i.status in (DONE, FAILED) for i in res.items):
        lines.append(f"Journal: {res.journal}" if res.journal else "Journal: off (no journal_path set)")
    return "\n".join(lines).rstrip() + "\n"
