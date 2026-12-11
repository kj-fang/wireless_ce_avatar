"""The `read_log_lines` tool: unfiltered lines of the current log, addressed by source line number.

The analysis tools of the chatbot agents work on skill-filtered evidence: `fetch_filtered_logs` returns the
lines a skill selects and `query_log_detail` searches only what was already assembled. That is right for
Handsfree's own analysis, but a directed investigation sometimes needs the text *around a known line* or the
very end of the capture, which no skill filter returns. This tool reads them straight from the file.

It is offered only to an agent whose policy sets `raw_line_reader` (the multi-agent investigation turns it
on); every other profile keeps exactly the menu it always had. Lines the agent reads are also recorded as
candidate evidence rows, so the report's `key_log_rows` can cite them and the caller can verify each one
against the file.

Limits (an agent must not be able to read a log without end):
  * one call returns at most MAX_LINES lines, each shown cut to MAX_SHOWN_CHARS characters;
  * one agent (= one directed analysis) may be sent at most MAX_TOTAL_LINES distinct lines in all; a request
    that would go past that is cut at the allowance, and once it is gone the tool says so and returns nothing;
  * lines that were already sent are not sent again and cost nothing, so repeating a request is harmless
    but useless.
The step limit of the agent loop (and its forced conclusion in the last steps) bounds the number of calls.
"""
from __future__ import annotations

import os
from typing import Optional

TOOL_NAME = "read_log_lines"
MAX_LINES = 200          # lines returned by one call
MAX_TOTAL_LINES = 600    # distinct lines one agent may be sent in all
MAX_SHOWN_CHARS = 400    # a longer line is cut in what the model reads, not in what is recorded
MAX_ROWS_KEPT = 120      # candidate evidence rows kept per analysis turn
BUCKET = "raw_log_lines"


def schema(agent) -> dict:
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Read consecutive RAW lines of the log by source line number, with no skill filtering. Pass "
                "from_line (and optionally to_line) for a range, or tail_lines for the end of the log. At most "
                f"{MAX_LINES} lines per call and {MAX_TOTAL_LINES} distinct lines in the whole analysis; lines "
                "already read are not sent again. Use it when the objective needs the unfiltered text around a "
                "known line, or the very end of the capture; use fetch_filtered_logs for general analysis. "
                "Lines you read can be cited in the final report."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "from_line": {"type": "integer", "description": "First source line to read (1-based)."},
                    "to_line": {"type": "integer", "description": "Last source line to read (inclusive)."},
                    "tail_lines": {"type": "integer", "description": "Read the last N lines of the log instead."},
                },
                "required": [],
            },
        },
    }


def _total_lines(agent, path: str) -> int:
    key = (path, os.path.getmtime(path), os.path.getsize(path))
    cached = getattr(agent, "_raw_line_total", None)
    if cached and cached[0] == key:
        return cached[1]
    total, last = 0, b""
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            total += block.count(b"\n")
            last = block[-1:]
    if last and last != b"\n":
        total += 1
    agent._raw_line_total = (key, total)
    return total


def _read_range(path: str, start: int, end: int) -> dict[int, str]:
    rows: dict[int, str] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if number >= start:
                rows[number] = line.rstrip("\r\n")
            if number >= end:
                break
    return rows


def _whole(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _served(agent, path: str) -> set[int]:
    """The line numbers this agent has been sent so far. Kept per agent and per log file."""
    state = getattr(agent, "_raw_reader_served", None)
    if state is None or state[0] != path:
        state = (path, set())
        agent._raw_reader_served = state
    return state[1]


def _remember(agent, rows: dict[int, str]) -> None:
    """Keep what was read as candidate evidence rows for this turn's report (see key_log_rows)."""
    row_store = getattr(agent, "_turn_skill_log_rows", None)
    line_store = getattr(agent, "_turn_skill_log_lines", None)
    if row_store is None:
        agent._turn_skill_log_rows = row_store = {}
    if line_store is None:
        agent._turn_skill_log_lines = line_store = {}
    bucket = row_store.setdefault(BUCKET, [])
    known = {row["lineNumber"] for row in bucket}
    for number in sorted(rows):
        if len(bucket) >= MAX_ROWS_KEPT:
            break
        if number not in known:
            bucket.append({"lineNumber": number, "text": rows[number]})
    bucket.sort(key=lambda row: row["lineNumber"])
    line_store[BUCKET] = [row["text"] + "\n" for row in bucket]


def run(agent, args: dict) -> str:
    path = str(getattr(agent, "current_log_path", "") or "")
    if not path or not os.path.exists(path):
        return "Error: no log file is available to read."
    total = _total_lines(agent, path)
    if total == 0:
        return "The log is empty."
    tail, first, last = _whole(args.get("tail_lines")), _whole(args.get("from_line")), _whole(args.get("to_line"))
    if tail is not None:
        count = max(1, min(tail, MAX_LINES))
        start, end = max(1, total - count + 1), total
    elif first is not None:
        start = max(1, min(first, total))
        end = min(total, last if last is not None else start + MAX_LINES - 1, start + MAX_LINES - 1)
        if end < start:
            return f"Error: to_line must not be before from_line ({start}). The log has {total:,} lines."
    else:
        return f"Error: give tail_lines, or from_line (and optionally to_line). The log has {total:,} lines."

    served = _served(agent, path)
    left = MAX_TOTAL_LINES - len(served)
    new = [number for number in range(start, end + 1) if number not in served]
    if not new:
        return (f"Lines {start:,}-{end:,} were already read in this analysis; they are not sent again and cost "
                f"nothing. {left} of {MAX_TOTAL_LINES} unfiltered lines are left.")
    if left <= 0:
        return (f"The allowance of {MAX_TOTAL_LINES} unfiltered lines for this analysis is used up. Conclude from "
                "what you have read and do not ask for more raw lines.")

    rows = _read_range(path, start, end)
    shown: dict[int, str] = {}
    sent_new = 0
    cut_at = 0
    for number, text in rows.items():
        if number not in served:
            if sent_new >= left:
                cut_at = number
                break
            sent_new += 1
        shown[number] = text
    served.update(number for number in shown)
    _remember(agent, shown)
    left_after = MAX_TOTAL_LINES - len(served)
    last_shown = max(shown) if shown else start
    body = "\n".join(f"L{number}\t{text[:MAX_SHOWN_CHARS]}" for number, text in shown.items())
    head = (f"Raw log (no skill filter), source lines {start:,}-{last_shown:,} of {total:,} "
            f"({left_after} of {MAX_TOTAL_LINES} unfiltered lines left):")
    note = (f"\n[Stopped before line {cut_at:,}: the allowance of {MAX_TOTAL_LINES} unfiltered lines for this "
            "analysis is used up. Conclude from what you have read.]") if cut_at else ""
    return f"{head}\n{body}{note}"
