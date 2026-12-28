import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from services.handsfree.investigation_contracts import EvidenceRequest
from services.handsfree.investigation_controller import (
    _fingerprint, apply_retrieval, log_analysis_handoff, request_evidence, route_case,
)
from services.handsfree.investigation_demo import run_manual_question
from services.handsfree.investigation_echo import plan_next_step
from services.handsfree.investigation_log_analyzer import analyze_with_formal_agent
from services.handsfree.investigation_logsource import AnalysisContext, LogCapture, LogSource
from services.handsfree.investigation_parallel import _log_source_for, load_replay, run_parallel
from services.handsfree.investigation_retrieval import no_log_available, retrieve_log_file_candidate
from services.handsfree.investigation_store import InvestigationStore
from unit_tests.test_handsfree_investigation_controller import make_request
from unit_tests.test_handsfree_investigation_demo import fake_llm
from unit_tests.test_handsfree_investigation_store import make_state

LOG_LINES = [
    "10:00:00.000 [WDI] connect requested",
    "10:02:01.100 [WDI] disconnect reason=4 (inactivity)",
    "10:02:03.500 [WDI] roam started",
    "10:05:00.000 [WDI] connected",
]


def log_request(request_id="ER01", **changes):
    base = make_request(request_id).model_copy(update={
        "source_types": ["LOG_FILE"], "search_hints": [], "log_categories": ["connectivity"],
    })
    return EvidenceRequest.model_validate({**base.model_dump(), **changes})


def filter_trace():
    return [{"category_ids": ["connectivity"], "skill_id": "connection_flow",
             "fingerprint": "a" * 64, "keywords": ["disconnect"], "exclusive": [],
             "matched_lines": 1, "retained_lines": 3}]


