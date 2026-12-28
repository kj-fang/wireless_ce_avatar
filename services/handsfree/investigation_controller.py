from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Literal

from .investigation_contracts import (
    CaseState, CustomerInput, EchoAdvice, EchoAnswer, EvidenceItem, EvidenceRequest, EvidenceRetrievalOutput,
    HypothesisProposal, Hypothesis, InvestigationOutput, AgentDecision, LogAnalyzerInput, LogAnalyzerOutput, ModelCallUsage,
    QuestionAnswerOutput, ReviewDraft, HistoryAnswer,
)


class InvalidTransition(ValueError):
    pass


_REVIEW_NOTES = ["INTERNAL REVIEW ONLY. This is a manual test, not a customer response.",
                 "Technical review: pending human approval."]
_QUESTION_SECTION_NOTE = ("Question classification and raw Echo response. For the reviewer only — "
                          "do NOT copy this section into a reply the customer can see.")
_ECHO_SECTION_NOTE = ("Echo answers may contain Intel-internal engineering information. "
                      "For the reviewer only — do NOT copy this section into a reply the customer can see.")


def _echo_section(lines: list[str], note: str) -> list[str]:
    """Everything Echo said goes LAST between handsfree's markers (composer.ECHO_SECTION_START/END),
    so composer.strip_echo_section() can remove it before anything is customer-visible."""
    from .investigation_reply import _composer
    composer = _composer()
    if not lines:
        return []
    return ["", composer.ECHO_SECTION_START, note, "", *lines, composer.ECHO_SECTION_END]


def _echo_lines(state: CaseState, *, include_answer: bool = True) -> list[str]:
    lines: list[str] = []
    if include_answer and state.echo_answers:
        lines.extend(["Raw Echo answer:", state.echo_answers[-1].answer])
        if state.echo_answers[-1].citations:
            lines.extend(["", "Echo sources:", "\n".join(state.echo_answers[-1].citations)])
    if state.echo_advice:
        if lines:
            lines.append("")
        lines.extend(["Echo knowledge base — suggested next steps (for reference):",
                      "\n".join(item.next_step for item in state.echo_advice)])
    return lines


MAX_DRAFT_LOG_LINES = 40     # verified log lines per analysis shown in the draft; the state keeps them all


def _investigation_sections(state: CaseState) -> list[tuple[str, str]]:
    """Reviewer-facing findings (evidence and log observations) as (title, body) pairs."""
    state = state.this_run()
    sections: list[tuple[str, str]] = []
    reportable_evidence = [item for item in state.evidence_items
                           if item.source_type not in {"LOG_FILE", "LOG_SECTION"}]
    if reportable_evidence:
        sections.append(("Retrieved source reports (not independently verified):", "\n".join(
            f"[{item.source_reference}] {item.raw_excerpt}" for item in reportable_evidence
        )))
    if state.hypotheses:
        sources = {item.evidence_id: item.source_reference for item in state.evidence_items}
        lines = []
        for item in state.hypotheses:
            lines.append(f"- {item.description} [{item.status}, confidence {item.confidence}]")
            if item.supporting_evidence:
                lines.append("    supported by: " + ", ".join(sources.get(eid, eid) for eid in item.supporting_evidence))
            if item.contradicting_evidence:
                lines.append("    contradicted by: " + ", ".join(sources.get(eid, eid) for eid in item.contradicting_evidence))
            if item.missing_evidence:
                lines.append("    still missing: " + "; ".join(item.missing_evidence))
        sections.append(("Possible causes (hypotheses from Echo, checked only against case evidence; "
                         "not a root-cause diagnosis):", "\n".join(lines)))
    if state.log_findings:
        observations = []
        for finding in state.log_findings:
            for observation in finding.observations[:MAX_DRAFT_LOG_LINES]:
                observations.append(f"[{finding.evidence_id} line {observation.source_location.line_start or 'unknown'}] "
                                    f"{observation.text.split('Source excerpt:', 1)[0].strip()}")
            hidden = len(finding.observations) - MAX_DRAFT_LOG_LINES
            if hidden > 0:
                observations.append(f"[{finding.evidence_id}] ... and {hidden} more verified line(s) kept in the saved "
                                    "case state")
        sections.append(("Log observations (source-backed; not a root-cause diagnosis):",
                         "\n".join(observations) or "No supported event patterns detected."))
        sections.append(("Log-analysis limitations:", "\n".join(
            unknown for finding in state.log_findings for unknown in finding.unknowns
        )))
        interpretations = [interpretation for finding in state.log_findings for interpretation in finding.interpretations]
        if interpretations:
            sections.append(("Beacon Log Agent analysis (unverified; human review required):",
                             "\n\n".join(interpretations)))
    return sections


