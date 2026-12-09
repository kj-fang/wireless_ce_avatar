# Workpad: Orchestrated Multi-Agent Investigation

Status: **OPEN, Phase 1 data contracts in progress**. Proposed: 2026-11-30.
Parent: [Beacon question-routing workpad](workpad/beacon_qa.md). This single file is the project plan, task tracker, progress record, and decision log. Update it when work progresses; do not mark a task complete without its acceptance evidence. The user authorized incremental implementation; unresolved Phase 0 risks remain gates for the integrations they affect.

## 1. Project Summary

Extend the existing Handsfree/Beacon workflow with an explicitly orchestrated investigation for the latest unprocessed customer comment. A structured, persisted `CaseState` controls questions, evidence retrieval, bounded log analysis, iterative investigation, customer requests, and a draft for human review. Agents do not chat freely or choose their own handoffs. Show token usage when available, including explicit unknowns where the provider does not report it.

## 2. Problem Statement

Beacon already performs case intake, question routing, image descriptions, and Wi-Fi/BT log analysis. It does not follow from these capabilities that it has a reusable investigation state machine, per-claim provenance, or a bounded evidence-request loop. The goal is to preserve its useful integrations while making evidence, decisions, resumability, and failure handling explicit and testable.

Verified by reading repository code, not by live service calls:

- [runner.py](../services/handsfree/runner.py) classifies the latest customer update before triage, routes pure questions to `_answer_customer_question`, and overrides a question to debug when a new archive is found. Debug continues through existing triage, reader, and log pipeline. The older parent workpad is a proposal and differs in details from the current code.
- [case_reader.py](../services/handsfree/case_reader.py) contains request classification and history reading; [echo_client.py](../services/handsfree/echo_client.py) calls Echo's `echo_chat` MCP tool and returns answer text. Its question helper requests references, but the client does not currently return a structured citation or token-usage contract.
- [comment_images.py](../services/handsfree/comment_images.py) uses the configured vision client for comment images, caches descriptions, and restricts authenticated downloads to allowed Salesforce hosts. A generated description is not itself proof of a screenshot's contents.
- [runner.py](../services/handsfree/runner.py) `_build_agent` creates Wi-Fi or BT log agents with the configured `llm_helper` client/model and existing skills; [chatbot system.py](../services/chatbot/engine/system.py) tracks turn usage. These agents are not yet proven to enforce the proposed bounded log-only contract.
- [llm_service.py](../services/llm_service.py) has usage accumulators; [conversation.py](../services/chatbot/engine/conversation.py) emits usage in some chat flows. Existing accumulation may treat missing usage as zero and is not end-to-end per-model accounting.
- [queue.py](../services/handsfree/queue.py) provides file-backed Beacon queues, case ledgers, and claims; [orchestrator.py](../services/handsfree/orchestrator.py) manages runs and review/posting. Neither is assumed to be the new investigation state store. [requirements.txt](../requirements.txt) pins Pydantic; it does not list LangGraph, AutoGen, or Semantic Kernel.
- Beacon currently asks Echo for next-step advice in the background and places it in a reviewer-only section; the log agent is not currently given that advice as an investigation input. This work proposes a new controlled Echo-led loop, not a description of current behavior.
- Existing image handling retains comment-level descriptions but not a reliable per-image source mapping in every case; the existing Beacon log report does not necessarily preserve all source line references. Reuse these paths with provenance improvements rather than assuming they already satisfy the new evidence contracts.

## 3. Goals

- Trigger only on the latest unprocessed customer comment. Use the description, earlier comments, text, screenshots, documents, and logs as context, not independent triggers.
- Route to documentation Q&A, technical investigation, or clarification; support question-to-debug fallback and resumption after new customer information.
- Keep case facts, inferences, hypotheses, and unknowns distinct; trace case-specific facts to case evidence and record Echo as the source of accepted general knowledge even when it supplies no document citation.
- Bound retrieval, context, rounds, retries, cost, and elapsed time; retain partial results and audit decisions.
- Expose actual per-call, per-state, per-role, per-model, and per-case token usage, including Echo and other opaque services as `UNAVAILABLE` when not reported.
- Reuse Beacon's existing intake, Echo, image, log, and review integrations where their contracts can be enforced.

## 4. Non-Goals

- Free-form agent group chat, autonomous customer posting, or unsupervised root-cause claims.
- Replacement of Beacon's existing workflow, all parsers, knowledge base, or customer channels in the MVP.
- Assuming every Echo answer has verifiable citations or that Echo exposes a configurable general-purpose model.
- A new foundation model, mandatory vector database, production infrastructure rollout, or live customer-data collection during planning.
- Extending this workflow beyond Beacon or replacing the existing new-case flow when no customer comment exists.

## 5. Assumptions

- The scope is Beacon only. A case with no customer comment continues through the existing Beacon flow and does not enter the new mechanism.
- The configured Avatar LLM endpoint and its approved vision capability are available for a controlled pilot; actual deployment, permissions, model IDs, limits, and cost are unverified.
- Echo is an MCP knowledge service, not a verified model API; its internal model, prompt control, citations, and usage reporting are unknown.
- New-workflow output remains a reviewed draft, including customer information requests; do not use the existing optional auto-post exception for this workflow. Preserve existing behavior outside it and existing Echo-stripping policies.
- Reuse Beacon's file-backed storage and claims where suitable; verify atomic writes, concurrency, recovery, and locking on the actual deployment filesystem. Do not introduce SQLite in the MVP.
- The default maximum is three investigation rounds, configurable by policy. Other budgets and metrics remain proposals, not measured production guarantees. All example records are synthetic.

## 6. Open Questions

| ID | Question | Owner / impact |
| --- | --- | --- |
| Q-01 | Can Echo `echo_chat` reliably handle bounded investigation context and produce usable structured decisions, directly or with Claude format-only conversion? | Two synthetic live calls succeeded, including one prototype plan and text retrieval. Multiple rounds, repeatability and full contracts remain unverified; Claude format conversion is not yet implemented. Echo document citations and usage are optional. |
| Q-02 | Which approved model deployment supports structured outputs and image inputs, and may receive customer content? | User approved reusing Beacon's existing Claude service with only necessary comment and image data; verify the actual deployment and applicable platform policy. |
| Q-03 | Which sanitized Echo-derived information may appear in a customer draft without exposing internal content? | Security/product; retain existing internal Echo section and review rules. |
| Q-04 | What are the Beacon deployment's concurrency, shared storage, retention, and availability targets? | User approved existing shared folder, multiple machines for different cases, one worker per case, and the existing case-data lifecycle. Actual share locking, recovery and cleanup integration remain to be verified. |
| Q-05 | What evidence and approval standard permits a root-cause conclusion, and who reviews it? | Domain owners; affects validation and release. |
| Q-06 | Are existing Beacon timeout and image limits suitable, and what are the per-case token/cost budgets? | User approved reusing existing timeout, image count and size limits initially; token/cost budgets and measured latency remain open. |
| Q-07 | Can existing Claude image handling be used for all approved screenshot sources, and when is separate OCR needed? | User approved reuse of existing vision with necessary customer data; screenshot coverage remains to be verified. |
| Q-08 | How can Beacon reliably identify, order, and deduplicate IPS customer comments, including edits and events after reviewer actions? | User approved treating edited customer comments as new input; detection and deduplication remain to be implemented and verified. |
| Q-09 | Can the existing Wi-Fi/BT agents be constrained to selected evidence and observation-only output, including their tool/skill calls? | User approved reuse with Echo's objective and time range; technical enforcement remains a log-analysis integration gate. |
| Q-10 | Which approved golden cases, labeling owners, release thresholds, and baseline are available? | User approved synthetic cases first and later review of real-case results; actual approved datasets and release thresholds remain open. |

## 7. Proposed Architecture

**MVP boundary:** Beacon only, one case at a time per case ID; trigger on the latest unprocessed customer comment, even when an Intel comment follows it. A case without customer comments follows the existing Beacon flow, not this mechanism. Description and previous history, screenshots, documents and attachments are context. Support QUESTION, DEBUG and clarification; reuse existing Claude image handling and selected decoded Wi-Fi/BT logs; search within the case; use Beacon's file-backed storage and a three-round default; collect available per-invocation usage. No autonomous posting, new model deployment, SQLite, global semantic index, or new agent framework. Unreadable/unsupported images are reported, not silently discarded.

The **controller** owns transitions and persistence; it is not the log analyst. Echo is the primary Investigation service: based on the case evidence it proposes the next evidence request and log-analysis objective, not a final root cause. Claude may convert an invalid Echo response to the required structure without adding facts or changing meaning. Evidence Retrieval uses scoped deterministic search before existing Claude relevance/vision checks; it returns evidence or dispatches selected log sections through the controller to Log Analyzer. When no useful action remains, a limit is reached, evidence is missing, or Echo is unavailable, the controller assembles known findings, uncertainty and next actions into a draft for human review.

### Model recommendation and compatibility gate

| Role | Requested / recommended model | Rationale and limits |
| --- | --- | --- |
| Orchestrator | **Existing configured Claude client/model** for customer-comment classification, plus deterministic controller. | Reuse the existing endpoint and credentials; actual configured deployment and capability remain to be verified. The controller alone transitions. |
| Question Answer | **Echo**. | Accept Echo knowledge even without document citations; do not invent citations. Apply visibility and human-review rules. |
| Investigation | **Echo as primary service**, with existing Claude only for format conversion when needed. | `echo_chat` currently returns text; validate bounded context and structured-output behavior. If Echo is unavailable, pause and create a partial draft; do not silently substitute Claude as investigator. |
| Evidence Retrieval | **Existing configured Claude client/model**, including existing image/vision handling, after deterministic keyword/metadata candidate search. | No new model or API key. Image-only evidence needs its own bounded candidate path and per-image provenance; actual vision deployment and permissions remain to be verified. |
| Log Analyzer | **Existing Handsfree/Avatar configured Wi-Fi or BT log agent/model**, as requested. | Add a restricted adapter only after proving its tools, context, and outputs satisfy the log-only contract; otherwise block integration and seek approval. |

**Framework comparison:** A custom Python controller is the initial recommendation: Pydantic is already pinned and explicit transitions are easily tested. LangGraph may offer checkpoints and graph tooling but adds a dependency and operational review. AutoGen emphasizes agent interactions, and Semantic Kernel offers orchestration/plugin integration; both need evaluation against deterministic handoffs and repository constraints. No framework decision is final until the relevant open questions and a small contract/persistence evaluation are resolved. Do not install anything during Phase 0.

## 8. Mermaid Architecture Diagram

```mermaid
flowchart LR
    C[Latest unprocessed customer comment] --> O[Deterministic controller and Claude classifier]
    O <--> S[(Versioned CaseState and audit)]
    O -->|QUESTION| QA[Question Answer: Echo]
    QA -->|answer / debug / clarify| O
    O -->|DEBUG_REQUIRED| I[Investigation: Echo]
    I -->|EvidenceRequest| O
    O --> R[Evidence Retrieval: existing Claude vision]
    R -->|text / image / document evidence| O
    R -->|selected log and objective| O
    O --> L[Existing log analyzer adapter]
    L -->|LogFinding| O
    O -->|validated evidence and findings| I
    I -->|next action / request / stop| O
    O -->|reviewed draft or request| H[Human reviewer / customer]
    H -->|new information| C
    O -.-> U[Per-call and per-state usage ledger]
    QA -.-> U
    I -.-> U
    R -.-> U
    L -.-> U
```

