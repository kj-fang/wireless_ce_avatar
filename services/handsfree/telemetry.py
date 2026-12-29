"""Live Handsfree telemetry: the numbers behind ``/handsfree/telemetry``.

Reads the usage records that ``services.gather_service`` writes (the
``handsfree_posts`` and ``handsfree_events`` folders of the Gather share, of
both builds) and turns them into one report. Strictly a READER: it never
creates a folder, drains an outbox, rebuilds an aggregate or records that
somebody looked.

The share answers slowly (a first read of a few hundred small files takes
tens of seconds), so a page request never waits for it:

  * ``snapshot()`` returns what is known now and starts a background read
    when there is nothing yet, or what there is has grown old;
  * a record file is read again only when its size or time changed, so a
    refresh costs the folder listings plus the files that are new.

``build_report`` is pure. The draft counts come from
``gather_service.handsfree_funnel`` so this page and the published rollup
(aggregates/handsfree_stats.json) cannot disagree; only the cuts that the
rollup does not have (per case, owner, type, day) are made here.
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from services import gather_service as gather
from utils import helpers

KINDS = ("handsfree_posts", "handsfree_events")
MAX_AGE_SEC = 300             # a page opened on older numbers starts a refresh
DAILY_DAYS = 30               # days in the runs-per-day chart
_READERS = 16                 # parallel reads; each one mostly waits for SMB

_lock = threading.Lock()
_files: dict[str, tuple] = {}         # path -> (mtime, size, record)
_state: dict[str, Any] = {"loading": False, "done": 0, "total": 0,
                          "error": "", "report": None,
                          "read_at": 0.0,      # when the report shown was read
                          "tried_at": 0.0}     # when the last read ended, failed or not


class TelemetryUnavailable(RuntimeError):
    """The Gather share cannot be read from this PC right now."""


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

_ROOT_LOCK_WAIT_S = 30


def _writers_root() -> Optional[Path]:
    """The share the writers use, or None while they buffer locally or
    have not resolved a root yet.

    Read under the writers' own lock. When the share comes back they move
    the buffered records up and then swap the root, in two steps: between
    the two, the root still names the local outbox while nothing says so
    any more. Without the lock a read at that moment would take the outbox
    for the share. The writers hold the lock while they probe and drain;
    if that takes too long, this gives up and the caller probes for itself,
    which never yields the outbox."""
    if not gather._root_lock.acquire(timeout=_ROOT_LOCK_WAIT_S):
        return None
    try:
        if gather._root_cache is not None and gather._outbox_root is None:
            return Path(gather._root_cache)
        return None
    finally:
        gather._root_lock.release()


def _root(force: bool = False) -> Path:
    """The shared Gather root, resolved without writing anything.

    ``gather_service._resolve_root`` is for writers: it creates folders, and
    falls back to a local outbox whose few records would look like the whole
    team's numbers here.

    Both the writers' root and a successful probe are remembered for the
    life of the process. ``force`` sets both aside and probes the primary
    and the backup share again: for a remembered root that stopped
    answering while the other share may still be up."""
    writers = None if force else _writers_root()
    if writers is not None:
        return writers
    share = helpers.get_load_path_cached("gather_read", gather.GATHER_DIR_prim,
                                         gather.GATHER_DIR_bkup, label="telemetry",
                                         force=force)
    if not share:
        raise TelemetryUnavailable(
            "The shared usage folder cannot be reached. Check the VPN or network connection.")
    return Path(share)


def _require_root(root: Path) -> None:
    """Raise unless the Gather root itself can be listed right now."""
    try:
        with os.scandir(root):
            pass
    except OSError as e:
        raise TelemetryUnavailable(
            "The shared usage folder can no longer be reached. "
            "Check the VPN or network connection.") from e


def _list_files(root: Path) -> dict[str, tuple]:
    """{path: (mtime, size)} of every Handsfree record. A folder that does
    not exist has no records; one that cannot be LISTED raises, because a
    report that silently lacks a reviewer is worse than none.

    A folder only counts as missing while the root above it still answers.
    The root is resolved once and remembered, so when the share drops, every
    folder under it "does not exist" too - and reading that as "no records"
    would replace the last report with one full of zeros."""
    def entries(path) -> list:
        try:
            with os.scandir(path) as it:
                return list(it)
        except FileNotFoundError:
            _require_root(root)
            return []

    _require_root(root)
    folders = [e for mode in gather._EXECUTION_MODES for kind in KINDS
               for e in entries(gather._root_for_mode(root, mode) / kind) if e.is_dir()]
    found: dict[str, tuple] = {}
    if folders:
        with ThreadPoolExecutor(_READERS) as pool:
            for files in pool.map(lambda e: entries(e.path), folders):
                for f in files:
                    if f.name.endswith(".json"):
                        st = f.stat()         # from the listing: no extra round trip
                        found[f.path] = (st.st_mtime, st.st_size)
    return found


def _read_record(path: str) -> Optional[dict]:
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    # The reply texts are not shown, so they are not kept in memory either.
    for part in ("suggested", "posted"):
        if isinstance(rec.get(part), dict):
            rec[part].pop("text", None)
    if isinstance(rec.get("edit"), dict):
        rec["edit"].pop("removed_lines", None)
        rec["edit"].pop("added_lines", None)
    return rec


def _load() -> tuple[list, list, int]:
    """(posts, events, unreadable files), reading only what changed.

    A changed file that cannot be read keeps its earlier copy, when there is
    one, and is still counted as unreadable: the report then holds numbers
    that are older than this read, and the page has to say so.

    That is for a file that is broken while the share answers. When the
    share itself is lost the read fails as a whole (TelemetryUnavailable),
    before anything is dropped from the cache, so the last report stays."""
    root = _root()
    try:
        found = _list_files(root)
    except TelemetryUnavailable:
        # The remembered root is gone. The other share may still answer.
        root = _root(force=True)
        found = _list_files(root)
    todo = [p for p, stamp in found.items() if _files.get(p, (None, None))[:2] != stamp]
    with _lock:
        _state.update(done=0, total=len(todo))
    unreadable = 0
    if todo:
        with ThreadPoolExecutor(_READERS) as pool:
            for path, rec in zip(todo, pool.map(_read_record, todo)):
                with _lock:
                    _state["done"] += 1
                if rec is not None:
                    _files[path] = (*found[path], rec)
                else:                         # an older copy, if any, stays in use
                    unreadable += 1
    if unreadable:
        # Files that fail because the share dropped half way are an outage,
        # not broken records: a report made now would lack whatever was new.
        _require_root(root)
    for gone in set(_files) - set(found):
        del _files[gone]
    records = [entry[2] for entry in _files.values()]
    posts = [r for r in records if r.get("record_type") == "handsfree_post"]
    events = [r for r in records if r.get("record_type") != "handsfree_post"]
    return posts, events, unreadable


_SERVER_CHECK_TIMEOUT_S = 5       # a check that takes longer counts as a no
_SERVER_CHECK_MAX_AGE_S = 5       # how long one answer of the check is used
_SERVER_CHECK_GRACE_S = 0.25      # how long the request that starts a check waits for it
_settings_cache: Optional[tuple] = None          # ((mtime_ns, size), settings)
# The last server check and the one under way; times are time.monotonic().
_server_check: dict[str, Any] = {"ok": False, "at": None, "started": 0.0, "running": False}


def _shared_settings() -> dict:
    """The shared Handsfree settings, read without opening the store.

    ``queue.open_store()`` is for the queue's users: it proves write access
    with a probe file and creates the queue's folders. This page only reads,
    so it reads config.json itself, and gives the result the store's own
    meaning: the defaults when nothing was saved yet, and the defaults
    marked CONFIG_UNREADABLE when the settings cannot be read (the share is
    away, the file is held or is not JSON). "Not set" is not "not known"."""
    global _settings_cache
    from configs.path_configs import HANDSFREE_DIR
    from . import queue
    path = Path(HANDSFREE_DIR) / "config.json"
    cfg = dict(queue.HandsfreeStore.DEFAULT_CONFIG)

    def unreadable(e: Exception) -> dict:
        cfg[queue.CONFIG_UNREADABLE] = f"{type(e).__name__}: {e}"
        return cfg

    try:
        st = os.stat(path)
    except FileNotFoundError as e:
        # A share that is away raises this too: only a folder that answers
        # has "no settings yet".
        return cfg if path.parent.is_dir() else unreadable(e)
    except OSError as e:
        return unreadable(e)
    key = (st.st_mtime_ns, st.st_size)
    if _settings_cache is None or _settings_cache[0] != key:
        last: Optional[Exception] = None
        for _attempt in range(3):
            # Another PC replacing the file refuses a read for a moment.
            try:
                text = path.read_text(encoding="utf-8")
                break
            except OSError as e:
                last = e
                time.sleep(queue._SHARE_RETRY_DELAY_S)
        else:
            return unreadable(last)
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            return unreadable(e)
        _settings_cache = (key, data)
    cfg.update(_settings_cache[1])
    return cfg


def _is_server() -> bool:
    """Whether this PC is the Beacon server right now, by the rule that
    guards the server-only routes. A PC started as a client never is, and
    reads nothing to know it. One started as the server reads the shared
    settings, without writing; settings that cannot be read are a no.

    This can wait for the share: a request never calls it (_server_view)."""
    try:
        from . import scheduler
        return (scheduler.role() == "server"
                and not scheduler.server_only_refusal(_shared_settings()))
    except Exception as e:
        print(f"[telemetry] server check failed: {type(e).__name__}: {e}")
        return False


def _check_server(done: threading.Event) -> None:
    ok = False
    try:
        ok = _is_server()
    finally:
        with _lock:
            _server_check.update(ok=ok, at=time.monotonic(), running=False)
        done.set()


def _server_view() -> tuple[bool, bool]:
    """(names may go out, a check is under way).

    The role is checked in the background and one answer is used for
    _SERVER_CHECK_MAX_AGE_S, so a PC that lost the role stops getting names
    within seconds. The request that starts a check gives it
    _SERVER_CHECK_GRACE_S: a settings file that answers does so in
    milliseconds, and the names then go out with that same answer. No
    request waits longer than that, so a settings share that stalls does
    not hold the page up. Until a check has answered, the names stay out
    and the page is told to ask again. A check that has not answered within
    _SERVER_CHECK_TIMEOUT_S is a no; no second one is started beside it."""
    try:
        from . import scheduler
        if scheduler.role() != "server":
            return False, False                   # a client: nothing to check
    except Exception as e:
        print(f"[telemetry] server check failed: {type(e).__name__}: {e}")
        return False, False
    now = time.monotonic()
    with _lock:
        at = _server_check["at"]
        if at is not None and now - at <= _SERVER_CHECK_MAX_AGE_S:
            return bool(_server_check["ok"]), False
        if _server_check["running"]:
            return False, now - _server_check["started"] <= _SERVER_CHECK_TIMEOUT_S
        _server_check.update(running=True, started=now)
    done = threading.Event()
    try:
        threading.Thread(target=_check_server, args=(done,), daemon=True,
                         name="handsfree-telemetry-server-check").start()
    except RuntimeError:
        with _lock:
            _server_check.update(running=False)
        return False, False
    if done.wait(_SERVER_CHECK_GRACE_S):
        with _lock:
            return bool(_server_check["ok"]), False
    return False, True


PEOPLE_TABLES = ("reviewers", "owners")


def for_this_pc(report: dict, server: bool) -> dict:
    """The report this PC may show. Use per Windows account and the
    breakdown by case owner say who did how much: they are for the Beacon
    server only. On every other PC those two tables, and the account that
    posted a reply, are taken out of the data, not just hidden by the page.
    ``people`` tells the page which of the two it got."""
    if server:
        return {**report, "people": True}
    out = {k: v for k, v in report.items() if k not in PEOPLE_TABLES}
    out["posts"] = [{k: v for k, v in p.items() if k != "account"} for p in report["posts"]]
    out["people"] = False
    return out


def _refresh() -> None:
    report, error = None, ""
    try:
        posts, events, unreadable = _load()
        report = build_report(posts, events)
        report["unreadable_files"] = unreadable
    except TelemetryUnavailable as e:
        error = str(e)
    except OSError as e:
        print(f"[telemetry] read failed: {type(e).__name__}: {e}")
        error = "The shared usage folder stopped answering while it was being read."
    except Exception as e:
        print(f"[telemetry] report failed: {type(e).__name__}: {e}")
        error = "The usage records could not be turned into a report. The app log has the details."
    with _lock:
        _state.update(loading=False, error=error, tried_at=time.time())
        if report is not None:
            _state.update(report=report, read_at=time.time())


def snapshot(refresh: bool = False) -> dict:
    """What the page shows now; starts a background read when asked to, or
    when the numbers are missing or older than MAX_AGE_SEC. Never waits for
    the usage records, and for the server check a moment at most
    (_server_view).

    The report in memory is the whole one. What goes out is decided here,
    for each answer (for_this_pc): a report read while this PC was the
    Beacon server must not keep its names after the role is gone, or while
    it cannot be confirmed - also when no later read succeeds. While the
    check is under way the answer has no names and ``people_pending`` is
    true: the page asks again shortly.

    A failed read is tried again like any other: on an explicit ``refresh``,
    or once MAX_AGE_SEC has passed since the last attempt. Not sooner, so a
    page polling an unreachable share does not probe it every two seconds;
    and not never, so an open page recovers by itself when the share is back."""
    with _lock:
        due = time.time() - max(_state["read_at"], _state["tried_at"]) > MAX_AGE_SEC
        start = not _state["loading"] and (refresh or due)
        if start:
            _state.update(loading=True, error="", done=0, total=0)
        out = {k: _state[k] for k in ("loading", "done", "total", "error")}
        report, read_at = _state["report"], _state["read_at"]
    if start:
        threading.Thread(target=_refresh, daemon=True, name="handsfree-telemetry").start()
    # Asked also while there is no report yet, so that the check has
    # answered by the time the first report is ready.
    server, out["people_pending"] = _server_view()
    out["report"] = None if report is None else for_this_pc(report, server)
    # The page draws again when the stamp changes: on a new read (as_of has
    # whole seconds only), and when the names come or go on the same read.
    out["stamp"] = f"{read_at:.6f}/{'people' if server else 'totals'}"
    return out


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------

def _day(value: Any) -> str:
    """The calendar day of a record's time, as YYYY-MM-DD, in the record's
    own UTC offset. "" when the time cannot be read: one malformed record
    must not take the whole report down, so it is counted but not placed on
    a day.

    Read the way ``gather._iso_ts`` reads it, the whole value and not just
    its first ten characters, so a record has a day exactly when it has a
    time for the funnel and for the ordering here."""
    try:
        return datetime.fromisoformat(str(value)).date().isoformat()
    except (TypeError, ValueError):
        return ""


def _when(record: dict, key: str = "at") -> float:
    """A record's time as an instant; 0.0 when it has no usable time."""
    return gather._iso_ts(record.get(key)) or 0.0


