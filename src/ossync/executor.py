"""``ossync sync`` (Phase 3): carry out the safe (auto) actions of a plan.

Dry run unless ``apply=True``. Rules:
  * only ``auto`` actions run; ``ask`` actions stay in the review list and
    ``flag`` actions are only reported;
  * every precondition is checked again just before acting (the folder is
    still there, the target does not exist, the marker is the expected one);
    nothing is overwritten and nothing is deleted;
  * Notion writes go through a SyncPolicy: Local Path / Local Folder only on
    data sources in ``notion.allow_writes_to``; titles, the Area relation and
    new pages only on data sources in ``notion.allow_structure_writes_to``;
  * every change is appended to the journal as soon as it is made, so a run
    stopped halfway can be undone by hand and simply run again;
  * a page whose title, Area or folder change did not go through keeps its
    old Local Path, so the next run still knows which side changed.

Order: Area sub-folders, markers, Library/ folders, Notion titles and Areas,
new Notion pages, new folders, moves to and from _Archived/, then Local Path /
Local Folder for every page that is new, moved or changed.

``approve`` (Phase 4) carries out ONE ask action that you approved in the
review list, with the same checks, policy and journal. Only three kinds have
one obvious action and can be approved: ``rename_folder`` (rename the folder
to the new Notion title), ``link_suggested`` (write the marker for a
close-name pair) and ``area_differs`` with a target Area (set the page's Area
to the folder's). Everything else is acted on by hand.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .config import Config
from .linker import LinkItem, _inside, write_marker
from .model import ASK, AUTO, FLAG, PROJECT, Action, NotionSnapshot, Plan, dashed, norm_id
from .names import nfc
from .newpages import BadValue, describe, notion_props, project_fields, template_page
from .notion import NotionClient, SyncPolicy, local_props_body, relation_body, title_body
from .reconciler import _folder_name_problem
from .scanner import read_marker

ORDER = ("create_dir", "link", "create_library", "trim_title", "set_area", "rename_page",
         "create_page", "create_folder", "move_to_archived", "move_from_archived", "set_local")
NOTION_STRUCTURE = {"trim_title", "set_area", "rename_page", "create_page"}
HOLD_ON_FAILURE = {"rename_page", "move_to_archived", "move_from_archived"}
LOCAL_TOUCH = {"link", "create_folder", "move_to_archived", "move_from_archived", "rename_folder", "link_suggested"}
APPROVABLE = ("rename_folder", "link_suggested", "area_differs")
_STRUCT_CODES = NOTION_STRUCTURE | {"area_differs"}

WOULD, DONE, FAILED, BLOCKED, SKIPPED = "would do", "done", "failed", "blocked", "skipped"
LINKED = "Linked"
_ID = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")
DB_LABEL = {"projects": "Projects", "areas_topics": "Areas & Topics"}


class SyncError(RuntimeError):
    """A problem found before anything was changed."""


class _Stop(Exception):
    """One action can't go ahead; the others continue."""


@dataclass
class Item:
    action: Action
    status: str
    note: str = ""


@dataclass
class SyncResult:
    applied: bool
    items: List[Item] = field(default_factory=list)
    review: List[Action] = field(default_factory=list)
    flags: List[Action] = field(default_factory=list)
    journal: Optional[str] = None

    def count(self, status: str) -> int:
        return sum(i.status == status for i in self.items)


@dataclass
class _PageInfo:
    db: str
    word: str
    name: str
    local_path: Optional[str]
    local_folder: Optional[str]


def sync(plan: Plan, ns: NotionSnapshot, cfg: Config, client: Optional[NotionClient] = None,
         apply: bool = False, codes: Iterable[str] = (), now: Optional[datetime] = None,
         new_pages: Optional[Dict[str, dict]] = None, hold_new_pages: bool = False,
         paths: Iterable[str] = ()) -> SyncResult:
    """``new_pages``: the properties chosen in the panel, by folder path (newpages.load_values).
    ``hold_new_pages``: don't create pages, only show them (an automatic sync: a new page
    waits for a click). ``paths``: only the actions on these folders (one Create page click)."""
    ex = _Executor(plan, ns, cfg, client, apply, set(codes), now)
    ex.new_pages, ex.hold_new_pages, ex.only_paths = dict(new_pages or {}), hold_new_pages, {nfc(p) for p in paths}
    return ex.run()


