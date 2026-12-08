"""The case's real log, as the multi-agent investigation sees it.

Handsfree's analysis has already chosen an archive, extracted it, picked one capture and decoded it. This
module wraps that result as a LogSource so the investigation can reuse it instead of redoing any of it:

* the inventory (which captures exist, which attachments were uploaded, how many extra decodes are left)
  is shown to the Investigator, which may ask for a different capture of the SAME archive;
* the Evidence step turns the chosen capture into an evidence record (a file identity plus a short head,
  never the whole log);
* the Log Analyzer step runs the same Beacon agent Handsfree uses on the full decoded file, steered by the
  Investigator's objective.

Nothing here talks to IPS or a model on its own: decoding and analysis are injected callables, so the
module is plain Python and testable without the application.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Any, Callable

ARCHIVE_EXTS = (".zip", ".rar", ".7z")
MAX_ATTACHMENTS = 5
HEAD_LINES = 40
HEAD_CHARS = 3000
EXTRA_DECODE_BUDGET = 1


@dataclass
class LogCapture:
    capture_id: str                 # the capture folder's name: stable and unique within the archive
    etl_path: str
    kind: str = "wifi"              # wifi | ddd | bt
    stamp: str = ""                 # the capture clock, as written in the folder name
    yb_code: str = ""               # a nonzero error token in the folder name, when there is one
    log_path: str = ""              # the decoded log; empty until it was decoded

    def decoded(self) -> bool:
        return bool(self.log_path) and os.path.exists(self.log_path)

    def summary(self) -> dict:
        return {"capture_id": self.capture_id, "kind": self.kind, "stamp": self.stamp,
                "error_token": self.yb_code, "decoded": self.decoded()}


def _upload_time(item: Any):
    from datetime import datetime
    try:
        meta = item[2] if len(item) > 2 else None
        raw = str(meta[0]) if meta else ""
    except Exception:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%m/%d/%Y", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def newest_attachments(attachment_list: Any, limit: int = MAX_ATTACHMENTS) -> list[dict]:
    """The `limit` archives uploaded most recently, newest first. Archives with no readable upload time
    come after every dated one, in their original order. Each row is {name, uploaded}."""
    items = [item for item in (attachment_list or [])
             if item and str(item[0]).lower().endswith(ARCHIVE_EXTS)]
    dated = [(item, when) for item in items if (when := _upload_time(item)) is not None]
    undated = [item for item in items if _upload_time(item) is None]
    dated.sort(key=lambda pair: pair[1], reverse=True)
    ordered = [item for item, _ in dated] + undated
    rows = []
    for item in ordered[:max(0, limit)]:
        when = _upload_time(item)
        rows.append({"name": str(item[0]), "uploaded": when.strftime("%Y-%m-%d %H:%M") if when else ""})
    return rows


@dataclass(frozen=True)
class FileFacts:
    sha256: str
    size: int
    lines: int
    head: str


def file_facts(path: str) -> FileFacts:
    """Identity of a decoded log: content hash, size, line count and a short head. Read in blocks, so a
    log of hundreds of megabytes is never held in memory."""
    digest = hashlib.sha256()
    size = lines = 0
    last = b""
    head: list[str] = []
    head_chars = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
            lines += block.count(b"\n")
            last = block[-1:]
    if size and last != b"\n":
        lines += 1
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if len(head) >= HEAD_LINES or head_chars >= HEAD_CHARS:
                break
            head.append(line.rstrip("\r\n"))
            head_chars += len(line)
    return FileFacts(digest.hexdigest(), size, lines, "\n".join(head)[:HEAD_CHARS])


def read_lines(path: str, numbers: set[int]) -> dict[int, str]:
    """Only the requested 1-based lines of a (possibly very large) file, in one pass."""
    wanted = {n for n in numbers if isinstance(n, int) and n >= 1}
    found: dict[int, str] = {}
    if not wanted:
        return found
    last = max(wanted)
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if number in wanted:
                found[number] = line.rstrip("\r\n")
            if number >= last:
                break
    return found


@dataclass
class AnalysisContext:
    """What the Beacon agent is told besides the objective: the same background Handsfree gives it."""
    case_nbr: str = ""
    subject: str = ""
    description: str = ""
    issue_type: str = ""
    attachment_time: str = ""
    issue_time: str = ""
    env_detail: dict = field(default_factory=dict)


class LogSource:
    """The captures of one archive, the attachments uploaded to the case, and what may still be decoded."""

    def __init__(self, *, domain: str, captures: list[LogCapture], current_id: str,
                 attachments: list[dict], decode: Callable[[LogCapture], str] | None,
                 analyze: Callable[..., dict] | None, context: AnalysisContext,
                 extra_decode_budget: int = EXTRA_DECODE_BUDGET):
        if domain not in {"wifi", "bt"}:
            raise ValueError("log domain must be wifi or bt")
        ids = [capture.capture_id for capture in captures]
        if len(ids) != len(set(ids)) or current_id not in ids:
            raise ValueError("captures need unique IDs and must include the current one")
        self.domain = domain
        self.captures = list(captures)
        self.current_id = current_id
        self.attachments = list(attachments)[:MAX_ATTACHMENTS]
        self.context = context
        self._decode = decode
        self._analyze = analyze
        self.extra_decode_budget = max(0, extra_decode_budget)
        self.extra_decodes_used = 0
        self._facts: dict[str, FileFacts] = {}

    # -------------------------------------------------------------- lookup
    def capture(self, capture_id: str | None) -> LogCapture | None:
        wanted = capture_id or self.current_id
        return next((item for item in self.captures if item.capture_id == wanted), None)

    def inventory(self) -> dict:
        """Shown to the Investigator. Other archives are listed by name only: switching to one is not offered."""
        return {
            "current_capture": self.current_id,
            "captures": [item.summary() for item in self.captures],
            "other_archives_by_name_only": list(self.attachments),
            "extra_decodes_left": max(0, self.extra_decode_budget - self.extra_decodes_used),
        }

    def other_captures_text(self, exclude: str = "") -> str:
        names = [item.capture_id for item in self.captures if item.capture_id != exclude]
        return ", ".join(names) if names else "none"

    # ------------------------------------------------------------- prepare
    def prepare(self, capture_id: str | None) -> tuple[LogCapture | None, str]:
        """The capture to analyze, decoded; or (None, why not). A capture that is already decoded is free;
        decoding another one spends the case's extra-decode budget."""
        target = self.capture(capture_id)
        if target is None:
            return None, "That capture is not in this archive."
        if target.decoded():
            return target, ""
        if self.extra_decodes_used >= self.extra_decode_budget or self._decode is None:
            return None, ("The extra-decode allowance for this case is used up, so capture "
                          f"{target.capture_id} cannot be decoded.")
        try:
            path = self._decode(target) or ""
        except Exception:
            path = ""
        self.extra_decodes_used += 1               # a failed attempt costs the same time
        if not path or not os.path.exists(path):
            return None, f"Decoding capture {target.capture_id} did not produce a log."
        target.log_path = path
        return target, ""

    def facts(self, capture: LogCapture) -> FileFacts:
        key = f"{capture.log_path}|{os.path.getmtime(capture.log_path)}|{os.path.getsize(capture.log_path)}"
        if key not in self._facts:
            self._facts[key] = file_facts(capture.log_path)
        return self._facts[key]

    # ------------------------------------------------------------- analyze
    def run_analysis(self, capture: LogCapture, objective: str, *, client=None, time_hint: str = "") -> dict:
        if self._analyze is None:
            raise RuntimeError("no log analyzer is attached to this source")
        return self._analyze(log_path=capture.log_path, domain=self.domain, objective=objective,
                             issue_time=time_hint or self.context.issue_time, context=self.context,
                             client=client)


