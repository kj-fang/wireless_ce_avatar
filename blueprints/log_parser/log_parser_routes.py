from importlib.resources import path

from flask import Blueprint, render_template, request, session, redirect, url_for, flash, Response, jsonify, copy_current_request_context
import json
import os 
import datetime
import hmac
import logging
import re
import shutil
import stat
import threading
import time
import traceback
import uuid
import markdown
import bleach
from urllib.parse import unquote
from werkzeug.utils import secure_filename

from utils import helpers, attachment_decompose
from utils import check_ips_utils
from configs.global_configs import app_config
from configs.path_configs import get_log_parser_dir, get_bsod_load_path
from models.models import CaseContext
from utils.log_parser_preprocess import extract_all_keywords_from_filter_file

from services.log_parser_file_manage_service import FileManagerService
from services.log_parser_service import LogParserService
from services import gather_service
from services import check_ips_service
from services.etl_parser.wpp_ddd_parser import wpp_ddd_parser_run
from services.etl_parser.bt_parser import bt_decode_via_cli

log_parser_bp = Blueprint("log_parser", __name__, url_prefix="/log_parser")

log_parser_service = LogParserService()
file_manager_service = FileManagerService()

# ── One-time session pickup store for the SendTo background flow ─────────────
# The background thread cannot call Flask-Session's save_session reliably
# (flask-session 0.8.0 _ManagedSession is incompatible with direct save_session
# calls from Socket.IO event contexts).  Instead we snapshot dict(session) here,
# key it by a UUID token, and let before_app_request restore it on the next
# real HTTP request (the browser redirect).  The token travels as ?_st=<token>.
_sendto_session_store: dict = {}   # token -> (inserted_at, session_dict)
_sendto_session_lock  = threading.Lock()
_SENDTO_TOKEN_TTL     = 300  # seconds – tokens expire after 5 minutes

# ── Cooperative cancellation for /upload_local_analysis ──────────────────────
# Maps upload_id -> {'cancel_event': threading.Event}. The event is polled at
# stage boundaries inside _process_local_analysis. When cancel is signalled we
# also terminate known parser subprocesses (tracefmt.exe, 7z.exe, DDDPlayer.exe,
# ibtdrvlogparser_cli.exe) spawned by this Python process, so blocking .wait() /
# subprocess.run() calls return promptly and the worker thread reaches its
# next checkpoint.
_active_local_uploads: dict = {}
_active_local_uploads_lock = threading.Lock()

# Executable names (lowercase) that /cancel_local_analysis is allowed to kill.
# Do NOT include chrome.exe or TextAnalysisTool.NET.exe — those are viewers
# owned by the app, not part of the parse.
_CANCELABLE_CHILD_NAMES = frozenset({
    '7z.exe', '7za.exe',
    'tracefmt.exe',
    'dddplayer.exe',
    # BT decoding now runs the CLI build, which bt_decode_via_cli() spawns via
    # subprocess.Popen. The old GUI-automation name is kept so a cancel still
    # reaches any stale process left behind by a pre-CLI build.
    'ibtdrvlogparser_cli.exe',
    'ibtdrvlogparser.exe',
})


class _LocalAnalysisCancelled(Exception):
    """Raised inside _process_local_analysis when the user cancels the upload."""


def _register_local_upload(upload_id: str) -> threading.Event:
    ev = threading.Event()
    with _active_local_uploads_lock:
        _active_local_uploads[upload_id] = {'cancel_event': ev}
    return ev


def _unregister_local_upload(upload_id: str) -> None:
    with _active_local_uploads_lock:
        _active_local_uploads.pop(upload_id, None)


def _signal_cancel_local_upload(upload_id: str) -> bool:
    with _active_local_uploads_lock:
        entry = _active_local_uploads.get(upload_id)
    if not entry:
        return False
    entry['cancel_event'].set()
    return True


def _wait_for_cancel_children_to_exit(timeout: float = 10.0) -> None:
    """Best-effort poll until no whitelisted parser subprocesses remain, so
    Windows releases file handles before we delete the extraction folder.
    Silently returns after `timeout` seconds regardless.
    """
    try:
        import psutil
    except ImportError:
        return
    try:
        self_proc = psutil.Process(os.getpid())
    except psutil.Error:
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            still_alive = any(
                c.name().lower() in _CANCELABLE_CHILD_NAMES
                for c in self_proc.children(recursive=True)
            )
        except psutil.Error:
            return
        if not still_alive:
            return
        time.sleep(0.2)


