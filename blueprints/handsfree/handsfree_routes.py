"""
Beacon (handsfree replyer) routes — manual trigger + review queue.

v1 rules enforced here and in the orchestrator:
  * Posting happens ONLY via the explicit Approve endpoint.
  * A dry_run config flag disables posting entirely.
"""

from __future__ import annotations

import os
import subprocess

from flask import Blueprint, jsonify, render_template, request, session

from services.handsfree import orchestrator
from services.handsfree.queue import (HandsfreeShareUnavailable, HandsfreeStore,
                                      decoded_log_dir, decoded_log_file,
                                      describe_share_error, open_store)

handsfree_bp = Blueprint("handsfree", __name__, url_prefix="/handsfree")


def _store() -> HandsfreeStore:
    return open_store()


def _cross_origin(req) -> bool:
    """True when a browser sent this request from ANOTHER site's page: its
    Origin header names a host other than the one the request went to.
    Pages of this app send their own origin; scripts and tools send none."""
    origin = (req.headers.get("Origin") or "").strip()
    if not origin or origin == "null":
        return origin == "null"          # a sandboxed / file:// page is not this app
    from urllib.parse import urlsplit
    return urlsplit(origin).netloc.casefold() != (req.host or "").casefold()


@handsfree_bp.before_request
def _refuse_cross_origin_writes():
    """No session or token guards these routes — on a reviewer's PC the app
    answers loopback only — so a page of any other site open in the same
    browser could otherwise POST here (an ordinary HTML form needs no CORS
    permission) and approve, reject, reset or reconfigure the team's shared
    state. Every state-changing request from another origin is refused."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and _cross_origin(request):
        return jsonify({"ok": False, "error": "cross-origin request refused"}), 403
    return None


@handsfree_bp.errorhandler(HandsfreeShareUnavailable)
def _share_unavailable(e):
    return jsonify({"ok": False, "error": str(e)}), 503


@handsfree_bp.errorhandler(OSError)
def _file_error(e):
    # Permission or network trouble after the startup check passed.
    where = f" ({e.filename})" if getattr(e, "filename", None) else ""
    return jsonify({"ok": False,
                    "error": f"file access failed{where}: {describe_share_error(e)}"}), 503


@handsfree_bp.route("/")
def index():
    """One page, two views. The Beacon server gets the full page; every other
    PC gets the client view: review queue, IPS sign-in, 'Analyze this case'
    and its own two settings. The view only decides what is SHOWN - what a PC
    may do is decided by the routes (_server_only). ?view=client shows the
    client view on the server (a preview; the server still acts as one)."""
    from services.handsfree import local_settings, scheduler
    try:
        store = _store()
        cfg = local_settings.effective_config(store)
        share_error = ""
        is_server = scheduler.can_schedule_here(cfg)
    except HandsfreeShareUnavailable as e:
        cfg, share_error = dict(HandsfreeStore.DEFAULT_CONFIG), str(e)
        is_server = scheduler.role() == "server"
    preview = is_server and request.args.get("view", "").strip().lower() == "client"
    return render_template("handsfree.html", config=cfg, share_error=share_error,
                           role="server" if is_server and not preview else "client",
                           preview=preview)


# ---------- usage telemetry ----------
# Read-only, and from the Gather share rather than the queue folder, so the
# page opens on any PC and also while the queue folder is unreachable. Use
# per Windows account and by case owner is in the data on the Beacon server
# only (telemetry.for_this_pc, decided for each answer); every other PC gets
# the totals. Neither route opens the queue's store: that would write.

@handsfree_bp.route("/telemetry")
def telemetry():
    return render_template("handsfree_telemetry.html")


@handsfree_bp.route("/telemetry/data")
def telemetry_data():
    """The current report plus how far a running read has got. Answers at
    once: the share is read in the background (services.handsfree.telemetry)
    and the page asks again until `loading` is false."""
    from services.handsfree import telemetry as usage
    return jsonify(usage.snapshot(refresh=request.args.get("refresh") == "1"))


# ---------- this reviewer: the IPS sign-in of this PC ----------
# The client posts with the Salesforce session of the Windows account that
# runs it, so that session's user IS the reviewer: the queue opens on that
# user's cases and Approve posts under that name. Nothing is stored here
# beyond the resolved identity (login.py).

def _login():
    from services.handsfree import login
    return login


@handsfree_bp.route("/login", methods=["GET"])
def login_status():
    return jsonify(_login().status())


@handsfree_bp.route("/login", methods=["POST"])
def login_start():
    """Start the sign-in in the background: silent (cookie file / Windows
    account SSO) by default; {"interactive": true} opens a visible Chrome
    for the reviewer to sign in, which only makes sense on this PC."""
    body = request.get_json(silent=True) or {}
    interactive = bool(body.get("interactive"))
    if interactive and request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify({"ok": False, "error": "interactive sign-in: localhost only"}), 403
    return jsonify(_login().start_sign_in(interactive=interactive))


def _signed_in_name() -> str:
    return str(((_login().status().get("identity") or {}).get("name")) or "")


_own_mailbox_cache: list = []


def _own_mailbox() -> str:
    """The mail address of the Windows account this app runs as — the
    mailbox whose Outlook the email intake reads and Approve saves reply
    drafts in. It identifies "my" email drafts in the queue, which have no
    IPS case owner; it needs no IPS sign-in. Looked up once per process
    (`whoami /upn`, the same lookup the email scan uses)."""
    if not _own_mailbox_cache:
        try:
            from utils.helpers import detect_user_email
            _own_mailbox_cache.append(str(detect_user_email() or "").strip().casefold())
        except Exception:
            _own_mailbox_cache.append("")
    return _own_mailbox_cache[0]


# ---------- run ----------

def _refuse_auto_scan():
    """403 when the shared server_host names another machine, else None."""
    from services.handsfree import scheduler
    reason = scheduler.auto_scan_refusal()
    return (jsonify({"ok": False, "error": reason}), 403) if reason else None


def _server_only():
    """403 on every PC but the Beacon server, else None. For what only the
    server does: running a scan on this machine, changing the round
    settings and the shared settings. Hiding the buttons on the client view
    is a convenience; this is the protection."""
    from services.handsfree import scheduler
    reason = scheduler.server_only_refusal()
    return (jsonify({"ok": False, "error": reason}), 403) if reason else None


@handsfree_bp.route("/check_now", methods=["POST"])
def check_now():
    refused = _refuse_auto_scan() or _server_only()
    if refused:
        return refused
    body = request.get_json(silent=True) or {}
    return jsonify(orchestrator.start_check_now(body.get("owner_name")))


@handsfree_bp.route("/run_case", methods=["POST"])
def run_case():
    """Manual trigger for one explicitly chosen IPS case number. On the
    server it runs here; on a client it becomes a request on the share that
    the server serves on its next tick (the draft then shows in the queue)."""
    from services.handsfree import scheduler
    from utils.check_ips_utils import normalise_ips
    body = request.get_json(silent=True) or {}
    if scheduler.can_schedule_here():
        return jsonify(orchestrator.start_case_run(body.get("case_nbr")))
    raw = str(body.get("case_nbr") or "").strip()
    case_nbr = normalise_ips(raw)
    if not case_nbr:
        return jsonify({"ok": False, "error": (f"{raw!r} is not an IPS case number (six to "
                                               "eight digits, e.g. 01009610)") if raw
                                              else "empty case number"})
    who = _signed_in_name() or _windows_user()
    req = _store().request_case(case_nbr, requested_by=who)
    return jsonify({"ok": True, "requested": True, "request": req})


def _windows_user() -> str:
    """Who asks from this PC when nobody is signed in to IPS."""
    import socket
    return f"{os.environ.get('USERNAME', '?')}@{socket.gethostname()}"


def _requester_names() -> set:
    """Every name a request sent from this PC can carry (see run_case)."""
    try:
        signed_in = _signed_in_name()
    except Exception:
        signed_in = ""
    return {n.casefold() for n in (signed_in, _windows_user()) if n}


@handsfree_bp.route("/requests")
def list_requests():
    """The case requests on the share (pending / running on the server /
    finished in the last week). `mine` marks the ones this PC's user asked
    for: the page lists those as "My requests" and says when one is done."""
    from services.handsfree import scheduler
    me = _requester_names()
    items = [dict(r, mine=str(r.get("requested_by") or "").casefold() in me)
             for r in _store().list_requests()]
    return jsonify({"items": items, "role": scheduler.role()})


@handsfree_bp.route("/status")
def status():
    return jsonify(orchestrator.get_run_state())


@handsfree_bp.route("/server_health")
def server_health():
    """Is the Beacon server working? The verdict every PC shows at the top
    of the page (services.handsfree.server_health): read from the share, so
    it answers on a reviewer's PC without logging in to the server."""
    from services.handsfree import server_health as health
    return jsonify(health.report(_store()))


