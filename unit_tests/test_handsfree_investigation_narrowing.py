import os
import tempfile
import unittest
from datetime import datetime

from services.handsfree.investigation_narrowing import (
    ANALYSIS_INPUT_TOKEN_CAP, MAX_EXCERPT_TOKENS, CONTEXT_ENV, PROMPT_CACHE_ENV, prompt_cache_enabled, NARROWING_ENV, case_context_enabled,
    count_window_lines, decide_log_scope, filter_window, find_trigger_time, flags_text, narrowing_enabled,
    write_scoped_log,
)

# Case 01038996: association at 17:03:05.873, first firmware assert at 17:03:24.783 (the real timestamps).
ASSERT = datetime(2026, 11, 25, 17, 3, 24, 783000)


def stamp(second_offset: float, text: str = "[1] [X] [SPECIAL] message") -> str:
    base = datetime(2026, 11, 25, 17, 0, 0)
    moment = base.timestamp() + second_offset
    value = datetime.fromtimestamp(moment)
    return f"{value:%m/%d/%Y-%H:%M:%S}.{int((moment % 1) * 1000):03d} {text}"


class TempLog:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8")
        handle.write("\n".join(self.lines) + "\n")
        handle.close()
        self.path = handle.name
        return self.path

    def __exit__(self, *exc):
        os.unlink(self.path)


def log_lines(seconds, per_second=1, hit_every=25):
    """One timestamped line per `1/per_second` second for `seconds` seconds, with a continuation line
    (no timestamp) after every tenth line. Every `hit_every`-th line carries the keyword NIC_EVENT_SW_ERROR."""
    lines = []
    for index in range(int(seconds * per_second)):
        lines.append(stamp(index / per_second, "[1] [X] [SPECIAL] NIC_EVENT_SW_ERROR" if index % hit_every == 0
                           else "[1] [X] [SPECIAL] message"))
        if index % 10 == 0:
            lines.append("   continuation without a timestamp")
    return lines


def aligner(inside=True, log=ASSERT):
    return lambda raw, path: {"log": log, "inside": inside, "customer": log, "anchor": "test"}


class TestPromptCacheSwitch(unittest.TestCase):
    def test_it_is_on_by_default_and_an_explicit_off_turns_it_off(self):
        self.assertTrue(prompt_cache_enabled({}))
        self.assertFalse(prompt_cache_enabled({PROMPT_CACHE_ENV: "off"}))

    def test_the_status_line_names_it_only_when_it_is_asked_about(self):
        self.assertNotIn("prompt cache", flags_text(True, True))
        self.assertIn("prompt cache: ON", flags_text(True, True, True))
        self.assertIn("prompt cache: OFF", flags_text(True, True, False))


class TestSwitches(unittest.TestCase):
    def test_both_switches_are_on_by_default(self):
        self.assertTrue(narrowing_enabled({}))
        self.assertTrue(case_context_enabled({}))
        self.assertTrue(narrowing_enabled(None))

    def test_only_an_explicit_off_value_turns_a_switch_off(self):
        for value in ("0", "false", "No", "OFF", " off "):
            self.assertFalse(narrowing_enabled({NARROWING_ENV: value}), value)
            self.assertFalse(case_context_enabled({CONTEXT_ENV: value}), value)
        for value in ("1", "true", "yes", "", "anything"):
            self.assertTrue(narrowing_enabled({NARROWING_ENV: value}), value)

    def test_the_status_line_says_which_switch_is_on_and_the_limits(self):
        on = flags_text(True, False)
        self.assertIn("Log narrowing: ON", on)
        self.assertIn(f"limit {MAX_EXCERPT_TOKENS:,} tokens", on)
        self.assertIn(f"{ANALYSIS_INPUT_TOKEN_CAP:,}", on)
        self.assertIn("case context: OFF", on)
        self.assertEqual(flags_text(False, True), "Log narrowing: OFF; case context: ON")


