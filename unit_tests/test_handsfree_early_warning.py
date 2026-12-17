"""Cross-customer early warning: collect, remember, compare, warn.

All issues here are made up. What must hold: an issue is stored once and kept;
a similar issue of another customer on the same platform and card is warned
about, one on other hardware is only listed; the warning reaches the reviewer
and never the reply text; nothing in it can cost a case its draft.
"""
import json
import os
import shutil
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from services.handsfree import early_warning as ew
from services.handsfree.early_warning import causes, cluster, collector, judge, match, sources
from services.handsfree.early_warning.db import IssueDb
from services.handsfree.early_warning.facts import make_issue


def _issue(key, subject, *, oem="Acmecomp", platform="Lunar Lake", card="BE201", created="2026-01-05 10:00:00",
           description="", **kw):
    return make_issue(key=key, source=kw.pop("source", "ips"), subject=subject,
                      description=description or subject, platform_field=platform, card_field=card,
                      oem=oem, created=created, updated=created, **kw)


KNOWN = _issue("00000001", "Wi-Fi yellow bang in Device Manager after S4 resume stress",
               status="Closed", resolution="Fixed", outcome="Fixed in driver 1.2.3.4")
OTHER_HW = _issue("00000002", "Wi-Fi yellow bang in Device Manager after S4 resume stress, long run",
                  platform="Raptor Lake", card="AX210", oem="Blueberry")
NOISE = [_issue(f"0000001{i}", s, oem="Cedar") for i, s in enumerate(
    ["Headset has no microphone", "Low throughput on 6 GHz", "Question about the regulatory domain",
     "Bluetooth mouse lags", "Cannot install the driver package"])]
NEW = _issue("00000099", "Wi-Fi shows yellow bang after S4 resume", oem="Dandelion", created="2026-06-01 10:00:00")


class _Llm:
    def __init__(self, rows=None, text=None, group=None):
        self.group = group or {"failure": "yellow bang, code X", "belongs": list(range(1, 20)), "why": "w"}
        self.prompts, self.rows, self.text = [], rows, text

    def chat(self, messages, system_content=""):
        self.prompts.append(messages[0]["content"])
        if messages[0]["content"].startswith("These Wi-Fi"):          # cluster.confirm
            if isinstance(self.group, Exception):
                raise self.group
            return json.dumps(self.group)
        if isinstance(self.text, Exception):
            raise self.text
        return self.text if self.text is not None else json.dumps({"matches": self.rows})


def _verdict(key, **kw):
    return {"key": key, "symptom": "same", "scenario": "similar", "related": True,
            "why": "Both lose Wi-Fi after S4.", "ending": "Fixed in 1.2.3.4", **kw}


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.db = IssueDb(self.dir / "issues.db")


class Database(_Base):
    def test_an_issue_is_stored_once_and_updated(self):
        self.assertEqual(self.db.upsert([KNOWN, NEW]), (2, 0))
        self.assertEqual(self.db.upsert([KNOWN]), (0, 0))
        self.assertEqual(self.db.upsert([dict(KNOWN, status="Reopened")]), (0, 1))
        self.assertEqual(self.db.get("00000001")["status"], "Reopened")
        self.assertEqual(self.db.get("00000001")["platforms"], KNOWN["platforms"])


class Collector(_Base):
    def test_first_run_reads_history_then_only_changes(self):
        seen = []
        readers = {"ips": lambda since: seen.append(since) or [KNOWN], "jira": lambda since: []}
        res = collector.collect(self.db, readers=readers)
        self.assertEqual((res["ips"]["ok"], res["ips"]["added"]), (True, 1))
        collector.collect(self.db, readers=readers)
        self.assertIsNone(seen[0])
        self.assertLess(abs(datetime.now() - timedelta(days=sources.OVERLAP_DAYS) - seen[1]), timedelta(minutes=5))

    def test_one_source_failing_does_not_stop_the_other(self):
        def broken(since):
            raise OSError("no network")
        res = collector.collect(self.db, readers={"ips": lambda s: [KNOWN], "jira": broken})
        self.assertTrue(res["ips"]["ok"])
        self.assertFalse(res["jira"]["ok"])
        self.assertIn("no network", collector.summary(res))

    def test_jira_without_a_login_is_reported_not_raised(self):
        with mock.patch.object(sources, "read_ips", return_value=[]):
            res = collector.collect(self.db)
        self.assertIn("not set up", res["jira"]["error"])

    def test_due_once_per_night(self):
        day = datetime(2026, 6, 1, 12, 0)
        self.assertTrue(collector.is_due(self.db, day))                     # never collected
        self.db.record_collection("ips", "2026-06-01 12:00:00", "", ok=True)
        self.assertFalse(collector.is_due(self.db, day.replace(hour=21, minute=59)))
        self.assertTrue(collector.is_due(self.db, day.replace(hour=22)))
        self.db.record_collection("ips", "2026-06-01 22:00:10", "", ok=False, error="x")
        self.assertFalse(collector.is_due(self.db, day.replace(hour=23)))   # just failed
        self.assertTrue(collector.is_due(self.db, datetime(2026, 6, 2, 0, 5)))


