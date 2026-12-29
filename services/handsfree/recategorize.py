"""
A reviewer corrects the issue category of a first-response draft.

The category (the debug-checklist domain: Yellow Bang, OEM Tools, ...) is
picked by the analysis run. When the reviewer sees it is wrong, the page lets
them pick the right one and the customer-facing reply is written again for
it: the category's Required Log / Required Info items and verification steps
replace the old ones, pre-filled from what the customer already provided.

This runs on the reviewer's own PC (client or server): the draft record
carries everything the reply is composed from, so no log is parsed and the
case is not analysed again - one AI pass reads the customer's own text for
the new category's items, exactly as the run did for the old ones.
"""

from __future__ import annotations

import copy
import time
from dataclasses import fields
from typing import Optional

from . import orchestrator
from .bsod import _ARCHIVE_EXTS, _DUMP_NAME_RE, find_dump_attachments
from .checklist import (FALLBACK_DOMAIN, _SUBCAT_ASK, build_fills, domain_subcategories,
                        load_checklist)
from .composer import compose
from .runner import ATTACHMENTS_LISTED, CaseAnalysis, _issue_time_exempt, _required_log_items

# The drafts that carry the category checklist (the first-response family).
CATEGORY_MODES = ("first_response", "request_logs", "request_info")
# A posted or rejected draft is a record of what happened: it is not rewritten.
OPEN_STATUSES = ("pending_review", "post_failed")

REVIEWER_SOURCE = "reviewer"
BSOD_DOMAIN = "BSOD"


def categories(radio: str = "wifi") -> list:
    """The categories a reviewer can choose from, in checklist order:
    [{name, description, ask, subcategories: [{name, description}]}].
    `ask`: with no sub-category picked the reply asks the customer which one
    applies (OEM Tools: which tool). `radio` "bt" lists the Bluetooth
    checklist's categories."""
    out = []
    for name, dom in (load_checklist(radio).get("domains") or {}).items():
        out.append({
            "name": name,
            "description": str(dom.get("description") or ""),
            "ask": name in _SUBCAT_ASK,
            "subcategories": [{"name": sub, "description": str(desc or "")}
                              for sub, desc in (dom.get("subcategories") or {}).items()],
        })
    return out


def _analysis_of(rec: dict) -> CaseAnalysis:
    """The draft's stored analysis as a CaseAnalysis the composer can read.
    Incidents and stages stay behind: they are stored as plain dicts, and no
    reply of the first-response family is written from them."""
    known = {f.name for f in fields(CaseAnalysis)}
    data = {k: copy.deepcopy(v) for k, v in (rec.get("analysis") or {}).items() if k in known}
    data["incidents"], data["stages"] = [], []
    data["case_nbr"] = str(data.get("case_nbr") or rec.get("case_nbr") or "")
    analysis = CaseAnalysis(**data)
    analysis.mode = str(rec.get("mode") or analysis.mode)
    return analysis


def _refuse(error: str, status: int = 400, **more) -> dict:
    return dict({"ok": False, "error": error, "http_status": status}, **more)


def _known_uploads(analysis: CaseAnalysis) -> Optional[list]:
    """The name of every upload of the case, or None when the draft does not
    have them all (it is from before they were kept)."""
    if analysis.upload_names is not None:
        return [str(n) for n in analysis.upload_names]
    listed = (analysis.pick_decision or {}).get("archives")
    # the panel's list is complete as long as it is not full
    if listed is not None and len(listed) < ATTACHMENTS_LISTED:
        return [str(u.get("name") or "") for u in listed]
    return None


