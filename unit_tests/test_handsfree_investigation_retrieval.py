import json
import unittest
from types import SimpleNamespace

from services.handsfree.investigation_controller import InvalidTransition, apply_retrieval, log_analysis_handoff, request_evidence, route_case
from services.handsfree.investigation_retrieval import (
    TextSource, evaluate_text_batches, evaluate_text_candidates, retrieve_log_candidate, retrieve_text_evidence,
)
from unit_tests.test_handsfree_investigation_controller import make_request
from unit_tests.test_handsfree_investigation_store import make_state
from unit_tests.test_handsfree_investigation_question import fake_llm


def source(reference, text, case_id="01090001", source_type="CUSTOMER_COMMENT", timestamp=None):
    return TextSource(case_id=case_id, source_type=source_type, source_reference=reference,
                      text=text, timestamp=timestamp)


class TestTextRetrieval(unittest.TestCase):
    def setUp(self):
        self.state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), make_request())
        self.request = self.state.evidence_requests[0]

    def retrieve(self, sources, **kwargs):
        return retrieve_text_evidence(self.state, self.request, sources,
                                      complete_source_types={"CUSTOMER_COMMENT"}, **kwargs)

    def test_log_candidate_is_case_scoped_and_handoff_preserves_objective(self):
        request = make_request().model_copy(update={"source_types": ["LOG_FILE"], "requested_fact": "Inspect WFD",
                                                   "search_hints": [], "log_categories": ["connectivity"]})
        state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), request)
        running = state.evidence_requests[-1]
        with self.assertRaises(ValueError):
            retrieve_log_candidate(state, running, case_id="OTHER", source_reference="manual/log", text="log")
        result = retrieve_log_candidate(state, running, case_id=state.case_id,
                                        source_reference="manual/log", text="line 1\nline 2",
                                        skill_filter_trace=[{"category_ids": ["connectivity"],
                                                             "skill_id": "connection_flow",
                                                             "fingerprint": "a" * 64, "keywords": ["line"],
                                                             "exclusive": [], "matched_lines": 2,
                                                             "retained_lines": 2}])
        altered = result.model_copy(deep=True)
        altered.log_candidates[0] = altered.log_candidates[0].model_copy(update={"source_reference": "other/log"})
        with self.assertRaises(InvalidTransition):
            apply_retrieval(state, running.request_id, altered)
        next_state = apply_retrieval(state, running.request_id, result)
        handoff = log_analysis_handoff(next_state, result.log_candidates[0].evidence_id)
        self.assertEqual(next_state.status, "ANALYZING_LOG")
        self.assertEqual(handoff.analysis_objective, "Inspect WFD")
        self.assertEqual(handoff.source_location.line_end, 2)

    def test_searches_multiple_comments_and_preserves_sources(self):
        result = self.retrieve([
            source("comment/1", "The failure used channel 100."),
            source("comment/2", "Passing run used CHANNEL 36."),
            source("comment/3", "No matching term here."),
        ])
        self.assertEqual(result.status, "FOUND")
        self.assertEqual([item.source_reference for item in result.evidence_items], ["comment/1", "comment/2"])
        self.assertEqual(result.evidence_items[1].raw_excerpt, "Passing run used CHANNEL 36.")
        self.assertEqual(result.evidence_items[0].source_location.char_start, 0)
        self.assertEqual(result.evidence_items[0].source_location.char_end, len("The failure used channel 100."))
        self.assertTrue(all(item.relevance == "CONTEXT_ONLY" for item in result.evidence_items))
        self.assertEqual(len({item.evidence_id for item in result.evidence_items}), 2)

    def test_more_than_five_candidates_are_assessed_in_batches(self):
        sources = [source(f"comment/{index}", f"channel {index}") for index in range(11)]
        candidates = self.retrieve(sources)
        self.assertEqual(candidates.status, "FOUND")
        sizes = []
        llm = fake_llm("")
        def create(**kwargs):
            batch = json.loads(kwargs["messages"][0]["content"].split("\nCANDIDATES:\n", 1)[1])
            sizes.append(len(batch))
            rows = [{"evidence_id": item["evidence_id"], "relevance": "DIRECT", "confidence": "HIGH",
                     "quote": item["raw_excerpt"], "reason": "Channel reported"} for item in batch]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({"assessments": rows})))], usage=None)
        llm.client.chat.completions.create = create
        progress = []
        result = evaluate_text_batches(self.state, self.request, candidates, llm,
                                        on_batch=lambda number, total: progress.append((number, total)))
        self.assertEqual(sizes, [5, 5, 1])
        self.assertEqual(progress, [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(result.output.status, "FOUND")
        self.assertEqual(len(result.output.evidence_items), 11)
        self.assertEqual(len(result.output.assessment_decisions), 11)
        self.assertEqual(len(result.usage_calls), 3)
        self.assertEqual(result.output.usage_call_ids, [item.call_id for item in result.usage_calls])
        self.assertEqual(self.state.current_round, 1)
        updated = apply_retrieval(self.state, self.request.request_id, result.output, usage_calls=result.usage_calls)
        self.assertEqual(updated.status, "INVESTIGATING")
        self.assertEqual(updated.current_round, 1)
        self.assertEqual(len(updated.usage_calls), 3)
        self.assertEqual(len(updated.agent_decisions), 11)
        self.assertEqual(len(updated.evidence_items), 11)
        for decision in updated.agent_decisions:
            self.assertIn(decision.usage_call_ids[0], result.output.usage_call_ids)

    def test_batch_failure_keeps_successful_results_and_all_usage(self):
        candidates = self.retrieve([source(f"comment/{index}", f"channel {index}") for index in range(11)])
        calls = []
        llm = fake_llm("")
        def create(**kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise TimeoutError("offline")
            batch = json.loads(kwargs["messages"][0]["content"].split("\nCANDIDATES:\n", 1)[1])
            rows = [{"evidence_id": item["evidence_id"], "relevance": "DIRECT", "confidence": "HIGH",
                     "quote": item["raw_excerpt"], "reason": "Channel reported"} for item in batch]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({"assessments": rows})))], usage=None)
        llm.client.chat.completions.create = create
        result = evaluate_text_batches(self.state, self.request, candidates, llm)
        self.assertEqual(result.output.status, "PARTIAL")
        self.assertEqual(len(result.output.evidence_items), 5)
        self.assertEqual(len(result.usage_calls), 2)
        self.assertEqual(result.usage_calls[-1].status, "FAILED")
        self.assertIn("5/11", result.output.reason)
        self.assertEqual(len(calls), 2)
        updated = apply_retrieval(self.state, self.request.request_id, result.output, usage_calls=result.usage_calls)
        self.assertEqual(updated.status, "BLOCKED")
        self.assertEqual(len(updated.evidence_items), 5)
        self.assertEqual(len(updated.usage_calls), 2)

    def test_candidate_limit_is_25_not_five(self):
        sources = [source(f"comment/{index}", f"channel {index}") for index in range(26)]
        result = self.retrieve(sources[:25])
        self.assertEqual((result.status, len(result.evidence_items)), ("FOUND", 25))
        result = self.retrieve(sources)
        self.assertEqual((result.status, len(result.evidence_items)), ("PARTIAL", 25))

    def test_complete_not_found_and_incomplete_search_are_distinct(self):
        result = self.retrieve([source("comment/1", "No matching term")])
        self.assertEqual(result.status, "NO_LITERAL_MATCH")
        self.assertIn("does not establish", result.reason)
        result = retrieve_text_evidence(self.state, self.request, [source("comment/1", "No matching term")],
                                        complete_source_types=set())
        self.assertEqual(result.status, "PARTIAL")

    def test_unicode_casefold_does_not_shift_original_excerpt(self):
        result = self.retrieve([source("comment/1", "Straße channel 100")])
        self.assertEqual(result.status, "FOUND")
        self.assertEqual(result.evidence_items[0].extracted_fact, "The source contains: channel")
        self.assertEqual(result.evidence_items[0].raw_excerpt, "Straße channel 100")

    def test_limits_report_partial_instead_of_not_found(self):
        result = self.retrieve([source("one", "channel 1"), source("two", "channel 2")], max_candidates=1)
        self.assertEqual((result.status, len(result.evidence_items)), ("PARTIAL", 1))
        result = self.retrieve([source("one", "no match"), source("two", "channel")], max_sources=1)
        self.assertEqual(result.status, "PARTIAL")
        result = self.retrieve([source("one", "unrelated channel")], max_source_chars=5)
        self.assertEqual(result.status, "PARTIAL")

    def test_rejects_cross_case_and_duplicate_sources(self):
        for sources in ([source("other", "channel", case_id="OTHER")],
                        [source("same", "channel"), source("same", "channel 2")]):
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self.retrieve(sources)

    def test_time_range_with_unknown_timestamp_is_partial(self):
        state = route_case(make_state(), "DEBUG_REQUIRED")
        request = make_request().model_copy(update={
            "time_range": {"start": "2026-11-30T10:00:00Z", "end": "2026-11-30T10:05:00Z"},
        })
        state = request_evidence(state, request)
        result = retrieve_text_evidence(state, state.evidence_requests[0], [source("one", "channel")],
                                        complete_source_types={"CUSTOMER_COMMENT"})
        self.assertEqual(result.status, "PARTIAL")

    def test_repeated_source_is_linked_and_stops_without_new_evidence(self):
        sources = [source("comment/1", "The failure used channel 100.")]
        first = self.retrieve(sources)
        state = apply_retrieval(self.state, self.request.request_id, first)
        next_request = make_request("ER02", "Compare the channel again")
        state = request_evidence(state, next_request)
        second = retrieve_text_evidence(state, state.evidence_requests[-1], sources,
                                        complete_source_types={"CUSTOMER_COMMENT"})
        state = apply_retrieval(state, "ER02", second)
        self.assertEqual(state.status, "INVESTIGATING")
        self.assertEqual(state.stop_reason, "Search produced no new evidence")
        self.assertEqual(len(state.evidence_items), 1)
        self.assertEqual(state.evidence_items[0].request_id, "ER01")
        self.assertEqual(state.evidence_items[0].related_request_ids, ["ER02"])
        stopped = request_evidence(state, make_request("ER03", "Another search"))
        self.assertEqual(stopped.status, "INCONCLUSIVE")
        self.assertEqual(stopped.current_round, 2)

    def test_claude_assessment_retains_only_source_supported_quotes(self):
        candidates = self.retrieve([source("one", "Customer reports channel 100."), source("two", "TV channel list")])
        rows = [
            {"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "DIRECT", "confidence": "HIGH",
             "quote": "channel 100", "reason": "Reports the operating channel"},
            {"evidence_id": candidates.evidence_items[1].evidence_id, "relevance": "NOT_RELEVANT", "confidence": "HIGH",
             "quote": None, "reason": "Television, not Wi-Fi"},
        ]
        usage = SimpleNamespace(prompt_tokens=20, completion_tokens=10, total_tokens=30,
                                cache_read_input_tokens=0, cache_creation_input_tokens=0)
        result = evaluate_text_candidates(self.state, self.request, candidates,
                                          fake_llm(json.dumps({"assessments": rows}), usage))
        self.assertEqual(result.output.status, "FOUND")
        self.assertEqual(len(result.output.evidence_items), 1)
        item = result.output.evidence_items[0]
        self.assertEqual(item.raw_excerpt, "channel 100")
        self.assertEqual(item.extracted_fact, "Source reports: channel 100")
        self.assertEqual(item.source_reference, "one")
        self.assertEqual(item.source_location.char_start, len("Customer reports "))
        self.assertEqual(item.content_hash, candidates.evidence_items[0].content_hash)
        self.assertEqual(result.usage.role, "EVIDENCE_RETRIEVAL")
        self.assertEqual(result.usage.total_tokens, 30)
        self.assertEqual(len(result.output.assessment_decisions), 2)
        updated = apply_retrieval(self.state, self.request.request_id, result.output, usage=result.usage)
        self.assertEqual(updated.usage_calls[-1].total_tokens, 30)
        self.assertEqual(updated.agent_decisions[-1].decision, "NOT_RELEVANT")
        self.assertEqual(updated.evidence_items[0].raw_excerpt, "channel 100")
        self.assertEqual(updated.confirmed_facts, [])
        with self.assertRaises(InvalidTransition):
            apply_retrieval(self.state, self.request.request_id, result.output)
        with self.assertRaises(InvalidTransition):
            apply_retrieval(self.state, self.request.request_id, result.output,
                            usage=result.usage.model_copy(update={"case_id": "OTHER"}))

    def test_assessment_rejects_invented_quotes_missing_and_duplicate_candidates(self):
        candidates = self.retrieve([source("one", "channel 100")])
        valid = {"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "DIRECT",
                 "confidence": "HIGH", "quote": "channel 100", "reason": "Relevant"}
        for rows in ([{**valid, "quote": "channel 36"}], [{**valid, "evidence_id": "invented"}],
                     [valid, valid], []):
            with self.subTest(rows=rows):
                result = evaluate_text_candidates(self.state, self.request, candidates,
                                                  fake_llm(json.dumps({"assessments": rows})))
                self.assertEqual(result.output.status, "ERROR")
                self.assertEqual(result.output.evidence_items, [])
                self.assertIsNotNone(result.usage)

    def test_assessment_accepts_equivalent_array_wrapper(self):
        candidates = self.retrieve([source("one", "channel 100")])
        rows = [{"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "DIRECT",
                 "confidence": "HIGH", "quote": "channel 100", "reason": "Relevant source"}]
        result = evaluate_text_candidates(self.state, self.request, candidates,
                                          fake_llm("```json\n" + json.dumps(rows) + "\n```"))
        self.assertEqual(result.output.status, "FOUND")
        self.assertEqual(result.output.evidence_items[0].raw_excerpt, "channel 100")

    def test_empty_candidates_do_not_call_model(self):
        candidates = self.retrieve([source("one", "No matching text")])
        result = evaluate_text_candidates(self.state, self.request, candidates, None)
        self.assertEqual(result.output.status, "NO_LITERAL_MATCH")
        self.assertIsNone(result.usage)

    def test_rejected_candidates_do_not_mean_evidence_is_absent(self):
        candidates = self.retrieve([source("one", "TV channel list")])
        rows = [{"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "NOT_RELEVANT",
                 "confidence": "HIGH", "quote": None, "reason": "Unrelated subject"}]
        result = evaluate_text_candidates(self.state, self.request, candidates,
                                          fake_llm(json.dumps({"assessments": rows})))
        self.assertEqual(result.output.status, "NO_RELEVANT_MATCH")
        self.assertEqual(result.output.evidence_items, [])
        self.assertEqual(result.output.assessment_decisions[0].decision, "NOT_RELEVANT")
        self.assertIn("absence is not established", result.output.reason)

    def test_assessment_failure_blocks_and_records_failed_usage(self):
        candidates = self.retrieve([source("one", "channel 100")])
        llm = fake_llm("")
        def unavailable(**kwargs):
            raise TimeoutError("offline")
        llm.client.chat.completions.create = unavailable
        result = evaluate_text_candidates(self.state, self.request, candidates, llm)
        self.assertEqual(result.output.status, "ERROR")
        self.assertEqual(result.usage.status, "FAILED")
        self.assertIsNone(result.usage.total_tokens)
        updated = apply_retrieval(self.state, self.request.request_id, result.output, usage=result.usage)
        self.assertEqual(updated.status, "BLOCKED")
        self.assertEqual(updated.evidence_items, [])
        self.assertEqual(updated.usage_calls[-1].status, "FAILED")

    def test_assessment_audit_links_to_retained_id_after_deduplication(self):
        sources = [source("one", "channel 100")]
        def assess(state):
            request = state.evidence_requests[-1]
            candidates = retrieve_text_evidence(state, request, sources, complete_source_types={"CUSTOMER_COMMENT"})
            rows = [{"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "DIRECT",
                     "confidence": "HIGH", "quote": "channel 100", "reason": "Channel reported"}]
            return evaluate_text_candidates(state, request, candidates, fake_llm(json.dumps({"assessments": rows})))
        first = assess(self.state)
        state = apply_retrieval(self.state, self.request.request_id, first.output, usage=first.usage)
        retained_id = state.evidence_items[0].evidence_id
        state = request_evidence(state, make_request("ER02", "Check channel comparison"))
        second = assess(state)
        state = apply_retrieval(state, "ER02", second.output, usage=second.usage)
        self.assertEqual(len(state.evidence_items), 1)
        self.assertEqual(state.agent_decisions[-1].output_reference, retained_id)
        self.assertEqual(state.evidence_items[0].related_request_ids, ["ER02"])

    def test_evaluating_partial_search_does_not_claim_complete_coverage(self):
        candidates = self.retrieve([source("one", "channel 100"), source("two", "channel 36")], max_candidates=1)
        rows = [{"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "SUPPORTING",
                 "confidence": "MEDIUM", "quote": "channel 100", "reason": "Relevant comparison"}]
        result = evaluate_text_candidates(self.state, self.request, candidates,
                                          fake_llm("```json\n" + json.dumps({"assessments": rows}) + "\n```"))
        self.assertEqual(result.output.status, "PARTIAL")
        self.assertIn("incomplete", result.output.reason)
        self.assertEqual(result.output.evidence_items[0].relevance, "SUPPORTING")

    def test_quote_retains_negation_and_does_not_become_confirmed_fact(self):
        original = "The client did not disconnect on channel 100."
        candidates = self.retrieve([source("one", original)])
        rows = [{"evidence_id": candidates.evidence_items[0].evidence_id, "relevance": "DIRECT",
                 "confidence": "HIGH", "quote": original, "reason": "Source reports no disconnect"}]
        result = evaluate_text_candidates(self.state, self.request, candidates,
                                          fake_llm(json.dumps({"assessments": rows})))
        updated = apply_retrieval(self.state, self.request.request_id, result.output, usage=result.usage)
        self.assertEqual(updated.evidence_items[0].raw_excerpt, original)
        self.assertIn("did not disconnect", updated.evidence_items[0].extracted_fact)
        self.assertEqual(updated.confirmed_facts, [])


if __name__ == "__main__":
    unittest.main()