def _force_rmtree(path: str, retries: int = 6, delay: float = 0.5) -> bool:
    r"""Aggressively delete a directory tree. Handles Windows extended-length
    paths, read-only bits, and files whose handles are only just being
    released. Returns True if the path is gone at the end. Never raises.

    Strategy per pass:
      1. shutil.rmtree with an onerror callback that clears the read-only bit.
      2. If anything is left, manually walk bottom-up and unlink each entry
         using the \\?\-prefixed path so deeply nested files past MAX_PATH
         still get removed.
    Retries the whole cycle a few times so late-releasing OS handles (AV
    scanners, Explorer previews, indexers) get another shot.
    """
    def _on_error(func, target, _exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
        except OSError:
            pass
        try:
            func(target)
        except OSError:
            pass

    def _manual_walk_delete(root: str) -> None:
        # Bottom-up walk using long-path form so deep trees are reachable.
        long_root = helpers.to_long_path(root)
        for dirpath, dirnames, filenames in os.walk(long_root, topdown=False):
            for name in filenames:
                fp = os.path.join(dirpath, name)
                try:
                    os.chmod(fp, stat.S_IWRITE)
                except OSError:
                    pass
                try:
                    os.remove(fp)
                except OSError:
                    pass
            for name in dirnames:
                dp = os.path.join(dirpath, name)
                try:
                    os.rmdir(dp)
                except OSError:
                    pass
        try:
            os.rmdir(long_root)
        except OSError:
            pass

    long_path = helpers.to_long_path(path)
    for _ in range(retries):
        if not os.path.exists(long_path):
            return True
        try:
            shutil.rmtree(long_path, onerror=_on_error)
        except OSError:
            pass
        if not os.path.exists(long_path):
            return True
        # rmtree left something behind — force a manual per-file pass.
        _manual_walk_delete(path)
        if not os.path.exists(long_path):
            return True
        time.sleep(delay)

    # Last-resort silent pass so we never leak an exception on stuck files.
    shutil.rmtree(long_path, ignore_errors=True)
    return not os.path.exists(long_path)


def _delete_cancel_cleanup_paths(cleanup_paths, upload_id: str) -> None:
    """Force-delete every path registered during a cancelled upload. Runs as
    the LAST step of the cancel flow, after subprocess kills have settled and
    the registry entry has been removed. Deletes the whole registered folder
    regardless of whether individual files inside were fully extracted.
    """
    for path in cleanup_paths:
        if not path:
            continue
        long_path = helpers.to_long_path(path)
        if not os.path.exists(long_path):
            continue
        try:
            if os.path.isdir(long_path):
                removed = _force_rmtree(path)
                if removed:
                    logging.info("[upload_local_analysis] force-removed %s on cancel (upload_id=%s)",
                                 path, upload_id)
                else:
                    logging.warning("[upload_local_analysis] could not fully remove %s after retries (upload_id=%s)",
                                    path, upload_id)
            else:
                try:
                    os.chmod(long_path, stat.S_IWRITE)
                except OSError:
                    pass
                os.remove(long_path)
                logging.info("[upload_local_analysis] removed file %s on cancel (upload_id=%s)",
                             path, upload_id)
        except OSError as e:
            logging.warning("[upload_local_analysis] failed to clean %s: %s", path, e)


def _raise_if_cancelled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _LocalAnalysisCancelled()


def _kill_local_analysis_children_until_done(upload_id: str) -> None:
    """Terminate whitelisted parser subprocesses spawned by this app until the
    worker thread for `upload_id` finishes (i.e. it removes itself from the
    registry). Runs in its own daemon thread so /cancel_local_analysis can
    return immediately.
    """
    try:
        import psutil
    except ImportError:
        logging.warning("psutil not available; cannot force-terminate parser children.")
        return

    try:
        self_proc = psutil.Process(os.getpid())
    except psutil.Error as e:
        logging.warning("Cannot open own process for child kill: %s", e)
        return

    deadline = time.time() + 60  # safety cap: stop polling after 60 s
    while time.time() < deadline:
        with _active_local_uploads_lock:
            still_active = upload_id in _active_local_uploads
        if not still_active:
            return
        try:
            children = self_proc.children(recursive=True)
        except psutil.Error:
            return
        for child in children:
            try:
                if child.name().lower() in _CANCELABLE_CHILD_NAMES:
                    logging.info("[cancel_local_analysis] terminating %s (PID=%s)",
                                 child.name(), child.pid)
                    child.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        time.sleep(0.3)


@log_parser_bp.before_app_request
def _pickup_sendto_session():
    """Restore session data written by the SendTo background thread.

    Also purges expired tokens on every call so the store never grows
    unboundedly (e.g. user closes the tab before the redirect fires).
    """
    now = time.time()
    token = request.args.get('_st', '').strip()
    with _sendto_session_lock:
        # Purge expired entries regardless of whether a token was provided
        expired = [k for k, (ts, _) in _sendto_session_store.items()
                   if now - ts > _SENDTO_TOKEN_TTL]
        for k in expired:
            del _sendto_session_store[k]

        entry = _sendto_session_store.pop(token, None) if token else None

    if entry:
        _, data = entry
        # Forget the previous file's case before adopting this one's.
        #
        # session.update() merges: it overwrites the keys the snapshot has and
        # leaves every other one alone. With the Avatar window closed between
        # runs that is harmless, because the browser arrives with nothing. With
        # it left open -- which is the normal way to use Send To twice -- the
        # session still holds what the LAST case number looked up: its
        # attachment time, the issue time resolved from it, the LLM's summary
        # of its description. The snapshot does not carry those keys unless
        # this file produced its own, so they survived, and the new analysis
        # opened pre-filled with the previous file's answers in the input box.
        #
        # Only the case-derived keys go. The session also carries things that
        # are the user's rather than the case's, and a blanket clear would take
        # those too.
        print(f"[ips] SendTo hand-off {token}: adopting {len(data)} session keys "
              f"for {data.get('uploaded_source_path') or '(unknown file)'}")
        check_ips_service.forget_case_derived_session_keys()
        session.update(data)
    elif token:
        # Expired, already used, or produced by a different app run. The
        # browser then keeps whatever the previous Send To left behind.
        print(f"[ips] SendTo hand-off {token}: nothing to adopt "
              f"(token unknown or older than {_SENDTO_TOKEN_TTL}s)")

_SAFE_MARKDOWN_TAGS = [
    'p', 'br', 'strong', 'em', 'code', 'pre',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'ul', 'ol', 'li',
    'table', 'thead', 'tbody', 'tr', 'td', 'th',
    'blockquote', 'a'
]


def _render_safe_markdown_html(text: str) -> str:
    html = markdown.markdown(
        text,
        extensions=["fenced_code", "tables", "nl2br", "sane_lists", "codehilite"]
    )
    return bleach.clean(
        html,
        tags=_SAFE_MARKDOWN_TAGS,
        attributes={'a': ['href']},
        strip=True,
    )


def _log_parser_dir_or_503():
    """Resolve the log-parser shared dir, or a ready-to-return 503 response.

    get_log_parser_dir() is None when both the primary and backup shares are
    unreachable; without this guard the caller's os.path.join(None, ...)
    raises TypeError instead of a JSON error.
    """
    log_parser_dir = get_log_parser_dir()
    if not log_parser_dir:
        return None, (jsonify({
            'success': False,
            'message': 'Log parser shared folder is unavailable. Please try again later.'
        }), 503)
    return log_parser_dir, None

#------------Section for Local dmp file upload bar -------------#
def _copy_file_with_console_progress(src_path: str, dst_path: str, chunk_size: int = 4 * 1024 * 1024, cancel_event=None) -> None:
    total_size = os.path.getsize(src_path)

    # Keep behavior predictable for empty files while still showing a completed upload line.
    if total_size == 0:
        open(dst_path, 'wb').close()
        shutil.copystat(src_path, dst_path)
        msg = f"Upload complete: {os.path.basename(src_path)} (0 B)"
        print(msg)
        app_config.socketio.emit('wpp_log', {'data': msg}, namespace='/wpp_progress')
        return

    copied = 0
    bar_width = 30
    percentage_per_block = 100 / bar_width
    upload_name = os.path.basename(src_path)
    last_emit_percent = -1

    cancelled = False
    try:
        with open(src_path, 'rb') as source, open(dst_path, 'wb') as destination:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                chunk = source.read(chunk_size)
                if not chunk:
                    break
                destination.write(chunk)
                copied += len(chunk)
                ratio = min(copied / total_size, 1.0)
                display_percent = round(ratio * 100, 2)
                filled = min(bar_width, int(display_percent / percentage_per_block))
                bar = '█' * filled + '░' * (bar_width - filled)

                current_percent = int(display_percent)
                console_msg = (
                    f"\rUploading {upload_name} [{bar}] {display_percent:6.2f}% "
                    f"({copied}/{total_size} bytes)"
                )
                print(console_msg, end='', flush=True)

                # Emit socket.io update every 1% to provide more frequent feedback
                if current_percent >= last_emit_percent + 1 or ratio >= 1.0:
                    formatted_size = _format_bytes(total_size)
                    formatted_copied = _format_bytes(copied)
                    socket_msg = f"Uploading {upload_name} [{bar}] {display_percent:6.2f}% ({formatted_copied}/{formatted_size})"
                    app_config.socketio.emit('wpp_log', {'data': socket_msg}, namespace='/wpp_progress')
                    last_emit_percent = current_percent
    finally:
        if cancelled:
            print()
            try:
                if os.path.exists(dst_path):
                    os.remove(dst_path)
            except OSError as e:
                logging.warning("Failed to remove partial file %s: %s", dst_path, e)

    if cancelled:
        raise _LocalAnalysisCancelled()

    print()
    completion_msg = f"Upload complete: {upload_name}"
    app_config.socketio.emit('wpp_log', {'data': completion_msg}, namespace='/wpp_progress')
    shutil.copystat(src_path, dst_path)


def _format_bytes(bytes_val: int) -> str:
    """Format bytes to human-readable format."""
    for unit in ['B', 'KB', 'MB', 'GB']:
        if bytes_val < 1024:
            return f"{bytes_val:.1f}{unit}"
        bytes_val /= 1024
    return f"{bytes_val:.1f}TB"


def _is_allowed_local_analysis_filename(filename: str) -> bool:
    clean_name = os.path.basename((filename or '').strip())
    lower_name = clean_name.lower()
    return (
        lower_name.endswith('.zip')
        or lower_name.endswith('.7z')
        or lower_name.endswith('.rar')
        or lower_name.endswith('.log')
        or lower_name.endswith('.hci.txt')
        or lower_name.endswith('.etl')
        or bool(re.fullmatch(r"dddLog_\d+\.bin", clean_name))
        or lower_name.endswith('.dmp')
        or bool(re.search(r'\.etl\.\d+$', clean_name, re.IGNORECASE))
    )

def _reject_if_directory(path: str) -> str | None:
    """Return an error message if `path` is a directory (unexpected local-analysis
    input, e.g. a folder dragged onto the SendTo shortcut); otherwise None."""
    if os.path.isdir(path):
        return 'Selected path is a folder, not a file. Please choose a valid analysis file.'
    return None


def _no_silent_case_because(source_path: str, derived: str) -> str:
    """Why the case in the folder name is not being taken, or "" when it is.

    Two files sitting under identical-looking case folders can still behave
    differently here, and the difference is never the path -- it is what the
    window already holds, or what this file was answered with before.
    """
    if not derived:
        return 'the path names no case'
    held = check_ips_service.current_case_nbr()
    if held:
        return f'this window is already on {held}'
    # Not over an answer the user gave. Re-analysing a log somebody said has no
    # case, or gave a case number for, would quietly replace that answer with a
    # folder name. Left alone, the gate asks again with that answer offered first.
    filed = check_ips_service.answer_for(source_path).get('source')
    if filed in (check_ips_service.SKIPPED, check_ips_service.EXPLICIT):
        return f'this file already carries an answer of its own ({filed})'
    return ''


def _is_bt_etl(file_path: str) -> bool:
    """Return True if the file is a BT ETL that should be decoded via bt_decode_hci_via_folder."""
    name = os.path.basename(file_path).lower()
    return name.startswith(('ibtpci', 'ibtusb')) and name.endswith('.etl')

def _is_fw_etl(file_path: str) -> bool:
    name = os.path.basename(file_path).lower()
    # wrt-fw~N.etl is the Windows 8.3 short name when the full path exceeds MAX_PATH
    return name.startswith(('wrt-fw-', 'wrt-fw~')) and name.endswith('.etl')

def _infer_local_upload_case_type(bt_files) -> str:
    if bt_files:
        return 'bt'
    return 'wifi'


def _resolve_local_case(file_path: str, source_path: str):
    """What case a local run is named after, and how it came by it.

    Returns (case_nbr or '', case_ref_source). Kept apart from
    _process_local_analysis so the decision can be checked without
    extracting an archive.
    """
    # What to name this run. A number the user gave the prompt comes first:
    # they were asked about this exact log and answered, and a Send To from a
    # folder that happens to sit under some other case must not silently
    # override that. Failing that, a log opened from disk usually already sits
    # under its case folder (...\IntelAvatar_files\01010628\...), and naming
    # the run after that beats minting local_upload_<ts>, which is a number
    # nobody can look up later.
    answered_ips = check_ips_service.current_case_nbr()
    # A confirmed "no case" is an answer too, and it has to stop the folder
    # guess below: otherwise a skipped log that happens to sit under a case
    # folder is analysed under that case after all, and the skip is defeated
    # by the very inference it was meant to overrule. Checked against the path
    # the user answered about, before any long-path conversion.
    confirmed_no_case = not answered_ips and (
        check_ips_service.current_source() == check_ips_service.SKIPPED
        or check_ips_service.answer_for(source_path).get("source") == check_ips_service.SKIPPED)
    derived_ips = answered_ips or ("" if confirmed_no_case else (
        check_ips_utils.derive_ips_from_path(file_path)
        or check_ips_utils.derive_ips_from_path(source_path)))
    if derived_ips and not answered_ips:
        session[check_ips_service.SESSION_SOURCE_KEY] = check_ips_service.DERIVED_FROM_PATH

    # How this run came by its case, carried on the CaseContext so that
    # gather_service._case_ref_source reads it rather than inferring. Without
    # it a run keeps a synthetic local_upload_<ts> number and is classified
    # 'absent', which makes a log somebody confirmed has no case look exactly
    # like one nobody was ever asked about -- the distinction 016 exists for.
    if confirmed_no_case:
        local_case_ref_source = check_ips_service.SKIPPED
    elif answered_ips:
        local_case_ref_source = check_ips_service.attributed_source()
    elif derived_ips:
        local_case_ref_source = check_ips_service.DERIVED_FROM_PATH
    else:
        local_case_ref_source = check_ips_service.ABSENT
    return derived_ips, local_case_ref_source


def _local_case_context(case_nbr: str, source: str, domain: str,
                        download_dir: str, backend_id: str = "") -> CaseContext:
    """Build the local run without discarding this file's IPS lookup.

    The case prompt runs before extraction. Creating a bare CaseContext after
    extraction used to erase the subject and description it had just fetched,
    so the chatbot opened with a case number but no customer context. Only
    carry fields when the looked-up case is the one for this run; a second
    Send To in the same browser must never inherit the first file's details.
    """
    prior = CaseContext.from_session(session.get('case_context') or {})
    same_case = bool(check_ips_utils.normalise_ips(case_nbr)) and (
        check_ips_utils.normalise_ips(prior.case_nbr) ==
        check_ips_utils.normalise_ips(case_nbr))
    return CaseContext(
        case_nbr=case_nbr,
        case_ref_source=source,
        backend_id=backend_id,
        wifi_or_bt=domain,
        case_download_dir=download_dir,
        id=prior.id if same_case else None,
        subject=prior.subject if same_case else None,
        description=prior.description if same_case else None,
        env_detail=prior.env_detail if same_case else {},
        subcategory=prior.subcategory if same_case else None,
    )


def _process_local_analysis(source_path: str, source_dir: str, file_path: str,
                            original_name: str, timestamp: str,
                            is_bsod: bool = False,
                            progress_cb=None,
                            cancel_event=None,
                            cleanup_paths=None) -> str:
    """Shared core logic for local analysis (used by both upload and SendTo flows).

    Sets up session state, extracts archives / parses ETL / handles .log/.dmp files.
    Returns the redirect URL on success.
    Raises ValueError for validation failures (e.g. no supported files found).
    Raises _LocalAnalysisCancelled if cancel_event is set during processing.

    progress_cb: optional callable(pct: int, msg: str) – used by the SendTo flow
                 to stream progress to the browser.  Pass None for other callers.
    cancel_event: optional threading.Event polled at stage boundaries.
    cleanup_paths: optional list; any directories/files created during this
                   call that should be removed if the upload is cancelled are
                   appended here by the caller.
    """
    def _cb(pct: int, msg: str):
        if progress_cb:
            progress_cb(pct, msg)
            time.sleep(0.5)   # give the browser time to render each step

    def _track_cleanup(path: str) -> None:
        if cleanup_paths is not None and path:
            cleanup_paths.append(path)

    dir_error = _reject_if_directory(file_path)
    if dir_error:
        raise ValueError(dir_error)

    _raise_if_cancelled(cancel_event)

    # Expand Windows 8.3 short names so external tools receive the full path
    source_path = helpers.get_long_path(source_path)
    file_path   = helpers.get_long_path(file_path)
    source_dir  = os.path.dirname(file_path) or source_dir

    session['download_path'] = source_dir
    session['uploaded_source_path'] = source_path
    check_ips_service.carry_upload_answer(source_path)
    session['local_in_place'] = True
    # A case already looked up for this run (the prompt's answer) keeps its
    # classification; only a run with no known case is "Unclassified".
    session['classification'] = check_ips_service.cached_classification(
        check_ips_service.current_case_nbr()) or {
        'issue_type': 'Unclassified',
        'confidence': 0,
        'keywords_found': []
    }

    derived_ips, local_case_ref_source = _resolve_local_case(file_path, source_path)

    if file_path.lower().endswith('.dmp') or is_bsod:
        local_case_nbr = derived_ips or f'local_bsod_{timestamp}'

        # For local BSOD uploads, copy the dump to shared storage first,
        # then submit analysis using that shared folder path.
        load_path_bsod = get_bsod_load_path()
        if not load_path_bsod:
            raise ValueError('BSOD shared folder is unavailable. Please try again later.')

        shared_case_dir = os.path.join(load_path_bsod, local_case_nbr)
        os.makedirs(shared_case_dir, exist_ok=True)
        _track_cleanup(shared_case_dir)
        shared_dmp_path = os.path.join(shared_case_dir, original_name)
        _cb(20, 'Copying dump file to shared folder…')
        _copy_file_with_console_progress(file_path, shared_dmp_path, cancel_event=cancel_event)
        _cb(90, 'Copy complete. Redirecting to BSOD submission page…')

        # Ensure downstream BSOD page/API submission uses shared folder path.
        session['download_path'] = shared_case_dir
        
        # Build a minimal case context so BSOD submission page can render in local-upload mode.
        local_context = _local_case_context(
            local_case_nbr, local_case_ref_source, 'wifi', shared_case_dir,
            backend_id=local_case_nbr)
        session['case_context'] = local_context.to_session()
        session['selected_files'] = [(original_name, original_name, None)]
        workflow_id = gather_service.new_workflow_id()
        session['gather_workflow_id'] = workflow_id
        gather_service.record_workflow_start(
            workflow_id=workflow_id, issue=local_context.to_dict(), domain='wifi',
            attachment_list=session['selected_files'],
        )
        gather_service.record_attachment_selection(
            workflow_id=workflow_id, selected_files=session['selected_files'],
            issue=local_context.to_dict(), domain='wifi',
        )
        try:
            local_bytes = os.path.getsize(shared_dmp_path)
        except OSError:
            local_bytes = None
        gather_service.record_attachment_download_result(
            workflow_id=workflow_id, name=original_name, status='already_exists',
            byte_count=local_bytes, latency_ms=0, attempt_count=0,
            issue=local_context.to_dict(), domain='wifi',
        )
        session['bsod'] = True
        session['latest_etl_llm'] = False
        session['latest_etl_path'] = None
        return url_for('main.download_result_bsod')

    elif file_path.lower().endswith('.zip') or file_path.lower().endswith('.7z') or file_path.lower().endswith('.rar'):
        print(f"📦 Extracting file: {file_path}")
        # process_single_zip creates <source_dir>/<stem_with_underscores>/;
        # only register it for cancel cleanup if it didn't already exist.
        _extract_folder_name = os.path.splitext(original_name)[0].replace(' ', '_')
        _extract_folder_path = os.path.join(source_dir, _extract_folder_name)
        if not os.path.exists(_extract_folder_path):
            _track_cleanup(_extract_folder_path)
        # CaseContext.to_session() writes a sidecar JSON in <source_dir>;
        # only delete it on cancel if it didn't exist before this run.
        _sidecar_path = os.path.join(source_dir, CaseContext._SESSION_SIDECAR_NAME)
        if not os.path.exists(_sidecar_path):
            _track_cleanup(_sidecar_path)
        _cb(20, 'Extracting archive contents…')

        # Stream per-file extraction progress (20 % → 60 %) when a progress_cb
        # is available (SendTo flow).  Throttle so we only emit when the integer
        # display value actually changes – avoids flooding the browser with
        # hundreds of events for large archives.
        _last_extract_pct = [20]
        def _extract_progress(raw_pct, filename):
            display_pct = 20 + int(raw_pct * 0.40)
            if display_pct != _last_extract_pct[0] and progress_cb:
                _last_extract_pct[0] = display_pct
                progress_cb(display_pct, f'Extracting: {filename}')

        wifi_files, ddd_files, evt_files, bt_files, fw_files = attachment_decompose.process_single_zip(
            file_path, source_dir, already_downloaded=False,
            progress_cb=_extract_progress if progress_cb else None,
            cancel_event=cancel_event,
        )

        extracted_files = wifi_files + ddd_files + evt_files + bt_files + fw_files
        if not extracted_files:
            raise ValueError('No supported analysis files found in the uploaded file.')

        total = len(extracted_files)
        _cb(60, f'Extraction complete. Found {total} file{"s" if total != 1 else ""}.')

        local_case_nbr = derived_ips or f'local_upload_{timestamp}'
        # Only consider bt_files for case type inference since wifi_files may be present in both wifi and bt cases
        local_case_type = _infer_local_upload_case_type(bt_files)

        local_context = _local_case_context(
            local_case_nbr, local_case_ref_source, local_case_type, source_dir)
        session['case_context'] = local_context.to_session()
        session['selected_files'] = []
        workflow_id = gather_service.new_workflow_id()
        session['gather_workflow_id'] = workflow_id
        local_attachment = [(original_name, original_name, None)]
        gather_service.record_workflow_start(
            workflow_id=workflow_id, issue=local_context.to_dict(),
            domain=local_case_type, attachment_list=local_attachment,
        )
        gather_service.record_attachment_selection(
            workflow_id=workflow_id, selected_files=local_attachment,
            issue=local_context.to_dict(), domain=local_case_type,
        )
        try:
            local_bytes = os.path.getsize(file_path)
        except OSError:
            local_bytes = None
        gather_service.record_attachment_download_result(
            workflow_id=workflow_id, name=original_name, status='already_exists',
            byte_count=local_bytes, latency_ms=0, attempt_count=0,
            issue=local_context.to_dict(), domain=local_case_type,
        )
        session['bsod'] = False
        session['latest_etl_llm'] = False

        app_config.set_download_results(
            local_case_nbr,
            wifi={original_name: wifi_files},
            ddd={original_name: ddd_files + evt_files},
            bt={original_name: bt_files},
            fw={original_name: fw_files}
        )
        _cb(90, 'File categories organised. Ready to analyse.')

        return url_for('main.download_result')

    elif file_path.lower().endswith('.log'):
        session['latest_etl_path'] = None
        app_config.last_analyzed_log_path = file_path
        _cb(90, 'Log file ready.')
        return url_for('log_chatbot.index', auto_run='analyze_all')

    elif file_path.lower().endswith('.hci.txt'):
        # Treat .hci.txt from BT HCI decode as a decoded BT log
        session['latest_etl_path'] = file_path
        app_config.last_analyzed_log_path = file_path
        _cb(90, 'BT HCI log file ready.')
        return url_for('bt_chatbot.index', auto_run='analyze_all')

    elif _is_bt_etl(file_path):
        _cb(20, 'Launching BT HCI decoder…')
        _cb(30, 'Decoding in progress (may take ~30 s)…')
        hci_path = bt_decode_via_cli(source_dir, file_path)
        _raise_if_cancelled(cancel_event)
        if not hci_path:
            raise ValueError(f'BT HCI decode failed or timed out for: {original_name}')
        _cb(90, 'BT HCI decode complete.')
        session['latest_etl_path'] = hci_path
        app_config.last_analyzed_log_path = hci_path
        return url_for('bt_chatbot.index', auto_run='analyze_all')

    elif _is_fw_etl(file_path):
        _cb(20, 'FW ETL detected. Reading system_info.txt…')
        from utils.fw_utils import infer_fw_parse_type
        # hint hardcoded 'wifi'; 'coex'/None collapse to 'wifi' for CaseContext but
        # fwTypeSelectModal (via __autoAnalysisFw) handles them at render time.
        fw_type = infer_fw_parse_type(file_path, 'wifi')
        local_case_nbr = derived_ips or f'local_upload_{timestamp}'
        local_case_type = fw_type if fw_type in ('bt', 'wifi') else 'wifi'
        local_context = _local_case_context(
            local_case_nbr, local_case_ref_source, local_case_type, source_dir)
        session['case_context'] = local_context.to_session()
        session['selected_files'] = []
        session['bsod'] = False
        session['latest_etl_llm'] = False
        session['auto_analysis_fw'] = file_path
        workflow_id = gather_service.new_workflow_id()
        session['gather_workflow_id'] = workflow_id
        local_attachment = [(original_name, original_name, None)]
        gather_service.record_workflow_start(
            workflow_id=workflow_id, issue=local_context.to_dict(),
            domain=local_case_type, attachment_list=local_attachment,
        )
        gather_service.record_attachment_selection(
            workflow_id=workflow_id, selected_files=local_attachment,
            issue=local_context.to_dict(), domain=local_case_type,
        )
        try:
            local_bytes = os.path.getsize(file_path)
        except OSError:
            local_bytes = None
        gather_service.record_attachment_download_result(
            workflow_id=workflow_id, name=original_name, status='already_exists',
            byte_count=local_bytes, latency_ms=0, attempt_count=0,
            issue=local_context.to_dict(), domain=local_case_type,
        )
        app_config.set_download_results(
            local_case_nbr,
            wifi={},
            ddd={},
            bt={},
            fw={original_name: [file_path]},
        )
        _cb(90, 'FW ETL ready. Opening analysis page…')
        return url_for('main.download_result')

    else:
        _cb(20, 'Starting WPP/DDD parser…')
        wpp_ddd_parser_run(file_path) 
        _raise_if_cancelled(cancel_event)
        _cb(90, 'Parser complete.')
        session['latest_etl_path'] = file_path
        app_config.last_analyzed_log_path = file_path + '.log'
        return url_for('log_chatbot.index', auto_run='analyze_all')


@log_parser_bp.route('/log_parser', methods=['POST', 'GET'])
def log_parser():
    return render_log_parser_form()

@log_parser_bp.route("/load_prompt", methods=["POST"])
def load_prompt():
    data = request.get_json()
    prompt_type = data.get('type')
    prompt_file = data.get('file')
    
    content = log_parser_service.load_prompt_content(prompt_type, prompt_file)
    return jsonify({'content': content})

@log_parser_bp.route("/upload", methods=["POST"])
def upload():
    # Reset local_in_place when using regular file upload (not local analysis)
    session['local_in_place'] = False
    upload_type = request.form.get('type')
    result = file_manager_service.handle_file_upload(upload_type, request.files)
    return result


@log_parser_bp.route('/pick_local_analysis_file', methods=['POST'])
def pick_local_analysis_file():
    root = None
    try:
        try:
            import tkinter as tk
            from tkinter import filedialog
        except ImportError as e:
            logging.exception('Tkinter is unavailable in this environment: %s', e)
            return jsonify({'success': False, 'message': 'Native file picker is unavailable in this environment.'}), 503

        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        selected_path = filedialog.askopenfilename(
            title='Select local analysis file',
            filetypes=[
                ('Supported files', '*.zip *.7z *.rar *.log *.hci.txt *.etl *.etl.* dddLog_*.bin *.dmp'),
                ('All files', '*.*'),
            ],
        )
        root.destroy()

        if not selected_path:
            return jsonify({'success': False, 'message': 'No file selected'}), 400

        selected_name = os.path.basename(selected_path)
        if not _is_allowed_local_analysis_filename(selected_name):
            return jsonify({
                'success': False,
                'message': f'Invalid file type: {selected_name}. Only .zip, .7z, .rar, .etl, ddd, .hci.txt, .log, or .dmp are allowed.'
            }), 400

        normalized_selected_path = os.path.normpath(os.path.abspath(selected_path))
        session.clear()
        session['picked_local_analysis_path'] = normalized_selected_path

        return jsonify({
            'success': True,
            'source_path': normalized_selected_path,
            'filename': selected_name,
        })
    except Exception as e:
        logging.exception('Failed to open native file dialog: %s', e)
        return jsonify({'success': False, 'message': f'Native file dialog unavailable: {str(e)}'}), 500
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                logging.debug('Failed to destroy Tk root window cleanly', exc_info=True)


#------------ Section for Local Analysis file uploaded -------------#

@log_parser_bp.route('/upload_local_analysis', methods=['POST'])
def upload_local_analysis():
    source_path = (request.form.get('source_path') or '').strip()
    picked_source_path = (session.get('picked_local_analysis_path') or '').strip()

    if not source_path:
        return jsonify({'success': False, 'message': 'Please use native picker to select a local file path.'}), 400

    if not picked_source_path:
        return jsonify({'success': False, 'message': 'No path is bound to this session. Please re-pick the file using native picker.'}), 400

    normalized_source_path = os.path.normpath(os.path.abspath(source_path))
    normalized_picked_source_path = os.path.normpath(os.path.abspath(picked_source_path))
    if os.path.normcase(normalized_source_path) != os.path.normcase(normalized_picked_source_path):
        return jsonify({'success': False, 'message': 'Invalid source path for this session. Please re-pick the file using native picker.'}), 400

    source_path = normalized_picked_source_path

    if not os.path.exists(source_path):
        return jsonify({'success': False, 'message': f'Source file not found: {source_path}'}), 400

    original_name = os.path.basename(source_path)
    print(f"[upload_local_analysis] source_path: {source_path}")
    logging.info("[upload_local_analysis] source_path: %s", source_path)

    dir_error = _reject_if_directory(source_path)
    if dir_error:
        return jsonify({'success': False, 'message': dir_error}), 400

    if not _is_allowed_local_analysis_filename(original_name):
        return jsonify({
            'success': False,
            'message': f'Invalid file type: {original_name}. Only .zip, .7z, .rar, .etl, ddd, .hci.txt, .log, or .dmp are allowed.'
        }), 400

    # 428 Precondition Required: this log is about to be analysed and nothing
    # says which case it belongs to. The /chat gate cannot cover this -- a
    # Send To that is analysed and never chatted about would go unrecorded --
    # and the analysis is the expensive half, so asking before it starts is
    # also the cheaper place to ask. The client replays this request once the
    # prompt is answered; only a path is posted here, never the file itself,
    # so replaying costs nothing.
    #
    # A path that already names its case answers the question by itself, and
    # is attached without interrupting anybody.
    derived = check_ips_utils.derive_ips_from_path(source_path)
    withheld = _no_silent_case_because(source_path, derived)
    if withheld:
        print(f'[ips] not taking the case from the folder name: {withheld} | {source_path}')
    else:
        try:
            check_ips_service.attach(derived, check_ips_service.DERIVED_FROM_PATH, source_path)
            # Nobody was asked, so nothing has looked the case up either.
            check_ips_service.prefetch_case_facts(derived)
        except ValueError:
            pass
    blocked = check_ips_service.blocking_state(source_path)
    if blocked:
        return jsonify(blocked), 428

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    source_dir = os.path.dirname(source_path) or os.getcwd()
    file_path = source_path

    # Keys mutated by _process_local_analysis that must be cleared on cancellation
    _cancelable_session_keys = (
        'download_path', 'uploaded_source_path', 'local_in_place',
        '_ips_answered_upload_key',
        'classification', 'case_context', 'selected_files', 'bsod',
        'latest_etl_llm', 'latest_etl_path', 'gather_workflow_id',
        'auto_analysis_fw',
    )

    upload_id = (request.form.get('upload_id') or '').strip()
    cancel_event = _register_local_upload(upload_id) if upload_id else None
    cleanup_paths: list = []

    def _cancelled_response():
        for k in _cancelable_session_keys:
            session.pop(k, None)
        logging.info("[upload_local_analysis] cancelled by user (upload_id=%s)", upload_id)
        return jsonify({
            'success': False,
            'cancelled': True,
            'message': 'Upload cancelled by user.'
        }), 200

    try:
        try:
            redirect_url = _process_local_analysis(
                source_path, source_dir, file_path, original_name, timestamp,
                is_bsod=request.form.get('is_bsod') == 'true',
                cancel_event=cancel_event,
                cleanup_paths=cleanup_paths,
            )
        except (_LocalAnalysisCancelled, attachment_decompose.ExtractionCancelled):
            return _cancelled_response()
        except SystemExit:
            # Parser helpers call sys.exit(0) on failure. If the failure was
            # caused by our forced subprocess kill during cancel, treat it as
            # cancelled; otherwise let it propagate.
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_response()
            raise
        except ValueError as e:
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_response()
            return jsonify({'success': False, 'message': str(e)}), 400
        except Exception as e:
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_response()
            logging.exception("Failed local analysis flow for %s: %s", file_path, e)
            return jsonify({'success': False, 'message': f'Failed local analysis flow: {str(e)}'}), 500
    finally:
        # Keep the upload_id registered until after cancel cleanup completes so
        # the cancel thread can continue terminating child processes while we wait.
        if cleanup_paths and cancel_event is not None and cancel_event.is_set():
            _wait_for_cancel_children_to_exit()
            _delete_cancel_cleanup_paths(cleanup_paths, upload_id)
        if upload_id:
            _unregister_local_upload(upload_id)

    resp = {
        'success': True,
        'uploaded_source_path': source_path,
        'redirect': redirect_url,
    }
    # Signal the client to use the chatbot flow instead of the log-parser redirect.
    # Use the extended-length path so prepare/set_log don't fail on long paths.
    source_lower = source_path.lower()
    if source_lower.endswith('.log'):
        resp['use_chatbot'] = True
        resp['log_path'] = helpers.to_long_path(source_path)
    elif source_lower.endswith('.hci.txt'):                        # .hci.txt / BT decoded log
        resp['use_chatbot'] = True
        resp['is_bt'] = True
        resp['log_path'] = helpers.to_long_path(source_path)
    elif _is_bt_etl(source_path):                              # BT .etl go log_path
        resp['use_chatbot'] = True
        resp['is_bt'] = True
        resp['log_path'] = helpers.to_long_path(source_path + '.hci.txt')
    elif _is_fw_etl(source_path):
        pass  # FW ETL: redirect to download_result is already set by _process_local_analysis
    elif source_lower.endswith('.etl') or bool(re.search(r'\.etl\.\d+$', source_lower)) or bool(re.fullmatch(r"dddLog_\d+\.bin", os.path.basename(source_path))):  # Wi-Fi .etl(.N) or DDD dddLog_<n>.bin
        resp['use_chatbot'] = True
        resp['etl_path'] = helpers.to_long_path(source_path)
    return jsonify(resp)


@log_parser_bp.route('/cancel_local_analysis', methods=['POST'])
def cancel_local_analysis():
    """Signal a running /upload_local_analysis worker to abort. Sets the cancel
    event AND terminates known parser child processes (tracefmt.exe, 7z.exe,
    DDDPlayer.exe, ibtdrvlogparser.exe) so blocking subprocess calls return
    promptly. Returns was_active=False if upload_id is unknown.
    """
    # Match other local-only endpoints in this blueprint.
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'Access denied: localhost only'}), 403
    data = request.get_json(silent=True) or {}
    upload_id = (data.get('upload_id') or request.form.get('upload_id') or '').strip()
    if not upload_id:
        return jsonify({'success': False, 'message': 'upload_id is required'}), 400
    
    was_active = _signal_cancel_local_upload(upload_id)
    start_killer = False
    with _active_local_uploads_lock:
        entry = _active_local_uploads.get(upload_id)
        if entry and not entry.get('killer_started'):
            entry['killer_started'] = True
            start_killer = True
    logging.info("[cancel_local_analysis] upload_id=%s was_active=%s", upload_id, was_active)
    if start_killer:
        threading.Thread(
            target=_kill_local_analysis_children_until_done,
            args=(upload_id,),
            name=f'cancel-local-upload-{upload_id[:8]}',
            daemon=True,
        ).start()
    return jsonify({'success': True, 'was_active': was_active})


