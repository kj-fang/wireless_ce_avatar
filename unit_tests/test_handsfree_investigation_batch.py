import unittest

from services.handsfree.investigation_batch import (
    MAX_REQUESTS, clean_request_text, compose_combined_reply, is_request, plan_batch,
)
from services.handsfree.investigation_trigger import comment_id
from services.handsfree.case_reader import _normalize_comments
from unit_tests.test_handsfree_investigation_store import make_state


def row(ts, text, author="Customer"):
    return [ts, author, text]


def archive(name, uploaded):
    return [name, "", [uploaded, ""]]


def state_handled(*rows):
    """A case whose investigation already handled the given comment rows (oldest first)."""
    parsed = _normalize_comments(list(rows))
    state = make_state()
    inputs = [state.customer_input.model_copy(update={"comment_id": comment_id(item), "text": item["text"]})
              for item in parsed]
    return state.model_copy(update={"customer_input": inputs[-1], "previous_inputs": inputs[:-1]})


C1 = row("2026-12-14T09:00:00", "log1.zip")
C2 = row("2026-12-14T09:01:00", "Please help me analyze why the Wi-Fi disconnected in log1")
C3 = row("2026-12-14T09:10:00", "log2.zip")
C4 = row("2026-12-14T09:11:00", "Please check whether Wi-Fi has any abnormal behaviour in log2")
OLD = row("2026-12-01T08:00:00", "Driver is 23.40, it fails after resume at 5:03 PM")
N2 = row("2026-12-14T09:01:00", "Please help me analyze why the Wi-Fi disconnected in the first log")
N4 = row("2026-12-14T09:11:00", "Please check whether Wi-Fi has any abnormal behaviour in the second log")
LOG1 = archive("log1.zip", "2026-12-14T09:00:05")
LOG2 = archive("log2.zip", "2026-12-14T09:10:05")


class TestIsRequest(unittest.TestCase):
    def test_a_comment_that_is_only_a_file_name_is_not_a_request(self):
        for text in ("log1.zip", "1. log1.zip", "log1.zip\nlog2.7z", "see https://x.example/a.zip", "  ", ""):
            self.assertFalse(is_request(text), text)

    def test_the_systems_own_attachment_notice_is_not_a_request(self):
        # Real IPS text on case 01038996 (a customer upload posts it as a comment).
        for text in ("New Case Attachment uploaded:  Download link     LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222_0xa_0x0_0xf.zip     log",
                     "New Case Attachment uploaded: Download link a.zip",
                     "new case attachment uploaded: download link https://x.example/a.zip logs"):
            self.assertFalse(is_request(text), text)
        self.assertTrue(is_request("New Case Attachment uploaded: Download link a.zip. Why did Wi-Fi drop at 5:03 PM?"))

    def test_a_sentence_is_a_request_in_english_or_chinese(self):
        self.assertTrue(is_request("Please analyze log1.zip for the Wi-Fi drop"))
        self.assertTrue(is_request("請幫我分析這個log"))
        self.assertFalse(is_request("ok thanks"))


