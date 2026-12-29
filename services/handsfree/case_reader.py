"""
LLM case-history reader.

Reads the IPS case the way an engineer does: Issue Description first, then
every comment in chronological order (later comments supersede earlier ones
— OEMs frequently post updated repro times and fresh log uploads in
comments). Produces:

  * the CURRENT issue statement (clean, single paragraph),
  * the issue time(s) the analysis should anchor on,
  * which attachment most likely contains the driver log covering that time.

Output feeds the runner: chosen attachment → pick_zip; issue_times →
pick_etl + agent prompts.

Screenshots: a picture in a comment reaches this reader as a text row
("[Images embedded in the comment of ...] 1) ..."), written by a separate
vision call (comment_images). With the setting "reader_sees_images" the
reader is also given the pictures themselves, each placed right under the
row that describes it, so it reads them with the whole case in view.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

# Caps so a comment-heavy case can't blow the prompt.
_MAX_COMMENTS = 30
_MAX_COMMENT_CHARS = 1200
_MAX_ATTACHMENTS = 25
_MAX_DESC_CHARS = 4000

READER_PROMPT = """\
You are an Intel {product} support engineer reviewing an IPS case before log
analysis. Read the ISSUE DESCRIPTION first, then the COMMENTS strictly in
time order — later comments often supersede the original description (new
repro, corrected time, newer log upload).

Your tasks:
 1. State the CURRENT issue under investigation in one clean paragraph
    (the latest understanding, not necessarily the original description).
 2. Identify the issue occurrence time(s) to anchor log analysis on.
    - Prefer the most recent explicitly reported failure time.
    - Copy times EXACTLY as written in the case (do not convert timezones
      or reformat); include the date when stated.
    - ONLY a time stated to the minute qualifies (a clock time such as
      12:14 or 13-54-47, with its date). A bare date ("June 2nd",
      "2026-09-04"), "yesterday", "this morning" or a log upload date is
      NOT an issue time — leave such entries out. When nothing qualifies,
      return an empty list and report "issue_time" as missing.
    - Up to 3 times, most relevant first.
 3. Choose which ONE attachment most likely contains the driver log that
    covers the issue time. Judge by: the comment that mentions the upload,
    upload timestamp vs issue time (log must be captured AT/AFTER the
    issue), filename hints (date stamps, "log", "trace", platform names),
    and the attachment subtitle. Prefer .zip driver-log captures over
    screenshots/documents.
 4. Assess whether the case gives an engineer enough to analyze, judged
    over the description, all comments AND the ENVIRONMENT DETAILS form
    together (a later comment or a filled form field can fill a gap in the
    description — a filled "Steps to reproduce" form field means repro steps
    are NOT missing; form dates such as "HDD Lock" or "Found In Build" are
    context, not the issue occurrence time). CAUTION: the "Assert Error"
    form field is customer-filled from Windows Event Viewer — its value is
    NOT a driver/firmware assert code; never treat it as one. Report what
    is missing or too vague:
    - "issue_description": no understandable statement of what fails /
      expected vs actual behavior.
    - "issue_time": no failure date/time stated anywhere.
    - "repro_steps": no reproduction steps and no frequency information.
    Report ONLY genuinely missing/unclear items — an item that is stated
    anywhere, even briefly, is NOT missing.
 5. Classify the issue into exactly ONE debugging domain from this list
    (name must match verbatim; use "Others" when nothing fits):
{domains_block}
    When the chosen domain has sub-categories, also pick the ONE
    "issue_subcategory" that fits best (empty string for other domains):
{subcats_block}
 6. From the LATEST state of the thread, state the NEXT ACTION on the case
    in one sentence and who owns it. Comment authors tagged [Partner],
    [Customer], [Partner - ...] are the customer side; [Agent] and [FAE]
    are Intel (the case owner).
    - "action_owner": "intel" when Intel must act next (e.g. the customer
      has provided the requested logs/information or asked a question that
      is still unanswered); "customer" ONLY when an Intel comment in the
      thread already asked the customer for something (logs, repro, time,
      a test) and nothing came back yet; "unknown" when the thread does
      not tell. If logs or information are missing but no Intel comment
      has asked for them, the owner is "intel" — Intel's next action is
      to request them. Comments starting with "[AI-Avatar" are automated
      Intel notes, not requests to the customer.
    - "next_action": e.g. "Intel to analyze the WRT log uploaded in
      comment #4 for the 10:17 failure" or "Customer to provide the
      failure time and WRT logs Intel asked for in comment #2".
 7. State the Intel {product} DRIVER VERSION the reported failure was observed
    on, as stated most recently in the thread or the form (a newer driver
    the customer already tested and still failed on supersedes the original
    "Found In Build"; a driver the customer tested WITHOUT the failure is
    not it). Copy it as x.y.z.w (e.g. 23.150.0.4); "" when none is stated.
    Never invent one.{driver_hint}
 8. State the LAST-KNOWN-GOOD Intel {product} DRIVER VERSION: the most recent
    driver on which the customer states the issue did NOT reproduce (a
    passing / previously working driver, e.g. "worked fine on 23.60.1.2",
    "no issue with the previous driver 24.30.0.5", "regression from
    23.90"). Copy it as written (x.y.z.w, or x.y when only the branch is
    given). "Worked before" WITHOUT a version is not a version — return "".
    The version the failure was observed on (task 7) is never the
    last-known-good one. Never invent one.
 9. State whether the case is already RESOLVED: "resolved" ONLY when the
    LATEST comments say the issue no longer reproduces / the fix or new
    driver was verified as passing, or someone states the case can be
    closed, and no open failure is still being reported; otherwise "open"
    (a workaround, a fix still being tested, or silence is "open").

