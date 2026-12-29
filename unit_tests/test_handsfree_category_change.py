"""A reviewer corrects the issue category of a first-response draft
(services/handsfree/recategorize.py, the two routes that serve it, and the
checklist pieces it relies on).

The queue is a real HandsfreeStore in a temp folder; the AI is a stand-in
that records what it was asked; nothing reaches the shared folder or the
Gather share.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from blueprints.handsfree.handsfree_routes import handsfree_bp
from configs import global_configs
from services import gather_service as gather
from services.handsfree import checklist, orchestrator as orch, recategorize
from services.handsfree.checklist import build_fills, llm_fill
from services.handsfree.composer import AI_MARKER, CHECKLIST_TAG, compose
from services.handsfree.queue import HandsfreeStore
from services.handsfree.runner import (ATTACHMENTS_LISTED, CaseAnalysis, _describe_attachments,
                                       _upload_names)
from unit_tests.base_test import BaseTestCase

ROUTES = "blueprints.handsfree.handsfree_routes"
RECAT = "services.handsfree.recategorize"

PRIVATE_NOTE = "INTERNAL ONLY: suspected firmware bug HSD-123"


class _Ai:
    """Stands in for the AI client: answers with `fills`, keeps the prompts."""

    def __init__(self, fills=None, error=None, on_call=None):
        self.fills, self.error, self.on_call = fills or {}, error, on_call
        self.prompts = []

    def chat(self, messages, system_content=""):
        self.prompts.append(messages[0]["content"])
        if self.on_call:
            self.on_call()
        if self.error:
            raise self.error
        return json.dumps({"fills": self.fills})


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="handsfree_category_"))
        self.store = HandsfreeStore(self.tmp / "handsfree")
        self.ai = _Ai()
        self._patches = [
            patch.object(orch, "_store", return_value=self.store),
            patch.object(gather, "_collection_enabled", return_value=False),
            patch.object(global_configs.app_config, "llm_helper", self.ai, create=True),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _analysis(self, mode="first_response", **more):
        fields = dict(
            case_nbr="01090001", case_id="500X", mode=mode,
            subject="Adapter shows a yellow bang",
            description="The Wi-Fi adapter shows a yellow bang in Device Manager.",
            clean_description=PRIVATE_NOTE,
            customer_history="We see it on 3 of 10 units.",
            issue_domain="Yellow Bang")
        fields.update(more)
        analysis = CaseAnalysis(**fields)
        analysis.checklist_fills = build_fills(analysis)
        return analysis

    def _draft(self, analysis=None, **record):
        analysis = analysis or self._analysis()
        text = compose(analysis)
        stored = analysis.to_dict()
        # what a real run leaves in the record besides the reply's own fields
        stored["incidents"] = [{"report": {"confidence_score": 70}}]
        stored["stages"] = [{"name": "fetch_case", "ok": True}]
        rec = self.store.enqueue(
            case_nbr=analysis.case_nbr, case_id="500X", subject=analysis.subject,
            draft_plain=text["plain"], draft_html=text["html"], confidence=None,
            mode=analysis.mode, analysis=stored)
        if record:
            rec = self.store.update(rec["draft_id"], **record)
        return rec


class TestTheReplyIsWrittenAgain(_StoreCase):
    def test_yellow_bang_corrected_to_a_tool(self):
        rec = self._draft()
        self.assertIn("treating this as a Yellow Bang issue", rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "OEM Tools", "DRTU", reviewer="Ann")

        self.assertTrue(res["ok"] and res["changed"] and res["text_changed"])
        text = res["draft"]["draft_plain"]
        self.assertIn("treating this as a OEM Tools issue", text)
        self.assertIn("=== Required Log (OEM Tools — DRTU) ===", text)
        self.assertIn("DRTU application log", text)
        self.assertIn("Ensure that DRTU is running with administrative privileges", text)
        self.assertNotIn("Yellow Bang", text)
        # still the same kind of comment for the approve-time duplicate scan
        self.assertIn(AI_MARKER, text)
        self.assertIn(CHECKLIST_TAG, text)
        self.assertEqual(res["from"], {"domain": "Yellow Bang", "subcategory": ""})
        self.assertEqual(res["to"], {"domain": "OEM Tools", "subcategory": "DRTU"})

    def test_the_record_says_what_was_corrected_and_by_whom(self):
        rec = self._draft()

        recategorize.change_category(rec["draft_id"], "OEM Tools", "DRTU", reviewer="Ann")

        saved = self.store.get(rec["draft_id"])
        self.assertEqual(saved["status"], "pending_review")
        self.assertEqual(saved["mode"], "first_response")
        analysis = saved["analysis"]
        self.assertEqual((analysis["issue_domain"], analysis["issue_subcategory"]), ("OEM Tools", "DRTU"))
        self.assertEqual(analysis["checklist_decision"]["domain"], "OEM Tools")
        self.assertEqual(analysis["checklist_decision"]["subcategory_rule"], "reviewer")
        decision = analysis["domain_decision"]
        self.assertEqual((decision["winner"], decision["winner_source"]), ("OEM Tools", "reviewer"))
        self.assertEqual(decision["candidates"][0]["source"], "reviewer")
        self.assertIn("DRTU application log (DrtuLog.txt)", decision["required_logs"])
        change = saved["category_change"]
        self.assertEqual(change["from"], {"domain": "Yellow Bang", "subcategory": ""})
        self.assertEqual(change["to"], {"domain": "OEM Tools", "subcategory": "DRTU"})
        self.assertEqual(change["by"], "Ann")
        self.assertEqual(saved["category_changes"], [change])
        # the parts of the run the reply is not written from are untouched
        self.assertEqual(analysis["incidents"], [{"report": {"confidence_score": 70}}])
        self.assertEqual(analysis["stages"], [{"name": "fetch_case", "ok": True}])

    def test_the_new_reply_is_what_beacon_suggested(self):
        """Usage tracking compares what posts with the suggestion: after a
        correction that is the reply for the right category."""
        rec = self._draft()

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        saved = self.store.get(rec["draft_id"])
        self.assertEqual(saved["suggested_plain"], res["draft"]["draft_plain"])
        self.assertEqual(saved["suggested_source"], "category_change")

    def test_a_second_correction_keeps_the_first_in_the_history(self):
        rec = self._draft()

        recategorize.change_category(rec["draft_id"], "WowLAN", reviewer="Ann")
        recategorize.change_category(rec["draft_id"], "Performance", reviewer="Bob")

        saved = self.store.get(rec["draft_id"])
        self.assertEqual([c["to"]["domain"] for c in saved["category_changes"]], ["WowLAN", "Performance"])
        self.assertEqual(saved["category_change"]["from"]["domain"], "WowLAN")
        sources = [c["source"] for c in saved["analysis"]["domain_decision"]["candidates"]]
        self.assertEqual(sources.count("reviewer"), 1)

    def test_a_tool_category_without_a_tool_asks_the_customer_which_one(self):
        rec = self._draft()

        res = recategorize.change_category(rec["draft_id"], "OEM Tools", "")

        self.assertEqual(res["to"], {"domain": "OEM Tools", "subcategory": ""})
        self.assertIn("Which OEM tool is the issue with (ANT / DRTU / CITU / NDT / GNNR)?",
                      res["draft"]["draft_plain"])
        self.assertEqual(res["draft"]["analysis"]["checklist_decision"]["subcategory_rule"], "ask")

    def test_no_sub_category_picked_takes_the_one_the_case_names(self):
        rec = self._draft(self._analysis(description="The yellow bang shows after running DRTU."))

        res = recategorize.change_category(rec["draft_id"], "OEM Tools", "")

        self.assertEqual(res["to"]["subcategory"], "DRTU")
        self.assertEqual(res["draft"]["analysis"]["checklist_decision"]["subcategory_rule"], "keyword:DRTU")

    def test_a_request_for_logs_keeps_its_request_and_gets_the_new_checklist(self):
        rec = self._draft(self._analysis(mode="request_logs"))
        self.assertIn("we could not find a WRT log archive attached to this case", rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "Performance")

        text = res["draft"]["draft_plain"]
        self.assertIn("we could not find a WRT log archive attached to this case", text)
        self.assertIn("=== Required Log (Performance) ===", text)
        self.assertNotIn("Yellow Bang", text)
        self.assertEqual(res["draft"]["mode"], "request_logs")

    def test_a_reply_without_the_checklist_keeps_its_text_and_records_the_category(self):
        """Later rounds of a case carry only their targeted ask."""
        rec = self._draft(self._analysis(mode="request_logs", first_response_done=True))

        res = recategorize.change_category(rec["draft_id"], "Performance")

        self.assertTrue(res["ok"] and res["changed"])
        self.assertFalse(res["text_changed"])
        self.assertEqual(res["draft"]["draft_plain"], rec["draft_plain"])
        self.assertEqual(res["draft"]["analysis"]["issue_domain"], "Performance")

    def test_the_saved_run_history_shows_the_corrected_category(self):
        live = {"saved_at": "2026-12-14T10:00:00", "events": [],
                "case_details": {"01090001": {"issue_domain": "Yellow Bang", "finished": True,
                                              "chosen_attachment": "logs.zip"}}}
        rec = self._draft(live=live)

        recategorize.change_category(rec["draft_id"], "WowLAN")

        details = self.store.get(rec["draft_id"])["live"]["case_details"]["01090001"]
        self.assertEqual(details["issue_domain"], "WowLAN")
        self.assertEqual(details["domain_decision"]["winner"], "WowLAN")
        self.assertEqual(details["checklist_decision"]["domain"], "WowLAN")
        self.assertEqual(details["chosen_attachment"], "logs.zip")

    def test_changing_the_category_alone_reports_nothing_for_usage_tracking(self):
        """A correction counts once its reply is posted, not while the
        reviewer is still trying categories."""
        rec = self._draft()

        with patch.object(orch, "_track_event") as track, \
                patch.object(gather, "_collection_enabled", return_value=True), \
                patch.object(gather, "record_handsfree_event") as written:
            recategorize.change_category(rec["draft_id"], "OEM Tools", "ANT",
                                         reviewer="Ann", via="beacon_page")

        track.assert_not_called()
        written.assert_not_called()


class TestTheLogRequestFollowsTheCategory(_StoreCase):
    """A BSOD reply asks for the crash dump, every other one for WRT logs."""
    DUMP = "To root-cause a BSOD we need the Windows crash dump"
    WRT = "we need the Intel wireless driver WRT logs"

    def _bsod_draft(self, uploads=(), **more):
        fields = dict(mode="request_logs", issue_domain="BSOD", log_request_reason="no_dump",
                      bsod={"dumps": []}, upload_names=list(uploads))
        fields.update(more)
        return self._draft(self._analysis(**fields))

    def _wrt_draft(self, uploads=(), **more):
        return self._draft(self._analysis(
            **dict(dict(mode="request_logs", upload_names=list(uploads)), **more)))

    def _refused(self, rec, domain, *words):
        before = self.store.get(rec["draft_id"])
        self.ai.prompts.clear()
        res = recategorize.change_category(rec["draft_id"], domain)
        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        for word in words + ("nothing was changed",):
            self.assertIn(word, res["error"])
        self.assertEqual(self.store.get(rec["draft_id"]), before)
        self.assertEqual(self.ai.prompts, [])

    def test_from_bsod_to_a_tool_asks_for_wrt_logs(self):
        rec = self._bsod_draft(uploads=["screenshot.png"])
        self.assertIn(self.DUMP, rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "OEM Tools", "DRTU")

        text = res["draft"]["draft_plain"]
        self.assertIn(self.WRT, text)
        self.assertIn("we could not find a WRT log archive attached to this case", text)
        self.assertIn("=== Required Log (OEM Tools — DRTU) ===", text)
        for word in ("BSOD", "crash dump", "MEMORY.DMP"):
            self.assertNotIn(word, text)
        analysis = res["draft"]["analysis"]
        self.assertEqual(analysis["log_request_reason"], "")
        self.assertEqual(analysis["checklist_decision"]["log_request_reason"], "")

    def test_from_yellow_bang_to_bsod_asks_for_the_dump(self):
        rec = self._wrt_draft(uploads=["screenshot.png"])
        self.assertIn(self.WRT, rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "BSOD")

        text = res["draft"]["draft_plain"]
        self.assertIn(self.DUMP, text)
        self.assertNotIn("WRT", text)
        self.assertEqual(res["draft"]["analysis"]["log_request_reason"], "no_dump")

    def test_a_log_of_another_time_is_no_dump(self):
        rec = self._wrt_draft(uploads=["SKU15_WRT.zip"], log_request_reason="log_not_covering",
                              chosen_attachment="SKU15_WRT.zip",
                              time_mismatch={"log_first": "10:00", "log_last": "11:00",
                                             "issue_times": ["12:00"]})

        res = recategorize.change_category(rec["draft_id"], "BSOD")

        self.assertIn(self.DUMP, res["draft"]["draft_plain"])

    def test_going_back_asks_again_for_what_the_analysis_asked(self):
        rec = self._wrt_draft(uploads=["WRT_log.zip"], log_request_reason="no_wrt_inside",
                              chosen_attachment="WRT_log.zip")
        for domain in ("BSOD", "WowLAN", "BSOD", "Yellow Bang"):
            res = recategorize.change_category(rec["draft_id"], domain)
            self.assertTrue(res["ok"], res.get("error"))

        self.assertEqual(res["draft"]["draft_plain"], rec["draft_plain"])
        self.assertEqual(res["draft"]["analysis"]["log_request_reason"], "no_wrt_inside")

    def test_a_dump_that_could_not_be_opened_is_asked_for_again_after_going_back(self):
        rec = self._bsod_draft(uploads=["MEMORY.zip"], log_request_reason="unreadable_archive",
                               chosen_attachment="MEMORY.zip")
        for domain in ("WowLAN", "BSOD"):
            res = recategorize.change_category(rec["draft_id"], domain)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertIn("RE-UPLOAD the log archive", res["draft"]["draft_plain"])

    def test_a_possible_dump_among_the_uploads_is_not_asked_for(self):
        for name in ("MEMORY.DMP", "SKU15.zip"):
            for mode in ("request_logs", "request_info"):
                with self.subTest(upload=name, mode=mode):
                    self._refused(self._wrt_draft(uploads=[name], mode=mode), "BSOD", name)

    def test_logs_found_in_an_archive_do_not_rule_out_a_dump_in_it(self):
        for reason, contents in (("no_wrt_inside", {"event_logs": 3}), ("log_not_covering", {"wifi_wpp": 1})):
            with self.subTest(reason=reason):
                self._refused(self._wrt_draft(uploads=["SKU15.zip"], chosen_attachment="SKU15.zip",
                                              log_request_reason=reason, archive_contents=contents),
                              "BSOD", "SKU15.zip")

    def test_a_log_archive_the_bsod_run_did_not_open_is_not_asked_for(self):
        self._refused(self._bsod_draft(uploads=["WRT_log.7z"]), "WowLAN", "WRT_log.7z")

    def test_a_bsod_draft_from_before_the_uploads_were_kept(self):
        # no pick by the case reader does not mean that nothing is attached
        for reader in ({}, {"attachment_name": ""}, {"attachment_name": "WRT_log.zip"}):
            with self.subTest(case_reader=reader):
                self._refused(self._bsod_draft(case_reader=reader, upload_names=None),
                              "WowLAN", "does not say which files")

    def test_the_run_keeps_the_name_of_every_upload(self):
        uploads = [[f"photo{n}.png", "url", ["", ""]] for n in range(40)] + [["MEMORY.DMP", "url"]]
        names = _upload_names(uploads)

        self.assertEqual((len(names), names[-1]), (41, "MEMORY.DMP"))
        self.assertEqual(len(_describe_attachments(uploads)), ATTACHMENTS_LISTED)
        self._refused(self._wrt_draft(uploads=names), "BSOD", "MEMORY.DMP")
        self._refused(self._bsod_draft(uploads=names[:40] + ["WRT_log.zip"]), "WowLAN", "WRT_log.zip")

    def test_an_older_draft_whose_upload_list_may_be_cut(self):
        def draft(count):
            listed = [{"name": f"photo{n}.png"} for n in range(count)]
            return self._draft(self._analysis(mode="request_logs", pick_decision={"archives": listed}))

        self._refused(draft(ATTACHMENTS_LISTED), "BSOD", "not all of them")

        rec = draft(ATTACHMENTS_LISTED - 1)
        res = recategorize.change_category(rec["draft_id"], "BSOD")
        self.assertIn(self.DUMP, res["draft"]["draft_plain"])

    def test_unknown_uploads_are_not_taken_for_none(self):
        for mode in ("request_logs", "request_info", "first_response"):
            with self.subTest(mode=mode):
                self._refused(self._draft(self._analysis(mode=mode)), "BSOD",
                              "does not say which files")

    def test_a_request_for_the_time_stays_on_a_bsod_without_a_dump(self):
        rec = self._wrt_draft(mode="request_info", missing_info=[{"item": "issue_time", "reason": ""}])

        res = recategorize.change_category(rec["draft_id"], "BSOD")

        text = res["draft"]["draft_plain"]
        self.assertEqual(res["draft"]["mode"], "request_info")
        self.assertIn("[ ] Kernel Dump", text)
        self.assertEqual(text.split("===")[0], rec["draft_plain"].split("===")[0])


class TestTheFailureTimeFollowsTheCategory(_StoreCase):
    """A crash dump gives the failure time of a BSOD, and of nothing else."""

    def _time(self, draft):
        return next(e for e in draft["analysis"]["checklist_fills"]["general_info"]
                    if "reproduction time" in e["item"].lower())

    def _bsod(self, **more):
        return self._draft(self._analysis(**dict(dict(
            issue_domain="BSOD", bsod_case=True, bsod={"dumps": ["MEMORY.zip"]},
            upload_names=["MEMORY.zip"]), **more)))

    def test_leaving_bsod_asks_for_the_time_again(self):
        rec = self._bsod()
        self.assertEqual(self._time(rec)["value"], checklist.DUMP_TIME_WAIVER)

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertFalse(self._time(res["draft"])["provided"])
        self.assertNotIn("crash dump", res["draft"]["draft_plain"])

        back = recategorize.change_category(rec["draft_id"], "BSOD")
        self.assertEqual(back["draft"]["draft_plain"], rec["draft_plain"])

    def test_a_time_the_customer_gave_is_kept(self):
        rec = self._bsod()
        stated = self.store.get(rec["draft_id"])["analysis"]
        self._time({"analysis": stated}).update(value="2026-12-01 10:15", source="case text")
        self.store.update(rec["draft_id"], analysis=stated)

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual(self._time(res["draft"])["value"], "2026-12-01 10:15")

    def test_the_hlk_waiver_follows_the_category(self):
        rec = self._draft(self._analysis(issue_domain="HLK", issue_time_exempt="HLK test failure"))
        self.assertTrue(self._time(rec)["value"].startswith(checklist.TIME_WAIVER_PREFIX))

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertFalse(self._time(res["draft"])["provided"])
        self.assertEqual(res["draft"]["analysis"]["issue_time_exempt"], "")

        back = recategorize.change_category(rec["draft_id"], "HLK")
        self.assertTrue(self._time(back["draft"])["value"].startswith(checklist.TIME_WAIVER_PREFIX))

    def test_a_first_response_corrected_to_bsod_ticks_the_attached_dump(self):
        rec = self._draft(self._analysis(upload_names=["WRT_log.zip", "MEMORY.DMP"]))

        res = recategorize.change_category(rec["draft_id"], "BSOD")

        self.assertIn("Y (included): MEMORY.DMP", res["draft"]["draft_plain"])
        self.assertEqual(self._time(res["draft"])["value"], checklist.DUMP_TIME_WAIVER)
        self.assertEqual(res["draft"]["analysis"]["bsod"], {})       # what the run did stays as it was

    def test_a_first_response_does_not_guess_what_an_archive_holds(self):
        for domain, rec in (("BSOD", self._draft(self._analysis(upload_names=["SKU15.zip"]))),
                            ("WowLAN", self._bsod(upload_names=["MEMORY.zip", "SKU15.zip"]))):
            with self.subTest(to=domain):
                res = recategorize.change_category(rec["draft_id"], domain)
                self.assertEqual((res["ok"], res["http_status"]), (False, 409))
                self.assertIn("SKU15.zip", res["error"])


class TestTheTimeAskFollowsTheCategory(_StoreCase):
    """The reply asks for the failure time only when the category needs one
    (PR #230 review): the case-info gaps follow the time waiver."""
    TIME_ASK = "the exact date and time (with timezone) when the issue occurred"
    DESC_ASK = "a clearer description of the issue"
    TIME = {"item": "issue_time", "reason": "no failure time stated anywhere in the case"}
    DESC = {"item": "issue_description", "reason": "unclear"}

    def _items(self, draft):
        return [m["item"] for m in draft["analysis"]["missing_info"]]

    def test_a_category_without_a_time_stops_asking_for_it(self):
        # A BSOD run without a dump asks for the dump, the info asks riding along.
        rec = self._draft(self._analysis(mode="request_logs", issue_domain="BSOD", bsod_case=True,
                                         log_request_reason="no_dump", bsod={"dumps": []},
                                         upload_names=[], missing_info=[self.TIME, self.DESC]))
        self.assertIn(self.TIME_ASK, rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "HLK")

        self.assertTrue(res["ok"], res.get("error"))
        text = res["draft"]["draft_plain"]
        self.assertNotIn(self.TIME_ASK, text)
        self.assertIn(self.DESC_ASK, text)
        self.assertIn("provided: not required — HLK test failure", text)
        self.assertEqual(self._items(res["draft"]), ["issue_description"])
        self.assertEqual([m["item"] for m in res["draft"]["analysis"]["missing_info_analysed"]],
                         ["issue_time", "issue_description"])

        back = recategorize.change_category(rec["draft_id"], "BSOD")
        self.assertEqual(back["draft"]["draft_plain"], rec["draft_plain"])
        self.assertEqual(self._items(back["draft"]), ["issue_time", "issue_description"])

    def test_a_request_for_the_time_is_not_rewritten_without_it(self):
        """A request_info draft is the run stopping to ask for the time: it
        never opened the logs (a missing description alone does not stop it)."""
        for missing in ([self.TIME], [self.TIME, self.DESC]):
            with self.subTest(missing=[m["item"] for m in missing]):
                rec = self._draft(self._analysis(mode="request_info", missing_info=missing))
                before = self.store.get(rec["draft_id"])
                self.ai.prompts.clear()

                res = recategorize.change_category(rec["draft_id"], "HLK")

                self.assertEqual((res["ok"], res["http_status"]), (False, 409))
                self.assertIn("Run the case again", res["error"])
                self.assertIn("nothing was changed", res["error"])
                self.assertEqual(self.store.get(rec["draft_id"]), before)
                self.assertEqual(self.ai.prompts, [])

    def test_a_request_for_the_time_stays_when_the_category_needs_one(self):
        rec = self._draft(self._analysis(mode="request_info", missing_info=[self.TIME]))

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn(self.TIME_ASK, res["draft"]["draft_plain"])
        self.assertEqual(res["draft"]["mode"], "request_info")

    def test_a_time_the_run_waived_is_asked_for_under_a_category_that_needs_it(self):
        from services.handsfree.runner import _issue_time_exempt
        reason = _issue_time_exempt("HLK")
        retracted = {"gaps": [{"item": "issue_time", "action": "retracted", "reason": reason}]}
        rec = self._draft(self._analysis(mode="request_logs", issue_domain="HLK",
                                         issue_time_exempt=reason, time_decision=retracted))
        self.assertNotIn(self.TIME_ASK, rec["draft_plain"])

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn(self.TIME_ASK, res["draft"]["draft_plain"])
        self.assertEqual(self._items(res["draft"]), ["issue_time"])

        back = recategorize.change_category(rec["draft_id"], "HLK")
        self.assertEqual(back["draft"]["draft_plain"], rec["draft_plain"])
        self.assertEqual(self._items(back["draft"]), [])

    def test_a_time_the_case_never_lacked_is_not_asked_for(self):
        rec = self._draft(self._analysis(mode="request_logs", issue_domain="HLK",
                                         issue_time_exempt="HLK test failure"))

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertNotIn(self.TIME_ASK, res["draft"]["draft_plain"])
        self.assertEqual(self._items(res["draft"]), [])


class TestTheCorrectionIsRecordedWhenTheReplyIsPosted(_StoreCase):
    """orchestrator._track_post is what every finished approval reports to
    (an IPS comment and an Outlook reply draft alike)."""

    def _posted(self, rec, ok=True):
        """Report the draft as the posting path would, with collection on."""
        saved = self.store.update(rec["draft_id"], status="posted" if ok else "post_failed",
                                  post_result={"ok": ok, "backend": "rest"})
        orch._approval.via = "beacon_page"
        with patch.object(gather, "_collection_enabled", return_value=True), \
                patch.object(gather, "record_handsfree_post"), \
                patch.object(orch, "_track_event") as track:
            orch._track_post(self.store, rec["draft_id"], ok=ok, rec=saved)
        return track

    def test_a_posted_reply_with_a_corrected_category_is_recorded(self):
        rec = self._draft()
        recategorize.change_category(rec["draft_id"], "OEM Tools", "ANT", reviewer="Ann")

        track = self._posted(rec)

        track.assert_called_once()
        self.assertEqual(track.call_args.args, ("category_changed",))
        sent = track.call_args.kwargs
        self.assertEqual((sent["draft_id"], sent["case_nbr"], sent["via"], sent["mode"]),
                         (rec["draft_id"], "01090001", "beacon_page", "first_response"))
        self.assertEqual((sent["from_domain"], sent["from_subcategory"]), ("Yellow Bang", ""))
        self.assertEqual((sent["to_domain"], sent["to_subcategory"]), ("OEM Tools", "ANT"))
        self.assertEqual((sent["reviewer_name"], sent["changes"]), ("Ann", 1))

    def test_several_changes_are_one_record_from_the_analysis_pick_to_what_posted(self):
        rec = self._draft()
        recategorize.change_category(rec["draft_id"], "WowLAN", reviewer="Ann")
        recategorize.change_category(rec["draft_id"], "OEM Tools", "DRTU", reviewer="Bob")

        track = self._posted(rec)

        track.assert_called_once()
        sent = track.call_args.kwargs
        self.assertEqual((sent["from_domain"], sent["to_domain"], sent["to_subcategory"]),
                         ("Yellow Bang", "OEM Tools", "DRTU"))
        self.assertEqual((sent["reviewer_name"], sent["changes"]), ("Bob", 2))

    def test_a_reviewer_who_went_back_to_the_analysis_pick_leaves_no_record(self):
        rec = self._draft()
        recategorize.change_category(rec["draft_id"], "WowLAN")
        recategorize.change_category(rec["draft_id"], "Yellow Bang")

        self._posted(rec).assert_not_called()

    def test_a_reply_posted_without_a_correction_leaves_no_record(self):
        self._posted(self._draft()).assert_not_called()

    def test_a_failed_post_leaves_no_record(self):
        rec = self._draft()
        recategorize.change_category(rec["draft_id"], "OEM Tools", "ANT")

        self._posted(rec, ok=False).assert_not_called()

    def test_approving_the_corrected_reply_records_it(self):
        """The whole way: correct the category, approve, the post reports it."""
        from unit_tests.test_handsfree_funnel import _FakeIps
        _FakeIps.outcome, _FakeIps.closed_cases = "ok", set()
        self.store.save_config({"dry_run": False, "post_backend": "auto"})
        rec = self._draft()
        recategorize.change_category(rec["draft_id"], "OEM Tools", "ANT", reviewer="Ann")
        events = []

        with patch.object(orch, "IpsClient", _FakeIps), \
                patch.object(orch, "_signed_in_identity",
                             return_value={"user_id": "005A", "name": "Ann", "email": "a@x"}), \
                patch.object(gather, "_collection_enabled", return_value=True), \
                patch.object(gather, "record_handsfree_post"), \
                patch.object(gather, "record_handsfree_event",
                             side_effect=lambda kind, **kw: events.append((kind, kw))):
            res = orch.approve_and_post(rec["draft_id"], visibility="internal", via="beacon_page")

        self.assertTrue(res["ok"], res.get("error"))
        changed = [kw for kind, kw in events if kind == "category_changed"]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["draft_id"], rec["draft_id"])
        self.assertEqual(changed[0]["via"], "beacon_page")
        self.assertEqual((changed[0]["details"]["from_domain"], changed[0]["details"]["to_domain"],
                          changed[0]["details"]["to_subcategory"]), ("Yellow Bang", "OEM Tools", "ANT"))

    def test_the_record_is_one_file_per_draft(self):
        """A draft posts once; the kind is written to the draft's single file."""
        self.assertIn("category_changed", gather.HANDSFREE_EVENT_KINDS)
        self.assertIn("category_changed", gather._HANDSFREE_ONCE_KINDS)


