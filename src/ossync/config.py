"""Configuration: where the filing system lives and how it maps to Notion.

The defaults are neutral: no Areas and no Notion databases. Until a config
file (TOML) names them, the app is "not set up" (``setup_problems``) and
syncs nothing. See ``config.example.toml``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# Searched in order when neither --config nor $OSSYNC_CONFIG is given.
# "ossync.toml" in the current folder lets a project folder carry its own settings.
DEFAULT_CONFIG_PATHS = (
    Path("ossync.toml"),
    Path("~/.config/ossync/config.toml"),
)

# Folder name on disk -> Area name in Notion. Empty: each person names their own Areas.
DEFAULT_AREA_MAP: Dict[str, str] = {}


@dataclass
class NotionConfig:
    # Data source IDs (Notion API 2025-09-03 "data sources"). Areas & Topics and
    # Projects are needed; Library and Notes are optional (empty: not read).
    areas_topics: str = ""
    projects: str = ""
    library: str = ""
    notes: str = ""
    # Property names. Titles are found by type, so they need no name.
    prop_type: str = "Type"               # Areas & Topics: status Area/Topic
    prop_root_area: str = "Root Area"     # Areas & Topics -> Area
    prop_project_area: str = "Area"       # Projects -> Area
    prop_archived: str = "Archived"       # checkbox on every database
    prop_waiting: str = "Waiting"         # Projects
    prop_status: str = "Status"           # Projects
    prop_high_priority: str = "High Priority"      # Projects, checkbox (set before Notion, 7.3)
    prop_review_days: str = "Review Frequency (d)"  # Projects, number of days (set before Notion, 7.3)
    prop_item_project: str = "Project"    # Library and Notes -> Project
    prop_item_area_topic: str = "Area/Topic"  # Library and Notes -> Area/Topic
    prop_note_library: str = "Library"    # Notes -> Library
    # Library (Phase 5); Notero writes the first four.
    prop_zotero_uri: str = "Zotero URI"
    prop_item_type: str = "Item Type"
    prop_authors: str = "Authors"
    prop_year: str = "Year"
    prop_local_path: str = "Local Path"   # text, written by the app
    prop_local_folder: str = "Local Folder"  # select: Linked / Create / Missing / Duplicate
    # The only data sources the app may write to. Writes to anything else are
    # refused before they are sent. Default: none.
    allow_writes_to: List[str] = field(default_factory=list)
    # Phase 3: data sources where the app may also create pages and change titles
    # and the Area relation (trim_title, rename_page, set_area, create_page).
    # A separate, stricter list than allow_writes_to. Default: none.
    allow_structure_writes_to: List[str] = field(default_factory=list)
    # Phase 5: Library data sources where the app may ADD Projects / Topics / Areas
    # to a reading (never remove one). Default: none.
    allow_library_writes_to: List[str] = field(default_factory=list)
    # Template for pages the app creates: a template name, a template ID,
    # "default" (the data source's default template) or "none".
    project_template: str = "Project Template"
    topic_template: str = "Topic Template"
    topic_type_value: str = "Topic"       # value of Type for a new Topic
    # Status a new Project gets when nothing is chosen (the template's and Notion's default).
    # Only a different choice is sent when the page is created.
    project_status_default: str = "Not started"
    # Where the token comes from (never stored in a file).
    token_env: str = "NOTION_TOKEN"
    keychain_service: str = "ossync-notion"
    api_version: str = "2025-09-03"


@dataclass
class ZoteroConfig:
    """Phase 5: where Zotero keeps its data, and how the app may talk to it."""

    enabled: bool = True
    data_dir: str = "~/Zotero"
    # Zotero's "Linked Attachment Base Directory" (Settings > Advanced > Files and
    # Folders). Empty: read it from Zotero's prefs.js; if not set there either,
    # linked files with a relative path can't be located.
    linked_base_dir: str = ""
    # Zotero 10 local API (writes need a local API key, stored in the Keychain).
    local_api: str = "http://localhost:23119/api/"
    keychain_service: str = "ossync-zotero"
    key_env: str = "ZOTERO_LOCAL_KEY"
    # Write Library/_OS_index.md in every linked Project and Topic folder (and Area Library/).
    write_index: bool = True
    index_name: str = "_OS_index.md"
    # Earlier names of that file (until 2026-12-24: _index.md). Never read as a reading; the
    # app's own old file is renamed to index_name the next time the index is written.
    old_index_names: List[str] = field(default_factory=lambda: ["_index.md"])
    # ZotMoov's fallback folder on the Desktop (root) for files whose item is in no
    # Area/Project/Topic collection. Known to the app: not an unknown Desktop folder.
    inbox_dir: str = "_Zotero Inbox"


@dataclass
class Config:
    root: Path = Path("~/Desktop").expanduser()
    area_map: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_AREA_MAP))
    # Top-level folders on the Desktop that are known and deliberately ignored.
    ignore_top_level: List[str] = field(default_factory=list)
    # Folders confirmed as new in the panel ("It's a new one"): not asked about as a copy of a
    # similar name. Filled from state/confirmed_new.json, not from the config file.
    confirmed_new: List[str] = field(default_factory=list)
    # Names skipped everywhere (system clutter).
    ignore_names: List[str] = field(
        default_factory=lambda: [".DS_Store", ".localized", "Icon\r", ".tmp.driveupload", "desktop.ini"]
    )
    projects_dir: str = "Projects"
    topics_dir: str = "Topics"
    library_dir: str = "Library"
    archived_dir: str = "_Archived"
    marker_name: str = ".os.json"
    # Not Tracked: a folder holding this (empty) file is left alone, at any level.
    untracked_marker: str = ".os-ignore"
    orphan_marker_name: str = ".os.orphan.json"
    # Notion pages that are archived and have no folder: create one in _Archived?
    # Off by default: old archived pages often have no Area, so no place for a folder.
    create_folders_for_archived: bool = False
    # Fuzzy-name threshold (0..1) for "did you mean" suggestions.
    similarity_threshold: float = 0.82
    # Append-only log of every change on disk, so each one can be undone by hand.
    # Relative paths in a config file are relative to that file's folder.
    journal_path: Optional[Path] = Path("~/.config/ossync/journal.log").expanduser()
    # Phase 4: where the watcher and the menu-bar app keep their state
    # (status.json, settings.json, snoozed.json, sync.lock). Relative paths in a
    # config file are relative to that file's folder.
    state_dir: Path = Path("~/.config/ossync/state").expanduser()
    notion: NotionConfig = field(default_factory=NotionConfig)
    zotero: ZoteroConfig = field(default_factory=ZoteroConfig)
    source_path: Optional[Path] = None

    def area_folder_for(self, notion_area_name: str) -> Optional[str]:
        for folder, name in self.area_map.items():
            if name == notion_area_name:
                return folder
        return None


def setup_problems(cfg: Config) -> List[str]:
    """What is missing before the app can sync; empty when it is set up.

    Nothing is guessed: without Areas and the two Notion databases the app would
    see every folder as unknown and every page as missing.
    """
    where = str(cfg.source_path) if cfg.source_path else "~/.config/ossync/config.toml"
    out: List[str] = []
    if cfg.source_path is None and not cfg.area_map:
        out.append(f"No settings file yet. It goes in {where}.")
    if not cfg.area_map:
        out.append(f"No Areas: add an [areas] table to {where} (folder name = Area name in Notion).")
    missing = [name for name, value in (("areas_topics", cfg.notion.areas_topics),
                                        ("projects", cfg.notion.projects)) if not value.strip()]
    if missing:
        out.append(f"No Notion database for {' and '.join(missing)}: add it under [notion] in {where}.")
    return out


def _load_toml(path: Path) -> dict:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:  # pragma: no cover - depends on Python version
        try:
            import tomli as tomllib  # type: ignore
        except ModuleNotFoundError:
            return parse_simple_toml(path.read_text(encoding="utf-8"), str(path))
    with open(path, "rb") as fh:
        return tomllib.load(fh)


_KEY = r'(?:"(?:[^"\\]|\\.)*"|[A-Za-z0-9_\-]+)'


def _unquote_key(k: str) -> str:
    k = k.strip()
    return json.loads(k) if k.startswith('"') else k


def _value(raw: str, where: str):
    raw = raw.strip()
    if raw.startswith('"'):
        return json.loads(raw)
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip().rstrip(",")
        if not inner:
            return []
        return [_value(x, where) for x in re.findall(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'|[^,\s]+', inner)]
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError:
            raise SystemExit(f"{where}: can't read value {raw!r}")


def _strip_comment(s: str) -> str:
    """Drop a trailing # comment that is not inside quotes."""
    quote = None
    for j, ch in enumerate(s):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return s[:j].rstrip()
    return s