def build_log_source(snapshot: dict, *, decode: Callable[[LogCapture], str] | None,
                     analyze: Callable[..., dict] | None) -> LogSource | None:
    """From the plain snapshot the runner takes when its own analysis ends. None when that analysis
    produced no decoded log (it asked the customer for logs, failed to decode, or was a question)."""
    log_path = str(snapshot.get("log_path") or "")
    if not log_path or not os.path.exists(log_path):
        return None
    domain = "bt" if snapshot.get("domain") == "bt" else "wifi"
    etl_path = str(snapshot.get("etl_path") or "")
    current_folder = os.path.basename(os.path.dirname(etl_path)) or os.path.basename(etl_path)
    captures: list[LogCapture] = []
    seen: set[str] = set()
    for row in snapshot.get("captures") or []:
        folder = str(row.get("folder") or "")
        path = str(row.get("etl_path") or "")
        if not folder or folder in seen or not path:
            continue
        seen.add(folder)
        captures.append(LogCapture(capture_id=folder, etl_path=path, kind=str(row.get("kind") or "wifi"),
                                   stamp=str(row.get("stamp") or ""), yb_code=str(row.get("yb_code") or ""),
                                   log_path=log_path if folder == current_folder else ""))
    if current_folder not in seen:                           # the chosen capture is always selectable
        captures.insert(0, LogCapture(capture_id=current_folder, etl_path=etl_path, kind=domain,
                                      log_path=log_path))
    context = AnalysisContext(
        case_nbr=str(snapshot.get("case_nbr") or ""), subject=str(snapshot.get("subject") or ""),
        description=str(snapshot.get("clean_description") or snapshot.get("description") or ""),
        issue_type=str(snapshot.get("issue_type") or ""),
        attachment_time=str(snapshot.get("attachment_time") or ""),
        issue_time=str((snapshot.get("issue_times") or [""])[0] or ""),
        env_detail=dict(snapshot.get("env_detail") or {}))
    return LogSource(domain=domain, captures=captures, current_id=current_folder,
                     attachments=newest_attachments(snapshot.get("attachment_list")),
                     decode=decode, analyze=analyze, context=context)
