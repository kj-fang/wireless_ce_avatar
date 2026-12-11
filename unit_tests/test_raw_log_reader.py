import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from services.chatbot.engine import raw_log_reader
from services.chatbot.engine.system import (
    WIFI_AGENT_POLICY, WifiLogAgentSystem,
)
from services.chatbot.engine.tool_execution import OPT_IN_TOOLS, TOOLS_BY_NAME


def make_agent(path="", opted_in=True):
    agent = WifiLogAgentSystem(client=SimpleNamespace(), model="m", skills={})
    agent.current_log_path = path
    if opted_in:
        agent.capabilities = replace(agent.capabilities, raw_line_reader=True)
    return agent


def tool_names(agent):
    return [item["function"]["name"] for item in agent._build_tools()]


class TestReadLogLinesTool(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "capture.log"
        self.lines = [f"line {number} " + "x" * (number % 7) for number in range(1, 501)]
        self.path.write_bytes(("\r\n".join(self.lines) + "\r\n").encode("utf-8"))      # a Windows-style log
        self.agent = make_agent(str(self.path))

    def run_tool(self, **args):
        return self.agent._invoke_tool("read_log_lines", args)

    def test_a_range_comes_back_with_its_source_line_numbers(self):
        text = self.run_tool(from_line=10, to_line=12)
        self.assertTrue(text.startswith("Raw log (no skill filter), source lines 10-12 of 500 "))
        self.assertIn("(597 of 600 unfiltered lines left)", text)
        self.assertIn("L10\t" + self.lines[9], text)
        self.assertIn("L12\t" + self.lines[11], text)
        self.assertNotIn("L13\t", text)

    def test_the_end_of_the_log_can_be_read(self):
        text = self.run_tool(tail_lines=3)
        self.assertIn("source lines 498-500 of 500", text)
        self.assertIn("L500\t" + self.lines[499], text)

    def test_one_call_is_bounded_and_ranges_are_clamped_to_the_log(self):
        cases = [({"from_line": 1, "to_line": 500}, "source lines 1-200 of 500"),
                 ({"tail_lines": 9999}, "source lines 301-500 of 500"),
                 ({"from_line": -5, "to_line": 1}, "source lines 1-1 of 500"),
                 ({"from_line": 9999}, "source lines 500-500 of 500"),
                 ({"from_line": 100}, "source lines 100-299 of 500")]                      # the default span
        for args, expected in cases:
            with self.subTest(args=args):
                self.agent = make_agent(str(self.path))                                    # each on a fresh allowance
                self.assertIn(expected, self.run_tool(**args))

    def test_unusable_requests_get_a_plain_error_not_an_exception(self):
        self.assertIn("give tail_lines, or from_line", self.run_tool())
        self.assertIn("to_line must not be before from_line", self.run_tool(from_line=50, to_line=10))
        self.assertIn("must be a integer", self.run_tool(from_line="ten"))              # rejected before it runs
        self.assertIn("no log file is available", make_agent("")._invoke_tool("read_log_lines", {"tail_lines": 5}))
        self.assertIn("no log file is available", make_agent(str(self.path) + ".missing")._invoke_tool(
            "read_log_lines", {"tail_lines": 5}))
        empty = Path(self.temp.name) / "empty.log"
        empty.write_text("", encoding="utf-8")
        self.assertEqual(make_agent(str(empty))._invoke_tool("read_log_lines", {"tail_lines": 5}), "The log is empty.")

    def test_a_long_line_is_cut_for_the_model_but_recorded_whole(self):
        long_line = "start " + "y" * 900
        self.path.write_text("first\n" + long_line + "\n", encoding="utf-8")
        text = self.run_tool(from_line=2, to_line=2)
        shown = next(item for item in text.splitlines() if item.startswith("L2\t"))
        self.assertEqual(len(shown), len("L2\t") + 400)
        rows = self.agent._turn_skill_log_rows["raw_log_lines"]
        self.assertEqual(rows, [{"lineNumber": 2, "text": long_line}])

    def test_what_was_read_becomes_candidate_evidence_for_the_final_report(self):
        self.run_tool(from_line=20, to_line=22)
        self.run_tool(tail_lines=2)
        self.run_tool(from_line=21, to_line=21)                                           # a repeat adds nothing
        rows = self.agent._turn_skill_log_rows["raw_log_lines"]
        self.assertEqual([row["lineNumber"] for row in rows], [20, 21, 22, 499, 500])
        self.assertEqual(rows[0]["text"], self.lines[19])                                  # exactly the file's line
        self.assertEqual(self.agent._turn_skill_log_lines["raw_log_lines"][0], self.lines[19] + "\n")
        report = self.agent._attach_summary_key_logs({"type": "report"})
        self.assertEqual([row["lineNumber"] for row in report["key_log_rows"]], [20, 21, 22, 499, 500])

    def test_the_rows_kept_per_turn_are_capped(self):
        for start in range(1, 301, 100):
            self.run_tool(from_line=start, to_line=start + 99)
        self.assertEqual(len(self.agent._turn_skill_log_rows["raw_log_lines"]), raw_log_reader.MAX_ROWS_KEPT)

    def test_a_log_without_a_final_newline_counts_its_last_line(self):
        self.path.write_text("one\ntwo\nthree", encoding="utf-8")
        self.assertIn("source lines 3-3 of 3", self.run_tool(tail_lines=1))

    def test_the_line_total_is_cached_until_the_file_changes(self):
        self.run_tool(tail_lines=1)
        cached = self.agent._raw_line_total
        self.run_tool(tail_lines=1)
        self.assertIs(self.agent._raw_line_total, cached)
        self.path.write_text("only\n", encoding="utf-8")
        self.assertIn("source lines 1-1 of 1 ", self.run_tool(tail_lines=1))


class TestTheReadingAllowance(unittest.TestCase):
    """An agent must not be able to read a log without end."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "big.log"
        self.lines = [f"{number:05d} event" for number in range(1, 2001)]
        self.path.write_bytes(("\n".join(self.lines) + "\n").encode("utf-8"))
        self.agent = make_agent(str(self.path))

    def read(self, **args):
        return self.agent._invoke_tool("read_log_lines", args)

    def test_the_allowance_is_six_hundred_distinct_lines_and_then_the_tool_gives_nothing(self):
        for start in (1, 201, 401):
            self.assertIn(f"source lines {start}-{start + 199}", self.read(from_line=start))
        text = self.read(from_line=601)
        self.assertIn("allowance of 600 unfiltered lines for this analysis is used up", text)
        self.assertNotIn("L601\t", text)
        self.assertEqual(len(self.agent._turn_skill_log_rows["raw_log_lines"]), raw_log_reader.MAX_ROWS_KEPT)
        self.assertEqual(len(self.agent._raw_reader_served[1]), 600)                      # nothing more was sent

    def test_a_request_that_would_pass_the_allowance_is_cut_at_it(self):
        for start in (1, 201):
            self.read(from_line=start)
        self.read(from_line=401, to_line=550)                                              # 550 sent, 50 left
        text = self.read(from_line=1001, to_line=1200)
        self.assertIn("source lines 1,001-1,050 of 2,000", text)
        self.assertIn("(0 of 600 unfiltered lines left)", text)
        self.assertIn("L1050\t", text)
        self.assertNotIn("L1051\t", text)
        self.assertIn("Stopped before line 1,051", text)
        self.assertIn("used up", self.read(tail_lines=10))

    def test_lines_already_sent_are_not_sent_again_and_cost_nothing(self):
        self.read(from_line=100, to_line=199)
        again = self.read(from_line=120, to_line=150)
        self.assertIn("were already read", again)
        self.assertNotIn("L120\t", again)
        self.assertIn("500 of 600 unfiltered lines are left", again)
        self.assertEqual(len(self.agent._raw_reader_served[1]), 100)

    def test_an_overlapping_request_is_charged_only_for_its_new_lines(self):
        self.read(from_line=1, to_line=100)
        text = self.read(from_line=51, to_line=150)
        self.assertIn("source lines 51-150 of 2,000", text)
        self.assertIn("(450 of 600 unfiltered lines left)", text)                          # 150 distinct lines in all

    def test_the_end_of_the_log_counts_like_any_other_lines(self):
        self.read(tail_lines=100)
        self.assertIn("were already read", self.read(tail_lines=50))
        self.assertIn("500 of 600", self.read(tail_lines=100))

    def test_every_analysis_starts_with_a_full_allowance(self):
        self.read(from_line=1, to_line=200)
        self.assertEqual(len(self.agent._raw_reader_served[1]), 200)
        fresh = make_agent(str(self.path))
        self.assertIn("(400 of 600 unfiltered lines left)", fresh._invoke_tool("read_log_lines", {"from_line": 1, "to_line": 200}))

    def test_a_different_log_file_does_not_inherit_the_lines_already_sent(self):
        self.read(from_line=1, to_line=200)
        other = Path(self.temp.name) / "other.log"
        other.write_bytes(("\n".join(self.lines[:300]) + "\n").encode("utf-8"))
        self.agent.current_log_path = str(other)
        self.assertIn("source lines 1-200 of 300", self.read(from_line=1, to_line=200))


class TestTheToolIsOptIn(unittest.TestCase):
    def test_no_existing_profile_is_offered_the_tool(self):
        agent = make_agent("x.log", opted_in=False)
        self.assertFalse(WIFI_AGENT_POLICY.raw_line_reader)
        self.assertNotIn("read_log_lines", tool_names(agent))
        self.assertEqual(tool_names(agent), ["fetch_filtered_logs", "lookup_assert_code",
                                             "softAP_supported_channel", "submit_final_report"])

    def test_an_agent_that_was_not_opted_in_cannot_run_it_even_if_asked_by_name(self):
        agent = make_agent("x.log", opted_in=False)
        self.assertIn("not available", agent._invoke_tool("read_log_lines", {"tail_lines": 5}))

    def test_an_opted_in_agent_is_offered_it_and_the_other_tools_stay(self):
        names = tool_names(make_agent("x.log"))
        self.assertIn("read_log_lines", names)
        self.assertEqual(names[:4], ["fetch_filtered_logs", "lookup_assert_code", "softAP_supported_channel",
                                     "submit_final_report"])

    def test_the_registry_knows_it_and_marks_it_opt_in(self):
        self.assertIn("read_log_lines", TOOLS_BY_NAME)
        self.assertEqual(OPT_IN_TOOLS, frozenset({"read_log_lines"}))
        schema = TOOLS_BY_NAME["read_log_lines"].schema(SimpleNamespace(skills={}))
        self.assertEqual(schema["function"]["name"], "read_log_lines")
        self.assertEqual(schema["function"]["parameters"]["required"], [])

    def test_a_policy_can_still_disable_it_explicitly(self):
        agent = make_agent("x.log")
        agent.capabilities = replace(agent.capabilities, disabled_tools=frozenset({"read_log_lines"}))
        self.assertNotIn("read_log_lines", tool_names(agent))


if __name__ == "__main__":
    unittest.main()