class TestWhatTheAiIsAskedAndWhatIsKept(_StoreCase):
    def test_the_ai_reads_only_what_the_customer_wrote(self):
        """The filled values post publicly: private notes stay out."""
        rec = self._draft()

        recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual(len(self.ai.prompts), 1)
        self.assertIn("We see it on 3 of 10 units.", self.ai.prompts[0])
        self.assertNotIn(PRIVATE_NOTE, self.ai.prompts[0])

    def test_general_answers_already_established_are_kept_and_not_asked_again(self):
        analysis = self._analysis()
        item = analysis.checklist_fills["general_info"][0]
        item.update(provided=True, value="3 of 10 units", source="case text")
        rec = self._draft(analysis)

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        kept = res["draft"]["analysis"]["checklist_fills"]["general_info"][0]
        self.assertEqual((kept["item"], kept["provided"], kept["value"], kept["source"]),
                         (item["item"], True, "3 of 10 units", "case text"))
        self.assertIn(f"[✓] {item['item']} — provided: 3 of 10 units", res["draft"]["draft_plain"])
        self.assertNotIn(item["item"], self.ai.prompts[0])

    def test_what_the_ai_finds_for_the_new_category_is_ticked(self):
        self.ai.fills = {"1": {"provided": True, "value": "collected on DUT-7"}}
        rec = self._draft()

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual(res["ai_fill"], "done")
        self.assertIn("provided: collected on DUT-7", res["draft"]["draft_plain"])

    def test_without_the_ai_the_reply_is_still_rewritten_and_says_so(self):
        for case, expected in (("failed", "failed"), ("missing", "no_ai")):
            with self.subTest(ai=case):
                rec = self._draft()
                self.ai.error = RuntimeError("AI gateway down") if case == "failed" else None
                helper = self.ai if case == "failed" else None
                with patch.object(global_configs.app_config, "llm_helper", helper, create=True):
                    res = recategorize.change_category(rec["draft_id"], "WowLAN")

                self.assertTrue(res["ok"])
                self.assertEqual(res["ai_fill"], expected)
                self.assertIn("=== Required Log (WowLAN) ===", res["draft"]["draft_plain"])
                self.assertEqual(res["draft"]["analysis"]["checklist_decision"]["ai_fill"], expected)


