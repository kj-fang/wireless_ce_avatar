"""What the Sleep Study analysis tells the agent as fact has to be a fact.

  - a battery drain needs a reading at both ends of the standby: a reading the
    report lacks is "not measurable", never an empty battery;
  - the HTML report keeps the two readings under the session's Metadata;
  - a driver log that holds captures of another computer next to the report's
    is not "from the report's computer";
  - an excerpt cut from captures that overlap is not in time order, and the
    counts over it (span, time in D0) must not depend on that;
  - a skill's anchor lines are looked for tier by tier, and a tier with no
    line in the log must not end the search.
"""
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

from services import driver_log_stats
from services import sleepstudy_context as sc
from services import sleepstudy_xml


def _session(**fields) -> dict:
    """One battery standby of an hour, in the shape both readers produce."""
    return {"Duration": 3_600_000_000, "OnAc": False, **fields}


class TestDrainNeedsBothReadings(unittest.TestCase):
    def test_both_readings_give_the_drain(self):
        drain = sc.standby_context(_session(EntryRemainingCapacity=50_000, ExitRemainingCapacity=49_400))["drain"]
        self.assertEqual((drain["status"], drain["mwh"], drain["mw"]), ("ok", 600.0, 600.0))

    def test_a_missing_exit_reading_is_not_an_empty_battery(self):
        for missing in ({}, {"ExitRemainingCapacity": None}, {"ExitRemainingCapacity": ""}):
            with self.subTest(missing=missing):
                drain = sc.standby_context(_session(EntryRemainingCapacity=50_000, **missing))["drain"]
                self.assertEqual(drain["status"], "unknown")
                self.assertNotIn("mw", drain)
                self.assertIn("no capacity at the end", drain["text"])

    def test_a_missing_entry_reading_is_not_measurable_either(self):
        drain = sc.standby_context(_session(ExitRemainingCapacity=49_400))["drain"]
        self.assertEqual(drain["status"], "unknown")

    def test_the_html_report_keeps_the_readings_in_the_metadata(self):
        raw = _session(Metadata={"Values": [{"Key": "Battery.EntryRemainingCapacity", "Value": 32_190},
                                            {"Key": "Battery.ExitRemainingCapacity", "Value": 32_115}]})
        drain = sc.standby_context(raw)["drain"]
        self.assertEqual((drain["status"], drain["mwh"]), ("ok", 75.0))

    def test_a_reading_on_the_session_and_one_in_the_metadata_are_both_used(self):
        raw = _session(EntryRemainingCapacity=40_000,
                       Metadata={"Values": [{"Key": "Battery.ExitRemainingCapacity", "Value": "39500"}]})
        self.assertEqual(sc.standby_context(raw)["drain"]["mwh"], 500.0)

    def test_on_ac_and_a_relative_battery_say_so_without_readings(self):
        self.assertEqual(sc.standby_context(_session(OnAc=True))["drain"]["status"], "on_ac")
        relative = sc.standby_context(_session(EntryRemainingCapacity=80), {"relative": True})["drain"]
        self.assertEqual(relative["status"], "relative")
        self.assertIn("80 → no reading", relative["text"])


class TestXmlKeepsAMissingReadingMissing(unittest.TestCase):
    def _read(self, attrs: str) -> dict:
        return sleepstudy_xml._session(ET.fromstring(
            f'<ScenarioInstance Type="Sleep" Id="7" Duration="36000000000" Ac="0" {attrs}/>'))

    def test_a_reading_the_report_lacks_is_none(self):
        s = self._read('EntryRemainingCapacity="50000"')
        self.assertEqual((s["EntryRemainingCapacity"], s["ExitRemainingCapacity"]), (50_000, None))

    def test_a_reading_of_zero_is_kept_as_zero(self):
        s = self._read('EntryRemainingCapacity="50000" ExitRemainingCapacity="0"')
        self.assertEqual(s["ExitRemainingCapacity"], 0)

    def test_the_session_without_an_exit_reading_has_no_drain(self):
        s = self._read('EntryRemainingCapacity="50000"')
        self.assertEqual(sc.standby_context(s)["drain"]["status"], "unknown")