class TestFindTriggerTime(unittest.TestCase):
    def test_the_comment_of_case_01038996_states_no_time(self):
        self.assertIsNone(find_trigger_time("Please help to check why the Wi-Fi didn't work. The log is uploaded in below"))

    def test_clock_time_alone_is_accepted(self):
        self.assertEqual(find_trigger_time("It failed at 17:03 after resume"), "17:03")

    def test_a_date_and_time_is_kept_together_as_written(self):
        self.assertEqual(find_trigger_time("Failure at 11/25/2026-17:03:24 on the laptop"), "11/25/2026-17:03:24")
        self.assertEqual(find_trigger_time("Happened 2026-12-08 09:38 today"), "2026-12-08 09:38")

    def test_wrt_style_stamps_are_accepted(self):
        self.assertEqual(find_trigger_time("capture 2026-1-14-13-54-47 shows it"), "2026-1-14-13-54-47")
        self.assertEqual(find_trigger_time("folder 14-01-2026_13-54-37"), "14-01-2026_13-54-37")

    def test_time_before_date_form(self):
        self.assertEqual(find_trigger_time("at 16:31/12/13/2025 it dropped"), "16:31/12/13/2025")

    def test_a_bare_date_or_a_vague_word_is_not_a_time(self):
        for text in ("It broke on 11/25/2026", "yesterday morning it stopped", "on June 2nd", "since 2026-09-04"):
            self.assertIsNone(find_trigger_time(text), text)

    def test_a_time_inside_a_file_name_is_not_the_customers_time(self):
        # Case 01038996: the upload notice names "...25-11-2026_19-38-25_563_12_4222.zip" before the customer's words.
        notice = ("New Case Attachment uploaded:  Download link     LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip"
                  "     The Wi-Fi didn't work around 11/25/2026 17:02:54:147")
        self.assertEqual(find_trigger_time(notice), "11/25/2026 17:02:54")
        self.assertIsNone(find_trigger_time("New Case Attachment uploaded: Download link "
                                            "LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip"))
        self.assertIsNone(find_trigger_time("see capture 2026-1-14-13-54-47.etl and WiFiLog_16-57-03.LOG"))
        self.assertEqual(find_trigger_time("Failure at 17:03:24.147 in WiFiLog_miracast.LOG"), "17:03:24.147")
        self.assertEqual(find_trigger_time("the folder 14-01-2026_13-54-37 shows it"), "14-01-2026_13-54-37")

    def test_a_reference_to_an_earlier_comment_is_not_a_time(self):
        self.assertIsNone(find_trigger_time("same time as I said before, logs are attached"))

    def test_a_12_hour_time_keeps_its_am_or_pm(self):
        cases = {"it disconnected at 3:45 PM yesterday": "15:45", "failed at 11/25/2026 5:03 PM": "11/25/2026 17:03",
                 "at 12:05 AM it dropped": "00:05", "at 12:30 pm": "12:30", "at 5:03:24 p.m. today": "17:03:24",
                 "at 9:15 a.m.": "09:15", "Failure at 11/25/2026-5:03:24.147 PM": "11/25/2026-17:03:24.147"}
        for text, expected in cases.items():
            self.assertEqual(find_trigger_time(text), expected, text)

    def test_a_marker_that_contradicts_the_clock_or_is_part_of_a_word_is_ignored(self):
        self.assertEqual(find_trigger_time("at 17:03 PM"), "17:03")          # 24-hour clock plus a stray marker
        self.assertEqual(find_trigger_time("at 0:30 AM"), "0:30")
        self.assertEqual(find_trigger_time("around 3:45 PMS"), "3:45")        # not a marker at all

    def test_to_24_hour_leaves_text_without_a_marker_alone(self):
        from services.handsfree.investigation_narrowing import to_24_hour
        for value in ("17:03", "11/25/2026-17:03:24", "16:31/12/13/2025", ""):
            self.assertEqual(to_24_hour(value), value)

    def test_the_earliest_time_in_the_text_wins(self):
        self.assertEqual(find_trigger_time("first 10:15 then again 11:20"), "10:15")

    def test_empty_input(self):
        self.assertIsNone(find_trigger_time(""))
        self.assertIsNone(find_trigger_time(None))


