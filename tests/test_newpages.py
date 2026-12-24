"""Phase 7.3: a new page's properties are chosen in the panel before it goes to Notion,
and a new page always waits for a click, even when changes are applied automatically."""

import json
import unittest

from helpers import AREA_IDS, FakeNotion, Tree
from ossync.newpages import (
    BadValue, check_value, form, keep_only, load_confirmed, load_values, notion_props, project_fields, set_value,
)
from ossync.notion import NotionClient, SyncPolicy
from ossync.serve import Server, panel_view
from ossync.state import Settings
from ossync.watcher import Daemon
from test_executor import PROJECT_FIELDS, STATUS_OPTIONS, TEST_AT, TEST_PR, Base, FakeAPI
from test_watcher import Clock, Transport

NEW = "Academia/Projects/New Thing"


def fields_of(cfg):
    return project_fields(FakeAPI().schema(TEST_PR)["properties"], cfg)


def posted(api):
    return [b for m, p, b in api.writes() if m == "POST" and p == "pages"]


class TestFields(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)
        self.cfg = self.t.config()
        self.f = fields_of(self.cfg)

    def test_read_from_the_schema(self):
        self.assertEqual(list(self.f), ["status", "waiting", "high_priority", "review_days"])
        self.assertEqual(self.f["status"]["options"], STATUS_OPTIONS)
        self.assertEqual(self.f["status"]["default"], "Not started")
        self.assertIs(self.f["waiting"]["default"], False)
        self.assertIsNone(self.f["review_days"]["default"])

    def test_missing_or_other_type_is_not_offered(self):
        props = dict(PROJECT_FIELDS)
        props.pop("High Priority")
        props["Waiting"] = {"type": "select", "select": {"options": []}}
        self.assertEqual(list(project_fields(props, self.cfg)), ["status", "review_days"])
        self.assertEqual(project_fields(None, self.cfg), {})

    def test_default_status_falls_back_to_the_first_option(self):
        props = {"Status": {"type": "status", "status": {"options": [{"name": "Todo"}, {"name": "Doing"}]}}}
        self.assertEqual(project_fields(props, self.cfg)["status"]["default"], "Todo")

    def test_starting_values_are_the_templates(self):
        props = PROJECT_FIELDS
        tpl = {"properties": {"Status": {"type": "status", "status": {"name": "On Hold"}},
                              "Waiting": {"type": "checkbox", "checkbox": True},
                              "Review Frequency (d)": {"type": "number", "number": 30}}}
        f = project_fields(props, self.cfg, tpl)
        self.assertEqual((f["status"]["default"], f["waiting"]["default"], f["high_priority"]["default"],
                          f["review_days"]["default"]), ("On Hold", True, False, 30))
        # turning off what the template turns on is a choice, so it is sent
        self.assertEqual(notion_props({"waiting": False, "status": "On Hold"}, f), {"Waiting": {"checkbox": False}})
        # a renamed option: the template's value counts, not the name in the config
        renamed = {"Status": {"type": "status", "status": {"options": [{"name": "Backlog"}, {"name": "To do"}]}}}
        tpl2 = {"properties": {"Status": {"type": "status", "status": {"name": "To do"}}}}
        self.assertEqual(project_fields(renamed, self.cfg, tpl2)["status"]["default"], "To do")
        self.assertEqual(project_fields(renamed, self.cfg)["status"]["default"], "Backlog")

    def test_values_are_checked(self):
        for fid, bad in (("status", "Someday"), ("status", 3), ("waiting", "yes"), ("waiting", 1),
                         ("review_days", 0), ("review_days", 7.5), ("review_days", True),
                         ("review_days", "7"), ("review_days", 4000), ("area", "Health"), ("nope", 1)):
            with self.assertRaises(BadValue, msg=(fid, bad)):
                check_value(fid, bad, self.f)
        self.assertEqual(check_value("review_days", 7.0, self.f), 7)
        self.assertIsNone(check_value("review_days", "", self.f))
        self.assertEqual(check_value("status", "In progress", self.f), "In progress")

    def test_only_what_differs_from_the_default_is_sent(self):
        self.assertEqual(notion_props({"status": "Not started", "waiting": False, "review_days": None}, self.f), {})
        self.assertEqual(notion_props({"status": "On Hold", "high_priority": True, "review_days": 14}, self.f), {
            "Status": {"status": {"name": "On Hold"}}, "High Priority": {"checkbox": True},
            "Review Frequency (d)": {"number": 14}})
        with self.assertRaises(BadValue):   # an option deleted in Notion since it was chosen
            notion_props({"status": "Gone"}, self.f)

    def test_form(self):
        topic = form("topic", "Academia", self.f, {"status": "Done"})
        self.assertEqual([(x["id"], x["kind"], x["value"]) for x in topic], [("area", "fixed", "Academia")])
        self.assertEqual(topic[0]["label"], "Root Area")
        proj = form("project", "Health", self.f, {"waiting": True})
        self.assertEqual([(x["id"], x["kind"], x["value"]) for x in proj], [
            ("area", "fixed", "Health"), ("status", "choice", "Not started"), ("waiting", "toggle", True),
            ("high_priority", "toggle", False), ("review_days", "number", None)])
        self.assertEqual(proj[0]["label"], "Area")
        self.assertEqual(proj[4]["unit"], "days")

    def test_kept_by_folder_until_the_page_exists(self):
        set_value(self.cfg, NEW, "status", "In progress", self.f)
        set_value(self.cfg, NEW, "review_days", 30, self.f)
        set_value(self.cfg, "Academia/Projects/Other", "waiting", True, self.f)
        self.assertEqual(load_values(self.cfg)[NEW], {"status": "In progress", "review_days": 30})
        set_value(self.cfg, NEW, "status", "Not started", self.f)        # back to the default: forgotten
        self.assertEqual(load_values(self.cfg)[NEW], {"review_days": 30})
        with self.assertRaises(BadValue):
            set_value(self.cfg, NEW, "review_days", -1, self.f)
        self.assertEqual(load_values(self.cfg)[NEW], {"review_days": 30})
        keep_only(self.cfg, [NEW])
        self.assertEqual(list(load_values(self.cfg)), [NEW])