class TestMachineCheck(unittest.TestCase):
    IDENTITY = {"computer": "LAB-PC01"}

    def test_every_capture_from_the_reports_computer_is_a_match(self):
        check = sc.machine_check(self.IDENTITY, [r"C:\case\lab-pc01_07-12-2026_10-00-00\WifiLog.log",
                                                 r"C:\case\LAB-PC01_08-12-2026_09-00-00\WifiLog.log"])
        self.assertEqual(check["status"], "match")

    def test_a_capture_of_another_computer_among_them_is_not_a_match(self):
        check = sc.machine_check(self.IDENTITY, [r"C:\case\LAB-PC01_07-12-2026_10-00-00\WifiLog.log",
                                                 r"C:\case\OTHER-PC_07-12-2026_10-02-00\WifiLog.log"])
        self.assertEqual((check["status"], check.get("mixed")), ("mismatch", True))
        self.assertIn("more than one computer", check["message"])
        self.assertIn("OTHER-PC", check["message"])
        self.assertEqual(check["log_computers"], ["LAB-PC01", "OTHER-PC"])

    def test_only_another_computer_is_a_plain_mismatch(self):
        check = sc.machine_check(self.IDENTITY, [r"C:\case\OTHER-PC_07-12-2026_10-02-00\WifiLog.log"])
        self.assertEqual((check["status"], check.get("mixed")), ("mismatch", None))

    def test_no_computer_named_is_unknown(self):
        self.assertEqual(sc.machine_check(self.IDENTITY, [r"C:\case\WifiLog.log"])["status"], "unknown")
        self.assertEqual(sc.machine_check({}, [r"C:\case\LAB-PC01_07-12-2026_10-00-00"])["status"], "unknown")


