"""Notion side: a guarded API client and the snapshot builder.

Reads are always allowed: GET requests and the POST that *queries* a data
source. Everything else raises ReadOnlyViolation before a byte leaves the
machine, unless a write policy allows that exact call.

Phase 2 (WritePolicy): PATCH pages/<id> setting only Local Path and/or Local
Folder, on pages of data sources listed in ``notion.allow_writes_to``.

Phase 3 (SyncPolicy) adds, only for data sources in
``notion.allow_structure_writes_to``: the title and the one Area relation of a
known page (PATCH), and creating a page in that data source (POST pages) with
title, Area, Type = Topic, Local Path / Local Folder and a template. Never
trashing, deleting, page content, or any other property.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .config import Config
from .model import (
    InboxItem, ItemStats, LibraryItem, NotionArea, NotionProject, NotionSnapshot, NotionTopic, norm_id,
)

API = "https://api.notion.com/v1/"
_QUERY = re.compile(r"data_sources/[0-9a-fA-F-]{32,36}/query")


class ReadOnlyViolation(RuntimeError):
    pass


class NotionError(RuntimeError):
    pass


class WritesNotAllowed(RuntimeError):
    pass


_PAGE = re.compile(r"pages/([0-9a-fA-F-]{32,36})")


class WritePolicy:
    """Exactly which writes are allowed: these properties, on these pages."""

    def __init__(self, allowed_pages: Iterable[str], allowed_props: Iterable[str]):
        self.pages = {norm_id(p) for p in allowed_pages if norm_id(p)}
        self.props = set(allowed_props)

    def allows(self, method: str, path: str, body: Optional[dict]) -> bool:
        m = _PAGE.fullmatch(path)
        if method.upper() != "PATCH" or not m or norm_id(m.group(1)) not in self.pages:
            return False
        if not isinstance(body, dict) or set(body) != {"properties"}:
            return False
        props = body["properties"]
        return isinstance(props, dict) and bool(props) and set(props) <= self.props


def write_policy_for(cfg: Config, snap: "NotionSnapshot") -> WritePolicy:
    """Policy for Local Path / Local Folder writes, or WritesNotAllowed."""
    n = cfg.notion
    allowed = {norm_id(x) for x in n.allow_writes_to}
    for label, ds in (("Areas & Topics", n.areas_topics), ("Projects", n.projects)):
        if norm_id(ds) not in allowed:
            raise WritesNotAllowed(
                f"Writing to the {label} data source ({ds}) is not allowed. "
                "Add its ID to notion.allow_writes_to in the config to allow it."
            )
    pages = [a.id for a in snap.areas] + [t.id for t in snap.topics] + [p.id for p in snap.projects]
    return WritePolicy(pages, (n.prop_local_path, n.prop_local_folder))


class SyncPolicy:
    """Phase 3 writes. Every property name and value shape is checked.

    ``page_db``: page ID -> "projects" / "areas_topics" for pages the app may edit.
    ``props``: data source key -> property names allowed on PATCH (and POST).
    ``create_in``: data source key -> data source ID where POST pages is allowed.
    ``relation_props``: property names whose value must be exactly one known Area.
    """

    def __init__(self, page_db: Dict[str, str], props: Dict[str, Iterable[str]],
                 create_in: Dict[str, str], area_ids: Iterable[str], relation_props: Iterable[str],
                 type_prop: Optional[str] = None, type_value: str = "Topic",
                 create_props: Optional[Dict[str, Iterable[str]]] = None,
                 create_values: Optional[Dict[str, Dict[str, dict]]] = None):
        self.page_db = {norm_id(k): v for k, v in page_db.items()}
        self.props = {k: set(v) for k, v in props.items()}
        self.create_props = {k: set(v) for k, v in (create_props or props).items()}
        self.create_in = {norm_id(v): k for k, v in create_in.items()}
        self.area_ids = {norm_id(a) for a in area_ids}
        self.relation_props = set(relation_props)
        self.type_prop, self.type_value = type_prop, type_value
        # Phase 7.3: properties a new page may get (never on PATCH), by data source key:
        # name -> newpages field ({"type": "status", "options": [...]}, "checkbox", "number").
        self.create_values = {k: dict(v) for k, v in (create_values or {}).items()}

    def _values_ok(self, props: dict) -> bool:
        for name, val in props.items():
            if not isinstance(val, dict) or len(val) != 1:
                return False
            if name in self.relation_props:
                rel = val.get("relation")
                if not (isinstance(rel, list) and len(rel) == 1 and isinstance(rel[0], dict)
                        and norm_id(rel[0].get("id")) in self.area_ids):
                    return False   # exactly one Area, and a known one (relation limit 1)
            elif name == self.type_prop:
                if val != {"status": {"name": self.type_value}}:
                    return False
        return True

    def allows(self, method: str, path: str, body: Optional[dict]) -> bool:
        method = method.upper()
        if not isinstance(body, dict):
            return False
        props = body.get("properties")
        if not isinstance(props, dict) or not props or not self._values_ok(props):
            return False
        if method == "PATCH":
            m = _PAGE.fullmatch(path)
            db = self.page_db.get(norm_id(m.group(1))) if m else None
            return bool(db) and set(body) == {"properties"} and set(props) <= self.props.get(db, set())
        if method == "POST" and path == "pages":
            if not set(body) <= {"parent", "properties", "template"}:
                return False
            parent = body.get("parent") or {}
            db = self.create_in.get(norm_id(parent.get("data_source_id")))
            if not db or set(parent) - {"type", "data_source_id"}:
                return False
            tpl = body.get("template")
            if tpl is not None and not (isinstance(tpl, dict) and (
                    tpl == {"type": "default"} or (tpl.get("type") == "template_id" and set(tpl) == {"type", "template_id"}))):
                return False
            shapes = self.create_values.get(db, {})
            if not set(props) <= self.create_props.get(db, set()) | set(shapes):
                return False
            return all(_shape_ok(props[name], shapes[name]) for name in set(props) & set(shapes))
        return False


def _shape_ok(val: dict, f: dict) -> bool:
    """A new page's chosen value has exactly the expected shape (Phase 7.3)."""
    from .newpages import REVIEW_DAYS
    typ = f.get("type")
    if typ == "status":
        st = val.get("status")
        return isinstance(st, dict) and set(st) == {"name"} and st["name"] in (f.get("options") or [])
    if typ == "checkbox":
        return isinstance(val.get("checkbox"), bool)
    if typ == "number":
        x = val.get("number")
        return isinstance(x, int) and not isinstance(x, bool) and REVIEW_DAYS[0] <= x <= REVIEW_DAYS[1]
    return False