class TestCountWindowLines(unittest.TestCase):
    def test_counts_from_the_first_to_the_last_line_inside_the_window_including_continuations(self):
        with TempLog(log_lines(600)) as path:                          # 10 minutes of one line a second
            center = datetime(2026, 11, 25, 17, 5, 0)
            count = count_window_lines(path, center, 1)                # ±1 minute = 121 stamped lines
            self.assertEqual(count.lines, count.last_line - count.first_line + 1)
            self.assertGreaterEqual(count.lines, 121)
            self.assertLess(count.lines, 140)                          # plus the continuation lines

    def test_a_window_with_no_lines_is_zero_not_unknown(self):
        with TempLog(log_lines(60)) as path:
            self.assertEqual(count_window_lines(path, datetime(2026, 11, 26, 3, 0, 0)).lines, 0)

    def test_an_unreadable_file_cannot_be_told(self):
        self.assertIsNone(count_window_lines(os.path.join(tempfile.gettempdir(), "no-such-log.log"), ASSERT).lines)


class TestDecideLogScope(unittest.TestCase):
    HINTS = ["NIC_EVENT_SW_ERROR", "FATAL_ERROR: uCode ASSERT"]

    def decide(self, path, **overrides):
        options = dict(search_hints=self.HINTS, log_time_hint=None, customer_time="17:03:24", log_path=path,
                       align=aligner())
        options.update(overrides)
        return decide_log_scope(**options)

    def test_a_small_window_is_analyzed_and_the_time_handed_on_is_in_the_log_clock(self):
        with TempLog(log_lines(600)) as path:                          # ~660 lines in a 10 minute window
            result = self.decide(path, align=aligner(log=datetime(2026, 11, 25, 17, 5, 0)))
            self.assertTrue(result.ok, result.reason)
            self.assertEqual(result.issue_time, "11/25/2026-17:05:00")
            self.assertIn("triggering comment", result.center_source)
            self.assertLessEqual(result.est_tokens, MAX_EXCERPT_TOKENS)
            self.assertLess(result.window_lines, result.time_window_lines)        # the keywords narrowed it
            self.assertEqual(len(result.keep), result.window_lines)
            self.assertIn("selected by the keywords", result.reason)

    def test_no_keywords_stops_before_anything_is_read(self):
        with TempLog(log_lines(60)) as path:
            for hints in ([], ["", "  "]):
                result = self.decide(path, search_hints=hints)
                self.assertFalse(result.ok)
                self.assertIn("no mapped Skill keywords", result.reason)
                self.assertFalse(result.customer_actionable)

    def test_no_time_anywhere_stops_and_the_customer_can_fix_it(self):
        with TempLog(log_lines(60)) as path:
            result = self.decide(path, customer_time=None)
            self.assertFalse(result.ok)
            self.assertTrue(result.customer_actionable)
            self.assertIn("states none", result.reason)

    def test_the_customers_time_is_placed_first_and_echos_time_is_not_used_when_it_fits(self):
        seen = []
        with TempLog(log_lines(600)) as path:
            def align(raw, log_path):
                seen.append(raw)
                return {"log": datetime(2026, 11, 25, 17, 5, 0), "inside": True}
            result = self.decide(path, log_time_hint="11/25/2026-17:05:00.000", customer_time="09:00", align=align)
            self.assertTrue(result.ok)
            self.assertEqual(seen, ["09:00"])                                   # Echo's time was never even tried
            self.assertIn("triggering comment", result.center_source)
            self.assertNotIn("Investigator", result.center_source)

    def test_echos_time_is_the_fallback_when_the_customers_time_cannot_be_used(self):
        for first in (None, {"log": datetime(2026, 11, 25, 9, 0, 0), "inside": False}):
            seen = []

            def align(raw, log_path, first=first, seen=seen):
                seen.append(raw)
                return first if raw == "09:00" else {"log": datetime(2026, 11, 25, 17, 5, 0), "inside": True}

            with TempLog(log_lines(600)) as path:
                result = self.decide(path, log_time_hint="11/25/2026-17:05:00.000", customer_time="09:00", align=align)
            self.assertTrue(result.ok, result.reason)
            self.assertEqual(seen, ["09:00", "11/25/2026-17:05:00.000"])
            self.assertIn("Investigator", result.center_source)
            self.assertIn("the customer's time could not be used", result.center_source)
            self.assertEqual(result.issue_time, "11/25/2026-17:05:00")

    def test_when_neither_time_fits_the_stop_names_both_and_the_customer_can_still_fix_it(self):
        with TempLog(log_lines(60)) as path:
            result = self.decide(path, log_time_hint="11/25/2026-17:05:00", customer_time="09:00",
                                 align=aligner(inside=False))
        self.assertFalse(result.ok)
        for expected in ('"09:00"', "triggering comment", '"11/25/2026-17:05:00"', "Investigator",
                         "Nothing was sent to the log analyzer"):
            self.assertIn(expected, result.reason)
        self.assertTrue(result.customer_actionable)

    def test_the_same_time_from_both_sources_is_tried_once(self):
        seen = []
        with TempLog(log_lines(60)) as path:
            self.decide(path, log_time_hint="17:03:24", customer_time="17:03:24",
                        align=lambda raw, log_path: seen.append(raw))
        self.assertEqual(seen, ["17:03:24"])

    def test_milliseconds_after_a_colon_in_echos_time_are_read_as_a_fraction(self):
        seen = []
        with TempLog(log_lines(60)) as path:
            self.decide(path, log_time_hint="11/25/2026 17:02:54:147", customer_time=None,
                        align=lambda raw, log_path: seen.append(raw))
        self.assertEqual(seen, ["11/25/2026 17:02:54.147"])

    def test_a_time_that_cannot_be_placed_in_the_log_stops(self):
        with TempLog(log_lines(60)) as path:
            result = self.decide(path, align=lambda raw, log_path: None)
            self.assertFalse(result.ok)
            self.assertIn("could not be placed", result.reason)
            self.assertTrue(result.customer_actionable)

    def test_a_time_outside_the_log_stops(self):
        with TempLog(log_lines(60)) as path:
            result = self.decide(path, align=aligner(inside=False))
            self.assertFalse(result.ok)
            self.assertIn("outside the time this log covers", result.reason)

    def test_an_empty_window_around_echos_fallback_time_is_not_blamed_on_the_customer(self):
        def align(raw, log_path):
            if raw == "17:03:24":
                return None
            return {"log": datetime(2026, 11, 26, 3, 0, 0), "inside": True}        # the log has no lines there

        with TempLog(log_lines(60)) as path:
            result = self.decide(path, log_time_hint="11/26/2026-03:00:00", align=align)
        self.assertFalse(result.ok)
        self.assertIn("no lines within", result.reason)
        self.assertFalse(result.customer_actionable)
        with TempLog(log_lines(60)) as path:                                           # the customer's own time
            result = self.decide(path, align=lambda raw, log_path: {"log": datetime(2026, 11, 26, 3, 0, 0),
                                                                    "inside": True})
        self.assertTrue(result.customer_actionable)

    def test_a_window_over_the_limit_stops_and_says_how_big_it_was(self):
        with TempLog(log_lines(2000, per_second=4, hit_every=1)) as path:     # every line matches: ~2640 kept
            result = self.decide(path, align=aligner(log=datetime(2026, 11, 25, 17, 16, 0)), max_tokens=5000)
            self.assertFalse(result.ok)
            self.assertGreater(result.est_tokens, 5000)
            self.assertIn("-token limit", result.reason)
            self.assertIn("Nothing was sent", result.reason)

    def test_too_big_with_two_lines_around_each_match_is_retried_with_fewer_and_the_keywords_stay(self):
        with TempLog(log_lines(600)) as path:                      # a match every 25 lines
            center = datetime(2026, 11, 25, 17, 5, 0)
            roomy = self.decide(path, align=aligner(log=center), max_tokens=20000)
            tight = self.decide(path, align=aligner(log=center), max_tokens=700)
            self.assertEqual(roomy.context_lines, 2)
            self.assertTrue(tight.ok, tight.reason)
            self.assertLess(tight.context_lines, 2)
            self.assertLess(tight.window_lines, roomy.window_lines)
            self.assertIn("after reducing it to fit the limit", tight.reason)

    def test_still_too_big_with_no_lines_around_the_matches_stops(self):
        with TempLog(log_lines(600)) as path:
            result = self.decide(path, align=aligner(log=datetime(2026, 11, 25, 17, 5, 0)), max_tokens=10)
            self.assertFalse(result.ok)
            self.assertIn("no lines around each match", result.reason)

    def test_the_limit_can_be_changed(self):
        with TempLog(log_lines(600)) as path:
            center = datetime(2026, 11, 25, 17, 5, 0)
            self.assertFalse(self.decide(path, align=aligner(log=center), max_tokens=100).ok)
            self.assertTrue(self.decide(path, align=aligner(log=center), max_tokens=20000).ok)

    def test_a_window_where_no_line_matches_a_keyword_stops(self):
        with TempLog(log_lines(600)) as path:
            result = self.decide(path, search_hints=["NO_SUCH_EVENT"], align=aligner(log=datetime(2026, 11, 25, 17, 5, 0)))
            self.assertFalse(result.ok)
            self.assertIn("contains any of the keywords", result.reason)
            self.assertFalse(result.customer_actionable)

    def test_an_empty_window_stops(self):
        with TempLog(log_lines(60)) as path:
            result = self.decide(path, align=aligner(log=datetime(2026, 11, 25, 23, 0, 0)))
            self.assertFalse(result.ok)
            self.assertIn("no lines within", result.reason)


