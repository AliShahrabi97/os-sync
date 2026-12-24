"""The main sync scenarios, as far as a read-only plan can show them."""

import unittest

from helpers import FakeNotion, Tree
from ossync.model import ASK, AUTO, FLAG, INFO
from ossync.reconciler import reconcile
from ossync.scanner import scan


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()

    def tearDown(self):
        self.t.cleanup()

    def plan(self):
        return reconcile(scan(self.t.config()), self.n.snap, self.t.config())

    def codes(self, plan, severity=None, local=False):
        """Action codes; Local Path/Folder updates are left out unless local=True."""
        return sorted(a.code for a in plan.actions if (severity is None or a.severity == severity)
                      and (local or a.code != "set_local"))

    def only(self, plan, code):
        found = [a for a in plan.actions if a.code == code]
        self.assertEqual(len(found), 1, f"expected one {code}, got {[a.title for a in plan.actions]}")
        return found[0]


class TestScenarios(Base):
    def test_1_exact_match_links_without_new_page(self):
        pid = self.n.project("Network Model - Control")
        self.t.project("Academia", "Network Model - Control")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["link"])
        self.assertEqual(self.only(plan, "link").notion_id, pid)
        self.assertEqual(plan.pairs[0].how, "exact")

    def test_2_near_duplicate_asks(self):
        for folder, page in [("Limit Theorems and noise", "Limit Theorems and Noise"),
                             ("Cell_Growth_Organoid", "Cell Growth - Organoid"),
                             ("Stability - Temprature Data", "Stability - Temperature Data")]:
            with self.subTest(folder=folder):
                self.tearDown()
                self.setUp()
                self.n.project(page)
                self.t.project("Academia", folder)
                plan = self.plan()
                self.assertEqual(self.codes(plan), ["link_suggested"])
                self.assertEqual(self.only(plan, "link_suggested").severity, ASK)

    def test_3_no_match_creates_page_in_area(self):
        self.t.project("Recreation", "Photos")
        plan = self.plan()
        a = self.only(plan, "create_page")
        self.assertEqual(a.severity, AUTO)
        self.assertIn("Recreation", a.title)

    def test_4_marker_rename_detected(self):
        pid = self.n.project("Old Name")
        self.t.project("Academia", "New Name", marker=pid)
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["names_differ"])
        self.assertEqual(plan.pairs[0].how, "marker")

    def test_4b_case_only_rename(self):
        pid = self.n.project("Photos", area="Recreation")
        self.t.project("Recreation", "photos", marker=pid)
        self.assertEqual(self.codes(self.plan()), ["names_differ"])

    def test_5_move_between_areas_asks(self):
        pid = self.n.project("Stats Experiments", area="Business")
        self.t.project("Academia", "Stats Experiments", marker=pid)
        self.assertEqual(self.codes(self.plan()), ["area_differs"])

    def test_6_project_moved_to_topics_is_flagged(self):
        pid = self.n.project("People")
        self.t.topic("Academia", "People", marker=pid)
        a = self.only(self.plan(), "kind_mismatch")
        self.assertEqual(a.severity, FLAG)

    def test_6b_same_name_other_kind_without_marker(self):
        self.n.topic("People", area="Social Life")
        self.t.project("Social Life", "People")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["kind_mismatch"])

    def test_7_marker_to_missing_page(self):
        self.t.project("Academia", "Ghost", marker="ffffffffffffffffffffffffffffffff")
        a = self.only(self.plan(), "marker_page_missing")
        self.assertEqual(a.severity, FLAG)

    def test_8_copied_folder_flagged(self):
        pid = self.n.project("Applications 2024")
        self.t.project("Academia", "Applications 2024", marker=pid)
        self.t.project("Business", "Applications 2024", marker=pid)
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["duplicate_marker", "duplicate_marker"])
        self.assertNotIn("create_folder", self.codes(plan))

    def test_8b_same_name_two_areas(self):
        self.n.project("Shared", area="Academia")
        self.t.project("Academia", "Shared")
        self.t.project("Business", "Shared")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["duplicate_name", "link"])  # never auto-create a twin
        link = self.only(plan, "link")
        self.assertTrue(link.path.startswith("Academia/"))

    def test_9_page_without_folder_gets_folder(self):
        self.n.project("Board Games", area="Love Life")
        self.n.topic("Data Science")
        plan = self.plan()
        paths = sorted(a.path for a in plan.actions if a.code == "create_folder")
        self.assertEqual(paths, ["Academia/Topics/Data Science", "Love Life/Projects/Board Games"])

    def test_10_plan_is_idempotent(self):
        self.n.project("A")
        self.n.project("B", area="Business")
        self.t.project("Academia", "a")
        self.t.project("Health", "C")
        self.t.file("Health/Projects/x.webm")
        p1, p2 = self.plan(), self.plan()
        strip = lambda p: [(a.severity, a.code, a.path, a.notion_id) for a in p.actions]
        self.assertEqual(strip(p1), strip(p2))

    def test_11_archived_in_notion_moves_folder(self):
        self.n.project("Summer School Course", archived=True)
        self.t.project("Academia", "Summer School Course")
        a = self.only(self.plan(), "move_to_archived")
        self.assertEqual(a.severity, AUTO)

    def test_11b_archived_folder_active_page_asks(self):
        self.n.project("Old")
        self.t.project("Academia", "Old", archived=True)
        self.assertEqual(self.codes(self.plan()), ["archived_differs", "link"])

    def test_11c_archived_pages_without_folders_are_summarised(self):
        self.n.project("Toefl", area=None, archived=True)
        self.n.project("Exam Prep", area=None, archived=True)
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["archived_without_folder"])
        self.assertIn("2 archived", plan.actions[0].title)

    def test_13_odd_names(self):
        name = "Sam’s Adventures & Café: 🚀"
        self.n.project(name, area="Recreation")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["unsafe_folder_name"])  # ':' can't be a folder name
        self.n.snap.projects[-1].name = "Sam’s Adventures & Café 🚀"
        self.t.project("Recreation", "Sam’s Adventures & Café 🚀")
        self.assertEqual(self.codes(self.plan()), ["link"])

    def test_15_conflict_copy_is_suggested_not_created(self):
        self.n.project("Photos", area="Recreation")
        self.t.project("Recreation", "Photos")
        self.t.project("Recreation", "Photos 2")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["link", "possible_duplicate"])
        self.assertEqual(self.only(plan, "possible_duplicate").severity, ASK)
        # With no "Photos" folder, the copy is suggested as the page's folder:
        t2, n2 = Tree(), FakeNotion()
        try:
            n2.project("Photos", area="Recreation")
            t2.project("Recreation", "Photos 2")
            plan2 = reconcile(scan(t2.config()), n2.snap, t2.config())
            self.assertEqual(sorted(a.code for a in plan2.actions), ["link_suggested"])
        finally:
            t2.cleanup()


