"""Phase 3: ``ossync sync`` on a temporary Desktop with a fake Notion API."""

import io
import json
import unittest
import urllib.error
from unittest import mock

from helpers import AREA_IDS, FakeNotion, Tree
from ossync.executor import BLOCKED, DONE, FAILED, SKIPPED, WOULD, SyncError, sync
from ossync.model import NotionProject, NotionTopic, dashed, norm_id
from ossync.notion import NotionClient, NotionError, ReadOnlyViolation, SyncPolicy
from ossync.reconciler import reconcile
from ossync.scanner import read_marker, scan

TEST_AT = "b0000000-0000-4000-8000-0000000000b1"
TEST_PR = "b0000000-0000-4000-8000-0000000000b2"
PROJECT_TPL = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TOPIC_TPL = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


# What a new Project may get (Phase 7.3), as the API describes the TEST Projects schema.
STATUS_OPTIONS = ["Not started", "On Hold", "On Going", "In progress", "In progress but derailed", "Done"]
PROJECT_FIELDS = {
    "Status": {"type": "status", "status": {"options": [{"name": o} for o in STATUS_OPTIONS]}},
    "Waiting": {"type": "checkbox", "checkbox": {}},
    "High Priority": {"type": "checkbox", "checkbox": {}},
    "Review Frequency (d)": {"type": "number", "number": {"format": "number"}},
}


class FakeAPI:
    """Answers the few calls the executor makes and records every one."""

    def __init__(self, templates=True):
        self.calls = []
        self.created = 0
        self.templates = templates
        self.fail_patch = set()
        # The Project Template's own values (Phase 7.3: the starting values of a new Project).
        self.template_props = {"Status": {"type": "status", "status": {"name": "Not started"}},
                               "Waiting": {"type": "checkbox", "checkbox": False},
                               "High Priority": {"type": "checkbox", "checkbox": False},
                               "Review Frequency (d)": {"type": "number", "number": None}}

    def schema(self, ds):
        common = {"Local Path": {"type": "rich_text"}, "Local Folder": {"type": "select"},
                  "Archived": {"type": "checkbox"}}
        if ds == TEST_PR:
            return {"properties": {"Project Name": {"type": "title"}, "Area": {"type": "relation"}, **common,
                                   **PROJECT_FIELDS}}
        return {"properties": {"Name": {"type": "title"}, "Root Area": {"type": "relation"},
                               "Type": {"type": "status"}, **common}}

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/templates"):
            if not self.templates:
                return {"templates": []}
            if TEST_PR in path:
                return {"templates": [{"id": PROJECT_TPL, "name": "Project Template", "is_default": True}]}
            return {"templates": [{"id": TOPIC_TPL, "name": "Topic Template", "is_default": False},
                                  {"id": "c" * 32, "name": "Area Template", "is_default": False}]}
        if method == "GET" and path.startswith("data_sources/"):
            return self.schema(path.split("/")[1])
        if method == "GET" and path.startswith("pages/") and norm_id(path[6:]) == norm_id(PROJECT_TPL):
            return {"id": PROJECT_TPL, "properties": self.template_props}
        if method == "POST" and path == "pages":
            self.created += 1
            return {"id": dashed(f"{0xfeed0000 + self.created:032x}")}
        if method == "PATCH":
            if path.split("/")[1] in self.fail_patch:
                raise NotionError("HTTP 500")
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def writes(self):
        return [(m, p, b) for m, p, b in self.calls if m in ("PATCH", "POST") and not p.endswith("/query")]


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.cfg.notion.areas_topics, self.cfg.notion.projects = TEST_AT, TEST_PR
        self.api = FakeAPI()
        self.client = NotionClient("t", transport=self.api, min_interval=0)

    def tearDown(self):
        self.t.cleanup()

    def plan(self):
        return reconcile(scan(self.cfg), self.n.snap, self.cfg)

    def run_sync(self, apply=True, **kw):
        return sync(self.plan(), self.n.snap, self.cfg, self.client, apply=apply, **kw)

    def status(self, res, code):
        return [(i.status, i.note) for i in res.items if i.action.code == code]

    def journal(self):
        return self.t.journal.read_text(encoding="utf-8") if self.t.journal.exists() else ""

    def set_linked(self, pid, path):
        for p in list(self.n.snap.projects) + list(self.n.snap.topics):
            if p.id == pid:
                p.local_path, p.local_folder = path, "Linked"