def clock_lines(start=(16, 50, 0), count=900, step_s=1, keyword_every=50):
    """A parsed log with a clock and no date: 0000000001<TAB>16:56:04:083<TAB>[MINIPORT     ][10] [B] ..."""
    hour, minute, second = start
    base = hour * 3600 + minute * 60 + second
    lines = []
    for number in range(1, count + 1):
        t = (base + (number - 1) * step_s) % 86400
        text = "NIC_EVENT_SW_ERROR occured" if number % keyword_every == 0 else f"routine {number}"
        lines.append(f"{number:010d}\t{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}:{(number * 37) % 1000:03d}"
                     f"\t[MINIPORT     ][10] [B] {text}")
    return lines


class TestLogsWithOnlyAClock(unittest.TestCase):
    """A parsed log such as WiFiLog_miracast.LOG: a clock on every line and no date anywhere."""

    def test_the_window_is_found_by_the_time_of_day(self):
        with TempLog(clock_lines()) as path:                       # 16:50:00 .. 17:04:59
            count = count_window_lines(path, datetime(2026, 12, 14, 16, 57, 3), 5)
        self.assertIsNotNone(count.first_line)
        self.assertEqual(count.lines, count.last_line - count.first_line + 1)
        self.assertTrue(0 < count.lines <= 601)

    def test_a_window_that_crosses_midnight_is_found(self):
        with TempLog(clock_lines(start=(23, 55, 0), count=600)) as path:       # 23:55:00 .. 00:04:59
            count = count_window_lines(path, datetime(2026, 12, 14, 0, 1, 0), 3)
        self.assertGreater(count.lines, 0)

    def test_a_time_the_log_does_not_cover_has_no_window(self):
        with TempLog(clock_lines()) as path:
            self.assertEqual(count_window_lines(path, datetime(2026, 12, 14, 9, 0, 0), 5).lines, 0)

    def test_align_clock_only_places_a_clock_or_a_dated_time_and_says_whether_the_log_covers_it(self):
        from services.handsfree.investigation_narrowing import align_clock_only
        with TempLog(clock_lines()) as path:
            for raw in ("16:57:03", "16:57:03.037", "11/25/2026 16:57:03"):
                placed = align_clock_only(raw, path)
                self.assertTrue(placed["inside"], raw)
                self.assertEqual(placed["log"].strftime("%H:%M:%S"), "16:57:03")
                self.assertTrue(placed["clock_only"])
            self.assertFalse(align_clock_only("09:00:00", path)["inside"])
            self.assertIsNone(align_clock_only("not a time", path))

    def test_a_log_with_dates_is_left_to_the_normal_alignment(self):
        from services.handsfree.investigation_narrowing import align_clock_only
        with TempLog(log_lines(60)) as path:
            self.assertIsNone(align_clock_only("17:03:24", path))

    def test_a_clock_only_log_is_narrowed_and_the_analyzer_is_given_the_time_of_day_only(self):
        from services.handsfree.investigation_narrowing import align_clock_only
        with TempLog(clock_lines()) as path:
            result = decide_log_scope(search_hints=["NIC_EVENT_SW_ERROR"], log_time_hint=None,
                                      customer_time="16:57:03", log_path=path, align=align_clock_only)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.issue_time, "16:57:03")            # no invented date for the analyzer
        self.assertIn("no date", result.reason)
        self.assertGreater(len(result.keep), 0)

    def test_a_time_outside_a_clock_only_log_stops_and_asks_the_customer(self):
        from services.handsfree.investigation_narrowing import align_clock_only
        with TempLog(clock_lines()) as path:
            result = decide_log_scope(search_hints=["NIC_EVENT_SW_ERROR"], log_time_hint=None,
                                      customer_time="09:00:00", log_path=path, align=align_clock_only)
        self.assertFalse(result.ok)
        self.assertTrue(result.customer_actionable)


