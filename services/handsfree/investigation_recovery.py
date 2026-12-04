"""Crash recovery for the investigation prototype.

A worker that died mid-run leaves its case in an active state (INVESTIGATING, RETRIEVING, ...) with a
claim that eventually goes stale. recover_interrupted() finds those cases and closes them as BLOCKED with
an audit decision, so the partial evidence can be drafted for human review instead of the case staying
"running" forever. It never resumes a model call and never invents results.
"""
from __future__ import annotations

import uuid

from .investigation_contracts import ACTIVE_STATUSES, CaseState, CustomerInput
from .investigation_controller import InvalidTransition, interrupt_run, resume_with_comment, retry_run
from .investigation_store import InvestigationConflict, InvestigationStore, InvalidInvestigationState

INTERRUPTED_REASON = "The investigation run was interrupted before it finished; partial results are kept."


class CaseBusy(InvestigationConflict):
    """Another worker holds the case; try again later."""


def _locked_transition(store: InvestigationStore, case_id: str, holder: str, change) -> CaseState:
    """Claim the case, apply `change(state)` to its stored state, save it and release the claim."""
    owner = store.claim(case_id, holder)
    if owner is not None:
        raise CaseBusy(f"case {case_id} is being worked on by {owner}")
    try:
        state = store.load(case_id)
        if state is None:
            raise InvalidTransition(f"no investigation state exists for case {case_id}")
        return store.save(change(state), expected_revision=state.revision)
    finally:
        store.release(case_id, holder)


def resume_case(store: InvestigationStore, case_id: str, comment: CustomerInput, *, source_snapshot: str,
                run_id: str | None = None, holder: str | None = None) -> CaseState:
    """A new customer comment for a case that was waiting or completed: start a new audited run that
    keeps the earlier evidence and findings. Raises InvalidTransition for a comment already handled or a
    case that is not waiting, and CaseBusy while another worker holds the case."""
    run_id = run_id or f"RUN-{uuid.uuid4().hex[:12]}"
    return _locked_transition(store, case_id, holder or f"resume-{uuid.uuid4().hex[:8]}",
                              lambda state: resume_with_comment(state, comment, run_id=run_id,
                                                                source_snapshot=source_snapshot))


def retry_case(store: InvestigationStore, case_id: str, *, reason: str, run_id: str | None = None,
               holder: str | None = None) -> CaseState:
    """An authorized retry of the same comment after a BLOCKED or INCONCLUSIVE run (for example after
    recover_interrupted): a new audited run, not a new customer trigger."""
    run_id = run_id or f"RUN-{uuid.uuid4().hex[:12]}"
    return _locked_transition(store, case_id, holder or f"retry-{uuid.uuid4().hex[:8]}",
                              lambda state: retry_run(state, run_id=run_id, reason=reason))


def recover_interrupted(store: InvestigationStore, *, stale_s: float | None = None,
                        now: float | None = None) -> list[str]:
    """Close every interrupted case as BLOCKED. Returns the case IDs that were recovered; a case that
    another worker claimed, finished or changed in the meantime is skipped, not forced."""
    recovered = []
    for case_id in store.interrupted(stale_s=stale_s, now=now):
        holder = f"recovery-{uuid.uuid4().hex[:8]}"
        if store.claim(case_id, holder) is not None:
            continue
        try:
            state = store.load(case_id)
            # Re-check under the claim: the worker may have finished between the scan and now.
            if state is None or state.status not in ACTIVE_STATUSES:
                continue
            store.save(interrupt_run(state, INTERRUPTED_REASON), expected_revision=state.revision)
            recovered.append(case_id)
        except (InvestigationConflict, InvalidInvestigationState):
            continue
        finally:
            store.release(case_id, holder)
    return recovered
