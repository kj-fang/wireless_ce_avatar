"""
Cross-customer early warning from the command line.

    python tools/early_warning.py collect [--only ips|jira]   read what changed (first time: one year)
    python tools/early_warning.py import-jira FILE...         load saved Jira search answers (JSON)
    python tools/early_warning.py import-drafts [FOLDER]      keep the log findings of the review drafts
    python tools/early_warning.py check CASE [--no-ai]        compare one IPS case or stored issue
    python tools/early_warning.py status                      what the database holds
    python tools/early_warning.py alerts [--limit N]          the last warnings
    python tools/early_warning.py clusters                    failures several customers reported

The database is <avatarfiles_dir>/early_warning/issues.db, or the file named
by INTELAVATAR_EARLY_WARNING_DB. `check` only prints; it posts nothing. The
output names customers: do not paste it into a reply.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _set_up(ai: bool):
    """Avatar's key file, and its AI when wanted. No browser is opened."""
    from configs.global_configs import app_config
    from configs.set_up_app import set_up
    set_up(None, prewarm=False)
    return getattr(app_config, "llm_helper", None) if ai else None


def import_drafts(db, folder: Path) -> tuple[int, int]:
    """(drafts read, cases kept). Drafts are deleted after a while; what they
    found in the logs is worth keeping. Only reads the folder. A case that
    has findings already keeps them."""
    from services.handsfree.early_warning import causes
    read, newest = 0, {}
    for path in sorted(folder.glob("*.json")):
        read += 1
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            found = causes.evidence_of(d.get("analysis") or {})
            case, made = str(d["case_nbr"]), str(d.get("created_at") or "")
        except Exception as e:
            print(f"{path.name}: not read ({type(e).__name__})")
            continue
        if found and (case not in newest or made >= newest[case][0]):
            newest[case] = (made, found)
    kept = {c: f for c, (_made, f) in newest.items() if not db.evidence(c)}
    for case, found in kept.items():
        db.save_evidence(case, found)
    return read, len(kept)


def show_cluster(c: dict) -> None:
    for r in c["members"]:
        print(f"     {r['created']}  {r['key']} - {r['customer'] or 'customer not named'} - {r['subject'][:100]}")
    if c.get("at_risk"):
        print("     not reported yet by: " + ", ".join(f"{r['customer']} ({r['issues']} issues on it)" for r in c["at_risk"]))


def show(result: dict) -> None:
    from services.handsfree import early_warning as ew
    print(f"\n{result.get('case', '')}: {ew.headline(result)}")
    if result.get("ai_error"):
        print(f"  AI check failed, compared by wording only: {result['ai_error']}")
    if result.get("cause_error"):
        print(f"  root cause not checked: {result['cause_error']}")
    if result.get("cluster"):
        show_cluster(result["cluster"])
    for m in result.get("matches") or []:
        who = (m["customer"] or "customer not named") + (" (same customer)" if m["same_customer"] else "")
        print(f"\n  [{m['level']}] {m['key']} - {who} - {m['created']} - {m['subject'][:110]}")
        print("     " + ", ".join(f"{n}: {m[n]['state']}" for n in ("platform", "card", "scenario", "symptom")))
        if m["why"]:
            print(f"     why: {m['why']}")
        c = m.get("cause")
        if c:
            print(f"     root cause: {c['verdict'].upper()} - {c['because'] or c['rule']}  (rule: {c['rule']})")
            k = c["known"]
            print(f"       known issue: {k['root_cause']['text'] or 'root cause not recorded'}"
                  + (f" [{k['root_cause']['certainty']}]" if k["root_cause"]["text"] else "")
                  + (f"; failed first: {k['first_fault']['text']}" if k["first_fault"]["text"] else ""))
            for x in c["checks"]:
                mark = {"seen": "+", "contradicted": "-"}.get(x["found"], "?")
                print(f"       {mark} {x['kind']}: {x['expect']}" + (f'  <- {x["origin"]}: "{x["quote"]}"' if x["quote"] else ""))
            if c["next_check"]:
                print(f"       check next: {c['next_check']}")
        print(f"     ended: {m['ending'] or ' / '.join(x for x in (m['status'], m['resolution']) if x) or 'not known'}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("collect"); p.add_argument("--only", choices=("ips", "jira"))
    p = sub.add_parser("import-jira"); p.add_argument("files", nargs="+", type=Path)
    p = sub.add_parser("import-drafts"); p.add_argument("folder", nargs="?", type=Path)
    p = sub.add_parser("check"); p.add_argument("case"); p.add_argument("--no-ai", action="store_true")
    sub.add_parser("status")
    sub.add_parser("clusters")
    p = sub.add_parser("alerts"); p.add_argument("--limit", type=int, default=20)
    a = ap.parse_args(argv)

    from services.handsfree import early_warning as ew
    llm = _set_up(ai=a.cmd == "check" and not a.no_ai) if a.cmd in ("collect", "check") else None
    db = ew.IssueDb()
    if a.cmd == "collect":
        result = ew.collector.collect(db, only=a.only)
        print(ew.collector.summary(result))
        return 0 if all(r["ok"] for r in result.values()) else 1
    if a.cmd == "import-jira":
        issues = ew.sources.read_jira_export(a.files)
        added, changed = db.upsert(issues)
        print(f"{len(issues)} Jira issues read, {added} new, {changed} changed")
    elif a.cmd == "import-drafts":
        from configs.path_configs import HANDSFREE_DIR
        read, kept = import_drafts(db, a.folder or Path(HANDSFREE_DIR) / "queue")
        print(f"{read} drafts read, log findings of {kept} cases kept")
    elif a.cmd == "check":
        issue = db.get(a.case)
        if issue is None or issue["source"] == "ips":
            issue = ew.sources.read_ips_case(a.case) or issue
        if issue is None:
            print(f"{a.case}: not in the database and not in IPS (wireless cases only)")
            return 1
        show(ew.check_issue(db, issue, llm, evidence=db.evidence(issue["key"])))
    elif a.cmd == "status":
        s = db.stats()
        print(f"{s['path']}\nissues: {s['issues']} created {s['first'][:10] if s['first'] else '-'} to "
              f"{s['last'][:10] if s['last'] else '-'}, {s['customers']} customers\nalerts: {s['alerts']}\n"
              f"cases with log findings: {s['evidence']}, causal chains read: {s['chains']}, clusters: {s['clusters']}")
        for source in ew.collector.SOURCES:
            last = db.last_collection(source, ok_only=False)
            print(f"{source}: " + ("never collected" if not last else
                  f"{last['started']} {'ok' if last['ok'] else 'FAILED: ' + last['error']}"))
    elif a.cmd == "clusters":
        for c in db.clusters():
            print(f"\n#{c['id']} raised {c['raised'][:10]}: {len(c['members'])} reports from "
                  f"{', '.join(c['customers'])} on {c['kind']} {c['place']}: {c.get('failure') or 'not confirmed by the AI'}")
            show_cluster(c)
    else:
        for row in db.alerts(a.limit):
            print(f"{row['checked']}  {row['case_key']}: {ew.headline(row['result'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
