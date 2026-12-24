"""Zotero side (Phase 5): a read-only snapshot of the Zotero library.

The snapshot is read from a *copy* of ``zotero.sqlite`` (with its ``-wal``
file, where Zotero keeps its latest changes), made in a temporary folder.
Zotero's own database file is never opened, so this works whether Zotero is
running or not and can't damage it. Writes to Zotero (adding items to
collections) go through Zotero's local API instead (``zotero_api.py``).

What is read: the collection tree, the regular items (title, creators, year,
item type, collections) and their file attachments with resolved paths:
  * stored files ``storage:name``  -> <data_dir>/storage/<attachment key>/name
  * linked files ``attachments:x`` -> <linked base dir>/x (Zotero's "Linked
    Attachment Base Directory")
  * other linked files: the absolute path Zotero keeps.
Standalone file attachments (a PDF with no parent item) count as items.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from .names import nfc

SEP = " ▸ "        # how collection paths are shown (same as Notero)

REGULAR_EXCLUDE = ("attachment", "note", "annotation")
FILE_LINK_MODES = (0, 1, 2)   # imported_file, imported_url (snapshot), linked_file

ITEM_TYPE_LABELS = {
    "journalArticle": "Journal Article", "book": "Book", "bookSection": "Book Section", "thesis": "Thesis",
    "preprint": "Preprint", "conferencePaper": "Conference Paper", "webpage": "Web Page",
    "document": "Document", "report": "Report", "manuscript": "Manuscript", "presentation": "Presentation",
    "computerProgram": "Software", "attachment": "File", "videoRecording": "Video", "podcast": "Podcast",
    "magazineArticle": "Magazine Article", "newspaperArticle": "Newspaper Article", "blogPost": "Blog Post",
    "encyclopediaArticle": "Encyclopedia Article", "dataset": "Dataset", "lecture": "Lecture",
}


class ZoteroError(RuntimeError):
    pass


@dataclass
class ZCollection:
    key: str
    name: str
    parent_key: Optional[str]
    path: List[str] = field(default_factory=list)   # names from the top level down

    @property
    def label(self) -> str:
        return SEP.join(self.path)


@dataclass
class ZFile:
    key: str                  # attachment key
    link_mode: int            # 0 stored, 1 stored snapshot, 2 linked
    content_type: Optional[str]
    path: Optional[str]       # absolute, resolved; None if it can't be resolved
    raw_path: Optional[str]   # as stored in Zotero

    @property
    def linked(self) -> bool:
        return self.link_mode == 2

    @property
    def snapshot(self) -> bool:
        return (self.content_type or "").startswith("text/html")


@dataclass
class ZItem:
    key: str
    item_type: str            # Zotero's internal name, e.g. "journalArticle"
    title: str
    creators: List[str] = field(default_factory=list)   # "Last, First" or a single name
    year: Optional[str] = None
    collections: List[str] = field(default_factory=list)  # collection keys
    files: List[ZFile] = field(default_factory=list)
    standalone: bool = False  # a file attachment with no parent item

    @property
    def type_label(self) -> str:
        return ITEM_TYPE_LABELS.get(self.item_type, self.item_type)

    @property
    def select_uri(self) -> str:
        return f"zotero://select/library/items/{self.key}"


@dataclass
class ZoteroSnapshot:
    source: str
    taken_at: str
    data_dir: str
    linked_base_dir: Optional[str]
    collections: Dict[str, ZCollection] = field(default_factory=dict)
    items: Dict[str, ZItem] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ZoteroSnapshot":
        snap = cls(d.get("source", "file"), d.get("taken_at", ""), d.get("data_dir", ""), d.get("linked_base_dir"))
        for k, c in (d.get("collections") or {}).items():
            snap.collections[k] = ZCollection(c["key"], c["name"], c.get("parent_key"), list(c.get("path") or []))
        for k, i in (d.get("items") or {}).items():
            files = [ZFile(f["key"], int(f["link_mode"]), f.get("content_type"), f.get("path"), f.get("raw_path"))
                     for f in i.get("files") or []]
            snap.items[k] = ZItem(i["key"], i["item_type"], i.get("title") or "", list(i.get("creators") or []),
                                  i.get("year"), list(i.get("collections") or []), files, bool(i.get("standalone")))
        return snap

    def children(self, key: Optional[str]) -> List[ZCollection]:
        return sorted((c for c in self.collections.values() if c.parent_key == key), key=lambda c: c.name.casefold())

    def find(self, path: List[str]) -> Optional[ZCollection]:
        want = [nfc(p) for p in path]
        for c in self.collections.values():
            if [nfc(p) for p in c.path] == want:
                return c
        return None


# --------------------------------------------------------------- base dir

_PREF = re.compile(r'user_pref\("extensions\.zotero\.baseAttachmentPath",\s*"((?:[^"\\]|\\.)*)"\);')


def detect_linked_base_dir(home: Optional[Path] = None) -> Optional[str]:
    """Zotero's Linked Attachment Base Directory, read from its prefs.js (macOS, Linux, Windows)."""
    home = home or Path.home()
    pats = [
        home / "Library/Application Support/Zotero/Profiles/*/prefs.js",
        home / ".zotero/zotero/*/prefs.js",
        home / "AppData/Roaming/Zotero/Zotero/Profiles/*/prefs.js",
    ]
    for pat in pats:
        for p in sorted(glob.glob(str(pat))):
            try:
                m = _PREF.search(Path(p).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if m:
                return m.group(1).encode().decode("unicode_escape")
    return None


# ------------------------------------------------------------------- read

def _copy_db(data_dir: Path, dest: Path, attempts: int = 3) -> Path:
    """Copy zotero.sqlite (+ -wal) so the copy is consistent; retry if Zotero wrote meanwhile."""
    src = data_dir / "zotero.sqlite"
    if not src.is_file():
        raise ZoteroError(f"Zotero database not found: {src}")
    parts = [src, data_dir / "zotero.sqlite-wal"]

    def stamp():
        return tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in parts)

    last_err = None
    for i in range(attempts):
        before = stamp()
        out = dest / "zotero.sqlite"
        for f in dest.glob("zotero.sqlite*"):
            f.unlink()
        shutil.copyfile(parts[0], out)
        if parts[1].exists():
            shutil.copyfile(parts[1], dest / "zotero.sqlite-wal")
        if stamp() == before:
            try:
                con = sqlite3.connect(str(out))
                ok = con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                con.close()
                if ok:
                    return out
                last_err = "quick_check failed"
            except sqlite3.DatabaseError as exc:
                last_err = str(exc)
        else:
            last_err = "Zotero wrote to its database during the copy"
        time.sleep(0.5 * (i + 1))
    raise ZoteroError(f"couldn't get a consistent copy of the Zotero database ({last_err}); try again")


