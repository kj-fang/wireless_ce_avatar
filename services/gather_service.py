"""
Gather Service — usage-analytics sidecar.

Captures, on the first Send of a chatbot session, the session context the user
entered the chatbot with (Windows user name, date, CASE NUMBER and a short
summary of the case) plus the first question they asked. One tidy JSON file
per conversation is written to a shared "Gather" folder for later ingestion
into a backend database, so we can tally:

  * how many distinct people use the tool,
  * which CASE NUMBERs they worked on,
  * roughly what those cases were about,
  * how many tokens each conversation burned and what it cost in USD,
  * and how all of the above splits between the WiFi and BT chatbots.

Two calls per turn
------------------
``record_send()``  — at the START of a turn: who / which case / the question.
``record_usage()`` — at the END of a turn: tokens + settled USD cost.

They are separate because the token counts do not exist until the LLM has
finished; both merge into the same per-conversation file.

Design goals (mirrors feedback_service):
  * Independent of the chatbot agent — never blocks chat, never raises.
  * No DB. Flat JSON files only ("bronze" layer for a future DB load).
  * Writes happen on a background thread so the HTTP response isn't stalled
    by a slow / off-VPN SMB share.
  * Each record carries an integer `schema_version` so downstream ETL knows
    which parsing rules to apply when fields are added later.

Storage resolution order (cached for the process lifetime):
  1. Shared primary  (configs.path_configs.GATHER_DIR_prim)
  2. Shared backup   (configs.path_configs.GATHER_DIR_bkup)
  3. Local fallback  ``<avatarfiles_dir>/Gather``   (off-VPN / share down)

The shared UNCs are not written out in this file or logged in full — see
path_configs and ``_redact_path`` below.

Layout:  <root>/sessions/<user>/<conversation_id>.json            (exe)
         <root>/developer/sessions/<user>/<conversation_id>.json  (developer)
The flat root IS the exe location, exactly as before the split, so that cost
and adoption reporting can count real support traffic without developer runs
quietly inflating it. Only developer records move, and to a SIBLING folder
rather than a child: EXEs already deployed in the field keep writing to the
flat root, so every exe record — old build and new — stays in one place, and
the aggregate readers below (which list <root>/sessions without recursing)
keep finding exe records while naturally excluding developer ones. Every
record also states its own ``execution_mode``, so a file still describes
itself if it is ever moved.
The Beacon (Handsfree) rollup is the one reader that lists both: its server
runs from source, so the records it must count live under ``developer/``
(see ``_iter_handsfree_records``).
A per-user subfolder makes "how many distinct people" a simple folder count,
while attribution also travels inside every record (user_name field, and now
execution_mode) so a flat DB load can ignore the folder structure entirely.

Who writes
----------
Both builds record, and they record the same events: clicking AI on a case,
a chatbot Send, a feedback Submit. The packaged EXE writes to the flat root
as it always has, and a source checkout writes to ``developer/``. Separating
developer traffic by directory and by ``execution_mode`` is what keeps it out
of the support numbers, so a source run no longer has to stay silent to avoid
distorting them. A machine that must not collect at all sets
``INTELAVATAR_COLLECT_DEV=0``. See ``_collection_enabled``.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from configs import chat_domains
from configs.global_configs import app_config
from configs.llm_pricing import cost_for
from configs.path_configs import GATHER_DIR_prim, GATHER_DIR_bkup
from configs.version import __version__ as APP_VERSION
from utils import helpers
from utils import check_ips_utils


# Bump when the record structure changes (downstream ETL keys off this).
#   v1 - Initial usage record (user_name, date, case, log_path, issue_time,
#        messages[]).
#   v2 - Added send_count (incremented on every Send) + silver aggregate files
#        in <root>/aggregates/ (summary, users, cases, daily).
#   v3 - Added issue_time_window_minutes (the ±minutes window around issue_time
#        used for the Segment2 log slice; default 5).
#   v4 - Added LLM cost accounting: model, usage{} (token totals accumulated
#        over the conversation), cost_usd{} (settled at write time, with the
#        rates used), and turns[] (per-Send breakdown). `domain` is now passed
#        by the caller for real — BT sessions were never recorded before v4
#        because only the WiFi route called record_send().
#   v5 - Added a case workflow that exists before a chatbot conversation:
#        <root>/workflows/<user>/<workflow_id>.json.  It carries a generic
#        ai_invocations[] ledger (chatbot_turn, select_attachments_ai_summary,
#        issue_time_prepass) plus case-linked attachment inventory, selection,
#        and per-file download outcomes.  Chatbot session files retain their
#        v4 fields and gain workflow_id for a backwards-compatible join.
#   v6 - Split the overloaded legacy `domain` into case_domain (wifi/bt) and
#        agent_domain (wifi/nw/bt), added packaged app_version, durable turn
#        lifecycle status, and minimal feedback_submission linkage events.
#        A chatbot session file may also carry ai_invocations[]: an AI call
#        made with no case workflow open (NW opened straight from the home
#        page) has no workflow file to land in, so it lands on its
#        conversation instead of being dropped.
#
# The developer/ split (`execution_mode`, below) deliberately does NOT bump
# this: it adds one optional field, and one directory level for developer runs
# only, and changes the meaning of no existing field. The collector accepts
# records with and without execution_mode, and reads the flat root as "exe".
#
# Beacon (Handsfree) post events do not bump it either: they are a NEW record
# kind in a folder of its own (<root>/handsfree_posts/<user>/<id>.json), no
# existing record changes, and the kind versions itself with
# `handsfree_post_version` (see record_handsfree_post).
GATHER_SCHEMA_VERSION = 6

# Version of the "handsfree_post" record, independent of the schema above.
#   v1 - who posted which draft from which page, with what outcome; the text
#        Beacon suggested, the text that was posted, and a line-level summary
#        of the reviewer's edit.
HANDSFREE_POST_VERSION = 1

# Version of the "handsfree_event" / "handsfree_listed_day" records - the steps
# of a Beacon draft's life BEFORE the post, in a folder of their own
# (<root>/handsfree_events/<user>/<id>.json). Like the post record they are a
# new kind, change no existing record, and so do not bump the schema above.
#   v1 - processed (the server queued or skipped a case), viewed (a reviewer
#        opened a draft, from which page, for how long), edit_saved, rejected,
#        handoff, log_folder; and one "listed" file per user and day naming
#        the drafts that were shown in that reviewer's queue.
HANDSFREE_EVENT_VERSION = 1

# Bucket for records that carry no domain, rather than assuming the busiest
# one. Defaulting these to "wifi" made real wifi traffic indistinguishable
# from "we don't know" — every pre-v4 record on the share has no domain, so
# they were silently inflating the wifi numbers.
UNKNOWN_DOMAIN = "unknown"

_MAX_DESC_CHARS = 2000        # keep the case summary compact for the DB
_MAX_MSG_CHARS = 4000         # cap the stored first question
_MAX_TURNS = 200              # cap turns[] so a long conversation can't bloat the file
_MAX_INVOCATIONS = 500        # bounded feature ledger per case workflow
_MAX_ATTACHMENT_FILES = 1000  # defensive cap for unusually large cases
# A full-analysis draft with its Echo section runs to ~21,000 characters on
# real cases; the cap is a guard against a runaway text, not a trim.
_MAX_POST_CHARS = 60000       # cap each stored Beacon draft text (suggested / posted)
_MAX_EDIT_LINES = 200         # cap the removed / added line lists of an edit summary
_MAX_EDIT_LINE_CHARS = 500    # cap one line in those lists
_MAX_DIFF_LINES = 2000        # lines of each text an edit summary compares
_DIFF_EXACT_CELLS = 250_000   # changed-part size (lines x lines) still compared line for line

# Minimum seconds between async aggregate rebuilds (per process). Each write
# schedules a rebuild but only one runs per cooldown window, so a burst of
# Sends doesn't fan out into a burst of full-scan rebuilds.
#
# The cooldown is per process, so the load on the share scales with the number
# of concurrent EXEs: N users means up to N full scans per window. A rebuild
# reads every session, workflow and feedback event over SMB, so keep this
# generous — the aggregates are a convenience rollup, not a live dashboard,
# and every consumer can also call rebuild_aggregates() on demand. Only
# coarse events (a finished turn, a case starting) schedule one; lifecycle and
# feedback writes deliberately do not.
_AGG_COOLDOWN_SEC = 600

# Record kinds that live under the mode sub-root, one file per id, per user.
_RECORD_DIRS = ("sessions", "workflows", "feedback_submissions", "handsfree_posts",
                "handsfree_events")

# Which build produced a record. Reporting has to tell support traffic from
# developer traffic and a flat tree cannot: both landed in the same folders.
# Exe records stay in the flat root and developer records move beside it (see
# `_root_for_mode`); either way the record carries its mode in its own
# `execution_mode` field, so a file still describes itself if it is moved.
EXE_MODE = "exe"
DEVELOPER_MODE = "developer"
_EXECUTION_MODES = (EXE_MODE, DEVELOPER_MODE)

# Escape hatch for a source checkout that must not collect at all. Collection
# is ON by default for both builds; setting this to one of the "off" values
# turns it off for source runs only, since the packaged EXE that support runs
# on is not optional. An environment variable rather than a config file, so
# the choice is per machine and leaves no trace in the repository.
_DEV_COLLECT_ENV = "INTELAVATAR_COLLECT_DEV"
_DEV_COLLECT_OFF = {"0", "false", "no", "off"}

# How long to keep buffering locally before re-probing an unreachable share.
# Probing costs up to 8 s per candidate path, and it only ever runs on a
# background writer thread, so this trades a little staleness for not paying
# that cost on every single write while the share is down.
_ROOT_REPROBE_SEC = 300

_root_cache: Optional[Path] = None
# Set only when *we* fell back to local buffering. While this is non-None the
# share gets re-probed periodically and the local records are drained up on
# the first success. Callers that pin _root_cache directly (tests) leave it
# None and keep the old resolve-once behaviour.
_outbox_root: Optional[Path] = None
_root_probed_at: float = 0.0
_root_lock = threading.Lock()

_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}

_agg_lock = threading.Lock()
_last_agg_at: float = 0.0

# One-shot guard for the developer-run collection notice below.
_dev_notice_lock = threading.Lock()
_dev_notice_shown = False


def _redact_path(p: Any) -> str:
    """Hide the full SMB UNC in any log line: keep just ``\\<host>\\…\\<leaf>``."""
    s = str(p or "")
    if s.startswith("\\\\"):
        parts = s.lstrip("\\").split("\\")
        if len(parts) >= 2:
            return rf"\\{parts[0]}\…\{parts[-1]}"
    return s


def _current_user() -> str:
    """Best-effort Windows username; sanitised so it can be a folder name."""
    try:
        u = getpass.getuser() or os.environ.get("USERNAME", "") or "anon"
    except Exception:
        u = os.environ.get("USERNAME", "") or "anon"
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", u).strip("._-") or "anon"
    return safe


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _safe_id(value: Any) -> str:
    """Filesystem-safe conversation id (defends against path traversal)."""
    s = str(value or "").strip()
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", s)
    return s[:128] or "unknown"


def _execution_mode() -> str:
    """Which build is running: ``exe`` (packaged) or ``developer`` (source).

    Single source of truth for both the directory level on the share and the
    `execution_mode` field inside every record, so the two cannot disagree.
    """
    return EXE_MODE if getattr(sys, "frozen", False) else DEVELOPER_MODE


def _collection_enabled() -> bool:
    """Whether this process may write Gather records at all.

    Both builds collect. The packaged EXE always has; a source checkout now
    does too, so running from source produces the same telemetry as the EXE —
    which is the point of the mode split: developer traffic is kept out of the
    support numbers by living in ``developer/`` and by saying so in
    `execution_mode`, not by being thrown away. A machine that must not
    collect sets INTELAVATAR_COLLECT_DEV to one of `_DEV_COLLECT_OFF`; the
    packaged EXE ignores it.
    """
    if _execution_mode() == EXE_MODE:
        return True
    return os.environ.get(_DEV_COLLECT_ENV, "").strip().lower() not in _DEV_COLLECT_OFF


def _announce_developer_collection() -> None:
    """Print once that a source run is collecting, and how to stop it.

    The packaged EXE has always collected and stays silent about it. A source
    run did NOT collect before this change, so starting to do so must not be
    silent: whoever launched the app should see it happen, and see the opt-out,
    without having to read the repository or remember a pull request.
    """
    global _dev_notice_shown
    if _dev_notice_shown or _execution_mode() == EXE_MODE:
        return
    with _dev_notice_lock:
        if _dev_notice_shown:
            return
        _dev_notice_shown = True
    print(f"[gather] source run — usage telemetry is being collected into "
          f"{DEVELOPER_MODE}/ (set {_DEV_COLLECT_ENV}=0 to opt out)")


def _root_for_mode(root: Path, mode: str) -> Path:
    """Where records of ``mode`` live under ``root``.

    ``exe`` resolves to the flat root itself, not to an ``exe/`` folder. Field
    EXEs already write there and will keep doing so for as long as people run
    them, so anchoring new exe records to the same place keeps every exe
    record in one tree instead of splitting it across two for years. It also
    leaves the aggregate readers working unchanged: they list <root>/sessions
    without recursing, and ``developer/`` is a sibling of it, not a child.
    """
    return root if mode == EXE_MODE else root / mode


def _mode_root(root: Path) -> Path:
    """This process's sub-root: the flat root, or ``<root>/developer``."""
    return _root_for_mode(root, _execution_mode())