class TestTrailingSpaces(Base):
    """Notion titles that start or end with a space (found in the real workspace)."""

    def test_project_links_and_trims(self):
        pid = self.n.project("Cell Growth - Organoid ")
        self.t.project("Academia", "Cell Growth - Organoid")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["link", "trim_title"])
        self.assertTrue(all(a.severity == AUTO for a in plan.actions))
        self.assertEqual(self.only(plan, "trim_title").notion_id, pid)

    def test_marker_pair_trims_instead_of_asking(self):
        pid = self.n.project(" Garden Renovation ", area="Family")
        self.t.project("Family", "Garden Renovation", marker=pid)
        self.assertEqual(self.codes(self.plan()), ["trim_title"])

    def test_area_name_with_space(self):
        self.n.snap.areas[1].name = "Business "
        self.n.project("Tax Forms", area="Business")
        self.t.project("Business", "Tax Forms")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["link", "trim_title"])
        self.assertEqual(self.only(plan, "trim_title").notion_name, "Business ")

    def test_page_without_folder_gets_trimmed_folder(self):
        self.n.project("Sam's Adventures ", area="Recreation")
        plan = self.plan()
        self.assertEqual(self.codes(plan), ["create_folder", "trim_title"])
        self.assertEqual(self.only(plan, "create_folder").path, "Recreation/Projects/Sam's Adventures")

    def test_folder_with_space_still_asks(self):
        self.n.project("Spanish A1", area="Social Life")
        self.t.project("Social Life", "Spanish A1 ")
        self.assertEqual(self.codes(self.plan()), ["link_suggested"])