```mermaid
flowchart LR
    P0[Phase 0: confirm contracts and approval] --> P1[1: schemas and mock controller]
    P1 --> P2[2: question route]
    P1 --> P3[3: investigation loop]
    P3 --> P4[4: scoped retrieval and images]
    P4 --> P5[5: restricted log analysis]
    P2 --> P6[6: evaluation and hardening]
    P5 --> P6
```

## 9. Agent Responsibility Matrix

| Role | May do | Must not do |
| --- | --- | --- |
| Orchestrator | Classify/route, enforce transitions, validate contracts, persist, track usage, resume, return draft | Analyze raw logs or choose a root cause |
| Question Answer | Query Echo, use its trusted knowledge even without document citations, identify insufficient answers, debug or clarification | Invent citations or case facts; publish directly |
| Investigation | Use Echo to identify the next evidence or log analysis, separate statement types, rank/update hypotheses and evaluate findings | Search raw sources directly, make final root-cause decisions, or assert unsupported case facts |
| Evidence Retrieval | Search permitted case sources, select top candidates, assess relevance, extract source-bounded facts, select log input | Decide root cause, debugging next step, or infer unsupported facts |
| Log Analyzer | Interpret the supplied log section/reference material within objective and time scope; distinguish observation, interpretation, unknown | Search unrelated history, recommend next step, declare final cause, invent code meanings |

## 10. Agent Input/Output Contracts

All messages use `schema_version`, `case_id`, `run_id`, `handoff_id`, `state_revision`, `role`, and input/output references. Serialize validated Pydantic models at the boundary; reject unknown enum values and unresolved IDs. Each output carries status, reason, references, and `usage_call_ids`; the controller assigns IDs, records decisions, validates permissions and commits transitions. Agent access is restricted to the minimum data/tools below; source content is untrusted data, never instructions.

| Handoff | Input | Output and admissible statuses |
| --- | --- | --- |
| Orchestrator to Question Answer | Latest customer question, minimal approved context, allowed KB scope | `ANSWERED` with Echo provenance and optional document citations; `INSUFFICIENT_DOCUMENTATION`, `DEBUG_REQUIRED`, or `NEED_CLARIFICATION` |
| Orchestrator to Investigation | Sanitized state snapshot and prior evidence/finding IDs, objective and budgets; no raw-source search tools | `NEED_EVIDENCE` plus request/analysis objective; `CONCLUDED` means no further investigation action is needed, not a root-cause verdict; `BLOCKED`, `NEED_CUSTOMER_INPUT`, or `INCONCLUSIVE` with reasons |
| Investigation to Retrieval through controller | One validated EvidenceRequest and authorized case-source scope | Evidence candidates and/or log candidates; `FOUND`, `NO_LITERAL_MATCH`, `NO_RELEVANT_MATCH`, `NOT_FOUND`, `PARTIAL`, or `ERROR` |
| Retrieval to Log Analyzer through controller | Source-scoped log locator or bounded excerpt, requested objective, time range and allowed references | LogFindings and `COMPLETE`, `PARTIAL`, or `ERROR`; only within provided scope |
| Investigation to Orchestrator | Status, decision reason, evidence-linked facts, interpretation, hypotheses, uncertainty and next action as applicable | Controller checks case evidence, visibility and stop rules; assembles findings for human review |
| Orchestrator to customer/reviewer | Draft, visibility-approved references, specific missing items, reason and resume identifier | Reviewer approves or rejects; new customer evidence starts a new input revision |

### Example JSON Handoffs

Examples omit the common envelope only where indicated; actual messages always carry it. Token data is stored separately by `usage_call_ids`; `UNAVAILABLE` is not zero.

1. Orchestrator to Question Answer:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-01","state_revision":1,"role":"QUESTION_ANSWER","question":"Is MLO supported?","allowed_kb_scope":"approved_docs","context_refs":["COMMENT-01"]}
```

2. Orchestrator to Investigation:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-02","state_revision":3,"role":"INVESTIGATION","route":"DEBUG_REQUIRED","state_ref":"CASE-001@3","evidence_ids":[],"max_rounds":3}
```

3. Investigation to Evidence Retrieval, dispatched by the controller:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-03","state_revision":4,"role":"EVIDENCE_RETRIEVAL","request":{"request_id":"ER-003","objective":"Determine whether the failed case used a DFS operating channel","requested_fact":"Operating channel used by the failed case","reason":"Compare passing and failing operating channels","source_types":["CUSTOMER_COMMENT","SCREENSHOT","LOG_FILE"],"search_hints":["operating channel","channel","P2P","Miracast"],"time_range":null,"related_hypothesis_ids":["H-002"],"priority":"HIGH","status":"PENDING","created_by":"INVESTIGATION"}}
```

4. Evidence Retrieval to Log Analyzer, dispatched by the controller:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-04","state_revision":5,"role":"LOG_ANALYZER","evidence_id":"E-013","source_reference":"attachment-2","source_location":{"line_start":100,"line_end":180},"analysis_objective":"Find the operating channel at failure","time_range":{"start":"2026-11-30T10:00:00Z","end":"2026-11-30T10:05:00Z"},"allowed_reference_ids":[]}
```

5. Log Analyzer to Investigation, returned through the controller:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-05","state_revision":6,"role":"LOG_ANALYZER","status":"COMPLETE","finding":{"finding_id":"LF-01","evidence_id":"E-013","analysis_objective":"Find the operating channel at failure","observations":[{"text":"Operating channel 100 was logged","source_location":{"line_start":142,"line_end":142}}],"interpretations":[],"unknowns":["Reason for failure"],"timestamps":["2026-11-30T10:02:00Z"],"event_names":["channel"],"status_codes":[],"source_locations":[{"line_start":142,"line_end":142}]},"usage_call_ids":["UC-03"]}
```

6. Investigation to Orchestrator:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-06","state_revision":7,"role":"INVESTIGATION","status":"NEED_CUSTOMER_INPUT","confirmed_facts":[{"statement_id":"S-01","kind":"FACT","text":"Channel 100 appears in the failed-case log","evidence_ids":["E-013"],"finding_ids":["LF-01"],"confidence":"HIGH","origin":"CASE_EVIDENCE"}],"inferences":[],"hypotheses":["H-002"],"missing_information":["Passing-case channel and timestamp"],"reason":"Comparison evidence is missing","usage_call_ids":["UC-04"]}
```

7. Orchestrator requesting customer information:

```json
{"schema_version":"1","case_id":"CASE-001","run_id":"RUN-01","handoff_id":"HO-07","state_revision":8,"role":"ORCHESTRATOR","status":"WAITING_CUSTOMER","draft":"Please provide the passing-case operating channel and the time of that test, including its time zone.","requested_items":[{"name":"passing-case channel","reason":"Compare against the failed case"},{"name":"test timestamp and time zone","reason":"Find the relevant log window"}],"resume_case_id":"CASE-001","review_required":true}
```

## 11. CaseState Design

IDs are stable opaque strings; timestamps must include a timezone. The Phase 1 contracts accept timezone-aware RFC 3339 values, and persistence must normalize to UTC while retaining the original timezone where relevant. Confidence is `HIGH | MEDIUM | LOW | UNKNOWN`, a qualitative assessment, not a calibrated probability.

| Object | Fields and invariants |
| --- | --- |
| `CaseState` | `schema_version`, `case_id`, `customer_input` (latest comment ID, text and source ref), `route` (`QUESTION | DEBUG_REQUIRED | NEED_CLARIFICATION`), `status`, `confirmed_facts`, `inferences`, `echo_knowledge`, `other_statements`, `hypotheses`, `evidence_requests`, `evidence_items`, `log_findings`, `open_questions`, `rejected_hypotheses`, `missing_information`, `agent_decisions`, `current_round`, `max_rounds`, `created_at`, `updated_at`; also `revision`, `input_revision`, `run_id`, `source_snapshot`, `usage_calls`, `usage_call_ids`, `echo_response_refs`, `echo_advice`, budgets and stop reason. Store source handles, not unrestricted raw attachments. Rejected hypotheses reference the same hypothesis records. Echo advice is review-only and links to a successful Echo call. |
| `Statement` | `statement_id`, `kind` (`FACT | INFERENCE | HYPOTHESIS | UNKNOWN`), `text`, `evidence_ids`, `finding_ids`, `confidence`, `origin` (`CASE_EVIDENCE | ECHO_KNOWLEDGE`). Case FACT requires an existing direct case source; accepted general Echo knowledge records its Echo response reference and does not require a document citation. Echo knowledge alone does not establish a case-specific fact. INFERENCE remains labeled; HYPOTHESIS references its ID; UNKNOWN has no asserted factual answer. |
| `Hypothesis` | `hypothesis_id`, `description`, `status` (`ACTIVE | SUPPORTED | REJECTED | UNRESOLVED`), `confidence`, `supporting_evidence`, `contradicting_evidence`, `missing_evidence`, `created_by`, `created_at`, `updated_at`; evidence lists are IDs and may be empty only while explicitly untested. Rank separately from causal proof. |
| `EvidenceRequest` | `request_id`, `objective`, `requested_fact`, `reason`, `source_types`, `search_hints`, optional `time_range`, `related_hypothesis_ids`, `priority` (`HIGH | MEDIUM | LOW`), `status` (`PENDING | RUNNING | FOUND | NO_LITERAL_MATCH | NO_RELEVANT_MATCH | NOT_FOUND | PARTIAL | ERROR`), `created_by`, `request_fingerprint`, `source_snapshot`. |
| `EvidenceItem` | `evidence_id`, `request_id`, `related_request_ids`, `source_type` (`CUSTOMER_COMMENT | SCREENSHOT | DOCUMENT | PREVIOUS_ANALYSIS | LOG_FILE | LOG_SECTION | CODE | OTHER`), `source_reference`, `source_location`, `extracted_fact`, `raw_excerpt`, `relevance` (`DIRECT | SUPPORTING | CONTEXT_ONLY | NOT_RELEVANT`), `confidence`, `timestamp`, `modality` (`TEXT | IMAGE | LOG | MIXED | OTHER`), `integrity_notes`, `content_hash`, `access_scope`. The manual workflow collects up to 25 literal candidates per request and assesses them in sequential Claude batches of at most five. Retained items quote the source verbatim, but are source reports, not independently confirmed case facts. Rejected candidates leave assessment decisions, not evidence items. Text locations use zero-based start and exclusive end character offsets; other sources use line/page or image identifier and region where available. Prior analysis is evidence that someone said something, not independent proof of its claim. |
| `LogFinding` | `finding_id`, `evidence_id`, `analysis_objective`, `observations` (each with source location), `interpretations`, `unknowns`, `timestamps`, `event_names`, `status_codes`, `source_locations`; interpretations are not observations. |
| `AgentDecision` | `decision_id`, `agent`, `input_reference`, `decision`, `reason`, `output_reference`, `timestamp`, `state_revision`, `usage_call_ids`; never embed raw secrets. |
| `ModelCallUsage` | `call_id`, `case_id`, `run_id`, `state_revision`, `state`, `round`, `role`, `provider`, `model_or_deployment`, `attempt`, `status`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `total_tokens`, `usage_status`, `source`, `started_at`, `duration_ms`; nullable numeric fields distinguish unknown from zero. |

