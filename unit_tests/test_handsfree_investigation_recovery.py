import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from services.handsfree.investigation_contracts import CaseState, EvidenceRequest
from services.handsfree.investigation_controller import (
    InvalidTransition, finalize_review_draft, interrupt_run,
)
from services.handsfree.investigation_recovery import INTERRUPTED_REASON, recover_interrupted
from services.handsfree.investigation_store import (
    InvalidInvestigationState, InvestigationConflict, InvestigationStore,
)
from unit_tests.test_handsfree_investigation_store import make_state

DAY = 24 * 3600
# make_state() was last updated on 2026-11-30 10:05 UTC.
UPDATED = datetime(2026, 11, 30, 10, 5, tzinfo=timezone.utc).timestamp()


def state_with(case_id, status, **changes):
    return make_state(case_id).model_copy(update={"status": status, **changes})


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = InvestigationStore(Path(self.temp.name))

    def put(self, case_id, status, **changes):
        self.store.save(state_with(case_id, status, **changes), expected_revision=None)

    def age_claim(self, case_id, seconds):
        path = self.store._claim_path(case_id)
        old = time.time() - seconds
        os.utime(path, (old, old))


class TestClaims(StoreCase):
    def test_only_one_worker_holds_a_case(self):
        self.assertIsNone(self.store.claim("C1", "pc-a"))
        self.assertEqual(self.store.claim("C1", "pc-b"), "pc-a")
        self.assertTrue(self.store.is_claimed("C1"))
        self.assertIsNone(self.store.claim("C2", "pc-b"))

    def test_release_only_drops_your_own_claim(self):
        self.store.claim("C1", "pc-a")
        self.store.release("C1", "pc-b")
        self.assertTrue(self.store.is_claimed("C1"))
        self.store.release("C1", "pc-a")
        self.assertFalse(self.store.is_claimed("C1"))
        self.assertIsNone(self.store.claim("C1", "pc-b"))

    def test_a_stale_claim_is_taken_over(self):
        self.store.claim("C1", "pc-a")
        self.age_claim("C1", self.store.CLAIM_STALE_S + 60)
        self.assertFalse(self.store.is_claimed("C1"))
        self.assertIsNone(self.store.claim("C1", "pc-b"))
        self.assertEqual(self.store.claim("C1", "pc-c"), "pc-b")

    def test_renew_keeps_a_long_run_alive_and_refuses_a_lost_claim(self):
        self.store.claim("C1", "pc-a")
        self.age_claim("C1", self.store.CLAIM_STALE_S - 60)
        self.assertTrue(self.store.renew("C1", "pc-a"))
        self.assertLess(time.time() - self.store._claim_path("C1").stat().st_mtime, 5)
        self.assertFalse(self.store.renew("C1", "pc-b"))
        self.store.release("C1")
        self.assertFalse(self.store.renew("C1", "pc-a"))

    def test_case_ids_are_validated(self):
        with self.assertRaises(ValueError):
            self.store.claim("../C1", "pc-a")


class TestSaveAndCorruption(StoreCase):
    def test_a_busy_lock_is_reported_as_a_retryable_conflict_and_nothing_is_written(self):
        with patch("services.handsfree.investigation_store.shared_file_lock", side_effect=TimeoutError("busy")):
            with self.assertRaises(InvestigationConflict):
                self.store.save(make_state("C1"), expected_revision=None)
        self.assertIsNone(self.store.load("C1"))

    def test_an_unreadable_state_can_be_set_aside_so_the_case_starts_over(self):
        self.put("C1", "INVESTIGATING")
        self.store._path("C1").write_text("{not json", encoding="utf-8")
        with self.assertRaises(InvalidInvestigationState):
            self.store.load("C1")
        aside = self.store.quarantine("C1")
        self.assertTrue(aside.exists() and ".corrupt-" in aside.name)
        self.assertIsNone(self.store.load("C1"))
        self.assertEqual(self.store.case_ids(), [])           # the set-aside copy is not a case
        self.assertIsNone(self.store.quarantine("C1"))

    def test_times_are_stored_in_utc(self):
        local = timezone(timedelta(hours=8))
        state = make_state("C1").model_copy(update={"created_at": datetime(2026, 11, 30, 18, 0, tzinfo=local),
                                                    "updated_at": datetime(2026, 11, 30, 18, 5, tzinfo=local)})
        self.store.save(CaseState.model_validate(state), expected_revision=None)
        text = self.store._path("C1").read_text(encoding="utf-8")
        self.assertIn('"created_at": "2026-11-30T10:00:00Z"', text)
        self.assertNotIn("+08:00", text)
        loaded = self.store.load("C1")
        self.assertEqual(loaded.updated_at, datetime(2026, 11, 30, 10, 5, tzinfo=timezone.utc))
        self.assertEqual(loaded.updated_at.utcoffset(), timedelta(0))


