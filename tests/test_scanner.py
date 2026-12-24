import json
import unittest

from helpers import Tree
from ossync.scanner import scan


class TestScanner(unittest.TestCase):
    def setUp(self):
        self.t = Tree()

    def tearDown(self):
        self.t.cleanup()

    def codes(self, fs):
        return sorted(f.code for f in fs.findings)

    def test_grammar(self):
        self.t.project("Academia", "Cell Growth - Organoid")
        self.t.file("Academia/Projects/Cell Growth - Organoid/Library/Casey 2020.pdf")
        self.t.file("Academia/Projects/Cell Growth - Organoid/Library/sub/Rand 2021.pdf")
        self.t.file("Academia/Projects/Cell Growth - Organoid/code/run.py")  # free space, not read
        self.t.topic("Academia", "Geophysics", library=False)
        self.t.project("Academia", "Summer School Course", archived=True)
        fs = scan(self.t.config())
        names = {(f.kind, f.name, f.archived) for f in fs.folders}
        self.assertEqual(names, {
            ("project", "Cell Growth - Organoid", False),
            ("topic", "Geophysics", False),
            ("project", "Summer School Course", True),
        })
        cf = next(f for f in fs.folders if f.name.startswith("Cell"))
        self.assertEqual(sorted(cf.library_files), ["Casey 2020.pdf", "sub/Rand 2021.pdf"])
        bio = next(f for f in fs.folders if f.name == "Geophysics")
        self.assertFalse(bio.has_library)
        self.assertEqual(fs.findings, [])

    def test_misplaced(self):
        self.t.file("loose.pdf")
        self.t.file(".DS_Store")
        self.t.dir("Screenshots")
        self.t.dir("Random Folder")
        self.t.file("Recreation/notebook.nb")
        self.t.dir("Recreation/Stray Project")
        self.t.file("Health/Projects/SelfRecord.webm")
        self.t.dir("Academia/Projects/_to_delete")
        self.t.project("Academia", "A")
        self.t.dir("Academia/Projects/A/Library/B/Library")  # a project inside a Library
        fs = scan(self.t.config())
        self.assertEqual(self.codes(fs), [
            "file_in_area_root", "file_in_kind_dir", "folder_in_area_root", "folder_in_library",
            "loose_file_root", "reserved_folder",
        ])
        self.assertEqual(fs.unknown_top_level, ["Random Folder"])
        self.assertEqual(fs.ignored_top_level, ["Screenshots"])

    def test_markers(self):
        self.t.project("Academia", "Good", marker="c0000000-0000-4000-8000-0000000000c2")
        p = self.t.project("Academia", "Bad")
        (p / ".os.json").write_text("{not json")
        p2 = self.t.project("Academia", "NoId")
        (p2 / ".os.json").write_text(json.dumps({"kind": "project"}))
        fs = scan(self.t.config())
        m = {f.name: f.marker for f in fs.folders}
        self.assertEqual(m["Good"].notion_page_id, "c00000000000400080000000000000c2")
        self.assertIsNone(m["Good"].error)
        self.assertIn("unreadable", m["Bad"].error)
        self.assertIn("notion_page_id", m["NoId"].error)

    def test_missing_area_and_subdirs(self):
        t = Tree(areas=["Academia"], full=False)
        try:
            fs = scan(t.config())
            areas = {a.folder: a for a in fs.areas}
            self.assertTrue(areas["Academia"].exists)
            self.assertFalse(areas["Academia"].has_projects)
            self.assertFalse(areas["Business"].exists)
        finally:
            t.cleanup()

    def test_scan_writes_nothing(self):
        self.t.project("Academia", "X", marker="c00000000000400080000000000000c2")
        self.t.file("Academia/Projects/X/Library/a.pdf")
        self.t.file("stray.txt")
        before = self.t.listing()
        scan(self.t.config())
        self.assertEqual(before, self.t.listing())


if __name__ == "__main__":
    unittest.main()
