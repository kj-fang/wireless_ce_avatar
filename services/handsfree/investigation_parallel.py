"""Run the multi-agent investigation next to the existing Beacon flow, for comparison only.

Switched on with AVATAR_INVESTIGATION_PARALLEL=1 (default off). When on, runner.analyze_case starts this
in a background thread. It never changes the existing analysis, draft, queue or anything posted to IPS:
its only output is the investigation case state, saved to a local folder (AVATAR_INVESTIGATION_DIR, default
a folder under the system temp directory; deliberately not the shared Handsfree folder, because it holds
case text and results that have not been approved for sharing). The comments and the description are
the text sources. When Handsfree's own analysis ended with a decoded log, that log is available too: the
Investigator may ask for it, and Handsfree's own log agent analyzes it (see investigation_logsource.py).
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .case_reader import _normalize_comments, _timestamp_key
from .investigation_demo import run_manual_question
from .investigation_logsource import build_log_source
from .investigation_narrowing import (
    build_case_background, case_context_enabled, narrowing_enabled, prompt_cache_enabled,
)
from .investigation_contracts import ACTIVE_STATUSES
from .investigation_store import InvestigationConflict, InvestigationStore
from .investigation_history import history_check_enabled
from .investigation_batch import BatchPlan, compose_batch_draft, compose_combined_reply, plan_batch
from .investigation_trigger import TriggerDecision, comment_id, test_any_author_enabled
from .queue import _atomic_write

PARALLEL_ENV = "AVATAR_INVESTIGATION_PARALLEL"
DIR_ENV = "AVATAR_INVESTIGATION_DIR"
ONLY_ENV = "AVATAR_INVESTIGATION_ONLY"
MAX_HISTORY_COMMENTS = 20
_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()


def parallel_enabled(environ) -> bool:
    return str(environ.get(PARALLEL_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def investigation_only_enabled(environ) -> bool:
    """Default OFF. When on (and the investigation itself is on), Handsfree's own analysis stops right after
    the case has been fetched: only the multi-agent investigation runs, so none of Handsfree's model calls
    are spent."""
    return str(environ.get(ONLY_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def investigation_root(environ) -> Path:
    configured = str(environ.get(DIR_ENV, "")).strip()
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "beacon_investigation"


def replay_path(root: Path, case_id: str) -> Path:
    """Where the step-by-step progress events and final result of a parallel run are kept, so the demo
    page's /replay can show the same robot animation after the fact instead of only the end state."""
    if not isinstance(case_id, str) or re.fullmatch(r"[A-Za-z0-9]+", case_id) is None:
        raise ValueError("case_id must contain only ASCII letters and digits")
    return Path(root) / f"{case_id}.replay.json"


def describe_failure(error: BaseException) -> str:
    """What stopped a run, in one short line. Only the investigation's own error types, whose messages we
    wrote, show their text. Everything else is named by its type alone: a pydantic ValidationError quotes the
    input it rejected (customer or model text), a JSON error quotes the document, and a model or network error
    may quote a request, a URL or a credential. (All of those are ValueError subclasses, so the type is what
    counts, not isinstance(error, ValueError).)"""
    from .investigation_controller import InvalidTransition
    from .investigation_store import InvalidInvestigationState
    if isinstance(error, (InvalidTransition, InvalidInvestigationState, InvestigationConflict)):
        return f"{type(error).__name__}: {' '.join(str(error).split())[:200]}"
    return type(error).__name__


def save_replay(root: Path, case_id: str, events: list[dict], result: dict | None, error: str = "") -> None:
    """Best-effort: a replay sidecar is a convenience for the demo page, never a reason to fail the run.
    A run that stopped before it produced a result keeps the reason, so the page can say why it is empty."""
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
        _atomic_write(replay_path(root, case_id), json.dumps({"events": events, "result": result, "error": error},
                                                              ensure_ascii=False))
    except Exception:
        pass


def replay_error(root: Path, case_id: str) -> str:
    """Why the last run of this case stopped without a result, or an empty string."""
    try:
        return str(json.loads(replay_path(root, case_id).read_text(encoding="utf-8")).get("error") or "")
    except Exception:
        return ""


