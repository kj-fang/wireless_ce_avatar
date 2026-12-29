"""
Beacon (handsfree replyer) orchestration: check-now runs and approve-and-post.

One check run at a time (module lock). All state the UI needs lives in
`run_state` (thread-safe copies via get_run_state) and the HandsfreeStore
queue/ledger on disk.

v1 posting policy: a human click (approve_and_post) posts, except that the
opt-in auto_post_first_response option posts a case's first reply asking
the customer for missing items through that same function. The auto_post
config flag is reserved for the future confidence-gated mode and is
deliberately not consulted anywhere yet.
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from .composer import compose, AI_MARKER, CHECKLIST_TAG, ECHO_SECTION_START
from .ips_client import IpsClient, PostUnsupported
from .queue import HandsfreeStore, open_store
from .runner import HandsfreeRunner


def _store() -> HandsfreeStore:
    return open_store()


_run_lock = threading.Lock()
_run_state: dict = {"status": "idle"}
_state_lock = threading.Lock()


def get_run_state() -> dict:
    # Polled every 2 s by the page: in-memory only, never the shared folder.
    with _state_lock:
        s = dict(_run_state)
        if isinstance(s.get("events"), list):
            s["events"] = [dict(e) for e in s["events"]]
        if isinstance(s.get("cases"), list):
            s["cases"] = [dict(c) for c in s["cases"]]
        if isinstance(s.get("case_details"), dict):
            s["case_details"] = copy.deepcopy(s["case_details"])
    try:
        from . import scheduler
        s["auto"] = scheduler.status()
    except Exception as e:
        s["auto"] = {"error": f"{type(e).__name__}: {e}"}
    return s

def _set_state(**fields) -> None:
    with _state_lock:
        _run_state.update(fields)


_MAX_CASE_DETAILS = 60


def _update_case_details(case_nbr: str, fields: dict) -> None:
    """Merge structured facts about one case of the current run into the run
    state (the page's live panel). Bounded: the oldest cases drop first."""
    with _state_lock:
        details = _run_state.setdefault("case_details", {})
        entry = details.get(str(case_nbr))
        if entry is None:
            entry = details[str(case_nbr)] = {"case_nbr": str(case_nbr),
                                              "started_at": time.time()}
        entry.update(fields)
        entry["updated_at"] = time.time()
        if len(details) > _MAX_CASE_DETAILS:
            for key in sorted(details, key=lambda k: details[k].get("started_at", 0))[
                    : len(details) - _MAX_CASE_DETAILS]:
                details.pop(key, None)


def _log_event(message: str) -> None:
    with _state_lock:
        events = _run_state.setdefault("events", [])
        events.append({"ts": time.strftime("%H:%M:%S"), "message": message})
        if len(events) > 200:
            del events[: len(events) - 200]
    print(f"[handsfree] {message}")


def start_check_now(owner_name: Optional[str] = None,
                    created_date: str = "TODAY") -> dict:
    """Kick off a background check run. Returns {ok, error?}."""
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "a check run is already in progress"}
    try:
        from . import analysis_mode
        store = analysis_mode.store_for_mode(_store(), analysis_mode.load())
        cfg = store.load_config()
        owner = (owner_name or "").strip() or cfg.get("owner_name") or ""
        if not owner:
            _run_lock.release()
            return {"ok": False, "error": "no owner name configured"}
        if owner_name and owner != cfg.get("owner_name"):
            store.save_config({"owner_name": owner})
    except Exception:
        _run_lock.release()
        raise

    _set_state(status="running", owner=owner, created_date=created_date,
               started_at=time.time(),
               events=[], cases=[], case_details={}, error=None)

    t = threading.Thread(target=_run_check, args=(owner, store, created_date),
                         daemon=True, name="handsfree-check")
    t.start()
    return {"ok": True, "owner": owner}


def _track_event(kind: str, *, draft_id: str = "", case_nbr: str = "", via: str = "",
                 key: str = "", update_only: bool = False, gather_root: str = "", **details) -> None:
    """Usage record of one step of a draft's life before the post
    (gather_service.record_handsfree_event): the server processed a case, a
    reviewer opened / edited / rejected a draft. `update_only` adds to an
    event already recorded under `key` and never starts one. Never raises
    and never delays the caller - the write runs on the Gather service's
    own thread."""
    try:
        from services import gather_service
        from . import scheduler
        gather_service.record_handsfree_event(
            kind, draft_id=draft_id, case_nbr=case_nbr, via=via, key=key,
            handsfree_role=scheduler.role(), details=details, update_only=update_only,
            **({"root_override": gather_root} if gather_root else {}))
    except Exception as e:
        print(f"[handsfree] {kind} of {draft_id or case_nbr} not recorded for usage tracking: "
              f"{type(e).__name__}: {e}")


def _track_listed(rows: list, *, via: str = "") -> None:
    """Usage record of the drafts shown in a reviewer's queue
    (gather_service.record_handsfree_listed). Never raises."""
    try:
        from services import gather_service
        from . import scheduler
        gather_service.record_handsfree_listed(rows, via=via, handsfree_role=scheduler.role())
    except Exception as e:
        print(f"[handsfree] queue listing not recorded for usage tracking: "
              f"{type(e).__name__}: {e}")


def _track_removed(rows: list, *, reason: str) -> None:
    """Usage record of drafts that left the queue without a reviewer's
    decision: cleaned up because the case closed ("case_closed") or the
    draft passed the retention age ("retention"), or archived by a case
    reset ("case_reset"). Without it such a draft would count as pending -
    and, never opened, as unseen backlog - for good, though nobody can open
    it any more. A posted or rejected draft already has its outcome and a
    "skipped" row was never a draft; those are left out. Never raises."""
    for row in rows or []:
        try:
            draft_id = str(row.get("draft_id") or "")
            if (not draft_id or draft_id.endswith("__skipped")
                    or row.get("status") in ("posted", "rejected", "skipped")):
                continue
            _track_event("removed", draft_id=draft_id, case_nbr=str(row.get("case_nbr") or ""),
                         reason=reason, draft_status=str(row.get("status") or ""),
                         mode=str(row.get("mode") or ""))
        except Exception as e:
            print(f"[handsfree] removal not recorded for usage tracking: {type(e).__name__}: {e}")


def _track_processed(rec: dict, *, outcome: str, primary: bool, started: float, gather_root: str = "") -> None:
    """One `processed` event per queue row the server wrote: the denominator
    of the review funnel. `trigger` is the run that produced it (the run
    state's mode: "auto-scan (scheduled)", "single-case", ...)."""
    with _state_lock:
        trigger = str(_run_state.get("mode") or "check")
    _track_event(
        "processed", draft_id=str(rec.get("draft_id") or ""),
        case_nbr=str(rec.get("case_nbr") or ""),
        outcome=outcome, primary=primary, trigger=trigger,
        mode=str(rec.get("mode") or ""), source=str(rec.get("source") or "ips"),
        trial=bool(rec.get("trial")), owner_name=str(rec.get("owner_name") or ""),
        confidence=rec.get("confidence"),
        gather_root=gather_root,
        processing_seconds=round(max(0.0, time.time() - started), 1))


