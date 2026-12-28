import unittest
from types import SimpleNamespace

from services.handsfree import composer
from services.handsfree.investigation_contracts import (
    EchoAdvice, InvestigationOutput, ModelCallUsage, QuestionAnswerOutput, Statement,
)
from services.handsfree.investigation_controller import (
    InvalidTransition, apply_classification, apply_question_answer, finalize_review_draft,
    finish_investigation, route_case,
)
from services.handsfree.investigation_reply import (
    MANUAL_ANSWER, MANUAL_REQUEST, ReplyResult, reply_kind, write_customer_reply,
)
from services.handsfree.runner import QUESTION_REWRITE_SYSTEM, build_question_rewrite_prompt
from unit_tests.test_handsfree_investigation_store import make_state

RAW_ECHO = "RAW-ECHO-INTERNAL-TEXT: **UHB** needs BIOS support."


def make_llm(content=None, error=None):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15))

    llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    return llm, calls


def answered_state(citations=None):
    state = route_case(make_state(), "QUESTION")
    usage = ModelCallUsage.model_validate({
        "call_id": "UC-QA", "case_id": state.case_id, "run_id": state.run_id,
        "state_revision": state.revision, "state": state.status, "round": 0,
        "role": "QUESTION_ANSWER", "provider": "Echo MCP", "attempt": 1,
        "status": "SUCCEEDED", "usage_status": "UNAVAILABLE", "source": "Echo does not expose usage",
        "started_at": "2026-11-30T10:00:00Z",
    })
    answer = QuestionAnswerOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id, "handoff_id": "HO-QA",
        "state_revision": state.revision, "role": "QUESTION_ANSWER", "status": "ANSWERED",
        "answer": RAW_ECHO, "echo_response_ref": "UC-QA", "usage_call_ids": ["UC-QA"],
        "citations": citations or [],
    })
    return apply_question_answer(state, answer, usage)


def waiting_state(items):
    state = route_case(make_state(), "DEBUG_REQUIRED")
    return finish_investigation(state, InvestigationOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id, "handoff_id": "HO-INV",
        "state_revision": state.revision, "role": "INVESTIGATION", "status": "NEED_CUSTOMER_INPUT",
        "reason": "Evidence is missing", "missing_information": items,
    }))


def debug_state_with_echo_advice(status, stop_reason):
    state = route_case(make_state(), "DEBUG_REQUIRED")
    usage = ModelCallUsage.model_validate({
        "call_id": "UC-ECHO", "case_id": state.case_id, "run_id": state.run_id,
        "state_revision": state.revision, "state": state.status, "round": 0, "role": "INVESTIGATION",
        "provider": "Echo MCP", "attempt": 1, "status": "SUCCEEDED", "usage_status": "UNAVAILABLE",
        "source": "Echo does not expose usage", "started_at": "2026-11-30T10:00:00Z",
    })
    return state.model_copy(update={
        "status": status, "stop_reason": stop_reason, "usage_calls": [usage],
        "usage_call_ids": ["UC-ECHO"], "echo_response_refs": ["UC-ECHO"],
        "echo_advice": [EchoAdvice(response_ref="UC-ECHO", next_step="SECRET-NEXT-STEP")],
    })


