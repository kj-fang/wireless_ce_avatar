import unittest

from services.handsfree.investigation_controller import resume_with_comment
from services.handsfree.investigation_trigger import (
    comment_id, select_trigger, shadow_enabled, shadow_note, snapshot_of, test_any_author_enabled,
)
from services.handsfree.case_reader import _normalize_comments
from unit_tests.test_handsfree_investigation_store import make_state

CUSTOMER_1 = ["2026-11-30 09:00", "Customer", "Wi-Fi drops after resume"]
INTEL_1 = ["2026-11-30 10:00", "Agent", "Which driver version are you running?"]
CUSTOMER_2 = ["2026-12-01 08:00", "Customer", "Driver 23.40.0.4"]
INTEL_2 = ["2026-12-01 09:00", "Agent", "Thank you, looking into it"]


def state_for(row):
    """A case whose investigation already handled the given customer comment row."""
    parsed = _normalize_comments([row])[0]
    state = make_state()
    return state.model_copy(update={"customer_input": state.customer_input.model_copy(
        update={"comment_id": comment_id(parsed), "text": parsed["text"]})})


class TestTrigger(unittest.TestCase):
    def test_no_customer_comment_leaves_the_existing_flow_alone(self):
        for comments in ([], None, "", [INTEL_1], [["2026-12-01", "Agent", "   "]]):
            self.assertEqual(select_trigger(comments).kind, "NO_CUSTOMER_COMMENT")
        self.assertIsNone(select_trigger([INTEL_1]).comment)

    def test_latest_customer_comment_is_the_trigger_even_when_intel_replied_after_it(self):
        decision = select_trigger([CUSTOMER_1, INTEL_1, CUSTOMER_2, INTEL_2])
        self.assertEqual(decision.kind, "NEW_CASE")
        self.assertEqual(decision.comment.text, "Driver 23.40.0.4")
        self.assertTrue(decision.comment.comment_id.startswith("2026-12-01 08:00#"))

    def test_comment_order_in_the_input_does_not_matter(self):
        self.assertEqual(select_trigger([INTEL_2, CUSTOMER_2, INTEL_1, CUSTOMER_1]).comment.text,
                         "Driver 23.40.0.4")

    def test_partner_authors_count_as_customers_and_intel_side_authors_do_not(self):
        for author in ("Partner", "Partner - Agent", "Partner - DFAE", "customer"):
            self.assertEqual(select_trigger([["2026-12-01 08:00", author, "hello"]]).kind, "NEW_CASE", author)
        for author in ("Agent", "FAE", "Backend Integration", "System", ""):
            self.assertEqual(select_trigger([["2026-12-01 08:00", author, "hello"]]).kind,
                             "NO_CUSTOMER_COMMENT", author)

    def test_the_auto_scan_trigger_timestamp_picks_that_customer_comment(self):
        rows = [CUSTOMER_1, CUSTOMER_2]
        self.assertEqual(select_trigger(rows, trigger_update="2026-11-30 09:00").comment.text,
                         "Wi-Fi drops after resume")
        self.assertEqual(select_trigger(rows, trigger_update="2020-01-01 00:00").comment.text,
                         "Driver 23.40.0.4")           # no match: the latest customer comment

    def test_dict_rows_and_unknown_author_case_are_handled(self):
        rows = [{"ts": "2026-12-01 08:00", "author": " CUSTOMER ", "text": "From a dict row"}]
        self.assertEqual(select_trigger(rows).comment.text, "From a dict row")

    def test_a_handled_comment_is_not_repeated_even_after_an_intel_comment(self):
        state = state_for(CUSTOMER_2)
        self.assertEqual(select_trigger([CUSTOMER_1, CUSTOMER_2], state).kind, "ALREADY_HANDLED")
        # An Intel comment alone changes the snapshot but never starts a run.
        before = select_trigger([CUSTOMER_1, CUSTOMER_2], state)
        after = select_trigger([CUSTOMER_1, CUSTOMER_2, INTEL_2], state)
        self.assertEqual(after.kind, "ALREADY_HANDLED")
        self.assertNotEqual(before.source_snapshot, after.source_snapshot)

    def test_a_new_customer_comment_resumes_an_existing_case(self):
        state = state_for(CUSTOMER_1)
        decision = select_trigger([CUSTOMER_1, INTEL_1, CUSTOMER_2], state)
        self.assertEqual(decision.kind, "RESUME")
        waiting = state.model_copy(update={"status": "WAITING_CUSTOMER"})
        resumed = resume_with_comment(waiting, decision.comment, run_id="RUN-02",
                                      source_snapshot=decision.source_snapshot)
        self.assertEqual(resumed.customer_input.text, "Driver 23.40.0.4")
        # Once resumed, the same comments are no longer a trigger, and neither is the earlier one.
        self.assertEqual(select_trigger([CUSTOMER_1, INTEL_1, CUSTOMER_2], resumed).kind, "ALREADY_HANDLED")
        self.assertEqual(select_trigger([CUSTOMER_1], resumed).kind, "ALREADY_HANDLED")

    def test_an_edited_customer_comment_is_new_input(self):
        state = state_for(CUSTOMER_1)
        edited = [CUSTOMER_1[0], "Customer", "Wi-Fi drops after resume, also on 6 GHz"]
        self.assertEqual(select_trigger([edited], state).kind, "RESUME")

    def test_snapshot_changes_with_any_comment_change_and_is_stable_otherwise(self):
        rows = _normalize_comments([CUSTOMER_1, INTEL_1])
        self.assertEqual(snapshot_of(rows), snapshot_of(_normalize_comments([INTEL_1, CUSTOMER_1])))
        self.assertNotEqual(snapshot_of(rows), snapshot_of(_normalize_comments([CUSTOMER_1, INTEL_1, INTEL_2])))

    def test_very_long_comments_are_cut_to_the_contract_limit(self):
        decision = select_trigger([["2026-12-01 08:00", "Customer", "x" * 9000]])
        self.assertEqual(len(decision.comment.text), 4000)

    def test_the_test_only_override_is_off_by_default_and_lets_an_intel_authored_comment_trigger(self):
        intel_only = [["2026-11-29 08:00", "Agent", "Self-authored test comment"]]
        for environ in ({}, {"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": ""}, {"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "0"}):
            self.assertFalse(test_any_author_enabled(environ))
        self.assertTrue(test_any_author_enabled({"AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1"}))
        self.assertEqual(select_trigger(intel_only).kind, "NO_CUSTOMER_COMMENT")              # off: ignored
        decision = select_trigger(intel_only, any_author=True)                                # on: picked up
        self.assertEqual(decision.kind, "NEW_CASE")
        self.assertEqual(decision.comment.text, "Self-authored test comment")
        # A real customer comment still wins over an Intel one when both are present and the override is on.
        mixed = select_trigger([intel_only[0], CUSTOMER_1], any_author=True)
        self.assertEqual(mixed.comment.text, CUSTOMER_1[2])

    def test_shadow_mode_is_off_by_default_and_only_describes(self):
        for environ in ({}, {"AVATAR_INVESTIGATION_SHADOW": ""}, {"AVATAR_INVESTIGATION_SHADOW": "0"}):
            self.assertFalse(shadow_enabled(environ))
        self.assertTrue(shadow_enabled({"AVATAR_INVESTIGATION_SHADOW": "1"}))
        self.assertIn("no customer comment", shadow_note([INTEL_1]))
        note = shadow_note([CUSTOMER_1, INTEL_1, CUSTOMER_2])
        self.assertIn("would start a case", note)
        self.assertIn("existing flow unchanged", note)


if __name__ == "__main__":
    unittest.main()
