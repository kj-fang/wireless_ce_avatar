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
import uuid
from pathlib import Path
from typing import Any, Callable

from .case_reader import _normalize_comments
from .investigation_demo import run_manual_question
from .investigation_logsource import build_log_source
from .investigation_store import InvestigationConflict, InvestigationStore
from .investigation_trigger import TriggerDecision, select_trigger, test_any_author_enabled
from .queue import _atomic_write

PARALLEL_ENV = "AVATAR_INVESTIGATION_PARALLEL"
DIR_ENV = "AVATAR_INVESTIGATION_DIR"
MAX_HISTORY_COMMENTS = 20
_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()


def parallel_enabled(environ) -> bool:
    return str(environ.get(PARALLEL_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def investigation_root(environ) -> Path:
    configured = str(environ.get(DIR_ENV, "")).strip()
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "beacon_investigation"


def replay_path(root: Path, case_id: str) -> Path:
    """Where the step-by-step progress events and final result of a parallel run are kept, so the demo
    page's /replay can show the same robot animation after the fact instead of only the end state."""
    if not isinstance(case_id, str) or re.fullmatch(r"[A-Za-z0-9]+", case_id) is None:
        raise ValueError("case_id must contain only ASCII letters and digits")
    return Path(root) / f"{case_id}.replay.json"


def save_replay(root: Path, case_id: str, events: list[dict], result: dict | None) -> None:
    """Best-effort: a replay sidecar is a convenience for the demo page, never a reason to fail the run."""
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
        _atomic_write(replay_path(root, case_id), json.dumps({"events": events, "result": result},
                                                              ensure_ascii=False))
    except Exception:
        pass


def load_replay(root: Path, case_id: str) -> tuple[list[dict], dict | None]:
    """The events/result saved by the most recent run_parallel call for this case, or ([], None) if there
    is none yet (an older state saved before this existed, or the sidecar could not be read)."""
    try:
        data = json.loads(replay_path(root, case_id).read_text(encoding="utf-8"))
        events = data.get("events")
        return (events if isinstance(events, list) else [], data.get("result"))
    except Exception:
        return [], None


def _history(comments: Any, trigger_text: str, *, any_author: bool = False) -> list[str]:
    """Every other comment as source text, labeled with its author, newest last and bounded. In test
    mode (any_author) this is unchanged: every comment was already a candidate source either way."""
    rows = [row for row in _normalize_comments(comments) if row["text"] != trigger_text]
    return [f"{row['author'] or 'Unknown'}: {row['text'][:4000]}" for row in rows[-MAX_HISTORY_COMMENTS:]]


def _log_source_for(snapshot: dict | None, log_runner):
    """The case's decoded log as a LogSource, wired to `log_runner` (a HandsfreeRunner) for decoding
    another capture and for the analysis itself. None when there is no such log."""
    if not snapshot or log_runner is None:
        return None

    def analyze(*, log_path, domain, objective, issue_time, context, client):
        return log_runner.analyze_log_directed(
            log_path=log_path, domain=domain, objective=objective, issue_time=issue_time,
            case_nbr=context.case_nbr, subject=context.subject, description=context.description,
            issue_type=context.issue_type, attachment_time=context.attachment_time,
            env_detail=context.env_detail, client=client)

    return build_log_source(snapshot, decode=getattr(log_runner, "_decode_capture", None), analyze=analyze)


def run_parallel(case_nbr: str, comments: Any, description: str, llm, *, root: Path,
                 trigger_update: str = "", progress: Callable[[str], None] | None = None,
                 runner=run_manual_question, environ: Any = None, log_snapshot: dict | None = None,
                 log_runner=None, **runner_options) -> TriggerDecision:
    """One comparison run. Returns the trigger decision; never raises. Only NEW_CASE and RESUME run the
    agents. The case claim keeps two workers (or a repeated scan) from running the same case at once."""
    say = progress or (lambda message: None)
    any_author = test_any_author_enabled(environ) if environ is not None else False
    if any_author:
        say("investigation parallel: TEST MODE — treating any comment author as the customer trigger; "
            "do not run this against a server that also serves real cases")
    try:
        store = InvestigationStore(root)
        case_id = str(case_nbr)
        decision = select_trigger(comments, store.load(case_id), trigger_update, any_author=any_author)
        if decision.kind not in {"NEW_CASE", "RESUME"}:
            say(f"investigation parallel: {decision.kind}, nothing to run")
            return decision
        holder = f"parallel-{uuid.uuid4().hex[:8]}"
        if store.claim(case_id, holder) is not None:
            say("investigation parallel: case is being worked on elsewhere, skipped")
            return decision
        try:
            # Re-read under the claim: another worker may have handled this comment meanwhile.
            decision = select_trigger(comments, store.load(case_id), trigger_update, any_author=any_author)
            if decision.kind not in {"NEW_CASE", "RESUME"}:
                say(f"investigation parallel: {decision.kind}, nothing to run")
                return decision
            # Capture the same step-by-step events the live demo page shows, so /replay can play them
            # back later. `progress` is `run_parallel`'s own string-message callback (bound above as
            # `say`), so it can never arrive through **runner_options; collected.append is the only
            # progress sink `runner()` (run_manual_question) is given here.
            collected: list[dict] = []
            outcome: dict = {}
            log_source = _log_source_for(log_snapshot, log_runner)
            if log_source is not None:
                say(f"investigation parallel: the case log is available (capture {log_source.current_id})")
            try:
                outcome["result"] = runner(
                    decision.comment.text, root, llm=llm,
                    history=_history(comments, decision.comment.text, any_author=any_author),
                    description=str(description or "")[:16000], resume=decision.kind == "RESUME",
                    case_id=case_id, trigger=decision.comment, source_snapshot=decision.source_snapshot,
                    progress=collected.append, log_source=log_source, **runner_options)
            finally:
                # Saved even on failure: a partial step log is still useful to look at.
                save_replay(root, case_id, collected, outcome.get("result"))
            result = outcome["result"]
            say(f"investigation parallel: finished as {result['state']['status']} "
                f"(route {result.get('final_route')}); state saved, existing flow unaffected")
        finally:
            store.release(case_id, holder)
        return decision
    except (InvestigationConflict, Exception) as error:        # comparison only: never disturb the caller
        say(f"investigation parallel: stopped ({type(error).__name__}); existing flow unaffected")
        return TriggerDecision("NO_CUSTOMER_COMMENT")


def start_parallel(case_nbr: str, comments: Any, description: str, llm, *, environ,
                   trigger_update: str = "", progress: Callable[[str], None] | None = None,
                   log_snapshot: dict | None = None, log_runner=None,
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
            run_parallel(case_id, comments, description, llm, root=investigation_root(environ),
                         trigger_update=trigger_update, progress=progress, environ=environ,
                         log_snapshot=log_snapshot, log_runner=log_runner, **runner_options)
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(case_id)

    thread = threading.Thread(target=work, daemon=True, name=f"investigation-parallel-{case_id}")
    thread.start()
    return thread