def _tidy(record: dict) -> dict:
    """A listing record in the shape the funnel and this report rely on:
    ``drafts`` maps a draft id to a dict. Anything else in its place would
    make the shared funnel raise, or be read differently by the two."""
    if record.get("record_type") != "handsfree_listed_day":
        return record
    drafts = record.get("drafts")
    drafts = drafts if isinstance(drafts, dict) else {}
    return {**record, "drafts": {k: v if isinstance(v, dict) else {} for k, v in drafts.items()}}


def _median(values: Any) -> Optional[float]:
    vals = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(statistics.median(vals), 1) if vals else None


def _runs(processed: list, today: datetime) -> dict:
    """The server's runs. A full analysis may also write a first response
    (``primary`` false): a second DRAFT of the same run, not another run."""
    runs = [r for r in processed if r.get("primary", True)]
    failed = [r for r in runs if r.get("outcome") == "error"]
    days: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        days[_day(r.get("at"))][str(r.get("outcome") or "queued")] += 1
    out = {"total": len(runs), "failed": len(failed),
           "skipped": sum(r.get("outcome") == "skipped" for r in runs),
           "median_failed_seconds": _median(r.get("processing_seconds") for r in failed),
           "median_write_seconds": _median(r.get("processing_seconds") for r in runs
                                           if r.get("outcome") == "queued"),
           "worst_day": None, "last_failed_day": None, "runs_after_last_failure": None}
    if failed:
        # days[""] holds the runs whose time cannot be read; it is not a day
        worst = max(sorted(d for d in days if d) or [""], key=lambda d: days[d]["error"])
        # Compared as instants: records carry their own UTC offset, and the
        # text of two times with different offsets does not sort by time.
        last = max(failed, key=_when)
        out.update(worst_day={"day": worst, "failed": days[worst]["error"],
                              "total": sum(days[worst].values())},
                   last_failed_day=_day(last.get("at")),
                   runs_after_last_failure=sum(_when(r) > _when(last) for r in runs))
    first = min((d for d in days if d), default=today.strftime("%Y-%m-%d"))
    start = max(datetime.fromisoformat(first).date(), today.date() - timedelta(days=DAILY_DAYS - 1))
    # runs whose time cannot be read: in the totals, but on no day of the chart
    out["undated"] = sum(days.get("", Counter()).values())
    out["daily"] = []
    while start <= today.date():
        c = days.get(start.isoformat(), Counter())
        out["daily"].append({"day": start.isoformat(), "written": c["queued"],
                             "failed": c["error"], "skipped": c["skipped"]})
        start += timedelta(days=1)
    return out