class TestFilterWindow(unittest.TestCase):
    LINES = ["a first line", "ERROR one", "ctx1", "ctx2", "ctx3", "ctx4", "ctx5", "Scan two", "tail", "end"]

    def test_matching_lines_are_kept_with_context_in_original_numbers(self):
        with TempLog(self.LINES) as path:
            result = filter_window(path, 1, 10, ["error", "SCAN"], context=1)
            self.assertEqual(result.kept, [1, 2, 3, 7, 8, 9])
            self.assertEqual(result.matched, 2)
            self.assertEqual(dict(result.per_keyword), {"error": 1, "SCAN": 1})

    def test_the_kept_lines_are_sized_in_tokens_from_their_bytes(self):
        with TempLog(["x" * 39, "y" * 39, "z" * 39]) as path:                 # 40 bytes each with the newline
            self.assertEqual(filter_window(path, 1, 3, ["x"], context=0).est_tokens, 10)     # 40 / 4
            self.assertEqual(filter_window(path, 1, 3, ["x", "y"], context=0).est_tokens, 20)
            self.assertEqual(filter_window(path, 1, 3, ["nothing"], context=0).est_tokens, 0)

    def test_only_the_window_is_searched(self):
        with TempLog(self.LINES) as path:
            self.assertEqual(filter_window(path, 3, 6, ["error"], context=0).kept, [])

    def test_overlapping_context_is_not_duplicated(self):
        with TempLog(["ERROR a", "ERROR b", "x", "ERROR c"]) as path:
            self.assertEqual(filter_window(path, 1, 4, ["error"], context=2).kept, [1, 2, 3, 4])

    def test_the_excerpt_holds_the_kept_lines_unchanged_and_a_new_keyword_reads_the_original_again(self):
        with TempLog(self.LINES) as path:
            first = filter_window(path, 1, 10, ["error"], context=0)
            second = filter_window(path, 1, 10, ["scan"], context=0)        # not narrowed by the first round
            self.assertEqual((first.kept, second.kept), ([2], [8]))
            out = path + ".excerpt"
            try:
                write_scoped_log(path, second.kept, out)
                with open(out, encoding="utf-8") as handle:
                    self.assertEqual(handle.read().splitlines(), ["Scan two"])
            finally:
                os.unlink(out)

    def test_skill_keywords_union_after_per_skill_context_and_exclusion(self):
        from services.handsfree.investigation_categories import SkillFilter
        from services.handsfree.investigation_narrowing import filter_skill_window

        filters = [
            SkillFilter(("connectivity",), "wifi_a", ("TASK_CONNECT*CLIENT",), ("noise",), "a" * 64),
            SkillFilter(("p2p",), "wfd_p2p_flow", ("TASK_P2P_DISCOVERY",), (), "b" * 64),
        ]
        lines = ["head", "TASK_CONNECT_GO_CLIENT", "noise", "nearby", "TASK_P2P_DISCOVERY", "tail"]
        with TempLog(lines) as path:
            result = filter_skill_window(path, 1, len(lines), filters, context=1)
        self.assertEqual(result.kept, [1, 2, 4, 5, 6])
        self.assertEqual([item["skill_id"] for item in result.skill_trace], ["wifi_a", "wfd_p2p_flow"])
        self.assertEqual([item["retained_lines"] for item in result.skill_trace], [2, 3])


