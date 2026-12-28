from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# A run that is still in progress: nobody is waiting for the customer and nothing has been decided.
ACTIVE_STATUSES = frozenset({"RECEIVED", "ROUTING", "QUESTION_ANSWERING", "INVESTIGATING", "RETRIEVING",
                             "ANALYZING_LOG"})
# Finished cases whose stored state may be deleted once the retention period passed. WAITING_CUSTOMER is
# deliberately absent: an outstanding customer request must survive until the customer replies or a reset.
EXPIRABLE_STATUSES = frozenset({"COMPLETED", "BLOCKED", "INCONCLUSIVE"})
SourceType = Literal[
    "CUSTOMER_COMMENT", "SCREENSHOT", "DOCUMENT", "PREVIOUS_ANALYSIS",
    "LOG_FILE", "LOG_SECTION", "CODE", "OTHER",
]
Confidence = Literal["HIGH", "MEDIUM", "LOW", "UNKNOWN"]


def _to_utc(value):
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return value


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    @field_validator("*", mode="after")
    @classmethod
    def normalize_to_utc(cls, value):
        """Every stored instant is UTC, so states written on machines in different time zones compare
        and sort the same way. The instant itself never changes."""
        if isinstance(value, list):
            return [_to_utc(item) for item in value]
        return _to_utc(value)


class TimeRange(ContractModel):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def validate_order(self) -> TimeRange:
        if self.end < self.start:
            raise ValueError("time range end must not precede start")
        return self


class SourceLocation(ContractModel):
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)
    page: int | None = Field(default=None, ge=1)
    image_id: NonEmptyString | None = None
    region: dict[str, float] | None = None

    @model_validator(mode="after")
    def validate_lines(self) -> SourceLocation:
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("line_start and line_end must be supplied together")
        if self.line_start is not None and self.line_end is not None:
            if self.line_end < self.line_start:
                raise ValueError("line_end must not precede line_start")
        if (self.char_start is None) != (self.char_end is None):
            raise ValueError("char_start and char_end must be supplied together")
        if self.char_start is not None and self.char_end is not None:
            if self.char_end <= self.char_start:
                raise ValueError("char_end must follow char_start")
        return self


class EvidenceRequest(ContractModel):
    request_id: NonEmptyString
    objective: NonEmptyString
    requested_fact: NonEmptyString
    reason: NonEmptyString
    source_types: list[SourceType] = Field(min_length=1)
    search_hints: list[NonEmptyString] = Field(default_factory=list)
    log_categories: list[NonEmptyString] = Field(default_factory=list, max_length=10)
    time_range: TimeRange | None = None
    related_hypothesis_ids: list[NonEmptyString] = Field(default_factory=list)
    priority: Literal["HIGH", "MEDIUM", "LOW"]
    status: Literal["PENDING", "RUNNING", "FOUND", "NOT_FOUND", "NO_LITERAL_MATCH", "NO_RELEVANT_MATCH", "PARTIAL", "ERROR"]
    created_by: NonEmptyString
    request_fingerprint: NonEmptyString | None = None
    source_snapshot: NonEmptyString | None = None
    # LOG requests only. The Investigator may steer the analysis of the case's log: a time clue in the
    # log's own clock, and a different capture of the SAME archive (with the reason it gives for it).
    log_time_hint: NonEmptyString | None = Field(default=None, max_length=200)
    log_capture_id: NonEmptyString | None = Field(default=None, max_length=300)
    log_capture_reason: NonEmptyString | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_log_steering(self) -> EvidenceRequest:
        steering = (self.log_time_hint, self.log_capture_id, self.log_capture_reason)
        if any(steering) and self.source_types != ["LOG_FILE"]:
            raise ValueError("a time clue or capture choice only applies to a log request")
        if self.source_types == ["LOG_FILE"]:
            if not self.log_categories:
                raise ValueError("a log request requires at least one category")
            if self.search_hints:
                raise ValueError("log requests use Skill categories, not search hints")
        elif self.log_categories:
            raise ValueError("log categories only apply to a log request")
        return self


