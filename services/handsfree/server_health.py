"""
Is the Beacon server working? One small file on the share answers it for
every PC, without logging in to the server.

    <shared Handsfree folder>/server_status.json     written by the server only

    host, pid            the machine and process that wrote it
    runner               "app"  the Beacon page's scheduler thread (it beats
                                every minute while it is alive)
                         "cli"  a round of services.handsfree.cli (no beat
                                between rounds: the process may have exited)
    seen_at              ISO local, the last write
    busy, busy_since     what the server is doing right now ("round",
                         "request 01012345") and since when; "" when idle
    busy_pid             the process doing it (the app and a CLI round are
                         two processes: `pid` is only the last writer)
    round_started_at / round_finished_at / round_result / round_trigger
                         the last round
    round_runner         "app" / "cli": who ran that round

A process that is alive is not a server that works: a round that hangs keeps
its process (and its Task Scheduler instance) "running" for days. So the
verdict (assess) never looks at processes. It asks: was the server seen a
moment ago, is what it is doing younger than a round can take, and did the
round that was due run. Pure - the page, the route and `cli --status` all
show the same sentence.

Only the writer looks at a process, and only at one of its own machine: an
activity whose process has ended is dropped from the record (Beacon stopped
mid-round), one whose process still runs is another process's to end.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

FILE_NAME = "server_status.json"

BEAT_EVERY_S = 60                 # the scheduler thread's beat
SEEN_STALE_S = 5 * 60             # an idle app server not seen for this long is down
OVERDUE_GRACE_S = 10 * 60         # a due round may start this late (a request runs first)
ROUND_STUCK_S = 3 * 3600          # no round takes longer
REQUEST_STUCK_S = 75 * 60         # scheduler._REQUEST_RUN_TIMEOUT_S is one hour
CLI_ROUND_MAX_AGE_S = 24 * 3600   # a CLI server that ran no round for a day

# Every client page reads the record once a minute, and Windows refuses to
# replace a file while a reader has it open. On a slow link one read lasts
# longer than the usual five tries (seen on the server, 2026-12-08: two
# refused writes in ten minutes), so this file gets more patience.
WRITE_RETRIES = 15                # x queue._SHARE_RETRY_DELAY_S (0.2 s): about 3 s

# How long a write waits for the record's lock file (queue.shared_file_lock)
# when another process is in the middle of its own write.
LOCK_WAIT_S = 10.0
_lock = threading.Lock()
_last_beat = 0.0                  # time.monotonic() of this process's last write
_owed: dict = {}                  # str(path) -> the changes a refused write still owes
_written: set = set()             # str(path) of the records this process has written
# busy_since is cut to the second, and a process is born before it reports.
_PID_REUSE_SLACK_S = 2.0


# --------------------------------------------------------------------------
# the file
# --------------------------------------------------------------------------
def _path(store) -> Optional[Path]:
    root = getattr(store, "root", None)
    return Path(root) / FILE_NAME if isinstance(root, (str, os.PathLike)) else None


def read(store) -> dict:
    """The server's record, {} when there is none or it cannot be read (a
    reader never fails: no record is itself an answer)."""
    path = _path(store)
    if path is None:
        return {}
    for _attempt in range(3):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            time.sleep(0.2)       # the server is replacing the file right now
    return {}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _base(path: Path) -> dict:
    """The record a write continues. No file, or one that is not JSON: {}.
    A file that is there but cannot be read raises OSError: continuing from
    {} would write the last round out of the record."""
    last: Optional[Exception] = None
    for _attempt in range(3):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError as e:
            last = e
            time.sleep(0.2)
    raise OSError(f"{path.name} unreadable: {last}")


def _still_running(pid, since=None) -> bool:
    """Whether process `pid` of this machine runs, and is the one that began
    an activity at `since`. A pid alone is not a process: Windows gives the
    pid of one that ended to a later one, so a process born after `since` is
    another. When it cannot be told (access refused, no psutil) the answer is
    yes: an activity kept too long reads as stuck hours later, one dropped
    too early hides a round that is running."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        return True
    try:
        if not psutil.pid_exists(pid):
            return False
        born = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return True
    began = _parse(since)
    return began is None or born <= began.timestamp() + _PID_REUSE_SLACK_S


