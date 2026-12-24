"""Compare the folder snapshot with the Notion snapshot and build a Plan.

Pure function: same inputs, same plan, in the same order (principle 4,
idempotent reconciliation). Nothing here touches the disk or the network.

Matching order for each Project/Topic folder:
  1. its ``.os.json`` marker (identity survives renames and moves);
  2. an unclaimed Notion page of the same kind with exactly the same name;
  3. a *suggested* page with a close name (always asks, never automatic);
  4. otherwise a new Notion page would be created.
Notion pages left without a folder get one (every Project and Topic has a folder),
unless the page had a folder before (Local Folder = Linked / Missing): then the
folder is reported missing and nothing is created, until Local Folder is set to
Create in Notion.

Last-known state: Local Path in Notion is where the app last saw the folder.
Comparing it with the folder and the page tells which side changed since then:
a folder renamed on disk renames the page (safe); a page renamed in Notion, a
move between Areas, or a change on both sides goes to the review queue, and
Local Path is held at the last agreed value until it is resolved.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .config import Config
from .model import (
    ASK, AUTO, FLAG, INFO, PROJECT, TOPIC, Action, FolderEntry, FsSnapshot,
    NotionSnapshot, Pair, Plan,
)
from .names import compare, nfc, same_name

_FINDING_SEVERITY = {
    "loose_file_root": INFO,
    "file_in_area_root": ASK,
    "folder_in_area_root": ASK,
    "file_in_kind_dir": ASK,
    "reserved_folder": INFO,
    "folder_in_library": FLAG,
    "ignore_in_linked_folder": FLAG,
}

_BAD_NAME_CHARS = ("/", ":")
LINKED, MISSING, DUPLICATE, CREATE = "Linked", "Missing", "Duplicate", "Create"


class _Page:
    __slots__ = ("id", "name", "kind", "area_id", "archived", "local_path", "local_folder")

    def __init__(self, id, name, kind, area_id, archived, local_path=None, local_folder=None):
        self.id, self.name, self.kind, self.area_id, self.archived = id, name, kind, area_id, archived
        self.local_path, self.local_folder = local_path, local_folder


class _Last:
    """Where the app last saw a page's folder (from Local Path), split into parts."""

    def __init__(self, path: str, cfg: Config):
        parts = nfc(path).split("/")
        self.path = nfc(path)
        self.area_folder = parts[0]
        self.name = parts[-1]
        self.archived = len(parts) >= 4 and parts[2] == cfg.archived_dir


def _last(pg: "_Page", cfg: Config) -> Optional[_Last]:
    """Last-known folder location, if the app wrote one (Linked or Missing)."""
    if pg.local_path and pg.local_folder in (LINKED, MISSING) and "/" in pg.local_path:
        return _Last(pg.local_path, cfg)
    return None


def _folder_name_problem(name: str) -> Optional[str]:
    """Why a Notion title can't be used as a folder name as it is, or None."""
    if any(c in name for c in _BAD_NAME_CHARS):
        return "It contains '/' or ':'."
    if name.startswith((".", "_")):
        return "It starts with '.' or '_' (hidden or reserved folder names)."
    if len(name.encode("utf-8")) > 250:
        return "It is too long for a folder name."
    return None


def _title(name: str) -> str:
    """A Notion title as it should be: spaces at the start or end are typos."""
    return nfc(name).strip()


def _trim_action(kind_word: str, id: str, name: str, path: Optional[str] = None, kind: Optional[str] = None) -> Action:
    return Action(AUTO, "trim_title", f"Remove the spaces around the Notion {kind_word} title '{name}'",
                  "A folder name can't sensibly start or end with a space, so the folder's name wins.",
                  path=path, notion_id=id, notion_name=name, kind=kind, payload={"name": _title(name)})


def _kind_word(kind: str) -> str:
    return "Project" if kind == PROJECT else "Topic"