class SkillFilterTrace(ContractModel):
    category_ids: list[NonEmptyString] = Field(min_length=1, max_length=10)
    skill_id: NonEmptyString
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    keywords: list[NonEmptyString] = Field(min_length=1)
    exclusive: list[NonEmptyString] = Field(default_factory=list)
    matched_lines: int = Field(ge=0)
    retained_lines: int = Field(ge=0)


class EvidenceItem(ContractModel):
    evidence_id: NonEmptyString
    request_id: NonEmptyString
    related_request_ids: list[NonEmptyString] = Field(default_factory=list)
    source_type: SourceType
    source_reference: NonEmptyString
    source_location: SourceLocation
    extracted_fact: NonEmptyString
    raw_excerpt: str
    relevance: Literal["DIRECT", "SUPPORTING", "CONTEXT_ONLY", "NOT_RELEVANT"]
    confidence: Confidence
    timestamp: AwareDatetime | None = None
    modality: Literal["TEXT", "IMAGE", "LOG", "MIXED", "OTHER"]
    integrity_notes: str
    content_hash: NonEmptyString
    access_scope: NonEmptyString
    skill_filter_trace: list[SkillFilterTrace] = Field(default_factory=list)


class Statement(ContractModel):
    statement_id: NonEmptyString
    kind: Literal["FACT", "INFERENCE", "HYPOTHESIS", "UNKNOWN"]
    text: NonEmptyString
    evidence_ids: list[NonEmptyString] = Field(default_factory=list)
    finding_ids: list[NonEmptyString] = Field(default_factory=list)
    confidence: Confidence
    origin: Literal["CASE_EVIDENCE", "ECHO_KNOWLEDGE"]
    echo_response_ref: NonEmptyString | None = None
    hypothesis_id: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_references(self) -> Statement:
        if self.origin == "ECHO_KNOWLEDGE" and self.echo_response_ref is None:
            raise ValueError("Echo knowledge requires an Echo response reference")
        if self.origin == "CASE_EVIDENCE" and self.kind in {"FACT", "INFERENCE"}:
            if not self.evidence_ids and not self.finding_ids:
                raise ValueError("case facts and inferences require evidence or finding references")
        if self.kind == "HYPOTHESIS" and self.hypothesis_id is None:
            raise ValueError("hypothesis statements require a hypothesis reference")
        return self


class Hypothesis(ContractModel):
    hypothesis_id: NonEmptyString
    description: NonEmptyString
    status: Literal["ACTIVE", "SUPPORTED", "REJECTED", "UNRESOLVED"]
    confidence: Confidence
    supporting_evidence: list[NonEmptyString] = Field(default_factory=list)
    contradicting_evidence: list[NonEmptyString] = Field(default_factory=list)
    missing_evidence: list[NonEmptyString] = Field(default_factory=list)
    created_by: NonEmptyString
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def validate_timestamps(self) -> Hypothesis:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        return self


class LogObservation(ContractModel):
    text: NonEmptyString
    source_location: SourceLocation


class LogFinding(ContractModel):
    finding_id: NonEmptyString
    evidence_id: NonEmptyString
    analysis_objective: NonEmptyString
    observations: list[LogObservation] = Field(default_factory=list)
    interpretations: list[NonEmptyString] = Field(default_factory=list)
    unknowns: list[NonEmptyString] = Field(default_factory=list)
    timestamps: list[AwareDatetime] = Field(default_factory=list)
    event_names: list[NonEmptyString] = Field(default_factory=list)
    status_codes: list[NonEmptyString] = Field(default_factory=list)
    source_locations: list[SourceLocation] = Field(default_factory=list)


class AgentDecision(ContractModel):
    decision_id: NonEmptyString
    agent: NonEmptyString
    input_reference: NonEmptyString
    decision: NonEmptyString
    reason: NonEmptyString
    output_reference: NonEmptyString
    timestamp: AwareDatetime
    state_revision: int = Field(ge=0, strict=True)
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)


