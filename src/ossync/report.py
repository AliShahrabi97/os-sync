"""Render scans and plans as terminal text, Markdown, or JSON."""

from __future__ import annotations

import json
from collections import OrderedDict
from typing import Dict, List

from .model import ASK, AUTO, FLAG, INFO, PROJECT, Action, FsSnapshot, Plan

HEADINGS = {
    AUTO: "Safe: ossync sync does these without asking",
    ASK: "Ask: these go to the review queue",
    FLAG: "Flag: needs your decision; the app does nothing",
    INFO: "Info: for the record",
}

LABELS = {
    "link": "Link folder to page (exact name)",
    "link_suggested": "Close name: link?",
    "possible_duplicate": "Looks like a copy of a linked folder",
    "create_page": "Create Notion page for folder",
    "create_page_archived": "Create archived Notion page for folder",
    "create_folder": "Create folder for Notion page",
    "create_library": "Create missing Library/",
    "create_dir": "Create missing Area sub-folder",
    "set_area": "Fill in missing Area in Notion",
    "rename_page": "Folder renamed: rename the Notion page",
    "rename_folder": "Notion page renamed: rename the folder?",
    "move_from_archived": "Move folder back from _Archived/",
    "folder_unarchived": "Folder left _Archived/, page still archived",
    "folder_missing": "Folder not found (Missing)",
    "folder_name_spaces": "Folder name with spaces around it",
    "trim_title": "Remove spaces around a Notion title",
    "set_local": "Update Local Path / Local Folder in Notion",
    "local_props_missing": "Notion lacks the local properties",
    "move_to_archived": "Move folder to _Archived/",
    "archived_differs": "Folder archived, page not",
    "names_differ": "Linked, but names differ",
    "area_differs": "Folder and page in different Areas",
    "kind_mismatch": "Project/Topic mix-up",
    "duplicate_marker": "Copied folder (same marker)",
    "duplicate_name": "Two folders for one page",
    "ambiguous_name": "Several pages with this name",
    "marker_invalid": "Broken marker file",
    "marker_page_missing": "Marker points to a missing page",
    "page_without_area": "Notion page without Area",
    "page_without_name": "Notion page without title",
    "page_area_unmapped": "Notion page in an unmapped Area",
    "unsafe_folder_name": "Name can't be a folder name",
    "no_notion_area": "Area missing in Notion",
    "area_folder_missing": "Area folder missing",
    "area_not_in_notion": "Area not in Notion",
    "area_without_folder": "Notion Area without folder",
    "file_in_area_root": "Misplaced: file in an Area folder",
    "folder_in_area_root": "Misplaced: folder in an Area folder",
    "file_in_kind_dir": "Misplaced: file in Projects/ or Topics/",
    "folder_in_library": "Misplaced: project folder inside a Library/",
    "reserved_folder": "Skipped '_' folder",
    "loose_file_root": "Loose file on the Desktop",
    "unknown_top_level": "Other Desktop folder (ignored)",
    "archived_without_folder": "Archived pages without folder",
    "library_files_not_in_notion": "Library files not in Notion",
    "library_inbox": "Library inbox",
    "notes_inbox": "Notes inbox",
    "orphan_marker": "Old orphan marker",
}


def _groups(actions: List[Action]) -> "OrderedDict[str, List[Action]]":
    out: "OrderedDict[str, List[Action]]" = OrderedDict()
    for a in actions:
        out.setdefault(a.code, []).append(a)
    return out


# ---------------------------------------------------------------- plan: text


def plan_text(plan: Plan) -> str:
    c = plan.counts
    lines = [
        "OS Sync: plan (read-only; nothing was changed)",
        f"Root: {plan.root}",
        f"Notion: {plan.notion_source}, taken {plan.notion_taken_at}",
        f"{c['folders']} folders, {c['notion_projects']} Notion projects, {c['notion_topics']} Notion topics. "
        f"Paired: {c['pairs_marker']} by marker, {c['pairs_exact']} by exact name, "
        f"{c['pairs_suggested']} suggested.",
        "",
    ]
    for sev in (AUTO, ASK, FLAG, INFO):
        acts = plan.by_severity(sev)
        if not acts:
            continue
        lines.append(f"{sev.upper()} ({len(acts)}) - {HEADINGS[sev]}")
        for code, group in _groups(acts).items():
            lines.append(f"  {LABELS.get(code, code)} ({len(group)})")
            shared = group[0].detail if all(a.detail == group[0].detail for a in group) else None
            if shared and len(group) > 1:
                lines.append(f"      {shared}")
            for a in group:
                lines.append(f"    - {a.title}")
                if a.detail and not (shared and len(group) > 1):
                    lines.append(f"      {a.detail}")
        lines.append("")
    if not plan.actions:
        lines.append("Everything is in sync.")
    return "\n".join(lines).rstrip() + "\n"