# ---------- automatic analysis ----------
# The round settings and the schedule live in the shared config, so every
# PC sees them; only the SERVER role (app.py --handsfree-role server) may
# start/stop the schedule and runs its rounds (scheduler.role()). A client
# keeps the settings and "Run now" (a one-off manual round on that PC) -
# unless the shared server_host names one machine: then only that machine
# runs automatic scans, every other PC only sends "Analyze this case".

@handsfree_bp.record_once
def _resume_scheduler(_state):
    """Server only: after an app restart, resume a previously enabled
    schedule without waiting for someone to open the page. The thread reads
    the config on every tick, so a not-yet-booted app_config just means a
    skipped tick."""
    try:
        from services.handsfree import scheduler
        if scheduler.can_schedule_here():
            scheduler.ensure_started()
    except Exception as e:
        print(f"[handsfree] scheduler not resumed: {type(e).__name__}: {e}")


@handsfree_bp.route("/auto", methods=["GET", "POST"])
def auto_check():
    from services.handsfree import scheduler
    if request.method == "GET":
        return jsonify(scheduler.status())
    refused = _refuse_auto_scan()
    if refused:
        return refused
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        # Settings only (a field edited on the page, e.g. the owners file
        # path): saved and reported back, the schedule itself left alone.
        # They are the server's round settings: only the server changes them.
        refused = _server_only()
        if refused:
            return refused
        try:
            cfg = scheduler.save_settings(
                max_cases=body.get("max_cases"), source=body.get("source"),
                list_view=body.get("list_view"), list_views=body.get("list_views"),
                owners=body.get("owners"), owners_file=body.get("owners_file"),
                **_email_settings_of(body))
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify(scheduler.status(cfg))
    if not scheduler.can_schedule_here():
        return jsonify({"ok": False, "error": scheduler.CLIENT_CANNOT_SCHEDULE}), 403
    try:
        return jsonify(scheduler.configure(
            enabled=bool(body.get("enabled")),
            mode=str(body.get("mode") or "nightly"),
            max_cases=body.get("max_cases"),
            source=body.get("source"),
            list_view=body.get("list_view"),
            list_views=body.get("list_views"),
            owners=body.get("owners"),
            owners_file=body.get("owners_file"),
            **_email_settings_of(body)))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