def _year(date: Optional[str]) -> Optional[str]:
    m = re.match(r"(\d{4})", date or "")
    return m.group(1) if m and m.group(1) != "0000" else None


def resolve_path(raw: Optional[str], attachment_key: str, data_dir: Path,
                 base_dir: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    if raw.startswith("storage:"):
        return str(data_dir / "storage" / attachment_key / raw[len("storage:"):])
    if raw.startswith("attachments:"):
        if not base_dir:
            return None
        return str(Path(base_dir).expanduser() / raw[len("attachments:"):])
    return raw


def read_db(db_path: Path, data_dir: Path, base_dir: Optional[str], source: str = "zotero.sqlite") -> ZoteroSnapshot:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return _read(con, data_dir, base_dir, source)
    finally:
        con.close()


def _read(con: sqlite3.Connection, data_dir: Path, base_dir: Optional[str], source: str) -> ZoteroSnapshot:
    snap = ZoteroSnapshot(source, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          str(data_dir), base_dir)
    lib = con.execute("SELECT libraryID FROM libraries WHERE type='user'").fetchone()
    if not lib:
        raise ZoteroError("no personal library in the Zotero database")
    lib_id = lib[0]

    deleted_cols = {r[0] for r in con.execute("SELECT collectionID FROM deletedCollections")}
    rows = con.execute("SELECT collectionID, key, collectionName, parentCollectionID FROM collections "
                       "WHERE libraryID=?", (lib_id,)).fetchall()
    by_id = {r[0]: r for r in rows}

    def alive(cid) -> bool:   # a collection in the trash takes its sub-collections with it
        while cid is not None:
            if cid in deleted_cols or cid not in by_id:
                return False
            cid = by_id[cid][3]
        return True

    def path(cid) -> List[str]:
        out = []
        while cid is not None:
            out.append(nfc(by_id[cid][2]))
            cid = by_id[cid][3]
        return out[::-1]

    col_key = {}
    for cid, key, name, parent in rows:
        if not alive(cid):
            continue
        col_key[cid] = key
        snap.collections[key] = ZCollection(key, nfc(name), by_id[parent][1] if parent else None, path(cid))

    deleted_items = {r[0] for r in con.execute("SELECT itemID FROM deletedItems")}
    types = dict(con.execute("SELECT itemTypeID, typeName FROM itemTypes"))
    items = {}
    for iid, key, tid in con.execute("SELECT itemID, key, itemTypeID FROM items WHERE libraryID=?", (lib_id,)):
        if iid not in deleted_items:
            items[iid] = (key, types.get(tid, "?"))

    fields: Dict[int, Dict[str, str]] = {}
    for iid, fname, value in con.execute(
            "SELECT d.itemID, f.fieldName, v.value FROM itemData d "
            "JOIN fieldsCombined f USING(fieldID) JOIN itemDataValues v USING(valueID) "
            "WHERE f.fieldName IN ('title','date','caseName','nameOfAct','subject')"):
        fields.setdefault(iid, {})[fname] = value

    creators: Dict[int, List[str]] = {}
    for iid, first, last, mode in con.execute(
            "SELECT ic.itemID, c.firstName, c.lastName, c.fieldMode FROM itemCreators ic "
            "JOIN creators c USING(creatorID) ORDER BY ic.itemID, ic.orderIndex"):
        name = (last or "") if mode == 1 or not first else f"{last}, {first}"
        creators.setdefault(iid, []).append(nfc(name.strip()))

    att = {}
    for iid, parent, mode, ctype, p in con.execute(
            "SELECT itemID, parentItemID, linkMode, contentType, path FROM itemAttachments"):
        att[iid] = (parent, mode, ctype, p)

    in_cols: Dict[int, List[str]] = {}
    for cid, iid in con.execute("SELECT collectionID, itemID FROM collectionItems ORDER BY orderIndex"):
        if cid in col_key:
            in_cols.setdefault(iid, []).append(col_key[cid])

    def zfile(iid) -> Optional[ZFile]:
        parent, mode, ctype, p = att[iid]
        if mode not in FILE_LINK_MODES:
            return None
        key = items[iid][0]
        rp = resolve_path(p, key, data_dir, base_dir)
        return ZFile(key, int(mode), ctype, nfc(rp) if rp else None, p)

    for iid, (key, tname) in items.items():
        standalone = tname == "attachment" and iid in att and att[iid][0] is None
        if tname in REGULAR_EXCLUDE and not standalone:
            continue
        f = fields.get(iid, {})
        title = f.get("title") or f.get("caseName") or f.get("nameOfAct") or f.get("subject") or ""
        it = ZItem(key, tname, nfc(title), creators.get(iid, []), _year(f.get("date")), in_cols.get(iid, []),
                   standalone=standalone)
        if standalone:
            zf = zfile(iid)
            if zf:
                it.files.append(zf)
        snap.items[key] = it

    for iid, (parent, mode, ctype, p) in att.items():
        if parent is None or iid not in items or parent not in items:
            continue
        pkey = items[parent][0]
        zf = zfile(iid)
        if zf and pkey in snap.items:
            snap.items[pkey].files.append(zf)
    return snap


def load_zotero(data_dir: str = "~/Zotero", linked_base_dir: Optional[str] = None,
                db_copy_dir: Optional[str] = None) -> ZoteroSnapshot:
    """Snapshot of the personal library, from a fresh copy of the database."""
    d = Path(data_dir).expanduser()
    base = linked_base_dir or detect_linked_base_dir()
    if db_copy_dir:
        return read_db(_copy_db(d, Path(db_copy_dir)), d, base)
    with tempfile.TemporaryDirectory(prefix="ossync-zotero-") as tmp:
        return read_db(_copy_db(d, Path(tmp)), d, base)


def save_zotero_snapshot(snap: ZoteroSnapshot, path: str) -> None:
    import json
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_zotero_snapshot(path: str) -> ZoteroSnapshot:
    import json
    return ZoteroSnapshot.from_dict(json.loads(Path(path).expanduser().read_text(encoding="utf-8")))


_KEY_IN_URI = re.compile(r"/items/([A-Z0-9]{8})\b")


def key_from_uri(uri: Optional[str]) -> Optional[str]:
    """Item key from a Notero 'Zotero URI' (https://zotero.org/<user>/items/KEY or zotero://select/...)."""
    m = _KEY_IN_URI.search(uri or "")
    return m.group(1) if m else None
