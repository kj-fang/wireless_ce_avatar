"""This PC's copies of the shared decoded logs, for "Open in Avatar analysis".

The Log Chatbot reads its log many times while it opens (time range, time
format, customer time zone, the agent's own load), and its time-zone lookup
walks the four folders above the log looking for a system_info.txt. On the
Beacon share that is hundreds of round trips: measured on case 01040781
(2 MB log, 2026-12-08) one lookup took about 20 s on the share and 0.0 s on
a local copy, and the page needs several. So the hand-off opens a copy on
this PC's disk instead: copied once (about 6 s for that log), reused while
the shared file keeps its size and time, and fetched in the background as
soon as the draft is opened so the click usually finds it ready.

The copies live under <avatarfiles_dir>/handsfree/handoff_logs/<case>/log/
and are dropped after KEEP_DAYS without use. The extra "log" level keeps the
chatbot's time-zone search (four folders up from the log) inside this cache,
so a system_info.txt of some other case elsewhere under <avatarfiles_dir>
is never read as this log's. Nothing here writes to the share.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
import uuid
from pathlib import Path

KEEP_DAYS = 14
WARM_AGAIN_AFTER_S = 60      # a draft that stays open is not re-checked more often

_guard = threading.Lock()
_locks: dict = {}            # dest -> Lock: one copy of a file at a time
_warmed_at: dict = {}        # dest -> time.time() of the last background check


def cache_root() -> Path:
    from configs.global_configs import app_config
    return Path(app_config.avatarfiles_dir) / "handsfree" / "handoff_logs"


def _dest_for(case_nbr: str, shared_path: str) -> Path:
    case = "".join(ch for ch in str(case_nbr) if ch.isalnum() or ch in "-_") or "case"
    return cache_root() / case / "log" / Path(shared_path).name


def _lock_for(dest: Path) -> threading.Lock:
    with _guard:
        return _locks.setdefault(str(dest), threading.Lock())


def _is_current(src_stat, dest: Path) -> bool:
    try:
        st = dest.stat()
    except OSError:
        return False
    return st.st_size == src_stat.st_size and abs(st.st_mtime - src_stat.st_mtime) < 2


def local_copy(case_nbr: str, shared_path: str) -> str:
    """Path of this PC's copy of `shared_path`, copying it first when there
    is none or the shared file changed (a re-run of the case decoded another
    capture under the same file name). Waits for a background copy of the
    same file instead of starting a second one. Raises OSError when the
    shared file cannot be read; the caller then opens the shared path."""
    src = Path(shared_path)
    dest = _dest_for(case_nbr, shared_path)
    with _lock_for(dest):
        src_stat = src.stat()
        if not _is_current(src_stat, dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
            try:
                shutil.copyfile(src, tmp)
                os.utime(tmp, (src_stat.st_atime, src_stat.st_mtime))
                os.replace(tmp, dest)
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        try:
            os.utime(dest.parent.parent)     # the case folder: "used now", for prune()
        except OSError:
            pass
    return str(dest)


def warm(case_nbr: str, shared_path: str) -> bool:
    """Fetch the copy in the background (the reviewer opened the draft and
    may press "Open in Avatar analysis" next). Returns at once; True when a
    background check was started."""
    if not shared_path:
        return False
    dest = str(_dest_for(case_nbr, shared_path))
    now = time.time()
    with _guard:
        if now - _warmed_at.get(dest, 0) < WARM_AGAIN_AFTER_S:
            return False
        _warmed_at[dest] = now

    def _run():
        try:
            local_copy(case_nbr, shared_path)
            prune()
        except Exception as e:
            print(f"[handsfree.handoff_cache] background copy of {shared_path} skipped: "
                  f"{type(e).__name__}: {e}")

    threading.Thread(target=_run, name="hf-handoff-copy", daemon=True).start()
    return True


def prune(now: float = 0.0) -> int:
    """Drop the case folders nobody opened for KEEP_DAYS. Returns how many."""
    cutoff = (now or time.time()) - KEEP_DAYS * 86400
    dropped = 0
    try:
        folders = [d for d in cache_root().iterdir() if d.is_dir()]
    except OSError:
        return 0
    for folder in folders:
        try:
            if folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
                dropped += 1
        except OSError:
            continue
    return dropped
