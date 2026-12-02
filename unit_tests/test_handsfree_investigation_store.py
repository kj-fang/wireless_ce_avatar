import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from pydantic import ValidationError

from services.handsfree.investigation_contracts import CaseState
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