class JiraRest(_Base):
    def test_pages_are_followed_and_test_records_dropped(self):
        (self.dir / "jira_login.json").write_text(json.dumps(
            {"site": "https://jira.example.test", "user": "u", "token": "t"}), encoding="utf-8")
        node = lambda key, summary: {"key": key, "fields": {"summary": summary, "description": "",
                                                            "created": "2026-01-01T00:00:00.000+0000"}}
        pages = [{"issues": [node("WIFI-1", "Yellow bang after S4")], "nextPageToken": "n"},
                 {"issues": [node("WIFI-2", "test, please ignore")], "isLast": True}]
        bodies = []

        def post(url, json=None, **kw):
            bodies.append(json)
            return types.SimpleNamespace(status_code=200, json=lambda: pages[len(bodies) - 1])
        got = sources.read_jira(datetime(2026, 5, 1, 22, 0), self.dir, post=post)
        self.assertEqual([i["key"] for i in got], ["WIFI-1"])
        self.assertEqual(got[0]["url"], "https://jira.example.test/browse/WIFI-1")
        self.assertIn('updated >= "2026-05-01 22:00"', bodies[0]["jql"])
        self.assertEqual(bodies[1]["nextPageToken"], "n")

    def test_jira_text_codes_are_taken_out(self):
        got = sources.jira_issue({"key": "WIFI-3", "fields": {
            "summary": "Yellow bang after S4",
            "description": "{color:#ff0000}Wow!{color} see !shot 1.png|width=200! {noformat}code 10{noformat}",
            "customfield_10252": "[~accountid:712020:ab-12] please retest!"}})
        self.assertEqual(got["description"], "Wow! see [image shot 1.png] code 10")
        self.assertEqual(got["outcome"], "@someone please retest!")


class Compare(_Base):
    def setUp(self):
        super().setUp()
        self.db.upsert([KNOWN, OTHER_HW, *NOISE])

    def test_same_platform_and_card_of_another_customer_is_high(self):
        r = ew.check_issue(self.db, NEW, _Llm([_verdict("00000001")]))
        self.assertEqual((r["level"], r["warn"], r["cross_customer"]), ("high", True, True))
        self.assertEqual(r["other_customers"], ["Acmecomp"])
        m = r["matches"][0]
        self.assertEqual((m["key"], m["platform"]["state"], m["card"]["state"]), ("00000001", "same", "same"))
        self.assertEqual(m["ending"], "Fixed in 1.2.3.4")

    def test_other_hardware_is_listed_but_not_warned_about(self):
        r = ew.check_issue(self.db, NEW, _Llm([_verdict("00000002")]))
        self.assertEqual((r["level"], r["warn"], r["cross_customer"]), ("low", False, False))

    def test_one_of_platform_and_card_is_medium(self):
        self.db.upsert([dict(KNOWN, cards=["AX211"])])
        r = ew.check_issue(self.db, NEW, _Llm([_verdict("00000001")]))
        self.assertEqual((r["level"], r["warn"]), ("medium", True))

    def test_the_ai_can_reject_what_the_wording_suggests(self):
        for row in (_verdict("00000001", related=False), _verdict("00000001", symptom="different"),
                    _verdict("00000001", scenario="different")):
            self.assertEqual(ew.check_issue(self.db, NEW, _Llm([row]))["level"], "none")

    def test_without_the_ai_a_close_match_is_marked_as_unconfirmed(self):
        r = ew.check_issue(self.db, NEW, _Llm(text=TimeoutError("slow")))
        self.assertFalse(r["checked_by_ai"])
        self.assertIn("slow", r["ai_error"])
        self.assertNotEqual(r["level"], "high")

    def test_the_same_customer_is_not_another_customer(self):
        r = ew.check_issue(self.db, dict(NEW, customer="Acmecomp"), _Llm([_verdict("00000001")]))
        self.assertEqual((r["warn"], r["cross_customer"], r["matches"][0]["same_customer"]), (True, False, True))

    def test_replaying_history_sees_only_earlier_issues(self):
        r = ew.check_issue(self.db, NEW, _Llm([_verdict("00000001")]), before="2026-01-01 00:00:00")
        self.assertEqual(r["matches"], [])

    def test_an_answer_about_an_unlisted_issue_is_dropped(self):
        self.assertEqual(judge.parse_answer('x {"matches": [{"key": "Z", "related": true}]} bye', ["A"]), {})
        with self.assertRaises(ValueError):
            judge.parse_answer("no idea", ["A"])