def _drop_ended_activity(record: dict, first_write: bool) -> None:
    """Take a running activity out of `record` when the process that reported
    it has ended. Kept, it would read as a round that is stuck; the finished
    rounds stay. An activity whose process still runs is left to it: the
    Beacon app starting (or beating) while a CLI round is at work must not
    show that round as over - and its real end as a second one.

    A record from before busy_pid: the activity was its last writer's."""
    if not record.get("busy"):
        return
    owner = record.get("busy_pid") or record.get("pid")
    if str(owner) == str(os.getpid()):
        # This process's own - unless it has not written yet: then the pid
        # was a process before this one.
        ended = first_write
    else:
        ended = not _still_running(owner, record.get("busy_since"))
    if ended:
        record.update(busy="", busy_since="")
        record.pop("busy_pid", None)
    elif not record.get("busy_pid"):
        # Kept, and `pid` is about to name this writer: the owner goes into
        # the record, or the next write would take the activity for its own
        # and keep it after its process has ended.
        record["busy_pid"] = owner


def _anothers_activity(record: dict, changes: dict) -> bool:
    """Whether what `changes` say about this process's activity must stay
    out of `record`, because the activity there is another process's (one
    that runs: _drop_ended_activity has been through the record).

    "No longer busy" is about this process's own activity, never about the
    one a CLI round reported since. It matters most for a write that did not
    get through: owed, it is carried by a later write - by then the record
    can be at a round another process started in between, and that round
    must not be shown as over. "Busy with X" replaces another process's
    activity only when it began after it (the record holds one)."""
    if not record.get("busy") or str(record.get("busy_pid")) == str(os.getpid()):
        return False
    if not changes.get("busy"):
        return True
    theirs, ours = _parse(record.get("busy_since")), _parse(changes.get("busy_since"))
    return bool(theirs and ours and theirs > ours)


def _write(store, changes: dict, runner: str) -> None:
    """Merge `changes` into the record. Never raises: a share that is away
    for a moment must not fail the round that reports itself. A write that
    does not get through still owes its changes: the next write carries them
    (a lost "no longer busy" would show the server at work, then stuck) -
    except what they say about an activity that is by then another
    process's (_anothers_activity).

    Read, merge and write are one step under the record's lock file: the
    Beacon app (its beat, also with the schedule off) and a CLI round are two
    processes on the same server, and `_lock` orders only the threads of one.
    Without it a beat that read "busy: round" just before the CLI wrote its
    end would write the round back as running, and its result away."""
    global _last_beat
    path = _path(store)
    if path is None:
        return
    key = str(path)
    try:
        from .queue import _atomic_write, shared_file_lock
        with _lock:
            _owed[key] = {**_owed.get(key, {}), **changes}
            host = socket.gethostname()
            # (a lock that stays held raises: nothing is written, the changes stay owed)
            with shared_file_lock(path, wait_s=LOCK_WAIT_S):
                record = _base(path)
                if str(record.get("host") or "").casefold() != host.casefold():
                    record = {}       # the role moved: the old server's rounds are not ours
                else:
                    _drop_ended_activity(record, first_write=key not in _written)
                mine = dict(_owed[key])
                if "busy" in mine and _anothers_activity(record, mine):
                    mine.pop("busy")
                    mine.pop("busy_since", None)
                record.update(mine)
                if "busy" in mine:
                    if record.get("busy"):
                        record["busy_pid"] = os.getpid()
                    else:
                        record.pop("busy_pid", None)
                record.update(host=host, pid=os.getpid(), runner=runner, seen_at=_now_iso())
                _atomic_write(path, json.dumps(record, indent=2), retries=WRITE_RETRIES)
            _owed.pop(key, None)
            _written.add(key)
            _last_beat = time.monotonic()
    except Exception as e:
        kept = ", ".join(sorted(_owed.get(key) or {}))
        print(f"[handsfree.health] server status not written: {type(e).__name__}: {e}"
              + (f" (kept for the next write: {kept})" if kept else ""))


def seen(store, runner: str = "app") -> None:
    """The scheduler thread's beat, at most one write a minute - sooner when
    an earlier write was refused and its changes are still owed."""
    owed = bool(_owed.get(str(_path(store) or "")))
    if owed or not _last_beat or time.monotonic() - _last_beat >= BEAT_EVERY_S:
        _write(store, {}, runner)


@contextmanager
def busy(store, what: str, runner: str = "app"):
    """Mark the server busy with `what` (a single case request) for as long
    as the block runs. A block that never ends is what "stuck" looks like."""
    _write(store, {"busy": what, "busy_since": _now_iso()}, runner)
    try:
        yield
    finally:
        _write(store, {"busy": "", "busy_since": ""}, runner)


def round_started(store, trigger: str, runner: str = "app") -> str:
    """Mark a round as running, from now. Call it once the round really runs
    (it holds the run lock): a round that is only about to try would write
    over the activity of the run that is in its way. Returns the start time
    for round_finished."""
    started = _now_iso()
    _write(store, {"busy": "round", "busy_since": started}, runner)
    return started


