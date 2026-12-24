"""Read the Desktop filing system into an FsSnapshot. Never writes anything.

Only the levels the folder grammar defines are walked:

    <Root>/<Area>/{Projects,Topics,Library}
    <Root>/<Area>/Projects/<Project>/            (and Projects/_Archived/<Project>/)
    <Root>/<Area>/Topics/<Topic>/                (and Topics/_Archived/<Topic>/)
    .../Library/**                               (file names only, for counts)

Everything inside a project folder other than its Library/ and its marker
is free space and is not read (code, data, results...).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from .config import Config
from .model import PROJECT, TOPIC, AreaDir, Finding, FolderEntry, FsSnapshot, Marker, norm_id
from .names import nfc

LIBRARY_FILE_CAP = 5000
LIBRARY_MAX_DEPTH = 4


class ScanError(OSError):
    """The filing system can't be read. Nothing may be concluded from it: an unreadable
    folder must never look like an empty one (its pages would turn Missing)."""


def _entries(path: Path, cfg: Config, strict: bool = False) -> Tuple[List[os.DirEntry], List[os.DirEntry]]:
    """(dirs, files) in ``path``, without hidden or ignored names, sorted.

    ``strict`` is for the levels that hold Areas, Projects and Topics: if macOS
    refuses access there, stop (ScanError) instead of reading it as empty."""
    dirs, files = [], []
    try:
        with os.scandir(path) as it:
            for e in it:
                name = e.name
                if name in cfg.ignore_names or name.startswith("."):
                    continue
                if e.is_dir(follow_symlinks=False):
                    dirs.append(e)
                else:
                    files.append(e)
    except PermissionError as exc:
        if strict:
            raise ScanError(f"macOS doesn't let the app read '{path}'. Allow it in System Settings > "
                            "Privacy & Security > Files and Folders, then sync again.") from exc
    except (FileNotFoundError, NotADirectoryError):
        pass
    key = lambda e: nfc(e.name).casefold()
    return sorted(dirs, key=key), sorted(files, key=key)


def _untracked(path: Path, cfg: Config) -> bool:
    """A Not-Tracked folder: it holds the .os-ignore marker."""
    return (path / cfg.untracked_marker).exists()


def _rel(path: Path, root: Path) -> str:
    return nfc(path.relative_to(root).as_posix())


def read_marker(folder: Path, cfg: Config) -> Optional[Marker]:
    p = folder / cfg.marker_name
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return Marker(None, error=f"unreadable: {exc.__class__.__name__}")
    if not isinstance(data, dict):
        return Marker(None, error="not a JSON object")
    page = norm_id(str(data.get("notion_page_id") or ""))
    if not page:
        return Marker(None, kind=data.get("kind"), error="no valid notion_page_id")
    kind = data.get("kind")
    if kind not in (PROJECT, TOPIC, None):
        return Marker(page, kind=kind, error=f"unknown kind {kind!r}")
    return Marker(page, kind=kind, linked_at=data.get("linked_at"))


def _library_files(lib: Path, root: Path, cfg: Config, findings: List[Finding]) -> List[str]:
    out: List[str] = []

    def walk(d: Path, depth: int) -> None:
        if len(out) >= LIBRARY_FILE_CAP:
            return
        dirs, files = _entries(d, cfg)
        for f in files:
            if depth == 1 and nfc(f.name) in {cfg.zotero.index_name, *cfg.zotero.old_index_names}:
                continue   # the app's own Library/_OS_index.md (or its old name) is not a reading
            out.append(nfc(f.path[len(str(lib)) + 1:].replace(os.sep, "/")))
        for sub in dirs:
            sp = Path(sub.path)
            if _untracked(sp, cfg):
                continue
            # A project/topic folder dropped into a Library by mistake.
            if (sp / cfg.marker_name).exists() or (sp / cfg.library_dir).is_dir():
                findings.append(Finding(
                    "folder_in_library", _rel(sp, root),
                    "Looks like a Project or Topic folder inside a Library/ folder.",
                    "Move it to Projects/ or Topics/.",
                ))
                continue
            if depth < LIBRARY_MAX_DEPTH:
                walk(sp, depth + 1)

    walk(lib, 1)
    return out


def _scan_kind_dir(kind_dir: Path, kind: str, area: str, root: Path, cfg: Config,
                   snap: FsSnapshot, archived: bool = False) -> None:
    dirs, files = _entries(kind_dir, cfg, strict=True)
    label = cfg.projects_dir if kind == PROJECT else cfg.topics_dir
    for f in files:
        snap.findings.append(Finding(
            "file_in_kind_dir", _rel(Path(f.path), root),
            f"File sitting directly in {label}/{'_Archived/' if archived else ''}.",
            f"Move it into one of the {kind} folders.",
        ))
    for d in dirs:
        p = Path(d.path)
        name = nfc(d.name)
        if not archived and name == cfg.archived_dir:
            _scan_kind_dir(p, kind, area, root, cfg, snap, archived=True)
            continue
        if _untracked(p, cfg):
            if (p / cfg.marker_name).is_file():
                snap.findings.append(Finding(
                    "ignore_in_linked_folder", _rel(p, root),
                    f"{cfg.untracked_marker} in a folder linked to Notion; it stays tracked.",
                    f"Remove {cfg.untracked_marker}, or unlink the folder first.",
                ))
            else:
                snap.untracked.append(_rel(p, root))
                continue
        if name.startswith("_"):
            snap.findings.append(Finding(
                "reserved_folder", _rel(p, root),
                "Folder name starts with '_', so it is not treated as a "
                f"{kind}.", "",
            ))
            continue
        lib = p / cfg.library_dir
        has_lib = lib.is_dir()
        entry = FolderEntry(
            kind=kind, area_folder=area, name=name, rel_path=_rel(p, root),
            archived=archived, has_library=has_lib,
            library_files=_library_files(lib, root, cfg, snap.findings) if has_lib else [],
            marker=read_marker(p, cfg),
            orphan_marker=(p / cfg.orphan_marker_name).is_file(),
        )
        snap.folders.append(entry)


def scan(cfg: Config) -> FsSnapshot:
    root = Path(cfg.root)
    snap = FsSnapshot(root=str(root), taken_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if not root.is_dir():
        raise ScanError(f"Root folder not found: {root}")

    top_dirs, top_files = _entries(root, cfg, strict=True)
    mapped = {nfc(k): v for k, v in cfg.area_map.items()}
    ignored = {nfc(n) for n in cfg.ignore_top_level}
    present = {nfc(d.name) for d in top_dirs}

    for f in top_files:
        snap.findings.append(Finding(
            "loose_file_root", nfc(f.name), "Loose file on the Desktop, outside every Area.",
            "File it into an Area, Project or Topic.",
        ))
    for d in top_dirs:
        name = nfc(d.name)
        if name not in mapped and _untracked(Path(d.path), cfg):
            snap.untracked.append(name)
        elif name in ignored or name == nfc(cfg.zotero.inbox_dir):
            snap.ignored_top_level.append(name)
        elif name not in mapped:
            snap.unknown_top_level.append(name)

    for folder, notion_name in sorted(mapped.items()):
        area_path = root / folder
        area = AreaDir(folder=folder, notion_name=notion_name, exists=folder in present)
        snap.areas.append(area)
        if not area.exists:
            continue
        dirs, files = _entries(area_path, cfg, strict=True)
        for f in files:
            snap.findings.append(Finding(
                "file_in_area_root", _rel(Path(f.path), root),
                f"File sitting directly in the {folder} Area folder.",
                "Move it into a Project, a Topic or the Area's Library/.",
            ))
        for d in dirs:
            name = nfc(d.name)
            p = Path(d.path)
            if name == cfg.projects_dir:
                area.has_projects = True
                _scan_kind_dir(p, PROJECT, folder, root, cfg, snap)
            elif name == cfg.topics_dir:
                area.has_topics = True
                _scan_kind_dir(p, TOPIC, folder, root, cfg, snap)
            elif name == cfg.library_dir:
                area.has_library = True
                area.library_files = _library_files(p, root, cfg, snap.findings)
            elif _untracked(p, cfg):
                snap.untracked.append(_rel(p, root))
            else:
                snap.findings.append(Finding(
                    "folder_in_area_root", _rel(p, root),
                    f"Folder directly in the {folder} Area, next to Projects/ and Topics/.",
                    "Move it into Projects/ or Topics/ (or its Library/).",
                ))
    snap.folders.sort(key=lambda e: (e.area_folder, e.kind, e.archived, e.name.casefold()))
    return snap
