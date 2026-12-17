import threading
import uuid

from . import core


class BusyError(Exception):
    pass


def _short(path):
    return path if len(path) <= 80 else "..." + path[-77:]


def describe_progress(p):
    """Status-line text for a core.Progress, matching the Tkinter UI."""
    if p.stage == "scan":
        return "Scanning source files..." if p.current == 0 else f"Scanning... {p.current} | {_short(p.path)}"
    if p.stage == "zip":
        if p.current == 0:
            return f"Creating ZIP... 0/{p.total}"
        return f"{p.current}/{p.total} | {_short(p.path)}"
    if p.stage == "archive":
        return f"Queueing {p.archive_kind} archive..."
    return ""


def result_payload(result):
    if result.no_files:
        return {"severity": "error", "title": "No Files", "report": result.report(),
                "message": "No eligible files found.", "zip_path": None}
    return {
        "severity": "warning" if result.needs_attention else "info",
        "title": "Done",
        "report": result.report(),
        "message": "Completed with problems" if result.needs_attention else "Completed",
        "zip_path": result.zip_path,
    }


class JobManager:
    """Runs one core job at a time in a background thread and keeps its progress for polling."""

    def __init__(self, runner=core.run):
        self._runner = runner
        self._lock = threading.Lock()
        self._job = None

    def start(self, prepared, zip_path):
        with self._lock:
            if self._job and self._job["status"] == "running":
                raise BusyError()
            job_id = uuid.uuid4().hex
            self._job = {
                "job_id": job_id, "status": "running", "message": "Starting...",
                "progress": {"stage": "", "current": 0, "total": 0}, "zip_path": zip_path,
            }
        threading.Thread(target=self._run, args=(job_id, prepared, zip_path), daemon=True).start()
        return job_id

    def _update(self, job_id, **fields):
        with self._lock:
            if self._job and self._job["job_id"] == job_id:
                self._job.update(fields)

    def _run(self, job_id, prepared, zip_path):
        def on_progress(p):
            self._update(
                job_id, message=describe_progress(p),
                progress={"stage": p.stage, "current": p.current, "total": p.total})

        try:
            result = self._runner(prepared, zip_path, on_progress)
        except Exception as e:
            self._update(job_id, status="failed", message=f"Failed: {e}", severity="error", title="Error",
                         report=f"An error occurred during compression:\n{e}")
            return
        self._update(job_id, status="done", **result_payload(result))

    def snapshot(self):
        with self._lock:
            return dict(self._job) if self._job else {"status": "idle"}

    def zip_for(self, job_id):
        """Path of the finished ZIP for job_id, or None."""
        with self._lock:
            job = self._job
            if job and job["job_id"] == job_id and job["status"] == "done" and job.get("zip_path"):
                return job["zip_path"]
        return None