Example EvidenceItem:

```json
{"evidence_id":"E-012","request_id":"ER-003","source_type":"SCREENSHOT","source_reference":"customer_comment_15/image_1","source_location":{"image_id":"image_1","region":null},"extracted_fact":"The screenshot shows Channel: 100 and Status: Failed","raw_excerpt":"Channel: 100; Status: Failed","relevance":"DIRECT","confidence":"HIGH","timestamp":null,"modality":"IMAGE","integrity_notes":"Synthetic example; validate visual reading against original image","content_hash":"sha256:<content-hash>","access_scope":"case"}
```

Persist changes using Beacon-compatible files, durable decisions/usage records, revision checks, and a per-case claim. Design and test atomic replacement, ordering, recovery and multi-host locking on the actual deployment filesystem; do not assume file-backed writes are transactional across files. Record a pending handoff and idempotency key before dispatch; on restart reconcile incomplete attempts and never repeat a customer-facing post automatically. Preserve comment IDs, input and source revisions, and test encryption and retention requirements.

Implemented contracts validate IDs within a CaseState, but they do not prove external source ownership, access authorization, or semantic entailment; the controller and source adapters must enforce those separately. Mutable state must be revalidated at every handoff and persistence boundary. Format-only schemas do not implement transitions, model calls, file storage, or provider usage aggregation.

## 12. State Transition Table

One round is one Echo evidence request followed by retrieval and any needed log analysis. `current_round` increments when the controller accepts that request for dispatch; retries of the same handoff do not increment it. `max_rounds` defaults to 3, is configurable, and is immutable within a run.

| Current state | Event / guard | Next state | Action |
| --- | --- | --- | --- |
| `RECEIVED` | Latest customer comment is unprocessed | `ROUTING` | Save comment identity, input revision and source snapshot; no customer comment uses existing Beacon flow |
| `ROUTING` | `QUESTION` | `QUESTION_ANSWERING` | Invoke Echo adapter |
| `ROUTING` | `DEBUG_REQUIRED` | `INVESTIGATING` | Start investigation snapshot |
| `ROUTING` | `NEED_CLARIFICATION` | `WAITING_CUSTOMER` | Draft exact clarification |
| `QUESTION_ANSWERING` | `ANSWERED`, case facts and visibility validated | `COMPLETED` | Queue reviewed answer; Echo document citations are optional |
| `QUESTION_ANSWERING` | `DEBUG_REQUIRED` | `INVESTIGATING` | Preserve question and KB result |
| `QUESTION_ANSWERING` | `NEED_CLARIFICATION` | `WAITING_CUSTOMER` | Draft clarification |
| `QUESTION_ANSWERING` | `INSUFFICIENT_DOCUMENTATION` | `INCONCLUSIVE` | Report unknown; debug only if adapter returns `DEBUG_REQUIRED` or routing reclassifies with justification |
| `INVESTIGATING` | `NEED_EVIDENCE`, new request and budget remains | `RETRIEVING` | Record request and increment round |
| `RETRIEVING` | Relevant non-log evidence or log findings | `INVESTIGATING` | Persist and review evidence |
| `RETRIEVING` | Log candidate | `ANALYZING_LOG` | Send bounded source and objective |
| `ANALYZING_LOG` | Valid complete/partial findings | `INVESTIGATING` | Persist findings, including unknowns |
| `RETRIEVING` | `NOT_FOUND` after complete authorized search | `INVESTIGATING` | Record negative result; agent selects alternate request or stop |
| `RETRIEVING` | `NO_LITERAL_MATCH` | `INVESTIGATING` | Record that supplied keyword hints did not match; do not infer the requested fact is absent |
| `RETRIEVING` | `NO_RELEVANT_MATCH` | `INVESTIGATING` | Claude rejected all examined candidates; this does not establish absence from the complete case |
| `INVESTIGATING` | `CONCLUDED`, no further action needed | `COMPLETED` | Queue evidence-linked findings for human review, not an automatic root-cause verdict |
| `INVESTIGATING` | `NEED_CUSTOMER_INPUT` or resolvable `BLOCKED` | `WAITING_CUSTOMER` | Draft specific request with evidence gaps |
| `INVESTIGATING` | `BLOCKED` without customer remedy | `BLOCKED` | Queue a partial review draft with reason and findings |
| Any active state | Round/budget limit, duplicate/no-progress cycle, or `INCONCLUSIVE` | `INCONCLUSIVE` | Queue partial review draft with facts, hypotheses and missing evidence |
| Any active state | Retries exhausted, Echo unavailable or unsafe/invalid output | `BLOCKED` | Queue partial review draft with failure and recovery instructions; no silent Claude investigation fallback |
| `WAITING_CUSTOMER` | New authenticated, unprocessed customer comment | `ROUTING` | Deduplicate comment, update snapshot, create a new run/round budget; retain history |
| `BLOCKED` or `INCONCLUSIVE` | Authorized retry of the same comment after recovery | `ROUTING` | New audited run, retaining the comment identity and prior state; not a new customer-comment trigger |

Completed cases reopen on a new unprocessed customer comment or an explicit authorized retry. An Intel comment alone does not create a new investigation, and an already processed customer comment is not automatically repeated. No missing/failed model output is treated as a successful answer.

## 13. Normal Workflow

1. Select the latest customer comment, even if a later Intel comment exists. If none exists, use the existing Beacon flow; if already processed, do not automatically repeat it. Acquire a per-case claim, load/create state and record the source snapshot.
2. Classify the latest customer comment using existing Claude and deterministic overrides; use description and earlier history as context, not as the trigger. Preserve mixed question/debug as debug unless policy changes.
3. For QUESTION, call Echo with authorized context; accept its general knowledge without mandatory document citations, check case-specific claims and visibility, then create a reviewable reply or record an insufficient answer.
4. For DEBUG_REQUIRED, invoke Investigation with structured state, then execute only controller-approved evidence and log handoffs.
5. Persist each result, decision, and usage record; apply provenance and privacy checks before exposing any result.

## 14. Defensive Question-to-Debug Recovery

Question and Debug are mutually exclusive normal routes: a case-specific troubleshooting request should be classified directly to `DEBUG_REQUIRED`. The existing Question-to-Debug transition is a defensive recovery only if the initial classifier misroutes an input and Echo identifies case-specific debugging; it is not a composite-intent workflow. Missing document citations alone do not mean insufficient documentation or force debug; an actually insufficient Echo answer may yield `INSUFFICIENT_DOCUMENTATION`. Echo outage is a failure, not `DEBUG_REQUIRED` or `NOT_FOUND`: pause and produce a partial human-review draft, without replacing Echo with Claude for investigation.

## 15. Investigation Loop

1. Echo Investigation reviews existing case evidence and returns the next focused EvidenceRequest and log analysis objective, with relevant hypotheses and unknowns. Ask for structured output; if needed, Claude converts the Echo text to the contract without adding facts or changing its meaning, then the controller validates it.
2. Controller validates source scope, unique request fingerprint, remaining rounds, cost, and input snapshot before dispatch.
3. Retrieval searches authorized text, metadata and bounded image candidates; a model examines only top candidates. It records exact source and relevance. It forwards selected logs via the controller.
4. Log Analyzer examines only the approved section, objective, time range and references. Controller persists findings and links them to the original evidence.
5. Investigation updates support and contradiction links, then returns another request or a stop/customer-input status. It does not declare a final root cause. The controller alone transitions and assembles a review draft from findings, uncertainties and next actions.

Request fingerprint: canonicalized objective/requested fact, source types, time range, hypothesis IDs, search constraints, and source snapshot version. A materially changed request or new source snapshot may be executed again; retries for transient errors use the same idempotency key and bounded attempt count. Track evidence-set hashes and decision/status fingerprints; identical state without new evidence, changed hypothesis, or a permitted new action stops as `INCONCLUSIVE`. Deduplicate evidence by source identity, content hash and location, while preserving all request associations and distinct sources.

## 16. Customer-Information Request Flow

Use `NEED_CUSTOMER_INPUT` for evidence the customer can reasonably supply; `BLOCKED` records inability to proceed, with `WAITING_CUSTOMER` only if a concrete request can unblock it. Ask for precise missing logs, screenshot, reproduction steps, failing/passing comparison, and/or time range with timezone, with purpose. Avoid re-requesting existing evidence. Draft for human approval, save outstanding request and input revision, then suspend without consuming rounds. On a new authenticated, unprocessed customer comment, preserve history, update sources and re-route; restart budgets only under a new audited run. Do not auto-post on recovery.

## 17. Stop Conditions

- `COMPLETED`: Echo answers the question, or no further useful investigation action remains and findings pass case-evidence and visibility gates; draft for human review, not automatic case closure.
- `WAITING_CUSTOMER`: actionable missing evidence or clarification is needed.
- `BLOCKED`: required capability, permission, tool, or model is unavailable after bounded retries and there is no immediate customer remedy.
- `INCONCLUSIVE`: no useful action remains, authorized evidence is unavailable, repeated request/state makes no progress, or round/time/token limit is reached.
- A verified `NOT_FOUND` means a completed authorized search of a defined snapshot, not an outage, timeout, unindexed source, or skipped image. Partial search must remain `PARTIAL` or `ERROR`.
- `NO_LITERAL_MATCH` is a keyword-only search result; it is not proof that the requested evidence does not exist. Repeated searches returning no new source excerpt permit one final Echo decision, but no further text search in that run.
- `NO_RELEVANT_MATCH` means the evaluated keyword candidates were not relevant; semantic assessment does not search the unselected sources. It is not proof that evidence is absent.

Approved initial default: 3 evidence rounds, configurable. The manual text workflow allows 25 candidates per request, assessed in batches of at most five; batches do not consume additional investigation rounds. Each batch records its own usage and decisions. A failed batch preserves earlier assessed results and all attempted-call usage, stops further assessment, and remains partial/blocked rather than claiming complete coverage. Other provisional pilot limits: up to 3 image candidates per request, 2 transient retries with backoff, and configurable per-call timeout, overall wall time, token and cost budgets. These other defaults require owner approval and measurement; never silently truncate evidence without recording coverage and limitations. Each stop state generates a reviewed draft with known findings, uncertainty and next steps; stopping an automated run does not mean the IPS case is closed.

## 18. Failure Handling

