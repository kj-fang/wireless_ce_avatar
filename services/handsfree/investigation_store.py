from __future__ import annotations

import re
from pathlib import Path

from pydantic import ValidationError

from .investigation_contracts import CaseState
from .queue import _atomic_write, shared_file_lock


class InvestigationStoreError(RuntimeError):
    pass


class InvestigationConflict(InvestigationStoreError):
    pass


class InvalidInvestigationState(InvestigationStoreError):
    pass


class InvestigationStore:
    def __init__(self, handsfree_root: Path):
        self.root = Path(handsfree_root) / "investigation"
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, case_id: str) -> Path:
        if not isinstance(case_id, str) or re.fullmatch(r"[A-Za-z0-9]+", case_id) is None:
            raise ValueError("case_id must contain only ASCII letters and digits")
        return self.root / f"{case_id}.json"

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
        with shared_file_lock(path):
            current = self.load(validated.case_id)
            if expected_revision is None:
                if current is not None or validated.revision != 0:
                    raise InvestigationConflict("initial state must be new and have revision 0")
            elif (current is None or current.revision != expected_revision
                  or validated.revision != expected_revision + 1):
                raise InvestigationConflict("investigation state revision changed")
            _atomic_write(path, validated.model_dump_json(indent=2))
        return validated