class ModelCallUsage(ContractModel):
    call_id: NonEmptyString
    case_id: NonEmptyString
    run_id: NonEmptyString
    state_revision: int = Field(ge=0, strict=True)
    state: NonEmptyString
    round: int = Field(ge=0, strict=True)
    role: NonEmptyString
    provider: NonEmptyString | None = None
    model_or_deployment: NonEmptyString | None = None
    attempt: int = Field(ge=1, strict=True)
    status: Literal["SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"]
    input_tokens: int | None = Field(default=None, ge=0, strict=True)
    output_tokens: int | None = Field(default=None, ge=0, strict=True)
    cache_read_tokens: int | None = Field(default=None, ge=0, strict=True)
    cache_write_tokens: int | None = Field(default=None, ge=0, strict=True)
    total_tokens: int | None = Field(default=None, ge=0, strict=True)
    usage_status: Literal["REPORTED", "PARTIAL", "UNAVAILABLE", "ESTIMATED"]
    source: NonEmptyString
    started_at: AwareDatetime
    duration_ms: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_usage_status(self) -> ModelCallUsage:
        counts = (self.input_tokens, self.output_tokens, self.cache_read_tokens,
                  self.cache_write_tokens, self.total_tokens)
        if self.usage_status == "UNAVAILABLE" and any(count is not None for count in counts):
            raise ValueError("unavailable usage must not contain token counts")
        if self.usage_status != "UNAVAILABLE" and all(count is None for count in counts):
            raise ValueError("available or partial usage requires at least one token count")
        if self.usage_status == "REPORTED" and any(
            count is None for count in (self.input_tokens, self.output_tokens, self.total_tokens)
        ):
            raise ValueError("reported usage requires input, output and total token counts")
        return self


class CustomerInput(ContractModel):
    comment_id: NonEmptyString
    source_reference: NonEmptyString
    text: str


class InvestigationBudgets(ContractModel):
    max_elapsed_seconds: int | None = Field(default=None, ge=1, strict=True)
    max_total_tokens: int | None = Field(default=None, ge=1, strict=True)
    max_cost: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_currency(self) -> InvestigationBudgets:
        if self.max_cost is not None and self.currency is None:
            raise ValueError("a cost budget requires a currency")
        return self


class EchoAdvice(ContractModel):
    response_ref: NonEmptyString
    next_step: NonEmptyString
    review_only: Literal[True] = True


class EchoAnswer(ContractModel):
    response_ref: NonEmptyString
    answer: NonEmptyString
    citations: list[NonEmptyString] = Field(default_factory=list)
    review_only: Literal[True] = True


class ReviewDraft(ContractModel):
    draft_id: NonEmptyString
    case_id: NonEmptyString
    run_id: NonEmptyString
    source_revision: int = Field(ge=0, strict=True)
    outcome: Literal["COMPLETED", "WAITING_CUSTOMER", "BLOCKED", "INCONCLUSIVE"]
    body: NonEmptyString
    evidence_ids: list[NonEmptyString] = Field(default_factory=list)
    echo_response_refs: list[NonEmptyString] = Field(default_factory=list)
    review_required: Literal[True] = True
    technical_review_status: Literal["PENDING"] = "PENDING"


class HistoryBasis(ContractModel):
    """One earlier support comment an answer rests on: its time and author type, and the words taken from it
    (checked to appear in that comment)."""
    source_reference: NonEmptyString
    date: str
    author: str
    quote: NonEmptyString


class HistoryAnswer(ContractModel):
    """The request was already answered by what the support side said earlier on the case, so no log was
    analyzed. `usage_call_id` is the model call that judged it."""
    explanation: NonEmptyString
    basis: list[HistoryBasis] = Field(min_length=1)
    usage_call_id: NonEmptyString


RUN_SCOPED = ("evidence_items", "log_findings", "hypotheses", "confirmed_facts", "inferences")