class TestBatchBoundary(unittest.TestCase):
    def test_selected_middle_range_includes_both_boundaries_and_excludes_trigger_outside(self):
        plan = plan_batch([OLD, C1, C2, C3, C4], None, trigger_update=C4[0],
                          selected_start=C2[0], selected_end=C2[0])
        self.assertEqual([request.comment.text for request in plan.requests], [C2[2]])

    def test_selected_open_ended_range_includes_all_new_requests_and_not_undated(self):
        plan = plan_batch([OLD, C2, C4, row("", "Please analyze this undated comment")], None,
                          selected_start=C2[0])
        self.assertEqual([request.comment.text for request in plan.requests], [C2[2], C4[2]])
        self.assertEqual(plan_batch([OLD], None, trigger_update=OLD[0], selected_start=C2[0]).kind,
                         "NO_CUSTOMER_COMMENT")

    def test_selected_range_does_not_repeat_comments_handled_in_its_own_run(self):
        plan = plan_batch([OLD, C2, C4], state_handled(C2), selected_start=C2[0], selected_end=C4[0])
        self.assertEqual([request.comment.text for request in plan.requests], [C4[2]])

    def test_selected_range_includes_more_than_the_normal_three_request_limit(self):
        rows = [row(f"2026-12-14T09:0{number}:00", f"Please analyze separate issue number {number}")
                for number in range(1, 6)]
        plan = plan_batch(rows, None, selected_start=rows[0][0])
        self.assertEqual([request.comment.text for request in plan.requests], [item[2] for item in rows])
        self.assertEqual(plan.skipped_old, [])

    def test_selected_comment_can_use_log_uploaded_before_the_selected_range(self):
        plan = plan_batch([N2], None, since="2026-12-20T00:00:00", selected_start=N2[0],
                          attachment_list=[LOG1])
        self.assertEqual(plan.requests[0].archive, "log1.zip")
        self.assertTrue(plan.requests[0].pinned)

    def test_a_new_case_takes_every_customer_comment_after_since(self):
        plan = plan_batch([OLD, C1, C2, C3, C4], None, since="2026-12-10T00:00:00")
        self.assertEqual(plan.kind, "NEW_CASE")
        self.assertEqual([r.comment.text for r in plan.requests], [C2[2], C4[2]])      # file-name notes are not requests

    def test_a_case_with_state_takes_the_comments_after_the_last_handled_one(self):
        plan = plan_batch([OLD, C1, C2, C3, C4], state_handled(OLD, C1))
        self.assertEqual(plan.kind, "RESUME")
        self.assertEqual([r.comment.text for r in plan.requests], [C2[2], C4[2]])
        self.assertEqual(plan_batch([OLD, C1, C2], state_handled(OLD, C1, C2)).kind, "ALREADY_HANDLED")

    def test_the_comment_the_scan_found_is_taken_even_when_the_scan_time_is_already_later(self):
        # Snowflake can show a comment after the scan that found it ran; the next scan's `since` is then later
        # than the comment, which must not lose it.
        late = row("2026-12-14T09:00:00", "Please check why Wi-Fi dropped at 17:02:54 in the log")
        plan = plan_batch([late], None, since="2026-12-14T09:10:00", trigger_update="2026-12-14T09:00:00")
        self.assertEqual(plan.kind, "NEW_CASE")
        self.assertEqual([r.comment.text for r in plan.requests], [late[2]])
        self.assertEqual(plan_batch([late], None, since="2026-12-14T09:10:00").kind, "ALREADY_HANDLED")
        other = row("2026-12-14T08:00:00", "An older question about the driver version please")
        plan = plan_batch([other, late], None, since="2026-12-14T09:10:00", trigger_update="2026-12-14T09:00:00")
        self.assertEqual([r.comment.text for r in plan.requests], [late[2]])      # only that one, not every old comment

    def test_without_state_or_since_only_the_latest_customer_comment_is_used(self):
        plan = plan_batch([OLD, C1, C2, C3, C4], None)
        self.assertEqual([r.comment.text for r in plan.requests], [C4[2]])

    def test_the_scan_comment_is_the_single_comment_when_there_is_no_boundary(self):
        plan = plan_batch([OLD, C2, C4], None, trigger_update="2026-12-14T09:01:00")
        self.assertEqual([r.comment.text for r in plan.requests], [C2[2]])

    def test_intel_comments_are_not_requests_unless_the_test_override_is_on(self):
        agent = row("2026-12-14T09:05:00", "Which driver version are you running now?", "Agent")
        plan = plan_batch([C1, C2, agent, C4], None, since="2026-12-14T00:00:00")
        self.assertEqual([r.comment.text for r in plan.requests], [C2[2], C4[2]])
        plan = plan_batch([C1, C2, agent, C4], None, since="2026-12-14T00:00:00", any_author=True)
        self.assertEqual(len(plan.requests), 3)

    def test_no_customer_comment_and_nothing_new(self):
        self.assertEqual(plan_batch([row("2026-12-14T09:00:00", "Which driver?", "Agent")], None).kind,
                         "NO_CUSTOMER_COMMENT")
        self.assertEqual(plan_batch([OLD], None, since="2026-12-14T00:00:00").kind, "ALREADY_HANDLED")

    def test_a_batch_without_any_sentence_still_runs_its_latest_comment_as_before(self):
        plan = plan_batch([C1, C3], None, since="2026-12-14T00:00:00")
        self.assertEqual([r.comment.text for r in plan.requests], [C3[2]])

    def test_an_edited_comment_counts_as_new_input(self):
        state = state_handled(OLD, C2)
        edited = [C2[0], C2[1], C2[2] + " (it also happens on battery)"]
        plan = plan_batch([OLD, edited], state)
        self.assertEqual([r.comment.text for r in plan.requests], [edited[2]])

    def test_only_the_newest_requests_are_kept_and_the_older_ones_are_reported(self):
        rows = [row(f"2026-12-14T09:0{n}:00", f"Please look into problem number {n} again") for n in range(1, 6)]
        plan = plan_batch(rows, None, since="2026-12-14T00:00:00")
        self.assertEqual(MAX_REQUESTS, 3)
        self.assertEqual([r.comment.text for r in plan.requests], [r[2] for r in rows[2:]])
        self.assertEqual([c.text for c in plan.skipped_old], [r[2] for r in rows[:2]])


