"""Phase 5: Zotero collections -> Notion relations, and Library/_OS_index.md."""

import unittest
from pathlib import Path

from helpers import AREA_IDS, FakeNotion, Tree

from ossync.library import INDEX_HEADER, collection_targets, plan_library
from ossync.model import LibraryItem
from ossync.scanner import scan
from ossync.zotero import ZCollection, ZFile, ZItem, ZoteroSnapshot


class FakeZotero:
    def __init__(self, data_dir="/nonexistent/Zotero"):
        self.snap = ZoteroSnapshot("fake", "2026-12-06T00:00:00+00:00", data_dir, None)
        self._n = 0

    def coll(self, *path):
        parent = None
        for i in range(len(path)):
            c = self.snap.find(list(path[: i + 1]))
            if c is None:
                self._n += 1
                key = f"C{self._n:07d}"
                c = ZCollection(key, path[i], parent, list(path[: i + 1]))
                self.snap.collections[key] = c
            parent = c.key
        return parent

    def item(self, key, title, *colls, files=(), itype="journalArticle", year="2024", creators=("Smith, Ann",)):
        it = ZItem(key, itype, title, list(creators), year, [self.coll(*c) for c in colls], list(files))
        self.snap.items[key] = it
        return it


def lib(fn, name, key=None, projects=(), topics=(), **kw):
    li = LibraryItem(f"{abs(hash(name)) % (16 ** 32):032x}", name, key, kw.get("item_type", "Journal Article"),
                     kw.get("authors"), kw.get("year"), list(projects), list(topics))
    fn.snap.library_items.append(li)
    fn.snap.library.total += 1
    return li


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.config()
        self.fn = FakeNotion()
        self.z = FakeZotero()
        self.pid = self.fn.project("Cell Growth - Organoid")
        self.tid = self.fn.topic("Models & Methods")
        self.t.project("Academia", "Cell Growth - Organoid", marker=self.pid)
        self.t.topic("Academia", "Models & Methods", marker=self.tid)

    def tearDown(self):
        self.t.cleanup()

    def plan(self):
        return plan_library(scan(self.cfg), self.fn.snap, self.z.snap, self.cfg)

    def codes(self, plan, sev=None):
        return [a.code for a in plan.actions if sev is None or a.severity == sev]


class TestTargets(Base):
    def test_grammar(self):
        p = self.z.coll("Academia", "Projects", "Cell Growth - Organoid", "on the go")
        t = self.z.coll("Academia", "Topics", "Models & Methods")
        a = self.z.coll("Academia")
        old = self.z.coll("Random Paper")
        targets, problems = collection_targets(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg)
        self.assertEqual(targets[p].page_id, self.pid)
        self.assertEqual(targets[t].page_id, self.tid)
        self.assertEqual(targets[a].page_id, AREA_IDS["Academia"])
        self.assertNotIn(old, targets)
        self.assertEqual(problems, [])

    def test_no_folder_and_outside_grammar(self):
        self.z.coll("Academia", "Projects", "Nope")
        self.z.coll("Academia", "Misc")
        _, problems = collection_targets(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg)
        self.assertEqual(sorted(a.code for a in problems), ["collection_no_folder", "collection_outside_grammar"])

    def test_unlinked_folder(self):
        self.t.project("Academia", "Fresh")
        self.z.coll("Academia", "Projects", "Fresh")
        _, problems = collection_targets(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg)
        self.assertEqual([a.code for a in problems], ["collection_folder_unlinked"])

    def test_archived_project(self):
        pid = self.fn.project("Old", archived=True)
        self.t.project("Academia", "Old", archived=True, marker=pid)
        c1 = self.z.coll("Academia", "Projects", "Old")
        c2 = self.z.coll("Academia", "Projects", "_Archived", "Old")
        targets, problems = collection_targets(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg)
        self.assertEqual(targets[c1].page_id, pid)
        self.assertEqual(targets[c2].page_id, pid)