def parse_simple_toml(text: str, where: str = "config") -> dict:
    """The subset of TOML the config uses, for Python < 3.11 without 'tomli'.

    Handles comments, [tables], quoted or bare keys, strings, booleans,
    numbers and one-line arrays.
    """
    data: dict = {}
    table = data
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        n, line = i + 1, lines[i]
        i += 1
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # A multi-line array: join its lines (dropping comments) into one.
        if re.match(r"(" + _KEY + r")\s*=\s*\[", s) and _strip_comment(s).count("[") > _strip_comment(s).count("]"):
            s = _strip_comment(s)
            while i < len(lines) and s.count("[") > s.count("]"):
                s += " " + _strip_comment(lines[i].strip())
                i += 1
            line = s
        m = re.fullmatch(r"\[\s*(" + _KEY + r")\s*\]", s)
        if m:
            table = data.setdefault(_unquote_key(m.group(1)), {})
            continue
        m = re.fullmatch(r"(" + _KEY + r")\s*=\s*(.+?)\s*(#[^\"']*)?", s)
        if not m:
            raise SystemExit(f"{where}:{n}: can't read this line: {line!r}")
        table[_unquote_key(m.group(1))] = _value(m.group(2), f"{where}:{n}")
    return data


def load_config(path: Optional[str] = None, root: Optional[str] = None) -> Config:
    """Build the config: defaults, then the config file, then CLI overrides."""
    cfg = Config()
    candidates = []
    if path:
        candidates.append(Path(path).expanduser())
    elif os.environ.get("OSSYNC_CONFIG"):
        candidates.append(Path(os.environ["OSSYNC_CONFIG"]).expanduser())
    else:
        candidates.extend(p.expanduser() for p in DEFAULT_CONFIG_PATHS)

    for cand in candidates:
        if cand.is_file():
            _apply(cfg, _load_toml(cand), cand.resolve().parent)
            cfg.source_path = cand
            break
        if path:  # an explicitly named file must exist
            raise SystemExit(f"Config file not found: {cand}")

    if root:
        cfg.root = Path(root).expanduser()
    cfg.root = cfg.root.expanduser()
    return cfg


def _apply(cfg: Config, data: dict, base: Optional[Path] = None) -> None:
    notion = data.pop("notion", None)
    zotero = data.pop("zotero", None)
    areas = data.pop("areas", None)
    for key, value in data.items():
        if not hasattr(cfg, key) or key in ("notion", "zotero", "source_path"):
            raise SystemExit(f"Unknown config key: {key}")
        if key in ("root", "journal_path", "state_dir"):
            value = Path(value).expanduser() if value else None
            if value is not None and not value.is_absolute() and base is not None:
                value = base / value
        setattr(cfg, key, value)
    if areas is not None:
        cfg.area_map = dict(areas)
    if notion:
        for key, value in notion.items():
            if not hasattr(cfg.notion, key):
                raise SystemExit(f"Unknown config key: notion.{key}")
            setattr(cfg.notion, key, value)
    if zotero:
        for key, value in zotero.items():
            if not hasattr(cfg.zotero, key):
                raise SystemExit(f"Unknown config key: zotero.{key}")
            setattr(cfg.zotero, key, value)