class TestPhase3Rules(Base):
    def test_reserved_names_are_not_made_into_folders(self):
        self.n.project("_Inbox", area="Recreation")
        self.n.project(".hidden", area="Recreation")
        self.assertEqual(self.codes(self.plan()), ["unsafe_folder_name", "unsafe_folder_name"])

    def test_folder_with_spaces_gets_no_page(self):
        self.t.project("Academia", " Spaced ")
        self.assertEqual(self.codes(self.plan()), ["folder_name_spaces"])

    def test_missing_page_is_flagged_not_recreated(self):
        self.n.project("Board Games", area="Love Life")
        self.n.snap.projects[-1].local_folder = "Missing"
        self.n.snap.projects[-1].local_path = "Love Life/Projects/Board Games"
        a = self.only(self.plan(), "folder_missing")
        self.assertEqual((a.severity, a.path), (FLAG, "Love Life/Projects/Board Games"))
        self.n.snap.projects[-1].local_folder = "Create"
        self.assertEqual(self.codes(self.plan()), ["create_folder"])

    def test_without_last_path_renames_still_ask(self):
        pid = self.n.project("Old Name")
        self.t.project("Academia", "New Name", marker=pid)
        self.assertEqual(self.codes(self.plan(), local=True), ["names_differ", "set_local"])
        set_local = self.only(self.plan(), "set_local")
        self.assertNotIn("Local Path", set_local.payload)   # held until resolved


class TestOtherRules(Base):
    def test_missing_library_created(self):
        self.n.project("X")
        self.t.project("Academia", "X", library=False)
        self.assertEqual(self.codes(self.plan()), ["create_library", "link"])

    def test_page_without_area_flagged(self):
        self.n.project("Floating", area=None)
        self.assertEqual(self.codes(self.plan()), ["page_without_area"])

    def test_marker_on_area_less_page_sets_area(self):
        pid = self.n.project("Floating", area=None)
        self.t.project("Health", "Floating", marker=pid)
        a = self.only(self.plan(), "set_area")
        self.assertEqual(a.severity, AUTO)

    def test_missing_area_subdirs_and_area_folder(self):
        t = Tree(areas=["Academia"], full=False)
        try:
            plan = reconcile(scan(t.config()), self.n.snap, t.config())
            codes = self.codes(plan)
            self.assertEqual(codes.count("create_dir"), 3)
            self.assertEqual(codes.count("area_folder_missing"), 6)
        finally:
            t.cleanup()

    def test_library_files_without_notion_items(self):
        pid = self.n.project("Cell Growth - Organoid")
        self.n.library(by_project={}, inbox=["Learning shapes neural geometry"])
        self.t.project("Academia", "Cell Growth - Organoid")
        for i in range(8):
            self.t.file(f"Academia/Projects/Cell Growth - Organoid/Library/p{i}.pdf")
        plan = self.plan()
        self.assertEqual(self.codes(plan, INFO), ["library_files_not_in_notion", "library_inbox"])
        self.assertEqual(plan.pairs[0].files_in_library, 8)
        self.n.library(by_project={pid: 8})
        self.assertEqual(self.codes(self.plan(), INFO), [])

    def test_misplaced_items_go_to_review(self):
        self.t.file("Health/Projects/SelfRecord.webm")
        self.t.dir("Recreation/Stray")
        self.assertEqual(self.codes(self.plan(), ASK), ["file_in_kind_dir", "folder_in_area_root"])

    def test_invalid_marker_skips_folder(self):
        p = self.t.project("Academia", "Broken")
        (p / ".os.json").write_text("nope")
        self.n.project("Broken")
        plan = self.plan()
        self.assertIn("marker_invalid", self.codes(plan))
        self.assertNotIn("link", self.codes(plan))

    def test_plan_writes_nothing(self):
        self.n.project("A")
        self.t.project("Academia", "A", library=False)
        self.t.project("Academia", "B")
        before = self.t.listing()
        self.plan()
        self.assertEqual(before, self.t.listing())



class TestConfirmedNew(unittest.TestCase):
    def test_a_confirmed_folder_is_not_asked_about_as_a_copy(self):
        t = Tree()
        self.addCleanup(t.cleanup)
        n = FakeNotion()
        pid = n.project("Test Project")
        n.snap.projects[-1].local_path, n.snap.projects[-1].local_folder = "Academia/Projects/Test Project", "Linked"
        t.project("Academia", "Test Project", marker=pid)
        t.project("Academia", "New Test Project", library=False)
        cfg = t.config()
        codes = {a.code: a for a in reconcile(scan(cfg), n.snap, cfg).actions if a.path and "New Test" in a.path}
        self.assertIn("possible_duplicate", codes)
        self.assertNotIn("create_page", codes)
        self.assertNotIn("create_library", codes)      # nothing is made inside a folder that is a question
        cfg.confirmed_new = ["Academia/Projects/New Test Project"]
        codes = {a.code: a for a in reconcile(scan(cfg), n.snap, cfg).actions if a.path and "New Test" in a.path}
        self.assertNotIn("possible_duplicate", codes)
        self.assertIn("create_page", codes)
        self.assertIn("create_library", codes)

if __name__ == "__main__":
    unittest.main()
