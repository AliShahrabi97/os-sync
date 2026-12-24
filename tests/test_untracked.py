"""Not Tracked folders: a folder holding .os-ignore is left alone, at any level."""

import unittest

from helpers import FakeNotion, Tree

from ossync.reconciler import reconcile
from ossync.scanner import scan
from ossync.watcher import DesktopWatcher


class TestUntracked(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.config()

    def tearDown(self):
        self.t.cleanup()

    def mark(self, rel):
        self.t.file(rel + "/.os-ignore", "")

    def test_levels(self):
        self.t.dir("Screen Shots")
        self.mark("Screen Shots")
        self.mark("Academia/Scratch")
        self.t.file("Academia/Scratch/a.txt")
        self.mark("Academia/Projects/Not a project")
        self.mark("Academia/Projects/Real/Library/raw")
        self.t.file("Academia/Projects/Real/Library/raw/x.pdf")
        self.t.project("Academia", "Real")
        fs = scan(self.cfg)
        self.assertEqual(sorted(fs.untracked), ["Academia/Projects/Not a project", "Academia/Scratch", "Screen Shots"])
        self.assertNotIn("Screen Shots", fs.unknown_top_level)
        self.assertEqual([f.name for f in fs.folders], ["Real"])
        self.assertEqual(fs.folders[0].library_files, [])
        self.assertEqual(fs.findings, [])
        codes = {a.code for a in reconcile(fs, FakeNotion().snap, self.cfg).actions}
        self.assertNotIn("folder_in_area_root", codes)
        self.assertFalse(any("Not a project" in (a.path or "") for a in reconcile(fs, FakeNotion().snap, self.cfg).actions))

    def test_linked_folder_stays_tracked(self):
        self.t.project("Academia", "Linked", marker="a" * 32)
        self.mark("Academia/Projects/Linked")
        fs = scan(self.cfg)
        self.assertEqual([f.name for f in fs.folders], ["Linked"])
        self.assertEqual([f.code for f in fs.findings], ["ignore_in_linked_folder"])

    def test_watcher_sees_marker(self):
        self.t.dir("Academia/Scratch")
        w = DesktopWatcher(self.cfg)
        before = w.fingerprint()
        self.mark("Academia/Scratch")
        self.assertNotEqual(before, w.fingerprint())


if __name__ == "__main__":
    unittest.main()


class TestUntrackCommand(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.cfg = self.t.config()

    def tearDown(self):
        self.t.cleanup()

    def test_writes_marker_and_journal(self):
        from ossync.untrack import untrack
        self.t.dir("Academia/Scratch")
        self.assertEqual(untrack(self.cfg, "Academia/Scratch", apply=False), "Academia/Scratch")
        self.assertFalse((self.t.root / "Academia/Scratch/.os-ignore").exists())
        untrack(self.cfg, str(self.t.root / "Academia/Scratch"))
        self.assertTrue((self.t.root / "Academia/Scratch/.os-ignore").exists())
        self.assertIn("UNTRACK Academia/Scratch/.os-ignore", self.t.journal.read_text())
        self.assertIn("Academia/Scratch", scan(self.cfg).untracked)

    def test_refuses(self):
        from ossync.untrack import UntrackError, untrack
        self.t.project("Academia", "Linked", marker="a" * 32)
        for bad in ("Academia", "Academia/Projects", "Academia/Projects/Linked", "/tmp", "Nope"):
            with self.assertRaises(UntrackError):
                untrack(self.cfg, bad)

    def test_review_item_is_untrackable(self):
        from ossync.watcher import _action_dict
        self.t.dir("Academia/Loose")
        plan = reconcile(scan(self.cfg), FakeNotion().snap, self.cfg)
        a = [x for x in plan.actions if x.code == "folder_in_area_root"][0]
        self.assertTrue(_action_dict(a, {})["untrackable"])