class TestRelations(Base):
    def test_adds_project_and_topic(self):
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects", "Cell Growth - Organoid", "Ref"),
                    ("Academia", "Topics", "Models & Methods"))
        li = lib(self.fn, "Paper A", "AAAA1111")
        plan = self.plan()
        adds = [a for a in plan.actions if a.code == "add_library_relation"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0].notion_id, li.id)
        self.assertEqual(adds[0].payload["project"], [self.pid])
        self.assertEqual(adds[0].payload["area_topic"], [self.tid])

    def test_nothing_when_already_there(self):
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects", "Cell Growth - Organoid"))
        lib(self.fn, "Paper A", "AAAA1111", projects=[self.pid])
        self.assertNotIn("add_library_relation", self.codes(self.plan()))

    def test_two_topics_one_item(self):
        t2 = self.fn.topic("Data Science")
        self.t.topic("Academia", "Data Science", marker=t2)
        self.z.item("AAAA1111", "Paper A", ("Academia", "Topics", "Models & Methods"),
                    ("Academia", "Topics", "Data Science"))
        lib(self.fn, "Paper A", "AAAA1111")
        add = [a for a in self.plan().actions if a.code == "add_library_relation"][0]
        self.assertEqual(sorted(add.payload["area_topic"]), sorted([self.tid, t2]))

    def test_area_collection(self):
        self.z.item("AAAA1111", "Paper A", ("Academia",))
        lib(self.fn, "Paper A", "AAAA1111")
        add = [a for a in self.plan().actions if a.code == "add_library_relation"][0]
        self.assertEqual(add.payload["area_topic"], [AREA_IDS["Academia"]])

    def test_old_collections_ignored(self):
        self.z.item("AAAA1111", "Paper A", ("Random Paper",))
        lib(self.fn, "Paper A", "AAAA1111")
        plan = self.plan()
        self.assertEqual([a for a in plan.actions if a.severity in ("auto", "ask")
                          and a.code != "write_index"], [])

    def test_not_in_notion_yet(self):
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects", "Cell Growth - Organoid"))
        self.assertIn("zotero_item_not_in_notion", self.codes(self.plan(), "info"))

    def test_reverse_ask_when_collection_exists(self):
        self.z.coll("Academia", "Projects", "Cell Growth - Organoid")
        self.z.item("AAAA1111", "Paper A", ("Random Paper",))
        lib(self.fn, "Paper A", "AAAA1111", projects=[self.pid])
        asks = [a for a in self.plan().actions if a.code == "add_to_collection"]
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0].payload["page_id"], self.pid)

    def test_reverse_info_when_no_collection(self):
        self.z.item("AAAA1111", "Paper A", ("Random Paper",))
        lib(self.fn, "Paper A", "AAAA1111", projects=[self.pid], topics=[AREA_IDS["Academia"]])
        plan = self.plan()
        self.assertNotIn("add_to_collection", self.codes(plan))
        self.assertEqual([a.code for a in plan.actions if a.code == "collection_missing"], ["collection_missing"])

    def test_duplicate_reading(self):
        self.z.item("AAAA1111", "Paper A", ("Random Paper",))
        lib(self.fn, "Paper A", "AAAA1111")
        lib(self.fn, "Paper A copy", "AAAA1111")
        self.assertIn("duplicate_reading", self.codes(self.plan(), "flag"))

    def test_item_in_container(self):
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects"))
        self.assertIn("item_in_container", self.codes(self.plan(), "flag"))

    def test_old_snapshot_without_items(self):
        self.fn.snap.library.total = 5
        self.assertEqual(self.codes(self.plan()), ["library_items_missing"])


