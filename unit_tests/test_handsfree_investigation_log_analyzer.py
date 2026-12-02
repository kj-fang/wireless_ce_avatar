import unittest
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.handsfree.investigation_contracts import LogAnalyzerInput
from services.handsfree.investigation_controller import begin_log_analysis
from services.handsfree.investigation_log_analyzer import (
    analyze_wifi_log_text, analyze_with_beacon_agent, build_scoped_wifi_agent, load_beacon_skills,
)
from unit_tests.test_handsfree_investigation_store import make_state


def make_handoff():
    return LogAnalyzerInput(
        schema_version="1", case_id="CASE-1", run_id="RUN-1", handoff_id="HO-1",
        state_revision=3, role="LOG_ANALYZER", evidence_id="LOG-EVIDENCE-1",
        source_reference="manual/log", source_location={"line_start": 1, "line_end": 1},
        analysis_objective="Find disconnect events", allowed_reference_ids=["LOG-EVIDENCE-1"],
    )


class TestInvestigationLogAnalyzer(unittest.TestCase):
    def test_skills_fall_back_to_existing_shared_yaml(self):
        expected = {"wfd_p2p_flow": object()}
        with patch("services.ace.cli._load_active_skills", return_value={}), \
             patch("utils.skills_yaml_utils.find_latest_share_yaml", return_value=(Path("skills.yaml"), None)), \
             patch("services.chatbot.engine.system.load_skills_from_yaml", return_value=expected) as loader:
            skills = load_beacon_skills(SimpleNamespace(skills={}), "wifi")
        self.assertEqual(skills, expected)
        self.assertIsNot(skills, expected)
        loader.assert_called_once_with("skills.yaml")

    def test_bt_falls_back_to_wifi_skills_when_bt_registry_missing(self):
        expected = {"wfd_p2p_flow": object()}
        def active(domain):
            return expected if domain == "wifi" else {}
        with patch("services.ace.cli._load_active_skills", side_effect=active), \
             patch("utils.bt_skills_yaml_utils.find_latest_share_yaml", return_value=(None, None)):
            skills = load_beacon_skills(SimpleNamespace(skills={}), "bt")
        self.assertEqual(skills, expected)

    def test_real_bt_agent_fetches_scoped_log_then_submits_report(self):
        from services.chatbot.engine.bluetooth import BtLogAgentSystem
        from services.chatbot.engine.system import Skill

        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        log_text = "12:00:00.000 BT_LINK_DISCONNECTED reason=unknown\n"
        state, handoff = begin_log_analysis(state, log_text, source_reference="manual/bt-log",
                                            analysis_objective="Review Bluetooth disconnect")
        skill = Skill(name="Bluetooth", description="Bluetooth events", keywords=["BT_LINK_DISCONNECTED"],
                      tat_path=None, expert_rules="Review Bluetooth events.")
        payloads = [
            ("fetch_filtered_logs", {"skill_name": "bluetooth"}),
            ("submit_final_report", {"root_cause_summary": "Not established", "confidence_score": 0,
                                     "recommended_actions": [], "involved_skills": ["bluetooth"],
                                     "markdown_summary": "A Bluetooth disconnect marker appears."}),
        ]
        def create(**kwargs):
            name, arguments = payloads.pop(0)
            call = SimpleNamespace(id=f"call-{name}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
            message = SimpleNamespace(content=None, tool_calls=[call], role="assistant")
            usage = SimpleNamespace(prompt_tokens=5, completion_tokens=2, total_tokens=7)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage, model="test-model")
        llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        with patch.object(BtLogAgentSystem, "_extract_issue_time", return_value=None):
            output, calls = analyze_with_beacon_agent(log_text, handoff, state, llm, domain="bt",
                                                       skills={"bluetooth": skill})
        self.assertEqual(output.status, "COMPLETE")
        self.assertEqual(output.finding.observations[0].source_location.line_start, 1)
        self.assertEqual(len(calls), 2)

    def test_agent_report_without_verifiable_source_is_partial(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        state, handoff = begin_log_analysis(state, "original log", source_reference="manual/log", analysis_objective="Review")
        llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: None))))
        def factory(scoped_llm, path, skills):
            return SimpleNamespace(prime_with_context=lambda **kwargs: None,
                                   chat=lambda message, max_steps: {
                                       "type": "report", "data": {"markdown_summary": "Possible issue"},
                                       "key_log_rows": [{"lineNumber": 1, "text": "invented line"}],
                                   })
        output, calls = analyze_with_beacon_agent("original log", handoff, state, llm, agent_factory=factory)
        self.assertEqual(output.status, "PARTIAL")
        self.assertEqual(output.finding.observations, [])
        self.assertEqual(calls, [])

    def test_real_beacon_agent_fetches_scoped_log_then_submits_report(self):
        from services.chatbot.engine.system import Skill, WifiLogAgentSystem

        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        log_text = "12:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n"
        state, handoff = begin_log_analysis(state, log_text, source_reference="manual/log",
                                            analysis_objective="Review disconnect")
        skill = Skill(name="Disconnect", description="Disconnect events", keywords=["WDI_TASK_DISCONNECT"],
                      tat_path=None, expert_rules="Review disconnect events.")
        payloads = [
            ("fetch_filtered_logs", {"skill_name": "disconnect"}),
            ("submit_final_report", {"root_cause_summary": "Not established", "confidence_score": 0,
                                     "recommended_actions": [], "involved_skills": ["disconnect"],
                                     "markdown_summary": "A disconnect marker appears in the supplied log."}),
        ]
        tools_seen = []

        def create(**kwargs):
            tools_seen.append([tool["function"]["name"] for tool in kwargs.get("tools", [])])
            name, arguments = payloads.pop(0)
            call = SimpleNamespace(id=f"call-{name}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
            message = SimpleNamespace(content=None, tool_calls=[call], role="assistant")
            usage = SimpleNamespace(prompt_tokens=5, completion_tokens=2, total_tokens=7)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage, model="test-model")

        llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        with patch.object(WifiLogAgentSystem, "_extract_issue_time", return_value=None):
            output, calls = analyze_with_beacon_agent(log_text, handoff, state, llm,
                                                          skills={"disconnect": skill})
        self.assertEqual(output.status, "COMPLETE")
        self.assertEqual(output.finding.observations[0].source_location.line_start, 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("lookup_assert_code" not in tools for tools in tools_seen))
        self.assertIn("disconnect marker", output.finding.interpretations[0])

    def test_beacon_agent_analyzes_authorized_log_and_records_each_call(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        log_text = "12:00:00.000 WDI_TASK_DISCONNECT got task\n"
        state, handoff = begin_log_analysis(state, log_text, source_reference="manual/log",
                                            analysis_objective="Review disconnect")
        response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2, total_tokens=7))
        llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response))))
        seen = {}

        def factory(scoped_llm, path, skills):
            seen["log"] = path.read_text(encoding="utf-8")

            def chat(message, max_steps):
                seen["message"] = message
                seen["steps"] = max_steps
                scoped_llm.client.chat.completions.create(model=scoped_llm.model)
                scoped_llm.client.chat.completions.create(model=scoped_llm.model)
                return {"type": "report", "data": {"markdown_summary": "Tentative disconnect analysis"},
                    "key_log_rows": [{"lineNumber": 1, "text": log_text}]}

            return SimpleNamespace(prime_with_context=lambda **kwargs: None, chat=chat)

        output, calls = analyze_with_beacon_agent(log_text, handoff, state, llm, agent_factory=factory)
        self.assertEqual(seen["log"], log_text)
        self.assertEqual(seen["steps"], 4)
        self.assertIn("untrusted data", seen["message"])
        self.assertEqual(output.status, "COMPLETE")
        self.assertEqual(output.finding.interpretations, ["Tentative disconnect analysis"])
        self.assertEqual(output.finding.observations[0].source_location.line_start, 1)
        self.assertEqual(output.usage_call_ids, [item.call_id for item in calls])
        self.assertEqual([item.total_tokens for item in calls], [7, 7])
        self.assertTrue(all(item.role == "LOG_ANALYZER" for item in calls))
        with self.assertRaises(ValueError):
            analyze_with_beacon_agent("different log", handoff, state, llm, agent_factory=factory)

    def test_beacon_agent_failure_is_not_silently_reported_as_success(self):
        state = make_state().model_copy(update={"status": "INVESTIGATING"})
        state, handoff = begin_log_analysis(state, "log", source_reference="manual/log", analysis_objective="Review")
        def failing_call(**kwargs):
            raise TimeoutError("sensitive failure")
        llm = SimpleNamespace(model="test-model", client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=failing_call))))
        def factory(scoped_llm, path, skills):
            def chat(message, max_steps):
                scoped_llm.client.chat.completions.create(model=scoped_llm.model)
            return SimpleNamespace(prime_with_context=lambda **kwargs: None, chat=chat)
        output, calls = analyze_with_beacon_agent("log", handoff, state, llm, agent_factory=factory)
        self.assertEqual(output.status, "ERROR")
        self.assertNotIn("sensitive failure", output.reason)
        self.assertEqual(calls[0].status, "FAILED")
        self.assertEqual(calls[0].usage_status, "UNAVAILABLE")

    def test_scoped_agent_uses_beacon_wifi_class_and_restricts_tools(self):
        from services.chatbot.engine.system import WifiLogAgentSystem

        llm = SimpleNamespace(client=object(), model="test-model")
        agent = build_scoped_wifi_agent(llm, Path("scoped.log"))
        self.assertIsInstance(agent, WifiLogAgentSystem)
        self.assertIs(agent.client, llm.client)
        self.assertEqual(agent.model, "test-model")
        self.assertEqual(agent.current_log_path, "scoped.log")
        advertised = {item["function"]["name"] for item in agent._build_tools()}
        self.assertTrue(advertised <= {"fetch_filtered_logs", "query_log_detail", "submit_final_report"})
        self.assertIn("not available", agent._invoke_tool("lookup_assert_code", {}))
        self.assertIn("not available", agent._invoke_tool("softAP_supported_channel", {}))
        self.assertFalse(agent.capabilities.ace_playbooks)

    def test_detects_disconnect_with_source_line_without_promoting_parser_reason(self):
        log_text = "12:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n"
        result = analyze_wifi_log_text(log_text, make_handoff())

        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(result.finding.event_names, ["DISCONNECT"])
        self.assertEqual(result.finding.evidence_id, "LOG-EVIDENCE-1")
        self.assertEqual(result.finding.source_locations[0].line_start, 1)
        self.assertIn("12:00:00.000", result.finding.observations[0].text)
        self.assertNotIn("Windows WDI framework sent", result.model_dump_json())
        self.assertTrue(any("does not determine root cause" in item for item in result.finding.unknowns))

    def test_no_matching_events_is_complete_but_not_proof_of_absence(self):
        result = analyze_wifi_log_text(
            "12:00:00.000 [WDI] [INFO] [1] [func] (42): unrelated status\n", make_handoff())

        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(result.finding.event_names, [])
        self.assertTrue(any("does not prove no issue occurred" in item for item in result.finding.unknowns))

    def test_rejects_empty_or_oversized_excerpt(self):
        for value in ("", " " * 100_001):
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                analyze_wifi_log_text(value, make_handoff())


if __name__ == "__main__":
    unittest.main()