def reconcile(fs: FsSnapshot, ns: NotionSnapshot, cfg: Config) -> Plan:
    plan = Plan(
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        root=fs.root, notion_source=ns.source, notion_taken_at=ns.taken_at,
    )
    act = plan.actions.append

    # ------------------------------------------------------------ areas
    area_id_by_name: Dict[str, str] = {}
    for a in ns.areas:
        area_id_by_name.setdefault(_title(a.name), a.id)
        if a.name != _title(a.name):
            act(_trim_action("Area", a.id, a.name))
    area_name_by_id = {a.id: a.name for a in ns.areas}
    folder_by_area_id: Dict[str, str] = {}
    area_id_by_folder: Dict[str, Optional[str]] = {}

    for ad in fs.areas:
        aid = area_id_by_name.get(_title(ad.notion_name))
        area_id_by_folder[ad.folder] = aid
        if aid:
            folder_by_area_id[aid] = ad.folder
        if not ad.exists:
            act(Action(FLAG, "area_folder_missing", f"Area folder '{ad.folder}' does not exist",
                       "Areas are a fixed list and are never created automatically.", path=ad.folder))
            continue
        if not aid:
            act(Action(FLAG, "area_not_in_notion",
                       f"Area folder '{ad.folder}' maps to '{ad.notion_name}', which is not an Area in Notion",
                       "Fix the [areas] table in the config, or the Area name in Notion.", path=ad.folder))
        for has, sub in ((ad.has_projects, cfg.projects_dir), (ad.has_topics, cfg.topics_dir),
                         (ad.has_library, cfg.library_dir)):
            if not has:
                act(Action(AUTO, "create_dir", f"Create {ad.folder}/{sub}/", path=f"{ad.folder}/{sub}"))

    mapped_names = {_title(v) for v in cfg.area_map.values()}
    for a in ns.areas:
        if not a.archived and _title(a.name) not in mapped_names:
            act(Action(FLAG, "area_without_folder", f"Notion Area '{a.name}' has no folder in the config",
                       "Add it to the [areas] table.", notion_id=a.id, notion_name=a.name))

    for name in fs.unknown_top_level:
        act(Action(INFO, "unknown_top_level", f"Desktop folder '{name}' is not an Area; ignored",
                   "Add it to ignore_top_level to silence this.", path=name))

    for f in fs.findings:
        act(Action(_FINDING_SEVERITY.get(f.code, INFO), f.code, f.rel_path,
                   f"{f.message} {f.suggestion}".strip(), path=f.rel_path))

    # ------------------------------------------------------------ pages
    pages: Dict[str, _Page] = {}
    for p in ns.projects:
        pages[p.id] = _Page(p.id, p.name, PROJECT, p.area_id, p.archived, p.local_path, p.local_folder)
    for t in ns.topics:
        pages[t.id] = _Page(t.id, t.name, TOPIC, t.area_id, t.archived, t.local_path, t.local_folder)
    claimed: Dict[str, FolderEntry] = {}
    hold: set = set()   # pages whose Local Path is kept until a review item is resolved
    pending: List[FolderEntry] = []

    def pair(f: FolderEntry, pg: _Page, how: str) -> None:
        claimed[pg.id] = f
        plan.pairs.append(Pair(
            kind=f.kind, path=f.rel_path, folder_name=f.name, notion_id=pg.id, notion_name=pg.name,
            how=how, files_in_library=len(f.library_files),
            notion_library_items=(ns.library.by_project if f.kind == PROJECT else ns.library.by_area_topic).get(pg.id, 0),
            notion_notes=(ns.notes.by_project if f.kind == PROJECT else ns.notes.by_area_topic).get(pg.id, 0),
        ))
        _check_pair(f, pg, how, plan, cfg, area_id_by_folder, area_name_by_id, folder_by_area_id, pages, hold)

    # 1. markers -----------------------------------------------------
    duplicate_ids: List[str] = []
    by_marker: Dict[str, List[FolderEntry]] = defaultdict(list)
    for f in fs.folders:
        m = f.marker
        if m is None:
            pending.append(f)
        elif m.error:
            act(Action(FLAG, "marker_invalid", f"Marker in '{f.rel_path}' is invalid ({m.error})",
                       "Fix or remove the .os.json file; the folder is skipped until then.",
                       path=f.rel_path, kind=f.kind))
        else:
            by_marker[m.notion_page_id].append(f)

    for pid, folders in sorted(by_marker.items()):
        if len(folders) > 1:
            for f in folders:
                others = ", ".join(o.rel_path for o in folders if o is not f)
                act(Action(FLAG, "duplicate_marker", f"'{f.rel_path}' has the same Notion ID as {others}",
                           "A copied folder? Keep the marker in one folder only; remove it from the copy "
                           "so the copy is treated as a new folder.", path=f.rel_path, notion_id=pid, kind=f.kind))
            claimed[pid] = folders[0]
            duplicate_ids.append(pid)
            continue
        f = folders[0]
        pg = pages.get(pid)
        if pg is None:
            act(Action(FLAG, "marker_page_missing",
                       f"'{f.rel_path}' is linked to a Notion page that was not found",
                       "The page may be in the trash, deleted, or not shared with the integration. "
                       "Nothing is deleted; the marker becomes .os.orphan.json in a later phase.",
                       path=f.rel_path, notion_id=pid, kind=f.kind))
            continue
        if pg.kind != f.kind:
            act(Action(FLAG, "kind_mismatch",
                       f"'{f.rel_path}' is in {_kind_word(f.kind)}s/ but its marker points to the "
                       f"{_kind_word(pg.kind)} '{pg.name}'",
                       "Projects and Topics are different databases; move the folder back or re-link it.",
                       path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind))
            claimed[pg.id] = f
            continue
        if f.marker.kind and f.marker.kind != f.kind:
            act(Action(FLAG, "kind_mismatch",
                       f"Marker in '{f.rel_path}' says kind '{f.marker.kind}' but the folder is a {f.kind}",
                       "", path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind))
        pair(f, pg, "marker")

    # 2. exact names ---------------------------------------------------
    still: List[FolderEntry] = []
    wants: Dict[str, List[FolderEntry]] = defaultdict(list)
    for f in pending:
        cands = [pg for pg in pages.values()
                 if pg.kind == f.kind and pg.id not in claimed and same_name(_title(pg.name), f.name)]
        if not cands:
            still.append(f)
            continue
        if len(cands) > 1:
            fa = area_id_by_folder.get(f.area_folder)
            same_area = [pg for pg in cands if pg.area_id == fa]
            if len(same_area) == 1:
                cands = same_area
            else:
                act(Action(FLAG, "ambiguous_name",
                           f"'{f.rel_path}' matches {len(cands)} Notion {_kind_word(f.kind)}s named '{f.name}'",
                           "Rename one of the Notion pages, or link this folder by hand.",
                           path=f.rel_path, kind=f.kind))
                for pg in cands:
                    claimed[pg.id] = f
                continue
        wants[cands[0].id].append(f)

    for pid, folders in sorted(wants.items()):
        pg = pages[pid]
        if len(folders) > 1:
            in_area = [f for f in folders if area_id_by_folder.get(f.area_folder) == pg.area_id]
            winner = in_area[0] if len(in_area) == 1 else None
            for f in folders:
                if f is winner:
                    continue
                act(Action(FLAG, "duplicate_name",
                           f"'{f.rel_path}' has the same name as another folder for the {_kind_word(pg.kind)} '{pg.name}'",
                           "Only one folder can belong to a page. Rename or merge the other one.",
                           path=f.rel_path, notion_id=pid, notion_name=pg.name, kind=f.kind))
            if winner is None:
                claimed[pid] = folders[0]
                continue
            folders = [winner]
        f = folders[0]
        act(Action(AUTO, "link", f"Link '{f.rel_path}' to the Notion {_kind_word(f.kind)} '{pg.name}'",
                   "Exact name match. Writes the .os.json marker.",
                   path=f.rel_path, notion_id=pid, notion_name=pg.name, kind=f.kind))
        pair(f, pg, "exact")

    # 3. same name but the other kind ----------------------------------
    rest: List[FolderEntry] = []
    for f in still:
        other = [pg for pg in pages.values()
                 if pg.kind != f.kind and pg.id not in claimed and same_name(_title(pg.name), f.name)]
        if other:
            pg = other[0]
            act(Action(FLAG, "kind_mismatch",
                       f"'{f.rel_path}' is in {_kind_word(f.kind)}s/ but Notion has it as a {_kind_word(pg.kind)}",
                       f"Move the folder to {_kind_word(pg.kind)}s/, or decide it is a new {f.kind}.",
                       path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind))
            claimed[pg.id] = f
        else:
            rest.append(f)

    # 4. close names: suggest, never automatic -------------------------
    scored: List[Tuple[float, str, FolderEntry, _Page, str]] = []
    for f in rest:
        fa = area_id_by_folder.get(f.area_folder)
        for pg in pages.values():
            if pg.kind != f.kind or pg.id in claimed:
                continue
            res = compare(f.name, pg.name, cfg.similarity_threshold)
            if res:
                score = res[0] + (0.02 if pg.area_id == fa else 0.0)
                scored.append((score, f.rel_path + "\x00" + pg.id, f, pg, res[1]))
    scored.sort(key=lambda s: (-s[0], s[1]))
    used_folders = set()
    for score, _, f, pg, reason in scored:
        if f.rel_path in used_folders or pg.id in claimed:
            continue
        used_folders.add(f.rel_path)
        act(Action(ASK, "link_suggested",
                   f"'{f.rel_path}' looks like the Notion {_kind_word(f.kind)} '{pg.name}' ({reason})",
                   "Link them? Then pick the name that wins: rename the folder, or rename the Notion page.",
                   path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind))
        pair(f, pg, "suggested")

    # 5. folders with no page -> create the page -----------------------
    linked_path = {pg_id: fe.rel_path for pg_id, fe in claimed.items()}
    confirmed = {nfc(p) for p in cfg.confirmed_new}
    for f in rest:
        if f.rel_path in used_folders:
            continue
        twin = None if nfc(f.rel_path) in confirmed else _closest_claimed(f, pages, claimed, cfg)
        if twin:
            pg, reason = twin
            act(Action(ASK, "possible_duplicate",
                       f"'{f.rel_path}' looks like a copy of '{linked_path.get(pg.id, pg.name)}' "
                       f"(Notion {_kind_word(f.kind)} '{pg.name}', {reason})",
                       "A cloud-sync conflict copy or a duplicate? Merge it, rename it, or confirm it is "
                       "a new " + f.kind + " (then a page is created).",
                       path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind))
        elif not area_id_by_folder.get(f.area_folder):
            act(Action(FLAG, "no_notion_area", f"'{f.rel_path}' has no page, and its Area is not in Notion",
                       "", path=f.rel_path, kind=f.kind))
        elif f.name != f.name.strip():
            act(Action(ASK, "folder_name_spaces",
                       f"Folder name '{f.rel_path}' starts or ends with a space",
                       "Rename the folder without the spaces; then a Notion page is created for it.",
                       path=f.rel_path, kind=f.kind))
        elif f.archived:
            act(Action(ASK, "create_page_archived",
                       f"Create an archived Notion {_kind_word(f.kind)} for '{f.rel_path}'?",
                       "The folder is in _Archived/ and has no Notion page.", path=f.rel_path, kind=f.kind))
        else:
            act(Action(AUTO, "create_page",
                       f"Create the Notion {_kind_word(f.kind)} '{f.name}' in {f.area_folder}",
                       "No page with this name exists. Uses the template, sets the Area, writes the marker.",
                       path=f.rel_path, kind=f.kind,
                       payload={"name": f.name, "area_id": area_id_by_folder[f.area_folder]}))
            # Library/ only for a folder that gets its page. While the folder is a question
            # (a copy? spaces? archived?), nothing is created inside it.
            if not f.has_library:
                act(Action(AUTO, "create_library", f"Create {f.rel_path}/{cfg.library_dir}/",
                           path=f"{f.rel_path}/{cfg.library_dir}", kind=f.kind))

    # 6. pages with no folder -> create the folder ----------------------
    archived_without_folder: List[_Page] = []
    for pg in sorted(pages.values(), key=lambda p: (p.kind, p.name.casefold())):
        if pg.id in claimed:
            continue
        word = _kind_word(pg.kind)
        sub = cfg.projects_dir if pg.kind == PROJECT else cfg.topics_dir
        area_folder = folder_by_area_id.get(pg.area_id) if pg.area_id else None
        last = _last(pg, cfg)
        if pg.local_folder in (LINKED, MISSING, DUPLICATE):
            where_last = f" Last seen at {pg.local_path}." if pg.local_path else ""
            act(Action(FLAG, "folder_missing", f"The folder of the Notion {word} '{pg.name}' was not found",
                       f"Nothing is deleted and no new folder is made.{where_last} Put the folder back "
                       "(with its .os.json), or set Local Folder to Create in Notion to get a new empty folder.",
                       path=last.path if last else None, notion_id=pg.id, notion_name=pg.name, kind=pg.kind))
            continue
        if pg.archived and not cfg.create_folders_for_archived and pg.local_folder != CREATE:
            archived_without_folder.append(pg)
            continue
        if not pg.name.strip():
            act(Action(FLAG, "page_without_name", f"A Notion {word} has no title", "",
                       notion_id=pg.id, kind=pg.kind))
        elif not pg.area_id:
            act(Action(FLAG, "page_without_area", f"Notion {word} '{pg.name}' has no Area",
                       "Its folder location depends on the Area. Set one in Notion.",
                       notion_id=pg.id, notion_name=pg.name, kind=pg.kind))
        elif not area_folder:
            act(Action(FLAG, "page_area_unmapped",
                       f"Notion {word} '{pg.name}' is in Area '{area_name_by_id.get(pg.area_id, '?')}', which has no folder",
                       "", notion_id=pg.id, notion_name=pg.name, kind=pg.kind))
        elif _folder_name_problem(_title(pg.name)):
            act(Action(FLAG, "unsafe_folder_name",
                       f"Notion {word} '{pg.name}' can't be used as a folder name as is",
                       f"{_folder_name_problem(_title(pg.name))} Rename it in Notion.",
                       notion_id=pg.id, notion_name=pg.name, kind=pg.kind))
        else:
            where = f"{area_folder}/{sub}/" + (f"{cfg.archived_dir}/" if pg.archived else "") + _title(pg.name)
            act(Action(AUTO, "create_folder", f"Create the folder '{where}/' with {cfg.library_dir}/",
                       f"The Notion {word} has no folder yet. Writes the marker.",
                       path=where, notion_id=pg.id, notion_name=pg.name, kind=pg.kind,
                       payload={"name": _title(pg.name)}))
            if pg.name != _title(pg.name):
                act(_trim_action(word, pg.id, pg.name, where, pg.kind))

    if archived_without_folder:
        names = ", ".join(p.name for p in archived_without_folder)
        act(Action(INFO, "archived_without_folder",
                   f"{len(archived_without_folder)} archived Notion pages have no folder (not created)",
                   f"Set create_folders_for_archived = true to create them in _Archived/. Pages: {names}"))

    # 7. inboxes -------------------------------------------------------
    for item in ns.library.inbox:
        act(Action(INFO, "library_inbox", f"Library item with no Project and no Area/Topic: {item.name or '(untitled)'}",
                   notion_id=item.id, notion_name=item.name))
    for item in ns.notes.inbox:
        act(Action(INFO, "notes_inbox", f"Note with no Project, Area/Topic or Library item: {item.name or '(untitled)'}",
                   notion_id=item.id, notion_name=item.name))

    # 8. Local Path / Local Folder in Notion -------------------------------
    _local_props(fs, ns, cfg, plan, area_id_by_folder, claimed, duplicate_ids, hold)

    plan.actions.sort(key=Action.sort_key)
    plan.pairs.sort(key=lambda p: p.path.casefold())
    plan.counts = {
        "folders": len(fs.folders),
        "notion_projects": len(ns.projects),
        "notion_topics": len(ns.topics),
        "pairs_marker": sum(p.how == "marker" for p in plan.pairs),
        "pairs_exact": sum(p.how == "exact" for p in plan.pairs),
        "pairs_suggested": sum(p.how == "suggested" for p in plan.pairs),
        **{f"actions_{s}": len(plan.by_severity(s)) for s in (AUTO, ASK, FLAG, INFO)},
    }
    return plan