def _customer_draft_parts(state: CaseState, kind: str, reply) -> list[str]:
    """Draft for a case Beacon would answer or question the customer about, laid out like
    handsfree's question-mode draft: customer text first, reviewer-only Echo section last."""
    composer = _composer_module()
    text = reply.text if reply is not None and reply.text else ""
    if kind == "HISTORY_ANSWER":
        from .investigation_reply import MANUAL_ANSWER
        answer = state.history_answer
        customer = [composer.AI_MARKER, "", "Hello,", "", text or MANUAL_ANSWER, "", "Thank you!"]
        internal = [*_REVIEW_NOTES, "", "Original customer message:", state.customer_input.text, "",
                    "Customer reply: written from the earlier replies below only; no log was analyzed for this "
                    "request. Check that they really answer it before sending.", "",
                    "Earlier reply used as the basis:"]
        for item in answer.basis:
            internal.extend([f"  [{item.source_reference}] {item.date or 'no time'} by {item.author or 'support'}:",
                             f"  {item.quote}"])
        internal.extend(["", "Why it answers the request (model, checked only for the quote):", answer.explanation])
        note = _QUESTION_SECTION_NOTE
    elif kind == "ANSWER":
        from .investigation_reply import MANUAL_ANSWER
        customer = [composer.AI_MARKER, "", "[Answer generated from Echo]", "", "Hello,", "",
                    text or MANUAL_ANSWER, "", "Thank you!"]
        internal = [*_REVIEW_NOTES, "", "Original customer question:", state.customer_input.text, "",
                    *(_echo_lines(state) or ["Raw Echo answer:", "(no answer returned)"])]
        note = _QUESTION_SECTION_NOTE
    elif kind == "CONCLUSION":
        from .investigation_reply import MANUAL_CONCLUSION
        customer = [composer.AI_MARKER, "", "Hello,", "", "Thank you for reporting this issue.", "",
                    text or MANUAL_CONCLUSION, "", "Thank you!"]
        internal = [*_REVIEW_NOTES, "", "Original customer message:", state.customer_input.text, "",
                    "Customer reply: drafted from the completed investigation's validated findings. "
                    "Check the wording against the source-backed observations before sending."]
        for title, section_body in _investigation_sections(state):
            internal.extend(["", title, section_body])
        echo = _echo_lines(state)
        if echo:
            internal.extend(["", *echo])
        note = _QUESTION_SECTION_NOTE
    else:
        from .investigation_reply import MANUAL_REQUEST, request_items
        body = MANUAL_REQUEST
        findings = reply is not None and getattr(reply, "kind", "") == "FINDINGS"
        if text:
            # The fixed handsfree fallback already carries its own lead-in; a findings reply stands on its own.
            body = text if (findings or text.startswith("To continue")) else (
                "To continue, we need some additional information:\n\n" + text)
        customer = [composer.AI_MARKER, "", "Hello,", "", "Thank you for reporting this issue.", "",
                    body, "", "Thank you!"]
        items = request_items(state)
        internal = [*_REVIEW_NOTES, "", "Original customer message:", state.customer_input.text]
        if kind == "FOLLOW_UP" and findings:
            internal.extend(["", "Customer reply: an explanation of what the log showed, written from the "
                                 "verified log lines only; the investigation ended without a confirmed cause. "
                                 "Check it against the findings below before sending."])
        elif kind == "FOLLOW_UP":
            internal.extend(["", "Customer request: handsfree's fixed information request, used because the "
                                 "investigation ended without a conclusion. The internal findings below are "
                                 "not for the customer."])
        if items:
            internal.extend(["", "Information to request (internal wording):",
                             "\n".join(f"  - {item}" for item in items)])
        # The reviewer still needs what the investigation found while the customer is asked for more.
        for title, body in _investigation_sections(state):
            internal.extend(["", title, body])
        echo = _echo_lines(state)
        if echo:
            internal.extend(["", *echo])
        note = _QUESTION_SECTION_NOTE
    if reply is not None and reply.error:
        internal.extend(["", "Customer-safe reply error:", reply.error])
    if state.stop_reason:
        internal.extend(["", "Status:", state.stop_reason])
    return [*customer, *_echo_section(internal, note)]


def _composer_module():
    from .investigation_reply import _composer
    return _composer()


def finalize_review_draft(state: CaseState, customer_reply=None) -> CaseState:
    state = CaseState.model_validate(state)
    if state.status not in {"COMPLETED", "WAITING_CUSTOMER", "BLOCKED", "INCONCLUSIVE"}:
        raise InvalidTransition("only stopped workflows can return to Orchestrator for a draft")
    if state.review_draft is not None:
        raise InvalidTransition("this case revision already has a review draft")
    from .investigation_reply import reply_kind
    kind = reply_kind(state)
    reply_usage = []
    if customer_reply is not None and customer_reply.usage is not None:
        usage = ModelCallUsage.model_validate(customer_reply.usage)
        if (kind is None or usage.case_id != state.case_id or usage.run_id != state.run_id
                or usage.state_revision != state.revision or usage.state != state.status
                or usage.role != "REPLY_WRITER" or usage.provider != "Avatar LLM"):
            raise InvalidTransition("reply usage must match the case revision being finalized")
        reply_usage = [usage]
    if kind is not None:
        parts = _customer_draft_parts(state, kind, customer_reply)
        reason = ("Validated state and source references; rewrote the existing Echo answer or information "
                  "request for the customer without new technical conclusions" if reply_usage else
                  "Validated state and source references; no customer-safe rewrite was available")
    else:
        # DEBUG work stays an internal (Private-to-Intel) draft, like handsfree's analysis drafts.
        parts = [_composer_module().AI_MARKER, "", *_REVIEW_NOTES]
        for title, section_body in _investigation_sections(state):
            parts.extend([title, section_body])
        if state.missing_information:
            parts.extend(["Information to request:", "\n".join(state.missing_information)])
        if state.stop_reason:
            parts.extend(["Status:", state.stop_reason])
        parts.extend(_echo_section(_echo_lines(state), _ECHO_SECTION_NOTE))
        reason = "Validated state and source references; assembled existing results without new technical conclusions"
    # Customer-style drafts are one line per element (like handsfree's composer); the internal
    # debug draft keeps its blank line between sections.
    body = ("\n" if kind is not None else "\n\n").join(parts)
    while "\n\n\n" in body:
        body = body.replace("\n\n\n", "\n\n")
    draft = ReviewDraft(
        draft_id=f"draft-{uuid.uuid4().hex}", case_id=state.case_id, run_id=state.run_id,
        source_revision=state.revision, outcome=state.status, body=body.strip() + "\n",
        evidence_ids=[item.evidence_id for item in state.evidence_items],
        echo_response_refs=list(state.echo_response_refs),
    )
    decision = AgentDecision(
        decision_id=f"finalization-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision="DRAFT_READY_FOR_REVIEW",
        reason=reason, output_reference=draft.draft_id, timestamp=datetime.now(timezone.utc),
        state_revision=state.revision, usage_call_ids=[item.call_id for item in reply_usage],
    )
    return _update(state, review_draft=draft, agent_decisions=[*state.agent_decisions, decision],
                   usage_calls=[*state.usage_calls, *reply_usage],
                   usage_call_ids=[*state.usage_call_ids, *[item.call_id for item in reply_usage]])


