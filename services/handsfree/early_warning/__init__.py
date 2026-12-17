"""
Cross-customer early warning.

Every night the Beacon server copies the wireless IPS cases and the
customer-found Jira bugs that changed into a database of its own (collector.py,
sources.py, db.py). When Beacon then analyses a case, check_case() looks for
issues other customers already reported: same platform, same Wi-Fi card,
similar test scenario, similar fail symptom.

    facts.py      names every issue's platform, card, scenario, symptom
    match.py      short list by rule
    judge.py      the AI reads the short list: really alike?
    causes.py     alike is not the same cause: causal chains, tested against
                  what Handsfree found in the logs of the new case
    cluster.py    several customers with the same failure on one platform or
                  driver: the threshold, and who else works on it
    check_case()  decides the level of the warning

The warning is for the reviewer ONLY. It names other customers and quotes
their cases, so it is kept beside the draft (analysis["early_warning"]) and
never inside the draft text, which may be sent to the customer.

Levels:
    high    symptom and scenario are alike, on the same platform AND card
    medium  symptom and scenario are alike, on the same platform OR card
    low     symptom and scenario are alike, but platform and card are other
            ones or not known: listed, not warned about (WARN)
    none    nothing that qualifies
A cluster (cluster.py) is at least "medium", also when its issues share only
the driver. The level says how alike two issues are. "cause" on each match says what is
known about the root cause: confirmed, likely, similar (not proven) or
ruled_out. It is a label on the warning and never takes one away.
"""

from __future__ import annotations

from typing import Optional

from . import causes, cluster, collector, judge, match, sources
from .db import IssueDb, now
from .facts import make_issue

WARN = ("high", "medium")
SHORT_LIST = 15
MAX_SHOWN = 5
MIN_SCORE = 0.16          # below this the wording has next to nothing in common
# Without the AI only a close match in wording counts, and never as "high".
RULE_ONLY_TEXT = 0.45
RULE_ONLY_TAGS = 0.5


def issue_from_analysis(analysis) -> dict:
    """The case as Beacon read it, for a case Snowflake does not have yet."""
    env = analysis.env_detail or {}
    get = lambda name: next((v for k, v in env.items() if k.startswith(name) and v), "")
    return make_issue(
        key=str(analysis.case_nbr), source="ips", subject=analysis.subject,
        description=analysis.description, steps=get("Steps to reproduce"),
        platform_field=get("Platforms") or get("Target Processor"), card_field=get("Tested Hardware"),
        oem=get("OEM"), odm=get("ODM"), model=get("Computer Model"), subcategory=analysis.subcategory,
        os_name=get("Operating System"), build=get("Found In Build"), frequency=get("Frequency"))


_ORDER = ("high", "medium", "low")
_CAUSE_ORDER = (causes.CONFIRMED, causes.LIKELY, causes.SIMILAR, "", causes.RULED_OUT)


def cause_of(m: dict) -> str:
    """The verdict on the root cause; "" when it was not looked at."""
    return (m.get("cause") or {}).get("verdict") or ""


def warned_of(matches: list[dict]) -> list[dict]:
    return [m for m in matches if m["level"] in WARN]


def _with_log_codes(issue: dict, evidence: dict) -> dict:
    """The case with the assert codes of its driver log, for the search: the
    customer wrote "Wi-Fi is gone", the known bug is titled with the code."""
    codes = " ".join(a["code"] for a in evidence.get("asserts") or [])
    return dict(issue, description=f"{codes}\n{issue['description']}") if codes else issue


def _level(platform: str, card: str) -> str:
    same = (platform == "same") + (card == "same")
    return {2: "high", 1: "medium"}.get(same, "low")


def evaluate(index: match.Index, issue: dict, candidates: list[dict],
             verdicts: Optional[dict]) -> list[dict]:
    """The candidates that qualify, strongest first. Pure."""
    out = []
    for c in candidates:
        other, parts = c["issue"], c["parts"]
        facts = match.compare(issue, other)
        if verdicts is not None:
            v = verdicts.get(other["key"])
            if not v or not v["related"] or v["symptom"] not in judge.SAME or v["scenario"] not in judge.SAME:
                continue
            level = _level(facts["platform"]["state"], facts["card"]["state"])
        else:
            if not c["cited"] and (parts["text"] < RULE_ONLY_TEXT or parts["symptom"] < RULE_ONLY_TAGS):
                continue
            v = {"symptom": "similar" if parts["symptom"] >= RULE_ONLY_TAGS else "unknown",
                 "scenario": "similar" if parts["scenario"] >= RULE_ONLY_TAGS else "unknown",
                 "why": "", "ending": ""}
            level = _level(facts["platform"]["state"], facts["card"]["state"])
            level = "medium" if level == "high" else level
        out.append({
            "key": other["key"], "also": c["also"], "source": other["source"], "url": other["url"],
            "level": level, "score": c["score"], "cited": c["cited"],
            "customer": index.customer(other), "same_customer": index.same_customer(issue, other),
            "model": other["model"], "subject": other["subject"], "created": other["created"][:10],
            "build": other["build"], "status": other["status"], "resolution": other["resolution"],
            "platform": facts["platform"], "card": facts["card"],
            "scenario": {"state": v["scenario"], "new": issue["scenarios"], "known": other["scenarios"]},
            "symptom": {"state": v["symptom"], "new": issue["symptoms"], "known": other["symptoms"]},
            "why": v["why"], "ending": v["ending"],
        })
    out.sort(key=lambda m: (_ORDER.index(m["level"]), m["same_customer"] is True, -m["score"]))
    return out