def title_body(prop: str, text: str) -> dict:
    return {prop: {"title": [{"type": "text", "text": {"content": text}}]}}


def relation_body(prop: str, page_id: str) -> dict:
    from .model import dashed
    return {prop: {"relation": [{"id": dashed(page_id)}]}}


def local_props_body(cfg: Config, path: Optional[str] = None, state: Optional[str] = None) -> dict:
    n = cfg.notion
    props: Dict[str, dict] = {}
    if path is not None:
        props[n.prop_local_path] = {"rich_text": [{"type": "text", "text": {"content": path}}]}
    if state is not None:
        props[n.prop_local_folder] = {"select": {"name": state}}
    return {"properties": props}


def check_read_only(method: str, path: str) -> None:
    method = method.upper()
    if method == "GET":
        return
    if method == "POST" and _QUERY.fullmatch(path):
        return
    raise ReadOnlyViolation(f"Refusing {method} {path}: Phase 1 is read-only.")


def find_token(cfg: Config) -> Optional[str]:
    """Token from the environment, else from the macOS Keychain. Never from a file."""
    tok = os.environ.get(cfg.notion.token_env)
    if tok:
        return tok.strip()
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", cfg.notion.keychain_service, "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


class NotionClient:
    """Minimal read-only client. ``transport`` can be swapped out in tests."""

    def __init__(self, token: str, api_version: str = "2025-09-03",
                 transport: Optional[Callable[[str, str, Optional[dict]], dict]] = None,
                 min_interval: float = 0.35, write_policy: Optional[WritePolicy] = None):
        self.token = token
        self.write_policy = write_policy
        self.api_version = api_version
        self.transport = transport or self._urllib
        self.min_interval = min_interval
        self._last = 0.0

    def _urllib(self, method: str, path: str, body: Optional[dict]) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": self.api_version,
            "Content-Type": "application/json",
        })
        # Creating a page is not idempotent: a retry after a gateway error or a
        # dropped connection could create it twice. Only 429 (not processed) is
        # retried; otherwise the next run finds the page by name and links it.
        creates = method == "POST" and path == "pages"
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                if (exc.code == 429 or (exc.code in (502, 503, 504) and not creates)) and attempt < 4:
                    time.sleep(float(exc.headers.get("Retry-After") or 2 ** attempt))
                    continue
                detail = exc.read().decode(errors="replace")[:300]
                raise NotionError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
            except urllib.error.URLError as exc:
                if not creates and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise NotionError(f"{method} {path}: {exc.reason}") from exc
        raise NotionError(f"{method} {path}: gave up after retries")

    def request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        try:
            check_read_only(method, path)
        except ReadOnlyViolation:
            if not (self.write_policy and self.write_policy.allows(method, path, body)):
                raise
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        return self.transport(method.upper(), path, body)

    def templates(self, data_source_id: str) -> List[dict]:
        """Templates of a data source: [{"id", "name", "is_default"}, ...]."""
        out: List[dict] = []
        cursor = None
        while True:
            q = f"?start_cursor={cursor}" if cursor else ""
            res = self.request("GET", f"data_sources/{data_source_id}/templates{q}")
            out.extend(res.get("templates") or res.get("results") or [])
            if not res.get("has_more"):
                return out
            cursor = res.get("next_cursor")

    def query_all(self, data_source_id: str) -> List[dict]:
        pages: List[dict] = []
        cursor = None
        while True:
            body: Dict[str, object] = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            res = self.request("POST", f"data_sources/{data_source_id}/query", body)
            pages.extend(res.get("results", []))
            if not res.get("has_more"):
                return pages
            cursor = res.get("next_cursor")

    def relation_ids(self, page: dict, prop: str) -> List[str]:
        """All related page IDs; follows pagination when Notion truncates at 25."""
        p = (page.get("properties") or {}).get(prop) or {}
        ids = [r["id"] for r in p.get("relation") or []]
        if not p.get("has_more"):
            return ids
        ids, cursor = [], None
        while True:
            q = f"?start_cursor={cursor}" if cursor else ""
            res = self.request("GET", f"pages/{page['id']}/properties/{p['id']}{q}")
            ids.extend(r["relation"]["id"] for r in res.get("results", []) if r.get("type") == "relation")
            if not res.get("has_more"):
                return ids
            cursor = res.get("next_cursor")