def interrupt_run(state: CaseState, reason: str) -> CaseState:
    """Close a run whose worker stopped (crash, restart, lost claim) as BLOCKED so its partial
    results can be drafted for human review. Requests that never reported back become ERROR; no
    evidence or finding is invented or dropped."""
    from .investigation_contracts import ACTIVE_STATUSES
    state = CaseState.model_validate(state)
    if state.status not in ACTIVE_STATUSES:
        raise InvalidTransition("only an unfinished run can be interrupted")
    if not reason.strip():
        raise InvalidTransition("an interrupted run requires a reason")
    requests = [item.model_copy(update={"status": "ERROR"}) if item.status in {"PENDING", "RUNNING"} else item
                for item in state.evidence_requests]
    decision = AgentDecision(
        decision_id=f"recovery-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision="RUN_INTERRUPTED", reason=reason.strip(),
        output_reference=state.case_id, timestamp=datetime.now(timezone.utc), state_revision=state.revision,
    )
    return _update(state, status="BLOCKED", stop_reason=reason.strip(), evidence_requests=requests,
                   agent_decisions=[*state.agent_decisions, decision])


def _run_log(state: CaseState) -> str:
    """The log the current run used: its last successful LOG_ARCHIVE_CHOSEN record, else the log it was pinned to."""
    decisions = state.agent_decisions[state.run_marks.get("agent_decisions", 0):]
    used = [item.output_reference for item in decisions if item.decision == "LOG_ARCHIVE_CHOSEN"
            and item.reason.startswith("Using ") and item.output_reference != state.case_id]
    return used[-1] if used else state.run_archive


def _new_run(state: CaseState, run_id: str, decision: str, reason: str, *, archive: str | None = None,
             **changes) -> CaseState:
    """Start a fresh, audited run on the same case. Evidence, findings, facts, usage and decisions of
    earlier runs are kept as history; the round budget, route, stop reason, outstanding customer request
    and draft belong to the run and start over."""
    run_id = run_id.strip() if isinstance(run_id, str) else ""
    if not run_id or run_id == state.run_id:
        raise InvalidTransition("a new run requires a new run ID")
    audit = AgentDecision(
        decision_id=f"{decision.lower()}-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision=decision, reason=reason,
        output_reference=run_id, timestamp=datetime.now(timezone.utc), state_revision=state.revision,
    )
    from .investigation_contracts import RUN_SCOPED, EarlierRun
    marks = {name: len(getattr(state, name)) for name in (*RUN_SCOPED, "agent_decisions")}
    closed = EarlierRun(archive=_run_log(state), start=dict(state.run_marks), end=marks)
    return _update(state, status="RECEIVED", route=None, run_id=run_id, current_round=0, stop_reason=None,
                   run_marks=marks, earlier_runs=[*state.earlier_runs, closed],
                   run_archive=state.run_archive if archive is None else archive.strip(),
                   missing_information=[], review_draft=None, history_answer=None,
                   agent_decisions=[*state.agent_decisions, audit], **changes)


def resume_with_comment(state: CaseState, comment: CustomerInput, *, run_id: str,
                        source_snapshot: str, archive: str = "") -> CaseState:
    """A new customer comment arrived for a case that was waiting for the customer or had stopped
    (completed, blocked or inconclusive): a stopped run must never keep a case from taking a later comment,
    for example a run that was BLOCKED only because the model service was down.

    The new comment becomes the trigger and the old one moves to previous_inputs. An identical comment
    (same ID and text) is refused; an edited one counts as new. The source snapshot must change, which
    also lets earlier evidence requests be asked again against the new sources."""
    state = CaseState.model_validate(state)
    comment = CustomerInput.model_validate(comment)
    if state.status not in {"WAITING_CUSTOMER", "COMPLETED", "BLOCKED", "INCONCLUSIVE"}:
        raise InvalidTransition("only a case waiting for the customer or one whose run has stopped can take a new comment")
    if (comment.comment_id, comment.text) in {(item.comment_id, item.text)
                                              for item in [state.customer_input, *state.previous_inputs]}:
        raise InvalidTransition("this customer comment was already handled")
    if not isinstance(source_snapshot, str) or not source_snapshot.strip() or source_snapshot == state.source_snapshot:
        raise InvalidTransition("a new comment requires a new source snapshot")
    return _new_run(state, run_id, "RUN_RESUMED",
                    f"New customer comment {comment.comment_id} received after {state.status}",
                    archive=archive, customer_input=comment,
                    previous_inputs=[*state.previous_inputs, state.customer_input],
                    input_revision=state.input_revision + 1, source_snapshot=source_snapshot.strip())