class TempFiles(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_log(self, name, lines=None):
        path = self.root / name
        path.write_text("\n".join(lines or LOG_LINES) + "\n", encoding="utf-8")
        return str(path)

    def make_source(self, *, analyze=None, budget=1, decode_calls=None):
        current = LogCapture("CAP_A", str(self.root / "a.etl"), log_path=self.write_log("a.etl.log"))
        others = [LogCapture("CAP_B", str(self.root / "b.etl"), stamp="12/01/2026-10:00:00"),
                  LogCapture("CAP_C", str(self.root / "c.etl"))]

        def decode(capture):
            if decode_calls is not None:
                decode_calls.append(capture.capture_id)
            return self.write_log(capture.capture_id + ".etl.log", ["other capture line"] + LOG_LINES)

        source = LogSource(domain="wifi", captures=[current, *others], current_id="CAP_A", attachments=[],
                           decode=decode, analyze=analyze or (lambda **kw: {"type": "text", "data": "x"}),
                           context=AnalysisContext(case_nbr="01090001", description="Wi-Fi drops",
                                                   issue_time="12/01/2026 10:02"), extra_decode_budget=budget)
        source.skills = {"connection_flow": SimpleNamespace(
            name="Connection Flow", description="test", keywords=["disconnect"],
            exclusive=[], expert_rules="test rules")}
        return source


class TestRequestContract(unittest.TestCase):
    def test_log_steering_only_belongs_to_a_log_request(self):
        for field in ({"log_time_hint": "10:02"}, {"log_capture_id": "CAP_B", "log_capture_reason": "closer"}):
            with self.assertRaises(ValidationError):
                EvidenceRequest.model_validate({**make_request().model_dump(), **field})
            self.assertEqual(log_request(**field).source_types, ["LOG_FILE"])

    def test_a_different_capture_or_time_clue_is_not_a_repeat_but_the_same_one_is(self):
        base = _fingerprint(log_request("A"), "snap")
        self.assertEqual(base, _fingerprint(log_request("B"), "snap"))
        self.assertNotEqual(base, _fingerprint(log_request("C", log_time_hint="10:02"), "snap"))
        self.assertNotEqual(base, _fingerprint(log_request("D", log_capture_id="CAP_B",
                                                          log_capture_reason="closer"), "snap"))
        self.assertEqual(_fingerprint(log_request("E", log_time_hint="10:02 "), "snap"),
                         _fingerprint(log_request("F", log_time_hint=" 10:02"), "snap"))

    def test_requests_without_steering_keep_the_fingerprint_they_always_had(self):
        import hashlib
        request = make_request()
        normalized = {
            "objective": "find operating channel", "requested_fact": "operating channel",
            "source_types": ["CUSTOMER_COMMENT"], "search_hints": ["channel"], "time_range": None,
            "related_hypothesis_ids": [], "source_snapshot": "snap",
        }
        payload = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(_fingerprint(request, "snap"), hashlib.sha256(payload.encode("utf-8")).hexdigest())


class TestEchoLogSteering(unittest.TestCase):
    INVENTORY = {"current_capture": "CAP_A", "extra_decodes_left": 1,
                 "captures": [{"capture_id": "CAP_A", "decoded": True}, {"capture_id": "CAP_B", "decoded": False}],
                 "other_archives_by_name_only": [{"name": "older.zip", "uploaded": "2026-11-01 10:00"}]}

    def setUp(self):
        self.state = route_case(make_state(), "DEBUG_REQUIRED")

    def plan(self, **fields):
        reply = {"status": "NEED_EVIDENCE", "reason": "Look at the log", "source_kind": "LOG",
             "requested_fact": "What happens at the disconnect", "log_categories": ["connectivity"],
                 "next_step": "Analyze the log", **fields}
        prompts = []
        result = plan_next_step(self.state, ask=lambda prompt: prompts.append(prompt) or json.dumps(reply),
                                available_source_types=("CUSTOMER_COMMENT", "LOG_FILE"),
                                available_source_counts={"CUSTOMER_COMMENT": 1, "LOG_FILE": 1},
                                available_log_categories=("connectivity", "disconnection", "p2p"),
                                log_inventory=self.INVENTORY)
        return result.output, prompts[0]

    def test_the_inventory_is_part_of_what_echo_sees(self):
        _, prompt = self.plan()
        self.assertIn('"available_logs": {"current_capture": "CAP_A"', prompt)
        self.assertIn("older.zip", prompt)
        self.assertIn("never ask for another archive", prompt)

    def test_a_time_clue_and_keywords_steer_the_request(self):
        output, _ = self.plan(log_time_hint="12/01/2026 10:02:01")
        self.assertEqual(output.status, "NEED_EVIDENCE")
        self.assertEqual(output.request.log_time_hint, "12/01/2026 10:02:01")
        self.assertEqual(output.request.log_categories, ["connectivity"])
        self.assertEqual(output.request.search_hints, [])
        self.assertIsNone(output.request.log_capture_id)

    def test_another_capture_needs_a_known_id_and_a_reason(self):
        output, _ = self.plan(log_capture_id="CAP_B", log_capture_reason="Its time is closer to the failure")
        self.assertEqual((output.request.log_capture_id, output.request.log_capture_reason),
                         ("CAP_B", "Its time is closer to the failure"))
        self.assertEqual(self.plan(log_capture_id="CAP_B")[0].status, "BLOCKED")                 # no reason
        self.assertEqual(self.plan(log_capture_id="C:/secret.etl", log_capture_reason="x")[0].status, "BLOCKED")

    def test_asking_for_the_capture_already_in_use_is_not_a_switch(self):
        output, _ = self.plan(log_capture_id="CAP_A", log_capture_reason="stay")
        self.assertIsNone(output.request.log_capture_id)
        self.assertIsNone(output.request.log_capture_reason)

    def test_log_steering_on_a_text_request_is_ignored(self):
        reply = {"status": "NEED_EVIDENCE", "reason": "Search comments", "requested_fact": "Channel",
                 "search_hints": ["channel"], "next_step": "Check", "log_time_hint": "10:02",
                 "log_capture_id": "CAP_B", "log_capture_reason": "x"}
        output = plan_next_step(self.state, ask=lambda prompt: json.dumps(reply), log_inventory=self.INVENTORY).output
        self.assertEqual(output.status, "NEED_EVIDENCE")
        self.assertIsNone(output.request.log_time_hint)

    def test_without_a_log_nothing_about_logs_is_offered(self):
        prompts = []
        plan_next_step(self.state, ask=lambda prompt: prompts.append(prompt) or json.dumps(
            {"status": "INCONCLUSIVE", "reason": "r", "next_step": "n"}))
        self.assertIn('"available_logs": null', prompts[0])


class TestFileEvidence(TempFiles):
    def retrieving(self, request=None):
        state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), request or log_request())
        return state, state.evidence_requests[-1]

    def test_a_log_file_becomes_evidence_with_an_identity_not_the_whole_text(self):
        source = self.make_source()
        capture = source.capture("CAP_A")
        facts = source.facts(capture)
        state, request = self.retrieving()
        output = retrieve_log_file_candidate(state, request, case_id=state.case_id,
                                             source_reference="CAP_A (analysis 1)", facts=facts,
                                             skill_filter_trace=filter_trace())
        item = output.evidence_items[0]
        self.assertEqual((item.content_hash, item.source_location.line_end), (facts.sha256, 4))
        self.assertEqual(item.raw_excerpt, facts.head)
        self.assertEqual(item.relevance, "CONTEXT_ONLY")
        self.assertEqual(item.skill_filter_trace[0].skill_id, "connection_flow")
        self.assertEqual(item.skill_filter_trace[0].fingerprint, "a" * 64)
        self.assertIn("4 lines", item.extracted_fact)
        analyzing = apply_retrieval(state, request.request_id, output)
        self.assertEqual(analyzing.status, "ANALYZING_LOG")

    def test_the_same_file_can_be_analyzed_again_for_a_new_request(self):
        source = self.make_source()
        facts = source.facts(source.capture("CAP_A"))
        state, request = self.retrieving()
        first = apply_retrieval(state, request.request_id, retrieve_log_file_candidate(
            state, request, case_id=state.case_id, source_reference="CAP_A (analysis 1)", facts=facts,
            skill_filter_trace=filter_trace()))
        self.assertEqual(first.status, "ANALYZING_LOG")
        again = first.model_copy(update={"status": "RETRIEVING", "evidence_requests": [
            item.model_copy(update={"status": "FOUND"}) for item in first.evidence_requests]})
        second = request_evidence(again.model_copy(update={"status": "INVESTIGATING"}),
                                  log_request("ER02", log_time_hint="10:02"))
        second_request = second.evidence_requests[-1]
        out = retrieve_log_file_candidate(second, second_request, case_id=second.case_id,
                                          source_reference="CAP_A (analysis 2)", facts=facts,
                                          skill_filter_trace=filter_trace())
        self.assertEqual(apply_retrieval(second, second_request.request_id, out).status, "ANALYZING_LOG")

    def test_not_found_is_never_a_claim_of_absence(self):
        state, request = self.retrieving()
        output = no_log_available(state, request, case_id=state.case_id,
                                  reason="Allowance used up. Other captures: CAP_B.")
        self.assertEqual(output.status, "NOT_FOUND")
        after = apply_retrieval(state, request.request_id, output)
        self.assertEqual((after.status, after.evidence_requests[-1].status), ("INVESTIGATING", "NOT_FOUND"))
        self.assertEqual(after.evidence_items, [])

    def test_wrong_requests_are_refused(self):
        source = self.make_source()
        facts = source.facts(source.capture("CAP_A"))
        state, request = self.retrieving()
        with self.assertRaises(ValueError):
            retrieve_log_file_candidate(state, request, case_id="OTHER", source_reference="x", facts=facts)
        with self.assertRaises(ValueError):
            retrieve_log_file_candidate(state, request, case_id=state.case_id, source_reference=" ", facts=facts)
        with self.assertRaises(ValueError):
            no_log_available(state, request.model_copy(update={"status": "PENDING"}), case_id=state.case_id,
                             reason="x")