# ------------------------------------------------------------ property readers


def title_of(page: dict) -> str:
    for p in (page.get("properties") or {}).values():
        if p.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in p.get("title") or [])
    return ""


def checkbox(page: dict, prop: str) -> bool:
    return bool(((page.get("properties") or {}).get(prop) or {}).get("checkbox"))


def text_of(page: dict, prop: str) -> Optional[str]:
    p = (page.get("properties") or {}).get(prop)
    if not p:
        return None
    txt = "".join(t.get("plain_text", "") for t in p.get(p.get("type") or "rich_text") or [])
    return txt or None


def has_prop(pages: List[dict], prop: str) -> bool:
    return any(prop in (pg.get("properties") or {}) for pg in pages)


def status_or_select(page: dict, prop: str) -> Optional[str]:
    p = (page.get("properties") or {}).get(prop) or {}
    val = p.get(p.get("type") or "status")
    return val.get("name") if isinstance(val, dict) else None


def number_of(page: dict, prop: str) -> Optional[float]:
    p = (page.get("properties") or {}).get(prop) or {}
    v = p.get("number")
    return v if isinstance(v, (int, float)) else None


def url_of(page: dict, prop: str) -> Optional[str]:
    p = (page.get("properties") or {}).get(prop) or {}
    v = p.get(p.get("type") or "url")
    if isinstance(v, str):
        return v or None
    if isinstance(v, list):   # a rich_text property holding the URI
        return "".join(t.get("plain_text", "") for t in v) or None
    return None


def library_items(pages: Iterable[dict], cfg: Config, resolver=None) -> List[LibraryItem]:
    from .zotero import key_from_uri
    n = cfg.notion
    out = []
    for pg in pages:
        if pg.get("in_trash") or pg.get("archived"):
            continue
        y = number_of(pg, n.prop_year)
        out.append(LibraryItem(
            norm_id(pg["id"]), title_of(pg), key_from_uri(url_of(pg, n.prop_zotero_uri)),
            status_or_select(pg, n.prop_item_type), text_of(pg, n.prop_authors),
            str(int(y)) if y else None,
            _relations(pg, n.prop_item_project, resolver), _relations(pg, n.prop_item_area_topic, resolver),
            checkbox(pg, n.prop_archived),
        ))
    out.sort(key=lambda i: (i.name.casefold(), i.id))
    return out


def _relations(page: dict, prop: str, resolver) -> List[str]:
    if resolver is not None:
        ids = resolver(page, prop)
    else:
        ids = [r["id"] for r in ((page.get("properties") or {}).get(prop) or {}).get("relation") or []]
    return [norm_id(i) for i in ids if norm_id(i)]