def review_key(a: Action) -> str:
    """A short ID for a review item that stays the same from one run to the next."""
    raw = "\x00".join([a.code, a.path or "", a.notion_id or "", json.dumps(a.payload or {}, sort_keys=True)])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def approvable(a: Action) -> bool:
    """True for an ask action with one obvious action that the app may carry out."""
    if a.severity != ASK or a.code not in APPROVABLE or not (a.path and a.notion_id):
        return False
    payload = a.payload or {}
    if a.code == "rename_folder":
        name = payload.get("name") or ""
        return bool(name) and name == name.strip() and _folder_name_problem(name) is None
    if a.code == "area_differs":
        return bool(payload.get("area_id"))
    return True


def approve(plan: Plan, ns: NotionSnapshot, cfg: Config, key: str, client: Optional[NotionClient] = None,
            apply: bool = False, now: Optional[datetime] = None) -> SyncResult:
    """Carry out the review item ``key`` of a fresh plan (dry run unless ``apply``)."""
    match = [a for a in plan.actions if a.severity == ASK and review_key(a) == key]
    if not match:
        raise SyncError(f"review item {key} is not in the current plan (already resolved?)")
    if not approvable(match[0]):
        raise SyncError(f"'{match[0].title}' can't be approved from the app; act on it by hand")
    return _Executor(plan, ns, cfg, client, apply, set(), now, label="ossync approve").run_approved(match[0])


