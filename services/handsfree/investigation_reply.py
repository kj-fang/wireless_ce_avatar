"""Customer-facing reply for the investigation prototype.

Mirrors how Beacon (handsfree) already writes customer text, and reuses its pieces instead of
copying them:

* QUESTION answered by Echo  -> Claude rewrites the raw Echo answer with the SAME prompt and system
  message as runner._answer_customer_question, then composer._ips_question_text() strips Markdown.
* Customer must supply more information -> Claude rewrites the internal "missing information" notes
  (rules modelled on the question rewrite). With nothing to rewrite, composer._INFO_ASKS' fixed text
  is used and no model is called.
* A DEBUG investigation that ends INCONCLUSIVE with log observations -> Claude explains to the customer
  what the log showed (only what the verified lines say, no root cause) and asks for nothing the customer
  already gave. One model call, written from the verified observations.
* A DEBUG investigation that ends INCONCLUSIVE without any log observation (round limit, repeated
  request, no new evidence) -> composer._INFO_ASKS fixed text asking for the issue time and
  reproduction steps; no model call.
* DEBUG that is BLOCKED / everything else -> no customer text. Handsfree analysis drafts stay
  Private-to-Intel.

Everything Echo said stays in the isolated section between composer.ECHO_SECTION_START / _END so
composer.strip_echo_section() removes it before anything could be shown to a customer.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .investigation_contracts import CaseState, ModelCallUsage
from .investigation_question import _classification_usage


REPLY_ROLE = "REPLY_WRITER"
MANUAL_ANSWER = ("Beacon could not prepare a customer-facing answer to this question. "
                 "Manual review is required.")
MANUAL_REQUEST = ("Beacon could not prepare a customer-facing request for information. "
                  "Manual review is required.")
MANUAL_CONCLUSION = ("Beacon could not prepare a customer-facing summary of the findings. "
                     "Manual review is required.")

REQUEST_REWRITE_RULES = (
    "Rewrite the internal notes below into a short, polite list of the information we still need "
    "from the customer.\n"
    "Rules:\n"
    "- Ask only for what the internal notes list; do not add new requests, steps, guarantees, or "
    "conclusions.\n"
    "- Do not diagnose the problem or state a root cause.\n"
    "- Remove internal case numbers, references to other customers, private investigation notes, "
    "tool or agent names, and reviewer-only wording.\n"
    "- IPS does not support Markdown. Return plain text only: no Markdown bold, headings, bullets, "
    "code fences, links, or tables.\n"
    "- Put each requested item on its own numbered line such as '1. ...', '2. ...'. Keep it compact. "
    "Do not add a greeting or a closing line.\n\n"
)


FINDINGS_SYSTEM = ("You are an Intel Wireless support engineer. Write a factual, customer-safe reply that "
                   "summarizes the verified log lines and evidence-backed findings. Qualify likely explanations "
                   "and do not present unproven causes as facts, "
                   "and do not tell the customer that the cause is unknown or could not be determined.")
MAX_FINDING_LINES = 40
MAX_FINDING_CHARS = 220
_SIGNIFICANT = ("[error]", "fatal", "assert", "sw_error", "disconnect", "failure", "failed", "pldr",
                "timeout", "different than")


@dataclass(frozen=True)
class ReplyResult:
    text: str
    usage: ModelCallUsage | None = None
    error: str = ""
    kind: str = ""          # "FINDINGS" when the text explains what the log showed


def _composer():
    # Lazy: composer pulls in the whole runner module, which the pure state logic does not need.
    from . import composer
    return composer


def reply_kind(state: CaseState) -> str | None:
    """Choose a customer reply only when the stopped state has a supported answer or actionable request."""
    if state.status == "WAITING_CUSTOMER":
        return "REQUEST"
    if state.history_answer is not None and state.status == "COMPLETED":
        return "HISTORY_ANSWER"
    if state.route == "QUESTION" and state.status in {"COMPLETED", "INCONCLUSIVE", "BLOCKED"}:
        return "ANSWER"
    if state.route == "DEBUG_REQUIRED" and state.status == "COMPLETED":
        current = state.this_run()
        if current.log_findings or current.confirmed_facts or current.inferences:
            return "CONCLUSION"
    # Round limit, repeated request, no new evidence or an Echo "inconclusive": like handsfree when it
    # cannot analyse, ask the customer for the standard information. BLOCKED (a service failure) is not
    # the customer's doing, so it stays internal.
    if state.route == "DEBUG_REQUIRED" and state.status == "INCONCLUSIVE":
        return "FOLLOW_UP"
    return None


HISTORY_SYSTEM = ("You are an Intel Wireless support engineer writing in an IPS case. Write a short, factual, "
                  "customer-safe reply in plain text.")


def build_history_prompt(state: CaseState) -> str:
    """The customer's request and the earlier support replies it is answered by: nothing else may be used."""
    answer = state.history_answer
    basis = "\n\n".join(f"Reply of {item.date or 'an earlier date'} (by {item.author or 'support'}):\n{item.quote}"
                         for item in answer.basis)
    return (
        "Write a reply to the customer's request using ONLY the earlier support replies below, which already "
        "answer it.\n"
        "Rules:\n"
        "- Say which earlier reply the answer comes from, by its date (for example \"As mentioned in our reply "
        "of 2026-12-08, ...\").\n"
        "- Keep only what those replies say. Do not add steps, causes, versions, guarantees or conclusions that "
        "are not in them, and do not describe any log analysis as done.\n"
        "- Remove internal case numbers, other customers and reviewer-only wording.\n"
        "- IPS does not support Markdown: plain text only, short paragraphs, no bullets or code fences.\n\n"
        f"Customer request:\n{state.customer_input.text[:4000]}\n\n"
        f"Why these replies answer it (internal note):\n{answer.explanation}\n\n"
        f"Earlier support replies:\n{basis}"
    )