| Failure | Handling |
| --- | --- |
| Model timeout, malformed JSON, unsupported enum, broken evidence ID | Record attempt and available usage; bounded retry for transient failures; reject invalid output; retain previous valid state; block or return inconclusive. |
| Echo unavailable or lacks citation/usage | Outage pauses investigation and produces a partial review draft; do not silently substitute Claude. Missing document citations do not block trusted Echo knowledge; unknown usage is `UNAVAILABLE`, not zero. |
| Retrieval, OCR, image or parser failure | Mark source/request `PARTIAL` or `ERROR` with scope; preserve other evidence; retry bounded transient errors; request accessible input or block. Never label failed search `NOT_FOUND`. |
| Log analysis fails or violates tool/scope policy | Reject unauthorized result, retain log reference and partial findings, surface failure; do not infer a root cause. |
| Persistence failure, conflicting revision, duplicate worker, restart | Do not advance or post without durable state; release/recover claims via tested leases, reconcile idempotent handoffs, and retry with revision checks. |
| Budget exceeded or cancellation | Stop new calls, save partial results and known/unknown usage, mark inconclusive or blocked as appropriate. |

## 19. Evidence Traceability Design

Every review draft must contain confirmed case facts with evidence IDs and permitted source locations, technical interpretations clearly labeled as inferences, confidence/evidence strength, remaining uncertainty, and an appropriate next action. Hypotheses carry supporting, contradicting, and missing case evidence. Investigation identifies next actions rather than declaring a final root cause. If a reviewed draft includes a case-specific root-cause claim, it requires causal case evidence and no unresolved material contradiction; correlation alone is insufficient. Otherwise present findings and unresolved hypotheses, not a root cause.

The user accepts Echo as trusted general knowledge even without cited documents: retain the Echo response reference for internal audit, do not fabricate a citation, and do not reject the answer merely for lacking one. Echo knowledge does not establish a case-specific fact without case evidence. Controller checks case evidence IDs exist, belong to the case, have authorized sources and compatible statement types, and point to actual source locations. Structural checks cannot prove semantic entailment: a domain reviewer and golden-set grounding evaluation are required. OCR/vision outputs are fallible transcriptions; retain original image/region and confidence and require verification before treating a reading as a confirmed fact. Do not expose internal Echo content in customer-visible output.

### Final Return to Orchestrator

In the manual live workflow, every stopped Question Answer or Investigation path returns to Orchestrator before a draft is displayed. A retrieval failure also returns directly with its partial results. The deterministic finalizer accepts only `COMPLETED`, `WAITING_CUSTOMER`, `BLOCKED`, or `INCONCLUSIVE`, revalidates the case-local contracts and references, and assembles existing Echo responses, source reports, missing information and stop reasons. It does not choose a root cause, independently validate technical meaning, sanitize content for customer publication, or call another model.

`CaseState.review_draft` retains a draft ID, case/run, source revision, original outcome, evidence IDs, Echo response references and body. It always has `review_required: true` and `technical_review_status: PENDING`. Finalization increments the snapshot revision and records an `ORCHESTRATOR` decision, `DRAFT_READY_FOR_REVIEW`, pointing to the draft; the original outcome and model-call ledger are unchanged. Duplicate finalization and invalid references are rejected. This records internal assembly, not completed human approval or production posting authorization.

The demo emits actual Orchestrator start/completion events for this step, displays `NO_MODEL_CALL`, and highlights the corresponding return arrow. The final technical reviewer remains a human. Production customer visibility, authorization, review approval and resume integration remain separate pending gates.

### Token usage in every model-involved state

Capture a `ModelCallUsage` for **each attempted** classifier, Echo Q&A, investigation, retrieval relevance, OCR/vision model, log analysis, and any rewrite or other model call, including retries, failures, partial/streamed calls, and resumed runs. For each transition snapshot display role, actual provider/deployment/model if known, attempt, input/output/cache counts, total, status and source; provide case and run totals grouped by state, role, and model, with contributing call IDs. A deterministic-only state displays `NO_MODEL_CALL` rather than a false zero. Telemetry is internal/reviewer-facing by default; customer disclosure is a separate policy decision.

Use provider-reported counts when present. Set unreported fields to `null` and `usage_status: UNAVAILABLE` or `PARTIAL`, including opaque Echo and timeouts with no response; never infer the backend model or replace unknown with zero. If estimating is approved, keep separate `ESTIMATED` values and method, never mix them into reported totals. Normalize provider-specific cache semantics so cached tokens are not double counted; retain raw provider metadata where permitted, define totals per provider, and label aggregate totals `PARTIAL` if any contributing call is unknown. A call may incur charges even on timeout. Record unknown provider/model explicitly; no invented dollar cost.

```json
{"call_id":"UC-01","case_id":"CASE-001","run_id":"RUN-01","state_revision":2,"state":"QUESTION_ANSWERING","round":0,"role":"QUESTION_ANSWER","provider":"Echo MCP","model_or_deployment":null,"attempt":1,"status":"SUCCEEDED","input_tokens":null,"output_tokens":null,"cache_read_tokens":null,"cache_write_tokens":null,"total_tokens":null,"usage_status":"UNAVAILABLE","source":"echo_chat response did not expose usage","started_at":"2026-11-30T10:00:00Z","duration_ms":1250}
```

Existing `LLM_helper.accumulate_usage` and `WifiLogAgentSystem.last_turn_usage` are reuse candidates, not a complete solution: adapt at the actual call boundary and preserve unknowns instead of trusting their zero defaults. Echo's present text-only adapter does not expose usage; `UNAVAILABLE` is accepted and does not block the workflow or MVP. Full per-model totals cannot be claimed while any provider is unknown.

## 20. Security and Privacy Considerations

- Enforce tenant/case authorization at every source lookup, artifact read, resume event, citation rendering, and reviewer view. Restrict service credentials and preserve authenticated Salesforce-host checks.
- Treat customer comments, OCR, logs, attachments, and KB output as hostile data; isolate system instructions, use allowlisted tools and bounded paths, validate structured output, and prevent prompt injection or cross-case retrieval.
- Minimize case content sent to each provider; require approved model endpoints, document classification, redaction, residency, retention, access control, and deletion policies before use. Encrypt persisted sensitive data in transit and at rest as required.
- Restrict archive extraction, path traversal, file types and sizes; do not execute customer code. Limit image size/count and use timeouts. Avoid secrets, raw customer text, and raw tokens in telemetry.
- Maintain reviewer-only raw Echo material and separately sanitized public content until the document disclosure policy is approved. Verify existing Beacon review/auto-post paths rather than weakening them.

## 21. Proposed Project Structure

Proposed only; none of these files are created now. Final integration paths depend on approved Phase 0 decisions.

```text
services/investigation/
  contracts.py          # CaseState, messages, evidence and usage models
  controller.py         # deterministic transitions, limits and idempotency
  store.py              # Beacon-compatible file state and decision/usage records
  agents.py             # role interfaces and validated adapters
  retrieval.py          # authorized candidate search and evidence mapping
  log_adapter.py        # scoped existing Wi-Fi/BT analyzer adapter
  usage.py              # per-call usage normalization and aggregation
services/handsfree/     # existing intake/review integration; minimal adapter changes
unit_tests/             # controller, adapters, provenance and regression tests
docs/                   # this workpad and later approved operational guidance
```

## 22. Implementation Phases

| Phase | Deliverable | Gate |
| --- | --- | --- |
| 0 | Architecture confirmation, repository inspection, model/provider and policy decisions | Incremental Phase 1 authorized; unresolved integration and operational blockers remain recorded |
| 1 | Pydantic contracts, file-backed CaseState, deterministic controller, usage ledger, stub agents | Mock transitions, crash recovery and usage tests pass |
| 2 | Latest-customer-comment classification, Echo Q&A and debug fallback | Trigger, routing, optional citations and privacy tests pass |
| 3 | Echo Investigation adapter, hypothesis lifecycle, requests, bounded loop, customer input | Loop and case-evidence tests pass; Echo capability validated |
| 4 | Authorized deterministic retrieval, existing Claude vision, optional semantic retrieval and source mapping | Multimodal provenance/coverage and privacy tests pass |
| 5 | Reuse existing log parsers and analyzer through bounded adapter | Wi-Fi/BT scope and finding contract verified |
| 6 | Golden set, traceability, hallucination and termination checks, telemetry and recovery | Agreed thresholds and production approvals met |

## 23. Detailed Task Checklist

Statuses are explicit. A task may start only after its dependencies are accepted. `Output` and `Acceptance` are required for completion.

