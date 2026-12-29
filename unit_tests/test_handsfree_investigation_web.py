import json
import os
import re
import unittest
from html.parser import HTMLParser
from unittest.mock import patch

from services.handsfree.investigation_web import create_app


class TestInvestigationWeb(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()
        page = self.client.get("/")
        self.token = re.search(r'name="demo-token" content="([^"]+)"', page.get_data(as_text=True)).group(1)

    def test_the_page_is_only_for_replaying_a_saved_case(self):
        class Elements(HTMLParser):
            def __init__(self):
                super().__init__()
                self.forms, self.textareas = [], []
            def handle_starttag(self, tag, attrs):
                if tag == "form":
                    self.forms.append(dict(attrs).get("id"))
                if tag == "textarea":
                    self.textareas.append(dict(attrs).get("id"))
        elements = Elements()
        response = self.client.get("/")
        elements.feed(response.get_data(as_text=True))
        self.assertEqual((elements.forms, elements.textareas), (["replay-form"], []))   # no customer-input form
        self.assertIn(b"Multi-Agent Investigation", response.data)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_a_case_can_no_longer_be_run_from_the_page(self):
        response = self.client.post("/run", json={"comment": "Hello"}, headers={"X-Demo-Token": self.token})
        self.assertEqual(response.status_code, 404)

    def test_the_page_separates_customer_and_internal_drafts(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Customer draft", page)
        self.assertIn('id="result"', page)
        self.assertIn('id="reviewer-details" hidden', page)
        self.assertIn("Full reviewer draft (internal only)", page)
        self.assertIn('id="reviewer-result"', page)

    def test_replay_preserves_separate_customer_and_reviewer_drafts(self):
        import tempfile
        from services.handsfree.investigation_parallel import save_replay
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}), \
                patch("services.handsfree.investigation_web.REPLAY_STEP_DELAY_S", 0):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            save_replay(root, "01090001", [], {
                "combined_customer_reply": "Customer-safe answer",
                "reviewer_draft": "Customer-safe answer\nInternal log findings",
                "state": {"status": "BLOCKED", "usage_calls": []},
            })
            response = self.client.post("/replay", json={"case_nbr": "01090001"},
                                        headers={"X-Demo-Token": self.token})
            events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        result = next(event["result"] for event in events if event["type"] == "result")
        self.assertEqual(result["combined_customer_reply"], "Customer-safe answer")
        self.assertIn("Internal log findings", result["reviewer_draft"])

    def test_replay_plays_back_a_saved_parallel_case(self):
        import tempfile
        from services.handsfree.investigation_parallel import save_replay
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}), \
                patch("services.handsfree.investigation_web.REPLAY_STEP_DELAY_S", 0):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            save_replay(root, "01090001", [
                {"role": "ORCHESTRATOR", "phase": "started", "message": "Classifying"},
                {"role": "ORCHESTRATOR", "phase": "completed", "message": "Question"},
            ], {"reviewer_draft": "Replayed answer", "state": {"status": "COMPLETED", "usage_calls": []}})
            response = self.client.post("/replay", json={"case_nbr": "01090001"},
                                        headers={"X-Demo-Token": self.token})
            self.assertEqual(response.status_code, 200)
            events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        self.assertEqual(events[-1]["type"], "end")
        self.assertTrue(any(event.get("role") == "ORCHESTRATOR" and event.get("phase") == "started"
                            for event in events))
        result = next(event["result"] for event in events if event["type"] == "result")
        self.assertEqual(result["reviewer_draft"], "Replayed answer")

    def test_replay_without_a_saved_sidecar_falls_back_to_the_stored_state(self):
        import tempfile
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}), \
                patch("services.handsfree.investigation_web.REPLAY_STEP_DELAY_S", 0):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            response = self.client.post("/replay", json={"case_nbr": "01090001"},
                                        headers={"X-Demo-Token": self.token})
            events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        result = next(event["result"] for event in events if event["type"] == "result")
        self.assertEqual(result["state"]["case_id"], "01090001")
        self.assertIn("No step log was saved", result["reviewer_draft"])

    def test_replay_of_a_run_that_stopped_says_why_instead_of_showing_an_empty_page(self):
        import tempfile
        from services.handsfree.investigation_parallel import save_replay
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        with tempfile.TemporaryDirectory() as root,                 patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}),                 patch("services.handsfree.investigation_web.REPLAY_STEP_DELAY_S", 0):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            save_replay(root, "01090001", [], None, "InvalidTransition: the case could not take a new comment")
            output = self.client.post("/replay", json={"case_nbr": "01090001"},
                                      headers={"X-Demo-Token": self.token}).get_data(as_text=True)
        events = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([event["type"] for event in events], ["progress", "error", "end"])
        self.assertIn("stopped without a result", events[1]["message"])
        self.assertIn("could not take a new comment", events[1]["message"])
        self.assertNotIn("No step-by-step log was saved", output)          # not mistaken for an old run

    def test_replay_of_an_unknown_case_is_a_clean_404(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
            response = self.client.post("/replay", json={"case_nbr": "NOSUCHCASE"},
                                        headers={"X-Demo-Token": self.token})
        self.assertEqual(response.status_code, 404)
        self.assertIn("No saved investigation state", response.get_json()["error"])

    def test_replay_rejects_a_malformed_case_number_without_touching_the_filesystem(self):
        response = self.client.post("/replay", json={"case_nbr": "../etc/passwd"},
                                    headers={"X-Demo-Token": self.token})
        self.assertEqual(response.status_code, 400)

    def test_purge_clears_a_saved_case_and_remembers_the_since_time(self):
        import tempfile
        from services.handsfree.investigation_parallel import load_replay, read_since_override, save_replay
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            save_replay(root, "01090001", [{"role": "ORCHESTRATOR", "phase": "started", "message": "x"}], None)
            response = self.client.post("/purge", json={"case_nbr": "01090001", "since": "2026-12-14T09:05:00"},
                                        headers={"X-Demo-Token": self.token})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.get_json()["state_removed"])
            self.assertIsNone(InvestigationStore(root).load("01090001"))
            self.assertEqual(load_replay(root, "01090001"), ([], None))
            self.assertEqual(read_since_override(root, "01090001"), "2026-12-14T09:05:00")

    def test_purge_of_a_case_that_is_running_is_refused(self):
        import tempfile
        from services.handsfree.investigation_store import InvestigationStore
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
            self.assertIsNone(InvestigationStore(root).claim("01090001", "worker"))
            response = self.client.post("/purge", json={"case_nbr": "01090001"},
                                        headers={"X-Demo-Token": self.token})
        self.assertEqual(response.status_code, 409)

    def test_purge_validates_input_origin_and_token(self):
        self.assertEqual(self.client.post("/purge", json={"case_nbr": "../etc"},
                                          headers={"X-Demo-Token": self.token}).status_code, 400)
        self.assertEqual(self.client.post("/purge", json={"case_nbr": "01090001", "since": "x" * 100},
                                          headers={"X-Demo-Token": self.token}).status_code, 400)
        self.assertEqual(self.client.post("/purge", json={"case_nbr": "01090001"}).status_code, 403)
        headers = {"X-Demo-Token": self.token, "Origin": "https://other.invalid"}
        self.assertEqual(self.client.post("/purge", json={"case_nbr": "01090001"}, headers=headers).status_code, 403)

    def test_purge_refuses_a_since_that_is_not_a_time(self):
        # Seen on case 01038996: the case number was typed into the time box and was kept as the "time".
        for since in ("01038996", "yesterday", "9", "2026-13-45T99:00:00"):
            response = self.client.post("/purge", json={"case_nbr": "01090001", "since": since},
                                        headers={"X-Demo-Token": self.token})
            self.assertEqual(response.status_code, 400, since)
        for since in ("2026-12-14T09:05:00", "2026-12-14 09:05", "2026-12-14T09:05:00Z", "12/14/2026 09:05"):
            import tempfile
            with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
                response = self.client.post("/purge", json={"case_nbr": "01090001", "since": since},
                                            headers={"X-Demo-Token": self.token})
            self.assertEqual(response.status_code, 200, since)

    def test_a_time_with_an_offset_is_stored_as_utc_like_the_comment_times_are(self):
        # IPS comment times are UTC without a zone; a time written with an offset must be moved to UTC, not trimmed.
        import tempfile
        from services.handsfree.investigation_parallel import read_since_override
        cases = {"2026-12-15T17:00:00+08:00": "2026-12-15T09:00:00", "2026-12-15T09:00:00Z": "2026-12-15T09:00:00",
                 "2026-12-15T09:00:00": "2026-12-15T09:00:00", "2026-12-15 09:00": "2026-12-15T09:00:00",
                 "12/15/2026 09:00": "2026-12-15T09:00:00"}
        for given, stored in cases.items():
            with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
                response = self.client.post("/purge", json={"case_nbr": "01090001", "since": given},
                                            headers={"X-Demo-Token": self.token})
                self.assertEqual(response.status_code, 200, given)
                self.assertEqual(read_since_override(root, "01090001"), stored, given)
                self.assertEqual(response.get_json()["since"], stored, given)

    def test_the_page_has_a_purge_button(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="purge-button"', page)
        self.assertIn('id="purge-since"', page)

    def test_selected_range_is_normalized_and_can_be_cleared_without_purging_state(self):
        import tempfile
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        headers = {"X-Demo-Token": self.token}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
            original = make_state("01090001")
            InvestigationStore(root).save(original, expected_revision=None)
            response = self.client.post("/selection", json={"case_nbr": "01090001",
                "start": "2026-12-14T17:00:00+08:00", "end": "2026-12-14T18:00:00+08:00"}, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual((response.json["start"], response.json["end"]),
                             ("2026-12-14T09:00:00", "2026-12-14T10:00:00"))
            saved = self.client.get("/selection?case_nbr=01090001", headers=headers).json
            self.assertEqual(saved, {"start": "2026-12-14T09:00:00", "end": "2026-12-14T10:00:00"})
            cleared = self.client.post("/selection", json={"case_nbr": "01090001"}, headers=headers)
            self.assertEqual(cleared.status_code, 200)
            self.assertEqual(self.client.get("/selection?case_nbr=01090001", headers=headers).json,
                             {"start": "", "end": ""})
            self.assertEqual(InvestigationStore(root).load("01090001"), original)

    def test_selected_range_rejects_bad_inputs_and_running_case(self):
        import tempfile
        from services.handsfree.investigation_store import InvestigationStore
        headers = {"X-Demo-Token": self.token}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}):
            for selection in ({"start": "invalid"}, {"end": "2026-12-14T09:00:00"},
                              {"start": "2026-12-14T10:00:00", "end": "2026-12-14T09:00:00"}):
                response = self.client.post("/selection", json={"case_nbr": "01090001", **selection}, headers=headers)
                self.assertEqual(response.status_code, 400)
            self.assertIsNone(InvestigationStore(root).claim("01090001", "worker"))
            response = self.client.post("/selection", json={"case_nbr": "01090001", "start": "2026-12-14T09:00:00"}, headers=headers)
            self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.post("/selection", json={"case_nbr": "01090001"}).status_code, 403)

    def test_replay_reads_selected_run_without_overwriting_original(self):
        import tempfile
        from services.handsfree.investigation_parallel import read_selection, save_replay, selection_root, set_selection
        from services.handsfree.investigation_store import InvestigationStore
        from unit_tests.test_handsfree_investigation_store import make_state
        headers = {"X-Demo-Token": self.token}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AVATAR_INVESTIGATION_DIR": root}), \
                patch("services.handsfree.investigation_web.REPLAY_STEP_DELAY_S", 0):
            InvestigationStore(root).save(make_state("01090001"), expected_revision=None)
            save_replay(root, "01090001", [], {"reviewer_draft": "Original result"})
            set_selection(root, "01090001", "2026-12-14T09:00:00")
            response = self.client.post("/replay", json={"case_nbr": "01090001"}, headers=headers)
            self.assertEqual(response.status_code, 404)
            selected = selection_root(root, "01090001", read_selection(root, "01090001"))
            InvestigationStore(selected).save(make_state("01090001"), expected_revision=None)
            save_replay(selected, "01090001", [], {"reviewer_draft": "Selected result"})
            response = self.client.post("/replay", json={"case_nbr": "01090001"}, headers=headers)
            result = next(json.loads(line)["result"] for line in response.get_data(as_text=True).splitlines()
                          if json.loads(line)["type"] == "result")
            self.assertEqual(result["reviewer_draft"], "Selected result")
            self.client.post("/selection", json={"case_nbr": "01090001"}, headers=headers)
            response = self.client.post("/replay", json={"case_nbr": "01090001"}, headers=headers)
            result = next(json.loads(line)["result"] for line in response.get_data(as_text=True).splitlines()
                          if json.loads(line)["type"] == "result")
            self.assertEqual(result["reviewer_draft"], "Original result")

    def test_replay_still_enforces_origin_and_token(self):
        self.assertEqual(self.client.post("/replay", json={"case_nbr": "01090001"}).status_code, 403)
        headers = {"X-Demo-Token": self.token, "Origin": "https://other.invalid"}
        self.assertEqual(self.client.post("/replay", json={"case_nbr": "01090001"}, headers=headers).status_code, 403)

    def test_refuses_untrusted_host(self):
        self.assertEqual(self.client.get("/", headers={"Host": "other.invalid"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()