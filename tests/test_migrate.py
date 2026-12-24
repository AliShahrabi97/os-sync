"""Phase 5: zotero-migrate planning, and the Zotero write policy."""

import json
import tempfile
import unittest
from pathlib import Path

from helpers import AREA_IDS
from test_library import Base, lib

from ossync.migrate import Rule, apply_migration, plan_migration
from ossync.scanner import scan
from ossync.zotero_api import ZoteroLocal, ZoteroWriteRefused


class TestPlan(Base):
    def rules(self):
        return [
            Rule(["Old Remote"], "Academia/Projects/Cell Growth - Organoid", "keep"),
            Rule(["Mixed"], "Academia/Topics/Models & Methods", title_contains="special"),
            Rule(["Mixed"], "Inbox", tag="hint"),
            Rule(["Books"], "Inbox", expect_type="book"),
        ]

    def test_rules_and_notion(self):
        self.z.item("AAAA0001", "Paper A", ("Old Remote",))
        self.z.item("AAAA0002", "Paper B", ("Old Remote", "Ref"))
        self.z.item("AAAA0003", "A special one", ("Mixed",))
        self.z.item("AAAA0004", "Plain", ("Mixed",))
        self.z.item("AAAA0005", "A book?", ("Books",), itype="journalArticle")
        self.z.item("AAAA0006", "Known in Notion", ("Books",), itype="book")
        lib(self.fn, "Known in Notion", "AAAA0006", projects=[self.pid], topics=[AREA_IDS["Academia"]])
        mp = plan_migration(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg, self.rules())
        proj = ("Academia", "Projects", "Cell Growth - Organoid")
        self.assertIn(proj, mp.placements["AAAA0001"])
        self.assertIn(proj + ("Ref",), mp.placements["AAAA0002"])
        self.assertEqual(list(mp.placements["AAAA0003"]), [("Academia", "Topics", "Models & Methods")])
        self.assertNotIn("AAAA0003", mp.tags)            # the title rule claimed it
        self.assertEqual(mp.tags["AAAA0004"], {"hint"})
        self.assertIn("AAAA0004", mp.inbox)
        self.assertNotIn("AAAA0006", mp.inbox)           # Notion files it in the project
        self.assertEqual(list(mp.placements["AAAA0006"]), [proj])   # no Area collection
        self.assertEqual(len(mp.type_checks), 1)
        self.assertEqual(mp.new_collections[0], ("Academia",))
        self.assertIn(proj + ("Ref",), mp.new_collections)

    def test_idempotent(self):
        self.z.item("AAAA0001", "Paper A", ("Old Remote",), ("Academia", "Projects", "Cell Growth - Organoid"))
        mp = plan_migration(self.z.snap, scan(self.cfg), None, self.cfg, self.rules())
        self.assertEqual(mp.placements, {})
        self.assertEqual(mp.new_collections, [])

    def test_missing_target_folder_noted(self):
        self.z.item("AAAA0001", "Paper A", ("Old Remote",))
        mp = plan_migration(self.z.snap, scan(self.cfg), None, self.cfg,
                            [Rule(["Old Remote"], "Academia/Projects/Nope")])
        self.assertEqual(mp.placements, {})
        self.assertTrue(any("no such Project/Topic folder" in n for n in mp.notes))


class FakeZoteroAPI:
    def __init__(self, items):
        self.items = items            # key -> {"version", "collections", "tags"}
        self.cols = {}
        self.calls = []

    def __call__(self, method, path, body, headers):
        self.calls.append((method, path, body, headers))
        h = {"zotero-server-id": "srv1"}
        if path == "":
            return 200, h, None
        if method != "GET":
            assert headers.get("Zotero-Server-ID") == "srv1" and headers.get("Zotero-API-Key") == "k"
        if method == "GET" and path.startswith("users/0/collections"):
            data = [{"key": k, "data": v} for k, v in self.cols.items()]
            return 200, {**h, "total-results": str(len(data))}, data
        if method == "POST" and path == "users/0/collections":
            k = f"N{len(self.cols):07d}"
            self.cols[k] = {"name": body[0]["name"], "parentCollection": body[0].get("parentCollection", False)}
            return 200, h, {"success": {"0": k}, "failed": {}}
        if method == "GET" and path.startswith("users/0/items/"):
            it = self.items[path.rsplit("/", 1)[1]]
            return 200, h, {"key": path.rsplit("/", 1)[1], "version": it["version"],
                            "data": {"collections": list(it["collections"]), "tags": list(it["tags"])}}
        if method == "PATCH":
            it = self.items[path.rsplit("/", 1)[1]]
            assert headers.get("If-Unmodified-Since-Version") == str(it["version"])
            it.update({k: v for k, v in body.items()})
            it["version"] += 1
            return 204, h, None
        raise AssertionError((method, path))