class EarlierRun(ContractModel):
    """Where one finished run's items sit in the case lists ([start, end) per list) and the log it used."""
    archive: str = ""
    start: dict[str, int] = Field(default_factory=dict)
    end: dict[str, int] = Field(default_factory=dict)


class CaseState(ContractModel):
    schema_version: Literal["1"] = "1"
    case_id: NonEmptyString
    customer_input: CustomerInput
    # Comments handled by earlier runs of this case, oldest first (kept when a new comment resumes it).
    previous_inputs: list[CustomerInput] = Field(default_factory=list)
    route: Literal["QUESTION", "DEBUG_REQUIRED", "NEED_CLARIFICATION"] | None = None
    status: Literal[
        "RECEIVED", "ROUTING", "QUESTION_ANSWERING", "INVESTIGATING", "RETRIEVING",
        "ANALYZING_LOG", "WAITING_CUSTOMER", "COMPLETED", "BLOCKED", "INCONCLUSIVE",
    ] = "RECEIVED"
    confirmed_facts: list[Statement] = Field(default_factory=list)
    inferences: list[Statement] = Field(default_factory=list)
    echo_knowledge: list[Statement] = Field(default_factory=list)
    other_statements: list[Statement] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    evidence_requests: list[EvidenceRequest] = Field(default_factory=list)
    evidence_items: list[EvidenceItem] = Field(default_factory=list)
    log_findings: list[LogFinding] = Field(default_factory=list)
    open_questions: list[NonEmptyString] = Field(default_factory=list)
    rejected_hypotheses: list[NonEmptyString] = Field(default_factory=list)
    missing_information: list[NonEmptyString] = Field(default_factory=list)
    agent_decisions: list[AgentDecision] = Field(default_factory=list)
    usage_calls: list[ModelCallUsage] = Field(default_factory=list)
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)
    echo_response_refs: list[NonEmptyString] = Field(default_factory=list)
    echo_advice: list[EchoAdvice] = Field(default_factory=list)
    echo_answers: list[EchoAnswer] = Field(default_factory=list)
    review_draft: ReviewDraft | None = None
    history_answer: HistoryAnswer | None = None
    current_round: int = Field(default=0, ge=0, strict=True)
    max_rounds: int = Field(default=3, ge=1, strict=True)
    revision: int = Field(default=0, ge=0, strict=True)
    input_revision: int = Field(default=0, ge=0, strict=True)
    run_id: NonEmptyString
    source_snapshot: NonEmptyString | None = None
    # How many items of each list existed when the current run started (see this_run). {} = the run is the first.
    run_marks: dict[str, int] = Field(default_factory=dict)
    run_archive: str = ""            # the log this run's request is pinned to; "" = not pinned
    earlier_runs: list[EarlierRun] = Field(default_factory=list)
    budgets: InvestigationBudgets = Field(default_factory=InvestigationBudgets)
    stop_reason: NonEmptyString | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    def this_run(self) -> CaseState:
        """A read-only view with what the current run gathered plus what earlier runs found in the SAME log (a
        follow-up question on it). Findings, evidence and facts about another log must not reach this run's
        analysis, reply or draft. Never validated or saved."""
        if not self.run_marks:
            return self

        def kept(name: str) -> list:
            items = getattr(self, name)
            same = [item for run in self.earlier_runs if self.run_archive and run.archive == self.run_archive
                    for item in items[run.start.get(name, 0):run.end.get(name, 0)]]
            return same + items[self.run_marks.get(name, 0):]

        return self.model_copy(update={name: kept(name) for name in RUN_SCOPED})

    @model_validator(mode="after")
    def validate_state(self) -> CaseState:
        if self.current_round > self.max_rounds:
            raise ValueError("current_round must not exceed max_rounds")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")

        # An edited comment keeps its ID but not its text, and counts as new input; only an identical
        # (ID, text) pair is the same comment seen twice.
        handled = [(item.comment_id, item.text) for item in [self.customer_input, *self.previous_inputs]]
        if len(handled) != len(set(handled)):
            raise ValueError("a customer comment can only be handled once")

        statements = self.confirmed_facts + self.inferences + self.echo_knowledge + self.other_statements
        collections = (
            ("statement", [item.statement_id for item in statements]),
            ("hypothesis", [item.hypothesis_id for item in self.hypotheses]),
            ("request", [item.request_id for item in self.evidence_requests]),
            ("evidence", [item.evidence_id for item in self.evidence_items]),
            ("finding", [item.finding_id for item in self.log_findings]),
            ("decision", [item.decision_id for item in self.agent_decisions]),
            ("usage", [item.call_id for item in self.usage_calls]),
        )
        for label, identifiers in collections:
            if len(identifiers) != len(set(identifiers)):
                raise ValueError(f"duplicate {label} ID")

        hypotheses = {item.hypothesis_id: item for item in self.hypotheses}
        requests = {item.request_id for item in self.evidence_requests}
        evidence = {item.evidence_id: item for item in self.evidence_items}
        findings = {item.finding_id: item for item in self.log_findings}
        usage_ids = {item.call_id for item in self.usage_calls}
        echo_refs = set(self.echo_response_refs)

        def require_ids(references: list[str], available: set[str], label: str) -> None:
            if not set(references).issubset(available):
                raise ValueError(f"unresolved {label} reference")

        if any(item.kind != "FACT" or item.origin != "CASE_EVIDENCE" for item in self.confirmed_facts):
            raise ValueError("confirmed_facts must contain case-evidence facts")
        if any(item.kind != "INFERENCE" or item.origin != "CASE_EVIDENCE" for item in self.inferences):
            raise ValueError("inferences must contain case-evidence inferences")
        if any(item.origin != "ECHO_KNOWLEDGE" for item in self.echo_knowledge):
            raise ValueError("echo_knowledge must contain Echo statements")
        if any(item.kind not in {"HYPOTHESIS", "UNKNOWN"} for item in self.other_statements):
            raise ValueError("other_statements must contain hypotheses or unknowns")

        for item in self.evidence_requests:
            require_ids(item.related_hypothesis_ids, set(hypotheses), "hypothesis")
        for item in self.evidence_items:
            require_ids([item.request_id], requests, "request")
            require_ids(item.related_request_ids, requests, "request")
            if item.request_id in item.related_request_ids or len(item.related_request_ids) != len(set(item.related_request_ids)):
                raise ValueError("related request IDs must be unique and exclude the original request")
            if item.relevance == "NOT_RELEVANT":
                raise ValueError("irrelevant items must not be stored as evidence")
        for item in self.log_findings:
            require_ids([item.evidence_id], set(evidence), "evidence")
            if evidence[item.evidence_id].source_type not in {"LOG_FILE", "LOG_SECTION"}:
                raise ValueError("log findings must reference log evidence")
        for item in self.hypotheses:
            require_ids(item.supporting_evidence + item.contradicting_evidence, set(evidence), "evidence")
        require_ids(self.rejected_hypotheses, set(hypotheses), "hypothesis")
        if any(hypotheses[identifier].status != "REJECTED" for identifier in self.rejected_hypotheses):
            raise ValueError("rejected_hypotheses must reference rejected hypotheses")
        for item in statements:
            require_ids(item.evidence_ids, set(evidence), "evidence")
            require_ids(item.finding_ids, set(findings), "finding")
            if item.hypothesis_id is not None:
                require_ids([item.hypothesis_id], set(hypotheses), "hypothesis")
            if item.origin == "ECHO_KNOWLEDGE":
                require_ids([item.echo_response_ref], echo_refs, "Echo response")
            if item.kind == "FACT" and item.origin == "CASE_EVIDENCE":
                direct_ids = set(item.evidence_ids) | {findings[identifier].evidence_id for identifier in item.finding_ids}
                if not any(evidence[identifier].relevance == "DIRECT" for identifier in direct_ids):
                    raise ValueError("case facts require direct evidence")
        require_ids(self.usage_call_ids, usage_ids, "usage")
        usage_by_id = {item.call_id: item for item in self.usage_calls}
        for item in [*self.echo_advice, *self.echo_answers]:
            require_ids([item.response_ref], echo_refs, "Echo response")
            require_ids([item.response_ref], usage_ids, "usage")
            if (usage_by_id[item.response_ref].provider != "Echo MCP"
                    or usage_by_id[item.response_ref].status != "SUCCEEDED"):
                raise ValueError("Echo output requires a successful Echo call")
        for item in self.agent_decisions:
            require_ids(item.usage_call_ids, usage_ids, "usage")
        if any(item.case_id != self.case_id for item in self.usage_calls):
            raise ValueError("usage calls must belong to this case")
        if self.review_draft is not None:
            draft = self.review_draft
            if (draft.case_id != self.case_id or draft.run_id != self.run_id
                    or draft.source_revision >= self.revision or draft.outcome != self.status):
                raise ValueError("review draft must match the finalized case and earlier revision")
            require_ids(draft.evidence_ids, set(evidence), "evidence")
            require_ids(draft.echo_response_refs, echo_refs, "Echo response")
        return self


