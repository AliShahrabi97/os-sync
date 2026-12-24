import json
import os
import tempfile
import unittest

import helpers  # noqa: F401
from ossync.config import Config
from ossync.model import NotionSnapshot, norm_id
from ossync.notion import (
    NotionClient, ReadOnlyViolation, build_snapshot, check_read_only, load_snapshot, save_snapshot,
)

ACADEMIA = "c0000000-0000-4000-8000-0000000000c1"
L1 = "11111111111111111111111111111111"


def page(id, title, title_prop="Name", **props):
    p = {"id": id, "archived": False, "in_trash": False, "last_edited_time": "2026-12-05T00:00:00.000Z",
         "properties": {title_prop: {"id": "title", "type": "title", "title": [{"plain_text": title}]}}}
    for k, v in props.items():
        k = k.replace("_", " ").replace("AreaTopic", "Area/Topic")
        if isinstance(v, bool):
            p["properties"][k] = {"type": "checkbox", "checkbox": v}
        elif isinstance(v, list):
            p["properties"][k] = {"id": k[:4], "type": "relation", "relation": [{"id": x} for x in v],
                                  "has_more": False}
        else:
            p["properties"][k] = {"type": "status", "status": {"name": v}}
    return p


class TestReadOnly(unittest.TestCase):
    def test_guard(self):
        check_read_only("GET", "pages/abc")
        check_read_only("POST", "data_sources/a0000000-0000-4000-8000-0000000000a2/query")
        for method, path in [("POST", "pages"), ("PATCH", "pages/abc"), ("DELETE", "blocks/abc"),
                             ("POST", "data_sources/a0000000-0000-4000-8000-0000000000a2"),
                             ("POST", "databases/x/query/../../pages")]:
            with self.subTest(method=method, path=path), self.assertRaises(ReadOnlyViolation):
                check_read_only(method, path)

    def test_client_never_sends_a_write(self):
        sent = []
        c = NotionClient("t", transport=lambda m, p, b: sent.append((m, p)) or {}, min_interval=0)
        with self.assertRaises(ReadOnlyViolation):
            c.request("PATCH", "pages/abc", {"properties": {}})
        self.assertEqual(sent, [])

    def test_pagination(self):
        calls = []

        def transport(method, path, body):
            calls.append(body.get("start_cursor"))
            if body.get("start_cursor") is None:
                return {"results": [{"id": "1"}], "has_more": True, "next_cursor": "c2"}
            return {"results": [{"id": "2"}], "has_more": False}

        c = NotionClient("t", transport=transport, min_interval=0)
        self.assertEqual([p["id"] for p in c.query_all("a0000000-0000-4000-8000-0000000000a2")], ["1", "2"])
        self.assertEqual(calls, [None, "c2"])

    def test_relation_overflow_is_followed(self):
        pg = page("p1", "Note")
        pg["properties"]["Project"] = {"id": "Pr", "type": "relation", "relation": [{"id": "a"}], "has_more": True}

        def transport(method, path, body):
            self.assertEqual((method, path), ("GET", "pages/p1/properties/Pr"))
            return {"results": [{"type": "relation", "relation": {"id": x}} for x in "abc"], "has_more": False}

        c = NotionClient("t", transport=transport, min_interval=0)
        self.assertEqual(c.relation_ids(pg, "Project"), ["a", "b", "c"])


class TestOptionalDatabases(unittest.TestCase):
    def test_library_and_notes_left_out_are_not_read(self):
        from helpers import sample_config
        from ossync.notion import fetch_snapshot
        cfg = sample_config()
        cfg.notion.library = cfg.notion.notes = ""
        asked = []

        def transport(method, path, body):
            asked.append(path)
            return {"results": [], "has_more": False, "properties": {}}
        fetch_snapshot(cfg, NotionClient("t", transport=transport, min_interval=0))
        queries = [x for x in asked if x.endswith("/query")]
        self.assertEqual(queries, [f"data_sources/{cfg.notion.areas_topics}/query",
                                   f"data_sources/{cfg.notion.projects}/query"])


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()

    def build(self):
        topic_id = "c0000000-0000-4000-8000-0000000000c3"
        at = [
            page(ACADEMIA, "Academia", Type="Area", Archived=False),
            page(topic_id, "Models & Methods", Type="Topic", Root_Area=[ACADEMIA]),
        ]
        proj = [
            page("c0000000-0000-4000-8000-0000000000c2", "Cell Growth - Organoid", title_prop="Project Name",
                 Area=[ACADEMIA], Archived=False, Waiting=False, Status="On Going"),
            page("c0000000-0000-4000-8000-0000000000c4", "Exam Prep", title_prop="Project Name",
                 Area=[], Archived=True),
        ]
        lib = [
            page(L1, "Paper A", Project=["c0000000-0000-4000-8000-0000000000c2"], AreaTopic=[topic_id]),
            page("l2", "Orphan reading", Project=[], AreaTopic=[]),
            page("l3", "Archived orphan", Project=[], AreaTopic=[], Archived=True),
        ]
        notes = [
            page("n1", "Linked via library only", Project=[], AreaTopic=[], Library=[L1]),
            page("n2", "Meeting", Project=[], AreaTopic=[], Library=[]),
        ]
        trashed = page("x", "Trashed project", title_prop="Project Name", Area=[ACADEMIA])
        trashed["in_trash"] = True
        return build_snapshot(self.cfg, at, proj + [trashed], lib, notes)

    def test_build(self):
        s = self.build()
        self.assertEqual([a.name for a in s.areas], ["Academia"])
        self.assertEqual(s.topics[0].area_id, norm_id(ACADEMIA))
        self.assertEqual([p.name for p in s.projects], ["Cell Growth - Organoid", "Exam Prep"])
        self.assertIsNone(s.projects[1].area_id)
        self.assertTrue(s.projects[1].archived)
        self.assertEqual(s.projects[0].status, "On Going")
        self.assertEqual(s.library.total, 3)
        self.assertEqual(s.library.by_project, {"c00000000000400080000000000000c2": 1})
        self.assertEqual([i.name for i in s.library.inbox], ["Orphan reading"])
        self.assertEqual([i.name for i in s.notes.inbox], ["Meeting"])

    def test_roundtrip(self):
        s = self.build()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "snap.json")
            save_snapshot(s, path)
            again = load_snapshot(path)
        self.assertEqual(s.to_dict(), again.to_dict())

    def test_ids_from_urls(self):
        d = {"areas": [{"id": "https://app.notion.com/p/c00000000000400080000000000000c1", "name": "Academia"}],
             "projects": [{"id": "x-c0000000-0000-4000-8000-0000000000c2",
                           "name": "P", "area_id": "https://app.notion.com/p/c00000000000400080000000000000c1"}]}
        s = NotionSnapshot.from_dict(json.loads(json.dumps(d)))
        self.assertEqual(s.projects[0].area_id, s.areas[0].id)
        self.assertEqual(s.projects[0].id, "c00000000000400080000000000000c2")


if __name__ == "__main__":
    unittest.main()