class TestPolicy(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)
        f = fields_of(self.t.config())
        self.pid = "e" * 32
        self.policy = SyncPolicy({self.pid: "projects"}, {"projects": {"Local Path"}, "areas_topics": set()},
                                 {"projects": TEST_PR, "areas_topics": TEST_AT}, AREA_IDS.values(), {"Area"},
                                 "Type", "Topic", {"projects": {"Project Name", "Area"}, "areas_topics": {"Name"}},
                                 {"projects": {x["prop"]: x for x in f.values()}})

    def post(self, db, **props):
        return self.policy.allows("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": db},
                                                    "properties": {"Project Name": {"title": []}, **props}})

    def test_chosen_values_only_when_creating_and_only_well_formed(self):
        self.assertTrue(self.post(TEST_PR, Status={"status": {"name": "In progress"}},
                                  Waiting={"checkbox": True}, **{"Review Frequency (d)": {"number": 7}}))
        self.assertFalse(self.post(TEST_PR, Status={"status": {"name": "Someday"}}))
        self.assertFalse(self.post(TEST_PR, Status={"status": {"name": "Done", "color": "red"}}))
        self.assertFalse(self.post(TEST_PR, Waiting={"checkbox": "yes"}))
        self.assertFalse(self.post(TEST_PR, **{"Review Frequency (d)": {"number": True}}))
        self.assertFalse(self.post(TEST_PR, **{"Review Frequency (d)": {"number": 0}}))
        self.assertFalse(self.post(TEST_PR, Archived={"checkbox": True}))       # never offered
        self.assertFalse(self.post(TEST_AT, Status={"status": {"name": "Done"}}))  # not for Topics
        self.assertFalse(self.policy.allows("PATCH", f"pages/{self.pid}",
                                            {"properties": {"Status": {"status": {"name": "Done"}}}}))


