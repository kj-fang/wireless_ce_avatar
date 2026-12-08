import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import setup_handsfree_test_env as env_setup  # noqa: E402

REAL = r"\\server\feedback_sibling\handsfree"


class TestSetup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "test_env"

    def test_creates_local_folders_and_a_safe_default_config(self):
        result = env_setup.setup(self.base, real=REAL)
        for name in ("handsfree", "gather", "investigation"):
            self.assertTrue((self.base / name).is_dir())
        config = json.loads((self.base / "handsfree" / "config.json").read_text(encoding="utf-8"))
        for key, value in env_setup.SAFE_OVERRIDES.items():
            self.assertEqual(config[key], value, key)
        self.assertTrue(result["config_written"])

    def test_copy_keeps_team_settings_but_closes_every_way_to_disturb_the_real_server(self):
        source = self.base.parent / "source.json"
        source.write_text(json.dumps({
            "owner_name": "Lydia", "retention_days": 14, "dry_run": False, "trial_mode": False,
            "auto_post": True, "auto_post_first_response": True, "email_watch_enabled": True,
            "auto_check_enabled": True, "auto_check_host": "REAL-SERVER", "auto_next_run_at": "2026-12-05T23:00:00",
            "auto_last_scan_at": "2026-12-04T10:00:00Z", "auto_last_result": "9 case(s) run",
            "auto_source": "owner", "auto_check_max_cases": 50, "max_cases_per_run": 20,
        }), encoding="utf-8")
        before = source.read_text(encoding="utf-8")
        env_setup.setup(self.base, source, real=REAL)
        config = json.loads((self.base / "handsfree" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual((config["owner_name"], config["retention_days"]), ("Lydia", 14))     # kept
        self.assertTrue(config["dry_run"] and config["trial_mode"])
        self.assertFalse(config["auto_post"] or config["auto_post_first_response"])
        self.assertFalse(config["email_watch_enabled"] or config["auto_check_enabled"])
        self.assertEqual((config["auto_check_host"], config["auto_next_run_at"]), ("", ""))
        self.assertNotIn("auto_last_scan_at", config)
        self.assertNotIn("auto_last_result", config)
        self.assertEqual((config["auto_source"], config["auto_list_views"]),
                         ("list_view", [env_setup.TEST_LIST_VIEW]))
        self.assertEqual((config["max_cases_per_run"], config["auto_check_max_cases"]), (3, 3))
        self.assertEqual(source.read_text(encoding="utf-8"), before)                        # source untouched

    def test_an_existing_test_config_is_kept_unless_forced(self):
        env_setup.setup(self.base, real=REAL)
        path = self.base / "handsfree" / "config.json"
        path.write_text(json.dumps({"owner_name": "edited"}), encoding="utf-8")
        self.assertFalse(env_setup.setup(self.base, real=REAL)["config_written"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["owner_name"], "edited")
        self.assertTrue(env_setup.setup(self.base, force=True, real=REAL)["config_written"])
        self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["dry_run"])

    def test_network_paths_and_the_real_folder_are_refused(self):
        for bad in (Path(r"\\server\share\test"), Path(REAL)):
            with self.assertRaises(SystemExit):
                env_setup.setup(bad, real=REAL)
        real_local = Path(self.temp.name) / "real"
        with self.assertRaises(SystemExit):
            env_setup.setup(real_local, real=str(real_local))
        with self.assertRaises(SystemExit):                      # the real folder inside the test base
            env_setup.setup(self.base, real=str(self.base / "handsfree"))

    def test_printed_environment_points_every_writable_share_at_the_test_folders(self):
        result = env_setup.setup(self.base, real=REAL)
        text = "\n".join(env_setup.environment_lines(result["folders"]))
        for name in ("INTELAVATAR_HANDSFREE_DIR", "INTELAVATAR_GATHER_DIR", "INTELAVATAR_GATHER_DIR_BKUP",
                     "AVATAR_INVESTIGATION_DIR"):
            self.assertIn(name, text)
        self.assertNotIn("server", text.replace("INTELAVATAR_HANDSFREE_ROLE    = \"server\"", ""))


if __name__ == "__main__":
    unittest.main()