_EMAIL_KEYS = ("email_watch", "email_folder", "email_lookback_days", "email_max",
               "email_reply_all")


def _email_settings_of(body: dict) -> dict:
    """The Outlook round settings present in a request body (absent = keep)."""
    return {k: body[k] for k in _EMAIL_KEYS if k in body}


@handsfree_bp.route("/email/run_case", methods=["POST"])
def email_run_case():
    """Manual: the email thread of one typed case number through the pipeline."""
    refused = _server_only()
    if refused:
        return refused
    body = request.get_json(silent=True) or {}
    return jsonify(orchestrator.start_email_case_run(body.get("case_nbr")))


@handsfree_bp.route("/email/check_now", methods=["POST"])
def email_check_now():
    """Scan the Outlook folder right away for mail that names an IPS case
    and analyze those cases (the settings from the page are saved first)."""
    from services.handsfree import scheduler
    refused = _refuse_auto_scan() or _server_only()
    if refused:
        return refused
    body = request.get_json(silent=True) or {}
    scheduler.save_settings(**_email_settings_of(body))
    return jsonify(orchestrator.start_email_scan())


@handsfree_bp.route("/list_views")
def list_views():
    """Case list views visible to the current IPS login, for the automatic-
    analysis source dropdown. Never raises: {"items": [...]} or {"error": ...}."""
    try:
        from services.handsfree.ips_client import IpsClient
        return jsonify({"items": IpsClient().list_case_views()})
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"})


@handsfree_bp.route("/auto/run_now", methods=["POST"])
def auto_run_now():
    """One automatic round right away (same scan the schedule performs),
    with the round settings from the page (source, list view, max cases)
    saved first — the schedule itself is left alone."""
    import threading
    from services.handsfree import scheduler
    refused = _refuse_auto_scan() or _server_only()
    if refused:
        return refused
    if orchestrator._run_lock.locked():
        return jsonify({"ok": False, "error": "a run is already in progress"})
    body = request.get_json(silent=True) or {}
    cfg = scheduler.save_settings(max_cases=body.get("max_cases"),
                                  source=body.get("source"),
                                  list_view=body.get("list_view"),
                                  list_views=body.get("list_views"),
                                  owners=body.get("owners"),
                                  owners_file=body.get("owners_file"),
                                  **_email_settings_of(body))
    target = scheduler.scan_target(cfg)
    if target["error"]:
        return jsonify({"ok": False, "error": target["error"]})
    # Handshake: answer only once the worker holds the run lock and the
    # status says "running" — the page polls right away and would otherwise
    # read the previous run's "done" and stop polling before this one starts.
    started = threading.Event()
    outcome: dict = {}

    def _worker():
        try:
            outcome["res"] = scheduler.run_once(trigger="manual", on_start=started.set)
        finally:
            started.set()
    threading.Thread(target=_worker, daemon=True, name="handsfree-auto-now").start()
    started.wait(timeout=15)
    res = outcome.get("res")
    if res is not None and not res.get("ok"):
        return jsonify({"ok": False, "error": res.get("error") or "run did not start"})
    return jsonify({"ok": True})