NOTICE = ("New Case Attachment uploaded:  Download link     LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip"
          "     The Wi-Fi didn't work around 11/25/2026 17:02:54:147")
PLAIN = "The Wi-Fi didn't work around 11/25/2026 17:02:54:147. The log is uploaded."


class TestCleanText(unittest.TestCase):
    def test_the_upload_notice_the_link_and_the_file_names_are_taken_out_but_times_stay(self):
        self.assertEqual(clean_request_text(NOTICE), "The Wi-Fi didn't work around 11/25/2026 17:02:54:147")
        self.assertEqual(clean_request_text("issue time around 16:57:03.037 in WiFiLog_miracast.LOG"),
                         "issue time around 16:57:03.037 in")
        self.assertEqual(clean_request_text("  plain   words\n here  "), "plain words here")
        self.assertEqual(clean_request_text("New Case Attachment uploaded: Download link a.zip"), "")


class TestDuplicates(unittest.TestCase):
    def test_a_comment_and_the_upload_notice_that_repeats_it_are_one_request(self):
        notice_row = row("2026-12-14T07:37:57", NOTICE)
        plain_row = row("2026-12-14T07:37:50", PLAIN)
        plan = plan_batch([plain_row, notice_row], None, since="2026-12-14T00:00:00",
                          attachment_list=[archive("LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip",
                                                   "2026-12-14T07:37:57")])
        self.assertEqual(len(plan.requests), 1)
        self.assertEqual(plan.requests[0].archive, "LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip")
        self.assertEqual(plan.skipped_old, [])                       # a repeat is not an "older request not run"

    def test_a_request_knows_the_ids_of_every_comment_it_stands_for(self):
        from services.handsfree.investigation_trigger import comment_id
        plain_row = row("2026-12-14T07:37:50", PLAIN)
        notice_row = row("2026-12-14T07:37:57", NOTICE)
        plan = plan_batch([plain_row, notice_row], None, since="2026-12-14T00:00:00")
        ids = {comment_id({"ts": r[0], "text": r[2]}) for r in (plain_row, notice_row)}
        self.assertEqual(set(plan.requests[0].source_ids), ids)

    def test_the_request_text_carries_no_notice_and_no_file_name_but_the_comment_id_is_the_original(self):
        notice_row = row("2026-12-14T07:37:57", NOTICE)
        plan = plan_batch([notice_row], None, since="2026-12-14T00:00:00")
        request = plan.requests[0]
        self.assertEqual(request.comment.text, "The Wi-Fi didn't work around 11/25/2026 17:02:54:147")
        from services.handsfree.investigation_trigger import comment_id
        self.assertEqual(request.comment.comment_id, comment_id({"ts": "2026-12-14T07:37:57", "text": NOTICE}))

    def test_a_handled_comment_is_still_recognised_by_its_id_after_its_text_was_cleaned(self):
        notice_row = row("2026-12-14T07:37:57", NOTICE)
        first = plan_batch([notice_row], None, since="2026-12-14T00:00:00")
        state = make_state().model_copy(update={"customer_input": first.requests[0].comment, "previous_inputs": []})
        self.assertEqual(plan_batch([notice_row], state).kind, "ALREADY_HANDLED")

    def test_different_questions_are_never_merged(self):
        a = row("2026-12-14T08:00:00", "Why did Wi-Fi disconnect at 17:02:54 in the first log")
        b = row("2026-12-14T08:05:00", "What driver version is installed on the laptop at 17:02:54")
        self.assertEqual(len(plan_batch([a, b], None, since="2026-12-14T00:00:00").requests), 2)

    def test_the_cap_counts_requests_not_repeats(self):
        rows = [row(f"2026-12-14T09:0{n}:00", f"Please look into problem number {n} again") for n in range(1, 4)]
        repeat = row("2026-12-14T09:03:30", rows[2][2] + " (uploaded just now)")
        plan = plan_batch([*rows, repeat], None, since="2026-12-14T00:00:00")
        self.assertEqual(plan.skipped_old, [])
        self.assertEqual(len(plan.requests), 3)