class TestApply(Base):
    def test_apply_adds_only(self):
        self.z.item("AAAA0001", "Paper A", ("Old Remote", "Ref"))
        old = self.z.snap.items["AAAA0001"].collections[0]
        mp = plan_migration(self.z.snap, scan(self.cfg), None, self.cfg,
                            [Rule(["Old Remote"], "Academia/Projects/Cell Growth - Organoid", "keep", tag="t")])
        fake = FakeZoteroAPI({"AAAA0001": {"version": 5, "collections": [old], "tags": [{"tag": "x"}]}})
        api = ZoteroLocal(key="k", transport=fake, min_interval=0)
        with tempfile.TemporaryDirectory() as d:
            done, failed = apply_migration(mp, self.z.snap, api, Path(d) / "j.log", log=lambda *_: None)
            self.assertEqual(failed, 0)
            self.assertIn("ZOTERO COLLECTION Academia", (Path(d) / "j.log").read_text())
        names = sorted(v["name"] for v in fake.cols.values())
        self.assertEqual(names, sorted(["Academia", "Projects", "Cell Growth - Organoid", "Ref"]))
        it = fake.items["AAAA0001"]
        self.assertEqual(it["collections"][0], old)          # old collection kept
        self.assertEqual(len(it["collections"]), 2)
        self.assertEqual([t["tag"] for t in it["tags"]], ["x", "t"])
        # second run: nothing new
        n = len(fake.calls)
        done2, _ = apply_migration(mp, self.z.snap, api, None, log=lambda *_: None)
        self.assertEqual(done2, 0)
        self.assertFalse(any(c[0] in ("POST", "PATCH") for c in fake.calls[n:]))

    def test_policy(self):
        api = ZoteroLocal(key="k", transport=FakeZoteroAPI({}), min_interval=0)
        with self.assertRaises(ZoteroWriteRefused):
            api.request("DELETE", "users/0/items/AAAA0001")
        with self.assertRaises(ZoteroWriteRefused):
            api.request("PATCH", "users/0/items/AAAA0001", {"collections": []})   # no fresh read
        api.policy.current["AAAA0001"] = {"collections": {"C1"}, "tags": set()}
        with self.assertRaises(ZoteroWriteRefused):
            api.request("PATCH", "users/0/items/AAAA0001", {"collections": ["C2"]})
        with self.assertRaises(ZoteroWriteRefused):
            api.request("PATCH", "users/0/items/AAAA0001", {"title": "x"})
        with self.assertRaises(ZoteroWriteRefused):
            api.request("POST", "users/0/items", [{"itemType": "book"}])


if __name__ == "__main__":
    unittest.main()


class TestAreaMigration(Base):
    def test_area_only_goes_to_area_collection(self):
        acad = AREA_IDS["Academia"]
        self.z.item("AAAA0001", "General", ("Random Paper",))
        self.z.item("AAAA0002", "Ruled", ("Old",))
        self.z.item("AAAA0003", "Project one", ("Random Paper",))
        lib(self.fn, "General", "AAAA0001", topics=[acad])
        lib(self.fn, "Ruled", "AAAA0002", topics=[acad])
        lib(self.fn, "Project one", "AAAA0003", projects=[self.pid], topics=[acad])
        mp = plan_migration(self.z.snap, scan(self.cfg), self.fn.snap, self.cfg,
                            [Rule(["Old"], "Academia/Topics/Models & Methods"), Rule(["Random Paper"], "Inbox")])
        self.assertEqual(list(mp.placements["AAAA0001"]), [("Academia",)])
        self.assertEqual(list(mp.placements["AAAA0002"]), [("Academia", "Topics", "Models & Methods")])
        self.assertEqual(list(mp.placements["AAAA0003"]), [("Academia", "Projects", "Cell Growth - Organoid")])
        self.assertNotIn("AAAA0001", mp.inbox)


class TestMissingCollections(Base):
    def test_list_and_create(self):
        from ossync.library import missing_collections
        self.z.coll("Academia", "Topics", "Models & Methods")
        miss = missing_collections(self.z.snap, scan(self.cfg), self.cfg)
        self.assertEqual(miss, [("Academia/Projects/Cell Growth - Organoid",
                                 ("Academia", "Projects", "Cell Growth - Organoid"))])
        fake = FakeZoteroAPI({})
        fake.cols = {"T0000001": {"name": "Academia", "parentCollection": False}}
        api = ZoteroLocal(key="k", transport=fake, min_interval=0)
        key, created = api.ensure_collection(miss[0][1])
        self.assertEqual(created, ["Academia ▸ Projects", "Academia ▸ Projects ▸ Cell Growth - Organoid"])
        self.assertEqual(api.ensure_collection(miss[0][1])[1], [])

    def test_unlinked_and_archived_skipped(self):
        from ossync.library import missing_collections
        self.t.project("Academia", "Fresh")
        self.t.project("Academia", "Old", archived=True, marker="b" * 32)
        self.z.coll("Academia", "Projects", "Cell Growth - Organoid")
        self.z.coll("Academia", "Topics", "Models & Methods")
        self.assertEqual(missing_collections(self.z.snap, scan(self.cfg), self.cfg), [])