def retry_run(state: CaseState, *, run_id: str, reason: str) -> CaseState:
    """An authorized retry of the same comment after a BLOCKED or INCONCLUSIVE run. Not a new customer
    trigger: the comment, its input revision and the source snapshot stay as they were."""
    state = CaseState.model_validate(state)
    if state.status not in {"BLOCKED", "INCONCLUSIVE"}:
        raise InvalidTransition("only a blocked or inconclusive case can be retried")
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidTransition("a retry requires a reason")
    return _new_run(state, run_id, "RUN_RETRIED", reason.strip())


def record_log_archive_choice(state: CaseState, note: str, archive: str = "") -> CaseState:
    """Audit which archive's log the investigation reads and why. It can differ from the archive Handsfree's
    own analysis used: the investigation prefers the upload closest to the comment that triggered it."""
    state = CaseState.model_validate(state)
    if state.status != "INVESTIGATING":
        raise InvalidTransition("the log archive is chosen while investigating")
    if not isinstance(note, str) or not note.strip():
        raise InvalidTransition("the choice of log archive needs an explanation")
    decision = AgentDecision(
        decision_id=f"log-archive-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision="LOG_ARCHIVE_CHOSEN", reason=note.strip(),
        output_reference=archive.strip() or state.case_id, timestamp=datetime.now(timezone.utc),
        state_revision=state.revision,
    )
    return _update(state, agent_decisions=[*state.agent_decisions, decision])


def record_evidence_log_choice(state: CaseState, note: str, archive: str = "") -> CaseState:
    """Audit that Evidence Retrieval chose (or failed to find) the archive whose log covers the time the
    customer gave. Same record as record_log_archive_choice, made while a log request is being served."""
    state = CaseState.model_validate(state)
    if state.status != "RETRIEVING":
        raise InvalidTransition("Evidence Retrieval chooses the log archive while retrieving")
    if not isinstance(note, str) or not note.strip():
        raise InvalidTransition("the choice of log archive needs an explanation")
    decision = AgentDecision(
        decision_id=f"log-archive-{uuid.uuid4().hex}", agent="EVIDENCE_RETRIEVAL",
        input_reference=f"{state.case_id}@{state.revision}", decision="LOG_ARCHIVE_CHOSEN", reason=note.strip(),
        output_reference=archive.strip() or state.case_id, timestamp=datetime.now(timezone.utc),
        state_revision=state.revision,
    )
    return _update(state, agent_decisions=[*state.agent_decisions, decision])


def _update(state: CaseState, **changes) -> CaseState:
    updated = state.model_copy(deep=True, update={
        **changes,
        "revision": state.revision + 1,
        "updated_at": max(datetime.now(timezone.utc), state.updated_at),
    })
    return CaseState.model_validate(updated)


def _fingerprint(request: EvidenceRequest, source_snapshot: str | None) -> str:
    normalized = {
        "objective": " ".join(request.objective.casefold().split()),
        "requested_fact": " ".join(request.requested_fact.casefold().split()),
        "source_types": sorted(set(request.source_types)),
        "search_hints": sorted({" ".join(hint.casefold().split()) for hint in request.search_hints}),
        "time_range": request.time_range.model_dump(mode="json") if request.time_range else None,
        "related_hypothesis_ids": sorted(set(request.related_hypothesis_ids)),
        "source_snapshot": source_snapshot,
    }
    # Only when set, so requests without them keep the fingerprint they always had.
    for key in ("log_time_hint", "log_capture_id"):
        value = getattr(request, key)
        if value:
            normalized[key] = " ".join(value.casefold().split())
    if request.log_categories:
        normalized["log_categories"] = sorted(set(request.log_categories))
    payload = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def route_case(state: CaseState, route: Literal["QUESTION", "DEBUG_REQUIRED", "NEED_CLARIFICATION"]) -> CaseState:
    if state.status != "RECEIVED":
        raise InvalidTransition("only received cases can be routed")
    targets = {"QUESTION": "QUESTION_ANSWERING", "DEBUG_REQUIRED": "INVESTIGATING",
               "NEED_CLARIFICATION": "WAITING_CUSTOMER"}
    if route not in targets:
        raise InvalidTransition("unknown route")
    return _update(state, route=route, status=targets[route])


def apply_classification(state: CaseState, route: Literal["QUESTION", "DEBUG_REQUIRED", "NEED_CLARIFICATION"] | None,
                         usage: ModelCallUsage, *, reason: str) -> CaseState:
    usage = ModelCallUsage.model_validate(usage)
    if (state.status != "RECEIVED" or usage.case_id != state.case_id or usage.run_id != state.run_id
            or usage.state_revision != state.revision or usage.state != state.status
            or usage.role != "ORCHESTRATOR" or usage.provider != "Avatar LLM"):
        raise InvalidTransition("classification usage must match the received case revision")
    if route is None:
        if not reason.strip():
            raise InvalidTransition("failed classification requires a reason")
        next_state = _update(state, status="BLOCKED", stop_reason=reason)
    else:
        if usage.status != "SUCCEEDED":
            raise InvalidTransition("a route requires a successful classifier call")
        next_state = route_case(state, route)
        if route == "NEED_CLARIFICATION" and reason.strip():
            # Keep why it was unclear: the customer request is written from this.
            next_state = next_state.model_copy(update={"stop_reason": reason.strip()})
    updated = next_state.model_copy(deep=True, update={
        "usage_calls": [*state.usage_calls, usage], "usage_call_ids": [*state.usage_call_ids, usage.call_id],
    })
    return CaseState.model_validate(updated)


