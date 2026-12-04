"""Customer-facing reply for the investigation prototype.

Mirrors how Beacon (handsfree) already writes customer text, and reuses its pieces instead of
copying them:

* QUESTION answered by Echo  -> Claude rewrites the raw Echo answer with the SAME prompt and system
  message as runner._answer_customer_question, then composer._ips_question_text() strips Markdown.
* Customer must supply more information -> Claude rewrites the internal "missing information" notes
  (rules modelled on the question rewrite). With nothing to rewrite, composer._INFO_ASKS' fixed text
  is used and no model is called.
* A DEBUG investigation that ends INCONCLUSIVE (round limit, repeated request, no new evidence) ->
  composer._INFO_ASKS fixed text asking for the issue time and reproduction steps; no model call.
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


@dataclass(frozen=True)
class ReplyResult:
    text: str
    usage: ModelCallUsage | None = None
    error: str = ""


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
        return ReplyResult(_fixed_request_text("issue_time", "repro_steps"))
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