class _ThreeAnswers:
    """Answers the three questions: alike? chain of the known issue? tests?"""
    def __init__(self, rows, chain, test, fail=()):
        self.rows, self.chain, self.test, self.fail, self.asked = rows, chain, test, fail, []

    def chat(self, messages, system_content=""):
        p = messages[0]["content"]
        kind = "chains" if p.startswith("You take") else "tests" if p.startswith("You test") else "alike"
        self.asked.append((kind, p))
        if kind in self.fail:
            raise OSError("AI is down")
        return json.dumps({"chains": {"issues": [self.chain]}, "tests": {"tests": [self.test]},
                           "alike": {"matches": self.rows}}[kind])


class RootCause(_Base):
    """Alike is not the same cause: quotes are checked, rules decide."""
    KNOWN = _issue("00000001", KNOWN["subject"], status="Closed", resolution="Fixed",
                   description="After S4 resume the adapter shows a yellow bang. uCode ASSERT 0x1234ABCD was logged.",
                   outcome="Root cause: the firmware image was not reloaded after the power rail dropped\n---\n"
                           "Fixed in driver 1.2.3.4")
    CHAIN = {"key": "00000001", "trigger": {"text": "S4 resume", "quote": "After S4 resume the adapter"},
             "first_fault": {"layer": "firmware", "text": "Firmware not loaded",
                             "quote": "firmware image was not reloaded"},
             "signatures": ["0x1234ABCD", "0xDEADBEEF"], "effect": "yellow bang",
             "root_cause": {"text": "Firmware not reloaded after the rail dropped", "certainty": "confirmed",
                            "quote": "the firmware image was not reloaded after the power rail dropped"},
             "fix": {"text": "driver 1.2.3.4", "quote": "Fixed in driver 1.2.3.4"}}
    LOG = {"reports": [{"root_cause": "The firmware image was not reloaded after resume.", "report": "",
                        "confidence": 90}],
           "asserts": [{"code": "0x1234ABCD", "cpu": "UMAC", "meaning": "RAIL_DROP"}], "driver": "1.2.0.0", "domain": ""}

    def check(self, *checks, evidence=None, chain=None, fail=(), new=NEW, opinion="supported"):
        self.db.upsert([self.KNOWN, *NOISE])
        llm = _ThreeAnswers([_verdict("00000001")], chain or self.CHAIN,
                            {"key": "00000001", "checks": list(checks), "same_cause": opinion, "because": "b",
                             "next_check": "n"}, fail)
        self.llm = llm
        return ew.check_issue(self.db, new, llm, evidence=evidence)

    TRIGGER = {"kind": "trigger", "expect": "S4", "found": "seen", "quote": "yellow bang after S4 resume"}
    SIGNATURE = {"kind": "signature", "expect": "assert", "found": "seen", "quote": "uCode ASSERT 0x1234ABCD"}

    def test_the_same_signature_in_the_log_makes_it_likely(self):
        r = self.check(self.TRIGGER, self.SIGNATURE, evidence=self.LOG)
        self.assertEqual((r["cause"], r["warn"], r["log_evidence"]), ("likely", True, True))
        self.assertEqual(r["matches"][0]["cause"]["checks"][1]["origin"], "log")
        self.assertIn("00000001 (same root cause likely)", ew.headline(r))

    def test_without_the_log_the_same_claim_does_not_count(self):
        r = self.check(self.TRIGGER, self.SIGNATURE)          # the AI "saw" a code the case does not hold
        self.assertEqual(r["cause"], "similar")
        self.assertEqual(r["matches"][0]["cause"]["checks"][1]["found"], "not_shown")
        self.assertTrue(r["warn"])

    def test_the_same_card_is_no_proof(self):
        r = self.check(self.SIGNATURE, {"kind": "component", "expect": "firmware", "found": "seen",
                                        "quote": "firmware image was not reloaded after resume"}, evidence=self.LOG)
        self.assertEqual(r["cause"], "similar")

    def test_the_ai_can_lower_the_verdict_but_not_raise_it(self):
        both = (self.TRIGGER, self.SIGNATURE)
        self.assertEqual(self.check(*both, evidence=self.LOG, opinion="unproven")["cause"], "similar")
        self.assertEqual(self.check(self.TRIGGER, evidence=self.LOG, opinion="supported")["cause"], "similar")

    def test_the_same_cure_confirms_only_an_established_cause(self):
        new = dict(NEW, description="Yellow bang after S4 resume. Gone since we installed driver 1.2.3.4.")
        fix = {"kind": "fix", "expect": "cured", "found": "seen", "quote": "Gone since we installed driver 1.2.3.4"}
        self.assertEqual(self.check(fix, new=new)["cause"], "confirmed")
        unsure = dict(self.CHAIN, root_cause=dict(self.CHAIN["root_cause"], certainty="suspected"))
        self.db = IssueDb(self.dir / "other.db")
        self.assertEqual(self.check(fix, new=new, chain=unsure)["cause"], "similar")

    def test_a_decisive_contradiction_is_said_and_the_warning_stays(self):
        log = dict(self.LOG, reports=[{"root_cause": "Firmware loaded normally; the access point refused the "
                                                     "association.", "report": "", "confidence": 90}], asserts=[])
        against = {"kind": "first_fault", "expect": "firmware is not loaded", "found": "contradicted",
                   "quote": "Firmware loaded normally", "decisive": True}
        r = self.check(self.TRIGGER, against, evidence=log)
        self.assertEqual((r["warn"], r["cause"]), (True, "ruled_out"))
        self.assertIn("another root cause", ew.headline(r))
        # An unsure AI log analysis may not rule anything out.
        log["reports"][0]["confidence"] = 30
        self.assertEqual(self.check(self.TRIGGER, against, evidence=log)["cause"], "similar")
        # Neither may a contradiction nobody can find in the case.
        self.assertEqual(self.check(dict(against, quote="Firmware was fine all the time"))["cause"], "similar")

    def test_links_that_are_not_in_the_record_are_dropped(self):
        c = causes.clean_chain(self.CHAIN, causes.sources_of(self.KNOWN, ended=True))
        self.assertEqual(c["signatures"], ["0x1234ABCD"])
        self.assertEqual(c["root_cause"]["certainty"], "confirmed")
        invented = dict(self.CHAIN, first_fault={"layer": "os", "text": "x", "quote": "the registry was corrupted"})
        self.assertEqual(causes.clean_chain(invented, causes.sources_of(self.KNOWN, ended=True))
                         ["first_fault"], {"text": "", "quote": "", "origin": "", "layer": "unknown"})

    def test_fixed_in_a_version_is_no_root_cause_and_avatar_is_no_person(self):
        for outcome, text, certainty in (
                ("Root cause: This issue is fixed in 24.30 version.", "", ""),
                ("[AI-Avatar preliminary analysis] The firmware image was not reloaded",
                 "Firmware not reloaded", "suspected")):
            issue = dict(self.KNOWN, outcome=outcome)
            raw = dict(self.CHAIN, root_cause={"text": text or "This issue is fixed in 24.30 version.",
                                               "quote": outcome.split("] ")[-1], "certainty": "confirmed"})
            got = causes.clean_chain(raw, causes.sources_of(issue, ended=True))["root_cause"]
            self.assertEqual((got["text"], got["certainty"]), (text, certainty))

    def test_no_recorded_cause_stays_not_proven(self):
        blank = {"text": "", "quote": ""}
        chain = dict(self.CHAIN, first_fault=blank, root_cause=blank, signatures=[])
        self.assertEqual(self.check(self.TRIGGER, self.SIGNATURE, evidence=self.LOG, chain=chain)["cause"], "similar")

    def test_only_what_the_known_issue_records_can_be_the_same(self):
        blank = {"layer": "unknown", "text": "", "quote": ""}
        first = {"kind": "first_fault", "expect": "firmware", "found": "seen",
                 "quote": "firmware image was not reloaded after resume"}
        self.assertEqual(self.check(self.TRIGGER, first, evidence=self.LOG)["cause"], "likely")
        self.db = IssueDb(self.dir / "other.db")
        chain = dict(self.CHAIN, first_fault=blank)
        self.assertEqual(self.check(self.TRIGGER, first, evidence=self.LOG, chain=chain)["cause"], "similar")
        # Another code is not the same signature, whatever the AI says.
        log = dict(self.LOG, asserts=[{"code": "0x5678EF01", "cpu": "UMAC", "meaning": "OTHER"}])
        other = dict(self.SIGNATURE, quote="uCode ASSERT 0x5678EF01 UMAC")
        self.assertEqual(self.check(self.TRIGGER, other, evidence=log, chain=chain)["cause"], "similar")

    def test_the_chain_is_read_once(self):
        self.check(self.TRIGGER)
        self.assertEqual([k for k, _ in self.llm.asked], ["alike", "chains", "tests"])
        self.check(self.TRIGGER)
        self.assertEqual([k for k, _ in self.llm.asked], ["alike", "tests"])

    def test_the_warning_stays_when_the_cause_cannot_be_checked(self):
        for fail in ("chains", "tests"):
            r = self.check(self.TRIGGER, fail=(fail,))
            self.assertEqual((r["level"], r["warn"], r["cause"]), ("high", True, ""))
            self.assertIn("AI is down", r["cause_error"])

    def test_replayed_history_does_not_see_how_the_case_ended(self):
        new = dict(NEW, outcome="Root cause: the firmware image was not reloaded")
        self.db.upsert([self.KNOWN, *NOISE])
        llm = _ThreeAnswers([_verdict("00000001")], self.CHAIN, {"key": "00000001", "checks": []})
        ew.check_issue(self.db, new, llm, before=new["created"])
        tests = next(p for k, p in llm.asked if k == "tests")
        self.assertNotIn("Root cause: the firmware", tests.split("### NEW CASE")[1].split("### KNOWN")[0])

    def test_the_log_code_finds_an_issue_the_wording_does_not(self):
        bug = _issue("00000003", "uCode ASSERT 0x1234ABCD", oem="Elder")
        self.db.upsert([bug, *NOISE])
        new = _issue("00000098", "Laptop cannot go online this morning", created="2026-06-01 10:00:00")
        self.assertNotIn("00000003", ew.check_issue(self.db, new)["looked_at"])
        self.assertIn("00000003", ew.check_issue(self.db, new, evidence=self.LOG)["looked_at"])