class TestWhatIsRefused(_StoreCase):
    def _unchanged(self, rec):
        saved = self.store.get(rec["draft_id"])
        self.assertEqual(saved["draft_plain"], rec["draft_plain"])
        self.assertEqual(saved["analysis"]["issue_domain"], "Yellow Bang")
        self.assertNotIn("category_change", saved)

    def test_an_unknown_draft(self):
        res = recategorize.change_category("01090001__nope", "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 404))

    def test_a_draft_that_is_not_a_first_response(self):
        rec = self._draft()
        self.store.update(rec["draft_id"], mode="full")

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 400))
        self.assertIn("not a first response", res["error"])
        self._unchanged(rec)
        self.assertEqual(self.ai.prompts, [])

    def test_a_posted_or_rejected_draft_keeps_its_text(self):
        for status in ("posted", "rejected"):
            with self.subTest(status=status):
                rec = self._draft()
                self.store.update(rec["draft_id"], status=status)

                res = recategorize.change_category(rec["draft_id"], "WowLAN")

                self.assertFalse(res["ok"])
                self.assertIn(f"already {status}", res["error"])
                self._unchanged(rec)

    def test_a_category_or_sub_category_the_checklist_does_not_have(self):
        rec = self._draft()
        for domain, sub, said in (("Tool", "", "unknown issue category: Tool"),
                                  ("", "", "unknown issue category: (none)"),
                                  ("OEM Tools", "Roaming", "OEM Tools has no sub-category 'Roaming'"),
                                  ("WowLAN", "DRTU", "WowLAN has no sub-category 'DRTU'")):
            with self.subTest(domain=domain, sub=sub):
                res = recategorize.change_category(rec["draft_id"], domain, sub)

                self.assertEqual((res["ok"], res["http_status"]), (False, 400))
                self.assertIn(said, res["error"])
        self._unchanged(rec)
        self.assertEqual(self.ai.prompts, [])

    def test_the_category_it_already_has_changes_nothing(self):
        rec = self._draft()

        res = recategorize.change_category(rec["draft_id"], "Yellow Bang", "")

        self.assertEqual((res["ok"], res["changed"], res["text_changed"]), (True, False, False))
        self.assertEqual(self.store.get(rec["draft_id"])["updated_at"], rec["updated_at"])
        self.assertEqual(self.ai.prompts, [])

    def test_a_draft_posted_while_it_was_being_rewritten_keeps_what_went_out(self):
        rec = self._draft()
        self.ai.on_call = lambda: self.store.update(rec["draft_id"], status="posted")

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        self.assertIn("nothing was changed", res["error"])
        self.assertEqual(res["draft"]["status"], "posted")
        self._unchanged(rec)

    def test_a_draft_edited_meanwhile_keeps_the_edit(self):
        rec = self._draft()
        edited = rec["draft_plain"] + "\nP.S. please call me.\n"

        def colleague_saves():
            # within the same second: updated_at does not show the change
            with patch("services.handsfree.queue._now_iso", return_value=rec["updated_at"]):
                self.store.update(rec["draft_id"], draft_plain=edited)
        self.ai.on_call = colleague_saves

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        self.assertIn("changed by someone else", res["error"])
        self.assertEqual(self.store.get(rec["draft_id"])["draft_plain"], edited)

    def test_an_edit_saved_at_the_last_moment_is_not_overwritten(self):
        # Save edits does not take the case claim: here it lands after the
        # rewrite took the claim, right before it writes.
        rec = self._draft()
        edited = rec["draft_plain"] + "\nP.S. please call me.\n"
        real_claim = self.store.claim_case

        def claim_then_edit(*args):
            holder = real_claim(*args)
            self.store.update(rec["draft_id"], draft_plain=edited)
            return holder
        with patch.object(self.store, "claim_case", side_effect=claim_then_edit):
            res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        self.assertEqual(self.store.get(rec["draft_id"])["draft_plain"], edited)

    def test_a_draft_locked_by_another_pc_is_not_rewritten(self):
        rec = self._draft()
        lock = self.store.queue_dir / f"{rec['draft_id']}.json.lock"
        lock.touch()

        with patch("services.handsfree.queue.SHARED_LOCK_WAIT_S", 0.2):
            res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        self.assertIn("nothing was changed", res["error"])
        self._unchanged(rec)
        self.assertIsNone(self.store.claim_case("01090001", "Bob (bob@pc)"))

    def test_while_a_colleague_is_posting_to_the_case(self):
        rec = self._draft()
        self.assertIsNone(self.store.claim_case("01090001", "Bob (bob@pc)"))

        res = recategorize.change_category(rec["draft_id"], "WowLAN")

        self.assertEqual((res["ok"], res["http_status"]), (False, 409))
        self.assertIn("Bob (bob@pc) is posting to case 01090001", res["error"])
        self._unchanged(rec)

    def test_while_an_outlook_reply_is_being_saved(self):
        """The draft is marked posted after Outlook saved the reply: its text
        must still be the one that was saved."""
        self.store.save_config({"dry_run": False})
        rec = self._draft(email={"entry_id": "E1", "store_id": "S", "subject": "IPS 01090001",
                                 "sender_name": "Cust"})
        during = {}

        class _Outlook:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def save_reply_draft(self, email, html, **kw):
                during["html"] = html
                during["rewrite"] = recategorize.change_category(rec["draft_id"], "WowLAN")
                return {"entry_id": "R1", "to": "cust@example.com", "subject": "RE: IPS 01090001"}

        with patch("services.handsfree.outlook_source.Outlook", _Outlook), \
                patch("services.handsfree.local_settings.effective_config",
                      return_value=self.store.load_config()):
            res = orch.approve_and_post(rec["draft_id"], via="beacon_page")

        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual((during["rewrite"]["ok"], during["rewrite"]["http_status"]), (False, 409))
        self.assertIn("Yellow Bang", during["html"])
        self.assertEqual(self.store.get(rec["draft_id"])["status"], "posted")
        self._unchanged(rec)
        self.assertIsNone(self.store.claim_case("01090001", "Bob (bob@pc)"))

    def test_an_outlook_reply_waits_for_a_rewrite_on_another_pc(self):
        self.store.save_config({"dry_run": False})
        rec = self._draft(email={"entry_id": "E1", "store_id": "S", "subject": "IPS 01090001"})
        self.assertIsNone(self.store.claim_case("01090001", "bob@pc"))

        with patch("services.handsfree.outlook_source.Outlook") as outlook:
            res = orch.approve_and_post(rec["draft_id"], via="beacon_page")

        self.assertFalse(res["ok"])
        self.assertIn("bob@pc", res["error"])
        outlook.assert_not_called()
        self.assertEqual(self.store.get(rec["draft_id"])["status"], "pending_review")

    def test_the_posting_claim_is_given_back(self):
        rec = self._draft()

        for domain in ("WowLAN", "Yellow Bang"):       # a change, then one more
            self.assertTrue(recategorize.change_category(rec["draft_id"], domain)["ok"])

        self.assertIsNone(self.store.claim_case("01090001", "Bob (bob@pc)"))