#------------ Section for SendTo file -------------#

@log_parser_bp.route('/open_local_analysis', methods=['GET'])
def open_local_analysis():
    # Restrict to localhost only
    if request.remote_addr not in ('127.0.0.1', '::1'):
        flash('Access denied: this endpoint is only available from localhost.', 'danger')
        return redirect(url_for('main.index'))

    # Validate SendTo token
    provided_token = (request.args.get('token') or '').strip()
    expected_token = app_config.sendto_token
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        flash('Invalid or expired SendTo token. Please restart the application.', 'danger')
        return redirect(url_for('main.index'))

    source_path = (request.args.get('path') or '').strip()
    if not source_path:
        flash('No local analysis file path was provided.', 'danger')
        return redirect(url_for('main.index'))

    source_path = os.path.abspath(source_path)
    original_name = os.path.basename(source_path)

    if not os.path.exists(source_path):
        flash(f'Local analysis file not found: {source_path}', 'danger')
        return redirect(url_for('main.index'))

    dir_error = _reject_if_directory(source_path)
    if dir_error:
        flash(dir_error, 'danger')
        return redirect(url_for('main.index'))

    if not _is_allowed_local_analysis_filename(original_name):
        flash(f'Invalid file type: {original_name}. Only .zip, .7z, .rar, .etl, ddd, .hci.txt, .log, or .dmp are allowed.', 'danger')
        return redirect(url_for('main.index'))

    # Store validated path in session; actual processing starts after the
    # browser connects to the /sendto-progress Socket.IO namespace.
    session['sendto_pending_path'] = source_path

    # CLI -s 001/002 flow (see services/cli_auto_analysis.py): -i/-s/-q/-t/-d
    # reach here as extra query params on the same open_local_analysis URL the
    # plain SendTo flow uses. A plain SendTo call never sets cli_service, so
    # it falls through to the existing extension-based behavior unchanged.
    cli_service = (request.args.get('cli_service') or '').strip().lower()
    if cli_service in ('wifi', 'bt'):
        session['cli_service'] = cli_service
        session['cli_question'] = (request.args.get('cli_question') or '').strip()
        session['cli_issue_time'] = (request.args.get('cli_issue_time') or '').strip()
        session['cli_dest'] = (request.args.get('cli_dest') or '').strip()
    else:
        session.pop('cli_service', None)
        session.pop('cli_question', None)
        session.pop('cli_issue_time', None)
        session.pop('cli_dest', None)

    # Nobody typed a case number on the way in -- Send To is a right-click in
    # Explorer -- so the page asks before it emits start_sendto. A path that
    # already names its case answers the question without interrupting anyone.
    derived = check_ips_utils.derive_ips_from_path(source_path)
    withheld = _no_silent_case_because(source_path, derived)
    if withheld:
        print(f'[ips] not taking the case from the folder name: {withheld} | {source_path}')
    else:
        try:
            check_ips_service.attach(derived, check_ips_service.DERIVED_FROM_PATH, source_path)
            # Nobody was asked, so nothing has looked the case up either.
            check_ips_service.prefetch_case_facts(derived)
        except ValueError:
            pass

    # -s 001/002 CLI flow only: never show this modal -- there's no one to
    # answer it. Not persisted (unlike check_ips_service.attach() above,
    # which still runs normally when the path names a case): a later,
    # genuinely manual SendTo of the same file still gets the real prompt.
    ips_state = check_ips_service.prompt_state(source_path)
    if cli_service in ('wifi', 'bt'):
        ips_state = {**ips_state, 'needs_ips': False}

    return render_template('sendto_transmission.html',
                           filename=original_name,
                           ips_state=ips_state)


