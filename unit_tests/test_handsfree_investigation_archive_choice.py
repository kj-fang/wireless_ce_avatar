import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.handsfree.investigation_controller import InvalidTransition, record_log_archive_choice, route_case
from services.handsfree.investigation_demo import run_manual_question
from services.handsfree.investigation_logsource import (
    AnalysisContext, LogCapture, LogSource, build_log_source, describe_distance, rank_archives,
)
from services.handsfree.investigation_parallel import _log_source_for, run_parallel
from services.handsfree.runner import HandsfreeRunner
from unit_tests.test_handsfree_investigation_demo import fake_llm
from unit_tests.test_handsfree_investigation_reallog import LOG_LINES, TempFiles
from unit_tests.test_handsfree_investigation_store import make_state

OLD = "LAPTOP_16-11-2026_14-28-46_0x20104009.zip"       # uploaded long before the comment
NEW = "LAPTOP_25-11-2026_19-38-25_0xa.zip"              # uploaded 67 s before it (case 01038996)
TRIGGER = "2026-12-08 09:38:28"


def attachment(name, uploaded):
    return [name, "https://example.invalid/" + name, [uploaded, "description"]]


CASE_01038996 = [attachment(OLD, "2026-11-23 08:14:52"), attachment(NEW, "2026-12-08 09:37:21")]


class TestRankArchives(unittest.TestCase):
    def names(self, rows):
        return [row["name"] for row in rows]

    def test_the_log_uploaded_just_before_the_comment_beats_an_older_one_even_though_formal_would_not_pick_it(self):
        rows = rank_archives(CASE_01038996, TRIGGER)
        self.assertEqual(self.names(rows), [NEW, OLD])
        self.assertEqual((rows[0]["delta_s"], rows[0]["tier"], rows[1]["tier"]), (-67, 0, 2))

    def test_same_comment_then_closest_after_then_closest_before(self):
        items = [attachment("after_30min.zip", "2026-12-08 10:08:28"), attachment("after_2h.zip", "2026-12-08 11:38:28"),
                 attachment("before_1h.zip", "2026-12-08 08:38:28"), attachment("before_3h.zip", "2026-12-08 06:38:28"),
                 attachment("with_comment.zip", "2026-12-08 09:43:28")]
        rows = rank_archives(items, TRIGGER)
        self.assertEqual(self.names(rows), ["with_comment.zip", "after_30min.zip", "after_2h.zip",
                                            "before_1h.zip", "before_3h.zip"])
        self.assertEqual([row["tier"] for row in rows], [0, 1, 1, 2, 2])

    def test_the_ten_minute_window_is_inclusive_on_both_sides(self):
        items = [attachment("minus600.zip", "2026-12-08 09:28:28"), attachment("plus600.zip", "2026-12-08 09:48:28"),
                 attachment("plus601.zip", "2026-12-08 09:48:29"), attachment("minus601.zip", "2026-12-08 09:28:27")]
        tiers = {row["name"]: row["tier"] for row in rank_archives(items, TRIGGER)}
        self.assertEqual(tiers, {"minus600.zip": 0, "plus600.zip": 0, "plus601.zip": 1, "minus601.zip": 2})

    def test_without_a_usable_trigger_time_the_newest_upload_comes_first(self):
        for trigger in (None, "", "not a time"):
            rows = rank_archives(CASE_01038996, trigger)
            self.assertEqual((self.names(rows), rows[0]["delta_s"], rows[0]["tier"]), ([NEW, OLD], None, None))

    def test_a_datetime_trigger_and_a_zone_stamp_are_understood(self):
        items = [attachment("a.zip", "2026-12-08T17:37:21+08:00")]                   # = 09:37:21 UTC
        self.assertEqual(rank_archives(items, datetime(2026, 12, 8, 9, 38, 28))[0]["delta_s"], -67)

    def test_undated_archives_come_last_non_archives_are_skipped_and_the_list_is_capped(self):
        items = [attachment("undated.zip", ""), attachment("shot.png", "2026-12-08 09:37:21"), None]
        items += [attachment(f"n{day}.zip", f"2026-12-0{day} 09:00:00") for day in range(1, 8)]
        rows = rank_archives(items, TRIGGER)
        self.assertEqual(len(rows), 5)
        self.assertNotIn("shot.png", self.names(rank_archives(items, TRIGGER, limit=20)))
        self.assertEqual(self.names(rank_archives(items, TRIGGER, limit=20))[-1], "undated.zip")
        self.assertEqual(rank_archives(None, TRIGGER), [])

    def test_distance_in_words(self):
        self.assertEqual(describe_distance(-67), "uploaded 67 s before the trigger comment")
        self.assertEqual(describe_distance(300), "uploaded 5 min after the trigger comment")
        self.assertEqual(describe_distance(3 * 3600), "uploaded 3.0 h after the trigger comment")
        self.assertEqual(describe_distance(-3 * 86400), "uploaded 3.0 days before the trigger comment")
        self.assertEqual(describe_distance(0), "uploaded at the same moment as the trigger comment")
        self.assertIn("unknown", describe_distance(None))


