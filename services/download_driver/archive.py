import getpass
import json
import os
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from . import config


def find_dddplayer_build_id(target_path):
    """Locate DDDPlayer.exe under target_path and read the Jenkins build ID it was
    built from, straight out of its own embedded PDB debug path. Returns
    (exe_path, build_id); (exe_path, None) if DDDPlayer.exe was found but no build ID
    could be read from it; (None, None) if no DDDPlayer.exe exists. Raises ValueError
    if copies disagree on the build ID."""
    try:
        candidates = sorted(Path(target_path).rglob(config.DDDPLAYER_FILENAME))
    except OSError:
        return None, None
    found = {}
    first_readable = None
    for candidate in candidates:
        try:
            data = candidate.read_bytes()
        except OSError:
            continue
        first_readable = first_readable or str(candidate)
        match = config.JENKINS_BUILD_ID_RE.search(data)
        if match:
            found.setdefault(match.group(1).decode("ascii"), str(candidate))
    if len(found) > 1:
        details = "\n".join(f"{bid}: {path}" for bid, path in found.items())
        raise ValueError(f"Multiple {config.DDDPLAYER_FILENAME} copies with different build IDs:\n{details}")
    if found:
        build_id, path = next(iter(found.items()))
        return path, build_id
    return first_readable, None


def validate_archive_fields(fields):
    """Return an error message, or None if the fields are safe for a SymStore comment."""
    if not fields["customer"]:
        return "Customer is required when archiving PDBs."
    for name, value in fields.items():
        if len(value) > config.FIELD_LIMITS[name]:
            return f"{name.capitalize()} must be at most {config.FIELD_LIMITS[name]} characters."
        if any(not 32 <= ord(ch) < 127 or ch in ',"' for ch in value):
            return f"{name.capitalize()} may only use English letters, digits and symbols (no comma or double quote)."
    return None


def queue_pdb_archive(request, staged_files):
    """Drop a job into the Anubis inbox; the archive server publishes it later. Returns the job name.

    staged_files: list of (source_path, arcname). The ticket and copies of these files
    are packaged into a single .zip, so the archive worker publishes them WITHOUT ever
    touching the original build-server path - only this client session (which already
    has access) needs the build server. One zip = one atomic rename, so a job is either
    fully there or not there at all; there is no "ticket written but files still
    copying" half-state to worry about."""
    now = datetime.now()
    job = {**request, "requested_by": getpass.getuser(), "requested_at": now.isoformat(timespec="seconds")}
    name = f"{now:%Y%m%d-%H%M%S}_{uuid.uuid4().hex[:8]}"

    tmp_path = os.path.join(config.ANUBIS_INBOX, name + ".zip.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=config.ZIP_COMPRESSLEVEL) as zf:
            zf.writestr("ticket.json", json.dumps(job, indent=2))
            for source_path, arcname in staged_files:
                zf.write(source_path, arcname=arcname)
        # Rename last so the queue runner never sees a half-written zip.
        os.replace(tmp_path, os.path.join(config.ANUBIS_INBOX, name + ".zip"))
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return name + ".zip"