class Handoff(ContractModel):
    schema_version: Literal["1"]
    case_id: NonEmptyString
    run_id: NonEmptyString
    handoff_id: NonEmptyString
    state_revision: int = Field(ge=0, strict=True)
    role: NonEmptyString


class QuestionAnswerInput(Handoff):
    role: Literal["QUESTION_ANSWER"]
    question: NonEmptyString
    allowed_kb_scope: NonEmptyString
    context_refs: list[NonEmptyString] = Field(default_factory=list)


class QuestionAnswerOutput(Handoff):
    role: Literal["QUESTION_ANSWER"]
    status: Literal["ANSWERED", "INSUFFICIENT_DOCUMENTATION", "DEBUG_REQUIRED", "NEED_CLARIFICATION"]
    answer: str = ""
    echo_response_ref: NonEmptyString | None = None
    citations: list[NonEmptyString] = Field(default_factory=list)
    reason: str = ""
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_answer(self) -> QuestionAnswerOutput:
        if self.status == "ANSWERED" and (not self.answer.strip() or self.echo_response_ref is None):
            raise ValueError("answered questions require an answer and an Echo response reference")
        return self


class InvestigationInput(Handoff):
    role: Literal["INVESTIGATION"]
    route: Literal["DEBUG_REQUIRED"]
    state_ref: NonEmptyString
    evidence_ids: list[NonEmptyString] = Field(default_factory=list)
    max_rounds: int = Field(ge=1, strict=True)