class TestScreenshotRows(unittest.TestCase):
    IMAGE = row("2026-12-14T09:02:00", "[Images embedded in the comment of 2026-12-14 09:02 by Customer] 1) a Device "
                                       "Manager screenshot showing the Wi-Fi adapter with a warning icon")

    def test_a_screenshot_description_is_never_a_request(self):
        self.assertFalse(is_request(self.IMAGE[2]))
        plan = plan_batch([N2, self.IMAGE, N4], None, since="2026-12-14T00:00:00")
        self.assertEqual([r.comment.text for r in plan.requests], [N2[2], N4[2]])

    def test_a_batch_of_only_screenshot_descriptions_runs_nothing(self):
        for since in ("2026-12-14T00:00:00", ""):
            plan = plan_batch([self.IMAGE], None, since=since)
            self.assertNotIn(plan.kind, {"NEW_CASE", "RESUME"})
            self.assertEqual(plan.requests, [])

    def test_an_image_row_does_not_move_the_boundary_of_a_case_with_state(self):
        plan = plan_batch([OLD, self.IMAGE], state_handled(OLD))
        self.assertEqual(plan.kind, "ALREADY_HANDLED")


class TestNothingToRunSaysWhy(unittest.TestCase):
    def test_the_note_names_the_counts_the_latest_times_and_the_boundary(self):
        agent = row("2026-12-14T09:05:00", "Which driver version are you running now?", "Agent")
        plan = plan_batch([OLD, C1, agent], None, since="2026-12-14T09:30:00")
        self.assertEqual(plan.kind, "ALREADY_HANDLED")
        for expected in ("3 comment(s)", "2 from the customer", "1 from another author", "2026-12-14T09:00:00",
                         "2026-12-14T09:05:00 (Agent)", "after 2026-12-14T09:30:00"):
            self.assertIn(expected, plan.note)

    def test_the_boundary_of_a_case_with_state_is_its_last_handled_comment(self):
        plan = plan_batch([OLD, C1], state_handled(OLD, C1))
        self.assertIn("after 2026-12-14T09:00:00", plan.note)
        self.assertIn("handled", plan.note)

    def test_no_comments_at_all(self):
        self.assertIn("0 comment(s)", plan_batch([], None).note)


def noted(name, uploaded, note):
    return [name, "", [uploaded, note]]


def with_analyzed(state, *names):
    """A case whose earlier runs used these logs (their LOG_ARCHIVE_CHOSEN records)."""
    from datetime import datetime, timezone
    from services.handsfree.investigation_contracts import AgentDecision
    decisions = [AgentDecision(decision_id=f"log-archive-{n}", agent="EVIDENCE_RETRIEVAL",
                               input_reference=f"{state.case_id}@1", decision="LOG_ARCHIVE_CHOSEN",
                               reason=f"Using archive {name}: its log covers the time the customer gave.",
                               output_reference=name, timestamp=datetime.now(timezone.utc), state_revision=1)
                 for n, name in enumerate(names)]
    return state.model_copy(update={"agent_decisions": [*state.agent_decisions, *decisions]})


T1 = row("2026-12-14T09:01:00", "Why did the Wi-Fi disconnect at 10:15 that morning")
T2 = row("2026-12-14T09:11:00", "Why did the Wi-Fi disconnect at 14:40 in the afternoon")