class TestExecutor(Base):
    def setUp(self):
        super().setUp()
        self.t.dir(NEW)
        self.t.dir("Academia/Projects/Second One/Library")
        self.f = fields_of(self.cfg)

    def test_held_projects_wait_and_the_rest_is_done(self):
        self.t.dir("Academia/Topics/New Topic/Library")
        res = self.run_sync(hold_new_pages=True)
        by_path = {i.action.path: (i.status, i.note) for i in res.items if i.action.code == "create_page"}
        self.assertEqual(by_path[NEW], ("would do", "waits for your OK"))
        self.assertEqual(by_path["Academia/Projects/Second One"], ("would do", "waits for your OK"))
        self.assertEqual(by_path["Academia/Topics/New Topic"][0], "done")      # nothing to choose: no wait
        self.assertEqual(self.status(res, "create_library"), [("would do", "waits with its page")])
        self.assertFalse((self.t.root / NEW / "Library").exists())
        self.assertEqual([b["parent"]["data_source_id"] for b in posted(self.api)], [TEST_AT])
        self.assertFalse((self.t.root / NEW / ".os.json").exists())

    def test_template_values_are_read_before_creating(self):
        self.api.template_props["Waiting"] = {"type": "checkbox", "checkbox": True}
        self.run_sync(new_pages={NEW: {"waiting": False}}, paths={NEW})
        (body,) = posted(self.api)
        self.assertEqual(body["properties"]["Waiting"], {"checkbox": False})

    def test_chosen_values_go_with_the_new_page(self):
        values = {NEW: {"status": "In progress", "high_priority": True, "review_days": 14},
                  "Academia/Projects/Second One": {"status": "Not started"}}
        res = self.run_sync(new_pages=values)
        self.assertEqual([s for s, _ in self.status(res, "create_page")], ["done", "done"])
        bodies = {b["properties"]["Project Name"]["title"][0]["text"]["content"]: b["properties"]
                  for b in posted(self.api)}
        self.assertEqual(bodies["New Thing"]["Status"], {"status": {"name": "In progress"}})
        self.assertEqual(bodies["New Thing"]["High Priority"], {"checkbox": True})
        self.assertEqual(bodies["New Thing"]["Review Frequency (d)"], {"number": 14})
        self.assertNotIn("Waiting", bodies["New Thing"])
        self.assertFalse({"Status", "Waiting", "High Priority", "Review Frequency (d)"} & set(bodies["Second One"]))
        journal = self.t.journal.read_text()
        self.assertIn("template Project Template, Status 'In progress', High Priority on, "
                      "Review Frequency (d) 14 (undo", journal)

    def test_a_value_that_no_longer_fits_stops_that_page_only(self):
        res = self.run_sync(new_pages={NEW: {"status": "Renamed Option"}})
        by_path = {i.action.path: (i.status, i.note) for i in res.items if i.action.code == "create_page"}
        self.assertEqual(by_path[NEW][0], "failed")
        self.assertIn("Choose again in the panel", by_path[NEW][1])
        self.assertEqual(by_path["Academia/Projects/Second One"][0], "done")
        self.assertEqual(len(posted(self.api)), 1)

    def test_one_folder_only(self):
        res = self.run_sync(codes={"create_page", "create_library"}, paths={NEW})
        self.assertEqual([(i.action.path, i.status) for i in res.items], [(NEW + "/Library", "done"), (NEW, "done")])
        self.assertEqual(len(posted(self.api)), 1)
        self.assertFalse((self.t.root / "Academia/Projects/Second One/.os.json").exists())


