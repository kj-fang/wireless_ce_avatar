import os

from services import anubis_share

from . import archive, compression, config
from .models import ArchiveFields, JobRequest, JobResult, PreparedJob, Progress, ValidationError


def construct_target_path(base_path, driver_type, win_type):
    try:
        sub_path = config.TARGET_SUBPATHS[driver_type][win_type]
    except KeyError as exc:
        raise ValueError(f"Unsupported combination: {driver_type} / {win_type}") from exc

    return os.path.join(base_path, sub_path)


def default_zip_name(base_path, driver_type, win_type):
    last_folder_name = os.path.basename(os.path.normpath(base_path))
    return f"{last_folder_name}_ENG_{driver_type}_{win_type}.zip"


def validate(request: JobRequest) -> PreparedJob:
    """Check the request and resolve it to a PreparedJob; raises ValidationError with a UI-ready title/message."""
    base_path, driver_type, win_type = request.base_path, request.driver_type, request.win_type
    if not base_path or not driver_type or not win_type:
        raise ValidationError("Input Error", "Please ensure all options are selected", "warning")
    # DDD package does not support WinP.
    if driver_type == 'DDD' and win_type == 'WinP':
        raise ValidationError(
            "Unsupported Option", "DDD does not support WinP. Please choose another Windows type.", "warning")

    try:
        target_path = construct_target_path(base_path, driver_type, win_type)
    except ValueError as e:
        raise ValidationError("Invalid Selection", str(e)) from e

    if not os.path.isdir(target_path):
        raise ValidationError("Missing Folder", f"Target folder does not exist:\n{target_path}")

    zip_name = default_zip_name(base_path, driver_type, win_type)
    if request.archive is None or driver_type not in config.ARCHIVE_DRIVER_TYPES:
        return PreparedJob(target_path=target_path, default_zip_name=zip_name)
    return _prepare_archive(request.archive, driver_type, win_type, target_path, zip_name)


def _prepare_archive(archive_input: ArchiveFields, driver_type, win_type, target_path, zip_name) -> PreparedJob:
    label = "PDB Archive" if driver_type == "Free" else "DDDPlayer Archive"
    fields = {
        "customer": archive_input.customer.strip(),
        "ticket": archive_input.ticket.strip(),
        "note": archive_input.note.strip(),
    }
    error = archive.validate_archive_fields(fields)
    if error:
        raise ValidationError(label, error, "warning")
    inbox = config.ANUBIS_INBOX
    if inbox is None:
        raise ValidationError(
            label, "Archive inbox location is unknown (shared config unreachable). Cannot archive right now.",
            code="inbox_unknown")
    if not os.path.isdir(inbox) and not (anubis_share.connect() and os.path.isdir(inbox)):
        raise ValidationError(label, f"Archive inbox is not reachable:\n{inbox}", code="inbox_unreachable")

    if driver_type != "DDD":
        ticket = {
            "target_path": os.path.abspath(target_path),
            "build_version": os.path.splitext(zip_name)[0],
            **fields,
        }
        return PreparedJob(target_path, zip_name, archive_kind="PDB", archive_ticket=ticket)

    # Anubis keys the DDDPlayer archive by the Jenkins build ID DDDPlayer.exe
    # itself was built from (read from its own PDB debug path), not by any
    # name from the local folder - see find_dddplayer_build_id().
    #
    # Search from the arch subfolder (DDD_ARCH_SUBFOLDER), not target_path
    # itself: ddd_free_logs\WINx denies List Folder Contents on some builds
    # even though the arch subfolder one level down is listable (confirmed
    # empirically - the customer ZIP is unaffected, it still walks the
    # whole WINx folder as before).
    ddd_search_path = os.path.join(target_path, config.DDD_ARCH_SUBFOLDER[win_type])
    try:
        dddplayer_path, build_id = archive.find_dddplayer_build_id(ddd_search_path)
    except ValueError as e:
        raise ValidationError(label, str(e)) from e
    if not build_id:
        if dddplayer_path:
            raise ValidationError(
                label,
                f"Found {config.DDDPLAYER_FILENAME} but could not read a Jenkins build ID from it:\n{dddplayer_path}",
            )
        raise ValidationError(
            label,
            f"Could not find {config.DDDPLAYER_FILENAME} with a readable build ID under:\n{ddd_search_path}",
        )
    ticket = {
        "target_path": os.path.abspath(ddd_search_path),
        "build_version": f"{build_id}_{win_type}",  # WinA/WinT players share a file name; Anubis tells them apart by version
        "artifact_type": "exe",
        "product": config.DDDPLAYER_PRODUCT,
        **fields,
    }
    # Staged into the job zip so the worker needs no build-server access of its own (some
    # folders, e.g. ddd_free_logs\WINx, deny the worker's service account).
    return PreparedJob(
        target_path, zip_name, archive_kind="DDDPlayer", archive_ticket=ticket,
        staged_files=[(dddplayer_path, config.DDDPLAYER_FILENAME)],
    )


def _safe_notifier(callback):
    def notify(event):
        if callback is None:
            return
        try:
            callback(event)
        except Exception:
            pass  # a display failure must not turn a finished job into a failed one
    return notify


def run(job: PreparedJob, zip_path, on_progress=None) -> JobResult:
    """Scan, build the customer ZIP at zip_path, then queue the archive job if one was requested.

    Raises on scan/ZIP failure; archive problems are reported in the JobResult instead."""
    notify = _safe_notifier(on_progress)

    notify(Progress("scan"))
    eligible_files, pdb_files, scan_errors = compression.scan_files(
        job.target_path, lambda n, path: notify(Progress("scan", n, 0, path)))

    total_files = len(eligible_files)
    if total_files == 0:
        return JobResult(None, 0, True, False, "", scan_errors)

    notify(Progress("zip", 0, total_files))
    zip_path = compression.write_zip(
        eligible_files, job.target_path, zip_path,
        lambda idx, path: notify(Progress("zip", idx, total_files, path)))

    archive_failed = False
    if job.archive_kind is None:
        summary = "Archive: not requested"
    else:
        kind = job.archive_kind
        staged_files = job.staged_files or pdb_files
        notify(Progress("archive", archive_kind=kind))
        if job.staged_files is None and scan_errors:
            # An incomplete scan would publish a partial PDB set under a complete-looking build.
            archive_failed = True
            summary = f"{kind} archive: NOT queued (scan was incomplete, see warning below)"
        elif not staged_files:
            archive_failed = True
            summary = f"{kind} archive: FAILED to queue (no .pdb files found under {job.target_path})"
        else:
            try:
                summary = f"{kind} archive: queued ({archive.queue_pdb_archive(job.archive_ticket, staged_files)})"
            except OSError as e:
                archive_failed = True
                summary = f"{kind} archive: FAILED to queue ({e})"
    return JobResult(zip_path, total_files, False, archive_failed, summary, scan_errors)
