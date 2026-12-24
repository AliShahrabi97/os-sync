"""Phase 5: ossync library executor with a fake Notion API."""

import unittest

from helpers import FakeNotion, Tree
from test_library import Base, FakeZotero, lib

from ossync.library import INDEX_HEADER, OLD_INDEX_HEADERS, plan_library
from ossync.library_sync import LibraryPolicy, library_sync
from ossync.model import dashed, norm_id
from ossync.notion import NotionClient, ReadOnlyViolation
from ossync.scanner import scan

LIB_DS = "b0000000-0000-4000-8000-0000000000b3"


class FakeAPI:
    def __init__(self, pages):
        self.pages = pages          # id -> {"Project": [...], "Area/Topic": [...]}
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("data_sources/"):
            return {"properties": {"Name": {"type": "title"}, "Project": {"type": "relation"},
                                   "Area/Topic": {"type": "relation"}}}
        if method == "GET" and path.startswith("pages/"):
            pid = norm_id(path.split("/")[1])
            rel = self.pages[pid]
            return {"id": dashed(pid), "parent": {"type": "data_source_id", "data_source_id": LIB_DS},
                    "properties": {k: {"id": k[:3], "type": "relation", "relation": [{"id": dashed(x)} for x in v],
                                       "has_more": False} for k, v in rel.items()}}
        if method == "PATCH":
            pid = norm_id(path.split("/")[1])
            for k, v in body["properties"].items():
                self.pages[pid][k] = [norm_id(r["id"]) for r in v["relation"]]
            return {}
        raise AssertionError(f"unexpected {method} {path}")


class TestLibrarySync(Base):
    def setUp(self):
        super().setUp()
        self.cfg.notion.library = LIB_DS
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects", "Cell Growth - Organoid"),
                    ("Academia", "Topics", "Models & Methods"))
        self.li = lib(self.fn, "Paper A", "AAAA1111")
        other = "f" * 32
        self.api = FakeAPI({self.li.id: {"Project": [other], "Area/Topic": []}})
        self.client = NotionClient("t", transport=self.api, min_interval=0)
        self.other = other

    def run_sync(self, apply=True):
        plan = plan_library(scan(self.cfg), self.fn.snap, self.z.snap, self.cfg)
        return plan, library_sync(plan, self.fn.snap, self.cfg, self.client, apply=apply)

    def test_dry_run_writes_nothing(self):
        before = self.t.listing()
        plan, res = self.run_sync(apply=False)
        self.assertEqual(sorted({i.status for i in res.items}), ["would do"])
        self.assertEqual([c for c in self.api.calls if c[0] == "PATCH"], [])
        self.assertEqual(before, self.t.listing())

    def test_adds_keeping_existing(self):
        plan, res = self.run_sync()
        done = [i.action.code for i in res.items if i.status == "done"]
        self.assertEqual(done.count("add_library_relation"), 1)
        self.assertEqual(done.count("write_index"), 2 + 7)   # project + topic, and the 7 Area Library/ folders
        rel = self.api.pages[self.li.id]
        self.assertEqual(rel["Project"], [self.other, self.pid])   # existing one kept, first
        self.assertEqual(rel["Area/Topic"], [self.tid])
        idx = self.t.root / "Academia/Projects/Cell Growth - Organoid/Library/_OS_index.md"
        self.assertTrue(idx.read_text().startswith(INDEX_HEADER))
        self.assertIn("NOTION ADD Reading 'Paper A'", self.t.journal.read_text())
        # idempotent
        self.fn.snap.library_items[0].projects = [self.other, self.pid]
        self.fn.snap.library_items[0].area_topics = [self.tid]
        plan2, res2 = self.run_sync()
        self.assertEqual(res2.items, [])

    def test_blocked_when_library_not_allowed(self):
        self.cfg.notion.allow_library_writes_to = []
        plan, res = self.run_sync()
        st = {i.action.code: i.status for i in res.items}
        self.assertEqual(st["add_library_relation"], "blocked")
        self.assertEqual([c for c in self.api.calls if c[0] == "PATCH"], [])

    def test_policy_refuses_drop_or_stranger(self):
        pol = LibraryPolicy([self.li.id], ("Project", "Area/Topic"), [self.pid])
        pol.current[self.li.id] = {"Project": {self.other}}
        ok = {"properties": {"Project": {"relation": [{"id": dashed(self.other)}, {"id": dashed(self.pid)}]}}}
        drop = {"properties": {"Project": {"relation": [{"id": dashed(self.pid)}]}}}
        stranger = {"properties": {"Project": {"relation": [{"id": dashed(self.other)}, {"id": dashed("e" * 32)}]}}}
        other_prop = {"properties": {"Name": {"title": []}}}
        path = f"pages/{dashed(self.li.id)}"
        self.assertTrue(pol.allows("PATCH", path, ok))
        for bad in (drop, stranger, other_prop):
            self.assertFalse(pol.allows("PATCH", path, bad))
        self.assertFalse(pol.allows("PATCH", f"pages/{dashed('d' * 32)}", ok))
        c = NotionClient("t", transport=lambda m, p, b: {}, min_interval=0, write_policy=pol)
        with self.assertRaises(ReadOnlyViolation):
            c.request("PATCH", path, drop)

    def test_wrong_parent_refused(self):
        def transport(m, p, b):
            r = self.api(m, p, b)
            if m == "GET" and p.startswith("pages/"):
                r["parent"]["data_source_id"] = "9" * 32
            return r
        self.client.transport = transport
        plan, res = self.run_sync()
        st = {i.action.code: i.status for i in res.items}
        self.assertEqual(st["add_library_relation"], "failed")

    def test_index_not_written_over_foreign_file(self):
        p = self.t.file("Academia/Topics/Models & Methods/Library/_OS_index.md", "mine")
        plan, res = self.run_sync()
        self.assertEqual(p.read_text(), "mine")


