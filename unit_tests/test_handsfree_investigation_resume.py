import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from services.handsfree.investigation_contracts import CaseState, CustomerInput, InvestigationOutput
from services.handsfree.investigation_controller import (
    InvalidTransition, apply_retrieval, finalize_review_draft, finish_investigation, interrupt_run,
    request_evidence, resume_with_comment, retry_run, route_case,
)
from services.handsfree.investigation_recovery import (
    INTERRUPTED_REASON, CaseBusy, recover_interrupted, resume_case, retry_case,
)
from services.handsfree.investigation_store import InvestigationStore
from unit_tests.test_handsfree_investigation_controller import make_request, make_retrieval
from unit_tests.test_handsfree_investigation_store import make_state


def comment(comment_id="COMMENT-02", text="Here is the log you asked for"):
    return CustomerInput(comment_id=comment_id, source_reference=f"ips/{comment_id}", text=text)


def waiting_state():
    """A debug case that searched once (nothing found) and asked the customer for more."""
    state = route_case(make_state(), "DEBUG_REQUIRED")
    state = request_evidence(state, make_request())
    state = apply_retrieval(state, "ER01", make_retrieval(state))
    return finish_investigation(state, InvestigationOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id, "handoff_id": "HO-INV",
        "state_revision": state.revision, "role": "INVESTIGATION", "status": "NEED_CUSTOMER_INPUT",
        "reason": "Need the failure log", "missing_information": ["Failure log"],
    }))


def resumed_state():
    return resume_with_comment(waiting_state(), comment(), run_id="RUN-02", source_snapshot="snap-2")