class TestDaemonAndPanel(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.addCleanup(self.t.cleanup)
        self.n = FakeNotion()
        self.cfg = self.t.config()
        self.cfg.zotero.enabled = False
        self.cfg.notion.areas_topics, self.cfg.notion.projects = TEST_AT, TEST_PR
        self.n.snap.project_fields = fields_of(self.cfg)
        self.api = Transport()
        self.sent = []
        self.t.dir(NEW)                          # no Library/ yet: it waits with the page
        self.t.dir("Academia/Topics/New Topic/Library")

    def make(self, cfg, **kw):
        return Daemon(cfg, settings=Settings(apply=True),
                      client_factory=lambda c: NotionClient("t", transport=self.api, min_interval=0),
                      snapshot=lambda c, client: self.n.snap, clock=Clock(), **kw)

    def server(self):
        srv = Server(self.cfg, self.sent.append, make_daemon=self.make)
        srv.daemon.step()
        return srv

    def call(self, srv, cmd, **args):
        srv.handle(json.dumps({"id": 9, "cmd": cmd, "args": args}))
        for j in srv._jobs:
            j.join()
        return [m for m in self.sent if m.get("id") == 9][-1]

    def pending(self):
        view = [m for m in self.sent if m.get("event") == "view"][-1]
        return next(s for s in view["sections"] if s["id"] == "pending")

    def test_apply_mode_shows_the_forms_and_waits(self):
        srv = self.server()
        sec = self.pending()
        rows = {r["path"]: r for r in sec["rows"]}
        self.assertEqual(list(rows), [NEW])                       # the Topic didn't wait
        self.assertEqual([b["parent"]["data_source_id"] for b in posted(self.api)], [TEST_AT])
        self.assertEqual([f["id"] for f in rows[NEW]["fields"]],
                         ["area", "status", "waiting", "high_priority", "review_days"])
        self.assertEqual(rows[NEW]["buttons"][0]["cmd"], "create_page")
        self.assertTrue(rows[NEW]["buttons"][0]["confirm"])
        self.assertIn("Library/ folder is made with it", rows[NEW]["detail"])
        self.assertIn("including 1 new Notion page", sec["buttons"][0]["confirm"])
        self.assertEqual(srv.view()["badge"], 1)

    def test_set_values_then_create_one_page(self):
        srv = self.server()
        self.assertTrue(self.call(srv, "page_value", path=NEW, field="status", value="On Going")["ok"])
        self.assertTrue(self.call(srv, "page_value", path=NEW, field="review_days", value=7)["ok"])
        status = next(f for f in self.pending()["rows"][0]["fields"] if f["id"] == "status")
        self.assertEqual(status["value"], "On Going")
        bad = self.call(srv, "page_value", path=NEW, field="review_days", value=-3)
        self.assertFalse(bad["ok"])
        self.assertIn("whole number of days", bad["message"])
        self.assertFalse(self.call(srv, "page_value", path="Academia/Projects/Nope", field="waiting", value=True)["ok"])
        self.assertFalse(self.call(srv, "page_value", path="Academia/Topics/New Topic",
                                   field="status", value="Done")["ok"])

        out = self.call(srv, "create_page", path=NEW)
        self.assertTrue(out["ok"], out)
        (body,) = [b for b in posted(self.api) if b["parent"]["data_source_id"] == TEST_PR]
        self.assertEqual(body["properties"]["Status"], {"status": {"name": "On Going"}})
        self.assertEqual(body["properties"]["Review Frequency (d)"], {"number": 7})
        self.assertTrue((self.t.root / NEW / ".os.json").is_file())

        # the next sync sees the page as linked; its choices are forgotten
        pid = json.loads((self.t.root / NEW / ".os.json").read_text())["notion_page_id"]
        self.n.project("New Thing", id=pid)
        srv.daemon.request("test")
        srv.daemon.step()
        self.assertNotIn(NEW, load_values(self.cfg))
        self.assertFalse(self.call(srv, "create_page", path=NEW)["ok"])

    def test_apply_all_creates_the_waiting_pages(self):
        srv = self.server()
        self.call(srv, "page_value", path=NEW, field="waiting", value=True)
        self.assertTrue(self.call(srv, "apply")["ok"])
        self.assertEqual(len(posted(self.api)), 2)
        proj = next(b for b in posted(self.api) if b["parent"]["data_source_id"] == TEST_PR)
        self.assertEqual(proj["properties"]["Waiting"], {"checkbox": True})

    def test_a_similar_name_can_be_confirmed_as_new(self):
        pid = self.n.project("Test Project")
        pg = next(p for p in self.n.snap.projects if p.id == pid)
        pg.local_path, pg.local_folder = "Academia/Projects/Test Project", "Linked"
        self.t.project("Academia", "Test Project", marker=pid)
        similar = "Academia/Projects/New Test Project"
        self.t.dir(similar)                       # no Library/ yet: Create page makes it
        srv = self.server()
        self.assertNotIn(similar, {r["path"] for r in self.pending()["rows"]})
        view = [m for m in self.sent if m.get("event") == "view"][-1]
        review = next(s for s in view["sections"] if s["id"] == "review")
        row = next(r for r in review["rows"] if r["path"] == similar)
        button = next(b for b in row["buttons"] if b["cmd"] == "confirm_new")
        self.assertTrue(button["confirm"])
        self.assertFalse(self.call(srv, "confirm_new", key="nope")["ok"])

        self.assertTrue(self.call(srv, "confirm_new", **button["args"])["ok"])
        srv.daemon.step()
        rows = {r["path"]: r for r in self.pending()["rows"]}
        self.assertIn(similar, rows)                                   # now a new page, with its form
        self.assertEqual(rows[similar]["fields"][1]["id"], "status")
        self.assertEqual(load_confirmed(self.cfg), [similar])          # kept while it waits
        self.assertTrue(self.call(srv, "create_page", path=similar)["ok"])
        self.assertTrue((self.t.root / similar / "Library").is_dir())   # Create page made its Library/ too
        new_pid = json.loads((self.t.root / similar / ".os.json").read_text())["notion_page_id"]
        self.n.project("New Test Project", id=new_pid)
        srv.daemon.request("test")
        srv.daemon.step()
        self.assertEqual(load_confirmed(self.cfg), [])                 # forgotten once the page exists

    def test_local_path_rows_are_said_with_their_change(self):
        items = [
            {"code": "create_folder", "title": "Create the folder 'A/Topics/T/' with Library/", "status": "would do",
             "note": "", "path": "A/Topics/T"},
            {"code": "set_local", "title": "Notion Topic 'T': Local Path = A/Topics/T", "status": "would do",
             "note": "", "path": "A/Topics/T"},
            {"code": "move_to_archived", "title": "Move 'A/Projects/P' to _Archived/", "status": "done",
             "note": "", "path": "A/Projects/P", "to": "A/Projects/_Archived/P"},
            {"code": "set_local", "title": "Local Path = A/Projects/_Archived/P", "status": "done",
             "note": "", "path": "A/Projects/_Archived/P"},
            {"code": "set_local", "title": "Notion Project 'Q': Local Path = A/Projects/Q", "status": "would do",
             "note": "", "path": "A/Projects/Q"},          # on its own: still a row
        ]
        view = panel_view({"last_run": {"items": items}}, apply=False)
        rows = {s["id"]: s["rows"] for s in view["sections"]}
        self.assertEqual([r["title"][:10] for r in rows["pending"]], ["Create the", "Notion Pro"])
        self.assertIn("Local Path", rows["pending"][0]["detail"])
        self.assertEqual(len(rows["done"]), 1)
        self.assertIn("Local Path", rows["done"][0]["detail"])
        self.assertIn("these 2 changes", view["sections"][0]["buttons"][0]["confirm"])

    def test_pure_view_without_fields_still_offers_create(self):
        st = {"last_run": {"items": [{"code": "create_page", "title": "Create X", "status": "would do",
                                      "path": NEW, "kind": "project", "area": "Academia"}]}}
        row = panel_view(st, apply=False)["sections"][0]["rows"][0]
        self.assertEqual([f["id"] for f in row["fields"]], ["area"])
        self.assertEqual(row["buttons"][0]["cmd"], "create_page")


if __name__ == "__main__":
    unittest.main()
