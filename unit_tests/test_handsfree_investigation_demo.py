import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.handsfree.investigation_demo import main, run_echo_sample, run_manual_question, run_simulation
from services.handsfree.investigation_store import InvestigationStore
from unit_tests.test_handsfree_investigation_question import fake_llm as classifier_llm


REWRITE_TEXT = "**Answer**\n- Customer-safe rewrite of the Echo result"


def fake_llm(output):
    llm = classifier_llm(output)
    classifier = llm.client.chat.completions.create

    def create(**kwargs):
        if kwargs["messages"][-1]["content"].startswith("Rewrite "):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=REWRITE_TEXT))], usage=None)
        prompt = kwargs["messages"][0]["content"]
        if "\nCANDIDATES:\n" not in prompt:
            return classifier(**kwargs)
        candidates = json.loads(prompt.split("\nCANDIDATES:\n", 1)[1])
        assessments = [{"evidence_id": item["evidence_id"], "relevance": "DIRECT", "confidence": "HIGH",
                        "quote": item["raw_excerpt"], "reason": "Relevant source report"} for item in candidates]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"assessments": assessments})))], usage=None)

    llm.client.chat.completions.create = create
    return llm


class TestInvestigationDemo(unittest.TestCase):
    def test_found_comment_produces_review_draft_and_persisted_state(self):
        with tempfile.TemporaryDirectory() as root:
            result = run_simulation("Failure on CHANNEL 100", "channel", Path(root))
            self.assertEqual(result["mode"], "SIMULATION_ONLY")
            self.assertEqual(result["model_usage"], "NO_MODEL_CALL")
            self.assertEqual(result["events"], ["RECEIVED", "INVESTIGATING", "RETRIEVING", "INVESTIGATING", "COMPLETED"])
            self.assertTrue(result["review_required"])
            self.assertIn("not a diagnosis", result["draft"])
            self.assertEqual(result["state"]["evidence_items"][0]["source_reference"], "demo/comment")
            self.assertEqual(InvestigationStore(Path(root)).load("DEMO001").status, "COMPLETED")

    def test_question_draft_is_finalized_and_persisted_by_orchestrator(self):
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "Documentation question"}))
        answer = json.dumps({"status": "ANSWERED", "answer": "Echo documentation answer", "reason": "Supported"})
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("What is DFS?", Path(root), llm=llm, ask_question=lambda prompt: answer)
            stored = InvestigationStore(Path(root)).load("MANUAL001")
            self.assertEqual(stored.review_draft.body, result["reviewer_draft"])
            self.assertEqual(stored.review_draft.technical_review_status, "PENDING")
            self.assertEqual(stored.agent_decisions[-1].decision, "DRAFT_READY_FOR_REVIEW")
            self.assertEqual(stored.agent_decisions[-1].agent, "ORCHESTRATOR")
            self.assertEqual(len(stored.usage_calls), 3)
            self.assertEqual(stored.usage_calls[-1].role, "REPLY_WRITER")
            self.assertEqual(stored.agent_decisions[-1].usage_call_ids, [stored.usage_calls[-1].call_id])

    def test_investigation_returns_to_orchestrator_with_partial_results(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plan = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No logs",
                           "missing_information": ["Failure log"], "next_step": "Collect the failure log"})
        updates = []
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi disconnects", Path(root), llm=llm,
                                         ask_investigation=lambda prompt: plan, progress=updates.append)
        self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
        self.assertEqual([(item["role"], item["phase"]) for item in updates[-2:]],
                         [("ORCHESTRATOR", "started"), ("ORCHESTRATOR", "completed")])
        self.assertIn("Collect the failure log", result["reviewer_draft"])
        self.assertIn("Failure log", result["reviewer_draft"])
        self.assertEqual(result["state"]["review_draft"]["technical_review_status"], "PENDING")
        self.assertEqual(len(result["state"]["usage_calls"]), 3)

    def test_debug_run_analyzes_local_wifi_log_then_returns_findings_to_echo(self):
        from services.handsfree.investigation_log_analyzer import analyze_with_beacon_agent

        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Reported disconnect"}))
        plan = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "Need full logs",
                           "missing_information": ["AP event log"], "next_step": "Collect AP event log"})
        log_plan = json.dumps({"status": "NEED_EVIDENCE", "source_kind": "LOG", "reason": "Review log",
                       "requested_fact": "Inspect Wi-Fi disconnect markers", "log_categories": ["connectivity"],
                       "next_step": "Analyze the supplied log"})
        log_text = "12:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n"
        prompts = []
        updates = []
        responses = iter([log_plan, plan])

        def fake_factory(scoped_llm, path, skills):
            def chat(message, max_steps):
                scoped_llm.client.chat.completions.create(messages=[{"content": message}])
                return {"type": "report", "data": {"markdown_summary": "Unverified disconnect interpretation"},
                    "key_log_rows": [{"lineNumber": 1, "text": log_text}]}
            return SimpleNamespace(prime_with_context=lambda **kwargs: None, chat=chat)

        def fake_analyze(text, handoff, state, model, skills, domain):
            return analyze_with_beacon_agent(text, handoff, state, model, domain=domain, agent_factory=fake_factory)

        with tempfile.TemporaryDirectory() as root, \
             patch("services.handsfree.investigation_demo.load_beacon_skills", return_value={
                 "connection_flow": SimpleNamespace(name="Connection Flow", description="test",
                                                     keywords=["WDI_TASK_DISCONNECT"],
                                                     exclusive=[], expert_rules="test rules")}), \
             patch("services.handsfree.investigation_demo.analyze_with_beacon_agent", side_effect=fake_analyze):
            result = run_manual_question(
                "Investigate this Wi-Fi disconnect", Path(root), llm=llm,
                ask_investigation=lambda prompt: prompts.append(prompt) or next(responses),
                log_text=log_text, progress=updates.append,
            )

        self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
        self.assertEqual(result["state"]["log_findings"][0]["interpretations"], ["Unverified disconnect interpretation"])
        self.assertIn("Unverified disconnect interpretation", result["reviewer_draft"])
        self.assertIn("Unverified disconnect interpretation", prompts[1])
        self.assertEqual([item["role"] for item in result["state"]["usage_calls"]],
                 ["ORCHESTRATOR", "INVESTIGATION", "LOG_ANALYZER", "INVESTIGATION", "REPLY_WRITER"])
        log_events = [event for event in updates if event["role"] == "LOG_ANALYZER"]
        self.assertEqual([event["phase"] for event in log_events], ["started", "completed"])
        self.assertEqual(len(log_events[-1]["usage_calls"]), 1)
        starts = [event["role"] for event in updates if event["phase"] == "started"]
        self.assertEqual(starts, ["ORCHESTRATOR", "INVESTIGATION", "EVIDENCE_RETRIEVAL",
                      "LOG_ANALYZER", "INVESTIGATION", "ORCHESTRATOR", "ORCHESTRATOR"])
        self.assertEqual(log_events[0]["message"], "Inspect Wi-Fi disconnect markers")

    def test_question_route_does_not_dispatch_attached_log(self):
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "General documentation question"}))
        answer = json.dumps({"status": "ANSWERED", "answer": "General answer", "reason": "Supported"})
        progress = []
        log_text = "12:00:00.000 [WDI] [INFO] [1] [func] (42): WDI_TASK_DISCONNECT got task\n"
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("What is DFS?", Path(root), llm=llm,
                                         ask_question=lambda prompt: answer,
                                         log_text=log_text, progress=progress.append)
        self.assertEqual(result["state"]["status"], "COMPLETED")
        self.assertEqual(result["state"]["log_findings"], [])
        self.assertFalse(any(event["role"] == "LOG_ANALYZER" for event in progress))

    def test_missing_skills_blocks_before_log_model_call(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Reported failure"}))
        plan = json.dumps({"status": "NEED_EVIDENCE", "source_kind": "LOG", "reason": "Review log",
                           "requested_fact": "Inspect WFD", "log_categories": ["p2p"],
                           "next_step": "Analyze the log"})
        updates = []
        with tempfile.TemporaryDirectory() as root, \
             patch("services.handsfree.investigation_demo.load_beacon_skills", return_value={}), \
             patch("services.handsfree.investigation_demo.analyze_with_beacon_agent") as agent:
            result = run_manual_question("Miracast connection fails", Path(root), llm=llm,
                                         ask_investigation=lambda prompt: plan,
                                         log_text="synthetic log", progress=updates.append)
        agent.assert_not_called()
        self.assertEqual(result["state"]["status"], "BLOCKED")
        self.assertIn("Echo response did not match the investigation contract", result["reviewer_draft"])
        self.assertFalse(any(call["role"] == "LOG_ANALYZER" for call in result["state"]["usage_calls"]))
        self.assertFalse(any(event["role"] == "EVIDENCE_RETRIEVAL" for event in updates))

    def test_missing_keyword_requests_customer_input(self):
        with tempfile.TemporaryDirectory() as root:
            result = run_simulation("Wi-Fi disconnects", "channel", Path(root))
            self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
            self.assertEqual(result["state"]["evidence_requests"][0]["status"], "NOT_FOUND")
            self.assertEqual(result["state"]["evidence_items"], [])
            self.assertIn("channel", result["draft"])

    def test_empty_input_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            for comment, keyword in ((" ", "channel"), ("hello", " ")):
                with self.subTest(comment=comment, keyword=keyword), self.assertRaises(ValueError):
                    run_simulation(comment, keyword, Path(root))

    def test_echo_sample_uses_plan_and_preserves_unknown_usage(self):
        response = json.dumps({"status": "NEED_EVIDENCE", "reason": "Check the channel",
                               "requested_fact": "Channel", "search_hints": ["channel"],
                               "next_step": "Check the reported channel"})
        prompts = []
        with tempfile.TemporaryDirectory() as root:
            result = run_echo_sample(Path(root), ask=lambda prompt: prompts.append(prompt) or response)
            self.assertEqual(result["mode"], "ECHO_SYNTHETIC_PROTOTYPE")
            self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
            self.assertEqual(result["state"]["evidence_requests"][0]["status"], "FOUND")
            self.assertEqual(result["state"]["usage_calls"][0]["usage_status"], "UNAVAILABLE")
            self.assertIsNone(result["state"]["usage_calls"][0]["total_tokens"])
            self.assertIn("Synthetic example", prompts[0])
            self.assertTrue(result["review_required"])
            self.assertEqual(result["reviewer_only"]["echo_next_steps"][0]["next_step"], "Check the reported channel")
            self.assertIn("INTERNAL, reviewer only", result["reviewer_draft"])
            self.assertIn("Check the reported channel", result["reviewer_draft"])
            self.assertNotIn("Check the reported channel", result["draft"])
            stored = InvestigationStore(Path(root)).load("DEMO001")
            self.assertEqual(stored.echo_advice[0].next_step, "Check the reported channel")

    def test_echo_sample_blocks_when_echo_unavailable(self):
        def unavailable(prompt):
            raise TimeoutError("offline")
        with tempfile.TemporaryDirectory() as root:
            result = run_echo_sample(Path(root), ask=unavailable)
            self.assertEqual(result["state"]["status"], "BLOCKED")
            self.assertEqual(result["state"]["usage_calls"][0]["status"], "FAILED")
            self.assertEqual(result["state"]["evidence_items"], [])
            self.assertEqual(result["reviewer_only"]["echo_next_steps"], [])
            self.assertNotIn("Echo next-step suggestions", result["reviewer_draft"])

    def test_echo_sample_rejects_custom_comment_before_network_call(self):
        with patch("services.handsfree.investigation_demo.plan_next_step") as planner:
            with self.assertRaises(SystemExit):
                main(["--echo-sample", "--comment", "private content"])
            planner.assert_not_called()

    def test_manual_question_routes_to_echo_answer(self):
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "Documentation question"}))
        answer = json.dumps({"status": "ANSWERED", "answer": "Echo documentation answer", "reason": "Supported",
                             "citations": ["Document 1"]})
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Is MLO supported?", Path(root), llm=llm, ask_question=lambda prompt: answer)
            self.assertEqual((result["selected_route"], result["final_route"]), ("QUESTION", "QUESTION"))
            self.assertEqual(result["state"]["status"], "COMPLETED")
            self.assertIn("Echo documentation answer", result["reviewer_draft"])
            self.assertIn("Document 1", result["reviewer_draft"])
            self.assertEqual([usage["role"] for usage in result["state"]["usage_calls"]],
                             ["ORCHESTRATOR", "QUESTION_ANSWER", "REPLY_WRITER"])
            self.assertTrue(result["review_required"])

    def test_progress_events_surround_actual_question_work(self):
        updates = []
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "Documentation question"}))
        def answer(prompt):
            self.assertEqual(updates[-1]["role"], "QUESTION_ANSWER")
            self.assertEqual(updates[-1]["phase"], "started")
            return json.dumps({"status": "ANSWERED", "answer": "Echo answer", "reason": "Supported"})
        with tempfile.TemporaryDirectory() as root:
            run_manual_question("What is DFS?", Path(root), llm=llm, ask_question=answer,
                                progress=updates.append)
        self.assertEqual([(item["role"], item["phase"]) for item in updates], [
            ("ORCHESTRATOR", "started"), ("ORCHESTRATOR", "completed"),
            ("QUESTION_ANSWER", "started"), ("QUESTION_ANSWER", "completed"),
            ("ORCHESTRATOR", "started"), ("ORCHESTRATOR", "completed"),  # writing the customer-safe reply
            ("ORCHESTRATOR", "started"), ("ORCHESTRATOR", "completed"),  # assembling the draft
        ])
        self.assertEqual(updates[5]["step"], "REPLY_READY")
        self.assertEqual(updates[5]["usage"]["role"], "REPLY_WRITER")
        self.assertEqual(updates[3]["answer"], "Echo answer")
        self.assertEqual(updates[-1]["step"], "DRAFT_READY")
        self.assertEqual(updates[-1]["technical_review_status"], "PENDING")
        self.assertEqual(updates[-1]["model_usage"], "NO_MODEL_CALL")

    def test_manual_plain_echo_answer_uses_formatter_and_keeps_original(self):
        outputs = iter([
            '{"route":"QUESTION","reason":"Documentation question"}',
            '{"status":"ANSWERED","reason":"Echo provided an answer"}',
            "Answer:\n1. UHB support depends on the platform BIOS.",
        ])
        llm = fake_llm("")
        llm.client.chat.completions.create = lambda **kwargs: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=next(outputs)))], usage=None,
        )
        original = "**UHB support** depends on the platform BIOS.\n\nSource: platform documentation."
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("How do I enable UHB?", Path(root), llm=llm,
                                         ask_question=lambda prompt: original)
            self.assertEqual(result["state"]["status"], "COMPLETED")
            self.assertEqual(result["state"]["echo_answers"][0]["answer"], original)
            self.assertIn(original, result["reviewer_draft"])
            self.assertEqual([usage["role"] for usage in result["state"]["usage_calls"]],
                             ["ORCHESTRATOR", "QUESTION_ANSWER", "QUESTION_FORMATTER", "REPLY_WRITER"])

    def test_manual_debug_route_runs_echo_plan_and_text_retrieval(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plan = json.dumps({"status": "NEED_EVIDENCE", "reason": "Check channel",
                           "requested_fact": "Channel and time", "search_hints": ["channel", "10:02"],
                           "next_step": "Collect the failure log"})
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi fails on channel 100 at 10:02", Path(root), llm=llm,
                                         ask_investigation=lambda prompt: plan)
            self.assertEqual((result["selected_route"], result["final_route"]), ("DEBUG_REQUIRED", "DEBUG_REQUIRED"))
            self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
            self.assertEqual(len(result["state"]["evidence_items"]), 1)
            self.assertIn("Collect the failure log", result["reviewer_draft"])

    def test_manual_history_evidence_returns_to_echo(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "reason": "Compare channels",
                        "requested_fact": "Passing channel", "search_hints": ["channel"],
                        "next_step": "Search prior comments"}),
            json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "Need a log",
                        "missing_information": ["Failure log"], "next_step": "Request the failure log"}),
        ])
        prompts = []
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi fails on channel 100", Path(root), llm=llm,
                                         history=["Passing case used channel 36"],
                                         description="Channel comparison for the test",
                                         ask_investigation=lambda prompt: prompts.append(prompt) or next(plans))
            self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
            self.assertEqual(result["state"]["current_round"], 1)
            self.assertEqual(len(prompts), 2)
            self.assertIn('"available_source_counts": {"CUSTOMER_COMMENT": 2, "OTHER": 1}', prompts[0])
            self.assertIn("Passing case used channel 36", prompts[1])
            self.assertIn("manual/history/1", prompts[1])
            references = [item["source_reference"] for item in result["state"]["evidence_items"]]
            self.assertIn("manual/history/1", references)
            self.assertIn("manual/description", references)
            self.assertIn("Request the failure log", result["reviewer_draft"])
            self.assertTrue(any(usage["role"] == "EVIDENCE_RETRIEVAL" for usage in result["state"]["usage_calls"]))
            self.assertTrue(any(item["agent"] == "EVIDENCE_RETRIEVAL" for item in result["state"]["agent_decisions"]))

    def test_more_than_five_comments_continue_after_batched_assessment(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "reason": "Check prior results", "requested_fact": "Channel",
                        "search_hints": ["channel"], "next_step": "Review the reported channel"}),
            json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "Need real logs",
                        "missing_information": ["Failure log"], "next_step": "Collect the failure log"}),
        ])
        updates = []
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi fails on channel 100", Path(root), llm=llm,
                                         history=[f"Earlier test used channel {index}" for index in range(6)],
                                         ask_investigation=lambda prompt: next(plans), progress=updates.append)
        self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
        self.assertEqual(result["state"]["current_round"], 1)
        self.assertEqual(result["state"]["evidence_requests"][0]["status"], "FOUND")
        self.assertEqual(len(result["state"]["evidence_items"]), 7)
        self.assertEqual(len([call for call in result["state"]["usage_calls"]
                              if call["role"] == "EVIDENCE_RETRIEVAL"]), 2)
        completed = next(event for event in updates if event["role"] == "EVIDENCE_RETRIEVAL"
                         and event["phase"] == "completed")
        self.assertEqual(len(completed["usage_calls"]), 2)
        self.assertIsNone(completed["usage"])
        self.assertTrue(any(event["message"] == "Assessing candidate batch 2/2" for event in updates))

    def test_retrieval_events_show_assessment_and_usage(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "reason": "Check channel", "requested_fact": "Channel",
                        "search_hints": ["channel"], "next_step": "Check channel"}),
            json.dumps({"status": "INCONCLUSIVE", "reason": "Need real logs", "next_step": "Collect logs"}),
        ])
        updates = []
        with tempfile.TemporaryDirectory() as root:
            run_manual_question("Wi-Fi disconnects", Path(root), llm=llm, history=["channel 100"],
                                ask_investigation=lambda prompt: next(plans), progress=updates.append)
        completed = next(event for event in updates if event["role"] == "EVIDENCE_RETRIEVAL" and event["phase"] == "completed")
        self.assertEqual(completed["usage"]["role"], "EVIDENCE_RETRIEVAL")
        self.assertIsNone(completed["model_usage"])
        self.assertEqual(completed["assessments"][0]["relevance"], "DIRECT")
        self.assertEqual(completed["evidence"][0]["excerpt"], "channel 100")

    def test_manual_investigation_stops_at_three_searches(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        def make_plan(term):
            return json.dumps({"status": "NEED_EVIDENCE", "reason": f"Check {term}",
                               "requested_fact": term, "search_hints": [term],
                               "next_step": f"Search for {term}"})
        plans = iter([make_plan("channel"), make_plan("timestamp"), make_plan("driver"), make_plan("adapter")])
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi disconnects", Path(root), llm=llm,
                                         history=["channel 36", "timestamp 10:02", "driver version 1"],
                                         ask_investigation=lambda prompt: next(plans))
            self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
            self.assertEqual(result["state"]["current_round"], 3)
            self.assertEqual(len(result["state"]["evidence_requests"]), 3)
            self.assertEqual(result["state"]["stop_reason"], "Investigation round limit reached")
            # Out of rounds: the customer is asked for the standard information, with no extra model call.
            self.assertIn("To continue, please provide:", result["reviewer_draft"])
            self.assertFalse(any(call["role"] == "REPLY_WRITER" for call in result["state"]["usage_calls"]))

    def test_literal_no_match_is_not_claimed_as_absent_evidence(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "reason": "Search the text", "requested_fact": "Channel",
                        "search_hints": ["operating frequency"], "next_step": "Check the channel"}),
            json.dumps({"status": "INCONCLUSIVE", "reason": "Literal search cannot establish absence",
                        "next_step": "Review the supplied comments"}),
        ])
        prompts = []
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi disconnects", Path(root), llm=llm,
                                         history=["The passing test used channel 36"],
                                         ask_investigation=lambda prompt: prompts.append(prompt) or next(plans))
            self.assertEqual(result["state"]["evidence_requests"][0]["status"], "NO_LITERAL_MATCH")
            self.assertIn("NO_LITERAL_MATCH", prompts[1])
            self.assertIn("does not prove the fact is absent", prompts[1])
            self.assertEqual(result["state"]["status"], "INCONCLUSIVE")

    def test_no_new_evidence_allows_final_customer_request_but_not_more_searches(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        plans = iter([
            json.dumps({"status": "NEED_EVIDENCE", "reason": "First search", "requested_fact": "Channel",
                        "search_hints": ["channel"], "next_step": "Check channel"}),
            json.dumps({"status": "NEED_EVIDENCE", "reason": "Second search", "requested_fact": "Failure channel",
                        "search_hints": ["channel"], "next_step": "Check the failure"}),
            json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No log in the supplied text",
                        "missing_information": ["Failure log"], "next_step": "Request the failure log"}),
        ])
        prompts = []
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Wi-Fi disconnects", Path(root), llm=llm,
                                         history=["The failure used channel 100"],
                                         ask_investigation=lambda prompt: prompts.append(prompt) or next(plans))
            self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
            self.assertEqual(result["state"]["current_round"], 2)
            self.assertEqual(len(result["state"]["evidence_requests"]), 2)
            self.assertEqual(len(result["state"]["evidence_items"]), 1)
            self.assertIn('"last_search_produced_no_new_evidence": true', prompts[2])
            self.assertIn("Request the failure log", result["reviewer_draft"])

    def test_a_new_customer_comment_continues_the_waiting_case(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        ask_for_log = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No log supplied",
                                  "missing_information": ["Failure log"], "next_step": "Request the failure log"})
        search = json.dumps({"status": "NEED_EVIDENCE", "reason": "Look in the new comment",
                             "requested_fact": "Failure channel", "search_hints": ["channel"],
                             "next_step": "Check the new comment"})
        prompts = []
        with tempfile.TemporaryDirectory() as root:
            first = run_manual_question("Wi-Fi disconnects", Path(root), llm=llm,
                                        ask_investigation=lambda prompt: ask_for_log)
            self.assertEqual(first["state"]["status"], "WAITING_CUSTOMER")
            replies = iter([search, ask_for_log])
            seen = []
            second = run_manual_question("It fails on channel 100", Path(root), llm=llm, resume=True,
                                         progress=seen.append,
                                         ask_investigation=lambda prompt: prompts.append(prompt) or next(replies))
            state = second["state"]
            self.assertEqual((state["run_id"], state["input_revision"]), ("MANUAL-RUN-2", 1))
            self.assertEqual([item["text"] for item in state["previous_inputs"]], ["Wi-Fi disconnects"])
            self.assertEqual(state["customer_input"]["text"], "It fails on channel 100")
            self.assertEqual(second["events"][0], "WAITING_CUSTOMER")
            resumed = [event for event in seen if event.get("step") == "RESUMED"]
            self.assertEqual(len(resumed), 1)
            self.assertIn("MANUAL-RUN-2", resumed[0]["message"])
            self.assertIn("1 earlier comment(s)", resumed[0]["message"])
            self.assertIn('"earlier_customer_comments": ["Wi-Fi disconnects"]', prompts[0])
            self.assertEqual([item["source_reference"] for item in state["evidence_items"]], ["manual/comment"])
            self.assertEqual(InvestigationStore(Path(root)).load("MANUAL001").run_id, "MANUAL-RUN-2")
            self.assertTrue(any(item["decision"] == "RUN_RESUMED" for item in state["agent_decisions"]))

    def test_resume_without_an_earlier_case_is_refused_and_a_blocked_case_takes_a_new_comment(self):
        llm = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
        ask = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "No log", "missing_information": ["Log"],
                          "next_step": "Request the log"})
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                run_manual_question("More details", Path(root), llm=llm, resume=True)
            blocked = run_manual_question("Wi-Fi disconnects", Path(root), llm=fake_llm("invalid"))
            self.assertEqual(blocked["state"]["status"], "BLOCKED")           # the classifier answered nonsense
            again = run_manual_question("More details", Path(root), llm=llm, resume=True,
                                        ask_investigation=lambda prompt: ask)
            self.assertEqual(again["state"]["status"], "WAITING_CUSTOMER")
            self.assertEqual(again["state"]["run_id"], "MANUAL-RUN-2")

    def test_manual_question_echo_can_fall_back_to_debug(self):
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "Question"}))
        answer = json.dumps({"status": "DEBUG_REQUIRED", "reason": "Case specific"})
        plan = json.dumps({"status": "NEED_CUSTOMER_INPUT", "reason": "Missing log",
                           "missing_information": ["Log"], "next_step": "Request a log"})
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Why does my adapter disconnect?", Path(root), llm=llm,
                                         ask_question=lambda prompt: answer, ask_investigation=lambda prompt: plan)
            self.assertEqual((result["selected_route"], result["final_route"]), ("QUESTION", "DEBUG_REQUIRED"))
            self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
            self.assertIn("Request a log", result["reviewer_draft"])

    def test_manual_classification_failure_stops_without_echo(self):
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Is MLO supported?", Path(root), llm=fake_llm("invalid"),
                                         ask_question=lambda prompt: self.fail("must not call Echo"))
            self.assertIsNone(result["selected_route"])
            self.assertEqual(result["state"]["status"], "BLOCKED")

    def test_manual_echo_failure_blocks_and_keeps_classification(self):
        llm = fake_llm(json.dumps({"route": "QUESTION", "reason": "Documentation question"}))
        def unavailable(prompt):
            raise TimeoutError("offline")
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Is MLO supported?", Path(root), llm=llm, ask_question=unavailable)
            self.assertEqual(result["selected_route"], "QUESTION")
            self.assertEqual(result["state"]["status"], "BLOCKED")
            self.assertEqual(result["state"]["usage_calls"][-1]["status"], "FAILED")
            # Like handsfree: no rewrite for an unanswered question, a manual-review notice instead.
            self.assertIn("Manual review is required.", result["reviewer_draft"])
            self.assertIn("Raw Echo answer:\n(no answer returned)", result["reviewer_draft"])
            self.assertEqual([usage["role"] for usage in result["state"]["usage_calls"]],
                             ["ORCHESTRATOR", "QUESTION_ANSWER"])

    def test_manual_clarification_does_not_call_echo(self):
        llm = fake_llm(json.dumps({"route": "NEED_CLARIFICATION", "reason": "Unclear"}))
        with tempfile.TemporaryDirectory() as root:
            result = run_manual_question("Help", Path(root), llm=llm,
                                         ask_question=lambda prompt: self.fail("must not call Echo"))
            self.assertEqual(result["state"]["status"], "WAITING_CUSTOMER")
            # The classifier's reason is kept and the customer request is written from it.
            self.assertEqual(result["state"]["stop_reason"], "Unclear")
            self.assertIn("Customer-safe rewrite of the Echo result", result["reviewer_draft"])
            self.assertIn("  - Unclear", result["reviewer_draft"])


if __name__ == "__main__":
    unittest.main()