def _analyze_and_enqueue(store: HandsfreeStore, case_nbr: str,
                         case_id: str = "", subject: str = "",
                         owner_name: str = "",
                         trial: Optional[bool] = None,
                         case_ctx=None, source: str = "ips",
                         trigger_update: str = "", since: str = "") -> Optional[dict]:
    """Shared per-case body for check runs and manual single-case runs.

    trial: the run's captured trial-mode flag (run_auto_scan fixes it once
    per round so a Settings change mid-run cannot turn the closed cases it
    selected into postable drafts); None = read the config now (manual runs).
    """
    def _progress(stage, detail, _c=case_nbr):
        _log_event(f"[{_c}] {stage}: {detail}")

    def _snapshot(fields, _c=case_nbr):
        _update_case_details(_c, fields)

    _update_case_details(case_nbr, {"case_id": case_id, "subject": subject,
                                    "owner_name": owner_name, "finished": False,
                                    "current_stage": "", "draft_id": "",
                                    "fr_draft_id": ""})
    started = time.time()
    runner = HandsfreeRunner(progress_cb=_progress, snapshot_cb=_snapshot)
    from . import analysis_mode
    settings = analysis_mode.load()
    store = analysis_mode.store_for_mode(store, settings)
    runner._analysis_environment = analysis_mode.environment_for_mode(
        settings["mode"], os.environ, settings["paths"])
    # Setting "reader_sees_images": passed only when on, so with it off the
    # call is the one every runner (and stand-in for it) has always taken.
    reader_images = ({"reader_sees_images": True}
                     if store.load_config().get("reader_sees_images") else {})
    analysis = runner.analyze_case(
        case_nbr, case_ctx=case_ctx, trigger_update=trigger_update,
        **reader_images, **({"since": since} if since else {}))
    _update_case_details(case_nbr, {"source": source})
    if not owner_name and source == "ips":
        # A single-case run knows no owner from a scan: ask IPS, so the draft
        # shows in that owner's own-cases view (best effort, never fatal).
        owner_name = _case_owner(case_id or analysis.case_id)
        if owner_name:
            _update_case_details(case_nbr, {"owner_name": owner_name})

    # Trial mode (Settings): tuning on historical / closed cases — every
    # draft is flagged and can never be posted. Resolved before the first
    # way out of this function, so a case skipped during a tuning run is
    # reported as part of that run too.
    if trial is None:
        trial = bool(store.load_config().get("trial_mode"))
    trial = bool(trial)

    if analysis.mode in ("unsupported", "investigation_only") or settings["mode"] == "robot":
        store.mark_skipped(case_nbr, analysis.error, owner_name=owner_name)
        store.record_skipped(case_nbr=case_nbr, case_id=case_id or analysis.case_id,
                             subject=subject or analysis.subject,
                             reason=analysis.error, owner_name=owner_name,
                             analysis=analysis.to_dict())
        _log_event(f"[{case_nbr}] skipped: {analysis.error}")
        _update_case_details(case_nbr, {"skipped": analysis.error})
        # The queue keeps ONE skipped row per case (a re-run overwrites it),
        # but every run that skipped the case is a run of its own in the
        # usage numbers: under the row's id a later run - a trial one, say -
        # would rewrite the record of an earlier one.
        run_stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(started))
        _track_processed({"draft_id": f"{case_nbr}__skipped_{run_stamp}", "case_nbr": case_nbr,
                          "mode": analysis.mode, "source": source, "owner_name": owner_name,
                          "trial": trial},
                         outcome="skipped", primary=True, started=started,
                         **({"gather_root": settings["paths"]["gather"]}
                            if settings["mode"] == "robot" else {}))
        return None

    fr_rec = None
    # Pre-fill the first-response checklist: pipeline facts first, then one
    # LLM pass over the rest. Failure never blocks the drafts. A case that
    # could not even be fetched (mode "error") has nothing to fill from and
    # gets no customer reply, so the LLM pass is skipped there.
    if analysis.mode in ("error", "question"):
        reason = analysis.error or "question route has its own draft"
        _log_event(f"[{case_nbr}] first response: skipped ({reason})")
    else:
        try:
            from .checklist import build_fills
            from configs.global_configs import app_config
            analysis.checklist_fills = build_fills(
                analysis, llm=getattr(app_config, "llm_helper", None))
            filled = sum(1 for sec in analysis.checklist_fills.values()
                         for e in sec if e.get("provided"))
            total = sum(len(sec) for sec in analysis.checklist_fills.values())
            _log_event(f"[{case_nbr}] first response: domain "
                       f"'{analysis.issue_domain or 'Others'}', pre-filled "
                       f"{filled}/{total} checklist items, driver "
                       f"{getattr(analysis, 'driver_version', '') or '?'} vs latest "
                       f"{getattr(analysis, 'latest_driver', '') or '?'}: "
                       f"{getattr(analysis, 'driver_check', '') or 'not checked'}")
            # The runner's final snapshot predates the fill: push what the
            # checklist concluded (required logs provided / missing, the asks).
            _update_case_details(case_nbr, {
                "checklist_decision": dict(getattr(analysis, "checklist_decision", None) or {}),
                "issue_subcategory": analysis.issue_subcategory,
                "driver_check": getattr(analysis, "driver_check", ""),
                "driver_version": getattr(analysis, "driver_version", ""),
                "latest_driver": getattr(analysis, "latest_driver", ""),
                "checklist_summary": f"{filled}/{total}"})
        except Exception as e:
            print(f"[handsfree] checklist fill failed (continuing): {e}")

    # The customer-facing overview checklist goes out once per case: later
    # rounds (customer replied, new logs) get targeted asks only.
    analysis.first_response_done = store.first_response_posted(case_nbr)

    shared_log_path = _share_decoded_log(store, case_nbr, analysis.log_path)

    draft = compose(analysis)
    rec = store.enqueue(source=source, 
        case_nbr=case_nbr,
        case_id=case_id or analysis.case_id,
        subject=subject or analysis.subject,
        draft_plain=draft["plain"],
        draft_html=draft["html"],
        confidence=draft["confidence"],
        mode=analysis.mode,
        analysis=analysis.to_dict(),
        owner_name=owner_name,
        trial=trial,
        shared_log_path=shared_log_path,
    )
    _update_case_details(case_nbr, {"draft_id": rec["draft_id"]})
    _track_processed(rec, outcome="error" if analysis.mode == "error" else "queued",
                     primary=True, started=started)
    _log_event(
        f"[{case_nbr}] queued draft {rec['draft_id']} "
        f"(mode={analysis.mode}, confidence={draft['confidence']}"
        + (", TRIAL — posting disabled" if trial else "") + ")")
    _auto_post_first_response(store, rec, analysis)

    # Every case also gets a first-response checklist reply — except when the
    # primary draft already IS the first response (the request modes render
    # the same pre-filled checklist themselves), the case could not even be
    # fetched (mode "error": nothing to base a customer reply on), Intel is
    # waiting on the customer (nothing to ask), or the overview was already
    # sent in an earlier round.
    if (analysis.mode not in ("request_logs", "request_info", "error",
                              "waiting_customer", "question")
            and not analysis.first_response_done):
        from dataclasses import replace
        fr = replace(analysis, mode="first_response")
        fr_draft = compose(fr)
        fr_rec = store.enqueue(source=source, 
            case_nbr=case_nbr,
            case_id=case_id or analysis.case_id,
            subject=subject or analysis.subject,
            draft_plain=fr_draft["plain"],
            draft_html=fr_draft["html"],
            confidence=None,
            mode="first_response",
            # fr, not analysis: the review UI reads analysis.mode for the
            # "public reply to customer" visibility chip.
            analysis=fr.to_dict(),
            trial=trial,
            owner_name=owner_name,
            shared_log_path=shared_log_path,
        )
        _update_case_details(case_nbr, {"fr_draft_id": fr_rec["draft_id"]})
        _track_processed(fr_rec, outcome="queued", primary=False, started=started)
        _log_event(f"[{case_nbr}] queued first-response checklist draft "
                   f"{fr_rec['draft_id']}")
        _auto_post_first_response(store, fr_rec, fr)
    # Keep the live-panel history with the drafts, so opening a draft later
    # replays how that run went (Charles, 2026-10-20).
    try:
        live = _live_history(case_nbr)
        for d_id in [rec["draft_id"]] + ([fr_rec["draft_id"]] if fr_rec else []):
            store.update(d_id, live=live)
    except Exception as e:
        print(f"[handsfree] live history not saved (continuing): {e}")
    return rec


def _live_history(case_nbr: str) -> dict:
    """Snapshot of the run state for one case: its case_details entry and
    its stage events (what renderLivePanel needs to replay the run)."""
    with _state_lock:
        details = copy.deepcopy((_run_state.get("case_details") or {}).get(str(case_nbr)) or {})
        prefix = f"[{case_nbr}]"
        events = [dict(e) for e in (_run_state.get("events") or [])
                  if str(e.get("message", "")).startswith(prefix)]
        mode = _run_state.get("mode") or ""
        started = _run_state.get("started_at")
    details.setdefault("finished", True)
    return {"saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "run_mode": mode,
            "run_started_at": started, "case_details": {str(case_nbr): details},
            "events": events[-200:]}


def _case_owner(case_id: str) -> str:
    """IPS's Owner.Name for a case id, "" when it cannot be asked."""
    if not case_id:
        return ""
    try:
        return str(IpsClient().case_owner_name(case_id) or "")
    except Exception as e:
        _log_event(f"case owner lookup skipped: {type(e).__name__}: {e}")
        return ""


def _share_decoded_log(store: HandsfreeStore, case_nbr: str, log_path: str) -> str:
    """Shared copy of the decoded log, or "" (no log, or the copy failed —
    the draft then simply has no Open-folder button)."""
    import os
    if not log_path or not os.path.isfile(log_path):
        return ""
    try:
        shared = store.share_log(case_nbr, log_path)
        _log_event(f"[{case_nbr}] decoded log shared: {shared}")
        return shared
    except Exception as e:
        _log_event(f"[{case_nbr}] could not share the decoded log: {type(e).__name__}: {e}")
        return ""


def _run_check(owner: str, store: HandsfreeStore,
               created_date: str = "TODAY") -> None:
    try:
        cfg = store.load_config()
        max_cases = int(cfg.get("max_cases_per_run") or 3)

        _log_event(f"querying IPS for cases assigned to '{owner}' "
               f"created {created_date.lower()}…")
        ips = IpsClient()
        refs = ips.find_new_cases(owner, created_date=created_date)
        _log_event(f"found {len(refs)} case(s) created {created_date.lower()} "
               "for this owner")

        fresh = [r for r in refs if not store.is_processed(r.case_nbr)]
        skipped = len(refs) - len(fresh)
        if skipped:
            _log_event(f"skipping {skipped} already-processed case(s)")
        fresh = fresh[:max_cases]
        _set_state(cases=[r.to_dict() for r in fresh])

        for ref in fresh:
            _log_event(f"analyzing case {ref.case_nbr} — {ref.subject[:60]}")
            _analyze_and_enqueue(store, ref.case_nbr,
                                 case_id=ref.case_id, subject=ref.subject,
                                 owner_name=owner)

        _set_state(status="done", finished_at=time.time())
        _log_event("check run complete — review the queue below")
    except Exception as e:
        print(f"[handsfree] check run failed:\n{traceback.format_exc()}")
        _set_state(status="error", error=f"{type(e).__name__}: {e}",
                   finished_at=time.time())
        _log_event(f"check run FAILED: {e}")
    finally:
        _run_lock.release()


# ---------------------------------------------------------------------------
# automatic scan: new cases + customer updates on open cases
# ---------------------------------------------------------------------------