class TestExcerptCountsDoNotDependOnLineOrder(unittest.TestCase):
    """10:00-10:10 from one capture, then 10:02-10:05 from one that overlaps it."""
    FIRST = ["12/07/2026-10:00:00.000 OS issued D0 Exit",
             "12/07/2026-10:06:00.000 OS issued D0 Entry",
             "12/07/2026-10:10:00.000 Wakeup due to: RX_PACKET"]
    SECOND = ["12/07/2026-10:02:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]",
              "12/07/2026-10:05:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]"]

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ss_stats_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _stats(self, lines) -> dict:
        path = os.path.join(self.dir, "excerpt.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return driver_log_stats.compute(path)

    def test_the_span_is_from_the_earliest_line_to_the_latest(self):
        stats = self._stats(self.FIRST + self.SECOND)
        self.assertEqual((stats["from"][11:], stats["to"][11:], stats["span_s"]), ("10:00:00", "10:10:00", 600.0))
        # In D3 from 10:00 to 10:06, in D0 for the last 4 of the 10 minutes.
        self.assertEqual((stats["d0_seconds_in_excerpt"], stats["d0_share_pct"]), (240.0, 40.0))

    def test_without_a_d0_transition_the_time_in_d0_is_unknown(self):
        """Wake messages between a D0 Exit and its Entry that the excerpt
        does not reach: nothing in it says D0."""
        stats = self._stats(["12/07/2026-10:01:00.000 Wakeup due to: RX_PACKET",
                             "12/07/2026-10:03:00.000 Wakeup due to: RX_PACKET",
                             "12/07/2026-10:05:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]"])
        self.assertEqual(stats["span_s"], 240.0)
        self.assertEqual((stats["d0_exits"], stats["d0_entries"]), (0, 0))
        self.assertIsNone(stats["d0_seconds_in_excerpt"])
        self.assertIsNone(stats["d0_share_pct"])
        text = driver_log_stats.to_text(stats)
        self.assertIn("Time in D0 inside the excerpt: unknown", text)
        self.assertNotIn("100", text)
        self.assertNotIn("None", text)

    def test_one_transition_is_enough_to_know_the_state_on_both_sides(self):
        woke = self._stats(["12/07/2026-10:00:00.000 Wakeup due to: RX_PACKET",
                            "12/07/2026-10:06:00.000 OS issued D0 Entry",
                            "12/07/2026-10:10:00.000 Wakeup due to: RX_PACKET"])
        slept = self._stats(["12/07/2026-10:00:00.000 Wakeup due to: RX_PACKET",
                             "12/07/2026-10:06:00.000 OS issued D0 Exit",
                             "12/07/2026-10:10:00.000 Wakeup due to: RX_PACKET"])
        self.assertEqual((woke["d0_seconds_in_excerpt"], woke["d0_share_pct"]), (240.0, 40.0))
        self.assertEqual((slept["d0_seconds_in_excerpt"], slept["d0_share_pct"]), (360.0, 60.0))
        self.assertIn("Time in D0 inside the excerpt: 240.0 s (40.0%).", driver_log_stats.to_text(woke))

    def test_what_two_captures_both_hold_is_counted_once(self):
        """One capture 10:00-10:09, the next 10:06-10:14: the excerpt holds
        10:06-10:09 twice, line for line."""
        shared = ["12/07/2026-10:06:00.000 OS issued D0 Entry",
                  "12/07/2026-10:06:01.000 Wakeup due to: RX_PACKET",
                  "12/07/2026-10:07:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]",
                  "12/07/2026-10:09:00.000 Roaming, ROAM_REASON_LOW_RSSI"]
        first = ["12/07/2026-10:00:00.000 OS issued D0 Exit"] + shared
        second = shared + ["12/07/2026-10:12:00.000 OS issued D0 Exit",
                           "12/07/2026-10:14:00.000 Wakeup due to: RX_PACKET"]
        stats = self._stats(first + second)
        self.assertEqual((stats["d0_exits"], stats["d0_entries"], stats["d3_stays"]), (2, 1, 1))
        self.assertEqual(stats["wake_reasons"], {"RX_PACKET": 2})
        self.assertEqual(stats["os_commands_total"], 1)
        self.assertEqual(stats["roam_reasons"], {"ROAM_REASON_LOW_RSSI": 1})
        self.assertEqual(stats, self._stats(first + second[len(shared):]))      # as if written once
        self.assertEqual(stats, self._stats(second + first))

    def _stats_of_captures(self, *captures) -> tuple:
        """The captures cut into one excerpt by the pipeline itself: the
        counts, and where write_excerpt says each capture starts."""
        from datetime import datetime
        from services import sleepstudy_pipeline as sp
        segments = []
        for number, lines in enumerate(captures):
            path = os.path.join(self.dir, f"capture{number}.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            stamp = lambda line: datetime.strptime(line[:23], "%m/%d/%Y-%H:%M:%S.%f")
            stamped = [line for line in lines if line[:2].isdigit()]
            segments.append(sp.LogSegment(path=path, device="wifi", kind="wifi_etl",
                                          start=stamp(stamped[0]), end=stamp(stamped[-1])))
        out = os.path.join(self.dir, "cut.log")
        ex = sp.write_excerpt(segments, datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 7, 11, 0), out)
        return driver_log_stats.compute(out, ex["capture_starts"]), ex["capture_starts"]

    def test_a_capture_that_starts_with_the_line_the_one_before_it_ends_with(self):
        """The time does not go back at that boundary: only where the capture
        starts in the file tells the shared line from one logged twice."""
        entry = "12/07/2026-10:06:00.000 OS issued D0 Entry"
        first = ["12/07/2026-10:00:00.000 OS issued D0 Exit",
                 "  (a wrapped line of the exit)",
                 entry]
        second = [entry,
                  "12/07/2026-10:08:00.000 Wakeup due to: RX_PACKET",
                  "12/07/2026-10:12:00.000 OS issued D0 Exit"]
        stats, starts = self._stats_of_captures(first, second)
        self.assertEqual(starts, [0, 3])                       # the wrapped line is a line of the file
        self.assertEqual((stats["d0_exits"], stats["d0_entries"], stats["d3_stays"]), (2, 1, 1))
        self.assertEqual(stats["d0_seconds_in_excerpt"], 360.0)
        # The same excerpt read without the boundaries cannot tell.
        cut = os.path.join(self.dir, "cut.log")
        self.assertEqual(driver_log_stats.compute(cut)["d0_entries"], 2)

    def test_with_the_boundaries_one_captures_own_repeats_stay(self):
        scan = "12/07/2026-10:07:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]"
        wake = "12/07/2026-10:08:00.000 Wakeup due to: RX_PACKET"
        # One capture: the command twice in the same millisecond, the capture ending on it twice more.
        stats, starts = self._stats_of_captures([scan, scan, wake], [wake, scan, scan])
        self.assertEqual(starts, [0, 3])
        self.assertEqual((stats["os_commands_total"], stats["wake_reasons"]), (2, {"RX_PACKET": 1}))
        alone, _ = self._stats_of_captures([scan, scan, wake, wake])
        self.assertEqual((alone["os_commands_total"], alone["wake_reasons"]), (2, {"RX_PACKET": 2}))

    def test_nothing_is_measured_across_a_gap_between_two_captures(self):
        """One capture 10:00-10:01 that ends with a D0 Exit, the next one
        10:09-10:10 that starts with a D0 Entry: what the device did in the
        eight minutes between them, no capture saw."""
        from datetime import datetime
        from services import sleepstudy_pipeline as sp
        first = ["12/07/2026-10:00:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]",
                 "12/07/2026-10:00:30.000 # ---------- SUSPEND FLOW STARTED ----------",
                 "12/07/2026-10:01:00.000 OS issued D0 Exit"]
        second = ["12/07/2026-10:09:00.000 OS issued D0 Entry",
                  "12/07/2026-10:09:30.000 # ---------- SUSPEND FLOW FINISHED ----------",
                  "12/07/2026-10:10:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]"]
        segments = []
        for number, lines in enumerate((first, second)):
            path = os.path.join(self.dir, f"gap{number}.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            stamp = lambda line: datetime.strptime(line[:23], "%m/%d/%Y-%H:%M:%S.%f")
            segments.append(sp.LogSegment(path=path, device="wifi", kind="wifi_etl",
                                          start=stamp(lines[0]), end=stamp(lines[-1])))
        lo, hi = datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 7, 11, 0)
        out = os.path.join(self.dir, "gap_cut.log")
        ex = sp.write_excerpt(segments, lo, hi, out)
        gaps = sp.capture_gaps(segments, lo, hi)
        self.assertEqual(gaps, [(datetime(2026, 12, 7, 10, 1), datetime(2026, 12, 7, 10, 9))])

        stats = driver_log_stats.compute(out, ex["capture_starts"], gaps)
        self.assertEqual((stats["d0_exits"], stats["d0_entries"]), (1, 1))
        self.assertEqual((stats["d3_stays"], stats["d3_total_s"]), (0, 0.0))    # not one of 540 s
        # In D0 for the minute before the Exit and the minute after the Entry;
        # the eight minutes between are not known.
        self.assertEqual((stats["span_s"], stats["d0_known_s"], stats["d0_seconds_in_excerpt"]),
                         (600.0, 120.0, 120.0))
        self.assertEqual(stats["suspend_flow_s"], {})                            # not a 540 s flow
        self.assertIsNone(stats["top_os_commands"][0]["median_interval_s"])     # not 600 s between commands
        self.assertEqual(stats["capture_gaps"], [{"from": "12/07/2026 10:01:00", "to": "12/07/2026 10:09:00"}])
        text = driver_log_stats.to_text(stats)
        self.assertIn("120.0 s of the 120.0 s over which the log shows the power state", text)
        self.assertIn("for the other 480.0 s it is not known", text)
        self.assertIn("No capture covers 12/07/2026 10:01:00 to 10:09:00", text)

        # Read as one unbroken log, the same lines measure across the gap.
        unbroken = driver_log_stats.compute(out, ex["capture_starts"])
        self.assertEqual((unbroken["d3_stays"], unbroken["d3_total_s"], unbroken["d0_share_pct"]),
                         (1, 480.0, 20.0))
        self.assertEqual(unbroken["capture_gaps"], [])
        self.assertIn("Time in D0 inside the excerpt: 120.0 s (20.0%).", driver_log_stats.to_text(unbroken))

    def test_a_stretch_without_a_transition_leaves_its_time_unknown(self):
        from datetime import datetime
        path = os.path.join(self.dir, "two_stretches.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(["12/07/2026-10:00:00.000 OS issued D0 Entry",
                                "12/07/2026-10:02:00.000 OS issued D0 Exit",
                                "12/07/2026-10:03:00.000 Wakeup due to: RX_PACKET",
                                "12/07/2026-10:20:00.000 Wakeup due to: RX_PACKET",
                                "12/07/2026-10:25:00.000 Wakeup due to: RX_PACKET"]) + "\n")
        gap = [(datetime(2026, 12, 7, 10, 3), datetime(2026, 12, 7, 10, 20))]
        stats = driver_log_stats.compute(path, None, gap)
        # 10:00-10:03 shows the state (2 of its 3 minutes in D0); 10:20-10:25 does not.
        self.assertEqual((stats["d0_seconds_in_excerpt"], stats["d0_known_s"], stats["d0_share_pct"]),
                         (120.0, 180.0, 66.7))
        self.assertEqual(stats["wake_reasons"], {"RX_PACKET": 3})                # the counts are over every line

    def test_counts_stored_before_the_known_time_still_read(self):
        stats = self._stats(self.FIRST + self.SECOND)
        older = {k: v for k, v in stats.items() if k not in ("d0_known_s", "capture_gaps")}
        self.assertEqual(driver_log_stats.to_text(older), driver_log_stats.to_text(stats))

    def test_a_line_one_capture_holds_twice_is_two_events(self):
        twice = ["12/07/2026-10:07:00.000 Got Command (M1 Message) OID_SCAN[12][0x0001]"] * 2
        after = ["12/07/2026-10:08:00.000 Wakeup due to: RX_PACKET"]
        self.assertEqual(self._stats(twice + after)["os_commands_total"], 2)
        # ... and two captures that both hold it twice still make two.
        self.assertEqual(self._stats(twice + after + twice + after)["os_commands_total"], 2)
        self.assertEqual(self._stats(twice + after + twice + after)["wake_reasons"], {"RX_PACKET": 1})

    def test_a_window_with_only_roams_scans_or_a_flow_still_has_its_counts(self):
        roams = self._stats(["12/07/2026-10:00:00.000 Roaming, ROAM_REASON_LOW_RSSI",
                             "12/07/2026-10:05:00.000 Roaming, ROAM_REASON_BEACON_LOSS"])
        scans = self._stats(["12/07/2026-10:00:00.000 TASK_SCAN started, ScanTrigger: 3",
                             "12/07/2026-10:05:00.000 TASK_SCAN started, ScanTrigger: 3"])
        flow = self._stats(["12/07/2026-10:00:00.000 # ---------- SUSPEND FLOW STARTED ----------",
                            "12/07/2026-10:00:02.500 # ---------- SUSPEND FLOW FINISHED ----------"])
        self.assertEqual(roams["roam_reasons"], {"ROAM_REASON_LOW_RSSI": 1, "ROAM_REASON_BEACON_LOSS": 1})
        self.assertEqual(scans["scan_triggers"], {"3": 2})
        self.assertEqual(flow["suspend_flow_s"], {"min": 2.5, "median": 2.5, "max": 2.5})
        for stats in (roams, scans, flow):
            self.assertIsNone(stats["d0_seconds_in_excerpt"])
            self.assertTrue(driver_log_stats.to_text(stats))

    def test_a_log_with_none_of_the_messages_has_no_counts(self):
        self.assertEqual(self._stats(["12/07/2026-10:00:00.000 HCI Command: Inquiry",
                                      "12/07/2026-10:05:00.000 HCI Event: Command Complete"]), {})

    def test_the_counts_are_the_same_whatever_order_the_captures_were_written_in(self):
        self.assertEqual(self._stats(self.FIRST + self.SECOND), self._stats(self.SECOND + self.FIRST))

    def test_a_commands_interval_is_between_its_calls_in_time(self):
        stats = self._stats(self.SECOND[::-1] + self.FIRST)
        (scan,) = stats["top_os_commands"]
        self.assertEqual((scan["first"], scan["last"], scan["median_interval_s"]), ("10:02:00", "10:05:00", 180.0))