class TestDryRun(Base):
    def test_nothing_changes_and_nothing_is_sent(self):
        self.t.project("Academia", "New Folder")
        self.n.project("Board Games", area="Love Life")
        self.n.project("Tax Forms", area="Business")
        self.t.project("Business", "Tax Forms", library=False)
        before = self.t.listing()
        res = self.run_sync(apply=False)
        self.assertEqual(before, self.t.listing())
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.journal(), "")
        codes = sorted(i.action.code for i in res.items if i.status == WOULD)
        self.assertEqual(codes, ["create_folder", "create_library", "create_page", "link", "set_local", "set_local"])

    def test_snapshot_dry_run_needs_no_client(self):
        self.t.project("Academia", "New Folder")
        res = sync(self.plan(), self.n.snap, self.cfg, None, apply=False)
        self.assertEqual(self.status(res, "create_page"), [(WOULD, "template: Project Template")])

    def test_apply_without_client_refuses_before_any_change(self):
        self.t.project("Academia", "New Folder", library=False)
        before = self.t.listing()
        with self.assertRaises(SyncError):
            sync(self.plan(), self.n.snap, self.cfg, None, apply=True)
        self.assertEqual(before, self.t.listing())


class TestFolderToPage(Base):
    def test_new_project_folder_creates_page_from_template(self):
        self.t.project("Recreation", "Photos")
        res = self.run_sync()
        self.assertEqual(self.status(res, "create_page")[0][0], DONE)
        (method, path, body), = [w for w in self.api.writes() if w[0] == "POST"]
        self.assertEqual(body["parent"], {"type": "data_source_id", "data_source_id": TEST_PR})
        self.assertEqual(body["template"], {"type": "template_id", "template_id": PROJECT_TPL})
        props = body["properties"]
        self.assertEqual(props["Project Name"]["title"][0]["text"]["content"], "Photos")
        self.assertEqual(norm_id(props["Area"]["relation"][0]["id"]), AREA_IDS["Recreation"])
        self.assertEqual(props["Local Path"]["rich_text"][0]["text"]["content"], "Recreation/Projects/Photos")
        self.assertEqual(props["Local Folder"], {"select": {"name": "Linked"}})
        m = read_marker(self.t.root / "Recreation/Projects/Photos", self.cfg)
        self.assertEqual(m.notion_page_id, f"{0xfeed0001:032x}")
        self.assertEqual(m.kind, "project")
        j = self.journal()
        self.assertIn("NOTION CREATE Project 'Photos'", j)
        self.assertIn("MARKER Recreation/Projects/Photos/.os.json", j)

        # The next run (Notion now has the page) has nothing left to do.
        self.n.project("Photos", area="Recreation", id=m.notion_page_id)
        self.set_linked(m.notion_page_id, "Recreation/Projects/Photos")
        res2 = self.run_sync()
        self.assertEqual(res2.items, [])
        self.assertEqual(self.api.created, 1)

    def test_new_topic_folder(self):
        self.t.topic("Business", "Tours & Adventure")
        self.run_sync()
        (_, _, body), = [w for w in self.api.writes() if w[0] == "POST"]
        self.assertEqual(body["parent"]["data_source_id"], TEST_AT)
        self.assertEqual(body["template"]["template_id"], TOPIC_TPL)
        props = body["properties"]
        self.assertEqual(props["Name"]["title"][0]["text"]["content"], "Tours & Adventure")
        self.assertEqual(props["Type"], {"status": {"name": "Topic"}})
        self.assertEqual(norm_id(props["Root Area"]["relation"][0]["id"]), AREA_IDS["Business"])

    def test_missing_template_creates_nothing(self):
        self.api.templates = False
        self.t.project("Recreation", "Photos")
        res = self.run_sync()
        status, note = self.status(res, "create_page")[0]
        self.assertEqual(status, FAILED)
        self.assertIn("Project Template", note)
        self.assertEqual(self.api.created, 0)
        self.assertIsNone(read_marker(self.t.root / "Recreation/Projects/Photos", self.cfg))
        self.assertIn("FAILED", self.journal())

    def test_template_none_and_default(self):
        self.t.project("Recreation", "A")
        self.t.project("Recreation", "B")
        self.cfg.notion.project_template = "none"
        self.run_sync(codes=["create_page"])
        bodies = [b for m, p, b in self.api.writes() if m == "POST"]
        self.assertTrue(all("template" not in b for b in bodies))
        self.assertEqual(len(bodies), 2)

    def test_real_databases_are_blocked(self):
        self.cfg.notion.areas_topics, self.cfg.notion.projects = "a0000000-0000-4000-8000-0000000000a1", \
            "a0000000-0000-4000-8000-0000000000a2"
        self.t.project("Recreation", "Photos")
        res = self.run_sync()
        self.assertEqual(self.status(res, "create_page")[0][0], BLOCKED)
        self.assertEqual(self.api.writes(), [])


