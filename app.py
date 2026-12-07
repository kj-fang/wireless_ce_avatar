from flask import Flask
from flask_socketio import SocketIO
import argparse
import json
import logging
import os
import sys
import webbrowser

# Command-line tools for other teams start before anything below prints to
# stdout or starts the web app: their stdout is a result (one JSON line) or,
# for `sleepstudy-bridge mcp`, the MCP protocol channel.
#   IntelAvatar.exe sleepstudy-analyze ...   analyse (services/sleepstudy_cli.py)
#   IntelAvatar.exe sleepstudy-collect ...   collect the Wi-Fi driver log only
#   IntelAvatar.exe sleepstudy-bridge ...    MCS Analyzer hand-off, MCP server
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] in (
        "sleepstudy-analyze", "sleepstudy-collect", "sleepstudy-bridge"):
    if sys.argv[1] == "sleepstudy-bridge":
        from services.sleepstudy_bridge import main as _tool
    elif sys.argv[1] == "sleepstudy-collect":
        from services.sleepstudy_cli import collect_main as _tool
    else:
        from services.sleepstudy_cli import main as _tool
    sys.exit(_tool(sys.argv[2:]))

# Force UTF-8 stdout/stderr so emoji print() calls don't crash on Windows
# cp1252 consoles (this is undone by cachelib/flask-session locale init).
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

# Install rotating-file log + stdout tee as early as possible so all
# subsequent print() calls are captured in the log file.
# Skip for --tray-mode: the tray process has no console (DETACHED_PROCESS),
# sys.stdout may be None, and the tray manager logs to its own tray.log.
def _pre_scan_cli_value(flag, argv):
    """Read a --flag value out of argv before argparse runs (logging setup
    happens before argument parsing)."""
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    for arg in argv:
        if arg.startswith(flag + '='):
            return arg.split('=', 1)[1]
    return None

# Multi-instance test runs get their own log file (named by port) instead of
# the shared avatar.log, so concurrent instances don't interleave/rotate-race.
_multi_instance_cli = '--allow-multi-instance' in sys.argv
_cli_port_for_log = _pre_scan_cli_value('--port', sys.argv) if _multi_instance_cli else None

if '--tray-mode' not in sys.argv:
    from configs.logger_setup import setup_file_logging as _setup_file_logging
    _log_path = _setup_file_logging(port=_cli_port_for_log)
    if _log_path:
        print(f"📝 Log file: {_log_path}")

# Shared "avatar" logger — writes straight to avatar.log, bypassing the noisy
# print()/_TeeStream path, for any debug-level detail that shouldn't echo to terminal.
_logger = logging.getLogger("avatar")

from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from utils.port_utils import (
    is_port_in_use,
    get_listening_pid_on_port,
    find_next_available_port,
    load_persisted_default_port,
    persist_default_port,
    show_port_occupied_alert,
    show_port_reassigned_alert,
)
from utils.instance_utils import (
    is_intelavatar_process,
    check_already_running,
    register_instance,
    acquire_app_start_lock,
    release_app_start_lock,
    ensure_tray_manager,
    ensure_startup_shortcut,
    ensure_sendto_shortcut,
)

from configs.set_up_app import set_up
from configs.global_configs import app_config
from configs.version import __version__, BUILD_DATE, GIT_HASH, GIT_BRANCH

#from blueprints.main import main_bp
#from blueprints.attachment import attachment_bp
#from blueprints.log_analysis import log_bp
from blueprints import automation_bp, main_bp, llm_bp, download_bp, analysis_etl_bp, bsod_bp, log_parser_bp, log_chatbot_bp, bt_chatbot_bp, nw_analysis_bp, feedback_bp, handsfree_bp, check_ips_bp, linux_chatbot_bp, generic_chatbot_bp # , attachment_bp, log_bp,
import blueprints.download.download_routes
import blueprints.llm.llm_routes