class TestFormalAgentAnalysis(TempFiles):
    def analyzing(self, source, request=None):
        request = request or log_request(log_time_hint="12/01/2026 10:02:01")
        state = request_evidence(route_case(make_state(), "DEBUG_REQUIRED"), request)
        running = state.evidence_requests[-1]
        facts = source.facts(source.capture("CAP_A"))
        state = apply_retrieval(state, running.request_id, retrieve_log_file_candidate(
            state, running, case_id=state.case_id, source_reference="CAP_A (analysis 1)", facts=facts,
            skill_filter_trace=filter_trace()))
        return state, running, log_analysis_handoff(state, state.evidence_items[0].evidence_id)

    def llm(self, calls):
        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18))
        return SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))))

    def run_analysis(self, result, *, request=None):
        seen, calls = {}, []

        def analyze(**kwargs):
            seen.update(kwargs)
            kwargs["client"].chat.completions.create(model="test-model", messages=[{"role": "user", "content": "x"}])
            return result

        source = self.make_source(analyze=analyze)
        state, running, handoff = self.analyzing(source, request)
        output, usage = analyze_with_formal_agent(source, source.capture("CAP_A"), handoff, state,
                                                  self.llm(calls), request=running)
        return output, usage, seen, state

    def test_the_agent_is_steered_by_the_objective_and_time_clue(self):
        report = {"type": "report", "data": {"markdown_summary": "Disconnect after inactivity"},
                  "key_log_rows": [{"lineNumber": 2, "text": LOG_LINES[1]}]}
        output, usage, seen, _ = self.run_analysis(report)
        self.assertEqual(output.status, "COMPLETE")
        self.assertTrue(seen["objective"].startswith("Operating channel"))
        self.assertNotIn("Look for:", seen["objective"])
        self.assertIn("read_log_lines", seen["objective"])                      # told when the raw-line tool fits
        self.assertEqual((seen["time_hint"] if "time_hint" in seen else seen["issue_time"]),
                         "12/01/2026 10:02:01")
        self.assertEqual(seen["domain"], "wifi")
        self.assertTrue(seen["log_path"].endswith("a.etl.log"))
        self.assertEqual(len(usage), 1)
        self.assertEqual((usage[0].role, usage[0].provider, usage[0].total_tokens), ("LOG_ANALYZER", "Avatar LLM", 18))
        self.assertEqual(output.usage_call_ids, [usage[0].call_id])

    def test_cited_lines_are_checked_against_the_full_decoded_file(self):
        report = {"type": "report", "data": {"markdown_summary": "Findings"},
                  "key_log_rows": [{"lineNumber": 2, "text": LOG_LINES[1]},
                                   {"lineNumber": 3, "text": "this line was invented"},
                                   {"lineNumber": 999, "text": "beyond the end of the file"},
                                   "not a row"]}
        output, _, _, _ = self.run_analysis(report)
        finding = output.finding
        self.assertEqual([item.text for item in finding.observations], [LOG_LINES[1]])
        self.assertEqual(finding.observations[0].source_location.line_start, 2)
        self.assertEqual(output.status, "COMPLETE")               # something verified: still useful
        self.assertTrue(any("3 line(s)" in item and "left out" in item for item in finding.unknowns))
        self.assertTrue(any("unverified" in item for item in finding.unknowns))
        self.assertTrue(any("CAP_A" in item for item in finding.unknowns))
        self.assertEqual(finding.interpretations, ["Findings"])

    def test_a_long_cited_list_is_kept_up_to_the_cap_and_the_draft_shows_only_the_first_forty(self):
        from services.handsfree.investigation_controller import _investigation_sections, apply_log_analysis
        lines = [f"{number:05d} some event" for number in range(1, 301)]
        rows = [{"lineNumber": number, "text": lines[number - 1]} for number in range(1, 261)]       # 260 cited

        def analyze(**kwargs):
            kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "x"}])
            return {"type": "report", "data": {"markdown_summary": "Findings"}, "key_log_rows": rows}

        source = self.make_source(analyze=analyze)
        Path(source.capture("CAP_A").log_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        state, running, handoff = self.analyzing(source)
        output, usage = analyze_with_formal_agent(source, source.capture("CAP_A"), handoff, state,
                                                  self.llm([]), request=running)
        self.assertEqual((output.status, len(output.finding.observations)), ("COMPLETE", 200))
        self.assertEqual(output.finding.observations[-1].source_location.line_start, 200)
        self.assertEqual(len([item for item in output.finding.unknowns if "left out" in item]), 0)
        after = apply_log_analysis(state, output, usage_calls=usage)
        body = dict(_investigation_sections(after))["Log observations (source-backed; not a root-cause diagnosis):"]
        self.assertEqual(body.count(" line "), 40)
        self.assertIn("and 160 more verified line(s) kept in the saved case state", body)
        self.assertEqual(len(after.log_findings[0].observations), 200)                              # the state keeps all

    def test_nothing_verifiable_makes_the_result_partial(self):
        report = {"type": "report", "data": {"markdown_summary": "Findings"},
                  "key_log_rows": [{"lineNumber": 1, "text": "wrong text"}]}
        output, _, _, _ = self.run_analysis(report)
        self.assertEqual(output.status, "PARTIAL")
        self.assertEqual(self.run_analysis({"type": "partial_report", "data": {"markdown_summary": "x"},
                                            "key_log_rows": [{"lineNumber": 2, "text": LOG_LINES[1]}]})[0].status,
                         "PARTIAL")

    def test_agent_failures_become_an_error_result_not_an_exception(self):
        for result in (None, {"type": "error"}, {"type": "report", "data": {}}, "text"):
            output, _, _, _ = self.run_analysis(result)
            self.assertEqual(output.status, "ERROR")
            self.assertIn("Beacon Log Agent", output.reason)

    def test_a_raising_agent_is_an_error_result(self):
        source = self.make_source(analyze=lambda **kw: (_ for _ in ()).throw(RuntimeError("agent crashed")))
        state, running, handoff = self.analyzing(source)
        output, usage = analyze_with_formal_agent(source, source.capture("CAP_A"), handoff, state,
                                                  self.llm([]), request=running)
        self.assertEqual((output.status, usage), ("ERROR", []))

    def test_the_error_says_what_kind_of_failure_it_was_without_quoting_it(self):
        # Case 01038996: "failed or returned an unsupported result" gave nothing to go on.
        source = self.make_source(analyze=lambda **kw: (_ for _ in ()).throw(
            RuntimeError("401 for https://gateway.invalid token sk-secret-123")))
        state, running, handoff = self.analyzing(source)
        with patch("traceback.print_exc") as printed:
            output, _ = analyze_with_formal_agent(source, source.capture("CAP_A"), handoff, state, self.llm([]),
                                                  request=running)
        self.assertIn("RuntimeError", output.reason)
        self.assertNotIn("sk-secret-123", output.reason)
        printed.assert_called()                                   # the full cause stays in the server log
        output, _, _, _ = self.run_analysis(None)
        self.assertIn("returned an unsupported result", output.reason)

    def test_a_log_that_changed_since_it_was_attached_is_refused(self):
        source = self.make_source()
        state, running, handoff = self.analyzing(source)
        Path(source.capture("CAP_A").log_path).write_text("changed\n", encoding="utf-8")
        source._facts.clear()
        with self.assertRaises(ValueError):
            analyze_with_formal_agent(source, source.capture("CAP_A"), handoff, state, self.llm([]),
                                      request=running)


class TestEndToEnd(TempFiles):
    """The Investigator asks for the log, then another capture, then one it may no longer open."""

    def plans(self):
        log = {"status": "NEED_EVIDENCE", "source_kind": "LOG", "next_step": "Analyze the log",
               "log_categories": ["connectivity"]}
        return iter([
            json.dumps({**log, "reason": "Look at the disconnect", "requested_fact": "Disconnect cause",
                        "log_time_hint": "12/01/2026 10:02:01"}),
            json.dumps({**log, "reason": "Try the other capture", "requested_fact": "Roaming behaviour",
                        "log_capture_id": "CAP_B", "log_capture_reason": "Its stamp is nearer the failure"}),
            json.dumps({**log, "reason": "And one more", "requested_fact": "Association events",
                        "log_capture_id": "CAP_C", "log_capture_reason": "Maybe it holds the association"}),
            json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "Not enough", "next_step": "Ask the customer",
                        "missing_information": ["AP log"]}),
        ])

    def test_the_full_flow_with_a_real_log_source(self):
        calls, decoded, prompts = [], [], []

        def analyze(**kwargs):
            calls.append(kwargs)
            kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "Analyze"}])
            number = 3 if kwargs["log_path"].endswith("CAP_B.etl.log") else 2
            return {"type": "report", "data": {"markdown_summary": f"analysis {len(calls)}"},
                    "key_log_rows": [{"lineNumber": number, "text": (["other capture line"] + LOG_LINES)[number - 1]
                                      if kwargs["log_path"].endswith("CAP_B.etl.log") else LOG_LINES[number - 1]}]}

        source = self.make_source(analyze=analyze, decode_calls=decoded)
        events = []
        plans = self.plans()
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        result = run_manual_question(
            "Wi-Fi drops every few minutes", self.root / "store", llm=llm, log_source=source,
            ask_investigation=lambda prompt: prompts.append(prompt) or next(plans), progress=events.append)
        state = result["state"]
        self.assertEqual(state["status"], "WAITING_CUSTOMER")
        requests = state["evidence_requests"]
        self.assertEqual([item["status"] for item in requests], ["FOUND", "FOUND", "NOT_FOUND"])
        self.assertEqual(requests[1]["log_capture_reason"], "Its stamp is nearer the failure")
        self.assertEqual(decoded, ["CAP_B"])                                  # exactly one extra decode
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["issue_time"], "12/01/2026 10:02:01")       # the clue steered round 1
        self.assertTrue(calls[1]["log_path"].endswith("CAP_B.etl.log"))       # round 2 used the other capture
        self.assertEqual(len(state["log_findings"]), 2)
        self.assertEqual(len(state["evidence_items"]), 2)
        self.assertNotEqual(state["evidence_items"][0]["source_reference"], state["evidence_items"][1]["source_reference"])
        self.assertTrue(all(len(item["raw_excerpt"]) < 3001 for item in state["evidence_items"]))
        self.assertIn("allowance", requests[2]["status"] and next(
            e["message"] for e in events if e.get("search_status") == "NOT_FOUND"))
        self.assertIn("Other captures in this archive", next(
            e["message"] for e in events if e.get("search_status") == "NOT_FOUND"))
        # The Investigator was told what exists and how much it may still open.
        self.assertIn('"extra_decodes_left": 1', prompts[0])
        self.assertIn('"extra_decodes_left": 0', prompts[2])
        roles = [event["role"] for event in events]
        self.assertEqual(roles.count("LOG_ANALYZER"), 4)                      # started + completed, twice
        self.assertTrue(any(event.get("step") == "CAPTURE_SWITCH" for event in events))
        usage_roles = [call["role"] for call in state["usage_calls"]]
        self.assertEqual(usage_roles.count("LOG_ANALYZER"), 2)               # one counted model call per analysis

    def test_without_a_log_source_the_pasted_excerpt_is_skill_filtered(self):
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "source_kind": "LOG", "reason": "r",
                        "requested_fact": "Disconnect events", "log_categories": ["connectivity"],
                        "next_step": "n"}),
            json.dumps({"status": "INCONCLUSIVE", "reason": "stop", "next_step": "n"}),
        ])
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        with patch("services.handsfree.investigation_demo.load_beacon_skills", return_value={
            "connection_flow": SimpleNamespace(name="Connection Flow", description="test",
                                keywords=["WDI_TASK_DISCONNECT"],
                                exclusive=[], expert_rules="test rules")}):
            result = run_manual_question(
            "Wi-Fi drops", self.root / "store2", llm=llm,
            log_text="10:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n",
            ask_investigation=lambda prompt: next(plans))
        self.assertEqual(result["state"]["evidence_items"][0]["source_reference"], "manual/wifi-log")


