"""An issue time written as a date with a 12-hour clock.

Case 01039696: the AI reader of the IPS thread reported the latest repro as
"12/2/2026 4:53:17 PM", the way a Windows tool shows it. The parser knew
"4:53:17 PM" alone and "12/2/2026 16:53:17", but not the two together, so
Handsfree dropped that time, compared only an older repro's time against the
12/2 log and drafted a request for a log the customer had already attached.
"""
import unittest
from datetime import datetime

from services.handsfree.runner import HandsfreeRunner
from utils.issue_time_utils import parse_issue_time_string


class TestDateWithTwelveHourClock(unittest.TestCase):

    def test_date_with_am_pm_is_a_full_datetime(self):
        for text, want in (
            ("12/2/2026 4:53:17 PM", datetime(2026, 12, 2, 16, 53, 17)),   # case 01039696
            ("12/02/2026 04:53:17 PM", datetime(2026, 12, 2, 16, 53, 17)),
            ("12/3/2026 2:27:36 pm", datetime(2026, 12, 3, 14, 27, 36)),
            ("12/2/2026 4:53 PM", datetime(2026, 12, 2, 16, 53)),
            ("12/2/2026 4:53:17PM", datetime(2026, 12, 2, 16, 53, 17)),
            ("12/2/2026, 4:53:17 PM", datetime(2026, 12, 2, 16, 53, 17)),
            ("2026-12-02 4:53:17 PM", datetime(2026, 12, 2, 16, 53, 17)),
            ("2026/12/02 4:53 PM", datetime(2026, 12, 2, 16, 53)),
            ("12/2/2026 9:05:00 AM", datetime(2026, 12, 2, 9, 5)),
            ("12/2/2026 12:10:00 AM", datetime(2026, 12, 2, 0, 10)),       # just after midnight
            ("12/2/2026 12:10:00 PM", datetime(2026, 12, 2, 12, 10)),      # just after noon
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_issue_time_string(text), (want, False))

    def test_24_hour_spellings_keep_their_meaning(self):
        for text, want, time_only in (
            ("12/02/2026 16:53:17", datetime(2026, 12, 2, 16, 53, 17), False),
            ("12/2/2026 4:53:17", datetime(2026, 12, 2, 4, 53, 17), False),
            ("12/02/2026-16:53:17", datetime(2026, 12, 2, 16, 53, 17), False),
            ("2026-12-02 16:53:17", datetime(2026, 12, 2, 16, 53, 17), False),
            ("14:42:02", datetime(1, 1, 1, 14, 42, 2), True),
            ("4:53:17 PM", datetime(1, 1, 1, 16, 53, 17), True),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_issue_time_string(text), (want, time_only))

    def test_an_impossible_12_hour_time_is_not_guessed(self):
        for text in ("12/2/2026 16:53:17 PM", "12/2/2026 0:10:00 AM",
                     "13/2/2026 4:53:17 PM", "12/2/2026 PM"):
            with self.subTest(text=text):
                self.assertEqual(parse_issue_time_string(text), (None, False))


class TestCapturePickUsesTheTime(unittest.TestCase):
    """The capture is picked from the reported time, not 'the newest one'."""

    def test_date_with_am_pm_reaches_the_capture_pick(self):
        folders = [
            r"C:\logs\PC_02-12-2026_15-10-00_1_9_6050_0x0_0x0_0x0\WifiDriverIHVSession.etl",
            r"C:\logs\PC_02-12-2026_17-52-27_523_9_6050_0x0_0x0_0x0\WifiDriverIHVSession.etl",
            r"C:\logs\PC_02-12-2026_19-30-00_994_9_6050_0x0_0x0_0x0\WifiDriverIHVSession.etl",
        ]
        runner = object.__new__(HandsfreeRunner)
        path, rule, used = runner._pick_etl(folders, [], "12/2/2026 4:53:17 PM")
        self.assertEqual(used, "12/02/2026-16:53:17")
        self.assertEqual(rule, "closest_at_or_after_issue")
        self.assertEqual(path, folders[1])


if __name__ == "__main__":
    unittest.main()
