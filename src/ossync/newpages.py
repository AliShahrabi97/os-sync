"""Phase 7.3: properties chosen in the panel before a new page goes to Notion.

A new Project or Topic folder becomes a Notion page only after a click (Create page,
or Apply all), even when "Apply changes automatically" is on. Until then the panel
shows the page's properties, and the person may change some of them:

  * Project: Status, Waiting, High Priority, Review Frequency (d). Its Area is shown,
    never edited: the folder's place decides it.
  * Topic: its Root Area, shown only. With nothing to choose, a new Topic does not
    wait: it follows "Apply changes automatically" like every other safe change.

The choices are kept in ``state/new_pages.json``, by folder path, until the page
exists (or the folder is gone). Only a value that differs from what a new page gets
anyway is sent, so a page nobody touched is created exactly as before.

Nothing is written in the code: what can be set comes from the Projects schema in
Notion (``project_fields``), read at every sync. A property that is missing or has
another type is not offered; the Status choices are Notion's own options, so renaming
one in Notion renames it here. The starting values are the Project Template's own
(``template_page``); only without a readable template do they fall back to
``notion.project_status_default``, boxes off and no review frequency.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

from .config import Config
from .names import nfc
from .state import read_json, state_dir, write_json

# field id, config attribute holding the Notion property name, Notion type
FIELDS = (
    ("status", "prop_status", "status"),
    ("waiting", "prop_waiting", "checkbox"),
    ("high_priority", "prop_high_priority", "checkbox"),
    ("review_days", "prop_review_days", "number"),
)
REVIEW_DAYS = (1, 3650)   # whole days, or empty
_ID = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")
FILE = "new_pages.json"
CONFIRMED = "confirmed_new.json"   # folders confirmed as new, not a copy of a similar name


class BadValue(ValueError):
    """The value can't be used; the message is shown to the person."""


# ------------------------------------------------------------------ fields


def template_page(client, cfg: Config) -> Optional[dict]:
    """The Project Template the app uses for new Projects (``notion.project_template``),
    as ``GET pages/ID`` returns it; None if there is none or it can't be told apart."""
    want = nfc(cfg.notion.project_template or "").strip()
    if want.lower() in ("", "none"):
        return None
    if _ID.fullmatch(want):
        match = [{"id": want}]
    else:
        found = client.templates(cfg.notion.projects)
        match = [t for t in found if (t.get("is_default") if want.lower() == "default"
                                      else nfc(t.get("name") or "").strip() == want)]
    if len(match) != 1:
        return None
    return client.request("GET", f"pages/{match[0]['id']}")


def _template_value(template: Optional[dict], name: str, typ: str):
    p = ((template or {}).get("properties") or {}).get(name) or {}
    if p.get("type") != typ:
        return None
    if typ == "status":
        return (p.get("status") or {}).get("name")
    return p.get(typ)


def project_fields(props: Optional[dict], cfg: Config, template: Optional[dict] = None) -> Dict[str, dict]:
    """The fields a new Project may get, from the Projects schema: the ``properties``
    of ``GET data_sources/ID``. ``template``: the Project Template page, whose values
    are the starting ones.

    ``{"status": {"prop": "Status", "type": "status", "options": [...], "default": "Not started"},
    "waiting": {"prop": "Waiting", "type": "checkbox", "default": False}, ...}``
    """
    out: Dict[str, dict] = {}
    for fid, attr, typ in FIELDS:
        name = getattr(cfg.notion, attr)
        p = (props or {}).get(name) or {}
        if p.get("type") != typ:
            continue
        f: dict = {"prop": name, "type": typ}
        if typ == "status":
            opts = [o.get("name") for o in (p.get("status") or {}).get("options") or []
                    if isinstance(o, dict) and o.get("name")]
            if not opts:
                continue
            f["options"] = opts
            start = _template_value(template, name, typ)
            f["default"] = next((x for x in (start, cfg.notion.project_status_default) if x in opts), opts[0])
        elif typ == "checkbox":
            f["default"] = _template_value(template, name, typ) is True
        else:
            start = _template_value(template, name, typ)
            ok = isinstance(start, (int, float)) and not isinstance(start, bool) and start == int(start) \
                and REVIEW_DAYS[0] <= start <= REVIEW_DAYS[1]
            f["default"] = int(start) if ok else None
        out[fid] = f
    return out


