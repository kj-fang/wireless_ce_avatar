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
