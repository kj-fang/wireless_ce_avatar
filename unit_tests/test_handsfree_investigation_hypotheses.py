import json
import unittest

from services.handsfree.investigation_contracts import CaseState
from services.handsfree.investigation_controller import (
    apply_investigation_plan, apply_retrieval, finalize_review_draft, route_case,
)
from services.handsfree.investigation_echo import plan_next_step
from services.handsfree.investigation_retrieval import TextSource, retrieve_text_evidence
from unit_tests.test_handsfree_investigation_store import make_state

SEARCH = json.dumps({"status": "NEED_EVIDENCE", "reason": "Check the channel", "requested_fact": "Channel",
                     "search_hints": ["channel"], "next_step": "Check the reported channel"})


def with_evidence(*relevances):
    """A debug case holding one text evidence item per requested relevance; returns (state, [IDs])."""
    state = route_case(make_state(), "DEBUG_REQUIRED")
    plan = plan_next_step(state, ask=lambda prompt: SEARCH)
    searching = apply_investigation_plan(state, plan.output, plan.usage)
    sources = [TextSource(case_id=state.case_id, source_type="CUSTOMER_COMMENT",
                          source_reference=f"history/{index}", text=f"The channel was {index}")
               for index in range(len(relevances))]
    retrieval = retrieve_text_evidence(searching, searching.evidence_requests[-1], sources,
                                       complete_source_types={"CUSTOMER_COMMENT"})
    retrieval = retrieval.model_copy(update={"evidence_items": [
        item.model_copy(update={"relevance": relevance})
        for item, relevance in zip(retrieval.evidence_items, relevances)]})
    reviewed = apply_retrieval(searching, searching.evidence_requests[-1].request_id, retrieval)
    return reviewed, [item.evidence_id for item in reviewed.evidence_items]


def plan_with(state, hypotheses):
    response = json.dumps({"status": "INCONCLUSIVE", "reason": "Limited context", "next_step": "Review the case",
                           "hypotheses": hypotheses})
    result = plan_next_step(state, ask=lambda prompt: response)
    return result, apply_investigation_plan(state, result.output, result.usage)


class TestHypothesisLifecycle(unittest.TestCase):
    def test_status_comes_from_the_evidence_not_from_echo(self):
        state, ids = with_evidence("DIRECT", "CONTEXT_ONLY", "DIRECT")
        _, updated = plan_with(state, [
            {"description": "Channel 100 DFS event", "supporting_evidence_ids": [ids[0]]},
            {"description": "Router firmware", "supporting_evidence_ids": [ids[1]]},
            {"description": "Power saving", "contradicting_evidence_ids": [ids[2]]},
            {"description": "Antenna fault", "missing_evidence": ["Hardware test result"]},
            {"description": "Mixed", "supporting_evidence_ids": [ids[0]], "contradicting_evidence_ids": [ids[2]]},
        ])
        by_text = {item.description: item for item in updated.hypotheses}
        self.assertEqual((by_text["Channel 100 DFS event"].status, by_text["Channel 100 DFS event"].confidence),
                         ("SUPPORTED", "MEDIUM"))
        self.assertEqual(by_text["Router firmware"].status, "ACTIVE")         # context-only is not enough
        self.assertEqual(by_text["Power saving"].status, "REJECTED")
        self.assertEqual((by_text["Antenna fault"].status, by_text["Antenna fault"].confidence),
                         ("ACTIVE", "UNKNOWN"))
        self.assertEqual(by_text["Mixed"].status, "UNRESOLVED")
        self.assertEqual(updated.rejected_hypotheses, [by_text["Power saving"].hypothesis_id])
        self.assertEqual(updated.agent_decisions[-1].decision, "HYPOTHESES_REVIEWED")
        self.assertIn("5 hypothesis proposal(s) recorded; 0 rejected", updated.agent_decisions[-1].reason)

    def test_echo_cannot_set_the_status_itself(self):
        state, ids = with_evidence("CONTEXT_ONLY")
        _, updated = plan_with(state, [{"description": "Driver regression", "status": "SUPPORTED",
                                        "supporting_evidence_ids": [ids[0]]}])
        # An unknown field makes the whole plan invalid, so nothing is recorded and the case is blocked.
        self.assertEqual(updated.hypotheses, [])
        self.assertEqual(updated.status, "BLOCKED")

    def test_a_claim_citing_unknown_evidence_is_rejected_and_audited(self):
        state, ids = with_evidence("DIRECT")
        _, updated = plan_with(state, [
            {"description": "Invented cause", "supporting_evidence_ids": ["evidence-that-does-not-exist"]},
            {"description": "Same evidence both ways", "supporting_evidence_ids": [ids[0]],
             "contradicting_evidence_ids": [ids[0]]},
            {"description": "Real cause", "supporting_evidence_ids": [ids[0]]},
        ])
        self.assertEqual([item.description for item in updated.hypotheses], ["Real cause"])
        self.assertIn("1 hypothesis proposal(s) recorded; 2 rejected", updated.agent_decisions[-1].reason)

    def test_a_known_hypothesis_is_updated_not_duplicated(self):
        state, ids = with_evidence("DIRECT", "DIRECT")
        _, first = plan_with(state, [{"description": "Channel 100 DFS event", "missing_evidence": ["AP log"]}])
        self.assertEqual(first.hypotheses[0].status, "ACTIVE")
        again = first.model_copy(update={"status": "INVESTIGATING"})
        result, second = plan_with(again, [{"description": "  channel 100   dfs EVENT ",
                                            "supporting_evidence_ids": [ids[1]]}])
        self.assertEqual(len(second.hypotheses), 1)
        self.assertEqual(second.hypotheses[0].hypothesis_id, first.hypotheses[0].hypothesis_id)
        self.assertEqual((second.hypotheses[0].status, second.hypotheses[0].missing_evidence),
                         ("SUPPORTED", ["AP log"]))
        self.assertEqual(second.hypotheses[0].created_at, first.hypotheses[0].created_at)

    def test_known_hypotheses_are_given_back_to_echo(self):
        state, ids = with_evidence("DIRECT")
        _, updated = plan_with(state, [{"description": "Channel 100 DFS event",
                                        "supporting_evidence_ids": [ids[0]]}])
        prompts = []
        plan_next_step(updated.model_copy(update={"status": "INVESTIGATING"}),
                       ask=lambda prompt: prompts.append(prompt) or SEARCH)
        self.assertIn('"known_hypotheses": [{"description": "Channel 100 DFS event", "status": "SUPPORTED"',
                      prompts[0])

    def test_no_hypotheses_leaves_the_case_as_before(self):
        state, _ = with_evidence("DIRECT")
        _, updated = plan_with(state, [])
        self.assertEqual(updated.hypotheses, [])
        self.assertNotIn("HYPOTHESES_REVIEWED", [item.decision for item in updated.agent_decisions])

    def test_hypotheses_appear_only_in_the_internal_draft_with_their_sources(self):
        state, ids = with_evidence("DIRECT")
        _, updated = plan_with(state, [{"description": "Channel 100 DFS event",
                                        "supporting_evidence_ids": [ids[0]],
                                        "missing_evidence": ["AP log"]}])
        body = finalize_review_draft(updated).review_draft.body
        self.assertIn("Possible causes", body)
        self.assertIn("Channel 100 DFS event [SUPPORTED, confidence MEDIUM]", body)
        self.assertIn("supported by: history/0", body)
        self.assertIn("still missing: AP log", body)
        self.assertIn("not a root-cause diagnosis", body)


if __name__ == "__main__":
    unittest.main()