def findings_lines(state: CaseState) -> list[str]:
    """The log lines the analysis cited and the program verified against the log, de-duplicated, in log order,
    at most MAX_FINDING_LINES of them: the lines that look like a failure first, then the earliest others."""
    current = state.this_run()
    cited_findings = {finding_id for statement in [*current.confirmed_facts, *current.inferences]
                      for finding_id in statement.finding_ids}
    cited_evidence = {evidence_id for statement in [*current.confirmed_facts, *current.inferences]
                      for evidence_id in statement.evidence_ids}
    relevant_findings = [finding for finding in current.log_findings
                         if finding.finding_id in cited_findings or finding.evidence_id in cited_evidence]
    seen: dict[str, int] = {}
    for finding in relevant_findings or current.log_findings:
        for observation in finding.observations:
            text = " ".join(observation.text.split())[:MAX_FINDING_CHARS]
            line = observation.source_location.line_start or 0
            if text and text not in seen:
                seen[text] = line
    ordered = sorted(seen.items(), key=lambda item: item[1])
    chosen = [item for item in ordered if any(mark in item[0].lower() for mark in _SIGNIFICANT)]
    chosen = chosen[:MAX_FINDING_LINES]
    if len(chosen) < MAX_FINDING_LINES:
        rest = [item for item in ordered if item not in chosen]
        chosen = chosen + rest[:MAX_FINDING_LINES - len(chosen)]
    return [text for text, _ in sorted(chosen, key=lambda item: item[1])]


FINDINGS_RULES = (
    "Write the reply to the customer's IPS comment from the verified log lines below.\n"
    "Rules:\n"
    "- Summarize the key failure and its impact in one short, clear paragraph, not a chronological log or "
    "a list of timestamps. Include a time or error code only when essential to explain the issue. "
    "Use the verified lines and, when provided, the investigation's evidence-backed conclusions.\n"
    "- Explain a likely cause only when supported by the supplied findings, and qualify it as a likely "
    "explanation when causality is not proven. Do not invent a hardware fault, defect, or responsibility.\n"
    "- Do not say that the cause is unknown, unclear, unconfirmed, undetermined, or could not be determined. "
    "Do not mention investigation status, round limits, search failures, or internal stop reasons. If the lines "
    "do not establish a cause, omit the cause entirely and report the observations only.\n"
    "- Do not ask the customer for the date, time or reproduction steps they already gave. Ask for nothing "
    "unless it is something only the customer can supply and the notes below say it is needed.\n"
    "- Do not promise a fix or a date. Do not add a statement that the findings will be passed on for "
    "further engineering review.\n"
    "- Remove internal case numbers, evidence ids, line numbers, tool or agent names (Echo, Beacon, "
    "Investigator, Log Analyzer) and reviewer-only wording.\n"
    "- IPS does not support Markdown. Return plain text only: short paragraphs, no bold, headings, bullets, "
    "code fences, links or tables. Do not add a greeting or a closing line.\n\n"
)


_NO_ASK_RULE = ("- Do not ask the customer for the date, time or reproduction steps they already gave. Ask for nothing "
                "unless it is something only the customer can supply and the notes below say it is needed.\n")
_ASK_RULE = ("- After the explanation, ask the customer for the items listed under \"Items to ask for\", each on its "
             "own numbered line ('1. ...') in the customer's terms. Ask for nothing else, and never for the date, "
             "time or reproduction steps they already gave.\n")


