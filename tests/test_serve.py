"""Phase 7: the engine service behind the Mac app, the settings it can change, and the
rule that an unreadable folder is never read as an empty one."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import SAMPLE_TOML, FakeNotion, Tree
from ossync import scanner
from ossync.cli import status_text
from ossync.notion import NotionClient
from ossync.scanner import ScanError, scan
from ossync.serve import Server, not_set_up_view, panel_view, serve_not_set_up
from ossync.state import AppLock, BadSetting, Busy, Settings, app_alive, apply_overrides
from ossync.watcher import Daemon
from test_executor import TEST_AT, TEST_PR
from test_watcher import Clock, Transport

SRC = str(Path(__file__).resolve().parents[1] / "src")


def denied(*names):
    """os.scandir that refuses some folders, as macOS does without the Desktop permission."""
    real = os.scandir

    def fake(path):
        if Path(path).name in names:
            raise PermissionError(1, "Operation not permitted")
        return real(path)
    return mock.patch.object(scanner.os, "scandir", fake)


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.cfg.zotero.enabled = False
        self.cfg.notion.areas_topics, self.cfg.notion.projects = TEST_AT, TEST_PR
        self.api = Transport()
        self.clock = Clock()
        self.sent = []

    def make(self, cfg, **kw):
        return Daemon(cfg, client_factory=lambda c: NotionClient("t", transport=self.api, min_interval=0),
                      snapshot=lambda c, client: self.n.snap, clock=self.clock, **kw)

    def server(self):
        return Server(self.cfg, self.sent.append, make_daemon=self.make)

    def call(self, srv, cmd, **args):
        srv.handle(json.dumps({"id": 7, "cmd": cmd, "args": args}))
        for j in srv._jobs:
            j.join()
        return [m for m in self.sent if m.get("id") == 7][-1]

    def view(self):
        return [m for m in self.sent if m.get("event") == "view"][-1]

    def section(self, sid):
        return next((s for s in self.view()["sections"] if s["id"] == sid), None)


class TestUnreadableDesktop(Base):
    def test_scan_stops_instead_of_seeing_nothing(self):
        self.t.project("Academia", "P")
        for name in (self.t.root.name, "Academia", "Projects"):
            with denied(name), self.assertRaises(ScanError):
                scan(self.cfg)

    def test_apply_mode_never_marks_pages_missing(self):
        pid = self.n.project("P")
        pg = next(p for p in self.n.snap.projects if p.id == pid)
        pg.local_path, pg.local_folder = "Academia/Projects/P", "Linked"
        self.t.project("Academia", "P", marker=pid)
        d = self.make(self.cfg, settings=Settings(apply=True))
        with denied("Projects"):
            st = d.step()
        self.assertIn("doesn't let the app read", st["error"])
        self.assertEqual(self.api.writes(), [])

    def test_missing_root_is_an_error_not_a_crash(self):
        d = self.make(self.cfg)
        self.cfg.root = self.t.root / "nope"
        self.assertIn("Root folder not found", d.step()["error"])


class TestSettings(Base):
    def test_checked_before_saving(self):
        d = self.make(self.cfg)
        for bad in ({"notion_poll_minutes": 0}, {"debounce_seconds": "10"}, {"desktop_check_seconds": True},
                    {"apply": 1}, {"view": "grid"}, {"nope": 1}, {"ignore_top_level": ["a/b"]},
                    {"ignore_top_level": ["Academia"]}, {"full_sync_minutes": float("nan")}):
            with self.assertRaises(BadSetting, msg=bad):
                d.update_settings({"notify": False, **bad})
        self.assertTrue(d.settings.notify)
        self.assertFalse((self.cfg.state_dir / "settings.json").exists())

    def test_refusals_use_the_names_in_the_app(self):
        d = self.make(self.cfg)
        with self.assertRaises(BadSetting) as e:
            d.update_settings({"notion_poll_minutes": 0})
        self.assertEqual(str(e.exception), "Check Notion every: from 0.5 to 1440 min.")
        with self.assertRaises(BadSetting) as e:
            d.update_settings({"notify": "yes"})
        self.assertEqual(str(e.exception), "Notifications: on or off.")

    def test_zotero_inbox_is_always_ignored_and_needs_no_entry(self):
        self.t.dir("_Zotero Inbox")
        self.assertNotIn("_Zotero Inbox", scan(self.cfg).unknown_top_level)
        d = self.make(self.cfg)
        d.update_settings({"ignore_top_level": ["_Zotero Inbox", "Games"]})
        self.assertEqual(d.settings.ignore_top_level, ["Games"])
        self.assertNotIn("_Zotero Inbox", scan(self.cfg).unknown_top_level)

    def test_timings_apply_at_once(self):
        d = self.make(self.cfg)
        d.step()
        d.update_settings({"full_sync_minutes": 5, "notion_poll_minutes": 60, "debounce_seconds": 20})
        self.assertEqual(d.desktop.debounce, 20)
        self.clock.t += 5 * 60 + 1
        self.assertEqual(d.step()["last_run"]["trigger"], "periodic check")
        self.assertEqual(Settings.load(self.cfg).full_sync_minutes, 5)

    def test_ignored_folders(self):
        self.t.dir("Screenshots")
        self.t.dir("Games")
        self.assertEqual(scan(self.cfg).unknown_top_level, ["Games"])
        d = self.make(self.cfg)
        d.step()
        d.update_settings({"ignore_top_level": ["Screenshots", " Games ", "Games", ""]})
        self.assertEqual(d.step()["last_run"]["trigger"], "ignored folders changed")
        self.assertEqual(scan(self.cfg).unknown_top_level, [])
        other = self.t.config()                      # a Terminal run uses the same list
        apply_overrides(other)
        self.assertEqual(other.ignore_top_level, ["Screenshots", "Games"])

    def test_app_lock_tells_if_the_app_is_alive(self):
        self.assertFalse(app_alive(self.cfg))
        with AppLock(self.cfg):
            self.assertTrue(app_alive(self.cfg))
            with self.assertRaises(Busy):
                AppLock(self.cfg).__enter__()
        self.assertFalse(app_alive(self.cfg))
        self.assertIn("App: not running", status_text({"syncing": True}, False))
        self.assertNotIn("A sync is running", status_text({"syncing": True}, False))


class TestServer(Base):
    def test_first_messages(self):
        self.server()
        self.assertEqual([m["event"] for m in self.sent], ["settings", "view"])
        self.assertFalse(self.sent[0]["values"]["apply"])
        self.assertEqual(self.view()["sections"], [])

    def test_settings_carry_names_units_and_fixed_folders(self):
        self.server()
        ev = self.sent[0]
        self.assertEqual(set(ev["labels"]), set(ev["values"]))   # every setting has a name in the app
        self.assertEqual(set(ev["units"]), set(ev["limits"]))
        self.assertEqual(ev["always_ignored"][0]["name"], self.cfg.zotero.inbox_dir)

    def test_pending_then_apply(self):
        self.t.dir("Academia/Topics/Brand New")
        srv = self.server()
        srv.daemon.step()
        sec = self.section("pending")
        self.assertEqual(self.view()["badge"], len(sec["rows"]))
        self.assertEqual(sec["buttons"][0]["cmd"], "apply")
        self.assertTrue(sec["buttons"][0]["confirm"])
        self.assertEqual(self.api.writes(), [])        # nothing until the click
        self.assertTrue(self.call(srv, "apply")["ok"])
        self.assertIsNone(self.section("pending"))
        self.assertTrue(self.section("done")["quiet"])
        self.assertEqual(self.view()["badge"], 0)
        self.assertTrue((self.t.root / "Academia/Topics/Brand New/.os.json").is_file())
        self.assertFalse(srv.daemon.settings.apply)    # one-off: the mode stays dry run

    def test_snooze_and_show_again(self):
        self.t.file("Recreation/loose.nb")
        srv = self.server()
        srv.daemon.step()
        row = self.section("review")["rows"][0]
        snooze = next(b for b in row["buttons"] if b["cmd"] == "snooze")
        self.assertTrue(self.call(srv, "snooze", **snooze["args"])["ok"])
        srv.daemon.step()
        self.assertIsNone(self.section("review"))
        back = self.section("snoozed")["rows"][0]["buttons"][0]
        self.call(srv, back["cmd"], **back["args"])
        srv.daemon.step()
        self.assertEqual(len(self.section("review")["rows"]), 1)

    def test_untrack_button(self):
        self.t.dir("Recreation/Stuff")
        srv = self.server()
        srv.daemon.step()
        b = next(b for b in self.section("review")["rows"][0]["buttons"] if b["cmd"] == "untrack")
        self.assertTrue(b["confirm"])
        self.assertTrue(self.call(srv, "untrack", **b["args"])["ok"])
        self.assertTrue((self.t.root / "Recreation/Stuff/.os-ignore").is_file())

    def test_every_button_that_changes_something_asks(self):
        st = {"last_run": {"items": [{"status": "would do", "title": "x"}]},
              "review": [{"key": "k", "code": c, "title": c, "approvable": True, "untrackable": True, "path": "p"}
                         for c in ("rename_folder", "link_suggested", "area_differs")],
              "zotero_missing": [{"path": "p", "label": "l", "parts": ["l"]}]}
        v = panel_view(st, False)
        buttons = [b for s in v["sections"] for b in s["buttons"] + [b for r in s["rows"] for b in r["buttons"]]]
        self.assertEqual({b["cmd"] for b in buttons if not b["confirm"]}, {"snooze"})
        for b in buttons:
            self.assertTrue(hasattr(Server, "cmd_" + b["cmd"]))

    def test_errors_are_answers(self):
        srv = self.server()
        self.assertFalse(self.call(srv, "approve", key="gone")["ok"])
        self.assertFalse(self.call(srv, "settings", debounce_seconds=-1)["ok"])
        self.assertFalse(self.call(srv, "zotero_collection", path="../x")["ok"])
        self.assertFalse(self.call(srv, "untrack", path="/etc")["ok"])
        for line in ("not json", "[]", '{"cmd": "nope"}', '{"cmd": "sync", "args": 3}'):
            srv.handle(line)
            self.assertFalse(self.sent[-1]["ok"])

    def test_notifies_only_about_new_items(self):
        self.t.file("Recreation/a.nb")
        srv = self.server()
        srv.daemon.step()
        self.assertEqual([m for m in self.sent if m.get("event") == "notify"], [])
        self.t.file("Recreation/b.nb")
        srv.daemon.request("x")
        srv.daemon.step()
        self.assertEqual([m["body"] for m in self.sent if m.get("event") == "notify"], ["1 new item to review"])


class TestProcess(Base):
    """The real process: starts, answers, refuses a second copy, and stops with the app."""

    def start(self, cfg):
        env = {k: v for k, v in os.environ.items() if k != "NOTION_TOKEN"}
        env.update(PYTHONPATH=SRC, PYTHONDONTWRITEBYTECODE="1")
        p = subprocess.Popen([sys.executable, "-m", "ossync", "--config", str(cfg), "serve"], env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(p.stdout.close)
        return p

    def test_life_of_the_process(self):
        cfg = self.t.journal.parent / "c.toml"
        cfg.write_text(f'root = "{self.t.root}"\nstate_dir = "state"\njournal_path = "j.log"\n'
                       + SAMPLE_TOML + 'keychain_service = "ossync-test-none"\n[zotero]\nenabled = false\n')
        p = self.start(cfg)
        self.assertEqual(json.loads(p.stdout.readline())["event"], "settings")
        self.assertEqual(json.loads(p.stdout.readline())["event"], "view")
        second = self.start(cfg)
        out, _ = second.communicate(timeout=20)
        self.assertEqual(json.loads(out.splitlines()[-1])["event"], "fatal")
        self.assertIn("already running", out)
        out, _ = p.communicate('{"id": 1, "cmd": "settings", "args": {"view": "tabs"}}\n', timeout=20)
        msgs = [json.loads(x) for x in out.splitlines()]      # every line is valid JSON
        self.assertTrue(next(m for m in msgs if m.get("id") == 1)["ok"])
        self.assertEqual(p.returncode, 0)                      # closing stdin stops it

    def test_not_set_up(self):
        """7.4: a config without Areas or databases: a panel that says so, no sync, still one app."""
        cfg = self.t.journal.parent / "empty.toml"
        cfg.write_text(f'root = "{self.t.root}"\nstate_dir = "state"\njournal_path = "j.log"\n')
        p = self.start(cfg)
        first = json.loads(p.stdout.readline())
        self.assertEqual((first["event"], first["headline"]), ("view", "Not set up yet"))
        second = self.start(cfg)
        out, _ = second.communicate(timeout=20)
        self.assertIn("already running", out)
        out, _ = p.communicate('{"id": 3, "cmd": "sync", "args": {}}\n', timeout=20)
        reply = json.loads(out.splitlines()[-1])
        self.assertEqual((reply["id"], reply["ok"]), (3, False))
        self.assertIn("Not set up yet", reply["message"])
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.t.journal.parent / "j.log").exists())   # nothing was done


class TestNotSetUp(unittest.TestCase):
    def test_view_lists_what_is_missing(self):
        v = not_set_up_view(["No Areas: add them.", "No Notion database for projects."])
        self.assertEqual(v["headline"], "Not set up yet")
        (sec,) = v["sections"]
        self.assertEqual([r["title"] for r in sec["rows"]], ["No Areas: add them.", "No Notion database for projects."])
        self.assertTrue(all(r["buttons"] == [] for r in sec["rows"]))
        self.assertEqual(v["badge"], 2)              # not "Nothing needs you"
        self.assertIsNone(sec["rows"][0]["detail"])
        self.assertIn("Nothing is synced until then", sec["rows"][1]["detail"])

    def test_answers_every_command(self):
        sent = []
        serve_not_set_up(["No Areas."], sent.append, ['{"id": 1, "cmd": "apply"}\n', "\n", "not json\n"])
        self.assertEqual(sent[0]["event"], "view")
        self.assertEqual([(m["id"], m["ok"]) for m in sent[1:]], [(1, False), (None, False)])


if __name__ == "__main__":
    unittest.main()
