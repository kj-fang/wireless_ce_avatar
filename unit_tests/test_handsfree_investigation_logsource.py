import os
import tempfile
import unittest
from pathlib import Path

from services.handsfree.investigation_logsource import (
    AnalysisContext, LogCapture, LogSource, build_log_source, file_facts, newest_attachments, read_lines,
)


def attachment(name, uploaded):
    return [name, "https://example.invalid/" + name, [uploaded, "description"]]


class TestNewestAttachments(unittest.TestCase):
    def test_newest_first_archives_only_and_at_most_five(self):
        items = [attachment(f"log{day}.zip", f"12/0{day}/2026 10:00") for day in range(1, 8)]
        items += [attachment("screenshot.png", "12/09/2026 10:00"), None]
        rows = newest_attachments(items)
        self.assertEqual([row["name"] for row in rows],
                         ["log7.zip", "log6.zip", "log5.zip", "log4.zip", "log3.zip"])
        self.assertEqual(rows[0]["uploaded"], "2026-12-07 10:00")
        self.assertEqual(len(newest_attachments(items, limit=2)), 2)

    def test_archives_without_a_readable_time_come_after_the_dated_ones_in_their_order(self):
        items = [attachment("a.zip", ""), attachment("b.zip", "12/01/2026 10:00"), attachment("c.7z", "not a date")]
        self.assertEqual([row["name"] for row in newest_attachments(items)], ["b.zip", "a.zip", "c.7z"])

    def test_a_stamp_with_an_offset_is_compared_in_utc_like_handsfrees_own_parser(self):
        items = [attachment("late_in_utc.zip", "2026-12-07 14:00:00"),            # IPS: UTC, no zone written
                 attachment("early_in_utc.zip", "2026-12-07T20:49:24+08:00")]    # = 12:49 UTC, earlier
        self.assertEqual([row["name"] for row in newest_attachments(items)], ["late_in_utc.zip", "early_in_utc.zip"])
        self.assertEqual(newest_attachments(items)[1]["uploaded"], "2026-12-07 12:49")
        self.assertEqual(newest_attachments([attachment("a.zip", "2026-12-04 06:29:04")])[0]["uploaded"],
                         "2026-12-04 06:29")                                      # stamps with seconds parse too

    def test_the_ordering_agrees_with_handsfrees_own_choice_of_archive(self):
        from services.handsfree.runner import _pick_latest_archive
        items = [attachment("WRT.zip", "2026-12-04 05:00:00"), attachment("WRT_2.zip", "2026-12-04 06:29:04"),
                 attachment("old.7z", "2026-12-01 10:00:00"), attachment("later_offset.zip", "2026-12-04T15:00:00+08:00")]
        self.assertEqual(newest_attachments(items)[0]["name"], _pick_latest_archive(items)[0])

    def test_every_supported_archive_type_and_missing_lists(self):
        items = [attachment("a.ZIP", "12/01/2026 10:00"), attachment("b.rar", "12/02/2026 10:00"),
                 attachment("c.7z", "12/03/2026 10:00")]
        self.assertEqual(len(newest_attachments(items)), 3)
        self.assertEqual(newest_attachments(None), [])


class TestFileFacts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def write(self, name, data: bytes) -> str:
        path = Path(self.temp.name) / name
        path.write_bytes(data)
        return str(path)

    def test_identity_and_a_short_head(self):
        path = self.write("a.log", b"first\nsecond\nthird\n")
        facts = file_facts(path)
        self.assertEqual((facts.size, facts.lines), (19, 3))
        self.assertEqual(facts.head, "first\nsecond\nthird")
        self.assertEqual(len(facts.sha256), 64)
        self.assertEqual(file_facts(path), facts)

    def test_a_last_line_without_a_newline_still_counts_and_an_empty_file_has_no_lines(self):
        self.assertEqual(file_facts(self.write("b.log", b"one\ntwo")).lines, 2)
        self.assertEqual(file_facts(self.write("c.log", b"")).lines, 0)

    def test_the_head_is_bounded_and_a_large_file_is_not_loaded_whole(self):
        body = b"".join(b"line %d %s\n" % (n, b"x" * 100) for n in range(5000))
        facts = file_facts(self.write("d.log", body))
        self.assertEqual(facts.lines, 5000)
        self.assertLessEqual(len(facts.head), 3000)
        self.assertLessEqual(len(facts.head.splitlines()), 40)

    def test_undecodable_bytes_do_not_break_reading(self):
        facts = file_facts(self.write("e.log", b"ok\n\xff\xfe broken\n"))
        self.assertEqual(facts.lines, 2)

    def test_read_lines_returns_only_the_wanted_lines(self):
        path = self.write("f.log", b"a\r\nb\nc\nd\n")
        self.assertEqual(read_lines(path, {2, 4, 99, 0, -3}), {2: "b", 4: "d"})
        self.assertEqual(read_lines(path, set()), {})