def _ensure_layout(root: Path) -> Path:
    """Create this process's record folders; returns the unchanged root."""
    mode_root = _mode_root(root)
    for sub in _RECORD_DIRS:
        (mode_root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _local_root() -> Path:
    base = getattr(app_config, "avatarfiles_dir", None)
    return Path(base) / "Gather" if base else Path.cwd() / "data" / "Gather"


def _record_stamp(path: Path) -> str:
    """Last-written marker of a record file, for outbox collision resolution."""
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        return str(rec.get("updated_at") or rec.get("submitted_at") or "")
    except Exception:
        return ""


def _merged_listed_day(src: Path, dst: Path) -> Optional[dict]:
    """The union of a buffered and a shared "drafts shown today" file
    (record_handsfree_listed), or None when either is not one.

    Every other record is a whole snapshot, so the later file is the whole
    truth. This one is a running list: the copy written while the share was
    down names only the drafts shown during the outage, and the shared copy
    only those shown before it. Neither replaces the other - the day's list
    is both, and a draft named in both keeps its earlier time."""
    try:
        local = json.loads(src.read_text(encoding="utf-8"))
        shared = json.loads(dst.read_text(encoding="utf-8"))
    except Exception:
        return None
    for rec in (local, shared):
        if (not isinstance(rec, dict) or rec.get("record_type") != "handsfree_listed_day"
                or not isinstance(rec.get("drafts"), dict)):
            return None
    newer, older = ((local, shared)
                    if str(local.get("updated_at") or "") > str(shared.get("updated_at") or "")
                    else (shared, local))
    drafts = dict(older["drafts"])
    for draft_id, info in newer["drafts"].items():
        had = drafts.get(draft_id)
        was = _iso_ts((had or {}).get("at")) if isinstance(had, dict) else None
        now = _iso_ts((info or {}).get("at")) if isinstance(info, dict) else None
        if had is None or was is None or (now is not None and now < was):
            drafts[draft_id] = info
    return {**newer, "drafts": dict(list(drafts.items())[:_MAX_LISTED_PER_DAY])}


def _drain_kind(src_dir: Path, dst_dir: Path) -> tuple[int, int, int]:
    """Move one buffered ``<kind>`` folder up to its place on the share."""
    moved = stale = failed = 0
    if not src_dir.is_dir():
        return moved, stale, failed
    for user_dir in src_dir.iterdir():
        if not user_dir.is_dir():
            continue
        for f in user_dir.glob("*.json"):
            dst = dst_dir / user_dir.name / f.name
            try:
                merged = _merged_listed_day(f, dst) if dst.exists() else None
                if merged is not None:
                    _write_json_atomic(dst, merged)
                    f.unlink()
                    moved += 1
                    continue
                if dst.exists() and _record_stamp(f) <= _record_stamp(dst):
                    f.unlink()
                    stale += 1
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_suffix(dst.suffix + ".tmp")
                tmp.write_bytes(f.read_bytes())
                tmp.replace(dst)
                f.unlink()
                moved += 1
            except Exception:
                failed += 1
    return moved, stale, failed


def _drain_outbox(local: Path, share: Path) -> None:
    """Move records buffered while the share was down onto the share.

    Every record is a whole-file snapshot at ``<kind>/<user>/<id>.json`` under
    its mode's root, so moving one is idempotent and needs no transaction.
    Each machine only ever writes its own user folder, so a collision means
    the same machine reached the share between two writes of the same record;
    the later snapshot wins because a record is always rewritten in full.
    The one exception is the per-day list of drafts shown to a reviewer,
    which grows through the day: its two copies are joined
    (_merged_listed_day), never replaced.

    Every mode is drained, not only this process's own: whichever run reaches
    the share first should deliver everything the machine has buffered. Both
    sides of every pair come from `_root_for_mode`, so the local outbox and
    the share can never disagree about where a mode lives — and a record
    buffered before the split, which sits in the flat local root, is simply
    the exe case.
    """
    if local == share or not local.exists():
        return
    pairs = [(_root_for_mode(local, mode) / kind, _root_for_mode(share, mode) / kind)
             for mode in _EXECUTION_MODES for kind in _RECORD_DIRS]
    # Transitional: an earlier revision of this change buffered exe records
    # under local/exe/. Only a machine that ran that revision can have such a
    # folder, so drain it rather than strand it, and drop this once none do.
    pairs += [(local / EXE_MODE / kind, _root_for_mode(share, EXE_MODE) / kind)
              for kind in _RECORD_DIRS]
    moved = stale = failed = 0
    for src_dir, dst_dir in pairs:
        kind_moved, kind_stale, kind_failed = _drain_kind(src_dir, dst_dir)
        moved += kind_moved
        stale += kind_stale
        failed += kind_failed
    if moved or stale or failed:
        print(f"[gather] outbox drained: {moved} uploaded, {stale} already current, "
              f"{failed} left for the next attempt")


def _resolve_root() -> Path:
    """Resolve the Gather root, preferring the share and retrying if it's down.

    A share that was unreachable at startup used to strand every record of
    that run in a local folder with no path back — silently, since a write
    that lands somewhere still looks like a success. The local folder is now
    an outbox: the share is re-probed every ``_ROOT_REPROBE_SEC`` and anything
    buffered locally is moved up on the first success.
    """
    global _root_cache, _outbox_root, _root_probed_at
    # Reached only from a write path, so this fires the first time this process
    # actually records something — not merely because the app started.
    _announce_developer_collection()
    if _root_cache is not None and _outbox_root is None:
        return _root_cache
    with _root_lock:
        if _root_cache is not None and _outbox_root is None:
            return _root_cache
        now = time.time()
        if _root_cache is not None and now - _root_probed_at < _ROOT_REPROBE_SEC:
            return _root_cache          # share was down recently — keep buffering
        _root_probed_at = now

        share = helpers.get_load_path(GATHER_DIR_prim, GATHER_DIR_bkup)
        if share:
            try:
                root = _ensure_layout(Path(share))
                if _outbox_root is not None:
                    _drain_outbox(_outbox_root, root)
                    _outbox_root = None
                _root_cache = root
                print(f"[gather] using shared root: {_redact_path(root)}")
                return root
            except Exception as e:
                print(f"[gather] shared root unwritable ({_redact_path(share)}): {e}")

        if _root_cache is None:
            _outbox_root = _ensure_layout(_local_root())
            _root_cache = _outbox_root
            print(f"[gather] share unavailable — buffering locally at "
                  f"{_redact_path(_root_cache)}, will retry every {_ROOT_REPROBE_SEC}s")
        return _root_cache


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
        return lock


def _conversation_path(conversation_id: str, user: str) -> Path:
    root = _mode_root(_resolve_root())
    user_dir = root / "sessions" / _safe_id(user)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir / f"{_safe_id(conversation_id)}.json"


def _workflow_path(workflow_id: str, user: str) -> Path:
    root = _mode_root(_resolve_root())
    user_dir = root / "workflows" / _safe_id(user)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir / f"{_safe_id(workflow_id)}.json"


def _feedback_submission_path(feedback_event_id: str, user: str) -> Path:
    root = _mode_root(_resolve_root())
    user_dir = root / "feedback_submissions" / _safe_id(user)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir / f"{_safe_id(feedback_event_id)}.json"


def _handsfree_post_path(post_event_id: str, user: str) -> Path:
    root = _mode_root(_resolve_root())
    user_dir = root / "handsfree_posts" / _safe_id(user)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir / f"{_safe_id(post_event_id)}.json"


def _handsfree_event_path(event_id: str, user: str) -> Path:
    root = _mode_root(_resolve_root())
    user_dir = root / "handsfree_events" / _safe_id(user)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir / f"{_safe_id(event_id)}.json"


def _agent_domain(value: Any) -> str:
    # The accepted set lives in configs/chat_domains.py, next to the storage
    # domains, so adding a profile is one file to edit rather than three to
    # remember. An agent whose name is not registered is recorded as unknown
    # rather than guessed at, because a wrong label is worse here than an
    # honest gap: it would quietly add that agent's turns to another's totals.
    value = str(value or "").strip().lower()
    return value if chat_domains.is_agent_domain(value) else UNKNOWN_DOMAIN


def _names_a_case(issue: Optional[dict]) -> bool:
    """Whether this issue context refers to a real case at all.

    A local upload with no case number is given a synthetic one so the rest
    of the pipeline has something to key on; it is a placeholder, not a case.
    """
    case_nbr = str((issue or {}).get("case_nbr") or "").strip()
    return bool(case_nbr) and not check_ips_utils.is_synthetic_case_nbr(case_nbr)


def _case_domain(issue: Optional[dict], explicit: str = "") -> str:
    issue = issue if isinstance(issue, dict) else {}

    # No case, no case technology -- whatever else the context claims, and
    # before anything else is consulted. Two different paths arrive here
    # without a case: the homepage links open a chatbot with no case at all,
    # and a local upload is minted a synthetic case number by the parser,
    # which also sets wifi_or_bt from the files it found. Reading the stated
    # value first would keep exactly the case-less runs this is here to
    # exclude, and the technology rollup would go on counting sessions that
    # were never about a case.
    if not _names_a_case(issue):
        return UNKNOWN_DOMAIN

    stated = str(issue.get("wifi_or_bt") or "").strip().lower()
    if stated in {"wifi", "bt"}:
        return stated

    value = str(explicit or "").strip().lower()
    return value if value in {"wifi", "bt"} else UNKNOWN_DOMAIN



def _case_domain_hint(domain) -> str:
    """The agent domain, but only when running that agent implies a technology.

    A case record's own `wifi_or_bt` is essentially never populated, so
    `_case_domain` settles on "unknown" unless something stands in for it.
    The Wi-Fi and Bluetooth agents can: each is opened for a problem in its
    own technology. NW and Linux cannot -- NW reads a sleep-study report,
    which may not be wireless at all, and Linux is the Generic Log Analysis
    Agent, pointed at whatever log the user has.

    Returns "" for those, so the caller falls through to "unknown" rather
    than claiming a technology the session never established.
    """
    return str(domain or "") if chat_domains.implies_case_technology(domain) else ""


_CASE_REF_SOURCES = {"explicit", "derived_from_path", "skipped", "absent"}


def _with_case_ref(issue: Optional[dict]) -> Optional[dict]:
    """The issue, with the session's case answer attached if it names none.

    Most callers pass a chatbot's issue context, which carries case_nbr but
    never case_ref_source -- it cannot, because the same dict is splatted into
    prime_with_context(), which takes five fixed arguments. So a confirmed
    "no case" never reached a Gather record: the source was inferred as
    'absent', and the collector then fell back to reading a case folder out
    of the log path, overriding the user's answer. The answer lives on the
    session, and Gather writes happen on worker threads that cannot read it,
    so it is taken here, on the calling request, before the work is handed
    off. The caller's dict is copied, never changed.
    """
    if not isinstance(issue, dict) or issue.get("case_ref_source"):
        return issue
    try:
        from flask import has_request_context
        if not has_request_context():
            return issue
        from services import check_ips_service
        if check_ips_service.current_source() == check_ips_service.SKIPPED:
            return {**issue, "case_ref_source": "skipped"}
        attached = check_ips_service.current_case_nbr()
        if attached and attached == check_ips_utils.normalise_ips(issue.get("case_nbr")):
            return {**issue, "case_ref_source": check_ips_service.attributed_source()}
    except Exception:
        pass
    return issue


def _carries_case_ref(fn):
    """Decorate a public record_* entry point so its issue carries the answer."""
    import functools
    import inspect
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # Only the binding is guarded. A TypeError raised by the recorder
        # itself is a real failure, and catching it here would call the
        # recorder a second time and write the record twice.
        try:
            bound = signature.bind_partial(*args, **kwargs)
        except TypeError:
            return fn(*args, **kwargs)
        if "issue" in bound.arguments:
            bound.arguments["issue"] = _with_case_ref(bound.arguments["issue"])
        return fn(*bound.args, **bound.kwargs)
    return wrapper


def _refresh_case(record: dict, issue: Optional[dict], log_path: str = "") -> None:
    """Rewrite a record's case and keep its case_ref_source in step with it.

    Records are refreshed with the latest issue on later calls, and the case
    used to be replaced while the source was left alone -- so a case could
    change under a source describing a different one. The rule: a source the
    issue states wins; if the case number changed, the source is inferred
    again for the new one; otherwise the known source stays, because a later
    call's issue (a chatbot's, say) usually states none and inferring from it
    would replace a known answer with a guess.
    """
    if not issue:
        return
    previous = str((record.get("case") or {}).get("case_nbr") or "")
    record["case"] = _clean_case(issue)
    declared = str(issue.get("case_ref_source") or "").strip().lower() \
        if isinstance(issue, dict) else ""
    if declared in _CASE_REF_SOURCES:
        record["case_ref_source"] = declared
    elif not record.get("case_ref_source") or record["case"]["case_nbr"] != previous:
        record["case_ref_source"] = _case_ref_source(
            issue, log_path or record.get("log_path") or "")


def _case_ref_source(issue: Optional[dict], log_path: str = "") -> str:
    """
    How this session came to be attached to its case number.

    Kept alongside the number itself because "no case" and "a case we guessed
    from the folder name" are not the same claim, and only the first should
    count against the share of work that went untracked.
    """
    issue = issue if isinstance(issue, dict) else {}
    declared = str(issue.get("case_ref_source") or "").strip().lower()
    if declared in _CASE_REF_SOURCES:
        return declared

    nbr = str(issue.get("case_nbr") or "").strip()
    if not nbr or check_ips_utils.is_synthetic_case_nbr(nbr):
        return "absent"
    canonical = check_ips_utils.normalise_ips(nbr)
    if canonical and canonical == check_ips_utils.derive_ips_from_path(log_path):
        return "derived_from_path"
    return "explicit"


def _clean_case(issue: Optional[dict]) -> dict:
    """Pull a tidy, compact case summary out of the issue context dict."""
    issue = issue if isinstance(issue, dict) else {}
    desc = str(issue.get("description") or "").strip()
    if len(desc) > _MAX_DESC_CHARS:
        desc = desc[:_MAX_DESC_CHARS] + "…"
    return {
        # Zero-padded, so 1010628 and 01010628 are one case in the warehouse
        # rather than two rows that every GROUP BY splits apart. Anything that
        # is not a case number (a local_upload_ placeholder) is left alone.
        "case_nbr": check_ips_utils.normalise_ips(issue.get("case_nbr"))
                    or str(issue.get("case_nbr") or "").strip(),
        "subject": str(issue.get("subject") or "").strip(),
        "issue_type": str(issue.get("issue_type") or "").strip(),
        "description": desc,
    }


def _new_record(
    conversation_id: str,
    workflow_id: str,
    session_id: str,
    user: str,
    issue: Optional[dict],
    log_path: str,
    issue_time: str,
    issue_time_window_minutes: Optional[int],
    domain: str,
) -> dict:
    now = _now_iso()
    return {
        "schema_version": GATHER_SCHEMA_VERSION,
        "record_type": "chatbot_session",
        "conversation_id": _safe_id(conversation_id),
        "workflow_id": _safe_id(workflow_id) if workflow_id else "",
        "session_id": session_id or "",
        "user_name": user,                  # required attribution
        "date": _today(),                   # required local date (YYYY-MM-DD)
        "created_at": now,
        "updated_at": now,
        "app_version": APP_VERSION,
        "execution_mode": _execution_mode(),
        # `domain` remains the pre-v6 agent-domain field for existing ETL.
        "domain": domain or UNKNOWN_DOMAIN,
        "agent_domain": _agent_domain(domain),
        # The case's own `wifi_or_bt` is essentially never populated, so without
        # the agent as fallback this settles on "unknown". wifi_chatbot and
        # bt_chatbot only ever run on their own technology; `nw` is genuinely
        # ambiguous and _case_domain already rejects it.
        "case_domain": _case_domain(issue, _case_domain_hint(domain)),
        "case": _clean_case(issue),
        "case_ref_source": _case_ref_source(issue, log_path),
        "log_path": log_path or "",
        "issue_time": issue_time or "",
        # ±minutes window around issue_time used for the Segment2 log slice
        # (sidebar-adjustable; default 5). None when not supplied.
        "issue_time_window_minutes": issue_time_window_minutes,
        "messages": [],
        "message_count": 0,    # number of question texts stored (<=1)
        "send_count": 0,       # total Sends on this conversation (for stats)
        # v4 cost accounting — filled in by record_usage() once the turn ends.
        # record_send() runs BEFORE the LLM does any work, so nothing is known
        # about tokens at this point.
        "model": "",
        "usage": _empty_usage(),
        "cost_usd": _empty_cost(),
        "turns": [],
    }


def _empty_usage() -> dict:
    return {
        "llm_calls": 0,
        "input_tokens": 0,        # uncached prompt tokens
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def _empty_cost() -> dict:
    # `total: None` (not 0.0) means "not priced" — an unknown model must not
    # look like a free conversation. Only record_usage() sets real numbers.
    return {
        "input": 0.0,
        "cache": 0.0,
        "output": 0.0,
        "total": None,
        "pricing_version": "",
        "rate_input_per_mtok": None,
        "rate_output_per_mtok": None,
    }


_TURN_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}

# A turn is written by two unordered threads: the route reports the outcome it
# saw, and the usage worker settles tokens milliseconds later with its own
# default of "completed". Rank the states so the more specific outcome wins
# regardless of arrival order — a late success must never erase a Stop or an
# exception, while a late failure may still overwrite an assumed success.
_TURN_STATUS_RANK = {"started": 0, "completed": 1, "failed": 2, "cancelled": 3}


def _upsert_turn(
    record: dict,
    *,
    turn_id: str,
    status: str,
    model: str = "",
    usage: Optional[dict] = None,
    cost_usd: Optional[float] = None,
    latency_ms: Optional[int] = None,
    error_code: str = "",
) -> dict:
    """Create/update one v6 turn without letting late success erase cancel."""
    safe_turn_id = _safe_id(turn_id) if turn_id else ""
    turns = record.get("turns") if isinstance(record.get("turns"), list) else []
    turn = next(
        (item for item in turns if isinstance(item, dict)
         and safe_turn_id and item.get("turn_id") == safe_turn_id),
        None,
    )
    now = _now_iso()
    if turn is None:
        turn = {
            "turn_id": safe_turn_id,
            "ts": now,
            "started_at": now,
            "completed_at": None,
            "status": "started",
            "error_code": "",
            "latency_ms": None,
            "model": "",
            "llm_calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "cost_usd": None,
        }
        turns.append(turn)

    wanted = "completed" if status == "success" else status
    wanted = wanted if wanted in ({"started"} | _TURN_TERMINAL_STATUSES) else "started"
    current = str(turn.get("status") or "started")
    # Stop and exceptions are authoritative for the user-visible turn. A usage
    # worker may finish milliseconds later and still books tokens/cost, but it
    # must not relabel that turn successful.
    if _TURN_STATUS_RANK.get(wanted, 0) >= _TURN_STATUS_RANK.get(current, 0):
        turn["status"] = wanted
    if wanted in _TURN_TERMINAL_STATUSES:
        turn["completed_at"] = turn.get("completed_at") or now
    if model:
        turn["model"] = str(model)
    if isinstance(usage, dict):
        normalised = _normalise_usage(usage)
        for key in (
            "llm_calls", "input_tokens", "cache_read_tokens",
            "cache_write_tokens", "output_tokens",
        ):
            turn[key] = normalised[key]
    if cost_usd is not None:
        turn["cost_usd"] = cost_usd
    if latency_ms is not None:
        try:
            turn["latency_ms"] = max(0, int(latency_ms))
        except (TypeError, ValueError):
            pass
    if error_code:
        turn["error_code"] = str(error_code)[:120]
    record["turns"] = turns[-_MAX_TURNS:]
    return turn


def new_workflow_id() -> str:
    """Return an opaque identifier for one case-analysis workflow."""
    return str(uuid.uuid4())


def _normalise_usage(usage: Optional[dict]) -> dict:
    src = usage if isinstance(usage, dict) else {}

    def _n(key: str) -> int:
        try:
            return max(0, int(src.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    out = {key: _n(key) for key in _empty_usage()}
    # Some lightweight callers provide the token buckets but not total_tokens.
    if not out["total_tokens"]:
        out["total_tokens"] = (
            out["input_tokens"] + out["cache_read_tokens"]
            + out["cache_write_tokens"] + out["output_tokens"]
        )
    return out


def _attachment_name(item: Any) -> str:
    if isinstance(item, (list, tuple)) and item:
        return str(item[0] or "").strip()
    if isinstance(item, dict):
        return str(item.get("name") or item.get("filename") or "").strip()
    return str(item or "").strip()


def _new_attachment_file(name: str) -> dict:
    return {
        "name": name,
        "discovered": True,
        "selected": False,
        "download_status": "not_attempted",
        "bytes": None,
        "latency_ms": None,
        "attempt_count": 0,
        "error_code": "",
        "updated_at": _now_iso(),
    }


def _reconcile_attachment_audit(audit: dict) -> None:
    files = audit.get("files") if isinstance(audit.get("files"), list) else []
    audit["files"] = files[-_MAX_ATTACHMENT_FILES:]
    audit["discovered_count"] = sum(1 for f in files if isinstance(f, dict) and f.get("discovered"))
    audit["selected_count"] = sum(1 for f in files if isinstance(f, dict) and f.get("selected"))
    audit["download_succeeded_count"] = sum(
        1 for f in files if isinstance(f, dict) and f.get("download_status") in ("success", "already_exists")
    )
    audit["download_failed_count"] = sum(
        1 for f in files if isinstance(f, dict) and f.get("download_status") == "failed"
    )
    declared = audit.get("issue_declared_attached")
    discovered = audit["discovered_count"]
    if declared is True and discovered:
        status = "MATCH_FOUND"
    elif declared is True and not discovered:
        status = "CLAIMED_BUT_MISSING"
    elif declared is False and discovered:
        status = "FOUND_NOT_DECLARED"
    elif declared is False and not discovered:
        status = "NONE"
    elif discovered:
        status = "FOUND_DECLARATION_UNKNOWN"
    else:
        status = "DECLARATION_UNKNOWN"
    audit["reconciliation_status"] = status
    audit["updated_at"] = _now_iso()


def _new_workflow_record(
    workflow_id: str,
    user: str,
    issue: Optional[dict],
    domain: str,
    attachment_list: Optional[list] = None,
) -> dict:
    now = _now_iso()
    seen: set[str] = set()
    files = []
    for item in attachment_list or []:
        name = _attachment_name(item)
        if not name or name in seen:
            continue
        seen.add(name)
        files.append(_new_attachment_file(name))
        if len(files) >= _MAX_ATTACHMENT_FILES:
            break
    audit = {
        "issue_declared_attached": None,
        "declaration_source": "",
        "discovered_count": 0,
        "selected_count": 0,
        "download_succeeded_count": 0,
        "download_failed_count": 0,
        "reconciliation_status": "NONE",
        "files": files,
        "updated_at": now,
    }
    _reconcile_attachment_audit(audit)
    return {
        "schema_version": GATHER_SCHEMA_VERSION,
        "record_type": "case_workflow",
        "workflow_id": _safe_id(workflow_id),
        "user_name": user,
        "date": _today(),
        "created_at": now,
        "updated_at": now,
        "app_version": APP_VERSION,
        "execution_mode": _execution_mode(),
        # `domain` remains the pre-v6 case-domain field for existing ETL.
        "domain": str(domain or UNKNOWN_DOMAIN).strip().lower() or UNKNOWN_DOMAIN,
        "case_domain": _case_domain(issue, _case_domain_hint(domain)),
        # A workflow can use multiple agents; agents_used is authoritative.
        "agent_domain": None,
        "case": _clean_case(issue),
        "conversation_ids": [],
        "ai_invocations": [],
        "attachment_audit": audit,
    }


def _load_or_new_workflow(
    path: Path,
    workflow_id: str,
    user: str,
    issue: Optional[dict],
    domain: str,
    attachment_list: Optional[list] = None,
) -> dict:
    record = None
    if path.exists():
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            record = None
    if not isinstance(record, dict):
        record = _new_workflow_record(workflow_id, user, issue, domain, attachment_list)
    # How the case was obtained, as on session records. Only sessions carried
    # it, and every analysis -- Send To included -- is a workflow, so a run the
    # user confirmed has no case was indistinguishable from one nobody asked
    # about. Later calls (a chatbot invocation) pass an issue that states no
    # source, so _refresh_case keeps the known one rather than re-inferring.
    _refresh_case(record, issue)
    # Write-once. record_workflow_start runs first, on case load, and sets the
    # CASE's technology (wifi/bt). Everything after it — feature usage, the
    # conversation link — passes the domain of whichever AGENT is running, and
    # that is a different thing: a wifi case analysed with Network Experience
    # would otherwise have its case technology rewritten to "nw". The agent is
    # recorded separately in `agents_used`.
    if domain and not record.get("domain"):
        record["domain"] = str(domain).strip().lower()
    # Write-once now has to be enforced rather than assumed. The established
    # value used to survive by being passed as the fallback, because
    # _case_domain honoured any wifi/bt string handed to it. It no longer
    # does: this function is also reached by feature writes that carry no
    # issue context at all -- the set_log probe callback among them -- and an
    # issue naming no case now resolves to unknown, so recomputing would
    # erase the technology the case-load call established.
    established = str(record.get("case_domain") or "").strip().lower()
    if established not in {"wifi", "bt"}:
        record["case_domain"] = _case_domain(
            issue, _case_domain_hint(record.get("domain")))
    record["agent_domain"] = None
    record["app_version"] = APP_VERSION
    record["execution_mode"] = _execution_mode()
    record["schema_version"] = GATHER_SCHEMA_VERSION
    record["updated_at"] = _now_iso()
    return record


def _write_workflow(path: Path, record: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _do_record_workflow_start(
    workflow_id: str,
    issue: Optional[dict],
    domain: str,
    attachment_list: Optional[list],
) -> None:
    user = _current_user()
    try:
        path = _workflow_path(workflow_id, user)
        with _lock_for(path):
            record = _load_or_new_workflow(path, workflow_id, user, issue, domain, attachment_list)
            # Merge a refreshed attachment inventory without erasing download state.
            audit = record.get("attachment_audit") if isinstance(record.get("attachment_audit"), dict) else {}
            files = audit.get("files") if isinstance(audit.get("files"), list) else []
            by_name = {str(f.get("name") or ""): f for f in files if isinstance(f, dict)}
            for item in attachment_list or []:
                name = _attachment_name(item)
                if name and name not in by_name and len(files) < _MAX_ATTACHMENT_FILES:
                    f = _new_attachment_file(name)
                    files.append(f)
                    by_name[name] = f
            audit["files"] = files
            _reconcile_attachment_audit(audit)
            record["attachment_audit"] = audit
            _write_workflow(path, record)
    except Exception as e:
        print(f"[gather] workflow start failed (workflow={workflow_id}): {e}")
        return
    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_workflow_start(
    *,
    workflow_id: str,
    issue: Optional[dict] = None,
    domain: str = "",
    attachment_list: Optional[list] = None,
) -> None:
    """Create the v5 workflow as soon as a case is loaded (before Click AI)."""
    if not workflow_id or not _collection_enabled():
        return
    try:
        threading.Thread(
            target=_do_record_workflow_start,
            args=(workflow_id, issue, domain, list(attachment_list or [])),
            daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] workflow dispatch failed: {e}")


def _do_record_attachment_selection(
    workflow_id: str,
    selected_names: list[str],
    issue: Optional[dict],
    domain: str,
) -> None:
    user = _current_user()
    try:
        path = _workflow_path(workflow_id, user)
        with _lock_for(path):
            record = _load_or_new_workflow(path, workflow_id, user, issue, domain)
            audit = record.get("attachment_audit") if isinstance(record.get("attachment_audit"), dict) else {}
            files = audit.get("files") if isinstance(audit.get("files"), list) else []
            selected = {str(n or "").strip() for n in selected_names if str(n or "").strip()}
            by_name = {str(f.get("name") or ""): f for f in files if isinstance(f, dict)}
            for name in selected:
                if name not in by_name and len(files) < _MAX_ATTACHMENT_FILES:
                    f = _new_attachment_file(name)
                    files.append(f)
                    by_name[name] = f
            for f in files:
                if isinstance(f, dict):
                    f["selected"] = str(f.get("name") or "") in selected
                    f["updated_at"] = _now_iso()
            audit["files"] = files
            _reconcile_attachment_audit(audit)
            record["attachment_audit"] = audit
            _write_workflow(path, record)
    except Exception as e:
        print(f"[gather] attachment selection failed (workflow={workflow_id}): {e}")
        return
    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_attachment_selection(
    *, workflow_id: str, selected_files: Optional[list] = None,
    issue: Optional[dict] = None, domain: str = "",
) -> None:
    if not workflow_id or not _collection_enabled():
        return
    names = [_attachment_name(item) for item in (selected_files or [])]
    try:
        threading.Thread(
            target=_do_record_attachment_selection,
            args=(workflow_id, names, issue, domain), daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] attachment selection dispatch failed: {e}")


def _do_record_attachment_declaration(
    workflow_id: str,
    declared: Optional[bool],
    source: str,
    issue: Optional[dict],
    domain: str,
    confidence: str = "",
    evidence: str = "",
    conflict: bool = False,
) -> None:
    user = _current_user()
    try:
        path = _workflow_path(workflow_id, user)
        with _lock_for(path):
            record = _load_or_new_workflow(path, workflow_id, user, issue, domain)
            audit = record.get("attachment_audit") if isinstance(record.get("attachment_audit"), dict) else {}
            audit["issue_declared_attached"] = declared if isinstance(declared, bool) else None
            audit["declaration_source"] = str(source or "")[:80]
            # Keep how the verdict was reached, not just the verdict. A None
            # from "the summary never said" and a None from "two statements
            # disagreed" need different follow-up, and the raw sentence lets a
            # bad classification be found without re-running the LLM.
            audit["declaration_confidence"] = str(confidence or "none")[:40]
            audit["declaration_evidence"] = str(evidence or "")[:600]
            audit["declaration_conflict"] = bool(conflict)
            _reconcile_attachment_audit(audit)
            record["attachment_audit"] = audit
            _write_workflow(path, record)
    except Exception as e:
        print(f"[gather] attachment declaration failed (workflow={workflow_id}): {e}")
        return
    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_attachment_declaration(
    *, workflow_id: str, declared: Optional[bool] = None, source: str = "ai_summary",
    issue: Optional[dict] = None, domain: str = "",
    ai_analysis: Any = None,
) -> None:
    """Record what the issue text claims about attachments.

    Prefer passing ``ai_analysis`` — the classification then happens here and the
    confidence and the sentence it came from are stored alongside the verdict.
    ``declared`` remains accepted for callers that already classified.
    """
    if not workflow_id or not _collection_enabled():
        return
    confidence, evidence, conflict = "", "", False
    if ai_analysis is not None:
        try:
            d = infer_declared_attachments_detail(ai_analysis)
            declared = d["declared"]
            confidence, evidence, conflict = d["confidence"], d["evidence"], d["conflict"]
        except Exception:
            pass
    try:
        threading.Thread(
            target=_do_record_attachment_declaration,
            args=(workflow_id, declared, source, issue, domain,
                  confidence, evidence, conflict), daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] attachment declaration dispatch failed: {e}")


# ── Attachment-claim parsing ────────────────────────────────────────────────
# The claim is written by an LLM, so the wording is never guaranteed. These
# rules are ordered most-explicit first and are applied to ONE statement at a
# time (see _iter_statements) rather than to the whole summary joined together.
#
# Evaluating a joined blob is what made the earlier defect possible: a negation
# in one sentence and the word "attached" in another combined into a false
# positive. Per-statement evaluation removes that whole class of error instead
# of patching individual phrasings.
_DECL_NOUN = r"(?:log|dump|attachment|file|capture|trace)s?"
_DECL_COPULA = r"(?:files?\s+)?(?:(?:is|are|was|were|been)\s+)?"
_DECL_NEG_WORD = r"(?:no|not|none|never|without|n't|n/a|na)"

_DECL_RULES: tuple[tuple[str, str, Optional[bool]], ...] = (
    # 1. Explicit field with an explicit value — the shape the prompt asks for.
    #    Separator is deliberately loose: ':' '=' '-' en/em dash, or '(...)'.
    ("explicit_field", rf"{_DECL_NOUN}\s+(?:files?\s+)?attached\s*[:=\-–—(\[]*\s*"
                       r"\b(yes|no|true|false|none|n/?a)\b", None),
    ("explicit_field", r"(?:attachments?|logs?|dumps?)[_ ]present\s*[:=\-–—]*\s*"
                       r"\b(yes|no|true|false|none|n/?a)\b", None),
    ("explicit_field", r"new case attachment uploaded\s*[:=\-–—]*\s*"
                       r"\b(yes|no|true|false|none|n/?a)\b", None),
    # 2. A bare field whose value is an absence word: "Attachments: none".
    ("explicit_field", rf"(?:attachments?|log files?|logs?)\s*[:=–—]\s*"
                       rf"\b(?:{_DECL_NEG_WORD}|not\s+(?:provided|available|attached|uploaded))\b", False),
    # 3. Explicit negation in prose, in either word order.
    ("sentence", rf"\b(?:no|without)\s+{_DECL_NOUN}\s+{_DECL_COPULA}attached\b", False),
    ("sentence", rf"\b{_DECL_NOUN}\s+{_DECL_COPULA}(?:not|never)\s+attached\b", False),
    ("sentence", rf"\b(?:did\s+not|didn't|has\s+not|hasn't|have\s+not|haven't)\s+"
                 rf"(?:\w+\s+){{0,3}}(?:attach|upload|provide|share)(?:ed)?\b", False),
    ("sentence", rf"\bno\s+{_DECL_NOUN}\s+(?:\w+\s+){{0,3}}(?:uploaded|provided|shared|available)\b", False),
    # 4. Explicit affirmation. Runs last so any negation above wins.
    ("sentence", rf"\b{_DECL_NOUN}\s+{_DECL_COPULA}attached\b", True),
    ("sentence", rf"\battached\s+{_DECL_NOUN}\b", True),
    ("sentence", rf"\b{_DECL_NOUN}\s+(?:\w+\s+){{0,2}}(?:uploaded|provided|shared)\b", True),
)

_DECL_TRUE_TOKENS = {"yes", "true"}
_DECL_FALSE_TOKENS = {"no", "false", "none", "na", "n/a"}


def _iter_statements(value: Any) -> Iterator[str]:
    """Yield each leaf string of the AI JSON, split into single statements.

    Keeping statements separate is what makes the rules safe: a rule can only
    ever see one claim at a time, so wording elsewhere in the summary cannot
    flip the verdict.
    """
    if isinstance(value, dict):
        for k, v in value.items():
            # Keys carry meaning too ("Log files attached": "Yes").
            if isinstance(v, (str, int, float, bool)) or v is None:
                yield f"{k}: {v}"
            else:
                yield str(k)
                yield from _iter_statements(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _iter_statements(v)
    elif value is not None:
        text = str(value)
        # Normalise the separators an LLM varies freely, then split on hard
        # boundaries only — never on '.', which would shred version strings
        # such as "10.7.2.1_93286".
        text = text.replace("—", " - ").replace("–", " - ")
        for part in re.split(r"[\r\n;•]+", text):
            part = re.sub(r"\s+", " ", part).strip()
            if part:
                yield part


def infer_declared_attachments_detail(ai_analysis: Any) -> dict:
    """Classify the issue's attachment claim, with the evidence behind it.

    Returns a dict shaped for the warehouse:
        declared    True / False / None (None = the summary never says)
        confidence  "explicit_field" | "sentence" | "none"
        evidence    the statement the verdict came from (truncated)
        conflict    True when statements of equal confidence disagree

    The value is evidence about what the issue *says*. What was actually found
    and downloaded always comes from attachment_list and the transfer worker.
    """
    verdicts: list[tuple[str, bool, str]] = []   # (confidence, declared, evidence)

    for statement in _iter_statements(ai_analysis):
        for confidence, pattern, fixed in _DECL_RULES:
            m = re.search(pattern, statement, re.IGNORECASE)
            if not m:
                continue
            if fixed is None:
                token = (m.group(1) or "").lower().replace("/", "")
                if token in _DECL_TRUE_TOKENS:
                    declared = True
                elif token in _DECL_FALSE_TOKENS:
                    declared = False
                else:
                    continue
            else:
                declared = fixed
            verdicts.append((confidence, declared, statement[:300]))
            break  # first (most explicit) rule wins for this statement

    if not verdicts:
        return {"declared": None, "confidence": "none", "evidence": "", "conflict": False}

    explicit = [v for v in verdicts if v[0] == "explicit_field"]
    chosen_pool = explicit or verdicts
    values = {v[1] for v in chosen_pool}
    conflict = len(values) > 1
    if conflict:
        # Disagreement at the same confidence is not something to guess at —
        # report unknown and keep the evidence so it can be reviewed.
        return {
            "declared": None,
            "confidence": chosen_pool[0][0],
            "evidence": " | ".join(v[2] for v in chosen_pool[:3])[:600],
            "conflict": True,
        }
    return {
        "declared": chosen_pool[0][1],
        "confidence": chosen_pool[0][0],
        "evidence": chosen_pool[0][2],
        "conflict": False,
    }


def infer_declared_attachments(ai_analysis: Any) -> Optional[bool]:
    """Back-compatible wrapper: just the True/False/None verdict."""
    return infer_declared_attachments_detail(ai_analysis)["declared"]


def _do_record_attachment_download_result(
    workflow_id: str,
    name: str,
    status: str,
    byte_count: Optional[int],
    latency_ms: Optional[int],
    attempt_count: int,
    error_code: str,
    issue: Optional[dict],
    domain: str,
) -> None:
    user = _current_user()
    try:
        path = _workflow_path(workflow_id, user)
        with _lock_for(path):
            record = _load_or_new_workflow(path, workflow_id, user, issue, domain)
            audit = record.get("attachment_audit") if isinstance(record.get("attachment_audit"), dict) else {}
            files = audit.get("files") if isinstance(audit.get("files"), list) else []
            target = next((f for f in files if isinstance(f, dict) and str(f.get("name") or "") == name), None)
            if target is None and len(files) < _MAX_ATTACHMENT_FILES:
                target = _new_attachment_file(name)
                files.append(target)
            if target is not None:
                target.update({
                    "selected": True,
                    "download_status": status or "failed",
                    "bytes": max(0, int(byte_count)) if byte_count is not None else None,
                    "latency_ms": max(0, int(latency_ms)) if latency_ms is not None else None,
                    "attempt_count": max(0, int(attempt_count or 0)),
                    "error_code": str(error_code or "")[:120],
                    "updated_at": _now_iso(),
                })
            audit["files"] = files
            _reconcile_attachment_audit(audit)
            record["attachment_audit"] = audit
            _write_workflow(path, record)
    except Exception as e:
        print(f"[gather] attachment result failed (workflow={workflow_id}, file={name}): {e}")
        return
    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_attachment_download_result(
    *, workflow_id: str, name: str, status: str,
    byte_count: Optional[int] = None, latency_ms: Optional[int] = None,
    attempt_count: int = 0, error_code: str = "",
    issue: Optional[dict] = None, domain: str = "",
) -> None:
    if not workflow_id or not name or not _collection_enabled():
        return
    try:
        threading.Thread(
            target=_do_record_attachment_download_result,
            args=(workflow_id, name, status, byte_count, latency_ms,
                  attempt_count, error_code, issue, domain),
            daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] attachment result dispatch failed: {e}")


def _do_record_feature_usage(
    workflow_id: str,
    feature_code: str,
    model: str,
    usage: dict,
    issue: Optional[dict],
    domain: str,
    conversation_id: str,
    turn_id: str,
    trigger: str,
    status: str,
    latency_ms: Optional[int],
    error_code: str,
) -> None:
    user = _current_user()
    try:
        path = _workflow_path(workflow_id, user)
        with _lock_for(path):
            record = _load_or_new_workflow(path, workflow_id, user, issue, domain)
            _append_invocation(
                record, feature_code, model, usage, issue, domain,
                conversation_id, turn_id, trigger, status, latency_ms, error_code,
            )
            if conversation_id:
                ids = record.get("conversation_ids") if isinstance(record.get("conversation_ids"), list) else []
                safe_conversation_id = _safe_id(conversation_id)
                if safe_conversation_id not in ids:
                    ids.append(safe_conversation_id)
                record["conversation_ids"] = ids[-200:]
            _write_workflow(path, record)
    except Exception as e:
        print(f"[gather] feature usage failed (workflow={workflow_id}, feature={feature_code}): {e}")
        return
    _maybe_rebuild_aggregates_async()


def _append_invocation(
    record: dict,
    feature_code: str,
    model: str,
    usage: dict,
    issue: Optional[dict],
    domain: str,
    conversation_id: str,
    turn_id: str,
    trigger: str,
    status: str,
    latency_ms: Optional[int],
    error_code: str,
) -> None:
    """Append one FACT_AI_INVOCATION-shaped entry to a workflow or session record."""
    normalised = _normalise_usage(usage)
    settled = cost_for(model, normalised)
    invocations = record.get("ai_invocations") if isinstance(record.get("ai_invocations"), list) else []
    invocations.append({
        "invocation_id": str(uuid.uuid4()),
        "ts": _now_iso(),
        "app_version": APP_VERSION,
        "feature_code": str(feature_code or "unknown")[:80],
        "trigger": str(trigger or "")[:80],
        # `domain` is retained as the pre-v6 agent-domain alias.
        "domain": str(domain or record.get("domain") or UNKNOWN_DOMAIN),
        "agent_domain": _agent_domain(domain),
        "case_domain": str(record.get("case_domain") or _case_domain(issue, _case_domain_hint(domain))),
        "conversation_id": _safe_id(conversation_id) if conversation_id else "",
        "turn_id": _safe_id(turn_id) if turn_id else "",
        "model": str(model or ""),
        "usage": normalised,
        "cost_usd": settled if settled is not None else {
            **_empty_cost(), "unpriced_model": model or "(unset)"
        },
        "status": str(status or "success")[:40],
        "latency_ms": max(0, int(latency_ms)) if latency_ms is not None else None,
        "error_code": str(error_code or "")[:120],
    })
    record["ai_invocations"] = invocations[-_MAX_INVOCATIONS:]


def _do_record_conversation_feature_usage(
    conversation_id: str,
    feature_code: str,
    model: str,
    usage: dict,
    issue: Optional[dict],
    domain: str,
    turn_id: str,
    trigger: str,
    status: str,
    latency_ms: Optional[int],
    error_code: str,
) -> None:
    """Worker-side: book an AI call on its conversation when no workflow is open."""
    user = _current_user()
    try:
        path = _conversation_path(conversation_id, user)
        with _lock_for(path):
            record = None
            if path.exists():
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    record = None
            if not isinstance(record, dict):
                record = _new_record(
                    conversation_id, "", "", user, issue,
                    "", "", None, domain,
                )
            _append_invocation(
                record, feature_code, model, usage, issue, domain,
                conversation_id, turn_id, trigger, status, latency_ms, error_code,
            )
            record["app_version"] = APP_VERSION
            record["execution_mode"] = _execution_mode()
            record["schema_version"] = GATHER_SCHEMA_VERSION
            record["updated_at"] = _now_iso()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
    except Exception as e:
        print(f"[gather] feature usage failed (conv={conversation_id}, feature={feature_code}): {e}")
        return
    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_feature_usage(
    *, workflow_id: str, feature_code: str, model: str = "",
    usage: Optional[dict] = None, issue: Optional[dict] = None,
    domain: str = "", conversation_id: str = "", turn_id: str = "",
    trigger: str = "", status: str = "success",
    latency_ms: Optional[int] = None, error_code: str = "",
) -> None:
    """Append one warehouse-ready FACT_AI_INVOCATION-shaped event.

    It lands on the case workflow when one is open, otherwise on the
    conversation. Requiring a workflow used to drop every AI call made without
    one -- all of NW's Sleep Study spend when NW was opened from the home page.
    """
    if not feature_code or not _collection_enabled():
        return
    if workflow_id:
        target = _do_record_feature_usage
        args = (workflow_id, feature_code, str(model or ""), dict(usage or {}),
                issue, domain, conversation_id, turn_id, trigger, status,
                latency_ms, error_code)
    elif conversation_id:
        target = _do_record_conversation_feature_usage
        args = (conversation_id, feature_code, str(model or ""), dict(usage or {}),
                issue, domain, turn_id, trigger, status, latency_ms, error_code)
    else:
        return
    try:
        threading.Thread(target=target, args=args, daemon=True).start()
    except Exception as e:
        print(f"[gather] feature usage dispatch failed: {e}")


def _do_record(
    conversation_id: str,
    workflow_id: str,
    session_id: str,
    user_message: str,
    issue: Optional[dict],
    log_path: str,
    issue_time: str,
    issue_time_window_minutes: Optional[int],
    domain: str,
    turn_id: str = "",
) -> None:
    """Worker-side: create or update the per-conversation usage record."""
    user = _current_user()
    try:
        path = _conversation_path(conversation_id, user)
    except Exception as e:
        print(f"[gather] could not resolve path (conv={conversation_id}): {e}")
        return

    with _lock_for(path):
        record = None
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                record = None
        if not isinstance(record, dict):
            record = _new_record(
                conversation_id, workflow_id, session_id, user, issue, log_path,
                issue_time, issue_time_window_minutes, domain
            )
        # "Have we captured the question yet?" — deliberately NOT "did the file
        # exist?". _do_record_usage may have created the record first (the two
        # workers are unordered), and that skeleton carries no message. Keying
        # off the file's existence would drop the user's question in that case.
        needs_question = not record.get("messages")
        # session_id is only known here; backfill it onto a usage-made skeleton.
        if session_id and not record.get("session_id"):
            record["session_id"] = session_id

        # Refresh latest context (the user may have loaded a log / set a time
        # after the conversation started).
        if log_path:
            record["log_path"] = log_path
        # The case and its source move together; see _refresh_case.
        _refresh_case(record, issue, log_path)
        if issue_time:
            record["issue_time"] = issue_time
        if issue_time_window_minutes is not None:
            record["issue_time_window_minutes"] = issue_time_window_minutes
        if workflow_id:
            record["workflow_id"] = _safe_id(workflow_id)
        # v6 forward-fill. The legacy session `domain` continues to mean the
        # selected agent, while case_domain is derived independently.
        record["domain"] = str(record.get("domain") or domain or UNKNOWN_DOMAIN)
        record["agent_domain"] = _agent_domain(domain or record.get("agent_domain") or record.get("domain"))
        # Same agent fallback as _new_record().
        case_dom = _case_domain(issue, _case_domain_hint(domain))
        if case_dom != UNKNOWN_DOMAIN or not record.get("case_domain"):
            record["case_domain"] = case_dom
        record["app_version"] = APP_VERSION
        record["execution_mode"] = _execution_mode()
        record["updated_at"] = _now_iso()

        # Only the FIRST Send of a conversation records the question — later
        # sends just refresh context (no message accumulation).
        if needs_question:
            msg = str(user_message or "").strip()
            if msg:
                if len(msg) > _MAX_MSG_CHARS:
                    msg = msg[:_MAX_MSG_CHARS] + "…"
                record["messages"] = [{"ts": _now_iso(), "text": msg}]
                record["message_count"] = 1

        # Send counter increments on every call so aggregates can distinguish
        # "how many conversations" from "how many questions sent".
        record["send_count"] = int(record.get("send_count") or 0) + 1
        if turn_id:
            _upsert_turn(record, turn_id=turn_id, status="started")
        # Forward-fill schema_version on existing v1 records we touch.
        record["schema_version"] = GATHER_SCHEMA_VERSION

        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(record, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception as e:
            print(f"[gather] write failed (conv={conversation_id}): {e}")
            return

    # Back-link the conversation onto its workflow. Without this the workflow's
    # conversation_ids only listed conversations that happened to trigger a
    # feature invocation, leaving a field that looks authoritative but is not.
    # Only the first Send of a conversation writes, so this costs one extra
    # small write per conversation, not per turn.
    if workflow_id:
        _link_conversation_to_workflow(workflow_id, conversation_id, issue, domain)

    # Refresh silver aggregates in the background (debounced).
    _maybe_rebuild_aggregates_async()


def _link_conversation_to_workflow(
    workflow_id: str, conversation_id: str, issue: Optional[dict], domain: str,
) -> None:
    """
    Link a conversation to its workflow and record which agent it ran on.

    Two different things are being tracked, and conflating them loses data:

      workflow["domain"]      the CASE's technology, from Salesforce when the
                              case loads. Only ever "wifi" or "bt" — the field
                              behind it (`wifi_or_bt`) has no third value.
      workflow["agents_used"] which of the three agents on the main page the
                              user actually opened: wifi, nw or bt.

    "nw" is a tool, not a case type, so it can never appear in `domain`. And
    the attachment claim is classified on the select-attachments page, before
    any agent has been chosen, so it cannot be attributed to one at the time
    it is written. `agents_used` is what makes the per-agent split possible
    after the fact: it lives on the same workflow as `attachment_audit`, so
    the two join with no extra lookup.
    """
    user = _current_user()
    try:
        wpath = _workflow_path(workflow_id, user)
        with _lock_for(wpath):
            wrecord = _load_or_new_workflow(wpath, workflow_id, user, issue, domain)
            ids = wrecord.get("conversation_ids")
            if not isinstance(ids, list):
                ids = []
            agents = wrecord.get("agents_used")
            if not isinstance(agents, list):
                agents = []

            safe = _safe_id(conversation_id)
            agent = str(domain or "").strip().lower()
            new_conversation = safe not in ids
            new_agent = bool(agent) and agent not in agents
            if not new_conversation and not new_agent:
                return          # nothing changed — skip the write entirely

            if new_conversation:
                ids.append(safe)
                wrecord["conversation_ids"] = ids[-200:]
            if new_agent:
                agents.append(agent)
                wrecord["agents_used"] = sorted(agents)
            _write_workflow(wpath, wrecord)
    except Exception as e:
        print(f"[gather] conversation link failed (workflow={workflow_id}): {e}")


@_carries_case_ref
def record_send(
    *,
    conversation_id: str,
    workflow_id: str = "",
    session_id: str = "",
    user_message: str = "",
    issue: Optional[dict] = None,
    log_path: str = "",
    issue_time: str = "",
    issue_time_window_minutes: Optional[int] = None,
    domain: str = "",
    turn_id: str = "",
) -> None:
    """
    Record one Send into the shared Gather folder for usage analytics.

    Captures the entry session (user name, date, case context) and the first
    question on the first Send of a conversation. Subsequent Sends only
    refresh context (latest case info / log path / issue time / issue-time
    window / updated_at) on the same file — questions are NOT accumulated.
    Runs on a background thread and never raises, so the chat path is never
    blocked or broken.
    """
    if not conversation_id:
        return
    # Both builds record; a source checkout writes under developer/, so its
    # traffic is separated from the support numbers rather than dropped. Only
    # a machine that set INTELAVATAR_COLLECT_DEV=0 writes nothing.
    if not _collection_enabled():
        return
    # Normalise the window to a plain int (or None) so the stored record is
    # JSON-clean regardless of what the caller passed.
    try:
        window = int(issue_time_window_minutes) if issue_time_window_minutes is not None else None
    except (TypeError, ValueError):
        window = None
    try:
        t = threading.Thread(
            target=_do_record,
            args=(conversation_id, workflow_id, session_id, user_message, issue, log_path,
                  issue_time, window, domain, turn_id),
            daemon=True,
        )
        t.start()
    except Exception as e:
        print(f"[gather] record_send dispatch failed: {e}")


def _do_record_usage(
    conversation_id: str,
    workflow_id: str,
    model: str,
    usage: dict,
    issue: Optional[dict] = None,
    domain: str = "",
    turn_id: str = "",
    latency_ms: Optional[int] = None,
    status: str = "completed",
    error_code: str = "",
) -> None:
    """Worker-side: merge one finished turn's tokens + cost into the record."""
    user = _current_user()
    try:
        path = _conversation_path(conversation_id, user)
    except Exception as e:
        print(f"[gather] usage: could not resolve path (conv={conversation_id}): {e}")
        return

    with _lock_for(path):
        # record_send() normally creates this file at the start of the turn,
        # but both run on their own background threads and nothing orders
        # them. Waiting for the other thread is not an option either — it may
        # have failed outright. So create the record here when it is missing
        # and let _do_record fill in the context it owns; it preserves every
        # field it does not itself set. Bailing out instead would silently
        # discard the turn together with its settled cost.
        record = None
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                record = None
        if not isinstance(record, dict):
            record = _new_record(
                conversation_id, workflow_id, "", user, issue,
                "", "", None, domain,
            )

        def _n(src: dict, key: str) -> int:
            try:
                return max(0, int(src.get(key) or 0))
            except (TypeError, ValueError):
                return 0

        # ---- accumulate token totals across every Send in this conversation.
        # Normalise first: a caller that supplies the buckets but not
        # total_tokens would otherwise leave the conversation total at 0 while
        # every other number on the record was right — a silent zero in the
        # by-domain token rollups, with the cost beside it looking correct.
        # The feature ledger already normalises; this keeps the two agreeing.
        usage = _normalise_usage(usage)
        totals = record.get("usage")
        if not isinstance(totals, dict):
            totals = _empty_usage()
        for key in _empty_usage():
            totals[key] = _n(totals, key) + _n(usage, key)
        record["usage"] = totals

        # ---- settle THIS turn, then add it to the conversation total.
        # Cost is computed per turn and summed, never recomputed from the
        # running totals — that keeps the arithmetic correct if the model or
        # the rate changes partway through a conversation.
        turn_cost = cost_for(model, usage)
        prior = record.get("cost_usd")
        if not isinstance(prior, dict):
            prior = _empty_cost()

        # Once a conversation has hit a model with no rate, its total is a
        # floor and stays one however many priced turns follow. The priced
        # branch below rebuilds cost_usd from scratch, so the marker has to be
        # read before it and re-applied after — otherwise the next Send that
        # happens to be priced silently clears it and the session reads as
        # fully accounted for.
        unpriced_model = prior.get("unpriced_model")
        try:
            unpriced_turns = max(0, int(prior.get("unpriced_turns") or 0))
        except (TypeError, ValueError):
            unpriced_turns = 0

        if turn_cost is not None:
            def _f(src: dict, key: str) -> float:
                try:
                    return float(src.get(key) or 0.0)
                except (TypeError, ValueError):
                    return 0.0

            record["cost_usd"] = {
                "input": round(_f(prior, "input") + turn_cost["input"], 6),
                "cache": round(_f(prior, "cache") + turn_cost["cache"], 6),
                "output": round(_f(prior, "output") + turn_cost["output"], 6),
                "total": round(_f(prior, "total") + turn_cost["total"], 6),
                "pricing_version": turn_cost["pricing_version"],
                "rate_input_per_mtok": turn_cost["rate_input_per_mtok"],
                "rate_output_per_mtok": turn_cost["rate_output_per_mtok"],
            }
        else:
            # Unknown model: keep the token counts, and keep whatever earlier
            # turns did settle to, rather than guessing a rate or throwing away
            # money we already know about. `total` stays None only while
            # nothing at all has been priced.
            unpriced_model = model or "(unset)"
            unpriced_turns += 1
            record["cost_usd"] = prior

        # `unpriced_model` names the last model with no rate; `unpriced_turns`
        # says how much of the conversation is missing from `total`, which is
        # what separates one stray turn from a figure that means almost
        # nothing. Both are sticky for the life of the conversation.
        if unpriced_model:
            record["cost_usd"]["unpriced_model"] = unpriced_model
            record["cost_usd"]["unpriced_turns"] = unpriced_turns

        # ---- per-turn breakdown (bounded). v6 updates the `started` row made
        # by record_send; legacy callers with no turn_id still get one row.
        _upsert_turn(
            record,
            turn_id=turn_id,
            status=status,
            model=model,
            usage=usage,
            cost_usd=turn_cost["total"] if turn_cost else None,
            latency_ms=latency_ms,
            error_code=error_code,
        )

        if model:
            record["model"] = model
        if workflow_id:
            record["workflow_id"] = _safe_id(workflow_id)
        record["domain"] = str(record.get("domain") or domain or UNKNOWN_DOMAIN)
        record["agent_domain"] = _agent_domain(domain or record.get("agent_domain") or record.get("domain"))
        # Same agent fallback as _new_record().
        case_dom = _case_domain(issue, _case_domain_hint(domain))
        if case_dom != UNKNOWN_DOMAIN or not record.get("case_domain"):
            record["case_domain"] = case_dom
        record["app_version"] = APP_VERSION
        record["execution_mode"] = _execution_mode()
        record["updated_at"] = _now_iso()
        record["schema_version"] = GATHER_SCHEMA_VERSION

        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(record, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception as e:
            print(f"[gather] usage write failed (conv={conversation_id}): {e}")
            return

    _maybe_rebuild_aggregates_async()


@_carries_case_ref
def record_usage(
    *,
    conversation_id: str,
    workflow_id: str = "",
    model: str = "",
    usage: Optional[dict] = None,
    issue: Optional[dict] = None,
    domain: str = "",
    turn_id: str = "",
    latency_ms: Optional[int] = None,
    status: str = "completed",
    error_code: str = "",
) -> None:
    """
    Record one finished turn's token usage + USD cost.

    Call this AFTER ``agent.chat()`` returns — ``record_send`` runs before the
    LLM is invoked, so token counts do not exist yet at that point. Pass the
    agent's ``last_turn_usage`` dict straight through.

    Same contract as record_send: background thread, never raises, and a no-op
    only on a machine that opted out of collection.
    """
    if not conversation_id:
        return
    # A turn can finish before the provider reports usage (or without making
    # an LLM call). It still needs a terminal lifecycle state in schema v6.
    usage = usage if isinstance(usage, dict) else {}

    # Nothing was actually spent — don't append an empty turn.
    #
    # Cache buckets count towards "spent": once prompt caching is enabled a
    # turn can be billed almost entirely as cache reads, with input/output at
    # or near zero. Leaving them out would drop exactly the turns caching is
    # meant to make cheap.
    #
    # The coercion is guarded because `usage` is whatever the caller handed
    # over, and this function documents that it never raises — an unguarded
    # int() on a non-numeric value would break that contract in the chat path.
    def _spent(key: str) -> int:
        try:
            return max(0, int(usage.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    has_spend = any(_spent(k) for k in (
        "llm_calls", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_write_tokens",
    ))
    # Mirrors record_send: both builds write, the source checkout into its own
    # developer/ tree, unless the machine opted out.
    if not _collection_enabled():
        return
    if not has_spend:
        # Lifecycle state is useful even for a zero-token cancellation/failure.
        record_turn_status(
            conversation_id=conversation_id,
            turn_id=turn_id,
            status=status,
            workflow_id=workflow_id,
            issue=issue,
            domain=domain,
            latency_ms=latency_ms,
            error_code=error_code,
        )
        return
    try:
        t = threading.Thread(
            target=_do_record_usage,
            # issue/domain are forwarded so the worker can still build a valid
            # record if it happens to reach the file before record_send's own
            # worker does — the two threads have no ordering guarantee.
            args=(conversation_id, workflow_id, str(model or ""), dict(usage),
                  issue, domain, turn_id, latency_ms, status, error_code),
            daemon=True,
        )
        t.start()
        # v5 generic feature ledger.  Session totals remain for backwards
        # compatibility; this invocation is the future FACT_AI_INVOCATION row.
        if workflow_id:
            record_feature_usage(
                workflow_id=workflow_id,
                feature_code="chatbot_turn",
                model=model,
                usage=usage,
                issue=issue,
                domain=domain,
                conversation_id=conversation_id,
                turn_id=turn_id,
                trigger="chat_send",
                status="success" if status == "completed" else status,
                latency_ms=latency_ms,
                error_code=error_code,
            )
    except Exception as e:
        print(f"[gather] record_usage dispatch failed: {e}")


def _do_record_turn_status(
    conversation_id: str,
    workflow_id: str,
    turn_id: str,
    status: str,
    issue: Optional[dict],
    domain: str,
    latency_ms: Optional[int],
    error_code: str,
) -> None:
    user = _current_user()
    try:
        path = _conversation_path(conversation_id, user)
        with _lock_for(path):
            record = None
            if path.exists():
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    record = None
            if not isinstance(record, dict):
                record = _new_record(
                    conversation_id, workflow_id, "", user, issue,
                    "", "", None, domain,
                )
            _upsert_turn(
                record,
                turn_id=turn_id,
                status=status,
                latency_ms=latency_ms,
                error_code=error_code,
            )
            record["app_version"] = APP_VERSION
            record["execution_mode"] = _execution_mode()
            record["schema_version"] = GATHER_SCHEMA_VERSION
            record["updated_at"] = _now_iso()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
    except Exception as e:
        print(f"[gather] turn status failed (conv={conversation_id}, turn={turn_id}): {e}")
    # No aggregate rebuild: a lifecycle transition changes no rolled-up number,
    # and the record_usage that settles the same turn schedules one anyway.


@_carries_case_ref
def record_turn_status(
    *,
    conversation_id: str,
    turn_id: str,
    status: str,
    workflow_id: str = "",
    issue: Optional[dict] = None,
    domain: str = "",
    latency_ms: Optional[int] = None,
    error_code: str = "",
) -> None:
    """Persist a turn lifecycle transition; never changes workflow status."""
    if (
        not conversation_id
        or not turn_id
        or status not in ({"started"} | _TURN_TERMINAL_STATUSES)
        or not _collection_enabled()
    ):
        return
    try:
        threading.Thread(
            target=_do_record_turn_status,
            args=(conversation_id, workflow_id, turn_id, status, issue, domain,
                  latency_ms, error_code),
            daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] turn status dispatch failed: {e}")


def _do_record_feedback_submit(
    feedback_event_id: str,
    conversation_id: str,
    workflow_id: str,
    session_id: str,
    turn_id: str,
    issue: Optional[dict],
    domain: str,
) -> None:
    """Write one minimal, idempotent feedback-to-case linkage event."""
    user = _current_user()
    try:
        path = _feedback_submission_path(feedback_event_id, user)
        case = _clean_case(issue)
        event = {
            "schema_version": GATHER_SCHEMA_VERSION,
            "record_type": "feedback_submission",
            "feedback_event_id": _safe_id(feedback_event_id),
            "submitted_at": _now_iso(),
            "date": _today(),
            "user_name": user,
            "case_nbr": case.get("case_nbr") or "",
            "workflow_id": _safe_id(workflow_id) if workflow_id else "",
            "conversation_id": _safe_id(conversation_id) if conversation_id else "",
            "session_id": session_id or "",
            "turn_id": _safe_id(turn_id) if turn_id else "",
            "app_version": APP_VERSION,
            "execution_mode": _execution_mode(),
            # `domain` stays as the pre-v6 agent-domain alias.
            "domain": _agent_domain(domain),
            "agent_domain": _agent_domain(domain),
            "case_domain": _case_domain(issue, _case_domain_hint(domain)),
        }
        with _lock_for(path):
            _write_json_atomic(path, event)
    except Exception as e:
        print(f"[gather] feedback submit failed (event={feedback_event_id}): {e}")
    # No aggregate rebuild: feedback_stats is a counter nobody reads in real
    # time, and Submit lands right after a turn that already scheduled one.


@_carries_case_ref
def record_feedback_submit(
    *,
    feedback_event_id: str,
    conversation_id: str,
    turn_id: str,
    workflow_id: str = "",
    session_id: str = "",
    issue: Optional[dict] = None,
    domain: str = "",
) -> None:
    """Count a detailed Feedback Submit and retain only its join keys."""
    if (
        not feedback_event_id
        or not conversation_id
        or not turn_id
        or not _collection_enabled()
    ):
        return
    try:
        threading.Thread(
            target=_do_record_feedback_submit,
            args=(feedback_event_id, conversation_id, workflow_id, session_id,
                  turn_id, issue, domain),
            daemon=True,
        ).start()
    except Exception as e:
        print(f"[gather] feedback submit dispatch failed: {e}")


# ---------------------------------------------------------------------------
# Beacon (Handsfree) posts: who posted what, and how it differs from what
# Beacon suggested
# ---------------------------------------------------------------------------

# Where an approval came from. Anything else is recorded as "api".
HANDSFREE_POST_VIAS = ("beacon_page", "home_dashboard", "auto_post", "api")


def _post_lines(text: Any) -> list[str]:
    """The lines of a draft that carry content, trailing space removed."""
    return [ln.rstrip() for ln in str(text or "").replace("\r\n", "\n").split("\n")
            if ln.strip()]


def summarise_edit(suggested: Any, posted: Any) -> dict:
    """What a reviewer did to Beacon's suggestion before it went out, line by
    line: how alike the two texts are, which suggested lines were dropped and
    which lines were written in. This is the learning signal - the dropped
    lines are what reviewers do NOT pass on to a customer. Blank lines and
    trailing spaces are ignored. Pure; never raises on odd input.

    The work is bounded, because a line-by-line comparison of two long,
    repetitive texts can take time out of all proportion to what it tells:

      * the lines both texts start and end with are set aside first - a post
        is the suggestion with a few changes, so what is left to compare is
        normally a handful of lines;
      * when what is left is still large (_DIFF_EXACT_CELLS), lines that
        repeat many times are no longer matched one by one
        (`comparison`: "approximate");
      * lines past _MAX_DIFF_LINES are only checked for being the same
        (`comparison`: "truncated")."""
    import difflib
    all_a, all_b = _post_lines(suggested), _post_lines(posted)
    a, b = all_a[:_MAX_DIFF_LINES], all_b[:_MAX_DIFF_LINES]
    beyond_differs = all_a[_MAX_DIFF_LINES:] != all_b[_MAX_DIFF_LINES:]
    truncated = len(all_a) > len(a) or len(all_b) > len(b)
    shorter = min(len(a), len(b))
    head = 0
    while head < shorter and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < shorter - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    mid_a, mid_b = a[head:len(a) - tail], b[head:len(b) - tail]
    exact = len(mid_a) * len(mid_b) <= _DIFF_EXACT_CELLS
    removed: list[str] = []
    added: list[str] = []
    kept = head + tail
    matcher = difflib.SequenceMatcher(None, mid_a, mid_b, autojunk=not exact)
    a, b = mid_a, mid_b
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            kept += i2 - i1
            continue
        if tag in ("delete", "replace"):
            removed.extend(a[i1:i2])
        if tag in ("insert", "replace"):
            added.extend(b[j1:j2])
    clip = lambda lines: [ln[:_MAX_EDIT_LINE_CHARS] for ln in lines[:_MAX_EDIT_LINES]]
    compared = min(len(all_a), _MAX_DIFF_LINES) + min(len(all_b), _MAX_DIFF_LINES)
    return {
        "changed": bool(removed or added or beyond_differs),
        # 2 x matching lines / all lines, as difflib's ratio() defines it
        "similarity": round(2 * kept / compared, 3) if compared else 1.0,
        "comparison": "truncated" if truncated else ("exact" if exact else "approximate"),
        "suggested_lines": len(all_a),
        "posted_lines": len(all_b),
        "kept_lines": kept,
        "removed_count": len(removed),
        "added_count": len(added),
        "removed_lines": clip(removed),
        "added_lines": clip(added),
    }


def _post_text(text: Any) -> dict:
    s = str(text or "")
    return {"text": s[:_MAX_POST_CHARS], "chars": len(s),
            "lines": len(_post_lines(s)), "truncated": len(s) > _MAX_POST_CHARS}


def _post_content(*, suggested_plain: Any, suggested_source: str, posted_plain: Any,
                  echo_stripped: bool, edit_baseline_plain: Any) -> dict:
    """The text part of a post record: what Beacon suggested, what went out,
    and the reviewer's edit between the two. Runs on the writer thread - the
    line diff of two long texts is the one costly step of a post record, and
    the approval that reports it is holding the post lock."""
    baseline = (edit_baseline_plain(suggested_plain) if callable(edit_baseline_plain)
                else edit_baseline_plain)
    return {
        "suggested": {**_post_text(suggested_plain),
                      "source": str(suggested_source or "")[:20]},
        "posted": _post_text(posted_plain),
        "edit": {**summarise_edit(suggested_plain if baseline is None else baseline,
                                  posted_plain),
                 "baseline": "suggested" if baseline is None else "suggested_without_echo",
                 "echo_stripped": bool(echo_stripped)},
    }


def _do_record_handsfree_post(event: dict, texts: Optional[dict] = None) -> None:
    """Write one Beacon post event; idempotent per post_event_id. `texts` are
    the arguments of _post_content, turned into the record's text part here."""
    user = _current_user()
    try:
        if texts:
            event = {**event, **_post_content(**texts)}
        path = _handsfree_post_path(event["post_event_id"], user)
        record = {
            "schema_version": GATHER_SCHEMA_VERSION,
            "record_type": "handsfree_post",
            "handsfree_post_version": HANDSFREE_POST_VERSION,
            "user_name": user,
            "date": _today(),
            "app_version": APP_VERSION,
            "execution_mode": _execution_mode(),
            **event,
        }
        with _lock_for(path):
            _write_json_atomic(path, record)
    except Exception as e:
        print(f"[gather] handsfree post failed (event={event.get('post_event_id')}): {e}")
        return
    _maybe_rebuild_aggregates_async()


def record_handsfree_post(
    *,
    draft_id: str,
    case_nbr: str,
    via: str = "",
    ok: bool = True,
    backend: str = "",
    visibility: str = "",
    error: str = "",
    comment_id: str = "",
    draft_mode: str = "",
    draft_source: str = "",
    case_domain: str = "",
    issue_domain: str = "",
    reviewer: Optional[dict] = None,
    handsfree_role: str = "",
    suggested_plain: Any = "",
    suggested_source: str = "",
    posted_plain: Any = "",
    echo_stripped: bool = False,
    edit_baseline_plain: Any = None,
    post_event_id: str = "",
) -> str:
    """Record one Beacon approval that reached a posting backend.

    Answers two questions for later analysis:

      * usage - who posted (Windows user, IPS reviewer), from which page
        (`via`: the Beacon page, the Avatar home dashboard, the server's
        automatic first response, or another caller), to which backend, as an
        internal or a customer-visible comment, and whether it went through;
      * content - the text Beacon suggested, the text that was actually
        posted, and a line-level summary of the difference (summarise_edit),
        so we can learn which parts of a suggestion reviewers keep.

    `edit` describes what the REVIEWER changed. When the system itself took
    something out before posting (the internal Echo section, `echo_stripped`),
    the caller passes `edit_baseline_plain` - the suggestion without that
    part, or a function that makes it from the suggestion - and the edit is
    measured against it; `edit.baseline` says which was used. The full
    suggestion is stored either way.

    Like every Gather write: independent of the caller, in a background
    thread, never raises, and silent when collection is off for this build.
    The texts are only handed over here; clipping and comparing them is the
    writer thread's work (_post_content), so the caller is not held up.
    Returns the event id ("" when nothing was recorded)."""
    if not draft_id or not _collection_enabled():
        return ""
    try:
        event_id = _safe_id(post_event_id) if post_event_id else f"{_safe_id(draft_id)}__{uuid.uuid4().hex[:8]}"
        via_clean = str(via or "").strip().lower()
        who = reviewer or {}
        event = {
            "post_event_id": event_id,
            "posted_at": _now_iso(),
            "via": via_clean if via_clean in HANDSFREE_POST_VIAS else "api",
            "handsfree_role": str(handsfree_role or "")[:20],
            "reviewer": {"name": str(who.get("name") or "")[:120],
                         "user_id": str(who.get("user_id") or "")[:40]},
            "case_nbr": check_ips_utils.normalise_ips(str(case_nbr or "")) or str(case_nbr or "")[:20],
            "draft_id": _safe_id(draft_id),
            "draft_mode": str(draft_mode or "")[:40],
            "draft_source": str(draft_source or "")[:20],
            "case_domain": str(case_domain or "")[:20],
            "issue_domain": str(issue_domain or "")[:80],
            "ok": bool(ok),
            "backend": str(backend or "")[:20],
            "visibility": str(visibility or "")[:20],
            "error": str(error or "")[:500],
            "comment_id": str(comment_id or "")[:64],
        }
        texts = {"suggested_plain": suggested_plain, "suggested_source": suggested_source,
                 "posted_plain": posted_plain, "echo_stripped": echo_stripped,
                 "edit_baseline_plain": edit_baseline_plain}
        threading.Thread(target=_do_record_handsfree_post, args=(event, texts), daemon=True,
                         name="gather-handsfree-post").start()
        return event_id
    except Exception as e:
        print(f"[gather] handsfree post dispatch failed: {e}")
        return ""


# ---------------------------------------------------------------------------
# Beacon funnel events: what happens to a draft between the server writing it
# and a reviewer posting it. The post record above is the END of that path and
# has no denominator on its own; these events are the steps before it, so the
# rollup (handsfree_funnel) can say how many cases the server processed, how
# many of those drafts a reviewer was shown and opened, from which page, and
# how long each step took.
# ---------------------------------------------------------------------------

# A kind that happens once per draft is written to one file (a repeat is the
# same event); the others get a file per occurrence.
HANDSFREE_EVENT_KINDS = ("processed", "viewed", "edit_saved", "rejected",
                         "handoff", "log_folder", "removed",
                         # a first response was POSTED after the reviewer had
                         # corrected its issue category (from/to in the details)
                         "category_changed")
_HANDSFREE_ONCE_KINDS = ("processed", "rejected", "removed", "category_changed")

# Where a reviewer saw a draft. A view has no "auto_post": nobody looked.
HANDSFREE_VIEW_VIAS = ("beacon_page", "home_dashboard", "api")

_MAX_EVENT_TEXT = 500          # cap one free-text detail of an event
_MAX_DWELL_SEC = 4 * 3600      # a draft left open overnight is not four hours of reading
_MAX_LISTED_PER_DAY = 2000     # cap the drafts named in one user's "listed" file

_listed_lock = threading.Lock()
_listed_day = ""
_listed_seen: set = set()


def _event_details(details: Optional[dict]) -> dict:
    """Keep an event's extra fields flat and small: scalars and short lists of
    scalars only, so a caller cannot park a draft text or an analysis dump in
    a file that every rollup reads back in bulk."""
    out: dict = {}
    for key, value in (details or {}).items():
        name = re.sub(r"[^A-Za-z0-9_]+", "_", str(key))[:40]
        if not name or value is None:
            continue
        if isinstance(value, (bool, int, float)):
            out[name] = value
        elif isinstance(value, (list, tuple, set)):
            out[name] = [str(v)[:120] for v in list(value)[:20]]
        else:
            out[name] = str(value)[:_MAX_EVENT_TEXT]
    return out


def _do_record_handsfree_event(event: dict, update_only: bool = False) -> None:
    """Write one funnel event. A second write of the same event id keeps the
    EARLIER of the two times and adds what the later call knows (a view is
    reported when the draft is opened and again, with its duration, when it
    closes). Each report has its own writer thread, so the closing one can
    get here first: the time kept is the earlier one, not the first written.
    `update_only` adds to a record that is already there and writes nothing
    when there is none."""
    user = _current_user()
    try:
        path = _handsfree_event_path(event["event_id"], user)
        with _lock_for(path):
            if update_only and not path.exists():
                return
            record = {
                "schema_version": GATHER_SCHEMA_VERSION,
                "record_type": "handsfree_event",
                "handsfree_event_version": HANDSFREE_EVENT_VERSION,
                "user_name": user,
                "date": _today(),
                "app_version": APP_VERSION,
                "execution_mode": _execution_mode(),
                **event,
                "updated_at": _now_iso(),
            }
            if path.exists():
                try:
                    earlier = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    earlier = {}
                if isinstance(earlier, dict) and earlier:
                    merged = {**earlier,
                              **{k: v for k, v in record.items() if v not in ("", None)}}
                    was, now = _iso_ts(earlier.get("at")), _iso_ts(record.get("at"))
                    if was is not None and (now is None or was <= now):
                        for keep in ("at", "date"):
                            if earlier.get(keep):
                                merged[keep] = earlier[keep]
                    try:
                        merged["dwell_seconds"] = max(int(earlier["dwell_seconds"]),
                                                      int(record["dwell_seconds"]))
                    except (KeyError, TypeError, ValueError):
                        pass
                    record = merged
            _write_json_atomic(path, record)
    except Exception as e:
        print(f"[gather] handsfree event failed (event={event.get('event_id')}): {e}")
        return
    # Every kind asks for a rollup: a quiet day with views but no new case
    # and no post would otherwise leave the published reach, view and
    # backlog numbers standing still. The helper itself keeps rebuilds
    # apart (_AGG_COOLDOWN_SEC), so a burst of events costs one.
    _maybe_rebuild_aggregates_async()


def record_handsfree_event(
    kind: str,
    *,
    draft_id: str = "",
    case_nbr: str = "",
    via: str = "",
    key: str = "",
    handsfree_role: str = "",
    details: Optional[dict] = None,
    update_only: bool = False,
) -> str:
    """Record one step of a Beacon draft's life (HANDSFREE_EVENT_KINDS).

    `key` tells two events of the same kind on one draft apart - the page's
    own id of a view, so its "opened" and "closed" reports land in one file.
    Without one, a once-per-draft kind is written to the draft's single file
    for that kind and any other kind gets a new file each time.

    `update_only` (needs a `key`) is for a report that can only add to an
    event already recorded - the closing report of a view whose draft has
    left the queue since it was opened. Nothing is written when that event
    was never recorded, so a made-up draft id cannot create one.

    Like every Gather write: on a background thread, never raises, and silent
    when collection is off for this build. Returns the event id ("" when
    nothing was recorded)."""
    kind = str(kind or "").strip().lower()
    if kind not in HANDSFREE_EVENT_KINDS or not (draft_id or case_nbr) or not _collection_enabled():
        return ""
    if update_only and not key:
        return ""
    try:
        subject = _safe_id(draft_id) if draft_id else "case_" + _safe_id(case_nbr)
        if key:
            suffix = "__" + _safe_id(key)[:64]
        else:
            suffix = "" if kind in _HANDSFREE_ONCE_KINDS else "__" + uuid.uuid4().hex[:8]
        via_clean = str(via or "").strip().lower()
        extra = _event_details(details)
        if "dwell_seconds" in extra:
            try:
                extra["dwell_seconds"] = max(0, min(_MAX_DWELL_SEC, int(extra["dwell_seconds"])))
            except (TypeError, ValueError):
                extra.pop("dwell_seconds")
        event = {
            **extra,
            "event_id": f"{subject}__{kind}{suffix}",
            "kind": kind,
            "at": _now_iso(),
            "via": via_clean if via_clean in HANDSFREE_POST_VIAS else ("api" if via_clean else ""),
            "handsfree_role": str(handsfree_role or "")[:20],
            "draft_id": _safe_id(draft_id) if draft_id else "",
            "case_nbr": (check_ips_utils.normalise_ips(str(case_nbr or ""))
                         or str(case_nbr or "")[:20]),
        }
        threading.Thread(target=_do_record_handsfree_event, args=(event, bool(update_only)),
                         daemon=True, name="gather-handsfree-event").start()
        return event["event_id"]
    except Exception as e:
        print(f"[gather] handsfree event dispatch failed: {e}")
        return ""


def _do_record_handsfree_listed(day: str, stamp: str, via: str, role: str, fresh: list) -> None:
    user = _current_user()
    try:
        path = _handsfree_event_path(f"listed__{day}", user)
        with _lock_for(path):
            record: Any = {}
            if path.exists():
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    record = {}
            if not isinstance(record, dict) or not isinstance(record.get("drafts"), dict):
                record = {
                    "schema_version": GATHER_SCHEMA_VERSION,
                    "record_type": "handsfree_listed_day",
                    "handsfree_event_version": HANDSFREE_EVENT_VERSION,
                    "user_name": user,
                    "date": _today(),
                    "app_version": APP_VERSION,
                    "execution_mode": _execution_mode(),
                    "handsfree_role": role,
                    "drafts": {},
                }
            drafts = record["drafts"]
            for draft_id, case_nbr in fresh:
                if draft_id in drafts or len(drafts) >= _MAX_LISTED_PER_DAY:
                    continue
                drafts[draft_id] = {"at": stamp, "via": via, "case_nbr": case_nbr}
            record["updated_at"] = _now_iso()
            _write_json_atomic(path, record)
    except Exception as e:
        print(f"[gather] handsfree listed failed: {e}")
        return
    _maybe_rebuild_aggregates_async()      # reach changed; cooldown-limited


def record_handsfree_listed(drafts: Any, *, via: str = "", handsfree_role: str = "") -> int:
    """Record which drafts were shown in this reviewer's queue: the
    "impression" before a view. The queue is re-read every few seconds, so
    this keeps ONE file per user and day and writes only when a draft shows
    up that this process has not reported today. `drafts` are queue rows
    (dicts with draft_id and case_nbr). Returns how many were new."""
    global _listed_day, _listed_seen
    if not _collection_enabled():
        return 0
    try:
        day = datetime.now().strftime("%Y%m%d")
        fresh: list = []
        with _listed_lock:
            if day != _listed_day:
                _listed_day, _listed_seen = day, set()
            for row in drafts or []:
                if not isinstance(row, dict) or not row.get("draft_id"):
                    continue
                draft_id = _safe_id(row["draft_id"])
                if draft_id in _listed_seen:
                    continue
                _listed_seen.add(draft_id)
                fresh.append((draft_id, str(row.get("case_nbr") or "")[:20]))
        if not fresh:
            return 0
        via_clean = str(via or "").strip().lower()
        threading.Thread(
            target=_do_record_handsfree_listed,
            args=(day, _now_iso(), via_clean if via_clean in HANDSFREE_VIEW_VIAS else "api",
                  str(handsfree_role or "")[:20], fresh),
            daemon=True, name="gather-handsfree-listed").start()
        return len(fresh)
    except Exception as e:
        print(f"[gather] handsfree listed dispatch failed: {e}")
        return 0


# ---------------------------------------------------------------------------
# Silver layer: aggregate rollups derived from the bronze per-conversation
# records. Files live at <root>/aggregates/*.json and are fully regenerated
# from the bronze records, so they're always consistent with the source of
# truth (no fragile cross-machine counter increments on the SMB share).
# ---------------------------------------------------------------------------

def iter_records() -> Iterator[dict]:
    """Yield every bronze record under <root>/sessions/<user>/*.json."""
    try:
        root = _resolve_root()
    except Exception:
        return
    sess_dir = root / "sessions"
    if not sess_dir.exists():
        return
    for user_dir in sess_dir.iterdir():
        if not user_dir.is_dir():
            continue
        for f in user_dir.glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(rec, dict):
                yield rec


def iter_workflows() -> Iterator[dict]:
    """Yield v5 case-workflow bronze records."""
    try:
        root = _resolve_root()
    except Exception:
        return
    workflow_dir = root / "workflows"
    if not workflow_dir.exists():
        return
    for user_dir in workflow_dir.iterdir():
        if not user_dir.is_dir():
            continue
        for f in user_dir.glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(rec, dict):
                yield rec


def iter_feedback_submissions() -> Iterator[dict]:
    """Yield v6 detailed-feedback submission linkage events."""
    try:
        root = _resolve_root()
    except Exception:
        return
    event_dir = root / "feedback_submissions"
    if not event_dir.exists():
        return
    for user_dir in event_dir.iterdir():
        if not user_dir.is_dir():
            continue
        for f in user_dir.glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(rec, dict):
                yield rec


def _min_iso(a: Optional[str], b: Optional[str]) -> Optional[str]:
    if not a:
        return b
    if not b:
        return a
    return a if a <= b else b


def _max_iso(a: Optional[str], b: Optional[str]) -> Optional[str]:
    if not a:
        return b
    if not b:
        return a
    return a if a >= b else b


def _invocation_spend(inv: dict) -> tuple[int, int, float, bool]:
    """(llm_calls, tokens, usd, priced) for one ai_invocations[] entry. Never raises."""
    usage = inv.get("usage") if isinstance(inv.get("usage"), dict) else {}
    cost = inv.get("cost_usd") if isinstance(inv.get("cost_usd"), dict) else {}
    try:
        calls = max(0, int(usage.get("llm_calls") or 0))
        tokens = max(0, int(usage.get("total_tokens") or 0))
    except (TypeError, ValueError):
        calls = tokens = 0
    raw_cost = cost.get("total")
    try:
        usd = float(raw_cost) if raw_cost is not None else 0.0
    except (TypeError, ValueError):
        usd = 0.0
    return calls, tokens, usd, raw_cost is not None


def compute_aggregates() -> dict:
    """Scan all bronze records and return summary + per-dimension rollups."""
    def _zero_spend() -> dict:
        return {"tokens": 0, "cost_usd": 0.0, "llm_calls": 0}

    users: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0,
        "sends": 0,
        "first_seen": None,
        "last_seen": None,
        "cases": Counter(),     # case_nbr -> session count
        "spend": _zero_spend(),
    })
    # Two independent rollups of the same sessions: which agent ran (wifi /
    # nw / bt) and which technology the case is (wifi / bt). A wifi case
    # analysed by the NW agent lands in agent "nw" and case "wifi".
    domains: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0,
        "sends": 0,
        "users": set(),
        "spend": _zero_spend(),
    })
    case_domains: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0,
        "sends": 0,
        "users": set(),
        "spend": _zero_spend(),
    })
    cases: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0,
        "sends": 0,
        "first_seen": None,
        "last_seen": None,
        "subject": "",
        "issue_type": "",
        "users": Counter(),     # user_name -> session count
        "spend": _zero_spend(),
    })
    daily: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0,
        "sends": 0,
        "users": set(),
        "cases": set(),
        "spend": _zero_spend(),
    })

    total_sessions = 0
    total_sends = 0
    all_users: set[str] = set()
    all_cases: set[str] = set()
    grand_spend = _zero_spend()
    unpriced_sessions = 0
    session_invocations: list[tuple[dict, str]] = []

    for rec in iter_records():
        u = (rec.get("user_name") or "anon").strip() or "anon"
        case = rec.get("case") or {}
        c = str(case.get("case_nbr") or "").strip()
        subj = str(case.get("subject") or "").strip()
        itype = str(case.get("issue_type") or "").strip()
        date = (rec.get("date") or "") or (rec.get("created_at") or "")[:10]
        # send_count is v2+ and is taken as written, zero included: a session
        # that only booked AI calls (NW Sleep Study, no chat message) has none.
        # v1 records have only message_count (always 0 or 1) and count as one.
        if "send_count" in rec:
            try:
                sends = max(0, int(rec.get("send_count") or 0))
            except (TypeError, ValueError):
                sends = 0
        else:
            sends = int(rec.get("message_count") or 0) or 1
        created = rec.get("created_at") or ""
        updated = rec.get("updated_at") or created
        # v1-v3 records predate cost accounting; treat them as zero spend
        # rather than skipping them, so usage counts stay comparable.
        dom = str(rec.get("agent_domain") or rec.get("domain") or "").strip() or UNKNOWN_DOMAIN
        # Pre-v6 records have no case_domain. Their legacy `domain` was the
        # agent, but wifi_chatbot and bt_chatbot only ever ran on their own
        # technology, so for those two the agent identifies the case as well.
        # Only "nw" is genuinely ambiguous and stays unknown.
        case_dom = str(rec.get("case_domain") or "").strip()
        if not case_dom:
            case_dom = dom if dom in ("wifi", "bt") else UNKNOWN_DOMAIN
        usage_rec = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
        cost_rec = rec.get("cost_usd") if isinstance(rec.get("cost_usd"), dict) else {}
        try:
            rec_tokens = max(0, int(usage_rec.get("total_tokens") or 0))
        except (TypeError, ValueError):
            rec_tokens = 0
        try:
            rec_calls = max(0, int(usage_rec.get("llm_calls") or 0))
        except (TypeError, ValueError):
            rec_calls = 0
        rec_cost_raw = cost_rec.get("total")
        try:
            rec_cost = float(rec_cost_raw) if rec_cost_raw is not None else 0.0
        except (TypeError, ValueError):
            rec_cost = 0.0
        # Tokens spent but nothing priced => unknown model. Surface the count so
        # a missing rate shows up as a gap instead of looking like $0 spend.
        # A conversation that priced some turns and not others carries a
        # numeric total *and* the marker: that total is a floor, not the bill,
        # so it belongs in this count too.
        unpriced = bool(rec_tokens and (rec_cost_raw is None or cost_rec.get("unpriced_model")))
        # AI calls booked on the session because no workflow was open. They are
        # not in the session's turn totals, so they are added to its spend here
        # and to the feature rollup below. One that spent tokens without a price
        # makes the session's total a floor too.
        for inv in rec.get("ai_invocations") or []:
            if not isinstance(inv, dict):
                continue
            calls, tokens, usd, priced = _invocation_spend(inv)
            rec_tokens += tokens
            rec_calls += calls
            rec_cost = round(rec_cost + usd, 6)
            unpriced = unpriced or bool(tokens and not priced)
            session_invocations.append((inv, case_dom))
        if unpriced:
            unpriced_sessions += 1

        def _add_spend(bucket: dict) -> None:
            s = bucket["spend"]
            s["tokens"] += rec_tokens
            s["cost_usd"] = round(s["cost_usd"] + rec_cost, 6)
            s["llm_calls"] += rec_calls

        total_sessions += 1
        total_sends += sends
        all_users.add(u)
        if c:
            all_cases.add(c)
        grand_spend["tokens"] += rec_tokens
        grand_spend["cost_usd"] = round(grand_spend["cost_usd"] + rec_cost, 6)
        grand_spend["llm_calls"] += rec_calls

        for bucket in (domains[dom], case_domains[case_dom]):
            bucket["sessions"] += 1
            bucket["sends"] += sends
            bucket["users"].add(u)
            _add_spend(bucket)

        ub = users[u]
        ub["sessions"] += 1
        ub["sends"] += sends
        ub["first_seen"] = _min_iso(ub["first_seen"], created)
        ub["last_seen"] = _max_iso(ub["last_seen"], updated)
        _add_spend(ub)
        if c:
            ub["cases"][c] += 1

        if c:
            cb = cases[c]
            cb["sessions"] += 1
            cb["sends"] += sends
            _add_spend(cb)
            cb["first_seen"] = _min_iso(cb["first_seen"], created)
            cb["last_seen"] = _max_iso(cb["last_seen"], updated)
            if subj and not cb["subject"]:
                cb["subject"] = subj
            if itype and not cb["issue_type"]:
                cb["issue_type"] = itype
            cb["users"][u] += 1

        if date:
            db = daily[date]
            db["sessions"] += 1
            db["sends"] += sends
            db["users"].add(u)
            _add_spend(db)
            if c:
                db["cases"].add(c)

    # v5 workflow facts are aggregated separately so pre-chat AI usage and
    # attachment outcomes are visible without distorting session counts.
    feature_spend: dict[str, dict] = defaultdict(lambda: {
        "invocations": 0,
        "llm_calls": 0,
        "tokens": 0,
        "cost_usd": 0.0,
        "unpriced_invocations": 0,
        # by_domain is the pre-v6 alias for the agent rollup — the same meaning
        # it carries in the session summary, and the same one the per-invocation
        # `domain` field carries. Keying it by case technology instead would
        # make one name mean two things inside a single summary.json.
        "by_domain": defaultdict(lambda: {"invocations": 0, "tokens": 0, "cost_usd": 0.0}),
        "by_case_domain": defaultdict(lambda: {"invocations": 0, "tokens": 0, "cost_usd": 0.0}),
        "by_agent_domain": defaultdict(lambda: {"invocations": 0, "tokens": 0, "cost_usd": 0.0}),
    })
    attachment_stats = {
        "workflows": 0,
        "declared_yes": 0,
        "declared_no": 0,
        "declared_unknown": 0,
        "discovered_files": 0,
        "selected_files": 0,
        "download_succeeded_files": 0,
        "download_failed_files": 0,
        "reconciliation_status": Counter(),
        # Same shape again, keyed by the agent the workflow was analysed with.
        "by_agent": defaultdict(lambda: {
            "workflows": 0,
            "declared_yes": 0,
            "declared_no": 0,
            "declared_unknown": 0,
            "discovered_files": 0,
            "selected_files": 0,
            "download_succeeded_files": 0,
            "download_failed_files": 0,
        }),
    }
    def _add_invocation(inv: dict, case_dom: str) -> None:
        calls, tokens, usd, priced = _invocation_spend(inv)
        bucket = feature_spend[str(inv.get("feature_code") or "unknown")]
        bucket["invocations"] += 1
        bucket["llm_calls"] += calls
        bucket["tokens"] += tokens
        bucket["cost_usd"] = round(bucket["cost_usd"] + usd, 6)
        if tokens and not priced:
            bucket["unpriced_invocations"] += 1
        agent_dom = str(inv.get("agent_domain") or inv.get("domain") or UNKNOWN_DOMAIN)
        for dimension in ("by_domain", "by_agent_domain"):
            db = bucket[dimension][agent_dom]
            db["invocations"] += 1
            db["tokens"] += tokens
            db["cost_usd"] = round(db["cost_usd"] + usd, 6)
        cdb = bucket["by_case_domain"][case_dom]
        cdb["invocations"] += 1
        cdb["tokens"] += tokens
        cdb["cost_usd"] = round(cdb["cost_usd"] + usd, 6)

    for inv, case_dom in session_invocations:
        _add_invocation(inv, case_dom)
    for workflow in iter_workflows():
        case_dom = str(workflow.get("case_domain") or workflow.get("domain") or UNKNOWN_DOMAIN)
        for inv in workflow.get("ai_invocations") or []:
            if isinstance(inv, dict):
                _add_invocation(inv, case_dom)

        audit = workflow.get("attachment_audit")
        if not isinstance(audit, dict):
            continue
        attachment_stats["workflows"] += 1
        declared = audit.get("issue_declared_attached")
        declared_key = (
            "declared_yes" if declared is True
            else "declared_no" if declared is False
            else "declared_unknown"
        )
        attachment_stats[declared_key] += 1

        # The claim is classified before an agent is chosen, so it carries the
        # case technology (wifi/bt) and never "nw". Split it by the agents the
        # workflow actually ran instead — that is the wifi/nw/bt distinction
        # the three buttons on the main page make. A workflow analysed with
        # two agents counts under both; "none" means no agent was opened.
        agents = workflow.get("agents_used")
        agents = [a for a in agents if a] if isinstance(agents, list) else []
        for agent in (agents or ["none"]):
            ab = attachment_stats["by_agent"][str(agent)]
            ab["workflows"] += 1
            ab[declared_key] += 1

        for src, dst in (
            ("discovered_count", "discovered_files"),
            ("selected_count", "selected_files"),
            ("download_succeeded_count", "download_succeeded_files"),
            ("download_failed_count", "download_failed_files"),
        ):
            try:
                value = max(0, int(audit.get(src) or 0))
            except (TypeError, ValueError):
                continue
            attachment_stats[dst] += value
            for agent in (agents or ["none"]):
                attachment_stats["by_agent"][str(agent)][dst] += value

        attachment_stats["reconciliation_status"][str(audit.get("reconciliation_status") or "NONE")] += 1

    # v6 feedback submission facts deliberately carry no feedback text. They
    # answer only: how many detailed submits did each user make, and which
    # Case Numbers can those events be joined to in the feedback store?
    feedback_users: dict[str, dict] = defaultdict(
        lambda: {"submissions": 0, "case_numbers": set()}
    )
    feedback_cases: dict[str, dict] = defaultdict(
        lambda: {"submissions": 0, "users": set()}
    )
    feedback_total = 0
    for event in iter_feedback_submissions():
        feedback_total += 1
        user_name = str(event.get("user_name") or "anon").strip() or "anon"
        case_nbr = str(event.get("case_nbr") or "").strip()
        feedback_users[user_name]["submissions"] += 1
        if case_nbr:
            feedback_users[user_name]["case_numbers"].add(case_nbr)
            feedback_cases[case_nbr]["submissions"] += 1
            feedback_cases[case_nbr]["users"].add(user_name)
    feedback_stats = {
        "total_submissions": feedback_total,
        "distinct_users": len(feedback_users),
        "distinct_cases": len(feedback_cases),
        "by_user": {
            user_name: {
                "submissions": data["submissions"],
                "distinct_cases": len(data["case_numbers"]),
                "case_numbers": sorted(data["case_numbers"]),
            }
            for user_name, data in sorted(feedback_users.items())
        },
        "by_case": {
            case_nbr: {
                "submissions": data["submissions"],
                "distinct_users": len(data["users"]),
                "users": sorted(data["users"]),
            }
            for case_nbr, data in sorted(feedback_cases.items())
        },
    }

    try:
        handsfree_stats = _handsfree_stats()
    except Exception as e:
        print(f"[gather] handsfree stats skipped: {e}")
        handsfree_stats = {}

    feature_spend_out = {
        feature: {
            **data,
            "by_domain": dict(data["by_domain"]),
            "by_case_domain": dict(data["by_case_domain"]),
            "by_agent_domain": dict(data["by_agent_domain"]),
        }
        for feature, data in sorted(feature_spend.items())
    }
    attachment_stats["reconciliation_status"] = dict(attachment_stats["reconciliation_status"])
    attachment_stats["by_agent"] = {
        agent: dict(data)
        for agent, data in sorted(attachment_stats["by_agent"].items())
    }

    users_out = {
        u: {
            "sessions": v["sessions"],
            "sends": v["sends"],
            "distinct_cases": len(v["cases"]),
            "first_seen": v["first_seen"],
            "last_seen": v["last_seen"],
            "cases": dict(v["cases"].most_common()),
            "spend": v["spend"],
        }
        for u, v in users.items()
    }
    def _domains_out(source: dict[str, dict]) -> dict:
        return {
            d: {
                "sessions": v["sessions"],
                "sends": v["sends"],
                "distinct_users": len(v["users"]),
                "spend": v["spend"],
            }
            for d, v in sorted(source.items())
        }

    domains_out = _domains_out(domains)
    case_domains_out = _domains_out(case_domains)
    cases_out = {
        c: {
            "sessions": v["sessions"],
            "sends": v["sends"],
            "distinct_users": len(v["users"]),
            "first_seen": v["first_seen"],
            "last_seen": v["last_seen"],
            "subject": v["subject"],
            "issue_type": v["issue_type"],
            "users": dict(v["users"].most_common()),
            "spend": v["spend"],
        }
        for c, v in cases.items()
    }
    daily_out = {
        d: {
            "sessions": v["sessions"],
            "sends": v["sends"],
            "distinct_users": len(v["users"]),
            "distinct_cases": len(v["cases"]),
            "spend": v["spend"],
        }
        for d, v in sorted(daily.items())
    }

    top_users = sorted(
        (
            {"user_name": u, "sessions": d["sessions"], "sends": d["sends"],
             "distinct_cases": d["distinct_cases"],
             "cost_usd": d["spend"]["cost_usd"], "tokens": d["spend"]["tokens"]}
            for u, d in users_out.items()
        ),
        key=lambda x: (x["sessions"], x["sends"]),
        reverse=True,
    )[:20]
    top_cases = sorted(
        (
            {"case_nbr": c, "sessions": d["sessions"], "sends": d["sends"],
             "distinct_users": d["distinct_users"], "subject": d["subject"],
             "cost_usd": d["spend"]["cost_usd"], "tokens": d["spend"]["tokens"]}
            for c, d in cases_out.items()
        ),
        key=lambda x: (x["sessions"], x["distinct_users"]),
        reverse=True,
    )[:20]

    summary = {
        "schema_version": GATHER_SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "total_sessions": total_sessions,
        "total_sends": total_sends,
        "distinct_users": len(all_users),
        "distinct_cases": len(all_cases),
        "spend": grand_spend,
        # Sessions that burned tokens but could not be priced (model missing
        # from configs/llm_pricing.py). Non-zero means total cost is understated.
        "unpriced_sessions": unpriced_sessions,
        # by_domain is the pre-v6 name for the agent rollup; kept for existing
        # consumers. by_case_domain is the new, independent technology split.
        "by_domain": domains_out,
        "by_agent_domain": domains_out,
        "by_case_domain": case_domains_out,
        "feature_spend": feature_spend_out,
        "attachment_stats": attachment_stats,
        "feedback_stats": feedback_stats,
        "handsfree_stats": handsfree_stats,
        "top_users": top_users,
        "top_cases": top_cases,
    }
    return {
        "summary": summary,
        "users": users_out,
        "cases": cases_out,
        "daily": daily_out,
        "domains": domains_out,
        "agent_domains": domains_out,
        "case_domains": case_domains_out,
        "feature_spend": feature_spend_out,
        "attachment_stats": attachment_stats,
        "feedback_stats": feedback_stats,
        "handsfree_stats": handsfree_stats,
    }


