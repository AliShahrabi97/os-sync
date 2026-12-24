import json
import unittest

from helpers import FakeNotion, Tree
from ossync.linker import ALREADY, CONFLICT, SKIPPED, WOULD_WRITE, WRITTEN, link
from ossync.model import dashed
from ossync.reconciler import reconcile
from ossync.scanner import scan


class TestLink(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.pa = self.n.project("Network Model - Control")
        self.pb = self.n.project("Tax Forms", area="Business")
        self.t.project("Academia", "Network Model - Control")
        self.t.project("Business", "Tax Forms")
        self.cfg = self.t.config()

    def tearDown(self):
        self.t.cleanup()

    def run_link(self, **kw):
        return link(reconcile(scan(self.cfg), self.n.snap, self.cfg), self.cfg, **kw)

    def test_dry_run_writes_nothing(self):
        before = self.t.listing()
        res = self.run_link()
        self.assertEqual(res.count(WOULD_WRITE), 2)
        self.assertEqual(before, self.t.listing())
        self.assertFalse(self.t.journal.exists())

    def test_apply_writes_markers_and_journal(self):
        res = self.run_link(apply=True)
        self.assertEqual(res.count(WRITTEN), 2)
        m = json.loads((self.t.root / "Academia/Projects/Network Model - Control/.os.json").read_text())
        self.assertEqual(m["notion_page_id"], dashed(self.pa))
        self.assertEqual(m["kind"], "project")
        self.assertIn(self.pa, m["notion_url"])
        log = self.t.journal.read_text()
        self.assertIn("ossync link", log)
        self.assertIn(f"MARKER Business/Projects/Tax Forms/.os.json -> {dashed(self.pb)} (Tax Forms)", log)

    def test_second_run_changes_nothing(self):
        self.run_link(apply=True)
        before, log = self.t.listing(), self.t.journal.read_text()
        res = self.run_link(apply=True)
        self.assertEqual(res.count(ALREADY), 2)
        self.assertEqual(before, self.t.listing())
        self.assertEqual(log, self.t.journal.read_text())

    def test_plan_after_linking_pairs_by_marker(self):
        self.run_link(apply=True)
        plan = reconcile(scan(self.cfg), self.n.snap, self.cfg)
        self.assertEqual([a.code for a in plan.actions], ["set_local", "set_local"])
        self.assertEqual({p.how for p in plan.pairs}, {"marker"})

    def test_marker_survives_rename(self):
        self.run_link(apply=True)
        old = self.t.root / "Business/Projects/Tax Forms"
        old.rename(self.t.root / "Business/Projects/Paperwork")
        plan = reconcile(scan(self.cfg), self.n.snap, self.cfg)
        self.assertEqual([a.code for a in plan.actions if a.code != "set_local"], ["names_differ"])

    def test_never_overwrites_a_different_marker(self):
        other = "ffffffffffffffffffffffffffffffff"
        p = self.t.root / "Business/Projects/Tax Forms/.os.json"
        p.write_text(json.dumps({"notion_page_id": other}))
        # The plan flags that folder (marker to a missing page), so only the other one is linked.
        res = self.run_link(apply=True)
        self.assertEqual(json.loads(p.read_text())["notion_page_id"], other)
        self.assertEqual(res.count(WRITTEN), 1)

    def test_conflict_reported_for_existing_marker_on_exact_pair(self):
        # A marker appears between plan and link (e.g. written by hand).
        plan = reconcile(scan(self.cfg), self.n.snap, self.cfg)
        p = self.t.root / "Business/Projects/Tax Forms/.os.json"
        p.write_text(json.dumps({"notion_page_id": "ffffffffffffffffffffffffffffffff"}))
        res = link(plan, self.cfg, apply=True)
        self.assertEqual(res.count(CONFLICT), 1)
        self.assertIn("ffffffff", p.read_text())

    def test_only_filter(self):
        res = self.run_link(apply=True, only=["Business/Projects/Tax Forms"])
        self.assertEqual([(i.path, i.status) for i in res.items], [("Business/Projects/Tax Forms", WRITTEN)])
        self.assertFalse((self.t.root / "Academia/Projects/Network Model - Control/.os.json").exists())

    def test_suggested_needs_approval(self):
        self.n.project("Limit Theorems and Noise")
        self.t.project("Academia", "Limit Theorems and noise")
        res = self.run_link(apply=True)
        item = next(i for i in res.items if i.path.endswith("Limit Theorems and noise"))
        self.assertEqual(item.status, SKIPPED)
        res = self.run_link(apply=True, approve=["Academia/Projects/Limit Theorems and noise"])
        item = next(i for i in res.items if i.path.endswith("Limit Theorems and noise"))
        self.assertEqual(item.status, WRITTEN)

    def test_no_journal_when_disabled(self):
        self.cfg.journal_path = None
        res = self.run_link(apply=True)
        self.assertEqual(res.count(WRITTEN), 2)


if __name__ == "__main__":
    unittest.main()
