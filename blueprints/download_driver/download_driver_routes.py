import os
import threading
from pathlib import Path

from flask import Blueprint, jsonify, render_template, request, url_for

from configs.global_configs import app_config

from services import download_driver as core
from services.download_driver import ARCHIVE_DRIVER_TYPES, CUSTOMERS, VERSION, ArchiveFields, JobRequest, ValidationError, config, dialogs
from services.download_driver.job_manager import BusyError, JobManager
from services.download_driver.security import Security

DRIVER_TYPES = ["Free", "RLG", "DDD"]
WIN_TYPES = ["WinA", "WinT", "WinU", "WinN", "WinP"]
LINKS = [
    ("Zebra (Full Pacakge)", "https://zebra.intel.com/tracker"),
    ("Latest Nightly Build (Potato Farm)", "https://potatofarm.intel.com/"),
    ("Bluetooth (Driver/Tool Package)",
     "https://ubit-artifactory-ba.intel.com/artifactory/ibt-binaries-ba-local/RELEASE/HOST/"),
]
PUBLIC_ENDPOINTS = ("download_driver.index",)


def default_output_dir():
    downloads = Path.home() / "Downloads"
    return str(downloads if downloads.is_dir() else Path.home())


_output_dir_provider = default_output_dir


def set_output_dir_provider(provider):
    """Let the host app choose where ZIPs are written; provider() returns a folder path."""
    global _output_dir_provider
    _output_dir_provider = provider


def unique_path(path):
    """Never overwrite an existing file: add " (1)", " (2)", ... before the extension."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


class WebState:
    def __init__(self):
        self._output_dir = None
        self.browse_lock = threading.Lock()

    @property
    def output_dir(self):
        # Per-machine env override wins over the host app's choice; looked up late so the host can register first.
        return self._output_dir or os.environ.get("DOWNLOADDRIVER_OUTPUT_DIR") or _output_dir_provider()

    @output_dir.setter
    def output_dir(self, value):
        self._output_dir = value


download_driver_bp = Blueprint("download_driver", __name__, url_prefix="/download_driver")

security = Security()
manager = JobManager()
state = WebState()


@download_driver_bp.before_request
def _guard():
    reason = security.reject_reason(request, require_token=request.endpoint not in PUBLIC_ENDPOINTS)
    if reason:
        return jsonify({"title": "Access denied", "message": reason, "severity": "error"}), 403


def _bad_request(message="Invalid request"):
    return jsonify({"title": "Input Error", "message": message, "severity": "error"}), 400


def _silent_mode_error():
    return jsonify({"title": "Silent Mode", "message": "Desktop windows are disabled in silent mode.",
                    "severity": "error"}), 400


@download_driver_bp.get("/")
def index():
    page_config = {
        "base_url": url_for("download_driver.index"),
        "customers": CUSTOMERS,
        "driver_types": DRIVER_TYPES,
        "win_types": WIN_TYPES,
        "archive_types": list(ARCHIVE_DRIVER_TYPES),
        "inbox_ok": config.ANUBIS_INBOX is not None,
        "output_dir": state.output_dir,
        "links": LINKS,
        "version": VERSION,
    }
    return render_template("download_driver.html", token=security.token, page_config=page_config)


@download_driver_bp.post("/api/browse")
def browse():
    if app_config.silent_mode:
        return _silent_mode_error()
    if not state.browse_lock.acquire(blocking=False):
        return jsonify({"title": "Busy", "message": "A folder picker is already open.", "severity": "warning"}), 409
    try:
        picked = dialogs.pick_folder()
    finally:
        state.browse_lock.release()
    if not picked:
        return jsonify({"cancelled": True})
    return jsonify({"path": os.path.normpath(picked)})


@download_driver_bp.post("/api/archive/recheck")
def archive_recheck():
    """Read the shared config again and check the inbox answers; the page calls this after the user signed in."""
    return jsonify({"inbox_ok": config.inbox_available()})


@download_driver_bp.post("/api/archive/connect")
def archive_connect():
    """Open the archive share in Explorer so Windows asks for credentials; the path never comes from the request."""
    if app_config.silent_mode:
        return _silent_mode_error()
    try:
        dialogs.open_in_explorer(config.ANUBIS_INBOX or config.config_dirs()[0])
    except OSError as e:
        return jsonify({"title": "Archive Share", "message": f"Cannot open the share:\n{e}",
                        "severity": "error"}), 500
    return jsonify({"ok": True})


@download_driver_bp.post("/api/start")
def start():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request()
    driver_type, win_type = data.get("driver_type", ""), data.get("win_type", "")
    customer, ticket, note = data.get("customer", ""), data.get("ticket", ""), data.get("note", "")
    base_path = data.get("base_path", "")
    if not all(isinstance(v, str) for v in (base_path, driver_type, win_type, customer, ticket, note)):
        return _bad_request()

    base_path = base_path.strip().strip('"').strip()  # pasted paths often come quoted
    if base_path and (len(base_path) > 1024 or not os.path.isabs(base_path)):
        return jsonify({
            "title": "Invalid Selection",
            "message": "Path must be a full path, e.g. C:\\builds\\98011 or \\\\server\\share\\98011",
            "severity": "error"}), 400

    archive = ArchiveFields(customer, ticket, note) if data.get("archive") is True else None
    try:
        prepared = core.validate(JobRequest(base_path, driver_type, win_type, archive))
    except ValidationError as e:
        return jsonify({"title": e.title, "message": e.message, "severity": e.severity, "code": e.code}), 400

    output_dir = state.output_dir
    try:
        os.makedirs(output_dir, exist_ok=True)
    except OSError as e:
        return jsonify({"title": "Output Folder", "message": f"Cannot use output folder:\n{e}",
                        "severity": "error"}), 500
    zip_path = unique_path(os.path.join(output_dir, prepared.default_zip_name))
    try:
        job_id = manager.start(prepared, zip_path)
    except BusyError:
        return jsonify({"title": "Busy", "message": "A job is already running.", "severity": "warning"}), 409
    return jsonify({"job_id": job_id, "zip_path": zip_path})


@download_driver_bp.get("/api/status")
def status():
    snap = manager.snapshot()
    zip_path = manager.zip_for(snap.get("job_id", ""))
    if zip_path and os.path.isfile(zip_path):
        snap["has_zip"] = True
    return jsonify(snap)


@download_driver_bp.post("/api/open-folder")
def open_folder():
    """Show the finished ZIP in Explorer, or the output folder when there is none. The path never comes from the request."""
    if app_config.silent_mode:
        return _silent_mode_error()
    zip_path = manager.zip_for(manager.snapshot().get("job_id", ""))
    try:
        if zip_path and os.path.isfile(zip_path):
            dialogs.open_in_explorer(zip_path, select=True)
        else:
            output_dir = state.output_dir
            os.makedirs(output_dir, exist_ok=True)
            dialogs.open_in_explorer(output_dir)
    except OSError as e:
        return jsonify({"title": "Open Folder", "message": f"Cannot open the folder:\n{e}",
                        "severity": "error"}), 500
    return jsonify({"ok": True})