def _iter_handsfree_records(kind: str) -> Iterator[dict]:
    """Yield the Beacon records of one kind from BOTH builds' folders.

    Unlike the chatbot readers above, which list the flat (exe) root only so
    that developer runs stay out of the support numbers, the Beacon rollup
    has to read ``developer/`` as well: the Beacon server is a source
    checkout started by a scheduled task, so every `processed` event - the
    denominator of the whole funnel - lives there, and so do the views and
    posts of reviewers who run from source. Reading the flat root alone
    reported an almost empty funnel while the server had processed dozens
    of cases. One draft's records also span both folders (processed by the
    source-run server, opened by a reviewer on the EXE), and the funnel can
    only join them on `draft_id` when it is given both.

    Each record still says which build wrote it (`execution_mode`), and
    `_handsfree_stats` counts the records per build.
    """
    try:
        root = _resolve_root()
    except Exception:
        return
    for mode in _EXECUTION_MODES:
        event_dir = _root_for_mode(root, mode) / kind
        try:
            user_dirs = list(event_dir.iterdir()) if event_dir.exists() else []
        except OSError:
            continue
        for user_dir in user_dirs:
            if not user_dir.is_dir():
                continue
            for f in user_dir.glob("*.json"):
                try:
                    rec = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(rec, dict):
                    yield rec