class TestIndexAndFiles(Base):
    def test_index_sections(self):
        root = self.t.root
        here = self.t.file("Academia/Projects/Cell Growth - Organoid/Library/A.pdf")
        other = self.t.file("Academia/Topics/Models & Methods/Library/B.pdf")
        self.z.item("AAAA1111", "Paper A", ("Academia", "Projects", "Cell Growth - Organoid"),
                    files=[ZFile("F1", 2, "application/pdf", str(here), "attachments:x")])
        self.z.item("BBBB2222", "Paper B", ("Academia", "Projects", "Cell Growth - Organoid"),
                    ("Academia", "Topics", "Models & Methods"),
                    files=[ZFile("F2", 2, "application/pdf", str(other), "attachments:y")])
        lib(self.fn, "Paper A", "AAAA1111", projects=[self.pid])
        lib(self.fn, "Paper B", "BBBB2222", projects=[self.pid], topics=[self.tid])
        lib(self.fn, "A video", None, projects=[self.pid])
        plan = self.plan()
        rel = "Academia/Projects/Cell Growth - Organoid/Library/_OS_index.md"
        text = plan.indexes[rel]
        self.assertTrue(text.startswith(INDEX_HEADER))
        self.assertIn("## Files here (1)", text)
        self.assertIn("File: here (Library/A.pdf)", text)
        self.assertIn("## Files elsewhere (1)", text)
        self.assertIn("File: in Academia/Topics/Models & Methods/Library/B.pdf (this item also belongs here)", text)
        self.assertIn("## No file (1)", text)
        topic = plan.indexes["Academia/Topics/Models & Methods/Library/_OS_index.md"]
        self.assertIn("File: here (Library/B.pdf)", topic)
        self.assertIn("write_index", self.codes(plan, "auto"))
        self.assertNotIn("library_file_not_in_zotero", self.codes(plan))

    def test_index_unchanged_no_action_and_not_counted(self):
        plan = self.plan()
        for rel, content in plan.indexes.items():
            (self.t.root / rel).write_text(content, encoding="utf-8")
        plan2 = self.plan()
        self.assertNotIn("write_index", self.codes(plan2))
        self.assertNotIn("library_file_not_in_zotero", self.codes(plan2))
        fs = scan(self.cfg)
        self.assertTrue(all("_OS_index.md" not in f.library_files for f in fs.folders))

    def test_foreign_index_not_overwritten(self):
        self.t.file("Academia/Projects/Cell Growth - Organoid/Library/_OS_index.md", "my notes")
        self.assertIn("index_conflict", self.codes(self.plan(), "flag"))

    def test_loose_files_and_missing_linked(self):
        self.t.file("Academia/Projects/Cell Growth - Organoid/Library/manual.pdf")
        new = self.t.file("Academia/Topics/Models & Methods/Library/Tan.pdf")
        old = str(new).replace("/Library/", "/Readings/")
        self.z.item("TTTT1111", "Lee", ("Random Paper",), files=[ZFile("F", 2, "application/pdf", old, "attachments:z")])
        plan = self.plan()
        ask = [a for a in plan.actions if a.code == "library_file_not_in_zotero"]
        self.assertEqual(ask[0].payload["files"], ["manual.pdf"])
        miss = [a for a in plan.actions if a.code == "linked_file_missing"]
        self.assertIn("Readings/ became Library/", miss[0].detail)


if __name__ == "__main__":
    unittest.main()


class TestAreaLevel(Base):
    def test_area_only_reading(self):
        acad = AREA_IDS["Academia"]
        self.z.coll("Academia")
        self.z.item("AAAA1111", "General", ("Random Paper",))
        self.z.item("BBBB2222", "In project", ("Academia", "Projects", "Cell Growth - Organoid"))
        lib(self.fn, "General", "AAAA1111", topics=[acad])
        lib(self.fn, "In project", "BBBB2222", projects=[self.pid], topics=[acad])
        plan = self.plan()
        asks = [a for a in plan.actions if a.code == "add_to_collection"]
        self.assertEqual([a.notion_name for a in asks], ["General"])          # inferred Area ignored
        text = plan.indexes["Academia/Library/_OS_index.md"]
        self.assertIn("General", text)
        self.assertNotIn("In project", text)
        self.assertIn("In project", plan.indexes["Academia/Projects/Cell Growth - Organoid/Library/_OS_index.md"])