# ---------- queue ----------

@handsfree_bp.route("/queue")
def list_queue():
    """The reviewer's own drafts: the cases the signed-in IPS user owns, plus
    the Outlook-intake drafts of this PC's mailbox (they have no IPS case
    owner, and saving their reply needs no IPS sign-in). ?everyone=1 lifts
    that to every owner (optionally narrowed by ?owner=). Without an IPS
    sign-in the answer says so (signed_out) and still lists the mailbox's
    email drafts; with neither identity it is empty."""
    truthy = ("1", "true", "yes")
    include_closed = request.args.get("all", "").lower() in truthy
    everyone = request.args.get("everyone", "").lower() in truthy
    owner_name = request.args.get("owner", "").strip()
    mailbox, signed_out = "", False
    if not everyone:
        owner_name = _signed_in_name()
        mailbox = _own_mailbox()
        signed_out = not owner_name
        if not owner_name and not mailbox:
            return jsonify({"items": [], "signed_out": True})
    out = {"items": _store().list_drafts(
        include_closed=include_closed, owner_name=owner_name, mailbox=mailbox)}
    if not everyone:
        _track_listed(out["items"])
    if signed_out:
        out["signed_out"] = True
    return jsonify(out)


@handsfree_bp.route("/queue/<draft_id>")
def get_draft(draft_id: str):
    rec = _store().get(draft_id)
    if rec is None:
        return jsonify({"error": "not found"}), 404
    # The reviewer is looking at this draft: fetch its decoded log to this
    # PC now, in the background, so "Open in Avatar analysis" finds it ready.
    _warm_handoff_log(rec)
    return jsonify(rec)


def _seen_category_changes(body: dict):
    """`category_changes` of a save or an approval: how many category
    corrections the draft had when the page loaded the text it sends. None
    when the caller does not say."""
    seen = body.get("category_changes")
    return seen if isinstance(seen, int) and not isinstance(seen, bool) else None


@handsfree_bp.route("/queue/<draft_id>", methods=["PUT", "POST"])
def save_draft(draft_id: str):
    body = request.get_json(silent=True) or {}
    plain = (body.get("draft_plain") or "").strip()
    if not plain:
        return jsonify({"ok": False, "error": "empty draft"}), 400
    from services.handsfree.composer import compose_html, AI_MARKER
    if AI_MARKER not in plain:
        plain = AI_MARKER + "\n\n" + plain
    store, seen = _store(), _seen_category_changes(body)
    if seen is None:
        rec = store.update(draft_id, draft_plain=plain, draft_html=compose_html(plain))
    else:
        rec = store.get(draft_id)
        if rec is not None:
            stale = orchestrator.stale_category_error(rec, seen)
            if stale:
                return jsonify({"ok": False, "error": stale}), 409
            try:
                written, rec = store.update_if_unchanged(
                    draft_id, rec, draft_plain=plain, draft_html=compose_html(plain))
            except TimeoutError:
                written = False
            if rec is not None and not written:
                return jsonify({"ok": False, "error": "the draft is being changed on another PC "
                                                      "right now — try again in a moment"}), 409
    if rec is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    orchestrator._track_event("edit_saved", draft_id=draft_id,
                              case_nbr=str(rec.get("case_nbr") or ""),
                              via=_approval_via(body) or "api", chars=len(plain))
    return jsonify({"ok": True, "draft": rec})


@handsfree_bp.route("/categories")
def issue_categories():
    """The issue categories (debug-checklist domains) and their
    sub-categories: what the draft panel offers when the reviewer corrects
    the category of a first response. Read from the checklist shipped with
    the app - no share access."""
    from services.handsfree import recategorize
    return jsonify({"categories": recategorize.categories()})


@handsfree_bp.route("/queue/<draft_id>/category", methods=["POST"])
def change_category(draft_id: str):
    """The reviewer corrects the issue category of an open first-response
    draft; its reply is written again for that category (on this PC, client
    or server alike - nothing is analysed again). Body: domain, subcategory
    ("" = decide from the case text), via."""
    from services.handsfree import recategorize
    body = request.get_json(silent=True) or {}
    res = recategorize.change_category(
        draft_id, str(body.get("domain") or ""), str(body.get("subcategory") or ""),
        reviewer=_signed_in_name() or _windows_user(),
        via=_approval_via(body) or "api")
    status = int(res.pop("http_status", 200))
    return jsonify(res), status