class SourceCase(TempFiles):
    def prepared(self, name="new_capture"):
        folder = self.root / name
        folder.mkdir(exist_ok=True)
        log = folder / "trace.etl.log"
        log.write_text("\n".join(["a different archive's log"] + LOG_LINES) + "\n", encoding="utf-8")
        rows = [{"folder": name, "etl_path": str(folder / "trace.etl"), "kind": "wifi", "stamp": "11/25/2026-19:38:25"},
                {"folder": name + "_2", "etl_path": str(folder / "trace2.etl"), "kind": "wifi"}]
        return {"log_path": str(log), "etl_path": str(folder / "trace.etl"), "domain": "wifi", "captures": rows}

    def source(self, *, loader, formal=True, ranking=None):
        captures = ([LogCapture("OLD_CAP", str(self.root / "old.etl"), log_path=self.write_log("old.etl.log"))]
                    if formal else [])
        return LogSource(domain="wifi", captures=captures, current_id="OLD_CAP" if formal else "",
                         attachments=ranking if ranking is not None else rank_archives(CASE_01038996, TRIGGER),
                         decode=lambda capture: "", analyze=lambda **kw: {"type": "text", "data": "x"},
                         context=AnalysisContext(case_nbr="01038996", issue_time="16-11-2026 14:28:46"),
                         formal_archive=OLD if formal else "", archive_loader=loader)