class TestPageToFolder(Base):
    def test_folder_library_and_marker_created_once(self):
        pid = self.n.project("Board Games", area="Love Life")
        res = self.run_sync()
        self.assertEqual(self.status(res, "create_folder"), [(DONE, "")])
        folder = self.t.root / "Love Life/Projects/Board Games"
        self.assertTrue((folder / "Library").is_dir())
        self.assertEqual(read_marker(folder, self.cfg).notion_page_id, pid)
        (m, p, body), = self.api.writes()
        self.assertEqual((m, p), ("PATCH", f"pages/{pid}"))
        self.assertEqual(body["properties"]["Local Folder"], {"select": {"name": "Linked"}})
        self.assertEqual(self.journal().count("MKDIR"), 2)
        # second run: the folder is found by its marker, nothing is created again
        self.set_linked(pid, "Love Life/Projects/Board Games")
        self.assertEqual(self.run_sync().items, [])

    def test_create_state_on_archived_page_goes_to_archived(self):
        pid = self.n.project("Old Course", archived=True)
        self.n.snap.projects[-1].local_folder = "Create"
        self.run_sync()
        self.assertTrue((self.t.root / "Academia/Projects/_Archived/Old Course/Library").is_dir())
        self.assertIn("MKDIR Academia/Projects/_Archived/", self.journal())
        self.assertEqual(read_marker(self.t.root / "Academia/Projects/_Archived/Old Course", self.cfg).notion_page_id, pid)

    def test_existing_folder_is_never_reused(self):
        self.n.project("Board Games", area="Love Life")
        plan = self.plan()
        self.t.dir("Love Life/Projects/Board Games")       # appears between plan and sync
        res = sync(plan, self.n.snap, self.cfg, self.client, apply=True)
        self.assertEqual(self.status(res, "create_folder")[0][0], FAILED)
        self.assertFalse((self.t.root / "Love Life/Projects/Board Games/.os.json").exists())


class TestMissing(Base):
    def test_missing_folder_is_not_recreated(self):
        pid = self.n.project("Board Games", area="Love Life")
        self.set_linked(pid, "Love Life/Projects/Board Games")
        plan = self.plan()
        self.assertIn("folder_missing", [a.code for a in plan.actions])
        res = self.run_sync()
        self.assertFalse((self.t.root / "Love Life/Projects/Board Games").exists())
        (m, p, body), = self.api.writes()
        self.assertEqual(body["properties"], {"Local Folder": {"select": {"name": "Missing"}}})
        self.assertIn("folder_missing", [a.code for a in res.flags])

    def test_folder_comes_back(self):
        pid = self.n.project("Board Games", area="Love Life")
        self.n.snap.projects[-1].local_path, self.n.snap.projects[-1].local_folder = "Love Life/Projects/Board Games", "Missing"
        self.t.project("Love Life", "Board Games", marker=pid)
        self.run_sync()
        (m, p, body), = self.api.writes()
        self.assertEqual(body["properties"], {"Local Folder": {"select": {"name": "Linked"}}})