def block_question_answer(state: CaseState, usage: ModelCallUsage, *, reason: str,
                          formatter_usage: ModelCallUsage | None = None) -> CaseState:
    usage = ModelCallUsage.model_validate(usage)
    if (state.status != "QUESTION_ANSWERING" or usage.case_id != state.case_id
            or usage.run_id != state.run_id or usage.state_revision != state.revision
            or usage.state != state.status or usage.role != "QUESTION_ANSWER"
            or usage.provider != "Echo MCP" or not reason.strip()):
        raise InvalidTransition("failed question answer must match the current case revision")
    extra = _question_formatter_usage(state, formatter_usage)
    return _update(state, status="BLOCKED", stop_reason=reason,
                   usage_calls=[*state.usage_calls, usage, *extra],
                   usage_call_ids=[*state.usage_call_ids, usage.call_id, *[item.call_id for item in extra]])


def _question_formatter_usage(state: CaseState, usage: ModelCallUsage | None) -> list[ModelCallUsage]:
    if usage is None:
        return []
    usage = ModelCallUsage.model_validate(usage)
    if (usage.case_id != state.case_id or usage.run_id != state.run_id
            or usage.state_revision != state.revision or usage.state != state.status
            or usage.role != "QUESTION_FORMATTER" or usage.provider != "Avatar LLM"):
        raise InvalidTransition("formatter usage must match the current question revision")
    return [usage]


def apply_question_answer(state: CaseState, result: QuestionAnswerOutput, usage: ModelCallUsage,
                          *, formatter_usage: ModelCallUsage | None = None) -> CaseState:
    if state.status != "QUESTION_ANSWERING":
        raise InvalidTransition("question answers require a question-answering case")
    result = QuestionAnswerOutput.model_validate(result)
    usage = ModelCallUsage.model_validate(usage)
    extra = _question_formatter_usage(state, formatter_usage)
    if (result.case_id != state.case_id or result.run_id != state.run_id
            or result.state_revision != state.revision or usage.case_id != state.case_id
            or usage.run_id != state.run_id or usage.state_revision != state.revision
            or usage.state != state.status or result.usage_call_ids != [usage.call_id, *[item.call_id for item in extra]]
            or usage.provider != "Echo MCP" or usage.role != "QUESTION_ANSWER" or usage.status != "SUCCEEDED"
            or any(item.status != "SUCCEEDED" for item in extra)):
        raise InvalidTransition("question answer and usage must match a successful Echo call")
    if result.answer.strip() and result.echo_response_ref != usage.call_id:
        raise InvalidTransition("question answer must reference its Echo call")
    targets = {"ANSWERED": "COMPLETED", "DEBUG_REQUIRED": "INVESTIGATING",
               "NEED_CLARIFICATION": "WAITING_CUSTOMER", "INSUFFICIENT_DOCUMENTATION": "INCONCLUSIVE"}
    answers = list(state.echo_answers)
    refs = list(state.echo_response_refs)
    if result.answer.strip():
        answers.append(EchoAnswer(response_ref=usage.call_id, answer=result.answer, citations=result.citations))
        refs.append(usage.call_id)
    return _update(state, status=targets[result.status],
                   route="DEBUG_REQUIRED" if result.status == "DEBUG_REQUIRED" else state.route,
                   stop_reason=result.reason or None, echo_answers=answers, echo_response_refs=refs,
                   usage_calls=[*state.usage_calls, usage, *extra],
                   usage_call_ids=[*state.usage_call_ids, usage.call_id, *[item.call_id for item in extra]])


def request_evidence(state: CaseState, request: EvidenceRequest) -> CaseState:
    if state.status != "INVESTIGATING":
        raise InvalidTransition("evidence can only be requested while investigating")
    request = EvidenceRequest.model_validate(request)
    if request.status != "PENDING":
        raise InvalidTransition("a new evidence request must be pending")
    if state.stop_reason == "Search produced no new evidence" and request.source_types != ["LOG_FILE"]:
        return _update(state, status="INCONCLUSIVE", stop_reason="Search produced no new evidence")
    if state.current_round >= state.max_rounds:
        return _update(state, status="INCONCLUSIVE", stop_reason="Investigation round limit reached")
    fingerprint = _fingerprint(request, state.source_snapshot)
    # A request that ended in ERROR produced nothing, so asking again after a retry is not a repeat.
    if any(existing.request_fingerprint == fingerprint and existing.status != "ERROR"
           for existing in state.evidence_requests):
        return _update(state, status="INCONCLUSIVE", stop_reason="Repeated evidence request")
    if any(existing.request_id == request.request_id for existing in state.evidence_requests):
        raise InvalidTransition("evidence request ID already exists")
    running = request.model_copy(update={
        "status": "RUNNING", "request_fingerprint": fingerprint,
        "source_snapshot": state.source_snapshot,
    })
    return _update(state, status="RETRIEVING", current_round=state.current_round + 1,
                   evidence_requests=[*state.evidence_requests, running])


