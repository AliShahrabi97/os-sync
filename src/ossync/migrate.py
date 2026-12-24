"""Phase 5: ``ossync zotero-migrate``: file Zotero items into collections that mirror the Desktop.

Only additions: new collections are created, items are added to them, a tag
may be added. Old collections are left as they are, so you can compare and
then delete them yourself in Zotero (deleting a collection never deletes its
items). Items that end up in no collection appear in Zotero's "Unfiled Items",
which is the Inbox.

Where each item goes comes from two sources, both shown in the dry run:
  1. Notion: the Library page's Projects and Topics (only pages that have a
     linked folder). An Area counts only when the reading has no Project and
     no Topic (otherwise the automations inferred it): then it goes to the
     <Area> collection, unless a rule files it somewhere.
  2. Rules (a JSON file, see ``zotero-migration.json``): old collection ->
     a Project/Topic folder, or "Inbox"; optionally only items whose title
     contains some text; sub-collections "keep" (mirrored under the target),
     "merge" (into the target) or "skip" (they have their own rules); an
     optional tag; an optional item-type check (e.g. Book) that is reported.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .config import Config
from .model import FsSnapshot, NotionSnapshot
from .names import nfc
from .zotero import SEP, ZoteroSnapshot

INBOX = "Inbox"


@dataclass
class Rule:
    source: List[str]                 # old collection path
    to: str                           # folder rel path ("Academia/Projects/X") or "Inbox"
    subcollections: str = "skip"      # keep | merge | skip
    title_contains: Optional[str] = None
    tag: Optional[str] = None
    expect_type: Optional[str] = None  # Zotero item type expected, e.g. "book" (reported, not changed)
    note: str = ""


@dataclass
class Placement:
    path: Tuple[str, ...]
    sources: List[str] = field(default_factory=list)


@dataclass
class MigrationPlan:
    placements: Dict[str, Dict[Tuple[str, ...], Placement]] = field(default_factory=dict)  # item -> path -> why
    tags: Dict[str, Set[str]] = field(default_factory=dict)
    new_collections: List[Tuple[str, ...]] = field(default_factory=list)
    inbox: Dict[str, List[str]] = field(default_factory=dict)      # item -> rule labels that sent it to the Inbox
    notes: List[str] = field(default_factory=list)
    type_checks: List[str] = field(default_factory=list)

    def additions(self) -> int:
        return sum(len(v) for v in self.placements.values())


def load_rules(path: str) -> List[Rule]:
    data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    out = []
    for r in data.get("rules", []):
        src = [nfc(x.strip()) for x in r["from"].split("▸")]
        out.append(Rule(src, r["to"].strip().strip("/"), r.get("subcollections", "skip"), r.get("title_contains"),
                        r.get("tag"), r.get("expect_type"), r.get("note", "")))
        if out[-1].subcollections not in ("keep", "merge", "skip"):
            raise SystemExit(f"{path}: subcollections must be keep, merge or skip (rule from '{r['from']}')")
    return out


def plan_migration(zs: ZoteroSnapshot, fs: FsSnapshot, ns: Optional[NotionSnapshot], cfg: Config,
                   rules: List[Rule]) -> MigrationPlan:
    mp = MigrationPlan()
    folders = {nfc(f.rel_path): f for f in fs.folders}
    by_page = {f.marker.notion_page_id: f for f in fs.folders if f.marker and f.marker.notion_page_id}
    names = {}
    if ns:
        names = {p.id: p.name for p in ns.projects}
        names.update({t.id: t.name for t in ns.topics})

    def place(key: str, path: Tuple[str, ...], why: str) -> None:
        mp.placements.setdefault(key, {}).setdefault(path, Placement(path)).sources.append(why)

    # 1. Notion
    if ns:
        missing: Dict[str, int] = {}
        for li in ns.library_items:
            if li.archived or not li.zotero_key or li.zotero_key not in zs.items:
                continue
            for pid in li.projects + li.area_topics:
                if pid not in names:
                    continue                    # an Area, or a page not in the snapshot
                f = by_page.get(pid)
                if f is None:
                    missing[pid] = missing.get(pid, 0) + 1
                    continue
                place(li.zotero_key, tuple(f.rel_path.split("/")), f"Notion: {names[pid]}")
        for pid, n in sorted(missing.items(), key=lambda kv: names[kv[0]].casefold()):
            mp.notes.append(f"{n} reading(s) have '{names[pid]}' in Notion, which has no folder (archived, or "
                            "never synced): not filed for it.")

    # 2. Rules
    by_path = {tuple(nfc(p) for p in c.path): c for c in zs.collections.values()}
    children: Dict[Optional[str], List] = {}
    for c in zs.collections.values():
        children.setdefault(c.parent_key, []).append(c)

    def descendants(key):
        for ch in children.get(key, []):
            yield ch
            yield from descendants(ch.key)

    claimed: Set[Tuple[str, str]] = set()   # (collection key, item key) taken by a title rule
    for rule in sorted(rules, key=lambda r: r.title_contains is None):
        src = by_path.get(tuple(rule.source))
        label = SEP.join(rule.source)
        if src is None:
            mp.notes.append(f"Rule source '{label}' is not a collection in Zotero (deleted or renamed?): skipped.")
            continue
        if rule.to != INBOX:
            f = folders.get(nfc(rule.to))
            if f is None:
                mp.notes.append(f"Rule '{label}' -> '{rule.to}': no such Project/Topic folder: skipped.")
                continue
            base = tuple(f.rel_path.split("/"))
        else:
            base = None
        groups = [(src, base)]
        if rule.subcollections != "skip":
            for d in descendants(src.key):
                sub = tuple(d.path[len(src.path):])
                groups.append((d, (base + sub) if (base and rule.subcollections == "keep") else base))
        for coll, target in groups:
            for it in zs.items.values():
                if coll.key not in it.collections or (coll.key, it.key) in claimed:
                    continue
                if rule.title_contains and rule.title_contains.casefold() not in it.title.casefold():
                    continue
                if rule.title_contains:
                    claimed.add((coll.key, it.key))
                why = f"rule: {coll.label}"
                if target is None:
                    mp.inbox.setdefault(it.key, []).append(why)
                else:
                    place(it.key, target, why)
                if rule.tag:
                    mp.tags.setdefault(it.key, set()).add(rule.tag)
                if rule.expect_type and it.item_type != rule.expect_type:
                    mp.type_checks.append(f"'{it.title}' is a {it.type_label}, expected {rule.expect_type} "
                                          f"(from '{coll.label}')")

    # 3. Area-level readings: only an Area in Notion (no Project, no Topic), and no other
    #    place from the rules -> the <Area> collection (its files go to <Area>/Library/).
    #    An Area next to a Project/Topic was inferred by the automations: not used.
    if ns:
        area_name = {a.id: a.name for a in ns.areas}
        folder_of_area = {nfc(v): k for k, v in cfg.area_map.items()}
        for li in ns.library_items:
            if li.archived or not li.zotero_key or li.zotero_key not in zs.items or li.projects:
                continue
            if not li.area_topics or any(x not in area_name for x in li.area_topics):
                continue
            if mp.placements.get(li.zotero_key):
                continue
            for aid in li.area_topics:
                folder = folder_of_area.get(nfc(area_name[aid]))
                if folder:
                    place(li.zotero_key, (folder,), f"Notion: only the Area {area_name[aid]}")

    # Drop what is already done; list the collections to create (parents first).
    existing = {tuple(nfc(p) for p in c.path): c.key for c in zs.collections.values()}
    for key in list(mp.placements):
        it = zs.items[key]
        for path in list(mp.placements[key]):
            ck = existing.get(path)
            if ck and ck in it.collections:
                del mp.placements[key][path]
        if not mp.placements[key]:
            del mp.placements[key]
    need: Set[Tuple[str, ...]] = set()
    for paths in mp.placements.values():
        for path in paths:
            for i in range(1, len(path) + 1):
                if path[:i] not in existing:
                    need.add(path[:i])
    mp.new_collections = sorted(need, key=lambda p: (len(p), [x.casefold() for x in p]))
    for key in list(mp.inbox):
        if key in mp.placements or any(existing.get(p) in zs.items[key].collections
                                       for p in existing if p and p[0] in cfg.area_map):
            del mp.inbox[key]   # it is filed somewhere after all
    return mp


def migration_text(mp: MigrationPlan, zs: ZoteroSnapshot, applied: bool = False) -> str:
    out = ["ossync zotero-migrate: " + ("APPLIED" if applied else "dry run (nothing changed; add --apply on the Mac, "
                                        "with Zotero running)"), ""]
    out.append(f"New collections ({len(mp.new_collections)})")
    out += [f"  + {SEP.join(p)}" for p in mp.new_collections] or ["  (none)"]
    out.append("")
    by_coll: Dict[Tuple[str, ...], List[Tuple[str, List[str]]]] = {}
    for key, paths in mp.placements.items():
        for path, pl in paths.items():
            by_coll.setdefault(path, []).append((zs.items[key].title or key, sorted(set(pl.sources))))
    out.append(f"Items to add ({mp.additions()} additions, {len(mp.placements)} items)")
    for path in sorted(by_coll, key=lambda p: [x.casefold() for x in p]):
        lst = sorted(by_coll[path], key=lambda x: x[0].casefold())
        out.append(f"  {SEP.join(path)} ({len(lst)})")
        for title, src in lst:
            out.append(f"    - {title[:90]}   [{'; '.join(src)}]")
    out.append("")
    if mp.tags:
        out.append(f"Tags to add ({len(mp.tags)} items)")
        for key, tags in sorted(mp.tags.items(), key=lambda kv: zs.items[kv[0]].title.casefold()):
            out.append(f"  - {zs.items[key].title[:90]}: {', '.join(sorted(tags))}")
        out.append("")
    if mp.inbox:
        out.append(f"Inbox: in no new collection; Unfiled once you delete the old collections ({len(mp.inbox)})")
        for key in sorted(mp.inbox, key=lambda k: zs.items[k].title.casefold()):
            out.append(f"  - {zs.items[key].title[:90]}   [{'; '.join(sorted(set(mp.inbox[key])))}]")
        out.append("")
    if mp.type_checks:
        out.append(f"Item type to check by hand ({len(mp.type_checks)})")
        out += [f"  - {x}" for x in mp.type_checks]
        out.append("")
    if mp.notes:
        out.append("Notes")
        out += [f"  - {x}" for x in mp.notes]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def apply_migration(mp: MigrationPlan, zs: ZoteroSnapshot, api, journal: Optional[Path],
                    now: Optional[datetime] = None, log=print) -> Tuple[int, int]:
    """Create the collections, then add items and tags. Returns (done, failed)."""
    now = now or datetime.now().astimezone()
    started = [False]

    def jot(line: str) -> None:
        if not journal:
            return
        journal.parent.mkdir(parents=True, exist_ok=True)
        with open(journal, "a", encoding="utf-8") as fh:
            if not started[0]:
                fh.write(f"\n## {now:%Y-%m-%d %H:%M}: ossync zotero-migrate\n")
                started[0] = True
            fh.write(line)

    live = api.collections()
    by_key = {c["key"]: c["data"] for c in live}

    def cpath(k):
        out = []
        while k:
            d = by_key[k]
            out.append(nfc(d["name"]))
            k = d.get("parentCollection") or None
        return tuple(out[::-1])

    path_key = {cpath(k): k for k in by_key}
    done = failed = 0
    for path in mp.new_collections:
        if path in path_key:
            continue
        parent = path_key.get(path[:-1]) if len(path) > 1 else None
        if len(path) > 1 and parent is None:
            log(f"FAILED: parent of {SEP.join(path)} missing")
            failed += 1
            continue
        try:
            path_key[path] = api.create_collection(path[-1], parent)
        except Exception as exc:
            log(f"FAILED: create {SEP.join(path)}: {exc}")
            jot(f"FAILED create collection {SEP.join(path)}: {exc}\n")
            failed += 1
            continue
        jot(f"ZOTERO COLLECTION {SEP.join(path)} ({path_key[path]}) (undo: delete it in Zotero)\n")
        log(f"created {SEP.join(path)}")
        done += 1
    keys = sorted(set(mp.placements) | set(mp.tags))
    for key in keys:
        colls = [path_key[p] for p in mp.placements.get(key, {}) if p in path_key]
        try:
            added = api.add_to(key, colls, sorted(mp.tags.get(key, ())))
        except Exception as exc:
            log(f"FAILED: {zs.items[key].title[:60]}: {exc}")
            jot(f"FAILED item {key}: {exc}\n")
            failed += 1
            continue
        if added:
            jot(f"ZOTERO ITEM {key} '{zs.items[key].title[:80]}': + {', '.join(added)} (undo: remove it from "
                "the collection)\n")
            done += 1
    return done, failed