class TestAnchorTiers(unittest.TestCase):
    def _sample(self, lines, tiers):
        from services.chatbot.engine.log_scope import LogScopeMixin

        class Scope(LogScopeMixin):
            MAX_SKILL_FOCUS_CHARS = 2_000
            MAX_SKILL_FOCUS_LINES = 40
            SKILL_FOCUS_ANCHORS = tiers
        return Scope()._spread_focus_lines(lines)

    def test_a_tier_with_no_line_in_the_log_does_not_end_the_search(self):
        lines = [f"12/07/2026-10:{i // 60:02d}:{i % 60:02d}.000 routine line {i:04d} " + "x" * 40
                 for i in range(400)]
        lines[203] = "12/07/2026-10:03:23.000 # ---- SUSPEND FLOW STARTED"
        kept = self._sample(lines, [r"OS issued D0", r"SUSPEND FLOW"])
        self.assertIn(lines[203], kept)
        self.assertIn(lines[204], kept)        # an anchor comes with the line after it

    def test_the_first_tier_still_goes_first(self):
        lines = [f"12/07/2026-10:00:00.{i:03d} routine line {i:04d} " + "x" * 40 for i in range(400)]
        lines[100] = "12/07/2026-10:00:00.100 OS issued D0 Exit"
        lines[300] = "12/07/2026-10:00:00.300 # ---- SUSPEND FLOW STARTED"
        kept = self._sample(lines, [r"OS issued D0", r"SUSPEND FLOW"])
        self.assertIn(lines[100], kept)
        self.assertIn(lines[300], kept)


if __name__ == "__main__":
    unittest.main()
