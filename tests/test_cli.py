"""End to end: a temporary Desktop + a snapshot file through the CLI."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from helpers import SAMPLE_TOML, FakeNotion, Tree
from ossync.cli import main
from ossync.notion import save_snapshot


class TestCli(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.n = FakeNotion()
        self.n.project("Network Model - Control")
        self.n.project("Board Games", area="Love Life")
        self.t.project("Academia", "Network Model - Control")
        self.t.project("Academia", "Limit Theorems and noise")
        self.n.project("Limit Theorems and Noise")
        self.tmp = tempfile.TemporaryDirectory()
        self.snap = os.path.join(self.tmp.name, "snap.json")
        save_snapshot(self.n.snap, self.snap)
        self.cfgfile = os.path.join(self.tmp.name, "config.toml")  # sample Areas and databases, journal kept in tmp
        with open(self.cfgfile, "w") as fh:
            fh.write('journal_path = "journal.log"\nstate_dir = "state"\n'  # relative to the config file
                     + SAMPLE_TOML)
        os.environ.pop("OSSYNC_CONFIG", None)

    def tearDown(self):
        self.t.cleanup()
        self.tmp.cleanup()

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--config", self.cfgfile, "--root", str(self.t.root), *args])
        return code, out.getvalue()

    def test_scan_text_and_json(self):
        code, out = self.run_cli("scan")
        self.assertEqual(code, 0)
        self.assertIn("Limit Theorems and noise", out)
        code, out = self.run_cli("scan", "--format", "json")
        self.assertEqual(len(json.loads(out)["folders"]), 2)

    def test_plan_formats(self):
        before = self.t.listing()
        code, text = self.run_cli("plan", "--notion-snapshot", self.snap)
        self.assertEqual(code, 0)
        self.assertIn("AUTO (2)", text)
        self.assertIn("ASK (1)", text)
        _, md = self.run_cli("plan", "--notion-snapshot", self.snap, "--format", "md")
        self.assertIn("## Pairs", md)
        _, js = self.run_cli("plan", "--notion-snapshot", self.snap, "--format", "json")
        codes = sorted(a["code"] for a in json.loads(js)["actions"])
        self.assertEqual(codes, ["create_folder", "link", "link_suggested"])
        self.assertEqual(before, self.t.listing())

    def test_output_file(self):
        out = os.path.join(self.tmp.name, "plan.md")
        self.run_cli("plan", "--notion-snapshot", self.snap, "--format", "md", "-o", out)
        with open(out, encoding="utf-8") as fh:
            self.assertTrue(fh.read().startswith("# Sync plan"))

    def test_link_dry_run_then_apply(self):
        before = self.t.listing()
        _, out = self.run_cli("link", "--notion-snapshot", self.snap)
        self.assertIn("dry run", out)
        self.assertIn("Would write (1)", out)
        self.assertIn("Skipped (1)", out)  # Limit Theorems: close name only
        self.assertEqual(before, self.t.listing())
        _, out = self.run_cli("link", "--notion-snapshot", self.snap, "--apply",
                              "--approve", "Academia/Projects/Limit Theorems and noise")
        self.assertIn("Written (2)", out)
        with open(os.path.join(self.tmp.name, "journal.log"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().count("MARKER "), 2)
        _, out = self.run_cli("link", "--notion-snapshot", self.snap, "--apply")
        self.assertIn("Already linked (2)", out)

    def test_sync_dry_run_and_review_file(self):
        before = self.t.listing()
        review = os.path.join(self.tmp.name, "review.md")
        code, out = self.run_cli("sync", "--notion-snapshot", self.snap, "--review", review)
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)
        self.assertIn("Would do (2)", out)          # link, create_folder
        self.assertIn("Blocked (2)", out)           # Local Path: the real databases aren't allowed by default
        self.assertIn("Review list (1)", out)       # Limit Theorems: close name only
        self.assertEqual(before, self.t.listing())
        with open(review, encoding="utf-8") as fh:
            self.assertIn("Limit Theorems and noise", fh.read())

    def test_sync_apply_needs_live_notion(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli("sync", "--notion-snapshot", self.snap, "--apply")
        self.assertIn("live Notion", str(ctx.exception))

    def test_review_approve_snooze_status(self):
        code, out = self.run_cli("review", "--notion-snapshot", self.snap)
        self.assertEqual(code, 0)
        key, tag = out.split()[0], out.split("]")[0]
        self.assertEqual(len(key), 12)
        self.assertIn("can approve", tag)             # Limit Theorems: link_suggested
        before = self.t.listing()
        code, out = self.run_cli("approve", key, "--notion-snapshot", self.snap)
        self.assertEqual(code, 0)
        self.assertIn("ossync approve: dry run", out)
        self.assertEqual(before, self.t.listing())
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli("approve", key, "--notion-snapshot", self.snap, "--apply")
        self.assertIn("live Notion", str(ctx.exception))
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli("approve", "000000000000", "--notion-snapshot", self.snap)
        self.assertIn("not in the current plan", str(ctx.exception))
        _, out = self.run_cli("snooze", key)
        self.assertIn("Snoozed until", out)
        _, out = self.run_cli("review", "--notion-snapshot", self.snap)
        self.assertIn("Nothing to review. (1 snoozed", out)
        _, out = self.run_cli("snooze", key, "--clear")
        self.assertIn("Shown again", out)
        _, out = self.run_cli("status")
        self.assertIn("No status yet", out)

    def test_watch_once_dry_run(self):
        from ossync import watcher
        from ossync.notion import load_snapshot
        real_snap, real_client = watcher.fetch_snapshot, watcher.default_client
        watcher.default_client = lambda cfg: None
        snap = load_snapshot(self.snap)
        try:
            import ossync.watcher as w
            orig_init = w.Daemon.__init__

            def init(this, cfg, *a, **kw):
                kw["snapshot"] = lambda c, client: snap
                kw["client_factory"] = lambda c: None
                orig_init(this, cfg, *a, **kw)
            w.Daemon.__init__ = init
            before = self.t.listing()
            code, out = self.run_cli("watch", "--once")
            self.assertEqual(code, 0)
            self.assertIn("dry run", out)
            self.assertEqual(before, self.t.listing())
            _, out = self.run_cli("status")
            self.assertIn("Mode: dry run", out)
            self.assertIn("Review: 1", out)
        finally:
            w.Daemon.__init__ = orig_init
            watcher.fetch_snapshot, watcher.default_client = real_snap, real_client

    def test_not_set_up_refuses_but_status_works(self):
        with open(self.cfgfile, "w") as fh:
            fh.write('journal_path = "journal.log"\nstate_dir = "state"\n')   # no Areas, no databases
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli("sync", "--notion-snapshot", self.snap)
        self.assertIn("Not set up yet", str(ctx.exception))
        self.assertIn("No Areas", str(ctx.exception))
        self.assertEqual(self.run_cli("status")[0], 0)

    def test_plan_without_token_or_snapshot_explains(self):
        os.environ.pop("NOTION_TOKEN", None)
        from ossync import notion
        real = notion.find_token
        import ossync.cli as cli
        cli.find_token = lambda cfg: None
        try:
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli("plan")
            self.assertIn("NOTION_TOKEN", str(ctx.exception))
        finally:
            cli.find_token = real


if __name__ == "__main__":
    unittest.main()