class TestRenames(Base):
    def setUp(self):
        super().setUp()
        self.pid = self.n.project("Tax Forms", area="Business")
        self.set_linked(self.pid, "Business/Projects/Tax Forms")

    def test_folder_renamed_renames_page(self):
        self.t.project("Business", "Paperwork & Taxes", marker=self.pid)
        res = self.run_sync()
        self.assertEqual(self.status(res, "rename_page"), [(DONE, "")])
        bodies = [b["properties"] for m, p, b in self.api.writes()]
        self.assertEqual(bodies[0]["Project Name"]["title"][0]["text"]["content"], "Paperwork & Taxes")
        self.assertEqual(bodies[1]["Local Path"]["rich_text"][0]["text"]["content"], "Business/Projects/Paperwork & Taxes")
        self.assertIn("title 'Tax Forms' -> 'Paperwork & Taxes'", self.journal())

    def test_case_only_folder_rename(self):
        self.t.project("Business", "paper work", marker=self.pid)
        self.assertEqual([a.code for a in self.plan().actions if a.code != "set_local"], ["rename_page"])

    def test_blocked_rename_holds_local_path(self):
        self.cfg.notion.allow_structure_writes_to = []
        self.t.project("Business", "Paperwork", marker=self.pid)
        res = self.run_sync()
        self.assertEqual(self.status(res, "rename_page")[0][0], BLOCKED)
        self.assertEqual(self.status(res, "set_local")[0][0], SKIPPED)
        self.assertEqual(self.api.writes(), [])

    def test_failed_rename_holds_local_path(self):
        self.api.fail_patch.add(self.pid)
        self.t.project("Business", "Paperwork", marker=self.pid)
        res = self.run_sync()
        self.assertEqual(self.status(res, "rename_page")[0][0], FAILED)
        self.assertEqual(self.status(res, "set_local")[0][0], SKIPPED)

    def test_page_renamed_in_notion_is_only_suggested(self):
        self.n.snap.projects[-1].name = "Tax Forms 2027"
        self.t.project("Business", "Tax Forms", marker=self.pid)
        res = self.run_sync()
        self.assertEqual(res.items, [])
        self.assertEqual([a.code for a in res.review], ["rename_folder"])
        self.assertEqual(self.api.writes(), [])

    def test_both_renamed_is_a_conflict(self):
        self.n.snap.projects[-1].name = "Tax Forms 2027"
        self.t.project("Business", "Paperwork", marker=self.pid)
        res = self.run_sync()
        self.assertEqual([a.code for a in res.review], ["names_differ"])
        self.assertEqual(self.api.writes(), [])   # Local Path held too

    def test_rename_to_another_pages_name_asks(self):
        self.n.project("Taxes", area="Business")
        self.t.project("Business", "Taxes", marker=self.pid)
        self.assertIn("names_differ", [a.code for a in self.plan().actions])


class TestAreas(Base):
    def setUp(self):
        super().setUp()
        self.pid = self.n.project("Stats Experiments", area="Business")

    def test_folder_moved_to_another_area_asks_and_holds(self):
        self.set_linked(self.pid, "Business/Projects/Stats Experiments")
        self.t.project("Academia", "Stats Experiments", marker=self.pid)
        res = self.run_sync()
        a, = res.review
        self.assertEqual(a.code, "area_differs")
        self.assertIn("was moved to Academia", a.title)
        self.assertEqual(a.payload, {"area_id": AREA_IDS["Academia"]})
        self.assertEqual(self.api.writes(), [])   # no Area change, and Local Path kept

    def test_area_changed_in_notion_asks_to_move_the_folder(self):
        self.set_linked(self.pid, "Academia/Projects/Stats Experiments")
        self.t.project("Academia", "Stats Experiments", marker=self.pid)
        a, = self.run_sync().review
        self.assertIn("was moved to the Area Business", a.title)
        self.assertIn("Move the folder to Business/Projects/", a.detail)

    def test_set_area_and_trim(self):
        pid = self.n.project(" Floating ", area=None)
        self.t.project("Health", "Floating", marker=pid)
        res = self.run_sync()
        self.assertEqual(self.status(res, "set_area"), [(DONE, "")])
        self.assertEqual(self.status(res, "trim_title"), [(DONE, "")])
        props = [b["properties"] for m, p, b in self.api.writes() if p == f"pages/{pid}"]
        self.assertEqual(props[0]["Project Name"]["title"][0]["text"]["content"], "Floating")
        self.assertEqual(norm_id(props[1]["Area"]["relation"][0]["id"]), AREA_IDS["Health"])


