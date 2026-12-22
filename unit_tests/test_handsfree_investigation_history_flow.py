"""The whole investigation with earlier support comments on the case: Investigation (Echo) plans a search of them,
Evidence Retrieval searches and judges relevance, Investigation decides whether they already answer. No real model,
archive or log agent is used."""
import json
from types import SimpleNamespace

from services.handsfree.investigation_demo import run_manual_question
from unit_tests.test_handsfree_investigation_demo import fake_llm
from unit_tests.test_handsfree_investigation_history import QUOTE, ROWS
from unit_tests.test_handsfree_investigation_narrowing_flow import (
    STOP, WITH_TIME, NarrowingFlow, log_plan,
)

REPLY = "As mentioned in our reply of 2026-12-08, please update the driver to 23.60 or later."
FIRST_RULE = "THE FIRST STEP IS FIXED"


def text_plan(hints=("23.60", "driver"), fact="The answer the support side already gave"):
    return json.dumps({"status": "NEED_EVIDENCE", "source_kind": "TEXT", "reason": "Earlier replies may answer it",
                       "requested_fact": fact, "search_hints": list(hints), "next_step": "Search the earlier replies"})


def claim(evidence_id, quote=QUOTE):
    return json.dumps({"status": "ANSWERED_FROM_HISTORY", "reason": "The support side already gave this answer",
                       "next_step": "Reply from the earlier answer", "answer_evidence_ids": [evidence_id],
                       "answer_quote": quote})


def case_data(prompt):
    return json.loads(prompt.split("CASE DATA:\n", 1)[1])


def evidence_of(prompt, who):
    """The evidence_id of the retrieved excerpt written by `who` (an author type), from what Echo is shown."""
    for item in case_data(prompt)["candidate_evidence"]:
        if f"by {who})" in item["source_reference"]:
            return item["evidence_id"]
    raise AssertionError(f"no evidence by {who} in: {case_data(prompt)['candidate_evidence']}")


def llm():
    base = fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))
    inner = base.client.chat.completions.create

    def create(**kwargs):
        if kwargs["messages"][0]["content"].startswith("You are an Intel Wireless support engineer writing"):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=REPLY))], usage=None)
        return inner(**kwargs)

    base.client.chat.completions.create = create
    return base


class HistoryFlow(NarrowingFlow):
    def run_with(self, script, *, rows=ROWS, **kwargs):
        """`script`: Echo's answers, in order; an item may be a function of the prompt."""
        self.prompts, events = [], []
        steps = iter(script)

        def ask(prompt):
            self.prompts.append(prompt)
            step = next(steps)
            return step(prompt) if callable(step) else step

        self.runs = getattr(self, "runs", 0) + 1
        result = run_manual_question(WITH_TIME, self.root / f"store{self.runs}", llm=llm(), log_source=self.build(),
                                     ask_investigation=ask, progress=events.append, narrowing=True, case_context=True,
                                     history_rows=rows, history_check=kwargs.pop("history_check", True), **kwargs)
        return result, events

    def steps(self, events, step):
        return [e for e in events if e.get("step") == step]