def _follow_category(analysis: CaseAnalysis, domain: str, analysed: str) -> str:
    """Set what the reply asks for, or ticks, because of the category: a BSOD
    needs the crash dump (which also gives the failure time), every other
    category the WRT logs. Returns "", or why the reply cannot be rewritten.

    The run looked only for the file its own category needs. So a correction
    across that line is made only when the uploads show that the file the new
    reply asks for is not among them: the customer must not be told that
    something they sent is missing. `analysed` is the log_request_reason the
    run found."""
    run_was_bsod = bool(analysis.bsod) or analysed == "no_dump"
    to_bsod = domain == BSOD_DOMAIN
    analysis.bsod_case = to_bsod
    analysis.log_request_reason = analysed
    if to_bsod == run_was_bsod:
        return ""
    uploads = _known_uploads(analysis)
    if uploads is None:
        return ("this draft does not say which files are attached to the case (or not all of "
                f"them), so it is not known whether a {'crash dump' if to_bsod else 'WRT log'} "
                "is among them")
    if to_bsod:
        dumps = [str(d[0]) for d in find_dump_attachments([(n,) for n in uploads])]
        named = all(_DUMP_NAME_RE.search(n) for n in dumps)
        if dumps and not (named and analysis.mode == "first_response"):
            # Also an archive the run opened: it looked for logs in it, and
            # having found some does not mean there is no dump next to them.
            return (f"the case has an upload that may be the crash dump ({', '.join(dumps[:3])}), "
                    "which the analysis did not look at, so the reply could ask for something "
                    "the customer already sent")
        if dumps:
            analysis.bsod = {"dumps": dumps}       # ticked as included, as a BSOD run does
        if analysis.mode == "request_logs":
            analysis.log_request_reason = "no_dump"
        return ""
    unreadable = analysis.chosen_attachment if analysed == "unreadable_archive" else ""
    logs = [n for n in uploads if n.lower().endswith(_ARCHIVE_EXTS)
            and not _DUMP_NAME_RE.search(n) and n != unreadable]
    if logs:
        return (f"the case has an archive that may be the log ({', '.join(logs[:3])}), which the "
                "analysis did not open because it took the case for a BSOD, so the reply could ask "
                "for something the customer already sent")
    if analysed == "no_dump":
        analysis.log_request_reason = ""
    return ""


_ISSUE_TIME = "issue_time"


def _asks_issue_time(missing: list) -> bool:
    return any(isinstance(m, dict) and m.get("item") == _ISSUE_TIME for m in missing or [])


def _missing_info_for(analysis: CaseAnalysis, analysed: list) -> list:
    """The case-info gaps the reply asks for under the corrected category.

    Starts from what the run found (`analysed`). The failure time is dropped
    when this category needs none: an HLK / registry waiver, or a BSOD whose
    crash dump is there. It is put back when the run had dropped it for a
    waiver of its own category that this one does not have; the run records
    that drop in time_decision["gaps"]. Order is kept, so going back to the
    run's category writes the run's reply again."""
    waived = bool(analysis.issue_time_exempt) or bool(
        analysis.bsod_case and (analysis.bsod or {}).get("dumps")
        and analysis.log_request_reason != "no_dump")
    out = [dict(m) for m in analysed
           if isinstance(m, dict) and not (waived and m.get("item") == _ISSUE_TIME)]
    if waived or _asks_issue_time(out):
        return out
    retracted = any(isinstance(g, dict) and g.get("item") == _ISSUE_TIME
                    and g.get("action") == "retracted"
                    for g in (analysis.time_decision or {}).get("gaps") or [])
    if retracted:
        out.append({"item": _ISSUE_TIME, "reason": "no failure time stated anywhere in the case"})
    return out


def _domain_decision(analysis: CaseAnalysis, domain: str, subcategory: str,
                     change: dict) -> dict:
    """The run's category decision with the reviewer's correction on top:
    the reviewer is the first candidate and the winner; what the run had
    found stays listed under it."""
    dd = dict(analysis.domain_decision or {})
    earlier = [c for c in (dd.get("candidates") or [])
               if isinstance(c, dict) and c.get("source") != REVIEWER_SOURCE]
    who = change.get("by") or ""
    dd["candidates"] = [{"source": REVIEWER_SOURCE,
                         "label": "reviewer's correction" + (f" ({who})" if who else ""),
                         "raw": domain, "resolved": domain, "specific": True}] + earlier
    dd.update({"winner": domain, "winner_source": REVIEWER_SOURCE,
               "winner_label": "reviewer's correction",
               "subcategory_raw": subcategory,
               "required_logs": _required_log_items(domain, subcategory,
                                                   analysis.wifi_or_bt),
               "reviewer_change": dict(change)})
    return dd