def _track_listed(items: list) -> None:
    """Usage tracking: the reviewer's own open drafts were shown in a queue
    (the "impression" before a view). Rows that cannot be reviewed - skipped
    cases, trial drafts, already closed ones - are not impressions."""
    rows = [it for it in items
            if it.get("status") in ("pending_review", "post_failed") and not it.get("trial")]
    if rows:
        orchestrator._track_listed(rows, via=_approval_via({}) or "api")


@handsfree_bp.route("/queue/<draft_id>/viewed", methods=["POST"])
def draft_viewed(draft_id: str):
    """Usage tracking: a reviewer opened this draft. The page reports it
    twice under one `view_id` of its own - when the draft opens, and when it
    closes with `dwell_seconds` - and both land in one record. Reading a
    draft (GET) is deliberately NOT the signal: the pages also poll it to
    learn the outcome of an approval. Body: view_id, via, dwell_seconds.

    A draft can leave the queue while it is open (a case reset archives it):
    the closing report then finds no draft. It still completes the view it
    belongs to - and only that: nothing is recorded unless that view's
    opening report was."""
    body = request.get_json(silent=True) or {}
    rec = _store().get(draft_id)
    if rec is None:
        view_id = str(body.get("view_id") or "")
        if view_id and body.get("dwell_seconds") is not None:
            orchestrator._track_event("viewed", draft_id=draft_id, key=view_id, update_only=True,
                                      dwell_seconds=body.get("dwell_seconds"))
            return jsonify({"ok": True})
        return jsonify({"ok": False, "error": "not found"}), 404
    details = {"draft_status": str(rec.get("status") or ""), "mode": str(rec.get("mode") or ""),
               "reviewer_name": _signed_in_name()}
    if body.get("dwell_seconds") is not None:
        details["dwell_seconds"] = body.get("dwell_seconds")
    orchestrator._track_event("viewed", draft_id=draft_id,
                              case_nbr=str(rec.get("case_nbr") or ""),
                              via=_approval_via(body) or "api",
                              key=str(body.get("view_id") or ""), **details)
    return jsonify({"ok": True})


def _approval_via(body: dict) -> str:
    """Which page an approval came from, for usage tracking: what the page
    says in the body ("beacon_page", "home_dashboard"), else what the
    Referer shows (the Beacon page lives under /handsfree/, the dashboard on
    the home page). "" when neither tells - the orchestrator then files the
    post as "api" (a script, an older page)."""
    said = str(body.get("via") or "").strip().lower()
    if said in ("beacon_page", "home_dashboard"):
        return said
    from urllib.parse import urlsplit
    referer = request.headers.get("Referer") or ""
    if not referer:
        return ""
    path = urlsplit(referer).path or "/"
    if path.startswith("/handsfree"):
        return "beacon_page"
    return "home_dashboard" if path in ("/", "/index", "/index.html") else ""


@handsfree_bp.route("/queue/<draft_id>/approve", methods=["POST"])
def approve(draft_id: str):
    """Body: draft_plain (the reviewer's text) and visibility — "internal"
    (Private to Intel; also what a missing value means) or "external"
    (visible to the customer). The page sends the reviewer's selection on
    every post; the draft's mode never decides it."""
    body = request.get_json(silent=True) or {}
    extra = {}
    if body.get("attempt"):
        # The page's own id for this approval: it reads the outcome back by
        # it when the answer to this request never arrives.
        extra["attempt_id"] = str(body.get("attempt"))
    via = _approval_via(body)
    if via:
        extra["via"] = via
    seen = _seen_category_changes(body)
    if seen is not None:
        extra["seen_category_changes"] = seen
    return jsonify(orchestrator.approve_and_post(
        draft_id, edited_plain=body.get("draft_plain"),
        visibility=body.get("visibility"), **extra))


@handsfree_bp.route("/queue/<draft_id>/reject", methods=["POST"])
def reject(draft_id: str):
    body = request.get_json(silent=True) or {}
    return jsonify(orchestrator.reject(draft_id, reason=body.get("reason", ""),
                                       via=_approval_via(body)))


