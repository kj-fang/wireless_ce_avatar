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
                   "explains what the customer's own log shows, without claiming a root cause.")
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
    """ANSWER for a question case, REQUEST when the customer must reply, FOLLOW_UP when an
    investigation ended without a conclusion, None for the remaining internal-only drafts."""
    if state.status == "WAITING_CUSTOMER":
        return "REQUEST"
    if state.route == "QUESTION" and state.status in {"COMPLETED", "INCONCLUSIVE", "BLOCKED"}:
        return "ANSWER"
    # Round limit, repeated request, no new evidence or an Echo "inconclusive": like handsfree when it
    # cannot analyse, ask the customer for the standard information. BLOCKED (a service failure) is not
    # the customer's doing, so it stays internal.
    if state.route == "DEBUG_REQUIRED" and state.status == "INCONCLUSIVE":
        return "FOLLOW_UP"
    return None


def findings_lines(state: CaseState) -> list[str]:
    """The log lines the analysis cited and the program verified against the log, de-duplicated, in log order,
    at most MAX_FINDING_LINES of them: the lines that look like a failure first, then the earliest others."""
    seen: dict[str, int] = {}
    for finding in state.log_findings:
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
    "- Explain in plain language what the log shows around the time the customer reported: what happened, "
    "in order, with the times as they appear in the lines. Use only what the lines show. You may quote a "
    "message or code exactly as written; do not explain what a code or register value means unless the line "
    "itself says it.\n"
    "- Say clearly that this is a preliminary reading of the log and that the cause is not yet confirmed. Do "
    "not state a root cause, a hardware fault, a defect, or who is responsible.\n"
    "- Say what the investigation did NOT establish, using the notes below, in the customer's terms.\n"
    "- Do not ask the customer for the date, time or reproduction steps they already gave. Ask for nothing "
    "unless it is something only the customer can supply and the notes below say it is needed.\n"
    "- Do not promise a fix or a date. You may say that the findings need further engineering review.\n"
    "- Remove internal case numbers, evidence ids, line numbers, tool or agent names (Echo, Beacon, "
    "Investigator, Log Analyzer) and reviewer-only wording.\n"
    "- IPS does not support Markdown. Return plain text only: short paragraphs, no bold, headings, bullets, "
    "code fences, links or tables. Do not add a greeting or a closing line.\n\n"
)


def build_findings_prompt(state: CaseState, lines: list[str]) -> str:
    notes = []
    if state.stop_reason:
        notes.append(state.stop_reason)
    notes.extend(state.missing_information)
    return (FINDINGS_RULES + f"Customer comment:\n{state.customer_input.text[:4000]}\n\n"
            "Verified log lines (the customer's own log, in order):\n" + "\n".join(lines) + "\n\n"
            "Notes on what the investigation established and did not establish (internal wording):\n"
            + "\n".join(f"- {item}" for item in notes if item))


def request_items(state: CaseState) -> list[str]:
    """Internal wording of what is missing: Echo's list, else the single stored reason."""
    if state.missing_information:
        return list(state.missing_information)
    return [state.stop_reason] if state.stop_reason else []


def _fixed_request_text(*keys: str) -> str:
    # Fixed wording taken from handsfree's _INFO_ASKS; no model call and no new customer text.
    asks = _composer()._INFO_ASKS
    return "To continue, please provide:\n" + "\n".join(f"  - {asks[key]}" for key in (keys or ("issue_description",)))


def _call(state: CaseState, llm, prompt: str, system: str) -> tuple[str, ModelCallUsage]:
    model = str(getattr(llm, "model", "") or "")
    started_at = datetime.now(timezone.utc)
    start = time.monotonic()
    response = None
    status = "SUCCEEDED"
    try:
        response = llm.client.chat.completions.create(
            model=model, temperature=0.1, max_tokens=2000,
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
        return response.choices[0].message.content, usage
    except (AttributeError, IndexError, TypeError) as error:
        raise ReplyCallFailed(f"{type(error).__name__}: unexpected model response", usage) from error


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
    if kind == "FOLLOW_UP":
        lines = findings_lines(state)
        if not lines:
            return ReplyResult(_fixed_request_text("issue_time", "repro_steps"))
        try:
            content, usage = _call(state, llm, build_findings_prompt(state, lines), FINDINGS_SYSTEM)
        except ReplyCallFailed as failure:
            return ReplyResult("", failure.usage, f"Model call error: {failure}")
        text = _composer()._ips_question_text(clean_rewritten_answer(content)) if isinstance(content, str) else ""
        if not text:
            return ReplyResult("", usage, "The rewrite returned an empty reply")
        return ReplyResult(text, usage, kind="FINDINGS")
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
        notes = "\n".join(f"{number}. {item}" for number, item in enumerate(items, 1))
        prompt = (REQUEST_REWRITE_RULES + f"Customer message:\n{question}\n\n"
                  f"Internal notes - information needed:\n{notes}")
        system = QUESTION_REWRITE_SYSTEM
    try:
        content, usage = _call(state, llm, prompt, system)
    except ReplyCallFailed as failure:
        return ReplyResult("", failure.usage, f"Model call error: {failure}")
    text = _composer()._ips_question_text(clean_rewritten_answer(content)) if isinstance(content, str) else ""
    if not text:
        return ReplyResult("", usage, "The rewrite returned an empty reply")
    return ReplyResult(text, usage)