class Cluster(_Base):
    """Several customers with one failure on a platform or driver."""
    OTHERS = [_issue("00000003", "Wi-Fi yellow bang after S4", oem="Blueberry", created="2026-04-01 10:00:00"),
              _issue("00000004", "Yellow bang on S4 resume", oem="Acmecomp", created="2026-03-01 10:00:00")]
    ELSE = _issue("00000020", "Headset has no microphone", oem="Elder", created="2026-05-01 10:00:00")

    def find(self, *known, new=NEW, causes_of=None, **kw):
        index = match.Index([*known, self.ELSE, *NOISE])
        rows = [{"key": i["key"], "also": [], "cause": {"verdict": (causes_of or {}).get(i["key"], causes.SIMILAR)}}
                for i in known]
        return cluster.find(index, new, rows, **kw)

    def test_the_threshold_needs_reports_and_customers(self):
        c = self.find(*self.OTHERS)
        self.assertEqual((c["reports"], c["customers"], c["place"]),
                         (3, ["Acmecomp", "Blueberry"], "Lunar Lake"))
        self.assertEqual((c["first"], c["days"]), ("2026-03-01", 92))
        self.assertIsNone(self.find(self.OTHERS[0]))                               # two reports only
        same = [dict(o, customer="Dandelion") for o in self.OTHERS]
        self.assertIsNone(self.find(*same))                                        # three from one customer

    def test_who_works_on_it_and_has_not_reported_it(self):
        c = self.find(*self.OTHERS)
        self.assertEqual([r["customer"] for r in c["at_risk"]], ["Cedar", "Elder"])
        self.assertEqual(c["at_risk"][0]["issues"], len(NOISE))

    def test_another_root_cause_and_old_issues_do_not_count(self):
        self.assertIsNone(self.find(*self.OTHERS, causes_of={"00000003": causes.RULED_OUT}))
        self.assertIsNone(self.find(dict(self.OTHERS[0], created="2025-04-01 10:00:00"), self.OTHERS[1]))

    def test_the_same_driver_is_enough(self):
        self.assertEqual(cluster.releases_of("MHXYZ_24.20.0.3G/24.40.11.1", "Win11 25H2(26200.6584)"), ["24.20", "24.40"])
        other = [dict(o, platforms=["Raptor Lake"], build="WLAN_24.40.0.4") for o in self.OTHERS]
        new = dict(NEW, build="24.40.1.1")
        self.assertEqual(self.find(*other, new=new)["place"], "24.40")
        self.assertIsNone(self.find(*other, new=NEW))
        self.assertEqual(self.find(*other, new=NEW, evidence={"driver": "24.40.0.4"})["kind"], "driver")  # from the log

    def test_an_account_that_is_no_known_customer_is_not_counted(self):
        factory = [dict(o, customer="", account="Factory Ltd") for o in self.OTHERS]
        self.assertIsNone(self.find(*factory))

    def test_a_case_and_its_bug_are_one_report(self):
        bug = _issue("WIFI-1", "Yellow bang on S4 resume", oem="", source="jira", created="2026-03-02 10:00:00")
        case = dict(self.OTHERS[1], linked_key="WIFI-1")
        self.db.upsert([case, bug, *NOISE])
        r = ew.check_issue(self.db, NEW, _Llm([_verdict("00000004"), _verdict("WIFI-1")]))
        self.assertIsNone(r["cluster"])

    def test_a_copy_or_an_unlinked_bug_is_the_same_report(self):
        title = "[Dandelion][Rose] Wi-Fi shows yellow bang after S4 resume on the line"
        copy = _issue("00000005", f"(Copy Of 00000006) {title}", oem="Dandelion", created="2026-05-09 10:00:00")
        bug = _issue("WIFI-2", f"{title} 0x1234ABCD", oem="Dandelion", source="jira", created="2026-05-03 10:00:00")
        new = dict(NEW, subject=title)
        self.assertIsNone(self.find(copy, bug, self.OTHERS[0], new=new))          # two reports, not four
        c = self.find(copy, bug, *self.OTHERS, new=new)
        self.assertEqual((c["reports"], c["members"][-1]["also"]), (3, ["00000005", "00000099"]))
        self.assertEqual(c["members"][-1]["cause"], "this case")

    def test_a_cluster_is_raised_once_and_grows(self):
        self.db.upsert([*self.OTHERS, self.ELSE, *NOISE])
        def run(key, oem, *alike, title="Wi-Fi shows yellow bang after S4"):
            case = _issue(key, title, oem=oem, created="2026-06-01 10:00:00")
            a = types.SimpleNamespace(**{**vars(CaseRun.ANALYSIS), "case_nbr": key})
            with mock.patch.object(sources, "read_ips_case", return_value=case):
                return ew.check_case(a, _Llm([_verdict(k) for k in alike], group=group), self.db)["cluster"]
        group = {"failure": "yellow bang, code X", "belongs": list(range(1, 20)), "why": "w", "same_as": 1}
        first = run("00000099", "Dandelion", "00000003", "00000004")
        self.assertEqual((first["event"], first["reports"]), (cluster.NEW, 3))
        self.assertEqual(run("00000099", "Dandelion", "00000003", "00000004")["event"], cluster.KNOWN)
        again = run("00000098", "Dandelion", "00000003", "00000004", "00000099", title="No WLAN once S4 cycling ends")
        self.assertEqual(again["event"], cluster.GROWN)
        joined = run("00000097", "Elder", "00000003", "00000004", "00000099")
        self.assertEqual((joined["event"], joined["joined"], joined["id"]), (cluster.NEW_CUSTOMER, ["Elder"], first["id"]))
        self.assertNotIn("Elder", [r["customer"] for r in joined["at_risk"]])
        self.assertEqual(len(self.db.clusters()), 1)
        self.assertEqual(len(self.db.clusters()[0]["members"]), 5)
        group["same_as"] = 0                        # shares two reports, but it is another failure
        other = run("00000096", "Elder", "00000003", "00000004", title="Yellow bang on the adapter, S4 hibernate loop")
        self.assertEqual((other["event"], len(self.db.clusters())), (cluster.NEW, 2))

    def test_the_group_must_share_one_specific_failure(self):
        self.db.upsert([*self.OTHERS, *NOISE])
        def run(group):
            return ew.check_issue(self.db, NEW, _Llm([_verdict("00000003"), _verdict("00000004")], group=group))["cluster"]
        self.assertEqual(run({"failure": "Code X", "belongs": [1, 2, 3], "why": "w"})["failure"], "Code X")
        self.assertIsNone(run({"failure": "", "belongs": [1, 2, 3], "why": "only a yellow bang"}))
        self.assertIsNone(run({"failure": "Code X", "belongs": [1, 2], "why": "w"}))       # below the threshold again
        self.assertIsNone(run({"failure": "Code X", "belongs": [2, 3, 4], "why": "w"}))    # not this case
        kept = run(OSError("AI is down"))
        self.assertEqual((kept["reports"], "AI is down" in kept["error"]), (3, True))

    def test_a_shared_driver_on_other_hardware_is_a_warning(self):
        far = [dict(o, platforms=["Raptor Lake"], cards=["AX210"], build="24.40.0.4") for o in self.OTHERS]
        self.db.upsert([*far, *NOISE])
        r = ew.check_issue(self.db, dict(NEW, build="24.40.0.4"), _Llm([_verdict(o["key"]) for o in far]))
        self.assertEqual((r["warn"], r["level"], r["cluster"]["kind"]), (True, "medium", "driver"))
        self.assertIn("3 reports", ew.headline(r))

    def test_wording_alone_makes_no_cluster(self):
        self.db.upsert([*self.OTHERS, *NOISE])
        self.assertIsNone(ew.check_issue(self.db, NEW, None)["cluster"])


