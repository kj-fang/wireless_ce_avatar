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

from .investigation_categories import SkillFilter, compile_keyword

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
# A 12-hour time keeps its AM/PM marker: "3:45 PM" is 15:45, and reading it as 03:45 puts the window 12 hours off.
_AMPM_SUFFIX = r"(?:\s?[AaPp]\.?[Mm]\.?(?![A-Za-z]))?"
_AMPM_END = re.compile(r"\s*([AaPp])\.?[Mm]\.?$")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


def to_24_hour(value: str) -> str:
    """`value` with a trailing AM/PM turned into a 24-hour clock time (12:05 AM -> 00:05, 12:30 PM -> 12:30,
    3:45 PM -> 15:45). A marker that contradicts the clock ("17:03 PM", "0:30 AM") is dropped and the clock kept
    as written. Anything without a marker is returned unchanged."""
    marker = _AMPM_END.search(value)
    if not marker:
        return value
    core = value[:marker.start()]
    clocks = list(_CLOCK.finditer(core))
    if not clocks:
        return core
    last = clocks[-1]
    hour = int(last.group(1))
    if not 1 <= hour <= 12:
        return core
    hour = hour % 12 + (12 if marker.group(1).lower() == "p" else 0)
    return core[:last.start()] + f"{hour:02d}:{last.group(2)}" + core[last.end():]


_TIME_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"\d{4}-\d{1,2}-\d{1,2}-\d{1,2}-\d{2}(?:-\d{2})?",                               # WRT 2026-1-14-13-54-47
    r"\d{1,2}-\d{1,2}-\d{4}[_ T-]\d{1,2}-\d{2}(?:-\d{2})?",                          # 14-01-2026_13-54-37
    r"(?<!\d)\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}[ T_,\-]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?" + _AMPM_SUFFIX,  # 09/04/2026-20:58:52
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?/\d{1,2}/\d{1,2}/\d{4}",                          # 16:31/12/13/2025
    r"(?<!\d)\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?!\d)" + _AMPM_SUFFIX,                # 12:14 (clock only)
))


# What IPS and the customer add around a comment that says nothing about the case: the system's own upload notice,
# download links and file names. A capture's name carries the time it was taken ("..._25-11-2026_19-38-25_..."),
# which is not the time the customer is writing about.
_UPLOAD_NOTICE = re.compile(r"new case attachment uploaded\s*:?(\s*download link)?", re.IGNORECASE)
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_FILE = re.compile(r"\S+\.(?:zip|rar|7z|log|etl|txt|png|jpe?g|gif|bmp|pdf|docx?|xlsx?|pcap|cap|evtx?|dmp|csv|json|xml)\b",
                   re.IGNORECASE)


def strip_attachment_noise(text: str) -> str:
    """`text` without the upload notice, links and file names (each replaced by a space)."""
    return _FILE.sub(" ", _URL.sub(" ", _UPLOAD_NOTICE.sub(" ", str(text or ""))))


def find_trigger_time(text: str) -> str | None:
    """The first minute-precise time written in the triggering comment, as written, or None. A bare date,
    "yesterday" or a reference to an earlier comment ("the time I mentioned") is not a time, and neither is a
    time that only appears inside a file name."""
    from .case_reader import has_minute_precision
    found = []
    for pattern in _TIME_PATTERNS:
        for match in pattern.finditer(strip_attachment_noise(text)):
            found.append((match.start(), -len(match.group()), match.group()))
    for _start, _neg_len, value in sorted(found):
        value = to_24_hour(value)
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
        if fmt.kind == "time_only":
            return _count_clock_window(log_path, fmt, center, minutes)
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


def _seconds_of_day(stamp: datetime) -> int:
    return stamp.hour * 3600 + stamp.minute * 60 + stamp.second