def iter_handsfree_posts() -> Iterator[dict]:
    """Yield Beacon post events (record_handsfree_post), of both builds."""
    yield from _iter_handsfree_records("handsfree_posts")


def _handsfree_stats() -> dict:
    """Rollup of the Beacon post events: how many posts, by whom, from which
    page, with what visibility, and how often the suggestion was edited.
    Covers the records of both builds (see _iter_handsfree_records)."""
    by_via: Counter = Counter()
    by_visibility: Counter = Counter()
    by_mode: Counter = Counter()
    by_backend: Counter = Counter()
    users: dict[str, dict] = defaultdict(
        lambda: {"posts": 0, "failed": 0, "edited": 0, "by_via": Counter(), "case_numbers": set()})
    total = ok_posts = edited = 0
    similarity_sum = 0.0
    cases: set = set()
    posts = list(iter_handsfree_posts())
    funnel_records = list(iter_handsfree_events())
    # Which build wrote the records behind these numbers, by the record's own
    # field; a record from before the field existed is counted as "unknown".
    by_build: dict[str, dict] = defaultdict(lambda: {"post_events": 0, "funnel_records": 0})
    for key, records in (("post_events", posts), ("funnel_records", funnel_records)):
        for rec in records:
            by_build[str(rec.get("execution_mode") or "unknown")][key] += 1
    try:
        funnel = handsfree_funnel(posts, funnel_records)
    except Exception as e:
        print(f"[gather] handsfree funnel skipped: {e}")
        funnel = {}
    for event in posts:
        total += 1
        user_name = str(event.get("user_name") or "anon").strip() or "anon"
        via = str(event.get("via") or "api")
        entry = users[user_name]
        if not event.get("ok"):
            entry["failed"] += 1
            continue
        ok_posts += 1
        edit = event.get("edit") if isinstance(event.get("edit"), dict) else {}
        by_via[via] += 1
        by_visibility[str(event.get("visibility") or "unknown")] += 1
        by_mode[str(event.get("draft_mode") or "unknown")] += 1
        by_backend[str(event.get("backend") or "unknown")] += 1
        entry["posts"] += 1
        entry["by_via"][via] += 1
        case_nbr = str(event.get("case_nbr") or "").strip()
        if case_nbr:
            cases.add(case_nbr)
            entry["case_numbers"].add(case_nbr)
        if edit.get("changed"):
            edited += 1
            entry["edited"] += 1
        try:
            similarity_sum += float(edit.get("similarity", 1.0))
        except (TypeError, ValueError):
            similarity_sum += 1.0
    return {
        "total_events": total,
        "posts": ok_posts,
        "failed_posts": total - ok_posts,
        "distinct_users": len(users),
        "distinct_cases": len(cases),
        "edited_posts": edited,
        "posted_as_suggested": ok_posts - edited,
        "mean_similarity": round(similarity_sum / ok_posts, 3) if ok_posts else None,
        "by_via": dict(by_via),
        "by_visibility": dict(by_visibility),
        "by_draft_mode": dict(by_mode),
        "by_backend": dict(by_backend),
        "by_execution_mode": {mode: dict(counts) for mode, counts in sorted(by_build.items())},
        "by_user": {
            user_name: {
                "posts": data["posts"],
                "failed": data["failed"],
                "edited": data["edited"],
                "by_via": dict(data["by_via"]),
                "distinct_cases": len(data["case_numbers"]),
                "case_numbers": sorted(data["case_numbers"]),
            }
            for user_name, data in sorted(users.items())
        },
        # The path TO those posts: processed -> shown -> opened -> posted.
        "funnel": funnel,
    }