def _parse_iso(s: str):
    """Salesforce ('2026-10-05T10:07:12.000+0000') and our own local ISO
    stamps -> aware datetime; None when unparseable."""
    from datetime import datetime, timezone
    raw = str(s or "").strip()
    if not raw:
        return None
    raw = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", raw.replace("Z", "+00:00"))
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def select_auto_work(open_cases: list, updates: dict, ledger_lookup,
                     since_iso: str) -> list[tuple]:
    """Which open cases need a round, newest first. Pure (unit-testable).

    open_cases:    [CaseRef]           updates: {case_id: latest customer
    comment ISO}   ledger_lookup(case_nbr) -> ledger entry dict
    Returns [(CaseRef, reason, update_iso)] — a case qualifies on EITHER
    condition (new case OR new customer comment), not both:
      * a case created after `since_iso` that was never analyzed -> new case
      * a customer comment newer than the case's last analysis (and not the
        update already run for) -> customer update
    """
    since = _parse_iso(since_iso)
    work = []
    for ref in open_cases:
        entry = ledger_lookup(ref.case_nbr) or {}
        upd = updates.get(ref.case_id, "")
        analyzed = _parse_iso(entry.get("analyzed_at", ""))
        if upd and upd != entry.get("last_customer_update"):
            upd_dt = _parse_iso(upd)
            if analyzed is None or (upd_dt and upd_dt > analyzed):
                work.append((ref, f"customer update at {upd}", upd))
                continue
        created = _parse_iso(ref.created)
        if not entry and created and since and created >= since:
            work.append((ref, "new case", ref.created))
    work.sort(key=lambda w: w[2], reverse=True)
    return work


def _is_closed(ref) -> bool:
    """Closed state of a CaseRef: IsClosed when the client could query it,
    else the Status text."""
    closed = getattr(ref, "closed", None)
    if closed is not None:
        return bool(closed)
    return str(getattr(ref, "status", "") or "").strip().lower().startswith("closed")


def select_list_view_work(refs: list, updates: dict, ledger_lookup,
                          include_closed: bool) -> tuple:
    """Which cases of an IPS list view need a round, in list order. Pure.

    A case qualifies when it was never analyzed (new to the list) or a
    customer comment is newer than its last analysis (same rule as the
    owner source). Closed cases are skipped unless include_closed (trial
    mode in Settings); the number skipped comes back too so the run log can
    say why nothing ran. Returns ([(CaseRef, reason, stamp)], skipped_closed).
    """
    work, skipped_closed = [], 0
    for ref in refs:
        if not include_closed and _is_closed(ref):
            skipped_closed += 1
            continue
        entry = ledger_lookup(ref.case_nbr) or {}
        if not entry:
            work.append((ref, "not analyzed yet", ref.created))
            continue
        upd = updates.get(ref.case_id, "")
        if upd and upd != entry.get("last_customer_update"):
            upd_dt = _parse_iso(upd)
            analyzed = _parse_iso(entry.get("analyzed_at", ""))
            if analyzed is None or (upd_dt and upd_dt > analyzed):
                work.append((ref, f"customer update at {upd}", upd))
    return work, skipped_closed


def run_auto_scan(store: HandsfreeStore, owner: str = "", max_cases: int = 10,
                  trigger: str = "scheduled", list_view: str = "",
                  on_start=None, list_views: Optional[list] = None,
                  owners: Optional[list] = None) -> dict:
    """One automatic round. Source: the open cases of the owner(s) with new
    customer activity since the last scan (default; `owners` is the full
    list, `owner` the legacy single name — each owner keeps its own "since"
    stamp and a case owned by two of them runs once), or — when list_views
    (or the single list_view) is given — the union of the cases of those
    IPS list views (in list order, each case once) not yet analyzed or with
    new customer comments (closed ones only in trial mode). The per-case
    pipeline runs for each; drafts land in the review queue — nothing posts.
    Remembers the scan time per source. Returns a summary; {"ok": False}
    when a run is already in progress. on_start() is called once the run
    holds the lock and the state says "running" (the UI's Run-now handshake)."""
    from datetime import datetime, timedelta, timezone

    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "a run is already in progress"}
    started = datetime.now(timezone.utc)
    owner = (owner or "").strip()
    owner_list: list = []
    for o in list(owners or []) + [owner]:
        name = str(o or "").strip()
        if name and name.casefold() not in {x.casefold() for x in owner_list}:
            owner_list.append(name)
    owner = owner_list[0] if owner_list else ""
    views: list = []
    for v in list(list_views or []) + [list_view]:
        name = str(v or "").strip()
        if name and name not in views:
            views.append(name)
    list_view = views[0] if views else ""          # truthy = list-view source
    source = (("IPS list view " if len(views) == 1 else "IPS list views ")
              + ", ".join(f"'{v}'" for v in views)) if views else (
              "open cases of " + ", ".join(f"'{o}'" for o in owner_list))
    summary: dict = {"ok": True, "trigger": trigger, "started_at": started.isoformat(),
                     "source": source, "cases": []}
    store_ready = False
    try:
        from . import analysis_mode
        store = analysis_mode.store_for_mode(store, analysis_mode.load())
        store_ready = True
        _set_state(status="running", owner=owner or None, mode=f"auto-scan ({trigger})",
                   started_at=time.time(), events=[], cases=[], case_details={}, error=None)
        if on_start is not None:
            on_start()
        cfg = store.load_config()
        trial = bool(cfg.get("trial_mode"))
        scan_times = dict(cfg.get("auto_last_scan_by_owner") or {})
        default_since = (started - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _since_for(key: str, legacy: str = "") -> str:
            return scan_times.get(key) or legacy or default_since

        scan_key = ("listview:" + "|".join(sorted(v.casefold() for v in views))
                    if views else owner.casefold())
        # Older configs kept one stamp, valid only for the configured owner.
        cfg_owner = str(cfg.get("owner_name") or "").casefold()
        legacy_since = (cfg.get("auto_last_scan_at") or ""
                        if not list_view and owner.casefold() == cfg_owner else "")
        since_iso = _since_for(scan_key, legacy_since)
        # The owner source: one "since" per owner (the config keys are per
        # owner already); the log line names the first.
        owner_since = {o: _since_for(o.casefold(),
                                     cfg.get("auto_last_scan_at") or ""
                                     if o.casefold() == cfg_owner else "")
                       for o in owner_list}
        _log_event(f"auto-scan ({trigger}): {source}, customer activity since "
                   + (since_iso if list_view or len(owner_list) <= 1 else
                      ", ".join(f"{o}: {owner_since[o]}" for o in owner_list)))
        ips = IpsClient()
        if list_view:
            refs, seen_nbrs = [], set()
            for view in views:
                view_refs = ips.list_view_cases(view)
                fresh = [r for r in view_refs if r.case_nbr not in seen_nbrs]
                seen_nbrs.update(r.case_nbr for r in fresh)
                refs.extend(fresh)
                if len(views) > 1:
                    _log_event(f"list view '{view}': {len(view_refs)} case(s), "
                               f"{len(fresh)} not already listed by an earlier view")
            updates = ips.find_customer_updates(
                [c.case_id for c in refs], since_iso,
                **({"any_author": True} if isinstance(store, analysis_mode.RobotStore) else {}))
            work, skipped_closed = select_list_view_work(
                refs, updates, store.ledger_entry, include_closed=trial)
            line = (f"{len(refs)} case(s) in "
                    + ("the list view" if len(views) == 1 else f"{len(views)} list views")
                    + f", {len(updates)} with customer comments since then, {len(work)} to run")
            if skipped_closed:
                line += (f" — {skipped_closed} closed case(s) skipped (enable trial mode "
                         "in Settings to include closed cases)")
            if trial:
                line += " — trial mode: closed cases included, drafts cannot be posted"
            _log_event(line)
        else:
            # Each owner's open cases against that owner's own "since"; a case
            # that two owners share (reassigned between rounds) runs once.
            work, seen_nbrs = [], set()
            case_owner: dict = {}
            for o in owner_list:
                open_cases = ips.find_open_cases(o)
                o_since = owner_since[o]
                updates = ips.find_customer_updates(
                    [c.case_id for c in open_cases], o_since,
                    **({"any_author": True} if isinstance(store, analysis_mode.RobotStore) else {}))
                o_work = select_auto_work(open_cases, updates, store.ledger_entry, o_since)
                fresh = [w for w in o_work if w[0].case_nbr not in seen_nbrs]
                seen_nbrs.update(w[0].case_nbr for w in fresh)
                for w in fresh:
                    case_owner[w[0].case_nbr] = o
                work.extend(fresh)
                _log_event((f"owner '{o}': " if len(owner_list) > 1 else "")
                           + f"{len(open_cases)} open case(s), {len(updates)} with customer "
                           f"comments since then, {len(o_work)} to run"
                           + (f" ({len(o_work) - len(fresh)} already listed under an earlier owner)"
                              if len(o_work) != len(fresh) else ""))
            if len(owner_list) > 1:
                work.sort(key=lambda w: w[2], reverse=True)     # newest first across owners
        capped = len(work) > max_cases
        if capped:
            _log_event(f"capped to {max_cases} case(s) this round"
                       + ("" if list_view else " (newest first)"))
            work = work[:max_cases]
        _set_state(cases=[w[0].to_dict() for w in work])
        failed = 0
        for ref, reason, upd in work:
            _log_event(f"analyzing case {ref.case_nbr} — {reason} — {ref.subject[:60]}")
            try:
                rec = _analyze_and_enqueue(store, ref.case_nbr,
                                           case_id=ref.case_id, subject=ref.subject,
                                           owner_name=(case_owner.get(ref.case_nbr) if not list_view else "")
                                                      or owner or getattr(ref, "owner_name", ""),
                                           trial=trial,
                                           trigger_update=(upd if reason.startswith("customer update") else ""),
                                           since=(since_iso if list_view else
                                                  owner_since.get(case_owner.get(ref.case_nbr) or owner, since_iso)))
                if rec is not None and rec.get("mode") == "error":
                    # The runner could not even fetch the case (IPS/Snowflake
                    # hiccup): the draft only tells the reviewer. The update
                    # stays unconsumed and the ledger untouched (enqueue skips
                    # it for error drafts), so the next round retries.
                    failed += 1
                    _log_event(f"[{ref.case_nbr}] FAILED: "
                               f"{(rec.get('analysis') or {}).get('error') or 'case fetch failed'}"
                               " — retried next round")
                    summary["cases"].append({"case_nbr": ref.case_nbr, "reason": reason,
                                             "mode": "error"})
                    continue
                if upd and reason.startswith("customer update"):
                    store.mark_customer_update(ref.case_nbr, upd)
                summary["cases"].append({"case_nbr": ref.case_nbr, "reason": reason,
                                         "mode": rec.get("mode") if rec else "unsupported"})
            except Exception as e:
                print(f"[handsfree] auto-scan case {ref.case_nbr} failed:\n"
                      f"{traceback.format_exc()}")
                _log_event(f"[{ref.case_nbr}] FAILED: {type(e).__name__}: {e}")
                failed += 1
                summary["cases"].append({"case_nbr": ref.case_nbr, "reason": reason,
                                         "mode": "error"})
        result = f"{len(work)} case(s) run"
        if capped or failed:
            # Keep the window: the next round re-queries it and the ledger skips finished cases.
            result += " (capped/failed — window kept for the next round)"
            store.save_config({"auto_last_result": result})
        else:
            stamp = started.strftime("%Y-%m-%dT%H:%M:%SZ")
            scan_times = dict(store.load_config().get("auto_last_scan_by_owner") or {})
            for key in ([scan_key] if list_view else [o.casefold() for o in owner_list]):
                scan_times[key] = stamp
            updates_cfg = {"auto_last_scan_by_owner": scan_times, "auto_last_result": result}
            if not list_view and len(owner_list) == 1:
                updates_cfg["auto_last_scan_at"] = stamp
            store.save_config(updates_cfg)
        _set_state(status="done", finished_at=time.time())
        _log_event("auto-scan complete — review the queue below"
                   + (" (trial drafts cannot be posted)" if trial else ""))
    except Exception as e:
        print(f"[handsfree] auto-scan failed:\n{traceback.format_exc()}")
        summary.update(ok=False, error=f"{type(e).__name__}: {e}")
        if store_ready:
            store.save_config({"auto_last_result": f"failed: {type(e).__name__}: {e}"})
        _set_state(status="error", error=f"{type(e).__name__}: {e}",
                   finished_at=time.time())
        _log_event(f"auto-scan FAILED: {e}")
    finally:
        _run_lock.release()
    return summary


def start_case_run(case_nbr: str) -> dict:
    """Manual trigger: analyze ONE explicitly chosen case number.

    Bypasses owner/today detection AND the processed-case ledger (an explicit
    request means the user wants a fresh analysis even if the case was seen
    before) — duplicate-POST protection still applies at approve time.
    """
    from utils.check_ips_utils import normalise_ips
    raw = str(case_nbr or "").strip()
    case_nbr = normalise_ips(raw)
    if not case_nbr:
        return {"ok": False,
                "error": (f"{raw!r} is not an IPS case number (six to eight digits, "
                          "e.g. 01009610)") if raw else "empty case number"}
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "a run is already in progress"}

    store = _store()
    _set_state(status="running", owner=None, mode="single-case",
               case_nbr=case_nbr, started_at=time.time(),
               events=[], cases=[], case_details={}, error=None)
    if store.is_processed(case_nbr):
        _log_event(f"note: case {case_nbr} was analyzed before — re-running "
                   "on explicit request (approve-time duplicate guard still active)")

    def _run():
        try:
            _log_event(f"manual run: analyzing case {case_nbr}")
            _analyze_and_enqueue(store, case_nbr)
            _set_state(status="done", finished_at=time.time())
            _log_event("manual run complete — review the queue below")
        except Exception as e:
            print(f"[handsfree] manual run failed:\n{traceback.format_exc()}")
            _set_state(status="error", error=f"{type(e).__name__}: {e}",
                       finished_at=time.time())
            _log_event(f"manual run FAILED: {e}")
        finally:
            _run_lock.release()

    threading.Thread(target=_run, daemon=True, name="handsfree-case").start()
    return {"ok": True, "case_nbr": case_nbr}


