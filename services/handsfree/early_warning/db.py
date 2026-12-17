"""
The issue database: every IPS case and customer-found Jira bug seen so far.

One SQLite file on the machine that runs the scans (the Beacon server). Unlike
the review queue, nothing here expires: a case that closed a year ago is what
the next customer's case is compared with.

The file holds customer data. It stays on the machine, outside the repository
and outside the shared folder.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

DB_ENV = "INTELAVATAR_EARLY_WARNING_DB"
_LISTS = ("platforms", "cards", "scenarios", "symptoms", "refs")
_FIELDS = ("key", "source", "project", "customer", "account", "odm", "model", "subject",
           "description", "steps", "platforms", "cards", "os", "build", "frequency", "radio",
           "category", "scenarios", "symptoms", "status", "resolution", "outcome", "linked_key",
           "url", "refs", "created", "updated")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS issues (
    {", ".join(f + (" TEXT PRIMARY KEY" if f == "key" else " TEXT NOT NULL DEFAULT ''") for f in _FIELDS)},
    first_seen TEXT NOT NULL, refreshed TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS issues_linked ON issues(linked_key);
CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, started TEXT NOT NULL,
    since TEXT NOT NULL, ok INTEGER NOT NULL, fetched INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0, changed INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS alerts (
    case_key TEXT NOT NULL, checked TEXT NOT NULL, level TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY (case_key, checked)
);
CREATE TABLE IF NOT EXISTS evidence (
    case_key TEXT PRIMARY KEY, stored TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chains (
    key TEXT PRIMARY KEY, stamp TEXT NOT NULL, stored TEXT NOT NULL, chain TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, raised TEXT NOT NULL, changed TEXT NOT NULL, data TEXT NOT NULL
);
"""