def iter_handsfree_events() -> Iterator[dict]:
    """Yield Beacon funnel records: the events of record_handsfree_event and
    the per-day "listed" files of record_handsfree_listed (told apart by
    `record_type`), of both builds."""
    yield from _iter_handsfree_records("handsfree_events")


# A queued draft nobody has opened after this many days counts as backlog.
HANDSFREE_UNSEEN_DAYS = 3
_MAX_BACKLOG_ROWS = 20


def _iso_ts(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def _spread(values: Any) -> dict:
    """Median and 90th percentile (nearest rank) of a list of seconds."""
    vals = sorted(v for v in values if isinstance(v, (int, float)) and v >= 0)
    if not vals:
        return {"count": 0, "median_seconds": None, "p90_seconds": None}
    mid = len(vals) // 2
    median = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    p90 = vals[max(0, -(-len(vals) * 9 // 10) - 1)]
    return {"count": len(vals), "median_seconds": round(median), "p90_seconds": round(p90)}


def _rate(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 3) if whole else None


def handsfree_funnel(posts: Any, events: Any, *, now: Optional[float] = None,
                     unseen_after_days: int = HANDSFREE_UNSEEN_DAYS) -> dict:
    """The Beacon overview: of the cases the server processed, how many
    drafts were shown to a reviewer, opened, and posted - and how long each
    step took. Pure: takes the post records and the funnel records as lists.

    Counted per draft, over the drafts that have a `processed` event, so
    every rate shares one denominator. A draft the server posted by itself
    (auto_post) never needed a reviewer and is reported on its own line
    rather than as an unviewed draft; a trial draft can never be posted and
    is left out. Drafts that were viewed or posted but were queued before
    this tracking existed are counted as `untracked_drafts` only.

    A draft that left the queue without being posted or rejected by a
    reviewer (its case closed, it passed the retention age, the case was
    reset, or the system refused it as a second first response: a `removed`
    event) keeps its place in the counts up to that point, but is `removed`,
    not `pending`, and is not backlog: nobody can act on it any more."""
    now_ts = time.time() if now is None else float(now)
    drafts: dict[str, dict] = {}

    def entry(draft_id: str) -> dict:
        return drafts.setdefault(draft_id, {
            "processed": None, "listed_at": None, "viewed_at": None, "views": 0,
            "viewers": set(), "view_vias": set(), "dwell": [], "posted_at": None,
            "post_via": "", "edited": False, "rejected_at": None,
            "removed_at": None, "removed_reason": "",
            "edit_saved": 0, "handoff": 0, "log_folder": 0,
        })

    def earliest(current: Optional[float], candidate: Optional[float]) -> Optional[float]:
        if candidate is None:
            return current
        return candidate if current is None else min(current, candidate)

    for rec in events or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("record_type") == "handsfree_listed_day":
            listed = rec.get("drafts") if isinstance(rec.get("drafts"), dict) else {}
            for draft_id, info in listed.items():
                d = entry(str(draft_id))
                d["listed_at"] = earliest(d["listed_at"], _iso_ts((info or {}).get("at")))
            continue
        draft_id, kind = str(rec.get("draft_id") or ""), rec.get("kind")
        if not draft_id:
            continue
        d, at = entry(draft_id), _iso_ts(rec.get("at"))
        if kind == "processed":
            if d["processed"] is None or (at or 0) < (_iso_ts(d["processed"].get("at")) or 0):
                d["processed"] = rec
        elif kind == "viewed":
            d["views"] += 1
            d["viewed_at"] = earliest(d["viewed_at"], at)
            d["viewers"].add(str(rec.get("user_name") or "anon"))
            d["view_vias"].add(str(rec.get("via") or "api"))
            if isinstance(rec.get("dwell_seconds"), (int, float)):
                d["dwell"].append(rec["dwell_seconds"])
        elif kind == "rejected":
            d["rejected_at"] = earliest(d["rejected_at"], at)
        elif kind == "removed":
            d["removed_at"] = earliest(d["removed_at"], at) or 0.0
            d["removed_reason"] = str(rec.get("reason") or "unknown")
        elif kind in ("edit_saved", "handoff", "log_folder"):
            d[kind] += 1

    for post in posts or []:
        if not isinstance(post, dict) or not post.get("ok") or not post.get("draft_id"):
            continue
        d, at = entry(str(post["draft_id"])), _iso_ts(post.get("posted_at"))
        if d["posted_at"] is None or (at is not None and at < d["posted_at"]):
            d["posted_at"] = at if at is not None else d["posted_at"] or 0.0
            d["post_via"] = str(post.get("via") or "api")
            edit = post.get("edit") if isinstance(post.get("edit"), dict) else {}
            d["edited"] = bool(edit.get("changed"))

    by_outcome: Counter = Counter()
    by_trigger: Counter = Counter()
    by_mode: Counter = Counter()
    by_source: Counter = Counter()
    viewed_by_via: Counter = Counter()
    posted_by_via: Counter = Counter()
    removed_by_reason: Counter = Counter()
    weeks: dict[str, dict] = defaultdict(
        lambda: {"queued": 0, "viewed": 0, "posted": 0, "reviewers": set()})
    cases: set = set()
    viewers: set = set()
    trial = untracked = queued = auto_posted = 0
    reached = viewed = posted = posted_after_view = edited = rejected = removed = 0
    views_total = edits_saved = handoffs = log_folders = 0
    dwell: list = []
    t_processing: list = []
    t_to_view: list = []
    t_view_to_post: list = []
    t_to_post: list = []
    backlog: list = []

    for draft_id, d in drafts.items():
        proc = d["processed"]
        if proc is None:
            if d["views"] or d["posted_at"] is not None:
                untracked += 1
            continue
        if proc.get("trial"):
            trial += 1
            continue
        outcome = str(proc.get("outcome") or "queued")
        by_outcome[outcome] += 1
        by_trigger[str(proc.get("trigger") or "unknown")] += 1
        case_nbr = str(proc.get("case_nbr") or "")
        if case_nbr:
            cases.add(case_nbr)
        if isinstance(proc.get("processing_seconds"), (int, float)) and proc.get("primary", True):
            t_processing.append(proc["processing_seconds"])
        if outcome != "queued":
            continue
        queued += 1
        by_mode[str(proc.get("mode") or "unknown")] += 1
        by_source[str(proc.get("source") or "unknown")] += 1
        created = _iso_ts(proc.get("at"))
        is_posted = d["posted_at"] is not None
        if is_posted and d["post_via"] == "auto_post":
            auto_posted += 1
            continue

        week = weeks[datetime.fromtimestamp(created).strftime("%G-W%V") if created else "unknown"]
        week["queued"] += 1
        is_viewed = d["viewed_at"] is not None
        if is_viewed or d["listed_at"] is not None:
            reached += 1
        if is_viewed:
            viewed += 1
            week["viewed"] += 1
            week["reviewers"] |= d["viewers"]
            viewers |= d["viewers"]
            views_total += d["views"]
            dwell.extend(d["dwell"])
            for via in d["view_vias"]:
                viewed_by_via[via] += 1
            if created is not None:
                t_to_view.append(d["viewed_at"] - created)
        edits_saved += d["edit_saved"]
        handoffs += d["handoff"]
        log_folders += d["log_folder"]
        if is_posted:
            posted += 1
            week["posted"] += 1
            posted_by_via[d["post_via"]] += 1
            edited += 1 if d["edited"] else 0
            if created is not None and d["posted_at"]:
                t_to_post.append(d["posted_at"] - created)
            # A posted draft can still be opened ("show posted"): only a view
            # that came before the post led to it. A post with no usable time
            # cannot be placed, and is given the benefit of the doubt.
            if is_viewed and (not d["posted_at"] or d["viewed_at"] <= d["posted_at"]):
                posted_after_view += 1
                if d["posted_at"]:
                    t_view_to_post.append(d["posted_at"] - d["viewed_at"])
        elif d["rejected_at"] is not None:
            rejected += 1
        elif d["removed_at"] is not None:
            removed += 1
            removed_by_reason[d["removed_reason"]] += 1
        elif not is_viewed and created is not None:
            age_days = (now_ts - created) / 86400
            if age_days >= unseen_after_days:
                backlog.append({"draft_id": draft_id, "case_nbr": case_nbr,
                                "mode": str(proc.get("mode") or ""),
                                "age_days": round(age_days, 1)})

    for_review = queued - auto_posted
    backlog.sort(key=lambda row: row["age_days"], reverse=True)
    return {
        "handsfree_event_version": HANDSFREE_EVENT_VERSION,
        # 1. what the server did in the background
        "processed": {
            "runs": sum(by_outcome.values()),
            "distinct_cases": len(cases),
            "by_outcome": dict(by_outcome),          # queued | skipped | error
            "by_trigger": dict(by_trigger),
            "drafts_queued": queued,
            "by_mode": dict(by_mode),
            "by_source": dict(by_source),
            "auto_posted": auto_posted,
            "trial_drafts": trial,
        },
        # 2-5. what became of the drafts that needed a reviewer
        "drafts_for_review": for_review,
        "reached": reached,                          # shown in a reviewer's queue
        "viewed": viewed,                            # opened by a reviewer
        "viewed_by_via": dict(viewed_by_via),        # a draft opened on both pages counts in both
        "posted": posted,
        "posted_by_via": dict(posted_by_via),
        "posted_after_view": posted_after_view,
        "posted_as_suggested": posted - edited,
        "posted_after_edit": edited,
        "rejected": rejected,
        # left the queue neither posted nor rejected by a reviewer: case
        # closed, retention age, case reset, or a duplicate first response
        "removed": removed,
        "removed_by_reason": dict(removed_by_reason),
        "pending": for_review - posted - rejected - removed,
        "rates": {
            "reach_rate": _rate(reached, for_review),
            "view_rate": _rate(viewed, for_review),
            "click_through_rate": _rate(viewed, reached),
            "post_rate": _rate(posted, for_review),
            "post_rate_of_viewed": _rate(posted_after_view, viewed),
            "edit_rate": _rate(edited, posted),
        },
        "engagement": {
            "views": views_total,
            "distinct_reviewers": len(viewers),
            "mean_dwell_seconds": round(sum(dwell) / len(dwell)) if dwell else None,
            "edits_saved": edits_saved,
            "chatbot_handoffs": handoffs,
            "log_folder_opens": log_folders,
        },
        # 6. how long each step took
        "turnaround": {
            "processing": _spread(t_processing),
            "ready_to_first_view": _spread(t_to_view),
            "first_view_to_post": _spread(t_view_to_post),
            "ready_to_post": _spread(t_to_post),
        },
        # 7. server work nobody has looked at
        "unseen_backlog": {
            "after_days": unseen_after_days,
            "count": len(backlog),
            "oldest": backlog[:_MAX_BACKLOG_ROWS],
        },
        "by_week": {
            name: {"queued": w["queued"], "viewed": w["viewed"], "posted": w["posted"],
                   "reviewers": len(w["reviewers"])}
            for name, w in sorted(weeks.items())
        },
        "untracked_drafts": untracked,
    }


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def rebuild_aggregates() -> dict:
    """Regenerate <root>/aggregates/*.json from the bronze layer.

    Returns the summary dict (useful as an HTTP response body).
    """
    aggs = compute_aggregates()
    try:
        root = _resolve_root()
    except Exception as e:
        print(f"[gather] aggregate rebuild: cannot resolve root: {e}")
        return aggs["summary"]
    out_dir = root / "aggregates"
    for name, data in aggs.items():
        try:
            _write_json_atomic(out_dir / f"{name}.json", data)
        except Exception as e:
            print(f"[gather] aggregate write failed ({name}): {e}")
    return aggs["summary"]


def _maybe_rebuild_aggregates_async() -> None:
    """Schedule a background aggregate rebuild, debounced by ``_AGG_COOLDOWN_SEC``."""
    global _last_agg_at
    if _outbox_root is not None:
        # Buffering locally: the only records visible are this machine's
        # undelivered ones, so a rollup built now would be a wrong answer
        # written to a folder nobody reads. It rebuilds after the drain.
        return
    now = time.time()
    with _agg_lock:
        if now - _last_agg_at < _AGG_COOLDOWN_SEC:
            return
        _last_agg_at = now
    try:
        threading.Thread(target=_safe_rebuild, daemon=True).start()
    except Exception as e:
        print(f"[gather] aggregate dispatch failed: {e}")


def _safe_rebuild() -> None:
    try:
        rebuild_aggregates()
    except Exception as e:
        print(f"[gather] aggregate rebuild failed: {e}")