class TestBindArchives(unittest.TestCase):
    def bind(self, comments, attachments, state=None, **kw):
        plan = plan_batch(comments, state, since="" if state else "2026-12-14T00:00:00",
                          attachment_list=attachments, **kw)
        return [(r.archive, r.binding) for r in plan.requests]

    # rule 1: named, or the same time as an attachment's note
    def test_the_example_conversation_pairs_each_question_with_its_own_log_by_name(self):
        self.assertEqual(self.bind([C1, C2, C3, C4], [LOG1, LOG2]),
                         [("log1.zip", "named"), ("log2.zip", "named")])

    def test_a_file_name_in_the_comment_wins_over_the_upload_order(self):
        comment = row("2026-12-14T09:11:00", "Please check the Wi-Fi drop in log1 and ignore the other one")
        self.assertEqual(self.bind([C1, C3, comment], [LOG1, LOG2]), [("log1.zip", "named")])

    def test_a_longer_name_is_not_matched_by_a_shorter_one(self):
        comment = row("2026-12-14T09:11:00", "Please check the Wi-Fi drop in log10 only")
        self.assertEqual(self.bind([comment], [archive("log1.zip", "2026-12-14T09:00:00"),
                                                archive("log10.zip", "2026-12-14T09:05:00")]),
                         [("log10.zip", "named")])

    def test_the_time_in_an_attachment_note_names_the_log(self):
        a = noted("a.zip", "2026-12-14T09:00:00", "issue time around 10:15:20")
        b = noted("b.zip", "2026-12-14T09:00:30", "issue time around 14:40")
        self.assertEqual(self.bind([T1], [a, b]), [("a.zip", "note")])

    def test_a_note_with_another_date_does_not_match(self):
        comment = row("2026-12-14T09:01:00", "Wi-Fi dropped at 11/25/2026 10:15 again")
        a = noted("a.zip", "2026-12-14T09:00:00", "issue at 11/24/2026 10:15")
        b = noted("b.zip", "2026-12-14T09:00:30", "")
        self.assertEqual(self.bind([comment], [a, b]), [("", "time")])

    # rule 2: one request, one new log
    def test_the_only_new_log_is_used_whether_it_came_before_or_after_the_comment(self):
        self.assertEqual(self.bind([N2], [LOG1]), [("log1.zip", "single")])
        late = archive("late.zip", "2026-12-14T09:30:00")
        self.assertEqual(self.bind([N2], [late]), [("late.zip", "single")])

    def test_a_log_uploaded_before_the_boundary_is_not_new(self):
        old = archive("old.zip", "2026-12-13T08:00:00")
        self.assertEqual(self.bind([N2], [old, LOG1]), [("log1.zip", "single")])

    # rule 3: as many requests (each with a time) as new logs, paired in order
    def test_log_question_log_question_pairs_in_order(self):
        self.assertEqual(self.bind([C1, T1, C3, T2], [LOG1, LOG2]),
                         [("log1.zip", "order"), ("log2.zip", "order")])

    def test_question_log_question_log_pairs_in_order(self):
        late1 = archive("log1.zip", "2026-12-14T09:02:00")
        late2 = archive("log2.zip", "2026-12-14T09:12:00")
        self.assertEqual(self.bind([T1, T2], [late1, late2]), [("log1.zip", "order"), ("log2.zip", "order")])

    def test_upload_everything_first_then_ask_in_order(self):
        q1 = row("2026-12-14T09:20:00", "first one: why did the Wi-Fi disconnect at 10:15")
        q2 = row("2026-12-14T09:21:00", "second one: why did the Wi-Fi disconnect at 14:40")
        self.assertEqual(self.bind([C1, C3, q1, q2], [LOG1, LOG2]),
                         [("log1.zip", "order"), ("log2.zip", "order")])

    # rule 4: a time and no other way: checked against the new logs and the logs used earlier
    def test_more_logs_than_questions_checks_the_time(self):
        plan = plan_batch([T1], None, since="2026-12-14T00:00:00", attachment_list=[LOG1, LOG2])
        self.assertEqual((plan.requests[0].binding, plan.requests[0].candidates), ("time", ("log1.zip", "log2.zip")))

    def test_a_follow_up_with_a_time_checks_only_the_logs_used_earlier_when_nothing_was_uploaded(self):
        state = with_analyzed(state_handled(C4), "log1.zip")
        later = row("2026-12-15T09:00:00", "What happened again at 10:15 in that log")
        plan = plan_batch([C4, later], state, attachment_list=[LOG1, LOG2])
        self.assertEqual((plan.requests[0].binding, plan.requests[0].candidates), ("time", ("log1.zip",)))

    def test_a_new_log_and_a_question_about_an_old_log_in_one_round(self):
        state = with_analyzed(state_handled(C2), "log1.zip")
        log3 = archive("log3.zip", "2026-12-15T09:00:00")
        about_new = row("2026-12-15T09:01:00", "Please check the Wi-Fi drop in log3 at 08:00")
        about_old = row("2026-12-15T09:02:00", "And what happened at 10:15 in the earlier log")
        plan = plan_batch([C2, about_new, about_old], state, attachment_list=[LOG1, log3])
        self.assertEqual([(r.archive, r.binding) for r in plan.requests], [("log3.zip", "named"), ("", "time")])
        self.assertEqual(plan.requests[1].candidates, ("log1.zip",))

    # rule 5: no time
    def test_no_time_and_several_new_logs_pins_nothing(self):
        self.assertEqual(self.bind([N2, N4], [LOG1, LOG2]), [("", "no_time"), ("", "no_time")])

    def test_a_follow_up_without_a_time_keeps_the_log_the_last_run_used(self):
        state = with_analyzed(state_handled(C4), "log2.zip", "log1.zip")
        later = row("2026-12-15T09:00:00", "What does that error code in the result mean")
        self.assertEqual(self.bind([C4, later], [LOG1, LOG2], state), [("log1.zip", "previous")])

    def test_no_usable_archive_pins_nothing(self):
        self.assertEqual(self.bind([N2], []), [("", "no_time")])
        self.assertEqual(self.bind([N2], [["notes.txt", "", ["2026-12-14T09:00:00", ""]]]), [("", "no_time")])
        self.assertEqual(self.bind([N2], [archive("odd.zip", "yesterday")]), [("", "no_time")])
        plan = plan_batch([T1], None, since="2026-12-14T00:00:00", attachment_list=[])
        self.assertEqual((plan.requests[0].binding, plan.requests[0].candidates), ("time", None))

    # same log, same time: one request
    def test_case_01038996_a_description_then_the_upload_that_carries_the_same_time(self):
        zip_name = "LAPTOP-U9P5I0A6_25-11-2026_19-38-25_563_12_4222.zip"
        wifi = row("2026-12-14T07:37:57", f"New Case Attachment uploaded: Download link {zip_name} "
                                          "The Wi-Fi didn't work around 11/25/2026 17:02:54:147")
        desc = row("2026-12-14T07:41:42", "Miracast connection failed around 16:57:03:037.")
        notice = row("2026-12-14T07:43:40", "New Case Attachment uploaded: Download link WiFiLog_miracast.LOG "
                                            "issue time around 16:57:03:037")
        attachments = [noted(zip_name, "2026-12-14T07:37:50", "The Wi-Fi didn't work around 11/25/2026 17:02:54:147"),
                       noted("WiFiLog_miracast.LOG", "2026-12-14T07:43:45", "issue time around 16:57:03:037")]
        plan = plan_batch([wifi, desc, notice], None, since="2026-12-12T00:00:00", attachment_list=attachments)
        self.assertEqual([r.archive for r in plan.requests], [zip_name, "WiFiLog_miracast.LOG"])
        self.assertIn("Miracast connection failed", plan.requests[1].comment.text)
        self.assertEqual(len(plan.requests[1].source_ids), 2)

    def test_the_same_log_at_different_times_stays_two_requests(self):
        a = row("2026-12-14T09:01:00", "Please check log1 for the drop at 10:15")
        b = row("2026-12-14T09:02:00", "Please check log1 for the drop at 14:40")
        self.assertEqual(self.bind([C1, a, b], [LOG1]), [("log1.zip", "named"), ("log1.zip", "named")])

    def test_the_binding_is_explained_in_a_note(self):
        plan = plan_batch([C1, N2], None, since="2026-12-14T00:00:00", attachment_list=[LOG1])
        self.assertIn("log1.zip", plan.requests[0].note)
        self.assertIn("only log uploaded", plan.requests[0].note)