class TestAnswerFromHistory(HistoryFlow):
    def test_a_support_comment_that_already_answers_ends_the_case_without_any_log_analysis(self):
        result, events = self.run_with([text_plan(), lambda prompt: claim(evidence_of(prompt, "Agent"))])
        state = result["state"]
        self.assertEqual(state["status"], "COMPLETED")
        self.assertEqual(state["history_answer"]["basis"][0]["quote"], QUOTE)
        self.assertEqual(state["history_answer"]["basis"][0]["author"], "Agent")
        self.assertEqual((self.analyses, self.loads), ([], []))                  # no archive, no log analysis
        self.assertEqual(len(self.prompts), 2)                                   # plan the search, then decide
        self.assertEqual(result["customer_reply"], REPLY)
        self.assertIn(QUOTE, result["reviewer_draft"])
        self.assertEqual((state["current_round"], state["max_rounds"]), (1, 4))
        roles = [e["role"] for e in events if e.get("step") in {"ANSWERED_FROM_HISTORY"}]
        self.assertEqual(roles, ["INVESTIGATION"])                               # Investigation is the one that decides
        self.assertTrue(any(e["role"] == "EVIDENCE_RETRIEVAL" and e["phase"] == "completed"
                            and "retained" in e["message"] for e in events))     # Evidence only collected
        self.assertEqual([c["role"] for c in state["usage_calls"]].count("INVESTIGATION"), 2)

    def test_the_first_question_to_echo_fixes_the_first_step_and_offers_answering(self):
        self.run_with([text_plan(), lambda prompt: claim(evidence_of(prompt, "Agent"))])
        self.assertIn(FIRST_RULE, self.prompts[0])
        self.assertIn("ANSWERED_FROM_HISTORY", self.prompts[0])
        self.assertNotIn(FIRST_RULE, self.prompts[1])                            # only the first step is fixed
        self.assertIn("ANSWERED_FROM_HISTORY", self.prompts[1])

    def test_the_excerpts_echo_sees_name_the_time_and_the_author_type(self):
        self.run_with([text_plan(), lambda prompt: claim(evidence_of(prompt, "Agent"))])
        sources = [item["source_reference"] for item in case_data(self.prompts[1])["candidate_evidence"]]
        self.assertIn("case-history/2 (2026-12-08 11:00:00 by Agent)", sources)

    def test_when_nothing_answers_the_log_is_analyzed_with_its_three_rounds_left(self):
        result, events = self.run_with([text_plan(hints=("resume",)), log_plan(), STOP])
        state = result["state"]
        self.assertIsNone(state["history_answer"])
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual((state["current_round"], state["max_rounds"]), (2, 4))   # one text round, one log round

    def test_a_search_that_finds_nothing_goes_on_to_the_log_too(self):
        result, events = self.run_with([text_plan(hints=("no such phrase anywhere",)), log_plan(), STOP])
        self.assertEqual(len(self.analyses), 1)
        self.assertIsNone(result["state"]["history_answer"])


class TestTheFirstStepIsFixed(HistoryFlow):
    def test_a_log_request_first_is_refused_once_and_echo_is_asked_again(self):
        result, events = self.run_with([log_plan(), text_plan(hints=("resume",)), log_plan(), STOP])
        self.assertEqual(len(self.prompts), 4)
        self.assertIn("Note about your previous answer", self.prompts[1])
        self.assertTrue(self.steps(events, "HISTORY_FIRST"))
        self.assertEqual(len(self.analyses), 1)                                  # the log came after the search
        self.assertEqual(result["state"]["evidence_requests"][0]["source_types"], ["CUSTOMER_COMMENT"])

    def test_if_echo_still_refuses_the_investigation_goes_on_with_its_plan(self):
        result, events = self.run_with([log_plan(), log_plan(), STOP])
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual(len(self.steps(events, "HISTORY_FIRST")), 1)            # asked again once, not forever

    def test_the_discarded_call_is_still_paid_for_in_the_record(self):
        result, events = self.run_with([log_plan(), text_plan(hints=("resume",)), STOP])
        calls = [c for c in result["state"]["usage_calls"] if c["role"] == "INVESTIGATION"]
        self.assertEqual(len(calls), 3)


