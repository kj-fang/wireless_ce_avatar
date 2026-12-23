import os
import zipfile

from . import config


def scan_files(target_path, on_file=None):
    """Walk target_path. Returns (eligible_files, pdb_files, scan_errors).

    pdb_files are (source_path, relative_path) pairs; .pdb and .exe never go into the customer ZIP.
    scan_errors lists folders os.walk could not read."""
    eligible_files = []
    pdb_files = []
    scan_errors = []
    scanned = 0
    for walk_root, _, files in os.walk(target_path, onerror=lambda e: scan_errors.append(str(getattr(e, "filename", e)))):
        for file in files:
            scanned += 1
            file_path = os.path.join(walk_root, file)
            if file.lower().endswith('.pdb'):
                pdb_files.append((file_path, os.path.relpath(file_path, target_path)))
            elif not file.lower().endswith('.exe'):
                eligible_files.append(file_path)
            if on_file:
                on_file(scanned, file_path)
    return eligible_files, pdb_files, scan_errors


def _publish(tmp_path, dest):
    """Move tmp_path to dest without replacing a file that appeared meanwhile; on a clash use " (1)", " (2)", ..."""
    stem, ext = os.path.splitext(dest)
    candidate, n = dest, 0
    while True:
        try:
            os.rename(tmp_path, candidate)  # unlike os.replace, fails if candidate exists
            return candidate
        except FileExistsError:
            n += 1
            candidate = f"{stem} ({n}){ext}"


def write_zip(files, target_path, zip_path, on_file=None):
    """Write files into zip_path via a temp name, so a failure never leaves a truncated .zip.

    Returns the path actually written: zip_path, or a numbered name if that file appeared meanwhile."""
    tmp_zip = zip_path + ".tmp"
    try:
        with zipfile.ZipFile(tmp_zip, 'w', zipfile.ZIP_DEFLATED, compresslevel=config.ZIP_COMPRESSLEVEL) as zipf:
            for idx, file_path in enumerate(files, start=1):
                zipf.write(file_path, os.path.relpath(file_path, target_path))
                if on_file:
                    on_file(idx, file_path)
        return _publish(tmp_zip, zip_path)
    except BaseException:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        raise