def change_category(draft_id: str, domain: str, subcategory: str = "", *,
                    reviewer: str = "", via: str = "") -> dict:
    """Rewrite an open first-response draft for the category the reviewer
    picked. Returns {"ok": True, "draft", "changed", "text_changed", "ai_fill",
    "from", "to"} or {"ok": False, "error", "http_status"}.

    subcategory "" = decide from the case text (for OEM Tools: ask the
    customer which tool). The draft's text is replaced - edits the reviewer
    made to it are gone, which the page confirms first."""
    store = orchestrator._store()
    rec = store.get(draft_id)
    if rec is None:
        return _refuse("draft not found", 404)
    if rec.get("mode") not in CATEGORY_MODES:
        return _refuse("this draft is not a first response to the customer — only those "
                       "are written from the issue category")
    if rec.get("status") not in OPEN_STATUSES:
        return _refuse(f"this draft is already {rec.get('status')} — its text is not rewritten")
    domain = str(domain or "").strip()
    subcategory = str(subcategory or "").strip()
    radio = str((rec.get("analysis") or {}).get("wifi_or_bt") or "")
    if domain not in (load_checklist(radio).get("domains") or {}):
        return _refuse(f"unknown issue category: {domain or '(none)'}")
    if subcategory and subcategory not in domain_subcategories(domain, radio):
        return _refuse(f"{domain} has no sub-category {subcategory!r}")

    analysis = _analysis_of(rec)
    before = {"domain": analysis.issue_domain or FALLBACK_DOMAIN,
              "subcategory": analysis.issue_subcategory or ""}
    if before == {"domain": domain, "subcategory": subcategory}:
        return {"ok": True, "draft": rec, "changed": False, "text_changed": False,
                "ai_fill": "", "from": before, "to": dict(before)}

    # What the analysis run found stays on the draft, so that a second
    # correction starts from it and not from the first one.
    analysed_request = str((rec.get("analysis") or {}).get("log_request_analysed",
                                                           analysis.log_request_reason) or "")
    problem = _follow_category(analysis, domain, analysed_request)
    if problem:
        return _refuse(problem + " — nothing was changed; edit the text by hand", 409)

    earlier_fills = analysis.checklist_fills or {}
    analysis.issue_domain = domain
    analysis.issue_subcategory = subcategory
    analysis.issue_time_exempt = "" if analysis.bsod_case else _issue_time_exempt(
        domain, analysis.subject, analysis.description, analysis.clean_description)
    # The case-info gaps follow the category like the waiver does: the run's
    # own list is kept on the draft, so that a second correction starts from
    # it and not from the first one.
    analysed_missing = list((rec.get("analysis") or {}).get("missing_info_analysed",
                                                            analysis.missing_info) or [])
    analysis.missing_info = _missing_info_for(analysis, analysed_missing)
    if rec.get("mode") == "request_info" and not _asks_issue_time(analysis.missing_info):
        # A request_info draft is the run stopping to ask for the failure
        # time; it never opened the logs. Without that ask the run would have
        # gone on to analyze them, which only a new run can do.
        return _refuse(f"{domain} needs no failure time, so this case would not stop to ask for "
                       "one: the analysis would go on to the logs. Run the case again to get "
                       "its reply — nothing was changed", 409)
    from configs.global_configs import app_config
    analysis.checklist_fills = build_fills(
        analysis, llm=getattr(app_config, "llm_helper", None), general_from=earlier_fills)
    decision = dict(analysis.checklist_decision or {})
    if subcategory:
        decision["subcategory_rule"] = REVIEWER_SOURCE
    analysis.checklist_decision = decision
    after = {"domain": domain, "subcategory": analysis.issue_subcategory or ""}
    change = {"from": before, "to": after, "by": str(reviewer or ""), "via": str(via or ""),
              "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    analysis.domain_decision = _domain_decision(analysis, domain, after["subcategory"], change)
    draft = compose(analysis)

    # The AI pass above took seconds. Write only when the draft is still the
    # one that was read: a colleague may have posted, rejected or edited it
    # meanwhile, and a posted draft must keep the text that went out. The
    # case's posting claim keeps an approval from starting in between;
    # update_if_unchanged keeps every other change (Save edits, Reject).
    case_nbr = str(rec.get("case_nbr") or "")
    holder = store.claim_case(case_nbr, orchestrator._reviewer_id())
    if holder:
        return _refuse(f"{holder} is posting to case {case_nbr} right now — "
                       "refresh and try again in a moment", 409)
    try:
        stored = dict(rec.get("analysis") or {})
        stored.update({
            "issue_domain": domain,
            "issue_subcategory": after["subcategory"],
            "checklist_fills": analysis.checklist_fills,
            "checklist_decision": decision,
            "domain_decision": analysis.domain_decision,
            "log_request_reason": analysis.log_request_reason,
            "log_request_analysed": analysed_request,
            "issue_time_exempt": analysis.issue_time_exempt,
            "missing_info": analysis.missing_info,
            "missing_info_analysed": analysed_missing,
        })
        update = {
            "draft_plain": draft["plain"], "draft_html": draft["html"],
            # The rewritten text is Beacon's suggestion for the corrected
            # category: usage tracking compares what finally posts against
            # it, not against the reply for the wrong category.
            "suggested_plain": draft["plain"], "suggested_source": "category_change",
            "analysis": stored,
            "category_change": change,
            "category_changes": list(rec.get("category_changes") or []) + [change],
        }
        live = _live_with_change(rec.get("live"), case_nbr, stored)
        if live is not None:
            update["live"] = live
        written, saved = store.update_if_unchanged(draft_id, rec, **update)
    except TimeoutError:
        return _refuse("the draft is being saved on another PC right now — nothing was changed, "
                       "try again in a moment", 409)
    finally:
        store.release_case(case_nbr)
    if saved is None:
        return _refuse("the draft left the queue while it was being rewritten", 404)
    if not written:
        if saved.get("status") not in OPEN_STATUSES:
            return _refuse(f"the draft was {saved.get('status')} while it was being rewritten — "
                           "nothing was changed", 409, draft=saved)
        return _refuse("the draft was changed by someone else while it was being rewritten — "
                       "open it again and repeat the change", 409, draft=saved)
    # Nothing is reported for usage tracking here: a correction counts once
    # its reply is posted (orchestrator._track_post reads category_changes),
    # not while the reviewer is still trying categories.
    return {"ok": True, "draft": saved, "changed": True,
            "text_changed": (rec.get("draft_plain") or "") != draft["plain"],
            "ai_fill": str(decision.get("ai_fill") or ""), "from": before, "to": after}


def _live_with_change(live, case_nbr: str, analysis: dict) -> Optional[dict]:
    """The draft's saved run history (the side panel replays it) with the
    corrected category, so the panel and the reply say the same thing.
    None when the draft keeps no history."""
    if not isinstance(live, dict) or not isinstance(live.get("case_details"), dict):
        return None
    live = copy.deepcopy(live)
    details = live["case_details"].get(case_nbr)
    if not isinstance(details, dict):
        return live
    fills = analysis.get("checklist_fills") or {}
    filled = sum(1 for sec in fills.values() for e in sec if e.get("provided"))
    total = sum(len(sec) for sec in fills.values())
    details.update({
        "issue_domain": analysis.get("issue_domain", ""),
        "issue_subcategory": analysis.get("issue_subcategory", ""),
        "domain_decision": analysis.get("domain_decision") or {},
        "checklist_decision": analysis.get("checklist_decision") or {},
        "checklist_summary": f"{filled}/{total}",
        "log_request_reason": analysis.get("log_request_reason", ""),
    })
    return live
