"""
What a caller hands in as "the Sleep Study report", resolved to the report
file itself and the folder its driver logs are looked for in. One resolver
for the NW page, its API (which other tools, e.g. an MCP server, call) and
the command line, so all three accept and refuse the same inputs:

  - a Sleep Study report, .html (powercfg /sleepstudy) or .xml (/xml, what
    MCS Analyzer generates): driver logs are looked for in its folder;
  - a .zip or .7z: extracted beside it, and looked into;
  - a folder: looked into.

A file is a Sleep Study report by its content, never its extension: the HTML
embeds LocalSprData (or, from Windows 10 up to about 20H2, is the static page
sleepstudy_legacy reads), the XML's root is <SleepStudy>. No report found is an
error (E_NO_SLEEPSTUDY_REPORT), and so is more than one (
E_MULTIPLE_SLEEPSTUDY_REPORTS, with the candidates, for the caller to name
one). No driver log beside the report is not an error: the report can be
analysed alone, so it is only flagged (missing_driver_log).

Standard library only. A .7z is opened by Windows' built-in tar.exe.
"""
from __future__ import annotations

import fnmatch
import hashlib
import ntpath
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import PurePosixPath

# Driver logs the analysis reads, by file name (lower case). A WiFiLog may
# carry a label in front of its name (HrP1_WiFiLog--...).
DRIVER_LOG_PATTERNS = ("wifilog*.log", "*wifilog--*.log", "wifidriver*.etl", "wifidriver*.etl.*",
                       "wifidriver*.log", "*.hci.txt")
# An archive larger than this, extracted, is refused (a capture runs to a few GB).
MAX_EXTRACT_BYTES = 8 * 1024 ** 3
MAX_EXTRACT_FILES = 50_000
EXTRACT_MARK = ".sleepstudy_extracted"
_REPORT_SUFFIXES = (".html", ".htm", ".xml")
_HTML_MARK = b"LocalSprData"


class InputError(Exception):
    """A report input the analysis cannot use; `code` for programs."""

    def __init__(self, code: str, message: str, candidates: list | None = None):
        super().__init__(message)
        self.code, self.message, self.candidates = code, message, candidates or []

    def to_dict(self) -> dict:
        return {"success": False, "code": self.code, "error": self.message,
                "candidates": self.candidates}


def report_kind(path: str) -> str:
    """"html" or "xml" when `path` is a Sleep Study report, else ""."""
    if not path.lower().endswith(_REPORT_SUFFIXES) or not os.path.isfile(path):
        return ""
    from services.sleepstudy_xml import is_sleepstudy_xml
    if is_sleepstudy_xml(path):
        return "xml"
    # The HTML report is one large page whose data sits in a script; the
    # marker can be anywhere in it, so it is read in overlapping chunks.
    try:
        with open(path, "rb") as fh:
            tail = b""
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                if _HTML_MARK in tail + chunk:
                    return "html"
                tail = chunk[-len(_HTML_MARK):]
    except OSError:
        return ""
    # No data object: the older report, rendered as static tables.
    from services.sleepstudy_legacy import is_legacy_report
    return "html" if is_legacy_report(path) else ""


