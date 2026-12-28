import unittest

from pydantic import ValidationError

from services.handsfree.investigation_contracts import (
    EvidenceRequest, EvidenceRetrievalOutput, InvestigationOutput, LogAnalyzerOutput, LogFinding, LogObservation,
    ModelCallUsage, QuestionAnswerOutput, SourceLocation,
)
from services.handsfree.investigation_controller import (
    InvalidTransition, apply_log_analysis, apply_question_answer, apply_retrieval,
    finalize_review_draft,
    finish_investigation, request_evidence, route_case,
)
from unit_tests.test_handsfree_investigation_store import begin_log_analysis, make_state


def make_request(request_id="ER01", objective="Find operating channel"):
    return EvidenceRequest.model_validate({
        "request_id": request_id, "objective": objective, "requested_fact": "Operating channel",
        "reason": "Check the failure conditions", "source_types": ["CUSTOMER_COMMENT"],
        "search_hints": ["channel"], "priority": "HIGH", "status": "PENDING",
        "created_by": "INVESTIGATION",
    })


def make_retrieval(state, status="NOT_FOUND", reason=""):
    return EvidenceRetrievalOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
        "handoff_id": "HO01", "state_revision": state.revision, "role": "EVIDENCE_RETRIEVAL",
        "status": status, "reason": reason,
    })