class TestEnsureReady(SourceCase):
    def test_the_preferred_archive_is_prepared_and_replaces_the_formal_one(self):
        calls = []
        source = self.source(loader=lambda name: calls.append(name) or self.prepared())
        note = source.ensure_ready()
        self.assertEqual(calls, [NEW])
        self.assertEqual((source.active_archive, source.current_id), (NEW, "new_capture"))
        self.assertEqual([item.capture_id for item in source.captures], ["new_capture", "new_capture_2"])
        self.assertTrue(source.capture(None).decoded())
        self.assertFalse(source.capture("new_capture_2").decoded())
        self.assertEqual(source.context.issue_time, "")                  # that time belonged to the other archive
        self.assertIn(NEW, note)
        self.assertIn(f"instead of {OLD}", note)
        self.assertIn("67 s before the trigger comment", note)
        self.assertEqual(source.ensure_ready(), note)                    # settled once
        self.assertEqual(calls, [NEW])

    def test_a_failed_preparation_keeps_the_log_handsfree_already_has_and_says_why(self):
        for loader in (lambda name: {"error": "the archive could not be downloaded"}, lambda name: {},
                       lambda name: (_ for _ in ()).throw(RuntimeError("secret detail"))):
            source = self.source(loader=loader)
            note = source.ensure_ready()
            self.assertEqual((source.active_archive, source.current_id), (OLD, "OLD_CAP"))
            self.assertEqual(source.context.issue_time, "16-11-2026 14:28:46")
            self.assertIn("could not be prepared", note)
            self.assertIn(f"Keeping the archive Handsfree analyzed: {OLD}", note)
            self.assertNotIn("secret detail", note)

    def test_the_archive_handsfree_used_costs_nothing_extra(self):
        calls = []
        ranking = rank_archives([attachment(OLD, "2026-12-08 09:37:21")], TRIGGER)
        source = self.source(loader=lambda name: calls.append(name) or {}, ranking=ranking)
        self.assertIn(f"Using the archive Handsfree analyzed: {OLD}", source.ensure_ready())
        self.assertEqual(calls, [])
        self.assertEqual(self.source(loader=None).ensure_ready().startswith("Using the archive Handsfree analyzed"), True)

    def test_a_case_whose_formal_analysis_found_no_log_can_still_get_one(self):
        source = self.source(loader=lambda name: self.prepared(), formal=False)
        self.assertEqual(source.captures, [])
        note = source.ensure_ready()
        self.assertEqual((source.active_archive, source.current_id), (NEW, "new_capture"))
        self.assertNotIn("instead of", note)
        failing = self.source(loader=lambda name: {"error": "no WIFI trace"}, formal=False)
        self.assertIn("No decoded log is available", failing.ensure_ready())
        self.assertEqual(failing.captures, [])

    def test_the_inventory_names_the_archive_in_use_and_how_the_others_relate_to_the_comment(self):
        source = self.source(loader=lambda name: self.prepared())
        before = source.inventory()
        self.assertEqual(before["archive_in_use"], OLD)
        source.ensure_ready()
        inventory = source.inventory()
        self.assertEqual(inventory["archive_in_use"], NEW)
        rows = {row["name"]: row for row in inventory["other_archives_by_name_only"]}
        self.assertEqual((rows[NEW]["in_use"], rows[OLD]["in_use"]), (True, False))
        self.assertEqual(rows[NEW]["relative_to_trigger_comment"], "uploaded 67 s before the trigger comment")
        self.assertEqual(inventory["extra_decodes_left"], 1)

    def test_a_source_that_can_neither_show_a_log_nor_prepare_one_is_refused(self):
        with self.assertRaises(ValueError):
            LogSource(domain="wifi", captures=[], current_id="", attachments=[], decode=None, analyze=None,
                      context=AnalysisContext())


class TestBuildWithTrigger(TempFiles):
    def snapshot(self, with_log=True):
        folder = self.root / "OLD_CAP"
        folder.mkdir(exist_ok=True)
        log = folder / "trace.etl.log"
        log.write_text("\n".join(LOG_LINES) + "\n", encoding="utf-8")
        return {"case_nbr": "01038996", "domain": "wifi", "log_path": str(log) if with_log else "",
                "etl_path": str(folder / "trace.etl"), "formal_archive": OLD,
                "captures": [{"folder": "OLD_CAP", "etl_path": str(folder / "trace.etl"), "kind": "wifi"}],
                "attachment_list": CASE_01038996, "issue_times": ["16-11-2026 14:28:46"]}

    def test_archives_are_ranked_against_the_trigger_and_the_formal_one_is_remembered(self):
        source = build_log_source(self.snapshot(), decode=None, analyze=None, trigger_time=TRIGGER,
                                  archive_loader=lambda name: {})
        self.assertEqual([row["name"] for row in source.attachments], [NEW, OLD])
        self.assertEqual((source.formal_archive, source.current_id), (OLD, "OLD_CAP"))

    def test_no_formal_log_needs_a_loader_and_an_archive_to_try(self):
        self.assertIsNone(build_log_source(self.snapshot(False), decode=None, analyze=None, trigger_time=TRIGGER))
        source = build_log_source(self.snapshot(False), decode=None, analyze=None, trigger_time=TRIGGER,
                                  archive_loader=lambda name: {})
        self.assertEqual((source.captures, source.formal_archive), ([], ""))
        empty = {**self.snapshot(False), "attachment_list": []}
        self.assertIsNone(build_log_source(empty, decode=None, analyze=None, archive_loader=lambda name: {}))