class TestResumeWithComment(unittest.TestCase):
    def test_new_comment_starts_a_new_audited_run_and_keeps_the_history(self):
        waiting = waiting_state()
        self.assertEqual(waiting.status, "WAITING_CUSTOMER")
        resumed = resume_with_comment(waiting, comment(), run_id="RUN-02", source_snapshot="snap-2")
        self.assertEqual((resumed.status, resumed.route, resumed.run_id), ("RECEIVED", None, "RUN-02"))
        self.assertEqual(resumed.customer_input.comment_id, "COMMENT-02")
        self.assertEqual([item.comment_id for item in resumed.previous_inputs], ["COMMENT-01"])
        self.assertEqual((resumed.current_round, resumed.stop_reason, resumed.missing_information), (0, None, []))
        self.assertIsNone(resumed.review_draft)
        self.assertEqual((resumed.input_revision, resumed.source_snapshot),
                         (waiting.input_revision + 1, "snap-2"))
        self.assertEqual(resumed.revision, waiting.revision + 1)
        self.assertEqual([item.request_id for item in resumed.evidence_requests], ["ER01"])
        self.assertEqual(resumed.agent_decisions[-1].decision, "RUN_RESUMED")
        self.assertEqual(resumed.agent_decisions[-1].output_reference, "RUN-02")
        self.assertEqual(waiting.customer_input.comment_id, "COMMENT-01")      # the input state is untouched

    def test_an_earlier_search_can_be_asked_again_against_the_new_sources(self):
        resumed = route_case(resumed_state(), "DEBUG_REQUIRED")
        again = request_evidence(resumed, make_request("ER02"))       # same content, new snapshot
        self.assertEqual((again.status, again.current_round), ("RETRIEVING", 1))

    def test_a_comment_that_was_already_handled_is_refused(self):
        waiting = waiting_state()
        with self.assertRaises(InvalidTransition):
            resume_with_comment(waiting, comment("COMMENT-01", "Please investigate"), run_id="RUN-02",
                                source_snapshot="snap-2")
        completed = resumed_state().model_copy(update={"status": "COMPLETED"})
        for handled in (comment("COMMENT-01", "Please investigate"), comment()):
            with self.assertRaises(InvalidTransition):
                resume_with_comment(completed, handled, run_id="RUN-03", source_snapshot="snap-3")

    def test_an_edited_comment_counts_as_new_input(self):
        edited = comment("COMMENT-01", "Please investigate - it also fails on 6 GHz")
        resumed = resume_with_comment(waiting_state(), edited, run_id="RUN-02", source_snapshot="snap-2")
        self.assertEqual(resumed.customer_input.text, edited.text)
        self.assertEqual(resumed.previous_inputs[0].text, "Please investigate")
        with self.assertRaises(InvalidTransition):             # the old wording can not come back
            resume_with_comment(resumed.model_copy(update={"status": "COMPLETED"}),
                                comment("COMMENT-01", "Please investigate"), run_id="RUN-03",
                                source_snapshot="snap-3")

    def test_the_new_run_needs_a_new_run_id_and_new_sources(self):
        waiting = waiting_state()
        for kwargs in ({"run_id": waiting.run_id, "source_snapshot": "snap-2"},
                       {"run_id": " ", "source_snapshot": "snap-2"},
                       {"run_id": "RUN-02", "source_snapshot": ""},
                       {"run_id": "RUN-02", "source_snapshot": waiting.source_snapshot or ""}):
            with self.assertRaises(InvalidTransition):
                resume_with_comment(waiting, comment(), **kwargs)

    def test_only_a_case_that_is_waiting_or_has_stopped_takes_a_new_comment(self):
        waiting = waiting_state()
        for status in ("WAITING_CUSTOMER", "COMPLETED", "BLOCKED", "INCONCLUSIVE"):
            stopped = waiting.model_copy(update={"status": status})
            self.assertEqual(resume_with_comment(stopped, comment(), run_id="RUN-09",
                                                 source_snapshot="snap-9").status, "RECEIVED", status)
        for status in ("RECEIVED", "ROUTING", "QUESTION_ANSWERING", "INVESTIGATING", "RETRIEVING",
                       "ANALYZING_LOG"):
            with self.assertRaises(InvalidTransition):
                resume_with_comment(waiting.model_copy(update={"status": status}), comment(),
                                    run_id="RUN-03", source_snapshot="snap-3")

    def test_a_run_that_was_blocked_by_a_failed_model_call_does_not_wedge_the_case(self):
        """Case 01038996: the first run was BLOCKED because the classifier call failed; a later comment must
        start a new run instead of being refused for the rest of the case's life."""
        blocked = route_case(make_state(), "DEBUG_REQUIRED").model_copy(
            update={"status": "BLOCKED", "stop_reason": "Classifier unavailable (claude-sonnet-5-5): Error"})
        resumed = resume_with_comment(blocked, comment("COMMENT-02", "Please help to check why the Wi-Fi didn't work"),
                                      run_id="RUN-02", source_snapshot="snap-2")
        self.assertEqual((resumed.status, resumed.run_id, resumed.stop_reason), ("RECEIVED", "RUN-02", None))
        self.assertEqual([item.comment_id for item in resumed.previous_inputs], ["COMMENT-01"])
        self.assertIn("after BLOCKED", resumed.agent_decisions[-1].reason)
        # The comment that was already handled by the blocked run is still not run twice.
        with self.assertRaises(InvalidTransition):
            resume_with_comment(blocked, blocked.customer_input, run_id="RUN-03", source_snapshot="snap-3")

    def test_the_resumed_case_can_be_finalized_after_a_new_run(self):
        stopped = route_case(resumed_state(), "DEBUG_REQUIRED").model_copy(
            update={"status": "INCONCLUSIVE", "stop_reason": "Second run stopped"})
        self.assertEqual(finalize_review_draft(stopped).review_draft.run_id, "RUN-02")


class TestRetryRun(unittest.TestCase):
    def test_retry_keeps_the_comment_and_sources_and_restarts_the_budget(self):
        blocked = interrupt_run(route_case(make_state(), "DEBUG_REQUIRED"), INTERRUPTED_REASON)
        blocked = blocked.model_copy(update={"current_round": 2})
        retried = retry_run(blocked, run_id="RUN-02", reason="Authorized retry after recovery")
        self.assertEqual((retried.status, retried.route, retried.run_id, retried.current_round),
                         ("RECEIVED", None, "RUN-02", 0))
        self.assertEqual(retried.customer_input, blocked.customer_input)
        self.assertEqual((retried.previous_inputs, retried.input_revision, retried.source_snapshot),
                         ([], blocked.input_revision, blocked.source_snapshot))
        self.assertIsNone(retried.stop_reason)
        self.assertEqual(retried.agent_decisions[-1].decision, "RUN_RETRIED")
        self.assertEqual(retried.agent_decisions[-1].reason, "Authorized retry after recovery")

    def test_only_blocked_or_inconclusive_cases_with_a_reason_can_be_retried(self):
        base = route_case(make_state(), "DEBUG_REQUIRED")
        for status in ("COMPLETED", "WAITING_CUSTOMER", "INVESTIGATING", "RETRIEVING", "RECEIVED"):
            with self.assertRaises(InvalidTransition):
                retry_run(base.model_copy(update={"status": status}), run_id="RUN-02", reason="x")
        for status in ("BLOCKED", "INCONCLUSIVE"):
            self.assertEqual(retry_run(base.model_copy(update={"status": status}), run_id="RUN-02",
                                       reason="x").status, "RECEIVED")
        with self.assertRaises(InvalidTransition):
            retry_run(base.model_copy(update={"status": "BLOCKED"}), run_id="RUN-02", reason=" ")
        with self.assertRaises(InvalidTransition):
            retry_run(base.model_copy(update={"status": "BLOCKED"}), run_id=base.run_id, reason="x")

    def test_a_request_that_failed_with_an_error_can_be_asked_again_after_a_retry(self):
        running = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), make_request())
        blocked = interrupt_run(running, INTERRUPTED_REASON)
        self.assertEqual(blocked.evidence_requests[0].status, "ERROR")
        retried = route_case(retry_run(blocked, run_id="RUN-02", reason="Retry"), "DEBUG_REQUIRED")
        again = request_evidence(retried, make_request("ER02"))        # same content, same snapshot
        self.assertEqual((again.status, again.current_round), ("RETRIEVING", 1))


