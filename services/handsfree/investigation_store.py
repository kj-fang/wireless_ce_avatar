from __future__ import annotations

import os
import re
import time
from pathlib import Path

from pydantic import ValidationError

from .investigation_contracts import ACTIVE_STATUSES, EXPIRABLE_STATUSES, CaseState
from .queue import _atomic_write, _unlink_retry, shared_file_lock


class InvestigationStoreError(RuntimeError):
    pass


class InvestigationConflict(InvestigationStoreError):
    pass


class InvalidInvestigationState(InvestigationStoreError):
    pass


class InvestigationStore:
    """One versioned JSON snapshot per case under `<handsfree root>/investigation`.

    Concurrency follows the rest of Beacon's shared-folder storage: short read-modify-write
    transactions use queue.shared_file_lock, and a run that lasts minutes holds a per-case claim
    created with O_EXCL (the primitive HandsfreeStore.claim_case uses for posting)."""

    # An investigation is given an hour; renew() keeps the claim of a run that is still alive fresh.
    CLAIM_STALE_S = 3600
    # Finished cases are kept this long, like Beacon's finished case requests.
    KEEP_FINISHED_S = 7 * 24 * 3600
    # A temp file from an interrupted write is garbage after this long.
    TEMP_STALE_S = 3600

    def __init__(self, handsfree_root: Path):
        self.root = Path(handsfree_root) / "investigation"
        self.claims_dir = self.root / "claims"
        self.claims_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    def _path(self, case_id: str) -> Path:
        if not isinstance(case_id, str) or re.fullmatch(r"[A-Za-z0-9]+", case_id) is None:
            raise ValueError("case_id must contain only ASCII letters and digits")
        return self.root / f"{case_id}.json"

    def _claim_path(self, case_id: str) -> Path:
        self._path(case_id)
        return self.claims_dir / f"{case_id}.claim"

    def case_ids(self) -> list[str]:
        """Every case with a state file (quarantined `.corrupt-` copies are not cases)."""
        return sorted(path.stem for path in self.root.glob("*.json")
                      if re.fullmatch(r"[A-Za-z0-9]+", path.stem))

    # ------------------------------------------------------------------ state
    def load(self, case_id: str) -> CaseState | None:
        path = self._path(case_id)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            state = CaseState.model_validate_json(text)
        except ValidationError as error:
            raise InvalidInvestigationState(f"invalid investigation state for {case_id}") from error
        if state.case_id != case_id:
            raise InvalidInvestigationState("stored case ID does not match the requested case")
        return state

    def save(self, state: CaseState, *, expected_revision: int | None) -> CaseState:
        validated = CaseState.model_validate(state)
        path = self._path(validated.case_id)
        try:
            with shared_file_lock(path):
                current = self.load(validated.case_id)
                if expected_revision is None:
                    if current is not None or validated.revision != 0:
                        raise InvestigationConflict("initial state must be new and have revision 0")
                elif (current is None or current.revision != expected_revision
                      or validated.revision != expected_revision + 1):
                    raise InvestigationConflict("investigation state revision changed")
                _atomic_write(path, validated.model_dump_json(indent=2))
        except TimeoutError as error:
            # Nothing was written: another machine holds the file; the caller may retry.
            raise InvestigationConflict("investigation state is busy on another machine") from error
        return validated

    def quarantine(self, case_id: str) -> Path | None:
        """Set an unreadable state aside as `<case>.corrupt-<time>.json` (as queue.read_json_for_update
        does) so the case can start over without losing the evidence of what went wrong."""
        path = self._path(case_id)
        aside = path.with_name(f"{case_id}.corrupt-{int(time.time())}.json")
        try:
            with shared_file_lock(path):
                os.replace(path, aside)
        except FileNotFoundError:
            return None
        return aside

    # ------------------------------------------------------------------ per-case claim
    def claim(self, case_id: str, holder: str) -> str | None:
        """Take the case's run claim: None when taken, else who holds it. O_EXCL creation is atomic on
        the file server, so two machines cannot work on the same case at once. A claim older than
        CLAIM_STALE_S was left by a worker that died and is taken over."""
        path = self._claim_path(case_id)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - path.stat().st_mtime > self.CLAIM_STALE_S:
                        path.unlink()
                        continue
                    return path.read_text(encoding="utf-8").strip() or "another worker"
                except FileNotFoundError:
                    continue                    # released between our two calls: try again
                except OSError:
                    return "another worker"
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(holder)
            return None
        return "another worker"

    def renew(self, case_id: str, holder: str) -> bool:
        """Keep a live run's claim fresh. False when the claim is gone or now belongs to someone else."""
        path = self._claim_path(case_id)
        try:
            if path.read_text(encoding="utf-8").strip() != holder:
                return False
            os.utime(path)
        except OSError:
            return False
        return True

    def release(self, case_id: str, holder: str | None = None) -> None:
        """Drop the claim; with `holder` only if it is still ours."""
        path = self._claim_path(case_id)
        try:
            if holder is not None and path.read_text(encoding="utf-8").strip() != holder:
                return
        except OSError:
            return
        _unlink_retry(path)

    def is_claimed(self, case_id: str) -> bool:
        """True while a live (not stale) claim exists."""
        try:
            return time.time() - self._claim_path(case_id).stat().st_mtime <= self.CLAIM_STALE_S
        except OSError:
            return False

    # ------------------------------------------------------------------ lifecycle
    def interrupted(self, *, stale_s: float | None = None, now: float | None = None) -> list[str]:
        """Cases whose run stopped without finishing: still in an active state, no live claim, and not
        touched for `stale_s`. These are the candidates for recovery."""
        stale_s = self.CLAIM_STALE_S if stale_s is None else stale_s
        now = time.time() if now is None else now
        found = []
        for case_id in self.case_ids():
            try:
                state = self.load(case_id)
            except InvalidInvestigationState:
                continue
            if (state is not None and state.status in ACTIVE_STATUSES and not self.is_claimed(case_id)
                    and now - state.updated_at.timestamp() > stale_s):
                found.append(case_id)
        return found

    def purge(self, case_id: str) -> bool:
        """A case reset: remove the state and the claim whatever the status. True when a state existed."""
        path = self._path(case_id)
        with shared_file_lock(path):
            existed = path.exists()
            _unlink_retry(path)
        self.release(case_id)
        return existed

    def cleanup(self, *, retention_s: float | None = None, now: float | None = None) -> list[str]:
        """Delete finished states older than the retention period, plus leftover temp files. Active
        runs, cases waiting for the customer, claimed cases and unreadable states are never touched.
        Returns the case IDs that were deleted."""
        retention_s = self.KEEP_FINISHED_S if retention_s is None else retention_s
        now = time.time() if now is None else now
        removed = []
        for case_id in self.case_ids():
            if self.is_claimed(case_id):
                continue
            try:
                state = self.load(case_id)
            except InvalidInvestigationState:
                continue
            if (state is not None and state.status in EXPIRABLE_STATUSES
                    and now - state.updated_at.timestamp() > retention_s):
                path = self._path(case_id)
                with shared_file_lock(path):
                    if _unlink_retry(path):
                        removed.append(case_id)
        for leftover in self.root.glob(".*.tmp"):
            try:
                if now - leftover.stat().st_mtime > self.TEMP_STALE_S:
                    _unlink_retry(leftover)
            except OSError:
                continue
        return removed
