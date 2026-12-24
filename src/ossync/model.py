"""Plain data: the two snapshots the reconciler compares, and the plan it makes."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

PROJECT = "project"
TOPIC = "topic"

_HEX32 = re.compile(r"([0-9a-fA-F]{32})")


def norm_id(value: Optional[str]) -> Optional[str]:
    """Normalise a Notion ID or URL to 32 lowercase hex characters.

    Accepts dashed UUIDs, bare hex, and page URLs
    (``https://app.notion.com/p/<hex>``). Returns None if there is no ID.
    """
    if not value:
        return None
    m = _HEX32.search(value.replace("-", ""))
    return m.group(1).lower() if m else None


def dashed(page_id: str) -> str:
    h = norm_id(page_id) or page_id
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# ----------------------------------------------------------------- filesystem


@dataclass
class Marker:
    notion_page_id: Optional[str]
    kind: Optional[str] = None
    linked_at: Optional[str] = None
    error: Optional[str] = None


@dataclass
class FolderEntry:
    """A Project or Topic folder found where the folder grammar allows it."""

    kind: str                  # PROJECT or TOPIC
    area_folder: str           # e.g. "Academia"
    name: str                  # folder name, NFC
    rel_path: str              # relative to root, "/"-separated
    archived: bool = False     # lives in Projects/_Archived/
    has_library: bool = False
    library_files: List[str] = field(default_factory=list)
    marker: Optional[Marker] = None
    orphan_marker: bool = False


@dataclass
class AreaDir:
    folder: str
    notion_name: str
    exists: bool
    has_projects: bool = False
    has_topics: bool = False
    has_library: bool = False
    library_files: List[str] = field(default_factory=list)


@dataclass
class Finding:
    """Something in the folders that is outside the grammar."""

    code: str            # e.g. "file_in_area_root"
    rel_path: str
    message: str
    suggestion: str = ""


@dataclass
class FsSnapshot:
    root: str
    taken_at: str
    areas: List[AreaDir] = field(default_factory=list)
    folders: List[FolderEntry] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    unknown_top_level: List[str] = field(default_factory=list)
    ignored_top_level: List[str] = field(default_factory=list)
    # Folders anywhere that hold the Not-Tracked marker (.os-ignore): left alone.
    untracked: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------- notion


@dataclass
class NotionArea:
    id: str
    name: str
    archived: bool = False
    local_path: Optional[str] = None
    local_folder: Optional[str] = None


@dataclass
class NotionTopic:
    id: str
    name: str
    area_id: Optional[str]
    archived: bool = False
    local_path: Optional[str] = None
    local_folder: Optional[str] = None


@dataclass
class NotionProject:
    id: str
    name: str
    area_id: Optional[str]
    archived: bool = False
    waiting: bool = False
    status: Optional[str] = None
    last_edited: Optional[str] = None
    local_path: Optional[str] = None
    local_folder: Optional[str] = None


@dataclass
class InboxItem:
    id: str
    name: str


@dataclass
class ItemStats:
    """Aggregates over Library items or Notes. Individual items are not kept."""

    total: int = 0
    by_project: Dict[str, int] = field(default_factory=dict)
    by_area_topic: Dict[str, int] = field(default_factory=dict)
    inbox: List[InboxItem] = field(default_factory=list)


@dataclass
class LibraryItem:
    """One page of the Notion Library (Phase 5: the mapper and _OS_index.md need them one by one)."""

    id: str
    name: str
    zotero_key: Optional[str] = None
    item_type: Optional[str] = None
    authors: Optional[str] = None
    year: Optional[str] = None
    projects: List[str] = field(default_factory=list)
    area_topics: List[str] = field(default_factory=list)
    archived: bool = False


@dataclass
class NotionSnapshot:
    source: str
    taken_at: str
    areas: List[NotionArea] = field(default_factory=list)
    topics: List[NotionTopic] = field(default_factory=list)
    projects: List[NotionProject] = field(default_factory=list)
    library: ItemStats = field(default_factory=ItemStats)
    notes: ItemStats = field(default_factory=ItemStats)
    # Whether each database has the Local Path / Local Folder properties.
    local_props: Dict[str, bool] = field(default_factory=lambda: {"areas_topics": False, "projects": False})
    # Phase 5: every Library page (empty in snapshots saved before Phase 5).
    library_items: List[LibraryItem] = field(default_factory=list)
    # Phase 7.3: what a new Project may get before it is created (newpages.project_fields).
    project_fields: Dict[str, dict] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "NotionSnapshot":
        def stats(x: Optional[dict]) -> ItemStats:
            x = x or {}
            return ItemStats(
                total=int(x.get("total", 0)),
                by_project={norm_id(k): int(v) for k, v in (x.get("by_project") or {}).items()},
                by_area_topic={norm_id(k): int(v) for k, v in (x.get("by_area_topic") or {}).items()},
                inbox=[InboxItem(norm_id(i["id"]), i.get("name") or "") for i in x.get("inbox") or []],
            )

        return cls(
            source=d.get("source", "file"),
            taken_at=d.get("taken_at", ""),
            areas=[NotionArea(norm_id(a["id"]), a["name"], bool(a.get("archived")),
                              a.get("local_path"), a.get("local_folder")) for a in d.get("areas", [])],
            topics=[
                NotionTopic(norm_id(t["id"]), t["name"], norm_id(t.get("area_id")), bool(t.get("archived")),
                            t.get("local_path"), t.get("local_folder"))
                for t in d.get("topics", [])
            ],
            projects=[
                NotionProject(
                    norm_id(p["id"]), p["name"], norm_id(p.get("area_id")), bool(p.get("archived")),
                    bool(p.get("waiting")), p.get("status"), p.get("last_edited"),
                    p.get("local_path"), p.get("local_folder"),
                )
                for p in d.get("projects", [])
            ],
            library=stats(d.get("library")),
            notes=stats(d.get("notes")),
            local_props={"areas_topics": False, "projects": False, **(d.get("local_props") or {})},
            project_fields=dict(d.get("project_fields") or {}),
            library_items=[
                LibraryItem(norm_id(i["id"]), i.get("name") or "", i.get("zotero_key"), i.get("item_type"),
                            i.get("authors"), i.get("year"),
                            [norm_id(x) for x in i.get("projects") or [] if norm_id(x)],
                            [norm_id(x) for x in i.get("area_topics") or [] if norm_id(x)],
                            bool(i.get("archived")))
                for i in d.get("library_items") or []
            ],
        )


# ----------------------------------------------------------------------- plan

# Severity of an action, in the order the report shows them.
AUTO = "auto"   # safe; a later phase does it without asking
ASK = "ask"     # goes to the review queue
FLAG = "flag"   # needs a human decision; the app does nothing
INFO = "info"   # for the record

SEVERITIES = (AUTO, ASK, FLAG, INFO)


@dataclass
class Action:
    severity: str
    code: str                     # machine name, e.g. "link", "create_folder"
    title: str                    # one line for humans
    detail: str = ""
    path: Optional[str] = None    # relative folder path, if any
    notion_id: Optional[str] = None
    notion_name: Optional[str] = None
    kind: Optional[str] = None
    payload: Optional[Dict[str, str]] = None   # e.g. Notion property values to set

    def sort_key(self):
        return (SEVERITIES.index(self.severity), self.code, self.path or "", self.notion_name or "")


@dataclass
class Pair:
    """A folder and the Notion page it belongs to."""

    kind: str
    path: str
    folder_name: str
    notion_id: str
    notion_name: str
    how: str                       # "marker", "exact", "suggested"
    files_in_library: int = 0
    notion_library_items: int = 0
    notion_notes: int = 0


@dataclass
class Plan:
    generated_at: str
    root: str
    notion_source: str
    notion_taken_at: str
    actions: List[Action] = field(default_factory=list)
    pairs: List[Pair] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)

    def by_severity(self, severity: str) -> List[Action]:
        return [a for a in self.actions if a.severity == severity]

    def to_dict(self) -> dict:
        return asdict(self)
