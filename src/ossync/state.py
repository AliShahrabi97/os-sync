"""Phase 4: what the watcher and the menu-bar app keep between runs.

All of it lives in ``cfg.state_dir`` (default ``~/.config/ossync/state``):
  * ``sync.lock``     one sync at a time, across processes (menu bar, Terminal);
  * ``app.lock``      held while an app (the Mac app, ``watch``) is alive;
  * ``settings.json`` the app's preferences (dry run or apply, poll interval, ...);
  * ``status.json``   the last run: what was done, the review list, errors;
  * ``snoozed.json``  review items hidden until a date.

The config file holds the safety gates (root, data sources, allow lists);
settings.json only holds preferences the menu can change.
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from .config import Config
from .names import nfc

try:
    import fcntl
except ImportError:  # pragma: no cover - not on macOS/Linux
    fcntl = None  # type: ignore


def state_dir(cfg: Config) -> Path:
    d = Path(cfg.state_dir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json(path: Path, data) -> None:
    """Write a JSON file atomically (a reader never sees half a file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------- lock


class Busy(RuntimeError):
    """Another sync is running."""


class SyncLock:
    """``with SyncLock(cfg): ...`` – raises Busy if another sync holds it."""

    name = "sync.lock"
    busy = "another sync is running"

    def __init__(self, cfg: Config):
        self.path = state_dir(cfg) / self.name
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        if fcntl is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                self.fh.close()
                self.fh = None
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise Busy(self.busy) from exc
                raise
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            if fcntl is not None:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            self.fh.close()
            self.fh = None
        return False


class AppLock(SyncLock):
    """One running app per state folder. The system drops the lock if the app dies,
    so "is it held?" is a reliable "is the app alive?" (a saved pid is not)."""

    name = "app.lock"
    busy = "OS Sync is already running (the Mac app, the old menu, or 'ossync watch')"


def app_alive(cfg: Config) -> bool:
    if not (Path(cfg.state_dir).expanduser() / AppLock.name).exists():
        return False
    try:
        with AppLock(cfg):
            return False
    except Busy:
        return True


# --------------------------------------------------------------- settings

# What a person may set, in the setting's own unit: (lowest, highest).
LIMITS = {
    "notion_poll_minutes": (0.5, 1440.0),
    "full_sync_minutes": (5.0, 1440.0),
    "debounce_seconds": (2.0, 600.0),
    "desktop_check_seconds": (1.0, 60.0),
}
VIEWS = ("list", "tabs")
# How each setting is called in the app, and the unit of a number. Messages use these
# names, never the field names, and the app draws the same words.
LABELS = {
    "apply": "Apply changes automatically",
    "watch_desktop": "Watch the Desktop",
    "poll_notion": "Check Notion for changes",
    "notify": "Notifications",
    "view": "Show as",
    "desktop_check_seconds": "Look at the Desktop every",
    "debounce_seconds": "Wait after a change",
    "notion_poll_minutes": "Check Notion every",
    "full_sync_minutes": "Full sync every",
    "ignore_top_level": "Ignored Desktop folders",
}
UNITS = {"desktop_check_seconds": "s", "debounce_seconds": "s", "notion_poll_minutes": "min", "full_sync_minutes": "min"}


class BadSetting(ValueError):
    pass


@dataclass
class Settings:
    apply: bool = False                 # False = dry run: the app only shows what it would do
    watch_desktop: bool = True
    poll_notion: bool = True
    notion_poll_minutes: float = 2.0
    full_sync_minutes: float = 30.0     # safety net: a full sync even when nothing was noticed
    debounce_seconds: float = 10.0      # wait for the Desktop to be quiet this long
    desktop_check_seconds: float = 2.0
    notify: bool = True
    view: str = "list"                  # the panel: one list, or tabs
    # Desktop folders to leave alone. None: use ignore_top_level from the config file.
    ignore_top_level: Optional[List[str]] = None

    @classmethod
    def load(cls, cfg: Config) -> "Settings":
        data = read_json(state_dir(cfg) / "settings.json", {}) or {}
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self, cfg: Config) -> None:
        write_json(state_dir(cfg) / "settings.json", asdict(self))

    def changed(self, changes: dict, cfg: Config) -> "Settings":
        """A checked copy with ``changes``; raises BadSetting and changes nothing if one is wrong."""
        data = asdict(self)
        for k, v in changes.items():
            if k in LIMITS:
                lo, hi = LIMITS[k]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                    raise BadSetting(f"{LABELS[k]}: from {lo:g} to {hi:g} {UNITS[k]}.")
                data[k] = float(v)
            elif k == "view":
                if v not in VIEWS:
                    raise BadSetting(f"{LABELS[k]}: one list or tabs.")
                data[k] = v
            elif k == "ignore_top_level":
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise BadSetting(f"{LABELS[k]}: a list of folder names.")
                names: List[str] = []
                for x in (nfc(x.strip()) for x in v):
                    if not x or x in names or x == nfc(cfg.zotero.inbox_dir):
                        continue   # Zotero's inbox is always left alone; it needs no entry
                    if "/" in x or x in (".", ".."):
                        raise BadSetting(f"'{x}' is not a folder name on the Desktop")
                    if x in {nfc(a) for a in cfg.area_map}:
                        raise BadSetting(f"'{x}' is an Area; it can't be ignored")
                    names.append(x)
                data[k] = names
            elif isinstance(data.get(k), bool):
                if not isinstance(v, bool):
                    raise BadSetting(f"{LABELS.get(k, k)}: on or off.")
                data[k] = v
            else:
                raise BadSetting(f"unknown setting: {k}")
        return Settings(**data)


def apply_overrides(cfg: Config) -> None:
    """Folders ignored in the app's Settings also count for Terminal runs. Only reads."""
    data = read_json(Path(cfg.state_dir).expanduser() / "settings.json", {}) or {}
    names = data.get("ignore_top_level")
    if isinstance(names, list):
        cfg.ignore_top_level = [str(n) for n in names]
    conf = read_json(Path(cfg.state_dir).expanduser() / "confirmed_new.json", []) or []
    cfg.confirmed_new = [nfc(p) for p in conf if isinstance(p, str)]


# ---------------------------------------------------------------- snoozes


def load_snoozes(cfg: Config, now: Optional[datetime] = None) -> Dict[str, str]:
    """Review keys still snoozed -> until (ISO). Expired ones are dropped."""
    now = now or datetime.now().astimezone()
    raw = read_json(state_dir(cfg) / "snoozed.json", {}) or {}
    out = {}
    for key, until in raw.items():
        try:
            if datetime.fromisoformat(until) > now:
                out[key] = until
        except (TypeError, ValueError):
            continue
    return out


def snooze(cfg: Config, key: str, days: float = 7, now: Optional[datetime] = None) -> str:
    now = now or datetime.now().astimezone()
    snoozes = load_snoozes(cfg, now)
    until = (now + timedelta(days=days)).isoformat(timespec="seconds")
    snoozes[key] = until
    write_json(state_dir(cfg) / "snoozed.json", snoozes)
    return until


def unsnooze(cfg: Config, key: str) -> bool:
    snoozes = load_snoozes(cfg)
    found = snoozes.pop(key, None) is not None
    write_json(state_dir(cfg) / "snoozed.json", snoozes)
    return found


# ----------------------------------------------------------------- status


def load_status(cfg: Config) -> dict:
    return read_json(state_dir(cfg) / "status.json", {}) or {}


def save_status(cfg: Config, status: dict) -> None:
    write_json(state_dir(cfg) / "status.json", status)