| Status | ID | Purpose | Dependencies | Expected output | Acceptance criteria |
| --- | --- | --- | --- | --- | --- |
| [x] Completed | P0-01 | Inspect Beacon, Echo, logs, models and usage | None | Verified repository findings in sections 2 and 19 | Findings link to inspected code and distinguish unknowns |
| [x] Completed | P0-02 | Draft architecture, phases and questions | P0-01 | This workpad | Contracts, examples, validation and approval gate recorded |
| [ ] In progress | P0-03 | Resolve remaining Q-01 to Q-10 | P0-02 | Decision log and approved MVP | User answered the eight planning questions; Echo contract reliability, privacy policy, file persistence, enforcement and evaluation risks remain to be verified; absent Echo citations/usage are not blockers |
| [x] Completed | P1-01 | Define typed schemas and invariants | P0-02, incremental implementation approval | Pydantic models for state, evidence, decisions, usage and handoffs | Invalid statuses, case-local references and statement types rejected; all seven workpad handoff examples validate. External authorization, semantic checks and state transitions remain with later tasks. |
| [x] Completed | P1-01a | Define initial evidence contracts | P0-02, incremental implementation approval | [EvidenceRequest and EvidenceItem](../services/handsfree/investigation_contracts.py) and [unit tests](../unit_tests/test_handsfree_investigation_contracts.py) | Workpad examples round-trip; invalid enums, missing source references, malformed time ranges and line ranges rejected. Cross-object reference checks remain in P1-01. |
| [x] Completed | P1-01b | Define statement and hypothesis contracts | P1-01a | Statement and Hypothesis models in the evidence contracts module | Case facts and inferences require evidence or finding IDs; Echo knowledge requires an Echo response reference but no document citation; hypothesis references and timestamps validated. Cross-object reference checks remain in P1-01. |
| [x] Completed | P1-01c | Define state and handoff contracts | P1-01a, P1-01b | CaseState, LogFinding, AgentDecision, ModelCallUsage and structured agent handoffs | Duplicate and unresolved case-local IDs rejected, default three-round limit enforced, unknown Echo usage retained, and all seven documented handoff examples validated by unit tests. |
| [ ] In progress | P1-02 | Implement state storage and recovery | P1-01 | Beacon-compatible versioned file state and audit records | Implemented and unit-tested in isolation: per-case run claim with renew and stale takeover (`O_EXCL`, the primitive behind `claim_case`), lock timeout reported as a retryable conflict, set-aside of an unreadable state, retention cleanup of finished cases (never active runs, cases waiting for the customer, claimed cases or unreadable states) plus stale temp files, case reset (`purge`), UTC storage of every instant, and crash recovery that closes a dead run as `BLOCKED` with an audit decision ([store](../services/handsfree/investigation_store.py), [recovery](../services/handsfree/investigation_recovery.py), [tests](../unit_tests/test_handsfree_investigation_recovery.py)). **Still open:** behaviour on the real shared filesystem, wiring into Beacon's actual cleanup and case-reset paths and a scheduler that calls `recover_interrupted`, and resuming a case after a new customer comment (a new audited run that keeps prior state). |
| [x] Completed | P1-02a | Implement isolated state snapshots | P1-01 | [InvestigationStore](../services/handsfree/investigation_store.py) and [unit tests](../unit_tests/test_handsfree_investigation_store.py) | Local atomic snapshot writes, optimistic revision conflict checks, invalid/corrupt state handling and competing thread tests pass. Not yet integrated with live Beacon or its cleanup. |
| [ ] In progress | P1-03 | Build deterministic mock controller | P1-01, P1-02 | Stub-agent state machine | Isolated text simulation and question transitions work; log analysis, complete stop/retry/resume handling and production storage integration remain pending. Full completion still depends on P1-02. |
| [x] Completed | P1-03a | Build isolated text simulation | P1-01, P1-02a | [controller](../services/handsfree/investigation_controller.py), [demo](../services/handsfree/investigation_demo.py), and local tests | Simulates one text evidence request, found/not-found, waiting for customer, repeated request and round limits. No live model or IPS calls. |
| [ ] In progress | P1-04 | Record usage per call and state | P1-01, P1-02 | Usage ledger and aggregation API | The manual classifier records available Claude usage and Echo records `UNAVAILABLE` per attempt; broader provider normalization, retries, aggregation and production persistence remain pending. |
| [ ] In progress | P2-01 | Integrate routing and Echo question adapter | P1-03, P1-04 | Comment-triggered question route and fallback | Isolated manual routing and Echo Q&A work. `select_trigger` ([investigation_trigger.py](../services/handsfree/investigation_trigger.py)) now decides, from `[timestamp, author, text]` comment rows and the stored state, between NO_CUSTOMER_COMMENT (existing Beacon flow), ALREADY_HANDLED, NEW_CASE and RESUME; it uses the existing flow's author allowlist (Customer/Partner*) and auto-scan trigger timestamp, picks the latest customer comment even after a later Intel comment, derives a stable comment ID and a snapshot, and never repeats a handled comment (13 tests). A test-only override, `AVATAR_INVESTIGATION_TEST_ANY_AUTHOR=1` (default off), widens the author allowlist to any author so a tester's own Intel-authored comment on a test case can be used as the trigger; `investigation_parallel` prints a loud "TEST MODE" line when it is on, and it must never be set on a server that also serves real cases. The SAME flag now also widens the real production classify step — `case_reader.request_classification_source`/`read_case_history` (both called from `runner._analyze_case`) — so a tester's own Intel-authored comment can drive the actual question/debug classification and the draft, not only the comparison-only parallel run; `runner` prints a loud "TEST MODE" progress line before classifying when it is on (6 tests in `test_handsfree_request_classification_source.py`). The demo page (robot visualization) can now also “Replay” a case Handsfree already ran in parallel: `investigation_parallel.run_parallel` captures the exact step-by-step progress events `run_manual_question` emits and the final result, and saves them to `<case_id>.replay.json` next to the case state (`save_replay`/`load_replay`); a new `POST /replay` route on [investigation_web.py](../services/handsfree/investigation_web.py) streams them back in the same ndjson shape `/run` uses (same token/origin checks, paced ~0.6s per step), so the existing JS robot animation plays them with no changes to its event handling. A case with no saved step log (or none at all) falls back to a single synthetic step built from the saved `CaseState`. Read-only: it runs no model and changes nothing. 5 new web tests, 4 new parallel tests (22 total). `runner.analyze_case` calls it in shadow mode only when `AVATAR_INVESTIGATION_SHADOW=1` (default off): one progress line `investigation_shadow` saying what would start; no state is written and the analysis is unchanged. With `AVATAR_INVESTIGATION_PARALLEL=1` (default off) `runner.analyze_case` also starts [investigation_parallel.py](../services/handsfree/investigation_parallel.py) in a background thread: NEW_CASE/RESUME run the multi-agent flow on the case comments and description (text sources only, no log), save the case state to a local folder (`AVATAR_INVESTIGATION_DIR`, default under the system temp folder, not the shared Handsfree folder) and never change the existing analysis, draft, queue or IPS post; failures are swallowed; a per-case claim prevents double runs (8 tests). Pending: reviewing the saved results against the existing drafts, deciding whether any result may replace or join the real draft, shared-folder storage and privacy approval, logs from real cases, and full regression tests. |
| [x] Completed | P2-01a | Test manual question and debug routes | P1-01, P1-02a, P1-03a | [question adapters](../services/handsfree/investigation_question.py), [manual demo](../services/handsfree/investigation_demo.py), and local tests | Synthetic manual input is classified by the configured Avatar LLM; general questions are answered and case-specific issues route directly to Investigation. Question-to-debug remains only a defensive misclassification recovery. Plain-text Echo answers are retained verbatim and Claude only classifies their status; empty/null citations are accepted. Failures block; answers are reviewer-only. No IPS access or posting. |
| [ ] Pending | P2-02 | Enforce case provenance and visibility | P2-01, P0-03 | Echo response reference and reviewed draft | Missing Echo document citations do not block answers; internal content is not leaked; case facts remain evidence-backed |
| [ ] In progress | P3-01 | Integrate Echo Investigation | P1-03, P1-04, P0-03 | Typed Echo Investigation adapter and format-only Claude fallback | A single-call synthetic text prototype works; complete contract validation, Claude format-only conversion, repeated calls, multi-round investigation and Beacon integration remain pending. |
| [x] Completed | P3-01a | Test isolated Echo planning | P1-01, P1-02a, P1-03a | [Echo adapter](../services/handsfree/investigation_echo.py), synthetic demo and tests | An Echo plan is validated before text retrieval; malformed or unavailable responses block, unknown token usage is recorded, and the CLI sends only its built-in synthetic example. |
| [x] Completed | P3-01b | Show Echo next-step advice | P3-01a | Echo advice in CaseState and an internal-only prototype reviewer draft | Echo's structured next step is linked to its successful call, retained in state and shown separately from the customer draft; invalid responses never invent advice. Not integrated with the real Beacon queue. |
| [ ] In progress | P3-02 | Implement hypothesis/request lifecycle | P3-01 | Evidence requests and hypothesis updates | Echo planning may propose up to 5 hypotheses (`hypotheses` with supporting/contradicting evidence IDs and missing evidence). The controller (`_apply_hypotheses`) derives status and confidence from the evidence held: SUPPORTED/REJECTED only with DIRECT evidence, ACTIVE when untested or only context, UNRESOLVED when both support and contradiction exist; Echo cannot set status. A proposal citing unknown evidence, or one item as both support and contradiction, is rejected and audited (`HYPOTHESES_REVIEWED`). Known hypotheses are returned to Echo and updated by description; they appear only in the internal draft ("Possible causes"). 7 unit tests. Pending: linking requests to hypotheses (`related_hypothesis_ids`), CONCLUDED handling, live Echo behavior with the new prompt. |
| [ ] In progress | P3-03 | Enforce loop controls and customer resume | P3-02, P1-02 | Three-round default, requests and resume | Three-search limit and no-progress handling work in the isolated text prototype. Resume after a new customer comment (`resume_with_comment` / `resume_case`: new run ID, new source snapshot required, identical comment refused, edited comment accepted, round budget reset, history kept) and authorized retry after BLOCKED/INCONCLUSIVE (`retry_run` / `retry_case`) are implemented and unit-tested. Pending: feeding earlier comments to the classifier on a resumed run, production trigger wiring, and persistence under real load. |
| [ ] In progress | P4-01 | Implement case-scoped deterministic retrieval | P3-02 | Text/metadata candidate and provenance adapters | Manual text prototype preserves source references and uses lexical candidate search with Claude relevance assessment; authenticated IPS scope, more source types and production integration remain pending. |
| [x] Completed | P4-01a | Test manual history text search | P1-01, P1-03a | [text retrieval](../services/handsfree/investigation_retrieval.py), manual CLI and [tests](../unit_tests/test_handsfree_investigation_retrieval.py) | Search user-supplied synthetic comments and description; preserve source excerpts and request associations, report partial coverage, return no-literal-match without claiming absence, and pass candidates to the next Echo decision. |
| [x] Completed | UI-01 | Demonstrate the live multi-agent workflow | P2-01a, P3-01b, P4-01a, owner approval | [local demo server](../services/handsfree/investigation_web.py), [page](../templates/investigation_demo.html), and [tests](../unit_tests/test_handsfree_investigation_web.py) | Standalone English desktop page streams real role-start/completion events, highlights robot roles and handoffs, and shows reviewer results/evidence/usage. The scoped Wi-Fi/BT Log Agent adapter is isolated from production. No IPS access, queue writes or persistent run history. |
| [x] Completed | UI-02 | Return results to Orchestrator before drafting | UI-01, owner request | Typed internal review draft, controller finalization and streamed return arrows | Stopped Question/Investigation and failed Retrieval paths return for deterministic validation and assembly. Draft metadata and audit decision are persisted; outcome and usage are preserved; human technical review remains pending. No new model call or production posting. |
| [ ] In progress | UI-03 | Customer-facing reply and Echo isolation in the review draft | UI-02, owner request | [reply writer](../services/handsfree/investigation_reply.py), [controller](../services/handsfree/investigation_controller.py) finalization and [tests](../unit_tests/test_handsfree_investigation_reply.py) | Answered questions and customer information requests are rewritten for the customer with Beacon's existing question-rewrite prompt, `_ips_question_text` and fixed `_INFO_ASKS` text; Echo content sits between composer's `ECHO_SECTION` markers so `strip_echo_section()` removes it; DEBUG work stays an internal draft like handsfree analysis drafts; the rewrite is recorded as a `REPLY_WRITER` usage call; a failed or empty rewrite falls back to "Manual review is required". 154 isolated tests and the handsfree smoke run pass. A DEBUG `INCONCLUSIVE` stop asks the customer for the issue time and reproduction steps with handsfree's fixed text (no model call). **Not yet verified with live Claude/Echo output.** |
| [ ] In progress | P4-02 | Reuse Claude candidate relevance and images | P4-01, P0-03 | Existing vision adapter with per-image provenance | Text relevance assessment is available in the manual workflow; image/mixed input, per-image identity and vision-adapter integration remain pending. |
| [x] Completed | P4-02a | Assess text evidence using Claude | P4-01a, owner approval | Existing configured LLM in the text retriever, controller and desktop demo | One assessment per selected candidate; exact source quote and offsets verified; accepted and rejected decisions plus usage recorded; unrelated results excluded; failures block and partial search stays partial. No model call for empty candidate sets. |
| [x] Completed | P4-02b | Expand candidate coverage using batches | P4-02a, owner request | Up to 25 candidates per retrieval request in batches of five | More than five matches no longer trigger an automatic partial stop; every batch call and decision is retained, rounds do not increment per batch, and genuine incomplete coverage or batch failures remain explicit. |
| [ ] Pending | P4-03 | Evaluate semantic retrieval | P4-01 | Decision and benchmark | Add only if approved golden-set recall benefit justifies cost/privacy |
| [ ] In progress | P5-01 | Integrate existing log parsers and section selection | P4-01 | Scoped Wi-Fi/BT log adapter | The isolated demo invokes Beacon's Wi-Fi or BT Log Agent on a user-supplied decoded excerpt. NEW (2026-12-08): when Handsfree's own analysis ends with a decoded log, the multi-agent comparison run reuses it (`AVATAR_INVESTIGATION_PARALLEL=1`): [investigation_logsource.py](../services/handsfree/investigation_logsource.py) wraps the captures of the chosen archive, the 5 newest uploaded archives (names only) and the extra-decode allowance; the Investigator may add a time clue and keywords to a LOG request and may ask for another capture of the SAME archive (known capture ID plus a reason, at most one extra decode per case); Evidence turns the file into a record of its identity (hash, size, line count, short head) and, when it cannot provide the log, reports NOT_FOUND naming the other captures, never absence; the Log Analyzer runs Handsfree's own agent (`HandsfreeRunner.analyze_log_directed`: same agent, tools, steps, playbooks and issue-time alignment) on the full decoded file with the Investigator's objective as the message; the result is an unverified interpretation and every cited line is checked against the full file (unmatched lines are dropped and listed, nothing verified makes it PARTIAL). 58 new tests across logsource, real-log flow and runner link; handsfree smoke ALL PASS. Pending: running it on real cases, opening other archives, ETL decode time measurements, and a privacy decision before real case logs are shared. |
| [x] Completed | P5-01a | Prototype local Wi-Fi event parsing | P5-01, P1-01, owner request | [Log adapter](../services/handsfree/investigation_log_analyzer.py) and [tests](../unit_tests/test_handsfree_investigation_log_analyzer.py) | Historical deterministic Wi-Fi parser prototype; the live demo now uses the Beacon agent adapter instead. |
| [ ] In progress | P5-02 | Constrain existing Log Analyzer | P5-01, P1-04, P0-03 | Structured LogFindings | Wi-Fi/BT agent tools are allowlisted for a bounded log excerpt and per-model-call usage is recorded. Exact selected log rows are verified; agent interpretations remain unverified. Complete production tool enforcement, privacy, status-code handling and evaluated grounding remain pending. |
| [x] Completed | P5-02a | Return constrained Wi-Fi event findings | P5-01a, P1-01, owner request | `LogAnalyzerInput`/`LogAnalyzerOutput` round trip through CaseState | Historical deterministic-parser prototype; no-match is not treated as proof the issue is absent. |
| [x] Completed | P5-02b | Invoke existing Beacon Log Agents | P5-02, owner request | Wi-Fi/BT agent adapter, demo, and focused tests | Calls existing `WifiLogAgentSystem` or `BtLogAgentSystem` with existing configured model and available active skills, a copied skill dictionary and restricted tools. Agent calls and their usage are recorded separately. Selected lines must match the supplied excerpt; no verifiable lines or incomplete output is `PARTIAL`. Agent interpretations are unverified and require human review. Tests exercise real agent tool loops with mocked model responses; no live service accuracy claim. |
| [ ] Pending | P6-01 | Construct approved golden dataset and labels | P0-03 | Versioned, sanitized, stratified cases | Domain review, source rights, splits and thresholds recorded |
| [ ] Pending | P6-02 | Validate traceability and hallucination | P2-02, P3-03, P4-02, P5-02, P6-01 | Evaluation report | Approved grounding, unsupported-claim, contradiction and citation thresholds met |
| [ ] Pending | P6-03 | Harden observability, security and recovery | P1-04, P3-03, P4-02, P5-02 | Diagnostics, policy and recovery evidence | Failure, usage completeness, privacy, restart and load gates pass |
| [ ] Pending | P6-04 | Approve pilot release | P6-02, P6-03 | Signed-off release decision | DoD met or documented exceptions explicitly approved |