class EvidenceRetrievalInput(Handoff):
    role: Literal["EVIDENCE_RETRIEVAL"]
    request: EvidenceRequest


class LogCandidate(ContractModel):
    evidence_id: NonEmptyString
    source_reference: NonEmptyString
    source_location: SourceLocation


class EvidenceRetrievalOutput(Handoff):
    role: Literal["EVIDENCE_RETRIEVAL"]
    status: Literal["FOUND", "NOT_FOUND", "NO_LITERAL_MATCH", "NO_RELEVANT_MATCH", "PARTIAL", "ERROR"]
    evidence_items: list[EvidenceItem] = Field(default_factory=list)
    log_candidates: list[LogCandidate] = Field(default_factory=list)
    reason: str = ""
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)
    assessment_decisions: list[AgentDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_result(self) -> EvidenceRetrievalOutput:
        has_results = bool(self.evidence_items or self.log_candidates)
        if self.status == "FOUND" and not has_results:
            raise ValueError("FOUND requires evidence or log candidates")
        if self.status in {"NOT_FOUND", "NO_LITERAL_MATCH", "NO_RELEVANT_MATCH", "ERROR"} and has_results:
            raise ValueError("negative search results and errors cannot contain results")
        if self.status in {"PARTIAL", "ERROR"} and not self.reason.strip():
            raise ValueError("partial and failed retrieval require a reason")
        if any(item.relevance == "NOT_RELEVANT" for item in self.evidence_items):
            raise ValueError("irrelevant items must not be returned as evidence")
        return self


class LogAnalyzerInput(Handoff):
    role: Literal["LOG_ANALYZER"]
    evidence_id: NonEmptyString
    source_reference: NonEmptyString
    source_location: SourceLocation
    analysis_objective: NonEmptyString
    time_range: TimeRange | None = None
    allowed_reference_ids: list[NonEmptyString] = Field(default_factory=list)


class LogAnalyzerOutput(Handoff):
    role: Literal["LOG_ANALYZER"]
    status: Literal["COMPLETE", "PARTIAL", "ERROR"]
    finding: LogFinding | None = None
    reason: str = ""
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_finding(self) -> LogAnalyzerOutput:
        if self.status == "COMPLETE" and self.finding is None:
            raise ValueError("complete log analysis requires a finding")
        if self.status == "ERROR" and not self.reason.strip():
            raise ValueError("log analysis errors require a reason")
        return self


class HypothesisProposal(ContractModel):
    """A possible cause suggested by Echo. Status and confidence are never taken from Echo; the controller
    derives them from the evidence the case actually holds."""
    description: NonEmptyString = Field(max_length=300)
    supporting_evidence: list[NonEmptyString] = Field(default_factory=list, max_length=10)
    contradicting_evidence: list[NonEmptyString] = Field(default_factory=list, max_length=10)
    missing_evidence: list[NonEmptyString] = Field(default_factory=list, max_length=10)


class InvestigationOutput(Handoff):
    role: Literal["INVESTIGATION"]
    status: Literal["NEED_EVIDENCE", "CONCLUDED", "BLOCKED", "NEED_CUSTOMER_INPUT", "INCONCLUSIVE"]
    reason: NonEmptyString
    request: EvidenceRequest | None = None
    confirmed_facts: list[Statement] = Field(default_factory=list)
    inferences: list[Statement] = Field(default_factory=list)
    hypotheses: list[NonEmptyString] = Field(default_factory=list)
    hypothesis_proposals: list[HypothesisProposal] = Field(default_factory=list, max_length=5)
    missing_information: list[NonEmptyString] = Field(default_factory=list)
    usage_call_ids: list[NonEmptyString] = Field(default_factory=list)
    next_step: NonEmptyString | None = None

    @model_validator(mode="after")
    def validate_investigation(self) -> InvestigationOutput:
        if self.status == "NEED_EVIDENCE" and self.request is None:
            raise ValueError("NEED_EVIDENCE requires an evidence request")
        if self.status != "NEED_EVIDENCE" and self.request is not None:
            raise ValueError("only NEED_EVIDENCE can include an evidence request")
        if any(item.kind != "FACT" or item.origin != "CASE_EVIDENCE" for item in self.confirmed_facts):
            raise ValueError("confirmed_facts must contain case-evidence facts")
        if any(item.kind != "INFERENCE" or item.origin != "CASE_EVIDENCE" for item in self.inferences):
            raise ValueError("inferences must contain case-evidence inferences")
        if self.status == "NEED_CUSTOMER_INPUT" and not self.missing_information:
            raise ValueError("NEED_CUSTOMER_INPUT requires missing information")
        return self


class CustomerRequestedItem(ContractModel):
    name: NonEmptyString
    reason: NonEmptyString


class CustomerInformationRequest(Handoff):
    role: Literal["ORCHESTRATOR"]
    status: Literal["WAITING_CUSTOMER"]
    draft: NonEmptyString
    requested_items: list[CustomerRequestedItem] = Field(min_length=1)
    resume_case_id: NonEmptyString
    review_required: Literal[True]

    @model_validator(mode="after")
    def validate_case(self) -> CustomerInformationRequest:
        if self.resume_case_id != self.case_id:
            raise ValueError("resume_case_id must match case_id")
        return self