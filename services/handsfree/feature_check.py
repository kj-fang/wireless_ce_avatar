"""
Software feature check: an IPS case that asks for a settings check, not for
a debug.

A customer files a case titled "Software feature check" (or "... review")
and attaches one Wi-Fi log that includes a driver load. The background scan
picks the case up like any other, and this branch answers it: download,
extract, find the capture that recorded a driver load, decode it, and let
the check tool read the BIOS settings out of it. No LLM takes part, no
issue time is needed, and the IPS subcategory does not matter.

The check tool (rules, parser, texts) is NOT in this repository. It is a
separate private project, looked for at INTELAVATAR_OEM_PRECHECK_DIR or in
the folder "oem_config_precheck" next to this one. Only the PC that runs
the analysis needs it. Where it is missing, a case with such a title goes
through the normal pipeline. Keep rules and customer data out of this file.

The outcome is always ONE draft of mode "feature_check" in the review queue.
That mode is not one of the orchestrator's _CHECKLIST_MODES, so the
auto_post_first_response option never posts it: a person approves every
reply.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Optional

MODE = "feature_check"
TOOL_DIR_ENV = "INTELAVATAR_OEM_PRECHECK_DIR"
TOOL_FOLDER = "oem_config_precheck"
_PACKAGE = "oem_precheck"
_INTERFACE = 1

# "review" or "feature" alone is not enough: most IPS titles with "review"
# are layout and schematic reviews.
_TITLE_RE = re.compile(
    r"(?<![a-z])(?:software|sw)[\s_\-\[\]]+features?[\s_\-\[\]]+(?:check|review)(?:s|ing)?(?![a-z])",
    re.IGNORECASE)

MAX_ARCHIVES = 3    # newest first, until one holds a Wi-Fi driver trace
MAX_DECODES = 3     # captures decoded until one gives a full result

_load_lock = threading.Lock()


def is_feature_check(subject: str) -> bool:
    return bool(_TITLE_RE.search(unicodedata.normalize("NFKC", str(subject or ""))))


# ---------------------------------------------------------------------------
# the check tool
# ---------------------------------------------------------------------------
def tool_dir() -> Optional[Path]:
    """The tool's folder, or None when this PC does not have it. The place is
    this PC's own (environment or a fixed neighbour folder), never a value
    from the shared config: code is loaded from there."""
    override = os.environ.get(TOOL_DIR_ENV, "").strip()
    base = Path(override) if override else Path(__file__).resolve().parents[3] / TOOL_FOLDER
    return base if (base / _PACKAGE / "case_check.py").is_file() else None


def load_tool(base: Path):
    """The tool's case_check module. Registered under its package name
    without touching sys.path, so its "tools" and "tests" folders can never
    shadow this app's."""
    with _load_lock:
        root = (base / _PACKAGE).resolve()
        pkg = sys.modules.get(_PACKAGE)
        if pkg is None or Path(pkg.__file__).resolve().parent != root:
            for name in [n for n in sys.modules if n == _PACKAGE or n.startswith(_PACKAGE + ".")]:
                del sys.modules[name]
            spec = importlib.util.spec_from_file_location(
                _PACKAGE, root / "__init__.py", submodule_search_locations=[str(root)])
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[_PACKAGE] = pkg
            spec.loader.exec_module(pkg)
        tool = importlib.import_module(_PACKAGE + ".case_check")
    if getattr(tool, "INTERFACE", None) != _INTERFACE:
        raise RuntimeError(f"the check tool has interface {getattr(tool, 'INTERFACE', None)}, "
                           f"this Beacon needs {_INTERFACE}: update both")
    return tool


