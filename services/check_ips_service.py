"""
Whether a log still owes us a case number, and remembering the answer.

The answer is remembered per log file rather than per session. The user is
answering a question about the file ("this one is case 01010628", "this one has
no case"), and that answer does not stop being true when the app restarts — or
when a slow request that started before they answered writes the session back
over the top of it.
"""

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from flask import session

from configs.global_configs import app_config
from services.chatbot.session import agents_for_session
from models.models import CaseContext
from utils import check_ips_utils, helpers

EXPLICIT = "explicit"
DERIVED_FROM_PATH = "derived_from_path"
SKIPPED = "skipped"
ABSENT = "absent"

_SOURCES = {EXPLICIT, DERIVED_FROM_PATH, SKIPPED, ABSENT}

SESSION_SOURCE_KEY = "case_ref_source"

_ANSWER_FILE_NAME = "ips_answers.json"
_MAX_REMEMBERED_ANSWERS = 500

#: What a remembered answer carries besides the number. These are derived from
#: the case and the log -- both of which are the same file next time -- so
#: re-deriving them costs an IPS lookup, an LLM call, and a user who watches
#: the chatbot come up blank for a log it has already been told about.
CASE_FACTS_KEY = "case_facts"
_CASE_FACT_FIELDS = ("description", "attachment_time", "issue_time", "issue_times")

#: The same store also keeps what belongs to the CASE rather than to one
#: capture of it: what IPS said about it, and the LLM pre-pass over that. Both
#: are the same answer every time, so paying for them again -- on a restart, a
#: new conversation, or a second log of the same case -- is the user watching
#: an empty box while a lookup and an LLM call reproduce what is on disk.
_CASE_KEY_PREFIX = "case:"
CASE_LOOKUP_KEY = "lookup"
ORGANIZED_KEY = "organized"
_LOOKUP_FIELDS = ("subject", "description", "issue_type", "subcategory")
#: Attachment name -> the issue time its IPS note states, "" when it has none.
ATTACHMENT_TIMES_KEY = "attachment_times"

_answer_lock = threading.Lock()

# Kept outside the session so overlapping requests cannot detach an answer from its log.
_last_prompted_log = ""

# Logs answered in this conversation; cleared so each new conversation reconfirms its case.
_answered_this_session = set()
_UPLOAD_ANSWER_KEY = "_ips_answered_upload_key"


def _answer_store_path() -> Optional[Path]:
    root = getattr(app_config, "avatarfiles_dir", "") or ""
    if not root:
        # Path() would be ".", which is truthy and would be written to.
        return None
    state_dir = Path(root) / "app_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / _ANSWER_FILE_NAME


def _log_key(log_path) -> str:
    text = str(log_path or "").strip()
    if not text:
        return ""
    # The analysis converts paths to the \\?\ extended-length form to get past
    # MAX_PATH. The prompt records its answer under the path as the user saw
    # it, so without this the same file had two keys and a confirmed skip was
    # invisible to the code that later looked it up by the long form.
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[len("\\\\?\\UNC\\"):]
    elif text.startswith("\\\\?\\"):
        text = text[len("\\\\?\\"):]
    # Send To can hand over an 8.3 short name (INTELA~1) that the analysis
    # later expands, so both spellings must land on one key.
    text = helpers.get_long_path(text)
    try:
        return os.path.normcase(os.path.abspath(text))
    except Exception:
        return os.path.normcase(text)


def _load_answers() -> dict:
    path = _answer_store_path()
    if path is None or not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        # A corrupt store must not block analysis; the worst case is re-asking.
        return {}


def _mark_answered(key: str) -> None:
    """Record that this log has been answered for in the current conversation."""
    if key:
        _answered_this_session.add(key)


def _note_log_path(log_path) -> None:
    global _last_prompted_log
    text = str(log_path or "").strip()
    if text:
        _last_prompted_log = text


def _gate(verdict: bool, reason: str, log_path) -> bool:
    """Record which branch decided this, then return it.

    One line per decision, because the bug reports this feature attracts are
    all of the form "it asked again" or "it did not ask" and the answer is
    always which of needs_ips' branches ran.
    """
    print(f"[ips] gate {'ASK' if verdict else 'OPEN'}: {reason} "
          f"| case={current_case_nbr() or '-'} source={current_source()} "
          f"| {log_path or '(no log path)'}")
    return verdict


def answer_for(log_path) -> dict:
    """The answer already given for this log file, or {}."""
    key = _log_key(log_path)
    if not key:
        return {}
    record = _load_answers().get(key)
    return record if isinstance(record, dict) else {}


def _write_answers(answers: dict, path: Path) -> None:
    """Replace the store with `answers`, trimmed and atomically. Holds _answer_lock."""
    if len(answers) > _MAX_REMEMBERED_ANSWERS:
        oldest = sorted(answers.items(),
                        key=lambda kv: str((kv[1] or {}).get("at", "")))
        answers = dict(oldest[-_MAX_REMEMBERED_ANSWERS:])
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(answers, fh, indent=2)
    os.replace(tmp, path)


