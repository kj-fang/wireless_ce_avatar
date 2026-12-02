from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Literal

from .investigation_contracts import (
    CaseState, EchoAdvice, EchoAnswer, EvidenceItem, EvidenceRequest, EvidenceRetrievalOutput,
    InvestigationOutput, AgentDecision, LogAnalyzerInput, LogAnalyzerOutput, ModelCallUsage,
    QuestionAnswerOutput, ReviewDraft,
)


class InvalidTransition(ValueError):
    pass


def finalize_review_draft(state: CaseState) -> CaseState:
    state = CaseState.model_validate(state)
    if state.status not in {"COMPLETED", "WAITING_CUSTOMER", "BLOCKED", "INCONCLUSIVE"}:
        raise InvalidTransition("only stopped workflows can return to Orchestrator for a draft")
    if state.review_draft is not None:
        raise InvalidTransition("this case revision already has a review draft")
    parts = ["INTERNAL REVIEW ONLY. This is a manual test, not a customer response.",
             "Technical review: pending human approval."]
    if state.echo_answers:
        parts.extend(["Echo answer:", state.echo_answers[-1].answer])
        if state.echo_answers[-1].citations:
            parts.extend(["Echo sources:", "\n".join(state.echo_answers[-1].citations)])
    if state.echo_advice:
        parts.extend(["Echo next-step suggestions:", "\n".join(item.next_step for item in state.echo_advice)])
    reportable_evidence = [item for item in state.evidence_items
                           if item.source_type not in {"LOG_FILE", "LOG_SECTION"}]
    if reportable_evidence:
        parts.extend(["Retrieved source reports (not independently verified):", "\n".join(
            f"[{item.source_reference}] {item.raw_excerpt}" for item in reportable_evidence
        )])
    if state.log_findings:
        observations = [
            f"[{finding.evidence_id} line {observation.source_location.line_start or 'unknown'}] "
            f"{observation.text.split('Source excerpt:', 1)[0].strip()}"
            for finding in state.log_findings for observation in finding.observations
        ]
        parts.extend(["Log observations (source-backed; not a root-cause diagnosis):",
                      "\n".join(observations) or "No supported event patterns detected."])
        parts.extend(["Log-analysis limitations:", "\n".join(
            unknown for finding in state.log_findings for unknown in finding.unknowns
        )])
        interpretations = [interpretation for finding in state.log_findings for interpretation in finding.interpretations]
        if interpretations:
            parts.extend(["Beacon Log Agent analysis (unverified; human review required):",
                          "\n\n".join(interpretations)])
    if state.missing_information:
        parts.extend(["Information to request:", "\n".join(state.missing_information)])
    elif state.status == "WAITING_CUSTOMER":
        parts.append("Please clarify the customer request before continuing.")
    if state.stop_reason:
        parts.extend(["Status:", state.stop_reason])
    draft = ReviewDraft(
        draft_id=f"draft-{uuid.uuid4().hex}", case_id=state.case_id, run_id=state.run_id,
        source_revision=state.revision, outcome=state.status, body="\n\n".join(parts),
        evidence_ids=[item.evidence_id for item in state.evidence_items],
        echo_response_refs=list(state.echo_response_refs),
    )
    decision = AgentDecision(
        decision_id=f"finalization-{uuid.uuid4().hex}", agent="ORCHESTRATOR",
        input_reference=f"{state.case_id}@{state.revision}", decision="DRAFT_READY_FOR_REVIEW",
        reason="Validated state and source references; assembled existing results without new technical conclusions",
        output_reference=draft.draft_id, timestamp=datetime.now(timezone.utc), state_revision=state.revision,
    )
    return _update(state, review_draft=draft, agent_decisions=[*state.agent_decisions, decision])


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
    if any(existing.request_fingerprint == fingerprint for existing in state.evidence_requests):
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
    return CaseState.model_validate(updated)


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
        source_types=["LOG_FILE"], priority="HIGH", status="RUNNING", created_by="ORCHESTRATOR",
    )
    evidence = EvidenceItem(
        evidence_id=f"log-evidence-{uuid.uuid4().hex}", request_id=request.request_id,
        source_type="LOG_FILE", source_reference=source_reference,
        source_location={"line_start": 1, "line_end": max(1, len(lines))},
        extracted_fact="User-supplied parsed log excerpt; analysis pending.", raw_excerpt=text,
        relevance="CONTEXT_ONLY", confidence="UNKNOWN", modality="LOG",
        integrity_notes="Scoped text excerpt supplied for the configured Log Agent; model analysis is unverified.",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(), access_scope="case",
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