class TestAreaOnlyFiledInTopic(Base):
    def test_no_ask_when_zotero_files_it_in_a_topic(self):
        self.z.coll("Academia")
        self.z.item("AAAA1111", "Book", ("Academia", "Topics", "Models & Methods"))
        lib(self.fn, "Book", "AAAA1111", topics=[AREA_IDS["Academia"]])
        plan = self.plan()
        self.assertNotIn("add_to_collection", self.codes(plan))
        self.assertIn("add_library_relation", self.codes(plan))


class TestIndexStable(Base):
    def test_index_uses_planned_relations(self):
        self.z.item("AAAA1111", "Book", ("Academia", "Topics", "Models & Methods"))
        lib(self.fn, "Book", "AAAA1111", topics=[AREA_IDS["Academia"]])
        plan = self.plan()
        self.assertNotIn("Book", plan.indexes["Academia/Library/_OS_index.md"])   # it is leaving the Area
        self.assertIn("Book", plan.indexes["Academia/Topics/Models & Methods/Library/_OS_index.md"])


class TestProjectsFirst(Base):
    def test_file_in_topic_but_item_in_project(self):
        f = self.t.file("Academia/Topics/Models & Methods/Library/P.pdf")
        self.z.item("AAAA1111", "Paper", ("Academia", "Projects", "Cell Growth - Organoid", "Ref"),
                    ("Academia", "Topics", "Models & Methods"),
                    files=[ZFile("F", 2, "application/pdf", str(f), "attachments:x")])
        lib(self.fn, "Paper", "AAAA1111", projects=[self.pid], topics=[self.tid])
        self.assertIn("file_not_in_project", self.codes(self.plan(), "ask"))

    def test_file_in_project_is_fine(self):
        f = self.t.file("Academia/Projects/Cell Growth - Organoid/Library/P.pdf")
        self.z.item("AAAA1111", "Paper", ("Academia", "Projects", "Cell Growth - Organoid"),
                    ("Academia", "Topics", "Models & Methods"),
                    files=[ZFile("F", 2, "application/pdf", str(f), "attachments:x")])
        lib(self.fn, "Paper", "AAAA1111", projects=[self.pid], topics=[self.tid])
        self.assertNotIn("file_not_in_project", self.codes(self.plan()))


class TestZoteroInbox(Base):
    def test_inbox_folder_is_known_and_checked(self):
        f = self.t.file("_Zotero Inbox/P.pdf")
        self.z.item("AAAA1111", "Paper", ("Academia", "Topics", "Models & Methods"),
                    files=[ZFile("F", 2, "application/pdf", str(f), "attachments:x")])
        fs = scan(self.cfg)
        self.assertIn("_Zotero Inbox", fs.ignored_top_level)
        self.assertNotIn("_Zotero Inbox", fs.unknown_top_level)
        ask = [a for a in self.plan().actions if a.code == "file_in_zotero_inbox"]
        self.assertEqual(ask[0].payload["to"], "Academia/Topics/Models & Methods")

    def test_unfiled_item_in_inbox_is_fine(self):
        f = self.t.file("_Zotero Inbox/P.pdf")
        self.z.item("AAAA1111", "Paper", files=[ZFile("F", 2, "application/pdf", str(f), "attachments:x")])
        self.assertNotIn("file_in_zotero_inbox", self.codes(self.plan()))


class TestIndexTitle(Base):
    def test_zotero_title_wins_over_notion_citation_name(self):
        self.z.item("AAAA1111", "A long real title", ("Academia", "Projects", "Cell Growth - Organoid"))
        lib(self.fn, "Smith et al., 2024", "AAAA1111", projects=[self.pid])
        text = self.plan().indexes["Academia/Projects/Cell Growth - Organoid/Library/_OS_index.md"]
        self.assertIn("**A long real title**", text)
        self.assertNotIn("Smith et al., 2024", text)