class TestCombinedReply(unittest.TestCase):
    def test_one_section_per_request_in_order_each_opening_with_a_quote(self):
        text = compose_combined_reply([
            {"quote": "why did Wi-Fi drop in log1", "reply": "The driver reset at 17:03.", "failed": False},
            {"quote": "is there anything wrong in log2", "reply": "", "failed": True},
        ], [])
        first, second = text.index("why did Wi-Fi drop in log1"), text.index("is there anything wrong in log2")
        self.assertLess(first, second)
        self.assertIn("The driver reset at 17:03.", text)
        self.assertIn("could not reach a technical conclusion", text)

    def test_a_failed_request_never_shows_internal_detail(self):
        text = compose_combined_reply([{"quote": "q", "reply": "", "failed": True, "error": "RuntimeError sk-secret"}], [])
        self.assertNotIn("sk-secret", text)
        self.assertNotIn("30,000", text)
        self.assertNotIn("keyword", text.lower())

    def test_blocked_request_uses_a_short_customer_safe_fallback(self):
        text = compose_combined_reply([{
            "quote": "the Wi-Fi did not work",
            "reply": "",
            "failed": False,
            "status": "BLOCKED",
            "draft": "Status: the 54,001-token keyword-filtered excerpt exceeded 30,000 tokens",
        }], [])
        self.assertIn("could not reach a technical conclusion", text)
        self.assertIn("Further technical review is needed", text)
        self.assertNotIn("54,001", text)
        self.assertNotIn("30,000", text)
        self.assertNotIn("keyword", text.lower())

    def test_blocked_request_does_not_publish_a_partial_reply(self):
        text = compose_combined_reply([{
            "quote": "please check the failure",
            "reply": "Internal partial log analysis that is not a conclusion",
            "status": "BLOCKED",
            "failed": False,
        }], [])
        self.assertIn("Further technical review is needed", text)
        self.assertIn("this request", text)
        self.assertNotIn("this log", text)
        self.assertNotIn("Internal partial log analysis", text)

    def test_older_requests_that_were_not_run_are_named(self):
        text = compose_combined_reply([{"quote": "newest question", "reply": "Answer.", "failed": False}],
                                      ["an older question about the driver"])
        self.assertIn("not analyzed", text)
        self.assertIn("an older question about the driver", text)

    def test_a_long_quote_is_shortened(self):
        text = compose_combined_reply([{"quote": "word " * 100, "reply": "ok", "failed": False}], [])
        self.assertLess(len(text), 400)

    def test_a_quote_is_cut_between_words_never_inside_one(self):
        quote = "The Wi-Fi didn't work around 11/25/2026 17:02:54 and it " + "unreachable " * 20
        text = compose_combined_reply([{"quote": quote, "reply": "ok", "failed": False}], [])
        first_line = text.splitlines()[0]
        self.assertTrue(first_line.endswith('…":'), first_line)
        shown = first_line[len('Regarding "'):-len('…":')]
        self.assertTrue(quote.startswith(shown))
        self.assertTrue(quote[len(shown)] == " ")                          # the cut falls on a space