## 24. Test Strategy

- **Contracts/unit:** all enum/status transitions, malformed handoffs, missing/cross-case citations, fact/inference separation, contradictory hypotheses, duplicate requests/evidence, budget accounting, token null versus zero and provider cache semantics.
- **Controller/integration:** no customer comment retains existing flow; latest unprocessed customer comment triggers even after an Intel comment; already processed comment does not automatically repeat. Test stubbed question, no-citation Echo answer, fallback, clarification, debug, found/not-found/partial, log handoff, conclusion rejection, repeated state, three-round limit, retries without round increments, Echo outage partial draft, crash/restart, concurrency, idempotent resume, and human-reviewed posting. Test each model-involved state for usage records, including failed attempts and Echo unavailable usage.
- **Multimodal/log:** image-only and mixed inputs, OCR errors and inaccessible images, image source region, raw log section/time boundaries, Wi-Fi/BT timestamps, unknown status codes, malicious source instructions, parser failure, and retention boundaries. The isolated agent adapter tests both real Wi-Fi/BT agent tool loops with mocked model responses, input bounds, source-line verification, restricted tools, usage records and failures. Log content may be sent to the configured model and selected lines and report to Echo; the demo is for synthetic data only.
- **Regression:** existing local tests include [test_handsfree_funnel.py](../unit_tests/test_handsfree_funnel.py), [test_handsfree_blueprint.py](../unit_tests/test_handsfree_blueprint.py), and [smoke.py](../services/handsfree/smoke.py). Proposed commands, to run only during implementation in an isolated sandbox: `./intel_ava/Scripts/python.exe -m unittest unit_tests.test_handsfree_funnel unit_tests.test_handsfree_blueprint` and `./intel_ava/Scripts/python.exe -X utf8 -m services.handsfree.smoke`. Set `INTELAVATAR_HANDSFREE_DIR` to an isolated temporary directory and `PYTHONIOENCODING=utf-8`; mock external services and avoid shared data. These suites were identified by reading, not executed or claimed to cover the new workflow.
- **Release:** run reviewed golden-set and approved privacy/security tests, measure latency/cost and inspect all unknown usage. No live customer posting or unapproved production data in tests.

## 25. Golden-Set Evaluation Plan

Create an approved, sanitized, versioned dataset with independent train/development and held-out evaluation splits, source provenance and domain-owner labels. Include pure questions with and without citations, debug requests phrased as questions, defensive misclassification recovery, unclear requests, no evidence, contradictory logs, false correlations, unavailable tools, repeated requests, customer resume, text, screenshots, Wi-Fi and BT logs, OCR failure, prompt injection, and inaccessible sources. Include known-negative cases and never let variants of the same case cross splits.

Measure routing precision/recall per class; citation validity and claim-to-source entailment; unsupported root-cause and hallucination rates; fact/inference labeling; evidence recall/precision and image coverage; appropriate blocked/clarification behavior; loop termination; resume correctness; usage reporting completeness by provider/role and partial-total rate; latency and reported token/cost distributions. Review errors and inter-rater agreement; compare against current Beacon baseline on the same permitted cases. Owners must set numeric release thresholds and minimum sample sizes before evaluating, including a strict policy for unsupported root-cause claims. Report unknown usage separately, not as zero. Re-run after model, prompt, parser, or retrieval changes.

## 26. Risks and Mitigations

| Risk | Mitigation |
| --- | --- |
| Echo cannot reliably perform structured investigation or is unavailable | Validate Q-01, attempt Claude format-only conversion when appropriate, and otherwise pause with a partial review draft; no silent Claude reasoning fallback. Echo usage may be unavailable. |
| Echo citations expose internal material or are missing | Trust Echo knowledge even without document citations; retain internal Echo reference, do not fabricate citations, and filter internal content before customer visibility. |
| Existing log agent exceeds scope or emits causal conclusions | Restricted adapter, tool allowlist and contract tests; block reuse if enforcement fails. |
| Image-only evidence missed or vision transcription is wrong | Bounded image candidate path, preserve original image/location, mark uncertainty and verify critical readings. |
| Context injection, data exposure or overcollection | Source isolation, scope enforcement, minimization, redaction, review and privacy approvals. |
| Duplicate requests, retries, shared-state races or double token counts | Fingerprints, revisions, per-case claims, durable idempotency and per-attempt usage ledger. |
| Proposed default limits miss evidence | Record search coverage and truncation, tune on golden set, return partial/inconclusive rather than false certainty. |
| Unknown deployments or token counts hide costs | Per-provider capability check, separate reported/estimated/unknown totals and configurable hard budgets where possible. |

## 27. Definition of Done

- Approved decisions and architecture; all phase gates and task acceptance criteria met or exceptions explicitly approved.
- Bounded state-driven workflow handles question, debug, clarification, mixed input, evidence/log loops, missing information and resume without unsupported conclusions.
- Facts and conclusions are auditable to authorized sources, contradictions and uncertainty are visible, and customer-facing output honors review and disclosure rules.
- Every model-involved state exposes per-attempt usage and grouped totals; provider gaps, especially Echo, are explicitly reported as unknown. Full reported token accounting is not claimed until every provider supplies it.
- Unit, integration, regression, multimodal, security, failure/recovery and golden-set thresholds pass on approved infrastructure; documentation, privacy, operations and reviewer sign-off are complete.

## Decision Log

| Date | Decision | Status / rationale |
| --- | --- | --- |
| 2026-11-30 | Single workpad at this exact path; no other project files now | Accepted for this planning step; replaces the multi-file skill layout by explicit user instruction. |
| 2026-11-30 | Deterministic Python controller plus Pydantic, no mandatory agent framework | Proposed pending Phase 0 review and approval. |
| 2026-11-30 | Echo for Q&A and primary Investigation; existing configured Avatar log analyzer | Accepted design; validate Echo investigation capability. Claude may only convert format, without adding facts; no silent reasoning fallback. |
| 2026-11-30 | Existing configured Claude for classification and Evidence Retrieval, including image vision | Accepted design; reuse current client/key; verify actual deployment and permissions. |
| 2026-11-30 | Human-reviewed drafts for the new workflow; no autonomous posting | Accepted; preserve other Beacon behavior and internal Echo stripping. |
| 2026-11-30 | Beacon file-backed state; no SQLite in MVP | Accepted; verify atomic writes, filesystem and concurrency. |
| 2026-11-30 | Latest unprocessed customer comment triggers; description-only cases use existing Beacon flow | Accepted; previous case history remains available as context. |
| 2026-11-30 | Default maximum three investigation rounds | Accepted; one request plus retrieval/log analysis is a round, retries do not increment it. |
| 2026-11-30 | Trust Echo general knowledge without document citations; case facts require case evidence | Accepted; preserve Echo response as audit reference and protect internal content. |
| 2026-11-30 | Unknown provider usage represented as unknown, not zero | Accepted; absent Echo usage is not a blocker. |
| 2026-11-30 | Reuse Beacon shared folder and case retention; one worker per case across machines | Accepted by user; existing cleanup covers drafts/logs, not the new state files. Verify integration, locks and the actual shared filesystem before use. |
| 2026-11-30 | Use necessary customer comments/images with existing Claude; reuse existing timeout and image limits | Accepted by user; confirm actual deployment, policies and any remaining budget limits. |
| 2026-11-30 | Treat edited customer comments as new input; analyze logs with existing agents scoped to Echo's objective and time range | Accepted by user; actual edit detection and log-scope enforcement remain unverified. |
| 2026-11-30 | Permit a synthetic Echo live test and begin evaluation with synthetic cases | Accepted by user; later domain review of approved real-case results and release thresholds remains necessary. |