class TestATextFromBeforeTheRewriteIsRefused(_StoreCase):
    """A page that still shows the reply for the old category (opened on
    another PC, or the answer to the rewrite was lost)."""

    def setUp(self):
        super().setUp()
        self.store.save_config({"dry_run": False, "post_backend": "auto"})
        self.old = self._draft()
        res = recategorize.change_category(self.old["draft_id"], "WowLAN", reviewer="Ann")
        self.new = res["draft"]["draft_plain"]
        app = Flask(__name__)
        app.register_blueprint(handsfree_bp)
        self.client = app.test_client()

    def _approve(self, **kw):
        from unit_tests.test_handsfree_funnel import _FakeIps
        _FakeIps.outcome, _FakeIps.closed_cases = "ok", set()
        with patch.object(orch, "IpsClient", _FakeIps), \
                patch.object(orch, "_signed_in_identity", return_value={"name": "Bob"}):
            return orch.approve_and_post(self.old["draft_id"], visibility="internal", **kw)

    def _save(self, **body):
        with patch(f"{ROUTES}._store", return_value=self.store):
            return self.client.put(f"/handsfree/queue/{self.old['draft_id']}", json=body)

    def test_it_is_not_posted(self):
        res = self._approve(edited_plain=self.old["draft_plain"], seen_category_changes=0)

        self.assertFalse(res["ok"])
        self.assertIn("rewritten for WowLAN by Ann", res["error"])
        saved = self.store.get(self.old["draft_id"])
        self.assertEqual((saved["status"], saved["draft_plain"]), ("pending_review", self.new))

    def test_the_current_text_is_posted(self):
        res = self._approve(edited_plain=self.new, seen_category_changes=1)

        self.assertTrue(res["ok"], res.get("error"))

    def test_it_is_not_saved(self):
        answer = self._save(draft_plain=self.old["draft_plain"], category_changes=0)

        self.assertEqual(answer.status_code, 409)
        self.assertIn("open the draft again", answer.get_json()["error"])
        self.assertEqual(self.store.get(self.old["draft_id"])["draft_plain"], self.new)

    def test_the_current_text_is_saved(self):
        answer = self._save(draft_plain=self.new + "\nP.S.", category_changes=1)

        self.assertEqual(answer.status_code, 200)
        self.assertIn("P.S.", self.store.get(self.old["draft_id"])["draft_plain"])

    def test_a_caller_that_does_not_say_what_it_saw_works_as_before(self):
        self.assertEqual(self._save(draft_plain="my text").status_code, 200)
        self.assertTrue(self._approve(edited_plain="my text")["ok"])

    def test_an_unknown_draft_is_not_found(self):
        with patch(f"{ROUTES}._store", return_value=self.store):
            answer = self.client.put("/handsfree/queue/nope", json={"draft_plain": "x", "category_changes": 0})
        self.assertEqual(answer.status_code, 404)

    def test_the_route_passes_on_what_the_page_saw(self):
        with patch(f"{ROUTES}.orchestrator") as mock_orch:
            mock_orch.approve_and_post.return_value = {"ok": True}
            for sent, expected in ((2, {"seen_category_changes": 2}), (None, {}), ("2", {}), (True, {})):
                self.client.post("/handsfree/queue/d-1/approve",
                                 json={"draft_plain": "t", "category_changes": sent})
                mock_orch.approve_and_post.assert_called_with(
                    "d-1", edited_plain="t", visibility=None, **expected)