class TestIndexRename(TestLibrarySync):
    """2026-12-24: Library/_index.md became Library/_OS_index.md. The app's own old file is
    renamed (journaled), never deleted; anything else is left alone."""

    LIB = "Academia/Projects/Cell Growth - Organoid/Library"

    def old_index(self, text=None):
        return self.t.file(f"{self.LIB}/_index.md", text or INDEX_HEADER + "\n\nold list\n")

    def test_own_old_index_is_renamed_then_updated(self):
        old = self.old_index()
        plan, res = self.run_sync(apply=False)
        item = next(i for i in res.items if i.action.path == f"{self.LIB}/_OS_index.md")
        self.assertEqual((item.status, item.note), ("would do", "renames _index.md"))
        self.assertTrue(item.action.title.startswith(f"Rename {self.LIB}/_index.md to _OS_index.md"))
        self.assertTrue(old.exists())                                   # dry run: nothing moved
        plan, res = self.run_sync()
        new = self.t.root / self.LIB / "_OS_index.md"
        self.assertFalse(old.exists())
        self.assertTrue(new.read_text().startswith(INDEX_HEADER))
        self.assertNotIn("old list", new.read_text())
        self.assertIn(f"RENAME {self.LIB}/_index.md -> {self.LIB}/_OS_index.md", self.t.journal.read_text())

    def test_a_rename_with_the_same_list_counts_as_done(self):
        plan, res = self.run_sync()                                     # writes the current lists
        new = self.t.root / self.LIB / "_OS_index.md"
        new.rename(new.with_name("_index.md"))                          # as on a Desktop before the switch
        plan, res = self.run_sync()
        item = next(i for i in res.items if i.action.path == f"{self.LIB}/_OS_index.md")
        self.assertEqual((item.status, item.note), ("done", "renamed"))
        self.assertNotIn("update", item.action.title)
        self.assertTrue(new.exists())

    def test_old_names_are_never_readings(self):
        self.old_index()
        self.t.file(f"{self.LIB}/_OS_index.md", INDEX_HEADER + "\n")
        files = next(f for f in scan(self.cfg).folders if f.name == "Cell Growth - Organoid").library_files
        self.assertEqual(files, [])
        plan = plan_library(scan(self.cfg), self.fn.snap, self.z.snap, self.cfg)
        self.assertNotIn("library_file_not_in_zotero", [a.code for a in plan.actions])

    def test_someone_elses_index_md_is_left_alone(self):
        old = self.old_index("my own notes")
        plan, res = self.run_sync()
        self.assertEqual(old.read_text(), "my own notes")
        self.assertTrue((self.t.root / self.LIB / "_OS_index.md").read_text().startswith(INDEX_HEADER))
        self.assertNotIn("RENAME", self.t.journal.read_text())

    def test_both_names_there_old_one_is_kept(self):
        old = self.old_index()
        self.t.file(f"{self.LIB}/_OS_index.md", INDEX_HEADER + "\n\nstale\n")
        plan, res = self.run_sync()
        self.assertTrue(old.exists())                                    # never deleted
        self.assertNotIn("stale", (self.t.root / self.LIB / "_OS_index.md").read_text())


    def test_earlier_header_is_still_the_apps_own(self):
        """7.4: the header changed; files with the earlier one are updated, and renamed."""
        old_header = OLD_INDEX_HEADERS[0]
        idx = self.t.file(f"{self.LIB}/_OS_index.md", old_header + "\n\nstale\n")
        plan, res = self.run_sync()
        self.assertTrue(idx.read_text().startswith(INDEX_HEADER))
        self.assertNotIn("stale", idx.read_text())
        self.assertNotIn("index_conflict", [a.code for a in res.flags])
        idx.rename(idx.with_name("_index.md"))
        idx.with_name("_index.md").write_text(old_header + "\n\nolder\n")
        plan, res = self.run_sync()
        self.assertTrue(idx.exists() and idx.read_text().startswith(INDEX_HEADER))
        self.assertFalse(idx.with_name("_index.md").exists())


if __name__ == "__main__":
    unittest.main()