def load_replay(root: Path, case_id: str) -> tuple[list[dict], dict | None]:
    """The events/result saved by the most recent run_parallel call for this case, or ([], None) if there
    is none yet (an older state saved before this existed, or the sidecar could not be read)."""
    try:
        data = json.loads(replay_path(root, case_id).read_text(encoding="utf-8"))
        events = data.get("events")
        return (events if isinstance(events, list) else [], data.get("result"))
    except Exception:
        return [], None


SINCE_SUFFIX = ".since.json"


def since_path(root: Path, case_id: str) -> Path:
    replay_path(root, case_id)                    # validates the case number
    return Path(root) / f"{case_id}{SINCE_SUFFIX}"


def selection_path(root: Path, case_id: str) -> Path:
    replay_path(root, case_id)
    return Path(root) / f"{case_id}.selection.json"


def read_selection(root: Path, case_id: str) -> dict:
    try:
        value = json.loads(selection_path(root, case_id).read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(value.get("id") or ""))
                or not value.get("start")):
            return {}
        return value
    except (OSError, ValueError, TypeError):
        return {}


def selection_root(root: Path, case_id: str, selection: dict) -> Path:
    selection_path(root, case_id)
    selection_id = str(selection.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", selection_id):
        raise ValueError("invalid selection id")
    return Path(root) / "selected-runs" / case_id / selection_id


def set_selection(root: Path, case_id: str, start: str = "", end: str = "") -> dict:
    path = selection_path(root, case_id)
    if InvestigationStore(Path(root)).is_claimed(case_id):
        return {"busy": True}
    selection = {"id": uuid.uuid4().hex, "start": start, "end": end} if start else {}
    _atomic_write(path, json.dumps(selection))
    return {"busy": False, "start": start, "end": end}


OVERRIDE_KEEP_S = 7 * 24 * 3600     # a purge's time is a test aid: after a week it is forgotten, like a finished case


def read_since_override(root: Path, case_id: str) -> str:
    """The `since` time a purge left for this case (see purge_case), or '' (none, unreadable or older than a week)."""
    try:
        path = since_path(root, case_id)
        if time.time() - path.stat().st_mtime > OVERRIDE_KEEP_S:
            return ""
        return str(json.loads(path.read_text(encoding="utf-8")).get("since") or "")
    except Exception:
        return ""


def purge_case(root: Path, case_id: str, since: str = "") -> dict:
    """Reset one case for a repeated experiment: remove its saved state, claim, step log and replay file. The
    optional `since` is remembered and used instead of the scan's own time for the next run, so the comments
    written after it are the batch again even though the scan has moved on. Refuses while a run holds the case."""
    replay_path(root, case_id)                    # ValueError for anything but letters and digits
    store = InvestigationStore(Path(root))
    if store.is_claimed(case_id):
        return {"busy": True, "state_removed": False, "since": ""}
    removed = store.purge(case_id)
    for path in (replay_path(root, case_id), since_path(root, case_id)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    since = str(since or "").strip()
    if since:
        _atomic_write(since_path(root, case_id), json.dumps({"since": since}))
    return {"busy": False, "state_removed": removed, "since": since}


def comments_after(comments: Any, cut: str) -> list[dict]:
    """Only the comments written after `cut`; the earlier ones are dropped as if they did not exist (a comment
    without a time is kept: nothing says it is old). Used for the time a purge was given, so an old experiment
    on the same case is neither answered nor read as history."""
    rows = _normalize_comments(comments)
    limit = _timestamp_key(cut)
    return [row for row in rows if not row["ts"] or not limit or _timestamp_key(row["ts"]) > limit]


def _history_rows(comments: Any, trigger_text: str, *, before: str = "", skip_ids: tuple = ()) -> list[dict]:
    """Every other comment as {ts, author, text}, oldest first. With `before` (a request's own time) the comments
    written after it are left out: the request cannot know them. The request's own comments go by ID
    (`skip_ids`): its text is the cleaned one, the posted comment may still carry an upload notice."""
    rows = [row for row in _normalize_comments(comments)
            if row["text"] != trigger_text and comment_id(row) not in skip_ids]
    if before:
        limit = _timestamp_key(before)
        rows = [row for row in rows if not row["ts"] or not limit or _timestamp_key(row["ts"]) <= limit]
    return rows


def _history(comments: Any, trigger_text: str, *, before: str = "", skip_ids: tuple = ()) -> list[str]:
    """Every other comment as source text, labeled with its author, newest last and bounded."""
    rows = _history_rows(comments, trigger_text, before=before, skip_ids=skip_ids)
    return [f"{row['author'] or 'Unknown'}: {row['text'][:4000]}" for row in rows[-MAX_HISTORY_COMMENTS:]]


def _log_source_for(snapshot: dict | None, log_runner, trigger_time: Any = None, archive: str = "",
                    pinned: bool = False, candidates: tuple | None = None):
    """The case's decoded log as a LogSource, wired to `log_runner` (a HandsfreeRunner) for decoding
    another capture, preparing another archive and for the analysis itself. `trigger_time` is the time of the
    comment that started this run: the archive closest to it is preferred. None when there is no log."""
    if not snapshot or log_runner is None:
        return None

    def analyze(*, log_path, domain, objective, issue_time, context, client, step_callback=None,
                allowed_skills=None):
        return log_runner.analyze_log_directed(
            log_path=log_path, domain=domain, objective=objective, issue_time=issue_time,
            case_nbr=context.case_nbr, subject=context.subject, description=context.description,
            issue_type=context.issue_type, attachment_time=context.attachment_time,
            env_detail=context.env_detail, client=client, allowed_skills=allowed_skills,
            **({"step_callback": step_callback} if step_callback else {}))

    prepare = getattr(log_runner, "prepare_archive_log", None)

    def load(name, issue_time=""):
        # With the customer's time the capture inside the archive is chosen for it; without, as before.
        return prepare(name, snapshot, issue_time) if issue_time else prepare(name, snapshot)

    align_issue_time = getattr(log_runner, "_align_issue_time", None)

    def align(raw, log_path):
        """A reported time placed in the log's clock, and whether the log covers it (same rule as the
        analysis's own time-coverage check)."""
        from utils.issue_time_utils import read_log_time_range
        first, last = read_log_time_range(log_path)
        if first is None or last is None:
            # A log with a clock and no date (a parsed DDD / miracast log) has no range to compare against.
            from .investigation_narrowing import align_clock_only
            return align_clock_only(raw, log_path)
        if align_issue_time is None:
            return None
        return align_issue_time(raw, log_path, first, last)

    source = build_log_source(snapshot, decode=getattr(log_runner, "_decode_capture", None), analyze=analyze,
                              trigger_time=trigger_time, archive_loader=load if prepare else None,
                              align=align)
    build_agent = getattr(log_runner, "_build_agent", None)
    if source is not None and callable(build_agent):
        source.skills = dict(build_agent(source.domain).skills)
    if source is not None and archive:
        source.prefer(archive, pinned=pinned)        # the log this request is about comes first (only one if pinned)
    if source is not None and candidates is not None:
        source.restrict(candidates)                 # a request checked by its time: only these logs may answer it
    return source


def run_parallel(case_nbr: str, comments: Any, description: str, llm, *, root: Path,
                 trigger_update: str = "", progress: Callable[[str], None] | None = None,
                 runner=run_manual_question, environ: Any = None, log_snapshot: dict | None = None,
                 log_runner=None, since: str = "", **runner_options) -> TriggerDecision:
    """One comparison run. Returns the trigger decision; never raises. Only NEW_CASE and RESUME run the
    agents. The case claim keeps two workers (or a repeated scan) from running the same case at once.

    Every customer comment since the case was last handled is one batch (see investigation_batch): each
    request in it runs on its own, oldest first, against the log it is about, and one combined reply is
    written. `since` is the scan's own time for a case with no saved state."""
    say = progress or (lambda message: None)
    any_author = test_any_author_enabled(environ) if environ is not None else False
    if environ is not None:
        # Both switches default ON (see investigation_narrowing); the run records which were on.
        runner_options.setdefault("narrowing", narrowing_enabled(environ))
        runner_options.setdefault("case_context", case_context_enabled(environ))
        runner_options.setdefault("prompt_cache", prompt_cache_enabled(environ))
        runner_options.setdefault("history_check", history_check_enabled(environ))
    if any_author:
        say("investigation parallel: TEST MODE — treating any comment author as the customer trigger; "
            "do not run this against a server that also serves real cases")
    try:
        store = InvestigationStore(root)
        case_id = str(case_nbr)
        selection = read_selection(root, case_id)
        work_root = selection_root(root, case_id, selection) if selection else root
        work_store = InvestigationStore(work_root)
        cut = "" if selection else read_since_override(root, case_id)
        if cut:
            comments = comments_after(comments, cut)      # nothing before the purge's time is read in any way
        since = cut or str(since or "")
        attachments = (log_snapshot or {}).get("attachment_list")

        def plan_now() -> BatchPlan:
            return plan_batch(comments, work_store.load(case_id), since=since, trigger_update=trigger_update,
                              any_author=any_author, attachment_list=attachments,
                              selected_start=selection.get("start", ""), selected_end=selection.get("end", ""))

        plan = plan_now()
        if plan.kind not in {"NEW_CASE", "RESUME"}:
            say(f"investigation parallel: {plan.kind}, nothing to run: {plan.note}")
            return TriggerDecision(plan.kind)
        holder = f"parallel-{uuid.uuid4().hex[:8]}"
        if store.claim(case_id, holder) is not None:
            say("investigation parallel: case is being worked on elsewhere, skipped")
            return TriggerDecision(plan.kind, plan.requests[-1].comment, plan.source_snapshot)
        try:
            # Re-read under the claim: another worker may have handled these comments meanwhile.
            plan = plan_now()
            if plan.kind not in {"NEW_CASE", "RESUME"}:
                say(f"investigation parallel: {plan.kind}, nothing to run")
                return TriggerDecision(plan.kind)
            # Capture the same step-by-step events the live demo page shows, so /replay can play them
            # back later. `progress` is `run_parallel`'s own string-message callback (bound above as
            # `say`), so it can never arrive through **runner_options; collected.append is the only
            # progress sink `runner()` (run_manual_question) is given here.
            collected: list[dict] = []
            total = len(plan.requests)
            batch: list[dict] = []
            last_result: dict | None = None
            last_error = ""
            try:
                for number, request in enumerate(plan.requests, 1):
                    stamp = request.comment.comment_id.split("#", 1)[0]       # the comment ID starts with its stamp
                    if total > 1:
                        collected.append({
                            "role": "ORCHESTRATOR", "phase": "started", "step": "BATCH_REQUEST",
                            "model_usage": "NO_MODEL_CALL", "state": "", "round": 0,
                            "message": f"Request {number} of {total}: \"{request.comment.text[:120]}\". "
                                       f"{request.note}"})
                    log_source = _log_source_for(log_snapshot, log_runner, stamp, request.archive, request.pinned,
                                                 request.candidates)
                    if log_source is not None:
                        say(f"investigation parallel: the case log is available (capture {log_source.current_id})")
                    history = _history(comments, request.comment.text, before=stamp, skip_ids=request.source_ids)
                    options = dict(runner_options)
                    if options.get("case_context") and "case_background" not in options:
                        # Bounded raw text, no model call: the description, recent comments and attachment notes.
                        options["case_background"] = build_case_background(
                            str(description or ""), history, attachments)
                    item = {"comment_id": request.comment.comment_id, "quote": request.comment.text[:400],
                            "archive": request.archive, "binding": request.binding, "note": request.note,
                            "posted_text": request.raw_text[:1200], "comment_count": len(request.source_ids)}
                    try:
                        last_result = runner(
                            request.comment.text, work_root, llm=llm, history=history,
                            description=str(description or "")[:16000], resume=work_store.load(case_id) is not None or last_result is not None,
                            case_id=case_id, trigger=request.comment,
                            source_snapshot=(plan.source_snapshot if number == 1 else
                                             f"{plan.source_snapshot}-request-{number}"),
                            progress=collected.append, log_source=log_source,
                            history_rows=_history_rows(comments, request.comment.text, before=stamp,
                                                       skip_ids=request.source_ids), **options)
                        last_error = ""
                        item.update(status=str(last_result["state"]["status"]),
                                    reply=str(last_result.get("customer_reply") or ""),
                                    draft=str(last_result.get("reviewer_draft") or ""), failed=False)
                    except Exception as error:
                        last_error = describe_failure(error)
                        item.update(status="FAILED", error=last_error, reply="", draft="", failed=True)
                        _close_unfinished_run(work_store, case_id, last_error)
                        if total == 1:
                            raise
                        say(f"investigation parallel: request {number} stopped ({last_error}); continuing")
                    batch.append(item)
            finally:
                # Saved even on failure: a partial step log, and the reason it stopped, are worth looking at.
                result = last_result
                if total > 1 and result is not None:
                    result = dict(result)
                    combined = compose_combined_reply(
                        [{"quote": b["quote"], "reply": b["reply"], "failed": b["failed"], "status": b["status"]}
                         for b in batch],
                        [c.text for c in plan.skipped_old])
                    result["batch"] = [{k: v for k, v in b.items() if k not in {"reply", "draft"}} for b in batch]
                    result["combined_customer_reply"] = combined
                    result["reviewer_draft"] = compose_batch_draft(combined, batch)
                    collected.append({"role": "ORCHESTRATOR", "phase": "completed", "step": "BATCH_REPLY",
                                      "model_usage": "NO_MODEL_CALL", "state": "", "round": 0,
                                      "message": "One combined customer reply for every request, in the order "
                                                 "they were asked: " + combined[:8000]})
                save_replay(work_root, case_id, collected, result,
                            "" if any(not b.get("failed") for b in batch) else last_error)
            if last_result is None:
                say(f"investigation parallel: stopped ({last_error or 'no request finished'}); "
                    "existing flow unaffected")
            else:
                say(f"investigation parallel: finished as {last_result['state']['status']} "
                    f"(route {last_result.get('final_route')}); {total} request(s); state saved, "
                    "existing flow unaffected")
        finally:
            store.release(case_id, holder)
        return TriggerDecision(plan.kind, plan.requests[-1].comment, plan.source_snapshot)
    except (InvestigationConflict, Exception) as error:        # comparison only: never disturb the caller
        say(f"investigation parallel: stopped ({describe_failure(error)}); existing flow unaffected")
        return TriggerDecision("NO_CUSTOMER_COMMENT")


def _close_unfinished_run(store: InvestigationStore, case_id: str, reason: str) -> None:
    """A request that stopped midway leaves the case in a working state, which refuses a new comment. Close that
    run as BLOCKED, with what it had gathered, so the next request of the batch can take its comment."""
    from .investigation_controller import interrupt_run
    try:
        current = store.load(case_id)
        if current is not None and current.status in ACTIVE_STATUSES:
            store.save(interrupt_run(current, f"The request stopped before it finished ({reason})"),
                       expected_revision=current.revision)
    except Exception as error:                      # best effort; the next request reports its own failure
        print(f"[handsfree.investigation] could not close the unfinished run of {case_id}: {type(error).__name__}")


def start_parallel(case_nbr: str, comments: Any, description: str, llm, *, environ,
                   trigger_update: str = "", progress: Callable[[str], None] | None = None,
                   log_snapshot: dict | None = None, log_runner=None, since: str = "",
                   prepare_comments: Callable[[Any], Any] | None = None,
                   **runner_options) -> threading.Thread | None:
    """Start the comparison run in a background thread so the existing analysis is not delayed. Does
    nothing unless enabled, and not twice for the same case at once in this process."""
    if not parallel_enabled(environ):
        return None
    case_id = str(case_nbr)
    with _RUNNING_LOCK:
        if case_id in _RUNNING:
            return None
        _RUNNING.add(case_id)

    def work():
        try:
            rows = comments
            if prepare_comments is not None:
                # Runs here, in the background thread, so a slow step (reading screenshots) delays nothing else.
                try:
                    rows = prepare_comments(comments) or comments
                except Exception as error:
                    rows = comments
                    if progress:
                        progress(f"investigation parallel: comments not prepared ({describe_failure(error)})")
            run_parallel(case_id, rows, description, llm, root=investigation_root(environ),
                         trigger_update=trigger_update, progress=progress, environ=environ,
                         log_snapshot=log_snapshot, log_runner=log_runner, since=since, **runner_options)
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(case_id)

    thread = threading.Thread(target=work, daemon=True, name=f"investigation-parallel-{case_id}")
    thread.start()
    return thread
