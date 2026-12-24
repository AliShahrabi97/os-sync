"""Phase 4: Desktop watcher, Notion poller and the daemon loop (fake clock, fake Notion)."""

import json
import unittest
from datetime import datetime, timezone

from helpers import FakeNotion, Tree
from ossync.executor import review_key
from ossync.model import dashed
from ossync.notion import NotionClient
from ossync.state import Settings, SyncLock, load_snoozes, load_status, snooze, unsnooze
from ossync.watcher import Daemon, DesktopWatcher, NotionPoller
from test_executor import TEST_AT, TEST_PR, FakeAPI


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class TestDesktopWatcher(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.clock = Clock()
        self.w = DesktopWatcher(self.t.config(), debounce=10, clock=self.clock)

    def tearDown(self):
        self.t.cleanup()

    def test_debounce(self):
        self.assertFalse(self.w.check())
        self.t.dir("Academia/Projects/New One")
        self.assertFalse(self.w.check())          # change seen, waiting for quiet
        self.clock.t += 5
        self.t.dir("Academia/Projects/New One/Library")
        self.assertFalse(self.w.check())          # still changing: timer restarts
        self.clock.t += 9
        self.assertFalse(self.w.check())
        self.clock.t += 2
        self.assertTrue(self.w.check())           # quiet for 11 s
        self.clock.t += 20
        self.assertFalse(self.w.check())          # fires once

    def test_finder_clutter_is_ignored(self):
        self.t.project("Academia", "P")
        self.w.last = self.w.fingerprint()
        self.t.file("Academia/Projects/.DS_Store")
        self.t.file("Academia/Projects/P/.DS_Store")
        self.t.file("Academia/Projects/P/Library/paper.pdf")   # Library contents don't matter
        self.assertFalse(self.w.check())
        self.clock.t += 60
        self.assertFalse(self.w.check())

    def test_marker_archived_and_misplaced_files_count(self):
        for change in (lambda: self.t.file("Academia/Projects/P2/.os.json", "{}"),
                       lambda: self.t.dir("Academia/Projects/_Archived/Old"),
                       lambda: self.t.file("Recreation/loose.nb"),
                       lambda: self.t.file("Health/Projects/video.webm")):
            self.w.last = self.w.fingerprint()
            change()
            self.assertNotEqual(self.w.fingerprint(), self.w.last)

    def test_after_sync_keeps_user_changes(self):
        before = self.w.fingerprint()
        self.t.dir("Academia/Topics/Made During Sync")
        self.w.after_sync(before, wrote=False)     # the sync wrote nothing: the change is the user's
        self.assertFalse(self.w.check())
        self.clock.t += 11
        self.assertTrue(self.w.check())

    def test_after_sync_forgets_own_writes(self):
        before = self.w.fingerprint()
        self.t.dir("Academia/Projects/Created By Sync")
        self.w.after_sync(before, wrote=True)
        self.clock.t += 60
        self.assertFalse(self.w.check())


class FakeQuery:
    """data_sources/<id>/query with a last_edited_time filter."""

    def __init__(self):
        self.pages = {}     # id -> (data source, last_edited_time)
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        assert method == "POST" and path.endswith("/query"), path
        ds = path.split("/")[1]
        since = body["filter"]["last_edited_time"]["on_or_after"]
        assert body["filter"]["timestamp"] == "last_edited_time"
        assert since.endswith("+00:00")
        return {"results": [{"id": pid, "last_edited_time": t} for pid, (d, t) in self.pages.items() if d == ds],
                "has_more": False}


class TestNotionPoller(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)
        cfg = self.t.config()
        cfg.notion.areas_topics, cfg.notion.projects = TEST_AT, TEST_PR
        self.wall = Clock(datetime(2026, 12, 6, 1, 3, 30, tzinfo=timezone.utc).timestamp())
        self.p = NotionPoller(cfg, wall=self.wall)
        self.api = FakeQuery()
        self.client = NotionClient("t", transport=self.api, min_interval=0)

    def test_baseline_then_changes(self):
        self.api.pages["a" * 32] = (TEST_PR, "2026-12-06T01:00:00.000Z")
        self.assertEqual(self.p.poll(self.client), [])           # first poll: baseline only
        self.assertEqual(len(self.api.calls), 2)                  # Projects + Areas & Topics
        self.wall.t += 120
        self.assertEqual(self.p.poll(self.client), [])           # same page, same time: nothing
        self.api.pages["a" * 32] = (TEST_PR, "2026-12-06T01:02:00.000Z")
        self.api.pages["b" * 32] = (TEST_AT, "2026-12-06T01:02:00.000Z")
        self.wall.t += 120
        self.assertEqual(sorted(self.p.poll(self.client)), ["a" * 32, "b" * 32])
        self.wall.t += 120
        self.assertEqual(self.p.poll(self.client), [])

    def test_own_writes_are_ignored(self):
        self.p.poll(self.client)
        self.p.ignore([dashed("c" * 32)])                         # the app wrote it at 01:03:30
        self.api.pages["c" * 32] = (TEST_PR, "2026-12-06T01:03:00.000Z")
        self.wall.t += 60
        self.assertEqual(self.p.poll(self.client), [])
        self.api.pages["c" * 32] = (TEST_PR, "2026-12-06T01:05:00.000Z")
        self.wall.t += 60                                          # a person edits it later
        self.assertEqual(self.p.poll(self.client), ["c" * 32])


class Transport(FakeAPI):
    """FakeAPI plus empty answers to the poller's queries."""

    def __call__(self, method, path, body):
        if method == "POST" and path.endswith("/query"):
            self.calls.append((method, path, body))
            return {"results": [], "has_more": False}
        return super().__call__(method, path, body)


class TestDaemon(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.cfg.notion.areas_topics, self.cfg.notion.projects = TEST_AT, TEST_PR
        self.cfg.zotero.enabled = False   # never read the Zotero of the Mac the tests run on
        self.api = Transport()
        self.client = NotionClient("t", transport=self.api, min_interval=0)
        self.clock, self.wall = Clock(), Clock(1_765_000_000.0)
        self.log = []

    def tearDown(self):
        self.t.cleanup()

    def daemon(self, **kw):
        return Daemon(self.cfg, Settings(**kw), client_factory=lambda cfg: self.client,
                      snapshot=lambda cfg, client: self.n.snap, clock=self.clock, wall=self.wall,
                      log=self.log.append)

    def test_starts_with_a_dry_run_and_writes_status(self):
        self.n.project("Only In Notion")
        self.t.file("Recreation/loose.nb")
        d = self.daemon()
        before = self.t.listing()
        d.step()
        st = load_status(self.cfg)
        self.assertEqual(st["mode"], "dry run")
        self.assertEqual(st["last_run"]["trigger"], "start")
        self.assertFalse(st["last_run"]["applied"])
        self.assertEqual(set(st["last_run"]["counts"]), {"would do"})
        self.assertIn("Create the folder 'Academia/Projects/Only In Notion/' with Library/",
                      [i["title"] for i in st["last_run"]["items"]])
        self.assertEqual(st["review"][0]["code"], "file_in_area_root")
        self.assertFalse(st["review"][0]["approvable"])
        self.assertEqual(before, self.t.listing())
        self.assertEqual(self.api.writes(), [])

    def test_desktop_change_triggers_after_debounce(self):
        d = self.daemon(debounce_seconds=10, poll_notion=False)
        d.step()
        self.t.dir("Academia/Topics/Brand New")
        self.clock.t += 2
        self.assertIsNone(d.step())               # change noticed, waiting
        self.clock.t += 11
        st = d.step()
        self.assertEqual(st["last_run"]["trigger"], "Desktop change")
        self.assertIn("Create the Notion Topic 'Brand New' in Academia",
                      [i["title"] for i in st["last_run"]["items"]])

    def test_notion_change_triggers(self):
        d = self.daemon(watch_desktop=False, notion_poll_minutes=2)
        d.step()                                  # start sync + baseline poll
        self.api.calls.clear()
        self.clock.t += 60
        self.assertIsNone(d.step())               # poll not due yet
        orig = Transport.__call__

        def answer(this, method, path, body):
            if path.endswith("/query") and TEST_PR in path:
                return {"results": [{"id": "d" * 32, "last_edited_time": "2026-12-06T01:00:00.000Z"}]}
            return orig(this, method, path, body)

        self.api.__class__ = type("T2", (Transport,), {"__call__": answer})
        self.clock.t += 61
        st = d.step()
        self.assertEqual(st["last_run"]["trigger"], "Notion change (1 page)")

    def test_a_new_project_waits_even_in_apply_mode(self):
        self.t.dir("Academia/Projects/Brand New")
        d = self.daemon(apply=True)
        st = d.step()
        by_code = {i["code"]: i["status"] for i in st["last_run"]["items"]}
        self.assertEqual(by_code, {"create_library": "would do", "create_page": "would do"})   # both wait (7.3)
        self.assertFalse((self.t.root / "Academia/Projects/Brand New/Library").exists())
        self.assertEqual([m for m, p, b in self.api.writes() if m == "POST"], [])
        st = d.apply_now()                         # Apply all creates it
        self.assertEqual(set(st["last_run"]["counts"]), {"done"})
        self.assertEqual(len([b for m, p, b in self.api.writes() if m == "POST"]), 1)

    def test_apply_mode_acts_and_ignores_own_writes(self):
        self.t.dir("Academia/Topics/Brand New")    # a Topic has nothing to choose: created at once
        d = self.daemon(apply=True)
        st = d.step()
        self.assertTrue(st["last_run"]["applied"])
        self.assertEqual(set(st["last_run"]["counts"]), {"done"})
        self.assertIn("create_page", [i["code"] for i in st["last_run"]["items"]])
        created = [b for m, p, b in self.api.writes() if m == "POST"]
        self.assertEqual(len(created), 1)
        self.assertTrue(d.poller.ignored)          # the new page is not "someone's edit"
        self.assertTrue((self.t.root / "Academia/Topics/Brand New/.os.json").is_file())
        self.clock.t += 30
        self.assertIsNone(d.step())                # its own marker write does not retrigger

    def test_busy_lock_retries(self):
        d = self.daemon()
        with SyncLock(self.cfg):
            st = d.step()
        self.assertIn("Another sync is running", st["error"])
        self.clock.t += 31
        st = d.step()
        self.assertIsNone(st["error"])
        self.assertEqual(st["last_run"]["trigger"], "retry")

    def test_token_missing_is_reported(self):
        def no_token(cfg):
            from ossync.watcher import NoToken
            raise NoToken("No Notion token")
        d = Daemon(self.cfg, Settings(), client_factory=no_token, clock=self.clock, wall=self.wall)
        st = d.step()
        self.assertIn("No Notion token", st["error"])

    def test_periodic_full_sync(self):
        d = self.daemon(full_sync_minutes=30, watch_desktop=False, poll_notion=False)
        d.step()
        self.clock.t += 29 * 60
        self.assertIsNone(d.step())
        self.clock.t += 61
        self.assertEqual(d.step()["last_run"]["trigger"], "periodic check")

    def test_approve_through_daemon(self):
        pid = self.n.project("Cell Growth - Organoids")
        pg = next(p for p in self.n.snap.projects if p.id == pid)
        pg.local_path, pg.local_folder = "Academia/Projects/Cell Growth - Organoid", "Linked"
        self.t.project("Academia", "Cell Growth - Organoid", marker=dashed(pid))
        d = self.daemon()
        st = d.step()
        item = next(r for r in st["review"] if r["code"] == "rename_folder")
        self.assertTrue(item["approvable"])
        res = d.approve(item["key"])
        self.assertEqual(res.items[0].status, "done")
        self.assertTrue((self.t.root / "Academia/Projects/Cell Growth - Organoids").is_dir())
        self.assertEqual(d.step()["last_run"]["trigger"], "after approve")


class TestSnoozeAndSettings(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.config()

    def tearDown(self):
        self.t.cleanup()

    def test_snooze_roundtrip(self):
        snooze(self.cfg, "abc", 7)
        self.assertIn("abc", load_snoozes(self.cfg))
        self.assertTrue(unsnooze(self.cfg, "abc"))
        self.assertNotIn("abc", load_snoozes(self.cfg))
        snooze(self.cfg, "old", -1)                # already expired
        self.assertNotIn("old", load_snoozes(self.cfg))

    def test_settings_default_to_dry_run(self):
        s = Settings.load(self.cfg)
        self.assertFalse(s.apply)
        s.notion_poll_minutes = 5
        s.save(self.cfg)
        data = json.loads((self.cfg.state_dir / "settings.json").read_text())
        self.assertEqual(data["notion_poll_minutes"], 5)
        self.assertEqual(Settings.load(self.cfg).notion_poll_minutes, 5)


if __name__ == "__main__":
    unittest.main()
