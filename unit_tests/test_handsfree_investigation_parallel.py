import json
import tempfile
import unittest
from pathlib import Path

from services.handsfree.investigation_parallel import (
    DIR_ENV, PARALLEL_ENV, investigation_root, load_replay, parallel_enabled, run_parallel, save_replay,
    start_parallel,
)
from services.handsfree.investigation_store import InvestigationStore
from unit_tests.test_handsfree_investigation_demo import fake_llm

CUSTOMER_1 = ["2026-11-30 09:00", "Customer", "Wi-Fi fails on channel 100 after resume"]
INTEL_1 = ["2026-11-30 10:00", "Agent", "Which driver version are you running?"]
CUSTOMER_2 = ["2026-12-01 08:00", "Customer", "Driver version is 23.40.0.4"]
ASK_CUSTOMER = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No log supplied",
                           "missing_information": ["Failure log"], "next_step": "Request the failure log"})


def classifier():
    return fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))


class TestParallel(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.messages = []

    def run_case(self, comments, **kwargs):
        return run_parallel("01090001", comments, "Wi-Fi 6E laptop", classifier(), root=self.root,
                            progress=self.messages.append, ask_investigation=lambda prompt: ASK_CUSTOMER, **kwargs)

    def test_switch_and_folder_defaults(self):
        for environ in ({}, {PARALLEL_ENV: ""}, {PARALLEL_ENV: "0"}):
            self.assertFalse(parallel_enabled(environ))
            self.assertIsNone(start_parallel("01090001", [CUSTOMER_1], "", object(), environ=environ))
        self.assertTrue(parallel_enabled({PARALLEL_ENV: "1"}))
        self.assertEqual(investigation_root({DIR_ENV: "X:/inv"}), Path("X:/inv"))
        self.assertNotIn("Handsfree", str(investigation_root({})))      # never the shared folder by default

    def test_a_new_customer_comment_runs_the_agents_and_saves_a_case_under_the_real_case_number(self):
        decision = self.run_case([CUSTOMER_1, INTEL_1])
        self.assertEqual(decision.kind, "NEW_CASE")
        state = InvestigationStore(self.root).load("01090001")
        self.assertEqual(state.customer_input.text, CUSTOMER_1[2])
        self.assertEqual(state.customer_input.comment_id, decision.comment.comment_id)
        self.assertEqual(state.source_snapshot, decision.source_snapshot)
        self.assertEqual(state.status, "WAITING_CUSTOMER")
        self.assertIn("finished as WAITING_CUSTOMER", self.messages[-1])

    def test_a_run_saves_its_step_events_and_final_result_for_replay(self):
        def runner(text, root, *, progress, **kw):
            progress({"role": "ORCHESTRATOR", "phase": "started", "message": "Classifying"})
            progress({"role": "ORCHESTRATOR", "phase": "completed", "message": "Question"})
            return {"reviewer_draft": "Internal answer", "final_route": "QUESTION",
                   "state": {"status": "COMPLETED", "usage_calls": []}}
        self.run_case([CUSTOMER_1], runner=runner)
        events, result = load_replay(self.root, "01090001")
        self.assertEqual([event["phase"] for event in events], ["started", "completed"])
        self.assertEqual(result["state"]["status"], "COMPLETED")

    def test_events_are_still_saved_when_the_run_raises(self):
        def runner(text, root, *, progress, **kw):
            progress({"role": "ORCHESTRATOR", "phase": "started", "message": "x"})
            raise RuntimeError("boom")
        self.run_case([CUSTOMER_1], runner=runner)
        events, result = load_replay(self.root, "01090001")
        self.assertEqual(len(events), 1)
        self.assertIsNone(result)

    def test_a_run_that_stops_before_any_result_keeps_the_reason_for_the_replay_page(self):
        from services.handsfree.investigation_controller import InvalidTransition
        from services.handsfree.investigation_parallel import replay_error

        def refused(text, root, **kw):
            raise InvalidTransition("only a case waiting for the customer can take a new comment")
        self.run_case([CUSTOMER_1], runner=refused)
        self.assertEqual(replay_error(self.root, "01090001"),
                         "InvalidTransition: only a case waiting for the customer can take a new comment")
        self.assertIn("stopped (InvalidTransition: only a case waiting", self.messages[-1])

    def test_an_unexpected_error_is_named_by_type_only_never_by_its_message(self):
        from services.handsfree.investigation_parallel import replay_error

        def leaking(text, root, **kw):
            raise RuntimeError("401 for https://gateway.invalid with token sk-secret-123")
        self.run_case([CUSTOMER_1], runner=leaking)
        self.assertEqual(replay_error(self.root, "01090001"), "RuntimeError")
        self.assertNotIn("sk-secret-123", " ".join(self.messages))
        self.assertEqual(replay_error(self.root, "NOSUCHCASE"), "")

    def test_a_validation_or_parse_error_never_quotes_what_it_rejected(self):
        import json as json_module
        from pydantic import BaseModel, ValidationError
        from services.handsfree.investigation_controller import InvalidTransition
        from services.handsfree.investigation_parallel import describe_failure
        from services.handsfree.investigation_store import InvalidInvestigationState, InvestigationConflict

        class Model(BaseModel):
            number: int

        try:
            Model(number="SECRET customer text")
        except ValidationError as error:
            self.assertEqual(describe_failure(error), "ValidationError")
        try:
            json_module.loads("{SECRET model output")
        except json_module.JSONDecodeError as error:
            self.assertEqual(describe_failure(error), "JSONDecodeError")
        self.assertEqual(describe_failure(ValueError("invalid literal: 'SECRET'")), "ValueError")
        self.assertEqual(describe_failure(RuntimeError("token sk-secret")), "RuntimeError")
        for ours in (InvalidTransition, InvalidInvestigationState, InvestigationConflict):
            self.assertEqual(describe_failure(ours("the case is busy  \n now")), f"{ours.__name__}: the case is busy now")

    # ------------------------------------------------------------------ several customer comments at once
    def batch_runner(self, calls, fail_on=()):
        def runner(text, root, *, progress, resume, trigger, case_id, log_source=None, history=None, **kw):
            from unit_tests.test_handsfree_investigation_store import make_state
            store = InvestigationStore(root)                    # what the real run leaves behind: the handled comments
            state = store.load(case_id)
            if state is None:
                store.save(make_state().model_copy(update={"case_id": case_id, "customer_input": trigger}),
                           expected_revision=None)
            else:
                store.save(state.model_copy(update={"previous_inputs": [*state.previous_inputs, state.customer_input],
                                                    "customer_input": trigger, "revision": state.revision + 1}),
                           expected_revision=state.revision)
            calls.append({"text": text, "resume": resume, "trigger": trigger, "history": history,
                          "pinned": getattr(log_source, "pinned_archive", None)})
            progress({"role": "ORCHESTRATOR", "phase": "started", "message": f"run {len(calls)}"})
            if len(calls) in fail_on:
                raise RuntimeError("boom sk-secret")
            return {"customer_reply": f"Answer {len(calls)}", "reviewer_draft": f"draft {len(calls)}",
                    "final_route": "DEBUG", "state": {"status": "COMPLETED", "usage_calls": []}}
        return runner

    BATCH = [["2026-12-14T09:00:00", "Customer", "log1.zip"],
             ["2026-12-14T09:01:00", "Customer", "Please help analyze why Wi-Fi disconnected in log1"],
             ["2026-12-14T09:10:00", "Customer", "log2.zip"],
             ["2026-12-14T09:11:00", "Customer", "Please check whether Wi-Fi has any problem in log2"]]
    SNAPSHOT = {"attachment_list": [["log1.zip", "", ["2026-12-14T09:00:05", ""]],
                                    ["log2.zip", "", ["2026-12-14T09:10:05", ""]]]}

    def run_batch(self, calls, **kwargs):
        from types import SimpleNamespace
        kwargs.setdefault("since", "2026-12-14T00:00:00")
        return self.run_case(self.BATCH, runner=self.batch_runner(calls, kwargs.pop("fail_on", ())),
                             log_snapshot=self.SNAPSHOT, log_runner=SimpleNamespace(prepare_archive_log=lambda *a, **k: {}),
                             **kwargs)

    def test_selected_middle_range_runs_in_isolation_and_keeps_earlier_history(self):
        from services.handsfree.investigation_parallel import read_selection, selection_root, set_selection
        from unit_tests.test_handsfree_investigation_store import make_state
        original = make_state("01090001")
        InvestigationStore(self.root).save(original, expected_revision=None)
        set_selection(self.root, "01090001", "2026-12-14T09:10:00", "2026-12-14T09:11:00")
        calls = []

        self.run_batch(calls)

        self.assertEqual([call["text"] for call in calls], [self.BATCH[3][2]])
        self.assertTrue(any(self.BATCH[1][2] in item for item in calls[0]["history"]))
        self.assertEqual(InvestigationStore(self.root).load("01090001"), original)
        isolated = selection_root(self.root, "01090001", read_selection(self.root, "01090001"))
        self.assertIsNotNone(InvestigationStore(isolated).load("01090001"))
        self.assertIsNotNone(load_replay(isolated, "01090001")[1])
        self.assertIsNone(load_replay(self.root, "01090001")[1])

    def test_selected_range_rejects_changes_while_case_is_claimed(self):
        from services.handsfree.investigation_parallel import set_selection
        store = InvestigationStore(self.root)
        self.assertIsNone(store.claim("01090001", "other-worker"))
        self.assertTrue(set_selection(self.root, "01090001", "2026-12-14T09:00:00")["busy"])

    def test_each_request_runs_in_order_with_its_own_log_and_only_the_first_starts_the_case(self):
        calls = []
        self.run_batch(calls)
        self.assertEqual([c["text"] for c in calls], [self.BATCH[1][2], self.BATCH[3][2]])
        self.assertEqual([c["resume"] for c in calls], [False, True])
        self.assertEqual([c["pinned"] for c in calls], ["log1.zip", "log2.zip"])
        self.assertEqual([c["trigger"].comment_id.split("#")[0] for c in calls],
                         ["2026-12-14T09:01:00", "2026-12-14T09:11:00"])

    def test_a_request_does_not_see_comments_written_after_it(self):
        calls = []
        self.run_batch(calls)
        self.assertFalse(any("log2" in line for line in calls[0]["history"]))
        self.assertTrue(any("log1.zip" in line for line in calls[1]["history"]))

    def test_one_combined_reply_and_a_batch_record_are_saved(self):
        calls = []
        self.run_batch(calls)
        events, result = load_replay(self.root, "01090001")
        combined = result["combined_customer_reply"]
        self.assertLess(combined.index("Answer 1"), combined.index("Answer 2"))
        self.assertIn("Please help analyze why Wi-Fi disconnected in log1", combined)
        self.assertEqual([item["archive"] for item in result["batch"]], ["log1.zip", "log2.zip"])
        self.assertEqual([item["status"] for item in result["batch"]], ["COMPLETED", "COMPLETED"])
        self.assertTrue(any(event.get("step") == "BATCH_REQUEST" for event in events))

    def test_a_request_that_dies_midway_does_not_stop_the_next_one_from_taking_its_comment(self):
        from unit_tests.test_handsfree_investigation_store import make_state
        calls = []

        def runner(text, root, *, progress, resume, trigger, case_id, **kw):
            calls.append(text)
            store = InvestigationStore(root)
            state = store.load(case_id)
            if state is None:                                          # the first request leaves a half-done case
                store.save(make_state().model_copy(update={"case_id": case_id, "customer_input": trigger,
                                                           "status": "INVESTIGATING"}), expected_revision=None)
                raise RuntimeError("the model service went away")
            self.assertTrue(resume)
            self.assertEqual(state.status, "BLOCKED")                  # closed, so the next comment can resume it
            return {"state": {"status": "COMPLETED", "usage_calls": []}, "final_route": "DEBUG", "customer_reply": "ok"}

        self.run_case(self.BATCH, runner=runner, since="2026-12-14T00:00:00", environ={})
        _events, result = load_replay(self.root, "01090001")
        self.assertEqual([item["status"] for item in result["batch"]], ["FAILED", "COMPLETED"])
        self.assertEqual(len(calls), 2)

    def test_a_clock_only_log_is_aligned_even_though_it_has_no_time_range(self):
        import os
        import tempfile as tmp
        from types import SimpleNamespace
        from services.handsfree.investigation_parallel import _log_source_for
        from unit_tests.test_handsfree_investigation_narrowing import clock_lines
        handle = tmp.NamedTemporaryFile("w", suffix=".LOG", delete=False, encoding="utf-8")
        handle.write("\n".join(clock_lines()) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        runner = SimpleNamespace(prepare_archive_log=lambda *a, **k: {},
                                 _align_issue_time=lambda raw, path, first, last: None)
        source = _log_source_for({"attachment_list": [["WiFiLog_miracast.LOG", "", ["2026-12-14T08:57:03", ""]]]},
                                 runner)
        placed = source.align_time("16:57:03", handle.name)
        self.assertTrue(placed and placed["inside"])

    def test_start_parallel_can_prepare_the_comments_first_and_survives_a_failing_preparation(self):
        from unittest.mock import patch
        seen = []
        env = {PARALLEL_ENV: "1", DIR_ENV: str(self.root)}
        extra = ["2026-12-14T09:00:00", "Customer", "[Images embedded in the comment] 1) x"]
        with patch("services.handsfree.investigation_parallel.run_parallel",
                   side_effect=lambda case, comments, *a, **k: seen.append(list(comments))):
            start_parallel("01090001", [CUSTOMER_1], "d", object(), environ=env,
                           prepare_comments=lambda rows: [*rows, extra]).join(5)
            start_parallel("01090001", [CUSTOMER_1], "d", object(), environ=env,
                           prepare_comments=lambda rows: 1 / 0).join(5)
        self.assertEqual(seen[0], [CUSTOMER_1, extra])
        self.assertEqual(seen[1], [CUSTOMER_1])

    def test_comments_up_to_the_purge_time_are_not_seen_at_all_not_even_as_history(self):
        from services.handsfree.investigation_parallel import purge_case
        seen = []

        def runner(text, root, *, progress, **kw):
            seen.append({"text": text, "history": kw.get("history"), "rows": kw.get("history_rows"),
                         "background": kw.get("case_background")})
            return {"state": {"status": "COMPLETED", "usage_calls": []}, "final_route": "DEBUG"}

        rows = [["2026-12-10T08:00:00", "Agent", "Old experiment: update the driver to 23.40"],
                ["2026-12-10T08:19:14", "Customer", "Old experiment question about the log"],
                ["2026-12-15T09:00:00", "Agent", "A reply written after the cut"],
                ["2026-12-15T09:05:00", "Customer", "Please help analyze why Wi-Fi disconnected in the new log"]]
        self.run_case(rows, runner=runner, since="2026-12-01T00:00:00", environ={})
        self.assertEqual([r["text"] for r in seen[-1]["rows"]][0], rows[0][2])   # without a cut the old reply is history
        InvestigationStore(self.root).purge("01090001")
        purge_case(self.root, "01090001", since="2026-12-10T08:19:14")
        seen.clear()
        self.run_case(rows, runner=runner, since="2026-12-01T00:00:00", environ={})
        self.assertEqual([r["text"] for r in seen[0]["rows"]], ["A reply written after the cut"])
        self.assertEqual(seen[0]["history"], ["Agent: A reply written after the cut"])
        self.assertNotIn("Old experiment", json.dumps(seen[0]["background"]))
        self.assertEqual(seen[0]["text"], rows[3][2])

    def test_a_request_is_not_part_of_its_own_history(self):
        # The request text is the cleaned text, the posted comment still holds the upload notice: it must still go.
        seen = []

        def runner(text, root, *, progress, **kw):
            seen.append({"rows": kw.get("history_rows"), "history": kw.get("history")})
            return {"state": {"status": "COMPLETED", "usage_calls": []}, "final_route": "DEBUG"}

        notice = ("New Case Attachment uploaded:  Download link     a.zip     The Wi-Fi didn't work around 17:02:54")
        rows = [["2026-12-14T07:00:00", "Agent", "An earlier support reply about the driver"],
                ["2026-12-14T07:37:50", "Agent", "The Wi-Fi didn't work around 17:02:54. The log is uploaded."],
                ["2026-12-14T07:37:57", "Agent", notice]]
        self.run_case(rows, runner=runner, since="2026-12-14T00:00:00",
                      environ={"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1"})
        # In test mode the first row is a request too; the last request is the merged notice (and its plain twin).
        self.assertEqual([r["text"] for r in seen[-1]["rows"]], ["An earlier support reply about the driver"])
        self.assertEqual(len(seen[-1]["history"]), 1)

    def test_a_purge_cut_older_than_a_week_is_ignored(self):
        import os as os_module
        import time as time_module
        from services.handsfree.investigation_parallel import purge_case, read_since_override, since_path
        purge_case(self.root, "01090001", since="2026-12-10T08:19:14")
        self.assertEqual(read_since_override(self.root, "01090001"), "2026-12-10T08:19:14")
        old = time_module.time() - 8 * 24 * 3600
        os_module.utime(since_path(self.root, "01090001"), (old, old))
        self.assertEqual(read_since_override(self.root, "01090001"), "")

    def test_a_run_that_cannot_be_closed_says_so_instead_of_staying_silent(self):
        from unittest.mock import patch
        from services.handsfree.investigation_parallel import _close_unfinished_run
        store = InvestigationStore(self.root)
        with patch.object(store, "load", side_effect=OSError("disk")), patch("builtins.print") as printed:
            _close_unfinished_run(store, "01090001", "boom")
        self.assertIn("OSError", " ".join(str(call.args) for call in printed.call_args_list))

    def test_the_history_check_gets_the_earlier_comments_with_times_and_authors(self):
        seen = []

        def runner(text, root, *, progress, **kw):
            seen.append({"text": text, "check": kw.get("history_check"), "rows": kw.get("history_rows")})
            return {"state": {"status": "COMPLETED", "usage_calls": []}, "final_route": "DEBUG"}

        rows = [["2026-12-14T08:00:00", "Agent", "Earlier support reply about the driver"],
                ["2026-12-14T09:01:00", "Customer", "Please help analyze why Wi-Fi disconnected in the log"],
                ["2026-12-14T09:30:00", "Agent", "A reply written after the request"]]
        self.run_case(rows, runner=runner, since="2026-12-14T00:00:00", environ={})
        self.assertTrue(seen[0]["check"])
        self.assertEqual([r["text"] for r in seen[0]["rows"]], ["Earlier support reply about the driver"])
        self.assertEqual(seen[0]["rows"][0]["author"], "Agent")
        self.assertEqual(seen[0]["rows"][0]["ts"], "2026-12-14T08:00:00")
        seen.clear()
        self.run_case(rows, runner=runner, since="2026-12-14T00:00:00",
                      environ={"AVATAR_INVESTIGATION_HISTORY_CHECK": "0"})
        self.assertFalse(seen[0]["check"])

    def test_a_failed_request_does_not_stop_the_others_and_is_told_honestly(self):
        calls = []
        self.run_batch(calls, fail_on={1})
        self.assertEqual(len(calls), 2)
        events, result = load_replay(self.root, "01090001")
        self.assertEqual([item["status"] for item in result["batch"]], ["FAILED", "COMPLETED"])
        self.assertIn("Further technical review is needed", result["combined_customer_reply"])
        self.assertIn("Answer 2", result["combined_customer_reply"])
        self.assertNotIn("sk-secret", json.dumps(result))

    def test_a_blocked_request_never_publishes_its_partial_reply(self):
        from types import SimpleNamespace
        calls = []
        base_runner = self.batch_runner(calls)

        def runner(*args, **kwargs):
            result = base_runner(*args, **kwargs)
            if len(calls) == 1:
                result["state"]["status"] = "BLOCKED"
                result["customer_reply"] = "Internal partial log analysis"
            return result

        self.run_case(self.BATCH, runner=runner, since="2026-12-14T00:00:00",
                      log_snapshot=self.SNAPSHOT,
                      log_runner=SimpleNamespace(prepare_archive_log=lambda *args, **kwargs: {}))
        _events, result = load_replay(self.root, "01090001")
        self.assertEqual([item["status"] for item in result["batch"]], ["BLOCKED", "COMPLETED"])
        self.assertIn("Further technical review is needed", result["combined_customer_reply"])
        self.assertIn("Answer 2", result["combined_customer_reply"])
        self.assertNotIn("Internal partial log analysis", result["combined_customer_reply"])

    def test_two_requests_run_through_the_real_controller_and_leave_both_comments_handled(self):
        rows = [["2026-12-14T09:01:00", "Customer", "Please help analyze why Wi-Fi disconnected after resume"],
                ["2026-12-14T09:11:00", "Customer", "Please also check whether the driver reset happened again"]]
        self.run_case(rows, since="2026-12-14T00:00:00")
        state = InvestigationStore(self.root).load("01090001")
        self.assertEqual(state.customer_input.text, rows[1][2])
        self.assertEqual([item.text for item in state.previous_inputs], [rows[0][2]])
        _events, result = load_replay(self.root, "01090001")
        self.assertEqual(len(result["batch"]), 2)
        self.assertIn("Regarding", result["combined_customer_reply"])
        again = []
        self.run_case(rows, runner=self.batch_runner(again), since="2026-12-14T00:00:00")
        self.assertEqual(again, [])

    def test_a_single_request_is_saved_exactly_as_before(self):
        calls = []
        self.run_case(self.BATCH[:2], runner=self.batch_runner(calls), since="2026-12-14T00:00:00")
        _events, result = load_replay(self.root, "01090001")
        self.assertNotIn("combined_customer_reply", result)
        self.assertEqual(result["reviewer_draft"], "draft 1")

    def test_a_second_scan_with_nothing_new_runs_nothing(self):
        calls = []
        self.run_batch(calls)
        again = []
        self.run_case(self.BATCH, runner=self.batch_runner(again), since="2026-12-14T00:00:00")
        self.assertEqual(again, [])

    def test_a_purged_case_runs_again_from_the_since_time_given_with_the_purge(self):
        from services.handsfree.investigation_parallel import purge_case
        calls = []
        self.run_batch(calls)
        outcome = purge_case(self.root, "01090001", since="2026-12-14T09:05:00")
        self.assertTrue(outcome["state_removed"])
        self.assertEqual(load_replay(self.root, "01090001"), ([], None))
        again = []
        self.run_case(self.BATCH, runner=self.batch_runner(again), since="2026-12-14T23:00:00")   # the scan moved on
        self.assertEqual([c["text"] for c in again], [self.BATCH[3][2]])           # only what the purge's since allows

    def test_purge_refuses_a_case_that_is_running_and_validates_the_case_number(self):
        from services.handsfree.investigation_parallel import purge_case
        store = InvestigationStore(self.root)
        self.assertIsNone(store.claim("01090001", "someone"))
        outcome = purge_case(self.root, "01090001")
        self.assertTrue(outcome["busy"])
        store.release("01090001", "someone")
        with self.assertRaises(ValueError):
            purge_case(self.root, "../etc")

    def test_a_case_never_run_has_nothing_to_replay(self):
        self.assertEqual(load_replay(self.root, "NOSUCHCASE"), ([], None))

    def test_save_replay_never_raises_on_an_unwritable_root(self):
        save_replay(Path("Z:/does/not/exist"), "01090001", [{"a": 1}], {"b": 2})   # must not raise

    def test_other_comments_are_passed_as_labeled_sources_without_the_trigger(self):
        seen = {}
        run_parallel("01090001", [CUSTOMER_1, INTEL_1, CUSTOMER_2], "Desc", object(), root=self.root,
                     runner=lambda text, root, **kw: seen.update(text=text, **kw) or {"state": {"status": "COMPLETED"}})
        self.assertEqual(seen["text"], CUSTOMER_2[2])
        self.assertEqual(seen["history"], [f"Customer: {CUSTOMER_1[2]}", f"Agent: {INTEL_1[2]}"])
        self.assertEqual((seen["description"], seen["case_id"], seen["resume"]), ("Desc", "01090001", False))

    def test_a_repeat_scan_does_nothing_and_a_new_customer_comment_resumes(self):
        self.run_case([CUSTOMER_1])
        revision = InvestigationStore(self.root).load("01090001").revision
        again = self.run_case([CUSTOMER_1, INTEL_1])               # an Intel comment alone
        self.assertEqual(again.kind, "ALREADY_HANDLED")
        self.assertEqual(InvestigationStore(self.root).load("01090001").revision, revision)
        resumed = self.run_case([CUSTOMER_1, INTEL_1, CUSTOMER_2])
        self.assertEqual(resumed.kind, "RESUME")
        state = InvestigationStore(self.root).load("01090001")
        self.assertEqual(state.customer_input.text, CUSTOMER_2[2])
        self.assertEqual([item.text for item in state.previous_inputs], [CUSTOMER_1[2]])

    def test_no_customer_comment_runs_nothing(self):
        self.assertEqual(self.run_case([INTEL_1]).kind, "NO_CUSTOMER_COMMENT")
        self.assertIsNone(InvestigationStore(self.root).load("01090001"))

    def test_an_intel_authored_comment_is_ignored_unless_the_test_override_is_on(self):
        intel_only = [["2026-11-29 08:00", "Agent", "Self-authored test comment"]]
        self.assertEqual(run_parallel("01090001", intel_only, "", classifier(), root=self.root,
                                      progress=self.messages.append,
                                      ask_investigation=lambda prompt: ASK_CUSTOMER).kind,
                         "NO_CUSTOMER_COMMENT")
        self.assertIsNone(InvestigationStore(self.root).load("01090001"))
        decision = run_parallel("01090001", intel_only, "", classifier(), root=self.root,
                                environ={"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1"},
                                progress=self.messages.append,
                                ask_investigation=lambda prompt: ASK_CUSTOMER)
        self.assertEqual(decision.kind, "NEW_CASE")
        self.assertIn("TEST MODE", " ".join(self.messages))
        self.assertEqual(InvestigationStore(self.root).load("01090001").customer_input.text,
                         "Self-authored test comment")

    def test_a_case_claimed_elsewhere_is_skipped(self):
        InvestigationStore(self.root).claim("01090001", "other-pc")
        calls = []
        run_parallel("01090001", [CUSTOMER_1], "", object(), root=self.root, progress=self.messages.append,
                     runner=lambda *args, **kwargs: calls.append(1))
        self.assertEqual(calls, [])
        self.assertIn("worked on elsewhere", self.messages[-1])

    def test_failures_never_reach_the_caller_and_free_the_claim(self):
        def broken(*args, **kwargs):
            raise RuntimeError("model unavailable: credential-123")
        run_parallel("01090001", [CUSTOMER_1], "", object(), root=self.root, progress=self.messages.append,
                     runner=broken)
        self.assertIn("stopped (RuntimeError)", self.messages[-1])
        self.assertNotIn("credential-123", " ".join(self.messages))     # no detail text is echoed
        self.assertFalse(InvestigationStore(self.root).is_claimed("01090001"))
        run_parallel("bad/case id", [CUSTOMER_1], "", object(), root=self.root, progress=self.messages.append)
        self.assertIn("stopped", self.messages[-1])

    def test_background_start_runs_once_and_returns_immediately(self):
        started = []
        thread = start_parallel("01090001", [CUSTOMER_1], "", classifier(), environ={
            PARALLEL_ENV: "1", DIR_ENV: str(self.root)}, progress=self.messages.append,
            runner=lambda *args, **kwargs: started.append(1) or {"state": {"status": "COMPLETED"}})
        thread.join(10)
        self.assertEqual(started, [1])
        self.assertIn("finished as COMPLETED", self.messages[-1])


if __name__ == "__main__":
    unittest.main()