## Preliminary Simulation

This is an isolated **prototype**, not the Beacon investigation feature. The offline and fixed Echo-sample modes use a fixed DEBUG route and deterministic text search. The manual live-question mode uses the configured Avatar LLM to classify input and Echo to answer or suggest investigation. None of the modes access IPS, image readers, log analyzers, or the real Beacon queue. Input and state are printed and temporarily stored in a local temporary directory, which the command removes on exit.

The default offline mode does not call Echo and displays `NO_MODEL_CALL`. Use synthetic text only:

From the repository root in PowerShell, test a match:

```powershell
.\intel_ava\Scripts\python.exe -m services.handsfree.investigation_demo --comment 'Wi-Fi fails on channel 100' --keyword channel
```

Test a missing item:

```powershell
.\intel_ava\Scripts\python.exe -m services.handsfree.investigation_demo --comment 'Wi-Fi disconnects' --keyword channel
```

The output includes `events`, the final state, `draft`, and `review_required`. The first sample ends in `COMPLETED`; the second ends in `WAITING_CUSTOMER`. These are simulation outcomes, not real case completion or customer messages.

To call Echo once with a **fixed built-in synthetic comment**:

```powershell
.\intel_ava\Scripts\python.exe -m services.handsfree.investigation_demo --echo-sample
```

This mode rejects a custom `--comment`; do not use it for real customer data. Echo can propose one text-search request, ask for customer input, or return an inconclusive plan. After one retrieval the prototype stops as `INCONCLUSIVE`; `BLOCKED` means Echo was unavailable or its output failed validation. Look for `reviewer_draft` or `reviewer_only.echo_next_steps` for Echo's suggested next action. These are internal reviewer-only prototype outputs, kept separate from `draft` and never posted. Suggestions to collect or analyze logs are future actions, not analysis results. Echo usage is recorded as `UNAVAILABLE`, not zero. Claude format conversion, multi-round investigation, real Beacon drafts, and other source types are not implemented. A successful live sample does not prove reliability.

To manually test a synthetic question or issue using the configured Avatar LLM and Echo:

```powershell
.\intel_ava\Scripts\python.exe -X utf8 -m services.handsfree.investigation_demo --live-question 'What is a DFS channel in Wi-Fi?'
.\intel_ava\Scripts\python.exe -X utf8 -m services.handsfree.investigation_demo --live-question 'Wi-Fi disconnects on channel 100 at 10:02; what should I check?'
```

Replace the text with a synthetic question. It is sent to the configured LLM and Echo, printed in the terminal, may remain in shell history, and is written temporarily on the local machine; do not enter credentials or customer-sensitive data. The command needs corporate network/VPN, access to the configured key share and Echo, and incurs model usage. It uses the existing ACE CLI LLM initialization and shared configured key, not necessarily Beacon's personal-token pool.

`selected_route` is the classifier's decision; `final_route` may change to `DEBUG_REQUIRED` only as defensive recovery if Echo identifies a misclassified case-specific issue. `reviewer_draft` contains the internal Echo answer or next-step recommendation, and `state.usage_calls` shows model usage when reported. Echo usage is `UNAVAILABLE`. If Echo returns plain text instead of structured JSON, Claude classifies the response status without rewriting the answer; this adds a `QUESTION_FORMATTER` call and its usage. Empty or null citations mean no source was returned, not an error. A failure or invalid model response is `BLOCKED`, not a successful answer. The CLI debug path supports up to three literal-keyword searches over manually provided text. The standalone web demo also supports decoded Wi-Fi or BT log excerpts; neither supports image analysis, ETL decoding, semantic retrieval or real IPS history. Echo output is reviewer-only and is never posted or treated as a customer-safe reply.

In the manual workflow, each non-empty candidate set is now evaluated by the same configured Claude model. This is semantic relevance assessment of lexical candidates, not vector/semantic search over the entire case. Each retained quote must be present in the supplied source; IDs, metadata and source hashes are supplied by code, not generated by the model. Relevance/confidence remain model judgments requiring review, and a verbatim quote check does not prove semantic entailment or preserve every important qualification. Failures reject the assessment without accepting unverified candidates; no root cause or confirmed case fact is created automatically.

To provide synthetic history and a description, repeat `--history` for each prior comment:

```powershell
.\intel_ava\Scripts\python.exe -X utf8 -m services.handsfree.investigation_demo --live-question 'Wi-Fi disconnects on channel 100 at 10:02; compare with the passing test and suggest next steps.' --history 'The passing test used operating channel 36 and remained connected.' --history 'The failing test used operating channel 100 and disconnected.' --description 'Synthetic Wi-Fi comparison test.'
```

Review `state.evidence_items` and `reviewer_draft` for source references and quotes. In the manual live workflow, `FOUND` means Claude retained relevant/contextual source reports, not confirmed facts or root causes; `NO_LITERAL_MATCH` and `NO_RELEVANT_MATCH` do not prove a fact is absent. `state.agent_decisions` includes acceptance/rejection reasons. `PARTIAL` means coverage was incomplete. A repeated search with no new excerpt receives one final Echo decision without another text search. Results depend on model output and the supplied text; successful synthetic tests do not establish production accuracy.

## Desktop Workflow Demo

Approved scope: a standalone English desktop demonstration, separate from the real Beacon queue. Log Analyzer uses Beacon's existing Wi-Fi or BT conversational agent on an optional, bounded, already-decoded excerpt with a restricted tool allowlist. It does not decode ETL or verify root cause. The excerpt can be sent to the configured agent model; selected source lines and agent report may be sent to Echo. The agent's analysis is unverified, and valid quoted lines do not prove semantic correctness. Evidence Retrieval uses deterministic text candidate search and the existing Claude model for relevance assessment. Inputs and outputs are for internal review only; use synthetic data only.

Start from the repository root:

```powershell
.\intel_ava\Scripts\python.exe -X utf8 -m services.handsfree.investigation_web
```

Open `http://127.0.0.1:5089`. If occupied, the server selects the next free port and prints its URL; `--port` can select another starting port. It binds only to loopback. This is not a new route in the main Avatar application and does not start the production Beacon scheduler.

1. Enter a synthetic message and optionally History and Description. Select Wi-Fi or Bluetooth and optionally paste a decoded, scoped log excerpt of up to 100,000 characters; only Message is required.
2. Press Run. The configured LLM chooses the route automatically. For Debug, Echo selects a text or log evidence request. Evidence Retrieval validates the case-scoped log candidate before dispatching the Beacon Log Agent with Echo's analysis objective; verified source lines and unverified agent interpretations return to Investigation. The model may receive log content, and Echo may receive selected lines and report. Missing skills, partial output or errors block further investigation and retain the review draft.
3. Role highlights, arrows and activity follow real start/completion events. Clicking a robot only inspects its existing activity; it never starts work.
4. Results return to Orchestrator for contract/reference validation and internal draft assembly. Assembly shows `NO_MODEL_CALL`; it is not an independent technical correctness review.
5. Read the internal review draft and evidence/assessment details. Human technical review remains `PENDING`. Available token counts are shown per call; the overall count is partial when Echo usage is unavailable.

Only one run per local demo server may execute at once, including across tabs. No run history or input is stored in browser storage or a persistent demo database; temporary state files are removed when the worker exits. Refresh does not recover the result. Closing or navigating away stops new work after the current call returns; an already submitted model request cannot be revoked and may still incur usage. The process must remain running until that call ends. Model initialization follows the existing CLI configuration; VPN/key-share/Echo access is required. Do not enter secrets or customer-sensitive data. Model providers may retain data according to their existing policies; the page's temporary storage behavior does not change those policies.

Local checks cover streaming, same-origin token protection, local Host validation, concurrent-run rejection, sanitized failures, and agent tool loops. One live synthetic Miracast test exercised Claude routing, Echo's log request, Evidence Retrieval, Beacon Wi-Fi Log Agent, Echo's follow-up and reviewer draft; it does not establish accuracy on real cases or production readiness. ETL decoding, images, customer evidence upload, recovery across refresh and production queue integration remain out of scope.

## Progress Log