# ---------------------------------------------------------------------------
# Outlook intake (2026-10-22): mail that names an IPS case
# ---------------------------------------------------------------------------

def _thread_folders(watch_folder: str = "") -> tuple:
    """Where a case's email thread is collected: the watched folder first
    (thread() does not descend into subfolders, so a watch folder such as
    'Inbox/Beacon' must be named or the triggering mail itself is missed),
    then the Inbox and Sent Items."""
    out: list = []
    for name in (str(watch_folder or "").strip(), "Inbox", "Sent Items"):
        if name and name.casefold() not in (n.casefold() for n in out):
            out.append(name)
    return tuple(out)


def _email_case_pass(store: HandsfreeStore, app, nbr: str, *, own: str,
                     reply_all: bool, trigger_entry_id: str = "", folder: str = "") -> dict:
    """One case on its EMAIL THREAD: collect the thread (the watched folder,
    Inbox and Sent Items; human mail only), save its files under
    <avatarfiles>/email_<case>, build the context, run the pipeline, attach
    the reply target to the drafts. Shared by the automatic round and the
    manual run. Returns {rec, email, msgs}; raises when no mail names the case."""
    from . import email_case as ec
    folders = _thread_folders(folder)
    msgs = app.thread(nbr, folders=folders, own_email=own)
    if not msgs:
        raise RuntimeError(f"no mail in the {', '.join(folders[:-1])} or {folders[-1]} names case {nbr}")
    thread_dir = str(Path(store.root).parent / f"email_{nbr}")
    for m in msgs:
        app.save_attachments(m, thread_dir)
    ctx = ec.build_case_context(nbr, msgs, thread_dir)
    target = ec.reply_target(msgs, trigger_entry_id=trigger_entry_id) or msgs[-1]
    email = {"entry_id": target.entry_id, "store_id": target.store_id,
             "subject": target.subject, "sender_name": target.sender_name,
             "sender_email": target.sender_email, "received": target.received,
             "reply_all": bool(reply_all), "thread_size": len(msgs),
             # Whose mailbox this is. An email draft has no IPS case owner; it
             # belongs to the reviewer whose Outlook holds the thread (Approve
             # saves the reply there), and the queue shows it to that user.
             "mailbox": str(own or "").strip().casefold()}
    _update_case_details(nbr, {"email": email, "source": "email", "subject": ctx.subject})
    _log_event(f"[{nbr}] email thread: {len(msgs)} mail(s) "
               f"({msgs[0].received[:10]} → {msgs[-1].received[:10]}), "
               f"{len(ctx.attachment_list)} file attachment(s), {len(ctx.image_files)} image(s); "
               f"the reply goes to {target.sender_name or target.sender_email}: {target.subject[:50]}")
    rec = _analyze_and_enqueue(store, nbr, subject=ctx.subject, case_ctx=ctx, source="email")
    draft_ids = []
    if rec is not None and rec.get("mode") != "error":
        draft_ids.append(rec["draft_id"])
        with _state_lock:
            fr_id = ((_run_state.get("case_details") or {}).get(nbr) or {}).get("fr_draft_id")
        if fr_id:
            draft_ids.append(fr_id)
        for d_id in draft_ids:
            store.update(d_id, email=email)
    return {"rec": rec, "email": email, "msgs": msgs, "draft_ids": draft_ids}


def _own_email(own_email: Optional[str]) -> str:
    if own_email is not None:
        return own_email
    try:
        from utils.helpers import detect_user_email
        return detect_user_email() or ""
    except Exception:
        return ""


