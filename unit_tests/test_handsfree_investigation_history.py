"""Answering from what was already said on the case: the pieces (sources, claim check, state, reply)."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from services.handsfree.investigation_contracts import (
    CustomerInput, EvidenceItem, HistoryAnswer, HistoryBasis, ModelCallUsage,
)
from services.handsfree.investigation_controller import (
    InvalidTransition, finalize_review_draft, record_history_check, resume_with_comment, set_round_budget,
)
from services.handsfree.investigation_history import (
    ROUNDS_WITH_HISTORY, build_comments, has_support_comment, history_check_enabled, is_customer_author,
    is_image_row, verify_claim,
)
from services.handsfree.investigation_reply import reply_kind, write_customer_reply
from unit_tests.test_handsfree_investigation_demo import fake_llm
from unit_tests.test_handsfree_investigation_store import make_state

ROWS = [
    {"ts": "2026-12-08 09:38:28", "author": "Customer", "text": "Wi-Fi disconnects after resume, please check"},
    {"ts": "2026-12-08 11:00:00", "author": "Agent",
     "text": "We checked the log you uploaded. The disconnect at 17:02:54 is a firmware assert (LMAC1, rtStatus "
             "0x00000085). Please update the driver to 23.60 or later, which contains the fix."},
    {"ts": "2026-12-09 08:00:00", "author": "Customer", "text": "[Images embedded in the comment of 2026-12-09 08:00 by Customer] 1) a Device Manager screenshot"},
]
QUOTE = "Please update the driver to 23.60 or later, which contains the fix."
COMMENTS = build_comments(ROWS)


def evidence_for(comment, evidence_id=None):
    return EvidenceItem(
        evidence_id=evidence_id or f"E{comment.number}", request_id="R1", source_type="CUSTOMER_COMMENT",
        source_reference=comment.reference, source_location={"char_start": 0, "char_end": 10},
        extracted_fact="The source contains: driver", raw_excerpt=comment.text[:200], relevance="DIRECT",
        confidence="HIGH", modality="TEXT", integrity_notes="checked", content_hash="sha256:x", access_scope="case")


def investigating(*comments):
    from services.handsfree.investigation_contracts import EvidenceRequest
    state = make_state().model_copy(update={"status": "INVESTIGATING", "route": "DEBUG_REQUIRED"})
    request = EvidenceRequest(request_id="R1", objective="Search the earlier comments", requested_fact="The answer",
                              reason="Earlier replies may answer it", source_types=["CUSTOMER_COMMENT"],
                              search_hints=["driver"], priority="HIGH", status="FOUND", created_by="INVESTIGATION")
    return state.model_copy(update={"evidence_items": [evidence_for(c) for c in comments],
                                    "evidence_requests": [request] if comments else [], "current_round": 1 if comments else 0})


def echo_usage(state, **changes):
    fields = {"call_id": "echo-1", "case_id": state.case_id, "run_id": state.run_id,
              "state_revision": state.revision, "state": state.status, "round": state.current_round,
              "role": "INVESTIGATION", "provider": "Echo MCP", "attempt": 1, "status": "SUCCEEDED",
              "usage_status": "UNAVAILABLE", "source": "test", "started_at": datetime.now(timezone.utc)}
    return ModelCallUsage.model_validate({**fields, **changes})


class TestSources(unittest.TestCase):
    def test_switch_defaults_on(self):
        self.assertTrue(history_check_enabled({}))
        self.assertTrue(history_check_enabled({"AVATAR_INVESTIGATION_HISTORY_CHECK": "1"}))
        for off in ("0", "false", "no", "off"):
            self.assertFalse(history_check_enabled({"AVATAR_INVESTIGATION_HISTORY_CHECK": off}))

    def test_authors_and_image_rows(self):
        for author in ("Customer", "Partner - Agent", "partner"):
            self.assertTrue(is_customer_author(author))
        for author in ("Agent", "FAE", "", "Backend Integration"):
            self.assertFalse(is_customer_author(author))
        self.assertTrue(is_image_row("[Images embedded in the comment of 2026-12-09 by Agent] 1) x"))
        self.assertFalse(is_image_row("I embedded images in the comment"))

    def test_comments_are_numbered_oldest_first_bounded_and_named_with_time_and_author(self):
        self.assertEqual([c.number for c in COMMENTS], [1, 2, 3])
        self.assertEqual(COMMENTS[1].reference, "case-history/2 (2026-12-08 11:00:00 by Agent)")
        self.assertEqual(len({c.reference for c in COMMENTS}), 3)
        many = [{"ts": f"2026-12-01 {n // 60:02d}:{n % 60:02d}:00", "author": "Agent", "text": f"note {n}"}
                for n in range(100)]
        kept = build_comments(many)
        self.assertEqual((len(kept), kept[-1].text), (40, "note 99"))

    def test_only_a_support_comment_makes_the_search_worth_it(self):
        self.assertTrue(has_support_comment(COMMENTS))
        self.assertFalse(has_support_comment([COMMENTS[0], COMMENTS[2]]))
        self.assertFalse(has_support_comment([]))


class TestVerifyClaim(unittest.TestCase):
    def verify(self, ids=("E2",), quote=QUOTE, comments=(COMMENTS[1],), reason="The driver update was advised"):
        return verify_claim(investigating(*comments), list(ids), quote, reason, COMMENTS)

    def test_a_quote_found_in_a_cited_support_comment_is_an_answer(self):
        result = self.verify()
        self.assertTrue(result.answered, result.reason)
        basis = result.basis[0]
        self.assertEqual((basis.quote, basis.author, basis.date), (QUOTE, "Agent", "2026-12-08 11:00:00"))
        self.assertEqual(result.explanation, "The driver update was advised")

    def test_whitespace_and_case_differences_are_tolerated_and_the_original_wording_is_kept(self):
        result = self.verify(quote="please update the driver  to 23.60\\nor later, which contains the fix.".replace("\\n", "\n"))
        self.assertTrue(result.answered, result.reason)
        self.assertEqual(result.basis[0].quote, QUOTE)

    def test_a_quote_not_in_the_cited_comment_is_not_an_answer(self):
        result = self.verify(quote="Please reinstall Windows to fix the problem completely.")
        self.assertFalse(result.answered)
        self.assertIn("could not be found", result.reason)

    def test_a_customer_comment_can_never_be_the_answer(self):
        result = self.verify(ids=("E1",), quote="Wi-Fi disconnects after resume, please check", comments=(COMMENTS[0],))
        self.assertFalse(result.answered)
        self.assertIn("support side", result.reason)

    def test_evidence_that_is_not_retrieved_or_not_from_the_case_comments_is_refused(self):
        self.assertFalse(self.verify(ids=("E9",)).answered)                                   # not in the state
        other = evidence_for(COMMENTS[1], "E2").model_copy(update={"source_reference": "manual/comment"})
        state = investigating().model_copy(update={"evidence_items": [other]})
        self.assertFalse(verify_claim(state, ["E2"], QUOTE, "r", COMMENTS).answered)

    def test_a_short_or_missing_quote_is_refused(self):
        self.assertFalse(self.verify(quote="driver").answered)
        self.assertFalse(self.verify(quote="").answered)
        self.assertFalse(self.verify(quote="x " * 500).answered)


class TestController(unittest.TestCase):
    def history_answer(self, usage):
        return HistoryAnswer(explanation="The driver update was advised", usage_call_id=usage.call_id,
                             basis=[HistoryBasis(source_reference=COMMENTS[1].reference, date="2026-12-08 11:00:00",
                                                 author="Agent", quote=QUOTE)])

    def state_ready(self):
        return investigating(COMMENTS[1])

    def test_an_answer_completes_the_case_and_keeps_the_basis_and_the_usage(self):
        state = self.state_ready()
        usage = echo_usage(state)
        done = record_history_check(state, usage, self.history_answer(usage))
        self.assertEqual((done.status, done.route), ("COMPLETED", "DEBUG_REQUIRED"))
        self.assertEqual(done.history_answer.basis[0].quote, QUOTE)
        self.assertIn(usage.call_id, done.usage_call_ids)
        self.assertEqual(reply_kind(done), "HISTORY_ANSWER")

    def test_without_an_answer_only_the_call_is_recorded_and_the_case_keeps_investigating(self):
        state = self.state_ready()
        after = record_history_check(state, echo_usage(state), None)
        self.assertEqual((after.status, after.revision), ("INVESTIGATING", state.revision + 1))
        self.assertIsNone(after.history_answer)
        self.assertEqual(after.current_round, state.current_round)

    def test_the_usage_must_belong_to_this_case_revision_and_be_investigations(self):
        state = self.state_ready()
        usage = echo_usage(state)
        with self.assertRaises(InvalidTransition):
            record_history_check(state.model_copy(update={"revision": 5}), usage, None)
        with self.assertRaises(InvalidTransition):
            record_history_check(state, echo_usage(state, role="REPLY_WRITER"), None)
        with self.assertRaises(InvalidTransition):
            record_history_check(state.model_copy(update={"status": "RETRIEVING"}), usage, None)
        with self.assertRaises(InvalidTransition):
            record_history_check(state, usage, self.history_answer(echo_usage(state, call_id="other")))

    def test_a_new_comment_starts_without_the_old_history_answer(self):
        state = self.state_ready()
        usage = echo_usage(state)
        done = record_history_check(state, usage, self.history_answer(usage))
        resumed = resume_with_comment(done, CustomerInput(comment_id="c2", source_reference="ips/c2", text="another"),
                                      run_id="run-2", source_snapshot="snap-2")
        self.assertIsNone(resumed.history_answer)

    def test_the_round_budget_only_grows(self):
        state = self.state_ready()
        self.assertEqual(state.max_rounds, 3)
        grown = set_round_budget(state, ROUNDS_WITH_HISTORY)
        self.assertEqual((grown.max_rounds, grown.revision), (4, state.revision + 1))
        self.assertIs(set_round_budget(grown, 4), grown)
        self.assertEqual(set_round_budget(grown, 3).max_rounds, 4)
        with self.assertRaises(InvalidTransition):
            set_round_budget(state.model_copy(update={"status": "RETRIEVING"}), 4)


class TestReply(unittest.TestCase):
    def answered_state(self):
        controller = TestController()
        state = controller.state_ready()
        usage = echo_usage(state)
        return record_history_check(state, usage, controller.history_answer(usage))

    def test_the_reply_is_written_from_the_verified_quote_and_names_the_earlier_reply(self):
        seen = []
        llm = fake_llm("As our reply of 2026-12-08 said, please update the driver to 23.60 or later.")
        original = llm.client.chat.completions.create
        llm.client.chat.completions.create = lambda **kw: seen.append(kw) or original(**kw)
        reply = write_customer_reply(self.answered_state(), llm)
        self.assertIn("23.60", reply.text)
        prompt = seen[0]["messages"][-1]["content"]
        for expected in ("2026-12-08 11:00:00", QUOTE, "ONLY"):
            self.assertIn(expected, prompt)

    def test_a_failed_rewrite_leaves_the_manual_text_and_the_error(self):
        def boom(**kw):
            raise RuntimeError("down")
        llm = SimpleNamespace(model="m", client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=boom))))
        reply = write_customer_reply(self.answered_state(), llm)
        self.assertEqual(reply.text, "")
        self.assertTrue(reply.error)

    def test_the_draft_shows_the_customer_text_and_the_basis_for_the_reviewer(self):
        state = self.answered_state()
        reply = write_customer_reply(state, fake_llm("Please update the driver to 23.60 or later."))
        draft = finalize_review_draft(state, reply).review_draft.body
        self.assertIn("Please update the driver to 23.60 or later.", draft)
        for expected in ("Earlier reply used as the basis", "2026-12-08 11:00:00", "Agent", QUOTE):
            self.assertIn(expected, draft)


if __name__ == "__main__":
    unittest.main()
