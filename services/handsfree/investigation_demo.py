from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .investigation_contracts import (
    CaseState, CustomerInput, EvidenceItem, EvidenceRequest, EvidenceRetrievalOutput, HistoryAnswer,
    InvestigationOutput, LogAnalyzerOutput,
)
from .investigation_controller import (
    apply_classification, apply_investigation_plan, apply_log_analysis, apply_question_answer,
    apply_retrieval, block_question_answer, finalize_review_draft, log_analysis_handoff,
    finish_investigation, record_evidence_log_choice, record_history_check, record_log_archive_choice,
    request_evidence,
    resume_with_comment, route_case, set_round_budget, stop_for_customer,
)
from .investigation_categories import available_categories, describe_categories, resolve_skill_filters
from .investigation_echo import plan_next_step
from .investigation_history import (
    ROUNDS_WITH_HISTORY, build_comments, has_support_comment, verify_claim,
)
from .investigation_log_analyzer import (
    MAX_WIFI_LOG_CHARS, analyze_with_beacon_agent, analyze_with_formal_agent, load_beacon_skills,
)
from .investigation_cost import usage_cost
from .investigation_narrowing import (
    ANALYSIS_INPUT_TOKEN_CAP, MAX_ARCHIVE_TRIES, decide_log_scope, decide_skill_scope,
    find_trigger_time,
    write_scoped_log,
    flags_text,
)
from .investigation_question import answer_question, classify_input
from .investigation_reply import reply_kind, write_customer_reply
from .investigation_retrieval import (
    TextSource, evaluate_text_batches, log_scope_stopped, no_log_available, retrieve_log_candidate,
    retrieve_log_file_candidate,
    retrieve_text_evidence,
)
from .investigation_store import InvestigationStore


def run_simulation(comment: str, keyword: str, root: Path) -> dict:
    comment = comment.strip()
    keyword = keyword.strip()
    if not comment or not keyword:
        raise ValueError("comment and keyword must not be empty")
    now = datetime.now(timezone.utc)
    state = CaseState.model_validate({
        "case_id": "DEMO001", "run_id": "DEMO-RUN",
        "customer_input": {"comment_id": "DEMO-COMMENT", "source_reference": "demo/comment", "text": comment},
        "created_at": now, "updated_at": now, "source_snapshot": "demo-snapshot",
    })
    store = InvestigationStore(root)
    store.save(state, expected_revision=None)
    events = [state.status]

    def persist(next_state: CaseState) -> CaseState:
        saved = store.save(next_state, expected_revision=state.revision)
        events.append(saved.status)
        return saved

    state = persist(route_case(state, "DEBUG_REQUIRED"))
    request = EvidenceRequest.model_validate({
        "request_id": "DEMO-REQUEST", "objective": "Search the supplied comment",
        "requested_fact": keyword, "reason": "Demonstrate the evidence workflow",
        "source_types": ["CUSTOMER_COMMENT"], "search_hints": [keyword],
        "priority": "HIGH", "status": "PENDING", "created_by": "SIMULATED_INVESTIGATION",
    })
    state = persist(request_evidence(state, request))
    matching = keyword.casefold() in comment.casefold()
    evidence = []
    if matching:
        evidence.append(EvidenceItem.model_validate({
            "evidence_id": "DEMO-EVIDENCE", "request_id": request.request_id,
            "source_type": "CUSTOMER_COMMENT", "source_reference": "demo/comment",
            "source_location": {}, "extracted_fact": f"The supplied comment contains: {keyword}",
            "raw_excerpt": comment, "relevance": "DIRECT", "confidence": "HIGH",
            "timestamp": now, "modality": "TEXT", "integrity_notes": "Simulated local input",
            "content_hash": hashlib.sha256(comment.encode("utf-8")).hexdigest(), "access_scope": "case",
        }))
    retrieval = EvidenceRetrievalOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
        "handoff_id": "DEMO-RETRIEVAL", "state_revision": state.revision,
        "role": "EVIDENCE_RETRIEVAL", "status": "FOUND" if matching else "NOT_FOUND",
        "evidence_items": evidence,
    })
    state = persist(apply_retrieval(state, request.request_id, retrieval))
    outcome = InvestigationOutput.model_validate({
        "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
        "handoff_id": "DEMO-INVESTIGATION", "state_revision": state.revision,
        "role": "INVESTIGATION", "status": "CONCLUDED" if matching else "NEED_CUSTOMER_INPUT",
        "reason": "Simulation completed" if matching else "The search term was not found in the supplied comment",
        "missing_information": [] if matching else [f"Information about {keyword}"],
    })
    state = persist(finish_investigation(state, outcome))
    if matching:
        draft = (f"The supplied customer comment contains '{keyword}' (source: demo/comment). "
                 "This is a simulated search result, not a diagnosis. Human review is required.")
    else:
        draft = (f"Please provide information about '{keyword}'. "
                 "This is a simulated request and requires human review.")
    return {
        "mode": "SIMULATION_ONLY", "model_usage": "NO_MODEL_CALL", "events": events,
        "state": state.model_dump(mode="json"), "draft": draft, "review_required": True,
    }