class TestCustomerReply(unittest.TestCase):
    def test_question_answer_also_removes_the_review_handoff(self):
        llm, _ = make_llm("The device needs BIOS support. We'll pass the findings on for further engineering review.")

        reply = write_customer_reply(answered_state(), llm)

        self.assertEqual(reply.text, "The device needs BIOS support.")

    def test_answer_rewrite_reuses_the_handsfree_prompt_and_strips_markdown(self):
        state = answered_state(citations=["Document 1"])
        llm, calls = make_llm("**Answer**\n- Needs BIOS support\nSources:\nDocument 1")
        result = write_customer_reply(state, llm)
        self.assertEqual(result.text, "Answer\n1. Needs BIOS support\nSources:\nDocument 1")
        expected = build_question_rewrite_prompt(state.customer_input.text, RAW_ECHO + "\n\nSources:\nDocument 1")
        self.assertEqual(calls[0]["messages"][-1]["content"], expected)
        self.assertEqual(calls[0]["messages"][0], {"role": "system", "content": QUESTION_REWRITE_SYSTEM})
        self.assertEqual((result.usage.role, result.usage.status, result.usage.total_tokens),
                         ("REPLY_WRITER", "SUCCEEDED", 15))

    def test_a_reply_cut_off_at_the_output_limit_is_never_used(self):
        state = answered_state()
        llm, calls = make_llm("The investigation has not established:\n1. Why the")
        create = llm.client.chat.completions.create

        def truncated(**kwargs):
            response = create(**kwargs)
            response.choices[0].finish_reason = "length"
            return response

        llm.client.chat.completions.create = truncated
        result = write_customer_reply(state, llm)
        self.assertEqual(result.text, "")
        self.assertIn("cut off", result.error)
        self.assertEqual(calls[0]["max_tokens"], 4000)

    def test_answer_draft_keeps_echo_in_the_section_handsfree_can_strip(self):
        state = answered_state()
        llm, _ = make_llm("Customer facing text")
        reply = write_customer_reply(state, llm)
        final = finalize_review_draft(state, customer_reply=reply)
        body = final.review_draft.body
        self.assertTrue(body.startswith(composer.AI_MARKER))
        self.assertIn(RAW_ECHO, body)
        publishable = composer.strip_echo_section(body)
        self.assertIn("Hello,\n\nCustomer facing text\n\nThank you!", publishable.replace("\n\n\n", "\n\n"))
        self.assertNotIn("RAW-ECHO-INTERNAL-TEXT", publishable)
        self.assertNotIn("INTERNAL REVIEW ONLY", publishable)
        self.assertEqual(final.usage_calls[-1].role, "REPLY_WRITER")
        self.assertEqual(final.usage_call_ids[-1], reply.usage.call_id)
        self.assertEqual(final.agent_decisions[-1].usage_call_ids, [reply.usage.call_id])

    def test_request_is_written_from_the_missing_items(self):
        state = waiting_state(["AP event log", "Router model"])
        llm, calls = make_llm("1. Please send the AP event log.\n2. Please tell us the router model.")
        reply = write_customer_reply(state, llm)
        prompt = calls[0]["messages"][-1]["content"]
        self.assertTrue(prompt.startswith("Rewrite "))
        self.assertIn("1. AP event log\n2. Router model", prompt)
        body = finalize_review_draft(state, customer_reply=reply).review_draft.body
        publishable = composer.strip_echo_section(body)
        self.assertIn("To continue, we need some additional information:", publishable)
        self.assertIn("2. Please tell us the router model.", publishable)
        self.assertNotIn("internal wording", publishable)
        self.assertIn("  - AP event log", body)

    def test_request_without_anything_to_rewrite_uses_the_fixed_handsfree_text(self):
        state = waiting_state(["placeholder"]).model_copy(update={"missing_information": [], "stop_reason": None})
        llm, calls = make_llm("unused")
        reply = write_customer_reply(state, llm)
        self.assertEqual(calls, [])
        self.assertIsNone(reply.usage)
        self.assertIn(composer._INFO_ASKS["issue_description"], reply.text)
        body = finalize_review_draft(state, customer_reply=reply).review_draft.body
        self.assertIn("To continue, please provide:", body)

    def test_model_failure_falls_back_to_manual_review_and_keeps_the_usage(self):
        state = answered_state()
        llm, _ = make_llm(error=TimeoutError("offline"))
        reply = write_customer_reply(state, llm)
        self.assertEqual(reply.text, "")
        self.assertTrue(reply.error.startswith("Model call error: TimeoutError"))
        self.assertEqual(reply.usage.status, "FAILED")
        final = finalize_review_draft(state, customer_reply=reply)
        self.assertIn(MANUAL_ANSWER, final.review_draft.body)
        self.assertIn("Customer-safe reply error:", final.review_draft.body)
        self.assertNotIn("RAW-ECHO-INTERNAL-TEXT", composer.strip_echo_section(final.review_draft.body))
        self.assertEqual(final.usage_calls[-1].status, "FAILED")

    def test_empty_rewrite_is_not_accepted(self):
        llm, _ = make_llm("   ")
        reply = write_customer_reply(answered_state(), llm)
        self.assertEqual((reply.text, reply.error), ("", "The rewrite returned an empty reply"))
        self.assertEqual(reply.usage.status, "SUCCEEDED")

    def test_request_failure_uses_the_manual_request_notice(self):
        state = waiting_state(["AP event log"])
        llm, _ = make_llm(error=TimeoutError("offline"))
        body = finalize_review_draft(state, customer_reply=write_customer_reply(state, llm)).review_draft.body
        self.assertIn(MANUAL_REQUEST, composer.strip_echo_section(body))

    def test_unanswered_question_is_not_rewritten(self):
        state = answered_state().model_copy(update={"status": "INCONCLUSIVE"})
        llm, calls = make_llm("unused")
        reply = write_customer_reply(state, llm)
        self.assertEqual((calls, reply.text), ([], ""))
        self.assertIn(MANUAL_ANSWER, finalize_review_draft(state, customer_reply=reply).review_draft.body)

    def test_inconclusive_investigation_asks_the_customer_with_handsfree_fixed_text(self):
        state = debug_state_with_echo_advice("INCONCLUSIVE", "Investigation round limit reached")
        self.assertEqual(reply_kind(state), "FOLLOW_UP")
        llm, calls = make_llm("unused")
        reply = write_customer_reply(state, llm)
        self.assertEqual((calls, reply.usage), ([], None))
        body = finalize_review_draft(state, customer_reply=reply).review_draft.body
        publishable = composer.strip_echo_section(body)
        self.assertIn("To continue, please provide:", publishable)
        self.assertIn(composer._INFO_ASKS["issue_time"], publishable)
        self.assertIn(composer._INFO_ASKS["repro_steps"], publishable)
        self.assertNotIn("SECRET-NEXT-STEP", publishable)
        self.assertNotIn("round limit", publishable)
        # The reviewer still sees why it stopped and what Echo suggested.
        self.assertIn("Investigation round limit reached", body)
        self.assertIn("SECRET-NEXT-STEP", body)
        self.assertIn("fixed information request", body)

    def test_debug_work_stays_internal_and_echo_advice_is_isolated(self):
        # BLOCKED is a service failure, not something the customer can fix, so it stays internal.
        state = debug_state_with_echo_advice("BLOCKED", "Prototype stop")
        self.assertIsNone(reply_kind(state))
        llm, calls = make_llm("unused")
        reply = write_customer_reply(state, llm)
        self.assertEqual((calls, reply.text, reply.usage), ([], "", None))
        body = finalize_review_draft(state, customer_reply=reply).review_draft.body
        self.assertTrue(body.startswith(composer.AI_MARKER))
        self.assertNotIn("Hello,", body)
        self.assertIn("SECRET-NEXT-STEP", body)
        self.assertNotIn("SECRET-NEXT-STEP", composer.strip_echo_section(body))

    def test_reply_usage_for_another_revision_is_rejected(self):
        state = answered_state()
        llm, _ = make_llm("text")
        reply = write_customer_reply(state, llm)
        stale = ReplyResult(reply.text, reply.usage.model_copy(update={"state_revision": state.revision + 1}))
        with self.assertRaises(InvalidTransition):
            finalize_review_draft(state, customer_reply=stale)

    def test_classifier_reason_for_clarification_is_kept(self):
        state = make_state()
        usage = ModelCallUsage.model_validate({
            "call_id": "UC-CLS", "case_id": state.case_id, "run_id": state.run_id,
            "state_revision": state.revision, "state": state.status, "round": 0, "role": "ORCHESTRATOR",
            "provider": "Avatar LLM", "attempt": 1, "status": "SUCCEEDED", "usage_status": "UNAVAILABLE",
            "source": "test", "started_at": "2026-11-30T10:00:00Z",
        })
        clarified = apply_classification(state, "NEED_CLARIFICATION", usage, reason="The device is not named")
        self.assertEqual((clarified.status, clarified.stop_reason), ("WAITING_CUSTOMER", "The device is not named"))
        self.assertEqual(reply_kind(clarified), "REQUEST")


