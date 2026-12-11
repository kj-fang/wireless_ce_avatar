"""Narrowing the log the investigation reads, and the stop-loss around it.

Evidence Retrieval used to hand the Log Analyzer the whole decoded file on every request: on case 01038996
that was 37,056 lines, three rounds and ~493k input tokens. With narrowing on, a log request is only served
when it can be placed on a time window of the log that is small enough to read; otherwise the investigation
stops at Evidence and no analysis is paid for.

Everything here is pure (files are only read, never changed; no model is called) so it can be tested offline.

What counts as "the customer's time": only a minute-precise time written in the comment that triggered the
analysis. A time found elsewhere in the case history does not count.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

NARROWING_ENV = "AVATAR_INVESTIGATION_LOG_NARROWING"
PROMPT_CACHE_ENV = "AVATAR_INVESTIGATION_PROMPT_CACHE"
CONTEXT_ENV = "AVATAR_INVESTIGATION_CASE_CONTEXT"

# Starting values for the experiment; expected to be tuned once real runs have been measured.
MAX_EXCERPT_TOKENS = 30_000      # the keyword-filtered excerpt may hold at most this many (estimated) tokens
CHARS_PER_TOKEN = 4              # the estimate: bytes of the kept lines / 4 (a Wi-Fi log is mostly hex and numbers)
FILTER_CONTEXT_LINES = 2         # lines kept before and after every line that matches a keyword
WINDOW_MINUTES = 5               # the agent's own event window (AgentCapabilityPolicy.issue_window_minutes_default)
MAX_ARCHIVE_TRIES = 4            # archives prepared and checked against the customer's time before giving up
ANALYSIS_INPUT_TOKEN_CAP = 100_000  # cumulative input one log analysis may spend, weighted by price (cache read x0.1, write x1.25)

_OFF = {"0", "false", "no", "off"}


def _flag(environ: Any, name: str) -> bool:
    """Default ON: only an explicit 0/false/no/off turns a switch off."""
    value = environ.get(name) if environ is not None else None
    return True if value is None else str(value).strip().lower() not in _OFF


def narrowing_enabled(environ: Any) -> bool:
    return _flag(environ, NARROWING_ENV)


def case_context_enabled(environ: Any) -> bool:
    return _flag(environ, CONTEXT_ENV)


def prompt_cache_enabled(environ: Any) -> bool:
    return _flag(environ, PROMPT_CACHE_ENV)


def flags_text(narrowing: bool, case_context: bool, prompt_cache: bool | None = None) -> str:
    """The one line a run records so a reader can see which switches were on."""
    return (f"Log narrowing: {'ON' if narrowing else 'OFF'}"
            + (f" (window ±{WINDOW_MINUTES} min, keyword-filtered excerpt limit {MAX_EXCERPT_TOKENS:,} tokens, "
               f"analysis input cap {ANALYSIS_INPUT_TOKEN_CAP:,} tokens)" if narrowing else "")
            + f"; case context: {'ON' if case_context else 'OFF'}"
            + ("" if prompt_cache is None else f"; prompt cache: {'ON' if prompt_cache else 'OFF'}"))


# ------------------------------------------------------------------------------------------ case background
def build_case_background(description: str, history: list[str] | None, attachment_list: Any = None, *,
                          max_description: int = 4000, max_comments: int = 10,
                          max_comment_chars: int = 1000, max_notes: int = 5) -> dict | None:
    """What the case says besides the comment being answered, bounded and without any model call: the
    description, the most recent comments (each already labeled with its author, Intel or customer) and the
    attachment notes. It is context for understanding the history; it is never a source of the customer's time
    (that must be written in the triggering comment). None when there is nothing to show."""
    comments = [str(item)[:max_comment_chars] for item in (history or []) if str(item).strip()][-max_comments:]
    notes = []
    for item in (attachment_list or [])[:25]:
        try:
            meta = item[2] if len(item) > 2 else []
            if not isinstance(meta, (list, tuple)):
                continue
            note = str(meta[1]).strip() if len(meta) > 1 else ""
            if note:
                notes.append({"name": str(item[0])[:200], "uploaded": str(meta[0])[:40], "note": note[:300]})
        except (TypeError, IndexError, KeyError):
            continue
    background = {"description": str(description or "").strip()[:max_description],
                  "recent_comments": comments, "attachment_notes": notes[:max_notes]}
    return background if (background["description"] or comments or notes) else None


# ----------------------------------------------------------------- the customer's time in the trigger comment
# Longest forms first matter only for ties; the earliest match in the text wins. The shapes are the ones
# case_reader.has_minute_precision accepts, with the date kept when it is written next to the clock time.
_TIME_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"\d{4}-\d{1,2}-\d{1,2}-\d{1,2}-\d{2}(?:-\d{2})?",                               # WRT 2026-1-14-13-54-47
    r"\d{1,2}-\d{1,2}-\d{4}[_ T-]\d{1,2}-\d{2}(?:-\d{2})?",                          # 14-01-2026_13-54-37
    r"(?<!\d)\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}[ T_,\-]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?",  # 09/04/2026-20:58:52
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?/\d{1,2}/\d{1,2}/\d{4}",                          # 16:31/12/13/2025
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?!\d)",                                # 12:14 (clock only)
))


def find_trigger_time(text: str) -> str | None:
    """The first minute-precise time written in the triggering comment, as written, or None. A bare date,
    "yesterday" or a reference to an earlier comment ("the time I mentioned") is not a time."""
    from .case_reader import has_minute_precision
    found = []
    for pattern in _TIME_PATTERNS:
        for match in pattern.finditer(str(text or "")):
            found.append((match.start(), -len(match.group()), match.group()))
    for _start, _neg_len, value in sorted(found):
        if has_minute_precision(value):
            return value.strip(" ,_-")
    return None


# ----------------------------------------------------------------------------- sizing a window of the log
@dataclass(frozen=True)
class WindowCount:
    lines: int | None        # lines from the first to the last one inside the window; None = cannot be told
    first_line: int | None = None
    last_line: int | None = None


def count_window_lines(log_path: str, center: datetime, minutes: int = WINDOW_MINUTES) -> WindowCount:
    """How many lines of the decoded log the agent's event window covers around `center` (the log's own
    clock). Reads timestamps only; no model. Lines without a timestamp inside the span are counted, so the
    figure is what the agent would have to read. The driver-init segment the agent always adds is not
    counted here (it is reported as unmeasured)."""
    from utils import log_time_format
    try:
        fmt = log_time_format.detect(log_path)
        if not fmt.has_absolute_time:
            return WindowCount(None)
        low, high = center - timedelta(minutes=minutes), center + timedelta(minutes=minutes)
        first = last = None
        with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
            for number, line in enumerate(handle, 1):
                stamp = fmt.parse(line)
                if stamp is None:
                    continue
                try:
                    inside = low <= stamp <= high
                except TypeError:            # a timezone-aware stamp against a naive center
                    return WindowCount(None)
                if inside:
                    if first is None:
                        first = number
                    last = number
    except OSError:
        return WindowCount(None)
    if first is None:
        return WindowCount(0)
    return WindowCount(last - first + 1, first, last)


# --------------------------------------------------------------------------------------------- the decision
@dataclass(frozen=True)
class FilterResult:
    kept: list[int]                  # 1-based line numbers of the ORIGINAL log, ascending
    window_lines: int                # lines of the time window before the keyword filter
    matched: int                     # lines that contain a keyword
    per_keyword: list[tuple[str, int]]   # keyword -> matching lines, most frequent first
    est_tokens: int = 0              # the kept lines' size in tokens (bytes / CHARS_PER_TOKEN, rounded up)


def filter_window(log_path: str, first: int, last: int, keywords: list[str],
                  context: int = FILTER_CONTEXT_LINES) -> FilterResult:
    """The lines of the time window (original line numbers `first`..`last`) that contain a keyword
    (case-insensitive), each with `context` lines around it. Always reads the original log: a later request
    with new keywords is filtered from the complete log, never from an earlier excerpt."""
    shown = {str(item).strip().lower(): str(item).strip() for item in keywords if str(item).strip()}
    words = list(shown)
    counts = {word: 0 for word in words}
    hits: list[int] = []
    sizes: list[int] = []            # bytes of every line of the window, so the kept lines can be sized
    with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
        for number, line in enumerate(handle, 1):
            if number < first:
                continue
            if number > last:
                break
            sizes.append(len(line.encode("utf-8", "ignore")) + (0 if line.endswith("\n") else 1))
            lowered = line.lower()
            found = False
            for word in words:
                if word in lowered:
                    counts[word] += 1
                    found = True
            if found:
                hits.append(number)
    kept: list[int] = []
    previous = first - 1
    for number in hits:
        for line_number in range(max(first, number - context, previous + 1), min(last, number + context) + 1):
            kept.append(line_number)
            previous = line_number
    ranked = sorted(((shown[word], number) for word, number in counts.items()), key=lambda item: -item[1])
    kept_bytes = sum(sizes[number - first] for number in kept if 0 <= number - first < len(sizes))
    return FilterResult(kept, last - first + 1, len(hits), ranked, -(-kept_bytes // CHARS_PER_TOKEN))


def write_scoped_log(log_path: str, kept: list[int], out_path: str) -> None:
    """The kept lines, copied unchanged and in order, into a new file. The analyzer reads this small file;
    `kept` maps its line n back to the original line kept[n-1]."""
    wanted = set(kept)
    with open(log_path, "r", encoding="utf-8", errors="replace", newline="") as source, \
            open(out_path, "w", encoding="utf-8", newline="") as target:
        for number, line in enumerate(source, 1):
            if number in wanted:
                target.write(line if line.endswith(("\n", "\r")) else line + "\n")


@dataclass(frozen=True)
class ScopeDecision:
    ok: bool
    reason: str                      # why it stopped, or a one-line account of what will be analyzed
    customer_actionable: bool = False  # the customer can fix it (give a time), so the case asks them
    issue_time: str = ""             # the time, in the log's clock, to hand the analyzer
    center_source: str = ""
    window_lines: int | None = None  # lines of the excerpt that would be analyzed (after the keyword filter)
    est_tokens: int | None = None    # that excerpt's size in estimated tokens
    context_lines: int | None = None  # lines kept around each match in the end (2, 1 or 0)
    keep: tuple = ()                 # original line numbers of that excerpt
    time_window_lines: int | None = None
    matched: int | None = None


Align = Callable[[str, str], "dict | None"]

NO_KEYWORDS_REASON = ("The log request names no search keywords, so the log cannot be narrowed; "
                    "nothing was sent to the log analyzer.")


def has_keywords(search_hints) -> bool:
    return any(str(item).strip() for item in (search_hints or []))


def decide_log_scope(*, search_hints: list[str], log_time_hint: str | None, customer_time: str | None,
                     log_path: str, align: Align, max_tokens: int = MAX_EXCERPT_TOKENS,
                     minutes: int = WINDOW_MINUTES) -> ScopeDecision:
    """Can this log request be served from a window small enough to analyze? `align(raw, log_path)` places a
    reported time in the log's clock and says whether the log covers it ({"log": datetime, "inside": bool}).
    Echo's `log_time_hint` wins over the customer's time; with neither there is nothing to center on."""
    if not has_keywords(search_hints):
        return ScopeDecision(False, NO_KEYWORDS_REASON)
    hint = (log_time_hint or "").strip()
    # Echo sometimes writes milliseconds after a colon ("17:02:54:147"); the time parser only knows ".147".
    hint = re.sub(r"(\d{1,2}:\d{2}:\d{2}):(\d{1,3})\b", r"\1.\2", hint)
    if hint:
        raw, source = hint, "the log time the Investigator named"
    elif customer_time:
        raw, source = customer_time, "the time written in the triggering comment"
    else:
        return ScopeDecision(False, "No time to place in the log: the Investigator named none and the triggering "
                                    "comment states none. Nothing was sent to the log analyzer.",
                             customer_actionable=True)
    aligned = align(raw, log_path)
    if not aligned:
        return ScopeDecision(False, f"The time \"{raw}\" ({source}) could not be placed in this log. "
                                    "Nothing was sent to the log analyzer.", customer_actionable=not hint)
    if not aligned.get("inside"):
        return ScopeDecision(False, f"The time \"{raw}\" ({source}) lies outside the time this log covers. "
                                    "Nothing was sent to the log analyzer.", customer_actionable=not hint)
    center = aligned["log"]
    count = count_window_lines(log_path, center, minutes)
    if count.lines is None:
        return ScopeDecision(False, "The log carries no absolute timestamps, so a time window cannot be sized. "
                                    "Nothing was sent to the log analyzer.")
    if count.lines == 0:
        return ScopeDecision(False, f"The log has no lines within ±{minutes} minutes of "
                                    f"{center:%m/%d/%Y %H:%M:%S}. Nothing was sent to the log analyzer.",
                             customer_actionable=not hint)
    # Too big for the limit: keep the same keywords but give each matching line less around it (2, then 1, then 0
    # lines) before giving up. The keywords the Investigator chose are never changed.
    result = context = None
    try:
        for context in dict.fromkeys((FILTER_CONTEXT_LINES, 1, 0)):
            result = filter_window(log_path, count.first_line, count.last_line, search_hints, context)
            if result.est_tokens <= max_tokens:
                break
    except OSError:
        return ScopeDecision(False, "The log could not be read to filter it. Nothing was sent to the log analyzer.")
    where = f"±{minutes} min around {center:%m/%d/%Y %H:%M:%S}"
    top = ", ".join(f"{word} {number:,}" for word, number in result.per_keyword[:4])
    if not result.kept:
        return ScopeDecision(False, f"No line of the {where} window ({count.lines:,} lines) contains any of the "
                                    f"keywords ({', '.join(search_hints)}). Nothing was sent to the log analyzer.",
                             time_window_lines=count.lines, matched=0)
    if result.est_tokens > max_tokens:
        return ScopeDecision(False, f"The keywords select {len(result.kept):,} lines (about {result.est_tokens:,} "
                                    f"tokens, even with no lines around each match) of the {where} window "
                                    f"({count.lines:,} lines), over the {max_tokens:,}-token limit (lines per "
                                    f"keyword: {top}). Nothing was sent to the log analyzer.",
                             window_lines=len(result.kept), est_tokens=result.est_tokens,
                             time_window_lines=count.lines, matched=result.matched)
    return ScopeDecision(True, f"Analyzing {len(result.kept):,} lines (about {result.est_tokens:,} tokens) selected "
                               f"by the keywords from the {where} window of {count.lines:,} lines ({source}; "
                               f"lines per keyword: {top}; {context} line(s) kept around each match"
                               + (" after reducing it to fit the limit" if context != FILTER_CONTEXT_LINES else "")
                               + ").",
                         issue_time=center.strftime("%m/%d/%Y-%H:%M:%S"), center_source=source,
                         window_lines=len(result.kept), est_tokens=result.est_tokens, keep=tuple(result.kept),
                         context_lines=context,
                         time_window_lines=count.lines, matched=result.matched)