def check_issue(db: IssueDb, issue: dict, llm=None, before: str = "",
                evidence: Optional[dict] = None) -> dict:
    """Compare one issue with the database. before: use only issues created
    earlier (to replay history). evidence: what the logs of the case showed
    (causes.evidence_of)."""
    index = match.index_for(db)
    evidence = evidence or {}
    searched = _with_log_codes(issue, evidence)
    candidates = [c for c in index.search(searched, SHORT_LIST, before)
                  if c["score"] >= MIN_SCORE]
    verdicts, ai_error, cause_error = None, "", ""
    try:
        verdicts = judge.ask(llm, searched, candidates)
    except Exception as e:
        ai_error = f"{type(e).__name__}: {e}"[:300]
    matches = evaluate(index, issue, candidates, verdicts)
    if verdicts is not None:
        try:
            causes.reason(llm, db, issue, matches[:MAX_SHOWN], evidence=evidence, issues=index.issues,
                          family=index.family, replay=bool(before))
        except Exception as e:
            cause_error = f"{type(e).__name__}: {e}"[:300]
        shown = matches[:MAX_SHOWN]
        shown.sort(key=lambda m: _CAUSE_ORDER.index(cause_of(m)))
        matches = shown + matches[MAX_SHOWN:]
    found = None
    if verdicts is not None:            # wording alone is too weak to count reports on
        found = cluster.find(index, issue, matches, evidence=evidence, evidence_of=db.evidence)
        if found:
            try:
                found = cluster.confirm(llm, index, issue, found, db.clusters())
            except Exception as e:      # shown all the same, as not confirmed
                found["error"] = f"{type(e).__name__}: {e}"[:300]
    warned = warned_of(matches)
    others = sorted({m["customer"] for m in warned if m["customer"] and m["same_customer"] is False})
    level = min((m["level"] for m in matches), key=_ORDER.index, default="none")
    if found and level not in WARN:
        level = "medium"                # other hardware, but the same driver at several customers
    return {
        "status": "checked", "checked_at": now(), "case": issue["key"],
        "level": level, "warn": bool(warned or found), "cause": cause_of(warned[0]) if warned else "", "cause_error": cause_error,
        "log_evidence": bool(evidence), "cluster": found,
        "cross_customer": bool(others), "other_customers": others,
        "checked_by_ai": verdicts is not None or not candidates, "ai_error": ai_error,
        "customer": index.customer(issue), "platforms": issue["platforms"], "cards": issue["cards"],
        "scenarios": issue["scenarios"], "symptoms": issue["symptoms"],
        "matches": matches[:MAX_SHOWN], "more": max(0, len(matches) - MAX_SHOWN),
        "compared_with": len(index.issues), "looked_at": [c["issue"]["key"] for c in candidates],
    }


def headline(result: dict) -> str:
    """One line for the run log."""
    if result.get("status") != "checked":
        return f"not checked ({result.get('error') or result.get('status')})"
    if not result["warn"]:
        return f"no similar issue on this platform or card ({result['compared_with']} issues compared)"
    warned = warned_of(result["matches"])
    if not warned:
        return f"{result['level']} - {cluster.line(result['cluster'])}"
    says = {causes.CONFIRMED: "same root cause confirmed", causes.LIKELY: "same root cause likely",
            causes.SIMILAR: "root cause not proven", causes.RULED_OUT: "probably another root cause",
            "": "root cause not checked"}
    keys = ", ".join(f"{m['key']} ({says[cause_of(m)]})" for m in warned)
    who = (f"other customers: {', '.join(result['other_customers'])}" if result["cross_customer"]
           else "the same customer" if all(m["same_customer"] for m in warned) else "customer not named")
    text = f"{result['level']} - similar to {keys}; {who}"
    return f"{text}; {cluster.line(result['cluster'])}" if result.get("cluster") else text


def check_case(analysis, llm=None, db: Optional[IssueDb] = None) -> dict:
    """The warning for a case Beacon just analysed. Never raises: a warning
    that cannot be made must not cost the case its draft."""
    try:
        db = db or IssueDb()
        # Kept for good, also when nothing is compared: it is what the next
        # customer's case is tested against. The draft is deleted after a while.
        evidence = causes.evidence_of(analysis)
        if evidence:
            db.save_evidence(str(analysis.case_nbr), evidence)
        if not db.version()[0]:
            return {"status": "empty", "error": "the issue database is empty: no collection has run yet"}
        issue = None
        if analysis.source != "email":
            try:
                issue = sources.read_ips_case(analysis.case_nbr)
            except Exception as e:
                print(f"[handsfree.early_warning] {analysis.case_nbr}: Snowflake not read ({e}); "
                      "using the case as Beacon read it")
        if issue:
            # Two customers can report the same thing on the same day: the
            # second case has to find the first before the nightly collection.
            db.upsert([issue])
        else:
            issue = issue_from_analysis(analysis)
        result = check_issue(db, issue, llm, evidence=evidence)
        if result["cluster"]:
            result["cluster"] = cluster.remember(db, result["cluster"])
        db.record_alert(issue["key"], result)
        return result
    except Exception as e:
        print(f"[handsfree.early_warning] {getattr(analysis, 'case_nbr', '?')}: {type(e).__name__}: {e}")
        return {"status": "error", "error": f"{type(e).__name__}: {e}"[:300]}
