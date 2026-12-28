"""The case's real log, as the multi-agent investigation sees it.

Handsfree's analysis has already chosen an archive, extracted it, picked one capture and decoded it. This
module wraps that result as a LogSource so the investigation can reuse it instead of redoing any of it:

* the inventory (which captures exist, which attachments were uploaded, how many extra decodes are left)
  is shown to the Investigator, which may ask for a different capture of the SAME archive;
* the Evidence step filters the chosen capture with the selected runtime Avatar Skills and stores the file
    identity, filter audit trace and a short head, never the whole log;
* the Log Analyzer step runs the same Beacon agent Handsfree uses on the selected Skill subset and filtered
    excerpt, steered by the Investigator's objective. Cited lines are verified against the original file.

Nothing here talks to IPS or a model on its own: decoding and analysis are injected callables, so the
module is plain Python and testable without the application.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field, replace
from typing import Any, Callable

ARCHIVE_EXTS = (".zip", ".rar", ".7z")
PARSED_LOG_EXTS = (".log",)        # an attachment that is already a parsed (decoded) log: nothing to extract or decode
LOG_SOURCE_EXTS = ARCHIVE_EXTS + PARSED_LOG_EXTS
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


def parse_stamp(raw: Any):
    """A comment or upload stamp as naive UTC, like Handsfree's own parser (runner._parse_attachment_timestamp):
    IPS stamps carry no zone and mean UTC, while a stamp that does carry an offset is moved to UTC. Dropping
    the offset instead would order a 20:49+08:00 stamp after a 14:00 UTC upload that really came later."""
    from datetime import datetime, timezone
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%m/%d/%Y", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _upload_time(item: Any):
    """When an archive was uploaded (see parse_stamp), or None."""
    try:
        meta = item[2] if len(item) > 2 else None
        return parse_stamp(meta[0] if meta else "")
    except Exception:
        return None


SAME_COMMENT_WINDOW_S = 600     # an upload this close to the comment is taken to belong to it


def rank_archives(attachment_list: Any, trigger_time: Any = None, limit: int = MAX_ATTACHMENTS) -> list[dict]:
    """The case's archives in the order the investigation should try them, at most `limit`.

    With the time of the comment that triggered the investigation (a stamp or a datetime):
      tier 0  uploaded within 10 minutes of the comment: the log that comment brought, closest first;
      tier 1  uploaded later: the closest one after the comment first;
      tier 2  uploaded earlier: the closest one before the comment first;
      then archives with no readable upload time, in their original order.
    Without a usable trigger time: newest upload first, as before.
    Each row is {name, uploaded, delta_s, tier}: delta_s is the upload minus the comment in seconds
    (negative = uploaded before the comment), None when either time is unknown."""
    from datetime import datetime
    trigger = trigger_time if isinstance(trigger_time, datetime) else parse_stamp(trigger_time)
    items = [item for item in (attachment_list or [])
             if item and str(item[0]).lower().endswith(LOG_SOURCE_EXTS)]
    dated, undated = [], []
    for item in items:
        when = _upload_time(item)
        if when is None:
            undated.append(item)
            continue
        delta = int((when - trigger).total_seconds()) if trigger is not None else None
        if delta is None:
            tier, key = None, (0, -(when - datetime(1970, 1, 1)).total_seconds())      # newest first
        elif abs(delta) <= SAME_COMMENT_WINDOW_S:
            tier, key = 0, (0, abs(delta))
        elif delta > 0:
            tier, key = 1, (1, delta)
        else:
            tier, key = 2, (2, -delta)
        dated.append((key, item, when, delta, tier))
    dated.sort(key=lambda row: row[0])
    rows = []
    for _, item, when, delta, tier in dated:
        rows.append({"name": str(item[0]), "uploaded": when.strftime("%Y-%m-%d %H:%M"), "delta_s": delta,
                     "tier": tier})
    for item in undated:
        rows.append({"name": str(item[0]), "uploaded": "", "delta_s": None, "tier": None})
    return rows[:max(0, limit)]


def describe_distance(delta_s: int | None) -> str:
    """'67 s before the trigger comment' for a rank_archives delta, in words a reviewer can read."""
    if delta_s is None:
        return "its upload time or the comment time is unknown"
    seconds = abs(delta_s)
    if seconds == 0:
        return "uploaded at the same moment as the trigger comment"
    span = (f"{seconds} s" if seconds < 120 else f"{seconds // 60} min" if seconds < 7200
            else f"{seconds / 3600:.1f} h" if seconds < 172800 else f"{seconds / 86400:.1f} days")
    return f"uploaded {span} {'before' if delta_s < 0 else 'after'} the trigger comment"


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
    """The captures of one archive, the attachments uploaded to the case, and what may still be decoded.

    `attachments` is the ranked list of archives (see rank_archives). `formal_archive` is the one Handsfree's
    own analysis used; when the ranking prefers another one, ensure_ready() asks `archive_loader` to prepare
    that archive (download, extract, choose a capture, decode) and switches to it. Without a decoded log of
    its own (`captures` empty) a source needs the loader to be of any use."""

    def __init__(self, *, domain: str, captures: list[LogCapture], current_id: str,
                 attachments: list[dict], decode: Callable[[LogCapture], str] | None,
                 analyze: Callable[..., dict] | None, context: AnalysisContext,
                 extra_decode_budget: int = EXTRA_DECODE_BUDGET, formal_archive: str = "",
                 archive_loader: Callable[..., dict] | None = None,
                 align: Callable[[str, str], "dict | None"] | None = None):
        if domain not in {"wifi", "bt"}:
            raise ValueError("log domain must be wifi or bt")
        ids = [capture.capture_id for capture in captures]
        if len(ids) != len(set(ids)):
            raise ValueError("captures need unique IDs")
        if captures and current_id not in ids:
            raise ValueError("captures must include the current one")
        if not captures and archive_loader is None:
            raise ValueError("a source without a decoded capture needs a way to prepare one")
        self.domain = domain
        self.captures = list(captures)
        self.current_id = current_id if captures else ""
        self.attachments = list(attachments)[:MAX_ATTACHMENTS]
        self.context = context
        self.formal_archive = formal_archive
        self.active_archive = formal_archive
        self.selection_note = ""
        self._archive_loader = archive_loader
        self._ready = False
        self._decode = decode
        self._analyze = analyze
        self.extra_decode_budget = max(0, extra_decode_budget)
        self.extra_decodes_used = 0
        self._facts: dict[str, FileFacts] = {}
        self._align = align
        self._time_selection: tuple[bool, str] | None = None
        self.pinned_archive = ""
        self.restricted = False          # restrict(): only the listed archives may be checked, never the formal one
        # What Handsfree itself decoded, kept so a later archive choice can come back to it.
        self._formal_captures, self._formal_current = list(self.captures), self.current_id

    # ------------------------------------------------------- which archive
    def _adopt_loaded(self, name: str, loaded: dict) -> bool:
        """Switch to the archive `archive_loader` prepared. False (nothing changed) when it prepared none."""
        rows, log_path = loaded.get("captures") or [], str(loaded.get("log_path") or "")
        if not (rows and log_path and os.path.exists(log_path)):
            return False
        etl_path = str(loaded.get("etl_path") or "")
        current = (str(loaded.get("current") or "")
                   or os.path.basename(os.path.dirname(etl_path)) or os.path.basename(etl_path))
        captures = [LogCapture(capture_id=str(row["folder"]), etl_path=str(row["etl_path"]),
                               kind=str(row.get("kind") or self.domain), stamp=str(row.get("stamp") or ""),
                               yb_code=str(row.get("yb_code") or ""),
                               log_path=log_path if row["folder"] == current else "")
                    for row in rows if row.get("folder") and row.get("etl_path")]
        if current and current not in {item.capture_id for item in captures}:
            captures.insert(0, LogCapture(capture_id=current, etl_path=etl_path, kind=self.domain,
                                          log_path=log_path))
        self.captures, self.current_id = captures, current
        self.active_archive = name
        self.extra_decodes_used = 0
        self.context = replace(self.context, issue_time="")     # the old issue time belongs to the old archive
        self._facts.clear()
        return True

    def _restore_formal(self) -> None:
        self.captures, self.current_id = list(self._formal_captures), self._formal_current
        self.active_archive = self.formal_archive
        self.extra_decodes_used = 0
        self._facts.clear()

    def prefer(self, name: str, *, pinned: bool) -> None:
        """Put `name` first among the archives. With `pinned` it is also the only one the customer's time is
        checked against: a request tied to that archive must not be answered from another one."""
        rows = [row for row in self.attachments if row["name"] == name]
        row = rows[0] if rows else {"name": name, "uploaded": "", "delta_s": None, "tier": None}
        self.attachments = [row] + [item for item in self.attachments if item["name"] != name]
        if pinned:
            self.pinned_archive = name
        self._time_selection = None

    def restrict(self, names) -> None:
        """Only `names` may be checked for the customer's time, in the ranking's order (an archive the ranking cut
        off is added at the end). A request tied to no log by name or order: the new uploads and the logs earlier
        runs used. With no names nothing is checked and the customer is asked."""
        allowed = list(dict.fromkeys(names))
        ranked = [row for row in self.attachments if row["name"] in allowed]
        seen = {row["name"] for row in ranked}
        self.attachments = ranked + [{"name": name, "uploaded": "", "delta_s": None, "tier": None}
                                     for name in allowed if name not in seen]
        self.restricted = True
        self._time_selection = None

    def _loaded_path(self, name: str, customer_time: str) -> str:
        """The decoded log of archive `name` for `customer_time`, without switching to it; '' when none."""
        if name == self.formal_archive and self._formal_captures:
            capture = next((item for item in self._formal_captures if item.capture_id == self._formal_current), None)
            return capture.log_path if capture is not None and capture.decoded() else ""
        if self._archive_loader is None:
            return ""
        try:
            path = str((self._archive_loader(name, customer_time) or {}).get("log_path") or "")
        except Exception:
            return ""
        return path if path and os.path.exists(path) else ""

    def align_time(self, raw: str, log_path: str) -> "dict | None":
        """A reported time placed in the log's clock ({"log": datetime, "inside": bool}), or None."""
        if self._align is None:
            return None
        try:
            return self._align(raw, log_path)
        except Exception:
            return None

    def _covers(self, customer_time: str, capture: LogCapture | None) -> bool:
        if capture is None or not capture.decoded():
            return False
        aligned = self.align_time(customer_time, capture.log_path)
        return bool(aligned and aligned.get("inside"))

    def select_archive_for_time(self, customer_time: str, *, max_tries: int = 4) -> tuple[bool, str]:
        """Settle which archive and capture the investigation reads when the customer's time is what locates
        the log: the ranked archives (see rank_archives) are tried in order, at most `max_tries`, and the
        first whose log covers the time wins. Within an archive the capture the loader chose for that time is
        checked first, then its other captures while the extra-decode allowance lasts. Each archive that is
        not the one Handsfree already analyzed costs a download and a decode. Returns (found, account); on
        failure the account says what was tried. Called once per case; a second call returns the first result."""
        if self._time_selection is not None:
            return self._time_selection
        self._ready = True
        tried: list[str] = []
        candidates = ([self.pinned_archive] if self.pinned_archive
                      else [row["name"] for row in self.attachments[:max_tries]])
        candidates = candidates[:max_tries]
        if self.formal_archive and not candidates and self._formal_captures and not self.restricted:
            candidates = [self.formal_archive]
        for index, name in enumerate(candidates):
            if name == self.formal_archive and self._formal_captures:
                self._restore_formal()
            elif self._archive_loader is not None:
                try:
                    loaded = self._archive_loader(name, customer_time) or {}
                except Exception as error:
                    loaded = {"error": type(error).__name__}
                if not self._adopt_loaded(name, loaded):
                    tried.append(f"{name}: could not be prepared ({str(loaded.get('error') or 'no log')[:100]})")
                    continue
            else:
                continue
            if self._covers(customer_time, self.capture(None)):
                self.selection_note = (f"Using archive {name}: its log covers the time the customer gave "
                                       f"({customer_time}).") + self._also_covering(customer_time,
                                                                                    candidates[index + 1:])
                self._time_selection = (True, self.selection_note)
                return self._time_selection
            found = False
            for other in [item for item in self.captures if item.capture_id != self.current_id]:
                target, _why = self.prepare(other.capture_id)
                if target is not None and self._covers(customer_time, target):
                    self.current_id, found = target.capture_id, True
                    break
            if found:
                self.selection_note = (f"Using archive {name}, capture {self.current_id}: its log covers the time "
                                       f"the customer gave ({customer_time}).") + self._also_covering(
                                           customer_time, candidates[index + 1:])
                self._time_selection = (True, self.selection_note)
                return self._time_selection
            capture = self.capture(None)
            span = log_span(capture.log_path) if capture is not None and capture.decoded() else ""
            tried.append(f"{name}: its log{f' ({span})' if span else ''} does not cover {customer_time}")
        self.selection_note = (f"No archive of this case holds a log covering the time the customer gave "
                               f"({customer_time}); tried {len(tried)}: " + "; ".join(tried) if tried else
                               "No new log and no log used earlier is left to check the time the customer gave."
                               if self.restricted else
                               "No archive of this case could be prepared to check the time the customer gave.")
        self._time_selection = (False, self.selection_note)
        return self._time_selection
    def _also_covering(self, customer_time: str, others: list[str]) -> str:
        """' X also covers this time; ...' for the other candidates whose log covers it too (a pinned archive has
        none). Only for a restricted source (a batch request checked by its time); each costs the loader's download
        and decode, at most max_tries - 1 of them."""
        if self.pinned_archive or not self.restricted:
            return ""
        hits = []
        for other in others:
            path = self._loaded_path(other, customer_time)
            aligned = self.align_time(customer_time, path) if path else None
            if aligned and aligned.get("inside"):
                hits.append(other)
        return (f" {', '.join(hits)} also cover{'s' if len(hits) == 1 else ''} this time; the one uploaded closest "
                "to the comment is used." if hits else "")

    def ensure_ready(self) -> str:
        """Settle which archive the investigation reads, once. The ranking's first archive wins; it costs a
        download and a decode only when it is not the archive Handsfree already analyzed. A failure never
        loses the Handsfree log: it stays in use and the note says why the preferred one was not. Returns a
        one-line account of the choice for the record."""
        if self._ready:
            return self.selection_note
        self._ready = True
        wanted = self.attachments[0] if self.attachments else None
        have = bool(self.captures)
        if wanted is None or wanted["name"] == self.formal_archive or self._archive_loader is None:
            self.selection_note = (
                ("Using the archive Handsfree analyzed: " + self.formal_archive + "." if self.formal_archive
                 else "Using the log Handsfree decoded.") if have else "No decoded log is available for this case.")
            return self.selection_note
        reason = describe_distance(wanted.get("delta_s"))
        try:
            loaded = self._archive_loader(wanted["name"]) or {}
        except Exception as error:
            loaded = {"error": type(error).__name__}
        if self._adopt_loaded(wanted["name"], loaded):
            was = f" instead of {self.formal_archive}" if self.formal_archive else ""
            self.selection_note = (f"Using archive {wanted['name']}{was}: it was {reason}. "
                                   "The issue time Handsfree found belongs to the other archive, so it is not "
                                   "used to place the analysis.")
        else:
            why = str(loaded.get("error") or "no log could be prepared")[:200]
            self.selection_note = (f"Archive {wanted['name']} ({reason}) could not be prepared: {why}. " +
                                   (f"Keeping the archive Handsfree analyzed: {self.formal_archive}." if have
                                    else "No decoded log is available for this case."))
        return self.selection_note

    # -------------------------------------------------------------- lookup
    def capture(self, capture_id: str | None) -> LogCapture | None:
        wanted = capture_id or self.current_id
        return next((item for item in self.captures if item.capture_id == wanted), None)

    def inventory(self) -> dict:
        """Shown to the Investigator. Other archives are listed by name only: switching to one is not offered."""
        return {
            "archive_in_use": self.active_archive,
            "current_capture": self.current_id,
            "captures": [item.summary() for item in self.captures],
            "other_archives_by_name_only": [
                {"name": row["name"], "uploaded": row["uploaded"],
                 "in_use": row["name"] == self.active_archive,
                 **({"relative_to_trigger_comment": describe_distance(row["delta_s"])}
                    if row.get("delta_s") is not None else {})}
                for row in self.attachments],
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
    def run_analysis(self, capture: LogCapture, objective: str, *, client=None, time_hint: str = "",
                     log_path: str = "", step_callback=None, allowed_skills: dict | None = None) -> dict:
        """`log_path` replaces the capture's file when the analyzer should read a filtered excerpt."""
        if self._analyze is None:
            raise RuntimeError("no log analyzer is attached to this source")
        return self._analyze(log_path=log_path or capture.log_path, domain=self.domain, objective=objective,
                             issue_time=time_hint or self.context.issue_time, context=self.context,
                             allowed_skills=allowed_skills,
                             client=client, **({"step_callback": step_callback} if step_callback else {}))


def log_span(log_path: str) -> str:
    """'from <first> to <last>' of a decoded log, 'a time of day only' for a log with no dates, '' when unknown."""
    try:
        from utils.issue_time_utils import read_log_time_range
        first, last = read_log_time_range(log_path)
    except Exception:
        return ""
    if first is None or last is None:
        return "its lines carry a time of day only"
    return f"from {first:%Y-%m-%d %H:%M:%S} to {last:%Y-%m-%d %H:%M:%S}"


def build_log_source(snapshot: dict, *, decode: Callable[[LogCapture], str] | None,
                     analyze: Callable[..., dict] | None, trigger_time: Any = None,
                     archive_loader: Callable[..., dict] | None = None,
                     align: Callable[[str, str], "dict | None"] | None = None) -> LogSource | None:
    """From the plain snapshot the runner takes when its own analysis ends. `trigger_time` is the time of the
    comment that started the investigation; the archives are ranked against it. None when there is no log to
    work with: Handsfree decoded none and no other archive could be prepared (it asked the customer for logs,
    failed to decode, or the case was a question)."""
    log_path = str(snapshot.get("log_path") or "")
    ranking = rank_archives(snapshot.get("attachment_list"), trigger_time)
    formal_archive = str(snapshot.get("formal_archive") or "")
    has_formal_log = bool(log_path) and os.path.exists(log_path)
    if not has_formal_log and not (archive_loader and ranking):
        return None
    domain = "bt" if snapshot.get("domain") == "bt" else "wifi"
    etl_path = str(snapshot.get("etl_path") or "")
    current_folder = os.path.basename(os.path.dirname(etl_path)) or os.path.basename(etl_path)
    captures: list[LogCapture] = []
    seen: set[str] = set()
    for row in (snapshot.get("captures") or []) if has_formal_log else []:
        folder = str(row.get("folder") or "")
        path = str(row.get("etl_path") or "")
        if not folder or folder in seen or not path:
            continue
        seen.add(folder)
        captures.append(LogCapture(capture_id=folder, etl_path=path, kind=str(row.get("kind") or "wifi"),
                                   stamp=str(row.get("stamp") or ""), yb_code=str(row.get("yb_code") or ""),
                                   log_path=log_path if folder == current_folder else ""))
    if has_formal_log and current_folder not in seen:        # the chosen capture is always selectable
        captures.insert(0, LogCapture(capture_id=current_folder, etl_path=etl_path, kind=domain,
                                      log_path=log_path))
    context = AnalysisContext(
        case_nbr=str(snapshot.get("case_nbr") or ""), subject=str(snapshot.get("subject") or ""),
        description=str(snapshot.get("clean_description") or snapshot.get("description") or ""),
        issue_type=str(snapshot.get("issue_type") or ""),
        attachment_time=str(snapshot.get("attachment_time") or ""),
        issue_time=str((snapshot.get("issue_times") or [""])[0] or ""),
        env_detail=dict(snapshot.get("env_detail") or {}))
    return LogSource(domain=domain, captures=captures, current_id=current_folder, attachments=ranking,
                     decode=decode, analyze=analyze, context=context,
                     formal_archive=formal_archive if has_formal_log else "", archive_loader=archive_loader,
                     align=align)