def apply_retrieval(state: CaseState, request_id: str, result: EvidenceRetrievalOutput, *,
                     usage: ModelCallUsage | None = None,
                     usage_calls: list[ModelCallUsage] | None = None) -> CaseState:
    if state.status != "RETRIEVING":
        raise InvalidTransition("retrieval results require a retrieving case")
    result = EvidenceRetrievalOutput.model_validate(result)
    if (result.case_id != state.case_id or result.run_id != state.run_id
            or result.state_revision != state.revision):
        raise InvalidTransition("retrieval result does not match the current case revision")
    matching = [item for item in state.evidence_requests if item.request_id == request_id]
    if len(matching) != 1 or matching[0].status != "RUNNING":
        raise InvalidTransition("retrieval result does not match a running request")
    if any(item.request_id != request_id for item in result.evidence_items):
        raise InvalidTransition("retrieved evidence must belong to the running request")
    if result.log_candidates:
        if (result.status != "FOUND" or matching[0].source_types != ["LOG_FILE"]
                or len(result.log_candidates) != 1 or len(result.evidence_items) != 1):
            raise InvalidTransition("log dispatch requires one found log candidate")
        candidate, item = result.log_candidates[0], result.evidence_items[0]
        if (item.source_type != "LOG_FILE" or candidate.evidence_id != item.evidence_id
                or candidate.source_reference != item.source_reference or candidate.source_location != item.source_location):
            raise InvalidTransition("log candidate must match its retrieved source")
    if usage is not None and usage_calls is not None:
        raise InvalidTransition("provide one usage record or batch usage records, not both")
    calls = [ModelCallUsage.model_validate(item) for item in
             ([usage] if usage is not None else usage_calls or [])]
    for call in calls:
        if (call.case_id != state.case_id or call.run_id != state.run_id
                or call.state_revision != state.revision or call.state != state.status
                or call.role != "EVIDENCE_RETRIEVAL" or call.provider != "Avatar LLM"
                or (call.status != "SUCCEEDED" and result.status not in {"ERROR", "PARTIAL"})):
            raise InvalidTransition("retrieval usage must match the current case and result")
    if result.usage_call_ids != [item.call_id for item in calls]:
        raise InvalidTransition("retrieval result must reference its model calls")
    valid_decisions = {"DIRECT", "SUPPORTING", "CONTEXT_ONLY", "NOT_RELEVANT"}
    successful_calls = {item.call_id for item in calls if item.status == "SUCCEEDED"}
    for decision in result.assessment_decisions:
        if (not calls or decision.agent != "EVIDENCE_RETRIEVAL" or decision.state_revision != state.revision
                or len(decision.usage_call_ids) != 1 or not set(decision.usage_call_ids).issubset(successful_calls)
                or decision.decision not in valid_decisions):
            raise InvalidTransition("assessment decisions must reference the retrieval call")
    bookkeeping = {
        "usage_calls": [*state.usage_calls, *calls],
        "usage_call_ids": [*state.usage_call_ids, *result.usage_call_ids],
        "agent_decisions": [*state.agent_decisions, *result.assessment_decisions],
    }
    requests = [item.model_copy(update={"status": "RUNNING" if result.log_candidates else result.status}) if item.request_id == request_id else item
                for item in state.evidence_requests]
    evidence = list(state.evidence_items)
    new_count = 0
    canonical_ids = {}
    for candidate in result.evidence_items:
        duplicate = next((index for index, existing in enumerate(evidence)
                          if existing.source_type == candidate.source_type
                          and existing.source_reference == candidate.source_reference
                          and existing.content_hash == candidate.content_hash
                          and existing.source_location == candidate.source_location), None)
        if duplicate is None:
            evidence.append(candidate)
            new_count += 1
            canonical_ids[candidate.evidence_id] = candidate.evidence_id
        else:
            existing = evidence[duplicate]
            canonical_ids[candidate.evidence_id] = existing.evidence_id
            related = list(existing.related_request_ids)
            if request_id != existing.request_id and request_id not in related:
                related.append(request_id)
            evidence[duplicate] = existing.model_copy(update={"related_request_ids": related})
    bookkeeping["agent_decisions"] = [*state.agent_decisions, *[
        item.model_copy(update={"output_reference": canonical_ids.get(item.output_reference, item.output_reference)})
        for item in result.assessment_decisions
    ]]
    if result.log_candidates:
        if new_count != 1:
            raise InvalidTransition("log candidate was already analyzed")
        return _update(state, status="ANALYZING_LOG", evidence_requests=requests,
                       evidence_items=evidence, **bookkeeping)
    if result.status in {"PARTIAL", "ERROR"}:
        return _update(state, status="BLOCKED", stop_reason=result.reason,
                       evidence_requests=requests, evidence_items=evidence, **bookkeeping)
    if result.status == "FOUND" and result.evidence_items and new_count == 0:
        return _update(state, status="INVESTIGATING", stop_reason="Search produced no new evidence",
                       evidence_requests=requests, evidence_items=evidence, **bookkeeping)
    return _update(state, status="INVESTIGATING", evidence_requests=requests,
                   evidence_items=evidence, **bookkeeping)


def finish_investigation(state: CaseState, result: InvestigationOutput) -> CaseState:
    if state.status != "INVESTIGATING":
        raise InvalidTransition("investigation results require an investigating case")
    result = InvestigationOutput.model_validate(result)
    if (result.case_id != state.case_id or result.run_id != state.run_id
            or result.state_revision != state.revision):
        raise InvalidTransition("investigation result does not match the current case revision")
    targets = {"CONCLUDED": "COMPLETED", "BLOCKED": "BLOCKED",
               "NEED_CUSTOMER_INPUT": "WAITING_CUSTOMER", "INCONCLUSIVE": "INCONCLUSIVE"}
    if result.status not in targets:
        raise InvalidTransition("use request_evidence to dispatch an evidence request")
    return _update(state, status=targets[result.status], stop_reason=result.reason,
                   confirmed_facts=[*state.confirmed_facts, *result.confirmed_facts],
                   inferences=[*state.inferences, *result.inferences],
                   missing_information=[*state.missing_information, *result.missing_information])


def set_round_budget(state: CaseState, rounds: int) -> CaseState:
    """Allow at least `rounds` evidence requests in this run (never fewer than it already has)."""
    if state.status != "INVESTIGATING":
        raise InvalidTransition("the round budget is set while investigating")
    if state.max_rounds >= rounds:
        return state
    return _update(state, max_rounds=rounds)


