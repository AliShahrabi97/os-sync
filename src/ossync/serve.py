"""Phase 7: the engine behind the Mac app (``ossync serve``).

The Swift app starts this process and talks to it in JSON lines:

  app -> engine (stdin)   {"id": 1, "cmd": "approve", "args": {"key": "..."}}
  engine -> app (stdout)  {"id": 1, "ok": true, "message": "Done: ..."}
                          {"event": "view", ...}      what the panel shows (panel_view)
                          {"event": "settings", ...}
                          {"event": "notify", "title": ..., "body": ...}
                          {"event": "fatal", "message": ...}   then the engine stops

The app only draws the view and sends back the command written on a button; every
decision, text and check is here, where it is tested. The engine stops when stdin
closes, so it never outlives the app. Asking before a change is part of the view:
a button with ``confirm`` text must show that text and get a second click.
"""

from __future__ import annotations

import json
import sys
import threading
from dataclasses import asdict
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional

from .config import Config, load_config, setup_problems
from .names import nfc
from .newpages import BadValue, confirm_new, form, load_values, set_value
from .state import LABELS, LIMITS, UNITS, AppLock, BadSetting, Busy, snooze, state_dir, unsnooze
from .watcher import Daemon

APPROVE_LABELS = {
    "rename_folder": "Rename the folder",
    "link_suggested": "Link them",
    "area_differs": "Set the Notion Area",
}
SNOOZE_DAYS = 7


# ------------------------------------------------------------- the view (pure)


def _button(cmd: str, label: str, confirm: Optional[str] = None, **args: str) -> dict:
    return {"cmd": cmd, "label": label, "confirm": confirm, "args": args}


def _row(rid: str, title: str, detail: Optional[str] = None, path: Optional[str] = None,
         url: Optional[str] = None, buttons: Optional[List[dict]] = None,
         fields: Optional[List[dict]] = None) -> dict:
    """``fields``: values the person may set before a button acts (a new page's properties).
    A field of kind choice/toggle/number sends ``page_value`` with its id when changed."""
    return {"id": rid, "title": title, "detail": detail or None, "path": path, "url": url, "buttons": buttons or [],
            "fields": fields or []}


def _section(sid: str, title: str, rows: List[dict], quiet: bool = False,
             buttons: Optional[List[dict]] = None) -> dict:
    """``quiet`` sections don't need the person: closed at first and not in the badge."""
    return {"id": sid, "title": title, "quiet": quiet, "rows": rows, "buttons": buttons or []}


def _hhmm(iso: Optional[str]) -> str:
    try:
        return datetime.fromisoformat(iso or "").strftime("%H:%M")
    except ValueError:
        return "-"


def headline(st: dict, apply: bool) -> str:
    mode = "Applying changes" if apply else "Dry run"
    if st.get("syncing"):
        return f"{mode} · syncing now…"
    run = st.get("last_run") or {}
    if not run:
        return f"{mode} · no sync yet"
    counts = ", ".join(f"{v} {k}" for k, v in (run.get("counts") or {}).items()) or "nothing to do"
    return f"{mode} · last sync {_hhmm(run.get('finished'))} · {counts}"


def _fold_local(items: List[dict]) -> List[dict]:
    """Local Path / Local Folder that only follows another change (a folder made, moved or
    renamed) is not a change of its own: it is said in that change's row instead."""
    places = {(i.get("status"), p) for i in items if i.get("code") != "set_local"
              for p in (i.get("path"), i.get("to")) if p}
    # A new page's Library/ is made with the page: said in the page's row.
    pages = {(i.get("status"), i.get("path")) for i in items if i.get("code") == "create_page"}
    libs = {(i.get("status"), str(PurePosixPath(i.get("path") or "").parent)) for i in items
            if i.get("code") == "create_library"}
    out = []
    for i in items:
        if i.get("code") == "set_local" and (i.get("status"), i.get("path")) in places:
            continue
        if i.get("code") == "create_library" and \
                (i.get("status"), str(PurePosixPath(i.get("path") or "").parent)) in pages:
            continue
        if i.get("code") == "create_page" and (i.get("status"), i.get("path")) in libs:
            i = {**i, "with_library": True}
        if i.get("code") != "set_local" and any(
                j.get("code") == "set_local" and j.get("status") == i.get("status") and j.get("path")
                and j.get("path") in (i.get("path"), i.get("to")) for j in items):
            then = "Then its Notion page gets the new Local Path and Local Folder = Linked."
            i = {**i, "note": f"{i['note']}. {then}" if i.get("note") else then}
        out.append(i)
    return out


