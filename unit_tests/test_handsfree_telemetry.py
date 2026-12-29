"""Unit tests for the live telemetry page: the reader and report in
``services.handsfree.telemetry`` and the routes ``/handsfree/telemetry`` and
``/handsfree/telemetry/data``.

Nothing here touches the shared Gather folder: the reader tests pin the root
to a temp directory, and the route tests replace ``snapshot``.
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from blueprints.handsfree.handsfree_routes import handsfree_bp
from services import gather_service as gather
from services.handsfree import telemetry
from unit_tests.base_test import BaseTestCase

NOW = datetime(2026, 12, 17, 12, 0).astimezone()


def _at(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _processed(draft_id, days_ago, case="01000001", outcome="queued", **extra):
    return {"record_type": "handsfree_event", "kind": "processed", "draft_id": draft_id,
            "case_nbr": case, "at": _at(days_ago), "outcome": outcome, "primary": True,
            "mode": "request_info", "owner_name": "Owner One", "processing_seconds": 100,
            "trigger": "single-case", "source": "ips", "user_name": "server", **extra}


def _event(kind, draft_id, days_ago, user="rev", **extra):
    return {"record_type": "handsfree_event", "kind": kind, "draft_id": draft_id,
            "at": _at(days_ago), "user_name": user, **extra}


def _listed(user, *draft_ids):
    return {"record_type": "handsfree_listed_day", "user_name": user, "date": _at(1)[:10],
            "drafts": {d: {"at": _at(1)} for d in draft_ids}}


def _post(draft_id, days_ago, case="01000001", via="beacon_page", ok=True, user="rev"):
    return {"record_type": "handsfree_post", "draft_id": draft_id, "case_nbr": case, "ok": ok,
            "via": via, "posted_at": _at(days_ago), "user_name": user, "draft_mode": "request_info",
            "visibility": "external", "suggested": {"text": "secret", "lines": 10},
            "posted": {"text": "secret", "lines": 4},
            "edit": {"changed": True, "suggested_lines": 10, "kept_lines": 4, "added_count": 1,
                     "removed_lines": ["secret"], "added_lines": ["secret"]}}


class TestTelemetryReport(unittest.TestCase):
    def _report(self, events, posts=()):
        return telemetry.build_report(list(posts), list(events), now=NOW.timestamp())

    def test_every_draft_is_in_exactly_one_state(self):
        """Posted, rejected, removed, opened, waiting long, waiting briefly: one draft each."""
        events = [_processed(d, 5, case=f"0100000{i}") for i, d in enumerate("ABCDE")]
        events += [_processed("F", 1, case="01000009"), _event("rejected", "B", 4),
                   _event("removed", "C", 4, reason="case_closed"), _event("viewed", "A", 4),
                   _event("viewed", "D", 4), _listed("other", "B", "E")]
        r = self._report(events, [_post("A", 3)])
        self.assertEqual(r["state"], {"posted": 1, "rejected": 1, "removed": 1, "opened": 1,
                                      "unopened_old": 1, "unopened_new": 1})
        self.assertEqual(sum(r["state"].values()), r["path"]["drafts"][0])
        self.assertEqual(r["path"], {"drafts": [6, 4, 2, 1], "cases": [6, 4, 2, 1]})
        self.assertEqual(r["removed_by_reason"], {"case_closed": 1})

    def test_states_agree_with_the_published_funnel(self):
        events = [_processed("A", 9), _processed("B", 8), _processed("C", 1),
                  _event("viewed", "C", 1), _event("rejected", "A", 7)]
        r = self._report(events)
        funnel = gather.handsfree_funnel([], events, now=NOW.timestamp())
        s = r["state"]
        self.assertEqual(s["unopened_old"], funnel["unseen_backlog"]["count"])
        self.assertEqual(s["opened"] + s["unopened_old"] + s["unopened_new"], funnel["pending"])

    def test_second_draft_of_a_run_is_a_draft_but_not_a_run(self):
        """A full analysis that also writes a first response is one run, two drafts."""
        r = self._report([_processed("A", 2, mode="full"),
                          _processed("B", 2, mode="first_response", primary=False),
                          _processed("X", 1, outcome="error", processing_seconds=30)])
        self.assertEqual(r["path"]["drafts"][0], 2)
        self.assertEqual((r["runs"]["total"], r["runs"]["failed"]), (2, 1))
        self.assertEqual(sum(d["written"] + d["failed"] + d["skipped"] for d in r["runs"]["daily"]), 2)

    def test_trial_and_automatic_posts_are_left_out_of_the_drafts(self):
        r = self._report([_processed("A", 5), _processed("T", 5, trial=True), _processed("S", 5)],
                         [_post("S", 5, via="auto_post", user="server")])
        self.assertEqual(r["path"]["drafts"], [1, 0, 0, 0])
        self.assertEqual((r["auto_posted"], r["trial_drafts"]), (1, 1))
        self.assertEqual(r["reviewers"], [])          # the server is not a reviewer
        self.assertEqual(len(r["posts"]), 1)

    def test_waiting_cases_lists_only_the_newest_draft_of_a_case(self):
        r = self._report([_processed("OLD", 9), _processed("NEW", 6),
                          _processed("OTHER", 8, case="01000002"),
                          _processed("SEEN_OLD", 8, case="01000003"),
                          _processed("SEEN", 7, case="01000003"), _event("viewed", "SEEN", 6)])
        self.assertEqual([(w["case_nbr"], w["days"]) for w in r["waiting_cases"]],
                         [("01000002", 8), ("01000001", 6)])
        self.assertEqual(r["waiting_superseded"], 2)

    def test_drafts_written_in_the_same_second_are_all_the_latest(self):
        """An id says nothing about order: a tie is not broken at random."""
        tie = {"at": _at(6)}
        both_waiting = self._report([_processed("A", 6, **tie), _processed("B", 6, **tie)])
        self.assertEqual([(w["case_nbr"], w["days"]) for w in both_waiting["waiting_cases"]],
                         [("01000001", 6)])
        self.assertEqual(both_waiting["waiting_superseded"], 0)
        for seen in "AB":                      # whichever of the two was opened
            r = self._report([_processed("A", 6, **tie), _processed("B", 6, **tie),
                              _event("viewed", seen, 5)])
            self.assertEqual(r["waiting_cases"], [])

    def test_newer_draft_the_server_posted_itself_is_the_latest_draft(self):
        r = self._report([_processed("OLD", 9), _processed("AUTO", 5)],
                         [_post("AUTO", 5, via="auto_post", user="server")])
        self.assertEqual(r["path"]["drafts"][0], 1)          # still not a draft for review
        self.assertEqual((r["waiting_cases"], r["waiting_superseded"]), ([], 1))

    def test_failure_times_are_compared_as_instants(self):
        """01:10-05:00 is 20 minutes AFTER 01:50-04:00, though its text sorts first."""
        r = self._report([
            _processed("EARLY", 0, outcome="error", at="2026-11-01T00:30:00-04:00"),
            _processed("LAST", 0, outcome="error", at="2026-11-01T01:50:00-04:00"),
            _processed("AFTER", 0, at="2026-11-01T01:10:00-05:00"),
            _processed("BEFORE", 0, at="2026-11-01T01:40:00-04:00"),
        ])
        self.assertEqual(r["runs"]["runs_after_last_failure"], 1)
        late = self._report([
            _processed("X", 0, outcome="error", at="2026-11-01T01:50:00-04:00"),
            _processed("Y", 0, outcome="error", at="2026-11-01T01:10:00-05:00"),
            _processed("Z", 0, at="2026-11-01T01:55:00-04:00"),
        ])
        self.assertEqual(late["runs"]["runs_after_last_failure"], 0)   # Y is the last failure

    def test_bounded_reply_comparison_is_passed_on(self):
        exact, cut = _post("A", 2), _post("B", 1, case="01000002")
        cut["edit"]["comparison"] = "truncated"
        r = self._report([_processed("A", 3), _processed("B", 3, case="01000002")], [exact, cut])
        self.assertEqual([p["comparison"] for p in r["posts"]], ["truncated", "exact"])

    def test_malformed_times_do_not_take_the_report_down(self):
        bad_post = _post("B", 1, case="01000002")
        bad_post["posted_at"] = "not a time"
        r = self._report([_processed("A", 2), _processed("B", 2, case="01000002"),
                          _processed("X", 0, at="yesterday-ish"), _processed("Y", 0, at=None),
                          _processed("Z", 0, outcome="error", at="2026-13-45T99:00:00"),
                          _event("viewed", "A", 1, at=12345), _listed("rev", "A")],
                         [bad_post])
        self.assertEqual((r["runs"]["total"], r["runs"]["failed"], r["runs"]["undated"]), (5, 1, 3))
        self.assertEqual(sum(d["written"] + d["failed"] for d in r["runs"]["daily"]), 2)
        self.assertEqual((r["runs"]["worst_day"]["failed"], r["runs"]["last_failed_day"]), (0, ""))
        self.assertEqual([p["day"] for p in r["posts"]], [""])
        self.assertTrue(all(len(d["day"]) == 10 for d in r["runs"]["daily"]))

    def test_malformed_listing_does_not_take_the_report_down(self):
        """The shared funnel and this report must read a listing the same way."""
        def listing(drafts, date="2026-12-16"):
            return {"record_type": "handsfree_listed_day", "user_name": "rev",
                    "date": date, "drafts": drafts}

        for drafts in (5, True, 1.5, "A", ["A"], None):          # not a mapping: lists nothing
            r = self._report([_processed("A", 6), listing(drafts)])
            self.assertEqual(r["path"]["drafts"][:2], [1, 0], drafts)
            self.assertEqual(r["waiting_cases"][0]["shown"], False, drafts)
        for info in (5, True, "x", ["a"], None, {}, {"at": "soon"}):   # listed, but not when
            r = self._report([_processed("A", 6), listing({"A": info})])
            self.assertEqual((r["path"]["drafts"][:2], r["path"]["cases"][:2]), ([1, 0], [1, 0]), info)
            self.assertEqual(r["waiting_cases"][0]["shown"], False, info)
        r = self._report([_processed("A", 6), listing({"A": {"at": _at(5)}}, date="some day")])
        self.assertEqual((r["path"]["drafts"][:2], r["path"]["cases"][:2]), ([1, 1], [1, 1]))
        self.assertEqual([(u["account"], u["days"], u["shown"]) for u in r["reviewers"]],
                         [("rev", 0, 1)])

    def test_events_without_a_readable_time_count_as_in_the_shared_funnel(self):
        """A view or a rejection needs a time; a removal and a post do not."""
        def both(events, posts=()):
            r = self._report(events, posts)
            funnel = gather.handsfree_funnel(list(posts), list(events), now=NOW.timestamp())
            self.assertEqual(r["path"]["cases"], r["path"]["drafts"])        # one case, one draft
            self.assertEqual((r["state"]["rejected"], r["state"]["removed"], r["state"]["posted"]),
                             (funnel["rejected"], funnel["removed"], funnel["posted"]))
            return r

        for bad in (None, "", "x", 5, "2026-13-45T99:00:00"):
            r = both([_processed("A", 6), _event("viewed", "A", 5, at=bad)])
            self.assertEqual((r["path"]["drafts"], r["state"]["unopened_old"]), ([1, 0, 0, 0], 1), bad)
            self.assertEqual(r["reviewers"], [], bad)
            r = both([_processed("A", 6), _event("rejected", "A", 5, at=bad)])
            self.assertEqual((r["state"]["rejected"], r["state"]["unopened_old"]), (0, 1), bad)
            r = both([_processed("A", 6), _event("removed", "A", 5, at=bad, reason="reset")])
            self.assertEqual((r["state"]["removed"], r["waiting_cases"]), (1, []), bad)
            late = _post("A", 1)
            late["posted_at"] = bad
            r = both([_processed("A", 6)], [late])
            self.assertEqual(r["state"]["posted"], 1, bad)

    def test_two_processed_records_of_one_draft_use_the_earliest_as_the_funnel_does(self):
        for second in ({"outcome": "error"}, {"trial": True}):
            events = [_processed("A", 3), _processed("A", 4, **second)]
            r = self._report(events)
            funnel = gather.handsfree_funnel([], events, now=NOW.timestamp())
            self.assertEqual((r["path"]["cases"][0], r["path"]["drafts"][0]),
                             (0, funnel["drafts_for_review"]), second)
        self.assertEqual(self._report([_processed("A", 4), _processed("A", 3, outcome="error")])
                         ["path"]["cases"][0], 1)

    def test_a_record_has_a_day_exactly_when_the_funnel_can_read_its_time(self):
        for value in ("2026-12-16T09:00:00+08:00", "2026-12-16T09:00:00", "2026-12-16 09:00",
                      "2026-12-16", "20261216T090000", 20261216, "2026-12-16T23:30:00-05:00"):
            self.assertIsNotNone(gather._iso_ts(value), value)
            self.assertEqual(telemetry._day(value), "2026-12-16", value)      # the record's own day
        for value in ("2026-12-16Tgarbage", "2026-12-16 and more", "2026-12-16T25:00:00",
                      "2026-02-30T09:00:00", "", None, 5, [], {}):
            self.assertIsNone(gather._iso_ts(value), value)
            self.assertEqual(telemetry._day(value), "", value)
        r = self._report([_processed("A", 2), _processed("B", 0, outcome="error", at="2026-12-16Tgarbage")])
        self.assertEqual((r["runs"]["failed"], r["runs"]["undated"], r["runs"]["last_failed_day"]), (1, 1, ""))
        self.assertEqual(sum(d["failed"] for d in r["runs"]["daily"]), 0)

    def test_failed_post_is_counted_but_not_listed(self):
        r = self._report([_processed("A", 2)], [_post("A", 1, ok=False)])
        self.assertEqual((r["failed_posts"], r["posts"], r["path"]["drafts"][3]), (1, [], 0))

    def test_failure_facts(self):
        r = self._report([_processed("A", 6, outcome="error"), _processed("B", 6, outcome="error"),
                          _processed("C", 4, outcome="error"), _processed("D", 3), _processed("E", 2)])
        runs = r["runs"]
        self.assertEqual(runs["worst_day"], {"day": _at(6)[:10], "failed": 2, "total": 2})
        self.assertEqual((runs["last_failed_day"], runs["runs_after_last_failure"]), (_at(4)[:10], 2))

    def test_daily_chart_has_every_day_and_is_capped(self):
        r = self._report([_processed("A", 90), _processed("B", 3)])
        self.assertEqual(len(r["runs"]["daily"]), telemetry.DAILY_DAYS)
        self.assertEqual(r["runs"]["daily"][-1]["day"], "2026-12-17")

    def test_no_records_at_all(self):
        r = self._report([])
        self.assertEqual(r["path"]["drafts"], [0, 0, 0, 0])
        self.assertIsNone(r["first_day"])
        self.assertIsNone(r["runs"]["worst_day"])
        json.dumps(r)


class TestTelemetryReader(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="telemetry_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # No other share to fall back to, unless a test provides one: a
        # forced re-probe must never reach the real primary / backup share.
        self.probe = patch.object(telemetry.helpers, "get_load_path_cached", return_value=None)
        # The server check reads the shared Handsfree settings: never from a test.
        self.server = patch.object(telemetry, "_server_view", return_value=(True, False))
        for p in (self.probe, self.server,
                  patch.object(gather, "_root_cache", self.tmp),
                  patch.object(gather, "_outbox_root", None),
                  patch.dict(telemetry._files, clear=True),
                  patch.dict(telemetry._state, {"loading": False, "done": 0, "total": 0, "error": "",
                                                "report": None, "read_at": 0.0, "tried_at": 0.0})):
            p.start()
            self.addCleanup(p.stop)

    def _write(self, kind, name, rec, mode="developer", user="rev"):
        folder = (self.tmp / mode if mode != "exe" else self.tmp) / kind / user
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.json"
        path.write_text(json.dumps(rec), encoding="utf-8")
        return path

    def test_reads_both_builds_and_drops_the_reply_texts(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        self._write("handsfree_events", "v", _event("viewed", "A", 1), mode="exe")
        self._write("handsfree_posts", "p", _post("A", 1))
        posts, events, unreadable = telemetry._load()
        self.assertEqual((len(posts), len(events), unreadable), (1, 2, 0))
        self.assertNotIn("secret", json.dumps(posts))

    def test_second_read_opens_only_changed_files(self):
        a = self._write("handsfree_events", "a", _processed("A", 1))
        gone = self._write("handsfree_events", "b", _processed("B", 1))
        telemetry._load()
        self._write("handsfree_events", "a", _processed("A", 1, mode="question"))
        os.utime(a, (1, 1))
        gone.unlink()
        self._write("handsfree_events", "c", _processed("C", 1))
        with patch.object(telemetry, "_read_record", side_effect=telemetry._read_record) as read:
            _, events, _ = telemetry._load()
        self.assertEqual(sorted(Path(c.args[0]).stem for c in read.call_args_list), ["a", "c"])
        self.assertEqual({e["draft_id"]: e["mode"] for e in events}, {"A": "question", "C": "request_info"})

    def test_broken_record_is_reported_not_fatal(self):
        self._write("handsfree_events", "a", _processed("A", 1)).write_text("{half", encoding="utf-8")
        self.assertEqual(telemetry._load(), ([], [], 1))

    def test_changed_record_that_cannot_be_read_keeps_its_old_copy_and_is_counted(self):
        path = self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._load()
        path.write_text("{half", encoding="utf-8")
        os.utime(path, (1, 1))
        for _ in range(2):                    # counted on every read until it is readable again
            _, events, unreadable = telemetry._load()
            self.assertEqual(([e["draft_id"] for e in events], unreadable), (["A"], 1))
        self._write("handsfree_events", "a", _processed("A", 1, mode="question"))
        _, events, unreadable = telemetry._load()
        self.assertEqual((events[0]["mode"], unreadable), ("question", 0))

    def test_vanished_root_is_an_outage_not_an_empty_report(self):
        """The root is remembered; when it goes away the last report stays."""
        self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._refresh()
        report = telemetry._state["report"]
        self.assertEqual(report["path"]["drafts"][0], 1)
        shutil.rmtree(self.tmp)
        with self.assertRaises(telemetry.TelemetryUnavailable):
            telemetry._load()
        telemetry._refresh()
        self.assertIs(telemetry._state["report"], report)
        self.assertIn("cannot be reached", telemetry._state["error"])
        self.assertEqual(len(telemetry._files), 1)          # the cache is kept for the next read

    def test_falls_back_to_the_other_share_when_the_remembered_root_is_gone(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._load()
        backup = Path(tempfile.mkdtemp(prefix="telemetry_bkup_"))
        self.addCleanup(shutil.rmtree, backup, ignore_errors=True)
        folder = backup / "developer" / "handsfree_events" / "rev"
        folder.mkdir(parents=True)
        for name in "ab":
            (folder / f"{name}.json").write_text(json.dumps(_processed(name.upper(), 1)),
                                                 encoding="utf-8")
        shutil.rmtree(self.tmp)
        with patch.object(telemetry.helpers, "get_load_path_cached",
                          return_value=str(backup)) as probe:
            _, events, unreadable = telemetry._load()
        self.assertTrue(probe.call_args.kwargs["force"])     # a remembered answer is not enough
        self.assertEqual((sorted(e["draft_id"] for e in events), unreadable), (["A", "B"], 0))
        self.assertTrue(all(path.startswith(str(backup)) for path in telemetry._files))

    def test_share_lost_while_records_are_read_is_an_outage_not_a_partial_report(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._refresh()
        report = telemetry._state["report"]
        self._write("handsfree_events", "b", _processed("B", 1))

        def share_drops(path):
            shutil.rmtree(self.tmp, ignore_errors=True)
            return None

        with patch.object(telemetry, "_read_record", side_effect=share_drops):
            with self.assertRaises(telemetry.TelemetryUnavailable):
                telemetry._load()
        self.assertEqual(len(telemetry._files), 1)          # nothing was pruned
        telemetry._refresh()
        self.assertIs(telemetry._state["report"], report)
        self.assertTrue(telemetry._state["error"])

    def test_root_lost_during_the_listing_is_an_outage(self):
        """A folder that is missing because the share dropped mid-read is not "no records"."""
        self._write("handsfree_events", "a", _processed("A", 1))
        real = telemetry._require_root
        calls = []

        def root_gone_after_first_check(root):
            calls.append(root)
            if len(calls) > 1:
                raise telemetry.TelemetryUnavailable("gone")
            real(root)

        with patch.object(telemetry, "_require_root", side_effect=root_gone_after_first_check):
            with self.assertRaises(telemetry.TelemetryUnavailable):
                telemetry._load()                 # exe/handsfree_posts does not exist here

    def test_reading_writes_nothing(self):
        """An empty root stays empty: no folders, no aggregates."""
        telemetry._load()
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_local_outbox_is_never_shown_as_the_team_numbers(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        with patch.object(gather, "_outbox_root", self.tmp), \
                patch.object(telemetry.helpers, "get_load_path_cached", return_value=None):
            telemetry._refresh()
        self.assertIn("cannot be reached", telemetry._state["error"])
        self.assertIsNone(telemetry._state["report"])

    def test_people_tables_are_in_the_data_on_the_server_only(self):
        self._write("handsfree_events", "a", _processed("A", 2))
        self._write("handsfree_events", "v", _event("viewed", "A", 1, user="someone"))
        self._write("handsfree_posts", "p", _post("A", 1, user="someone"))
        telemetry._refresh()
        on_server = telemetry.snapshot()["report"]
        self.assertTrue(on_server["people"])
        self.assertEqual(on_server["reviewers"][0]["account"], "someone")
        self.assertEqual(on_server["owners"][0]["name"], "Owner One")
        self.assertEqual(on_server["posts"][0]["account"], "someone")
        with patch.object(telemetry, "_server_view", return_value=(False, False)):
            answer = telemetry.snapshot()
        elsewhere = answer["report"]
        self.assertFalse(elsewhere["people"])
        self.assertNotIn("reviewers", elsewhere)
        self.assertNotIn("owners", elsewhere)
        self.assertNotIn("account", elsewhere["posts"][0])
        self.assertNotIn("someone", json.dumps(answer))
        for same in ("path", "state", "runs", "types", "cases_processed"):
            self.assertEqual(elsewhere[same], on_server[same], same)
        self.assertEqual(len(elsewhere["posts"]), 1)

    def test_names_leave_a_report_in_memory_when_the_role_is_lost_and_no_read_succeeds(self):
        """The check is made for every answer, not once per successful read."""
        self._write("handsfree_events", "a", _processed("A", 2))
        self._write("handsfree_events", "v", _event("viewed", "A", 1, user="someone"))
        telemetry._refresh()
        with_names = telemetry.snapshot()
        self.assertIn("someone", json.dumps(with_names))
        self.assertEqual(telemetry.snapshot()["stamp"], with_names["stamp"])     # nothing changed
        with patch.object(telemetry, "_server_view", return_value=(False, False)), \
                patch.object(telemetry, "_load", side_effect=telemetry.TelemetryUnavailable("down")):
            telemetry._refresh()                              # the later read fails
            without = telemetry.snapshot()
        self.assertEqual(without["error"], "down")
        self.assertEqual(without["report"]["path"], with_names["report"]["path"])
        self.assertNotIn("someone", json.dumps(without))
        self.assertNotIn("reviewers", without["report"])
        self.assertNotEqual(without["stamp"], with_names["stamp"])               # the page draws again
        self.assertEqual(telemetry.snapshot()["stamp"], with_names["stamp"])     # and when the role is back

    def test_while_the_server_check_is_under_way_the_answer_has_no_names_and_says_so(self):
        self._write("handsfree_events", "a", _processed("A", 2))
        self._write("handsfree_events", "v", _event("viewed", "A", 1, user="someone"))
        telemetry._refresh()
        self.assertFalse(telemetry.snapshot()["people_pending"])
        with patch.object(telemetry, "_server_view", return_value=(False, True)):
            answer = telemetry.snapshot()
        self.assertTrue(answer["people_pending"])
        self.assertNotIn("someone", json.dumps(answer))
        self.assertEqual(answer["report"]["path"]["drafts"][0], 1)       # the totals are not held back

    def test_the_server_check_is_asked_before_there_is_a_report(self):
        """So that it has answered by the time the first report is ready."""
        with patch.object(telemetry.threading, "Thread"):
            answer = telemetry.snapshot()
        self.assertIsNone(answer["report"])
        telemetry._server_view.assert_called_once()

    def test_root_is_read_under_the_writers_lock(self):
        """While the writers move from the local outbox to the share, the root
        names the outbox for a moment with nothing saying so: wait for them."""
        import threading
        outbox = Path(tempfile.mkdtemp(prefix="telemetry_outbox_"))
        self.addCleanup(shutil.rmtree, outbox, ignore_errors=True)
        got = []
        with gather._root_lock:
            with patch.object(gather, "_root_cache", outbox):      # _outbox_root is already None
                reader = threading.Thread(target=lambda: got.append(telemetry._root()))
                reader.start()
                reader.join(0.2)
                self.assertEqual(got, [])                          # it waits; it does not take the outbox
            # the patch is undone: the root is the share again, as after the writers' swap
        reader.join(5)
        self.assertEqual(got, [Path(self.tmp)])

    def test_writers_that_hold_the_lock_too_long_are_not_waited_for(self):
        backup = Path(tempfile.mkdtemp(prefix="telemetry_bkup_"))
        self.addCleanup(shutil.rmtree, backup, ignore_errors=True)
        with gather._root_lock, patch.object(telemetry, "_ROOT_LOCK_WAIT_S", 0.05), \
                patch.object(telemetry.helpers, "get_load_path_cached", return_value=str(backup)):
            self.assertEqual(telemetry._root(), backup)            # its own probe, never the outbox

    def test_failed_refresh_keeps_the_last_report(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._refresh()
        report = telemetry._state["report"]
        with patch.object(telemetry, "_load", side_effect=OSError("gone")):
            telemetry._refresh()
        self.assertIs(telemetry._state["report"], report)
        self.assertTrue(telemetry._state["error"])
        self.assertFalse(telemetry._state["loading"])

    def test_snapshot_starts_one_read_and_does_not_hammer_a_share_that_is_down(self):
        with patch.object(telemetry.threading, "Thread") as thread:
            self.assertTrue(telemetry.snapshot()["loading"])
            telemetry.snapshot(refresh=True)                 # already running
            self.assertEqual(thread.call_count, 1)
            telemetry._state.update(loading=False, error="share down", tried_at=time.time())
            self.assertFalse(telemetry.snapshot()["loading"])
            self.assertEqual(thread.call_count, 1)
            self.assertTrue(telemetry.snapshot(refresh=True)["loading"])
            self.assertEqual(thread.call_count, 2)

    def test_snapshot_tries_again_by_itself_once_the_failed_read_is_old(self):
        """An open page recovers when the share is back, without a click."""
        with patch.object(telemetry.threading, "Thread") as thread:
            telemetry._state.update(error="share down",
                                    tried_at=time.time() - telemetry.MAX_AGE_SEC - 1)
            self.assertTrue(telemetry.snapshot()["loading"])
            self.assertEqual(thread.call_count, 1)

    def test_share_that_comes_back_is_read_on_the_next_try(self):
        self._write("handsfree_events", "a", _processed("A", 1))
        with patch.object(telemetry, "_load", side_effect=telemetry.TelemetryUnavailable("down")):
            telemetry._refresh()
        self.assertEqual((telemetry._state["error"], telemetry._state["report"]), ("down", None))
        self.assertGreater(telemetry._state["tried_at"], 0)
        telemetry._refresh()
        self.assertEqual(telemetry._state["error"], "")
        self.assertEqual(telemetry._state["report"]["path"]["drafts"][0], 1)

    def test_each_read_has_its_own_stamp(self):
        """as_of has whole seconds; the page tells two reads apart by the stamp."""
        self._write("handsfree_events", "a", _processed("A", 1))
        telemetry._refresh()
        first = telemetry.snapshot()["stamp"]
        time.sleep(0.02)
        telemetry._refresh()
        self.assertNotEqual(telemetry.snapshot()["stamp"], first)


class TestTelemetryServerCheck(unittest.TestCase):
    """People's names need a confirmed Beacon server; anything else is a no."""

    def setUp(self):
        from services.handsfree import queue, scheduler
        self.scheduler = scheduler
        self.dir = Path(tempfile.mkdtemp(prefix="telemetry_settings_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.role = patch.object(scheduler, "role", return_value="server")
        # Opening the store proves write access and creates folders: never from here.
        for p in (self.role,
                  patch("configs.path_configs.HANDSFREE_DIR", str(self.dir)),
                  patch.object(telemetry, "_settings_cache", None),
                  patch.dict(telemetry._server_check,
                             {"ok": False, "at": None, "started": 0.0, "running": False}),
                  patch.object(queue, "open_store", side_effect=AssertionError("store opened")),
                  patch.object(queue, "handsfree_root", side_effect=AssertionError("share probed")),
                  patch.object(scheduler, "_store", side_effect=AssertionError("store opened"))):
            p.start()
            self.addCleanup(p.stop)

    def _settings(self, text):
        (self.dir / "config.json").write_text(text, encoding="utf-8")

    def _everything(self):
        return sorted((str(p.relative_to(self.dir)), p.stat().st_mtime_ns, p.stat().st_size)
                      for p in self.dir.rglob("*"))

    def test_the_registered_server_is_the_server_and_the_check_writes_nothing(self):
        self._settings(json.dumps({"server_host": self.scheduler._this_host().upper()}))
        before = self._everything()
        self.assertTrue(telemetry._is_server())
        self.assertTrue(telemetry._is_server())              # also from the remembered settings
        self.assertEqual(self._everything(), before)
        self.assertEqual([name for name, *_ in before], ["config.json"])

    def test_a_role_that_was_taken_over_is_seen_at_the_next_check(self):
        self._settings(json.dumps({"server_host": self.scheduler._this_host()}))
        self.assertTrue(telemetry._is_server())
        self._settings(json.dumps({"server_host": "another-box-with-a-longer-name"}))
        self.assertFalse(telemetry._is_server())

    def test_settings_that_cannot_be_read_are_a_no_but_missing_settings_are_not(self):
        from services.handsfree.queue import CONFIG_UNREADABLE
        self.assertNotIn(CONFIG_UNREADABLE, telemetry._shared_settings())     # nothing saved yet
        self.assertTrue(telemetry._is_server())                               # as on the server-only routes
        self._settings('{"server_host": ')
        self.assertIn(CONFIG_UNREADABLE, telemetry._shared_settings())
        self.assertFalse(telemetry._is_server())
        self._settings("[1, 2]")
        self.assertFalse(telemetry._is_server())
        shutil.rmtree(self.dir)                                               # the share is away
        self.assertIn(CONFIG_UNREADABLE, telemetry._shared_settings())
        self.assertFalse(telemetry._is_server())
        self.assertFalse(self.dir.exists())                                   # and was not created

    def test_a_client_reads_nothing_at_all(self):
        self.role.stop()
        self.addCleanup(self.role.start)
        with patch.object(self.scheduler, "role", return_value="client"), \
                patch.object(telemetry, "_shared_settings", side_effect=AssertionError("read")), \
                patch.object(telemetry.threading, "Thread", side_effect=AssertionError("checked")):
            self.assertFalse(telemetry._is_server())
            self.assertEqual(telemetry._server_view(), (False, False))

    def _settled(self):
        """Wait for the check under way; what an answer then says."""
        for _ in range(300):
            if not telemetry._server_check["running"]:
                return telemetry._server_view()
            time.sleep(0.01)
        self.fail("the server check never finished")

    def _held_check(self):
        """Hold the background check until the returned event is set, so that
        "a check is under way" is a state a test can stand in, not a race."""
        import threading
        go, real = threading.Event(), telemetry._is_server

        def held():
            go.wait(10)
            return real()

        held_check = patch.object(telemetry, "_is_server", side_effect=held)
        held_check.start()
        self.addCleanup(held_check.stop)
        self.addCleanup(go.set)
        return go

    def _finished(self):
        for _ in range(500):
            if not telemetry._server_check["running"]:
                return
            time.sleep(0.01)
        self.fail("the server check never finished")

    def test_a_check_that_answers_at_once_serves_the_request_that_started_it(self):
        self._settings(json.dumps({"server_host": self.scheduler._this_host()}))
        with patch.object(telemetry, "_SERVER_CHECK_GRACE_S", 10):         # however slow this machine is
            self.assertEqual(telemetry._server_view(), (True, False))
            self._settings(json.dumps({"server_host": "another-box-with-a-longer-name"}))
            with patch.object(telemetry, "_SERVER_CHECK_MAX_AGE_S", -1):   # any answer is too old
                self.assertEqual(telemetry._server_view(), (False, False))  # no names, nothing pending

    def test_a_request_gets_the_answer_of_a_background_check(self):
        self._settings(json.dumps({"server_host": self.scheduler._this_host()}))
        go = self._held_check()
        with patch.object(telemetry, "_SERVER_CHECK_GRACE_S", 0.01):
            self.assertEqual(telemetry._server_view(), (False, True))  # no names yet, ask again
            self.assertEqual(telemetry._server_view(), (False, True))  # and still, while it runs
        go.set()
        self.assertEqual(self._settled(), (True, False))
        with patch.object(telemetry, "_is_server", side_effect=AssertionError("checked again")):
            self.assertEqual(telemetry._server_view(), (True, False))  # one answer serves a while

    def test_a_lost_role_is_seen_once_the_last_answer_is_old(self):
        self._settings(json.dumps({"server_host": self.scheduler._this_host()}))
        telemetry._server_view()
        self.assertEqual(self._settled(), (True, False))
        self._settings(json.dumps({"server_host": "another-box-with-a-longer-name"}))
        go = self._held_check()
        with patch.object(telemetry, "_SERVER_CHECK_MAX_AGE_S", -1), \
                patch.object(telemetry, "_SERVER_CHECK_GRACE_S", 0.01):    # any answer is too old
            self.assertEqual(telemetry._server_view(), (False, True))  # the old yes is not used
            go.set()
            self._finished()
        self.assertEqual(telemetry._server_view(), (False, False))

    def test_a_share_that_hangs_holds_up_no_request_and_becomes_a_no(self):
        import threading
        release, calls = threading.Event(), []

        def hang():
            calls.append(1)
            release.wait(10)
            return True

        self.addCleanup(release.set)
        with patch.object(telemetry, "_is_server", side_effect=hang), \
                patch.object(telemetry, "_SERVER_CHECK_GRACE_S", 0.05):
            started = time.monotonic()
            self.assertEqual(telemetry._server_view(), (False, True))
            self.assertEqual(telemetry._server_view(), (False, True))      # still within its time
            self.assertLess(time.monotonic() - started, 1.0)               # nobody waited for it
            with patch.object(telemetry, "_SERVER_CHECK_TIMEOUT_S", -1):   # its time is up
                self.assertEqual(telemetry._server_view(), (False, False))  # too long: a no
            self.assertEqual(len(calls), 1)                                # and no second check beside it
            release.set()
            self.assertEqual(self._settled(), (True, False))               # the answer is used when it comes


class TestTelemetryRoutes(BaseTestCase):
    blueprint = handsfree_bp

    def test_page_opens_without_reading_anything(self):
        self.app.template_folder = str(Path(__file__).resolve().parents[1] / "templates")
        with patch.object(telemetry, "snapshot") as snapshot:
            res = self.client.get("/handsfree/telemetry")
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"/handsfree/telemetry/data", res.data)
        snapshot.assert_not_called()

    def test_data_passes_the_refresh_flag(self):
        answer = {"loading": True, "done": 1, "total": 2, "error": "", "report": None}
        with patch.object(telemetry, "snapshot", return_value=answer) as snapshot:
            self.assertEqual(self.client.get("/handsfree/telemetry/data").get_json(), answer)
            snapshot.assert_called_with(refresh=False)
            self.client.get("/handsfree/telemetry/data?refresh=1")
            snapshot.assert_called_with(refresh=True)


if __name__ == "__main__":
    unittest.main()