def run_email_scan(store: HandsfreeStore, *, folder: str = "Inbox", max_cases: int = 3,
                   lookback_days: int = 7, trigger: str = "manual",
                   reply_all: bool = True, on_start=None,
                   own_email: Optional[str] = None) -> dict:
    """One Outlook round (stage 1 of the email intake). New mail received in
    the last `lookback_days` in the folder whose SUBJECT names a case as
    'IPS <eight digits>' starts a run for that case on its EMAIL THREAD
    (see _email_case_pass). One run per case per round, newest mail first.
    Automated mail, digests, mail without the subject form are remembered
    and listed as skipped with the reason."""
    from datetime import datetime, timedelta
    from . import outlook_source as ol
    from . import email_case as ec

    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "a run is already in progress"}
    source = f"Outlook folder '{folder or 'Inbox'}'"
    started = datetime.now().astimezone()
    summary: dict = {"ok": True, "trigger": trigger, "source": source,
                     "started_at": started.isoformat(timespec="seconds"),
                     "cases": [], "skipped": []}
    store_ready = False
    try:
        from . import analysis_mode
        store = analysis_mode.store_for_mode(store, analysis_mode.load())
        store_ready = True
        _set_state(status="running", owner=None, mode=f"email-scan ({trigger})",
                   source=source, started_at=time.time(), events=[], cases=[],
                   case_details={}, error=None)
        if on_start is not None:
            on_start()
        since = started - timedelta(days=max(1, int(lookback_days or 7)))
        own = _own_email(own_email)
        _log_event(f"email-scan ({trigger}): {source}, mail received since "
                   f"{since.strftime('%Y-%m-%d %H:%M')} whose subject says 'IPS <case number>'")
        with ol.Outlook() as app:
            state = ol.load_state(store.root)
            # Mail closed for good in an earlier round is passed over without
            # being read, so the scan's item budget goes to mail not looked
            # at yet and a busy folder is worked through round by round.
            refs = app.scan(folder or "Inbox", since, own_email=own,
                            skip_ids=ol.closed_ids(state))
            # Work is tracked per (mail, case): a mail naming two cases stays
            # in play until both have run — one of them may have been capped
            # out of an earlier round, or failed, while the other succeeded.
            new = [r for r in refs
                   if not ol.is_processed(state, r.entry_id)
                   or ol.pending_cases(state, r.entry_id, ec.trigger_cases(r.subject))]
            # Seen before and nothing left to run for it: close it, so the
            # next scan does not spend budget reading it again.
            new_ids = {r.entry_id for r in new}
            ol.mark_complete(store.root, [r.entry_id for r in refs if r.entry_id not in new_ids])
            triggers = []                              # (ref, [case numbers still to run])
            for r in new:
                subj_cases = ec.trigger_cases(r.subject)
                if ec.is_automated(r.sender_email, r.sender_name, r.subject):
                    why = "automated mail (IPS/Jira notification, auto-reply)"
                elif ec.is_digest(r.case_nbrs):
                    why = f"names {len(set(r.case_nbrs))} cases — a status digest, not a case mail"
                elif subj_cases:
                    triggers.append((r, ol.pending_cases(state, r.entry_id, subj_cases)))
                    continue
                elif r.case_nbrs:
                    why = ("the subject does not name the case as 'IPS <8-digit number>' "
                           f"(case {', '.join(r.case_nbrs)} only in the body or without 'IPS')")
                else:
                    why = "no IPS case number"
                summary["skipped"].append({"subject": r.subject[:80], "sender": r.sender_name,
                                           "why": why})
                ol.mark_processed(store.root, r.entry_id, complete=True)
            work: list = []
            dupes: list = []            # older mails naming a case a newer mail already runs
            seen: set = set()
            for r, nbrs in triggers:                   # newest first
                for nbr in nbrs:
                    if nbr not in seen:
                        seen.add(nbr)
                        work.append((r, nbr))
                    else:
                        dupes.append((r, nbr))
            _log_event(f"{len(refs)} mail(s) in the window, {len(new)} new, "
                       f"{len(summary['skipped'])} skipped (see the round summary), "
                       f"{len(work)} case(s) to run")
            capped = len(work) > max_cases
            if capped:
                _log_event(f"capped to {max_cases} case(s) this round (newest mail first)")
                work = work[:max_cases]
            _set_state(cases=[{"case_nbr": nbr, "subject": r.subject, "email": True}
                              for r, nbr in work])
            failed = 0
            done_cases: set = set()
            for r, nbr in work:
                _log_event(f"[{nbr}] collecting the email thread — triggered by the mail from "
                           f"{r.sender_name or r.sender_email}: {r.subject[:60]}")
                try:
                    res = _email_case_pass(store, app, nbr, own=own, reply_all=reply_all,
                                           trigger_entry_id=r.entry_id, folder=folder or "Inbox")
                    rec = res["rec"]
                    if rec is not None and rec.get("mode") == "error":
                        failed += 1
                        _log_event(f"[{nbr}] FAILED: "
                                   f"{(rec.get('analysis') or {}).get('error') or 'analysis failed'}"
                                   " — the mail is retried next round")
                        summary["cases"].append({"case_nbr": nbr, "subject": r.subject,
                                                 "sender": r.sender_name, "mode": "error"})
                        continue
                    ol.mark_processed(store.root, r.entry_id, nbr,
                                      res["draft_ids"][0] if res["draft_ids"] else "")
                    done_cases.add(nbr)
                    summary["cases"].append({"case_nbr": nbr, "subject": r.subject,
                                             "sender": r.sender_name, "thread": len(res["msgs"]),
                                             "mode": rec.get("mode") if rec else "unsupported"})
                except Exception as e:
                    print(f"[handsfree] email-scan case {nbr} failed:\n{traceback.format_exc()}")
                    _log_event(f"[{nbr}] FAILED: {type(e).__name__}: {e}")
                    failed += 1
                    summary["cases"].append({"case_nbr": nbr, "subject": r.subject,
                                             "sender": r.sender_name, "mode": "error"})
        # The case got its analysis from the newest mail (the reply draft
        # answers that one); the older mails naming it are handled too.
        for r, nbr in dupes:
            if nbr in done_cases:
                ol.mark_processed(store.root, r.entry_id, nbr)
        result = f"{len(work)} case(s) run from {len(work)} mail(s)" if work else "no new mail naming a case"
        if capped or failed:
            result += " (capped/failed — retried next round)"
        # One transaction on the state that is on the share now: a read here
        # and a write later would drop the marks another PC's scan recorded
        # in between.
        ol.set_last_scan(store.root, started.isoformat(timespec="seconds"))
        store.save_config({"email_last_scan_at": started.isoformat(timespec="seconds"),
                           "email_last_result": result})
        _set_state(status="done", finished_at=time.time())
        _log_event("email-scan complete — review the queue below; Approve saves the reply "
                   "as an Outlook draft")
    except ol.OutlookUnavailable as e:
        summary.update(ok=False, error=str(e))
        if store_ready:
            store.save_config({"email_last_result": f"failed: {e}"})
        _set_state(status="error", error=str(e), finished_at=time.time())
        _log_event(f"email-scan FAILED: {e}")
    except Exception as e:
        print(f"[handsfree] email-scan failed:\n{traceback.format_exc()}")
        summary.update(ok=False, error=f"{type(e).__name__}: {e}")
        if store_ready:
            store.save_config({"email_last_result": f"failed: {type(e).__name__}: {e}"})
        _set_state(status="error", error=f"{type(e).__name__}: {e}", finished_at=time.time())
        _log_event(f"email-scan FAILED: {e}")
    finally:
        _run_lock.release()
    return summary


def run_email_case(store: HandsfreeStore, case_nbr: str, *, reply_all: bool = True,
                   own_email: Optional[str] = None) -> dict:
    """Manual: the email thread of ONE case number, typed by the user, runs
    through the pipeline (the reply answers the newest customer mail of
    the thread). Synchronous; takes the run lock."""
    from . import outlook_source as ol
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "a run is already in progress"}
    nbr = str(case_nbr)
    try:
        from . import analysis_mode
        store = analysis_mode.store_for_mode(store, analysis_mode.load())
        _set_state(status="running", owner=None, mode="email-case",
                   source=f"email thread of case {nbr}", case_nbr=nbr,
                   started_at=time.time(), events=[], cases=[{"case_nbr": nbr, "email": True}],
                   case_details={}, error=None)
        _log_event(f"manual run: collecting the email thread of case {nbr}")
        with ol.Outlook() as app:
            res = _email_case_pass(store, app, nbr, own=_own_email(own_email), reply_all=reply_all,
                                   folder=str(store.load_config().get("email_folder") or "Inbox"))
        rec = res["rec"]
        if rec is not None and rec.get("mode") == "error":
            err = (rec.get("analysis") or {}).get("error") or "analysis failed"
            _set_state(status="error", error=err, finished_at=time.time())
            _log_event(f"[{nbr}] FAILED: {err}")
            return {"ok": False, "error": err, "case_nbr": nbr}
        _set_state(status="done", finished_at=time.time())
        _log_event("manual run complete — review the queue below; Approve saves the reply "
                   "as an Outlook draft")
        return {"ok": True, "case_nbr": nbr, "thread": len(res["msgs"]),
                "mode": rec.get("mode") if rec else "unsupported"}
    except Exception as e:
        print(f"[handsfree] email case run failed:\n{traceback.format_exc()}")
        _set_state(status="error", error=f"{type(e).__name__}: {e}", finished_at=time.time())
        _log_event(f"manual run FAILED: {e}")
        return {"ok": False, "error": str(e), "case_nbr": nbr}
    finally:
        _run_lock.release()


def start_email_case_run(case_nbr: str) -> dict:
    """UI: 'Analyze the email thread' of a typed case number, in a worker
    thread (answers once the run holds the lock)."""
    from utils.check_ips_utils import normalise_ips
    raw = str(case_nbr or "").strip()
    nbr = normalise_ips(raw)
    if not nbr:
        return {"ok": False,
                "error": (f"{raw!r} is not an IPS case number (six to eight digits, "
                          "e.g. 01009610)") if raw else "empty case number"}
    if _run_lock.locked():
        return {"ok": False, "error": "a run is already in progress"}
    store = _store()
    cfg = store.load_config()
    started = threading.Event()
    outcome: dict = {}

    def _worker():
        try:
            outcome["res"] = run_email_case(store, nbr, reply_all=bool(cfg.get("email_reply_all", True)))
        finally:
            started.set()

    threading.Thread(target=_worker, daemon=True, name="handsfree-email-case").start()
    # the run sets the state before any slow work; a quick failure (no mail,
    # Outlook closed) shows as the run's error in the panel
    started.wait(timeout=3)
    res = outcome.get("res")
    if res is not None and not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "run did not start", "case_nbr": nbr}
    return {"ok": True, "case_nbr": nbr}

def start_email_scan(**settings) -> dict:
    """UI 'Check Outlook now': the round in a worker thread; answers once the
    worker holds the run lock (same handshake as the automatic Run now)."""
    from . import scheduler
    if _run_lock.locked():
        return {"ok": False, "error": "a run is already in progress"}
    store = _store()
    cfg = store.load_config()
    opts = scheduler.email_settings(cfg)
    started = threading.Event()
    outcome: dict = {}

    def _worker():
        try:
            outcome["res"] = run_email_scan(store, trigger="manual", on_start=started.set, **opts)
        finally:
            started.set()

    threading.Thread(target=_worker, daemon=True, name="handsfree-email-now").start()
    started.wait(timeout=15)
    res = outcome.get("res")
    if res is not None and not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "run did not start"}
    return {"ok": True}