def record_history_check(state: CaseState, usage: ModelCallUsage, answer: HistoryAnswer | None = None) -> CaseState:
    """Investigation's reading of the earlier comments. With an `answer` (already verified against the comment)
    the request is settled by what the support side said (COMPLETED, no log analysis); without one only the model
    call is recorded and the investigation goes on."""
    if state.status != "INVESTIGATING":
        raise InvalidTransition("the earlier comments are checked while investigating")
    usage = ModelCallUsage.model_validate(usage)
    if (usage.role not in {"HISTORY_CHECK", "INVESTIGATION"} or usage.case_id != state.case_id
            or usage.run_id != state.run_id or usage.state_revision != state.revision
            or usage.state != state.status):
        raise InvalidTransition("history check usage must match the current case revision")
    changes = dict(usage_calls=[*state.usage_calls, usage], usage_call_ids=[*state.usage_call_ids, usage.call_id])
    if answer is None:
        return _update(state, **changes)
    answer = HistoryAnswer.model_validate(answer)
    if answer.usage_call_id != usage.call_id:
        raise InvalidTransition("the history answer must reference its model call")
    return _update(state, status="COMPLETED", stop_reason="Answered from the earlier comments of this case",
                   history_answer=answer, **changes)


def stop_for_customer(state: CaseState, reason: str) -> CaseState:
    """The log cannot be analyzed until the customer supplies something (a time, or a log that covers it).
    The case ends INCONCLUSIVE with the gap recorded, so the debug follow-up reply asks for it. Distinct from
    BLOCKED, which is a service-side stop that never reaches the customer."""
    if state.status != "INVESTIGATING":
        raise InvalidTransition("asking the customer for log information requires an investigating case")
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise InvalidTransition("a reason is required")
    return _update(state, status="INCONCLUSIVE", stop_reason=reason,
                   missing_information=[*state.missing_information, reason])


def _hypothesis_status(support: list[str], contradict: list[str], evidence: dict) -> tuple[str, str]:
    """Status and confidence follow from the evidence held, never from what Echo claims. Only direct,
    source-backed evidence can support or reject; log-agent interpretations are context only."""
    direct_support = any(evidence[item].relevance == "DIRECT" for item in support)
    direct_contra = any(evidence[item].relevance == "DIRECT" for item in contradict)
    if support and contradict:
        return "UNRESOLVED", "LOW"
    if direct_support:
        return "SUPPORTED", "MEDIUM"
    if direct_contra:
        return "REJECTED", "MEDIUM"
    return "ACTIVE", "LOW" if support or contradict else "UNKNOWN"


def _apply_hypotheses(state: CaseState, proposals: list[HypothesisProposal]) -> CaseState:
    """Add or update hypotheses from Echo. A proposal citing evidence the case does not hold, or the same
    evidence as both support and contradiction, is rejected: an unsupported claim is not recorded."""
    evidence = {item.evidence_id: item for item in state.evidence_items}
    now = datetime.now(timezone.utc)
    hypotheses = list(state.hypotheses)
    by_text = {" ".join(item.description.casefold().split()): index for index, item in enumerate(hypotheses)}
    accepted = dropped = 0
    for proposal in proposals:
        cited = [*proposal.supporting_evidence, *proposal.contradicting_evidence]
        if (not set(cited).issubset(evidence)
                or set(proposal.supporting_evidence) & set(proposal.contradicting_evidence)):
            dropped += 1
            continue
        key = " ".join(proposal.description.casefold().split())
        index = by_text.get(key)
        old = hypotheses[index] if index is not None else None
        support = list(dict.fromkeys([*(old.supporting_evidence if old else []), *proposal.supporting_evidence]))
        contra = list(dict.fromkeys([*(old.contradicting_evidence if old else []), *proposal.contradicting_evidence]))
        missing = list(dict.fromkeys([*(old.missing_evidence if old else []), *proposal.missing_evidence]))
        status, confidence = _hypothesis_status(support, contra, evidence)
        item = Hypothesis(
            hypothesis_id=old.hypothesis_id if old else f"hypothesis-{uuid.uuid4().hex}",
            description=old.description if old else proposal.description, status=status, confidence=confidence,
            supporting_evidence=support, contradicting_evidence=contra, missing_evidence=missing,
            created_by="INVESTIGATION", created_at=old.created_at if old else now, updated_at=now,
        )
        if old:
            hypotheses[index] = item
        else:
            by_text[key] = len(hypotheses)
            hypotheses.append(item)
        accepted += 1
    audit = AgentDecision(
        decision_id=f"hypotheses-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision="HYPOTHESES_REVIEWED",
        reason=f"{accepted} hypothesis proposal(s) recorded; {dropped} rejected for unresolved or "
               "contradictory evidence references",
        output_reference=state.case_id, timestamp=now, state_revision=state.revision,
    )
    return CaseState.model_validate(state.model_copy(deep=True, update={
        "hypotheses": hypotheses,
        "rejected_hypotheses": [item.hypothesis_id for item in hypotheses if item.status == "REJECTED"],
        "agent_decisions": [*state.agent_decisions, audit],
    }))