def build_findings_prompt(state: CaseState, lines: list[str], ask: list[str] | None = None) -> str:
    rules = FINDINGS_RULES.replace(_NO_ASK_RULE, _ASK_RULE) if ask else FINDINGS_RULES
    current = state.this_run()
    conclusions = [f"{item.kind}: {item.text}" for item in [*current.confirmed_facts, *current.inferences]]
    conclusion_block = ("\n\nEvidence-backed investigation conclusions (inferences are not proven causes):\n"
                        + "\n".join(conclusions)) if conclusions else ""
    wanted = ("\n\nItems to ask for (internal wording):\n" + "\n".join(f"{n}. {item}" for n, item in enumerate(ask, 1))
              if ask else "")
    return (rules + f"Customer comment:\n{state.customer_input.text[:4000]}\n\n"
            "Verified log lines (the customer's own log, in order):\n" + "\n".join(lines) + conclusion_block + "\n\n"
            + wanted)


CONCLUSION_SYSTEM = ("You are an Intel Wireless support engineer. Write a factual, customer-safe reply from the "
                     "validated case findings and their source excerpts. Do not invent details or speculate about "
                     "a root cause.")


def _remove_review_handoff(text: str) -> str:
    return re.sub(
        r"\bWe(?:\s+will|'ll)\s+pass\s+(?:these|the)\s+findings\s+(?:on\s+)?for\s+further\s+engineering\s+review"
        r"(?:,[^\n]*?)?\.(?=\s|$)\s*",
        "", text, flags=re.IGNORECASE,
    ).strip()


def build_conclusion_prompt(state: CaseState) -> str:
    """Give the reply writer only validated conclusions and the source excerpts they reference."""
    current = state.this_run()
    evidence = {item.evidence_id: item for item in current.evidence_items}
    findings = {item.finding_id: item for item in current.log_findings}
    blocks = []
    for statement in [*current.confirmed_facts, *current.inferences]:
        blocks.append(f"{statement.kind} (confidence {statement.confidence}): {statement.text}")
        for evidence_id in statement.evidence_ids:
            item = evidence.get(evidence_id)
            if item is not None:
                blocks.append(f"Source excerpt ({item.source_reference}): {item.raw_excerpt[:1200]}")
        for finding_id in statement.finding_ids:
            finding = findings.get(finding_id)
            if finding is not None:
                source = evidence.get(finding.evidence_id)
                reference = source.source_reference if source is not None else finding.evidence_id
                blocks.append(f"Log observations ({reference}):")
                blocks.extend("- " + " ".join(observation.text.split())[:500]
                              for observation in finding.observations[:20])
    return (
        "Write a concise reply to the customer's request using only the validated conclusions and source excerpts "
        "below. Describe what the evidence records in concrete terms. If a conclusion is an inference, phrase it "
        "as a qualified explanation, not a proven root cause. Do not say that the cause is unknown, unclear, "
        "unconfirmed, or could not be determined; omit that meta-comment and show the observations instead. "
        "Do not add a statement that the findings will be passed on for further engineering review. "
        "Do not include internal status, stop reasons, evidence IDs, reviewer notes, or agent names. Plain text only.\n\n"
        f"Customer request:\n{current.customer_input.text[:4000]}\n\n"
        "Validated conclusions and cited source excerpts:\n" + "\n".join(blocks)
    )


def request_items(state: CaseState) -> list[str]:
    """Internal wording of what is missing: Echo's list, else the single stored reason."""
    if state.missing_information:
        return list(state.missing_information)
    return [state.stop_reason] if state.stop_reason else []


def _fixed_request_text(*keys: str) -> str:
    # Fixed wording taken from handsfree's _INFO_ASKS; no model call and no new customer text.
    asks = _composer()._INFO_ASKS
    return "To continue, please provide:\n" + "\n".join(f"  - {asks[key]}" for key in (keys or ("issue_description",)))


REPLY_MAX_TOKENS = 4000      # 2000 cut a findings reply off mid-list on case 01038996 (2026-12-17)


def _call(state: CaseState, llm, prompt: str, system: str) -> tuple[str, ModelCallUsage]:
    model = str(getattr(llm, "model", "") or "")
    started_at = datetime.now(timezone.utc)
    start = time.monotonic()
    response = None
    status = "SUCCEEDED"
    try:
        response = llm.client.chat.completions.create(
            model=model, temperature=0.1, max_tokens=REPLY_MAX_TOKENS,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        )
    except Exception as error:
        status = "FAILED"
        failure = f"{type(error).__name__}: {' '.join(str(error).split())[:200]}"
    usage = _classification_usage(state, model, started_at, max(0, int((time.monotonic() - start) * 1000)),
                                  status, getattr(response, "usage", None), role=REPLY_ROLE)
    usage = usage.model_copy(update={"call_id": f"reply-{uuid.uuid4().hex}"})
    if response is None:
        raise ReplyCallFailed(failure, usage)
    try:
        choice = response.choices[0]
        content = choice.message.content
    except (AttributeError, IndexError, TypeError) as error:
        raise ReplyCallFailed(f"{type(error).__name__}: unexpected model response", usage) from error
    if getattr(choice, "finish_reason", None) == "length":
        # A reply cut off mid-sentence must never reach the customer; the draft falls back and says why.
        raise ReplyCallFailed(f"the reply was cut off at the {REPLY_MAX_TOKENS}-token output limit", usage)
    return content, usage