def panel_view(st: dict, apply: bool) -> dict:
    """What the panel shows, from the daemon's status. Empty sections are left out."""
    run = st.get("last_run") or {}
    items = _fold_local(run.get("items") or [])
    review = st.get("review") or []
    sections: List[dict] = []

    def rows_of(*statuses: str) -> List[dict]:
        return [_row(f"{i['status']}-{n}", i["title"], i.get("note"), i.get("path"), i.get("notion_url"))
                for n, i in enumerate(items) if i.get("status") in statuses]

    fields_schema = st.get("project_fields") or {}
    values = st.get("new_page_values") or {}

    def new_page_row(n: int, i: dict) -> dict:
        path = i.get("path") or ""
        detail = "Set its properties, then create it." if i.get("kind") == "project" else "Waits for your OK."
        if i.get("with_library"):
            detail += " Its Library/ folder is made with it."
        return _row(f"new-{path}", i["title"], detail, path, None,
                    [_button("create_page", "Create page", "Create this Notion page now, with these properties?",
                             path=path)],
                    form(i.get("kind") or "project", i.get("area"), fields_schema, values.get(nfc(path))))

    pending = [new_page_row(n, i) if i.get("code") == "create_page" and i.get("path") else
               _row(f"{i['status']}-{n}", i["title"], i.get("note"), i.get("path"), i.get("notion_url"))
               for n, i in enumerate(items) if i.get("status") == "would do"]
    if pending:
        n = len(pending)
        pages = sum(1 for r in pending if r["fields"])
        also = f", {'including 1 new Notion page' if pages == 1 else f'including {pages} new Notion pages'}" if pages else ""
        sections.append(_section("pending", "Ready to apply", pending, buttons=[_button(
            "apply", "Apply all", f"Make {'this change' if n == 1 else f'these {n} changes'}{also} now? Everything "
            "is checked again first, and only safe changes are made.")]))
    problems = rows_of("failed", "blocked")
    if problems:
        sections.append(_section("problems", "Didn't work", problems))

    def review_row(r: dict) -> dict:
        b = []
        if r.get("approvable"):
            b.append(_button("approve", APPROVE_LABELS.get(r["code"], "Approve"),
                             "This changes your Desktop or Notion now. Go ahead?", key=r["key"]))
        if r.get("code") == "possible_duplicate" and r.get("path"):
            b.append(_button("confirm_new", "It's a new one",
                             "Treat this folder as new, not a copy? It then gets its own Notion page, like any "
                             "new folder.", key=r["key"]))
        if r.get("untrackable") and r.get("path"):
            b.append(_button("untrack", "Don't track", "The app will leave this folder alone. Go ahead?",
                             path=r["path"]))
        b.append(_button("snooze", "Snooze a week", key=r["key"]))
        return _row(r["key"], r["title"], r.get("detail"), r.get("path"), r.get("notion_url"), b)

    opened = [review_row(r) for r in review if not r.get("snoozed_until")]
    if opened:
        sections.append(_section("review", "To review", opened))
    flags = [_row(f"flag-{f['key']}", f["title"], f.get("detail"), f.get("path"), f.get("notion_url"))
             for f in st.get("flags") or []]
    if flags:
        sections.append(_section("flags", "Needs a decision", flags))
    badge = sum(len(s["rows"]) for s in sections)

    zotero = [_row(f"zotero-{z['path']}", z["label"], None, z["path"], None,
                   [_button("zotero_collection", "Create", "Create this collection in Zotero? Zotero must be open.",
                            path=z["path"])]) for z in st.get("zotero_missing") or []]
    if zotero:
        sections.append(_section("zotero", "No Zotero collection yet", zotero, quiet=True))
    done = rows_of("done")
    if done:
        sections.append(_section("done", "Done in the last sync", done, quiet=True))
    snoozed = [_row(f"snoozed-{r['key']}", r["title"], f"Hidden until {r['snoozed_until'][:10]}", r.get("path"),
                    r.get("notion_url"), [_button("unsnooze", "Show again", key=r["key"])])
               for r in review if r.get("snoozed_until")]
    if snoozed:
        sections.append(_section("snoozed", "Snoozed", snoozed, quiet=True))

    errors = [e for e in (st.get("error"), st.get("watcher_error"), st.get("zotero_error")) if e]
    return {"event": "view", "headline": headline(st, apply), "syncing": bool(st.get("syncing")), "badge": badge,
            "errors": errors, "root": st.get("root"), "sections": sections}