class TestArchive(Base):
    def setUp(self):
        super().setUp()
        self.pid = self.n.project("Summer School Course")
        self.set_linked(self.pid, "Academia/Projects/Summer School Course")

    def test_archived_in_notion_moves_folder_and_back(self):
        self.n.snap.projects[-1].archived = True
        self.t.project("Academia", "Summer School Course", marker=self.pid)
        (self.t.root / "Academia/Projects/Summer School Course/notes.txt").write_text("keep me")
        res = self.run_sync()
        self.assertEqual(self.status(res, "move_to_archived")[0][0], DONE)
        moved = self.t.root / "Academia/Projects/_Archived/Summer School Course"
        self.assertEqual((moved / "notes.txt").read_text(), "keep me")
        self.assertIn("MOVE Academia/Projects/Summer School Course/ -> Academia/Projects/_Archived/Summer School Course/",
                      self.journal())
        (_, _, body), = self.api.writes()
        self.assertEqual(body["properties"]["Local Path"]["rich_text"][0]["text"]["content"],
                         "Academia/Projects/_Archived/Summer School Course")
        # Un-archived in Notion: the folder comes back.
        self.n.snap.projects[-1].archived = False
        self.set_linked(self.pid, "Academia/Projects/_Archived/Summer School Course")
        res = self.run_sync()
        self.assertEqual(self.status(res, "move_from_archived")[0][0], DONE)
        self.assertTrue((self.t.root / "Academia/Projects/Summer School Course/notes.txt").exists())

    def test_topics_archive_too(self):
        tid = self.n.topic("Old Topic", archived=True)
        self.t.topic("Academia", "Old Topic", marker=tid)
        self.run_sync()
        self.assertTrue((self.t.root / "Academia/Topics/_Archived/Old Topic").is_dir())

    def test_folder_archived_by_hand_asks(self):
        self.t.project("Academia", "Summer School Course", archived=True, marker=self.pid)
        res = self.run_sync()
        self.assertEqual([a.code for a in res.review], ["archived_differs"])
        self.assertEqual(res.items, [])

    def test_folder_taken_out_of_archived_by_hand_asks(self):
        self.n.snap.projects[-1].archived = True
        self.set_linked(self.pid, "Academia/Projects/_Archived/Summer School Course")
        self.t.project("Academia", "Summer School Course", marker=self.pid)
        res = self.run_sync()
        self.assertEqual([a.code for a in res.review], ["folder_unarchived"])
        self.assertEqual(res.items, [])

    def test_target_exists_is_not_overwritten(self):
        self.n.snap.projects[-1].archived = True
        self.t.project("Academia", "Summer School Course", marker=self.pid)
        self.t.dir("Academia/Projects/_Archived/Summer School Course")
        res = self.run_sync()
        self.assertEqual(self.status(res, "move_to_archived")[0][0], FAILED)
        self.assertTrue((self.t.root / "Academia/Projects/Summer School Course/.os.json").exists())
        self.assertEqual(self.api.writes(), [])