class ReplyCallFailed(Exception):
    def __init__(self, message: str, usage: ModelCallUsage):
        super().__init__(message)
        self.usage = usage


def write_customer_reply(state: CaseState, llm) -> ReplyResult:
    """Never raises: a failure comes back as ReplyResult(text="", error=...)."""
    from .runner import (QUESTION_REWRITE_SYSTEM, build_question_rewrite_prompt,
                         clean_rewritten_answer)
    state = CaseState.model_validate(state)
    kind = reply_kind(state)
    if kind is None:
        return ReplyResult("")
    if kind in {"FOLLOW_UP", "CONCLUSION"}:
        lines = findings_lines(state)
        if not lines and kind == "FOLLOW_UP":
            return ReplyResult(_fixed_request_text("issue_time", "repro_steps"))
        try:
            prompt = (build_findings_prompt(state, lines) if lines else build_conclusion_prompt(state))
            system = FINDINGS_SYSTEM if lines else CONCLUSION_SYSTEM
            content, usage = _call(state, llm, prompt, system)
        except ReplyCallFailed as failure:
            return ReplyResult("", failure.usage, f"Model call error: {failure}")
        text = _remove_review_handoff(_composer()._ips_question_text(clean_rewritten_answer(content))) if isinstance(content, str) else ""
        if not text:
            return ReplyResult("", usage, "The rewrite returned an empty reply")
        return ReplyResult(text, usage, kind="FINDINGS" if lines else "CONCLUSION")
    if kind == "HISTORY_ANSWER":
        try:
            content, usage = _call(state, llm, build_history_prompt(state), HISTORY_SYSTEM)
        except ReplyCallFailed as failure:
            return ReplyResult("", failure.usage, f"Model call error: {failure}")
        text = _remove_review_handoff(_composer()._ips_question_text(clean_rewritten_answer(content))) if isinstance(content, str) else ""
        if not text:
            return ReplyResult("", usage, "The rewrite returned an empty reply")
        return ReplyResult(text, usage, kind="HISTORY")
    question = state.customer_input.text[:4000]
    if kind == "ANSWER":
        # Like handsfree, only a successfully ANSWERED question is rewritten.
        if state.status != "COMPLETED" or not state.echo_answers:
            return ReplyResult("", error="No answered Echo response is available")
        answer = state.echo_answers[-1]
        raw = answer.answer
        if answer.citations:
            raw += "\n\nSources:\n" + "\n".join(answer.citations)
        prompt, system = build_question_rewrite_prompt(question, raw), QUESTION_REWRITE_SYSTEM
    else:
        items = request_items(state)
        if not items:
            return ReplyResult(_fixed_request_text())
        lines = findings_lines(state)
        if lines:
            # The log was read and still something is needed from the customer: say what it showed, then ask.
            try:
                content, usage = _call(state, llm, build_findings_prompt(state, lines, ask=items), FINDINGS_SYSTEM)
            except ReplyCallFailed as failure:
                return ReplyResult("", failure.usage, f"Model call error: {failure}")
            text = _remove_review_handoff(_composer()._ips_question_text(clean_rewritten_answer(content))) if isinstance(content, str) else ""
            if not text:
                return ReplyResult("", usage, "The rewrite returned an empty reply")
            return ReplyResult(text, usage, kind="FINDINGS")
        notes = "\n".join(f"{number}. {item}" for number, item in enumerate(items, 1))
        prompt = (REQUEST_REWRITE_RULES + f"Customer message:\n{question}\n\n"
                  f"Internal notes - information needed:\n{notes}")
        system = QUESTION_REWRITE_SYSTEM
    try:
        content, usage = _call(state, llm, prompt, system)
    except ReplyCallFailed as failure:
        return ReplyResult("", failure.usage, f"Model call error: {failure}")
    text = _remove_review_handoff(_composer()._ips_question_text(clean_rewritten_answer(content))) if isinstance(content, str) else ""
    if not text:
        return ReplyResult("", usage, "The rewrite returned an empty reply")
    return ReplyResult(text, usage)