class TestLogSource(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.decoded_calls = []

    def log(self, name, text="line one\nline two\n"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def source(self, *, budget=1, decode_ok=True, with_decoder=True):
        current = LogCapture("CAP_A", str(self.root / "a.etl"), log_path=self.log("a.etl.log"))
        other = LogCapture("CAP_B", str(self.root / "b.etl"), stamp="12/01/2026-10:00:00", yb_code="0xa")
        third = LogCapture("CAP_C", str(self.root / "c.etl"))

        def decode(capture):
            self.decoded_calls.append(capture.capture_id)
            return self.log(capture.capture_id + ".etl.log") if decode_ok else ""

        return LogSource(domain="wifi", captures=[current, other, third], current_id="CAP_A",
                         attachments=[{"name": f"{n}.zip", "uploaded": ""} for n in range(8)],
                         decode=decode if with_decoder else None, analyze=lambda **kw: {"type": "report"},
                         context=AnalysisContext(case_nbr="0109"), extra_decode_budget=budget)

    def test_inventory_lists_captures_attachments_and_the_remaining_budget(self):
        inventory = self.source().inventory()
        self.assertEqual(inventory["current_capture"], "CAP_A")
        self.assertEqual([item["capture_id"] for item in inventory["captures"]], ["CAP_A", "CAP_B", "CAP_C"])
        self.assertEqual([item["decoded"] for item in inventory["captures"]], [True, False, False])
        self.assertEqual(inventory["captures"][1]["error_token"], "0xa")
        self.assertEqual(len(inventory["other_archives_by_name_only"]), 5)       # never more than five
        self.assertEqual(inventory["extra_decodes_left"], 1)

    def test_the_current_capture_is_free_and_the_default(self):
        source = self.source()
        capture, why = source.prepare(None)
        self.assertEqual((capture.capture_id, why), ("CAP_A", ""))
        self.assertEqual(source.prepare("CAP_A")[0].capture_id, "CAP_A")
        self.assertEqual((self.decoded_calls, source.extra_decodes_used), ([], 0))

    def test_another_capture_is_decoded_once_then_the_allowance_is_used_up(self):
        source = self.source()
        capture, why = source.prepare("CAP_B")
        self.assertEqual((capture.capture_id, why, self.decoded_calls), ("CAP_B", "", ["CAP_B"]))
        self.assertTrue(os.path.exists(capture.log_path))
        self.assertEqual(source.inventory()["extra_decodes_left"], 0)
        self.assertEqual(source.prepare("CAP_B")[0].capture_id, "CAP_B")        # already decoded: free
        refused, why = source.prepare("CAP_C")
        self.assertIsNone(refused)
        self.assertIn("allowance", why)
        self.assertEqual(self.decoded_calls, ["CAP_B"])

    def test_a_failed_decode_still_spends_the_allowance_and_says_so(self):
        source = self.source(decode_ok=False)
        capture, why = source.prepare("CAP_B")
        self.assertIsNone(capture)
        self.assertIn("did not produce a log", why)
        self.assertEqual(source.extra_decodes_used, 1)

    def test_unknown_captures_and_a_missing_decoder_are_refused(self):
        self.assertIn("not in this archive", self.source().prepare("EVIL_C_DRIVE")[1])
        capture, why = self.source(with_decoder=False).prepare("CAP_B")
        self.assertIsNone(capture)

    def test_a_decoder_that_raises_is_handled(self):
        source = self.source()
        source._decode = lambda capture: (_ for _ in ()).throw(RuntimeError("decoder crashed"))
        capture, why = source.prepare("CAP_B")
        self.assertIsNone(capture)
        self.assertEqual(source.extra_decodes_used, 1)

    def test_other_captures_are_named_for_the_not_found_message(self):
        self.assertEqual(self.source().other_captures_text(exclude="CAP_A"), "CAP_B, CAP_C")

    def test_facts_are_cached_and_follow_the_file(self):
        source = self.source()
        capture = source.capture("CAP_A")
        first = source.facts(capture)
        self.assertIs(source.facts(capture), first)

    def test_construction_rules(self):
        cap = LogCapture("X", "x.etl")
        with self.assertRaises(ValueError):
            LogSource(domain="linux", captures=[cap], current_id="X", attachments=[], decode=None,
                      analyze=None, context=AnalysisContext())
        with self.assertRaises(ValueError):
            LogSource(domain="wifi", captures=[cap, LogCapture("X", "y.etl")], current_id="X", attachments=[],
                      decode=None, analyze=None, context=AnalysisContext())
        with self.assertRaises(ValueError):
            LogSource(domain="wifi", captures=[cap], current_id="MISSING", attachments=[], decode=None,
                      analyze=None, context=AnalysisContext())


class TestBuildLogSource(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "CAP_A").mkdir()
        self.log = self.root / "CAP_A" / "trace.etl.log"
        self.log.write_text("a\nb\n", encoding="utf-8")
        self.snapshot = {
            "case_nbr": "01090001", "domain": "wifi", "log_path": str(self.log),
            "etl_path": str(self.root / "CAP_A" / "trace.etl"), "issue_times": ["12/01/2026 10:02", "later"],
            "clean_description": "Wi-Fi drops", "subject": "Drops", "issue_type": "Connectivity",
            "attachment_time": "10:00", "env_detail": {"OS": "Windows 11"},
            "captures": [
                {"folder": "CAP_A", "etl_path": str(self.root / "CAP_A" / "trace.etl"), "kind": "wifi",
                 "stamp": "12/01/2026-10:00:00", "yb_code": ""},
                {"folder": "CAP_B", "etl_path": str(self.root / "CAP_B" / "trace.etl"), "kind": "ddd",
                 "stamp": "", "yb_code": "0x1"},
                {"folder": "CAP_B", "etl_path": "duplicate", "kind": "wifi"},
                {"folder": "NOPATH", "etl_path": ""},
            ],
            "attachment_list": [attachment("old.zip", "11/01/2026 10:00"), attachment("new.zip", "12/01/2026 10:00")],
        }

    def test_builds_from_the_runners_snapshot(self):
        source = build_log_source(self.snapshot, decode=lambda c: "", analyze=lambda **kw: {})
        self.assertEqual(source.current_id, "CAP_A")
        self.assertEqual([c.capture_id for c in source.captures], ["CAP_A", "CAP_B"])
        self.assertTrue(source.capture("CAP_A").decoded())
        self.assertFalse(source.capture("CAP_B").decoded())
        self.assertEqual(source.capture("CAP_B").kind, "ddd")
        self.assertEqual([a["name"] for a in source.attachments], ["new.zip", "old.zip"])
        context = source.context
        self.assertEqual((context.case_nbr, context.issue_time, context.description, context.env_detail),
                         ("01090001", "12/01/2026 10:02", "Wi-Fi drops", {"OS": "Windows 11"}))

    def test_the_chosen_capture_is_selectable_even_when_the_capture_list_missed_it(self):
        self.snapshot["captures"] = []
        source = build_log_source(self.snapshot, decode=None, analyze=None)
        self.assertEqual([c.capture_id for c in source.captures], ["CAP_A"])

    def test_no_decoded_log_means_no_source(self):
        for change in ({"log_path": ""}, {"log_path": str(self.root / "missing.log")}):
            self.assertIsNone(build_log_source({**self.snapshot, **change}, decode=None, analyze=None))
        self.assertIsNone(build_log_source({}, decode=None, analyze=None))

    def test_a_bluetooth_snapshot_keeps_its_domain(self):
        self.assertEqual(build_log_source({**self.snapshot, "domain": "bt"}, decode=None, analyze=None).domain, "bt")


if __name__ == "__main__":
    unittest.main()
