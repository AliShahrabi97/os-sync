"""Phase 4: notice changes and trigger ``sync``.

Triggers never decide anything: they only start a full sync (scan + Notion
snapshot + plan + safe actions), which re-checks everything.

  * DesktopWatcher: every few seconds it reads the names of the folders that
    the grammar cares about (Area folders, Projects/, Topics/, _Archived/, each
    Project/Topic folder's marker and Library/). A change starts a sync once
    the Desktop has been quiet for ``debounce_seconds``. It reads names only,
    never file contents; .DS_Store and other clutter are ignored, so opening
    a folder in Finder does not trigger anything. (Plain polling instead of
    FSEvents: standard library only, and testable on any machine.)
  * NotionPoller: every few minutes, two small queries for Projects and Areas
    & Topics pages edited since the last poll. A page edited by someone (not by
    the app's own last sync) starts a sync. Notion keeps edit times to the
    minute, so an edit made in the same minute as the app's own write to that
    page looks like the app's and is caught by the periodic full sync.
  * A full sync every ``full_sync_minutes`` anyway, for what the triggers
    can't see (a page moved to the trash, an edit made while a sync ran).

Dry run unless the settings (or ``ossync watch --apply``) say apply. One sync
at a time, across processes (SyncLock).
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .config import Config
from .executor import (
    DONE, FAILED, LOCAL_TOUCH, NOTION_STRUCTURE, WOULD, SyncError, SyncResult, approvable, approve, review_key,
    sync,
)
from .model import ASK, FLAG, Action, Plan, dashed, norm_id
from .notion import NotionClient, NotionError, fetch_snapshot, find_token
from .reconciler import reconcile
from .scanner import scan
from .names import nfc
from .newpages import keep_only, load_confirmed, load_values
from .state import Busy, Settings, SyncLock, load_snoozes, load_status, save_status

_NOTION_WRITES = NOTION_STRUCTURE | {"set_local", "area_differs"}
_DESKTOP_WRITES = LOCAL_TOUCH | {"create_dir", "create_library"}
_PAGE_IN_NOTE = re.compile(r"page ([0-9a-fA-F-]{32,36})")


class NoToken(RuntimeError):
    pass


def default_client(cfg: Config) -> NotionClient:
    token = find_token(cfg)
    if not token:
        raise NoToken(f"No Notion token (Keychain item '{cfg.notion.keychain_service}' or "
                      f"{cfg.notion.token_env}).")
    return NotionClient(token, cfg.notion.api_version)


def notion_url(page_id: Optional[str]) -> Optional[str]:
    return f"https://www.notion.so/{norm_id(page_id)}" if norm_id(page_id) else None


def _iso(t: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None


# ------------------------------------------------------------------ Desktop


class DesktopWatcher:
    def __init__(self, cfg: Config, debounce: float = 10.0, clock: Callable[[], float] = time.monotonic):
        self.cfg, self.debounce, self.clock = cfg, debounce, clock
        self.last = self.fingerprint()
        self.changed_at: Optional[float] = None
        self.last_change_wall: Optional[float] = None

    def _names(self, d: Path) -> Optional[Tuple[str, ...]]:
        ignore = set(self.cfg.ignore_names)
        try:
            return tuple(sorted(e for e in os.listdir(d) if e not in ignore))
        except OSError:
            return None

    def _mtime(self, p: Path) -> Optional[int]:
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return None

    def fingerprint(self) -> Dict[str, object]:
        """What the grammar cares about, by name only (cheap: a few dozen listdir calls)."""
        cfg, root = self.cfg, Path(self.cfg.root)
        fp: Dict[str, object] = {}
        for area in sorted(cfg.area_map):
            names = self._names(root / area)
            fp[area] = names
            if names is None:
                continue
            for sub in (cfg.projects_dir, cfg.topics_dir):
                kind_dir = root / area / sub
                kids = self._names(kind_dir)
                fp[f"{area}/{sub}"] = kids
                dirs = [kind_dir / k for k in kids or ()]
                arch = kind_dir / cfg.archived_dir
                if arch.is_dir():
                    archived = self._names(arch)
                    fp[f"{area}/{sub}/{cfg.archived_dir}"] = archived
                    dirs += [arch / k for k in archived or ()]
                for d in dirs:
                    if d.name == cfg.archived_dir or d.is_symlink() or not d.is_dir():
                        continue
                    rel = d.relative_to(root).as_posix()
                    fp[rel] = (self._mtime(d / cfg.marker_name), (d / cfg.library_dir).is_dir(),
                               (d / cfg.untracked_marker).exists())
            for k in names:   # other folders in the Area: only whether they are Not Tracked
                d = root / area / k
                if k not in (cfg.projects_dir, cfg.topics_dir, cfg.library_dir) and d.is_dir():
                    fp[f"{area}/{k}#untracked"] = (d / cfg.untracked_marker).exists()
        return fp

    def check(self) -> bool:
        """True once, when a change has been followed by ``debounce`` quiet seconds."""
        fp = self.fingerprint()
        now = self.clock()
        if fp != self.last:
            self.last = fp
            self.changed_at = now
            self.last_change_wall = time.time()
            return False
        if self.changed_at is not None and now - self.changed_at >= self.debounce:
            self.changed_at = None
            return True
        return False

    def after_sync(self, before: Dict[str, object], wrote: bool) -> None:
        """Forget the sync's own Desktop changes, but not the user's.

        If the sync changed the Desktop, the current state becomes the baseline
        (a user change made during those seconds is caught by the periodic
        full sync). Otherwise the baseline is the state the sync started from,
        so anything changed meanwhile still triggers the next sync.
        """
        if wrote:
            self.last = self.fingerprint()
            self.changed_at = None
        else:
            self.last = before
            if self.fingerprint() == before:
                self.changed_at = None


# ------------------------------------------------------------------- Notion


class NotionPoller:
    """Pages of Projects and Areas & Topics edited since the last poll."""

    def __init__(self, cfg: Config, wall: Callable[[], float] = time.time, overlap: float = 120.0):
        self.cfg, self.wall, self.overlap = cfg, wall, overlap
        self.since: Optional[float] = None
        self.seen: Dict[str, str] = {}
        self.ignored: Dict[str, float] = {}
        self.last_poll: Optional[float] = None
        self.last_change: Optional[float] = None

    def _query(self, client, ds: str, since: float) -> List[dict]:
        iso = datetime.fromtimestamp(since, timezone.utc).isoformat(timespec="seconds")
        body: Dict[str, object] = {"page_size": 100, "filter": {
            "timestamp": "last_edited_time", "last_edited_time": {"on_or_after": iso}}}
        out: List[dict] = []
        while True:
            res = client.request("POST", f"data_sources/{ds}/query", body)
            out.extend(res.get("results") or [])
            if not res.get("has_more"):
                return out
            body["start_cursor"] = res.get("next_cursor")

    def poll(self, client) -> List[str]:
        """IDs of pages changed since the last poll (none on the first poll: it sets the baseline)."""
        now = self.wall()
        first = self.since is None
        since = now - 600 if first else self.since
        pages = self._query(client, self.cfg.notion.projects, since) + \
            self._query(client, self.cfg.notion.areas_topics, since)
        current: Dict[str, str] = {}
        changed: List[str] = []
        for pg in pages:
            pid, edited = norm_id(pg.get("id")), pg.get("last_edited_time") or ""
            if not pid:
                continue
            current[pid] = edited
            if first or self.seen.get(pid) == edited:
                continue
            if pid in self.ignored and _ts(edited) <= self.ignored[pid]:
                continue  # the app's own write (same minute or earlier)
            changed.append(pid)
        # Notion rounds last_edited_time to the minute and its index lags a little:
        # overlap the windows and remember what was already seen.
        self.seen = current
        self.since = now - self.overlap
        self.ignored = {k: v for k, v in self.ignored.items() if v >= now - 3600}
        self.last_poll = now
        if changed:
            self.last_change = now
        return changed

    def ignore(self, page_ids) -> None:
        """Pages the app just wrote: their edits up to now are its own."""
        now = self.wall()
        for pid in page_ids:
            if norm_id(pid):
                self.ignored[norm_id(pid)] = now


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return float("inf")   # unreadable: treat as a new edit


# ------------------------------------------------------------------- status


def _action_dict(a: Action, snoozes: Dict[str, str]) -> dict:
    key = review_key(a)
    return {"key": key, "code": a.code, "severity": a.severity, "title": a.title, "detail": a.detail,
            "path": a.path, "notion_id": a.notion_id, "notion_url": notion_url(a.notion_id),
            "approvable": approvable(a), "snoozed_until": snoozes.get(key),
            "untrackable": a.code == "folder_in_area_root" and bool(a.path)}


def _item_dict(i) -> dict:
    d = {"code": i.action.code, "title": i.action.title, "status": i.status, "note": i.note,
         "path": i.action.path, "notion_url": notion_url(i.action.notion_id)}
    if (i.action.payload or {}).get("to"):   # a move: its Local Path row is shown with it
        d["to"] = i.action.payload["to"]
    if i.action.code == "create_page":   # the panel shows its properties (Phase 7.3)
        d["kind"] = i.action.kind
        d["area"] = (i.action.path or "").split("/")[0] or None
    return d


def waiting_pages(res: SyncResult) -> List[str]:
    """Folders whose new page is not created yet (still waiting, or it didn't work)."""
    return [i.action.path for i in res.items if i.action.code == "create_page" and i.status != DONE and i.action.path]


def run_status(res: SyncResult, cfg: Config, trigger: str, started: float, finished: float) -> dict:
    snoozes = load_snoozes(cfg)
    counts: Dict[str, int] = {}
    for i in res.items:
        counts[i.status] = counts.get(i.status, 0) + 1
    return {
        "last_run": {
            "trigger": trigger, "started": _iso(started), "finished": _iso(finished),
            "applied": res.applied, "ok": not counts.get(FAILED), "error": None, "counts": counts,
            "items": [_item_dict(i) for i in res.items],
        },
        "review": [_action_dict(a, snoozes) for a in res.review],
        "flags": [_action_dict(a, snoozes) for a in res.flags],
    }


def library_step(cfg: Config, ns, client, apply: bool, res: SyncResult, log=lambda m: None) -> dict:
    """Phase 5 in every sync: Zotero collections -> Notion relations and Library/_OS_index.md
    (same dry-run/apply mode), merged into ``res``; plus the Projects/Topics without a
    collection. Skipped when Zotero isn't on this computer. A Library problem never stops
    the folder sync: it is reported as zotero_error."""
    out = {"zotero_missing": [], "zotero_error": None}
    if not cfg.zotero.enabled or not cfg.notion.library.strip() \
            or not (Path(cfg.zotero.data_dir).expanduser() / "zotero.sqlite").is_file():
        return out   # no Zotero here, or no Library database named
    from .library import missing_collections, plan_library
    from .library_sync import library_sync
    from .zotero import load_zotero
    try:
        zs = load_zotero(cfg.zotero.data_dir, cfg.zotero.linked_base_dir or None)
        fs = scan(cfg)
        lplan = plan_library(fs, ns, zs, cfg)
        lres = library_sync(lplan, ns, cfg, client, apply=apply)
        res.items.extend(lres.items)
        res.review.extend(lres.review)
        res.flags.extend(lres.flags)
        out["zotero_missing"] = [{"path": rel, "label": " ▸ ".join(parts), "parts": list(parts)}
                                 for rel, parts in missing_collections(zs, fs, cfg)]
        log(f"  library: {len(lres.items)} action(s), review {len(lres.review)}")
    except Exception as exc:
        out["zotero_error"] = f"Library: {exc.__class__.__name__}: {str(exc)[:200]}"
        log(f"  {out['zotero_error']}")
    return out


def zotero_status(cfg: Config) -> dict:
    """Phase 5: Projects/Topics without a Zotero collection, for the menu's one-click create.
    Reads a copy of Zotero's database; nothing at all if Zotero isn't on this computer."""
    if not cfg.zotero.enabled or not (Path(cfg.zotero.data_dir).expanduser() / "zotero.sqlite").is_file():
        return {"zotero_missing": [], "zotero_error": None}
    from .library import missing_collections
    from .zotero import load_zotero
    try:
        zs = load_zotero(cfg.zotero.data_dir, cfg.zotero.linked_base_dir or None)
        miss = missing_collections(zs, scan(cfg), cfg)
    except Exception as exc:
        return {"zotero_missing": [], "zotero_error": f"Zotero: {str(exc)[:200]}"}
    return {"zotero_missing": [{"path": rel, "label": " ▸ ".join(parts), "parts": list(parts)} for rel, parts in miss],
            "zotero_error": None}


def pages_written(res: SyncResult) -> List[str]:
    out = []
    for i in res.items:
        if i.status != DONE:
            continue
        if i.action.code in _NOTION_WRITES and i.action.notion_id:
            out.append(i.action.notion_id)
        m = _PAGE_IN_NOTE.search(i.note or "")
        if m:
            out.append(norm_id(m.group(1)))
    return out


# ------------------------------------------------------------------- daemon


class Daemon:
    """The loop behind ``ossync watch`` and the menu-bar app.

    ``step()`` does one round (check the Desktop, poll Notion if due, run a
    sync if something asked for one); ``run()`` repeats it until stopped.
    The UI calls ``request()``, ``apply_now()``, ``approve()`` from its own
    threads; Notion and the Desktop are only touched under one mutex and the
    cross-process SyncLock.
    """

    def __init__(self, cfg: Config, settings: Optional[Settings] = None,
                 client_factory: Callable[[Config], object] = default_client,
                 snapshot: Callable = fetch_snapshot, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time, log: Optional[Callable[[str], None]] = None,
                 on_status: Optional[Callable[[dict], None]] = None, force_apply: Optional[bool] = None):
        self.cfg = cfg
        self.settings = settings or Settings.load(cfg)
        self.client_factory, self.snapshot = client_factory, snapshot
        self.clock, self.wall = clock, wall
        self.log = log or (lambda msg: None)
        self.on_status = on_status
        self.force_apply = force_apply
        if self.settings.ignore_top_level is not None:
            cfg.ignore_top_level = list(self.settings.ignore_top_level)
        self.desktop = DesktopWatcher(cfg, self.settings.debounce_seconds, clock)
        self.poller = NotionPoller(cfg, wall)
        self._client = None
        self._mutex = threading.Lock()
        self._req_lock = threading.Lock()
        self._requests: List[Tuple[str, Optional[bool]]] = []
        now = clock()
        self.next_desktop = now
        self.next_poll = now
        self.next_full = now + self.settings.full_sync_minutes * 60
        self.retry_at: Optional[float] = None
        prev = load_status(cfg)
        self.status: dict = {k: prev.get(k) for k in ("last_run", "review", "flags", "zotero_missing",
                                                    "project_fields") if k in prev}
        self.status.update(syncing=False, error=None)
        self._publish()
        self.request("start")

    # ------------------------------------------------------------ helpers

    @property
    def apply_mode(self) -> bool:
        return self.settings.apply if self.force_apply is None else self.force_apply

    def client(self):
        if self._client is None:
            self._client = self.client_factory(self.cfg)
        return self._client

    def _publish(self) -> None:
        st = self.status
        st.update({
            "version": 2, "pid": os.getpid(), "root": str(self.cfg.root),
            "config": str(self.cfg.source_path) if self.cfg.source_path else None,
            "mode": "apply" if self.apply_mode else "dry run",
            "watcher": {
                "desktop": self.settings.watch_desktop, "notion": self.settings.poll_notion,
                "last_desktop_change": _iso(self.desktop.last_change_wall),
                "last_notion_poll": _iso(self.poller.last_poll),
                "last_notion_change": _iso(self.poller.last_change),
                "notion_poll_minutes": self.settings.notion_poll_minutes,
                "full_sync_minutes": self.settings.full_sync_minutes,
            },
        })
        try:
            save_status(self.cfg, st)
        except OSError as exc:  # pragma: no cover - disk full or similar
            self.log(f"can't write status.json: {exc}")
        if self.on_status:
            self.on_status(dict(st))

    def request(self, reason: str, apply: Optional[bool] = None) -> None:
        with self._req_lock:
            self._requests.append((reason, apply))

    def update_settings(self, changes: dict) -> Settings:
        """Check, save and use new settings at once (raises BadSetting, changing nothing)."""
        new = self.settings.changed(changes, self.cfg)
        new.save(self.cfg)
        old, self.settings = self.settings, new
        now = self.clock()
        self.desktop.debounce = new.debounce_seconds
        self.next_desktop = min(self.next_desktop, now + new.desktop_check_seconds)
        if new.notion_poll_minutes != old.notion_poll_minutes:
            self.next_poll = now + new.notion_poll_minutes * 60
        if new.full_sync_minutes != old.full_sync_minutes:
            self.next_full = now + new.full_sync_minutes * 60
        if new.ignore_top_level != old.ignore_top_level and new.ignore_top_level is not None:
            self.cfg.ignore_top_level = list(new.ignore_top_level)
            self.request("ignored folders changed")
        if new.apply != old.apply:
            self.request("mode changed")
        return new

    def _take_requests(self) -> Optional[Tuple[str, Optional[bool]]]:
        with self._req_lock:
            if not self._requests:
                return None
            reqs, self._requests = self._requests, []
        reasons = []
        for r, _ in reqs:
            if r not in reasons:
                reasons.append(r)
        applies = [a for _, a in reqs if a is not None]
        return ", ".join(reasons), (any(applies) if applies else None)

    # --------------------------------------------------------------- loop

    def step(self) -> Optional[dict]:
        now = self.clock()
        s = self.settings
        if s.watch_desktop and now >= self.next_desktop:
            self.next_desktop = now + s.desktop_check_seconds
            self.desktop.debounce = s.debounce_seconds
            if self.desktop.check():
                self.request("Desktop change")
        if s.poll_notion and now >= self.next_poll:
            self.next_poll = now + s.notion_poll_minutes * 60
            self._poll()
        if now >= self.next_full:
            self.request("periodic check")
        if self.retry_at is not None and now >= self.retry_at:
            self.retry_at = None
            self.request("retry")
        req = self._take_requests()
        if req:
            return self.run_sync(req[0], req[1])
        return None

    def run(self, stop: threading.Event, tick: float = 0.5) -> None:
        while not stop.is_set():
            try:
                self.step()
            except Exception as exc:  # the loop must survive anything
                self.log(f"error: {exc.__class__.__name__}: {exc}")
            stop.wait(tick)

    def _poll(self) -> None:
        if not self._mutex.acquire(blocking=False):
            return  # a sync is running; it reads Notion anyway
        try:
            changed = self.poller.poll(self.client())
        except Exception as exc:
            self.log(f"Notion poll failed: {exc}")
            self.status["watcher_error"] = f"Notion poll failed: {str(exc)[:200]}"
            self._publish()
            return
        finally:
            self._mutex.release()
        self.status["watcher_error"] = None
        if changed:
            self.log(f"Notion: {len(changed)} page(s) edited")
            self.request(f"Notion change ({len(changed)} page{'s' if len(changed) != 1 else ''})")
        else:
            self._publish()

    # --------------------------------------------------------------- sync

    def _fresh(self, client):
        self.cfg.confirmed_new = load_confirmed(self.cfg)
        ns = self.snapshot(self.cfg, client)
        return ns, reconcile(scan(self.cfg), ns, self.cfg)

    def run_sync(self, trigger: str, apply: Optional[bool] = None, create_pages: bool = False) -> dict:
        """One full sync. New Notion Projects are only created with ``create_pages`` (Apply all):
        an automatic sync shows them and waits for a click, even in apply mode (7.3).
        A new Topic has nothing to choose, so it follows the mode."""
        apply = self.apply_mode if apply is None else apply
        with self._mutex:
            started = self.wall()
            self.status.update(syncing=True, error=None)
            self._publish()
            self.log(f"sync ({'apply' if apply else 'dry run'}): {trigger}")
            try:
                with SyncLock(self.cfg):
                    before = self.desktop.fingerprint()
                    client = self.client()
                    ns, plan = self._fresh(client)
                    res = sync(plan, ns, self.cfg, client, apply=apply, new_pages=load_values(self.cfg),
                               hold_new_pages=not create_pages)
                    keep_only(self.cfg, waiting_pages(res))
                    self.desktop.after_sync(before, any(i.status == DONE and i.action.code in _DESKTOP_WRITES
                                                        for i in res.items))
                    self.poller.ignore(pages_written(res))
                    zstat = library_step(self.cfg, ns, client, apply, res, self.log)
                self.status.update(run_status(res, self.cfg, trigger, started, self.wall()))
                self.status.update(zstat)
                self.status["project_fields"] = ns.project_fields
                done, would = res.count(DONE), res.count(WOULD)
                self.log(f"  done {done}, would do {would}, failed {res.count(FAILED)}, "
                         f"review {len(res.review)}, flags {len(res.flags)}")
            except Busy:
                self.status["error"] = "Another sync is running (Terminal?); trying again in 30 s."
                self.retry_at = self.clock() + 30
                self.log("  busy; retry in 30 s")
            except (NoToken, NotionError, SyncError, OSError) as exc:
                self.status["error"] = str(exc)[:300]
                self.retry_at = self.clock() + 300
                self.log(f"  error: {exc}")
            except Exception as exc:
                self.status["error"] = f"{exc.__class__.__name__}: {str(exc)[:300]}"
                self.retry_at = self.clock() + 300
                self.log(f"  error: {self.status['error']}")
            finally:
                self.status["syncing"] = False
                self.next_full = self.clock() + self.settings.full_sync_minutes * 60
                self._publish()
        return self.status

    def apply_now(self) -> dict:
        """Run one sync with apply, whatever the mode (the menu asks you first)."""
        return self.run_sync("manual apply", apply=True, create_pages=True)

    def create_page(self, path: str) -> SyncResult:
        """Create the one new page of folder ``path`` with its chosen properties, and its Library/
        if it has none (the panel asks first)."""
        with self._mutex:
            with SyncLock(self.cfg):
                client = self.client()
                ns, plan = self._fresh(client)
                if not any(a.code == "create_page" and nfc(a.path or "") == nfc(path) for a in plan.actions):
                    raise SyncError("this folder no longer waits for a new page (already created, renamed or gone?)")
                res = sync(plan, ns, self.cfg, client, apply=True, codes={"create_page", "create_library"}, paths={path},
                           new_pages=load_values(self.cfg))
                self.poller.ignore(pages_written(res))
                self.desktop.after_sync(self.desktop.fingerprint(), True)
            self.log(f"create page {path}: " + "; ".join(f"{i.status} {i.note}".strip() for i in res.items))
        self.request("after create page")
        return res

    def approve(self, key: str) -> SyncResult:
        """Carry out one approved review item (the menu asks you first), then refresh."""
        with self._mutex:
            with SyncLock(self.cfg):
                client = self.client()
                ns, plan = self._fresh(client)
                res = approve(plan, ns, self.cfg, key, client, apply=True)
                self.desktop.after_sync(self.desktop.fingerprint(), True)
                self.poller.ignore(pages_written(res) + [i.action.notion_id for i in res.items
                                                         if i.status == DONE and i.action.notion_id])
            self.log(f"approved {key}: " + "; ".join(f"{i.status} {i.action.title} {i.note}".strip()
                                                   for i in res.items))
        self.request("after approve")
        return res