class TestDraftUpdatesAreTransactions(_StoreCase):
    def test_an_update_waits_for_the_one_in_progress(self):
        # PCs share only the files: the lock file alone orders their updates.
        import threading
        from services.handsfree import queue as q
        rec = self._draft()
        path = self.store.queue_dir / f"{rec['draft_id']}.json"
        done = threading.Event()

        def other_pc():
            self.store.update(rec["draft_id"], draft_plain="edited")
            done.set()
        with q.shared_file_lock(path):
            t = threading.Thread(target=other_pc)
            t.start()
            self.assertFalse(done.wait(0.5))
            self.assertEqual(self.store.get(rec["draft_id"])["draft_plain"], rec["draft_plain"])
        t.join(10)

        self.assertEqual(self.store.get(rec["draft_id"])["draft_plain"], "edited")
        self.assertEqual(list(self.store.queue_dir.glob("*.lock")), [])

    def test_the_record_of_a_post_is_written_even_when_the_lock_stays_held(self):
        rec = self._draft()
        (self.store.queue_dir / f"{rec['draft_id']}.json.lock").touch()

        with patch("services.handsfree.queue.SHARED_LOCK_WAIT_S", 0.2):
            saved = self.store.update(rec["draft_id"], status="posted")

        self.assertEqual(saved["status"], "posted")
        self.assertEqual(self.store.get(rec["draft_id"])["status"], "posted")

    def test_a_changed_draft_is_returned_and_left_alone(self):
        rec = self._draft()
        self.store.update(rec["draft_id"], draft_plain="edited")

        written, now = self.store.update_if_unchanged(rec["draft_id"], rec, draft_plain="mine")

        self.assertEqual((written, now["draft_plain"]), (False, "edited"))
        self.assertEqual(self.store.get(rec["draft_id"])["draft_plain"], "edited")

    def test_an_unknown_draft_is_not_created(self):
        self.assertIsNone(self.store.update("nope", draft_plain="x"))
        self.assertEqual(self.store.update_if_unchanged("nope", {}, draft_plain="x"), (False, None))
        self.assertEqual(list(self.store.queue_dir.iterdir()), [])