def build_report(posts: list, events: list, *, now: Optional[float] = None) -> dict:
    """Everything the telemetry page shows, from the post and funnel records.

    Counts follow ``handsfree_funnel``: per draft, over the drafts with a
    ``processed`` event that needed a reviewer. Trial drafts and drafts the
    server posted by itself are therefore not in the draft numbers."""
    now_ts = time.time() if now is None else float(now)
    events = [_tidy(r) for r in events]
    ts = gather._iso_ts
    funnel = gather.handsfree_funnel(posts, events, now=now_ts)
    unseen_days = funnel["unseen_backlog"]["after_days"]

    by_kind: dict[str, list] = defaultdict(list)
    for r in events:
        by_kind["listed" if r.get("record_type") == "handsfree_listed_day"
                else str(r.get("kind") or "")].append(r)
    ok_posts = {str(p["draft_id"]): p
                for p in sorted(posts, key=lambda p: _when(p, "posted_at"), reverse=True)
                if p.get("ok") and p.get("draft_id")}          # the first post of a draft wins
    processed = [r for r in by_kind["processed"] if r.get("draft_id") and not r.get("trial")]
    # One processed record per draft, chosen as handsfree_funnel chooses it:
    # the earliest. Every processed record is still a run (see _runs).
    first: dict[str, dict] = {}
    for r in by_kind["processed"]:
        i = str(r.get("draft_id") or "")
        if i and (i not in first or _when(r) < _when(first[i])):
            first[i] = r
    queued = {i: r for i, r in first.items()
              if not r.get("trial") and str(r.get("outcome") or "queued") == "queued"}
    drafts = {i: r for i, r in queued.items()
              if (ok_posts.get(i) or {}).get("via") != "auto_post"}

    listed_by: dict[str, set] = defaultdict(set)
    listed_days: dict[str, set] = defaultdict(set)
    for r in by_kind["listed"]:
        user = str(r.get("user_name") or "anon")
        listed_days[user].update(filter(None, [_day(r.get("date"))]))   # "" is not a day
        # as in handsfree_funnel: a draft counts as shown from a listing that says when
        listed_by[user] |= {str(k) for k, info in r["drafts"].items() if ts(info.get("at")) is not None}
    # As in handsfree_funnel, so every section of the page agrees with the
    # path it draws: a view or a rejection counts only when its time can be
    # read; a removal counts either way.
    timed = {kind: [r for r in by_kind[kind] if ts(r.get("at")) is not None]
             for kind in ("viewed", "rejected")}
    opened = {str(r.get("draft_id")) for r in timed["viewed"]}
    rejected = {str(r.get("draft_id")) for r in timed["rejected"]}
    removed = {str(r.get("draft_id")) for r in by_kind["removed"]}
    shown = opened.union(*listed_by.values())

    case_of = {i: str(r.get("case_nbr") or "") for i, r in drafts.items()}

    def steps(ids: set) -> list[int]:
        """Drafts, or their cases, at each step of the path."""
        return [len(ids), len(ids & shown), len(ids & opened), len(ids & set(ok_posts))]

    def case_steps() -> list[int]:
        every = set(drafts)
        return [len({case_of[i] for i in ids})
                for ids in (every, every & shown, every & opened, every & set(ok_posts))]

    # where each draft is now, with the precedence of handsfree_funnel
    state: Counter = Counter()
    old: dict[str, float] = {}
    for i, r in drafts.items():
        at = ts(r.get("at"))
        if i in ok_posts:
            state["posted"] += 1
        elif i in rejected:
            state["rejected"] += 1
        elif i in removed:
            state["removed"] += 1
        elif i in opened:
            state["opened"] += 1
        elif at is not None and (now_ts - at) / 86400 >= unseen_days:
            state["unopened_old"] += 1
            old[i] = (now_ts - at) / 86400
        else:
            state["unopened_new"] += 1

    def grouped(key: str) -> list[dict]:
        groups: dict[str, set] = defaultdict(set)
        for i, r in drafts.items():
            groups[str(r.get(key) or "")].add(i)
        rows = []
        for name, ids in groups.items():
            written, _, seen, sent = steps(ids)
            rows.append({"name": name, "drafts": written, "cases": len({case_of[i] for i in ids}),
                         "opened": seen, "posted": sent})
        return sorted(rows, key=lambda row: (-row["drafts"], row["name"]))

    # The latest draft(s) of each case, over everything the server queued:
    # a draft it posted by itself is not in the review numbers above, but it
    # is still the case's latest word. Times have one-second precision and a
    # draft id says nothing about order, so drafts written in the same
    # second are all "the latest" rather than one of them at random.
    latest_at: dict[str, float] = {}
    for r in queued.values():
        case = str(r.get("case_nbr") or "")
        latest_at[case] = max(latest_at.get(case, 0.0), _when(r))
    latest: dict[str, list] = defaultdict(list)
    for i, r in sorted(queued.items()):
        case = str(r.get("case_nbr") or "")
        if _when(r) == latest_at[case]:
            latest[case].append(i)
    # A case is waiting when nobody has dealt with ANY of its latest drafts.
    waiting = sorted((ids for ids in latest.values() if all(i in old for i in ids)),
                     key=lambda ids: (-old[ids[0]], case_of[ids[0]]))
    superseded = sum(i not in latest[case_of[i]] for i in old)

    def users_of(kind: str) -> dict[str, set]:
        out: dict[str, set] = defaultdict(set)
        for r in timed[kind]:
            out[str(r.get("user_name") or "anon")].add(str(r.get("draft_id")))
        return out

    views, rejections = users_of("viewed"), users_of("rejected")
    posted_by = Counter(str(p.get("user_name") or "anon") for p in ok_posts.values()
                        if p.get("via") != "auto_post")
    reviewers = [{"account": u, "days": len(listed_days[u]),
                  "shown": len(listed_by[u] | views.get(u, set())),
                  "opened": len(views.get(u, ())), "rejected": len(rejections.get(u, ())),
                  "posted": posted_by[u]}
                 for u in set(listed_days) | set(views) | set(rejections) | set(posted_by)]
    reviewers.sort(key=lambda row: (-row["opened"], -row["shown"], row["account"]))

    post_rows = []
    for p in sorted(ok_posts.values(), key=lambda p: _when(p, "posted_at"), reverse=True):
        edit = p.get("edit") if isinstance(p.get("edit"), dict) else {}
        post_rows.append({"case_nbr": str(p.get("case_nbr") or ""), "day": _day(p.get("posted_at")),
                          "account": str(p.get("user_name") or ""), "type": str(p.get("draft_mode") or ""),
                          "via": str(p.get("via") or ""), "visibility": str(p.get("visibility") or ""),
                          "suggested_lines": edit.get("suggested_lines"),
                          "kept_lines": edit.get("kept_lines"), "added_lines": edit.get("added_count"),
                          # "approximate" / "truncated": summarise_edit bounded the
                          # comparison, so kept and added are not exact counts
                          "comparison": str(edit.get("comparison") or "exact")})

    today = datetime.fromtimestamp(now_ts)
    days = [d for d in (_day(r.get("at") or r.get("date") or r.get("posted_at"))
                        for r in [*events, *posts]) if d]
    return {
        "as_of": datetime.fromtimestamp(now_ts).astimezone().isoformat(timespec="seconds"),
        "first_day": min(days, default=None),
        "records": {"posts": len(posts), "events": len(events)},
        "cases_processed": funnel["processed"]["distinct_cases"],
        "path": {"drafts": [funnel["drafts_for_review"], funnel["reached"],
                            funnel["viewed"], funnel["posted"]],
                 "cases": case_steps()},
        "auto_posted": funnel["processed"]["auto_posted"],
        "trial_drafts": funnel["processed"]["trial_drafts"],
        "failed_posts": sum(not p.get("ok") for p in posts),
        "median_wait_seconds": funnel["turnaround"]["ready_to_first_view"]["median_seconds"],
        "state": {k: state[k] for k in ("posted", "rejected", "removed", "opened",
                                        "unopened_old", "unopened_new")},
        "removed_by_reason": funnel["removed_by_reason"],
        "unseen_after_days": unseen_days,
        "runs": _runs(processed, today),
        "reviewers": reviewers,
        "untracked_drafts": funnel["untracked_drafts"],
        "owners": grouped("owner_name"),
        "types": grouped("mode"),
        "waiting_cases": [{"case_nbr": case_of[ids[0]],
                           "owner": str(drafts[ids[0]].get("owner_name") or ""),
                           "type": str(drafts[ids[0]].get("mode") or ""),
                           "written": _day(drafts[ids[0]].get("at")),
                           "days": int(old[ids[0]]), "shown": any(i in shown for i in ids)}
                          for ids in waiting],
        # unopened drafts this old that a newer draft of the same case followed
        "waiting_superseded": superseded,
        "posts": post_rows,
    }