def run_echo_sample(root: Path, *, ask: Callable[[str], str] | None = None) -> dict:
    comment = "Synthetic example: Wi-Fi disconnects on channel 100 at 10:02."
    now = datetime.now(timezone.utc)
    state = CaseState.model_validate({
        "case_id": "DEMO001", "run_id": "DEMO-ECHO-RUN",
        "customer_input": {"comment_id": "DEMO-COMMENT", "source_reference": "demo/comment", "text": comment},
        "created_at": now, "updated_at": now, "source_snapshot": "demo-snapshot",
    })
    store = InvestigationStore(root)
    store.save(state, expected_revision=None)
    events = [state.status]

    def persist(next_state: CaseState) -> CaseState:
        saved = store.save(next_state, expected_revision=state.revision)
        events.append(saved.status)
        return saved

    state = persist(route_case(state, "DEBUG_REQUIRED"))
    plan = plan_next_step(state, ask=ask)
    state = persist(apply_investigation_plan(state, plan.output, plan.usage))
    if state.status == "RETRIEVING":
        request = state.evidence_requests[-1]
        matched_hint = next((hint for hint in request.search_hints if hint.casefold() in comment.casefold()), None)
        items = []
        if matched_hint:
            items.append(EvidenceItem.model_validate({
                "evidence_id": "DEMO-EVIDENCE", "request_id": request.request_id,
                "source_type": "CUSTOMER_COMMENT", "source_reference": "demo/comment", "source_location": {},
                "extracted_fact": f"The supplied comment contains: {matched_hint}", "raw_excerpt": comment,
                "relevance": "DIRECT", "confidence": "HIGH", "timestamp": now, "modality": "TEXT",
                "integrity_notes": "Synthetic comment; literal match only",
                "content_hash": hashlib.sha256(comment.encode("utf-8")).hexdigest(), "access_scope": "case",
            }))
        retrieval = EvidenceRetrievalOutput.model_validate({
            "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
            "handoff_id": "DEMO-RETRIEVAL", "state_revision": state.revision,
            "role": "EVIDENCE_RETRIEVAL", "status": "FOUND" if items else "NOT_FOUND",
            "evidence_items": items,
        })
        state = persist(apply_retrieval(state, request.request_id, retrieval))
        outcome = InvestigationOutput.model_validate({
            "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
            "handoff_id": "DEMO-STOP", "state_revision": state.revision, "role": "INVESTIGATION",
            "status": "INCONCLUSIVE", "reason": "Prototype stops after one Echo-led text retrieval",
        })
        state = persist(finish_investigation(state, outcome))
    draft = ("Synthetic prototype only. Review the evidence and remaining information; "
             "no diagnosis or customer message has been produced.")
    reviewer_draft = draft
    if state.echo_advice:
        reviewer_draft += "\n\nEcho next-step suggestions (INTERNAL, reviewer only):\n"
        reviewer_draft += "\n".join(f"- {item.next_step}" for item in state.echo_advice)
    return {
        "mode": "ECHO_SYNTHETIC_PROTOTYPE", "events": events,
        "state": state.model_dump(mode="json"), "draft": draft, "review_required": True,
        "reviewer_draft": reviewer_draft,
        "reviewer_only": {"echo_next_steps": [item.model_dump(mode="json") for item in state.echo_advice]},
    }


def _rows_from_history(history: list[str], earlier: list[str]) -> list[dict]:
    """Comment rows for the history check when the caller gave only the text lines ("Agent: ..." as the parallel
    run writes them): no times are known, and an earlier input of this case is the customer's."""
    rows = [{"ts": "", "author": "Customer", "text": text} for text in earlier]
    for line in history:
        author, separator, text = str(line).partition(": ")
        rows.append({"ts": "", "author": author if separator else "", "text": text if separator else str(line)})
    return rows


def _filter_pasted_log(text: str, skill_filters):
    with tempfile.TemporaryDirectory(prefix="beacon_skill_log_") as directory:
        source = Path(directory) / "source.log"
        excerpt = Path(directory) / "excerpt.log"
        source.write_text(text, encoding="utf-8")
        scope = decide_skill_scope(skill_filters=skill_filters, log_path=str(source))
        if not scope.ok:
            return "", scope
        write_scoped_log(str(source), list(scope.keep), str(excerpt))
        return excerpt.read_text(encoding="utf-8"), scope