def _bring_chrome_to_front(server_pid):
    """Bring Avatar's Chrome browser to the foreground.

    Called from the short-lived launcher, which is spawned by File Explorer
    or the user and therefore has foreground permission.

    Uses psutil to walk the Avatar server's descendant processes and find
    only the chrome.exe that belongs to Avatar's ChromeDriver — not any
    other Chrome window the user may have open.
    """
    if os.name != 'nt':
        return
    try:
        import ctypes
        import ctypes.wintypes as wt
        import psutil

        # Walk descendants of the Avatar server process to find its chrome.exe
        chrome_pids = set()
        try:
            for proc in psutil.Process(server_pid).children(recursive=True):
                try:
                    if proc.name().lower() == 'chrome.exe':
                        chrome_pids.add(proc.pid)
                except Exception:
                    pass
        except Exception:
            pass

        if not chrome_pids:
            print(f'⚠️ [SendTo] No chrome.exe children found under server PID={server_pid}')
            return

        print(f'ℹ️ [SendTo] Avatar Chrome PIDs: {chrome_pids}')

        user32 = ctypes.windll.user32
        found_hwnd = ctypes.c_size_t(0)  # pointer-sized to avoid truncation on 64-bit Windows
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _cb(hwnd, _):
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value != 'Chrome_WidgetWin_1':
                return True
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in chrome_pids:
                found_hwnd.value = hwnd
                return False  # stop — found it
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        hwnd = found_hwnd.value
        if hwnd:
            user32.ShowWindow(hwnd, 9)          # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            print(f'✅ [SendTo] Chrome brought to front (HWND={hwnd:#010x})')
        else:
            print(f'⚠️ [SendTo] No Chrome_WidgetWin_1 found for pids={chrome_pids}')
    except Exception as e:
        print(f'⚠️ [SendTo] _bring_chrome_to_front failed: {e}')


def _reuse_existing_avatar(instance_url, server_pid, startup_path):
    """Reactivate Avatar without discarding its current page on a plain launch.

    A launch with no file arguments means "show the running app". Navigating
    that browser to `/` unexpectedly tears a user out of a chatbot. Send To
    launches carry a concrete path and should still navigate to its analysis.
    """
    _bring_chrome_to_front(server_pid)
    if not startup_path or startup_path == '/':
        print('ℹ️ No startup file was supplied; preserving Avatar browser page.')
        return

    if not _navigate_existing_browser(instance_url, startup_path):
        webbrowser.open(f"{instance_url}{startup_path}")

def _build_startup_path(input_paths, sendto_token=None, default='/'):
    """Route any SendTo path straight to open_local_analysis and let that route
    do ALL validation (existence, directory-vs-file, allowed extension) so
    every rejection reason is surfaced to the user as a flash-modal on the
    page, instead of being silently swallowed here as a console-only print().
    """
    candidate_paths = [p for p in input_paths if p]
    if not candidate_paths:
        return default

    if len(candidate_paths) > 1:
        print(f"⚠️ Multiple SendTo files were provided; only the first one will be used: {candidate_paths[0]}")

    normalized_path = os.path.abspath(candidate_paths[0])
    quoted_path = quote(normalized_path, safe='')

    # Use CLI token from shortcut (for existing instance) or current app token (for fresh start)
    resolved_token = sendto_token or app_config.sendto_token
    token = quote(resolved_token, safe='')
    # [DO NOT remove] - Only log the first few chars as a sanity check
    print(f"🔑 [_build_startup_path] using token: {'CLI arg=' + sendto_token[:8] + '...' if sendto_token else 'app_config=' + app_config.sendto_token[:8] + '...'}")

    return f'/log_parser/open_local_analysis?token={token}&path={quoted_path}'


def _navigate_existing_browser(instance_url, startup_path):
    endpoint = f"{instance_url}/log_parser/navigate_existing_browser"
    payload = json.dumps({'startup_path': startup_path}).encode('utf-8')
    request = Request(endpoint, data=payload, headers={'Content-Type': 'application/json'}, method='POST')

    # Empty ProxyHandler: without it urlopen honours HTTP_PROXY and sends this
    # loopback call to the corporate proxy, which rejects it with 403.
    opener = build_opener(ProxyHandler({}))

    try:
        with opener.open(request, timeout=5) as response:
            return 200 <= response.status < 300
    except Exception as error:
        print(f"⚠️ Failed to reuse existing browser: {error}")
        return False

