"""
Headless Beacon (handsfree replyer) simulation — run real IPS cases through the full
pipeline WITHOUT launching the Avatar web app.

Boots app_config exactly like the app (configs.set_up_app.set_up with a no-op
SocketIO stub so the ETL decoder can't crash on socketio.emit), then runs the
orchestrator's per-case body synchronously. Drafts land in the REAL review
queue (<avatarfiles>/handsfree/queue) as pending_review — NOTHING posts;
posting always requires an explicit Approve in the /handsfree UI.

Run with the app's Python environment (the intel_ava venv), from repo root:

    # one or more specific cases
    python tools/handsfree_sim.py 01031455 01029146

    # enumerate an IPS list view (e.g. the validation filter), no runs
    python tools/handsfree_sim.py --list Handsfree_replier_test_case

    # run every case from a list view (mind the LLM token cost!)
    python tools/handsfree_sim.py --list Handsfree_replier_test_case --run-all

    # include the full draft texts in the output
    python tools/handsfree_sim.py 01031455 --show-drafts

    # cases from a file (comma / whitespace / newline separated, '#' comments,
    # cases under a '[skip]' line ignored until a '[run]' line)
    python tools/handsfree_sim.py --cases-file bt_cases.txt

    # no-LLM look at each case: subcategory, radio, attached archives
    python tools/handsfree_sim.py --cases-file bt_cases.txt --probe

Requirements: corporate network (Snowflake + key share + Salesforce SSO
reachable); each case run spends real LLM tokens (triage + reader + agent +
checklist fill, plus Echo KB when asserts are found).
"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


class _NullSocketIO:
    """set_up() stores this; wpp_ddd_parser calls .emit() unguarded."""

    def emit(self, *args, **kwargs):
        pass

    def start_background_task(self, target, *args, **kwargs):
        return None


def _boot():
    import os
    os.chdir(REPO_ROOT)
    print("=== boot: set_up(app_config) — same init the app performs ===",
          flush=True)
    from configs.set_up_app import set_up
    set_up(_NullSocketIO())
    from configs.global_configs import app_config
    if getattr(app_config, "key", None) is None:
        sys.exit("KEY NOT LOADED — the key share is unreachable (open "
                 r"\\infs089.iil.intel.com\HOME\WirelessCE\Intel_WirelessCE_Avatar\key "
                 "in Explorer to re-authenticate, then retry).")
    return app_config


def list_view_cases(list_view_name: str) -> list[dict]:
    """[{CaseNumber, Subject, ...}] from a Salesforce Case list view."""
    from services.handsfree.ips_client import IpsClient
    ips = IpsClient()
    lv_id, url, params = None, "/services/data/v{ver}/sobjects/Case/listviews", \
        {"limit": 200}
    while url and lv_id is None:
        r = ips._request("GET", url, params=params)
        r.raise_for_status()
        d = r.json()
        for lv in d.get("listviews", []):
            if lv.get("developerName") == list_view_name:
                lv_id = lv.get("id")
                break
        url, params = d.get("nextRecordsUrl"), None
    if not lv_id:
        sys.exit(f"list view not found: {list_view_name}")
    r = ips._request(
        "GET",
        "/services/data/v{ver}/sobjects/Case/listviews/" + lv_id + "/results",
        params={"limit": 200})
    r.raise_for_status()
    return [{c.get("fieldNameOrPath"): c.get("value")
             for c in rec.get("columns", [])}
            for rec in r.json().get("records", [])]


def classify_case(case_nbr: str, ask_echo: bool = False, route: bool = False) -> dict:
    """Classify one case, then optionally route its question or debug path."""
    from configs.global_configs import app_config
    from models.models import CaseContext
    from services.case_info_service import CaseService
    from services.handsfree.case_reader import read_case_history

    print(f"\n{'#' * 70}\n### CLASSIFY {case_nbr}\n{'#' * 70}", flush=True)
    t0 = time.time()
    try:
        case_ctx = CaseService.process_case(CaseContext(case_nbr=str(case_nbr)))
        if case_ctx.error_message or not case_ctx.id:
            return {"case": case_nbr, "request_type": "FETCH_ERROR",
                    "customer_question": "",
                    "error": (case_ctx.error_message
                              or "case fetch returned no IPS id"),
                    "source": "", "mins": round((time.time() - t0) / 60, 1)}
        reader = read_case_history(
            app_config.llm_helper,
            subject=case_ctx.subject or "",
            description=case_ctx.description or "",
            comments=case_ctx.comments or [],
            attachment_list=case_ctx.attachment_list or [],
            env_detail=case_ctx.env_detail or {},
        )
        if not reader:
            return {"case": case_nbr, "request_type": "ERROR",
                    "customer_question": "", "error": "reader failed",
                    "source": "", "mins": round((time.time() - t0) / 60, 1)}
        source = reader.get("request_source") or {}
        request_type = reader.get("request_type") or "debug"
        echo_status = "skipped"
        echo_answer = ""
        echo_error = ""
        if (ask_echo or route) and request_type == "question":
            from services.handsfree.echo_client import answer_customer_question
            echo_result = answer_customer_question(
                request_type=request_type,
                question=reader.get("customer_question") or "",
                subject=case_ctx.subject or "",
                radio=case_ctx.wifi_or_bt or "")
            echo_status = echo_result["status"]
            echo_answer = echo_result["answer"]
            echo_error = echo_result["error"]

        analysis = None
        if route and request_type in {"debug", "mixed"}:
            from services.handsfree.runner import HandsfreeRunner

            print("  routed debug/mixed case to the existing Handsfree log pipeline",
                  flush=True)
            runner = HandsfreeRunner(progress_cb=lambda stage, detail:
                                     print(f"  [{stage}] {detail}", flush=True))
            analysis = runner.analyze_case(case_nbr, case_ctx=case_ctx)

        return {
            "case": case_nbr,
            "request_type": request_type,
            "customer_question": reader.get("customer_question") or "",
            "source": source.get("kind") or "",
            "source_author": source.get("author") or "",
            "source_text": source.get("text") or "",
            "echo_status": echo_status,
            "echo_answer": echo_answer,
            "echo_error": echo_error,
            "analysis_mode": analysis.mode if analysis else "",
            "analysis_error": analysis.error if analysis else "",
            "failed_stages": ([stage.name for stage in (analysis.stages or [])
                               if not stage.ok] if analysis else []),
            "mins": round((time.time() - t0) / 60, 1),
        }
    except Exception as e:
        traceback.print_exc()
        return {"case": case_nbr, "request_type": "CRASH",
                "customer_question": "", "error": f"{type(e).__name__}: {e}",
                "source": "", "mins": round((time.time() - t0) / 60, 1)}


def run_case(store, case_nbr: str, show_drafts: bool) -> dict:
    from services.handsfree import orchestrator
    print(f"\n{'#' * 70}\n### CASE {case_nbr}\n{'#' * 70}", flush=True)
    t0 = time.time()
    try:
        rec = orchestrator._analyze_and_enqueue(store, case_nbr)
    except Exception as e:
        traceback.print_exc()
        return {"case": case_nbr, "mode": "CRASH", "domain": str(e)[:80],
                "mins": round((time.time() - t0) / 60, 1)}

    if rec is None:
        # Skipped (unsupported subcategory): no draft, only the skip row.
        skipped = store.get(f"{case_nbr}__skipped") or {}
        print(f"\n--- skipped: {skipped.get('skip_reason', '(no reason recorded)')}")
        return {"case": case_nbr, "mode": "skipped", "domain": "",
                "missing": skipped.get("skip_reason", "")[:120],
                "mins": round((time.time() - t0) / 60, 1)}

    a = rec.get("analysis") or {}
    print("\n--- stage results ---")
    for st in a.get("stages") or []:
        mark = "OK " if st.get("ok") else "FAIL"
        detail = f"  [{st.get('detail')}]" if st.get("detail") else ""
        print(f"  {mark} {st.get('name'):18s} "
              f"{st.get('duration_ms', 0):>7}ms{detail}")

    if show_drafts:
        for d in store.list_drafts(include_closed=True):
            if d.get("case_nbr") != case_nbr:
                continue
            full = store.get(d["draft_id"]) or {}
            print(f"\n----- draft {d['draft_id']}  mode={d.get('mode')} -----")
            print(full.get("draft_plain", "(no text)"))

    fills = a.get("checklist_fills") or {}
    filled = sum(1 for sec in fills.values() if isinstance(sec, list)
                 for e in sec if e.get("provided"))
    total = sum(len(sec) for sec in fills.values() if isinstance(sec, list))
    return {
        "case": case_nbr,
        "mode": rec.get("mode"),
        "domain": (a.get("issue_domain") or "")
                  + (f" · {a.get('issue_subcategory')}"
                     if a.get("issue_subcategory") else ""),
        "prefill": f"{filled}/{total}",
        "missing": [m.get("item") for m in a.get("missing_info") or []],
        "failed_stages": [s["name"] for s in a.get("stages", [])
                          if not s.get("ok")],
        "confidence": rec.get("confidence"),
        "mins": round((time.time() - t0) / 60, 1),
    }


def read_cases_file(path: str) -> list[str]:
    """Case numbers from a text file: comma / whitespace / newline separated,
    '#' starts a comment, and everything under a '[skip]' line is ignored
    until a '[run]' line."""
    import re
    out: list[str] = []
    skipping = False
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.split("#", 1)[0].strip()
        if line.lower() in ("[skip]", "[run]"):
            skipping = line.lower() == "[skip]"
            continue
        if not skipping:
            out += [c for c in re.split(r"[\s,;]+", line) if c]
    return list(dict.fromkeys(out))


def probe_case(case_nbr: str) -> dict:
    """Case facts the runner gates on, without any LLM call or attachment download."""
    from models.models import CaseContext
    from services.case_info_service import CaseService
    from services.handsfree.runner import _ARCHIVE_EXTS, _case_radio
    try:
        ctx = CaseService.process_case(CaseContext(case_nbr=case_nbr))
    except Exception as e:
        return {"case": case_nbr, "error": f"{type(e).__name__}: {e}"[:120]}
    atts = [str(it[0]) for it in (ctx.attachment_list or []) if it]
    return {
        "case": case_nbr,
        "error": ctx.error_message or "",
        "subcategory": str(ctx.subcategory or ""),
        "radio": _case_radio(str(ctx.subcategory or ""), "ips", ctx.wifi_or_bt) or "UNSUPPORTED",
        "archives": [a for a in atts if a.lower().endswith(_ARCHIVE_EXTS)],
        "other_files": len([a for a in atts if not a.lower().endswith(_ARCHIVE_EXTS)]),
        "subject": str(ctx.subject or "")[:70],
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cases", nargs="*", help="IPS case numbers to run")
    ap.add_argument("--cases-file", metavar="PATH",
                    help="read case numbers from a file (in addition to the arguments)")
    ap.add_argument("--probe", action="store_true",
                    help="only fetch each case (no LLM, no attachment download) and "
                         "print what the runner gates on")
    ap.add_argument("--list", metavar="LIST_VIEW",
                    help="enumerate a Salesforce Case list view by developer name")
    ap.add_argument("--run-all", action="store_true",
                    help="with --list: run every listed case (token cost!)")
    ap.add_argument("--show-drafts", action="store_true",
                    help="print the queued draft texts for each case")
    ap.add_argument("--classify-only", action="store_true",
                    help="classify without enqueueing drafts; add --ask-echo or --route "
                         "to continue into a POC question/debug path")
    ap.add_argument("--ask-echo", action="store_true",
                    help="classification-only POC: ask Echo when classified as question")
    ap.add_argument("--route", action="store_true",
                    help="POC routing: questions go to Echo; debug/mixed cases run the "
                         "existing Handsfree log pipeline without enqueueing drafts")
    args = ap.parse_args()
    if args.ask_echo and not args.classify_only:
        ap.error("--ask-echo requires --classify-only")
    if args.route and not args.classify_only:
        ap.error("--route requires --classify-only")
    if args.route and args.ask_echo:
        ap.error("--route already asks Echo for questions; do not also use --ask-echo")
    if args.probe and args.classify_only:
        ap.error("--probe makes no LLM call; do not combine it with --classify-only")
    if args.cases_file:
        args.cases = list(dict.fromkeys(list(args.cases) + read_cases_file(args.cases_file)))
    if not args.cases and not args.list:
        ap.error("give case numbers, --cases-file, or --list <list view name>")

    app_config = _boot()

    cases = list(args.cases)
    if args.probe:
        print(f"\n=== PROBE ({len(cases)} case(s), no LLM) ===")
        for nbr in cases:
            p = probe_case(nbr)
            if p.get("error") and "radio" not in p:
                print(f"  {nbr}  ERROR {p['error']}")
                continue
            print(f"  {nbr}  radio={p['radio']:11s} subcat={p['subcategory'][:28]:28s} "
                  f"archives={len(p['archives'])} other_files={p['other_files']}  "
                  f"{p['subject']}" + (f"  [{p['error']}]" if p["error"] else ""))
            for a in p["archives"]:
                print(f"        - {a}")
        return 0
    if args.list:
        rows = list_view_cases(args.list)
        print(f"\n=== list view '{args.list}': {len(rows)} case(s) ===")
        for row in rows:
            print(f"  {row.get('CaseNumber')}  {str(row.get('Subject'))[:90]}")
        if args.run_all:
            cases += [str(r.get("CaseNumber")) for r in rows
                      if r.get("CaseNumber")]
    if not cases:
        return 0

    if args.classify_only:
        results = [classify_case(nbr, args.ask_echo, args.route) for nbr in cases]
        print(f"\n{'=' * 70}\n=== CLASSIFICATION SUMMARY ===")
        for result in results:
            source = str(result.get("source") or "-")
            if result.get("source_author"):
                source += f"/{result['source_author']}"
            question = str(result.get("customer_question") or "-")
            print(f"  {result['case']}  request_type={str(result.get('request_type')):8s} "
                  f"source={source:24s} question={question[:100]}  "
                  f"echo={str(result.get('echo_status', 'skipped')):11s} "
                  f"({result['mins']}m)")
            if result.get("error"):
                print(f"  Error: {result['error']}")
            if result.get("source_text"):
                print("  Latest customer update:")
                print(f"    {result['source_text']}")
            if result.get("echo_answer"):
                print("  Echo answer:")
                for line in str(result["echo_answer"]).splitlines():
                    print(f"    {line}")
            elif result.get("echo_error"):
                print(f"  Echo error: {result['echo_error']}")
            if result.get("analysis_mode"):
                print(f"  Analysis mode: {result['analysis_mode']}"
                      f"  failed_stages={result.get('failed_stages') or []}")
                if result.get("analysis_error"):
                    print(f"  Analysis note: {result['analysis_error']}")
        print("\nPOC completed: question routing uses Echo; debug/mixed routing "
              "uses analysis without enqueueing or posting drafts.")
        return 0

    from services.handsfree.queue import HandsfreeStore
    store = HandsfreeStore(Path(app_config.avatarfiles_dir) / "handsfree")

    results = [run_case(store, nbr, args.show_drafts) for nbr in cases]
    print(f"\n{'=' * 70}\n=== SUMMARY ===")
    for r in results:
        print(f"  {r['case']}  mode={str(r.get('mode')):14s} "
              f"domain={str(r.get('domain')):28s} "
              f"prefill={str(r.get('prefill', '-')):7s} "
              f"conf={str(r.get('confidence')):5s} "
              f"failed={r.get('failed_stages', '-')} "
              f"missing={r.get('missing', '-')}  ({r['mins']}m)")
    print("\nDrafts are pending_review in the /handsfree queue — nothing was "
          "posted.")
    return 0


if __name__ == "__main__":
    # A cp1252 console or redirect cannot encode the arrows some modules print at import.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