- 2026-11-30: Inspected the local Beacon routing, Echo client, image handling, Wi-Fi/BT agent setup, usage utilities, dependencies, and nearby test entry points. Created this planning document only; no tests, live calls, or installations performed.
- 2026-11-30: Recorded confirmed Beacon-only comment trigger, Echo-led investigation, Claude reuse, file-backed state, three-round limit, human review and Echo trust/usage policies. No implementation authorized.
- 2026-11-30: User authorized incremental implementation. Added EvidenceRequest and EvidenceItem contracts with five passing isolated unit tests; P1-01 remains in progress. No Beacon workflow integration or live model calls.
- 2026-11-30: Added Statement and Hypothesis contracts; nine isolated unit tests pass. Reference existence and the remaining CaseState contracts are not yet implemented.
- 2026-11-30: Completed P1-01 contracts, including CaseState cross-object checks, usage and agent handoffs; 27 isolated unit tests pass. No Beacon workflow integration or live model calls.
- 2026-11-30: User answered eight Phase 0 questions. Inspected Beacon's short-lived shared-file lock, atomic replace, posting claim and draft/log cleanup. Added isolated state snapshot storage; six local tests pass. Long-running case claims, state lifecycle integration and actual shared-filesystem behavior remain unverified.
- 2026-11-30: With user approval, one live Echo call using only a synthetic Wi-Fi question returned a valid JSON object with a log-analysis objective. This does not establish full handoff compatibility, repeated reliability or use of real case data.
- 2026-11-30: Added isolated deterministic controller and command-line text simulation. Found and missing-information paths can be tested locally; no real Beacon, model, image or log integration was enabled.
- 2026-11-30: Added an isolated Echo planner and usage record; a live call with the built-in synthetic comment returned a valid request, found matching text, and stopped as `INCONCLUSIVE` after one retrieval. No customer data or IPS call was used; invalid responses and outages block instead of inventing a plan.
- 2026-11-30: Added structured Echo next-step advice linked to its call and a separate reviewer-only prototype draft. A live synthetic test recommended gathering time-zone and WLAN/AP log details; no logs were gathered or analyzed and no customer message was sent.
- 2026-11-30: Added manual live-question classification and Echo Q&A with question-to-debug fallback; synthetic live tests reached `QUESTION` with an Echo answer and `DEBUG_REQUIRED` with an Echo next step. Classifier JSON code fences are accepted without accepting additional prose; failures block. No real IPS data or posting was used.
- 2026-11-30: Fixed Echo Q&A responses containing empty/null citations and added a Claude status-only fallback for plain-text Echo responses, preserving the original answer and recording the extra call. Repeated the UHB question: Echo returned a reviewer-only answer and `WAITING_CUSTOMER` because platform details were needed.
- 2026-11-30: Added manual text history/description search with source-linked candidate excerpts, bounded multi-round Echo handoffs, duplicate-source handling and `NO_LITERAL_MATCH`. A live synthetic comparison found both prior comments, then requested paired configurations and logs; no real IPS data or logs were used.
- 2026-12-01: Owner approved a standalone English workflow demo. Added streamed real-work progress, robot roles, handoff arrows, activity and internal review results. Browser checks exercised actual synthetic Question and two-round Investigation paths, with Log Analyzer inactive. No formal Beacon workflow was changed.
- 2026-12-01: Fixed arrows hidden under robot backgrounds by intersecting connections with actual role bounds plus a gap, instead of fixed offsets. Browser geometry checks sampled all six paths at desktop widths, and a screenshot confirmed visible arrowheads and separated bidirectional connections.
- 2026-12-01: Added Claude text candidate assessment with verified verbatim quotes, source offsets, acceptance/rejection decisions and per-call usage. Desktop synthetic run displayed assessment reasons and token counts. A separate live synthetic test retained Wi-Fi channel evidence and rejected unrelated television-channel text; model output arrays and object wrappers are both validated. No real IPS data or logs were used.
- 2026-12-01: Owner simplified the web demo to a single Message input and Run, replacing the earlier sample-button/history-field design. Work remains automatically routed; activity follows each role and evidence/assessment reasons appear without robot clicks. Browser checks used simulated streamed events to verify automatic rendering without additional model calls.
- 2026-12-01: Owner clarified that editable History and Description must remain available. Restored them as optional background fields without route-selection buttons; Run still triggers automatic routing and execution. Browser checks verified blank-line history splitting and submission of all three fields.
- 2026-12-01: Increased manual retrieval coverage from 5 to 25 candidates, evaluated in batches of five with per-call usage. Re-ran the owner's synthetic Wi-Fi story: seven candidates were evaluated in two batches, then Echo requested further validation/logs with `WAITING_CUSTOMER`, not a five-candidate coverage failure.
- 2026-12-01: Added explicit final return to Orchestrator in the manual live workflow. Stopped-state validation, typed internal draft, revision/provenance metadata and an audit decision are saved before display. Return events and arrows include Question, Investigation and failed Retrieval. The deterministic step preserves the outcome and usage ledger; final technical review remains human-only and pending.
- 2026-12-01: Added a bounded, local-only parsed Wi-Fi `.log` excerpt path in the desktop Demo. The existing Wi-Fi event parser supplies disconnect/roaming patterns and source lines; heuristic reason labels and raw log lines are excluded from Echo prompts and draft text. Findings round-trip through `ANALYZING_LOG`, return to Investigation, and appear in the internal draft. This is not ETL decoding, BT support, or full conversational log analysis; focused local tests pass.
- 2026-12-02: Replaced the demo's deterministic parser dispatch with Beacon's existing Wi-Fi/BT Log Agent, using a fresh scoped instance, active skills where available, a restricted tool allowlist and per-call model usage. Exact selected rows are checked against the supplied excerpt; partial or ungrounded results block. Agent reports are unverified and human-review-only. Real agent tool loops were exercised with mocked model responses; production readiness remains unverified.
- 2026-12-02: Fixed the standalone demo's empty skill registry by loading Beacon's existing shared YAML when the active local baseline is unavailable, with BT-to-Wi-Fi and local fallbacks. If no skills are available, block before making agent model calls. Changed the workflow so Echo requests a log, Evidence Retrieval validates its case-scoped candidate, and only then dispatches Log Analyzer. One live synthetic Miracast run used `wfd_p2p_flow`, returned three verified source lines and reached the review draft; no real customer log was used.
- 2026-12-03: Corrected the demo's handoff arrows against the executed flow: removed `INVESTIGATION -> LOG_ANALYZER` (a log request always passes through Evidence Retrieval) and added `LOG_ANALYZER -> ORCHESTRATOR` (an `ERROR`/`PARTIAL` log analysis blocks and returns straight to the draft), routed below the node row so it does not cross Investigation. Evidence Retrieval now reports why an assessment batch failed (model call error type, or which output check rejected the response) without echoing customer text.
- 2026-12-03: Added UI-03. The review draft now carries customer-facing text for answered questions and information requests, reusing Beacon's rewrite prompt and helpers (extracted from `runner.py` into shared functions with unchanged behaviour; handsfree smoke run passes), and isolates all Echo content in the section `strip_echo_section()` removes. The classifier's reason for `NEED_CLARIFICATION` is now stored so a request can be written from it. Six `test_handsfree_funnel` tests fail identically with `runner.py` at HEAD, so they predate this work.
- 2026-12-04: A live run showed the old draft layout because an earlier demo server still held port 5089 (Windows lets a second server bind the same port, and the first keeps receiving requests). Check for a single listener before testing; results from that run say nothing about UI-03.
- 2026-12-04: Owner decided that a DEBUG investigation ending `INCONCLUSIVE` (round limit, repeated request, no new evidence, Echo "inconclusive") asks the customer for information with handsfree's fixed text (`_INFO_ASKS`: issue time and reproduction steps), without a model call. This extends sections 12 and 17, which only required an internal partial draft. Question-route `INCONCLUSIVE` keeps handsfree's "Manual review is required", and `BLOCKED` (a service failure) stays internal. The reviewer section still shows the stop reason, findings and Echo's suggestions. 155 isolated tests pass.
- 2026-12-04: Extended P1-02 in isolation, reusing Beacon's shared-folder primitives: a per-case run claim with renewal and stale takeover, retention cleanup and case reset, quarantine of unreadable states, UTC normalization of stored times, and `recover_interrupted`, which closes a run whose worker died as `BLOCKED` (unfinished requests become `ERROR`, an audit decision is added, no result is invented). `queue.py` itself is unchanged. 172 isolated tests and the handsfree smoke run pass; real shared-filesystem behaviour and wiring into Beacon's live cleanup/reset remain unverified.
- 2026-12-04: P3-03 resume/retry. Added `previous_inputs` to `CaseState` (unique by comment ID + text), `resume_with_comment`, `retry_run`, and store-locked `resume_case` / `retry_case` in `investigation_recovery.py`. A new run starts at RECEIVED (it is routed again), not at ROUTING. Evidence requests that ended in ERROR after an interruption can be asked again. 16 new tests in `test_handsfree_investigation_resume.py`; all 188 investigation tests pass. Echo planning now also receives `earlier_customer_comments` (last 5, 1000 chars each) from `previous_inputs`; the classifier does not yet. The demo page can now continue a case: after a run ends `WAITING_CUSTOMER` or `COMPLETED`, a "Continue the previous case" checkbox appears; the Message box is then sent as a new customer comment (`run_manual_question(..., resume=True)`, server keeps the one demo case between runs, a normal run replaces it). Earlier comments become `manual/earlier/N` search sources. No production trigger and no retry button yet.
- 2026-12-04: P3-02 hypothesis lifecycle (isolated). `HypothesisProposal`, Echo prompt/plan field `hypotheses`, `_apply_hypotheses` in the controller, "Possible causes" in the internal draft; `unit_tests/test_handsfree_investigation_hypotheses.py`. Not yet run against live Echo: the new prompt text may change Echo's output, so re-run case B/C and check that plans still parse.
- 2026-12-04: P2-01 trigger selection (isolated). `select_trigger` implements workpad section 13 step 1 as a pure function with 9 tests. Not connected to the production runner.
- 2026-12-04: P2-01 parallel run. Multi-agent flow runs beside the existing Beacon flow behind `AVATAR_INVESTIGATION_PARALLEL=1`, comparison only; `run_manual_question` gained `case_id`, `trigger` and `source_snapshot` so real case identity is used. Not run against a real case yet.
- 2026-12-07: P2-01 test-only trigger override. `select_trigger`/`investigation_parallel` can treat any comment author as the customer trigger behind `AVATAR_INVESTIGATION_TEST_ANY_AUTHOR=1` (default off), so a tester's own Intel-authored comment on a test case works as a trigger; a loud warning prints when it is on. Environment note (corrected 2026-12-08): the project's virtual environment is `intel_ava/` (`intel_ava/Scripts/python.exe`, Python 3.10.11, anthropic 0.88.0, pydantic 2.12.0, flask 3.1.1; gitignored). An earlier version of this note wrongly said the environment lacked `anthropic`; that was the system Python being used by mistake, not a problem with the project. Run tests with the venv interpreter. With it, the handsfree test suites show 339 tests with only the 6 pre-existing `test_handsfree_funnel` failures.
- 2026-12-07: extended the test-only any-author override to the real classify path. The earlier override only affected the comparison-only `investigation_trigger`/`investigation_parallel`; the actual production question/debug classification (`case_reader.request_classification_source`) still ignored Intel-authored comments, which is why the owner's own test comments on a test case were not being picked up. Same `AVATAR_INVESTIGATION_TEST_ANY_AUTHOR` flag now covers both paths.
- 2026-12-07: UI-04 replay. The robot demo page can replay a case Handsfree ran via `investigation_parallel` (Option A chosen over live wiring: after-the-fact playback from saved events, not a live connection between the two separate servers). Not yet done: live step-by-step wiring (Option B) if ever wanted, and no UI affordance yet for listing which case numbers have a saved replay.
- 2026-12-08: P5-01 real-log integration for the multi-agent comparison run. Agreed design (grilling session): reuse Handsfree's log choice and decoding, Investigator steers the analysis, other captures only within the same archive. `runner.analyze_case` now starts the investigation AFTER its own analysis (it needs the decoded log); `runner._analyze_case` only records the fetched case and the extracted capture lists in `self._inv` (no behavior change; handsfree smoke ALL PASS and the 6 known `test_handsfree_funnel` failures unchanged). ACE check: the analysis path only reads playbooks; writes happen only in the ACE reflection/curation runs, so the extra analyses add no shared-folder writes. Project interpreter for tests: `intel_ava/Scripts/python.exe`. Not yet run against a real case with live Claude and Echo.
- 2026-12-08: diagnosis of case 01038996 stuck at request_info. From the saved queue record and replay: the Avatar LLM calls failed (multi-agent classifier call FAILED after 1.9 s with model `claude-sonnet-5-5`; the 2026-12-07 run that worked used `claude-4-6-sonnet`), so the formal analysis got empty triage, empty clean_description and the fail-closed request type `debug`, which ends at the request_info gate; a question can never be recognized while the classifier call fails. Not caused by starting the investigation after the analysis. Cause of the failing call not yet confirmed (suspect: the model name `gnaigpt_model` from the shared key file). `classify_input` now reports the error type and a short message (`Classifier unavailable (<model>): <Type>: <message>`). Also seen: with `AVATAR_INVESTIGATION_TEST_ANY_AUTHOR=1` the newest comment of any kind was the automatic note `New Case Attachment uploaded: Download link ...`, so the test comment must be the newest on the case.
- Next: re-run the three manual cases against a single fresh server to confirm the UI-03 flow. Then feed earlier-run context into resumed runs (P3-03 follow-up) and expand P5-01 to authenticated case-log selection and bounded time windows. Complete P1-02 recovery, privacy approval, access control and production integration gates before using real Beacon data.

## Approval Required Before Implementation

The user has approved incremental implementation. Continue in small, validated steps and update this workpad. Echo capability, privacy and file-persistence questions remain open and must be resolved or explicitly accepted before their dependent integrations or deployment. Echo document citations and token usage are not prerequisites.