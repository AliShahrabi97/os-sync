"""Phase 2: Local Path / Local Folder, and the guarded write path."""

import unittest

from helpers import AREA_IDS, TEST_AREAS_TOPICS, TEST_PROJECTS, FakeNotion, Tree, sample_config
from ossync.config import Config
from ossync.linker import link
from ossync.notion import (
    NotionClient, ReadOnlyViolation, WritePolicy, WritesNotAllowed, build_snapshot, local_props_body,
    write_policy_for,
)
from ossync.reconciler import reconcile
from ossync.scanner import scan
from ossync.writer import apply_local


def local(plan):
    return {a.notion_name: a.payload for a in plan.actions if a.code == "set_local"}


class TestPlanLocalProps(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.pid = self.n.project("Tax Forms", area="Business")
        self.t.project("Business", "Tax Forms")

    def tearDown(self):
        self.t.cleanup()

    def plan(self):
        return reconcile(scan(self.cfg), self.n.snap, self.cfg)

    def test_only_marker_pairs_are_linked(self):
        self.assertEqual(local(self.plan()), {})  # exact match, no marker yet
        link(self.plan(), self.cfg, apply=True)
        self.assertEqual(local(self.plan()), {
            "Tax Forms": {"Local Path": "Business/Projects/Tax Forms", "Local Folder": "Linked"}})

    def test_up_to_date_values_produce_nothing(self):
        link(self.plan(), self.cfg, apply=True)
        p = self.n.snap.projects[0]
        p.local_path, p.local_folder = "Business/Projects/Tax Forms", "Linked"
        self.assertEqual(local(self.plan()), {})

    def test_rename_updates_path_only(self):
        link(self.plan(), self.cfg, apply=True)
        p = self.n.snap.projects[0]
        p.local_path, p.local_folder = "Business/Projects/Tax Forms", "Linked"
        (self.t.root / "Business/Projects/Tax Forms").rename(self.t.root / "Business/Projects/Paperwork")
        self.assertEqual(local(self.plan()), {"Tax Forms": {"Local Path": "Business/Projects/Paperwork"}})

    def test_vanished_folder_becomes_missing(self):
        p = self.n.snap.projects[0]
        p.local_path, p.local_folder = "Business/Projects/Gone", "Linked"
        (self.t.root / "Business/Projects/Tax Forms").rename(self.t.root / "Tax Forms elsewhere")
        self.assertEqual(local(self.plan()), {"Tax Forms": {"Local Folder": "Missing"}})

    def test_copied_folder_marks_duplicate(self):
        link(self.plan(), self.cfg, apply=True)
        src = self.t.root / "Business/Projects/Tax Forms/.os.json"
        self.t.dir("Academia/Projects/Tax Forms copy")
        (self.t.root / "Academia/Projects/Tax Forms copy/.os.json").write_text(src.read_text())
        self.assertEqual(local(self.plan()), {"Tax Forms": {"Local Folder": "Duplicate"}})

    def test_area_path_corrected(self):
        self.n.snap.areas[1].local_path = "Bussiness"  # as found in the sandbox
        self.assertEqual(local(self.plan()), {"Business": {"Local Path": "Business"}})

    def test_databases_without_properties(self):
        self.n.snap.local_props = {"areas_topics": False, "projects": False}
        link(self.plan(), self.cfg, apply=True)
        plan = self.plan()
        self.assertEqual(local(plan), {})
        self.assertIn("local_props_missing", [a.code for a in plan.actions])


class TestWriteGuard(unittest.TestCase):
    PAGE = "11111111111111111111111111111111"

    def policy(self):
        return WritePolicy([self.PAGE], ["Local Path", "Local Folder"])

    def test_allows_only_the_two_properties_on_known_pages(self):
        cfg = Config()
        ok = local_props_body(cfg, "Academia/Projects/X", "Linked")
        pol = self.policy()
        self.assertTrue(pol.allows("PATCH", f"pages/{self.PAGE}", ok))
        self.assertFalse(pol.allows("PATCH", "pages/" + "2" * 32, ok))            # other page
        self.assertFalse(pol.allows("PATCH", f"pages/{self.PAGE}",
                                    {"properties": {"Project Name": {"title": []}}}))  # other property
        self.assertFalse(pol.allows("PATCH", f"pages/{self.PAGE}", {**ok, "in_trash": True}))  # trashing
        self.assertFalse(pol.allows("PATCH", f"pages/{self.PAGE}", {"properties": {}}))
        self.assertFalse(pol.allows("POST", "pages", ok))
        self.assertFalse(pol.allows("DELETE", f"blocks/{self.PAGE}", None))

    def test_client_refuses_without_policy(self):
        sent = []
        c = NotionClient("t", transport=lambda m, p, b: sent.append(p) or {}, min_interval=0)
        with self.assertRaises(ReadOnlyViolation):
            c.request("PATCH", f"pages/{self.PAGE}", local_props_body(Config(), "x", "Linked"))
        c.write_policy = self.policy()
        c.request("PATCH", f"pages/{self.PAGE}", local_props_body(Config(), "x", "Linked"))
        self.assertEqual(sent, [f"pages/{self.PAGE}"])

    def test_real_databases_are_not_writable_by_default(self):
        cfg = sample_config()  # points at the made-up "real" databases
        with self.assertRaises(WritesNotAllowed):
            write_policy_for(cfg, FakeNotion().snap)
        cfg = Config()          # built-in defaults: nothing is writable
        cfg.notion.areas_topics, cfg.notion.projects = TEST_AREAS_TOPICS, TEST_PROJECTS
        with self.assertRaises(WritesNotAllowed):
            write_policy_for(cfg, FakeNotion().snap)

    def test_sandbox_is_writable(self):
        cfg = sample_config()
        cfg.notion.areas_topics = TEST_AREAS_TOPICS
        cfg.notion.projects = TEST_PROJECTS
        pol = write_policy_for(cfg, FakeNotion().snap)
        self.assertIn(AREA_IDS["Academia"], pol.pages)


class TestApplyLocal(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.pid = self.n.project("Tax Forms", area="Business")
        self.t.project("Business", "Tax Forms")
        link(reconcile(scan(self.cfg), self.n.snap, self.cfg), self.cfg, apply=True)
        self.sent = []
        self.client = NotionClient("t", transport=lambda m, p, b: self.sent.append((m, p, b)) or {},
                                   min_interval=0, write_policy=WritePolicy([self.pid], ["Local Path", "Local Folder"]))

    def tearDown(self):
        self.t.cleanup()

    def test_dry_run_sends_nothing(self):
        plan = reconcile(scan(self.cfg), self.n.snap, self.cfg)
        res = apply_local(plan, self.cfg, self.client, apply=False)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(res), 1)

    def test_apply_sends_and_journals(self):
        plan = reconcile(scan(self.cfg), self.n.snap, self.cfg)
        apply_local(plan, self.cfg, self.client, apply=True)
        (method, path, body), = self.sent
        self.assertEqual((method, path), ("PATCH", f"pages/{self.pid}"))
        self.assertEqual(body["properties"]["Local Folder"], {"select": {"name": "Linked"}})
        self.assertEqual(body["properties"]["Local Path"]["rich_text"][0]["text"]["content"],
                         "Business/Projects/Tax Forms")
        self.assertIn("NOTION SET Project 'Tax Forms'", self.t.journal.read_text())


class TestSnapshotReadsLocalProps(unittest.TestCase):
    def test_build(self):
        cfg = Config()
        page = {"id": "1" * 32, "properties": {
            "Project Name": {"type": "title", "title": [{"plain_text": "P"}]},
            "Local Path": {"type": "rich_text", "rich_text": [{"plain_text": "Academia/Projects/P"}]},
            "Local Folder": {"type": "select", "select": {"name": "Linked"}}}}
        s = build_snapshot(cfg, [], [page], [], [])
        self.assertEqual((s.projects[0].local_path, s.projects[0].local_folder), ("Academia/Projects/P", "Linked"))
        self.assertEqual(s.local_props, {"areas_topics": False, "projects": True})


if __name__ == "__main__":
    unittest.main()