def round_finished(store, trigger: str, result: str, started: str = "", runner: str = "app") -> None:
    """Record a round's end and result. `started` is what round_started
    returned: only then was the activity this round's, and is cleared.
    Without it (a round that failed before it could start: no owners file,
    no list view) the round is recorded and a running activity is left to
    the run that owns it."""
    now = _now_iso()
    changes = {"round_started_at": started or now, "round_finished_at": now,
               "round_result": str(result or ""), "round_trigger": trigger,
               "round_runner": runner}
    if started:
        changes.update(busy="", busy_since="")
    _write(store, changes, runner)


@contextmanager
def round_run(store, trigger: str, runner: str = "app"):
    """Record one round that starts now: its end and result when the block
    leaves. The block sets outcome["result"] (and outcome["count"] = False
    for a round that never ran). For a caller that knows it runs alone (the
    CLI); the scheduler uses round_started / round_finished around the run
    lock."""
    started = round_started(store, trigger, runner)
    outcome: dict = {"result": "", "count": True}
    try:
        yield outcome
    except BaseException as e:
        outcome["result"] = outcome["result"] or f"failed: {type(e).__name__}: {e}"
        raise
    finally:
        if outcome.get("count", True):
            round_finished(store, trigger, outcome.get("result") or "", started, runner)
        else:
            _write(store, {"busy": "", "busy_since": ""}, runner)


# --------------------------------------------------------------------------
# the verdict
# --------------------------------------------------------------------------
_CASES_FAILED = re.compile(r"\bcase\(s\) run, [1-9]\d* failed\b|; Outlook failed\b")


def round_failed(result) -> bool:
    """A round that needs a look, from its recorded result: it did not run
    ("failed: <why>"), it ran and cases in it failed ("3 case(s) run,
    1 failed", from IPS or from the Outlook folder), or its Outlook part did
    not run ("...; Outlook failed: <why>"). A case fails when it could not
    be read or the AI did not answer - the server's trouble, not the case's -
    so a round where that happened is not "Server OK", however many cases it
    went through."""
    result = str(result or "")
    return result.startswith("failed") or bool(_CASES_FAILED.search(result))


