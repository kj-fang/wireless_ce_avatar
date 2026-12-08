"""Whether Sleep Study flagged a session is a fact of the report, not of how
the session was asked for.

A caller can ask for a window (an issue time it saw), or for a session by
its id. When that lands in a session the report flags as a bad wireless
session, the report's suspected cause is still there to confirm or refute:
the agent must not be told "Sleep Study did not flag this session", and the
run's summary must not file it under "not flagged".
"""
import unittest
from datetime import datetime, timedelta, timezone

from services import sleepstudy_analyzer as ssa
from services import sleepstudy_legacy
from services import sleepstudy_pipeline as sp
from unit_tests import test_sleepstudy_inputs as inputs      # its report fixture

UTC = timezone.utc
NOT_FLAGGED_LINE = "Sleep Study did not flag this session"


class TestReportFlagIsNotTheSelection(unittest.TestCase):
    """The fixture report: session 44 (23:55-00:05, Wi-Fi top offender, SW
    DRIPS 38%) is its one bad wireless session; session 45 (00:05-00:24) is fine."""

    def setUp(self):
        self.payload = sleepstudy_legacy.parse_legacy_report(
            inputs.TestLegacyStaticReport("_page")._page())
        self.payload.setdefault("ReportInformation", {})["UtcOffset"] = 0
        collected = ssa.collect_sessions_from_payload(
            self.payload, source="report.html", devices=sp.ANALYZABLE_DEVICES,
            drip_threshold=sp.DRIP_THRESHOLD, drip_metric=sp.DRIP_METRIC)
        self.flagged = {(str(s["session_id"]), s["device"]) for s in collected["sessions"]}
        self.assertEqual(self.flagged, {("44", ssa.DEVICE_WIFI)})

    def _window(self, start: datetime, minutes: int) -> sp.TimePoint:
        return sp.caller_point(self.payload, {"window_start": start,
                                              "window_end": start + timedelta(minutes=minutes)}, 9, self.flagged)

    def test_a_window_inside_a_flagged_session_is_still_flagged(self):
        p = self._window(datetime(2020, 2, 16, 23, 57, tzinfo=UTC), 3)
        self.assertEqual((str(p.session_id), p.selection, p.report_flagged), ("44", "window", True))
        self.assertTrue(p.blockers)
        self.assertNotIn(NOT_FLAGGED_LINE, sp._issue_description(p, sp.DRIP_THRESHOLD))

    def test_a_window_inside_a_session_the_report_did_not_flag(self):
        p = self._window(datetime(2020, 2, 17, 0, 10, tzinfo=UTC), 5)
        self.assertEqual((str(p.session_id), p.selection, p.report_flagged), ("45", "window", False))
        self.assertIn(NOT_FLAGGED_LINE, sp._issue_description(p, sp.DRIP_THRESHOLD))

    def test_a_window_no_session_covers(self):
        p = self._window(datetime(2020, 2, 20, 12, 0, tzinfo=UTC), 5)
        self.assertEqual((p.selection, p.report_flagged), ("window", False))
        text = sp._issue_description(p, sp.DRIP_THRESHOLD)
        self.assertIn("No Sleep Study session in the report covers this window", text)
        self.assertIn(NOT_FLAGGED_LINE, text)

    def test_a_session_asked_for_by_id(self):
        bad = sp.caller_point(self.payload, {"session_id": "44"}, 9, self.flagged)
        fine = sp.caller_point(self.payload, {"session_id": "45"}, 10, self.flagged)
        self.assertEqual((bad.selection, bad.report_flagged), ("forced", True))
        self.assertEqual((fine.selection, fine.report_flagged), ("forced", False))
        bad_text, fine_text = (sp._issue_description(p, sp.DRIP_THRESHOLD) for p in (bad, fine))
        self.assertNotIn("does not meet the bad-session criteria", bad_text)
        self.assertNotIn(NOT_FLAGGED_LINE, bad_text)
        self.assertIn("does not meet the bad-session criteria", fine_text)
        self.assertIn(NOT_FLAGGED_LINE, fine_text)

    def test_a_flag_is_for_the_device_asked_about(self):
        p = sp.caller_point(self.payload, {"session_id": "44", "device": ssa.DEVICE_BT}, 9, self.flagged)
        self.assertFalse(p.report_flagged)

    def test_the_points_dict_carries_it_and_an_older_dict_is_read_as_before(self):
        p = self._window(datetime(2020, 2, 16, 23, 57, tzinfo=UTC), 3).to_dict()
        self.assertTrue(sp.report_flagged(p))
        self.assertTrue(sp.report_flagged({"selection": "report"}))
        self.assertTrue(sp.report_flagged({}))
        self.assertFalse(sp.report_flagged({"selection": "window"}))
        self.assertFalse(sp.report_flagged({"selection": "forced"}))


class TestTheSummaryKeepsAFlaggedSessionsVerdict(unittest.TestCase):
    FINDING = ("Root cause: the AP's beacon loss woke the device.\n"
               "Sleep Study: confirmed - the Wi-Fi wakes match the report's suspected cause.")

    def _summary(self, **point) -> str:
        base = {"index": 1, "session_id": 44, "device": ssa.DEVICE_WIFI, "sw_drip_pct": 38.0,
                "hw_drip_pct": 0.0, "html_verdict": "Wi-Fi device wakes (49% of the session)",
                "selection": "window", "start": "02/16/2020 23:55:00", "end": "02/17/2020 00:05:00",
                "duration": "0:10:00", "blockers": [], "status": "analysed"}
        return sp.summarize_run("report.html", [{**base, **point}], {1: self.FINDING})

    def test_a_flagged_window_is_not_filed_under_not_flagged(self):
        text = self._summary(report_flagged=True).lower()
        self.assertNotIn("not flagged", text)

    def test_a_window_the_report_did_not_flag_still_is(self):
        text = self._summary(report_flagged=False).lower()
        self.assertIn("not flagged", text)


if __name__ == "__main__":
    unittest.main()