class TestSelectArchiveForTime(unittest.TestCase):
    """The customer's time locates the log: ranked archives are tried until one covers it."""

    def setUp(self):
        self.files = {}
        self.calls = []

    def tearDown(self):
        for path in self.files.values():
            if os.path.exists(path):
                os.unlink(path)

    def log(self, name):
        handle = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8")
        handle.write(stamp(0) + "\n")
        handle.close()
        self.files[name] = handle.name
        return handle.name

    def source(self, archives, covering, formal="", decode=None):
        """`archives`: ranked names. `covering`: the archive names whose log covers the time."""
        from services.handsfree.investigation_logsource import AnalysisContext, LogCapture, LogSource

        def loader(name, issue_time=""):
            self.calls.append((name, issue_time))
            if name.startswith("BAD"):
                raise RuntimeError("download failed")
            path = self.log(name)
            return {"log_path": path, "etl_path": f"/x/{name}-cap/a.etl",
                    "captures": [{"folder": f"{name}-cap", "etl_path": f"/x/{name}-cap/a.etl"}]}

        def align(raw, log_path):
            owner = next((name for name, path in self.files.items() if path == log_path), "")
            return {"log": ASSERT, "inside": owner in covering}

        captures = []
        if formal:
            captures = [LogCapture(capture_id=f"{formal}-cap", etl_path="/x/f.etl", log_path=self.log(formal))]
        rows = [{"name": name, "uploaded": "2026-12-08 09:37:21", "delta_s": -67, "tier": 0} for name in archives]
        return LogSource(domain="wifi", captures=captures, current_id=captures[0].capture_id if captures else "",
                         attachments=rows, decode=decode, analyze=None, context=AnalysisContext(),
                         formal_archive=formal, archive_loader=loader, align=align)

    def test_the_first_ranked_archive_wins_when_its_log_covers_the_time(self):
        source = self.source(["A.zip", "B.zip"], covering={"A.zip", "B.zip"})
        found, note = source.select_archive_for_time("17:03")
        self.assertTrue(found, note)
        self.assertEqual(source.active_archive, "A.zip")
        self.assertEqual(self.calls, [("A.zip", "17:03")])     # the time is handed to the loader to pick a capture

    def test_a_restricted_source_checks_only_its_logs_and_names_the_others_that_also_cover(self):
        source = self.source(["A.zip", "B.zip", "C.zip"], covering={"B.zip", "C.zip"}, formal="F.zip")
        source.restrict(["B.zip", "C.zip"])
        found, note = source.select_archive_for_time("17:03")
        self.assertTrue(found, note)
        self.assertEqual(source.active_archive, "B.zip")
        self.assertNotIn("A.zip", [name for name, _ in self.calls])
        self.assertIn("C.zip also covers this time", note)

    def test_a_restricted_source_with_nothing_to_check_never_falls_back_to_the_formal_log(self):
        source = self.source(["A.zip"], covering={"F.zip"}, formal="F.zip")
        source.restrict([])
        found, note = source.select_archive_for_time("17:03")
        self.assertFalse(found)
        self.assertIn("No new log", note)

    def test_a_preferred_archive_is_tried_first_and_the_others_still_follow(self):
        source = self.source(["A.zip", "B.zip", "C.zip"], covering={"A.zip", "B.zip", "C.zip"})
        source.prefer("C.zip", pinned=False)
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(source.active_archive, "C.zip")
        self.assertEqual([row["name"] for row in source.attachments], ["C.zip", "A.zip", "B.zip"])

    def test_a_pinned_archive_is_the_only_one_tried_and_a_miss_stops_there(self):
        source = self.source(["A.zip", "B.zip", "C.zip"], covering={"A.zip", "B.zip"})
        source.prefer("C.zip", pinned=True)
        found, note = source.select_archive_for_time("17:03")
        self.assertFalse(found)
        self.assertEqual([name for name, _ in self.calls], ["C.zip"])         # never fell back to A or B
        self.assertIn("C.zip", note)

    def test_a_pinned_archive_that_is_not_in_the_ranking_is_added(self):
        source = self.source(["A.zip"], covering={"Z.zip"})
        source.prefer("Z.zip", pinned=True)
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(source.active_archive, "Z.zip")

    def test_a_pinned_archive_that_is_the_formal_one_is_not_downloaded_again(self):
        source = self.source(["A.zip", "B.zip"], covering={"A.zip"}, formal="A.zip")
        source.prefer("A.zip", pinned=True)
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(self.calls, [])

    def test_the_next_archive_is_tried_when_the_first_does_not_cover_the_time(self):
        source = self.source(["A.zip", "B.zip", "C.zip"], covering={"C.zip"})
        found, note = source.select_archive_for_time("17:03")
        self.assertTrue(found, note)
        self.assertEqual(source.active_archive, "C.zip")
        self.assertEqual([name for name, _ in self.calls], ["A.zip", "B.zip", "C.zip"])

    def test_a_failed_download_is_skipped_not_fatal(self):
        source = self.source(["BAD.zip", "B.zip"], covering={"B.zip"})
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(source.active_archive, "B.zip")

    def test_it_gives_up_after_the_try_limit_and_says_what_was_tried(self):
        names = [f"A{n}.zip" for n in range(5)]
        source = self.source(names, covering=set())
        found, note = source.select_archive_for_time("17:03", max_tries=4)
        self.assertFalse(found)
        self.assertEqual(len(self.calls), 4)
        self.assertIn("No archive of this case holds a log covering", note)
        self.assertIn("A0.zip", note)
        self.assertNotIn("A4.zip", note)

    def test_the_archive_handsfree_already_analyzed_costs_no_download(self):
        source = self.source(["F.zip"], covering={"F.zip"}, formal="F.zip")
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(self.calls, [])

    def test_it_comes_back_to_the_formal_archive_after_trying_another(self):
        source = self.source(["A.zip", "F.zip"], covering={"F.zip"}, formal="F.zip")
        found, _ = source.select_archive_for_time("17:03")
        self.assertTrue(found)
        self.assertEqual(source.active_archive, "F.zip")
        self.assertEqual([name for name, _ in self.calls], ["A.zip"])

    def test_another_capture_of_the_same_archive_is_tried_before_the_next_archive(self):
        from services.handsfree.investigation_logsource import LogCapture

        def decode(capture):
            return self.log("alt")

        source = self.source(["F.zip", "B.zip"], covering={"alt"}, formal="F.zip", decode=decode)
        source.captures.append(LogCapture(capture_id="F-second", etl_path="/x/second.etl"))
        source._formal_captures = list(source.captures)
        found, note = source.select_archive_for_time("17:03")
        self.assertTrue(found, note)
        self.assertEqual(source.current_id, "F-second")
        self.assertEqual(self.calls, [])

    def test_the_choice_is_made_once(self):
        source = self.source(["A.zip", "B.zip"], covering={"A.zip"})
        first = source.select_archive_for_time("17:03")
        calls = len(self.calls)
        self.assertEqual(source.select_archive_for_time("09:00"), first)
        self.assertEqual(len(self.calls), calls)

    def test_without_an_aligner_nothing_is_covered(self):
        source = self.source(["A.zip"], covering={"A.zip"})
        source._align = None
        found, _ = source.select_archive_for_time("17:03")
        self.assertFalse(found)


if __name__ == "__main__":
    unittest.main()