def _local_props(fs: FsSnapshot, ns: NotionSnapshot, cfg: Config, plan: Plan,
                 area_id_by_folder: Dict[str, Optional[str]], claimed: Dict[str, FolderEntry],
                 duplicate_ids: List[str], hold: set = frozenset()) -> None:
    """Keep Local Path (where the folder is) and Local Folder (its state) current.

    Only folders linked by marker count as Linked. A page that was Linked and
    whose folder is no longer found becomes Missing (nothing is deleted).
    """
    has = ns.local_props or {}
    missing_dbs = [label for key, label in (("areas_topics", "Areas & Topics"), ("projects", "Projects"))
                   if not has.get(key)]
    if missing_dbs:
        plan.actions.append(Action(
            INFO, "local_props_missing",
            f"Notion has no {cfg.notion.prop_local_path} / {cfg.notion.prop_local_folder} in: {', '.join(missing_dbs)}",
            "Add both properties (text and select: Linked, Create, Missing, Duplicate) to keep folder paths in Notion."))

    current: Dict[str, Tuple[str, str, str, Optional[str], Optional[str]]] = {}
    for a in ns.areas:
        current[a.id] = ("Area", "areas_topics", a.name, a.local_path, a.local_folder)
    for t in ns.topics:
        current[t.id] = ("Topic", "areas_topics", t.name, t.local_path, t.local_folder)
    for p in ns.projects:
        current[p.id] = ("Project", "projects", p.name, p.local_path, p.local_folder)

    desired: Dict[str, Tuple[Optional[str], str]] = {}
    for ad in fs.areas:
        aid = area_id_by_folder.get(ad.folder)
        if ad.exists and aid:
            desired[aid] = (ad.folder, LINKED)
    for pair in plan.pairs:
        if pair.how == "marker":
            # A held path stays at the last agreed value until the review item is resolved.
            desired[pair.notion_id] = (None if pair.notion_id in hold else pair.path, LINKED)
    for pid in duplicate_ids:
        desired[pid] = (None, DUPLICATE)
    for pid, (_, _, _, _, state) in current.items():
        if state == LINKED and pid not in desired and pid not in claimed:
            desired[pid] = (None, MISSING)

    for pid, (path, state) in sorted(desired.items()):
        if pid not in current:
            continue
        word, db, name, cur_path, cur_state = current[pid]
        if not has.get(db):
            continue
        payload: Dict[str, str] = {}
        if path is not None and path != (cur_path or ""):
            payload[cfg.notion.prop_local_path] = path
        if state != cur_state:
            payload[cfg.notion.prop_local_folder] = state
        if not payload:
            continue
        what = ", ".join(f"{k} = {v}" for k, v in payload.items())
        plan.actions.append(Action(
            AUTO, "set_local", f"Notion {word} '{name}': {what}",
            "Mirrors where the folder is and whether it was found. Nothing is deleted.",
            path=path, notion_id=pid, notion_name=name, payload=payload))