class TestAClaimIsChecked(HistoryFlow):
    def test_a_quote_that_is_not_in_the_comment_is_refused_and_echo_chooses_again(self):
        result, events = self.run_with([text_plan(), lambda p: claim(evidence_of(p, "Agent"), "Please reinstall Windows "
                                                                     "to fix the problem completely."),
                                        log_plan(), STOP])
        self.assertIsNone(result["state"]["history_answer"])
        rejected = self.steps(events, "HISTORY_CLAIM_REJECTED")
        self.assertIn("could not be found", rejected[0]["message"])
        self.assertIn("not accepted", self.prompts[2])                           # Echo is told why
        self.assertEqual(len(self.analyses), 1)

    def test_a_customer_comment_cannot_be_the_answer(self):
        result, events = self.run_with([text_plan(hints=("resume",)),
                                        lambda p: claim(evidence_of(p, "Customer"),
                                                        "Wi-Fi disconnects after resume, please check"),
                                        log_plan(), STOP])
        self.assertIsNone(result["state"]["history_answer"])
        self.assertIn("support side", self.steps(events, "HISTORY_CLAIM_REJECTED")[0]["message"])

    def test_a_second_refused_claim_stops_the_case_without_analyzing_a_log(self):
        bad = lambda p: claim(evidence_of(p, "Agent"), "Please reinstall Windows to fix the problem completely.")
        result, events = self.run_with([text_plan(), bad, bad])
        self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
        self.assertIn("could not be verified", result["state"]["stop_reason"])
        self.assertEqual(self.analyses, [])
        self.assertEqual(len(self.steps(events, "HISTORY_CLAIM_REJECTED")), 2)

    def test_evidence_id_that_was_never_retrieved_is_refused(self):
        result, events = self.run_with([text_plan(), claim("text-not-real"), log_plan(), STOP])
        self.assertIsNone(result["state"]["history_answer"])
        self.assertIn("cited no retrieved evidence", self.steps(events, "HISTORY_CLAIM_REJECTED")[0]["message"])


class TestSeveralRunsOnOneCase(HistoryFlow):
    def test_a_resumed_run_whose_budget_is_already_four_is_not_saved_twice(self):
        # Case 01038996, 2026-12-15: the second request of a batch failed with "state revision changed" because the
        # budget was set again on a state that already had it, and that identical state was saved at its own revision.
        store = self.root / "same_case"
        steps = iter([text_plan(hints=("resume",)), STOP])
        first = run_manual_question(WITH_TIME, store, llm=llm(), log_source=self.build(), narrowing=True,
                                    ask_investigation=lambda prompt: next(steps), progress=lambda e: None,
                                    history_rows=ROWS, history_check=True)
        self.assertEqual(first["state"]["max_rounds"], 4)
        steps = iter([text_plan(hints=("resume",), fact="Another look"), STOP])
        second = run_manual_question(WITH_TIME + " (second question)", store, llm=llm(), log_source=self.build(),
                                     narrowing=True, resume=True, ask_investigation=lambda prompt: next(steps),
                                     progress=lambda e: None, history_rows=ROWS, history_check=True)
        self.assertEqual(second["state"]["max_rounds"], 4)
        self.assertEqual(second["state"]["status"], "INCONCLUSIVE")


class TestWhenItDoesNotApply(HistoryFlow):
    def test_a_case_without_a_support_comment_runs_exactly_as_before(self):
        result, events = self.run_with([log_plan(), STOP], rows=[ROWS[0]])
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual(result["state"]["max_rounds"], 3)
        self.assertNotIn(FIRST_RULE, self.prompts[0])
        self.assertNotIn("ANSWERED_FROM_HISTORY", self.prompts[0])
        self.assertEqual(self.steps(events, "HISTORY_FIRST"), [])

    def test_with_the_switch_off_the_comments_are_sources_as_before_and_echo_is_not_told(self):
        result, events = self.run_with([log_plan(), STOP], history_check=False)
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual(result["state"]["max_rounds"], 3)
        self.assertNotIn(FIRST_RULE, self.prompts[0])
        self.assertNotIn("ANSWERED_FROM_HISTORY", self.prompts[0])

    def test_echo_cannot_answer_from_history_when_it_was_not_offered(self):
        result, events = self.run_with([claim("E1")], history_check=False)
        self.assertEqual(result["state"]["status"], "BLOCKED")                   # a status that was never offered

    def test_history_strings_alone_become_named_comments_too(self):
        events, steps = [], iter([text_plan(), None])

        def ask(prompt):
            step = next(steps)
            return step if step else claim(evidence_of(prompt, "Agent"))

        result = run_manual_question(WITH_TIME, self.root / "store_text", llm=llm(), log_source=self.build(),
                                     ask_investigation=ask, progress=events.append, narrowing=True, history_check=True,
                                     history=["Customer: Wi-Fi disconnects after resume, please check",
                                              "Agent: We checked the log. " + QUOTE])
        self.assertEqual(result["state"]["status"], "COMPLETED")
        self.assertEqual(result["state"]["history_answer"]["basis"][0]["author"], "Agent")