class TestParallelWithALog(TempFiles):
    def snapshot(self):
        folder = self.root / "CAP_A"
        folder.mkdir(exist_ok=True)
        log = folder / "trace.etl.log"
        log.write_text("\n".join(LOG_LINES) + "\n", encoding="utf-8")
        return {"case_nbr": "01090001", "domain": "wifi", "log_path": str(log), "etl_path": str(folder / "trace.etl"),
                "issue_times": ["12/01/2026 10:02"], "captures": [{"folder": "CAP_A", "etl_path": str(folder / "trace.etl"),
                                                                    "kind": "wifi"}], "attachment_list": []}

    def test_a_snapshot_and_a_runner_make_a_source_wired_to_that_runner(self):
        calls = []
        runner = SimpleNamespace(
            analyze_log_directed=lambda **kw: calls.append(kw) or {"type": "text", "data": "x"},
            _decode_capture=lambda capture: "")
        source = _log_source_for(self.snapshot(), runner)
        self.assertEqual(source.current_id, "CAP_A")
        source.run_analysis(source.capture("CAP_A"), "Find the disconnect", client="C", time_hint="10:02")
        self.assertEqual((calls[0]["objective"], calls[0]["issue_time"], calls[0]["client"], calls[0]["domain"]),
                         ("Find the disconnect", "10:02", "C", "wifi"))
        self.assertEqual(calls[0]["case_nbr"], "01090001")
        self.assertIsNone(_log_source_for(None, runner))
        self.assertIsNone(_log_source_for(self.snapshot(), None))
        self.assertIsNone(_log_source_for({**self.snapshot(), "log_path": ""}, runner))

    def test_run_parallel_hands_the_source_to_the_investigation_and_replays_the_log_steps(self):
        seen, messages = {}, []

        def runner(text, root, *, progress, log_source=None, **kw):
            seen["source"] = log_source
            progress({"role": "LOG_ANALYZER", "phase": "completed", "message": "done"})
            return {"state": {"status": "COMPLETED"}, "final_route": "DEBUG_REQUIRED"}

        fake_runner = SimpleNamespace(analyze_log_directed=lambda **kw: {}, _decode_capture=lambda c: "")
        run_parallel("01090001", [["2026-12-01 08:00", "Customer", "Wi-Fi drops"]], "Desc", object(),
                     root=self.root / "inv", runner=runner, progress=messages.append,
                     log_snapshot=self.snapshot(), log_runner=fake_runner)
        self.assertEqual(seen["source"].current_id, "CAP_A")
        self.assertTrue(any("case log is available" in message for message in messages))
        self.assertEqual(load_replay(self.root / "inv", "01090001")[0][0]["role"], "LOG_ANALYZER")

    def test_no_decoded_log_means_the_investigation_runs_on_text_only(self):
        seen = {}
        run_parallel("01090001", [["2026-12-01 08:00", "Customer", "Wi-Fi drops"]], "", object(),
                     root=self.root / "inv2", log_snapshot={**self.snapshot(), "log_path": ""},
                     log_runner=SimpleNamespace(),
                     runner=lambda *a, log_source=None, **kw: seen.update(source=log_source) or {"state": {"status": "COMPLETED"}})
        self.assertIsNone(seen["source"])


if __name__ == "__main__":
    unittest.main()