def _parse(value) -> Optional[datetime]:
    """An ISO time as an aware datetime (a stamp without zone is local)."""
    try:
        dt = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def _when(dt: Optional[datetime], now: datetime) -> str:
    """'08:19' today, 'Fri 12-04 14:36' any other day - in the reader's zone."""
    if dt is None:
        return "?"
    local = dt.astimezone(now.tzinfo)
    return f"{local:%H:%M}" if local.date() == now.date() else f"{local:%a %m-%d %H:%M}"


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{seconds // 60} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def assess(cfg: dict, record: dict, now: Optional[datetime] = None) -> dict:
    """The verdict for the shared config and the server's record.

    level   "ok"    the server works
            "warn"  it is up but something needs a look (schedule off, last
                    round failed, a round is late, no record yet)
            "down"  no rounds are happening: not seen, or stuck
    label   one sentence, the same on the page and in the CLI
    lines   the facts behind it
    """
    now = now or datetime.now().astimezone()
    cfg, record = cfg or {}, record or {}
    server = str(cfg.get("server_host") or "").strip()
    enabled = bool(cfg.get("auto_check_enabled"))
    next_run = _parse(cfg.get("auto_next_run_at")) if enabled else None
    mine = bool(server) and str(record.get("host") or "").casefold() == server.casefold()
    rec = record if mine else {}
    runner = str(rec.get("runner") or "app")          # the last writer
    # Who ran the last round. Not the last writer: the Beacon app beats every
    # minute on a server whose rounds are the CLI's, and its beat must not
    # turn "the CLI round ran" into "automatic analysis is OFF". (A record
    # from before round_runner: the CLI's rounds have the trigger "cli".)
    round_runner = str(rec.get("round_runner")
                       or ("cli" if runner == "cli" or rec.get("round_trigger") == "cli" else "app"))
    # The rounds are the CLI's when it wrote last, or when it ran the last
    # one and the app's own schedule is off (when that is on, it is the
    # schedule that has to hold).
    cli_rounds = runner == "cli" or (round_runner == "cli" and not enabled)
    seen_at = _parse(rec.get("seen_at"))
    doing = str(rec.get("busy") or "")
    doing_since = _parse(rec.get("busy_since"))
    finished = _parse(rec.get("round_finished_at"))
    result = str(rec.get("round_result") or "")

    def age(dt: Optional[datetime]) -> float:
        return (now - dt).total_seconds() if dt else float("inf")

    late = age(next_run) if next_run else 0.0          # > 0: the due time has passed
    last_round = (f"last round {_when(finished, now)}" + (f" ({result})" if result else "")
                  if finished else "no round recorded yet")
    next_round = f"next {_when(next_run, now)}" if next_run else ""

    if not server:
        level, label = "warn", "No Beacon server is registered"
    elif not rec:
        if enabled and late > OVERDUE_GRACE_S:
            level = "down"
            label = (f"Server {server}: the round due {_when(next_run, now)} has not run "
                     f"({_span(late)} late)")
        else:
            level = "warn"
            label = (f"Server {server}: no status record yet (not started since the update, "
                     "or an older version)")
    elif doing:
        limit = ROUND_STUCK_S if doing == "round" else REQUEST_STUCK_S
        what = "a round" if doing == "round" else doing
        if age(doing_since) > limit:
            level = "down"
            label = (f"Server {server} looks stuck: {what} running since "
                     f"{_when(doing_since, now)} ({_span(age(doing_since))})")
        else:
            level = "ok"
            label = f"Server {server} OK: running {what} since {_when(doing_since, now)}"
    elif cli_rounds:
        if age(finished) > CLI_ROUND_MAX_AGE_S:
            level, label = "down", f"Server {server}: no CLI round for {_span(age(finished))}"
        elif round_failed(result):
            level, label = "warn", f"Server {server}: {last_round}"
        else:
            level, label = "ok", f"Server {server} OK: {last_round} (CLI rounds)"
    elif age(seen_at) > SEEN_STALE_S:
        level = "down"
        label = (f"Server {server} is not running: last seen {_when(seen_at, now)} "
                 f"({_span(age(seen_at))} ago)")
    elif not enabled:
        level = "warn"
        label = f"Server {server} is up, automatic analysis is OFF ({last_round})"
    elif str(cfg.get("auto_check_host") or "").casefold() != server.casefold():
        level = "warn"
        label = (f"Server {server} is up, but the schedule is ON for "
                 f"{cfg.get('auto_check_host') or '?'}: press Start on the server")
    elif late > OVERDUE_GRACE_S:
        level = "warn"
        label = (f"Server {server} is up, but the round due {_when(next_run, now)} "
                 f"has not started ({_span(late)} late)")
    elif round_failed(result):
        level = "warn"
        label = f"Server {server}: {last_round}" + (f", {next_round}" if next_round else "")
    else:
        level = "ok"
        label = f"Server {server} OK: {last_round}" + (f", {next_round}" if next_round else "")

    lines = [f"server: {server or '(none registered)'}"]
    if rec:
        lines.append(f"last seen: {_when(seen_at, now)} ({_span(age(seen_at))} ago), "
                     f"pid {rec.get('pid') or '?'}, {'CLI rounds' if runner == 'cli' else 'Beacon app'}")
        lines.append("now: " + (f"{doing} since {_when(doing_since, now)} "
                                f"({_span(age(doing_since))})" if doing else "idle"))
        if finished:
            started = _parse(rec.get("round_started_at"))
            lines.append(f"last round: {_when(started, now)} - {_when(finished, now)} "
                         f"({rec.get('round_trigger') or '?'}): {result or '?'}")
        else:
            lines.append("last round: none recorded yet")
    elif record.get("host"):
        lines.append(f"status record: written by {record.get('host')}, not by the registered server")
    else:
        lines.append("status record: none (the server has not written one)")
    if enabled:
        from .scheduler import MODES
        lines.append(f"schedule: ON on {cfg.get('auto_check_host') or '?'}, "
                     f"{MODES.get(cfg.get('auto_check_mode') or 'nightly', '')}, "
                     f"next round {_when(next_run, now) if next_run else '?'}")
    else:
        lines.append("schedule: OFF (the Beacon page does not schedule rounds)")

    return {"level": level, "label": label, "lines": lines, "server_host": server,
            "seen_at": rec.get("seen_at") or "", "busy": doing,
            "busy_since": rec.get("busy_since") or "",
            "round_started_at": rec.get("round_started_at") or "",
            "round_finished_at": rec.get("round_finished_at") or "",
            "round_result": result, "enabled": enabled,
            "next_run_at": str(cfg.get("auto_next_run_at") or "") if enabled else "",
            "checked_at": now.isoformat(timespec="seconds")}


def report(store, now: Optional[datetime] = None) -> dict:
    """assess() for this store, plus the case requests waiting for the server."""
    now = now or datetime.now().astimezone()
    out = assess(store.load_config(), read(store), now)
    try:
        waiting = store.pending_requests()
    except Exception:
        waiting = []
    out["requests_waiting"] = len(waiting)
    if waiting:
        oldest = min((_parse(r.get("requested_at")) for r in waiting
                      if _parse(r.get("requested_at"))), default=None)
        out["lines"].append(f"case requests waiting: {len(waiting)}"
                            + (f" (oldest since {_when(oldest, now)})" if oldest else ""))
    else:
        out["lines"].append("case requests waiting: 0")
    return out