class _Executor:
    def __init__(self, plan: Plan, ns: NotionSnapshot, cfg: Config, client: Optional[NotionClient],
                 apply: bool, codes: Set[str], now: Optional[datetime], label: str = "ossync sync"):
        self.label = label
        self.plan, self.ns, self.cfg, self.client, self.apply, self.codes = plan, ns, cfg, client, apply, codes
        self.now = now or datetime.now().astimezone()
        self.root = Path(cfg.root)
        self.n = cfg.notion
        n = self.n
        struct = {norm_id(x) for x in n.allow_structure_writes_to}
        local = {norm_id(x) for x in n.allow_writes_to}
        self.struct_ok = {k for k in DB_LABEL if norm_id(getattr(n, k)) in struct}
        self.local_ok = {k for k in DB_LABEL if norm_id(getattr(n, k)) in local and (ns.local_props or {}).get(k)}
        self.pages: Dict[str, _PageInfo] = {}
        for a in ns.areas:
            self.pages[a.id] = _PageInfo("areas_topics", "Area", a.name, a.local_path, a.local_folder)
        for t in ns.topics:
            self.pages[t.id] = _PageInfo("areas_topics", "Topic", t.name, t.local_path, t.local_folder)
        for p in ns.projects:
            self.pages[p.id] = _PageInfo("projects", "Project", p.name, p.local_path, p.local_folder)
        self.area_names = {a.id: a.name for a in ns.areas}
        self.new_path: Dict[str, str] = {}
        self.held: Dict[str, str] = {}
        self.titles: Dict[str, str] = {}
        self.templates: Dict[str, Optional[dict]] = {}
        self.new_pages: Dict[str, dict] = {}
        self.hold_new_pages = False
        self.only_paths: Set[str] = set()
        self.held_pages: Set[str] = set()   # folders whose new Project waits for a click
        self.page_fields: Dict[str, dict] = {}   # Phase 7.3, from the Projects schema at preflight
        self.res = SyncResult(applied=apply, journal=str(cfg.journal_path) if cfg.journal_path else None)
        self._journal_started = False

    # ----------------------------------------------------------------- run

    def run(self) -> SyncResult:
        acts = [a for a in self.plan.actions if a.severity == AUTO and a.code in ORDER]
        if self.codes:
            acts = [a for a in acts if a.code in self.codes]
        self.held_pages = {nfc(a.path or "") for a in acts if self.hold_new_pages and a.code == "create_page"
                           and self._db_of(a) == "projects"}
        if self.only_paths:   # these folders, and what is made inside them (their Library/)
            acts = [a for a in acts if nfc(a.path or "") in self.only_paths
                    or nfc(str(Path(a.path or "").parent)) in self.only_paths]
        self.res.review = [a for a in self.plan.actions if a.severity == ASK]
        self.res.flags = [a for a in self.plan.actions if a.severity == FLAG]
        if self.apply and any(a.code in NOTION_STRUCTURE | LOCAL_TOUCH | {"set_local"} for a in acts):
            self._preflight(acts)

        for code in ORDER[:-1]:
            for a in (x for x in acts if x.code == code):
                try:
                    status, note = getattr(self, "_" + code)(a)
                except _Stop as exc:
                    status, note = FAILED, str(exc)
                except Exception as exc:  # report and continue with the other actions
                    status, note = FAILED, f"{exc.__class__.__name__}: {str(exc)[:200]}"
                if status == FAILED:
                    self._journal(f"FAILED {a.title}: {note}\n")
                self.res.items.append(Item(a, status, note))
                # Keep Local Path where it was if the change it describes did not happen,
                # so the next run still sees which side changed.
                if a.notion_id and code in HOLD_ON_FAILURE and status not in (DONE, WOULD):
                    self.held[a.notion_id] = f"{a.code} {status}"
        self._local_props(acts)
        return self.res

    def run_approved(self, a: Action) -> SyncResult:
        self.res.review = [x for x in self.plan.actions if x.severity == ASK and x is not a]
        self.res.flags = [x for x in self.plan.actions if x.severity == FLAG]
        if self.apply:
            self._preflight([a])
        method = {"rename_folder": self._rename_folder, "link_suggested": self._link,
                  "area_differs": self._set_area}[a.code]
        try:
            status, note = method(a)
        except _Stop as exc:
            status, note = FAILED, str(exc)
        except Exception as exc:
            status, note = FAILED, f"{exc.__class__.__name__}: {str(exc)[:200]}"
        if status == FAILED:
            self._journal(f"FAILED {a.title}: {note}\n")
        self.res.items.append(Item(a, status, note))
        ok = status in (DONE, WOULD)
        extra: List[Action] = []
        if a.code == "area_differs" and ok:
            self.new_path[a.notion_id] = a.path   # Local Path follows once the Area agrees
        if a.code == "link_suggested":
            # Only Local Folder = Linked. Local Path stays empty, so the next plan asks
            # which name wins (folder or Notion) instead of guessing a direction.
            self.new_path.pop(a.notion_id, None)
            info = self.pages.get(a.notion_id)
            if ok and info and info.local_folder != LINKED:
                extra.append(Action(AUTO, "set_local", f"Notion {info.word} '{info.name}': "
                                    f"{self.n.prop_local_folder} = {LINKED}", path=a.path, notion_id=a.notion_id,
                                    notion_name=info.name, payload={self.n.prop_local_folder: LINKED}))
        if not ok:
            self.new_path.pop(a.notion_id, None)
        self._local_props(extra)
        return self.res

    # ------------------------------------------------------------ helpers

    def _db_of(self, a: Action) -> str:
        if a.notion_id and a.notion_id in self.pages:
            return self.pages[a.notion_id].db
        return "projects" if a.kind == PROJECT else "areas_topics"

    def _need_struct(self, db: str) -> None:
        if db not in self.struct_ok:
            raise _Blocked(f"{DB_LABEL[db]} is not in notion.allow_structure_writes_to")

    def _journal(self, line: str) -> None:
        if not (self.apply and self.cfg.journal_path):
            return
        p = Path(self.cfg.journal_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            if not self._journal_started:
                fh.write(f"\n## {self.now:%Y-%m-%d %H:%M}: {self.label}\n")
                self._journal_started = True
            fh.write(line)

    def _path(self, rel: str) -> Path:
        p = self.root / rel
        if not _inside(p.parent, self.root) or ".." in Path(rel).parts:
            raise _Stop(f"'{rel}' is outside the root folder")
        return p

    def _mkdir(self, rel: str) -> None:
        p = self._path(rel)
        if self.apply:
            os.mkdir(p)
            self._journal(f"MKDIR {rel}/\n")

    def _ensure_parent(self, rel: str) -> None:
        """The folder that will hold ``rel`` must exist; only an _Archived/ level may be created."""
        parent = self._path(rel).parent
        if parent.is_dir():
            return
        if parent.name == self.cfg.archived_dir and parent.parent.is_dir():
            self._mkdir(Path(rel).parent.as_posix())
            return
        raise _Stop(f"'{Path(rel).parent.as_posix()}/' does not exist")

    def _send(self, method: str, path: str, body: dict) -> dict:
        if self.client is None:
            raise _Stop("no Notion connection")
        return self.client.request(method, path, body)

    # ------------------------------------------------------------ preflight

    def _preflight(self, acts: List[Action]) -> None:
        """Read each data source's schema and set the write policy, before any change."""
        if self.client is None:
            raise SyncError("--apply needs live Notion (a token), not a saved snapshot.")
        n = self.n
        needed = {self._db_of(a) for a in acts if a.code in _STRUCT_CODES} & self.struct_ok
        needed |= self.local_ok
        for db in sorted(needed):
            ds = getattr(n, db)
            try:
                schema = self.client.request("GET", f"data_sources/{ds}").get("properties") or {}
            except Exception as exc:
                raise SyncError(f"can't read the {DB_LABEL[db]} schema: {exc}")
            title = next((name for name, p in schema.items() if (p or {}).get("type") == "title"), None)
            if not title:
                raise SyncError(f"{DB_LABEL[db]} has no title property")
            self.titles[db] = title
            if db == "projects" and db in self.struct_ok and any(
                    a.code == "create_page" and self._db_of(a) == "projects" for a in acts):
                try:   # the starting values, so that only a different choice is sent
                    tpl = template_page(self.client, self.cfg)
                except Exception:
                    tpl = None
                self.page_fields = project_fields(schema, self.cfg, tpl)
            want: Dict[str, str] = {}
            if db in self.local_ok:
                want.update({n.prop_local_path: "rich_text", n.prop_local_folder: "select"})
            if db in self.struct_ok:
                want[n.prop_project_area if db == "projects" else n.prop_root_area] = "relation"
                if db == "areas_topics":
                    want[n.prop_type] = "status"
            for name, typ in want.items():
                got = (schema.get(name) or {}).get("type")
                if got != typ:
                    raise SyncError(f"{DB_LABEL[db]}: property '{name}' should be {typ}, found {got or 'nothing'}")

        props: Dict[str, Set[str]] = {}
        create_props: Dict[str, Set[str]] = {}
        for db in DB_LABEL:
            p: Set[str] = set()
            c: Set[str] = set()
            if db in self.local_ok:
                p |= {n.prop_local_path, n.prop_local_folder}
                c |= p
            if db in self.struct_ok and db in self.titles:
                area_prop = n.prop_project_area if db == "projects" else n.prop_root_area
                p |= {self.titles[db], area_prop}
                c |= {self.titles[db], area_prop} | ({n.prop_type} if db == "areas_topics" else set())
            props[db], create_props[db] = p, c
        # The chosen properties of a new Project: allowed on POST only, each value checked.
        create_values = {"projects": {f["prop"]: f for f in self.page_fields.values()}} if self.page_fields else {}
        page_db = {pid: info.db for pid, info in self.pages.items() if props.get(info.db)}
        self.client.write_policy = SyncPolicy(
            page_db, props, {db: getattr(n, db) for db in self.struct_ok}, self.area_names.keys(),
            {n.prop_project_area, n.prop_root_area}, n.prop_type, n.topic_type_value, create_props,
            create_values)

    def _template(self, db: str) -> Optional[dict]:
        if db in self.templates:
            return self.templates[db]
        n = self.n
        want = nfc((n.project_template if db == "projects" else n.topic_template) or "").strip()
        if want.lower() in ("", "none"):
            tpl = None
        elif want.lower() == "default":
            tpl = {"type": "default"}
        elif _ID.fullmatch(want):
            tpl = {"type": "template_id", "template_id": dashed(want)}
        else:
            found = self.client.templates(getattr(n, db)) if self.client else []
            match = [t for t in found if nfc(t.get("name") or "").strip() == want]
            if len(match) != 1:
                names = ", ".join(repr(t.get("name")) for t in found) or "none"
                raise _Stop(f"{len(match) or 'no'} template(s) named '{want}' in {DB_LABEL[db]} "
                            f"(templates there: {names}); nothing was created")
            tpl = {"type": "template_id", "template_id": match[0]["id"]}
        self.templates[db] = tpl
        return tpl

    # ------------------------------------------------------------ desktop

    def _create_dir(self, a: Action) -> Tuple[str, str]:
        p = self._path(a.path)
        if p.exists():
            return SKIPPED, "already exists"
        if not p.parent.is_dir():
            raise _Stop("the Area folder does not exist")
        self._mkdir(a.path)
        return (DONE if self.apply else WOULD), ""

    def _create_library(self, a: Action) -> Tuple[str, str]:
        # The Library/ of a new Project that waits for its page waits with it (7.3).
        if nfc(str(Path(a.path or "").parent)) in self.held_pages:
            return WOULD, "waits with its page"
        return self._create_dir(a)

    def _link(self, a: Action) -> Tuple[str, str]:
        folder = self._path(a.path)
        if folder.is_symlink() or not folder.is_dir():
            raise _Stop("folder not found (or a link)")
        existing = read_marker(folder, self.cfg)
        if existing is not None:
            if existing.notion_page_id != a.notion_id:
                raise _Stop(f"{self.cfg.marker_name} points to {existing.notion_page_id or existing.error}; left untouched")
            self.new_path[a.notion_id] = a.path
            return SKIPPED, "already linked"
        if self.apply:
            item = LinkItem(a.path, a.kind, a.notion_id, a.notion_name,
                            "approved" if a.code == "link_suggested" else "exact")
            if not write_marker(folder, item, self.cfg, self.now, by="ossync sync"):
                raise _Stop("a marker appeared meanwhile; left untouched")
            self._journal(f"MARKER {a.path}/{self.cfg.marker_name} -> {dashed(a.notion_id)} ({a.notion_name})\n")
        self.new_path[a.notion_id] = a.path
        return (DONE if self.apply else WOULD), ""

    def _create_folder(self, a: Action) -> Tuple[str, str]:
        p = self._path(a.path)
        if os.path.lexists(p):
            raise _Stop("a folder with this name already exists; nothing created")
        self._ensure_parent(a.path)
        if self.apply:
            self._mkdir(a.path)
            self._mkdir(f"{a.path}/{self.cfg.library_dir}")
            item = LinkItem(a.path, a.kind, a.notion_id, a.notion_name, "created")
            if not write_marker(p, item, self.cfg, self.now, by="ossync sync"):
                raise _Stop("a marker appeared meanwhile; left untouched")
            self._journal(f"MARKER {a.path}/{self.cfg.marker_name} -> {dashed(a.notion_id)} ({a.notion_name})\n")
        self.new_path[a.notion_id] = a.path
        return (DONE if self.apply else WOULD), ""

    def _move(self, a: Action) -> Tuple[str, str]:
        src, to = self._path(a.path), a.payload["to"]
        dst = self._path(to)
        if src.is_symlink() or not src.is_dir():
            raise _Stop("folder not found (or a link)")
        m = read_marker(src, self.cfg)
        if m is not None and m.notion_page_id != a.notion_id:
            raise _Stop(f"its {self.cfg.marker_name} belongs to another page; not moved")
        if os.path.lexists(dst):
            raise _Stop(f"'{to}' already exists; not moved")
        self._ensure_parent(to)
        if self.apply:
            os.rename(src, dst)
            self._journal(f"MOVE {a.path}/ -> {to}/\n")
        self.new_path[a.notion_id] = to
        return (DONE if self.apply else WOULD), f"to {to}/"

    _move_to_archived = _move
    _move_from_archived = _move

    def _rename_folder(self, a: Action) -> Tuple[str, str]:
        """Approved: rename the folder to the new Notion title (same parent folder)."""
        new = a.payload["name"]
        if not new or new != new.strip() or _folder_name_problem(new):
            raise _Stop(f"'{new}' can't be a folder name")
        src = self._path(a.path)
        to = (Path(a.path).parent / new).as_posix()
        dst = self._path(to)
        if src.is_symlink() or not src.is_dir():
            raise _Stop("folder not found (or a link)")
        m = read_marker(src, self.cfg)
        if m is None or m.notion_page_id != a.notion_id:
            raise _Stop(f"its {self.cfg.marker_name} is not this page's; not renamed")
        if os.path.lexists(dst) and not os.path.samefile(src, dst):   # samefile: case-only rename
            raise _Stop(f"'{to}' already exists; not renamed")
        if self.apply:
            os.rename(src, dst)
            self._journal(f"RENAME {a.path}/ -> {to}/ (approved; undo: rename it back)\n")
        self.new_path[a.notion_id] = to
        return (DONE if self.apply else WOULD), f"to {to}/"

    # ------------------------------------------------------------- notion

    def _patch_props(self, a: Action, props: dict, what: str) -> Tuple[str, str]:
        db = self._db_of(a)
        try:
            self._need_struct(db)
        except _Blocked as exc:
            return BLOCKED, str(exc)
        if not self.apply:
            return WOULD, ""
        self._send("PATCH", f"pages/{a.notion_id}", {"properties": props})
        info = self.pages.get(a.notion_id)
        self._journal(f"NOTION SET {info.word if info else 'Page'} '{a.notion_name}': {what}\n")
        return DONE, ""

    def _title_change(self, a: Action) -> Tuple[str, str]:
        new = a.payload["name"]
        db = self._db_of(a)
        props = title_body(self.titles.get(db, "title"), new)
        return self._patch_props(a, props, f"title '{a.notion_name}' -> '{new}' (undo: rename it back)")

    _trim_title = _title_change
    _rename_page = _title_change

    def _set_area(self, a: Action) -> Tuple[str, str]:
        db = self._db_of(a)
        prop = self.n.prop_project_area if db == "projects" else self.n.prop_root_area
        area = self.area_names.get(a.payload["area_id"], "?")
        was = "was empty" if a.code == "set_area" else "approved in the review list; undo: set it back"
        return self._patch_props(a, relation_body(prop, a.payload["area_id"]), f"{prop} = {area} ({was})")

    def _create_page(self, a: Action) -> Tuple[str, str]:
        db = self._db_of(a)
        folder = self._path(a.path)
        try:
            self._need_struct(db)
        except _Blocked as exc:
            return BLOCKED, str(exc)
        if folder.is_symlink() or not folder.is_dir():
            raise _Stop("folder not found (or a link)")
        if read_marker(folder, self.cfg) is not None:
            return SKIPPED, "the folder already has a marker"
        tpl_name = self.n.project_template if db == "projects" else self.n.topic_template
        if self.hold_new_pages and db == "projects":   # a Topic has nothing to choose: it doesn't wait
            return WOULD, "waits for your OK"
        if not self.apply:
            return WOULD, f"template: {tpl_name}"
        n = self.n
        name, area_id = a.payload["name"], a.payload["area_id"]
        chosen: Dict[str, dict] = {}
        if db == "projects" and self.new_pages.get(nfc(a.path or "")):
            try:
                chosen = notion_props(self.new_pages[nfc(a.path)], self.page_fields)
            except BadValue as exc:
                raise _Stop(f"{exc} Choose again in the panel; nothing was created.")
        tpl = self._template(db)
        props = dict(title_body(self.titles[db], name))
        props.update(chosen)
        props.update(relation_body(n.prop_project_area if db == "projects" else n.prop_root_area, area_id))
        if db == "areas_topics":
            props[n.prop_type] = {"status": {"name": n.topic_type_value}}
        if db in self.local_ok:
            props.update(local_props_body(self.cfg, a.path, LINKED)["properties"])
        body: dict = {"parent": {"type": "data_source_id", "data_source_id": getattr(n, db)}, "properties": props}
        if tpl:
            body["template"] = tpl
        page = self._send("POST", "pages", body)
        pid = norm_id(page.get("id"))
        word = "Project" if db == "projects" else "Topic"
        self._journal(f"NOTION CREATE {word} '{name}' ({dashed(pid) if pid else '?'}) in Area "
                      f"'{self.area_names.get(area_id, '?')}', template {tpl_name}"
                      + (f", {describe(chosen)}" if chosen else "") + " (undo: move the page to the trash)\n")
        if not pid:
            raise _Stop("Notion did not return the new page's ID; the next run links it by name")
        item = LinkItem(a.path, a.kind, pid, name, "created")
        if not write_marker(folder, item, self.cfg, self.now, by="ossync sync"):
            raise _Stop(f"page {dashed(pid)} created, but a marker appeared in the folder meanwhile; link it by hand")
        self._journal(f"MARKER {a.path}/{self.cfg.marker_name} -> {dashed(pid)} ({name})\n")
        return DONE, f"page {dashed(pid)}"

    # ------------------------------------------------ Local Path / Folder

    def _local_props(self, acts: List[Action]) -> None:
        n = self.n
        run_planned = not self.codes or "set_local" in self.codes
        planned = {a.notion_id: a for a in acts if a.code == "set_local"} if run_planned else {}
        for pid in sorted(set(planned) | set(self.new_path)):
            info = self.pages.get(pid)
            if info is None:
                continue
            if pid in self.new_path:
                payload: Dict[str, str] = {}
                path = self.new_path[pid]
                if path != (info.local_path or ""):
                    payload[n.prop_local_path] = path
                if info.local_folder != LINKED:
                    payload[n.prop_local_folder] = LINKED
                if not payload:
                    continue
                what = ", ".join(f"{k} = {v}" for k, v in payload.items())
                a = Action(AUTO, "set_local", f"Notion {info.word} '{info.name}': {what}",
                           path=path, notion_id=pid, notion_name=info.name, payload=payload)
            else:
                a = planned[pid]
            if pid in self.held:
                self.res.items.append(Item(a, SKIPPED, f"held: {self.held[pid]}"))
                continue
            if info.db not in self.local_ok:
                self.res.items.append(Item(a, BLOCKED, f"{DB_LABEL[info.db]} is not in notion.allow_writes_to"))
                continue
            if not self.apply:
                self.res.items.append(Item(a, WOULD))
                continue
            try:
                body = local_props_body(self.cfg, a.payload.get(n.prop_local_path), a.payload.get(n.prop_local_folder))
                self._send("PATCH", f"pages/{pid}", body)
            except Exception as exc:
                note = f"{exc.__class__.__name__}: {str(exc)[:200]}"
                self._journal(f"FAILED {a.title}: {note}\n")
                self.res.items.append(Item(a, FAILED, note))
                continue
            self._journal(f"NOTION SET {a.title[len('Notion '):]}\n")
            self.res.items.append(Item(a, DONE))


class _Blocked(Exception):
    pass


# ------------------------------------------------------------------ report

_LABELS = {
    "create_dir": "Area sub-folders", "link": "Markers (exact name)", "create_library": "Library/ folders",
    "trim_title": "Notion titles trimmed", "set_area": "Notion Areas filled in", "rename_page": "Notion titles renamed",
    "create_page": "Notion pages created", "create_folder": "Folders created",
    "move_to_archived": "Moved to _Archived/", "move_from_archived": "Moved back from _Archived/",
    "set_local": "Local Path / Local Folder",
}


def sync_text(res: SyncResult) -> str:
    head = "ossync sync: " + ("APPLIED" if res.applied else "dry run (nothing changed; add --apply to act)")
    lines = [head, ""]
    for status in (DONE, WOULD, BLOCKED, SKIPPED, FAILED):
        group = [i for i in res.items if i.status == status]
        if not group:
            continue
        lines.append(f"{status.capitalize()} ({len(group)})")
        for code in ORDER:
            sub = [i for i in group if i.action.code == code]
            if sub:
                lines.append(f"  {_LABELS[code]} ({len(sub)})")
                lines += [f"    - {i.action.title}" + (f"   [{i.note}]" if i.note else "") for i in sub]
        lines.append("")
    if not res.items:
        lines += ["Nothing to do: every safe action is done.", ""]
    if res.review:
        lines.append(f"Review list ({len(res.review)}): nothing was done for these; decide, then act by hand")
        for a in res.review:
            lines.append(f"  - {a.title}")
            if a.detail:
                lines.append(f"      {a.detail}")
        lines.append("")
    if res.flags:
        lines.append(f"Flags ({len(res.flags)}): your decision; the app does nothing")
        lines += [f"  - {a.title}" for a in res.flags]
        lines.append("")
    if res.applied and any(i.status in (DONE, FAILED) for i in res.items):
        lines.append(f"Journal: {res.journal}" if res.journal else "Journal: off (no journal_path set)")
    return "\n".join(lines).rstrip() + "\n"


def review_markdown(res: SyncResult, generated: str) -> str:
    def md(s: str) -> str:
        return (s or "").replace("|", "\\|").replace("\n", " ")
    out = [f"# Review list ({generated})", "",
           "*From `ossync sync`. Nothing was done for these. Decide, act by hand (in Finder or Notion), "
           "and the next run picks it up.*", ""]
    if res.review:
        out += ["## Ask", "", "| What | Suggestion |", "|---|---|"]
        out += [f"| {md(a.title)} | {md(a.detail)} |" for a in res.review]
        out.append("")
    if res.flags:
        out += ["## Flags", "", "| What | Detail |", "|---|---|"]
        out += [f"| {md(a.title)} | {md(a.detail)} |" for a in res.flags]
        out.append("")
    if not (res.review or res.flags):
        out.append("Nothing to review.")
    return "\n".join(out) + "\n"
