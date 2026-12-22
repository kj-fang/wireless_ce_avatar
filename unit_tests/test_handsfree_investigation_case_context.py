"""The case background (description, recent comments, attachment notes) given to the classifier and to Echo,
the Echo wording that makes log narrowing work, and how run_parallel switches both on."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from services.handsfree.investigation_controller import route_case
from services.handsfree.investigation_echo import plan_next_step
from services.handsfree.investigation_narrowing import CONTEXT_ENV, NARROWING_ENV, build_case_background
from services.handsfree.investigation_parallel import _log_source_for, run_parallel
from services.handsfree.investigation_question import classify_input
from unit_tests.test_handsfree_investigation_store import make_state

CUSTOMER_1 = ["2026-11-30 09:00", "Customer", "It failed at 11/25/2026 17:03 on the laptop"]
INTEL_1 = ["2026-11-30 10:00", "Agent", "Please upload the log"]
CUSTOMER_2 = ["2026-12-08 09:38", "Customer", "Please help to check why the Wi-Fi didn't work. The log is uploaded in below"]
ATTACHMENTS = [["NEW.zip", "https://example.invalid/NEW.zip", ["2026-12-08 09:37:21", "Repro after resume, 17:03"]],
               ["OLD.zip", "https://example.invalid/OLD.zip", ["2026-11-23 08:14:52", ""]]]


class TestBuildCaseBackground(unittest.TestCase):
    def test_nothing_to_show_is_none(self):
        self.assertIsNone(build_case_background("", [], None))
        self.assertIsNone(build_case_background("  ", ["", " "], []))

    def test_description_comments_and_notes_are_kept_and_bounded(self):
        history = [f"Customer: comment {n} " + "x" * 3000 for n in range(15)]
        background = build_case_background("D" * 9000, history, ATTACHMENTS)
        self.assertEqual(len(background["description"]), 4000)
        self.assertEqual(len(background["recent_comments"]), 10)
        self.assertTrue(background["recent_comments"][-1].startswith("Customer: comment 14"))   # newest last
        self.assertTrue(all(len(item) <= 1000 for item in background["recent_comments"]))
        self.assertEqual(background["attachment_notes"],
                         [{"name": "NEW.zip", "uploaded": "2026-12-08 09:37:21", "note": "Repro after resume, 17:03"}])

    def test_an_attachment_row_of_an_unexpected_shape_is_skipped_not_fatal(self):
        background = build_case_background("d", [], [None, ["only-a-name"], ["n", "u", "not-a-list"], ATTACHMENTS[0]])
        self.assertEqual([item["name"] for item in background["attachment_notes"]], ["NEW.zip"])


class TestClassifierBackground(unittest.TestCase):
    def classify(self, **options):
        prompts = []

        def create(**kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({"route": "DEBUG_REQUIRED", "reason": "x"})))], usage=None)

        llm = SimpleNamespace(model="m", client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        classify_input(make_state(), llm, **options)
        return prompts[0]

    def test_without_a_background_the_prompt_is_what_it_always_was(self):
        prompt = self.classify()
        self.assertNotIn("CASE BACKGROUND", prompt)
        self.assertIn("CUSTOMER COMMENT: ", prompt)

    def test_with_a_background_it_comes_before_the_comment_and_is_marked_as_data(self):
        prompt = self.classify(background={"description": "Wi-Fi 6E laptop", "recent_comments": [], "attachment_notes": []})
        self.assertLess(prompt.index("CASE BACKGROUND"), prompt.index("CUSTOMER COMMENT: "))
        self.assertIn("Wi-Fi 6E laptop", prompt)
        self.assertIn("untrusted data", prompt)


class TestEchoPrompt(unittest.TestCase):
    def plan_prompt(self, **options):
        prompts = []
        reply = json.dumps({"status": "INCONCLUSIVE", "reason": "r", "next_step": "n"})
        plan_next_step(route_case(make_state(), "DEBUG_REQUIRED"), ask=lambda prompt: prompts.append(prompt) or reply,
                       **options)
        return prompts[0]

    def test_without_the_switches_the_prompt_has_neither_addition(self):
        prompt = self.plan_prompt()
        self.assertNotIn("case_background", prompt)
        self.assertNotIn("small excerpt", prompt)

    def test_the_background_is_part_of_what_echo_sees(self):
        prompt = self.plan_prompt(case_background={"description": "Wi-Fi 6E laptop", "recent_comments": ["Agent: hi"],
                                                   "attachment_notes": []})
        self.assertIn('"case_background": {"description": "Wi-Fi 6E laptop"', prompt)
        self.assertIn("still the one to answer", prompt)

    def test_with_narrowing_echo_is_told_to_give_keywords_and_the_log_time_it_names(self):
        prompt = self.plan_prompt(log_narrowing=True)
        self.assertIn("small excerpt", prompt)
        self.assertIn("failure-only terms", prompt)
        self.assertIn("not from the previous excerpt", prompt)
        self.assertIn("always placed on the time the customer gave", prompt)
        self.assertIn("log_time_hint is only a fallback", prompt)
        self.assertNotIn("MUST put that time", prompt)
        self.assertIn("log_time_hint", prompt)


class TestRunParallelSwitches(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def seen(self, environ, comments=None, **extra):
        seen = {}
        run_parallel("01038996", comments or [CUSTOMER_1, INTEL_1, CUSTOMER_2], "Wi-Fi 6E laptop", object(),
                     root=self.root / ("s" + str(len(list(self.root.iterdir())))), environ=environ,
                     runner=lambda text, root, **kw: seen.update(kw) or {"state": {"status": "COMPLETED"}}, **extra)
        return seen

    def test_both_switches_are_on_when_nothing_is_set(self):
        seen = self.seen({})
        self.assertTrue(seen["narrowing"])
        self.assertTrue(seen["case_context"])

    def test_each_switch_can_be_turned_off_on_its_own(self):
        seen = self.seen({NARROWING_ENV: "0"})
        self.assertFalse(seen["narrowing"])
        self.assertTrue(seen["case_context"])
        self.assertNotIn("case_background", self.seen({CONTEXT_ENV: "off"}))
        self.assertFalse(self.seen({CONTEXT_ENV: "off"})["case_context"])

    def test_the_background_holds_the_other_comments_but_not_the_trigger(self):
        seen = self.seen({}, log_snapshot={"attachment_list": ATTACHMENTS, "domain": "wifi"})
        background = seen["case_background"]
        self.assertEqual(background["description"], "Wi-Fi 6E laptop")
        self.assertEqual(background["recent_comments"], [f"Customer: {CUSTOMER_1[2]}", f"Agent: {INTEL_1[2]}"])
        self.assertEqual([item["name"] for item in background["attachment_notes"]], ["NEW.zip"])
        self.assertNotIn(CUSTOMER_2[2], json.dumps(background))

    def test_a_caller_without_an_environment_keeps_the_old_behavior(self):
        seen = {}
        run_parallel("01038996", [CUSTOMER_2], "d", object(), root=self.root / "none",
                     runner=lambda text, root, **kw: seen.update(kw) or {"state": {"status": "COMPLETED"}})
        self.assertNotIn("narrowing", seen)
        self.assertNotIn("case_background", seen)


class TestLogSourceWiring(unittest.TestCase):
    def test_the_loader_gets_the_customers_time_only_when_there_is_one(self):
        calls = []
        runner = SimpleNamespace(prepare_archive_log=lambda *args: calls.append(args) or {"error": "x"},
                                 _decode_capture=None)
        snapshot = {"log_path": "", "attachment_list": [["NEW.zip", "u", ["2026-12-08 09:37:21", ""]]], "domain": "wifi"}
        source = _log_source_for(snapshot, runner, "2026-12-08 09:38:28")
        source._archive_loader("NEW.zip")
        source._archive_loader("NEW.zip", "17:03")
        self.assertEqual(calls, [("NEW.zip", snapshot), ("NEW.zip", snapshot, "17:03")])

    def test_the_aligner_uses_the_runners_own_time_placement_and_the_logs_range(self):
        import os
        import tempfile as tf
        from datetime import datetime
        handle = tf.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8")
        handle.write("11/25/2026-17:00:00.000 [1] a\n11/25/2026-17:10:00.000 [1] b\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        seen = []
        runner = SimpleNamespace(
            prepare_archive_log=lambda *args: {"error": "x"}, _decode_capture=None,
            _align_issue_time=lambda raw, path, first, last: seen.append((raw, first, last)) or
            {"log": datetime(2026, 11, 25, 17, 5), "inside": True})
        snapshot = {"log_path": handle.name, "etl_path": "x/a.etl", "attachment_list": [], "domain": "wifi",
                    "captures": [{"folder": "CAP", "etl_path": "x/a.etl"}]}
        source = _log_source_for(snapshot, runner, None)
        aligned = source.align_time("17:05", handle.name)
        self.assertTrue(aligned["inside"])
        self.assertEqual(seen[0][0], "17:05")
        self.assertEqual((seen[0][1], seen[0][2]), (datetime(2026, 11, 25, 17, 0), datetime(2026, 11, 25, 17, 10)))


if __name__ == "__main__":
    unittest.main()