@handsfree_bp.route("/queue/<draft_id>/open_log_folder", methods=["POST"])
def open_log_folder(draft_id: str):
    """Open the folder of the case's decoded log in Explorer (the app runs on
    the reviewer's own PC), with the log selected — the shared copy on the
    Handsfree folder, so it works whichever machine ran the analysis. The
    path comes from the stored draft record, never from the request."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify({"ok": False, "error": "localhost only"}), 403
    rec = _store().get(draft_id)
    if rec is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    folder = decoded_log_dir(rec)
    if not folder:
        return jsonify({"ok": False,
                        "error": "this case has no decoded log"}), 404
    if not os.path.isdir(folder):
        return jsonify({"ok": False,
                        "error": f"folder no longer exists: {folder}"}), 404
    log_path = os.path.normpath(decoded_log_file(rec))
    if os.path.isfile(log_path):
        subprocess.Popen(["explorer", "/select,", log_path])
    else:
        subprocess.Popen(["explorer", folder])
    orchestrator._track_event("log_folder", draft_id=draft_id,
                              case_nbr=str(rec.get("case_nbr") or ""),
                              via=_approval_via({}) or "api")
    return jsonify({"ok": True, "folder": folder})


# ---------- per-case history + hand-off to Avatar's manual analysis ----------

def _localhost_only():
    """Guard of the routes that act on this PC or wipe shared history: the
    request must come from this machine AND carry a JSON body. The second
    half is the CSRF guard: "from loopback" is true of every page open in
    the local browser, but a cross-site HTML form cannot send
    application/json (and a cross-site fetch that tries is stopped by the
    browser's preflight, which this app never answers). Cross-origin
    requests are refused for the whole blueprint as well
    (_refuse_cross_origin_writes)."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify({"ok": False, "error": "localhost only"}), 403
    if not request.is_json or request.get_json(silent=True) is None:
        return jsonify({"ok": False, "error": "a JSON request body is required"}), 415
    return None


@handsfree_bp.route("/case/<case_nbr>/reset", methods=["POST"])
def reset_case(case_nbr: str):
    """Forget the case's handsfree history (drafts archived, ledger analysis
    marks dropped, BSOD submissions forgotten) so the next run starts fresh,
    e.g. after the customer replaced a wrong log upload. Posted drafts and
    the record of what was posted are kept."""
    denied = _localhost_only()
    if denied:
        return denied
    from services.handsfree import bsod
    from utils import check_ips_utils
    canonical = check_ips_utils.normalise_ips(str(case_nbr or ""))
    if not canonical:
        return jsonify({"ok": False, "error": f"not a case number: {case_nbr}"}), 400
    body = request.get_json(silent=True) or {}
    case_dir = ""
    try:
        from configs.global_configs import app_config
        case_dir = os.path.join(app_config.avatarfiles_dir, canonical)
    except Exception:
        pass
    res = _store().reset_case(canonical, purge_downloads=bool(body.get("purge_downloads")),
                              case_dir=case_dir)
    # The archived drafts are gone from every reviewer's queue: usage
    # tracking must stop counting them as waiting for review.
    orchestrator._track_removed(
        [{"draft_id": draft_id, "case_nbr": canonical} for draft_id in res.get("archived") or []],
        reason="case_reset")
    res["bsod_forgotten"] = bsod.forget_case(canonical)
    res["ok"] = True
    return jsonify(res)


def _is_shared_log(log_path: str) -> bool:
    """True for a decoded log inside the store's logs/ folder (the copy every
    reviewer can open, on the Beacon share)."""
    try:
        root = os.path.normcase(os.path.abspath(str(_store().logs_dir)))
        path = os.path.normcase(os.path.abspath(str(log_path)))
    except Exception:
        return False
    return path.startswith(root + os.sep)


def _warm_handoff_log(rec: dict) -> None:
    """Start this PC's copy of the draft's shared log (handoff_cache). Never
    waits and never fails the request that asked."""
    try:
        from services.handsfree import handoff_cache
        log_path = decoded_log_file(rec)
        if log_path and _is_shared_log(log_path):
            handoff_cache.warm(str(rec.get("case_nbr") or ""), log_path)
    except Exception as e:
        print(f"[handsfree] hand-off log warm-up skipped: {type(e).__name__}: {e}")


def _local_handoff_log(case_nbr: str, log_path: str) -> str:
    """The log the chatbot should open: this PC's copy of a shared log (the
    chatbot reads its log many times and searches the folders around it,
    which took about a minute on the share), the path itself otherwise or
    when the copy fails."""
    if not _is_shared_log(log_path):
        return log_path
    try:
        from services.handsfree import handoff_cache
        return handoff_cache.local_copy(case_nbr, log_path)
    except Exception as e:
        print(f"[handsfree] hand-off opens the shared log, no local copy: "
              f"{type(e).__name__}: {e}")
        return log_path


def _handoff_source(case_nbr: str, draft_id: str) -> dict:
    """What the chatbot needs, from the draft record or (while a run is in
    flight) the run state: log_path, subject, description, ... . The log is
    the shared copy when there is one: the analysis' own path is on the
    machine that ran it (the server, in server mode), which a reviewer's PC
    cannot open. `organized` says the description is the reader's cleaned-up
    statement (not the raw case text), and `issue_times` are the times the
    reader found in the case."""
    store = _store()
    if draft_id:
        rec = store.get(draft_id)
        if rec and str(rec.get("case_nbr") or "") == case_nbr:
            a = rec.get("analysis") or {}
            incs = a.get("incidents") or []
            sent = (incs[0].get("sent_for_analysis") if incs and isinstance(incs[0], dict)
                    else None) or {}
            return {"log_path": decoded_log_file(rec),
                    "case_id": a.get("case_id") or rec.get("case_id") or "",
                    "subject": a.get("subject") or rec.get("subject") or "",
                    "wifi_or_bt": a.get("wifi_or_bt") or "wifi",
                    "issue_type": a.get("issue_type") or "",
                    "description": a.get("clean_description") or a.get("description") or "",
                    "organized": bool(a.get("clean_description")),
                    "issue_times": [str(t) for t in (a.get("issue_times") or [])],
                    "issue_time_log": sent.get("issue_time_log") or ""}
    live = (orchestrator.get_run_state().get("case_details") or {}).get(case_nbr) or {}
    sent = (live.get("sent_for_analysis") or [{}])[0]
    return {"log_path": live.get("log_path") or "", "case_id": live.get("case_id") or "",
            "subject": live.get("subject") or "", "wifi_or_bt": live.get("wifi_or_bt") or "wifi",
            "issue_type": live.get("issue_type") or "",
            "description": live.get("clean_description") or "",
            "organized": bool(live.get("clean_description")),
            "issue_times": [str(t) for t in (live.get("issue_times") or [])],
            "issue_time_log": sent.get("issue_time_log") or ""}


# Session keys of a previous Log Chatbot / case the hand-off must not inherit.
_HANDOFF_STALE_KEYS = ("_attachment_time_cache", "_issue_ai_quick", "chatbot_session_id",
                       "feedback_conversation_id", "ai_ips_analysis", "selected_files")


def _handoff_to_log_chatbot(case_nbr: str, src: dict, log_path: str) -> dict:
    """Seed THIS browser session so Avatar's chatbot opens on the case's
    decoded log, primed with the case and the issue time (in the log's
    clock), the way its /prepare route seeds them. The radio the run
    analysed picks the chatbot: a Bluetooth case decoded an HCI log, which
    only /bt_chatbot/ (the BT agent and skills) can analyse; everything else
    goes to the Wi-Fi /log_chatbot/. Both read the same session keys."""
    from urllib.parse import urlencode
    from configs.global_configs import app_config
    from models.models import CaseContext
    from services import check_ips_service
    # 1. the chatbot's case-number gate
    check_ips_service.attach(case_nbr, check_ips_service.EXPLICIT, log_path)
    # 2. the case as the chatbot's issue context (no refetch)
    ctx = CaseContext(case_nbr=case_nbr, id=src["case_id"], subject=src["subject"],
                      description=src["description"], wifi_or_bt=src["wifi_or_bt"],
                      case_download_dir=os.path.join(app_config.avatarfiles_dir, case_nbr),
                      case_ref_source=check_ips_service.EXPLICIT)
    session["case_context"] = ctx.to_session()
    session["classification"] = {"issue_type": src["issue_type"]} if src["issue_type"] else {}
    # 3. the log + the issue time
    for key in _HANDOFF_STALE_KEYS:
        session.pop(key, None)
    if src.get("organized"):
        # The server's reader already turned the case into a clean statement
        # and its issue times. Handing them over as the chatbot's organizer
        # result (the session cache it looks in first) saves the page an LLM
        # pass over the same text - and a second chance for that pass to fail.
        session["_issue_ai_quick"] = {"data": {
            "clean_description": src["description"],
            "issue_times": list(src.get("issue_times") or []),
            "interpretation": ""}}
    session["chatbot_log_path"] = log_path
    session["_carried_issue_time_present"] = bool(src["issue_time_log"])
    session["_carried_issue_time"] = src["issue_time_log"]
    session["_carried_issue_time_warning"] = ""
    is_bt = str(src.get("wifi_or_bt") or "").strip().lower() == "bt"
    # The chatbot page pre-fills its log box from this process-wide value and
    # the automatic analysis reads that box, for the Bluetooth profile too
    # (its own /prepare and the Log Parser's BT hand-off set it to the HCI
    # log the same way). Leaving it out for Bluetooth opened the BT chatbot
    # on an empty box, or on the previous Wi-Fi capture.
    app_config.last_analyzed_log_path = log_path
    params = {"auto_run": "analyze_all"}
    if src["issue_time_log"]:
        params["issue_time"] = src["issue_time_log"]
    prefix = "/bt_chatbot/" if is_bt else "/log_chatbot/"
    return {"ok": True, "mode": "bt" if is_bt else "log", "url": prefix + "?" + urlencode(params),
            "log_path": log_path, "issue_time": src["issue_time_log"]}


NO_LOG_TO_ANALYZE = "no log to analysis"


@handsfree_bp.route("/chatbot_handoff", methods=["POST"])
def chatbot_handoff():
    """Hand the case over to Avatar's Log Chatbot for a manual deep dive, in
    THIS browser session: the chatbot opens on the case's decoded log (the
    shared copy first), primed with the case and the issue time, and the
    issue is pre-filled in the chat. A case whose run never decoded a log
    (waiting on the customer, request-info, decode failed, or the file is
    gone) answers 404 "no log to analysis" — the page shows that as the
    button's tooltip and keeps it disabled. Returns the URL to open; the page
    opens it in a new tab from the click handler."""
    denied = _localhost_only()
    if denied:
        return denied
    from utils import check_ips_utils
    body = request.get_json(silent=True) or {}
    case_nbr = check_ips_utils.normalise_ips(str(body.get("case_nbr") or ""))
    if not case_nbr:
        return jsonify({"ok": False, "error": "case number required"}), 400
    src = _handoff_source(case_nbr, str(body.get("draft_id") or ""))
    log_path = src["log_path"]
    if not log_path or not os.path.isfile(log_path):
        return jsonify({"ok": False, "error": NO_LOG_TO_ANALYZE}), 404
    log_path = _local_handoff_log(case_nbr, log_path)
    try:
        res = _handoff_to_log_chatbot(case_nbr, src, log_path)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    if res.get("ok"):
        orchestrator._track_event("handoff", draft_id=str(body.get("draft_id") or ""),
                                  case_nbr=case_nbr, via=_approval_via(body) or "api")
    return jsonify(res), (200 if res.get("ok") else 502)


# ---------- config + REST field discovery ----------

@handsfree_bp.route("/config", methods=["GET", "POST"])
def config():
    store = _store()
    # The config as it applies on this PC: the shared (server) settings, and
    # on every PC but the server this PC's own dry_run / post_backend
    # (local_settings). A client changes only those two; the rest is the
    # server's to change.
    from services.handsfree import local_settings, scheduler
    if request.method == "GET":
        return jsonify(local_settings.effective_config(store))
    body = request.get_json(silent=True) or {}
    allowed = {"owner_name", "post_backend", "max_cases_per_run",
               "dry_run", "rest_field_map", "ui_locators", "trial_mode",
               "email_reply_all", "email_display_draft", "auto_post_first_response",
               "latest_driver_manual", "reader_sees_images"}
    updates = {k: v for k, v in body.items() if k in allowed}
    shared = store.load_config()
    unverified = scheduler.registration_unverified(shared)
    if unverified:
        # Whose settings these are (this PC's or the server's) is not known.
        return jsonify({"ok": False, "error": "Not saved: " + unverified}), 503
    if local_settings.uses_local(shared):
        server_keys = sorted(k for k in updates if k not in local_settings.LOCAL_KEYS)
        if server_keys:
            # All or nothing: a mixed body changes nothing on this PC either.
            return jsonify({"ok": False,
                            "error": f"{', '.join(server_keys)}: "
                                     + scheduler.server_setting_refusal(shared)}), 403
        local_settings.save(shared, updates)
        return jsonify(local_settings.effective_config(store, shared))
    if "latest_driver_manual" in updates:
        # Settings override of the latest released driver: empty (use the
        # report) or a full x.y.z.w, stored normalised.
        from services.handsfree.driver_release import format_version, parse_version
        raw = str(updates["latest_driver_manual"] or "").strip()
        if raw:
            v = parse_version(raw, min_parts=4)
            if not v:
                return jsonify({"ok": False,
                                "error": f"latest driver must look like 24.90.0.3 (got {raw!r})"}), 400
            updates["latest_driver_manual"] = format_version(v)
        else:
            updates["latest_driver_manual"] = ""
    return jsonify(local_settings.effective_config(store, store.save_config(updates)))


@handsfree_bp.route("/latest_driver/refresh", methods=["POST"])
def latest_driver_refresh():
    """Ask the Beacon server to re-read the PAE Wi-Fi Dashboard now. Works
    from any PC: the request is a timestamp in the shared config that the
    server's next scheduler tick (<= 30 s) honours; no Chrome runs here."""
    from datetime import datetime
    from services.handsfree import scheduler
    store = _store()
    store.save_config({"latest_driver_refresh_requested_at":
                       datetime.now().astimezone().isoformat(timespec="seconds")})
    if scheduler.can_schedule_here():
        scheduler.ensure_started()
    return jsonify({"ok": True, **scheduler.status()})


@handsfree_bp.route("/discover_fields", methods=["POST"])
def discover_fields():
    refused = _server_only()
    if refused:
        return refused
    try:
        return jsonify(orchestrator.discover_rest_fields())
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