def not_set_up_view(problems: List[str]) -> dict:
    """The panel of an app that has no settings yet: what is missing, nothing to click."""
    later = ("Nothing is synced until then. A setup assistant comes in a later version; for now the "
             "settings file is written by hand: see config.example.toml on the app's GitHub page.")
    rows = [_row(f"setup-{n}", text, later if n == len(problems) - 1 else None) for n, text in enumerate(problems)]
    # The count is what is missing: the panel shows "Nothing needs you" only when it is 0.
    return {"event": "view", "headline": "Not set up yet", "syncing": False, "badge": len(rows),
            "errors": [], "root": None, "sections": [_section("setup", "Before the first sync", rows)]}


def serve_not_set_up(problems: List[str], send: Callable[[dict], None], lines) -> None:
    """Show what is missing and answer every command with it, until the app quits."""
    send(not_set_up_view(problems))
    for line in lines:
        if not line.strip():
            continue
        try:
            rid = json.loads(line).get("id")
        except (ValueError, AttributeError):
            rid = None
        send({"id": rid, "ok": False, "message": "Not set up yet. " + problems[0]})


# ----------------------------------------------------------------- the server


class Refused(RuntimeError):
    """The command can't be done; the message is shown to the person."""


class Server:
    def __init__(self, cfg: Config, send: Callable[[dict], None], make_daemon: Callable[..., Daemon] = Daemon):
        self.cfg, self._send = cfg, send
        self._lock = threading.Lock()
        self._seen: Optional[set] = None
        self._told: Optional[str] = None
        self._status: dict = {}
        self.stop = threading.Event()
        self._jobs: List[threading.Thread] = []
        self.daemon = make_daemon(cfg, on_status=self.on_status, log=lambda m: print(m, file=sys.stderr, flush=True))
        self.send(self.settings_event())
        self.send(self.view())

    def view(self) -> dict:
        """The panel, with the new pages' properties as chosen so far."""
        return panel_view({**self._status, "new_page_values": load_values(self.cfg)}, self.daemon.apply_mode)

    def send(self, msg: dict) -> None:
        with self._lock:
            self._send(msg)

    def settings_event(self) -> dict:
        s = asdict(self.daemon.settings)
        s["ignore_top_level"] = list(self.cfg.ignore_top_level)
        # Folders the app always leaves alone, whatever the list says: shown, never removable.
        always = [{"name": self.cfg.zotero.inbox_dir, "why": "Zotero's inbox, always left alone"}]
        return {"event": "settings", "values": s, "limits": {k: list(v) for k, v in LIMITS.items()},
                "labels": LABELS, "units": UNITS, "always_ignored": always,
                "files": {"config": str(Path(self.cfg.source_path).resolve()) if self.cfg.source_path else None,
                          "journal": str(self.cfg.journal_path) if self.cfg.journal_path else None,
                          "state": str(state_dir(self.cfg))}}

    # -------------------------------------------------------------- events

    def on_status(self, st: dict) -> None:
        self._status = st
        daemon = getattr(self, "daemon", None)
        if daemon is None:
            return   # still starting; __init__ sends the first view
        self.send(self.view())
        if not st.get("syncing"):
            self._notify(st, daemon.settings.notify)

    def _notify(self, st: dict, wanted: bool) -> None:
        """Tell about what is new since the last status; the first one is only the baseline."""
        keys = {r["key"] for r in st.get("review") or [] if not r.get("snoozed_until")}
        run = st.get("last_run") or {}
        if not run:
            return   # nothing has been synced yet, so nothing can be new
        first, new = self._seen is None, keys - (self._seen or set())
        fresh_run = run.get("finished") != self._told
        self._seen, self._told = keys, run.get("finished")
        done = (run.get("counts") or {}).get("done")
        if first or not wanted:
            return
        if new:
            self.send({"event": "notify", "title": "OS Sync",
                       "body": f"{len(new)} new item{'s' if len(new) != 1 else ''} to review"})
        if fresh_run and run.get("applied") and done:
            self.send({"event": "notify", "title": "OS Sync",
                       "body": f"{done} change{'s' if done != 1 else ''} made"})

    # ------------------------------------------------------------ commands

    def handle(self, line: str) -> None:
        """One line from the app. Each command runs in its own thread: a sync can take a while."""
        try:
            msg = json.loads(line)
            cmd, args = msg["cmd"], msg.get("args") or {}
            fn = getattr(self, f"cmd_{cmd}", None)
            if fn is None or not isinstance(args, dict):
                raise ValueError(cmd)
        except (ValueError, KeyError, TypeError) as exc:
            self.send({"id": None, "ok": False, "message": f"Command not understood: {exc}"})
            return

        def work() -> None:
            try:
                out = {"ok": True, "message": fn(**args)}
            except (Refused, BadSetting, BadValue) as exc:
                out = {"ok": False, "message": str(exc)}
            except Busy:
                out = {"ok": False, "message": "Another sync is running. Try again in a moment."}
            except Exception as exc:
                out = {"ok": False, "message": f"Not done: {str(exc)[:300] or exc.__class__.__name__}"}
            self.send({"id": msg.get("id"), **out})

        t = threading.Thread(target=work)
        self._jobs = [j for j in self._jobs if j.is_alive()] + [t]
        t.start()

    def cmd_sync(self) -> None:
        self.daemon.request("Sync now")

    def cmd_apply(self) -> str:
        st = self.daemon.apply_now()
        if st.get("error"):
            raise Refused(st["error"])
        counts = (st.get("last_run") or {}).get("counts") or {}
        bad = counts.get("failed", 0) + counts.get("blocked", 0)
        if bad:
            raise Refused(f"{counts.get('done', 0)} done, {bad} didn't work.")
        return f"{counts.get('done', 0)} done."

    def cmd_approve(self, key: str) -> str:
        res = self.daemon.approve(key)
        bad = [i for i in res.items if i.status not in ("done", "would do")]
        if bad:
            raise Refused("Not done: " + "; ".join(f"{i.action.title} ({i.note})" for i in bad))
        return "Done."

    def cmd_confirm_new(self, key: str) -> str:
        r = next((r for r in self._status.get("review") or []
                  if r.get("key") == key and r.get("code") == "possible_duplicate" and r.get("path")), None)
        if r is None:
            raise Refused("That question is no longer open.")
        confirm_new(self.cfg, r["path"])
        self.daemon.request("confirmed as new")
        return "Confirmed as new."

    def cmd_snooze(self, key: str) -> None:
        snooze(self.cfg, key, SNOOZE_DAYS)
        self.daemon.request("snooze")

    def cmd_unsnooze(self, key: str) -> None:
        unsnooze(self.cfg, key)
        self.daemon.request("show again")

    def cmd_untrack(self, path: str) -> str:
        from .untrack import untrack
        rel = untrack(self.cfg, path, apply=True)
        self.daemon.request("Don't track")
        return f"Not tracked: {rel}"

    def cmd_zotero_collection(self, path: str) -> str:
        # Only a collection the app itself proposed can be created.
        z = next((z for z in self._status.get("zotero_missing") or [] if z["path"] == path), None)
        if z is None:
            raise Refused("That collection is no longer missing.")
        from .zotero_api import ZoteroLocal, find_key
        key = find_key(self.cfg)
        if not key:
            raise Refused("Zotero hasn't given the app permission yet (ossync zotero-authorize).")
        _, created = ZoteroLocal(self.cfg.zotero.local_api, key).ensure_collection(z["parts"])
        if created and self.cfg.journal_path:
            with open(Path(self.cfg.journal_path).expanduser(), "a", encoding="utf-8") as fh:
                fh.write(f"\n## {datetime.now():%Y-%m-%d %H:%M}: Mac app\n" + "".join(
                    f"ZOTERO COLLECTION {c} (undo: delete it in Zotero)\n" for c in created))
        self.daemon.request("Zotero collection")
        return "Created in Zotero." if created else "It was already there."

    def cmd_settings(self, **changes) -> None:
        try:
            self.daemon.update_settings(changes)
        finally:
            self.send(self.settings_event())   # also after a refusal: the app shows what is really set
        self.send(self.view())

    def _waiting_page(self, path: str) -> dict:
        """Only a page the app itself shows as waiting can be set or created."""
        i = next((i for i in (self._status.get("last_run") or {}).get("items") or []
                  if i.get("code") == "create_page" and i.get("status") == "would do"
                  and nfc(i.get("path") or "") == nfc(path)), None)
        if i is None:
            raise Refused("That folder no longer waits for a new page.")
        return i

    def cmd_page_value(self, path: str, field: str, value=None) -> None:
        i = self._waiting_page(path)
        if i.get("kind") != "project":
            raise Refused("Only a new Project has properties to set here.")
        try:
            set_value(self.cfg, path, field, value, self._status.get("project_fields") or {})
        finally:
            self.send(self.view())   # also after a refusal: the panel shows what is really kept

    def cmd_create_page(self, path: str) -> str:
        self._waiting_page(path)
        res = self.daemon.create_page(path)
        bad = [i for i in res.items if i.status != "done"]   # the page and its Library/
        if bad or not res.items:
            raise Refused("Not created: " + ("; ".join(i.note or i.status for i in bad) or "nothing to do"))
        return "Page created."

    # ----------------------------------------------------------------- run

    def run(self, lines) -> None:
        loop = threading.Thread(target=self.daemon.run, args=(self.stop,))
        loop.start()
        try:
            for line in lines:
                if line.strip():
                    self.handle(line)
        finally:   # the app is gone: finish what is running, start nothing new
            self.stop.set()
            for t in [loop, *self._jobs]:
                t.join()


def main(config: Optional[str] = None, root: Optional[str] = None) -> int:
    out = sys.stdout
    sys.stdout = sys.stderr   # nothing else may print into the protocol

    def send(msg: Dict) -> None:
        try:
            out.write(json.dumps(msg, ensure_ascii=True) + "\n")
            out.flush()
        except (BrokenPipeError, ValueError):
            pass   # the app is gone; stdin ends too

    try:
        cfg = load_config(config, root)
        problems = setup_problems(cfg)
        with AppLock(cfg):
            if problems:
                serve_not_set_up(problems, send, sys.stdin)
            else:
                Server(cfg, send).run(sys.stdin)
        return 0
    except (Busy, SystemExit, OSError) as exc:
        send({"event": "fatal", "message": str(exc)})
        return 1