class TestRecordArchiveChoice(unittest.TestCase):
    def test_the_choice_is_part_of_the_audit_trail(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        after = record_log_archive_choice(state, f"Using archive {NEW}: it was 67 s before the trigger comment.", NEW)
        self.assertEqual(after.revision, state.revision + 1)
        decision = after.agent_decisions[-1]
        self.assertEqual((decision.decision, decision.agent, decision.output_reference),
                         ("LOG_ARCHIVE_CHOSEN", "ORCHESTRATOR", NEW))
        self.assertIn("67 s before", decision.reason)

    def test_only_while_investigating_and_never_without_a_reason(self):
        investigating = route_case(make_state(), "DEBUG_REQUIRED")
        with self.assertRaises(InvalidTransition):
            record_log_archive_choice(make_state(), "note", NEW)
        for note in ("", "   ", None):
            with self.assertRaises(InvalidTransition):
                record_log_archive_choice(investigating, note, NEW)


class TestFlowWithAnotherArchive(SourceCase):
    PLANS = [
        json.dumps({"status": "NEED_EVIDENCE", "source_kind": "LOG", "reason": "Look at the log", "next_step": "n",
                    "requested_fact": "What fails", "search_hints": ["assert"]}),
        json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "More needed", "next_step": "n",
                    "missing_information": ["AP log"]}),
    ]

    def run_case(self, source, name):
        seen, prompts, events = [], [], []
        plans = iter(self.PLANS)

        def analyze(**kwargs):
            seen.append(kwargs["log_path"])
            kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "x"}])
            return {"type": "report", "data": {"markdown_summary": "Findings"},
                    "key_log_rows": [{"lineNumber": 1, "text": Path(kwargs["log_path"]).read_text(encoding="utf-8").splitlines()[0]}]}

        source._analyze = analyze
        result = run_manual_question("Wi-Fi drops", self.root / name, llm=fake_llm(json.dumps(
            {"route": "DEBUG_REQUIRED", "reason": "Failure"})), log_source=source, progress=events.append,
            ask_investigation=lambda prompt: prompts.append(prompt) or next(plans))
        return result["state"], seen, prompts, events

    def test_the_investigation_reads_the_archive_closest_to_the_comment_and_records_why(self):
        state, seen, prompts, events = self.run_case(self.source(loader=lambda name: self.prepared()), "a")
        self.assertTrue(seen[0].endswith("trace.etl.log") and "new_capture" in seen[0])      # not the old archive
        choice = [event for event in events if event.get("step") == "ARCHIVE_CHOICE"]
        self.assertEqual([event["phase"] for event in choice], ["started", "completed"])
        self.assertIn("67 s before the trigger comment", choice[1]["message"])
        decisions = [d for d in state["agent_decisions"] if d["decision"] == "LOG_ARCHIVE_CHOSEN"]
        self.assertEqual((len(decisions), decisions[0]["output_reference"]), (1, NEW))
        self.assertIn(f'"archive_in_use": "{NEW}"', prompts[0])
        self.assertEqual(state["evidence_items"][0]["source_reference"][:12], "new_capture ")

    def test_when_the_other_archive_cannot_be_prepared_the_formal_log_is_used(self):
        state, seen, prompts, events = self.run_case(
            self.source(loader=lambda name: {"error": "the archive could not be downloaded"}), "b")
        self.assertTrue(seen[0].endswith("old.etl.log"))
        self.assertIn("could not be prepared", next(e["message"] for e in events if e.get("step") == "ARCHIVE_CHOICE"
                                                    and e["phase"] == "completed"))
        self.assertIn(f'"archive_in_use": "{OLD}"', prompts[0])
        self.assertEqual(state["status"], "WAITING_CUSTOMER")

    def test_with_no_log_at_all_the_investigation_goes_on_with_the_text_sources_only(self):
        plans = iter([json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No log", "next_step": "n",
                                  "missing_information": ["Log"]})])
        prompts = []
        source = self.source(loader=lambda name: {"error": "no WIFI trace"}, formal=False)
        result = run_manual_question("Wi-Fi drops", self.root / "c", llm=fake_llm(json.dumps(
            {"route": "DEBUG_REQUIRED", "reason": "Failure"})), log_source=source,
            ask_investigation=lambda prompt: prompts.append(prompt) or next(plans))
        self.assertIn('"available_logs": null', prompts[0])
        self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
        self.assertTrue(any(d["decision"] == "LOG_ARCHIVE_CHOSEN" and "No decoded log" in d["reason"]
                            for d in result["state"]["agent_decisions"]))

    def test_a_question_never_pays_for_choosing_an_archive(self):
        calls = []
        source = self.source(loader=lambda name: calls.append(name) or self.prepared())
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "General question"}))
        answer = json.dumps({"status": "ANSWERED", "answer": "DFS is dynamic frequency selection", "reason": "Supported",
                             "citations": ["Document 1"]})
        events = []
        result = run_manual_question("What is DFS?", self.root / "d", llm=llm, log_source=source,
                                     ask_question=lambda prompt: answer, progress=events.append)
        self.assertEqual((result["final_route"], result["state"]["status"]), ("QUESTION", "COMPLETED"))
        self.assertEqual(calls, [])                                          # nothing was downloaded or decoded
        self.assertFalse(any(event.get("step") == "ARCHIVE_CHOICE" for event in events))


