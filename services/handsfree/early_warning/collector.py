"""
Keep the issue database up to date: once a night, read what changed.

Runs on the Beacon server, in the scheduler thread, shortly before the nightly
round, so the round's new cases are compared with the newest issues. The first
run reads a year of history.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from . import sources
from .db import IssueDb, now

COLLECT_HOUR = 22         # the nightly round starts at 23:00 (scheduler._NIGHTLY_HOUR)
RETRY_AFTER = timedelta(hours=2)
SOURCES = ("ips", "jira")
_FMT = "%Y-%m-%d %H:%M:%S"


def collect(db: Optional[IssueDb] = None, only: Optional[str] = None, readers: Optional[dict] = None) -> dict:
    """{source: {ok, fetched, added, changed, error}}. One source failing
    does not stop the other; a source picks up where its last good run
    started."""
    db = db or IssueDb()
    readers = readers or {"ips": sources.read_ips,
                          "jira": lambda since: sources.read_jira(since, db.path.parent)}
    out = {}
    for name in SOURCES:
        if only and name != only:
            continue
        started = now()
        last = db.last_collection(name)
        since = (datetime.strptime(last["started"], _FMT) - timedelta(days=sources.OVERLAP_DAYS)
                 if last else None)
        res = {"ok": False, "fetched": 0, "added": 0, "changed": 0, "error": ""}
        try:
            issues = readers[name](since)
            res["fetched"] = len(issues)
            res["added"], res["changed"] = db.upsert(issues)
            res["ok"] = True
        except sources.JiraNotConfigured as e:
            res["error"] = f"Jira is not set up on this PC ({e})"
        except Exception as e:
            res["error"] = f"{type(e).__name__}: {e}"
        db.record_collection(name, started, since.strftime(_FMT) if since else "", **res)
        out[name] = res
    return out


def is_due(db: IssueDb, moment: Optional[datetime] = None) -> bool:
    """True from 22:00 on, once per night, again two hours after a night in
    which IPS could not be read. Never collected yet: at once."""
    moment = moment or datetime.now()
    good = db.last_collection("ips")
    tried = db.last_collection("ips", ok_only=False)
    if tried and not tried["ok"] and moment - datetime.strptime(tried["started"], _FMT) < RETRY_AFTER:
        return False
    if good is None:
        return True
    slot = moment.replace(hour=COLLECT_HOUR, minute=0, second=0, microsecond=0)
    if moment < slot:
        slot -= timedelta(days=1)
    return datetime.strptime(good["started"], _FMT) < slot


def summary(result: dict) -> str:
    return "; ".join(
        f"{name.upper()}: " + (f"{r['fetched']} read, {r['added']} new, {r['changed']} changed"
                               if r["ok"] else f"failed: {r['error']}")
        for name, r in result.items())