class TestABluetoothDraftUsesTheBluetoothChecklist(_StoreCase):
    def _bt_draft(self):
        return self._draft(self._analysis(
            wifi_or_bt="bt", subject="Headset audio drops",
            description="The Bluetooth headset audio drops every few minutes.",
            issue_domain="Connection"))

    def test_a_bluetooth_category_is_accepted_and_written_from_the_bt_checklist(self):
        rec = self._bt_draft()

        res = recategorize.change_category(rec["draft_id"], "Audio", "Lag", reviewer="Ann")

        self.assertTrue(res["ok"] and res["changed"])
        self.assertIn("=== Required Log (Audio — Lag) ===", res["draft"]["draft_plain"])
        self.assertIn("WRT log (Preset = Hamal)",
                      res["draft"]["analysis"]["domain_decision"]["required_logs"])

    def test_a_wifi_only_category_is_refused_on_a_bluetooth_draft(self):
        rec = self._bt_draft()

        res = recategorize.change_category(rec["draft_id"], "WowLAN", reviewer="Ann")

        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "unknown issue category: WowLAN")


class TestChecklistPieces(unittest.TestCase):
    def _fills(self):
        return {"general_info": [{"item": "What is the reproduction rate?", "example": "",
                                  "provided": False, "value": ""}],
                "required_log": [], "required_info": []}

    def test_llm_fill_says_how_the_pass_went(self):
        self.assertEqual(llm_fill(_Ai(), self._fills(), "text"), "done")
        self.assertEqual(llm_fill(None, self._fills(), "text"), "no_ai")
        self.assertEqual(llm_fill(_Ai(error=RuntimeError("down")), self._fills(), "text"), "failed")
        answered = self._fills()
        answered["general_info"][0].update(provided=True, value="3/10")
        self.assertEqual(llm_fill(_Ai(), answered, "text"), "nothing_to_fill")

    def test_build_fills_without_an_earlier_fill_is_what_it_always_was(self):
        analysis = CaseAnalysis(case_nbr="01090002", issue_domain="WowLAN", subject="s")

        fills = build_fills(analysis)

        self.assertTrue(all(not e["provided"] for e in fills["general_info"]))
        self.assertEqual(analysis.checklist_decision["ai_fill"], "no_ai")

    def test_only_answered_general_items_are_carried_over(self):
        analysis = CaseAnalysis(case_nbr="01090002", issue_domain="WowLAN", subject="s")
        general = checklist.load_checklist()["general_info"]
        earlier = {"general_info": [
            dict(general[0], provided=True, value="3/10", source="case text"),
            dict(general[1], provided=False, value="", source="locked"),
            {"item": "an item this checklist does not have", "provided": True, "value": "x"}],
            "required_log": [{"item": "WPP driver log", "provided": True, "value": "old.zip"}]}

        fills = build_fills(analysis, general_from=earlier)

        self.assertEqual((fills["general_info"][0]["provided"], fills["general_info"][0]["value"]),
                         (True, "3/10"))
        self.assertFalse(fills["general_info"][1]["provided"])
        self.assertEqual(len(fills["general_info"]), len(general))
        # the old category's log answers are not general answers
        self.assertTrue(all(not e["provided"] for e in fills["required_log"]))