@log_parser_bp.route('/navigate_existing_browser', methods=['POST'])
def navigate_existing_browser():
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'Access denied: localhost only'}), 403

    data = request.get_json(silent=True) or {}
    startup_path = data.get('startup_path', '/')

    # Validate startup_path is a safe in-app relative path
    if not isinstance(startup_path, str) or not startup_path.startswith('/') \
            or startup_path.startswith('//') or '://' in startup_path:
        return jsonify({'success': False, 'message': 'Invalid startup path'}), 400

    driver_manager = app_config.driver_manager
    if driver_manager is None:
        return jsonify({'success': False, 'message': 'Driver manager is not available'}), 409

    # Use a fixed localhost origin instead of request.host_url to prevent Host header manipulation
    port = request.environ.get('SERVER_PORT', '5000')
    base_url = f'http://127.0.0.1:{port}/'

    try:
        driver_manager.navigate_main_browser(base_url, startup_path)
    except Exception as error:
        logging.exception('Failed to navigate existing browser: %s', error)
        return jsonify({'success': False, 'message': str(error)}), 409

    return jsonify({'success': True})


@log_parser_bp.route('/verify_sendto_token', methods=['GET'])
def verify_sendto_token():
    """Test endpoint to verify whether a given SendTo token matches the current app token."""
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': 'Access denied: localhost only'}), 403

    provided_token = (request.args.get('token') or '').strip()
    expected_token = app_config.sendto_token
    is_match = bool(provided_token) and hmac.compare_digest(provided_token, expected_token)

    return jsonify({
        'success': True,
        'token_match': is_match,
        'provided_token_preview': provided_token[:8] + '...' if len(provided_token) > 8 else provided_token,
        'expected_token_preview': expected_token[:8] + '...',
    })