def tool_version(base: Path) -> str:
    """The tool's git commit, "" when it cannot be read."""
    try:
        out = subprocess.run(["git", "-C", str(base), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------
def _archives_newest_first(attachment_list) -> list:
    from .runner import _ARCHIVE_EXTS, _parse_attachment_timestamp
    rows = []
    for pos, item in enumerate(attachment_list or []):
        if not item or not str(item[0]).lower().endswith(_ARCHIVE_EXTS):
            continue
        meta = item[2] if len(item) > 2 else None
        stamp = _parse_attachment_timestamp(meta[0] if meta else "")
        rows.append((stamp is not None, stamp, -pos, item))
    dated = sorted((r for r in rows if r[0]), key=lambda r: (r[1], r[2]), reverse=True)
    return [r[3] for r in dated + [r for r in rows if not r[0]]]


def _captures_newest_first(paths) -> list:
    from .runner import _ETL_FILE_RE, _folder_timestamp
    etls = [p for p in dict.fromkeys(str(p) for p in paths or []) if _ETL_FILE_RE.search(p)]

    def _key(p):
        ts = _folder_timestamp(p)
        return (ts is not None, ts.timestamp() if ts else 0, p)
    return sorted(etls, key=_key, reverse=True)


def _answered_before(case_nbr: str, attachment_list) -> bool:
    """The case's last draft was already a feature check, and no archive came
    in since: a new customer comment then needs a person, not the same reply
    again."""
    from .queue import open_store
    from .runner import _has_new_archive_since_last_analysis
    store = open_store()
    draft_id = store.ledger_entry(case_nbr).get("draft_id")
    last = store.get(draft_id) if draft_id else None
    return bool(last and last.get("mode") == MODE
                and not _has_new_archive_since_last_analysis(case_nbr, attachment_list, {}))


def _download(runner, item, case_ctx) -> Optional[list]:
    from utils.attachment_download import run_dload_threads
    for attempt in (1, 2):
        try:
            got = list(run_dload_threads([item], case_ctx.case_download_dir, socketio=None))
            if got:
                return got[0]
        except Exception as e:
            runner.progress("download", f"attempt {attempt} failed: {type(e).__name__}: {e}")
    return None


def run(runner, analysis, case_ctx, base: Path, trigger_update: str = "") -> None:
    """Fills `analysis` (mode, feature_check, log_path). Never raises for a
    problem with the case or its log: the draft says what happened.

    feature_check["status"]:
      checked / partial      the tool's result is in the draft
      no_archive / unreadable / no_wifi_log / no_driver_load
                             the draft asks the customer for a (new) log
      no_new_log / failed    a note for the reviewer only
    """
    analysis.mode = MODE
    analysis.request_type = ""          # nothing was classified
    fc = analysis.feature_check = {"status": "failed", "reason": "", "tool_version": tool_version(base),
                                   "skipped_archives": [], "captures": [], "result": {}}

    def finish(status: str, reason: str = "") -> None:
        fc.update(status=status, reason=reason)
        analysis.ok = status in ("checked", "partial")
        analysis.error = reason
        runner.progress(MODE, status + (f": {reason}" if reason else ""))

    if trigger_update and _answered_before(analysis.case_nbr, case_ctx.attachment_list):
        return finish("no_new_log", "the customer wrote a new comment, but uploaded no new log "
                                    "since the last feature check")

    tool = None
    with runner._stage(analysis, "load_check_tool"):
        tool = load_tool(base)
    if tool is None:
        return finish("failed", "the check tool could not be loaded: " + analysis.stages[-1].detail)

    archives = _archives_newest_first(case_ctx.attachment_list)
    if not archives:
        return finish("no_archive", "no .zip/.rar/.7z is attached to the case")

    captures: list = []
    unreadable = False
    for item in archives[:MAX_ARCHIVES]:
        name = str(item[0])
        got = None
        with runner._stage(analysis, "download"):
            got = _download(runner, item, case_ctx)
        if not got:
            unreadable = True
            fc["skipped_archives"].append(f"{name}: download failed twice")
            continue
        extracted = None
        with runner._stage(analysis, "decompose"):
            from utils.attachment_decompose import process_single_zip
            extracted = process_single_zip(got[0], case_ctx.case_download_dir, got[2])
        if extracted is None:
            unreadable = True
            fc["skipped_archives"].append(f"{name}: could not be extracted "
                                          f"({analysis.stages[-1].detail[:160]})")
            continue
        captures = _captures_newest_first(list(extracted[0] or []) + list(extracted[1] or []))
        if captures:
            analysis.chosen_attachment = name
            break
        fc["skipped_archives"].append(f"{name}: no Wi-Fi driver trace inside")
    if not captures:
        if unreadable:
            return finish("unreadable", "; ".join(fc["skipped_archives"]))
        return finish("no_wifi_log", "; ".join(fc["skipped_archives"]))

    # Decoding takes minutes, reading the raw trace takes seconds: only the
    # captures that recorded a driver load are decoded. With none, the newest
    # one is decoded all the same, so "no driver load" is never claimed from
    # the raw trace alone.
    loads: list = []
    with runner._stage(analysis, "pick_etl"):
        for p in captures:
            if tool.has_driver_load(p):
                loads.append(p)
        runner.progress("pick_etl", f"{len(loads)} of {len(captures)} trace file(s) include a driver load")
    best, best_etl, decode_errors = None, "", []
    for etl in (loads or captures[:1])[:MAX_DECODES]:
        res = None
        log = etl + ".log"
        with runner._stage(analysis, "decode_etl"):
            if os.path.exists(log):
                runner.progress("decode_etl", f"reusing the decoded log {os.path.basename(log)}")
            else:
                runner._decode_etl(etl)
            if not os.path.exists(log):
                raise RuntimeError(f"the decoder did not produce {os.path.basename(log)}")
        if not analysis.stages[-1].ok:
            decode_errors.append(analysis.stages[-1].detail[:300])
            fc["captures"].append({"capture": _short(etl), "status": "decode failed"})
            continue
        with runner._stage(analysis, MODE):
            res = tool.check_log(log)
        if res is None:
            decode_errors.append(analysis.stages[-1].detail[:300])
            fc["captures"].append({"capture": _short(etl), "status": "check failed"})
            continue
        fc["captures"].append({"capture": _short(etl), "status": res["status"]})
        if best is None or (best["status"], res["status"]) in (
                ("no_driver_load", "partial"), ("no_driver_load", "checked"), ("partial", "checked")):
            best, best_etl = res, etl
        if res["status"] == "checked":
            break
    if best is None:
        return finish("failed", "no capture could be decoded and checked: " + " | ".join(decode_errors))
    if best["status"] == "no_driver_load" and decode_errors:
        # A capture that should hold the load was not read: do not blame the log.
        return finish("failed", "the capture with the driver load could not be read: "
                                + " | ".join(decode_errors))

    analysis.etl_path, analysis.log_path = best_etl, best_etl + ".log"
    fc["capture"] = _short(best_etl)
    fc["result"] = best
    finish(best["status"])


def _short(etl: str) -> str:
    p = Path(etl)
    return f"{p.parent.name}/{p.name}"


# ---------------------------------------------------------------------------
# the draft
# ---------------------------------------------------------------------------
_HOW_TO_CAPTURE = [
    "Could you please upload a new log to this case:",
    "  1. Start the Wi-Fi (WRT) log capture,",
    "  2. In Device Manager, disable the Intel Wi-Fi adapter and enable it again,",
    "  3. Wait until Wi-Fi is connected, then stop the capture,",
    "  4. Attach the whole capture folder as one .zip, .rar or .7z file.",
    "",
    "The driver reads the BIOS settings only while it starts, so step 2 is needed.",
    "",
    "We will run the check again once the new log is attached. Thank you!",
]


def customer_lines(analysis) -> list[str]:
    """The part the customer may see. [] = nothing to send."""
    fc = analysis.feature_check or {}
    status = fc.get("status")
    archive = f" ({analysis.chosen_attachment})" if analysis.chosen_attachment else ""
    if status in ("checked", "partial"):
        return ["Hello,", "",
                f"Thank you for the software feature check request. We read the log{archive}, "
                f"capture {fc.get('capture', '')}, and this is what it shows.", "",
                *str(fc["result"]["customer_text"]).splitlines(), "",
                "If you change the BIOS after this, please attach a new log that includes a driver "
                "restart, and we will run the check again. Thank you!"]
    why = {
        "no_archive": "no log archive is attached to this case yet",
        "unreadable": "we could not open the attached log archive; the file may be damaged or the "
                      "upload may be incomplete",
        "no_wifi_log": "the attached archive has no Intel Wi-Fi driver log "
                       "(WifiDriverIHVSession.etl) inside",
        "no_driver_load": f"the attached log{archive} does not include a start of the Wi-Fi driver, "
                          "so the BIOS settings are not in it",
    }.get(status)
    if not why:
        return []
    return ["Hello,", "",
            f"Thank you for the software feature check request. We could not run the check: {why}.", "",
            *_HOW_TO_CAPTURE]


def internal_lines(analysis) -> list[str]:
    """For the reviewer: what was read, and what each finding rests on."""
    fc = analysis.feature_check or {}
    out = []
    if not customer_lines(analysis):
        out += ["Nothing was drafted for the customer: " + (fc.get("reason") or "unknown reason") + ".", ""]
    elif fc.get("reason"):
        out += ["Why no result: " + fc["reason"], ""]
    out += [f"Skipped archive: {s}" for s in fc.get("skipped_archives") or []]
    out += [f"Decoded capture: {c['capture']} - {c['status']}" for c in fc.get("captures") or []]
    out.append("Check tool version: " + (fc.get("tool_version") or "unknown"))
    text = (fc.get("result") or {}).get("internal_text")
    if text:
        out += ["", *str(text).splitlines()]
    return out