def _count_clock_window(log_path: str, fmt, center: datetime, minutes: int) -> WindowCount:
    """The same count for a log whose lines carry a clock and no date (a parsed DDD / miracast / BT HCI log):
    a line is inside when its time of day is within `minutes` of the center's, across midnight too. The date
    cannot be checked, so the same clock time on another day would count as well."""
    target, span = _seconds_of_day(center), minutes * 60
    first = last = None
    with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
        for number, line in enumerate(handle, 1):
            stamp = fmt.parse(line)
            if stamp is None:
                continue
            gap = abs(_seconds_of_day(stamp) - target)
            if min(gap, 86400 - gap) <= span:
                if first is None:
                    first = number
                last = number
    if first is None:
        return WindowCount(0)
    return WindowCount(last - first + 1, first, last)


_CLOCK_OF_DAY = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?")


def align_clock_only(raw: str, log_path: str) -> "dict | None":
    """Place a reported time in a log that has a clock and no date. Only the time of day of `raw` is used (a
    date written next to it cannot be checked against this log). Returns {"log": a datetime holding that time of
    day, "inside": whether some line of the log lies within the window, "clock_only": True}, or None when the log
    does carry dates (the normal alignment handles those) or `raw` holds no time of day."""
    from utils import log_time_format
    try:
        if log_time_format.detect(log_path).kind != "time_only":
            return None
    except OSError:
        return None
    found = _CLOCK_OF_DAY.search(to_24_hour(str(raw or "")))
    if not found:
        return None
    hour, minute, second = int(found.group(1)), int(found.group(2)), int(found.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    center = datetime(1900, 1, 1, hour, minute, second)
    return {"log": center, "inside": bool(count_window_lines(log_path, center).lines), "clock_only": True}


# --------------------------------------------------------------------------------------------- the decision
@dataclass(frozen=True)
class FilterResult:
    kept: list[int]                  # 1-based line numbers of the ORIGINAL log, ascending
    window_lines: int                # lines of the time window before the keyword filter
    matched: int                     # lines that contain a keyword
    per_keyword: list[tuple[str, int]]   # keyword -> matching lines, most frequent first
    est_tokens: int = 0              # the kept lines' size in tokens (bytes / CHARS_PER_TOKEN, rounded up)
    skill_trace: list[dict] | None = None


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


def filter_skill_window(log_path: str, first: int, last: int, skill_filters: list[SkillFilter],
                        context: int = FILTER_CONTEXT_LINES) -> FilterResult:
    compiled = [(item, [(word, compile_keyword(word)) for word in item.keywords],
                 [compile_keyword(word) for word in item.exclusive]) for item in skill_filters]
    hit_lines = {item.skill_id: set() for item, _, _ in compiled}
    counts: dict[str, int] = {}
    sizes: dict[int, int] = {}
    with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
        for number, line in enumerate(handle, 1):
            if number < first:
                continue
            if number > last:
                break
            sizes[number] = len(line.encode("utf-8", "ignore")) + (0 if line.endswith("\n") else 1)
            for item, patterns, _ in compiled:
                found = False
                for keyword, pattern in patterns:
                    if pattern.search(line):
                        counts[f"{item.skill_id}:{keyword}"] = counts.get(f"{item.skill_id}:{keyword}", 0) + 1
                        found = True
                if found:
                    hit_lines[item.skill_id].add(number)

    candidates = {}
    for item, _, _ in compiled:
        candidates[item.skill_id] = {
            line_number
            for number in hit_lines[item.skill_id]
            for line_number in range(max(first, number - context), min(last, number + context) + 1)
        }
    wanted = set().union(*candidates.values()) if candidates else set()
    candidate_text = {}
    if wanted:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
            for number, line in enumerate(handle, 1):
                if number in wanted:
                    candidate_text[number] = line
                if number >= last:
                    break

    kept_by_skill = {}
    for item, _, excludes in compiled:
        kept_by_skill[item.skill_id] = {
            number for number in candidates[item.skill_id]
            if not any(pattern.search(candidate_text.get(number, "")) for pattern in excludes)
        }
    kept = sorted(set().union(*kept_by_skill.values()) if kept_by_skill else set())
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    kept_bytes = sum(sizes.get(number, 0) for number in kept)
    trace = [{
        "category_ids": list(item.category_ids),
        "skill_id": item.skill_id,
        "fingerprint": item.fingerprint,
        "keywords": list(item.keywords),
        "exclusive": list(item.exclusive),
        "matched_lines": len(hit_lines[item.skill_id]),
        "retained_lines": len(kept_by_skill[item.skill_id]),
    } for item, _, _ in compiled]
    matched = len(set().union(*hit_lines.values()) if hit_lines else set())
    return FilterResult(kept, last - first + 1, matched, ranked,
                        -(-kept_bytes // CHARS_PER_TOKEN), trace)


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
    skill_trace: tuple[dict, ...] = ()


Align = Callable[[str, str], "dict | None"]

NO_KEYWORDS_REASON = ("The log request has no mapped Skill keywords, so the log cannot be narrowed; "
                    "nothing was sent to the log analyzer.")


def has_keywords(search_hints) -> bool:
    return any(str(item).strip() for item in (search_hints or []))


def decide_log_scope(*, log_time_hint: str | None, customer_time: str | None,
                     log_path: str, align: Align, search_hints: list[str] | None = None,
                     skill_filters: list[SkillFilter] | None = None, max_tokens: int = MAX_EXCERPT_TOKENS,
                     minutes: int = WINDOW_MINUTES) -> ScopeDecision:
    """Can this log request be served from a window small enough to analyze? `align(raw, log_path)` places a
    reported time in the log's clock and says whether the log covers it ({"log": datetime, "inside": bool}).

    The window is centered on the time the customer wrote in the triggering comment: that is the moment the
    case is about, and it stays fixed from one round to the next. The Investigator's `log_time_hint` is only a
    fallback, used when the customer's time cannot be placed in this log (or the comment states none). With
    neither there is nothing to center on."""
    has_search_terms = (any(item.keywords for item in skill_filters) if skill_filters
                        else has_keywords(search_hints))
    if not has_search_terms:
        return ScopeDecision(False, NO_KEYWORDS_REASON)
    hint = (log_time_hint or "").strip()
    # Echo sometimes writes milliseconds after a colon ("17:02:54:147"); the time parser only knows ".147".
    hint = re.sub(r"(\d{1,2}:\d{2}:\d{2}):(\d{1,3})\b", r"\1.\2", hint)
    customer = str(customer_time or "").strip()
    attempts = []
    if customer:
        attempts.append((customer, "the time written in the triggering comment", True))
    if hint and hint != customer:
        attempts.append((hint, "the log time the Investigator named", False))
    if not attempts:
        return ScopeDecision(False, "No time to place in the log: the Investigator named none and the triggering "
                                    "comment states none. Nothing was sent to the log analyzer.",
                             customer_actionable=True)
    aligned, source, from_customer, failures = None, "", False, []
    for raw, label, is_customer in attempts:
        placed = align(raw, log_path)
        if placed and placed.get("inside"):
            aligned, from_customer = placed, is_customer
            source = label if not failures else f"{label}; the customer's time could not be used: {failures[0]}"
            break
        failures.append(f"\"{raw}\" ({label}) " + ("could not be placed in this log" if not placed
                                                      else "lies outside the time this log covers"))
    if aligned is None:
        return ScopeDecision(False, "The time " + "; the time ".join(failures) + ". "
                                    "Nothing was sent to the log analyzer.", customer_actionable=True)
    center = aligned["log"]
    count = count_window_lines(log_path, center, minutes)
    if count.lines is None:
        return ScopeDecision(False, "The log carries no absolute timestamps, so a time window cannot be sized. "
                                    "Nothing was sent to the log analyzer.")
    if count.lines == 0:
        return ScopeDecision(False, f"The log has no lines within ±{minutes} minutes of "
                                    f"{center:%H:%M:%S}" + ("" if aligned.get("clock_only") else f" on {center:%m/%d/%Y}")
                                    + ". Nothing was sent to the log analyzer.",
                             customer_actionable=from_customer)
    # Too big for the limit: reduce context before giving up; the selected Skill keywords remain fixed.
    result = context = None
    try:
        for context in dict.fromkeys((FILTER_CONTEXT_LINES, 1, 0)):
            result = (filter_skill_window(log_path, count.first_line, count.last_line, skill_filters, context)
                      if skill_filters else
                      filter_window(log_path, count.first_line, count.last_line, search_hints or [], context))
            if result.est_tokens <= max_tokens:
                break
    except OSError:
        return ScopeDecision(False, "The log could not be read to filter it. Nothing was sent to the log analyzer.")
    clock_only = bool(aligned.get("clock_only"))
    where = (f"±{minutes} min around {center:%H:%M:%S} (the log has no date, so only the time of day was matched)"
             if clock_only else f"±{minutes} min around {center:%m/%d/%Y %H:%M:%S}")
    top = ", ".join(f"{word} {number:,}" for word, number in result.per_keyword[:4])
    selected_by = (f"Skill keywords ({', '.join(item.skill_id for item in skill_filters)})" if skill_filters
                   else "keywords")
    if not result.kept:
        return ScopeDecision(False, f"No line of the {where} window ({count.lines:,} lines) contains any of the "
                                    f"{selected_by}. Nothing was sent to the log analyzer.",
                             time_window_lines=count.lines, matched=0)
    if result.est_tokens > max_tokens:
        return ScopeDecision(False, f"The keywords select {len(result.kept):,} lines (about {result.est_tokens:,} "
                                    f"tokens, even with no lines around each match) of the {where} window "
                                    f"({count.lines:,} lines), over the {max_tokens:,}-token limit (lines per "
                                    f"keyword: {top}). Nothing was sent to the log analyzer.",
                             window_lines=len(result.kept), est_tokens=result.est_tokens,
                             time_window_lines=count.lines, matched=result.matched)
    return ScopeDecision(True, f"Analyzing {len(result.kept):,} lines (about {result.est_tokens:,} tokens) selected "
                         f"by the {selected_by} from the {where} window of {count.lines:,} lines ({source}; "
                         f"lines per keyword: {top}; {context} line(s) kept around each match"
                         + (" after reducing it to fit the limit" if context != FILTER_CONTEXT_LINES else "")
                         + ").",
                         issue_time=center.strftime("%H:%M:%S" if clock_only else "%m/%d/%Y-%H:%M:%S"),
                         center_source=source,
                         window_lines=len(result.kept), est_tokens=result.est_tokens, keep=tuple(result.kept),
                         context_lines=context, time_window_lines=count.lines, matched=result.matched,
                         skill_trace=tuple(result.skill_trace or ()))


def decide_skill_scope(*, skill_filters: list[SkillFilter], log_path: str,
                       max_tokens: int = MAX_EXCERPT_TOKENS) -> ScopeDecision:
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as handle:
            line_count = sum(1 for _ in handle)
        if line_count == 0:
            return ScopeDecision(False, "The decoded log is empty; nothing was sent to the log analyzer.")
        result = context = None
        for context in dict.fromkeys((FILTER_CONTEXT_LINES, 1, 0)):
            result = filter_skill_window(log_path, 1, line_count, skill_filters, context)
            if result.est_tokens <= max_tokens:
                break
    except OSError:
        return ScopeDecision(False, "The log could not be read to filter it. Nothing was sent to the log analyzer.")
    if not result.kept:
        return ScopeDecision(False, "No line in the decoded log matched the selected Avatar Skill keywords; "
                                    "nothing was sent to the log analyzer.",
                             time_window_lines=line_count, matched=0)
    if result.est_tokens > max_tokens:
        return ScopeDecision(False, f"The selected Skill keywords retain {len(result.kept):,} lines "
                                    f"(about {result.est_tokens:,} tokens), over the {max_tokens:,}-token limit; "
                                    "nothing was sent to the log analyzer.",
                             window_lines=len(result.kept), est_tokens=result.est_tokens,
                             time_window_lines=line_count, matched=result.matched)
    skill_ids = ", ".join(item.skill_id for item in skill_filters)
    return ScopeDecision(True, f"Analyzing {len(result.kept):,} of {line_count:,} log lines selected by "
                               f"Skill keywords ({skill_ids}); {context} context line(s) kept around each match.",
                         window_lines=len(result.kept), est_tokens=result.est_tokens, keep=tuple(result.kept),
                         context_lines=context, time_window_lines=line_count, matched=result.matched,
                         skill_trace=tuple(result.skill_trace or ()))