@log_parser_bp.route("/get_filter_details", methods=["POST"])
def get_filter_details():
    """Return all keywords from a single .tat file with their enabled status."""
    data = request.get_json()
    filter_file = data.get('filter_file', '')
    if not filter_file:
        return jsonify({'success': False, 'message': 'No filter file specified'})

    log_parser_dir, error_response = _log_parser_dir_or_503()
    if error_response:
        return error_response
    filter_path = os.path.join(log_parser_dir, "filter", filter_file)
    if not os.path.exists(filter_path):
        return jsonify({'success': False, 'message': f'Filter file not found: {filter_file}'})
    
    try:
        keywords = extract_all_keywords_from_filter_file(filter_path)
        return jsonify({'success': True, 'keywords': keywords})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to read filter: {str(e)}'})


@log_parser_bp.route("/get_all_filter_details", methods=["POST"])
def get_all_filter_details():
    """Return ALL .tat files with ALL their keywords and enabled status."""
    log_parser_dir, error_response = _log_parser_dir_or_503()
    if error_response:
        return error_response
    filter_dir = os.path.join(log_parser_dir, "filter")
    if not os.path.exists(filter_dir):
        return jsonify({'success': False, 'message': 'Filter directory not found'})
    
    try:
        tat_files = sorted([f for f in os.listdir(filter_dir) if f.endswith('.tat')])
        all_filters = []
        for tat_file in tat_files:
            tat_path = os.path.join(filter_dir, tat_file)
            keywords = extract_all_keywords_from_filter_file(tat_path)
            all_filters.append({
                'file': tat_file,
                'keywords': keywords
            })
        return jsonify({'success': True, 'filters': all_filters})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to load filters: {str(e)}'})


@log_parser_bp.route("/edit_prompt", methods=["POST"])
def edit_prompt():
    data = request.get_json()
    action = data.get('action')
    filename = data.get('filename')
    content = data.get('content')
    
    if not action:
        return jsonify({'success': False, 'message': 'Action is required'})
    
    result = file_manager_service.handle_prompt_operation(action, filename, content)
    print("edit_prompt", result, type(result))
    return result