class Tool(_Base):
    def test_log_findings_of_old_drafts_can_be_loaded(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "tools" / "early_warning.py"
        spec = importlib.util.spec_from_file_location("early_warning_tool", path)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        folder = self.dir / "queue"
        folder.mkdir()
        report = lambda text, conf: {"incidents": [{"report": {"root_cause_summary": text, "confidence_score": conf}}]}
        for name, rec in (("a", {"case_nbr": "00000021", "created_at": "2026-02-01", "analysis": report("old", 50)}),
                          ("b", {"case_nbr": "00000021", "created_at": "2026-02-03", "analysis": report("new", 80)}),
                          ("c", {"case_nbr": "00000022", "created_at": "2026-02-01", "analysis": {}})):
            (folder / f"{name}.json").write_text(json.dumps(rec), encoding="utf-8")
        (folder / "d.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(tool.import_drafts(self.db, folder), (4, 1))
        self.assertEqual(self.db.evidence("00000021")["reports"][0]["root_cause"], "new")
        # What is already kept is not replaced by an old draft.
        self.db.save_evidence("00000021", {"reports": [], "asserts": [{"code": "0x1"}]})
        tool.import_drafts(self.db, folder)
        self.assertEqual(self.db.evidence("00000021")["asserts"], [{"code": "0x1"}])


class CaseRun(_Base):
    ANALYSIS = types.SimpleNamespace(case_nbr="00000099", source="ips", subject=NEW["subject"],
                                     description=NEW["description"], subcategory="", env_detail={
                                         "OEM": "Dandelion", "Platforms": "Lunar Lake", "Tested Hardware": "BE201"})

    def test_a_new_case_is_compared_and_remembered(self):
        self.db.upsert([KNOWN, *NOISE])
        with mock.patch.object(sources, "read_ips_case", return_value=NEW):
            r = ew.check_case(self.ANALYSIS, _Llm([_verdict("00000001")]), self.db)
        self.assertEqual(r["level"], "high")
        self.assertIsNotNone(self.db.get("00000099"))
        self.assertEqual(self.db.alerts()[0]["case_key"], "00000099")

    def test_what_the_logs_showed_is_kept_for_the_next_case(self):
        """The review draft is deleted after a while; the finding is not."""
        a = types.SimpleNamespace(**vars(self.ANALYSIS), driver_version="1.2.0.0", issue_domain="Yellow Bang",
                                  incidents=[types.SimpleNamespace(report={
                                      "root_cause_summary": "Firmware not reloaded", "confidence_score": 90,
                                      "markdown_summary": "..."})],
                                  echo_insights=[{"code": "0x1234ABCD", "source": "wrt_log", "cpu": "UMAC"},
                                                 {"code": "0x99999999", "source": "agent_text"}])
        with mock.patch.object(sources, "read_ips_case", return_value=None):
            ew.check_case(a, None, self.db)
        kept = self.db.evidence("00000099")
        self.assertEqual([x["code"] for x in kept["asserts"]], ["0x1234ABCD"])     # only what the log itself says
        self.assertEqual((kept["driver"], kept["reports"][0]["confidence"]), ("1.2.0.0", 90))
        self.assertEqual(self.db.evidence("00000098"), {})

    def test_snowflake_behind_uses_the_case_as_beacon_read_it(self):
        self.db.upsert([KNOWN, *NOISE])
        for answer in ({"return_value": None}, {"side_effect": OSError("down")}):
            with mock.patch.object(sources, "read_ips_case", **answer):
                r = ew.check_case(self.ANALYSIS, _Llm([_verdict("00000001")]), self.db)
            self.assertEqual(r["level"], "high")
        self.assertIsNone(self.db.get("00000099"))

    def test_never_raises(self):
        self.assertEqual(ew.check_case(self.ANALYSIS, None, self.db)["status"], "empty")
        self.db.upsert([KNOWN])
        with mock.patch.object(match, "index_for", side_effect=RuntimeError("broken")), \
                mock.patch.object(sources, "read_ips_case", return_value=None):
            self.assertEqual(ew.check_case(self.ANALYSIS, None, self.db)["status"], "error")


class InBeacon(_Base):
    """The setting, the queue row, the reply text and the nightly collection."""

    def setUp(self):
        super().setUp()
        from services.handsfree.queue import HandsfreeStore
        env = mock.patch.dict(os.environ, {"INTELAVATAR_HANDSFREE_DIR": str(self.dir / "hf"),
                                           "INTELAVATAR_EARLY_WARNING_DB": str(self.dir / "issues.db")})
        env.start()
        self.addCleanup(env.stop)
        self.store = HandsfreeStore(self.dir / "hf")

    def test_off_by_default(self):
        self.assertFalse(self.store.load_config()["early_warning"])

    def test_the_warning_is_never_in_the_reply(self):
        from services.handsfree.composer import compose
        from services.handsfree.runner import CaseAnalysis
        self.db.upsert([KNOWN, *NOISE])
        warning = ew.check_issue(self.db, NEW, _Llm([_verdict("00000001")]))
        for mode in ("request_logs", "request_info", "first_response", "full_analysis", "question"):
            a = CaseAnalysis(case_nbr="00000099", case_id="", subject="s", description="d")
            a.mode, a.early_warning = mode, warning
            draft = compose(a)
            for text in (draft["plain"], draft["html"]):
                self.assertNotIn("Acmecomp", text, mode)
                self.assertNotIn("00000001", text, mode)

    def test_the_queue_row_says_that_a_similar_issue_is_known(self):
        self.db.upsert([KNOWN, OTHER_HW, *NOISE])
        for key, shown in (("00000001", True), ("00000002", False)):
            warning = ew.check_issue(self.db, NEW, _Llm([_verdict(key)]))
            rec = self.store.enqueue(case_nbr="00000099", case_id="", subject="s", draft_plain="p", draft_html="h",
                                     confidence=None, mode="request_logs", analysis={"early_warning": warning})
            row = next(r for r in self.store.list_drafts() if r["draft_id"] == rec["draft_id"])
            self.assertEqual(bool(row["early_warning"]), shown)

    def test_nightly_collection_only_when_on_and_on_the_server(self):
        from services.handsfree import scheduler
        with mock.patch.object(scheduler, "_store", return_value=self.store), \
                mock.patch.object(collector, "collect", return_value={}) as collect:
            with mock.patch.object(scheduler, "can_schedule_here", return_value=True):
                self.assertFalse(scheduler.maybe_collect_early_warning())
                self.store.save_config({"early_warning": True})
                self.assertTrue(scheduler.maybe_collect_early_warning())
                collect.side_effect = RuntimeError("broken")
                self.assertFalse(scheduler.maybe_collect_early_warning())
            with mock.patch.object(scheduler, "can_schedule_here", return_value=False):
                self.assertFalse(scheduler.maybe_collect_early_warning())
            self.assertEqual(collect.call_count, 2)


class TestMode(_Base):
    """tools/early_warning_test_mode.py: works on copies, posts nothing."""

    def test_prepare(self):
        from tools import early_warning_test_mode as mode
        self.db.upsert([KNOWN])
        env, count = mode.prepare(self.db.path)
        self.assertEqual(count, 1)
        folder = self.db.path.parent / "test_mode"
        self.assertEqual(env["INTELAVATAR_HANDSFREE_DIR"], str(folder / "handsfree"))
        IssueDb(folder / "issues.db").upsert([OTHER_HW])
        self.assertIsNone(self.db.get(OTHER_HW["key"]))         # the real one is left alone

        from services.handsfree.queue import HandsfreeStore
        store = HandsfreeStore(folder / "handsfree")
        store.save_config({"dry_run": False, "trial_mode": False})
        mode.prepare(self.db.path)                              # on again at every start
        cfg = HandsfreeStore(folder / "handsfree").load_config()
        self.assertEqual((cfg["dry_run"], cfg["trial_mode"], cfg["early_warning"]), (True, True, True))

    def test_running_avatar_is_left_alone(self):
        from tools import early_warning_test_mode as mode
        with mock.patch("utils.instance_utils.check_already_running", return_value={"url": "u"}), \
                mock.patch.object(mode, "prepare") as prepare, mock.patch("builtins.print"):
            self.assertEqual(mode.main(), 1)
        prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