def check_value(fid: str, value, fields: Dict[str, dict]):
    """``value`` made ready to store, or BadValue."""
    f = fields.get(fid)
    if f is None:
        raise BadValue(f"'{fid}' can't be set for a new page")
    name = f["prop"]
    if f["type"] == "status":
        if not isinstance(value, str) or value not in f["options"]:
            raise BadValue(f"{name}: choose one of {', '.join(f['options'])}.")
        return value
    if f["type"] == "checkbox":
        if not isinstance(value, bool):
            raise BadValue(f"{name}: on or off.")
        return value
    # number of days: empty, or a whole number in range
    if value is None or value == "":
        return None
    lo, hi = REVIEW_DAYS
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) or not lo <= value <= hi:
        raise BadValue(f"{name}: a whole number of days from {lo} to {hi}, or empty.")
    return int(value)


def chosen(values: Optional[dict], fields: Dict[str, dict]) -> Dict[str, object]:
    """Every field's current value: the stored choice, else the default."""
    values = values or {}
    return {fid: values.get(fid, f["default"]) for fid, f in fields.items()}


def notion_props(values: Optional[dict], fields: Dict[str, dict]) -> Dict[str, dict]:
    """The Notion property bodies for the choices that differ from the default.

    Each stored value is checked again (the file may be old, or Notion's options may
    have changed): BadValue if one can't be used, so the page is not created half-set."""
    out: Dict[str, dict] = {}
    for fid, raw in (values or {}).items():
        v = check_value(fid, raw, fields)
        f = fields[fid]
        if v == f["default"]:
            continue
        if f["type"] == "status":
            out[f["prop"]] = {"status": {"name": v}}
        elif f["type"] == "checkbox":
            out[f["prop"]] = {"checkbox": v}
        else:
            out[f["prop"]] = {"number": v}
    return out


def describe(props: Dict[str, dict]) -> str:
    """For the journal: ``Status 'In progress', Waiting on``."""
    parts = []
    for name, body in props.items():
        if "status" in body:
            parts.append(f"{name} '{body['status']['name']}'")
        elif "checkbox" in body:
            parts.append(f"{name} {'on' if body['checkbox'] else 'off'}")
        elif "number" in body:
            parts.append(f"{name} {body['number']}")
    return ", ".join(parts)


def form(kind: str, area: Optional[str], fields: Dict[str, dict], values: Optional[dict]) -> List[dict]:
    """The fields of one new page, as the panel draws them."""
    out = [{"id": "area", "label": "Area" if kind == "project" else "Root Area", "kind": "fixed",
            "value": area or "?", "options": [], "unit": None}]
    if kind != "project":
        return out
    now = chosen(values, fields)
    for fid, _, _ in FIELDS:
        f = fields.get(fid)
        if f is None:
            continue
        out.append({"id": fid, "label": f["prop"],
                    "kind": {"status": "choice", "checkbox": "toggle", "number": "number"}[f["type"]],
                    "value": now[fid], "options": list(f.get("options") or []),
                    "unit": "days" if f["type"] == "number" else None})
    return out


# ------------------------------------------------------------------- state


def load_values(cfg: Config) -> Dict[str, dict]:
    data = read_json(state_dir(cfg) / FILE, {}) or {}
    return {nfc(k): v for k, v in data.items() if isinstance(v, dict)}


def set_value(cfg: Config, path: str, fid: str, value, fields: Dict[str, dict]) -> Dict[str, dict]:
    """Check and keep one choice for the new page of folder ``path``. Choosing the
    default again forgets the choice."""
    v = check_value(fid, value, fields)
    data = load_values(cfg)
    entry = dict(data.get(nfc(path)) or {})
    if v == fields[fid]["default"]:
        entry.pop(fid, None)
    else:
        entry[fid] = v
    if entry:
        data[nfc(path)] = entry
    else:
        data.pop(nfc(path), None)
    write_json(state_dir(cfg) / FILE, data)
    return data


def keep_only(cfg: Config, paths: Iterable[str]) -> None:
    """Forget the choices and confirmations for folders that no longer wait for a page
    (created, gone, renamed)."""
    data = load_values(cfg)
    keep = {nfc(p) for p in paths}
    left = {k: v for k, v in data.items() if k in keep}
    if left != data:
        write_json(state_dir(cfg) / FILE, left)
    conf = load_confirmed(cfg)
    still = [p for p in conf if p in keep]
    if still != conf:
        write_json(state_dir(cfg) / CONFIRMED, still)


def load_confirmed(cfg: Config) -> List[str]:
    data = read_json(state_dir(cfg) / CONFIRMED, []) or []
    return [nfc(p) for p in data if isinstance(p, str)]


def confirm_new(cfg: Config, path: str) -> None:
    """The person says folder ``path`` is a new Project/Topic, not a copy of a similar one:
    from the next plan on it gets a new page like any other new folder."""
    conf = load_confirmed(cfg)
    if nfc(path) not in conf:
        write_json(state_dir(cfg) / CONFIRMED, conf + [nfc(path)])
