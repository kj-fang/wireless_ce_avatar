import unittest
from types import SimpleNamespace

from services.handsfree import composer
from services.handsfree.investigation_contracts import (
    EchoAdvice, InvestigationOutput, ModelCallUsage, QuestionAnswerOutput,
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


if __name__ == "__main__":
    unittest.main()