def run_manual_question(comment: str, root: Path, *, llm, ask_question=None, ask_investigation=None,
                        history: list[str] | None = None, description: str = "",
                        log_text: str = "", log_domain: str = "wifi", resume: bool = False,
                        case_id: str = "MANUAL001", trigger: CustomerInput | None = None,
                        source_snapshot: str | None = None, log_source=None,
                        progress: Callable[[dict], None] | None = None,
                        narrowing: bool | None = None, case_context: bool | None = None,
                        prompt_cache: bool | None = None,
                        case_background: dict | None = None,
                        history_rows: list[dict] | None = None, history_check: bool | None = None) -> dict:
    """Run one manual case. With resume=True the comment is a new customer comment on the case a
    previous call left in `root` (waiting for the customer or completed): a new audited run that keeps
    the earlier evidence and sees the earlier comments. `case_id`, `trigger` (the exact customer comment) and
    `source_snapshot` let the parallel runner use real case identity instead of the demo defaults.
    `log_source` (a LogSource) is the case's real decoded log: the Investigator's log requests are then
    served from it and analyzed by Handsfree's own agent, instead of from a pasted `log_text`.
    `narrowing` (None = not asked, nothing is recorded) turns on Evidence's log stop-loss: the log is chosen
    from the time written in the triggering comment and only a small window of it is analyzed (see
    investigation_narrowing). `case_context` is recorded here; run_parallel supplies the context itself."""
    comment = comment.strip()
    if not comment:
        raise ValueError("question must not be empty")
    if len(comment) > 4000:
        raise ValueError("question must not exceed 4000 characters")
    history = list(history or [])
    if len(history) > 98 or any(not item.strip() or len(item) > 16000 for item in history):
        raise ValueError("history must contain at most 98 non-empty comments of at most 16000 characters")
    if len(description) > 16000:
        raise ValueError("description must not exceed 16000 characters")
    if not isinstance(log_text, str) or len(log_text) > MAX_WIFI_LOG_CHARS:
        raise ValueError(f"parsed log excerpt must not exceed {MAX_WIFI_LOG_CHARS} characters")
    if log_domain not in {"wifi", "bt"}:
        raise ValueError("log domain must be wifi or bt")
    store = InvestigationStore(root)
    if resume:
        state = store.load(case_id)
        if state is None:
            raise ValueError("There is no earlier case to continue; run a case first")
    else:
        now = datetime.now(timezone.utc)
        state = CaseState.model_validate({
            "case_id": case_id, "run_id": "MANUAL-RUN",
            "customer_input": (trigger.model_dump() if trigger is not None else
                               {"comment_id": "MANUAL-COMMENT", "source_reference": "manual/comment", "text": comment}),
            "created_at": now, "updated_at": now, "source_snapshot": source_snapshot or "manual-snapshot",
        })
        store.save(state, expected_revision=None)
    events = [state.status]

    def persist(next_state: CaseState) -> CaseState:
        saved = store.save(next_state, expected_revision=state.revision)
        events.append(saved.status)
        return saved

    earlier = []
    if resume:
        number = len(state.previous_inputs) + 2
        earlier = [item.text for item in [*state.previous_inputs, state.customer_input]]
        state = persist(resume_with_comment(
            state, trigger or CustomerInput(comment_id=f"MANUAL-COMMENT-{number}",
                                            source_reference="manual/comment", text=comment),
            run_id=f"MANUAL-RUN-{number}", source_snapshot=source_snapshot or f"manual-snapshot-{number}",
            archive=str(getattr(log_source, "pinned_archive", "") or "")))
    # With the history switch on, every other comment of the case is a text source named with its time and author
    # type, so what Investigation is shown says who wrote it (see investigation_history). Without it, the
    # comments are sources as before.
    history_comments = (build_comments(history_rows if history_rows is not None
                                       else _rows_from_history(history, earlier)) if history_check else [])
    history_active = has_support_comment(history_comments)
    if history_check:
        sources = [TextSource(case_id=state.case_id, source_type="CUSTOMER_COMMENT",
                              source_reference=item.reference, text=item.text) for item in history_comments]
    else:
        sources = [TextSource(case_id=state.case_id, source_type="CUSTOMER_COMMENT",
                              source_reference=f"manual/earlier/{index}", text=text)
                   for index, text in enumerate(earlier, 1)]
        sources += [TextSource(case_id=state.case_id, source_type="CUSTOMER_COMMENT",
                               source_reference=f"manual/history/{index}", text=text)
                    for index, text in enumerate(history, 1)]
    sources.append(TextSource(case_id=state.case_id, source_type="CUSTOMER_COMMENT",
                              source_reference="manual/comment", text=comment))
    available_types = ["CUSTOMER_COMMENT"]
    if description.strip():
        sources.insert(0, TextSource(case_id=state.case_id, source_type="OTHER",
                                     source_reference="manual/description", text=description))
        available_types.append("OTHER")
    source_counts = {source_type: sum(source.source_type == source_type for source in sources)
                     for source_type in available_types}
    if log_source is not None:
        available_types.append("LOG_FILE")
        source_counts["LOG_FILE"] = 1
    elif log_text.strip():
        available_types.append("LOG_FILE")
        source_counts["LOG_FILE"] = 1
    log_domain_for_plan = log_source.domain if log_source is not None else log_domain
    log_runtime_skills = {}
    if "LOG_FILE" in available_types:
        log_runtime_skills = (getattr(log_source, "skills", None) if log_source is not None else None)
        if not log_runtime_skills:
            log_runtime_skills = load_beacon_skills(llm, log_domain_for_plan)
        available_log_categories = available_categories(log_domain_for_plan, log_runtime_skills)
    else:
        available_log_categories = ()

    def report(role: str, phase: str, message: str, **details) -> None:
        if progress is not None:
            progress({"role": role, "phase": phase, "message": message,
                      "state": state.status, "round": state.current_round, **details})

    if resume:
        report("ORCHESTRATOR", "started",
               f"Continuing the case with a new customer comment (run {state.run_id}): "
               f"{len(earlier)} earlier comment(s), {len(state.evidence_items)} evidence item(s) and "
               f"{len(state.agent_decisions)} earlier decision(s) kept; round count restarts at 0",
               step="RESUMED", model_usage="NO_MODEL_CALL")
    def halt_log_request(request, reason: str, customer_actionable: bool) -> None:
        """Stop at Evidence: the log is not analyzed. When the customer can fix it (no time, or no log that
        covers it) the case ends INCONCLUSIVE and asks them; otherwise it is BLOCKED (internal)."""
        nonlocal state
        if customer_actionable:
            state = persist(apply_retrieval(state, request.request_id, no_log_available(
                state, request, case_id=state.case_id, reason=reason)))
            state = persist(stop_for_customer(state, reason))
            status = "NOT_FOUND"
        else:
            state = persist(apply_retrieval(state, request.request_id, log_scope_stopped(
                state, request, case_id=state.case_id, reason=reason)))
            status = "PARTIAL"
        report("EVIDENCE_RETRIEVAL", "failed", reason, search_status=status, model_usage="NO_MODEL_CALL",
               stopped_before_analysis=True, asks_customer=customer_actionable)

    def file_log_step(request) -> None:
        """One Investigator log request, served from the case's real decoded log."""
        nonlocal state
        customer_time = None
        scope = None
        runtime_skills = log_runtime_skills
        try:
            skill_filters = resolve_skill_filters(request.log_categories, log_source.domain, runtime_skills)
        except ValueError as error:
            halt_log_request(request, f"The mapped Avatar Skill filter is unavailable ({error}).", False)
            return
        if narrowing:
            customer_time = find_trigger_time(comment)
            if not customer_time:
                about = str(getattr(log_source, "pinned_archive", "") or "")
                halt_log_request(request, (
                    f"The comment about {about} states no time (to the minute), so that log was not analyzed. "
                    f"Please provide the exact date and time the issue occurred in {about}." if about else
                    "The comment that triggered this analysis states no time (to the minute), so no log was "
                    "chosen or downloaded. Please provide the exact date and time the issue occurred, matching "
                    "the attached logs, and tell us which attached log it is about."), True)
                return
            found, note = log_source.select_archive_for_time(customer_time, max_tries=MAX_ARCHIVE_TRIES)
            state = persist(record_evidence_log_choice(state, note, log_source.active_archive))
            report("EVIDENCE_RETRIEVAL", "completed" if found else "failed", note, step="ARCHIVE_CHOICE",
                   model_usage="NO_MODEL_CALL", customer_time=customer_time)
            if not found:
                halt_log_request(request, note, True)
                return
        asked = request.log_capture_id or ""
        if asked:
            report("EVIDENCE_RETRIEVAL", "started",
                   f"The Investigator asks for capture {asked}: {request.log_capture_reason}",
                   step="CAPTURE_SWITCH")
        capture, why = log_source.prepare(request.log_capture_id)
        if capture is None:
            reason = (f"{why} Other captures in this archive: "
                      f"{log_source.other_captures_text(exclude=asked or log_source.current_id)}. "
                      "This does not show that the evidence is absent from the case.")
            state = persist(apply_retrieval(state, request.request_id, no_log_available(
                state, request, case_id=state.case_id, reason=reason)))
            report("EVIDENCE_RETRIEVAL", "completed", reason, search_status="NOT_FOUND",
                   model_usage="NO_MODEL_CALL")
            return
        if narrowing:
            scope = decide_log_scope(skill_filters=skill_filters, log_time_hint=request.log_time_hint,
                                     customer_time=customer_time, log_path=capture.log_path,
                                     align=log_source.align_time)
            if not scope.ok:
                halt_log_request(request, scope.reason, scope.customer_actionable)
                return
        else:
            scope = decide_skill_scope(skill_filters=skill_filters, log_path=capture.log_path)
            if not scope.ok:
                halt_log_request(request, scope.reason, False)
                return
        facts = log_source.facts(capture)
        retrieval = retrieve_log_file_candidate(
            state, request, case_id=state.case_id,
            source_reference=f"{capture.capture_id} ({state.run_id} analysis {state.current_round})", facts=facts,
            skill_filter_trace=list(scope.skill_trace if scope else ()))
        state = persist(apply_retrieval(state, request.request_id, retrieval))
        candidate = retrieval.log_candidates[0]
        report("EVIDENCE_RETRIEVAL", "completed",
               f"Found the case log: capture {capture.capture_id}, trace file "
               f"{os.path.basename(capture.etl_path)} (decoded to {os.path.basename(capture.log_path)}, "
               f"{facts.lines:,} lines)"
               + (f". {scope.reason}" if scope else ""),
               model_usage="NO_MODEL_CALL", evidence_id=candidate.evidence_id,
               source_reference=candidate.source_reference,
               **({"window_lines": scope.window_lines, "window_center": scope.center_source,
                   "window_time": scope.issue_time} if scope else {}))
        handoff = log_analysis_handoff(state, candidate.evidence_id)
        report("LOG_ANALYZER", "started", handoff.analysis_objective,
               source_reference=handoff.source_reference, evidence_id=handoff.evidence_id)
        scoped_dir = None
        scoped = None
        agent_steps: list[str] = []
        try:
            if scope and scope.keep:
                # The excerpt is cut from the complete original log for this request's keywords every time.
                scoped_dir = tempfile.mkdtemp(prefix="beacon_scoped_log_")
                excerpt = os.path.join(scoped_dir, os.path.basename(capture.log_path))
                write_scoped_log(capture.log_path, list(scope.keep), excerpt)
                scoped = (excerpt, list(scope.keep))
            log_output, log_usage = analyze_with_formal_agent(
                log_source, capture, handoff, state, llm, request=request,
                time_hint=scope.issue_time if scope and scope.issue_time else None,
                input_token_cap=ANALYSIS_INPUT_TOKEN_CAP if scope else None, trace=agent_steps,
                allowed_skills={item.skill_id: runtime_skills[item.skill_id] for item in skill_filters},
                **({"prompt_cache": True} if prompt_cache else {}),
                **({"scoped": scoped} if scoped else {}))
        except Exception as error:
            import traceback
            traceback.print_exc()          # the cause stays in the server log; it is not shown to the customer
            log_usage = []
            log_output = LogAnalyzerOutput(
                schema_version="1", case_id=state.case_id, run_id=state.run_id,
                handoff_id="log-agent-error", state_revision=state.revision,
                role="LOG_ANALYZER", status="ERROR",
                reason=f"The Beacon Log Agent could not process this log ({type(error).__name__}).",
            )
        finally:
            if scoped_dir:
                shutil.rmtree(scoped_dir, ignore_errors=True)
        state = persist(apply_log_analysis(state, log_output, usage_calls=log_usage))
        finding = log_output.finding
        report("LOG_ANALYZER", "completed" if log_output.status == "COMPLETE" else "failed",
               log_output.reason or "Beacon Log Agent analysis completed; human review required",
               source_reference=handoff.source_reference, evidence_id=handoff.evidence_id,
               observations=[item.model_dump(mode="json") for item in finding.observations] if finding else [],
               interpretations=finding.interpretations if finding else [],
               unknowns=finding.unknowns if finding else [],
               usage_calls=[item.model_dump(mode="json") for item in log_usage],
               model_usage=None if log_usage else "NO_MODEL_CALL",
               **({"agent_steps": agent_steps} if agent_steps else {}))

    if narrowing is not None or case_context is not None:
        report("ORCHESTRATOR", "completed", flags_text(bool(narrowing), bool(case_context),
                                                      None if prompt_cache is None else bool(prompt_cache)),
               step="SWITCHES",
               model_usage="NO_MODEL_CALL", narrowing=bool(narrowing), case_context=bool(case_context))
    report("ORCHESTRATOR", "started", "Classifying the latest customer comment")
    background = case_background if case_context else None
    classification = classify_input(state, llm, **({"background": background} if background else {}))
    decision = classification.decision
    state = persist(apply_classification(state, decision.route if decision else None, classification.usage,
                                         reason=decision.reason if decision else classification.error))
    report("ORCHESTRATOR", "completed" if decision else "failed",
           decision.reason if decision else classification.error,
           route=state.route, usage=classification.usage.model_dump(mode="json"))
    if state.status == "QUESTION_ANSWERING":
        report("QUESTION_ANSWER", "started", "Querying Echo for a knowledge-base answer")
        result = answer_question(state, ask=ask_question, formatter=llm)
        if result.output:
            state = persist(apply_question_answer(state, result.output, result.usage,
                                                   formatter_usage=result.formatter_usage))
        else:
            state = persist(block_question_answer(state, result.usage, reason=result.error,
                                                   formatter_usage=result.formatter_usage))
        report("QUESTION_ANSWER", "completed" if result.output else "failed",
               result.output.reason if result.output else result.error,
               answer=result.output.answer if result.output else "",
               usage=result.usage.model_dump(mode="json"),
               formatter_usage=result.formatter_usage.model_dump(mode="json") if result.formatter_usage else None)
    if narrowing and log_source is not None and state.status == "INVESTIGATING":
        # Evidence Retrieval chooses the archive from the customer's time when the first log request arrives.
        if not (log_source.captures or log_source.attachments):
            log_source = None
            if "LOG_FILE" in available_types:
                available_types.remove("LOG_FILE")
                source_counts.pop("LOG_FILE", None)
    elif log_source is not None and state.status == "INVESTIGATING":
        # Only a case that needs debugging pays for choosing (and, if needed, downloading) the log archive.
        report("ORCHESTRATOR", "started", "Choosing the log archive for the investigation", step="ARCHIVE_CHOICE")
        note = log_source.ensure_ready()
        state = persist(record_log_archive_choice(state, note, log_source.active_archive))
        report("ORCHESTRATOR", "completed", note, step="ARCHIVE_CHOICE", model_usage="NO_MODEL_CALL")
        if not log_source.captures:                      # nothing could be prepared: text sources only
            log_source = None
            if "LOG_FILE" in available_types:
                available_types.remove("LOG_FILE")
                source_counts.pop("LOG_FILE", None)
    # When the case already holds comments from the support side, the first step is fixed: search them for an answer
    # (one evidence round, so the budget grows by one and the log keeps its three). Investigation then reads what
    # was found and may answer from it; the program checks that claim before it counts.
    must_search_history, search_retried, claim_retried, history_note = history_active, False, False, ""
    if history_active and state.status == "INVESTIGATING" and state.max_rounds < ROUNDS_WITH_HISTORY:
        # Only when it grows: a case that already has the budget (an earlier request of the batch gave it) is
        # unchanged, and saving an unchanged state at its own revision is a conflict.
        state = persist(set_round_budget(state, ROUNDS_WITH_HISTORY))
    while state.status == "INVESTIGATING":
        report("INVESTIGATION", "started", "Asking Echo to select the next investigation action")
        plan = plan_next_step(state, ask=ask_investigation, available_source_types=tuple(available_types),
                              available_source_counts=source_counts,
                              available_log_categories=(available_log_categories
                                                        if "LOG_FILE" in available_types else ()),
                              available_log_category_details=(describe_categories(
                                  available_log_categories, log_domain_for_plan, log_runtime_skills)
                                  if "LOG_FILE" in available_types else []),
                              log_inventory=log_source.inventory() if log_source is not None else None,
                              **({"case_background": background} if background else {}),
                              **({"log_narrowing": True} if narrowing else {}),
                              **({"history": True, "history_first": must_search_history,
                                  "history_note": history_note} if history_active else {}))
        history_note = ""
        if plan.history_claim is not None:
            claim = plan.history_claim
            verdict = verify_claim(state, claim.evidence_ids, claim.quote, claim.reason, history_comments)
            usage_json = plan.usage.model_dump(mode="json")
            if verdict.answered:
                answer = HistoryAnswer(explanation=verdict.explanation, basis=verdict.basis,
                                       usage_call_id=plan.usage.call_id)
                state = persist(record_history_check(state, plan.usage, answer))
                report("INVESTIGATION", "completed",
                       "Already answered by an earlier support comment, so no log is analyzed: "
                       + verdict.explanation, step="ANSWERED_FROM_HISTORY", usage=usage_json,
                       basis=[item.model_dump(mode="json") for item in verdict.basis])
                continue
            state = persist(record_history_check(state, plan.usage, None))
            report("INVESTIGATION", "failed", f"The claim that an earlier comment answers the request was not "
                   f"accepted: {verdict.reason}", step="HISTORY_CLAIM_REJECTED", usage=usage_json)
            if not claim_retried:
                claim_retried = True
                history_note = (f"Your claim that earlier comments answer the request was not accepted "
                                f"({verdict.reason}). Choose another step.")
                continue
            stop = InvestigationOutput.model_validate({
                "schema_version": "1", "case_id": state.case_id, "run_id": state.run_id,
                "handoff_id": f"history-claim-{state.revision}", "state_revision": state.revision,
                "role": "INVESTIGATION", "status": "INCONCLUSIVE",
                "reason": f"An earlier comment was claimed to answer the request but this could not be "
                          f"verified: {verdict.reason}"})
            state = persist(finish_investigation(state, stop))
            continue
        searches_text = (plan.output.status == "NEED_EVIDENCE" and plan.output.request is not None
                         and plan.output.request.source_types != ["LOG_FILE"])
        if must_search_history and not searches_text and not search_retried:
            state = persist(record_history_check(state, plan.usage, None))
            report("INVESTIGATION", "failed", "The first step must search the earlier comments of the case; "
                   "Investigation was asked again", step="HISTORY_FIRST", usage=plan.usage.model_dump(mode="json"))
            search_retried = True
            history_note = ("The first step must be NEED_EVIDENCE with source_kind TEXT that searches the earlier "
                            "comments for an answer already given; do not request a log yet.")
            continue
        must_search_history = False
        state = persist(apply_investigation_plan(state, plan.output, plan.usage))
        report("INVESTIGATION", "failed" if plan.output.status == "BLOCKED" else "completed",
               plan.output.reason, next_step=plan.output.next_step, usage=plan.usage.model_dump(mode="json"))
        if state.status == "RETRIEVING":
            request = state.evidence_requests[-1]
            report("EVIDENCE_RETRIEVAL", "started", request.requested_fact,
                   log_categories=request.log_categories if request.source_types == ["LOG_FILE"] else [])
            if request.source_types == ["LOG_FILE"] and log_source is not None:
                file_log_step(request)
                continue
            if request.source_types == ["LOG_FILE"]:
                try:
                    skill_filters = resolve_skill_filters(request.log_categories, log_domain, log_runtime_skills)
                except ValueError as error:
                    retrieval = log_scope_stopped(state, request, case_id=state.case_id,
                                                  reason=f"The mapped Avatar Skill filter is unavailable ({error}).")
                    state = persist(apply_retrieval(state, request.request_id, retrieval))
                    report("EVIDENCE_RETRIEVAL", "failed", retrieval.reason, search_status="PARTIAL",
                           model_usage="NO_MODEL_CALL", stopped_before_analysis=True)
                    continue
                filtered_text, scope = _filter_pasted_log(log_text, skill_filters)
                if not scope.ok:
                    retrieval = log_scope_stopped(state, request, case_id=state.case_id, reason=scope.reason)
                    state = persist(apply_retrieval(state, request.request_id, retrieval))
                    report("EVIDENCE_RETRIEVAL", "failed", scope.reason, search_status="PARTIAL",
                           model_usage="NO_MODEL_CALL", stopped_before_analysis=True)
                    continue
                retrieval = retrieve_log_candidate(
                    state, request, case_id=state.case_id,
                    source_reference=f"manual/{log_domain}-log", text=filtered_text,
                    skill_filter_trace=scope.skill_trace,
                )
                state = persist(apply_retrieval(state, request.request_id, retrieval))
                candidate = retrieval.log_candidates[0]
                report("EVIDENCE_RETRIEVAL", "completed", scope.reason,
                       model_usage="NO_MODEL_CALL", evidence_id=candidate.evidence_id,
                       source_reference=candidate.source_reference, filter_trace=list(scope.skill_trace))
                handoff = log_analysis_handoff(state, candidate.evidence_id)
                report("LOG_ANALYZER", "started", handoff.analysis_objective,
                       source_reference=handoff.source_reference, evidence_id=handoff.evidence_id)
                try:
                    selected_skills = {item.skill_id: log_runtime_skills[item.skill_id] for item in skill_filters}
                    log_output, log_usage = analyze_with_beacon_agent(
                        filtered_text, handoff, state, llm, domain=log_domain, skills=selected_skills,
                    )
                except Exception:
                    log_usage = []
                    log_output = LogAnalyzerOutput(
                        schema_version="1", case_id=state.case_id, run_id=state.run_id,
                        handoff_id="log-agent-error", state_revision=state.revision,
                        role="LOG_ANALYZER", status="ERROR",
                        reason="The Beacon Log Agent could not process this excerpt.",
                    )
                state = persist(apply_log_analysis(state, log_output, usage_calls=log_usage))
                finding = log_output.finding
                report("LOG_ANALYZER", "completed" if log_output.status == "COMPLETE" else "failed",
                       log_output.reason or "Beacon Log Agent analysis completed; human review required",
                       source_reference=handoff.source_reference, evidence_id=handoff.evidence_id,
                       observations=[item.model_dump(mode="json") for item in finding.observations] if finding else [],
                       interpretations=finding.interpretations if finding else [],
                       unknowns=finding.unknowns if finding else [],
                       usage_calls=[item.model_dump(mode="json") for item in log_usage],
                       model_usage=None if log_usage else "NO_MODEL_CALL")
                available_types.remove("LOG_FILE")
                source_counts.pop("LOG_FILE")
                continue
            candidates = retrieve_text_evidence(state, request, sources, complete_source_types=set(available_types))
            evaluated = evaluate_text_batches(
                state, request, candidates, llm,
                on_batch=lambda number, total: report("EVIDENCE_RETRIEVAL", "started",
                                                      f"Assessing candidate batch {number}/{total}"),
            )
            retrieval = evaluated.output
            state = persist(apply_retrieval(state, request.request_id, retrieval, usage_calls=evaluated.usage_calls))
            assessment_details = [{"source_reference": item.input_reference, "relevance": item.decision,
                                   "reason": item.reason} for item in retrieval.assessment_decisions]
            evidence_details = [{"source_reference": item.source_reference, "excerpt": item.raw_excerpt,
                                 "relevance": item.relevance} for item in retrieval.evidence_items]
            report("EVIDENCE_RETRIEVAL", "failed" if state.status == "BLOCKED" else "completed",
                   retrieval.reason or f"{len(retrieval.evidence_items)} source-backed results retained",
                   search_status=retrieval.status,
                   usage=evaluated.usage_calls[0].model_dump(mode="json") if len(evaluated.usage_calls) == 1 else None,
                   usage_calls=[item.model_dump(mode="json") for item in evaluated.usage_calls]
                               if len(evaluated.usage_calls) > 1 else [],
                   model_usage=None if evaluated.usage_calls else "NO_MODEL_CALL",
                   assessments=assessment_details, evidence=evidence_details)
    reply = None
    kind = reply_kind(state)
    if kind is not None:
        what = "answer" if kind == "ANSWER" else (
            "explanation of what the log showed" if kind == "FOLLOW_UP" and state.log_findings
            else "request for information")
        report("ORCHESTRATOR", "started", f"Writing a customer-safe {what} from the validated result",
               step="WRITING_REPLY")
        reply = write_customer_reply(state, llm)
        report("ORCHESTRATOR", "completed" if reply.text else "failed",
               "Customer-safe reply ready; human review required" if reply.text else
               f"Customer-safe reply unavailable; manual review required. {reply.error}".strip(),
               step="REPLY_READY", usage=reply.usage.model_dump(mode="json") if reply.usage else None,
               model_usage=None if reply.usage else "NO_MODEL_CALL")
    report("ORCHESTRATOR", "started", "Validating references and assembling the internal review draft",
           step="FINALIZING_DRAFT", model_usage="NO_MODEL_CALL")
    state = persist(finalize_review_draft(state, customer_reply=reply))
    report("ORCHESTRATOR", "completed", "Draft ready for human technical review",
           step="DRAFT_READY", draft_id=state.review_draft.draft_id,
           technical_review_status=state.review_draft.technical_review_status, model_usage="NO_MODEL_CALL")
    return {
        "mode": "MANUAL_LIVE_TEST", "selected_route": decision.route if decision else None,
        "classification_reason": decision.reason if decision else classification.error,
        "final_route": state.route, "events": events, "state": state.model_dump(mode="json"),
        "reviewer_draft": state.review_draft.body, "review_required": state.review_draft.review_required,
        "customer_reply": reply.text if reply is not None else "",
        "usage_cost": usage_cost(state.model_dump(mode="json").get("usage_calls")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated investigation prototype; no IPS calls.")
    parser.add_argument("--comment", help="Synthetic customer comment for offline simulation")
    parser.add_argument("--keyword", default="channel", help="Text to search in the comment")
    parser.add_argument("--echo-sample", action="store_true", help="Call Echo with a fixed synthetic example")
    parser.add_argument("--live-question", help="Manual synthetic input sent to the configured LLM and Echo")
    parser.add_argument("--history", action="append", default=[], help="Earlier synthetic comment; may be repeated")
    parser.add_argument("--description", default="", help="Synthetic case description")
    args = parser.parse_args(argv)
    if sum(value is not None and value is not False for value in (args.echo_sample, args.comment, args.live_question)) != 1:
        parser.error("choose exactly one of --comment, --echo-sample or --live-question")
    if args.live_question is not None and (not args.live_question.strip() or len(args.live_question.strip()) > 4000):
        parser.error("--live-question must contain 1 to 4000 characters")
    if args.live_question is None and (args.history or args.description):
        parser.error("--history and --description require --live-question")
    if (len(args.history) > 98 or any(not item.strip() or len(item) > 16000 for item in args.history)
            or len(args.description) > 16000):
        parser.error("history or description exceeds the text prototype limits")
    try:
        with tempfile.TemporaryDirectory(prefix="beacon_investigation_demo_") as root:
            if args.live_question is not None:
                try:
                    from services.ace.cli import _build_llm
                    llm = _build_llm(None)
                except Exception:
                    print("Unable to initialize the configured Avatar LLM; check VPN and key-share access.",
                          file=sys.stderr)
                    return 1
                result = run_manual_question(args.live_question, Path(root), llm=llm,
                                             history=args.history, description=args.description)
            elif args.echo_sample:
                result = run_echo_sample(Path(root))
            else:
                result = run_simulation(args.comment, args.keyword, Path(root))
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())