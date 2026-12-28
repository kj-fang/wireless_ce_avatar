import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from pydantic import ValidationError

import hashlib
import uuid

from services.handsfree.investigation_contracts import (
    CaseState, EvidenceItem, EvidenceRequest, LogAnalyzerInput,
)
from services.handsfree.investigation_controller import InvalidTransition, _update
from services.handsfree.investigation_store import (
    InvalidInvestigationState, InvestigationConflict, InvestigationStore,
)


def make_state(case_id="01090001", revision=0):
    return CaseState.model_validate({
        "case_id": case_id,
        "run_id": "RUN-01",
        "customer_input": {"comment_id": "COMMENT-01", "source_reference": "COMMENT-01", "text": "Please investigate"},
        "created_at": "2026-11-30T10:00:00Z",
        "updated_at": "2026-11-30T10:05:00Z",
        "revision": revision,
    })


# A test-only way into ANALYZING_LOG with a pasted log text. The investigation itself reaches that state through
# apply_retrieval (a log candidate) and log_analysis_handoff; this older shortcut had no caller outside the tests.
def begin_log_analysis(state: CaseState, text: str, *, source_reference: str,
                       analysis_objective: str) -> tuple[CaseState, LogAnalyzerInput]:
    state = CaseState.model_validate(state)
    if state.status != "INVESTIGATING":
        raise InvalidTransition("log analysis can only be dispatched during investigation")
    if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
        raise InvalidTransition("log input must contain 1 to 100000 characters")
    if not source_reference.strip() or not analysis_objective.strip():
        raise InvalidTransition("log source and analysis objective are required")
    if any(item.source_reference == source_reference for item in state.evidence_items):
        raise InvalidTransition("this log source has already been attached to the case")
    lines = text.splitlines()
    request = EvidenceRequest(
        request_id=f"log-request-{uuid.uuid4().hex}",
        objective="Analyze the supplied log excerpt within the case scope",
        requested_fact=analysis_objective, reason="Investigation supplied a scoped log objective",
        source_types=["LOG_FILE"], log_categories=["connectivity"],
        priority="HIGH", status="RUNNING", created_by="ORCHESTRATOR",
    )
    evidence = EvidenceItem(
        evidence_id=f"log-evidence-{uuid.uuid4().hex}", request_id=request.request_id,
        source_type="LOG_FILE", source_reference=source_reference,
        source_location={"line_start": 1, "line_end": max(1, len(lines))},
        extracted_fact="User-supplied parsed log excerpt; analysis pending.", raw_excerpt=text,
        relevance="CONTEXT_ONLY", confidence="UNKNOWN", modality="LOG",
        integrity_notes="Scoped text excerpt supplied for the configured Log Agent; model analysis is unverified.",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(), access_scope="case",
        skill_filter_trace=[{"category_ids": ["connectivity"], "skill_id": "connection_flow",
                     "fingerprint": "a" * 64, "keywords": ["TEST_EVENT"], "exclusive": [],
                     "matched_lines": 1, "retained_lines": len(lines)}],
    )
    next_state = _update(
        state, status="ANALYZING_LOG",
        evidence_requests=[*state.evidence_requests, request], evidence_items=[*state.evidence_items, evidence],
    )
    handoff = LogAnalyzerInput(
        schema_version="1", case_id=state.case_id, run_id=state.run_id,
        handoff_id=f"log-input-{uuid.uuid4().hex}", state_revision=next_state.revision,
        role="LOG_ANALYZER", evidence_id=evidence.evidence_id, source_reference=source_reference,
        source_location=evidence.source_location, analysis_objective=analysis_objective,
        allowed_reference_ids=[evidence.evidence_id],
    )
    return next_state, handoff


class TestInvestigationStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = InvestigationStore(Path(self.temp.name))

    def test_create_load_and_update(self):
        state = make_state()
        self.assertIsNone(self.store.load(state.case_id))
        self.store.save(state, expected_revision=None)
        self.assertEqual(self.store.load(state.case_id), state)
        updated = state.model_copy(update={"revision": 1, "status": "ROUTING"})
        self.store.save(updated, expected_revision=0)
        self.assertEqual(self.store.load(state.case_id), updated)
        with self.assertRaises(InvestigationConflict):
            self.store.save(state, expected_revision=None)

    def test_rejects_stale_revision_and_invalid_state(self):
        state = make_state()
        self.store.save(state, expected_revision=None)
        with self.assertRaises(InvestigationConflict):
            self.store.save(state.model_copy(update={"revision": 2}), expected_revision=0)
        invalid = state.model_copy(update={"revision": 1, "current_round": 4})
        with self.assertRaises(ValidationError):
            self.store.save(invalid, expected_revision=0)
        self.assertEqual(self.store.load(state.case_id), state)

    def test_corrupt_file_is_not_overwritten(self):
        path = self.store.root / "01090001.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(InvalidInvestigationState):
            self.store.load("01090001")
        with self.assertRaises(InvalidInvestigationState):
            self.store.save(make_state(), expected_revision=None)
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_rejects_unsafe_case_ids(self):
        for case_id in ("../case", "A-B", "", "0109/0001"):
            with self.subTest(case_id=case_id), self.assertRaises(ValueError):
                self.store.load(case_id)

    def test_failed_write_preserves_previous_state(self):
        state = make_state()
        self.store.save(state, expected_revision=None)
        with patch("services.handsfree.investigation_store._atomic_write", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.store.save(state.model_copy(update={"revision": 1}), expected_revision=0)
        self.assertEqual(self.store.load(state.case_id), state)

    def test_competing_writers_cannot_both_update_same_revision(self):
        state = make_state()
        self.store.save(state, expected_revision=None)
        barrier = Barrier(2)

        def update(status):
            writer = InvestigationStore(Path(self.temp.name))
            next_state = state.model_copy(update={"revision": 1, "status": status})
            barrier.wait()
            try:
                writer.save(next_state, expected_revision=0)
                return "saved"
            except InvestigationConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(update, ("ROUTING", "BLOCKED")))
        self.assertCountEqual(outcomes, ["saved", "conflict"])
        self.assertEqual(self.store.load(state.case_id).revision, 1)


if __name__ == "__main__":
    unittest.main()