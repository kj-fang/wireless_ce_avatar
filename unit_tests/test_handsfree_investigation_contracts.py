import copy
import json
import re
import unittest
from pathlib import Path

from pydantic import ValidationError

from services.handsfree.investigation_contracts import (
    AgentDecision, CaseState, CustomerInformationRequest, EvidenceItem, EvidenceRequest,
    EvidenceRetrievalInput, EvidenceRetrievalOutput, Hypothesis, InvestigationInput, InvestigationOutput,
    LogAnalyzerInput, LogAnalyzerOutput, LogFinding, ModelCallUsage, QuestionAnswerInput,
    QuestionAnswerOutput, Statement,
)


class TestEvidenceContracts(unittest.TestCase):
    def setUp(self):
        self.request = {
            "request_id": "ER-003",
            "objective": "Determine whether the failed case used a DFS operating channel",
            "requested_fact": "Operating channel used by the failed case",
            "reason": "Compare passing and failing operating channels",
            "source_types": ["CUSTOMER_COMMENT", "SCREENSHOT", "LOG_FILE"],
            "search_hints": ["operating channel", "channel", "P2P", "Miracast"],
            "time_range": None,
            "related_hypothesis_ids": ["H-002"],
            "priority": "HIGH",
            "status": "PENDING",
            "created_by": "INVESTIGATION",
        }
        self.evidence = {
            "evidence_id": "E-012",
            "request_id": "ER-003",
            "source_type": "SCREENSHOT",
            "source_reference": "customer_comment_15/image_1",
            "source_location": {"image_id": "image_1", "region": None},
            "extracted_fact": "The screenshot shows Channel: 100 and Status: Failed",
            "raw_excerpt": "Channel: 100; Status: Failed",
            "relevance": "DIRECT",
            "confidence": "HIGH",
            "timestamp": None,
            "modality": "IMAGE",
            "integrity_notes": "Synthetic example; validate visual reading against original image",
            "content_hash": "sha256:<content-hash>",
            "access_scope": "case",
        }

    def test_workpad_examples_round_trip(self):
        for model, payload in ((EvidenceRequest, self.request), (EvidenceItem, self.evidence)):
            with self.subTest(model=model.__name__):
                record = model.model_validate(payload)
                self.assertEqual(model.model_validate_json(record.model_dump_json()), record)

    def test_request_rejects_invalid_status_source_and_extra_fields(self):
        for changes in ({"status": "DONE"}, {"source_types": ["UNKNOWN"]},
                        {"source_types": []}, {"unexpected": True}, {"request_id": " "}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                EvidenceRequest.model_validate({**self.request, **changes})

    def test_request_validates_timezone_and_time_order(self):
        valid = {"start": "2026-11-30T10:00:00Z", "end": "2026-11-30T10:05:00Z"}
        self.assertIsNotNone(EvidenceRequest.model_validate({**self.request, "time_range": valid}).time_range)
        for time_range in (
            {"start": valid["end"], "end": valid["start"]},
            {"start": "2026-11-30T10:00:00", "end": valid["end"]},
        ):
            with self.subTest(time_range=time_range), self.assertRaises(ValidationError):
                EvidenceRequest.model_validate({**self.request, "time_range": time_range})

    def test_evidence_requires_source_and_valid_enums(self):
        for changes in ({"source_reference": ""}, {"request_id": ""},
                        {"relevance": "CERTAIN"}, {"confidence": "CERTAIN"},
                        {"modality": "VIDEO"}, {"extra": "value"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                EvidenceItem.model_validate({**self.evidence, **changes})

    def test_evidence_validates_line_ranges(self):
        for location in ({"line_start": 5}, {"line_start": 5, "line_end": 4},
                         {"line_start": 0, "line_end": 1}):
            with self.subTest(location=location), self.assertRaises(ValidationError):
                EvidenceItem.model_validate({**self.evidence, "source_location": location})
        record = EvidenceItem.model_validate({**self.evidence, "source_location": {
            "line_start": 100, "line_end": 180,
        }})
        self.assertEqual(record.source_location.line_start, 100)


class TestCaseState(unittest.TestCase):
    def setUp(self):
        evidence_fixture = TestEvidenceContracts()
        evidence_fixture.setUp()
        reasoning_fixture = TestReasoningContracts()
        reasoning_fixture.setUp()
        self.payload = {
            "case_id": "CASE-001", "run_id": "RUN-01",
            "customer_input": {"comment_id": "COMMENT-01", "source_reference": "COMMENT-01", "text": "Please investigate"},
            "created_at": "2026-11-30T10:00:00Z", "updated_at": "2026-11-30T10:05:00Z",
            "evidence_requests": [evidence_fixture.request], "evidence_items": [evidence_fixture.evidence],
            "hypotheses": [reasoning_fixture.hypothesis], "confirmed_facts": [reasoning_fixture.statement],
        }

    def test_round_trip_and_default_round_limit(self):
        record = CaseState.model_validate(self.payload)
        self.assertEqual(record.max_rounds, 3)
        self.assertEqual(CaseState.model_validate_json(record.model_dump_json()), record)

    def test_revalidates_mutated_state_at_boundary(self):
        record = CaseState.model_validate(self.payload)
        record.evidence_items[0].request_id = "ER-MISSING"
        with self.assertRaises(ValidationError):
            CaseState.model_validate(record)

    def test_optional_budget_requires_currency_for_cost(self):
        CaseState.model_validate({**self.payload, "budgets": {"max_cost": "2.50", "currency": "USD"}})
        for budgets in ({"max_cost": "2.50"}, {"max_total_tokens": 0}, {"max_elapsed_seconds": -1}):
            with self.subTest(budgets=budgets), self.assertRaises(ValidationError):
                CaseState.model_validate({**self.payload, "budgets": budgets})

    def test_rejects_missing_cross_object_references(self):
        variants = []
        missing_request = copy.deepcopy(self.payload)
        missing_request["evidence_items"][0]["request_id"] = "ER-MISSING"
        variants.append(missing_request)
        missing_evidence = copy.deepcopy(self.payload)
        missing_evidence["confirmed_facts"][0]["evidence_ids"] = ["E-MISSING"]
        variants.append(missing_evidence)
        missing_hypothesis = copy.deepcopy(self.payload)
        missing_hypothesis["evidence_requests"][0]["related_hypothesis_ids"] = ["H-MISSING"]
        variants.append(missing_hypothesis)
        missing_support = copy.deepcopy(self.payload)
        missing_support["hypotheses"][0]["supporting_evidence"] = ["E-MISSING"]
        variants.append(missing_support)
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                CaseState.model_validate(payload)

    def test_rejects_duplicate_ids_and_invalid_state(self):
        duplicate = copy.deepcopy(self.payload)
        duplicate["evidence_items"].append(copy.deepcopy(duplicate["evidence_items"][0]))
        for changes in ({"current_round": 4}, {"status": "DONE"}, {"route": "OTHER"},
                        {"updated_at": "2026-11-30T09:00:00Z"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                CaseState.model_validate({**self.payload, **changes})
        with self.assertRaises(ValidationError):
            CaseState.model_validate(duplicate)

    def test_case_fact_requires_direct_not_context_only_evidence(self):
        payload = copy.deepcopy(self.payload)
        payload["evidence_items"][0]["relevance"] = "CONTEXT_ONLY"
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["evidence_items"][0]["relevance"] = "NOT_RELEVANT"
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)

    def test_echo_knowledge_requires_registered_response(self):
        payload = copy.deepcopy(self.payload)
        payload["echo_knowledge"] = [{
            "statement_id": "S-ECHO", "kind": "FACT", "text": "General Echo knowledge",
            "confidence": "HIGH", "origin": "ECHO_KNOWLEDGE", "echo_response_ref": "ECHO-01",
        }]
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["echo_response_refs"] = ["ECHO-01"]
        CaseState.model_validate(payload)
        payload["confirmed_facts"].append(payload["echo_knowledge"].pop())
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)

    def test_log_findings_and_usage_references_are_case_scoped(self):
        payload = copy.deepcopy(self.payload)
        payload["log_findings"] = [{
            "finding_id": "LF-01", "evidence_id": "E-012", "analysis_objective": "Inspect log",
        }]
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["evidence_items"][0]["source_type"] = "LOG_SECTION"
        payload["confirmed_facts"][0]["evidence_ids"] = []
        payload["confirmed_facts"][0]["finding_ids"] = ["LF-01"]
        CaseState.model_validate(payload)
        payload["usage_call_ids"] = ["UC-MISSING"]
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)

    def test_usage_must_belong_to_case_and_decision_references_must_exist(self):
        payload = copy.deepcopy(self.payload)
        payload["usage_calls"] = [{
            "call_id": "UC-01", "case_id": "OTHER", "run_id": "RUN-01", "state_revision": 0,
            "state": "ROUTING", "round": 0, "role": "ORCHESTRATOR", "attempt": 1,
            "status": "FAILED", "usage_status": "UNAVAILABLE", "source": "no response",
            "started_at": "2026-11-30T10:00:00Z",
        }]
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["usage_calls"][0]["case_id"] = "CASE-001"
        payload["agent_decisions"] = [{
            "decision_id": "D-01", "agent": "ORCHESTRATOR", "input_reference": "COMMENT-01",
            "decision": "DEBUG_REQUIRED", "reason": "Customer reports a failure",
            "output_reference": "CASE-001@1", "timestamp": "2026-11-30T10:00:00Z",
            "state_revision": 1, "usage_call_ids": ["UC-MISSING"],
        }]
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["agent_decisions"][0]["usage_call_ids"] = ["UC-01"]
        CaseState.model_validate(payload)

    def test_rejected_hypothesis_reference_must_have_rejected_status(self):
        payload = {**copy.deepcopy(self.payload), "rejected_hypotheses": ["H-002"]}
        with self.assertRaises(ValidationError):
            CaseState.model_validate(payload)
        payload["hypotheses"][0]["status"] = "REJECTED"
        CaseState.model_validate(payload)


class TestHandoffContracts(unittest.TestCase):
    def setUp(self):
        workpad = Path(__file__).resolve().parents[1] / "docs" / "multi-agent-investigation-workpad.md"
        content = workpad.read_text(encoding="utf-8")
        examples_section = content.split("### Example JSON Handoffs", 1)[1].split("## 11. CaseState Design", 1)[0]
        self.examples = [json.loads(block) for block in re.findall(r"```json\s*\n(.*?)\n```", examples_section, re.DOTALL)]

    def test_all_seven_workpad_handoffs_validate(self):
        models = (
            QuestionAnswerInput, InvestigationInput, EvidenceRetrievalInput, LogAnalyzerInput,
            LogAnalyzerOutput, InvestigationOutput, CustomerInformationRequest,
        )
        self.assertEqual(len(self.examples), len(models))
        for model, payload in zip(models, self.examples):
            with self.subTest(model=model.__name__):
                record = model.model_validate(payload)
                self.assertEqual(model.model_validate_json(record.model_dump_json()), record)

    def test_rejects_wrong_role_invalid_state_and_missing_request(self):
        payload = self.examples[5]
        for changes in ({"role": "LOG_ANALYZER"}, {"status": "DONE"},
                        {"status": "NEED_EVIDENCE"}, {"missing_information": []}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                InvestigationOutput.model_validate({**payload, **changes})

    def test_echo_answer_does_not_require_document_citation(self):
        payload = {**self.examples[0], "status": "ANSWERED", "answer": "Echo answer",
                   "echo_response_ref": "ECHO-01"}
        for field in ("question", "allowed_kb_scope", "context_refs"):
            payload.pop(field)
        self.assertEqual(QuestionAnswerOutput.model_validate(payload).citations, [])
        with self.assertRaises(ValidationError):
            QuestionAnswerOutput.model_validate({**payload, "echo_response_ref": None})

    def test_customer_request_cannot_skip_review_or_change_case(self):
        for changes in ({"review_required": False}, {"resume_case_id": "OTHER"}, {"requested_items": []}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                CustomerInformationRequest.model_validate({**self.examples[6], **changes})

    def test_retrieval_distinguishes_not_found_partial_and_error(self):
        payload = {key: value for key, value in self.examples[2].items() if key != "request"}
        payload["status"] = "NOT_FOUND"
        self.assertEqual(EvidenceRetrievalOutput.model_validate(payload).status, "NOT_FOUND")
        self.assertEqual(EvidenceRetrievalOutput.model_validate({**payload, "status": "NO_LITERAL_MATCH"}).status,
                 "NO_LITERAL_MATCH")
        candidate = {"evidence_id": "E-013", "source_reference": "attachment-2",
                     "source_location": {"line_start": 100, "line_end": 180}}
        found = {**payload, "status": "FOUND", "log_candidates": [candidate]}
        self.assertEqual(EvidenceRetrievalOutput.model_validate(found).log_candidates[0].evidence_id, "E-013")
        for changes in ({"status": "FOUND"}, {"status": "ERROR"}, {"status": "PARTIAL"},
                        {"status": "NOT_FOUND", "log_candidates": [candidate]}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                EvidenceRetrievalOutput.model_validate({**payload, **changes})
        partial = EvidenceRetrievalOutput.model_validate({**found, "status": "PARTIAL", "reason": "One image failed"})
        self.assertEqual(partial.reason, "One image failed")


class TestAgentOutputContracts(unittest.TestCase):
    def test_log_finding_preserves_observations_and_unknowns(self):
        payload = {
            "finding_id": "LF-01", "evidence_id": "E-013",
            "analysis_objective": "Find the operating channel at failure",
            "observations": [{"text": "Operating channel 100 was logged",
                              "source_location": {"line_start": 142, "line_end": 142}}],
            "interpretations": [], "unknowns": ["Reason for failure"],
            "timestamps": ["2026-11-30T10:02:00Z"], "event_names": ["channel"],
            "status_codes": [], "source_locations": [{"line_start": 142, "line_end": 142}],
        }
        record = LogFinding.model_validate(payload)
        self.assertEqual(LogFinding.model_validate_json(record.model_dump_json()), record)
        self.assertEqual(record.observations[0].source_location.line_start, 142)
        with self.assertRaises(ValidationError):
            LogFinding.model_validate({**payload, "observations": [{"text": "Missing location"}]})

    def test_decision_requires_valid_revision_and_aware_timestamp(self):
        payload = {
            "decision_id": "D-01", "agent": "INVESTIGATION", "input_reference": "CASE-001@1",
            "decision": "NEED_EVIDENCE", "reason": "Channel is missing",
            "output_reference": "ER-003", "timestamp": "2026-11-30T10:00:00Z",
            "state_revision": 1, "usage_call_ids": ["UC-01"],
        }
        self.assertEqual(AgentDecision.model_validate(payload).usage_call_ids, ["UC-01"])
        for changes in ({"state_revision": -1}, {"timestamp": "2026-11-30T10:00:00"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                AgentDecision.model_validate({**payload, **changes})

    def test_echo_unavailable_usage_stays_unknown(self):
        payload = {
            "call_id": "UC-01", "case_id": "CASE-001", "run_id": "RUN-01",
            "state_revision": 2, "state": "QUESTION_ANSWERING", "round": 0,
            "role": "QUESTION_ANSWER", "provider": "Echo MCP", "model_or_deployment": None,
            "attempt": 1, "status": "SUCCEEDED", "input_tokens": None, "output_tokens": None,
            "cache_read_tokens": None, "cache_write_tokens": None, "total_tokens": None,
            "usage_status": "UNAVAILABLE", "source": "Echo did not expose usage",
            "started_at": "2026-11-30T10:00:00Z", "duration_ms": 1250,
        }
        record = ModelCallUsage.model_validate(payload)
        self.assertIsNone(record.total_tokens)
        self.assertEqual(ModelCallUsage.model_validate_json(record.model_dump_json()), record)
        with self.assertRaises(ValidationError):
            ModelCallUsage.model_validate({**payload, "total_tokens": 0})
        for changes in ({"usage_status": "PARTIAL"}, {"attempt": 0},
                        {"input_tokens": -1, "usage_status": "PARTIAL"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ModelCallUsage.model_validate({**payload, **changes})
        partial = ModelCallUsage.model_validate({**payload, "usage_status": "PARTIAL", "input_tokens": 0})
        self.assertEqual(partial.input_tokens, 0)
        self.assertIsNone(partial.total_tokens)
        with self.assertRaises(ValidationError):
            ModelCallUsage.model_validate({**payload, "usage_status": "REPORTED", "input_tokens": 12})
        reported = ModelCallUsage.model_validate({
            **payload, "usage_status": "REPORTED", "input_tokens": 12, "output_tokens": 3,
            "total_tokens": 15,
        })
        self.assertEqual(reported.total_tokens, 15)


class TestReasoningContracts(unittest.TestCase):
    def setUp(self):
        self.statement = {
            "statement_id": "S-001",
            "kind": "FACT",
            "text": "The failure log shows channel 100",
            "evidence_ids": ["E-012"],
            "confidence": "HIGH",
            "origin": "CASE_EVIDENCE",
        }
        self.hypothesis = {
            "hypothesis_id": "H-002",
            "description": "The operating channel may affect the failure",
            "status": "ACTIVE",
            "confidence": "LOW",
            "supporting_evidence": ["E-012"],
            "contradicting_evidence": [],
            "missing_evidence": ["Passing-case operating channel"],
            "created_by": "INVESTIGATION",
            "created_at": "2026-11-30T10:00:00Z",
            "updated_at": "2026-11-30T10:05:00Z",
        }

    def test_case_fact_and_inference_require_case_references(self):
        self.assertEqual(Statement.model_validate(self.statement).evidence_ids, ["E-012"])
        for kind in ("FACT", "INFERENCE"):
            with self.subTest(kind=kind), self.assertRaises(ValidationError):
                Statement.model_validate({**self.statement, "kind": kind, "evidence_ids": []})
        finding = Statement.model_validate({
            **self.statement, "evidence_ids": [], "finding_ids": ["LF-01"],
        })
        self.assertEqual(finding.finding_ids, ["LF-01"])

    def test_echo_knowledge_requires_response_not_document_citation(self):
        payload = {
            **self.statement, "origin": "ECHO_KNOWLEDGE", "evidence_ids": [],
            "echo_response_ref": "ECHO-01",
        }
        record = Statement.model_validate(payload)
        self.assertEqual(record.echo_response_ref, "ECHO-01")
        with self.assertRaises(ValidationError):
            Statement.model_validate({**payload, "echo_response_ref": None})

    def test_hypothesis_statement_requires_hypothesis_id(self):
        payload = {**self.statement, "kind": "HYPOTHESIS", "evidence_ids": []}
        with self.assertRaises(ValidationError):
            Statement.model_validate(payload)
        self.assertEqual(Statement.model_validate({**payload, "hypothesis_id": "H-002"}).hypothesis_id, "H-002")

    def test_hypothesis_round_trip_and_invalid_fields(self):
        record = Hypothesis.model_validate(self.hypothesis)
        self.assertEqual(Hypothesis.model_validate_json(record.model_dump_json()), record)
        for changes in ({"status": "CONFIRMED"}, {"confidence": "CERTAIN"},
                        {"updated_at": "2026-11-30T09:00:00Z"},
                        {"created_at": "2026-11-30T10:00:00"}, {"extra": "value"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                Hypothesis.model_validate({**self.hypothesis, **changes})


if __name__ == "__main__":
    unittest.main()