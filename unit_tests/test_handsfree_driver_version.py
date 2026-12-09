"""The customer's driver version, read from text a person typed.

Case 01029305: the IPS form's "Found In Build" said "OS build : 26200.6899".
Handsfree took the Windows build for Wi-Fi driver 26200.6899.0.0, found it
newer than the latest release and ticked "validated on the latest driver".
"""
import unittest

from services.handsfree import runner
from services.handsfree.driver_release import compare_branch, parse_driver_version


class TestParseDriverVersion(unittest.TestCase):

    def test_plain_driver_versions_are_kept(self):
        for text, want in (
            ("24.30.1.1", (24, 30, 1, 1)),
            ("24.30.1.1 (WW11)", (24, 30, 1, 1)),
            ("  23.40  ", (23, 40, 0, 0)),
            ("Wi-Fi driver 22.250.1.2", (22, 250, 1, 2)),
            ("MHWFW000813_24.90.0.3", (24, 90, 0, 3)),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_driver_version(text), want)

    def test_windows_build_is_not_a_driver_version(self):
        for text in (
            "OS build : 26200.6899",          # case 01029305
            "26200.6899",
            "Windows 11 24H2 26100.4351",
            "10.0.26100.4351",
            "OS Build 22631.4460",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_driver_version(text))

    def test_version_labelled_as_something_else_is_skipped(self):
        for text in ("BIOS 1.20", "BIOS version: 1.15.0", "OS build: 22.3", "EC ver 1.7"):
            with self.subTest(text=text):
                self.assertIsNone(parse_driver_version(text))

    def test_driver_version_after_an_os_build_is_found(self):
        for text, want in (
            ("OS build 26100.4351, driver 24.30.1.1", (24, 30, 1, 1)),
            ("BIOS 1.20 / WLAN 23.150.0.4", (23, 150, 0, 4)),
            ("Windows 11 24.30.1.1", (24, 30, 1, 1)),      # the 11 belongs to Windows
            ("Win11 24H2, 23.60.1.2", (23, 60, 1, 2)),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_driver_version(text), want)

    def test_no_version_and_min_parts(self):
        self.assertIsNone(parse_driver_version("N/A"))
        self.assertIsNone(parse_driver_version(""))
        self.assertIsNone(parse_driver_version(None))
        self.assertIsNone(parse_driver_version("Beta 24.95", min_parts=4))
        self.assertEqual(parse_driver_version("Beta 24.95"), (24, 95, 0, 0))


class TestFoundInBuild(unittest.TestCase):

    def test_os_build_in_the_form_gives_no_driver_version(self):
        env = {"Computer Model": "MS-2641", "Found In Build": "OS build : 26200.6899"}
        self.assertEqual(runner._env_found_in_build(env), "")

    def test_driver_version_in_the_form_is_still_read(self):
        self.assertEqual(runner._env_found_in_build({"Found In Build": "24.30.1.1 (WW11)"}),
                         "24.30.1.1")
        self.assertEqual(runner._env_found_in_build({"Found in build": "  23.40  "}),
                         "23.40.0.0")
        self.assertEqual(runner._env_found_in_build({"Found In Build": "N/A"}), "")

    def test_os_build_no_longer_passes_the_latest_driver_check(self):
        """The whole decision: the form's OS build is not a candidate, so the
        driver is "unknown" (the draft asks for it) instead of "ok"."""
        env_v = runner._env_found_in_build({"Found In Build": "OS build : 26200.6899"})
        dec = runner._explain_driver_version("", env_v, "", "24.90.2.1", "pbirs report")
        self.assertEqual((dec["winner"], dec["result"]), ("", "unknown"))
        # what the old parsing produced
        self.assertEqual(compare_branch("26200.6899.0.0", "24.90.2.1"), "ok")


if __name__ == "__main__":
    unittest.main()