if __name__ == "__main__":
    unittest.main()


class TestBatchDraftKeepsRequestsApart(unittest.TestCase):
    def test_one_draft_one_section_per_request(self):
        from services.handsfree.investigation_batch import compose_batch_draft
        draft = compose_batch_draft("Regarding A:\nx", [
            {"quote": "q1", "archive": "log1.zip", "draft": "head\nINTERNAL REVIEW ONLY. This is a manual test, not a customer response.\nfinding-one"},
            {"quote": "q2", "archive": "log2.zip", "draft": "head\nINTERNAL REVIEW ONLY. This is a manual test, not a customer response.\nfinding-two"}])
        self.assertEqual(draft.count("===== Internal findings"), 2)
        self.assertLess(draft.index("log1.zip"), draft.index("finding-one"))
        self.assertLess(draft.index("finding-one"), draft.index("log2.zip"))
        self.assertNotIn("finding-one", draft.split("log2.zip")[1])

    def test_this_run_hides_earlier_run_findings(self):
        from services.handsfree.investigation_contracts import CaseState
        from services.handsfree.investigation_contracts import EarlierRun
        first = EarlierRun(archive="log1.zip", start={}, end={"log_findings": 1})
        second = EarlierRun(archive="log2.zip", start={"log_findings": 1}, end={"log_findings": 2})
        state = CaseState.model_construct(log_findings=["on log1", "on log2", "now"], evidence_items=["e1", "e2"],
                                          hypotheses=[], confirmed_facts=[], inferences=[],
                                          run_marks={"log_findings": 2, "evidence_items": 2},
                                          earlier_runs=[first, second], run_archive="")
        self.assertEqual(state.this_run().log_findings, ["now"])
        self.assertEqual(state.this_run().evidence_items, [])
        follow_up = state.model_copy(update={"run_archive": "log1.zip"})
        self.assertEqual(follow_up.this_run().log_findings, ["on log1", "now"])
