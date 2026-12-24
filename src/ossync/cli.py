"""Command line: ``ossync scan``, ``plan``, ``snapshot`` and ``link``.

scan, plan and snapshot are read-only: the only file they write is the one
you name with ``-o`` or ``--save-snapshot``. ``link`` and ``set-local`` are dry runs unless you
pass ``--apply``. link creates .os.json markers (never overwrites one);
set-local writes only Local Path / Local Folder, only to data sources listed
in notion.allow_writes_to. ``sync`` (Phase 3) carries out every safe action
of the plan (dry run unless ``--apply``); ask actions stay in a review list.
All three log every change in the journal.

Phase 4: ``watch`` runs the watcher in the Terminal (dry run unless
``--apply``),
``status`` shows what the last run left, ``review`` lists the review items
with their keys, ``approve KEY`` carries out one of them (dry run unless
``--apply``) and ``snooze KEY`` hides one for a while.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .config import load_config, setup_problems
from .linker import link, link_text
from .notion import (
    NotionClient, NotionError, WritesNotAllowed, fetch_snapshot, find_token, load_snapshot, save_snapshot,
    write_policy_for,
)
from .executor import ORDER, SyncError, approvable, approve, review_key, review_markdown, sync, sync_text
from .state import AppLock, Busy, SyncLock, app_alive, apply_overrides, load_snoozes, load_status, snooze, unsnooze
from .writer import apply_local, apply_text
from .reconciler import reconcile
from .report import plan_json, plan_markdown, plan_text, scan_json, scan_text
from .scanner import ScanError, scan
from .zotero import ZoteroError, load_zotero, load_zotero_snapshot, save_zotero_snapshot


def _emit(text: str, out: Optional[str]) -> None:
    if out:
        p = Path(out).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"Wrote {p}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def _token(cfg) -> str:
    token = find_token(cfg)
    if not token:
        raise SystemExit(
            "No Notion token. Set the NOTION_TOKEN environment variable, or store it in the "
            f"Keychain:  security add-generic-password -s {cfg.notion.keychain_service} -a notion -w\n"
            "Or pass --notion-snapshot FILE to plan from a saved snapshot."
        )
    return token


def _live_snapshot(cfg, client=None):
    try:
        return fetch_snapshot(cfg, client or NotionClient(_token(cfg), cfg.notion.api_version))
    except NotionError as exc:
        raise SystemExit(f"Notion: {exc}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ossync", description="OS Sync: keeps Desktop folders and a Notion OS in step.")
    ap.add_argument("--version", action="version", version=f"ossync {__version__}")
    ap.add_argument("--config", help="config file (TOML). Default: $OSSYNC_CONFIG or ~/.config/ossync/config.toml")
    ap.add_argument("--root", help="root of the filing system (default: ~/Desktop)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="read the folders and list what is there")
    s.add_argument("--format", choices=("text", "json"), default="text")
    s.add_argument("-o", "--output", help="write to this file instead of the terminal")

    p = sub.add_parser("plan", help="compare folders with Notion and print what a sync would do")
    p.add_argument("--notion-snapshot", metavar="FILE", help="use a saved Notion snapshot instead of the API")
    p.add_argument("--save-snapshot", metavar="FILE", help="also save the Notion snapshot that was used")
    p.add_argument("--format", choices=("text", "md", "json"), default="text")
    p.add_argument("-o", "--output", help="write to this file instead of the terminal")

    k = sub.add_parser("link", help="write .os.json markers for folders matched to a page (dry run by default)")
    k.add_argument("--apply", action="store_true", help="really write the markers")
    k.add_argument("--only", action="append", default=[], metavar="PATH",
                   help="limit to this folder (relative to the root); repeatable")
    k.add_argument("--approve", action="append", default=[], metavar="PATH",
                   help="also link this suggested (close-name) pair; repeatable")
    k.add_argument("--notion-snapshot", metavar="FILE", help="use a saved Notion snapshot instead of the API")

    w = sub.add_parser("set-local", help="update Local Path / Local Folder in Notion (dry run by default)")
    w.add_argument("--apply", action="store_true", help="really send the updates (live Notion only)")
    w.add_argument("--notion-snapshot", metavar="FILE", help="dry run from a saved snapshot")

    y = sub.add_parser("sync", help="carry out the safe actions of the plan (dry run by default)")
    y.add_argument("--apply", action="store_true", help="really act (live Notion only)")
    y.add_argument("--notion-snapshot", metavar="FILE", help="dry run from a saved snapshot")
    y.add_argument("--action", action="append", default=[], choices=ORDER, metavar="CODE",
                   help="only this kind of action; repeatable (" + ", ".join(ORDER) + ")")
    y.add_argument("--review", metavar="FILE", help="also write the review list (ask + flag) as Markdown")

    n = sub.add_parser("snapshot", help="read Notion (API) and save a snapshot file")
    n.add_argument("-o", "--output", required=True)

    wa = sub.add_parser("watch", help="Phase 4: watch the Desktop and Notion and sync on changes (Ctrl-C stops)")
    wa.add_argument("--apply", action="store_true", help="act (default: dry run, only report)")
    wa.add_argument("--once", action="store_true", help="run one sync and stop")

    sub.add_parser("serve", help="Phase 7: the engine behind the Mac app (JSON lines on stdin/stdout)")
    sub.add_parser("status", help="Phase 4: what the last watcher / menu-bar run left in status.json")

    r = sub.add_parser("review", help="Phase 4: list the review items (ask) with their keys")
    r.add_argument("--notion-snapshot", metavar="FILE", help="use a saved Notion snapshot instead of the API")
    r.add_argument("--all", action="store_true", help="also show snoozed items")

    v = sub.add_parser("approve", help="Phase 4: carry out one review item (dry run by default)")
    v.add_argument("key", help="the item's key, from 'ossync review'")
    v.add_argument("--apply", action="store_true", help="really act (live Notion only)")
    v.add_argument("--notion-snapshot", metavar="FILE", help="dry run from a saved snapshot")

    lb = sub.add_parser("library", help="Phase 5: Zotero collections -> Notion relations, and Library/_OS_index.md "
                        "(dry run by default)")
    lb.add_argument("--apply", action="store_true", help="really act (live Notion only)")
    lb.add_argument("--notion-snapshot", metavar="FILE", help="dry run from a saved Notion snapshot")
    lb.add_argument("--zotero-snapshot", metavar="FILE", help="use a saved Zotero snapshot instead of the database")
    lb.add_argument("--action", action="append", default=[], choices=("add_library_relation", "write_index"),
                    metavar="CODE", help="only this kind of action; repeatable (add_library_relation, write_index)")
    lb.add_argument("--review", metavar="FILE", help="also write the review list (ask + flag) as Markdown")
    lb.add_argument("--show-index", metavar="PATH", help="print the _OS_index.md the app would write for this "
                    "Project/Topic folder (relative to the root) and stop")

    zs = sub.add_parser("zotero-snapshot", help="Phase 5: read Zotero (a copy of its database) and save a snapshot")
    zs.add_argument("-o", "--output", required=True)

    zm = sub.add_parser("zotero-migrate", help="Phase 5: file Zotero items into collections that mirror the "
                        "Desktop (dry run by default; only adds)")
    zm.add_argument("--rules", default="zotero-migration.json", metavar="FILE",
                    help="old collection -> folder rules (default: zotero-migration.json)")
    zm.add_argument("--apply", action="store_true", help="really act (Zotero 10 running, after zotero-authorize)")
    zm.add_argument("--notion-snapshot", metavar="FILE", help="use a saved Notion snapshot instead of the API")
    zm.add_argument("--zotero-snapshot", metavar="FILE", help="plan from a saved Zotero snapshot (dry run only)")
    zm.add_argument("--no-notion", action="store_true", help="rules only; ignore Notion's Projects/Topics")
    zm.add_argument("-o", "--output", help="write the plan to this file instead of the terminal")

    zc = sub.add_parser("zotero-collections", help="Phase 5: list linked Projects/Topics with no Zotero collection; "
                        "--apply creates them (Zotero running)")
    zc.add_argument("--apply", action="store_true", help="create them")

    sub.add_parser("zotero-authorize", help="Phase 5: ask Zotero (10+) for a write key; it is kept in the Keychain")

    ut = sub.add_parser("untrack", help="mark a folder as Not Tracked (writes .os-ignore; dry run by default)")
    ut.add_argument("path", help="the folder, relative to the root or absolute")
    ut.add_argument("--apply", action="store_true", help="really write the marker")

    z = sub.add_parser("snooze", help="Phase 4: hide a review item for a while")
    z.add_argument("key")
    z.add_argument("--days", type=float, default=7)
    z.add_argument("--clear", action="store_true", help="show it again")
    return ap


# Commands that only read the app's own state or Zotero: they work before the app is set up.
NO_SETUP_NEEDED = {"status", "review", "snooze", "zotero-snapshot", "zotero-authorize"}


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "serve":
        from .serve import main as serve_main
        return serve_main(args.config, args.root)
    try:
        return _run(args)
    except ScanError as exc:
        raise SystemExit(str(exc))


def _run(args) -> int:
    cfg = load_config(args.config, args.root)
    apply_overrides(cfg)
    problems = setup_problems(cfg)
    if problems and args.cmd not in NO_SETUP_NEEDED:
        raise SystemExit("Not set up yet:\n  " + "\n  ".join(problems))

    if args.cmd == "scan":
        fs = scan(cfg)
        _emit(scan_json(fs) if args.format == "json" else scan_text(fs), args.output)
        return 0

    if args.cmd == "snapshot":
        save_snapshot(_live_snapshot(cfg), args.output)
        print(f"Wrote {Path(args.output).expanduser()}", file=sys.stderr)
        return 0

    if args.cmd == "link":
        fs = scan(cfg)
        ns = load_snapshot(args.notion_snapshot) if args.notion_snapshot else _live_snapshot(cfg)
        res = link(reconcile(fs, ns, cfg), cfg, apply=args.apply, only=args.only, approve=args.approve)
        _emit(link_text(res), None)
        return 0

    if args.cmd == "set-local":
        if args.apply and args.notion_snapshot:
            raise SystemExit("--apply needs live Notion data; leave out --notion-snapshot.")
        client = None
        if args.notion_snapshot:
            ns = load_snapshot(args.notion_snapshot)
        else:
            client = NotionClient(_token(cfg), cfg.notion.api_version)
            ns = _live_snapshot(cfg, client)
        if args.apply:
            try:
                client.write_policy = write_policy_for(cfg, ns)
            except WritesNotAllowed as exc:
                raise SystemExit(str(exc))
        res = apply_local(reconcile(scan(cfg), ns, cfg), cfg, client, apply=args.apply)
        _emit(apply_text(res, args.apply), None)
        return 1 if any(s == "failed" for _, s, _ in res) else 0

    if args.cmd == "zotero-snapshot":
        save_zotero_snapshot(_zotero(cfg, None), args.output)
        print(f"Wrote {Path(args.output).expanduser()}", file=sys.stderr)
        return 0

    if args.cmd == "library":
        return _library(args, cfg)

    if args.cmd == "untrack":
        from .untrack import UntrackError, untrack
        try:
            rel = untrack(cfg, args.path, apply=args.apply)
        except UntrackError as exc:
            raise SystemExit(f"Not done: {exc}")
        print(f"{'Not tracked now' if args.apply else 'Would mark as Not Tracked (add --apply)'}: {rel}")
        return 0

    if args.cmd == "zotero-collections":
        from .library import missing_collections
        from .zotero_api import ZoteroLocal, find_key
        miss = missing_collections(_zotero(cfg, None), scan(cfg), cfg)
        if not miss:
            print("Every linked Project and Topic has a Zotero collection.")
            return 0
        if not args.apply:
            print("No Zotero collection yet (add --apply to create them):")
            for rel, parts in miss:
                print("  " + " ▸ ".join(parts))
            return 0
        key = find_key(cfg)
        if not key:
            raise SystemExit("No Zotero write key: run 'ossync zotero-authorize' first.")
        api = ZoteroLocal(cfg.zotero.local_api, key)
        made = []
        for rel, parts in miss:
            made += api.ensure_collection(parts)[1]
        if made and cfg.journal_path:
            from datetime import datetime
            with open(Path(cfg.journal_path).expanduser(), "a", encoding="utf-8") as fh:
                fh.write(f"\n## {datetime.now():%Y-%m-%d %H:%M}: ossync zotero-collections\n" +
                         "".join(f"ZOTERO COLLECTION {c} (undo: delete it in Zotero)\n" for c in made))
        print("Created: " + (", ".join(made) or "nothing"))
        return 0

    if args.cmd in ("zotero-migrate", "zotero-authorize"):
        return _zotero_cmds(args, cfg)

    if args.cmd in ("watch", "status", "review", "approve", "snooze"):
        return _phase4(args, cfg)

    if args.cmd == "sync":
        if args.apply and args.notion_snapshot:
            raise SystemExit("--apply needs live Notion data; leave out --notion-snapshot.")
        client = None
        if args.notion_snapshot:
            ns = load_snapshot(args.notion_snapshot)
        else:
            client = NotionClient(_token(cfg), cfg.notion.api_version)
            ns = _live_snapshot(cfg, client)
        plan = reconcile(scan(cfg), ns, cfg)
        try:
            with SyncLock(cfg):
                from .newpages import load_values
                res = sync(plan, ns, cfg, client, apply=args.apply, codes=args.action, new_pages=load_values(cfg))
        except Busy:
            raise SystemExit("Another sync is running (the menu-bar app or 'ossync watch'); try again in a moment.")
        except SyncError as exc:
            raise SystemExit(f"Nothing was changed: {exc}")
        _emit(sync_text(res), None)
        if args.review:
            _emit(review_markdown(res, plan.generated_at[:10]), args.review)
        return 1 if res.count("failed") else 0

    # plan
    fs = scan(cfg)
    ns = load_snapshot(args.notion_snapshot) if args.notion_snapshot else _live_snapshot(cfg)
    if args.save_snapshot:
        save_snapshot(ns, args.save_snapshot)
    plan = reconcile(fs, ns, cfg)
    render = {"text": plan_text, "md": plan_markdown, "json": plan_json}[args.format]
    _emit(render(plan), args.output)
    return 0


def _zotero(cfg, snapshot: Optional[str]):
    if snapshot:
        return load_zotero_snapshot(snapshot)
    try:
        return load_zotero(cfg.zotero.data_dir, cfg.zotero.linked_base_dir or None)
    except ZoteroError as exc:
        raise SystemExit(f"Zotero: {exc}")


def _library(args, cfg) -> int:
    from .library import plan_library
    from .library_sync import library_sync, library_text
    if args.apply and args.notion_snapshot:
        raise SystemExit("--apply needs live Notion data; leave out --notion-snapshot.")
    client = None
    if args.notion_snapshot:
        ns = load_snapshot(args.notion_snapshot)
    else:
        client = NotionClient(_token(cfg), cfg.notion.api_version)
        ns = _live_snapshot(cfg, client)
    plan = plan_library(scan(cfg), ns, _zotero(cfg, args.zotero_snapshot), cfg)
    if args.show_index:
        rel = args.show_index.strip("/")
        key = f"{rel}/{cfg.library_dir}/{cfg.zotero.index_name}"
        if key not in plan.indexes:
            raise SystemExit(f"No index for '{rel}': not a linked Project/Topic folder with a {cfg.library_dir}/.")
        _emit(plan.indexes[key], None)
        return 0
    try:
        with SyncLock(cfg):
            res = library_sync(plan, ns, cfg, client, apply=args.apply, codes=args.action)
    except Busy:
        raise SystemExit("Another sync is running (the menu-bar app or 'ossync watch'); try again in a moment.")
    except SyncError as exc:
        raise SystemExit(f"Nothing was changed: {exc}")
    _emit(library_text(res, plan), None)
    if args.review:
        _emit(review_markdown(res, plan.generated_at[:10]), args.review)
    return 1 if res.count("failed") else 0


def _zotero_cmds(args, cfg) -> int:
    from .zotero_api import ZoteroLocal, find_key, store_key
    if args.cmd == "zotero-authorize":
        api = ZoteroLocal(cfg.zotero.local_api)
        print("Zotero shows a dialog now: choose 'Always Allow'.", flush=True)
        key, remember = api.authorize()
        if not remember:
            print("You chose 'Allow' (one write only). Run again and choose 'Always Allow'.")
            return 1
        if store_key(cfg, key):
            print(f"Write key saved in the Keychain ('{cfg.zotero.keychain_service}').")
            return 0
        print(f"Couldn't save it in the Keychain; set {cfg.zotero.key_env} instead.")
        return 1

    from .migrate import apply_migration, load_rules, migration_text, plan_migration
    if args.apply and args.zotero_snapshot:
        raise SystemExit("--apply reads Zotero itself; leave out --zotero-snapshot.")
    rules = load_rules(args.rules)
    ns = None
    if not args.no_notion:
        ns = load_snapshot(args.notion_snapshot) if args.notion_snapshot else _live_snapshot(cfg)
        if not ns.library_items:
            raise SystemExit("This Notion snapshot has no Library items (saved before Phase 5); take a new one.")
    zs = _zotero(cfg, args.zotero_snapshot)
    mp = plan_migration(zs, scan(cfg), ns, cfg, rules)
    if not args.apply:
        _emit(migration_text(mp, zs), args.output)
        return 0
    key = find_key(cfg)
    if not key:
        raise SystemExit("No Zotero write key: run 'ossync zotero-authorize' first.")
    api = ZoteroLocal(cfg.zotero.local_api, key)
    try:
        with SyncLock(cfg):
            done, failed = apply_migration(mp, zs, api, Path(cfg.journal_path).expanduser() if cfg.journal_path
                                           else None)
    except Busy:
        raise SystemExit("Another sync is running (the menu-bar app or 'ossync watch'); try again in a moment.")
    print(f"Done: {done} change(s), {failed} failed. Journal: {cfg.journal_path}")
    return 1 if failed else 0


def _phase4(args, cfg) -> int:
    if args.cmd == "watch":
        import threading
        from datetime import datetime
        from .watcher import Daemon

        def log(msg: str) -> None:
            print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)

        d = Daemon(cfg, log=log, force_apply=args.apply)
        print(f"ossync watch: {'APPLY' if args.apply else 'dry run (add --apply to act)'}; root {cfg.root}; "
              f"state in {cfg.state_dir}. Ctrl-C stops.", flush=True)
        if args.once:
            d.step()
            st = d.status
            return 1 if st.get("error") else 0
        stop = threading.Event()
        try:
            with AppLock(cfg):
                d.run(stop)
        except Busy as exc:
            raise SystemExit(str(exc))
        except KeyboardInterrupt:
            stop.set()
            print("stopped")
        return 0

    if args.cmd == "status":
        st = load_status(cfg)
        if not st:
            print(f"No status yet in {cfg.state_dir} (start 'ossync watch' or the menu-bar app).")
            return 0
        _emit(status_text(st, app_alive(cfg)), None)
        return 0

    if args.cmd == "snooze":
        if args.clear:
            print("Shown again." if unsnooze(cfg, args.key) else "It was not snoozed.")
        else:
            print(f"Snoozed until {snooze(cfg, args.key, args.days)}.")
        return 0

    ns = load_snapshot(args.notion_snapshot) if args.notion_snapshot else None
    client = None
    if ns is None:
        client = NotionClient(_token(cfg), cfg.notion.api_version)
        ns = _live_snapshot(cfg, client)
    plan = reconcile(scan(cfg), ns, cfg)

    if args.cmd == "review":
        snoozes = load_snoozes(cfg)
        items = [a for a in plan.actions if a.severity == "ask"]
        shown = [a for a in items if args.all or review_key(a) not in snoozes]
        if not shown:
            print("Nothing to review." + (f" ({len(items)} snoozed; --all shows them)" if items else ""))
            return 0
        for a in shown:
            key = review_key(a)
            tags = ["can approve" if approvable(a) else "by hand"]
            if key in snoozes:
                tags.append(f"snoozed until {snoozes[key][:10]}")
            print(f"{key}  [{', '.join(tags)}]  {a.title}")
            if a.detail:
                print(f"              {a.detail}")
        hidden = len(items) - len(shown)
        if hidden:
            print(f"\n{hidden} snoozed item(s) hidden; --all shows them.")
        return 0

    # approve
    if args.apply and args.notion_snapshot:
        raise SystemExit("--apply needs live Notion data; leave out --notion-snapshot.")
    try:
        with SyncLock(cfg):
            res = approve(plan, ns, cfg, args.key, client, apply=args.apply)
    except Busy:
        raise SystemExit("Another sync is running (the menu-bar app or 'ossync watch'); try again in a moment.")
    except SyncError as exc:
        raise SystemExit(f"Nothing was changed: {exc}")
    _emit(sync_text(res).replace("ossync sync:", "ossync approve:"), None)
    return 1 if res.count("failed") else 0


def status_text(st: dict, alive: Optional[bool] = None) -> str:
    lines = [] if alive is None else ["App: running" if alive else "App: not running (what follows is from its last run)"]
    lines += [f"Mode: {st.get('mode', '?')}   root: {st.get('root', '?')}"]
    if st.get("syncing") and alive is not False:
        lines.append("A sync is running now.")
    if st.get("error"):
        lines.append(f"Error: {st['error']}")
    if st.get("watcher_error"):
        lines.append(f"Watcher: {st['watcher_error']}")
    run = st.get("last_run") or {}
    if run:
        counts = ", ".join(f"{k} {v}" for k, v in (run.get("counts") or {}).items()) or "nothing to do"
        lines.append(f"Last sync: {(run.get('finished') or '?')[:19]} ({run.get('trigger')}), "
                     f"{'applied' if run.get('applied') else 'dry run'}: {counts}")
        for i in run.get("items") or []:
            lines.append(f"  - {i['status']}: {i['title']}" + (f"  [{i['note']}]" if i.get("note") else ""))
    w = st.get("watcher") or {}
    if w:
        lines.append(f"Desktop watch {'on' if w.get('desktop') else 'off'}, last change {w.get('last_desktop_change') or '-'}; "
                     f"Notion poll {'on' if w.get('notion') else 'off'}, last poll {w.get('last_notion_poll') or '-'}")
    review = [r for r in st.get("review") or [] if not r.get("snoozed_until")]
    lines.append(f"Review: {len(review)}   flags: {len(st.get('flags') or [])}")
    for r in review:
        lines.append(f"  {r['key']}  {'[can approve] ' if r.get('approvable') else ''}{r['title']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