def _save_outlook_reply(store: HandsfreeStore, cfg: dict, draft_id: str,
                        rec: dict, email: dict) -> dict:
    """Approve for a mail-triggered draft: the text becomes a reply DRAFT in
    Outlook (nothing is sent, nothing goes to IPS, the IPS ledger is left
    alone).

    The reply is addressed to the people on the thread — the customer among
    them — whatever "Post as" says (that choice is about IPS comments). So
    the Echo section, Intel-internal knowledge, never goes into it: the
    reply is rendered from the text WITHOUT that section. The review record
    keeps the full text."""
    from . import outlook_source as ol
    from .composer import compose_html, strip_echo_section
    from .ips_client import PostResult
    plain = rec.get("draft_plain") or ""
    sent_plain = plain                  # the text that goes into the reply
    if ECHO_SECTION_START in plain:
        sent_plain = strip_echo_section(plain)
        body_html = compose_html(sent_plain)
        _approval.echo_stripped = True
        _log_event(f"[{rec.get('case_nbr')}] Echo section left out of the Outlook reply "
                   f"of {draft_id} (kept in the review record)")
    else:
        body_html = rec.get("draft_html") or compose_html(plain)
    reply_all = bool(email.get("reply_all", cfg.get("email_reply_all", True)))
    try:
        with ol.Outlook() as app:
            saved = app.save_reply_draft(email, ol.reply_fragment(body_html),
                                         reply_all=reply_all,
                                         display=bool(cfg.get("email_display_draft")))
    except ol.OutlookUnavailable as e:
        err = str(e)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    else:
        result = PostResult(ok=True, backend="outlook", comment_id=saved.get("entry_id", ""),
                            detail={"folder": "Drafts", "to": saved.get("to", ""),
                                    "subject": saved.get("subject", ""),
                                    "reply_all": reply_all,
                                    "in_reply_to": email.get("subject", "")})
        store.update(draft_id, status="posted", post_result=result.to_dict())
        _track_post(store, draft_id, ok=True, posted_plain=sent_plain)
        return {"ok": True, "draft": store.get(draft_id), "result": result.to_dict()}
    store.update(draft_id, status="post_failed",
                 post_result={"ok": False, "backend": "outlook", "error": err})
    _track_post(store, draft_id, ok=False, posted_plain=sent_plain)
    return {"ok": False, "error": err, "draft": store.get(draft_id)}
# retention
# ---------------------------------------------------------------------------

# A log folder this fresh may belong to a draft being queued right now on
# another machine, so it is never removed as "orphaned".
_LOG_GRACE_S = 24 * 3600


def cleanup_queue(store: HandsfreeStore) -> dict:
    """Remove drafts older than retention_days, every draft of a case IPS
    reports closed, and shared log folders no remaining draft uses. The
    ledger is kept, so a cleaned case is never re-analyzed as "new"; a
    removed draft can always be produced again by re-running the case."""
    from datetime import datetime, timedelta
    from .ips_client import CaseRef

    days = int(store.load_config().get("retention_days") or 30)
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    drafts = store.all_drafts()

    closed: set = set()
    refs = {d["case_id"]: CaseRef(case_nbr=str(d["case_nbr"]), case_id=d["case_id"])
            for d in drafts if d.get("case_id") and d.get("case_nbr")}
    if refs:
        try:
            IpsClient()._fill_case_states(list(refs.values()))
            closed = {r.case_nbr for r in refs.values() if r.closed}
        except Exception as e:
            # Without the IPS state only the age rule applies this time.
            print(f"[handsfree] cleanup: case state lookup failed ({e}); age rule only")

    removed, kept_cases = 0, set()
    for d in drafts:
        created = _parse_iso(d.get("created_at", ""))
        case_closed = str(d.get("case_nbr")) in closed
        if case_closed or (created and created < cutoff):
            store.delete_draft(str(d.get("draft_id") or ""))
            removed += 1
            _track_removed([d], reason="case_closed" if case_closed else "retention")
        else:
            kept_cases.add(str(d.get("case_nbr")))

    logs_removed = 0
    for case_dir in store.case_log_dirs():
        fresh = time.time() - case_dir.stat().st_mtime < _LOG_GRACE_S
        if case_dir.name not in kept_cases and (case_dir.name in closed or not fresh):
            store.delete_case_logs(case_dir.name)
            logs_removed += 1
    return {"drafts_removed": removed, "log_folders_removed": logs_removed,
            "closed_cases": sorted(closed), "retention_days": days}


# ---------------------------------------------------------------------------
# posting
# ---------------------------------------------------------------------------

_post_lock = threading.Lock()

# Customer-facing first-response family (posted PUBLIC, tagged CHECKLIST_TAG).
_CHECKLIST_MODES = ("request_logs", "request_info", "first_response")

# Who sees a posted comment. The reviewer picks it on every post; nothing
# about the draft (its mode included) decides it on their behalf. Without a
# choice a post stays inside Intel.
VISIBILITY_INTERNAL = "internal"      # Private to Intel
VISIBILITY_EXTERNAL = "external"      # visible to the customer
VISIBILITIES = (VISIBILITY_INTERNAL, VISIBILITY_EXTERNAL)
DEFAULT_VISIBILITY = VISIBILITY_INTERNAL

# request_logs / request_info replies posted before CHECKLIST_TAG existed
# carry only AI_MARKER — recognized by their fixed template sentences.
_LEGACY_REQUEST_PHRASES = (
    "we need the Intel wireless driver WRT logs covering",
    "To start the analysis we need some additional information about the",
)


def _is_checklist_comment(body: str) -> bool:
    """Is this posted AI comment of the first-response family (vs analysis)?"""
    if CHECKLIST_TAG in body:
        return True
    return any(p in body for p in _LEGACY_REQUEST_PHRASES)


def _has_missing_items(fills: Optional[dict]) -> bool:
    return any(not e.get("provided") and not str(e.get("item", "")).lower().startswith("note:")
               for entries in (fills or {}).values() for e in entries)


def _auto_post_first_response(store: HandsfreeStore, rec: dict, analysis) -> None:
    """With the auto_post_first_response option on, post a case's first reply
    that asks the customer for missing items without waiting for a reviewer.
    Anything not posted stays in the queue for review."""
    mode = rec.get("mode")
    if mode not in _CHECKLIST_MODES or getattr(analysis, "first_response_done", False):
        return
    if (mode == "first_response"
            and not _has_missing_items(getattr(analysis, "checklist_fills", None))):
        return
    cfg = store.load_config()
    if not cfg.get("auto_post_first_response") or rec.get("trial"):
        return
    case_nbr, draft_id = rec.get("case_nbr"), rec.get("draft_id")
    if cfg.get("dry_run"):
        _log_event(f"[{case_nbr}] auto-post skipped: dry run is on - {draft_id} left for review")
        return
    # Public replies post over REST only, and only with a verified field map.
    if not cfg.get("rest_field_map"):
        _log_event(f"[{case_nbr}] auto-post skipped: no verified rest_field_map - "
                   f"{draft_id} left for review")
        return
    res = approve_and_post(draft_id, visibility=VISIBILITY_EXTERNAL, via="auto_post")
    if res.get("ok"):
        store.update(draft_id, auto_posted=True)
        _log_event(f"[{case_nbr}] auto-posted first response {draft_id} (mode={mode})")
    else:
        _log_event(f"[{case_nbr}] auto-post of {draft_id} not done: {res.get('error')} "
                   "- left for review")


# Per approval, on the thread that runs it: where the approval came from and
# what the system itself changed in the text. Read by _track_post, which
# records the post for usage analytics; kept out of every signature in
# between.
_approval = threading.local()

# Where an approval can come from (gather_service.HANDSFREE_POST_VIAS).
POST_VIAS = ("beacon_page", "home_dashboard", "auto_post", "api")


def _track_post(store: HandsfreeStore, draft_id: str, *, ok: bool,
                posted_plain: Optional[str] = None,
                rec: Optional[dict] = None) -> None:
    """Usage record of an approval that reached a posting backend: who
    posted, from which page, with what outcome, and the text that went out
    next to the text Beacon suggested (gather_service.record_handsfree_post).
    Reads the draft as it stands after the post. Never raises and never
    delays the answer - the write runs on the Gather service's own thread,
    and a build with collection switched off records nothing."""
    try:
        from services import gather_service
        from . import scheduler
        if rec is None:
            rec = store.get(draft_id) or {}
        result = rec.get("post_result") or {}
        analysis = rec.get("analysis") or {}
        backend = str(result.get("backend") or "")
        current = rec.get("draft_plain") or ""
        suggested = rec["suggested_plain"] if "suggested_plain" in rec else current
        echo_stripped = bool(getattr(_approval, "echo_stripped", False))
        # The Echo section is dropped by the SYSTEM (public IPS posts, every
        # Outlook reply), never by the reviewer: the reviewer's edit is
        # measured against the suggestion without it, or every such post
        # would read as "the reviewer cut 30 lines".
        edit_baseline = None
        if echo_stripped:
            from .composer import strip_echo_section
            edit_baseline = strip_echo_section(suggested)
        who = result.get("posted_by") if isinstance(result.get("posted_by"), dict) else None
        gather_service.record_handsfree_post(
            draft_id=draft_id,
            case_nbr=str(rec.get("case_nbr") or ""),
            via=getattr(_approval, "via", "") or "api",
            ok=bool(ok),
            backend=backend,
            visibility=("email" if backend == "outlook"
                        else str(result.get("visibility") or getattr(_approval, "visibility", "") or "")),
            error="" if ok else str(result.get("error") or ""),
            comment_id=str(result.get("comment_id") or ""),
            draft_mode=str(rec.get("mode") or ""),
            draft_source=str(rec.get("source") or ""),
            case_domain=str(analysis.get("wifi_or_bt") or ""),
            issue_domain=str(analysis.get("issue_domain") or ""),
            reviewer=who or getattr(_approval, "reviewer", None),
            handsfree_role=scheduler.role(),
            # A draft whose text never changed since it was queued carries no
            # separate copy: what it holds IS the suggestion.
            suggested_plain=suggested,
            suggested_source=str(rec.get("suggested_source") or "unchanged"),
            posted_plain=current if posted_plain is None else posted_plain,
            echo_stripped=echo_stripped,
            edit_baseline_plain=edit_baseline,
        )
        if ok:
            _track_category_correction(draft_id, rec)
    except Exception as e:
        print(f"[handsfree] post of {draft_id} not recorded for usage tracking: "
              f"{type(e).__name__}: {e}")