# ------------------------------------------------------------------- snapshot


def _stats(pages: Iterable[dict], cfg: Config, resolver, with_library: bool) -> ItemStats:
    n = cfg.notion
    st = ItemStats()
    for pg in pages:
        st.total += 1
        projects = _relations(pg, n.prop_item_project, resolver)
        topics = _relations(pg, n.prop_item_area_topic, resolver)
        for pid in projects:
            st.by_project[pid] = st.by_project.get(pid, 0) + 1
        for tid in topics:
            st.by_area_topic[tid] = st.by_area_topic.get(tid, 0) + 1
        lib = _relations(pg, n.prop_note_library, resolver) if with_library else []
        if not checkbox(pg, n.prop_archived) and not projects and not topics and not lib:
            st.inbox.append(InboxItem(norm_id(pg["id"]), title_of(pg)))
    st.inbox.sort(key=lambda i: i.name.casefold())
    return st


def build_snapshot(cfg: Config, areas_topics: List[dict], projects: List[dict],
                   library: List[dict], notes: List[dict], source: str = "notion-api",
                   resolver=None) -> NotionSnapshot:
    """Turn raw API pages into a NotionSnapshot (pure; no network)."""
    n = cfg.notion
    snap = NotionSnapshot(source=source, taken_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    for pg in areas_topics:
        if pg.get("in_trash") or pg.get("archived"):
            continue
        kind = status_or_select(pg, n.prop_type) or "Area"
        pid, name, arch = norm_id(pg["id"]), title_of(pg), checkbox(pg, n.prop_archived)
        lp, lf = text_of(pg, n.prop_local_path), status_or_select(pg, n.prop_local_folder)
        if kind == "Topic":
            root = _relations(pg, n.prop_root_area, resolver)
            snap.topics.append(NotionTopic(pid, name, root[0] if root else None, arch, lp, lf))
        else:
            snap.areas.append(NotionArea(pid, name, arch, lp, lf))
    for pg in projects:
        if pg.get("in_trash") or pg.get("archived"):
            continue
        area = _relations(pg, n.prop_project_area, resolver)
        snap.projects.append(NotionProject(
            norm_id(pg["id"]), title_of(pg), area[0] if area else None,
            checkbox(pg, n.prop_archived), checkbox(pg, n.prop_waiting),
            status_or_select(pg, n.prop_status), pg.get("last_edited_time"),
            text_of(pg, n.prop_local_path), status_or_select(pg, n.prop_local_folder),
        ))
    snap.local_props = {
        "areas_topics": has_prop(areas_topics, n.prop_local_path) and has_prop(areas_topics, n.prop_local_folder),
        "projects": has_prop(projects, n.prop_local_path) and has_prop(projects, n.prop_local_folder),
    }
    live = lambda pages: [p for p in pages if not (p.get("in_trash") or p.get("archived"))]
    snap.library = _stats(live(library), cfg, resolver, with_library=False)
    snap.notes = _stats(live(notes), cfg, resolver, with_library=True)
    snap.library_items = library_items(library, cfg, resolver)
    for lst in (snap.areas, snap.topics, snap.projects):
        lst.sort(key=lambda x: x.name.casefold())
    return snap


def fetch_snapshot(cfg: Config, client: NotionClient) -> NotionSnapshot:
    n = cfg.notion
    snap = build_snapshot(
        cfg,
        client.query_all(n.areas_topics),
        client.query_all(n.projects),
        client.query_all(n.library) if n.library.strip() else [],   # optional databases
        client.query_all(n.notes) if n.notes.strip() else [],
        source="notion-api",
        resolver=client.relation_ids,
    )
    from .newpages import project_fields, template_page
    try:   # what the panel may offer for a new Project; without it, only the Area is shown
        schema = client.request("GET", f"data_sources/{n.projects}").get("properties")
        try:
            tpl = template_page(client, cfg)
        except Exception:
            tpl = None   # then the starting values are the config's
        snap.project_fields = project_fields(schema, cfg, tpl)
    except Exception:
        snap.project_fields = {}
    return snap


def load_snapshot(path: str) -> NotionSnapshot:
    with open(Path(path).expanduser(), encoding="utf-8") as fh:
        return NotionSnapshot.from_dict(json.load(fh))


def save_snapshot(snap: NotionSnapshot, path: str) -> None:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(snap.to_dict(), fh, ensure_ascii=False, indent=2)
        fh.write("\n")