def create_app(port=None):
    """port is only passed under --allow-multi-instance: it namespaces the
    session cookie name and storage directory so concurrent instances don't
    collide on Flask's default session cookie (browsers don't scope cookies
    by port on 127.0.0.1)."""
    app = Flask(__name__)
    # Preserve dict insertion order in jsonify responses. The legacy
    # `JSON_SORT_KEYS` config flag was removed in Flask 2.2+ in favour of
    # the JSON provider attribute below; setting only the legacy flag
    # silently sorted skill YAMLs alphabetically on round-trip.
    app.config['JSON_SORT_KEYS'] = False
    try:
        app.json.sort_keys = False
    except AttributeError:
        # Older Flask (<2.2) — the config flag above is the only knob.
        pass
    app.secret_key = 'autoparselog2025'
    if port:
        app.config['SESSION_COOKIE_NAME'] = f'session_{port}'

    # Store sessions server-side (filesystem) so large IPS context never
    # overflows the browser's 4 KB cookie limit and causes a crash.
    from flask_session import Session
    import time as _time
    import glob as _glob
    _session_dir = os.path.join(os.path.expanduser('~'), '.intelavatar_sessions')
    if port:
        _session_dir = os.path.join(_session_dir, str(port))
    os.makedirs(_session_dir, exist_ok=True)

    # Purge session files older than 24 h at startup to avoid unbounded growth.
    _SESSION_TTL_SECS = 24 * 3600
    _now = _time.time()
    for _f in _glob.glob(os.path.join(_session_dir, '*')):
        try:
            if _now - os.path.getmtime(_f) > _SESSION_TTL_SECS:
                os.remove(_f)
        except Exception:
            pass

    app.config['SESSION_TYPE'] = 'filesystem'
    app.config['SESSION_FILE_DIR'] = _session_dir
    app.config['SESSION_PERMANENT'] = False
    app.config['SESSION_USE_SIGNER'] = True   # sign the session-ID cookie for integrity
    # False = write the session back only when the request changed it, so a
    # slow request that touched nothing can't overwrite a case answer saved
    # while it was in flight. (A request that *did* change the session still
    # writes its stale copy; the answer survives because check_ips_service also keeps
    # it per log file. Don't rely on this setting for other racy session state.)
    app.config['SESSION_REFRESH_EACH_REQUEST'] = False
    Session(app)

    @app.context_processor
    def inject_version():
        return {
            'app_version': __version__,
            'app_build_date': BUILD_DATE,
            'app_git_hash': GIT_HASH,
            'app_git_branch': GIT_BRANCH,
        }

    socketio = SocketIO(app, async_mode='threading', cors_allowed_origins="*")

    # Register blueprints

    app.register_blueprint(main_bp)
    app.register_blueprint(analysis_etl_bp)
    app.register_blueprint(download_bp)
    app.register_blueprint(llm_bp)
    app.register_blueprint(automation_bp)
    app.register_blueprint(bsod_bp)
    app.register_blueprint(log_parser_bp)
    app.register_blueprint(log_chatbot_bp)
    app.register_blueprint(bt_chatbot_bp)
    app.register_blueprint(linux_chatbot_bp)
    app.register_blueprint(generic_chatbot_bp)
    app.register_blueprint(nw_analysis_bp)
    app.register_blueprint(feedback_bp)
    app.register_blueprint(handsfree_bp)
    app.register_blueprint(check_ips_bp)

    # Register socketio
    blueprints.download.download_routes.register_socketio_handlers(socketio)
    blueprints.log_parser.log_parser_routes.register_socketio_handlers(socketio)
    blueprints.automation.automation_routes.register_socketio_handlers(socketio)
    blueprints.llm.llm_routes.register_socketio_handlers(socketio)

    rules = list(app.url_map.iter_rules())
    print(f"📋 Registered routes: {len(rules)} routes")
    # Full per-route detail is noisy for the terminal; keep it in avatar.log only.
    # Guard skips the loop + f-string formatting entirely when DEBUG isn't enabled.
    if _logger.isEnabledFor(logging.DEBUG):
        for rule in rules:
            _logger.debug(f"  {rule.endpoint}: {rule.rule}")

    return app, socketio