def default_path() -> Path:
    override = os.environ.get(DB_ENV, "").strip()
    if override:
        return Path(override)
    from configs.global_configs import app_config
    base = getattr(app_config, "avatarfiles_dir", None)
    base = Path(base) if base else Path.home() / "Downloads" / "IntelAvatar_files"
    return base / "early_warning" / "issues.db"


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class IssueDb:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(_SCHEMA)

    @contextmanager
    def _connect(self):
        # One short connection per call: the scheduler thread, a case run and
        # the command line may all use the file.
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    # -- issues -------------------------------------------------------------
    def upsert(self, issues: Iterable[dict]) -> tuple[int, int]:
        """(added, changed)"""
        added = changed = 0
        stamp = now()
        cols = ", ".join(_FIELDS)
        with self._connect() as con:
            for issue in issues:
                row = {f: (json.dumps(issue.get(f) or [], ensure_ascii=False) if f in _LISTS
                           else str(issue.get(f) or "")) for f in _FIELDS}
                old = con.execute(f"SELECT {cols} FROM issues WHERE key=?", (row["key"],)).fetchone()
                if old is None:
                    con.execute(f"INSERT INTO issues ({cols}, first_seen, refreshed) "
                                f"VALUES ({', '.join('?' * len(_FIELDS))}, ?, ?)",
                                [row[f] for f in _FIELDS] + [stamp, stamp])
                    added += 1
                elif any(old[f] != row[f] for f in _FIELDS):
                    con.execute(f"UPDATE issues SET {', '.join(f + '=?' for f in _FIELDS)}, refreshed=? "
                                "WHERE key=?", [row[f] for f in _FIELDS] + [stamp, row["key"]])
                    changed += 1
        return added, changed

    @staticmethod
    def _issue(row: sqlite3.Row) -> dict:
        out = {f: row[f] for f in _FIELDS}
        for f in _LISTS:
            out[f] = json.loads(out[f] or "[]")
        return out

    def all_issues(self) -> list[dict]:
        with self._connect() as con:
            return [self._issue(r) for r in con.execute("SELECT * FROM issues")]

    def get(self, key: str) -> Optional[dict]:
        with self._connect() as con:
            r = con.execute("SELECT * FROM issues WHERE key=?", (str(key),)).fetchone()
        return self._issue(r) if r else None

    def version(self) -> tuple:
        """Changes whenever the issues do (the search index is kept on it)."""
        with self._connect() as con:
            return tuple(con.execute("SELECT COUNT(*), MAX(refreshed) FROM issues").fetchone())

    # -- collections ----------------------------------------------------------
    def record_collection(self, source: str, started: str, since: str, *, ok: bool, fetched: int = 0,
                          added: int = 0, changed: int = 0, error: str = "") -> None:
        with self._connect() as con:
            con.execute("INSERT INTO collections (source, started, since, ok, fetched, added, changed, "
                        "error) VALUES (?,?,?,?,?,?,?,?)",
                        (source, started, since, int(ok), fetched, added, changed, error[:500]))

    def last_collection(self, source: str, ok_only: bool = True) -> Optional[dict]:
        with self._connect() as con:
            r = con.execute("SELECT * FROM collections WHERE source=? " + ("AND ok=1 " if ok_only else "")
                            + "ORDER BY id DESC LIMIT 1", (source,)).fetchone()
        return dict(r) if r else None

    # -- case facts -----------------------------------------------------------
    # evidence: what Handsfree found in the logs of a case (causes.evidence_of).
    # The review draft that holds it is deleted after a while; this is kept.
    # chains: the causal chain read from an issue, valid for one stamp.
    def save_evidence(self, case_key: str, data: dict) -> None:
        with self._connect() as con:
            con.execute("INSERT OR REPLACE INTO evidence (case_key, stored, data) VALUES (?,?,?)",
                        (str(case_key), now(), json.dumps(data, ensure_ascii=False)))

    def evidence(self, case_key: str) -> dict:
        with self._connect() as con:
            r = con.execute("SELECT data FROM evidence WHERE case_key=?", (str(case_key),)).fetchone()
        return json.loads(r["data"]) if r else {}

    def save_chain(self, key: str, stamp: str, chain: dict) -> None:
        with self._connect() as con:
            con.execute("INSERT OR REPLACE INTO chains (key, stamp, stored, chain) VALUES (?,?,?,?)",
                        (str(key), stamp, now(), json.dumps(chain, ensure_ascii=False)))

    def chain(self, key: str, stamp: str) -> Optional[dict]:
        with self._connect() as con:
            r = con.execute("SELECT chain FROM chains WHERE key=? AND stamp=?", (str(key), stamp)).fetchone()
        return json.loads(r["chain"]) if r else None

    # -- clusters (cluster.py) --------------------------------------------------
    def save_cluster(self, data: dict, cluster_id: Optional[int] = None) -> tuple[int, str]:
        """(id, when it was raised)"""
        text, stamp = json.dumps(data, ensure_ascii=False), now()
        with self._connect() as con:
            if cluster_id is None:
                return con.execute("INSERT INTO clusters (raised, changed, data) VALUES (?,?,?)",
                                   (stamp, stamp, text)).lastrowid, stamp
            con.execute("UPDATE clusters SET changed=?, data=? WHERE id=? AND data<>?",
                        (stamp, text, cluster_id, text))
            return cluster_id, con.execute("SELECT raised FROM clusters WHERE id=?", (cluster_id,)).fetchone()[0]

    def clusters(self) -> list[dict]:
        """The last one that changed first."""
        with self._connect() as con:
            rows = con.execute("SELECT * FROM clusters ORDER BY changed DESC, id DESC").fetchall()
        return [{**json.loads(r["data"]), "id": r["id"], "raised": r["raised"], "changed": r["changed"]}
                for r in rows]

    # -- alerts ---------------------------------------------------------------
    def record_alert(self, case_key: str, result: dict) -> None:
        with self._connect() as con:
            con.execute("INSERT OR REPLACE INTO alerts (case_key, checked, level, result) VALUES (?,?,?,?)",
                        (str(case_key), result.get("checked_at") or now(), result.get("level") or "none",
                         json.dumps(result, ensure_ascii=False)))

    def alerts(self, limit: int = 100) -> list[dict]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM alerts ORDER BY checked DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "result": json.loads(r["result"])} for r in rows]

    def stats(self) -> dict:
        with self._connect() as con:
            def q(sql):
                return con.execute(sql).fetchall()
            return {
                "path": str(self.path),
                "issues": {r[0]: r[1] for r in q("SELECT source, COUNT(*) FROM issues GROUP BY 1")},
                "first": q("SELECT MIN(created) FROM issues WHERE created<>''")[0][0],
                "last": q("SELECT MAX(created) FROM issues")[0][0],
                "customers": q("SELECT COUNT(DISTINCT customer) FROM issues WHERE customer<>''")[0][0],
                "without": {f: q(f"SELECT COUNT(*) FROM issues WHERE {f} IN ('', '[]')")[0][0]
                            for f in ("customer", "platforms", "cards", "scenarios", "symptoms")},
                "evidence": q("SELECT COUNT(*) FROM evidence")[0][0],
                "chains": q("SELECT COUNT(*) FROM chains")[0][0],
                "clusters": q("SELECT COUNT(*) FROM clusters")[0][0],
                "alerts": {r[0]: r[1] for r in q("SELECT level, COUNT(*) FROM alerts GROUP BY 1")},
            }