def _long_path(path: str) -> str:
    """`path` in the form Windows accepts beyond 260 characters (WRT captures
    nest long names)."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC" + path[1:] if path.startswith("\\\\") else "\\\\?\\" + path


def extract_zip(path: str) -> str:
    """Extract `path` beside it into <name>_extracted and return that folder.
    An extraction of the same zip (same size and time) is reused. Entries
    that would land outside the folder are refused, as is a zip that
    extracts to more than MAX_EXTRACT_BYTES."""
    dest = os.path.join(os.path.dirname(os.path.abspath(path)),
                        os.path.splitext(os.path.basename(path))[0] + "_extracted")
    stat = os.stat(path)
    stamp = f"{stat.st_size}:{int(stat.st_mtime)}"
    mark = os.path.join(dest, EXTRACT_MARK)
    try:
        with open(mark, encoding="utf-8") as fh:
            if fh.read().strip() == stamp:
                return dest
    except OSError:
        pass
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_EXTRACT_FILES:
                raise InputError("E_ZIP_TOO_LARGE", f"{os.path.basename(path)} holds {len(infos)} files "
                                 f"(at most {MAX_EXTRACT_FILES} are extracted)")
            total = sum(i.file_size for i in infos)
            if total > MAX_EXTRACT_BYTES:
                raise InputError("E_ZIP_TOO_LARGE", f"{os.path.basename(path)} extracts to "
                                 f"{total / 1024 ** 3:.1f} GB (at most {MAX_EXTRACT_BYTES / 1024 ** 3:.0f} GB)")
            root = os.path.realpath(dest)
            for info in infos:
                target = os.path.realpath(os.path.join(dest, info.filename))
                if os.path.commonpath([root, target]) != root:
                    raise InputError("E_ZIP_UNSAFE",
                                     f"{os.path.basename(path)}: entry {info.filename!r} points outside "
                                     "the extraction folder; not extracted")
            os.makedirs(dest, exist_ok=True)
            zf.extractall(_long_path(dest))
    except zipfile.BadZipFile as exc:
        raise InputError("E_ZIP_UNREADABLE", f"{os.path.basename(path)} is not a readable zip: {exc}")
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(stamp)
    return dest


def extract_7z(path: str) -> str:
    """Extract a .7z with Windows tar.exe, after checking its entries.

    The archive is unpacked into a new staging folder so an interrupted run
    cannot be mistaken for a complete one; when two runs extract the same
    archive at once, the first one to finish is used by both. Links and paths
    outside the folder are refused; the same file-count and size limits as ZIP
    apply.
    """
    system_root = os.environ.get("SystemRoot", "")
    windows_tar = os.path.join(system_root, "System32", "tar.exe") if system_root else ""
    tar = next((p for p in (windows_tar, shutil.which("bsdtar"), shutil.which("tar"))
                if p and os.path.isfile(p)), None)
    if not tar:
        raise InputError("E_7Z_UNAVAILABLE", ".7z extraction needs Windows tar.exe. "
                         "Extract the archive first or provide a .zip file.")

    def run_tar(*args: str, timeout: int = 120) -> str:
        try:
            result = subprocess.run([tar, *args], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InputError("E_7Z_UNREADABLE", f"Could not open {os.path.basename(path)} as .7z: "
                             f"{exc}. Extract it first or provide a .zip file.") from exc
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()[:300]
            raise InputError("E_7Z_UNREADABLE", f"Could not open {os.path.basename(path)} as .7z"
                             f" ({detail or 'tar failed'}). Extract it first or provide a .zip file.")
        return result.stdout

    names = run_tar("-tf", path).splitlines()
    verbose = run_tar("-tvf", path).splitlines()
    if len(names) != len(verbose):
        raise InputError("E_7Z_UNREADABLE", f"Could not read the entries in {os.path.basename(path)}. "
                         "Extract it first or provide a .zip file.")
    if len(names) > MAX_EXTRACT_FILES:
        raise InputError("E_7Z_TOO_LARGE", f"{os.path.basename(path)} holds {len(names)} entries "
                         f"(at most {MAX_EXTRACT_FILES} are extracted)")

    total = 0
    for name, detail in zip(names, verbose):
        parts = detail.split(maxsplit=5)
        if len(parts) < 6 or parts[0][0] not in ("-", "d") or not parts[4].isdigit():
            raise InputError("E_7Z_UNSAFE", f"{os.path.basename(path)} contains an unsupported entry. "
                             "Extract it first or provide a .zip file.")
        total += int(parts[4])
        normalized = name.replace("\\", "/")
        components = [part for part in PurePosixPath(normalized).parts if part != "."]
        if (not normalized or normalized.startswith("/") or ntpath.splitdrive(normalized)[0]
                or ".." in components or any(":" in part for part in components)
                or any(ord(char) < 32 or char == "\ufffd" for char in normalized)):
            raise InputError("E_7Z_UNSAFE", f"{os.path.basename(path)}: entry {name!r} has an "
                             "unsafe path; not extracted")
    if total > MAX_EXTRACT_BYTES:
        raise InputError("E_7Z_TOO_LARGE", f"{os.path.basename(path)} extracts to "
                         f"{total / 1024 ** 3:.1f} GB (at most {MAX_EXTRACT_BYTES / 1024 ** 3:.0f} GB)")

    parent = os.path.dirname(os.path.abspath(path))
    stat = os.stat(path)
    stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    digest = hashlib.sha256(f"{os.path.abspath(path)}:{stamp}".encode()).hexdigest()[:12]
    dest = os.path.join(parent, f"{os.path.splitext(os.path.basename(path))[0]}_extracted_7z_{digest}")

    def extracted() -> bool:
        """Whether `dest` holds this archive, completely extracted."""
        try:
            with open(os.path.join(dest, EXTRACT_MARK), encoding="utf-8") as fh:
                return fh.read().strip() == stamp
        except OSError:
            return False

    # `dest` only ever appears complete (renamed from a staging folder), so it is
    # checked after it is seen: another run may be putting it there right now.
    if os.path.exists(dest):
        if extracted():
            return dest
        raise InputError("E_7Z_UNREADABLE", f"Extraction folder already exists but is incomplete: {dest}")

    stage = tempfile.mkdtemp(prefix=".sleepstudy_7z_", dir=parent)
    try:
        run_tar("-xf", path, "-C", stage, timeout=600)
        actual_bytes = actual_files = 0
        for root, dirs, files in os.walk(_long_path(stage), followlinks=False):
            for name in dirs + files:
                entry = os.path.join(root, name)
                if os.path.islink(entry):
                    raise InputError("E_7Z_UNSAFE", f"{os.path.basename(path)} contains a link; not extracted")
            for name in files:
                actual_files += 1
                actual_bytes += os.path.getsize(os.path.join(root, name))
            if actual_files > MAX_EXTRACT_FILES or actual_bytes > MAX_EXTRACT_BYTES:
                raise InputError("E_7Z_TOO_LARGE", f"{os.path.basename(path)} exceeds the extraction limits")
        with open(os.path.join(stage, EXTRACT_MARK), "w", encoding="utf-8") as fh:
            fh.write(stamp)
        for attempt in range(6):
            try:
                os.replace(_long_path(stage), _long_path(dest))
                break
            except OSError as exc:
                if extracted():          # another run finished first: use its copy
                    break
                # Windows may hold a new folder for a moment (PermissionError).
                if attempt == 5 or not isinstance(exc, PermissionError):
                    raise InputError("E_7Z_UNREADABLE", f"Could not finish extracting "
                                     f"{os.path.basename(path)}: {exc}") from exc
                time.sleep(0.2 * 2 ** attempt)
    finally:
        if os.path.exists(stage):
            shutil.rmtree(_long_path(stage), ignore_errors=True)
    return dest


def extract_archive(path: str) -> str:
    """Extract a supported report or driver-log archive."""
    if path.lower().endswith(".zip"):
        folder = extract_zip(path)
    elif path.lower().endswith(".7z"):
        folder = extract_7z(path)
    else:
        raise InputError("E_ARCHIVE_UNSUPPORTED", f"Unsupported archive: {os.path.basename(path)}. "
                         "Provide a .zip or .7z file, or extract it first.")
    # Past Windows' path limit a file extracts but cannot be opened by its
    # normal path: say so, rather than report that it is missing.
    root = _long_path(folder)
    for current, _dirs, files in os.walk(root):
        for name in files:
            low = name.lower()
            if not (low.endswith(_REPORT_SUFFIXES)
                    or any(fnmatch.fnmatch(low, pattern) for pattern in DRIVER_LOG_PATTERNS)):
                continue
            if not os.path.exists(os.path.join(folder, os.path.relpath(os.path.join(current, name), root))):
                raise InputError("E_PATH_TOO_LONG", f"{os.path.basename(path)}: the extracted path of {name} is "
                                 "too long for Windows. Move the archive to a shorter folder, e.g. C:\\temp.")
    return folder


def find_reports(folder: str) -> list[str]:
    """Every Sleep Study report under `folder`, by content."""
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in sorted(files):
            path = os.path.join(root, name)
            if report_kind(path):
                found.append(path)
    return found


def find_driver_logs(folder: str, limit: int = 20) -> list[str]:
    """Up to `limit` driver logs under `folder`, by file name."""
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in sorted(files):
            low = name.lower()
            if any(fnmatch.fnmatch(low, pattern) for pattern in DRIVER_LOG_PATTERNS):
                found.append(os.path.join(root, name))
                if len(found) >= limit:
                    return found
    return found


def resolve(path: str) -> dict:
    """
    The report and the driver-log folder for what a caller gave:
      report        the Sleep Study report file
      kind          "html" or "xml"
      search_root   where its driver logs are looked for (the report's folder,
                    or the zip's / folder's root)
      extracted_to  the folder an archive was extracted into ("" otherwise)
      driver_logs   driver logs found under search_root (at most 20)
      missing_driver_log  True when there is none
    Raises InputError.
    """
    path = (path or "").strip().strip('"')
    if not path:
        raise InputError("E_NO_SLEEPSTUDY_REPORT", "no Sleep Study report given (.html, .xml, .zip, .7z or a folder)")
    if not os.path.exists(path):
        raise InputError("E_NO_SLEEPSTUDY_REPORT", f"not found: {path}")
    path = os.path.abspath(path)
    extracted = ""
    if os.path.isfile(path) and path.lower().endswith((".zip", ".7z")):
        extracted = folder = extract_archive(path)
    elif os.path.isdir(path):
        folder = path
    else:
        kind = report_kind(path)
        if not kind:
            if os.path.splitext(path)[1].lower() in (".rar", ".tar", ".gz"):
                raise InputError("E_ARCHIVE_UNSUPPORTED", f"Unsupported archive: {os.path.basename(path)}. "
                                 "Provide a .zip or .7z file, or extract it first.")
            raise InputError("E_NO_SLEEPSTUDY_REPORT",
                             f"{os.path.basename(path)} is not a Sleep Study report: give the HTML "
                             "(powercfg /sleepstudy) or XML (/xml) report, or a .zip, .7z or folder holding one")
        root = os.path.dirname(path)
        logs = find_driver_logs(root)
        return {"report": path, "kind": kind, "search_root": root, "extracted_to": "",
                "driver_logs": logs, "missing_driver_log": not logs}
    reports = find_reports(folder)
    where = os.path.basename(path)
    if not reports:
        raise InputError("E_NO_SLEEPSTUDY_REPORT",
                         f"{where} holds no Sleep Study report (no powercfg /sleepstudy HTML, no "
                         "XML <SleepStudy>)")
    if len(reports) > 1:
        raise InputError("E_MULTIPLE_SLEEPSTUDY_REPORTS",
                         f"{where} holds {len(reports)} Sleep Study reports; name the one to analyse",
                         candidates=reports)
    logs = find_driver_logs(folder)
    return {"report": reports[0], "kind": report_kind(reports[0]), "search_root": folder,
            "extracted_to": extracted, "driver_logs": logs, "missing_driver_log": not logs}
