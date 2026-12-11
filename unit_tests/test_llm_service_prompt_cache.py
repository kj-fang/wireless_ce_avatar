import unittest
from types import SimpleNamespace

from services.handsfree.investigation_log_analyzer import _input_tokens
from services.llm_service import _mark_cache_breakpoints

MARK = {"type": "ephemeral"}


class TestCacheBreakpoints(unittest.TestCase):
    def test_the_system_prompt_and_the_newest_message_are_marked(self):
        params = {"system": "You analyze logs.", "messages": [
            {"role": "user", "content": "Analyze"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "result"}]}]}
        _mark_cache_breakpoints(params)
        self.assertEqual(params["system"], [{"type": "text", "text": "You analyze logs.", "cache_control": MARK}])
        self.assertEqual(params["messages"][-1]["content"][-1]["cache_control"], MARK)
        self.assertNotIn("cache_control", params["messages"][0])                       # earlier ones untouched
        self.assertNotIn("cache_control", str(params["messages"][:2]))

    def test_a_text_message_becomes_a_block_that_carries_the_marker(self):
        params = {"messages": [{"role": "user", "content": "Analyze"}]}
        _mark_cache_breakpoints(params)
        self.assertEqual(params["messages"][-1]["content"], [{"type": "text", "text": "Analyze", "cache_control": MARK}])

    def test_empty_text_cannot_carry_a_marker_and_is_left_alone(self):
        params = {"system": " ", "messages": [{"role": "user", "content": " "}]}
        _mark_cache_breakpoints(params)
        self.assertEqual(params, {"system": " ", "messages": [{"role": "user", "content": " "}]})

    def test_the_callers_message_objects_are_not_changed_in_place(self):
        original = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
        params = {"messages": [original]}
        _mark_cache_breakpoints(params)
        self.assertNotIn("cache_control", original["content"][0])


class TestWeightedInput(unittest.TestCase):
    def response(self, **usage):
        return SimpleNamespace(usage=SimpleNamespace(**usage))

    def test_without_a_cache_it_is_the_plain_input(self):
        self.assertEqual(_input_tokens(self.response(prompt_tokens=5180)), 5180)
        self.assertEqual(_input_tokens(None), 0)

    def test_cache_reads_count_a_tenth_and_writes_one_and_a_quarter(self):
        response = self.response(prompt_tokens=1000, cache_read_input_tokens=10_000, cache_creation_input_tokens=800)
        self.assertEqual(_input_tokens(response), 1000 + 1000 + 1000)


if __name__ == "__main__":
    unittest.main()