Output ONLY a valid JSON object (no markdown, no code fences):
{{
  "clean_description": "<one-paragraph current issue statement>",
  "issue_times": ["<time exactly as written>", "..."],
  "issue_time_source": "<'description' or 'comment #N' that stated the time>",
  "attachment_name": "<EXACT filename from the ATTACHMENTS list, or '' if none fits>",
  "attachment_reason": "<one sentence: why this attachment matches the issue time>",
  "reasoning": "<2-4 sentences tracing how the comments changed the picture>",
  "missing_info": [{{"item": "issue_description|issue_time|repro_steps",
                     "reason": "<one short sentence why it is missing/unclear>"}}],
  "issue_domain": "<one domain name from the list, verbatim>",
  "issue_subcategory": "<sub-category name, or ''>",
  "action_owner": "<'intel' | 'customer' | 'unknown'>",
  "next_action": "<one sentence>",
  "driver_version": "<x.y.z.w the failure was observed on, or ''>",
  "last_good_version": "<version the issue did NOT reproduce on, or ''>",
  "case_status": "<'open' | 'resolved'>"
}}

=== SUBJECT ===
{subject}

=== ENVIRONMENT DETAILS (structured Q&A form filled by the customer) ===
{env_block}

=== ISSUE DESCRIPTION ===
{description}