@log_parser_bp.route("/estimate_tokens", methods=["POST"])
def estimate_tokens():
    data = request.get_json()
    selected_filter = (data.get('filter_file') or '').strip()
    if not selected_filter:
        return jsonify({'success': False, 'message': 'No filter file specified'}), 400

    log_path = session.get('log_path', '')
    if not log_path or not os.path.exists(log_path):
        return jsonify({'success': False, 'message': 'Log file not found in session'}), 400

    log_parser_dir, error_response = _log_parser_dir_or_503()
    if error_response:
        return error_response
    filter_path = os.path.join(log_parser_dir, "filter", os.path.basename(selected_filter))
    if not os.path.exists(filter_path):
        return jsonify({'success': False, 'message': f'Filter file not found: {selected_filter}'}), 400

    try:
        from utils.log_parser_preprocess import (
            extract_enabled_keywords_from_filter_file,
            filter_log_by_keywords, preprocess_log_for_llm, group_similar_logs
        )
        from utils import helpers as _helpers

        log_lines = _helpers.read_log_file(log_path)
        keywords = extract_enabled_keywords_from_filter_file(filter_path)
        filtered = filter_log_by_keywords(log_lines, keywords)
        processed = preprocess_log_for_llm(filtered)
        grouped = group_similar_logs(processed)

        TOKEN_LIMIT = 20_000
        filtered_tokens = log_parser_service._estimate_tokens("\n".join(filtered))
        grouped_tokens = log_parser_service._estimate_tokens("\n".join(grouped))

        return jsonify({
            'success': True,
            'filtered_tokens': filtered_tokens,
            'grouped_tokens': grouped_tokens,
            'token_limit': TOKEN_LIMIT,
            'exceeds_limit': grouped_tokens > TOKEN_LIMIT,
            'keyword_count': len(keywords),
            'filtered_lines': len(filtered),
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


# ==================================================================
# Capture selection: pick the best log out of a list of ETL paths
# ==================================================================
# This used to live in all three chatbot route modules, in three different
# states of repair, even though it belongs to neither Wi-Fi nor BT: it takes a
# list of paths and an issue time and returns one path. It never touches an
# agent, a conversation, a skill or a profile's UI. Choosing which capture to
# open is log-parser work, so it lives here now and is served once.
#
# The two rules below are DATA. Supporting a new collector layout or a new
# richness proxy is an edit to a list, not a change to the selection logic.

# Capture-timestamp formats seen in collection folder / file names. Each regex
# must expose 6 numeric groups in (Y, M, D, h, m, s) order.
#   e.g. ".../DESKTOP-8ED6JMJ-2026-04-08-00-16-16Z/ibtpci-...-boot.etl"
PATH_TS_PATTERNS = [
    re.compile(r'(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})'),      # 2026-04-08-00-16-16[Z]
    re.compile(r'(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})'),   # 2026-04-08_00-16-16
    re.compile(r'(\d{4})(\d{2})(\d{2})[ _T-](\d{2})(\d{2})(\d{2})'),     # 20260408T001616
]

# Suffixes probed (in order) to size a candidate as a content-richness proxy.
# "" means the etl path itself (the raw .etl).
SIZE_PROBE_SUFFIXES = [".hci.txt", "", ".log"]


def _parse_path_timestamp(path: str):
    """Extract a capture datetime from an ETL path / folder name, or None.

    This is the answer to "the decoded log does not exist yet". A BT driver
    capture is only decoded to .hci.txt AFTER the user clicks the agent button,
    so at selection time there is no log to read a timestamp out of — but the
    collector already stamped the capture time into the folder name. Wi-Fi
    never needs this because its <etl>.log is written by the parse step that
    got us here.

    Tries each pattern in PATH_TS_PATTERNS — extend that list for new layouts.
    """
    if not path:
        return None
    for rx in PATH_TS_PATTERNS:
        m = rx.search(path)
        if not m:
            continue
        try:
            y, mo, d, hh, mm, ss = (int(g) for g in m.groups())
            return datetime.datetime(y, mo, d, hh, mm, ss)
        except (ValueError, TypeError):
            continue
    return None


def _etl_size(etl_path: str) -> int:
    """Best-available size proxy for richness, probing SIZE_PROBE_SUFFIXES in
    order. 0 when nothing is found."""
    for suffix in SIZE_PROBE_SUFFIXES:
        p = etl_path + suffix
        try:
            if os.path.exists(p):
                return os.path.getsize(p)
        except OSError:
            pass
    return 0


def _pick_preferred(cands: list) -> dict:
    """Choose among candidates that already match the issue time equally well.

    Two situations make that a real tie rather than a rare one:

      * Several captures in one collection folder share the folder timestamp,
        so every one of them is an exact match.
      * A collector writes both a small circular boot buffer and the full
        runtime capture, often under near-identical names.

    Larger wins, because more captured content is more likely to contain the
    failure — which subsumes the boot-vs-runtime case without hard-coding
    "boot". Path is the final tiebreak, so two same-size candidates always
    resolve the same way instead of depending on directory order.
    """
    return max(cands, key=lambda c: (int(c.get("size", 0) or 0), c["etl_path"]))


def _pref_note(c: dict) -> str:
    """Short human-readable note on why a candidate won the tiebreak."""
    size_mb = (int(c.get("size", 0) or 0)) / (1024 * 1024)
    return f"{size_mb:.0f} MB, largest (richest) capture"


@log_parser_bp.route("/find_best_log", methods=["POST"])
def find_best_log():
    """
    Given a list of ETL paths and an issue time string, return the ETL path
    whose log time range covers (or is closest to) the issue time.

    Request JSON:
      { "etl_paths": ["path1", "path2", ...], "issue_time_str": "10/28/2025-11:25:49" }

    Response JSON:
      { "best_path": "path2", "reason": "...", "resolved_issue_time": "..." }
    """
    from utils.etl_utils import extract_time_from_description
    from utils.issue_time_utils import parse_issue_time_string, read_log_time_range

    data = request.get_json(silent=True) or {}
    etl_paths = data.get("etl_paths", [])
    issue_time_str = data.get("issue_time_str", "").strip()

    if not etl_paths:
        return jsonify({"best_path": None, "reason": "No ETL paths provided."})

    # --- Parse issue time from the provided string ---
    # Try the strict canonical parse first (sidebar / auto-extract path), then
    # fall back to the looser description scanner for legacy free-form input.
    issue_time, is_time_only = parse_issue_time_string(issue_time_str)
    issue_time_only_str = None
    if issue_time and is_time_only:
        issue_time_only_str = issue_time.strftime("%H:%M:%S")
        issue_time = None
    if issue_time is None and issue_time_only_str is None:
        _parsed = extract_time_from_description(issue_time_str)
        if isinstance(_parsed, datetime.datetime):
            issue_time = _parsed
        elif isinstance(_parsed, str):
            issue_time_only_str = _parsed  # e.g. '14:50:51'

    # --- Scan each candidate for its time range ---
    # Prefer the decoded log's real first/last range. When there is no decoded
    # log yet, fall back to the capture timestamp in the path as a single-point
    # anchor (first_ts == last_ts) — see _parse_path_timestamp.
    candidates = []
    for etl_path in etl_paths:
        log_path = etl_path + ".log"
        first_ts = last_ts = None
        if os.path.exists(log_path):
            first_ts, last_ts = read_log_time_range(log_path)
        if first_ts is None and last_ts is None:
            folder_ts = _parse_path_timestamp(etl_path)
            if folder_ts is not None:
                first_ts = last_ts = folder_ts
        if first_ts is None and last_ts is None:
            continue
        candidates.append({
            "etl_path": etl_path,
            "log_path": log_path,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "size": _etl_size(etl_path),
        })

    if not candidates:
        return jsonify({"best_path": etl_paths[0] if etl_paths else None,
                        "reason": "No readable log files or path timestamps; defaulting to first.",
                        "resolved_issue_time": ""})

    print(f"[find_best_log] candidates={[c['etl_path'] for c in candidates]}, "
          f"issue_time={issue_time}, issue_time_only_str={issue_time_only_str}")

    # --- Resolve a time-only issue_time_str using the candidates' dates ---
    # e.g. '14:50:51' -> combine with the date from a log's first/last timestamp
    if not issue_time and issue_time_only_str and candidates:
        try:
            ih, im, is_ = map(int, issue_time_only_str.split(':'))
            for c in candidates:
                ref_ts = c["last_ts"] or c["first_ts"]
                if ref_ts:
                    issue_time = ref_ts.replace(hour=ih, minute=im, second=is_, microsecond=0)
                    break
        except Exception:
            pass

    # Serialize the resolved issue_time so the frontend can use the full datetime
    resolved_issue_time_str = issue_time.strftime("%m/%d/%Y-%H:%M:%S") if issue_time else ""

    # --- If we have an issue time, pick the log whose range covers it ---
    if issue_time:
        # Priority 1: logs whose [first_ts, last_ts] contains issue_time.
        # More than one may qualify, so break the tie by size.
        covering = [c for c in candidates
                    if c["first_ts"] and c["last_ts"]
                    and c["first_ts"] <= issue_time <= c["last_ts"]]
        if covering:
            chosen = _pick_preferred(covering)
            return jsonify({
                "best_path": chosen["etl_path"],
                "reason": f"Log covers issue time {issue_time_str} "
                          f"(range: {chosen['first_ts']} ~ {chosen['last_ts']}; "
                          f"{_pref_note(chosen)})",
                "resolved_issue_time": resolved_issue_time_str,
            })

        # Priority 2: logs closest to issue_time. Collect everything within ~1s
        # of the minimum delta — exact ties are normal when candidates share a
        # folder timestamp — then apply the size tiebreak.
        withdelta = []
        for c in candidates:
            ts = c["last_ts"] or c["first_ts"]
            if ts:
                withdelta.append((c, abs((issue_time - ts).total_seconds())))
        if withdelta:
            min_delta = min(d for _, d in withdelta)
            tied = [c for c, d in withdelta if d <= min_delta + 1.0]
            chosen = _pick_preferred(tied)
            return jsonify({
                "best_path": chosen["etl_path"],
                "reason": f"Closest log to issue time {issue_time_str} "
                          f"(range: {chosen['first_ts']} ~ {chosen['last_ts']}, "
                          f"delta: {min_delta:.0f}s; {_pref_note(chosen)})",
                "resolved_issue_time": resolved_issue_time_str,
            })

    # --- Fallback: latest last_ts; tie-break same-time logs by size ---
    candidates_with_ts = [c for c in candidates if c["last_ts"]]
    if candidates_with_ts:
        latest_ts = max(c["last_ts"] for c in candidates_with_ts)
        tied = [c for c in candidates_with_ts if c["last_ts"] == latest_ts]
        chosen = _pick_preferred(tied)
        return jsonify({
            "best_path": chosen["etl_path"],
            "reason": f"No issue time provided; picked latest log "
                      f"(range: {chosen['first_ts']} ~ {chosen['last_ts']}; "
                      f"{_pref_note(chosen)})",
            "resolved_issue_time": resolved_issue_time_str,
        })

    # --- Ultimate fallback ---
    return jsonify({
        "best_path": candidates[0]["etl_path"],
        "reason": "Could not determine timestamps; defaulting to first.",
        "resolved_issue_time": "",
    })


def register_socketio_handlers(socketio):
    # Flask-SocketIO rejects client connections to namespaces with no
    # registered handler. This empty connect keeps /wpp_progress open so the
    # WPP parser's socketio.emit() calls actually reach the browser.
    @socketio.on('wpp_events', namespace='/wpp_progress')
    def socketio_wpp_progress_connect():
        pass

    @socketio.on('submit_analysis', namespace='/progress')
    def socketio_submit_analysis(data):
        print("✅ Received socket event 'submit_analysis':", data)
        return handle_submit_analysis(data, socketio)

    @socketio.on('chat_message', namespace='/progress')
    def socketio_chat_message(data):
        print("💬 Received chat_message:", data)
        return handle_chat_message(data, socketio)

    @socketio.on('chat_message_with_filter', namespace='/progress')
    def socketio_chat_message_with_filter(data):
        print("💬 Received chat_message_with_filter:", data)
        return handle_chat_message_with_filter(data, socketio)

    @socketio.on('reset_log_parser_session', namespace='/progress')
    def socketio_reset_log_parser_session():
        print("♻️ Received reset_log_parser_session")
        return handle_reset_log_parser_session(request.sid, socketio)

    # ── /sendto-progress namespace ─────────────────────────────────────────
    @socketio.on('start_sendto', namespace='/sendto-progress')
    def socketio_start_sendto():
        client_sid = request.sid
        source_path = (session.get('sendto_pending_path') or '').strip()
        print(f"[sendto] start_sendto received, sid={client_sid}, path={source_path}")

        if not source_path:
            socketio.emit('sendto_error',
                          {'message': 'No pending file in session. Please use Send To again.'},
                          namespace='/sendto-progress', to=client_sid)
            return

        if not os.path.exists(source_path):
            socketio.emit('sendto_error',
                          {'message': f'File no longer exists: {source_path}'},
                          namespace='/sendto-progress', to=client_sid)
            return

        # The page asks before it emits, but Socket.IO is not covered by the
        # 428 interception that guards every other entry point, so the refusal
        # is repeated here. The pending path is deliberately left in the
        # session: this is the one error the user can act on and retry.
        # -s 001/002 CLI flow only: never block here -- there's no one to
        # answer the prompt. A case already derivable from the file's path
        # (open_local_analysis's existing derive_ips_from_path, above) is
        # unaffected; this only lifts the block when nothing could be
        # derived. Nothing is recorded, so a later, genuinely manual SendTo
        # of the same file still prompts normally.
        if not session.get('cli_service') and check_ips_service.needs_ips(source_path):
            socketio.emit('sendto_error',
                          {'message': 'Enter the IPS case number for this log '
                                      'before the analysis starts.'},
                          namespace='/sendto-progress', to=client_sid)
            return

        # Clear the pending path so a page-refresh doesn't re-trigger processing
        session.pop('sendto_pending_path', None)

        # copy_current_request_context copies the Flask request/session context
        # into the background thread so that session reads/writes work correctly.
        @copy_current_request_context
        def _run_with_context():
            _run_sendto_in_background(socketio, client_sid, source_path)

        t = threading.Thread(target=_run_with_context, daemon=True)
        t.start()


# ── SendTo background worker ────────────────────────────────────────────────

def _emit_sendto(socketio, sid, event, data):
    """Convenience wrapper: emit to a specific client in /sendto-progress."""
    socketio.emit(event, data, namespace='/sendto-progress', to=sid)


def _run_sendto_in_background(socketio, client_sid, source_path: str):
    """Run _process_local_analysis in a background thread and stream progress
    to the browser via Socket.IO namespace /sendto-progress.

    Progress events emitted:
        sendto_progress  { pct: int, msg: str, detail: str|None }
        sendto_wpp_log   { data: str }   (forwarded from wpp_ddd_parser_run)
        sendto_complete  { redirect_url: str }
        sendto_error     { message: str }
    """
    def emit_progress(pct: int, msg: str, detail: str = None):
        payload = {'pct': pct, 'msg': msg}
        if detail:
            payload['detail'] = detail
        _emit_sendto(socketio, client_sid, 'sendto_progress', payload)
        print(f"[sendto] {pct}% – {msg}")

    try:
        original_name = os.path.basename(source_path)
        source_dir    = os.path.dirname(source_path) or os.getcwd()
        timestamp     = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        file_lower    = source_path.lower()

        emit_progress(5, f'File validated: {original_name}')
        time.sleep(0.5)

        cli_service = session.get('cli_service')
        if cli_service:
            # CLI-driven -s 001/002 flow (see services/cli_auto_analysis.py,
            # data/ADR-0002-cli-chatbot-headless-analysis-flow.md): skip the
            # file-type detection / download_result hand-off below entirely —
            # pick, decode, and build the final chatbot URL directly.
            from services.cli_auto_analysis import run_cli_analysis
            emit_progress(10, f"{'BT' if cli_service == 'bt' else 'Wi-Fi'} analysis requested via CLI…")
            time.sleep(0.5)
            emit_progress(50, 'Processing file…')
            redirect_url = run_cli_analysis(
                cli_service, source_path,
                question=session.pop('cli_question', None) or None,
                issue_time=session.pop('cli_issue_time', None) or None,
                # Neither of these is popped here: the /chat route
                # (chatbot_routes.py) consumes cli_dest once the one automatic
                # turn completes, and cli_service to bypass that turn's IPS
                # prompt gate -- both are one-shot, popped there, not here.
                dest=session.get('cli_dest', None) or None,
            )
        else:
            # ── Determine file type and emit appropriate pre-step message ────────
            if file_lower.endswith('.dmp'):
                emit_progress(10, 'BSOD dump detected. Copying to shared folder…')
            elif file_lower.endswith(('.zip', '.7z', '.rar')):
                emit_progress(10, 'Archive detected. Extracting…')
            elif file_lower.endswith('.log'):
                emit_progress(10, 'Log file detected. Preparing chatbot…')
            elif file_lower.endswith('.hci.txt'):
                emit_progress(10, 'Bluetooth log detected. Preparing Bluetooth chatbot…')
            elif _is_bt_etl(source_path):
                emit_progress(10, 'Bluetooth ETL detected. Starting HCI decode…')
            elif _is_fw_etl(source_path):
                emit_progress(10, 'FW ETL detected. Preparing…')
            else:
                emit_progress(10, 'Wi-Fi ETL file detected. Starting WPP/DDD parser…')
            time.sleep(0.5)
            # ── Intercept wpp_log events and forward to /sendto-progress ─────────
            # Temporarily monkey-patch the socketio emit for wpp_log so the
            # detail log on the waiting page also shows ETL sub-step output.
            _orig_emit = socketio.emit

            def _forwarding_emit(event, data=None, **kwargs):
                _orig_emit(event, data, **kwargs)
                if event == 'wpp_log' and isinstance(data, dict):
                    _emit_sendto(socketio, client_sid, 'sendto_wpp_log', data)
                elif event == 'wpp_error' and isinstance(data, dict):
                    _emit_sendto(socketio, client_sid, 'sendto_wpp_error', data)

            socketio.emit = _forwarding_emit

            try:
                emit_progress(15, 'Processing file…')
                time.sleep(0.5)
                redirect_url = _process_local_analysis(
                    source_path, source_dir, source_path, original_name, timestamp,
                    progress_cb=emit_progress,
                )
            finally:
                socketio.emit = _orig_emit   # always restore original emit

        # Flask-Session (filesystem) save_session is unreliable from a background
        # thread (flask-session 0.8.0 _ManagedSession has no 'sid' in Socket.IO
        # event contexts).  Instead, snapshot the session into a module-level
        # store and let the next real HTTP request (the browser redirect) pick it
        # up via the before_app_request hook _pickup_sendto_session.
        token = uuid.uuid4().hex
        with _sendto_session_lock:
            _sendto_session_store[token] = (time.time(), dict(session))
        sep = '&' if '?' in redirect_url else '?'
        redirect_url = redirect_url + sep + '_st=' + token

        emit_progress(100, 'Processing complete!')
        time.sleep(0.5)
        _emit_sendto(socketio, client_sid, 'sendto_complete', {'redirect_url': redirect_url})

    except ValueError as e:
        logging.warning('[sendto] Validation error: %s', e)
        _emit_sendto(socketio, client_sid, 'sendto_error', {'message': str(e)})
    except Exception as e:
        logging.exception('[sendto] Unexpected error for %s: %s', source_path, e)
        _emit_sendto(socketio, client_sid, 'sendto_error', {'message': f'Processing failed: {e}'})


#------------Llog parser render -------------#

def render_log_parser_form():
    # Validate local_in_place context: only honor this flag if we have an active uploaded_source_path
    # from a local analysis flow. This prevents stale session flags from affecting new/other flows.
    if session.get('local_in_place') and not session.get('uploaded_source_path'):
        session['local_in_place'] = False
    
    classification = session.get('classification', {
        'issue_type': 'Unclassified',
        'confidence': 0,
        'keywords_found': []
    })
    print("session['classification'] ", classification)
    print("classification.keys()", classification.keys())

    download_path = session.get('download_path', app_config.avatarfiles_dir or os.getcwd())
    if session.get('local_in_place'):
        output_dir = download_path
    else:
        output_dir = log_parser_service.set_up(download_path)
    session['logparser_output_dir'] = output_dir


    should_auto_analyze, auto_analysis_data = log_parser_service.check_auto_analysis_availability(classification)

    # BT LLM flow: caller may supply explicit filter/prompt to override auto-detection
    preselect_filter = request.args.get('preselect_filter', '').strip()
    preselect_prompt = request.args.get('preselect_prompt', '').strip()
    if preselect_filter and preselect_prompt:
        should_auto_analyze = True
        auto_analysis_data = {
            'filter_file': preselect_filter,
            'prompt_file': preselect_prompt,
            'issue_type': 'bt_hci',
        }

    latest_etl_path = request.args.get('latest_etl_path', None) or session.get('latest_etl_path', None)
    if latest_etl_path:
        etl_path_input = latest_etl_path
    else:
        etl_path_encoded = request.args.get('etl_path', '')
        etl_path_input = unquote(etl_path_encoded)

    # Accept .log and .txt (incl. .hci.txt from BT HCI decode) as direct log files
    _is_direct_log = (
        etl_path_input
        and os.path.exists(etl_path_input)
        and (etl_path_input.lower().endswith('.log') or etl_path_input.lower().endswith('.txt'))
    )
    
    if session.get('local_in_place') and etl_path_input:
        # In-place mode: output is already in source dir, no copy needed.
        candidate = etl_path_input if etl_path_input.lower().endswith('.log') else etl_path_input + '.log'
        log_path = candidate if os.path.exists(candidate) else None
    elif _is_direct_log:
        log_path = os.path.join(output_dir, os.path.basename(etl_path_input))
        shutil.copy2(etl_path_input, log_path)
    else:
        log_path = log_parser_service.prepare_log_file(etl_path_input, output_dir)
    if log_path:
        session['log_path'] = log_path

    available_filters, (available_prompts, available_custom_prompts) = log_parser_service.get_available_resources()

    result = log_parser_service.analysis_result
    return render_template('log_parser.html', 
                          classification=json.dumps(classification),
                          should_auto_analyze=should_auto_analyze,
                          auto_analysis_data=auto_analysis_data if auto_analysis_data else '{}',
                          llm_result_html=result.get('llm_result_html'), 
                          log_output_path=result.get('log_output_path'), 
                          available_filters=available_filters,
                          available_prompts=available_prompts,
                          available_custom_prompts=available_custom_prompts,
                          log_path=log_path)


def handle_submit_analysis(data, socketio=None):
    print("Received analysis submission:", data)
    
    log_path = session.get('log_path', '')
    output_dir = session.get('logparser_output_dir', '')
    selected_filter = data.get('filter_file')
    custom_prompt_content = data.get('prompt_content')
    
    print(f"📋 Validation data:")
    print(f"   - log_path: {log_path}")
    print(f"   - output_dir: {output_dir}")
    print(f"   - filter: {selected_filter}")
    print(f"   - prompt length: {len(custom_prompt_content) if custom_prompt_content else 0}")
    
    is_valid, error_message = log_parser_service.validate_analysis_inputs(
        log_path, selected_filter, custom_prompt_content
    )
    
    if not is_valid:
        print(f"❌ Validation failed: {error_message}")
        if socketio:
            socketio.emit('validation_error', {'message': error_message}, namespace='/progress')
        else:
            app_config.socketio.emit('validation_error', {'message': error_message})
        return
    
    # Check if user sent custom keyword selections
    custom_keywords = data.get('custom_keywords', None)
    
    try:
        filter_path = os.path.join(get_log_parser_dir(), "filter", selected_filter)
        print(f"📂 Filter path: {filter_path}")
        if custom_keywords is not None:
            print(f"🔧 Using {len(custom_keywords)} user-selected keywords")
        print(f"📖 Starting analysis...")
        
        # Get case description from session
        case_context_dict = session.get('case_context', {})
        case_description = case_context_dict.get('description', '')
        
        success = log_parser_service.start_analysis(
            filter_path, log_path, session['logparser_output_dir'], 
            app_config.llm_helper, custom_prompt_content, case_description
        )
        
        if not success:
            print("❌ Analysis failed to start")
            if socketio:
                socketio.emit('analysis_error', {'message': 'Failed to start analysis'}, namespace='/progress')
            else:
                app_config.socketio.emit('analysis_error', {'message': 'Failed to start analysis'})
        
    except Exception as e:
        print(f"❌ Exception during analysis: {str(e)}")
        traceback.print_exc()
        if socketio:
            socketio.emit('analysis_error', {'message': f'Failed to start analysis: {str(e)}'}, namespace='/progress')
        else:
            app_config.socketio.emit('analysis_error', {'message': f'Failed to start analysis: {str(e)}'})


def handle_chat_message(data, socketio=None):
    """Handle a chat message from the user, forward to LLM, return reply."""
    user_message = data.get('message', '').strip()
    if not user_message:
        emit_fn = socketio or app_config.socketio
        emit_fn.emit('chat_error', {'message': 'Empty message'}, namespace='/progress')
        return

    print(f"💬 User message: {user_message}")

    # Check if analysis has been run (conversation history exists)
    if not log_parser_service.conversation_history:
        emit_fn = socketio or app_config.socketio
        emit_fn.emit('chat_error', {'message': 'Please run analysis first before chatting.'}, namespace='/progress')
        return

    try:
        llm_helper = app_config.llm_helper
        if llm_helper is None:
            emit_fn = socketio or app_config.socketio
            emit_fn.emit('chat_error', {'message': 'LLM helper is not available.'}, namespace='/progress')
            return

        reply = log_parser_service.handle_chat_message(user_message, llm_helper)
        reply_html = _render_safe_markdown_html(reply)

        print(f"💬 LLM reply length: {len(reply)}")

        emit_fn = socketio or app_config.socketio
        emit_fn.emit('chat_response', {
            'message': reply,
            'message_html': reply_html
        }, namespace='/progress')

    except Exception as e:
        print(f"❌ Chat error: {str(e)}")
        traceback.print_exc()
        emit_fn = socketio or app_config.socketio
        emit_fn.emit('chat_error', {'message': f'Chat failed: {str(e)}'}, namespace='/progress')


def handle_chat_message_with_filter(data, socketio=None):
    """Handle a chat message with user-selected filter keywords.
    
    Re-filters the raw log with the selected keywords, preprocesses it,
    and sends it along with the user's instruction to the LLM as a new chat message.
    """
    user_message = data.get('message', '').strip()
    selected_keywords = data.get('keywords', [])
    
    emit_fn = socketio or app_config.socketio
    
    if not user_message:
        emit_fn.emit('chat_error', {'message': 'Empty message'}, namespace='/progress')
        return
    
    if not selected_keywords:
        emit_fn.emit('chat_error', {'message': 'No filter keywords selected'}, namespace='/progress')
        return

    # Check that raw log lines exist (analysis must have been run)
    if not log_parser_service.raw_log_lines:
        emit_fn.emit('chat_error', {'message': 'Please run analysis first. No raw log available.'}, namespace='/progress')
        return

    print(f"💬 User message with filter: {user_message}")
    print(f"🔧 Selected {len(selected_keywords)} keywords for re-filtering")

    try:
        llm_helper = app_config.llm_helper
        if llm_helper is None:
            emit_fn.emit('chat_error', {'message': 'LLM helper is not available.'}, namespace='/progress')
            return

        # Re-filter and preprocess the raw log with user-selected keywords
        from utils.log_parser_preprocess import filter_log_by_keywords, preprocess_log_for_llm, group_similar_logs
        filtered_log = filter_log_by_keywords(log_parser_service.raw_log_lines, selected_keywords)
        processed_lines = preprocess_log_for_llm(filtered_log)
        grouped = group_similar_logs(processed_lines)
        filtered_content = str(grouped)
        
        print(f"📋 Re-filtered: {len(log_parser_service.raw_log_lines)} raw lines → {len(filtered_log)} filtered → {len(grouped)} grouped")

        # Build the enhanced message with re-filtered log content
        enhanced_message = f"""I have re-filtered the raw log with the following keywords: {', '.join(selected_keywords)}

Here are the re-filtered and preprocessed log entries:
{filtered_content}

Based on these re-filtered logs, please respond to my instruction:
{user_message}"""

        # Must have conversation history (analysis must have been run)
        if not log_parser_service.conversation_history:
            log_parser_service.chat_system_prompt = "You are an expert log analyzer."
            log_parser_service.conversation_history = []

        reply = log_parser_service.handle_chat_message(enhanced_message, llm_helper)
        
        reply_html = _render_safe_markdown_html(reply)

        print(f"💬 LLM reply length: {len(reply)}")

        emit_fn.emit('chat_response', {
            'message': reply,
            'message_html': reply_html
        }, namespace='/progress')

    except Exception as e:
        print(f"❌ Chat with filter error: {str(e)}")
        traceback.print_exc()
        emit_fn.emit('chat_error', {'message': f'Chat failed: {str(e)}'}, namespace='/progress')


def handle_reset_log_parser_session(client_sid: str, socketio=None):
    """Reset in-memory log parser/chat state for a fresh analysis session."""
    emit_fn = socketio or app_config.socketio
    try:
        log_parser_service.reset_log_parser()
        emit_fn.emit('session_reset', {'success': True}, namespace='/progress', to=client_sid)
    except Exception as e:
        emit_fn.emit('session_reset', {
            'success': False,
            'message': f'Failed to reset session: {str(e)}'
        }, namespace='/progress', to=client_sid)