# ------------------------------------------------------------ plan: markdown


def _md(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ")


def plan_markdown(plan: Plan) -> str:
    c = plan.counts
    out = [
        f"# Sync plan ({plan.generated_at[:10]})",
        "",
        "*Read-only. Generated by `ossync plan`; nothing was changed in Notion or in the folders.*",
        "",
        f"- Root: `{plan.root}`",
        f"- Notion: {plan.notion_source}, taken {plan.notion_taken_at}",
        f"- {c['folders']} folders · {c['notion_projects']} Notion projects · {c['notion_topics']} Notion topics",
        f"- Paired: {c['pairs_marker']} by marker · {c['pairs_exact']} by exact name · {c['pairs_suggested']} suggested",
        f"- Actions: {c['actions_auto']} safe · {c['actions_ask']} ask · {c['actions_flag']} flag · {c['actions_info']} info",
        "",
    ]
    for sev in (AUTO, ASK, FLAG, INFO):
        acts = plan.by_severity(sev)
        if not acts:
            continue
        out += [f"## {sev.upper()} ({len(acts)}): {HEADINGS[sev].split(': ', 1)[1]}", ""]
        for code, group in _groups(acts).items():
            out += [f"### {LABELS.get(code, code)} ({len(group)})", ""]
            shared = group[0].detail if all(a.detail == group[0].detail for a in group) else None
            if shared:
                out += [f"*{_md(shared)}*", ""]
                out += [f"- {_md(a.title)}" for a in group]
            else:
                out += ["| What | Detail |", "|---|---|"]
                out += [f"| {_md(a.title)} | {_md(a.detail)} |" for a in group]
            out.append("")
    if plan.pairs:
        out += ["## Pairs (folder ↔ Notion page)", "",
                "| Folder | Notion page | How | Files in Library/ | Library items | Notes |",
                "|---|---|---|---|---|---|"]
        for p in plan.pairs:
            out.append(f"| {_md(p.path)} | {_md(p.notion_name)} | {p.how} | {p.files_in_library} | "
                       f"{p.notion_library_items} | {p.notion_notes} |")
        out.append("")
    return "\n".join(out)


def plan_json(plan: Plan) -> str:
    return json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------- scan: text


def scan_text(fs: FsSnapshot) -> str:
    lines = [f"OS Sync: scan of {fs.root} (read-only)", ""]
    by_area: Dict[str, list] = {}
    for f in fs.folders:
        by_area.setdefault(f.area_folder, []).append(f)
    for a in fs.areas:
        if not a.exists:
            lines.append(f"{a.folder}/  (missing)")
            lines.append("")
            continue
        label = a.folder + "/" + ("" if a.folder == a.notion_name else f"  (Notion: {a.notion_name})")
        lines.append(label)
        lib = f"{len(a.library_files)} file(s)" if a.has_library else "MISSING"
        lines.append(f"  Library/: {lib}")
        for kind, sub, has in ((PROJECT, "Projects", a.has_projects), ("topic", "Topics", a.has_topics)):
            items = [f for f in by_area.get(a.folder, []) if f.kind == kind]
            lines.append(f"  {sub}/ ({len(items)})" + ("" if has else "  MISSING"))
            for f in items:
                bits = []
                if f.archived:
                    bits.append("archived")
                if f.marker:
                    bits.append("marker ERROR" if f.marker.error else f"linked {f.marker.notion_page_id[:8]}…")
                bits.append(f"Library: {len(f.library_files)}" if f.has_library else "no Library/")
                prefix = "_Archived/" if f.archived else ""
                lines.append(f"    {prefix}{f.name}  [{', '.join(bits)}]")
        lines.append("")
    if fs.findings:
        lines.append(f"Outside the grammar ({len(fs.findings)})")
        for f in fs.findings:
            lines.append(f"  - {f.rel_path}: {f.message}")
        lines.append("")
    if fs.unknown_top_level:
        lines.append("Other Desktop folders (ignored): " + ", ".join(fs.unknown_top_level))
    if fs.untracked:
        lines.append("Not tracked (.os-ignore): " + ", ".join(fs.untracked))
    if fs.ignored_top_level:
        lines.append("Ignored by config: " + ", ".join(fs.ignored_top_level))
    marked = sum(1 for f in fs.folders if f.marker and not f.marker.error)
    lines.append(f"{len(fs.folders)} Project/Topic folders, {marked} with a marker.")
    return "\n".join(lines).rstrip() + "\n"


def scan_json(fs: FsSnapshot) -> str:
    return json.dumps(fs.to_dict(), ensure_ascii=False, indent=2) + "\n"