if __name__ == "__main__":
    # Parse command-line arguments
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=None, help='Override the port for this run only (not persisted). Defaults to the machine-local persisted port (initially 48596).')
    parser.add_argument('--no-tray', action='store_true',
                        help='Disable the system tray manager (enabled by default, for both the packaged exe and `python app.py`).')
    # Internal only: the packaged exe re-launches itself with this flag to become the
    # tray process (see utils.instance_utils.ensure_tray_manager). Not for manual use.
    parser.add_argument('--tray-mode', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--silent-mode', action='store_true', default=False, help='Disable auto-opening analysis windows (TextAnalysisTool / Explorer) after parsing.')
    parser.add_argument('--sendto-token', type=str, default=None, help='SendTo security token (auto-set by shortcut, not for manual use).')
    parser.add_argument('--handsfree', action='store_true', help='Open the Handsfree review dashboard instead of the home page.')
    parser.add_argument('--handsfree-role', choices=('client', 'server'), default=None,
                        help="Handsfree (Beacon) role of this machine: 'client' (default) reviews and approves drafts; "
                             "'server' also runs the scheduled analysis rounds from the Beacon page. "
                             "Falls back to the INTELAVATAR_HANDSFREE_ROLE environment variable, then to the "
                             "role baked into a packaged build (handsfree_role.txt next to the bundled files).")
    parser.add_argument('--allow-multi-instance', action='store_true',
                        help='Testing/QA only: allow several IntelAvatar instances to run at once. '
                             'Always pass --port explicitly alongside this flag so each instance gets '
                             'its own log file, session storage, and startup lock. Skips the tray manager '
                             'and the shared Startup/SendTo shortcuts for this instance.')
    parser.add_argument('input_paths', nargs='*', help='Optional local analysis file paths passed from Windows SendTo.')
    args = parser.parse_args()
    from configs.global_configs import app_config
    if args.allow_multi_instance:
        # A packaged build normally picks a random sendto_token per run, which makes
        # scripting CLI SendTo calls against a specific instance a pain. Make it
        # predictable from --port instead, unless the caller supplies their own.
        if args.sendto_token:
            app_config.sendto_token = args.sendto_token
        elif args.port:
            app_config.sendto_token = f'multiqa-{args.port}'
    from services.handsfree.scheduler import bundled_role
    handsfree_role = (args.handsfree_role or os.environ.get('INTELAVATAR_HANDSFREE_ROLE', '')
                      or bundled_role() or 'client').strip().lower()
    if handsfree_role not in ('client', 'server'):
        handsfree_role = 'client'
    # The server machine lives on the Beacon page: open it unless told otherwise.
    home_path = '/handsfree/' if (args.handsfree or handsfree_role == 'server') else '/'
    startup_path = _build_startup_path(args.input_paths, sendto_token=args.sendto_token,
                                       default=home_path)
    app_config.silent_mode = args.silent_mode
    app_config.multi_instance_mode = args.allow_multi_instance
    app_config.handsfree_role = handsfree_role     # before create_app(): the Handsfree blueprint reads it
    
    # Check whether to run in tray mode
    if args.tray_mode:
        from tray_manager import TrayManager
        manager = TrayManager()
        manager.run()
        sys.exit(0)

    # Single-instance enforcement (must happen BEFORE shortcut/tray setup so that
    # short-lived SendTo instances don't overwrite the .lnk with a new token).
    # --allow-multi-instance (QA/testing only) skips this: multiple instances are
    # told apart by --port, and the per-port "already running" check further below
    # still routes SendTo to the right one.
    if not args.allow_multi_instance:
        existing = check_already_running()
        if existing:
            if handsfree_role == 'server':
                # The instance that is running must BE a server: opening a client's
                # page and exiting would leave the requests and rounds unserved.
                from services.handsfree.scheduler import role_mismatch, running_role
                problem = role_mismatch('server', running_role(existing.get('url') or ''),
                                        existing.get('url') or '')
                if problem:
                    print(f"❌ {problem}", file=sys.stderr)
                    if getattr(sys, 'frozen', False):
                        # A packaged build has no console to read that on.
                        try:
                            import ctypes
                            ctypes.windll.user32.MessageBoxW(0, problem, "Beacon Server", 0x30)
                        except Exception:
                            pass
                    sys.exit(1)
            print(f"✅ Avatar is already running at {existing.get('url')} — reusing its browser.")
            _reuse_existing_avatar(existing['url'], existing['pid'], startup_path)
            sys.exit(0)

    # Acquire a startup lock so only one process proceeds past this point.
    # Any other instance that starts while we are in the window between
    # check_already_running() and register_instance() will hit the lock and exit.
    # Under --allow-multi-instance the lock is keyed by port so concurrent
    # instances started on different ports don't false-positive each other.
    _lock_port = args.port if args.allow_multi_instance else None
    if not acquire_app_start_lock(_lock_port):
        print("\u2139\ufe0f Another IntelAvatar instance is starting up \u2014 exiting this instance.")
        existing = check_already_running()
        if existing:
            _reuse_existing_avatar(existing['url'], existing['pid'], startup_path)
        sys.exit(0)

    if not args.allow_multi_instance:
        # Create / refresh the Windows Startup shortcut so the app auto-starts on login
        ensure_startup_shortcut()

        # Create / refresh the Windows SendTo shortcut for right-click Send To support
        ensure_sendto_shortcut(sendto_token=app_config.sendto_token)
        # [DO NOT remove] - Only log the first few chars as a sanity check
        print(f"🔑 SendTo token: {app_config.sendto_token[:8]}...")

        # Tray manager is ON by default (exe and `python app.py`); pass --no-tray to disable.
        if not args.no_tray:
            ensure_tray_manager()
    else:
        # Full token is printed (not just a prefix): under multi-instance mode it's
        # derived from --port or explicitly supplied, not a secret worth hiding.
        print(f"🔑 SendTo token (multi-instance): {app_config.sendto_token}")

    # Port decision policy:
    # 1) no one uses preferred port -> use it
    # 2) IntelAvatar uses preferred port -> open existing and exit
    # 3) other app uses preferred port -> pick a new free port, persist as machine default, then start
    if args.port is not None:
        preferred_port = args.port
        print(f"ℹ️ Using explicit --port {preferred_port} for this run.")
    else:
        preferred_port = load_persisted_default_port()

    if is_port_in_use(preferred_port):
        # Port is occupied — try to identify whether it's IntelAvatar or another process.
        listener_pid = get_listening_pid_on_port(preferred_port)
        if listener_pid and is_intelavatar_process(listener_pid):
            print(f"✅ IntelAvatar is already running on port {preferred_port} (PID={listener_pid}).")
            existing_url = f'http://127.0.0.1:{preferred_port}'
            _reuse_existing_avatar(existing_url, listener_pid, startup_path)
            sys.exit(0)
        else:
            # Either another process owns the port, or we couldn't determine the owner.
            new_port = find_next_available_port(preferred_port + 1)
            if new_port is None:
                show_port_occupied_alert(preferred_port)
                sys.exit(1)
            will_persist = args.port is None
            show_port_reassigned_alert(preferred_port, new_port, persisted=will_persist)
            if will_persist:
                persist_default_port(new_port)
            port = new_port
    else:
        port = preferred_port
        if args.port is None:
            persist_default_port(port)
    
    # Register this instance so single-instance enforcement works regardless of tray usage
    register_instance(port)
    release_app_start_lock(_lock_port)  # Lock no longer needed — json is written

    print(f"🚀 IntelAvatar v{__version__} starting...")
    print(f"📅 Build: {BUILD_DATE}")
    print(f"🔖 Git: {GIT_HASH} ({GIT_BRANCH})")
    print(f"🌐 Running on port: {port}")
    print()
    
    app, socketio = create_app(port=port if args.allow_multi_instance else None)
    set_up(socketio)  # set_up() already initializes driver_manager; don't re-create it here (was causing double ChromeDriver setup / dir-lock races)

    # =========================================================================
    # Rebuild startup_path using THIS instance's token (app_config.sendto_token).
    # The CLI --sendto-token arg may be from a stale shortcut (previous run),
    # which would cause token validation to fail in open_local_analysis.
    startup_path = _build_startup_path(args.input_paths, default=home_path)
    # =========================================================================
    
    app_config.driver_manager.run_driver(socketio, app, port=port, startup_path=startup_path)
    