def inconclusive_with_log_findings(lines):
    from services.handsfree.investigation_contracts import LogFinding, LogObservation, SourceLocation
    from services.handsfree.investigation_contracts import EvidenceItem, EvidenceRequest
    request = EvidenceRequest(request_id="R1", objective="Look at the failure", requested_fact="The failure",
                              reason="Log request", source_types=["LOG_FILE"], log_categories=["connectivity"],
                              priority="HIGH", status="FOUND",
                              created_by="INVESTIGATION")
    state = debug_state_with_echo_advice(
        "INCONCLUSIVE", "A firmware assert and failed reloads were seen; they do not show the root cause.")
    evidence = EvidenceItem(
        evidence_id="E1", request_id="R1", source_type="LOG_FILE", source_reference="capture (analysis 1)",
        source_location=SourceLocation(line_start=1, line_end=37056), extracted_fact="The decoded log of the case",
        raw_excerpt="", relevance="CONTEXT_ONLY", confidence="LOW", modality="LOG", integrity_notes="hash checked",
        content_hash="abc", access_scope="case")
    finding = LogFinding(
        finding_id="F1", evidence_id="E1", analysis_objective="Look at the failure",
        observations=[LogObservation(text=text, source_location=SourceLocation(line_start=number, line_end=number))
                      for number, text in lines])
    return state.model_copy(update={"log_findings": [finding], "evidence_items": [evidence],
                                    "evidence_requests": [request],
                                    "missing_information": ["Firmware-build-matched meaning of the assert"]})