def _closest_claimed(f: FolderEntry, pages: Dict[str, _Page], claimed: Dict[str, FolderEntry],
                     cfg: Config) -> Optional[Tuple[_Page, str]]:
    """A page that already has a folder and whose name is the same as or close to this one."""
    best: Optional[Tuple[float, _Page, str]] = None
    for pid, other in claimed.items():
        pg = pages.get(pid)
        if pg is None or pg.kind != f.kind or other is f:
            continue
        if same_name(f.name, pg.name):
            res: Optional[Tuple[float, str]] = (1.0, "same name")
        else:
            res = compare(f.name, pg.name, cfg.similarity_threshold)
        if res and (best is None or res[0] > best[0] or (res[0] == best[0] and pg.name < best[1].name)):
            best = (res[0], pg, res[1])
    return (best[1], best[2]) if best else None


def _check_pair(f: FolderEntry, pg: _Page, how: str, plan: Plan, cfg: Config,
                area_id_by_folder: Dict[str, Optional[str]], area_name_by_id: Dict[str, str],
                folder_by_area_id: Dict[str, str], pages: Dict[str, _Page], hold: set) -> None:
    act = plan.actions.append
    word = _kind_word(f.kind)
    kind_sub = cfg.projects_dir if f.kind == PROJECT else cfg.topics_dir
    last = _last(pg, cfg) if how == "marker" else None
    common = dict(path=f.rel_path, notion_id=pg.id, notion_name=pg.name, kind=f.kind)

    # ---- names (only a marker pair can have different names)
    title = _title(pg.name)
    if how == "marker" and not same_name(f.name, title):
        taken = any(o.id != pg.id and o.kind == pg.kind and same_name(_title(o.name), f.name)
                    for o in pages.values())
        if last and same_name(last.name, title) and not same_name(last.name, f.name):
            # The folder was renamed on disk; the folder name wins.
            if f.name != f.name.strip():
                act(Action(ASK, "names_differ", f"Folder '{f.rel_path}' was renamed to a name with spaces "
                           f"at the start or end (Notion {word}: '{pg.name}')",
                           "Remove the spaces from the folder name; then the Notion title follows.", **common))
                hold.add(pg.id)
            elif taken:
                act(Action(ASK, "names_differ", f"Folder '{f.rel_path}' was renamed to the name of another "
                           f"Notion {word}", f"'{pg.name}' would get the same title as another {word}. "
                           "Rename the folder or the other page.", **common))
                hold.add(pg.id)
            else:
                act(Action(AUTO, "rename_page", f"Rename the Notion {word} '{pg.name}' to '{f.name}'",
                           f"The folder was renamed (it was '{last.name}'). The folder name wins.",
                           payload={"name": f.name}, **common))
        elif last and same_name(last.name, f.name):
            problem = _folder_name_problem(title)
            act(Action(ASK, "rename_folder", f"The Notion {word} was renamed to '{pg.name}'; "
                       f"the folder is still '{f.rel_path}'",
                       f"'{title}' can't be a folder name: {problem} Rename the page in Notion." if problem
                       else f"Rename the folder to '{title}', or rename the page back in Notion.",
                       payload={"name": title}, **common))
            hold.add(pg.id)
        else:
            why = ("Both were renamed since the last sync." if last else
                   "Linked by marker, so one side was renamed.")
            act(Action(ASK, "names_differ", f"Folder '{f.rel_path}' and Notion {word} '{pg.name}' have different names",
                       f"{why} Update the Notion title, or rename the folder?", **common))
            hold.add(pg.id)
    if how in ("marker", "exact") and pg.name != title and same_name(f.name, title):
        act(_trim_action(word, pg.id, pg.name, f.rel_path, f.kind))

    # ---- Area
    folder_area = area_id_by_folder.get(f.area_folder)
    if folder_area and pg.area_id and folder_area != pg.area_id:
        page_area = area_name_by_id.get(pg.area_id, "?")
        page_area_folder = folder_by_area_id.get(pg.area_id)
        last_area = area_id_by_folder.get(last.area_folder) if last else None
        if last_area == pg.area_id:
            act(Action(ASK, "area_differs",
                       f"'{f.rel_path}' was moved to {f.area_folder}; the Notion {word} '{pg.name}' is still in {page_area}",
                       f"Change the {word}'s Area in Notion to {f.area_folder}? Or move the folder back to "
                       f"{page_area_folder or page_area}/{kind_sub}/.", payload={"area_id": folder_area}, **common))
        elif last_area == folder_area:
            act(Action(ASK, "area_differs",
                       f"The Notion {word} '{pg.name}' was moved to the Area {page_area}; its folder is still "
                       f"'{f.rel_path}'",
                       f"Move the folder to {page_area_folder or page_area}/{kind_sub}/? Or change the Area back "
                       f"to {f.area_folder} in Notion.", **common))
        else:
            act(Action(ASK, "area_differs",
                       f"'{f.rel_path}' is in {f.area_folder}, but the Notion {word} '{pg.name}' is in {page_area}",
                       f"Change the {word}'s Area in Notion to {f.area_folder}, or move the folder?",
                       payload={"area_id": folder_area}, **common))
        hold.add(pg.id)
    elif folder_area and not pg.area_id:
        act(Action(AUTO, "set_area", f"Set the Area of the Notion {word} '{pg.name}' to {f.area_folder}",
                   "The page has no Area; the folder's location gives it one.",
                   payload={"area_id": folder_area}, **common))

    # ---- archived
    base = f"{f.area_folder}/{kind_sub}"
    if pg.archived and not f.archived:
        if last and last.archived:
            act(Action(ASK, "folder_unarchived",
                       f"'{f.rel_path}' was moved out of {cfg.archived_dir}/, but the Notion {word} '{pg.name}' is archived",
                       f"Un-archive it in Notion, or move the folder back to {base}/{cfg.archived_dir}/?", **common))
            hold.add(pg.id)
        else:
            act(Action(AUTO, "move_to_archived", f"Move '{f.rel_path}' to {base}/{cfg.archived_dir}/",
                       f"The Notion {word} is archived.",
                       payload={"to": f"{base}/{cfg.archived_dir}/{f.name}"}, **common))
    elif f.archived and not pg.archived:
        if last and last.archived:
            act(Action(AUTO, "move_from_archived", f"Move '{f.rel_path}' back to {base}/",
                       f"The Notion {word} is no longer archived.", payload={"to": f"{base}/{f.name}"}, **common))
        else:
            act(Action(ASK, "archived_differs",
                       f"'{f.rel_path}' is in {cfg.archived_dir}/ but the Notion {word} '{pg.name}' is not archived",
                       "Archive it in Notion, or move the folder back?", **common))
            hold.add(pg.id)

    if not f.has_library:
        act(Action(AUTO, "create_library", f"Create {f.rel_path}/{cfg.library_dir}/",
                   path=f"{f.rel_path}/{cfg.library_dir}", notion_id=pg.id, notion_name=pg.name, kind=f.kind))
    if f.orphan_marker:
        act(Action(INFO, "orphan_marker", f"'{f.rel_path}' still has an old .os.orphan.json", "",
                   path=f.rel_path, kind=f.kind))
    stats = plan.pairs[-1]
    if stats.files_in_library and not stats.notion_library_items:
        act(Action(INFO, "library_files_not_in_notion",
                   f"{stats.files_in_library} file(s) in '{f.rel_path}/{cfg.library_dir}/' but no Library items "
                   f"linked to '{pg.name}' in Notion",
                   "Add them to Zotero in the matching collection (Phase 5 maps collections to relations).",
                   **common))