=== COMMENTS (chronological; #1 is oldest) ===
{comments_block}

=== ATTACHMENTS (candidate log uploads) ===
{attachments_block}
"""


# BT cases often state both drivers (00983386: "Intel WLAN/BT: 23.160").
_BT_DRIVER_HINT = ("\n    Bluetooth case: when the thread lists both a Wi-Fi and a Bluetooth "
                   "driver version, use the Bluetooth one (tasks 7 and 8).")


# A usable issue time states the clock time to the minute: "12:14",
# "16:31/12/13/2025", "09/04/2026-20:58:52", WRT-style "2026-1-14-13-54-47"
# or "14-01-2026_13-54-37". A bare date or "June 2nd" does not qualify.
_MINUTE_TIME_RES = (
    re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)"),                       # clock HH:MM
    re.compile(r"\d{4}-\d{1,2}-\d{1,2}-\d{1,2}-\d{2}(?:-\d{2})?"),  # YYYY-M-D-H-MM(-SS)
    re.compile(r"\d{1,2}-\d{1,2}-\d{4}[_ T-]\d{1,2}-\d{2}(?:-\d{2})?"),  # D-M-YYYY_H-MM(-SS)
)


def has_minute_precision(value: str) -> bool:
    s = str(value or "")
    return any(r.search(s) for r in _MINUTE_TIME_RES)


_CAPTURE_STAMP_RE = re.compile(r"\d{2}-\d{2}-\d{4}_\d{2}-\d{2}-\d{2}")


def date_clock_times(times: list, source_text: str) -> list:
    """Give clock-only times the date of the WRT capture named with them.

    A comment such as "TPL-X_16-11-2026_14-29-45_220.zip 11:34:28.450" states the
    date in the capture name, in the customer's clock like the times. Unchanged
    when the text names no capture, or more than one."""
    from utils.issue_time_utils import format_issue_time, parse_issue_time_string
    stamps = {parse_issue_time_string(s)[0] for s in _CAPTURE_STAMP_RE.findall(source_text or "")}
    stamps.discard(None)
    if len(stamps) != 1:
        return times
    stamp = stamps.pop()
    out = []
    for t in times:
        dt, clock_only = parse_issue_time_string(t)
        if dt is not None and clock_only:
            dt = datetime.combine(stamp.date(), dt.time())
            # 23:50 with a capture at 00:10 is the evening before.
            if stamp < dt and stamp - (dt - timedelta(days=1)) <= timedelta(hours=12):
                dt -= timedelta(days=1)
            t = format_issue_time(dt)
        out.append(t)
    return out


ACTION_OWNER_LABELS = {"intel": "Intel (case owner)", "customer": "customer"}

_INTEL_AUTHOR_PREFIXES = ("agent", "fae")

# What an Intel comment that asks the customer for something looks like: a
# question, or a request form ("please …", "could you …", "we need …",
# "requesting …", "waiting for …"). A status note ("we are investigating",
# "escalated to the driver team", "do not share") matches neither and is
# not an ask. Bare verbs (share, upload, send) are deliberately not enough:
# they appear in internal notes as often as in requests.
_INTEL_ASK_RE = re.compile(
    r"(?i)\?|\b(?:please|kindly|could you|can you|would you|we(?:'d| would)? need|"
    r"need(?:ed)?|request(?:ing|ed)?|let us know|a?waiting for)\b")


def intel_has_asked(comments: Any, ai_marker: str = "") -> bool:
    """Did an Intel-written comment ask the customer for something (a
    question, or a request to provide / upload / confirm / retry)? An
    automated AI note does not count, and neither does a status-only note:
    "waiting on the customer" is only possible after Intel actually asked."""
    for r in _normalize_comments(comments):
        if not r["author"].strip().lower().startswith(_INTEL_AUTHOR_PREFIXES):
            continue
        if ai_marker and ai_marker in r["text"]:
            continue
        if _INTEL_ASK_RE.search(r["text"]):
            return True
    return False


def normalize_action_owner(raw: Any) -> str:
    """'intel' | 'customer' | '' (unknown) from the reader's free-form value
    ('Intel', 'case owner', 'OEM', 'partner' ... all tolerated)."""
    low = str(raw or "").strip().lower()
    if any(k in low for k in ("intel", "agent", "case owner", "fae")):
        return "intel"
    if any(k in low for k in ("customer", "partner", "oem", "odm")):
        return "customer"
    return ""


def normalize_request_type(raw: Any) -> str:
    """Return question/debug/mixed, failing closed to debug."""
    value = str(raw or "").strip().lower()
    return value if value in {"question", "debug", "mixed"} else "debug"


def _normalize_comments(comments: Any) -> list[dict]:
    """Coerce case_ctx.comments ([dtm, author_type, text] rows, possibly
    unsorted / stringy) into sorted dicts. Unknown shapes degrade to text."""
    rows: list[dict] = []
    if isinstance(comments, str):
        if comments.strip():
            rows.append({"ts": "", "author": "", "text": comments.strip()})
        return rows
    for c in (comments or []):
        try:
            if isinstance(c, (list, tuple)) and len(c) >= 3:
                ts, author, text = c[0], c[1], c[2]
            elif isinstance(c, dict):
                ts = c.get("ts") or c.get("created") or ""
                author = c.get("author") or ""
                text = c.get("text") or c.get("comment") or ""
            else:
                ts, author, text = "", "", str(c)
            text = (str(text) if text is not None else "").strip()
            if not text:
                continue
            rows.append({"ts": str(ts or ""), "author": str(author or ""),
                         "text": text})
        except Exception:
            continue
    # Chronological ascending; rows without a timestamp keep their position
    # after the dated ones (stable sort on empty string sorts first — push
    # them last instead so the "latest supersedes" instruction stays sound).
    dated = [r for r in rows if r["ts"]]
    undated = [r for r in rows if not r["ts"]]
    dated.sort(key=lambda r: r["ts"])
    return dated + undated


def _marks_by_row(rows: list[dict], marks: Optional[dict]) -> dict:
    """-> {index in `rows`: marker}. A marker belongs to the row with its text
    AND its timestamp: two rows can carry the same text (two mails of one day
    from one sender whose pictures got no description) and each keeps its own
    pictures. A marker whose timestamp matches no row goes to the first row
    with that text that is still without one, so none is lost."""
    left = {text: list(queue) for text, queue in (marks or {}).items()}
    found: dict = {}
    for i, r in enumerate(rows):
        queue = left.get(r["text"]) or []
        for j, (ts, mark) in enumerate(queue):
            if ts == r["ts"]:
                found[i] = mark
                del queue[j]
                break
    for i, r in enumerate(rows):
        queue = left.get(r["text"])
        if queue and i not in found:
            found[i] = queue.pop(0)[1]
    return found


def _format_comments(rows: list[dict], marks: Optional[dict] = None) -> str:
    """`marks`: {row text: [(row timestamp, marker)]} from _picture_marks -
    the marker goes on a line of its own under its row (the place the row's
    pictures are put, see _with_pictures). Markers are matched against every
    row, and only then are the most recent N kept: a row that fell out takes
    its marker with it, so its pictures cannot land under a newer row with
    the same text."""
    if not rows:
        return "(no comments)"
    by_row = _marks_by_row(rows, marks)
    cut = max(0, len(rows) - _MAX_COMMENTS)
    rows = rows[cut:]                 # keep the most recent N
    out = []
    for i, r in enumerate(rows, 1):
        text = r["text"]
        mark = by_row.get(cut + i - 1, "")  # one row per marker
        if len(text) > _MAX_COMMENT_CHARS:
            text = text[:_MAX_COMMENT_CHARS] + " …[truncated]"
        who = f" [{r['author']}]" if r["author"] else ""
        ts = f" ({r['ts']})" if r["ts"] else ""
        out.append(f"#{i}{ts}{who}: {text}" + (f"\n{mark}" if mark else ""))
    return "\n".join(out)


def _picture_marks(images: Any) -> tuple[dict, dict]:
    """-> ({row text: [(row timestamp, marker)]}, {marker: [(media type,
    bytes)]}) for the pictures kept by comment_images (`keep_images`): one
    marker per kept row, also when two rows have the same text. The marker
    carries a random token, so no comment text can pass for one."""
    token = uuid.uuid4().hex
    marks: dict = {}
    by_mark: dict = {}
    for k, item in enumerate(images or []):
        if not isinstance(item, dict):
            continue
        pictures = [p for p in (item.get("images") or []) if p and len(p) == 2 and p[1]]
        key = str(item.get("row_text") or "").strip()
        if pictures and key:
            mark = f"<<pictures:{token}:{k}>>"
            marks.setdefault(key, []).append((str(item.get("date") or ""), mark))
            by_mark[mark] = pictures
    return marks, by_mark


def _with_pictures(prompt: str, by_mark: dict, model: str, use: Optional[dict] = None):
    """The reader's message content: the prompt as it is (a string) when no
    marker is in it, else a list of blocks with every marker replaced by one
    sentence and the pictures of that row. `use` gets {"sent", "rows"}."""
    if not by_mark:
        return prompt
    parts = re.split("(" + "|".join(re.escape(m) for m in by_mark) + ")", prompt)
    if len(parts) == 1:
        return prompt
    from .comment_images import image_blocks
    content: list[dict] = []
    text, sent, rows = "", 0, 0
    for part in parts:
        pictures = by_mark.get(part)
        if pictures is None:
            text += part
            continue
        n = len(pictures)
        text += (f"(The {n} picture{'' if n == 1 else 's'} this row describes "
                 f"follow{'s' if n == 1 else ''}. Read {'it' if n == 1 else 'them'} yourself: "
                 "where the row's text and a picture differ, the picture is right.)")
        content.append({"type": "text", "text": text})
        content.extend(image_blocks(pictures, model))
        text, sent, rows = "", sent + n, rows + 1
    if text.strip():
        content.append({"type": "text", "text": text})
    if use is not None:
        use.update({"sent": sent, "rows": rows})
    return content


_CUSTOMER_AUTHOR_PREFIXES = ("partner", "customer")


def _timestamp_key(raw: Any) -> str:
    """Comparable ISO timestamp prefix across Salesforce/Snowflake formats."""
    from datetime import datetime
    value = str(raw or "").strip().replace("Z", "+00:00")
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=None).isoformat(timespec="seconds")
    except ValueError:
        return value[:19].replace(" ", "T")


def request_classification_source(description: str, comments: Any,
                                  trigger_update: str = "") -> dict:
    """Exact auto-scan comment when synced; otherwise latest customer update."""
    rows = _normalize_comments(comments)
    customer_rows = [row for row in rows
                     if row["author"].strip().lower().startswith(_CUSTOMER_AUTHOR_PREFIXES)]
    trigger_key = _timestamp_key(trigger_update)
    matched = next((row for row in reversed(customer_rows)
                    if trigger_key and _timestamp_key(row["ts"]) == trigger_key), None)
    row = matched or (customer_rows[-1] if customer_rows else None)
    if row:
        return {"kind": "comment", "timestamp": row["ts"],
                "author": row["author"], "text": row["text"],
                "trigger_update": str(trigger_update or ""),
                "matched_trigger": bool(matched)}
    return {"kind": "description", "timestamp": "", "author": "",
            "text": str(description or "").strip(),
            "trigger_update": str(trigger_update or ""), "matched_trigger": False}


# Comment author types (CORE_IPS_COMMENT_AUTHOR_TYPE_TXT) written by the
# customer side: "Partner", "Partner - Agent", "Partner - DFAE", "Customer".
# Intel-side rows ("Agent", "FAE", "Backend Integration", "System") may be
# Private-to-Intel — the comment rows carry no visibility flag, so only an
# allowlisted customer author proves a comment is customer-visible.
_MAX_CUSTOMER_COMMENTS = 12
_MAX_CUSTOMER_COMMENT_CHARS = 400


def customer_visible_history(comments: Any) -> str:
    """Customer-authored comments only, chronological, bounded — the one
    slice of the comment history that is safe to quote in a PUBLIC reply.
    Unknown / empty author types are excluded (fail closed)."""
    rows = [r for r in _normalize_comments(comments)
            if r["author"].strip().lower().startswith(_CUSTOMER_AUTHOR_PREFIXES)]
    out = []
    for r in rows[-_MAX_CUSTOMER_COMMENTS:]:
        text = r["text"]
        if len(text) > _MAX_CUSTOMER_COMMENT_CHARS:
            text = text[:_MAX_CUSTOMER_COMMENT_CHARS] + " …[truncated]"
        out.append((f"({r['ts']}) " if r["ts"] else "") + text)
    return "\n".join(out)


_MAX_ENV_ENTRIES = 25
_MAX_ENV_VALUE_CHARS = 300


def _format_env_detail(env: Any) -> str:
    """Render the IPS Environment Details Q&A dict as 'Q: A' lines.
    Empty/whitespace responses are skipped (the form always lists every
    question; only filled answers carry information)."""
    if not isinstance(env, dict) or not env:
        return "(none)"
    out = []
    for q, a in list(env.items())[:_MAX_ENV_ENTRIES]:
        a = str(a or "").strip()
        if not a:
            continue
        if len(a) > _MAX_ENV_VALUE_CHARS:
            a = a[:_MAX_ENV_VALUE_CHARS] + " …[truncated]"
        out.append(f"{str(q).strip()}: {a}")
    return "\n".join(out) or "(none)"


def _format_attachments(attachment_list: Any) -> str:
    if not attachment_list:
        return "(no attachments)"
    out = []
    for item in list(attachment_list)[:_MAX_ATTACHMENTS]:
        try:
            name = str(item[0])
            meta = item[2] if len(item) > 2 else ["", ""]
            ts = str(meta[0]) if meta and len(meta) > 0 else ""
            subtitle = str(meta[1]) if meta and len(meta) > 1 else ""
        except Exception:
            continue
        out.append(f"- {name}"
                   + (f" | uploaded: {ts}" if ts else "")
                   + (f" | note: {subtitle}" if subtitle else ""))
    return "\n".join(out) or "(no attachments)"


def classify_customer_request(llm, source: dict) -> dict:
    """Classify only the selected customer update; no old case/log context."""
    from services.ace.roles import _extract_json

    prompt = """Classify this one customer update as exactly one type.

- question: explanation, status, support statement, or how-to, with no new
  failure, reproduction time, or log evidence in this update.
- debug: reports a failure, provides debug evidence, uploads logs, or answers
  an Intel debug request.
- mixed: contains both a question and debug information.

Use ONLY the update below. Unknown or ambiguous means debug.
Return strict JSON only:
{"request_type":"question | debug | mixed","customer_question":"verbatim question or empty"}

CUSTOMER UPDATE:
""" + str((source or {}).get("text") or "").strip()[:_MAX_COMMENT_CHARS]
    try:
        result = _extract_json(llm.chat(
            messages=[{"role": "user", "content": prompt}],
            system_content="Classify only the supplied customer update. Output strict JSON only.",
        ))
    except Exception as exc:
        print(f"[handsfree.case_reader] request classifier failed: {exc}")
        result = {}
    request_type = normalize_request_type(result.get("request_type"))
    return {
        "request_type": request_type,
        "customer_question": (str(result.get("customer_question") or "").strip()
                              if request_type in {"question", "mixed"} else ""),
    }


def read_case_history(llm, *, subject: str, description: str,
                      comments: Any, attachment_list: Any,
                      env_detail: Any = None,
                      trigger_update: str = "",
                      request_classification: Optional[dict] = None,
                      failure: Optional[dict] = None,
                      images: Optional[list] = None,
                      image_use: Optional[dict] = None,
                      radio: str = "wifi") -> Optional[dict]:
    """One LLM call. Returns the parsed reader dict, or None on any failure;
    the reason then goes into `failure["error"]` when the caller passes a
    dict, so the run can say why it stopped.

    `images`: the pictures comment_images kept (`keep_images`); each goes
    into the call under the comment row that describes it. `image_use`, when
    a dict, is told how many went in: {"sent": pictures, "rows": rows}."""
    from services.ace.roles import _extract_json

    from .checklist import load_checklist, resolve_domain

    checklist = load_checklist(radio)
    domains_block = "\n".join(
        f"    - {name}" + (f": {d.get('description', '')}" if d.get("description") else "")
        for name, d in checklist["domains"].items())
    subcats_block = "\n".join(
        f"      * {name}: " + "; ".join(
            f"{sub} ({desc})" if desc else sub
            for sub, desc in d["subcategories"].items())
        for name, d in checklist["domains"].items()
        if d.get("subcategories")) or "      (none)"
    normalized_description = (description or "").strip()[:_MAX_DESC_CHARS] or "(empty)"
    classification_source = request_classification_source(
        description, comments, trigger_update=trigger_update)
    classification = (dict(request_classification)
                      if request_classification is not None
                      else classify_customer_request(llm, classification_source))
    marks, by_mark = _picture_marks(images)
    prompt = READER_PROMPT.format(
        subject=(subject or "").strip()[:500],
        env_block=_format_env_detail(env_detail),
        description=normalized_description,
        comments_block=_format_comments(_normalize_comments(comments), marks),
        attachments_block=_format_attachments(attachment_list),
        domains_block=domains_block,
        subcats_block=subcats_block,
        product="Bluetooth" if radio == "bt" else "Wi-Fi",
        driver_hint=_BT_DRIVER_HINT if radio == "bt" else "",
    )
    if image_use is not None:
        image_use.update({"sent": 0, "rows": 0})
    try:
        raw = llm.chat(
            messages=[{"role": "user", "content": _with_pictures(
                prompt, by_mark, getattr(llm, "model", ""), image_use)}],
            system_content=(f"You are a meticulous {'Bluetooth' if radio == 'bt' else 'Wi-Fi'} "
                            "support engineer. Output strict JSON only."),
        )
        res = _extract_json(raw)
    except Exception as e:
        print(f"[handsfree.case_reader] reader failed: {e}")
        if failure is not None:
            failure["error"] = f"{type(e).__name__}: {e}"
        return None

    raw_times = [str(t).strip() for t in (res.get("issue_times") or []) if str(t).strip()]
    times = [t for t in raw_times if has_minute_precision(t)]
    vague = [t for t in raw_times if t not in times]
    if vague:
        print(f"[handsfree.case_reader] ignored vague issue time(s): {vague}")
    # "comment #N" counts the rows _format_comments showed.
    source = re.search(r"#\s*(\d+)", str(res.get("issue_time_source") or ""))
    rows = _normalize_comments(comments)[-_MAX_COMMENTS:]
    if source and 1 <= int(source[1]) <= len(rows):
        times = date_clock_times(times, rows[int(source[1]) - 1]["text"])
    elif not source:
        times = date_clock_times(times, description)

    # Normalize the completeness assessment: known items only, deduped,
    # reasons capped. Tolerates bare-string entries ("repro_steps").
    known_items = ("issue_description", "issue_time", "repro_steps")
    missing: list[dict] = []
    seen: set = set()
    for entry in (res.get("missing_info") or []):
        if isinstance(entry, str):
            entry = {"item": entry, "reason": ""}
        if not isinstance(entry, dict):
            continue
        item = str(entry.get("item") or "").strip().lower()
        if item not in known_items or item in seen:
            continue
        seen.add(item)
        missing.append({"item": item,
                        "reason": str(entry.get("reason") or "").strip()[:200]})

    request_type = classification["request_type"]
    classification_text = "\n".join(
        str(value or "") for value in (subject, description, comments))
    if re.search(r"(?i)\b(?:bsod|blue[ -]?screen|bugcheck|bug check)\b",
                 classification_text):
        request_type = "debug"

    return {
        "vague_times": vague,
        "request_type": request_type,
        "customer_question": (classification.get("customer_question", "")
                              if request_type in {"question", "mixed"} else ""),
        "request_source": classification_source,
        "action_owner": normalize_action_owner(res.get("action_owner")),
        "next_action": re.sub(r"\s+", " ", str(res.get("next_action") or "")).strip()[:300],
        "clean_description": str(res.get("clean_description") or "").strip(),
        "issue_times": times[:3],
        "issue_time_source": str(res.get("issue_time_source") or ""),
        "attachment_name": str(res.get("attachment_name") or "").strip(),
        "attachment_reason": str(res.get("attachment_reason") or ""),
        "reasoning": str(res.get("reasoning") or ""),
        "missing_info": missing,
        "issue_domain": resolve_domain(res.get("issue_domain"), radio),
        "issue_subcategory": str(res.get("issue_subcategory") or "").strip(),
        # the driver the failure was seen on, x.y.z.w only ("latest" -> "")
        "driver_version": (lambda m: m.group(0) if m else "")(
            re.search(r"\d+\.\d+\.\d+\.\d+", str(res.get("driver_version") or ""))),
        # the last driver the issue did NOT reproduce on (x.y[.z[.w]]; a
        # statement without a version -> ""), never the failing one itself
        "last_good_version": _last_good_version(res),
        "case_status": ("resolved" if str(res.get("case_status") or "").strip().lower()
                        == "resolved" else "open"),
    }


def _last_good_version(res: dict) -> str:
    m = re.search(r"\d+\.\d+(?:\.\d+){0,2}", str(res.get("last_good_version") or ""))
    if not m:
        return ""
    failing = re.search(r"\d+\.\d+\.\d+\.\d+", str(res.get("driver_version") or ""))
    if failing and failing.group(0) == m.group(0):
        return ""
    return m.group(0)


def find_attachment(attachment_list: Any, name: str):
    """Locate the reader-chosen attachment entry by filename (exact, then
    case-insensitive, then substring either way). None when not found."""
    if not name or not attachment_list:
        return None
    items = list(attachment_list)
    for it in items:
        if str(it[0]) == name:
            return it
    low = name.lower()
    for it in items:
        if str(it[0]).lower() == low:
            return it
    for it in items:
        n = str(it[0]).lower()
        if low in n or n in low:
            return it
    return None