class TestLinkAndLibrary(Base):
    def test_exact_pair_linked_and_path_written_in_one_run(self):
        pid = self.n.project("Photos", area="Recreation")
        self.t.project("Recreation", "Photos", library=False)
        res = self.run_sync()
        self.assertEqual(self.status(res, "link"), [(DONE, "")])
        self.assertEqual(self.status(res, "create_library"), [(DONE, "")])
        self.assertTrue((self.t.root / "Recreation/Projects/Photos/Library").is_dir())
        (_, _, body), = self.api.writes()
        self.assertEqual(body["properties"]["Local Folder"], {"select": {"name": "Linked"}})

    def test_action_filter(self):
        self.n.project("Photos", area="Recreation")
        self.t.project("Recreation", "Photos", library=False)
        self.t.project("Academia", "Brand New")
        res = self.run_sync(codes=["create_library"])
        self.assertEqual([i.action.code for i in res.items], ["create_library"])
        self.assertFalse((self.t.root / "Recreation/Projects/Photos/.os.json").exists())
        self.assertEqual(self.api.writes(), [])

    def test_preflight_schema_mismatch_changes_nothing(self):
        self.api.schema = lambda ds: {"properties": {"Name": {"type": "title"}}}
        self.t.project("Academia", "Brand New", library=False)
        before = self.t.listing()
        with self.assertRaises(SyncError):
            self.run_sync()
        self.assertEqual(before, self.t.listing())


class TestSyncPolicy(unittest.TestCase):
    A = AREA_IDS["Academia"]
    P = "1" * 32

    def policy(self):
        return SyncPolicy({self.P: "projects"}, {"projects": {"Project Name", "Area", "Local Path"}},
                          {"projects": TEST_PR}, [self.A, AREA_IDS["Health"]], {"Area", "Root Area"}, "Type")

    def rel(self, *ids):
        return {"Area": {"relation": [{"id": i} for i in ids]}}

    def test_patch(self):
        pol = self.policy()
        path = f"pages/{self.P}"
        self.assertTrue(pol.allows("PATCH", path, {"properties": self.rel(self.A)}))
        self.assertFalse(pol.allows("PATCH", path, {"properties": self.rel(self.A, AREA_IDS["Health"])}))  # 2 Areas
        self.assertFalse(pol.allows("PATCH", path, {"properties": self.rel("9" * 32)}))  # not an Area
        self.assertFalse(pol.allows("PATCH", path, {"properties": {"Status": {"status": {"name": "Done"}}}}))
        self.assertFalse(pol.allows("PATCH", path, {"properties": self.rel(self.A), "in_trash": True}))
        self.assertFalse(pol.allows("PATCH", "pages/" + "2" * 32, {"properties": self.rel(self.A)}))
        self.assertFalse(pol.allows("DELETE", f"blocks/{self.P}", None))

    def test_post(self):
        pol = self.policy()
        body = {"parent": {"type": "data_source_id", "data_source_id": TEST_PR},
                "properties": {"Project Name": {"title": []}, **self.rel(self.A)},
                "template": {"type": "default"}}
        self.assertTrue(pol.allows("POST", "pages", body))
        self.assertFalse(pol.allows("POST", "pages", {**body, "children": []}))
        self.assertFalse(pol.allows("POST", "pages", {**body, "parent": {"data_source_id": TEST_AT}}))
        self.assertFalse(pol.allows("POST", "pages", {**body, "parent": {"page_id": self.P}}))
        self.assertFalse(pol.allows("POST", "pages", {**body, "template": {"type": "template_id"}}))
        self.assertFalse(pol.allows("POST", "pages", {**body, "properties": {"Waiting": {"checkbox": True}}}))

    def test_client_refuses_outside_policy(self):
        c = NotionClient("t", transport=lambda m, p, b: {}, min_interval=0, write_policy=self.policy())
        with self.assertRaises(ReadOnlyViolation):
            c.request("PATCH", f"pages/{self.P}", {"archived": True})


class TestCreateIsNotRetried(unittest.TestCase):
    def test_gateway_error_on_create_is_not_retried(self):
        calls = []

        def boom(req, timeout=60):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"{}"))

        c = NotionClient("t", min_interval=0)
        with mock.patch("urllib.request.urlopen", boom), mock.patch("time.sleep"):
            with self.assertRaises(NotionError):
                c._urllib("POST", "pages", {})
            self.assertEqual(len(calls), 1)
            with self.assertRaises(NotionError):
                c._urllib("PATCH", "pages/" + "1" * 32, {})
            self.assertEqual(len(calls), 6)   # 1 + 5 attempts for an idempotent PATCH


if __name__ == "__main__":
    unittest.main()