def _track_category_correction(draft_id: str, rec: dict) -> None:
    """Usage record of a reviewer's category correction (recategorize.py),
    written when the corrected reply is POSTED - a category the reviewer only
    tried, or a draft that was never posted, leaves no record. One record
    per draft: from the category the analysis picked to the one the posted
    reply was written for, however many changes lay in between. Nothing when
    the reviewer ended on the category the analysis had picked."""
    changes = [c for c in (rec.get("category_changes") or []) if isinstance(c, dict)]
    if not changes:
        return
    first, last = changes[0].get("from") or {}, changes[-1].get("to") or {}
    if (first.get("domain"), first.get("subcategory") or "") == \
            (last.get("domain"), last.get("subcategory") or ""):
        return
    analysis = rec.get("analysis") or {}
    _track_event(
        "category_changed", draft_id=draft_id, case_nbr=str(rec.get("case_nbr") or ""),
        via=getattr(_approval, "via", "") or "api",
        mode=str(rec.get("mode") or ""),
        reviewer_name=str(changes[-1].get("by") or ""),
        from_domain=str(first.get("domain") or ""),
        from_subcategory=str(first.get("subcategory") or ""),
        to_domain=str(last.get("domain") or ""),
        to_subcategory=str(last.get("subcategory") or ""),
        changes=len(changes),
        ai_fill=str((analysis.get("checklist_decision") or {}).get("ai_fill") or ""))


def approve_and_post(draft_id: str, edited_plain: Optional[str] = None,
                     visibility: Optional[str] = None,
                     attempt_id: Optional[str] = None,
                     via: Optional[str] = None,
                     seen_category_changes: Optional[int] = None) -> dict:
    """Human clicked Approve. Post the (possibly edited) draft to IPS.
    Returns the updated draft record + result.

    visibility is the reviewer's choice for THIS post: "internal" (Private
    to Intel, the default when none is given) or "external" (visible to the
    customer; REST only, needs the verified field map). The draft's mode
    never decides it: a request/first-response draft posts inside Intel
    unless the reviewer picks external.

    The duplicate guard below is check-then-act (scan existing comments,
    then insert), so two near-simultaneous approvals interleaving could both
    pass the scan and double-post. _post_lock serializes this process; the
    case claim on the shared folder serializes reviewers on other machines.

    attempt_id names THIS approval for a page that may lose the answer (the
    post can outlive the page's wait). It is recorded on the draft as
    approve_attempt {id, state running|done, ok, error}: "running" once this
    approval holds the post lock, "done" when it has ended, however it
    ended. The page reconciles against that record and nothing else — the
    draft's status and post_result may still describe an EARLIER attempt
    (a post_failed draft keeps them until its retry finishes), and taking
    that stale failure for this attempt's would unlock editing and Reject
    while the retry is still posting.

    via says where the approval came from, for usage tracking only (one of
    POST_VIAS: the Beacon page, the Avatar home dashboard, the server's
    automatic first response; anything else counts as "api").

    seen_category_changes: how many category corrections the draft had when
    the page loaded the text it sends (see stale_category_error)."""
    attempt = _clean_attempt_id(attempt_id)
    with _post_lock:
        via_clean = str(via or "").strip().lower()
        _approval.via = via_clean if via_clean in POST_VIAS else "api"
        _approval.echo_stripped = False
        _approval.visibility = ""
        _approval.reviewer = None
        if attempt:
            _mark_attempt(draft_id, attempt, "running")
        result: Optional[dict] = None
        try:
            result = _approve_under_post_lock(draft_id, edited_plain, visibility,
                                              seen_category_changes)
            return result
        finally:
            if attempt:
                _mark_attempt(draft_id, attempt, "done", result)
            _approval.via = ""
            _approval.echo_stripped = False
            _approval.visibility = ""
            _approval.reviewer = None


def stale_category_error(rec: dict, seen: Optional[int]) -> str:
    """Why a page's text may not replace the draft's: its reply was rewritten
    for another category after the page loaded it (on another PC, or the page
    never got the answer). "" when the text is current, or when the caller
    did not say what it had seen. Storing the old text would leave it under
    the new category."""
    changes = rec.get("category_changes") or []
    if seen is None or len(changes) == seen:
        return ""
    last = changes[-1] if changes else {}
    to = (last.get("to") or {}).get("domain") or "another category"
    by = f" by {last['by']}" if last.get("by") else ""
    return (f"this reply was rewritten for {to}{by} after the page loaded it — "
            "open the draft again to see the current text")


def _clean_attempt_id(attempt_id) -> str:
    """The page's attempt id when it is a plain token (8-64 letters, digits,
    '-' or '_'), else "" — it is stored on the shared draft record."""
    value = str(attempt_id or "").strip()
    ok = 8 <= len(value) <= 64 and all(c.isalnum() or c in "-_" for c in value) and value.isascii()
    return value if ok else ""