class TestCategoryRoutes(BaseTestCase):
    blueprint = handsfree_bp

    def test_the_page_gets_the_categories_of_the_checklist(self):
        resp = self.client.get("/handsfree/categories")

        self.assertEqual(resp.status_code, 200)
        cats = resp.get_json()["categories"]
        self.assertEqual([c["name"] for c in cats], checklist.domain_names())
        tools = next(c for c in cats if c["name"] == "OEM Tools")
        self.assertTrue(tools["ask"])
        self.assertEqual([s["name"] for s in tools["subcategories"]],
                         ["ANT", "DRTU", "CITU", "NDT", "GNNR"])
        yellow = next(c for c in cats if c["name"] == "Yellow Bang")
        self.assertEqual((yellow["ask"], yellow["subcategories"]), (False, []))
        self.assertTrue(yellow["description"])

    def test_a_bluetooth_draft_gets_the_bluetooth_categories(self):
        resp = self.client.get("/handsfree/categories?radio=bt")

        self.assertEqual(resp.status_code, 200)
        names = [c["name"] for c in resp.get_json()["categories"]]
        self.assertEqual(names, checklist.domain_names("bt"))
        self.assertIn("Audio", names)
        self.assertNotIn("OEM Tools", names)

    @patch(f"{ROUTES}._signed_in_name", return_value="Ann Reviewer")
    @patch(f"{RECAT}.change_category")
    def test_a_change_goes_to_the_service_under_the_reviewers_name(self, mock_change, _name):
        mock_change.return_value = {"ok": True, "changed": True, "draft": {"draft_id": "d-1"}}

        resp = self.client.post("/handsfree/queue/d-1/category",
                                json={"domain": "OEM Tools", "subcategory": "DRTU", "via": "beacon_page"})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True, "changed": True, "draft": {"draft_id": "d-1"}})
        mock_change.assert_called_once_with("d-1", "OEM Tools", "DRTU",
                                            reviewer="Ann Reviewer", via="beacon_page")

    @patch(f"{ROUTES}._windows_user", return_value="ann@PC-7")
    @patch(f"{ROUTES}._signed_in_name", return_value="")
    @patch(f"{RECAT}.change_category")
    def test_without_an_ips_sign_in_the_windows_user_is_named(self, mock_change, _name, _user):
        mock_change.return_value = {"ok": True, "changed": False}

        self.client.post("/handsfree/queue/d-1/category", json={"domain": "WowLAN"})

        mock_change.assert_called_once_with("d-1", "WowLAN", "", reviewer="ann@PC-7", via="api")

    @patch(f"{ROUTES}._signed_in_name", return_value="Ann Reviewer")
    @patch(f"{RECAT}.change_category")
    def test_a_refusal_keeps_its_status_and_reason(self, mock_change, _name):
        for status in (400, 404, 409):
            with self.subTest(status=status):
                mock_change.return_value = {"ok": False, "error": "no", "http_status": status}

                resp = self.client.post("/handsfree/queue/d-1/category", json={"domain": "WowLAN"})

                self.assertEqual(resp.status_code, status)
                self.assertEqual(resp.get_json(), {"ok": False, "error": "no"})

    @patch(f"{RECAT}.change_category")
    def test_a_page_of_another_site_cannot_change_a_category(self, mock_change):
        resp = self.client.post("/handsfree/queue/d-1/category", json={"domain": "WowLAN"},
                                headers={"Origin": "https://evil.example"})

        self.assertEqual(resp.status_code, 403)
        mock_change.assert_not_called()

    def test_the_category_cannot_be_changed_with_a_get(self):
        self.assertEqual(self.client.get("/handsfree/queue/d-1/category").status_code, 405)


if __name__ == "__main__":
    unittest.main()
