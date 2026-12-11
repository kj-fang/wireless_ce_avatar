import json
import unittest
from types import SimpleNamespace

from services.handsfree.investigation_controller import (
    InvalidTransition, apply_classification, apply_question_answer, block_question_answer, route_case,
)
from services.handsfree.investigation_question import answer_question, classify_echo_response, classify_input
from unit_tests.test_handsfree_investigation_store import make_state


def fake_llm(output, usage=None, model="claude-test"):
    def create(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=output))], usage=usage)
    return SimpleNamespace(model=model, client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))


class TestQuestionAdapters(unittest.TestCase):
    def test_format_only_status_classification_records_model_usage(self):
        state = route_case(make_state(), "QUESTION")
        status, usage = classify_echo_response(
            state, fake_llm('```json\n{"status":"ANSWERED","reason":"Echo provided an answer"}\n```'),
            "UHB support depends on the platform configuration.",
        )
        self.assertEqual(status.status, "ANSWERED")
        self.assertEqual(usage.role, "QUESTION_FORMATTER")
        self.assertEqual(usage.state_revision, state.revision)
        self.assertEqual(usage.usage_status, "UNAVAILABLE")

    def test_format_only_status_classification_fails_closed(self):
        state = route_case(make_state(), "QUESTION")
        for output in ("invalid", '{"status":"OTHER","reason":"unknown"}',
                       '{"status":"ANSWERED","reason":"ok","answer":"invented"}'):
            with self.subTest(output=output):
                result, usage = classify_echo_response(state, fake_llm(output), "Original Echo answer")
                self.assertIsNone(result)
                self.assertEqual(usage.status, "SUCCEEDED")

    def test_classifier_routes_and_preserves_usage(self):
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15,
                                cache_read_input_tokens=2, cache_creation_input_tokens=3)
        for route in ("QUESTION", "DEBUG_REQUIRED", "NEED_CLARIFICATION"):
            with self.subTest(route=route):
                result = classify_input(make_state(), fake_llm(json.dumps({"route": route, "reason": "test"}), usage))
                self.assertEqual(result.decision.route, route)
                self.assertEqual(result.usage.total_tokens, 20)
                self.assertEqual(result.usage.usage_status, "REPORTED")

    def test_classifier_invalid_or_failed_does_not_invent_debug_route(self):
        result = classify_input(make_state(), fake_llm('{"route":"OTHER","reason":"test"}'))
        self.assertIsNone(result.decision)
        self.assertEqual(result.usage.usage_status, "UNAVAILABLE")
        def fail(**kwargs):
            raise TimeoutError("offline")
        llm = fake_llm("")
        llm.client.chat.completions.create = fail
        result = classify_input(make_state(), llm)
        self.assertIsNone(result.decision)
        self.assertEqual(result.usage.status, "FAILED")

    def test_a_failed_classifier_call_says_what_the_model_service_answered(self):
        class ModelRejected(Exception):
            pass

        def reject(**kwargs):
            raise ModelRejected("The model `claude-sonnet-5-5`\n  does not exist " + "x" * 400)
        llm = fake_llm("", model="claude-sonnet-5-5")
        llm.client.chat.completions.create = reject
        result = classify_input(make_state(), llm)
        self.assertIsNone(result.decision)
        self.assertTrue(result.error.startswith("Classifier unavailable (claude-sonnet-5-5): ModelRejected: "))
        self.assertIn("does not exist", result.error)
        self.assertNotIn("\n", result.error)                          # one readable line
        self.assertLess(len(result.error), 300)                       # bounded
        self.assertEqual(result.usage.model_or_deployment, "claude-sonnet-5-5")

    def test_classifier_accepts_fenced_json_but_not_extra_prose(self):
        content = '{"route":"QUESTION","reason":"documentation"}'
        result = classify_input(make_state(), fake_llm("```json\n" + content + "\n```"))
        self.assertEqual(result.decision.route, "QUESTION")
        invalid = classify_input(make_state(), fake_llm("Extra text\n" + content))
        self.assertIsNone(invalid.decision)

    def test_echo_answer_and_fallback_without_citations(self):
        state = route_case(make_state(), "QUESTION")
        for status in ("ANSWERED", "DEBUG_REQUIRED", "NEED_CLARIFICATION", "INSUFFICIENT_DOCUMENTATION"):
            with self.subTest(status=status):
                raw = json.dumps({"status": status, "answer": "Echo answer" if status == "ANSWERED" else "",
                                  "reason": "test", "citations": []})
                result = answer_question(state, ask=lambda prompt: raw)
                self.assertEqual(result.output.status, status)
                self.assertEqual(result.usage.usage_status, "UNAVAILABLE")
                self.assertIsNone(result.usage.total_tokens)

    def test_echo_discards_empty_citations_but_preserves_valid_sources(self):
        state = route_case(make_state(), "QUESTION")
        raw = json.dumps({"status": "NEED_CLARIFICATION", "answer": "Please provide the adapter model.",
                          "reason": "Platform details are missing", "citations": ["", "  ", "Document 1"]})
        result = answer_question(state, ask=lambda prompt: raw)
        self.assertEqual(result.output.status, "NEED_CLARIFICATION")
        self.assertEqual(result.output.citations, ["Document 1"])
        self.assertIsNone(result.formatter_usage)
        waiting = apply_question_answer(state, result.output, result.usage)
        self.assertEqual(waiting.status, "WAITING_CUSTOMER")
        self.assertEqual(waiting.echo_answers[0].answer, "Please provide the adapter model.")
        self.assertEqual(waiting.echo_answers[0].citations, ["Document 1"])

    def test_echo_rejects_non_string_citations(self):
        state = route_case(make_state(), "QUESTION")
        raw = json.dumps({"status": "ANSWERED", "answer": "Answer", "reason": "Supported", "citations": [42]})
        result = answer_question(state, ask=lambda prompt: raw, formatter=fake_llm("{}"))
        self.assertIsNone(result.output)
        self.assertIsNone(result.formatter_usage)

    def test_echo_accepts_null_citations_as_unavailable(self):
        state = route_case(make_state(), "QUESTION")
        raw = json.dumps({"status": "ANSWERED", "answer": "Answer", "reason": "Supported", "citations": None})
        result = answer_question(state, ask=lambda prompt: raw)
        self.assertEqual(result.output.citations, [])
        self.assertEqual(result.output.answer, "Answer")

    def test_echo_accepts_fenced_json(self):
        state = route_case(make_state(), "QUESTION")
        raw = json.dumps({"status": "ANSWERED", "answer": "Echo answer", "reason": "supported"})
        result = answer_question(state, ask=lambda prompt: "```json\n" + raw + "\n```")
        self.assertEqual(result.output.answer, "Echo answer")

    def test_plain_echo_answer_is_preserved_and_formatter_usage_recorded(self):
        state = route_case(make_state(), "QUESTION")
        raw = "**UHB support** depends on the platform BIOS.\n\nSource: platform documentation."
        formatter = fake_llm('{"status":"ANSWERED","reason":"Echo provided an answer"}')
        result = answer_question(state, ask=lambda prompt: raw, formatter=formatter)
        self.assertEqual(result.output.answer, raw)
        self.assertEqual(result.output.status, "ANSWERED")
        self.assertEqual(result.output.usage_call_ids, [result.usage.call_id, result.formatter_usage.call_id])
        completed = apply_question_answer(state, result.output, result.usage, formatter_usage=result.formatter_usage)
        self.assertEqual(completed.echo_answers[0].answer, raw)
        self.assertEqual([item.role for item in completed.usage_calls], ["QUESTION_ANSWER", "QUESTION_FORMATTER"])

    def test_plain_echo_clarification_is_not_marked_answered(self):
        state = route_case(make_state(), "QUESTION")
        raw = "Please provide the adapter model and platform details."
        formatter = fake_llm('{"status":"NEED_CLARIFICATION","reason":"Echo needs the platform details"}')
        result = answer_question(state, ask=lambda prompt: raw, formatter=formatter)
        waiting = apply_question_answer(state, result.output, result.usage, formatter_usage=result.formatter_usage)
        self.assertEqual(waiting.status, "WAITING_CUSTOMER")
        self.assertEqual(waiting.echo_answers[0].answer, raw)

    def test_invalid_structured_echo_does_not_use_plain_text_fallback(self):
        state = route_case(make_state(), "QUESTION")
        formatter = fake_llm('{"status":"ANSWERED","reason":"not applicable"}')
        result = answer_question(state, ask=lambda prompt: '{"status":"INVALID"}', formatter=formatter)
        self.assertIsNone(result.output)
        self.assertIsNone(result.formatter_usage)

    def test_failed_formatter_is_blocked_with_both_usage_records(self):
        state = route_case(make_state(), "QUESTION")
        result = answer_question(state, ask=lambda prompt: "A plain Echo answer", formatter=fake_llm("invalid"))
        self.assertIsNone(result.output)
        self.assertIsNotNone(result.formatter_usage)
        blocked = block_question_answer(state, result.usage, reason=result.error,
                                        formatter_usage=result.formatter_usage)
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertEqual([item.role for item in blocked.usage_calls], ["QUESTION_ANSWER", "QUESTION_FORMATTER"])
        self.assertEqual(blocked.echo_answers, [])

    def test_echo_invalid_or_unavailable_is_not_an_answer(self):
        state = route_case(make_state(), "QUESTION")
        result = answer_question(state, ask=lambda prompt: "not json")
        self.assertIsNone(result.output)
        self.assertEqual(result.usage.status, "SUCCEEDED")
        def fail(prompt):
            raise TimeoutError("offline")
        result = answer_question(state, ask=fail)
        self.assertIsNone(result.output)
        self.assertEqual(result.usage.status, "FAILED")

    def test_controller_records_classifier_and_echo_usage(self):
        initial = make_state()
        route = classify_input(initial, fake_llm('{"route":"QUESTION","reason":"documentation"}'))
        state = apply_classification(initial, route.decision.route, route.usage, reason=route.decision.reason)
        response = json.dumps({"status": "ANSWERED", "answer": "Echo answer", "reason": "documentation"})
        result = answer_question(state, ask=lambda prompt: response)
        completed = apply_question_answer(state, result.output, result.usage)
        self.assertEqual(completed.status, "COMPLETED")
        self.assertEqual(len(completed.usage_calls), 2)
        self.assertEqual(completed.echo_answers[0].answer, "Echo answer")
        self.assertTrue(completed.echo_answers[0].review_only)

    def test_controller_blocks_invalid_classification_and_echo(self):
        initial = make_state()
        route = classify_input(initial, fake_llm("invalid json"))
        blocked = apply_classification(initial, None, route.usage, reason=route.error)
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIsNone(blocked.route)
        state = route_case(initial, "QUESTION")
        result = answer_question(state, ask=lambda prompt: "invalid json")
        blocked = block_question_answer(state, result.usage, reason=result.error)
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertEqual(blocked.echo_answers, [])
        with self.assertRaises(InvalidTransition):
            block_question_answer(state, result.usage.model_copy(update={"case_id": "OTHER"}), reason=result.error)


if __name__ == "__main__":
    unittest.main()