def apply_investigation_plan(state: CaseState, result: InvestigationOutput, usage: ModelCallUsage) -> CaseState:
    result = InvestigationOutput.model_validate(result)
    usage = ModelCallUsage.model_validate(usage)
    if (result.case_id != state.case_id or result.run_id != state.run_id
            or result.state_revision != state.revision
            or usage.case_id != state.case_id or usage.run_id != state.run_id
            or usage.state_revision != state.revision or usage.state != state.status
            or result.usage_call_ids != [usage.call_id]):
        raise InvalidTransition("investigation plan and usage must match the current case revision")
    if result.next_step is not None and (usage.provider != "Echo MCP" or usage.status != "SUCCEEDED"
                                         or result.status == "BLOCKED"):
        raise InvalidTransition("Echo advice requires a successful Echo investigation")
    if result.status == "NEED_EVIDENCE":
        next_state = request_evidence(state, result.request)
    else:
        next_state = finish_investigation(state, result)
    advice = list(state.echo_advice)
    echo_refs = list(state.echo_response_refs)
    if result.next_step is not None:
        advice.append(EchoAdvice(response_ref=usage.call_id, next_step=result.next_step))
        echo_refs.append(usage.call_id)
    updated = next_state.model_copy(deep=True, update={
        "usage_calls": [*state.usage_calls, usage],
        "usage_call_ids": [*state.usage_call_ids, usage.call_id],
        "echo_response_refs": echo_refs,
        "echo_advice": advice,
    })
    updated = CaseState.model_validate(updated)
    if result.hypothesis_proposals:
        updated = _apply_hypotheses(updated, result.hypothesis_proposals)
    return updated


def log_analysis_handoff(state: CaseState, evidence_id: str) -> LogAnalyzerInput:
    state = CaseState.model_validate(state)
    evidence = next((item for item in state.evidence_items if item.evidence_id == evidence_id), None)
    if state.status != "ANALYZING_LOG" or evidence is None or evidence.source_type != "LOG_FILE":
        raise InvalidTransition("log handoff requires retrieved case log evidence")
    request = next((item for item in state.evidence_requests if item.request_id == evidence.request_id), None)
    if request is None or request.status != "RUNNING" or request.source_types != ["LOG_FILE"]:
        raise InvalidTransition("log handoff requires a running log request")
    return LogAnalyzerInput(
        schema_version="1", case_id=state.case_id, run_id=state.run_id,
        handoff_id=f"log-input-{uuid.uuid4().hex}", state_revision=state.revision,
        role="LOG_ANALYZER", evidence_id=evidence.evidence_id, source_reference=evidence.source_reference,
        source_location=evidence.source_location, analysis_objective=request.requested_fact,
        time_range=request.time_range, allowed_reference_ids=[evidence.evidence_id],
    )


def apply_log_analysis(state: CaseState, result: LogAnalyzerOutput, *,
                       usage_calls: list[ModelCallUsage] | None = None) -> CaseState:
    state = CaseState.model_validate(state)
    result = LogAnalyzerOutput.model_validate(result)
    if state.status != "ANALYZING_LOG":
        raise InvalidTransition("log results require an analyzing-log case")
    if (result.case_id != state.case_id or result.run_id != state.run_id
            or result.state_revision != state.revision or result.role != "LOG_ANALYZER"):
        raise InvalidTransition("log result does not match the current case revision")
    running_requests = [item for item in state.evidence_requests
                        if item.status == "RUNNING" and item.source_types == ["LOG_FILE"]]
    if len(running_requests) != 1:
        raise InvalidTransition("log result must match one running log request")
    calls = [ModelCallUsage.model_validate(item) for item in (usage_calls or [])]
    if result.usage_call_ids != [item.call_id for item in calls]:
        raise InvalidTransition("log result must reference its model calls")
    if any(item.case_id != state.case_id or item.run_id != state.run_id
           or item.state_revision != state.revision or item.state != state.status
           or item.role != "LOG_ANALYZER" or item.provider != "Avatar LLM" for item in calls):
        raise InvalidTransition("log usage must match the analyzing case revision")
    if result.status == "COMPLETE" and any(item.status != "SUCCEEDED" for item in calls):
        raise InvalidTransition("completed log analysis cannot contain failed model calls")
    if result.finding is not None:
        finding = result.finding
        matching_evidence = next((item for item in state.evidence_items
                                  if item.evidence_id == finding.evidence_id), None)
        if (matching_evidence is None or matching_evidence.source_type not in {"LOG_FILE", "LOG_SECTION"}
            or matching_evidence.request_id != running_requests[0].request_id):
            raise InvalidTransition("log finding must reference an attached log source")
        if any(item.finding_id == finding.finding_id for item in state.log_findings):
            raise InvalidTransition("log finding ID already exists")
    request_status = result.status if result.status != "COMPLETE" else "FOUND"
    request_id = running_requests[0].request_id
    requests = [item.model_copy(update={"status": request_status})
                if item.request_id == request_id else item
                for item in state.evidence_requests]
    findings = [*state.log_findings, *([result.finding] if result.finding is not None else [])]
    decision = AgentDecision(
        decision_id=f"log-analysis-{uuid.uuid4().hex}", agent="LOG_ANALYZER",
        input_reference=result.finding.evidence_id if result.finding else request_id,
        decision=f"LOG_ANALYSIS_{result.status}",
        reason=result.reason or "Log analysis is unverified and requires human technical review",
        output_reference=result.finding.finding_id if result.finding else result.handoff_id,
        timestamp=datetime.now(timezone.utc), state_revision=state.revision, usage_call_ids=result.usage_call_ids,
    )
    bookkeeping = {"usage_calls": [*state.usage_calls, *calls],
                   "usage_call_ids": [*state.usage_call_ids, *result.usage_call_ids],
                   "agent_decisions": [*state.agent_decisions, decision]}
    if result.status == "ERROR":
        return _update(state, status="BLOCKED", stop_reason=result.reason,
                       evidence_requests=requests, log_findings=findings, **bookkeeping)
    if result.status == "PARTIAL":
        return _update(state, status="BLOCKED", stop_reason=result.reason or "Log analysis was partial",
                       evidence_requests=requests, log_findings=findings, **bookkeeping)
    return _update(state, status="INVESTIGATING", evidence_requests=requests,
                   log_findings=findings, **bookkeeping)