class TestCleanup(StoreCase):
    def test_only_old_finished_cases_are_deleted(self):
        now = UPDATED + 30 * DAY
        for case_id, status in {"DONE": "COMPLETED", "BLOCK": "BLOCKED", "INCON": "INCONCLUSIVE",
                                "WAIT": "WAITING_CUSTOMER", "RUN": "INVESTIGATING"}.items():
            self.put(case_id, status)
        removed = self.store.cleanup(now=now)
        self.assertEqual(sorted(removed), ["BLOCK", "DONE", "INCON"])
        # A customer request still outstanding and a run in progress are never aged out.
        self.assertEqual(self.store.case_ids(), ["RUN", "WAIT"])

    def test_recent_and_claimed_cases_are_kept(self):
        self.put("NEW", "COMPLETED")
        self.put("HELD", "COMPLETED")
        self.store.claim("HELD", "pc-a")
        self.assertEqual(self.store.cleanup(now=UPDATED + 3 * DAY), [])
        self.assertEqual(self.store.cleanup(now=UPDATED + 30 * DAY), ["NEW"])
        self.assertEqual(self.store.case_ids(), ["HELD"])

    def test_unreadable_states_and_fresh_temp_files_are_left_alone_but_stale_temp_files_go(self):
        self.put("BAD", "COMPLETED")
        self.store._path("BAD").write_text("{not json", encoding="utf-8")
        stale = self.store.root / ".C9.json.abcd1234.tmp"
        fresh = self.store.root / ".C8.json.abcd5678.tmp"
        stale.write_text("x", encoding="utf-8")
        fresh.write_text("x", encoding="utf-8")
        old = time.time() - 2 * self.store.TEMP_STALE_S
        os.utime(stale, (old, old))
        # retention 0 would delete any readable finished case; the unreadable one must still stay.
        self.assertEqual(self.store.cleanup(retention_s=0), [])
        self.assertTrue(self.store._path("BAD").exists())
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_a_case_reset_removes_state_and_claim_whatever_the_status(self):
        self.put("C1", "WAITING_CUSTOMER")
        self.store.claim("C1", "pc-a")
        self.assertTrue(self.store.purge("C1"))
        self.assertIsNone(self.store.load("C1"))
        self.assertFalse(self.store.is_claimed("C1"))
        self.assertFalse(self.store.purge("C1"))


class TestRecovery(StoreCase):
    def running_request(self):
        return EvidenceRequest.model_validate({
            "request_id": "ER01", "objective": "Find channel", "requested_fact": "Channel",
            "reason": "Check", "source_types": ["CUSTOMER_COMMENT"], "search_hints": ["channel"],
            "priority": "HIGH", "status": "RUNNING", "created_by": "INVESTIGATION",
        })

    def test_interrupt_run_blocks_the_case_and_marks_unfinished_requests(self):
        state = state_with("C1", "RETRIEVING", evidence_requests=[self.running_request()], current_round=1)
        stopped = interrupt_run(state, INTERRUPTED_REASON)
        self.assertEqual((stopped.status, stopped.stop_reason), ("BLOCKED", INTERRUPTED_REASON))
        self.assertEqual(stopped.evidence_requests[0].status, "ERROR")
        self.assertEqual(stopped.revision, state.revision + 1)
        self.assertEqual(stopped.agent_decisions[-1].decision, "RUN_INTERRUPTED")
        self.assertEqual(stopped.current_round, 1)
        # The partial results can still be drafted for review.
        self.assertIn(INTERRUPTED_REASON, finalize_review_draft(stopped).review_draft.body)

    def test_only_unfinished_runs_can_be_interrupted(self):
        for status in ("COMPLETED", "WAITING_CUSTOMER", "BLOCKED", "INCONCLUSIVE"):
            with self.assertRaises(InvalidTransition):
                interrupt_run(state_with("C1", status), "x")
        with self.assertRaises(InvalidTransition):
            interrupt_run(state_with("C1", "INVESTIGATING"), "  ")

    def test_recover_interrupted_closes_only_dead_runs(self):
        now = UPDATED + 3 * 3600
        self.put("DEAD", "INVESTIGATING")
        self.put("LIVE", "RETRIEVING")
        self.store.claim("LIVE", "pc-a")                     # a worker still holds it
        self.put("FRESH", "ANALYZING_LOG")
        self.put("DONE", "COMPLETED")
        self.put("WAIT", "WAITING_CUSTOMER")
        self.assertEqual(self.store.interrupted(now=now), ["DEAD", "FRESH"])
        self.assertEqual(self.store.interrupted(now=UPDATED + 60), [])
        self.assertEqual(recover_interrupted(self.store, now=now), ["DEAD", "FRESH"])
        self.assertEqual(self.store.load("DEAD").status, "BLOCKED")
        self.assertEqual(self.store.load("LIVE").status, "RETRIEVING")
        self.assertEqual((self.store.load("DONE").status, self.store.load("WAIT").status),
                         ("COMPLETED", "WAITING_CUSTOMER"))
        self.assertEqual(self.store.load("DEAD").revision, 1)
        self.assertFalse(self.store.is_claimed("DEAD"))      # the recovery claim is released
        self.assertEqual(recover_interrupted(self.store, now=now), [])    # idempotent

    def test_a_worker_that_finishes_during_the_scan_is_not_overwritten(self):
        self.put("C1", "INVESTIGATING")
        original = self.store.load

        def finished_meanwhile(case_id):
            state = original(case_id)
            if state is not None and state.status == "INVESTIGATING" and self.store.is_claimed(case_id):
                done = state.model_copy(update={"status": "COMPLETED"})
                self.store._path(case_id).write_text(done.model_dump_json(), encoding="utf-8")
                return done
            return state

        with patch.object(self.store, "load", side_effect=finished_meanwhile):
            self.assertEqual(recover_interrupted(self.store, now=UPDATED + 3 * 3600, stale_s=60), [])
        self.assertEqual(original("C1").status, "COMPLETED")

    def test_a_claim_taken_by_another_worker_skips_recovery(self):
        self.put("C1", "INVESTIGATING")
        with patch.object(self.store, "interrupted", return_value=["C1"]):
            self.store.claim("C1", "pc-a")
            self.assertEqual(recover_interrupted(self.store), [])
        self.assertEqual(self.store.load("C1").status, "INVESTIGATING")


if __name__ == "__main__":
    unittest.main()
