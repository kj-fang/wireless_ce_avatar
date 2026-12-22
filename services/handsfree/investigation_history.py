"""Answering a request from what the support side already said on the case.

The roles stay apart. Evidence Retrieval only collects: the case's earlier comments become text sources (each one
named with its time and author type), searched by the keywords Investigation gives and judged for relevance by the
usual retrieval. Investigation (Echo) reads what was collected and decides whether an earlier support comment
already answers the request. The program does not take Echo's word for it: a claim is accepted only when it cites
retrieved evidence from a comment written by the support side and the quote it gives really appears in that
comment (see verify_claim). That quote, with the comment's time and author type, is what the customer reply and the
reviewer see.

Nothing here calls a model. A request with no support-side comment on the case is not affected at all.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .investigation_contracts import CaseState, HistoryBasis

HISTORY_ENV = "AVATAR_INVESTIGATION_HISTORY_CHECK"
REFERENCE_PREFIX = "case-history/"
MAX_COMMENTS = 40            # the newest comments that become sources
MIN_QUOTE_CHARS = 20         # a shorter quote proves nothing
MAX_QUOTE_CHARS = 800
ROUNDS_WITH_HISTORY = 4      # one evidence round for the earlier comments, then the usual three for the log
_OFF = {"0", "false", "no", "off"}
_CUSTOMER_PREFIXES = ("partner", "customer")


def history_check_enabled(environ) -> bool:
    return str(environ.get(HISTORY_ENV, "")).strip().lower() not in _OFF


def is_customer_author(author: str) -> bool:
    return str(author or "").strip().lower().startswith(_CUSTOMER_PREFIXES)


def is_image_row(text: str) -> bool:
    """A row Handsfree adds to describe a screenshot embedded in a comment (see comment_images)."""
    return str(text or "").lstrip().startswith("[Images embedded in")


@dataclass(frozen=True)
class HistoryComment:
    number: int
    date: str
    author: str
    text: str

    @property
    def reference(self) -> str:
        """Unique, and it carries the time and author type, so evidence taken from the comment says who wrote it."""
        return f"{REFERENCE_PREFIX}{self.number} ({self.date or 'no time'} by {self.author or 'unknown'})"

    @property
    def by_support(self) -> bool:
        return not is_customer_author(self.author)


def build_comments(rows: list[dict]) -> list[HistoryComment]:
    """The comments as sources: oldest first, numbered from 1, only the newest MAX_COMMENTS."""
    clean = [row for row in rows if str(row.get("text") or "").strip()][-MAX_COMMENTS:]
    return [HistoryComment(number, str(row.get("ts") or ""), str(row.get("author") or ""),
                           str(row["text"]).strip()) for number, row in enumerate(clean, 1)]


def has_support_comment(comments: list[HistoryComment]) -> bool:
    return any(c.by_support for c in comments)


@dataclass(frozen=True)
class Judgement:
    answered: bool
    basis: list[HistoryBasis] = field(default_factory=list)
    explanation: str = ""
    reason: str = ""             # why it is not an answer


def _collapse(text: str) -> str:
    return " ".join(str(text or "").split())


def verify_claim(state: CaseState, evidence_ids: list[str], quote: str, reason: str,
                 comments: list[HistoryComment]) -> Judgement:
    """Echo's claim that earlier support comments answer the request, accepted only when the cited evidence is
    retrieved text of a comment of this case written by the support side and the quote is found in that comment."""
    by_reference = {c.reference: c for c in comments}
    items = {item.evidence_id: item for item in state.evidence_items}
    cited = [by_reference[items[i].source_reference] for i in evidence_ids
             if i in items and items[i].source_reference in by_reference]
    if not cited:
        return Judgement(False, reason="The claim cited no retrieved evidence from an earlier comment of this case.")
    if not all(c.by_support for c in cited):
        return Judgement(False, reason="Only a comment written by the support side can be the answer.")
    quote = _collapse(quote)
    if len(quote) < MIN_QUOTE_CHARS or len(quote) > MAX_QUOTE_CHARS:
        return Judgement(False, reason="The quote is missing, too short or too long to be checked.")
    for comment in cited:
        collapsed = _collapse(comment.text)
        at = collapsed.lower().find(quote.lower())
        if at >= 0:
            basis = HistoryBasis(source_reference=comment.reference, date=comment.date, author=comment.author,
                                 quote=collapsed[at:at + len(quote)])
            return Judgement(True, [basis], _collapse(reason)[:1500] or
                             "An earlier support comment answers the request.")
    return Judgement(False, reason="The quote could not be found in the cited comment.")
