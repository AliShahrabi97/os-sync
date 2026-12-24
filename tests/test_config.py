import os
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401
from ossync.config import Config, load_config, parse_simple_toml, setup_problems
from helpers import sample_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


class TestConfig(unittest.TestCase):
    def test_example_parses_without_tomllib(self):
        data = parse_simple_toml(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(data["areas"]["Work"], "Work")
        self.assertEqual(data["ignore_top_level"], [])
        self.assertEqual(data["notion"]["projects"], "")
        self.assertFalse(data["create_folders_for_archived"])
        try:
            import tomllib
        except ModuleNotFoundError:
            return
        self.assertEqual(data, tomllib.loads(EXAMPLE.read_text(encoding="utf-8")))

    def test_multiline_array_with_comments(self):
        text = ('[notion]\nallow_writes_to = [\n  "a-1",  # first\n  "b#2", # second\n]\nkeychain_service = "k"\n')
        data = parse_simple_toml(text)
        self.assertEqual(data, {"notion": {"allow_writes_to": ["a-1", "b#2"], "keychain_service": "k"}})
        try:
            import tomllib
        except ModuleNotFoundError:
            return
        self.assertEqual(data, tomllib.loads(text))

    def test_load_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.toml")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write('root = "%s"\nsimilarity_threshold = 0.9\njournal_path = "logs/j.log"\n[areas]\n"Bussiness" = "Business"\n'
                         '[notion]\nkeychain_service = "x"\n' % d)
            cfg = load_config(p)
        self.assertEqual(cfg.root, Path(d))
        self.assertEqual(cfg.area_map, {"Bussiness": "Business"})
        self.assertEqual(cfg.notion.keychain_service, "x")
        self.assertEqual(cfg.similarity_threshold, 0.9)
        self.assertEqual(cfg.journal_path, Path(d).resolve() / "logs" / "j.log")

    def test_unknown_key_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.toml")
            with open(p, "w") as fh:
                fh.write("roots = 1\n")
            with self.assertRaises(SystemExit):
                load_config(p)



class TestSetUp(unittest.TestCase):
    """7.4: the built-in defaults are neutral, so a released app starts "not set up"."""

    def test_defaults_name_nothing_personal(self):
        cfg = Config()
        self.assertEqual(cfg.area_map, {})
        self.assertEqual(cfg.ignore_top_level, [])
        n = cfg.notion
        self.assertEqual((n.areas_topics, n.projects, n.library, n.notes), ("", "", "", ""))
        self.assertEqual((n.allow_writes_to, n.allow_structure_writes_to, n.allow_library_writes_to), ([], [], []))

    def test_problems(self):
        out = setup_problems(Config())
        self.assertEqual(len(out), 3)
        self.assertIn("No settings file yet", out[0])
        self.assertIn("areas_topics and projects", out[2])
        self.assertEqual(setup_problems(sample_config()), [])
        cfg = sample_config()
        cfg.notion.library = cfg.notion.notes = ""     # optional
        self.assertEqual(setup_problems(cfg), [])
        cfg.notion.projects = " "
        self.assertEqual(len(setup_problems(cfg)), 1)

    def test_example_file_is_not_set_up(self):
        cfg = load_config(str(EXAMPLE))
        out = setup_problems(cfg)
        self.assertEqual(len(out), 1)                 # Areas are there; the databases are not
        self.assertIn(str(EXAMPLE), out[0])

    def test_no_file_found(self):
        with tempfile.TemporaryDirectory() as d:
            old, home = os.getcwd(), os.environ.get("HOME")
            os.chdir(d)
            os.environ["HOME"] = d
            os.environ.pop("OSSYNC_CONFIG", None)
            try:
                cfg = load_config()
            finally:
                os.chdir(old)
                if home is not None:
                    os.environ["HOME"] = home
        self.assertIsNone(cfg.source_path)
        self.assertIn("~/.config/ossync/config.toml", setup_problems(cfg)[0])


if __name__ == "__main__":
    unittest.main()