ASSERT_LINES = [
    (197, "11/25/2026-17:02:54.146 [13] [ISR] Got SW_ERROR interrupt"),
    (292, "11/25/2026-17:02:54.147 [11] [NIC_DEBUG] [ERROR] FATAL_ERROR: uCode ASSERT(LMAC1, rtStatus = 0x00000085)"),
    (3103, "11/25/2026-17:02:55.251 [7] [ISR] Got SW_ERROR interrupt"),
]


class TestInconclusiveWithLogFindings(unittest.TestCase):
    def test_customer_reply_removes_the_engineering_review_handoff(self):
        state = inconclusive_with_log_findings(ASSERT_LINES)
        handoff = ("We will pass these findings on for further engineering review, including how the failure "
                   "relates to the 16:57:03.037 time you mentioned.")
        llm, calls = make_llm("The peer returned a failed negotiation response. " + handoff)

        reply = write_customer_reply(state, llm)

        self.assertEqual(reply.text, "The peer returned a failed negotiation response.")
        self.assertIn("Do not add a statement that the findings will be passed on", calls[0]["messages"][-1]["content"])
        draft = finalize_review_draft(state, customer_reply=reply).review_draft.body
        self.assertNotIn(handoff, composer.strip_echo_section(draft))

    def test_handoff_only_reply_is_not_accepted_as_an_answer(self):
        state = inconclusive_with_log_findings(ASSERT_LINES)
        llm, _ = make_llm("We will pass these findings on for further engineering review.")

        reply = write_customer_reply(state, llm)

        self.assertEqual((reply.text, reply.error), ("", "The rewrite returned an empty reply"))

    def test_log_observations_are_explained_without_telling_the_customer_the_cause_is_unknown(self):
        state = inconclusive_with_log_findings(ASSERT_LINES)
        llm, calls = make_llm("The log records a firmware error at 17:02:54.")
        reply = write_customer_reply(state, llm)
        self.assertEqual(reply.kind, "FINDINGS")
        self.assertEqual(len(calls), 1)
        prompt = calls[0]["messages"][-1]["content"]
        for _, text in ASSERT_LINES:
            self.assertIn(text, prompt)                                     # the verified lines are what it is given
        self.assertIn("Do not say that the cause is unknown", prompt)
        self.assertNotIn("they do not show the root cause", prompt)         # internal stop reason stays private
        publishable = composer.strip_echo_section(finalize_review_draft(state, customer_reply=reply).review_draft.body)
        self.assertIn("The log records a firmware error at 17:02:54", publishable)
        self.assertNotIn("cause is not confirmed", publishable)
        self.assertNotIn("To continue", publishable)
        self.assertNotIn(composer._INFO_ASKS["issue_time"], publishable)
        self.assertNotIn("SECRET-NEXT-STEP", publishable)

    def test_a_request_for_information_still_says_what_the_log_showed_when_there_are_findings(self):
        # Case 01038996, Miracast: the log showed a failed negotiation, yet the customer only got three questions.
        state = inconclusive_with_log_findings(ASSERT_LINES).model_copy(update={
            "status": "WAITING_CUSTOMER",
            "missing_information": ["Miracast receiver model and firmware", "Whether a retry succeeded"]})
        llm, calls = make_llm("The log shows a firmware error at 17:02:54.\n1. The receiver model\n2. Whether a retry worked")
        reply = write_customer_reply(state, llm)
        self.assertEqual(reply.kind, "FINDINGS")
        prompt = calls[0]["messages"][-1]["content"]
        for _, text in ASSERT_LINES:
            self.assertIn(text, prompt)
        self.assertIn("Miracast receiver model and firmware", prompt)
        self.assertIn("ask the customer for the items", prompt)
        self.assertNotIn("they do not show the root cause", prompt)
        draft = finalize_review_draft(state, customer_reply=reply).review_draft.body
        self.assertIn("The log shows a firmware error at 17:02:54.", draft)
        self.assertNotIn("To continue, we need some additional information", draft)

    def test_a_request_without_log_lines_is_written_from_the_items_alone_as_before(self):
        state = inconclusive_with_log_findings([]).model_copy(update={
            "status": "WAITING_CUSTOMER", "missing_information": ["The Wi-Fi adapter model"]})
        llm, calls = make_llm("1. The Wi-Fi adapter model")
        reply = write_customer_reply(state, llm)
        self.assertNotEqual(reply.kind, "FINDINGS")
        self.assertIn("The Wi-Fi adapter model", calls[0]["messages"][-1]["content"])

    def test_the_reviewer_is_told_what_kind_of_reply_it_is(self):
        state = inconclusive_with_log_findings(ASSERT_LINES)
        llm, _ = make_llm("The log shows a firmware error.")
        body = finalize_review_draft(state, customer_reply=write_customer_reply(state, llm)).review_draft.body
        self.assertIn("an explanation of what the log showed", body)
        self.assertNotIn("fixed information request", body)

    def test_without_log_lines_it_is_still_the_fixed_request_with_no_model_call(self):
        state = debug_state_with_echo_advice("INCONCLUSIVE", "Investigation round limit reached")
        llm, calls = make_llm("unused")
        reply = write_customer_reply(state, llm)
        self.assertEqual((calls, reply.kind, reply.usage), ([], "", None))
        self.assertIn("To continue, please provide:", reply.text)

    def test_a_failed_call_leaves_the_manual_notice_not_the_wrong_request(self):
        state = inconclusive_with_log_findings(ASSERT_LINES)
        llm, _ = make_llm(error=TimeoutError("offline"))
        reply = write_customer_reply(state, llm)
        self.assertEqual(reply.text, "")
        body = composer.strip_echo_section(finalize_review_draft(state, customer_reply=reply).review_draft.body)
        self.assertIn(MANUAL_REQUEST, body)
        self.assertNotIn(composer._INFO_ASKS["issue_time"], body)

    def test_only_a_bounded_set_of_lines_is_sent_failures_first_and_in_log_order(self):
        quiet = [(number, f"11/25/2026-17:00:{number % 60:02d}.000 [1] [X] routine line {number}") for number in range(1, 80)]
        loud = [(500 + number, f"11/25/2026-17:02:54.{number:03d} [1] [ERROR] FATAL_ERROR number {number}") for number in range(30)]
        from services.handsfree.investigation_reply import MAX_FINDING_LINES, findings_lines
        picked = findings_lines(inconclusive_with_log_findings(quiet + loud))
        self.assertEqual(len(picked), MAX_FINDING_LINES)
        self.assertTrue(all(any(f"FATAL_ERROR number {n}" in line for line in picked) for n in range(30)))
        self.assertEqual(picked, sorted(picked, key=lambda line: ([n for n, text in quiet + loud if text == line][0])))