class TestPreviousInputsContract(unittest.TestCase):
    def test_older_stored_states_without_history_still_load(self):
        data = make_state().model_dump(mode="json")
        data.pop("previous_inputs")
        self.assertEqual(CaseState.model_validate(data).previous_inputs, [])

    def test_the_same_comment_cannot_appear_twice(self):
        state = make_state()
        twin = state.customer_input.model_copy()
        with self.assertRaises(ValidationError):
            CaseState.model_validate(state.model_copy(update={"previous_inputs": [twin]}))
        edited = state.customer_input.model_copy(update={"text": "edited wording"})
        self.assertEqual(len(CaseState.model_validate(
            state.model_copy(update={"previous_inputs": [edited]})).previous_inputs), 1)


class TestStoreEntryPoints(unittest.TestCase):
    CASE = "01090001"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = InvestigationStore(Path(self.temp.name))
        self.waiting = waiting_state()
        self.put(self.waiting)

    def put(self, state):
        # The store only creates revision-0 states, so write a mid-run state the way a worker would have left it.
        self.store._path(self.CASE).write_text(state.model_dump_json(), encoding="utf-8")

    def test_resume_case_saves_the_new_run_and_releases_the_claim(self):
        resumed = resume_case(self.store, self.CASE, comment(), source_snapshot="snap-2")
        self.assertEqual((resumed.status, resumed.revision), ("RECEIVED", self.waiting.revision + 1))
        self.assertTrue(resumed.run_id.startswith("RUN-"))
        self.assertEqual(self.store.load(self.CASE).run_id, resumed.run_id)
        self.assertFalse(self.store.is_claimed(self.CASE))

    def test_a_case_held_by_another_worker_is_left_alone(self):
        self.store.claim(self.CASE, "pc-a")
        with self.assertRaises(CaseBusy):
            resume_case(self.store, self.CASE, comment(), source_snapshot="snap-2")
        self.assertEqual(self.store.load(self.CASE).status, "WAITING_CUSTOMER")
        self.assertTrue(self.store.is_claimed(self.CASE))             # still pc-a's claim

    def test_a_refused_transition_changes_nothing_and_frees_the_claim(self):
        with self.assertRaises(InvalidTransition):
            resume_case(self.store, self.CASE, comment("COMMENT-01", "Please investigate"),
                        source_snapshot="snap-2")
        self.assertEqual(self.store.load(self.CASE).revision, self.waiting.revision)
        self.assertFalse(self.store.is_claimed(self.CASE))
        with self.assertRaises(InvalidTransition):
            resume_case(self.store, "NOSUCHCASE", comment(), source_snapshot="snap-2")
        self.assertFalse(self.store.is_claimed("NOSUCHCASE"))

    def test_recovery_then_retry_runs_the_same_comment_again(self):
        self.put(route_case(make_state(), "DEBUG_REQUIRED"))
        self.assertEqual(recover_interrupted(self.store, stale_s=0), [self.CASE])
        self.assertEqual(self.store.load(self.CASE).status, "BLOCKED")
        retried = retry_case(self.store, self.CASE, reason="Retry after the worker stopped")
        self.assertEqual((retried.status, retried.customer_input.comment_id), ("RECEIVED", "COMMENT-01"))
        self.assertEqual(self.store.load(self.CASE).run_id, retried.run_id)
        self.assertEqual([item.decision for item in retried.agent_decisions[-2:]],
                         ["RUN_INTERRUPTED", "RUN_RETRIED"])


if __name__ == "__main__":
    unittest.main()