def _mark_attempt(draft_id: str, attempt: str, state: str, result: Optional[dict] = None) -> None:
    """Record where an approval attempt stands on its draft; never raises
    (the post itself must not fail because this note could not be written)."""
    try:
        note = {"id": attempt, "state": state,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if state == "done":
            ok = bool((result or {}).get("ok"))
            note["ok"] = ok
            note["error"] = "" if ok else str((result or {}).get("error")
                                              or "the approval ended without a result")
        _store().update(draft_id, approve_attempt=note)
    except Exception as e:
        print(f"[handsfree] approval attempt {attempt} ({state}) not recorded: "
              f"{type(e).__name__}: {e}")


def _approve_under_post_lock(draft_id: str, edited_plain: Optional[str],
                             visibility: Optional[str],
                             seen_category_changes: Optional[int] = None) -> dict:
    """approve_and_post once _post_lock is held."""
    store = _store()
    rec = store.get(draft_id)
    if rec is None:
        return {"ok": False, "error": f"draft not found: {draft_id}"}
    visibility = (visibility or DEFAULT_VISIBILITY).strip().lower()
    if visibility not in VISIBILITIES:
        return {"ok": False, "draft": rec,
                "error": f"unknown visibility {visibility!r} — choose "
                         f"'{VISIBILITY_INTERNAL}' (Private to Intel) or "
                         f"'{VISIBILITY_EXTERNAL}' (visible to the customer)"}
    case_nbr = rec["case_nbr"]
    # A mail-triggered draft becomes an Outlook reply draft on this PC: no IPS
    # sign-in is involved. The comment of any other draft goes out under the
    # IPS session of this PC, so it must be the reviewer's own sign-in —
    # resolved now, not from page state.
    reviewer: Optional[dict] = None
    if not rec.get("email"):
        try:
            reviewer = _signed_in_identity()
        except Exception as e:
            return {"ok": False,
                    "error": "not signed in to IPS on this PC, so the comment could "
                             f"not be posted in your name ({type(e).__name__}: {e}) — "
                             "use 'Sign in to IPS' on the page and approve again"}
    # Both kinds take the case claim: it also keeps a category rewrite on
    # another PC (recategorize) from replacing the draft's text while the old
    # text is being posted or saved in Outlook.
    holder = store.claim_case(case_nbr, _reviewer_id(reviewer))
    if holder:
        return {"ok": False, "error": f"{holder} is posting to case {case_nbr} "
                                      "right now — refresh and try again in a moment"}
    try:
        return _approve_and_post_locked(draft_id, edited_plain, reviewer, visibility,
                                        seen_category_changes)
    finally:
        store.release_case(case_nbr)


def _signed_in_identity() -> dict:
    """The IPS user behind this PC's session ({"user_id", "name", "email",
    "username"}); raises when there is no sign-in. Module-level so tests can
    stand in for IPS."""
    from .login import current_identity
    return current_identity()


def _reviewer_id(identity: Optional[dict] = None) -> str:
    import getpass
    import socket
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    host = f"{user}@{socket.gethostname()}"
    name = (identity or {}).get("name") or ""
    return f"{name} ({host})" if name else host


def _approve_and_post_locked(draft_id: str, edited_plain: Optional[str],
                             reviewer: Optional[dict] = None,
                             visibility: str = DEFAULT_VISIBILITY,
                             seen_category_changes: Optional[int] = None) -> dict:
    store = _store()
    _approval.visibility = visibility       # for the usage record of a failed post
    _approval.reviewer = reviewer           # a failed post has no posted_by to read it from
    # dry_run and post_backend are this PC's own (local_settings): a reviewer
    # decides them for their approvals. The server's auto-posted first
    # response is not a reviewer's approval - it follows the shared config,
    # whatever process runs the analysis (the app or the CLI).
    if getattr(_approval, "via", "") == "auto_post":
        cfg = store.load_config()
    else:
        from . import local_settings
        cfg = local_settings.effective_config(store)
    rec = store.get(draft_id)
    if rec is None:
        return {"ok": False, "error": f"draft not found: {draft_id}"}
    if rec.get("status") == "posted":
        return {"ok": False, "error": "draft already posted", "draft": rec}
    if rec.get("status") == "skipped":
        return {"ok": False, "error": "skipped case — there is no draft to post"}
    # Under the case claim no rewrite can start between this check and the post.
    stale = stale_category_error(rec, seen_category_changes)
    if stale:
        return {"ok": False, "error": stale, "draft": rec}
    if cfg.get("dry_run"):
        if cfg.get("local_settings_error"):
            return {"ok": False, "error": f"dry_run: {cfg['local_settings_error']}"}
        where = ("My settings on this PC" if cfg.get("settings_scope") == "pc"
                 else "the server's Settings")
        return {"ok": False, "error": f"dry_run is enabled in {where} — posting disabled"}
    if rec.get("trial"):
        return {"ok": False, "error": "trial draft (tuning run on a historical case) — "
                                      "posting is disabled for trial drafts", "draft": rec}

    draft_is_checklist = rec.get("mode") in _CHECKLIST_MODES
    is_public_reply = visibility == VISIBILITY_EXTERNAL

    # Apply reviewer edits. Both markers are restored when edited away: the
    # duplicate scan below (and every later one) tells the comment families
    # apart by them.
    if edited_plain is not None and edited_plain.strip():
        from .composer import compose_html
        plain = edited_plain
        if AI_MARKER not in plain:
            plain = AI_MARKER + "\n\n" + plain
        if draft_is_checklist and CHECKLIST_TAG not in plain:
            plain = plain.replace(AI_MARKER, AI_MARKER + "\n" + CHECKLIST_TAG, 1)
        rec = store.update(draft_id, draft_plain=plain,
                           draft_html=compose_html(plain))
    # The Echo section (Intel-internal knowledge) never reaches the
    # customer: a public post drops it, whatever the reviewer left in.
    if is_public_reply and ECHO_SECTION_START in (rec.get("draft_plain") or ""):
        from .composer import compose_html, strip_echo_section
        plain = strip_echo_section(rec.get("draft_plain") or "")
        # echo_stripped_by_system: should this post fail, the retry finds a
        # draft that no longer has the section, and usage tracking must not
        # take the system's removal for the reviewer's edit (_track_post).
        rec = store.update(draft_id, draft_plain=plain,
                           draft_html=compose_html(plain))
        _approval.echo_stripped = True
        _log_event(f"[{rec.get('case_nbr')}] Echo section stripped from the public "
                   f"post of {draft_id}")

    # A mail-triggered draft replies to the mail, in Outlook, as a draft.
    if rec.get("email"):
        return _save_outlook_reply(store, cfg, draft_id, rec, rec["email"])

    ips = IpsClient()

    # Duplicate policy (2026-10-06): analyses may post once per round (a
    # case gets a new round whenever the customer replies), request replies
    # are per-round asks — neither is blocked. The customer-facing OVERVIEW
    # (first_response) goes out once per case, tracked in our own ledger
    # rather than by the body markers (reviewers edit the text). The IPS
    # scan for the family tag only backfills the ledger for cases whose
    # overview was posted before the ledger tracked it; a failed scan does
    # not block.
    # A request draft composed while no first response was recorded embeds
    # the overview too (analysis.first_response_done False at compose time).
    # Later-round request drafts (True) carry only their targeted ask.
    # An INTERNAL post of such a draft never reaches the customer, so the
    # once-per-case rule does not apply to it.
    embeds_overview = (rec.get("mode") == "first_response"
                       or (draft_is_checklist
                           and not (rec.get("analysis") or {}).get("first_response_done")))
    if embeds_overview and is_public_reply:
        sent = store.first_response_posted(rec["case_nbr"])
        if not sent:
            try:
                for c in ips.get_case_comments(rec["case_id"]):
                    body = str(c.get(IpsClient.FIELD_RICH_BODY) or "")
                    if AI_MARKER in body and _is_checklist_comment(body):
                        store.mark_posted(rec["case_nbr"], comment_id=c.get("Id", ""),
                                          first_response=True)
                        sent = True
                        break
            except Exception as e:
                print(f"[handsfree] first-response scan skipped ({type(e).__name__}: {e})")
        if sent and rec.get("mode") == "first_response":
            store.update(draft_id, status="posted",
                         post_result={"ok": False, "backend": "none",
                                      "error": "first response already sent on this case"})
            # Nothing was posted, and no reviewer rejected it: for the usage
            # numbers the draft left the queue (not a post, not pending).
            _track_event("removed", draft_id=draft_id, case_nbr=str(rec.get("case_nbr") or ""),
                         via=getattr(_approval, "via", ""), reason="first_response_already_sent",
                         draft_status="posted", mode=str(rec.get("mode") or ""))
            return {"ok": False,
                    "error": "the first-response overview was already sent on this "
                             "case (it goes out once); marked as posted",
                    "draft": store.get(draft_id)}
        if sent:
            # Stale first-round request draft (e.g. a manual rerun queued two
            # before either posted): posting it would send the overview a
            # second time. A fresh round composes the targeted ask only.
            err = ("the first-response overview was already sent on this case and "
                   "this first-round request draft embeds it again — rejected; "
                   "re-run the case for a targeted request")
            store.update(draft_id, status="rejected",
                         post_result={"ok": False, "backend": "none", "error": err})
            # Refused by the system, not rejected by the reviewer (who
            # approved it): it left the queue, like the case above.
            _track_event("removed", draft_id=draft_id, case_nbr=str(rec.get("case_nbr") or ""),
                         via=getattr(_approval, "via", ""), reason="overview_already_sent",
                         draft_status="rejected", mode=str(rec.get("mode") or ""))
            return {"ok": False, "error": err, "draft": store.get(draft_id)}

    backend = (cfg.get("post_backend") or "auto").lower()
    result = None

    # The reviewer's choice decides who sees the comment (is_public_reply
    # above); a customer-visible post goes over REST only.
    if backend in ("rest", "auto"):
        try:
            # expected_user: should the session expire between the identity
            # check above and this insert, the renewed session must still be
            # the reviewer before anything is posted (IpsClient.post_comment).
            result = ips.post_comment(rec["case_id"], rec["draft_html"],
                                      plain_body=rec.get("draft_plain") or "",
                                      field_map=cfg.get("rest_field_map"),
                                      private=not is_public_reply,
                                      expected_user=reviewer)
        except PostUnsupported as e:
            print(f"[handsfree] REST posting unsupported: {e}")
            if backend == "rest" or is_public_reply:
                failed = store.update(draft_id, status="post_failed",
                                      post_result={"ok": False, "backend": "rest", "error": str(e)})
                _track_post(store, draft_id, ok=False, rec=failed)
                return {"ok": False, "error": str(e), "draft": store.get(draft_id)}
            result = None   # fall through to UI
        except Exception as e:
            # A connection failure or a timeout. The insert may or may not
            # have gone through, so nothing is retried and the error is
            # raised as before; the attempt is only put on record first
            # (the draft itself is left as it was).
            _track_post(store, draft_id, ok=False,
                        rec={**rec, "post_result": {"ok": False, "backend": "rest",
                                                    "error": f"{type(e).__name__}: {e}"}})
            raise
        if result is not None and not result.ok and (result.detail or {}).get("identity_mismatch"):
            # The session is no longer the reviewer's. That is not a REST
            # problem the UI poster could work around: stop, the reviewer
            # signs in again and approves again.
            store.update(draft_id, status="post_failed", post_result=result.to_dict())
            _track_post(store, draft_id, ok=False)
            return {"ok": False, "error": result.error, "draft": store.get(draft_id)}

    if result is None or (not result.ok and backend == "auto"):
        if is_public_reply:
            # The Selenium fallback drives the Private-to-Intel UI flow — it
            # cannot post a public reply. REST-only for customer-facing posts.
            err = (result.error if result else
                   "REST backend unavailable — public replies post via REST only")
            failed = store.update(draft_id, status="post_failed",
                                  post_result={"ok": False, "backend": "rest", "error": err})
            _track_post(store, draft_id, ok=False, rec=failed)
            return {"ok": False, "error": err, "draft": store.get(draft_id)}
        from .ui_commenter import UiCommenter
        ui = UiCommenter(locators=cfg.get("ui_locators"))
        # The browser must be the reviewer too: it is checked against the
        # identity confirmed above BEFORE the comment is saved (the author
        # read-back below would only find out afterwards).
        result = ui.post_comment(rec["case_id"], rec["draft_plain"], expected_user=reviewer)

    if result.ok:
        posted = result.to_dict()
        posted["visibility"] = visibility
        reviewer_name = (reviewer or {}).get("name") or ""
        if reviewer:
            posted["posted_by"] = {k: reviewer.get(k, "")
                                   for k in ("user_id", "name", "email")}
        # Read the author back from IPS: proof of whose name the comment
        # carries, independent of what we believed before posting.
        try:
            author = ips.comment_author(result.comment_id) if result.comment_id else {}
        except Exception as e:
            print(f"[handsfree] author read-back skipped ({type(e).__name__}: {e})")
            author = {}
        if author:
            posted["author"] = author
            if reviewer_name and author.get("name") \
                    and author["name"].casefold() != reviewer_name.casefold():
                print(f"[handsfree] WARNING: comment {result.comment_id} was created by "
                      f"{author['name']!r}, not the signed-in reviewer {reviewer_name!r}")
        done = store.update(draft_id, status="posted", post_result=posted,
                            posted_by=reviewer_name)
        # A request reply carries the overview checklist only on the first
        # round, so it counts as the first response exactly when no first
        # response was recorded before (mark_posted keeps the first record)
        # — and only when the customer could see it.
        store.mark_posted(rec["case_nbr"], comment_id=result.comment_id,
                          first_response=draft_is_checklist and is_public_reply,
                          posted_by=reviewer_name)
        _track_post(store, draft_id, ok=True)
        return {"ok": True, "draft": store.get(draft_id), "result": posted}

    store.update(draft_id, status="post_failed", post_result=result.to_dict())
    _track_post(store, draft_id, ok=False)
    return {"ok": False, "error": result.error, "draft": store.get(draft_id)}


def reject(draft_id: str, reason: str = "", via: str = "") -> dict:
    store = _store()
    rec = store.update(draft_id, status="rejected",
                       post_result={"ok": False, "backend": "none",
                                    "error": f"rejected by reviewer: {reason}"})
    if rec is None:
        return {"ok": False, "error": f"draft not found: {draft_id}"}
    _track_event("rejected", draft_id=draft_id, case_nbr=str(rec.get("case_nbr") or ""),
                 via=via or "api", mode=str(rec.get("mode") or ""), reason=reason)
    return {"ok": True, "draft": rec}


def discover_rest_fields() -> dict:
    """Run the one-time describe so the engineer can pick the Private-to-Intel
    field; the choice is saved to config by the route."""
    ips = IpsClient()
    return ips.describe_comment_fields()