class TestInvestigationController(unittest.TestCase):
    def test_log_request_allowed_after_text_search_makes_no_progress(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING",
                                               "stop_reason": "Search produced no new evidence"})
        log_request = make_request().model_copy(update={"source_types": ["LOG_FILE"],
                                                        "search_hints": [],
                                                        "log_categories": ["connectivity"]})
        requested = request_evidence(state, log_request)
        self.assertEqual(requested.status, "RETRIEVING")
        self.assertEqual(requested.evidence_requests[-1].source_types, ["LOG_FILE"])
        stopped = request_evidence(state, make_request())
        self.assertEqual(stopped.status, "INCONCLUSIVE")

    def test_log_analysis_round_trip_returns_findings_to_investigation(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        state = type(state).model_validate(state)
        log_text = "12:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n"
        analyzing, handoff = begin_log_analysis(
            state, log_text, source_reference="manual/log", analysis_objective="Find disconnect events",
        )
        self.assertEqual(analyzing.status, "ANALYZING_LOG")
        where = SourceLocation(line_start=1, line_end=1)
        output = LogAnalyzerOutput(
            schema_version="1", case_id=handoff.case_id, run_id=handoff.run_id, handoff_id="HO-LOG",
            state_revision=handoff.state_revision, role="LOG_ANALYZER", status="COMPLETE",
            finding=LogFinding(finding_id="F1", evidence_id=handoff.evidence_id,
                               analysis_objective=handoff.analysis_objective,
                               observations=[LogObservation(text="12:00:00.000 a disconnect was recorded",
                                                            source_location=where)],
                               unknowns=["Observations only; no root cause is determined."],
                               event_names=["DISCONNECT"], source_locations=[where]))
        investigating = apply_log_analysis(analyzing, output)
        self.assertEqual(investigating.status, "INVESTIGATING")
        self.assertEqual(investigating.evidence_requests[-1].status, "FOUND")
        self.assertEqual(investigating.log_findings[0].event_names, ["DISCONNECT"])
        self.assertEqual(investigating.agent_decisions[-1].agent, "LOG_ANALYZER")
        stopped = finish_investigation(investigating, InvestigationOutput(
            schema_version="1", case_id=investigating.case_id, run_id=investigating.run_id,
            handoff_id="HO-STOP", state_revision=investigating.revision, role="INVESTIGATION",
            status="INCONCLUSIVE", reason="More diagnostics are required",
        ))
        draft = finalize_review_draft(stopped)
        self.assertIn("Log observations", draft.review_draft.body)
        self.assertIn("not a root-cause diagnosis", draft.review_draft.body)
        self.assertNotIn("WDI_TASK_DISCONNECT", draft.review_draft.body)

    def test_log_analysis_rejects_wrong_state_and_stale_handoff(self):
        state = make_state()
        with self.assertRaises(InvalidTransition):
            begin_log_analysis(state, "log", source_reference="manual/log", analysis_objective="Find disconnects")
        state = type(state).model_validate(state.model_copy(update={"status": "INVESTIGATING"}))
        analyzing, handoff = begin_log_analysis(
            state, "log", source_reference="manual/log", analysis_objective="Find disconnects",
        )
        wrong_revision = LogAnalyzerOutput(
            schema_version="1", case_id=state.case_id, run_id=state.run_id,
            handoff_id="HO-STALE", state_revision=state.revision, role="LOG_ANALYZER",
            status="ERROR", reason="stale",
        )
        with self.assertRaises(InvalidTransition):
            apply_log_analysis(analyzing, wrong_revision)

    def test_log_analysis_preserves_failed_call_and_blocks(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        analyzing, handoff = begin_log_analysis(
            state, "log", source_reference="manual/log", analysis_objective="Review log",
        )
        usage = ModelCallUsage.model_validate({
            "call_id": "FAILED-LOG-CALL", "case_id": analyzing.case_id, "run_id": analyzing.run_id,
            "state_revision": analyzing.revision, "state": "ANALYZING_LOG", "round": analyzing.current_round,
            "role": "LOG_ANALYZER", "provider": "Avatar LLM", "attempt": 1, "status": "FAILED",
            "usage_status": "UNAVAILABLE", "source": "provider did not return usage",
            "started_at": analyzing.updated_at,
        })
        output = LogAnalyzerOutput(
            schema_version="1", case_id=analyzing.case_id, run_id=analyzing.run_id,
            handoff_id="LOG-ERROR", state_revision=analyzing.revision, role="LOG_ANALYZER",
            status="ERROR", reason="Log Agent unavailable", usage_call_ids=[usage.call_id],
        )
        with self.assertRaises(InvalidTransition):
            apply_log_analysis(analyzing, output)
        blocked = apply_log_analysis(analyzing, output, usage_calls=[usage])
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertEqual(blocked.usage_calls[-1].call_id, usage.call_id)
        self.assertEqual(blocked.agent_decisions[-1].usage_call_ids, [usage.call_id])

    def test_finalization_returns_to_orchestrator_without_new_model_call(self):
        for outcome in ("COMPLETED", "WAITING_CUSTOMER", "BLOCKED", "INCONCLUSIVE"):
            with self.subTest(outcome=outcome):
                state = make_state().model_copy(update={"status": outcome, "stop_reason": "Existing result"})
                result = finalize_review_draft(state)
                self.assertEqual(result.status, outcome)
                self.assertEqual(result.revision, state.revision + 1)
                self.assertEqual(result.review_draft.source_revision, state.revision)
                self.assertEqual(result.review_draft.outcome, outcome)
                self.assertEqual(result.review_draft.technical_review_status, "PENDING")
                self.assertTrue(result.review_draft.review_required)
                self.assertIn("Existing result", result.review_draft.body)
                self.assertEqual(result.usage_calls, state.usage_calls)
                self.assertEqual(result.agent_decisions[-1].agent, "ORCHESTRATOR")
                self.assertEqual(result.agent_decisions[-1].output_reference, result.review_draft.draft_id)
                self.assertIsNone(state.review_draft)

    def test_finalization_rejects_active_or_already_finalized_state(self):
        with self.assertRaises(InvalidTransition):
            finalize_review_draft(make_state())
        finalized = finalize_review_draft(make_state().model_copy(update={"status": "INCONCLUSIVE"}))
        with self.assertRaises(InvalidTransition):
            finalize_review_draft(finalized)

    def test_final_draft_rejects_cross_case_missing_references_or_skipped_review(self):
        state = finalize_review_draft(make_state().model_copy(update={"status": "INCONCLUSIVE"}))
        for changes in ({"case_id": "OTHER"}, {"run_id": "OTHER"}, {"source_revision": state.revision},
                        {"evidence_ids": ["MISSING"]}, {"echo_response_refs": ["MISSING"]},
                        {"review_required": False}, {"technical_review_status": "APPROVED"},
                        {"outcome": "COMPLETED"}):
            with self.subTest(changes=changes):
                changed = state.model_copy(deep=True)
                changed.review_draft = changed.review_draft.model_copy(update=changes)
                with self.assertRaises(ValidationError):
                    type(state).model_validate(changed)

    def test_routes_without_mutating_previous_state(self):
        initial = make_state()
        for route, status in (("QUESTION", "QUESTION_ANSWERING"),
                              ("DEBUG_REQUIRED", "INVESTIGATING"),
                              ("NEED_CLARIFICATION", "WAITING_CUSTOMER")):
            with self.subTest(route=route):
                result = route_case(initial, route)
                self.assertEqual((result.status, result.route, result.revision), (status, route, 1))
        self.assertEqual((initial.status, initial.revision), ("RECEIVED", 0))

    def test_request_increments_round_and_preserves_input(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        result = request_evidence(state, make_request())
        self.assertEqual((result.status, result.current_round, result.revision), ("RETRIEVING", 1, 2))
        self.assertEqual(result.evidence_requests[0].status, "RUNNING")
        self.assertEqual(state.evidence_requests, [])

    def test_duplicate_request_stops_without_another_round(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        state = request_evidence(state, make_request())
        state = state.model_copy(update={"status": "INVESTIGATING"})
        result = request_evidence(state, make_request("ER02", "  FIND  operating CHANNEL "))
        self.assertEqual((result.status, result.current_round), ("INCONCLUSIVE", 1))
        self.assertEqual(result.stop_reason, "Repeated evidence request")

    def test_round_limit_stops_without_dispatch(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        state = state.model_copy(update={"current_round": 3})
        result = request_evidence(state, make_request())
        self.assertEqual((result.status, result.current_round), ("INCONCLUSIVE", 3))
        self.assertEqual(result.evidence_requests, [])

    def test_rejects_invalid_transitions_and_requests(self):
        state = make_state()
        with self.assertRaises(InvalidTransition):
            request_evidence(state, make_request())
        with self.assertRaises(InvalidTransition):
            route_case(state, "OTHER")
        state = route_case(state, "DEBUG_REQUIRED")
        with self.assertRaises(InvalidTransition):
            request_evidence(state, make_request().model_copy(update={"status": "FOUND"}))

    def test_not_found_returns_to_investigation_but_error_blocks(self):
        state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), make_request())
        not_found = apply_retrieval(state, "ER01", make_retrieval(state))
        self.assertEqual((not_found.status, not_found.evidence_requests[0].status), ("INVESTIGATING", "NOT_FOUND"))
        failed = apply_retrieval(state, "ER01", make_retrieval(state, "ERROR", "Search failed"))
        self.assertEqual((failed.status, failed.evidence_requests[0].status), ("BLOCKED", "ERROR"))

    def test_rejects_result_from_wrong_case_or_revision(self):
        state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), make_request())
        result = make_retrieval(state)
        for changes in ({"case_id": "OTHER"}, {"state_revision": state.revision - 1}):
            with self.subTest(changes=changes), self.assertRaises(InvalidTransition):
                apply_retrieval(state, "ER01", result.model_copy(update=changes))

    def test_investigation_can_pause_for_customer(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        result = InvestigationOutput.model_validate({
            "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
            "handoff_id": "HO02", "state_revision": state.revision, "role": "INVESTIGATION",
            "status": "NEED_CUSTOMER_INPUT", "reason": "Evidence is missing",
            "missing_information": ["Operating channel"],
        })
        result_state = finish_investigation(state, result)
        self.assertEqual(result_state.status, "WAITING_CUSTOMER")
        self.assertEqual(result_state.missing_information, ["Operating channel"])

    def test_question_answer_and_debug_fallback(self):
        state = route_case(make_state(), "QUESTION")
        base = {"schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
                "handoff_id": "HO-QA", "state_revision": state.revision, "role": "QUESTION_ANSWER",
                "usage_call_ids": ["UC-QA"]}
        usage = ModelCallUsage.model_validate({
            "call_id": "UC-QA", "case_id": state.case_id, "run_id": state.run_id,
            "state_revision": state.revision, "state": state.status, "round": 0,
            "role": "QUESTION_ANSWER", "provider": "Echo MCP", "attempt": 1,
            "status": "SUCCEEDED", "usage_status": "UNAVAILABLE", "source": "Echo does not expose usage",
            "started_at": "2026-11-30T10:00:00Z",
        })
        answered = QuestionAnswerOutput.model_validate({
            **base, "status": "ANSWERED", "answer": "Echo answer", "echo_response_ref": "UC-QA",
        })
        completed = apply_question_answer(state, answered, usage)
        self.assertEqual(completed.status, "COMPLETED")
        self.assertEqual(completed.echo_answers[0].answer, "Echo answer")
        self.assertTrue(completed.echo_answers[0].review_only)
        self.assertIsNone(completed.usage_calls[0].total_tokens)
        finalized = finalize_review_draft(completed)
        self.assertIn("Echo answer", finalized.review_draft.body)
        self.assertEqual(finalized.review_draft.echo_response_refs, ["UC-QA"])
        fallback = QuestionAnswerOutput.model_validate({**base, "status": "DEBUG_REQUIRED", "reason": "Case specific"})
        investigating = apply_question_answer(state, fallback, usage)
        self.assertEqual((investigating.status, investigating.route), ("INVESTIGATING", "DEBUG_REQUIRED"))
        with self.assertRaises(InvalidTransition):
            apply_question_answer(state, answered, usage.model_copy(update={"case_id": "OTHER"}))


if __name__ == "__main__":
    unittest.main()