class TestParsedLogsAreRanked(unittest.TestCase):
    def test_a_plain_log_attachment_is_ranked_like_an_archive_and_a_picture_is_not(self):
        from services.handsfree.investigation_logsource import rank_archives
        rows = rank_archives([attachment("WiFiLog_miracast.LOG", "2026-12-14 08:57:03"),
                              attachment("shot.png", "2026-12-14 08:57:04"),
                              attachment("notes.txt", "2026-12-14 08:57:05"),
                              attachment("a.zip", "2026-12-14 08:00:00")], "2026-12-14T08:58:00")
        self.assertEqual([row["name"] for row in rows], ["WiFiLog_miracast.LOG", "a.zip"])


class TestRunnerPreparesAnotherArchive(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runner = HandsfreeRunner()
        self.folder = self.root / "CAP_X"
        self.folder.mkdir()
        self.etl = str(self.folder / "trace.etl")
        self.snapshot = {"attachment_list": CASE_01038996, "case_download_dir": str(self.root), "domain": "wifi",
                         "yb_case": False}
        self.runner._pick_etl = lambda wifi, ddd, issue_time: (self.etl, "newest_wifi", "")
        self.runner._decode_capture_now = lambda capture: str(self.folder / "trace.etl.log")
        self.runner._decode_etl = lambda path: None

    def patches(self, *, downloaded=True, files=None):
        download = patch("utils.attachment_download.run_dload_threads",
                         return_value=[[str(self.root / NEW), NEW, False]] if downloaded else [])
        decompose = patch("utils.attachment_decompose.process_single_zip",
                          return_value=files if files is not None else ([self.etl, str(self.folder / "t2.etl")], [], [], [], []))
        return download, decompose

    def test_a_download_extract_pick_and_decode_gives_the_log_and_the_captures(self):
        download, decompose = self.patches()
        with download as dl, decompose:
            result = self.runner.prepare_archive_log(NEW, self.snapshot)
        self.assertEqual(result["log_path"], str(self.folder / "trace.etl.log"))
        self.assertEqual((result["etl_path"], result["domain"]), (self.etl, "wifi"))
        self.assertEqual({row["folder"] for row in result["captures"]}, {"CAP_X"})
        self.assertTrue(all(row["etl_path"] for row in result["captures"]))
        self.assertEqual(dl.call_args.args[0][0][0], NEW)                    # exactly the archive that was asked for

    def test_every_failure_is_an_error_text_never_an_exception(self):
        self.assertIn("not in the case", self.runner.prepare_archive_log("other.zip", self.snapshot)["error"])
        shot = {**self.snapshot, "attachment_list": [attachment("shot.png", "2026-12-08 09:37:21")]}
        self.assertIn("not in the case", self.runner.prepare_archive_log("shot.png", shot)["error"])
        self.assertIn("no download folder", self.runner.prepare_archive_log(NEW, {**self.snapshot, "case_download_dir": ""})["error"])
        download, decompose = self.patches(downloaded=False)
        with download as dl, decompose:
            self.assertIn("could not be downloaded", self.runner.prepare_archive_log(NEW, self.snapshot)["error"])
            self.assertEqual(dl.call_count, 2)                               # one retry, like the analysis
        with patch("utils.attachment_download.run_dload_threads", side_effect=OSError("share down")):
            self.assertIn("could not be downloaded", self.runner.prepare_archive_log(NEW, self.snapshot)["error"])
        download, decompose = self.patches(files=([], [], [], [], []))
        with download, decompose:
            self.assertIn("holds no WIFI trace", self.runner.prepare_archive_log(NEW, self.snapshot)["error"])
        self.runner._pick_etl = lambda wifi, ddd, issue_time: ("", "none", "")
        download, decompose = self.patches()
        with download, decompose:
            self.assertIn("no trace could be chosen", self.runner.prepare_archive_log(NEW, self.snapshot)["error"])
        self.runner._pick_etl = lambda wifi, ddd, issue_time: (self.etl, "newest_wifi", "")
        self.runner._decode_capture_now = lambda capture: ""
        download, decompose = self.patches()
        with download, decompose:
            self.assertIn("could not be decoded", self.runner.prepare_archive_log(NEW, self.snapshot)["error"])

    PARSED = "WiFiLog_miracast.LOG"

    def parsed_snapshot(self, **extra):
        return {**self.snapshot, "attachment_list": [attachment(self.PARSED, "2026-12-14 08:57:03")], **extra}

    def test_a_parsed_log_attachment_is_downloaded_and_used_as_it_is(self):
        log = self.root / self.PARSED
        log.write_text("0000000001\t16:56:04:083\t[MINIPORT     ][10] [B] x\n", encoding="utf-8")
        with patch("utils.attachment_download.run_dload_threads",
                   return_value=[[str(log), self.PARSED, False]]) as download, \
                patch("utils.attachment_decompose.process_single_zip") as decompose:
            result = self.runner.prepare_archive_log(self.PARSED, self.parsed_snapshot())
        decompose.assert_not_called()                              # nothing to extract or decode
        self.assertEqual(download.call_args.args[0][0][0], self.PARSED)
        self.assertEqual((result["log_path"], result["domain"]), (str(log), "wifi"))
        self.assertEqual([row["folder"] for row in result["captures"]], ["WiFiLog_miracast"])
        self.assertEqual(result["captures"][0]["etl_path"], str(log))

    def test_a_parsed_log_that_is_already_on_disk_is_not_downloaded_again(self):
        log = self.root / "from_mail.LOG"
        log.write_text("x\n", encoding="utf-8")
        snapshot = self.parsed_snapshot(local_paths={self.PARSED: str(log)})
        with patch("utils.attachment_download.run_dload_threads") as download:
            result = self.runner.prepare_archive_log(self.PARSED, snapshot)
        download.assert_not_called()
        self.assertEqual(result["log_path"], str(log))

    def test_a_parsed_log_is_bluetooth_when_its_name_says_so_and_failures_are_texts(self):
        log = self.root / "BT_hci.log"
        log.write_text("x\n", encoding="utf-8")
        shot = {**self.snapshot, "attachment_list": [attachment("BT_hci.log", "2026-12-14 08:57:03")]}
        with patch("utils.attachment_download.run_dload_threads", return_value=[[str(log), "BT_hci.log", False]]):
            self.assertEqual(self.runner.prepare_archive_log("BT_hci.log", shot)["domain"], "bt")
        with patch("utils.attachment_download.run_dload_threads", return_value=[]):
            self.assertIn("could not be downloaded", self.runner.prepare_archive_log("BT_hci.log", shot)["error"])
        empty = self.root / "empty.log"
        empty.write_text("", encoding="utf-8")
        with patch("utils.attachment_download.run_dload_threads", return_value=[[str(empty), "BT_hci.log", False]]):
            self.assertIn("empty", self.runner.prepare_archive_log("BT_hci.log", shot)["error"])

    def test_a_yellow_bang_case_uses_the_same_earliest_error_capture_rule(self):
        download, decompose = self.patches()
        picked = []
        with download, decompose, patch("services.handsfree.runner._pick_etl_yb_earliest",
                                        side_effect=lambda wifi, ddd: picked.append(1) or self.etl):
            result = self.runner.prepare_archive_log(NEW, {**self.snapshot, "yb_case": True})
        self.assertEqual((picked, result["etl_path"]), ([1], self.etl))

    def test_a_bluetooth_archive_uses_the_bluetooth_choice(self):
        bt_etl = str(self.folder / "ibtpci-1.etl")
        self.runner._pick_bt_etl = lambda bt_files: bt_etl
        download, decompose = self.patches(files=([], [], [], [bt_etl], []))
        with download, decompose:
            result = self.runner.prepare_archive_log(NEW, {**self.snapshot, "domain": "bt"})
        self.assertEqual((result["etl_path"], result["domain"]), (bt_etl, "bt"))

    def test_the_snapshot_carries_what_the_loader_needs(self):
        analysis = SimpleNamespace(case_nbr="01038996", wifi_or_bt="wifi", issue_times=[], log_path="", etl_path="",
                                   clean_description="", description="", subject="", issue_type="",
                                   attachment_time="", env_detail={}, chosen_attachment=OLD, yb_case=True)
        case_ctx = SimpleNamespace(attachment_list=CASE_01038996, case_download_dir=str(self.root))
        snapshot = self.runner._investigation_snapshot(analysis, case_ctx)
        self.assertEqual((snapshot["formal_archive"], snapshot["yb_case"], snapshot["case_download_dir"]),
                         (OLD, True, str(self.root)))
        self.assertEqual(snapshot["local_paths"], {})
        case_ctx.local_paths = {OLD: str(self.root / OLD)}                      # a mail-sourced case
        self.assertEqual(self.runner._investigation_snapshot(analysis, case_ctx)["local_paths"],
                         {OLD: str(self.root / OLD)})

    def test_the_download_and_the_decode_run_under_handsfrees_run_lock_and_release_it(self):
        from services.handsfree import orchestrator
        held = []
        self.runner._decode_capture_now = lambda capture: (
            held.append(("decode", orchestrator._run_lock.locked())) or str(self.folder / "trace.etl.log"))
        files = ([self.etl], [], [], [], [])
        with patch("utils.attachment_download.run_dload_threads", side_effect=lambda *a, **k: (
                held.append(("download", orchestrator._run_lock.locked())) or [[str(self.root / NEW), NEW, False]])), \
                patch("utils.attachment_decompose.process_single_zip", return_value=files):
            result = self.runner.prepare_archive_log(NEW, self.snapshot)
        self.assertEqual(held, [("download", True), ("decode", True)])
        self.assertFalse(orchestrator._run_lock.locked())
        self.assertIn("log_path", result)

    def test_when_another_run_keeps_the_downloader_busy_nothing_is_downloaded_or_decoded(self):
        from services.handsfree import orchestrator
        from services.handsfree.runner import RunBusy
        capture = LogCapture("CAP_X", self.etl)
        orchestrator._run_lock.acquire()
        try:
            with patch("services.handsfree.runner.INVESTIGATION_LOCK_WAIT_S", 0.05), \
                    patch("utils.attachment_download.run_dload_threads") as download:
                result = self.runner.prepare_archive_log(NEW, self.snapshot)
                self.assertIn("kept the downloader busy", result["error"])
                download.assert_not_called()
                with self.assertRaises(RunBusy):
                    self.runner._decode_capture(capture)
        finally:
            orchestrator._run_lock.release()
        self.assertFalse(orchestrator._run_lock.locked())

    def test_an_archive_that_is_already_on_disk_is_used_without_downloading(self):
        on_disk = self.root / "from_mail.zip"
        on_disk.write_bytes(b"zip")
        snapshot = {**self.snapshot, "local_paths": {NEW: str(on_disk)}}
        files = ([self.etl], [], [], [], [])
        with patch("utils.attachment_download.run_dload_threads") as download, \
                patch("utils.attachment_decompose.process_single_zip", return_value=files) as decompose:
            result = self.runner.prepare_archive_log(NEW, snapshot)
        download.assert_not_called()
        self.assertEqual(decompose.call_args.args, (str(on_disk), str(self.root), True))
        self.assertIn("log_path", result)
        gone = {**self.snapshot, "local_paths": {NEW: str(self.root / "deleted.zip")}}      # a stale entry falls back
        download, decompose = self.patches()
        with download as fetch, decompose:
            self.runner.prepare_archive_log(NEW, gone)
        self.assertEqual(fetch.call_count, 1)


class TestParallelPassesTheTriggerAndTheLoader(TempFiles):
    def snapshot(self):
        folder = self.root / "OLD_CAP"
        folder.mkdir(exist_ok=True)
        log = folder / "trace.etl.log"
        log.write_text("\n".join(LOG_LINES) + "\n", encoding="utf-8")
        return {"case_nbr": "01038996", "domain": "wifi", "log_path": str(log), "etl_path": str(folder / "trace.etl"),
                "formal_archive": OLD, "attachment_list": CASE_01038996,
                "captures": [{"folder": "OLD_CAP", "etl_path": str(folder / "trace.etl"), "kind": "wifi"}]}

    def test_the_source_prefers_the_archive_nearest_the_trigger_and_loads_it_through_the_runner(self):
        loaded = []
        runner = SimpleNamespace(analyze_log_directed=lambda **kw: {}, _decode_capture=lambda c: "",
                                 prepare_archive_log=lambda name, snap: loaded.append((name, snap)) or {"error": "x"})
        source = _log_source_for(self.snapshot(), runner, TRIGGER)
        self.assertEqual(source.attachments[0]["name"], NEW)
        source.ensure_ready()
        self.assertEqual(loaded[0][0], NEW)
        self.assertEqual(loaded[0][1]["formal_archive"], OLD)

    def test_without_a_prepare_method_the_formal_log_is_simply_used(self):
        runner = SimpleNamespace(analyze_log_directed=lambda **kw: {}, _decode_capture=lambda c: "")
        source = _log_source_for(self.snapshot(), runner, TRIGGER)
        self.assertIn("Handsfree analyzed", source.ensure_ready())

    def test_run_parallel_ranks_against_the_time_of_the_comment_it_is_running_for(self):
        seen = {}
        runner = SimpleNamespace(analyze_log_directed=lambda **kw: {}, _decode_capture=lambda c: "",
                                 prepare_archive_log=lambda name, snap: {})
        comments = [["2026-11-23 08:14:52", "Agent", "New Case Attachment uploaded"],
                    [TRIGGER, "Agent", "Please help to check why the Wi-Fi didn't work"]]
        run_parallel("01038996", comments, "", object(), root=self.root / "inv", log_snapshot=self.snapshot(),
                     log_runner=runner, environ={"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1"},
                     runner=lambda text, root, log_source=None, **kw: seen.update(source=log_source)
                     or {"state": {"status": "COMPLETED"}})
        self.assertEqual([(row["name"], row["tier"]) for row in seen["source"].attachments], [(NEW, 0), (OLD, 2)])


if __name__ == "__main__":
    unittest.main()
