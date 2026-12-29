"""Which customer comments one investigation round answers, and which log each of them is about.

A customer often writes several things in a row: "1. log1.zip", "2. why did Wi-Fi drop in log1", "3. log2.zip",
"4. is there anything wrong in log2". Everything since the investigation last looked is one batch. Each
comment that asks something is a request of its own with its own log; the controller runs them oldest first.

Pure and read-only, like investigation_trigger: it looks at comment rows and the attachment list and decides.
It never calls IPS or a model and never changes state.

Rules:
- The batch is every customer comment after the last one the case state handled. A case with no state uses the
  scan's `since` time instead; with neither, only the comment the scan reported (else the latest) is used, as
  before. An edited comment (same time, new text) counts as new.
- A comment with fewer than three words once file names and links are taken out ("log1.zip") only announces an
  upload and is not a request. A batch with no request at all still runs its latest comment, as before.
- At most MAX_REQUESTS requests run (the newest); older ones are reported, not run.
- Log of a request (agreed with the owner 2026-12-17), in this order:
  1. the comment names the log, or the time it gives (to the minute; dates must agree when both carry one) is the
     time written in exactly one attachment's note (any attachment of the case);
  2. "new" logs are those uploaded after the last handled comment (a case with no state: after `since`). When
     the requests still unbound are as many as the new logs left, and each gives a time (or it is one request
     and one log), they are paired in order: first request, first upload;
  3. a request that gives a time is checked against the new logs left plus the logs earlier runs used: the
     first whose log covers the time (see LogSource.select_archive_for_time);
  4. a request with no time: with no new upload at all, the log the last run used (a follow-up); otherwise
     nothing, and the customer is asked for the time.
  A log reached by 1 or 2 that does not cover the request's time is never swapped for another one: the request
  stops and the customer is asked. Two requests on the same log at the same time are one request.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .case_reader import _normalize_comments, _timestamp_key
from .investigation_contracts import CaseState, CustomerInput
from .investigation_history import is_image_row
from .investigation_logsource import LOG_SOURCE_EXTS, _upload_time, parse_stamp
from .investigation_narrowing import find_trigger_time, strip_attachment_noise
from .investigation_trigger import (
    MAX_COMMENT_CHARS, TriggerKind, _is_customer, comment_id, snapshot_of,
)

MAX_REQUESTS = 3
MIN_REQUEST_WORDS = 3

_WORD = re.compile(r"[A-Za-z0-9_]+|[一-鿿぀-ヿ가-힯]")
PINNED = {"named", "note", "single", "order", "previous"}


@dataclass(frozen=True)
class BatchRequest:
    comment: CustomerInput       # the text is what the customer wrote (see clean_request_text); the ID is the original's
    stamp: datetime | None
    archive: str = ""            # the archive this request is about; "" when nothing is pinned
    binding: str = "guess"       # named | note | single | order | previous | time | no_time | guess
    note: str = ""
    raw_text: str = ""           # the comment(s) as posted, file names included: where an archive may be named
    source_ids: tuple = ()       # the IDs of every comment this request stands for (a repeat is folded into one)
    candidates: tuple | None = None   # binding "time": the only logs checked for the time; None = no limit

    @property
    def pinned(self) -> bool:
        return self.binding in PINNED and bool(self.archive)


@dataclass(frozen=True)
class BatchPlan:
    kind: TriggerKind
    requests: list[BatchRequest] = field(default_factory=list)
    skipped_old: list[CustomerInput] = field(default_factory=list)
    source_snapshot: str | None = None
    note: str = ""               # why nothing runs: what comments were seen and where the batch starts


def is_request(text: str) -> bool:
    """True when the comment says something beyond naming files: at least three words (each Chinese or other
    CJK character counts as one) once links, file names and IPS's own "New Case Attachment uploaded" notice
    are removed."""
    if is_image_row(text):
        return False
    return len(_WORD.findall(strip_attachment_noise(text))) >= MIN_REQUEST_WORDS


def clean_request_text(text: str) -> str:
    """What the customer actually wrote: the upload notice, links and file names taken out, spaces collapsed.
    Times stay. Empty when nothing else was written."""
    return " ".join(strip_attachment_noise(text).split())


def _stamp_of(comment: CustomerInput) -> str:
    return comment.comment_id.split("#", 1)[0]


def _batch_rows(rows: list[dict], state: CaseState | None, since: str, trigger_update: str) -> list[dict]:
    if state is not None:
        inputs = [state.customer_input, *state.previous_inputs]
        handled = {item.comment_id for item in inputs}       # the ID holds a hash of the comment as posted
        stamps = {_timestamp_key(_stamp_of(item)) for item in inputs} - {""}
        boundary = max(stamps, default="")
        return [row for row in rows if comment_id(row) not in handled and _timestamp_key(row["ts"])
                and (_timestamp_key(row["ts"]) > boundary or _timestamp_key(row["ts"]) in stamps)]
    since_key = _timestamp_key(since)
    trigger_key = _timestamp_key(trigger_update)
    if since_key:
        # The comment the scan found counts even when `since` is already later than it: Snowflake can show a
        # comment after the scan that found it, and the next scan's `since` would otherwise lose it for good.
        return [row for row in rows if _timestamp_key(row["ts"]) > since_key
                or (trigger_key and _timestamp_key(row["ts"]) == trigger_key)]
    latest = next((row for row in reversed(rows) if trigger_key and _timestamp_key(row["ts"]) == trigger_key),
                  rows[-1])
    return [latest]


def _archives(attachment_list: Any) -> list[tuple[str, datetime | None, str]]:
    """(name, upload time or None, note) of every log attachment."""
    found = []
    for item in attachment_list or []:
        try:
            name = str(item[0])
        except (TypeError, IndexError, KeyError):
            continue
        if not name.lower().endswith(LOG_SOURCE_EXTS):
            continue
        try:
            note = str(item[2][1] or "")
        except (TypeError, IndexError, KeyError):
            note = ""
        found.append((name, _upload_time(item), note))
    return found


def _named(text: str, archives: list) -> str:
    """The archive whose name (with or without its extension) the comment mentions first, else ''."""
    best, best_at = "", None
    lowered = str(text or "").lower()
    for name, *_rest in archives:
        stem = name.rsplit(".", 1)[0].lower()
        for candidate in {name.lower(), stem}:
            hit = re.search(r"(?<![\w])" + re.escape(candidate) + r"(?![\w])", lowered)
            if hit and (best_at is None or hit.start() < best_at):
                best, best_at = name, hit.start()
    return best


def time_key(text: str) -> tuple[str, str] | None:
    """('YYYY-MM-DD' or '', 'HH:MM') of the first minute-precise time written in `text` (24-hour), or None."""
    from utils.issue_time_utils import parse_issue_time_string
    found = find_trigger_time(text)
    if not found:
        return None
    when, time_only = parse_issue_time_string(found)
    if when is not None:
        return ("" if time_only else when.strftime("%Y-%m-%d"), when.strftime("%H:%M"))
    clock = re.search(r"(\d{1,2}):(\d{2})", found)
    if not clock:
        return None
    ymd = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", found)
    mdy = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", found)          # IPS customers write US month/day/year
    date = (f"{int(ymd[1]):04d}-{int(ymd[2]):02d}-{int(ymd[3]):02d}" if ymd else
            f"{int(mdy[3]):04d}-{int(mdy[1]):02d}-{int(mdy[2]):02d}" if mdy else "")
    return date, f"{int(clock[1]):02d}:{clock[2]}"


def same_time(a: tuple | None, b: tuple | None) -> bool:
    """The same minute; the dates must agree only when both carry one."""
    return bool(a and b and a[1] == b[1] and (not a[0] or not b[0] or a[0] == b[0]))


def analyzed_archives(state: CaseState | None) -> list[str]:
    """The logs earlier runs of this case used, least recent first (from their LOG_ARCHIVE_CHOSEN records)."""
    names: list[str] = []
    for item in state.agent_decisions if state is not None else []:
        if (item.decision == "LOG_ARCHIVE_CHOSEN" and item.reason.startswith("Using ")
                and item.output_reference != state.case_id):
            names = [name for name in names if name != item.output_reference] + [item.output_reference]
    return names


def _bind(requests: list[BatchRequest], attachment_list: Any, boundary: datetime | None = None,
          analyzed: list[str] | None = None) -> list[BatchRequest]:
    archives = _archives(attachment_list)
    analyzed = list(analyzed or [])
    new = [name for when, name in sorted((when, name) for name, when, _ in archives
                                         if when is not None and (boundary is None or when > boundary))]
    times = [time_key(request.raw_text or request.comment.text) for request in requests]
    chosen: list[tuple | None] = [None] * len(requests)

    # 1. named, or the same time as one attachment's note
    for index, request in enumerate(requests):
        name = _named(request.raw_text or request.comment.text, archives)
        if name:
            chosen[index] = (name, "named", "the comment names it")
            continue
        hits = [name for name, _when, note in archives if same_time(times[index], time_key(note))]
        if len(hits) == 1:
            chosen[index] = (hits[0], "note", f"its attachment note gives the same time as the comment "
                                              f"({times[index][1]})")
    # 2. as many unbound requests as new logs left: paired in order
    claimed = {item[0] for item in chosen if item}
    rest = [index for index, item in enumerate(chosen) if item is None]
    free = [name for name in new if name not in claimed]
    if rest and len(rest) == len(free) and (len(rest) == 1 or all(times[index] for index in rest)):
        for index, name in zip(rest, free):
            chosen[index] = ((name, "single", "it is the only log uploaded since the last handled comment")
                             if len(rest) == 1 else
                             (name, "order", "as many logs as questions were uploaded since the last handled "
                                             "comment; they are paired in the order they came"))
        rest = []
    # 3. a time: check the new logs left and the logs earlier runs used. 4. no time: a follow-up keeps the last log
    candidates = tuple(dict.fromkeys([*free, *analyzed]))
    bound = []
    for index, request in enumerate(requests):
        item = chosen[index]
        limit = None
        if item is None and times[index]:
            limit = candidates if archives or analyzed else None
            item = ("", "time", ("no log is named and the order cannot tell; " +
                                 (f"{', '.join(candidates)} are checked for the one that covers the time the comment "
                                  f"gives" if candidates else "no new or earlier-used log is left to check")
                                 if limit is not None else
                                 "no log is named; the case's logs are checked for the time the comment gives"))
        elif item is None and not new and analyzed:
            item = (analyzed[-1], "previous", "no log was uploaded since the last handled comment and the comment "
                                              "gives no time, so it is taken to ask about the log the last run used")
        elif item is None:
            item = ("", "no_time", "no log is named and the comment gives no time")
        name, binding, how = item
        note = f"This request is about {name}: {how}." if name else f"No log is pinned: {how}."
        bound.append(BatchRequest(request.comment, request.stamp, name, binding, note, request.raw_text,
                                  request.source_ids, limit))
    return _merge_same_log(bound, times)


def _merge_same_log(requests: list[BatchRequest], times: list) -> list[BatchRequest]:
    """Two requests pinned to the same log at the same time are one request (a description, then the upload
    notice that carries the same time). The later comment is the request, as for repeats."""
    out: list[tuple[BatchRequest, Any]] = []
    for request, when in zip(requests, times):
        match = next((i for i, (kept, kept_when) in enumerate(out) if request.pinned and kept.pinned
                      and kept.archive == request.archive and same_time(kept_when, when)), None)
        if match is None:
            out.append((request, when))
            continue
        kept = out[match][0]
        text = f"{kept.comment.text} {request.comment.text}"[:MAX_COMMENT_CHARS]
        out[match] = (BatchRequest(request.comment.model_copy(update={"text": text}), request.stamp,
                                   request.archive, request.binding if request.binding == "named" else kept.binding,
                                   request.note, f"{kept.raw_text} {request.raw_text}",
                                   (*kept.source_ids, *request.source_ids), request.candidates), when)
    return [request for request, _ in out]


def _describe(rows: list[dict], customer_rows: list[dict], state: CaseState | None, since: str) -> str:
    """What the planner saw, for the line that says why nothing runs: how many comments, how many from the
    customer, the time (and author type) of the latest of each, and where a batch would start."""
    def latest(items):
        return f"{items[-1]['ts'] or '(no time)'} ({items[-1]['author'] or 'unknown author'})" if items else "none"

    if state is not None:
        stamps = [_timestamp_key(_stamp_of(item)) for item in [state.customer_input, *state.previous_inputs]]
        start = f"after {max((s for s in stamps if s), default='')} (the last handled comment)"
    else:
        start = f"after {since}" if since else "from the scan's own comment only"
    others = len(rows) - len(customer_rows)
    return (f"{len(rows)} comment(s) read, {len(customer_rows)} from the customer and {others} from another "
            f"author; latest customer comment {customer_rows[-1]['ts'] if customer_rows else 'none'}; latest of "
            f"any author {latest(rows)}; a batch starts {start}"
            + ("; the case has a saved state, so its comments are counted as handled" if state is not None else ""))


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", clean_request_text(text).lower())


def _same_request(a: str, b: str) -> bool:
    """One comment repeats the other: the same words, or one contains the other (an upload posts a notice that
    carries the description the customer also wrote as a comment). Different questions never match."""
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    return short == long_ or (len(short) >= 20 and short in long_)


def _merge_repeats(rows: list[dict]) -> list[dict]:
    """The requests of a batch, oldest first, with a repeat folded into one: the LATEST comment of the group is
    the request (so the time boundary of what was handled covers every comment of the group), and the group's
    posted texts are kept together so an archive named in any of them is still found."""
    groups: list[dict] = []
    for row in rows:
        key = _key(row["text"])
        match = next((g for g in groups if _same_request(g["key"], key)), None)
        if match is None:
            groups.append({"row": row, "raw": [row["text"]], "ids": [comment_id(row)], "key": key})
        else:
            match["row"], match["raw"] = row, [*match["raw"], row["text"]]
            match["ids"] = [*match["ids"], comment_id(row)]
            match["key"] = max((match["key"], key), key=len)
    return groups


def plan_batch(comments: Any, state: CaseState | None = None, *, since: str = "", trigger_update: str = "",
               any_author: bool = False, attachment_list: Any = None,
               max_requests: int = MAX_REQUESTS, selected_start: str = "", selected_end: str = "") -> BatchPlan:
    rows = _normalize_comments(comments)
    # A screenshot description Handsfree added next to a comment is context for the investigation, never a request.
    customer_rows = [row for row in rows if _is_customer(row, any_author=any_author) and not is_image_row(row["text"])]
    if selected_start:
        start_key, end_key = _timestamp_key(selected_start), _timestamp_key(selected_end)
        customer_rows = [row for row in customer_rows if _timestamp_key(row["ts"])
                         and _timestamp_key(row["ts"]) >= start_key
                         and (not end_key or _timestamp_key(row["ts"]) <= end_key)]
    if not customer_rows:
        return BatchPlan("NO_CUSTOMER_COMMENT", note=_describe(rows, customer_rows, state, since))
    batch = (customer_rows if selected_start and state is None else
             _batch_rows(customer_rows, state, since, "" if selected_start else trigger_update))
    if not batch:
        return BatchPlan("ALREADY_HANDLED", note=_describe(rows, customer_rows, state, since))
    chosen = _merge_repeats([row for row in batch if is_request(row["text"])] or [batch[-1]])
    kept, older = ((chosen, []) if selected_start else
                   (chosen[-max(1, max_requests):], chosen[:-max(1, max_requests)]))

    def to_input(item: dict) -> CustomerInput:
        row = item["row"]
        text = clean_request_text(row["text"]) or row["text"]
        return CustomerInput(comment_id=comment_id(row), source_reference=f"ips/comment/{comment_id(row)}",
                             text=text[:MAX_COMMENT_CHARS])

    requests = [BatchRequest(to_input(item), parse_stamp(item["row"]["ts"]), raw_text=" ".join(item["raw"]),
                             source_ids=tuple(item["ids"])) for item in kept]
    handled = [_timestamp_key(_stamp_of(item)) for item in ([state.customer_input, *state.previous_inputs]
                                                             if state is not None else [])]
    boundary = (None if selected_start else
                parse_stamp(max((key for key in handled if key), default="") or since))
    return BatchPlan("NEW_CASE" if state is None else "RESUME",
                     _bind(requests, attachment_list, boundary, analyzed_archives(state)),
                     [to_input(item) for item in older], snapshot_of(rows))


QUOTE_CHARS = 120


def _short(text: str) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= QUOTE_CHARS:
        return text
    limit = QUOTE_CHARS - 1
    cut = text[:limit]
    if text[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]               # between words, never inside one
    return cut.rstrip() + "…"


def compose_combined_reply(items: list[dict], skipped_old: list[str]) -> str:
    """One customer-facing reply for several requests, in the order they were asked. `items` carry the request's
    `quote`, the model-written `reply` ('' when there is none) and `failed`; what went wrong stays out of the
    text (it is kept in the internal batch record). `skipped_old` are the older requests that were not run."""
    parts = []
    for item in items:
        reply = str(item.get("reply") or "").strip()
        body = reply if reply and not item.get("failed") and item.get("status") != "BLOCKED" else (
            "We could not reach a technical conclusion for this request yet. Further technical review is needed.")
        parts.append(f"Regarding \"{_short(item.get('quote'))}\":\n{body}")
    if skipped_old:
        parts.append("These earlier requests were not analyzed in this round: "
                     + "; ".join(f"\"{_short(text)}\"" for text in skipped_old)
                     + ". Please tell us which of them is still needed.")
    return "\n\n".join(parts)


def compose_batch_draft(combined: str, batch: list[dict]) -> str:
    """ONE reviewer draft for the whole batch: the combined customer reply, then each request's own internal
    findings under its own heading (each request has its own log, so each keeps its own conclusion). The
    Echo-only sections are left out here (they stay in the saved case state and the replay)."""
    from .investigation_reply import _composer
    from .investigation_controller import _REVIEW_NOTES
    composer = _composer()
    parts = [combined]
    for number, item in enumerate(batch, 1):
        log = item.get("archive") or "no log pinned"
        draft = composer.strip_echo_section(str(item.get("draft") or ""))
        internal = draft.split(_REVIEW_NOTES[0], 1)[1].strip() if _REVIEW_NOTES[0] in draft else draft.strip()
        parts.append(f"===== Internal findings, request {number} of {len(batch)} (log: {log}) =====\n"
                     f"Request: {_short(item.get('quote'))}\n"
                     + (internal or f"(not analyzed: {item.get('error') or 'this request failed before it finished'})"))
    return "\n\n".join(parts)
