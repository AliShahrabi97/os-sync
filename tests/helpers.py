"""Test helpers: temporary folder trees and fake Notion snapshots."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Dict, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ossync.config import Config  # noqa: E402
from ossync.model import (  # noqa: E402
    InboxItem, ItemStats, NotionArea, NotionProject, NotionSnapshot, NotionTopic,
)

AREAS = ["Academia", "Business", "Family", "Health", "Love Life", "Recreation", "Social Life"]


def hexid(n: int) -> str:
    return f"{n:032x}"


AREA_IDS: Dict[str, str] = {name: hexid(i + 1) for i, name in enumerate(AREAS)}

# Made-up data sources of the "real" databases in tests (the built-in defaults are empty
# since 7.4). Not writable unless a test adds them to an allow list.
# Made-up TEST sandbox data sources: writable, as the sandbox was by default before 7.4.
TEST_AREAS_TOPICS = "b0000000-0000-4000-8000-0000000000b1"
TEST_PROJECTS = "b0000000-0000-4000-8000-0000000000b2"
TEST_LIBRARY = "b0000000-0000-4000-8000-0000000000b3"
SAMPLE_DATA_SOURCES = {
    "areas_topics": "a0000000-0000-4000-8000-0000000000a1",
    "projects": "a0000000-0000-4000-8000-0000000000a2",
    "library": "a0000000-0000-4000-8000-0000000000a3",
    "notes": "a0000000-0000-4000-8000-0000000000a4",
}


# The same as a config file; ends inside [notion], so a test can add more notion keys.
SAMPLE_TOML = ("[areas]\n" + "".join(f'"{a}" = "{a}"\n' for a in AREAS) + "[notion]\n"
               + "".join(f'{k} = "{v}"\n' for k, v in SAMPLE_DATA_SOURCES.items()))


def sample_config() -> Config:
    """A set-up config: the seven sample Areas, made-up Notion databases, the TEST ones writable."""
    cfg = Config()
    cfg.area_map = {a: a for a in AREAS}
    cfg.ignore_top_level = ["Screenshots"]
    for key, value in SAMPLE_DATA_SOURCES.items():
        setattr(cfg.notion, key, value)
    cfg.notion.allow_writes_to = [TEST_AREAS_TOPICS, TEST_PROJECTS]
    cfg.notion.allow_structure_writes_to = [TEST_AREAS_TOPICS, TEST_PROJECTS]
    cfg.notion.allow_library_writes_to = [TEST_LIBRARY]
    return cfg


class Tree:
    """A throwaway Desktop. ``Tree().dir("Academia/Projects/X/Library")``."""

    def __init__(self, areas: Iterable[str] = AREAS, full: bool = True):
        self._tmp = tempfile.TemporaryDirectory()
        self._jtmp = tempfile.TemporaryDirectory()  # journal lives outside the scanned tree
        self.root = Path(self._tmp.name)
        self.journal = Path(self._jtmp.name) / "journal.log"
        for a in areas:
            if full:
                for sub in ("Projects", "Topics", "Library"):
                    (self.root / a / sub).mkdir(parents=True)
            else:
                (self.root / a).mkdir()

    def dir(self, rel: str) -> Path:
        p = self.root / rel
        p.mkdir(parents=True, exist_ok=True)
        return p

    def file(self, rel: str, text: str = "x") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def project(self, area: str, name: str, library: bool = True, archived: bool = False,
                marker: Optional[str] = None, kind: str = "project") -> Path:
        base = f"{area}/Projects/" + ("_Archived/" if archived else "") + name
        p = self.dir(base)
        if library:
            self.dir(base + "/Library")
        if marker:
            (p / ".os.json").write_text(json.dumps({"notion_page_id": marker, "kind": kind}))
        return p

    def topic(self, area: str, name: str, library: bool = True, marker: Optional[str] = None) -> Path:
        p = self.dir(f"{area}/Topics/{name}")
        if library:
            self.dir(f"{area}/Topics/{name}/Library")
        if marker:
            (p / ".os.json").write_text(json.dumps({"notion_page_id": marker, "kind": "topic"}))
        return p

    def config(self) -> Config:
        cfg = sample_config()
        cfg.root = self.root
        cfg.journal_path = self.journal
        cfg.state_dir = self.journal.parent / "state"
        return cfg

    def listing(self) -> Dict[str, tuple]:
        """Every path with its size and mtime, to prove nothing was written."""
        out = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            for name in dirnames + filenames:
                p = os.path.join(dirpath, name)
                st = os.lstat(p)
                out[os.path.relpath(p, self.root)] = (st.st_size, st.st_mtime_ns)
        return out

    def cleanup(self) -> None:
        self._tmp.cleanup()
        self._jtmp.cleanup()


class FakeNotion:
    """Builds a NotionSnapshot the way the API adapter would."""

    def __init__(self):
        self.snap = NotionSnapshot(source="fake", taken_at="2026-12-05T00:00:00+00:00")
        # Areas already carry correct Local Path / Local Folder, so they produce no action.
        self.snap.areas = [NotionArea(i, n, local_path=n, local_folder="Linked") for n, i in AREA_IDS.items()]
        self.snap.local_props = {"areas_topics": True, "projects": True}
        self._next = 1000

    def _id(self) -> str:
        self._next += 1
        return hexid(self._next)

    def project(self, name: str, area: Optional[str] = "Academia", archived: bool = False,
                id: Optional[str] = None) -> str:
        pid = id or self._id()
        self.snap.projects.append(NotionProject(pid, name, AREA_IDS.get(area) if area else None, archived))
        return pid

    def topic(self, name: str, area: Optional[str] = "Academia", archived: bool = False) -> str:
        tid = self._id()
        self.snap.topics.append(NotionTopic(tid, name, AREA_IDS.get(area) if area else None, archived))
        return tid

    def library(self, by_project: Optional[Dict[str, int]] = None, inbox: Iterable[str] = ()) -> None:
        self.snap.library = ItemStats(
            total=sum((by_project or {}).values()), by_project=dict(by_project or {}),
            inbox=[InboxItem(self._id(), n) for n in inbox],
        )