class TestConcludedDebugReply(unittest.TestCase):
    def test_summary_prioritizes_the_finding_referenced_by_the_conclusion(self):
        from services.handsfree.investigation_reply import build_findings_prompt, findings_lines
        from services.handsfree.investigation_contracts import LogObservation, SourceLocation
        state = inconclusive_with_log_findings(ASSERT_LINES)
        original = state.log_findings[0]
        target = original.model_copy(update={
            "finding_id": "F-TARGET",
            "observations": [LogObservation(text="16:57:03 GO negotiation response status 1",
                                             source_location=SourceLocation(line_start=5000, line_end=5000))],
        })
        conclusion = Statement(statement_id="I-TARGET", kind="INFERENCE",
                               text="The peer returned a failed negotiation response.",
                               finding_ids=["F-TARGET"], confidence="MEDIUM", origin="CASE_EVIDENCE")
        state = state.model_copy(update={"status": "COMPLETED", "log_findings": [original, target],
                                         "inferences": [conclusion]})

        lines = findings_lines(state)
        prompt = build_findings_prompt(state, lines)

        self.assertEqual(lines, ["16:57:03 GO negotiation response status 1"])
        self.assertIn(conclusion.text, prompt)
        self.assertIn("one short, clear paragraph", prompt)
        self.assertIn("qualify it as a likely", prompt)

    def test_completed_log_investigation_writes_findings_instead_of_batch_fallback(self):
        state = inconclusive_with_log_findings(ASSERT_LINES).model_copy(update={"status": "COMPLETED"})
        self.assertEqual(reply_kind(state), "CONCLUSION")
        llm, calls = make_llm("The log recorded an LMAC1 assert at 17:02:54.147, followed by firmware-load failures.")

        reply = write_customer_reply(state, llm)

        self.assertEqual(reply.kind, "FINDINGS")
        self.assertEqual(len(calls), 1)
        for _, line in ASSERT_LINES:
            self.assertIn(line, calls[0]["messages"][-1]["content"])
        self.assertNotIn("they do not show the root cause", calls[0]["messages"][-1]["content"])
        draft = finalize_review_draft(state, customer_reply=reply).review_draft.body
        publishable = composer.strip_echo_section(draft)
        self.assertIn("The log recorded an LMAC1 assert", publishable)
        self.assertNotIn("We could not complete this analysis yet", publishable)

    def test_completed_text_conclusion_uses_only_its_validated_statement_and_source(self):
        state = inconclusive_with_log_findings([])
        source = state.evidence_items[0].model_copy(update={
            "source_reference": "case-comment/support-note", "raw_excerpt": "Peer response status was unavailable."})
        inference = Statement(
            statement_id="I-CONCLUSION", kind="INFERENCE",
            text="The connection attempt was rejected because the peer reported its status was unavailable.",
            evidence_ids=[source.evidence_id], confidence="MEDIUM", origin="CASE_EVIDENCE")
        state = state.model_copy(update={"status": "COMPLETED", "evidence_items": [source],
                                         "inferences": [inference]})
        self.assertEqual(reply_kind(state), "CONCLUSION")
        llm, calls = make_llm("The recorded peer response indicates that the connection attempt was rejected.")

        reply = write_customer_reply(state, llm)

        self.assertEqual(reply.kind, "CONCLUSION")
        prompt = calls[0]["messages"][-1]["content"]
        self.assertIn(inference.text, prompt)
        self.assertIn(source.raw_excerpt, prompt)
        self.assertNotIn(state.stop_reason, prompt)
        draft = finalize_review_draft(state, customer_reply=reply).review_draft.body
        self.assertIn("The recorded peer response indicates", composer.strip_echo_section(draft))

    def test_failed_conclusion_rewrite_uses_manual_review_wording(self):
        state = inconclusive_with_log_findings(ASSERT_LINES).model_copy(update={"status": "COMPLETED"})
        llm, _ = make_llm(error=TimeoutError("offline"))

        reply = write_customer_reply(state, llm)
        draft = finalize_review_draft(state, customer_reply=reply).review_draft.body

        self.assertIn("could not prepare a customer-facing summary", composer.strip_echo_section(draft))
        self.assertNotIn("We could not complete this analysis yet", composer.strip_echo_section(draft))


if __name__ == "__main__":
    unittest.main()
