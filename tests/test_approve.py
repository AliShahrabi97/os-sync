"""Phase 4: approving review items (rename_folder, link_suggested, area_differs)."""

import unittest

from helpers import AREA_IDS
from ossync.executor import DONE, FAILED, WOULD, SyncError, approvable, approve, review_key
from ossync.model import ASK, dashed
from ossync.scanner import read_marker
from test_executor import Base


class TestApprove(Base):
    def page(self, pid):
        return next(p for p in self.n.snap.projects if p.id == pid)

    def ask(self, code):
        acts = [a for a in self.plan().actions if a.severity == ASK and a.code == code]
        self.assertEqual(len(acts), 1, [a.title for a in self.plan().actions])
        return acts[0]

    def approve(self, key, apply=True):
        return approve(self.plan(), self.n.snap, self.cfg, key, self.client, apply=apply)

    def renamed_in_notion(self):
        pid = self.n.project("Cell Growth - Organoids")
        pg = self.page(pid)
        pg.local_path, pg.local_folder = "Academia/Projects/Cell Growth - Organoid", "Linked"
        self.t.project("Academia", "Cell Growth - Organoid", marker=dashed(pid))
        return pid

    def test_review_key_is_stable(self):
        self.renamed_in_notion()
        a, b = self.ask("rename_folder"), self.ask("rename_folder")
        self.assertEqual(review_key(a), review_key(b))
        self.assertEqual(len(review_key(a)), 12)

    def test_rename_folder_dry_run_changes_nothing(self):
        self.renamed_in_notion()
        a = self.ask("rename_folder")
        self.assertTrue(approvable(a))
        before = self.t.listing()
        res = self.approve(review_key(a), apply=False)
        self.assertEqual([i.status for i in res.items], [WOULD, WOULD])
        self.assertEqual(before, self.t.listing())
        self.assertEqual(self.api.writes(), [])

    def test_rename_folder_apply(self):
        pid = self.renamed_in_notion()
        res = self.approve(review_key(self.ask("rename_folder")))
        self.assertEqual([i.status for i in res.items], [DONE, DONE], [(i.action.title, i.note) for i in res.items])
        new = self.t.root / "Academia/Projects/Cell Growth - Organoids"
        self.assertTrue(new.is_dir())
        self.assertFalse((self.t.root / "Academia/Projects/Cell Growth - Organoid").exists())
        self.assertEqual(read_marker(new, self.cfg).notion_page_id, pid)
        patch = [b for m, p, b in self.api.writes() if m == "PATCH"]
        self.assertEqual(patch[-1]["properties"]["Local Path"]["rich_text"][0]["text"]["content"],
                         "Academia/Projects/Cell Growth - Organoids")
        journal = self.t.journal.read_text()
        self.assertIn("ossync approve", journal)
        self.assertIn("RENAME Academia/Projects/Cell Growth - Organoid/ -> Academia/Projects/Cell Growth - Organoids/",
                      journal)

    def test_rename_folder_target_exists(self):
        self.renamed_in_notion()
        key = review_key(self.ask("rename_folder"))
        self.t.dir("Academia/Projects/Cell Growth - Organoids")
        res = self.approve(key)
        self.assertEqual(res.items[0].status, FAILED)
        self.assertIn("already exists", res.items[0].note)
        self.assertTrue((self.t.root / "Academia/Projects/Cell Growth - Organoid").is_dir())
        self.assertEqual(self.api.writes(), [])

    def test_link_suggested_writes_marker_and_local_folder_only(self):
        pid = self.n.project("Limit Theorems and Noise")
        folder = self.t.project("Academia", "Limit Theorems and noise")
        res = self.approve(review_key(self.ask("link_suggested")))
        self.assertEqual([i.status for i in res.items], [DONE, DONE])
        self.assertEqual(read_marker(folder, self.cfg).notion_page_id, pid)
        patch = [b for m, p, b in self.api.writes() if m == "PATCH"]
        self.assertEqual(list(patch[-1]["properties"]), ["Local Folder"])
        # Next plan: linked, names still differ -> asks which name wins (no direction guessed)
        self.assertEqual([a.code for a in self.plan().actions if a.severity == ASK], ["names_differ"])

    def test_area_differs_sets_area_then_local_path(self):
        pid = self.n.project("Tax Forms", area="Academia")
        pg = self.page(pid)
        pg.local_path, pg.local_folder = "Academia/Projects/Tax Forms", "Linked"
        self.t.project("Business", "Tax Forms", marker=dashed(pid))
        a = self.ask("area_differs")
        self.assertTrue(approvable(a))
        res = self.approve(review_key(a))
        self.assertEqual([i.status for i in res.items], [DONE, DONE], [(i.action.title, i.note) for i in res.items])
        patches = [(p, b) for m, p, b in self.api.writes() if m == "PATCH"]
        self.assertEqual(patches[0][1]["properties"]["Area"]["relation"], [{"id": dashed(AREA_IDS["Business"])}])
        self.assertEqual(patches[1][1]["properties"]["Local Path"]["rich_text"][0]["text"]["content"],
                         "Business/Projects/Tax Forms")

    def test_page_moved_area_is_not_approvable(self):
        pid = self.n.project("Tax Forms", area="Business")
        pg = self.page(pid)
        pg.local_path, pg.local_folder = "Academia/Projects/Tax Forms", "Linked"
        self.t.project("Academia", "Tax Forms", marker=dashed(pid))
        a = self.ask("area_differs")
        self.assertFalse(approvable(a))
        with self.assertRaises(SyncError):
            self.approve(review_key(a))

    def test_unknown_key(self):
        with self.assertRaises(SyncError):
            self.approve("000000000000")

    def test_misplaced_file_is_not_approvable(self):
        self.t.file("Recreation/loose.pdf")
        a = self.ask("file_in_area_root")
        self.assertFalse(approvable(a))


if __name__ == "__main__":
    unittest.main()
