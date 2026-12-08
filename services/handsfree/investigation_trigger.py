"""Decide whether a case's comments should start, resume or skip an investigation run.

Pure and read-only: it looks at the case's comment rows (the [timestamp, author type, text] shape the
case reader already uses) and at what the investigation state has already handled. It never calls IPS or a
model and never changes state; the caller applies the decision with the controller/recovery functions.

Rules (workpad section 13):
- The trigger is the latest *customer* comment, even when a later Intel comment exists.
- No customer comment: the existing Beacon flow runs unchanged (NO_CUSTOMER_COMMENT).
- A comment already handled (same ID and text) is not repeated, so an Intel comment alone, or a re-scan,
  never starts a new run (ALREADY_HANDLED).
- A new comment on a case with no state starts a case (NEW_CASE); on a case with state it resumes it
  (RESUME).

Test override (AVATAR_INVESTIGATION_TEST_ANY_AUTHOR=1, default off): when a tester posts their own
Intel-authored comment on a test case instead of a real customer reply, that comment is normally invisible
to this module (by design — see above). The override widens "customer" to any author so a self-authored
test comment can be used as the trigger. It must never be set on a server that also serves real cases: an
Intel note on a real case would then incorrectly start or resume an investigation run.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Literal

from .case_reader import _CUSTOMER_AUTHOR_PREFIXES, _normalize_comments, _timestamp_key
from .investigation_contracts import CaseState, CustomerInput

TriggerKind = Literal["NO_CUSTOMER_COMMENT", "ALREADY_HANDLED", "NEW_CASE", "RESUME"]
MAX_COMMENT_CHARS = 4000


@dataclass(frozen=True)
class TriggerDecision:
    kind: TriggerKind
    comment: CustomerInput | None = None
    source_snapshot: str | None = None


TEST_ANY_AUTHOR_ENV = "AVATAR_INVESTIGATION_TEST_ANY_AUTHOR"


def test_any_author_enabled(environ) -> bool:
    return str(environ.get(TEST_ANY_AUTHOR_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def _is_customer(row: dict, *, any_author: bool = False) -> bool:
    # Same allowlist as the existing flow: Customer and Partner* authors; Intel-side rows (which may be
    # private) and unknown authors never count as a customer comment — unless the test override is on.
    if any_author:
        return bool(row["author"].strip()) or bool(row["text"].strip())
    return row["author"].strip().lower().startswith(_CUSTOMER_AUTHOR_PREFIXES)


def comment_id(row: dict) -> str:
    """IPS comments carry no ID, so derive a stable one from the timestamp and the text."""
    digest = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()[:12]
    return f"{row['ts']}#{digest}"


def snapshot_of(rows: list[dict]) -> str:
    """Changes whenever any comment (customer or Intel) is added, removed or edited."""
    payload = "\n".join(f"{row['ts']}|{row['author']}|{row['text']}" for row in rows)
    return "comments-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def select_trigger(comments: Any, state: CaseState | None = None, trigger_update: str = "",
                   any_author: bool = False) -> TriggerDecision:
    """`trigger_update` is the auto-scan comment timestamp: when a customer comment carries it, that
    comment is the trigger, otherwise the latest customer comment (same choice as the existing flow).
    `any_author`: the test override above — pass True only from a non-production test path."""
    rows = _normalize_comments(comments)
    customer_rows = [row for row in rows if _is_customer(row, any_author=any_author)]
    if not customer_rows:
        return TriggerDecision("NO_CUSTOMER_COMMENT")
    trigger_key = _timestamp_key(trigger_update)
    latest = next((row for row in reversed(customer_rows)
                   if trigger_key and _timestamp_key(row["ts"]) == trigger_key), customer_rows[-1])
    snapshot = snapshot_of(rows)
    comment = CustomerInput(
        comment_id=comment_id(latest), source_reference=f"ips/comment/{comment_id(latest)}",
        text=latest["text"][:MAX_COMMENT_CHARS],
    )
    if state is None:
        return TriggerDecision("NEW_CASE", comment, snapshot)
    handled = {(item.comment_id, item.text) for item in [state.customer_input, *state.previous_inputs]}
    if (comment.comment_id, comment.text) in handled:
        return TriggerDecision("ALREADY_HANDLED", comment, snapshot)
    return TriggerDecision("RESUME", comment, snapshot)


SHADOW_ENV = "AVATAR_INVESTIGATION_SHADOW"


def shadow_enabled(environ) -> bool:
    return str(environ.get(SHADOW_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def shadow_note(comments: Any, trigger_update: str = "", *, any_author: bool = False) -> str:
    """One progress line saying what the investigation flow would do for this case. Observation only: the
    caller changes nothing, and the existing Beacon flow runs exactly as before."""
    decision = select_trigger(comments, None, trigger_update, any_author=any_author)
    if decision.kind == "NO_CUSTOMER_COMMENT":
        return "investigation shadow: no customer comment, existing flow only"
    return (f"investigation shadow: would start a case on customer comment {decision.comment.comment_id} "
            f"(snapshot {decision.source_snapshot}); existing flow unchanged")