def remember_answer(log_path, case_nbr: str, source: str) -> None:
    key = _log_key(log_path)
    if not key:
        return
    path = _answer_store_path()
    if path is None:
        return
    try:
        with _answer_lock:
            answers = _load_answers()
            previous = answers.get(key)
            record = {
                "case_nbr": case_nbr or "",
                "source": source,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            # Re-confirming the same case re-writes the answer; what was learned
            # about that case is still true, so it is carried over rather than
            # dropped on every new conversation.
            if isinstance(previous, dict) and case_nbr \
                    and str(previous.get("case_nbr") or "") == case_nbr:
                facts = previous.get(CASE_FACTS_KEY)
                if isinstance(facts, dict) and facts:
                    record[CASE_FACTS_KEY] = facts
            answers[key] = record
            _write_answers(answers, path)
    except Exception as e:
        print(f"[ips] could not remember the answer for {key}: {e}")


def current_case_nbr() -> str:
    """The canonical case number already attached to this session, or ""."""
    raw = session.get("case_context") or {}
    if not isinstance(raw, dict) or not raw:
        return ""
    return check_ips_utils.normalise_ips(raw.get("case_nbr"))


def current_source() -> str:
    """How the prompt flow recorded this session's case.

    ABSENT here means "the prompt did not set it", which is what the gating in
    needs_ips keys off: a case that arrived from the case search rather than
    from this prompt counts for any log the user opens. For what to write into
    telemetry, use attributed_source() instead -- these are different questions
    and collapsing them breaks one or the other.
    """
    value = str(session.get(SESSION_SOURCE_KEY) or "").strip()
    return value if value in _SOURCES else ABSENT


def attributed_source() -> str:
    """How the case on this session was really obtained, for telemetry.

    The main case-submission routes put the source on the CaseContext and
    never on the separate session key, so reading only the key reported
    'absent' for a case the user had typed in. That is worse than untidy:
    sync_feedback drops the number whenever the source says absent, so an
    ordinary case lost its attribution entirely on the way to the warehouse.
    """
    value = str(session.get(SESSION_SOURCE_KEY) or "").strip()
    if value in _SOURCES and value != ABSENT:
        return value
    raw = session.get("case_context") or {}
    if isinstance(raw, dict):
        stated = str(raw.get("case_ref_source") or "").strip()
        if stated in _SOURCES:
            return stated
    return value if value in _SOURCES else ABSENT


def _session_answer_is_about(log_path) -> bool:
    """
    Whether the case sitting on the session was given about this log.

    A case that came from the case search rather than from this prompt belongs
    to whatever the user is working on, so it counts for any log they open.
    An answer given through the prompt belongs to one file and one conversation.
    """
    key = _log_key(log_path)
    if not key:
        return True
    if current_source() == ABSENT:
        return True
    return key in _answered_this_session


def _apply_stored_answer(log_path) -> None:
    """
    Put the answer for this log back on a session that lost it.

    Sessions are held server-side and written back whole at the end of every
    request, so a request that started before the user answered overwrites the
    answer on its way out. The file keyed by log path is the durable record.
    """
    record = answer_for(log_path)
    if _from_answered_upload(log_path):
        # The upload this log came from was answered in this conversation, so
        # that answer applies -- including over one stored against the log in
        # an earlier conversation, which it is newer than.
        record = answer_for(session.get("uploaded_source_path")) or record
    elif not record.get("source"):
        # The gate accepts the answer that owns this log -- the archive it came
        # out of, or the record its own holder is filed under -- so restoring
        # has to resolve the same one. Without this, switching case and back
        # opened the gate without putting the case back, and the conversation
        # went on with nothing attached.
        owner = _owning_answer_key(log_path)
        owned = _load_answers().get(owner) if owner else None
        record = owned if isinstance(owned, dict) and owned else record
    source = record.get("source")
    if source in (SKIPPED, EXPLICIT, DERIVED_FROM_PATH):
        # The restored answer is now this session's answer about this log.
        # Without saying so, _session_answer_is_about disowns it and
        # prompt_state reports 'absent' for a log that was in fact skipped.
        _mark_answered(_log_key(log_path))
    if source == SKIPPED:
        _remember_on_session("", SKIPPED, log_path)
    elif source in (EXPLICIT, DERIVED_FROM_PATH) and record.get("case_nbr"):
        _remember_on_session(str(record["case_nbr"]), source, log_path)


def start_new_session() -> None:
    """Begin a fresh conversation, which confirms the case again."""
    _answered_this_session.clear()
    session.pop(_UPLOAD_ANSWER_KEY, None)
    if current_source() not in (EXPLICIT, DERIVED_FROM_PATH, SKIPPED):
        return
    session[SESSION_SOURCE_KEY] = ABSENT
    raw = session.get("case_context") or {}
    if isinstance(raw, dict) and raw:
        context = CaseContext.from_session(raw)
        if check_ips_utils.is_synthetic_case_nbr(context.case_nbr):
            # A local_upload_/local_bsod_ name is the run's own, and the
            # results page finds its extraction index by it -- the same reason
            # _remember_on_session keeps it on a skip. It is not a case number,
            # so keeping it attributes nothing; only the answer is reset.
            context.case_ref_source = None
        else:
            # A real case's subject, description, backend id and attachments
            # go with its number. Blanking only the number left them behind:
            # the next log's agent was primed from them before its prompt, and
            # the answer then found no previous case to clear -- so a new
            # conversation could still discuss the old case. Rebuild the
            # context, keeping only what is about the log, and clear the agents.
            if context.case_nbr:
                _forget_case_on_agents("")
            context = CaseContext(wifi_or_bt=context.wifi_or_bt,
                                  files_coexist=context.files_coexist)
        session["case_context"] = context.to_session()


_ARCHIVE_EXTS = (".zip", ".7z", ".rar")


def _archive_answer_key(log_path) -> str:
    """The store key of the archive this log was extracted from, if any.

    A local archive is extracted in place, into <its folder>/<stem with spaces
    as underscores>/ (see _process_local_analysis). So a Send To of a zip that
    is not under a case folder is asked about once, and then every log decoded
    out of it is a new log with no case in its path: the chatbot asked again
    with an empty box, and the number just typed had to be typed again. Read
    from the durable store, not the in-process set, because loading a new log
    may start a new conversation and clear that.
    """
    key = _log_key(log_path)
    if not key:
        return ""
    for answered, record in _load_answers().items():
        stem, ext = os.path.splitext(answered)
        if ext.lower() not in _ARCHIVE_EXTS:
            continue
        folder = os.path.normcase(os.path.join(
            os.path.dirname(answered), os.path.basename(stem).replace(" ", "_")))
        if key.startswith(folder + os.sep) and isinstance(record, dict) \
                and record.get("source") in (EXPLICIT, DERIVED_FROM_PATH) \
                and record.get("case_nbr"):
            return answered
    return ""


def _archive_answer(log_path) -> dict:
    """The answer given for the archive this log was extracted from, or {}."""
    key = _archive_answer_key(log_path)
    return _load_answers().get(key, {}) if key else {}


def _owning_answer_key(log_path) -> str:
    """The store key whose answer covers this log.

    The question is asked about the file that was sent -- an archive, an .etl --
    and the chatbot then opens a file extracted or decoded from it, under a
    path nobody was asked about. needs_ips already makes that mapping so the
    same work is not asked about twice; what was remembered about the case is
    remembered for the same set of files, and for the same reason.
    """
    key = _log_key(log_path)
    if not key:
        return ""
    answers = _load_answers()
    uploaded = _log_key(session.get("uploaded_source_path"))
    covered_by_upload = bool(uploaded and uploaded in answers
                             and _placeholder_is_for(log_path))
    # Ahead of this log's own record when the upload was answered in this
    # conversation. A decoded log can still carry an older answer naming the
    # case it was last worked under, and filing this case's facts against that
    # record fails the case-number check and stores nothing. Same order as
    # _apply_stored_answer, which is what puts the answer back.
    if covered_by_upload and _from_answered_upload(log_path):
        if uploaded != key:
            print(f"[ips] {key} is covered by the answer just given for the "
                  f"upload it came from: {uploaded}")
        return uploaded
    # A facts holder is not an answer: it is where one log out of a shared
    # archive keeps its own description and times. The case number still comes
    # from whoever was actually asked, so changing it there reaches this log.
    if key in answers and not (answers.get(key) or {}).get("covered_by"):
        return key
    if covered_by_upload:
        print(f"[ips] {key} is covered by the answer for the upload it came "
              f"from: {uploaded}")
        return uploaded
    # Its own record already names who was asked. A later conversation has no
    # uploaded_source_path to go on, and a decoded .etl is not under any
    # archive folder, so without this the answer for it cannot be found again.
    # Only honoured when the record it points at is still a real answer.
    covered_by = (answers.get(key) or {}).get("covered_by")
    owner = answers.get(covered_by) if covered_by else None
    if isinstance(owner, dict) and owner.get("case_nbr") \
            and owner.get("source") in (EXPLICIT, DERIVED_FROM_PATH):
        print(f"[ips] {key} is covered by the answer it was filed under: "
              f"{covered_by}")
        return covered_by
    from_archive = _archive_answer_key(log_path)
    if from_archive:
        print(f"[ips] {key} is covered by the answer for the archive it was "
              f"extracted from: {from_archive}")
    return from_archive


def _case_facts_key(log_path, owner_key: str) -> str:
    """Where this log's own description and times belong in the store.

    The case number is filed against whatever was asked about -- the archive,
    the .etl -- because that is one piece of work and one question. The times
    are not: two logs out of the same archive are two different captures, and
    keeping them on the shared record meant saving the second overwrote the
    first, while a sibling nobody had opened came back already carrying
    another log's attachment time.
    """
    key = _log_key(log_path)
    return key or owner_key


def _stored_case_facts(answers: dict, log_path, owner_key: str, canonical: str) -> dict:
    """The facts filed for this log in particular, or {}."""
    holder_key = _case_facts_key(log_path, owner_key)
    holder = answers.get(holder_key)
    if not isinstance(holder, dict):
        return {}
    if holder_key != owner_key and \
            check_ips_utils.normalise_ips(holder.get("case_nbr")) != canonical:
        # Written while this log was being worked under another number.
        return {}
    facts = holder.get(CASE_FACTS_KEY)
    return facts if isinstance(facts, dict) else {}


def remembered_case_facts(log_path, case_nbr) -> dict:
    """What this log's case last told the chatbot, or {}.

    Both sides have to be the same real case number. An empty or synthetic one
    is not a match to anything: Send To leaves the window open, so a run that
    has no case of its own is exactly the run that would otherwise be handed
    the previous file's description and issue time.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical:
        print(f"[ips] recall skipped: no real case number on this run "
              f"(asked with {case_nbr!r}) | {log_path}")
        return {}
    key = _owning_answer_key(log_path)
    answers = _load_answers()
    record = answers.get(key) if key else None
    if not isinstance(record, dict):
        print(f"[ips] recall miss for {canonical}: no stored answer covers "
              f"{log_path}")
        return {}
    stored_case = check_ips_utils.normalise_ips(record.get("case_nbr"))
    if stored_case != canonical:
        print(f"[ips] recall miss for {canonical}: {key} is filed under "
              f"{stored_case or '(no case)'}")
        return {}
    facts = _stored_case_facts(answers, log_path, key, canonical)
    if not facts:
        print(f"[ips] recall miss for {canonical}: the case is on file but "
              f"nothing was ever worked out from it for {log_path}")
        return {}
    recalled = {name: facts[name] for name in _CASE_FACT_FIELDS if facts.get(name)}
    print(f"[ips] recall hit for {canonical} from {key}: "
          f"description={len(recalled.get('description', ''))} chars, "
          f"issue_time={recalled.get('issue_time') or '-'}, "
          f"attachment_time={recalled.get('attachment_time') or '-'}")
    return recalled


def settled_case_answer(log_path) -> dict:
    """The answer for this log when it has already been to IPS and back, else {}.

    "Already been" means a real case number plus what that case told the
    chatbot: its description and an issue time. Only then is there something
    for the chatbot to show instead of the dialog.
    """
    key = _owning_answer_key(log_path)
    answers = _load_answers()
    record = answers.get(key) if key else None
    if not isinstance(record, dict):
        return {}
    canonical = check_ips_utils.normalise_ips(record.get("case_nbr"))
    if not canonical or record.get("source") not in (EXPLICIT, DERIVED_FROM_PATH):
        return {}
    facts = _stored_case_facts(answers, log_path, key, canonical)
    if not facts.get("description"):
        return {}
    if not (facts.get("issue_time") or facts.get("issue_times")):
        return {}
    return {"case_nbr": canonical, "source": record["source"]}


def restore_settled_answer(log_path) -> str:
    """Put a case this log already settled back on the session. Returns it, or "".

    needs_ips does this too, but it runs when the client asks -- by which time
    /set_log has primed the agent from a session that still had no case on it,
    so the remembered description and attachment time reached the sidebar and
    never the agent. Only ever fills a gap: a session already on a case is
    answering about that one.
    """
    key = _log_key(log_path)
    if not key or current_case_nbr():
        return ""
    settled = settled_case_answer(log_path)
    if not settled:
        return ""
    _mark_answered(key)
    _remember_on_session(settled["case_nbr"], settled["source"], log_path)
    print(f"[ips] {log_path} settled as {settled['case_nbr']} in an earlier "
          f"conversation; restored before priming")
    return settled["case_nbr"]


def remember_case_facts(log_path, case_nbr, facts: dict) -> bool:
    """Keep what was shown for this log beside the case number already stored.

    Only ever written onto an answer that exists and names the same case: a log
    nobody was asked about has no answer to annotate, and inventing one here
    would start offering a case number for it. Returns whether anything new
    was stored.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical or not isinstance(facts, dict) or not facts:
        return False
    path = _answer_store_path()
    if path is None:
        return False
    try:
        with _answer_lock:
            answers = _load_answers()
            key = _owning_answer_key(log_path)
            record = answers.get(key) if key else None
            if not isinstance(record, dict) or \
                    check_ips_utils.normalise_ips(record.get("case_nbr")) != canonical:
                print(f"[ips] not stored for {canonical}: no answer filed under "
                      f"{key or '(no key)'} names that case | {log_path}")
                return False
            holder_key = _case_facts_key(log_path, key)
            holder = answers.get(holder_key)
            if not isinstance(holder, dict):
                # Somewhere to keep this log's own times. Deliberately no
                # "source": nobody was asked about this path, the answer that
                # covers it is still the one under key, and the gate reads
                # that one.
                holder = {"case_nbr": canonical, "covered_by": key,
                          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                answers[holder_key] = holder
            elif holder_key != key and \
                    check_ips_utils.normalise_ips(holder.get("case_nbr")) != canonical:
                # Re-filed under another number: the times under it were worked
                # out for the previous case, and merging leaves the ones this
                # one has nothing to say about readable as its own.
                holder["case_nbr"] = canonical
                holder.pop(CASE_FACTS_KEY, None)
            stored = holder.get(CASE_FACTS_KEY)
            stored = dict(stored) if isinstance(stored, dict) else {}
            merged = dict(stored)
            for name in _CASE_FACT_FIELDS:
                value = facts.get(name)
                # A blank is "not worked out this time", not "there is none":
                # a page opened before the log loads must not erase the answer
                # a page that had the log already wrote.
                if value:
                    merged[name] = value
            if merged == stored:
                return False
            holder[CASE_FACTS_KEY] = merged
            answers[holder_key] = holder
            _write_answers(answers, path)
        print(f"[ips] stored for {canonical} under {holder_key}: "
              + ", ".join(f"{name}={'set' if merged.get(name) else '-'}"
                          for name in _CASE_FACT_FIELDS))
        return True
    except Exception as e:
        print(f"[ips] could not remember the case facts for {log_path}: {e}")
        return False


def case_wireless_domain(context: Optional[dict] = None) -> str:
    """Which radio the attached case is about: "wifi", "bt", or "" if unstated.

    The IPS subcategory is the only field that describes the CASE. The context's
    own wifi_or_bt is rewritten by the local-upload flow with whatever the
    bundle happened to contain, so a Wi-Fi case whose zip carried one stray BT
    log reads as "bt" there.
    """
    raw = context if isinstance(context, dict) else (session.get("case_context") or {})
    value = str(raw.get("subcategory") or "").strip().lower()
    if "wifi" in value or "wi-fi" in value:
        return "wifi"
    if "bluetooth" in value or re.search(r"\bbt\b", value):
        return "bt"
    return ""


def _case_level_key(case_nbr) -> str:
    """Where a case's own record lives. Namespaced, so it cannot be a log key."""
    canonical = check_ips_utils.normalise_ips(case_nbr)
    return f"{_CASE_KEY_PREFIX}{canonical}" if canonical else ""


def _case_holder(answers: dict, case_nbr) -> dict:
    key = _case_level_key(case_nbr)
    holder = answers.get(key) if key else None
    return holder if isinstance(holder, dict) else {}


def _write_case_holder(canonical: str, field: str, value) -> bool:
    """Put one field on the case's record. Returns whether anything changed."""
    key = _case_level_key(canonical)
    path = _answer_store_path()
    if not key or path is None:
        return False
    try:
        with _answer_lock:
            answers = _load_answers()
            holder = answers.get(key)
            if not isinstance(holder, dict):
                # Deliberately no "source": nobody is ever asked about a case
                # number on its own, only about files, and the gate reads those.
                holder = {"case_nbr": canonical}
            if holder.get(field) == value:
                return False
            holder[field] = value
            # Refreshed on every write so the store's oldest-first trim does
            # not drop the case while its logs are still being worked on.
            holder["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            answers[key] = holder
            _write_answers(answers, path)
        return True
    except Exception as e:
        print(f"[ips] could not keep {field} for {canonical}: {e}")
        return False


def remember_case_lookup(case_nbr, subject: str, description: str,
                         issue_type: str, subcategory: str = "",
                         attachment_times: Optional[dict] = None) -> None:
    """Keep what IPS said about a case, so the next conversation need not ask.

    ``attachment_times`` is None when the notes could not be read: they are then
    left out, which is what makes the next conversation look them up again.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical or not (subject or description):
        return
    lookup = {
        "subject": subject or "",
        "description": description or "",
        "issue_type": issue_type or "",
        # Kept because it is what says which radio the case is about: a
        # cache hit without it leaves the other-radio guards blind.
        "subcategory": subcategory or "",
    }
    if attachment_times is None:
        attachment_times = _remembered_attachment_times(canonical)
    if attachment_times is not None:
        lookup[ATTACHMENT_TIMES_KEY] = attachment_times
    if _write_case_holder(canonical, CASE_LOOKUP_KEY, lookup):
        print(f"[ips] kept what IPS said about {canonical}; the next "
              f"conversation about it opens without a lookup")


def remembered_case_lookup(case_nbr) -> dict:
    """What IPS said about this case the last time anybody asked, or {}."""
    found = _case_holder(_load_answers(), case_nbr).get(CASE_LOOKUP_KEY)
    if not isinstance(found, dict):
        return {}
    return {name: found.get(name) or "" for name in _LOOKUP_FIELDS}


def _remembered_attachment_times(case_nbr) -> Optional[dict]:
    """Attachment name -> issue time for this case; None when never read."""
    lookup = _case_holder(_load_answers(), case_nbr).get(CASE_LOOKUP_KEY)
    times = lookup.get(ATTACHMENT_TIMES_KEY) if isinstance(lookup, dict) else None
    return times if isinstance(times, dict) else None


def _folder_spelling(name: str) -> str:
    """An archive's name the way its extraction folder is spelled."""
    return str(name or "").strip().replace(" ", "_").lower()


def _folders_to_match(log_path, case_nbr) -> List[str]:
    """The log's folders that may be named after its attachment, best first.

    Below the archive that was sent, or below the case's download folder, the
    outermost folder comes first: what is inside an archive can share a name
    with another attachment. When neither is known, the nearest folder comes
    first, so a general folder higher up ("Logs") cannot win over the capture's.
    """
    def parts(path: str) -> List[str]:
        return [part for part in re.split(r"[\\/]+", path) if part]

    folders = parts(_log_key(log_path))[:-1]
    archive = _archive_answer_key(log_path)
    if archive:
        return folders[len(parts(archive)) - 1:]
    case_folder = check_ips_utils.normalise_ips(case_nbr)
    if case_folder in folders:
        return folders[folders.index(case_folder) + 1:]
    return folders[::-1]


def attachment_time_for(log_path, case_nbr) -> str:
    """The issue time in the note of the attachment this log came out of, or "".

    An archive is extracted into a folder named after it, so one of the log's
    folders carries the attachment's name -- also when the archive was re-zipped
    under another name, because the original folder is then inside it. The first
    match decides even when its note states no time; another attachment's time
    is about another capture.
    """
    times = _remembered_attachment_times(case_nbr)
    if not times or not log_path:
        return ""
    by_folder = {}
    for name, stated in times.items():
        stem, ext = os.path.splitext(str(name))
        if ext.lower() in _ARCHIVE_EXTS:
            by_folder[_folder_spelling(stem)] = (name, stated)
    for folder in _folders_to_match(log_path, case_nbr):
        folder = _folder_spelling(folder)
        # "log (2).zip" is how a browser names a second download of log.zip.
        match = by_folder.get(folder) or by_folder.get(re.sub(r"_?\(\d+\)$", "", folder))
        if match:
            name, stated = match
            print(f"[ips] this log came from attachment '{name}' of "
                  f"{case_nbr}; its note says {stated or 'no time'}")
            return stated or ""
    return ""


def _organize_digest(raw_desc: str, first_ts=None, last_ts=None) -> str:
    """What one pre-pass was run over: the text, and the window it was dated in.

    The organizer stamps clock-only times with the log's dates, so the same
    description over another capture is a different answer -- reusing it put
    the first capture's dates on the second one's times and the range guard
    threw them all out.
    """
    def _day(ts) -> str:
        return ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else ""

    # "q1": bump when the organizer's output changes, so stored results are redone.
    material = f"{raw_desc or ''}|{_day(first_ts)}|{_day(last_ts)}|q1"
    return hashlib.sha1(material.encode("utf-8", "replace")).hexdigest()


def remembered_organized(case_nbr, raw_desc: str, first_ts=None, last_ts=None) -> dict:
    """The LLM pre-pass already run over this description for this log, or {}.

    Keyed on what it was run over, so an edited case description or another
    capture is organized again rather than answered from the old result.
    """
    if not raw_desc:
        return {}
    cached = _case_holder(_load_answers(), case_nbr).get(ORGANIZED_KEY)
    if not isinstance(cached, dict) or \
            cached.get("for") != _organize_digest(raw_desc, first_ts, last_ts):
        return {}
    data = cached.get("data")
    return dict(data) if isinstance(data, dict) else {}


def remember_organized(case_nbr, raw_desc: str, data: dict,
                       first_ts=None, last_ts=None) -> None:
    """Keep the pre-pass beside the case it was run for."""
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical or not raw_desc or not isinstance(data, dict) or not data:
        return
    if _write_case_holder(canonical, ORGANIZED_KEY,
                          {"for": _organize_digest(raw_desc, first_ts, last_ts),
                           "data": data}):
        print(f"[ips] kept the organized description for {canonical}; the next "
              f"conversation about it skips the LLM pass")


def candidates_for(log_path) -> List[str]:
    """Case numbers worth offering for this log, best guess first."""
    found = check_ips_utils.derive_ips_candidates(log_path)
    from_archive = str(_archive_answer(log_path).get("case_nbr") or "")
    if from_archive and from_archive not in found:
        found.insert(0, from_archive)
    attached = current_case_nbr()
    if attached and attached not in found and _session_answer_is_about(log_path):
        found.insert(0, attached)
    remembered = str(answer_for(log_path).get("case_nbr") or "")
    if remembered and remembered not in found:
        found.insert(0, remembered)
    return found


def candidate_sources(log_path) -> dict:
    """Where each offered candidate came from, so the answer keeps its origin.

    The candidate list mixes numbers read from the path with a remembered or
    session answer, and the client used to treat every one of them as path
    evidence: a number the user had typed in an earlier conversation came back
    as 'derived_from_path', and a path guess picked over a remembered answer
    was recorded as 'explicit'.
    """
    sources = {nbr: DERIVED_FROM_PATH for nbr in check_ips_utils.derive_ips_candidates(log_path)}
    archive = _archive_answer(log_path)
    if archive and archive["case_nbr"] not in sources:
        # Given for the archive this log came out of: keep how it was given.
        sources[archive["case_nbr"]] = archive["source"]
    attached = current_case_nbr()
    if attached and attached not in sources and _session_answer_is_about(log_path):
        sources[attached] = attributed_source()
    record = answer_for(log_path)
    remembered = str(record.get("case_nbr") or "")
    if remembered and record.get("source") in (EXPLICIT, DERIVED_FROM_PATH):
        # The stored answer says how it was given, whatever the path says now.
        sources[remembered] = record["source"]
    return sources


def source_for_answer(case_nbr, claimed: str, log_path) -> str:
    """The source to record for an answer, decided here rather than trusted.

    A remembered answer keeps the source it was given with. Otherwise a claim
    of 'derived_from_path' stands only if the number really is a case folder
    in this log's path; anything else the user supplied is 'explicit'.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    record = answer_for(log_path)
    if canonical and canonical == str(record.get("case_nbr") or "") \
            and record.get("source") in (EXPLICIT, DERIVED_FROM_PATH):
        return record["source"]
    if claimed == DERIVED_FROM_PATH and canonical in check_ips_utils.derive_ips_candidates(log_path):
        return DERIVED_FROM_PATH
    return EXPLICIT


def _from_answered_upload(log_path) -> bool:
    """Whether this log came out of a local upload answered in this conversation.

    The case is asked for once, where the work starts. A local upload or Send To
    is answered about the file that was sent, but the chatbot then loads a file
    made from it -- one extracted from the zip, the .log decoded from an .etl,
    the .hci.txt of a BT log -- under a path nobody was asked about, so the same
    question came up a second time inside the same piece of work.
    """
    uploaded = session.get("uploaded_source_path")
    key = _log_key(uploaded)
    return bool(key and session.get(_UPLOAD_ANSWER_KEY) == key
                and _placeholder_is_for(log_path))


def carry_upload_answer(source_path) -> None:
    """Carry this upload's confirmed answer to its extracted/decoded log.

    The analysis runs before the chatbot opens, sometimes in the Send To
    worker. A process-global set cannot reliably follow that hand-off (or
    distinguish two browsers), so the confirmed source key travels with the
    Flask session snapshot instead. A new conversation clears it.
    """
    key = _log_key(source_path)
    record = answer_for(source_path)
    if key and record.get("source") in (EXPLICIT, DERIVED_FROM_PATH, SKIPPED):
        session[_UPLOAD_ANSWER_KEY] = key
    else:
        session.pop(_UPLOAD_ANSWER_KEY, None)


def needs_ips(log_path) -> bool:
    """Whether the modal should block this log."""
    key = _log_key(log_path)
    if key and key in _answered_this_session:
        # Answered in this conversation, so only the session can have lost it.
        _apply_stored_answer(log_path)
        return _gate(False, "answered in this conversation", log_path)
    if key and _from_answered_upload(log_path):
        # The upload's answer is this log's answer for this conversation. It is
        # not stored against the log: a skip stored that way would outlive the
        # conversation and override a case given for the same upload later.
        _mark_answered(key)
        _apply_stored_answer(log_path)
        return _gate(False, "the upload it came from was answered "
                            f"({session.get('uploaded_source_path')})", log_path)
    if key and answer_for(log_path).get("source") == SKIPPED:
        # A confirmed "this log has no case" outlives the conversation and the
        # process. The user answered a question about the file, and that does
        # not stop being true when the app restarts or a new conversation
        # begins -- otherwise the same log is nagged about forever. A
        # remembered case number is deliberately not reapplied here: each new
        # conversation confirms that one again.
        _apply_stored_answer(log_path)
        return _gate(False, "stored as having no case number", log_path)
    if key:
        settled = settled_case_answer(log_path)
        if settled:
            # This log has been to IPS and come back with the case's
            # description and an issue time, in this conversation or an earlier
            # one. Re-confirming exists so a number is never inherited by the
            # next file; here the chatbot already names the case on screen and
            # offers the same way to change it, so the dialog only repeats it.
            _mark_answered(key)
            _remember_on_session(settled["case_nbr"], settled["source"], log_path)
            return _gate(False, f"already been to IPS as {settled['case_nbr']} "
                                f"({settled['source']}), facts on file", log_path)
    if not key:
        verdict = not current_case_nbr() and current_source() != SKIPPED
        return _gate(verdict, "no log path to go on", log_path)
    if current_source() == ABSENT:
        # Send To starts a fresh file in an existing browser session. A case
        # found by a previous case search does not establish this new file's
        # identity just because it happens to be in the same browser.
        pending = _log_key(session.get("sendto_pending_path"))
        previous_upload = _log_key(session.get("uploaded_source_path"))
        if pending == key and previous_upload and previous_upload != key:
            return _gate(True, "a new Send To in a window that held another file "
                               f"({session.get('uploaded_source_path')})", log_path)
        # A case that came from the case search rather than from this prompt.
        return _gate(not current_case_nbr(),
                     "nothing recorded by this prompt; using whatever the case "
                     "search left on the session", log_path)
    return _gate(True, "this conversation has not confirmed this log's case", log_path)


def prompt_state(log_path) -> dict:
    """Everything the client needs to decide whether and how to prompt."""
    _note_log_path(log_path)
    needed = needs_ips(log_path)
    candidates = candidates_for(log_path)
    mine = _session_answer_is_about(log_path)
    print(f"[ips] told the browser: needs_ips={needed} "
          f"case={(current_case_nbr() if mine else '') or '-'} "
          f"candidates={candidates or '-'}")
    return {
        "needs_ips": needed,
        "ips_candidates": candidates,
        # Per-candidate origin, so choosing one records how it was obtained
        # rather than the client guessing from the combined list.
        "ips_candidate_sources": candidate_sources(log_path),
        "suggested_ips": candidates[0] if candidates else "",
        # Reporting a case that was answered about a different log would have
        # the client show this conversation as already attributed.
        "case_nbr": current_case_nbr() if mine else "",
        "case_ref_source": current_source() if mine else ABSENT,
        # A skip is remembered against the path, so the dialog has to be able
        # to name the log it is about to mark as caseless.
        "log_path": str(log_path or ""),
    }


def blocking_state(log_path=None):
    """
    The prompt payload when this session may not start chatting yet, else None.

    The check lives on the server because the requirement is that the case
    number is always recorded, and a client-side dialog is only ever a
    suggestion — the same conversation can be reached from five entry points
    and from a restored session.
    """
    path = log_path if log_path is not None else (
        session.get("chatbot_log_path")
        or _last_prompted_log
        or app_config.last_analyzed_log_path
        or ""
    )
    if not needs_ips(path):
        return None
    state = prompt_state(path)
    state.update({
        "success": False,
        "ips_required": True,
        "log_path": path,
        "error": "Enter the IPS case number for this log before starting the conversation.",
    })
    return state


def _placeholder_is_for(log_path) -> bool:
    """Whether the session's local run is the run this log belongs to.

    A local_upload_/local_bsod_ context is only this log's own when the log is
    the file that was uploaded, a file decoded from it (x.etl -> x.etl.003.log),
    or a file in its extraction folder. Otherwise it is left over from an
    earlier upload, and its subject, attachments and download folder describe
    a different log.
    """
    key = _log_key(log_path)
    uploaded = _log_key(session.get("uploaded_source_path"))
    if not key or not uploaded:
        return False
    if key == uploaded or key.startswith(uploaded + "."):
        return True
    stem, ext = os.path.splitext(uploaded)
    if ext in _ARCHIVE_EXTS:
        folder = os.path.join(os.path.dirname(uploaded),
                              os.path.basename(stem).replace(" ", "_"))
        return key.startswith(folder + os.sep)
    return False


def _remember_on_session(canonical: str, source: str, log_path="") -> str:
    """Write one answer onto the session. Returns the canonical number, or ""."""
    session[SESSION_SOURCE_KEY] = source

    def own_placeholder(previous: str) -> bool:
        # With no log to check against, keep the earlier behaviour.
        return check_ips_utils.is_synthetic_case_nbr(previous) and (
            not log_path or _placeholder_is_for(log_path))

    raw = session.get("case_context") or {}
    have_context = isinstance(raw, dict) and bool(raw)

    if source == SKIPPED:
        if have_context:
            context = CaseContext.from_session(raw)
            previous = str(context.case_nbr or "")
            if own_placeholder(previous):
                # A local_upload_/local_bsod_ run is this log's own run. Its
                # name stays: the results page looks the extraction index up
                # by it, and it is not a case number, so it does not attribute
                # the conversation to anything.
                context.case_ref_source = SKIPPED
            else:
                # A real case on the context belongs to a different log. Its
                # subject, description, attachments and backend id went with
                # it, and /set_log may already have primed the agent from
                # them; keeping them meant a conversation confirmed to have no
                # case could still discuss the previous one.
                if previous:
                    _forget_case_on_agents("")
                context = CaseContext(wifi_or_bt=context.wifi_or_bt,
                                      files_coexist=context.files_coexist,
                                      case_nbr="", case_ref_source=SKIPPED)
            session["case_context"] = context.to_session()
        return ""

    context = CaseContext.from_session(raw) if have_context else CaseContext()
    previous = str(context.case_nbr or "")
    same_case = bool(previous) and check_ips_utils.normalise_ips(previous) == canonical
    # A local_upload_/local_bsod_ placeholder is a name for this log's run,
    # so what hangs off it -- the extraction folder, the attachment list --
    # describes the log being answered about and stays. One left over from an
    # earlier upload does not: it is treated like any other case's context.
    was_placeholder = own_placeholder(previous)

    if previous and not same_case and not was_placeholder:
        # A different real case. Its subject, description, attachments and
        # backend id describe that case, not this one; keeping them meant the
        # next analysis discussed the new case number using the old case's
        # summary. Start from a clean context, keeping only what is about the
        # log rather than the case.
        context = CaseContext(wifi_or_bt=context.wifi_or_bt,
                              files_coexist=context.files_coexist)
        _forget_case_on_agents(canonical)

    context.case_nbr = canonical
    context.case_ref_source = source
    session["case_context"] = context.to_session()

    # The usual case is an agent primed at /set_log with no case at all, and
    # only a *different* case was being handled above -- so after the answer
    # the session and Gather knew the number while the agent answering the
    # chat still had none. Point this session's primed agents at it.
    for agent in _primed_agents():
        ctx = getattr(agent, "issue_context", None)
        if isinstance(ctx, dict) and ctx and not check_ips_utils.normalise_ips(ctx.get("case_nbr")):
            ctx["case_nbr"] = canonical

    # The extracted-file index is keyed by case number, and the results page
    # looks it up by the number on the context. Renaming one without the other
    # leaves that page with nothing to show. A respelling of the same case is
    # a rename, and so is naming a placeholder run -- it is this log's
    # results either way. Moving to a different real case is not.
    if previous and previous != canonical and (same_case or was_placeholder):
        results = app_config.download_results.pop(previous, None)
        if results is not None:
            app_config.download_results[canonical] = results

    return canonical


# The issue-context fields a chatbot agent is primed with that belong to the
# case rather than to the log.
_AGENT_CASE_FIELDS = ("subject", "description", "issue_type", "attachment_time")


# ---------------------------------------------------------------------------
# Filling in the case the user named
# ---------------------------------------------------------------------------
# A case typed into the case search is looked up in IPS and classified; a case
# typed into this prompt was recorded as a bare number. So a Send To or a
# local upload with a perfectly good case number still showed "Unclassified",
# the agent analysed without the customer's description, and Gather stored no
# subject or issue type. enrich_attached_case does the light half of the case
# search for it: the one fact_case row from Snowflake (no PDF, no attachments)
# and the same LLM classifier. Anything that fails leaves the answer exactly
# as recorded -- the lookup is an improvement, never a precondition.
_case_facts: dict = {}              # case number -> {"fields": tuple, "classification": dict}
_case_facts_lock = threading.Lock()
_usage_accounted: set = set()       # cases whose lookup cost has been reported
_ENRICH_TIMEOUT_SEC = 20
# A timed-out Future cannot stop a Snowflake call that is already running.
# Reusing one worker and admitting only one lookup at a time keeps a hung
# backend bounded to one thread and zero queued lookups instead of leaking a
# new worker on every case attachment. The slot is released by the worker when
# the backend call really finishes, not when the caller stops waiting.
_case_lookup_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ips-case-lookup")
_case_lookup_slot = threading.BoundedSemaphore(1)
# The attachment notes are a second, optional query. On its own worker, so one
# that hangs costs the notes and not the case row already in hand.
_attachment_notes_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ips-attachment-notes")
_ATTACHMENT_NOTES_WAIT_SEC = 8
#: Kept free at the end of _ENRICH_TIMEOUT_SEC, so that waiting for the notes
#: never makes the caller give up on the case row.
_LOOKUP_RETURN_MARGIN_SEC = 2
#: How long the first read of a case stored without its notes waits for them.
#: The page reads the issue time once, so notes that arrive later are not shown.
_MISSING_NOTES_WAIT_SEC = 6
#: How long to queue behind a lookup that is already running. Shorter than
#: _ENRICH_TIMEOUT_SEC so waiting for the slot and then doing the work still
#: cannot outlast the patience a lookup of its own would have been given.
_LOOKUP_SLOT_WAIT_SEC = 5


class CaseLookupUnavailable(Exception):
    """The case could not be looked up now -- not that it has nothing to add.

    Raised rather than returned so the two cannot be confused by a caller
    that only checks for a falsy result. A case with no extra fields is a
    finished answer; a lookup that never ran is worth trying again, and the
    person should not be told the case was enriched when it was not.
    """


def _read_attachment_times(case_id, passwd) -> dict:
    """Attachment name -> the issue time its note in the case comments states."""
    from services.case_info_service import CaseService
    from services.chatbot.issue_context import issue_time_text_from_description

    _comments, attachment_info = CaseService._get_case_comments_from_snowflake(case_id, passwd)
    return {name: issue_time_text_from_description(info[1])
            for name, info in attachment_info.items()}


def _await_attachment_times(notes, canonical: str, wait_sec: float) -> Optional[dict]:
    """The notes query's answer, or None when it fails or takes too long."""
    try:
        return notes.result(timeout=max(0, wait_sec))
    except Exception as e:
        notes.cancel()
        print(f"[ips] attachment notes for {canonical} unavailable: "
              f"{type(e).__name__} {e}")
        return None


def _retry_attachment_times(canonical: str, facts: dict) -> dict:
    """Read the notes again for a cached case whose notes query had failed."""
    passwd = getattr(getattr(app_config, "key", None), "snowflake_passwd", None)
    if not passwd:
        return facts
    notes = _attachment_notes_pool.submit(_read_attachment_times, facts["fields"][0], passwd)
    times = _await_attachment_times(notes, canonical, _ATTACHMENT_NOTES_WAIT_SEC)
    if times is None:
        return facts
    facts = {**facts, "attachment_times": times}
    with _case_facts_lock:
        _case_facts[canonical] = facts
    return facts


def _lookup_case_facts(canonical: str) -> Optional[dict]:
    """Snowflake row, attachment note times and classification, cached per process."""
    with _case_facts_lock:
        cached = _case_facts.get(canonical)
    if cached:
        if cached.get("attachment_times") is None:
            return _retry_attachment_times(canonical, cached)
        return cached
    key = getattr(app_config, "key", None)
    passwd = getattr(key, "snowflake_passwd", None)
    if not passwd:
        raise CaseLookupUnavailable("Snowflake credentials are unavailable")
    llm = getattr(app_config, "llm_helper", None)

    # Wait for the slot rather than walking away from it. Refusing instantly
    # meant a case attached while any other lookup was in flight came back
    # with its number and nothing else -- no subject, no description, no
    # classification -- and the caller was told the attach succeeded, because
    # a skipped lookup is indistinguishable from a case with nothing to add.
    # Two Send To runs in a row are enough to overlap, and that is the normal
    # way to use it.
    #
    # The wait is bounded and shorter than _ENRICH_TIMEOUT_SEC, so a queued
    # lookup still cannot make the answer take longer than a lookup of its
    # own would have.
    if not _case_lookup_slot.acquire(timeout=_LOOKUP_SLOT_WAIT_SEC):
        print(f"[ips] case lookup for {canonical} gave up waiting: "
              f"another lookup held the slot for {_LOOKUP_SLOT_WAIT_SEC}s")
        raise CaseLookupUnavailable(canonical)

    # The lookup that held the slot may have been for this same case.
    with _case_facts_lock:
        cached = _case_facts.get(canonical)
    if cached:
        _case_lookup_slot.release()
        return cached

    def work():
        started = time.monotonic()
        try:
            from services.case_info_service import CaseService
            fields = CaseService._get_case_info_from_snowflake(canonical, passwd)
            if not fields:
                return None
            case_id, subject, _env, description, _backend, subcategory = fields
            notes = _attachment_notes_pool.submit(_read_attachment_times, case_id, passwd)
            usage = llm.empty_usage() if llm is not None else None
            classification = None
            if llm is not None:
                try:
                    classification = llm.classify_issue(
                        {"case_nbr": canonical, "subject": subject or "",
                         "description": description or "", "subcategory": subcategory or ""},
                        usage_accumulator=usage)
                except Exception as e:
                    # Classification is optional. Do not throw away a valid
                    # IPS row just because the second, LLM-based step failed.
                    print(f"[ips] classification for {canonical} unavailable: {e}")
            time_left = (_ENRICH_TIMEOUT_SEC - _LOOKUP_RETURN_MARGIN_SEC
                         - (time.monotonic() - started))
            attachment_times = _await_attachment_times(
                notes, canonical, min(_ATTACHMENT_NOTES_WAIT_SEC, time_left))
            return {"fields": fields, "classification": classification,
                    "attachment_times": attachment_times,
                    "usage": usage, "model": getattr(llm, "model", "") if llm else ""}
        finally:
            _case_lookup_slot.release()

    try:
        future = _case_lookup_pool.submit(work)
    except Exception as e:
        _case_lookup_slot.release()
        raise CaseLookupUnavailable(canonical) from e
    try:
        facts = future.result(timeout=_ENRICH_TIMEOUT_SEC)
    except FutureTimeoutError as e:
        # cancel() succeeds only if the worker has not started. If it is
        # already running, work() owns the slot until the backend returns.
        if future.cancel():
            _case_lookup_slot.release()
        print(f"[ips] case lookup for {canonical} timed out: {e}")
        # A backend too slow to answer has not told us the case is empty.
        raise CaseLookupUnavailable(canonical) from e
    except Exception as e:
        print(f"[ips] case lookup for {canonical} failed: {e}")
        raise CaseLookupUnavailable(canonical) from e
    if facts:
        with _case_facts_lock:
            _case_facts[canonical] = facts
    return facts


def _claim_usage_accounting(canonical: str) -> bool:
    """Whether this caller is the one to report the lookup's LLM cost.

    Marking the *lookup* as the fresh one left the classification unpaid-for
    whenever a prefetch ran it: the prefetch thread has no workflow to bill
    and discards the result, and the read that followed got the cached facts
    without the flag. The claim belongs to the first caller that uses them.
    """
    with _case_facts_lock:
        if canonical in _usage_accounted:
            return False
        _usage_accounted.add(canonical)
        return True


def cached_classification(case_nbr) -> Optional[dict]:
    """The classification already looked up for this case, without a lookup."""
    canonical = check_ips_utils.normalise_ips(case_nbr)
    with _case_facts_lock:
        facts = _case_facts.get(canonical) if canonical else None
    classification = (facts or {}).get("classification")
    return classification if isinstance(classification, dict) else None


def _apply_case_to_primed_agents(canonical: str, subject: str, description: str,
                                 issue_type: str) -> None:
    """Fill what an agent primed before the case details arrived is missing.

    The agent reads issue_context on every answer, so updating it is enough;
    no re-priming, which would reset the conversation.
    """
    for agent in _primed_agents():
        ctx = getattr(agent, "issue_context", None)
        # Primed agents only: an empty context is a boot-time template.
        if not isinstance(ctx, dict) or not ctx \
                or check_ips_utils.normalise_ips(ctx.get("case_nbr")) != canonical:
            continue
        ctx["subject"] = ctx.get("subject") or subject or ""
        ctx["description"] = ctx.get("description") or description or ""
        if issue_type:
            ctx["issue_type"] = issue_type


def enrich_attached_case(case_nbr) -> bool:
    """Fill the session's case from IPS and classify it, as the case search does.

    Only fields the context does not already hold are filled, so a case loaded
    through the case search is never overwritten. Returns whether anything was
    applied.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical or current_case_nbr() != canonical:
        return False
    facts = _lookup_case_facts(canonical)
    if not facts:
        return False
    # The answer may have changed while the lookup ran.
    if current_case_nbr() != canonical:
        return False

    case_id, subject, env_detail, description, backend_id, subcategory = facts["fields"]
    context = CaseContext.from_session(session.get("case_context") or {})
    context.id = context.id or case_id
    context.subject = context.subject or subject
    context.description = context.description or description
    context.env_detail = context.env_detail or env_detail or {}
    context.backend_id = context.backend_id or backend_id or ""
    context.subcategory = context.subcategory or subcategory
    session["case_context"] = context.to_session()

    classification = facts.get("classification")
    if isinstance(classification, dict) and classification.get("issue_type"):
        session["classification"] = classification

    remember_case_lookup(canonical, subject, description,
                         (classification or {}).get("issue_type", "")
                         if isinstance(classification, dict) else "",
                         subcategory, facts.get("attachment_times"))

    # The agent reads issue_context on every answer, so updating it is enough;
    # no re-priming, which would reset the conversation.
    _apply_case_to_primed_agents(
        canonical, context.subject, context.description,
        classification["issue_type"]
        if isinstance(classification, dict) and classification.get("issue_type")
        else "")

    # The classification is an LLM call; its cost is recorded the way the
    # case search records its own, so it is not the one untracked spend.
    usage = facts.get("usage") or {}
    if int(usage.get("llm_calls") or 0) > 0 and _claim_usage_accounting(canonical):
        try:
            from services import gather_service
            gather_service.record_feature_usage(
                workflow_id=session.get("gather_workflow_id", ""),
                feature_code="issue_time_prepass",
                model=facts.get("model") or "",
                usage=usage,
                issue=context.to_dict(),
                domain=context.wifi_or_bt or "wifi",
                trigger="ips_prompt_case_lookup",
                status="success",
            )
        except Exception:
            pass
    return True


def prefetch_case_facts(case_nbr) -> Optional[threading.Thread]:
    """Warm the lookup cache for a case attached without anybody being asked.

    The analysis that follows takes far longer than the lookup, so the wait is
    free here and the chatbot's first read finds the answer already made.
    Returns the thread doing the lookup, or None when there is nothing to do.
    """
    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical:
        return None
    with _case_facts_lock:
        cached = _case_facts.get(canonical)
        if cached and cached.get("attachment_times") is not None:
            print(f"[ips] prefetch for {canonical} not needed, already looked up")
            return None
    if remembered_case_lookup(canonical).get("description") \
            and _remembered_attachment_times(canonical) is not None:
        print(f"[ips] prefetch for {canonical} not needed, on file from an "
              f"earlier run")
        return None

    def warm():
        print(f"[ips] prefetch for {canonical} started")
        try:
            facts = _lookup_case_facts(canonical)
            if facts:
                # Onto disk from the thread as well, so the next run of the
                # app starts where this one left off rather than looking the
                # same case up again.
                _, subject, _, description, _, subcategory = facts["fields"]
                classification = facts.get("classification")
                remember_case_lookup(
                    canonical, subject, description,
                    (classification or {}).get("issue_type", "")
                    if isinstance(classification, dict) else "",
                    subcategory, facts.get("attachment_times"))
            print(f"[ips] prefetch for {canonical} done: "
                  f"{'IPS returned a row' if facts else 'IPS had no row for it'}")
        except Exception as e:
            print(f"[ips] prefetch for {canonical} skipped: {e}")

    thread = threading.Thread(target=warm, name=f"ips-prefetch-{canonical}", daemon=True)
    thread.start()
    return thread


def enrich_attached_case_if_needed() -> bool:
    """Look up a case the session was handed quietly, the first time it is read.

    A number typed into the prompt is enriched by the route that records it. A
    number taken from the path is attached without anybody being asked, so
    nothing enriched it, and the conversation opened knowing the case and none
    of what it says. Failure is not reported: the case is attached either way.
    """
    canonical = current_case_nbr()
    if not canonical:
        return False
    context = CaseContext.from_session(session.get("case_context") or {})
    if context.description or context.subject:
        return False
    remembered = remembered_case_lookup(canonical)
    with _case_facts_lock:
        in_memory = canonical in _case_facts
    # Only when this run has nothing in memory. enrich_attached_case is the
    # path that reports the classification's cost, and its lookup is a cache
    # read once a prefetch has run -- taking the disk branch over it would
    # save nothing and leave that LLM call unreported.
    if not in_memory and (remembered.get("description") or remembered.get("subject")):
        context.subject = context.subject or remembered["subject"]
        context.description = context.description or remembered["description"]
        # Without it case_wireless_domain() reads blank and a Wi-Fi case's
        # statement walks into the BT bot the restart was supposed to protect.
        context.subcategory = context.subcategory or remembered["subcategory"]
        session["case_context"] = context.to_session()
        # "Unclassified" is the placeholder a local upload seeds when nothing
        # was looked up yet, so it is a gap like an absent one, not an answer.
        held = session.get("classification")
        held_type = held.get("issue_type") if isinstance(held, dict) else ""
        if remembered.get("issue_type") and held_type in ("", "Unclassified", None):
            session["classification"] = {"issue_type": remembered["issue_type"]}
        # Same reason the lookup branch below does it: the page may already
        # have organized the empty description.
        session.pop("_issue_ai_quick", None)
        _apply_case_to_primed_agents(canonical, context.subject,
                                     context.description,
                                     remembered.get("issue_type", ""))
        print(f"[ips] {canonical} was looked up in an earlier conversation; "
              f"using what is on file instead of asking IPS again")
        # A case filed before its attachment notes were read: fetch them now.
        # Does nothing when they are already on file.
        lookup = prefetch_case_facts(canonical)
        if lookup is not None:
            lookup.join(_MISSING_NOTES_WAIT_SEC)
        return True
    print(f"[ips] {canonical} is on the session with nothing filled in; "
          f"looking it up now")
    try:
        applied = enrich_attached_case(canonical)
        if applied:
            # The page can already have organized the empty description, and
            # that summary is reused without checking whether a description
            # has since arrived. /api/ips/resolve drops it for the same reason.
            session.pop("_issue_ai_quick", None)
        print(f"[ips] quiet lookup of {canonical}: "
              f"{'details applied' if applied else 'IPS had nothing to add'}")
        return applied
    except CaseLookupUnavailable as e:
        print(f"[ips] quiet lookup of {canonical} could not run now: {e}")
        return False
    except Exception as e:
        print(f"[ips] quiet lookup of {canonical} hit a problem: {e}")
        return False


def _primed_agents() -> list:
    """Every agent that may be holding this session's case summary.

    The agents on app_config are boot-time templates. What /set_log actually
    primes is each profile's per-session clone, keyed by chatbot_session_id.
    The shared registry exposes those existing clones without importing route
    modules or depending on their filenames. Boot-time templates alone would
    leave the clone used by the next chat holding the previous case's notes.
    """
    sid = session.get("chatbot_session_id")
    agents = agents_for_session(sid or "")
    for name in ("log_chatbot_agent", "bt_chatbot_agent", "nw_analysis_agent"):
        agent = getattr(app_config, name, None)
        if agent is not None and all(agent is not a for a in agents):
            agents.append(agent)
    return agents


def _forget_case_on_agents(canonical: str) -> None:
    """Drop a previous case's summary from any agent primed with it.

    /set_log primes the agent from the session before the prompt is answered,
    so an agent can still be holding the last case's subject and description
    when the user names a different one. Clearing the session alone leaves the
    agent discussing the new case from the old case's notes.
    """
    for agent in _primed_agents():
        ctx = getattr(agent, "issue_context", None)
        if not isinstance(ctx, dict):
            continue
        held = check_ips_utils.normalise_ips(ctx.get("case_nbr"))
        if held == canonical:
            continue
        for key in _AGENT_CASE_FIELDS:
            ctx.pop(key, None)
        ctx["case_nbr"] = canonical
        reset = getattr(agent, "reset_conversation", None)
        if callable(reset):
            reset()
    # Every turn so far was about the case being replaced, and the next one
    # resumes the thread by id -- which re-adopts the detached agent a
    # finished analysis left behind, with that case's log, notes and history
    # intact. Nothing cleared above can reach that agent; dropping the id can.
    previous = session.pop("feedback_conversation_id", None)
    if previous:
        print(f"[ips] the case changed, so conversation {previous} is closed; "
              f"the next question starts a new one")
    forget_case_derived_session_keys()


#: Everything in the session that was derived from a particular case: its
#: attachment time, the issue time resolved from that, the LLM's summary of
#: its description, and its classification and IPS analysis -- all of which
#: _extract_issue_context would otherwise prime the next agent with.
#:
#: The _carried_issue_time* keys are deliberately absent: they are the time
#: the user picked for this log, not something the case supplied.
#:
#: Named because two callers need the same list and they are far apart. One
#: is a case being replaced in a live session; the other is Send To handing a
#: new file to a window that is already open, where the browser's session
#: still holds the previous file's answers. A second hand-written copy of
#: these five keys is how one of them ends up a key behind.
CASE_DERIVED_SESSION_KEYS = (
    "_attachment_time_cache",
    "_resolved_issue_time_cache",
    "_issue_ai_quick",
    "classification",
    "ai_ips_analysis",
)


def forget_case_derived_session_keys() -> None:
    """Drop everything the session inferred from whichever case it was on.

    Kept in step with the shared chatbot adapter's issue-context cache
    invalidation.
    """
    dropped = [key for key in CASE_DERIVED_SESSION_KEYS if session.pop(key, None) is not None]
    if dropped:
        print(f"[ips] dropped what the previous case left behind: {', '.join(dropped)}")


def _carry_answer_to_owning_upload(log_path, canonical: str, source: str) -> None:
    """Keep the upload's answer in step when its extracted log is re-answered.

    The answer given for the file that was sent outranks one stored against a
    file decoded out of it -- that is what stops the same piece of work being
    asked about twice. So changing the case on the decoded log alone was read
    back as the old number on the next request and silently undone.
    """
    if not _from_answered_upload(log_path):
        return
    uploaded = session.get("uploaded_source_path")
    if not uploaded or _log_key(uploaded) == _log_key(log_path):
        return
    remember_answer(uploaded, canonical, source)
    print(f"[ips] carried the answer for {log_path} back to the upload it was "
          f"decoded from: {uploaded}")


def attach(case_nbr: str, source: str, log_path="") -> str:
    """
    Record the user's answer on the session and against the log file.

    Returns the canonical case number, or "" for a skip. Raises ValueError when
    the answer is not usable, so the route can report it rather than storing a
    case number nobody can trace.
    """
    if source not in _SOURCES:
        raise ValueError(f"unknown case reference source: {source}")

    _note_log_path(log_path)
    key = _log_key(log_path)

    # Marked as answered only once there is an answer. Doing it here, before
    # the validation below, meant that typing something that is not a case
    # number opened the gate: the route reported 400, the set kept the log,
    # and needs_ips then found nothing in the store and returned False. The
    # conversation went ahead with case_ref_source still 'absent' -- the exact
    # silent gap this prompt exists to close -- and because the set is
    # module-level the log was never asked about again for the life of the
    # process.
    if source == SKIPPED:
        _mark_answered(key)
        remember_answer(log_path, "", SKIPPED)
        _carry_answer_to_owning_upload(log_path, "", SKIPPED)
        print(f"[ips] recorded: no case number, for {log_path}")
        return _remember_on_session("", SKIPPED, log_path)

    canonical = check_ips_utils.normalise_ips(case_nbr)
    if not canonical:
        print(f"[ips] refused {case_nbr!r} for {log_path}: not a case number")
        raise ValueError("Enter an 8-digit case number, for example 01010628.")

    _mark_answered(key)
    remember_answer(log_path, canonical, source)
    _carry_answer_to_owning_upload(log_path, canonical, source)
    print(f"[ips] recorded: {canonical} ({source}) for {log_path}")
    return _remember_on_session(canonical, source, log_path)
