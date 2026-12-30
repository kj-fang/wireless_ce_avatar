import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from services.chatbot.snippets import build_snippet_request, explain_snippet


class TestSnippetSelections(unittest.TestCase):
    def setUp(self):
        self.first = {"name": "first.log", "rows": [{"lineNumber": 10, "text": "first"}]}
        self.second = {"name": "second.log", "rows": [{"lineNumber": 10, "text": "second"}]}

    def test_multiple_overlapping_selections_and_legacy_request(self):
        _, prompt, _ = build_snippet_request({"snippets": [self.first, self.second]})
        self.assertIn("Selected file: first.log\nSelected visible lines:\n[L10] first", prompt)
        self.assertIn("Selected file: second.log\nSelected visible lines:\n[L10] second", prompt)
        self.assertIn("[L10] first", build_snippet_request({"snippet": self.first})[1])

    def test_aggregate_limits(self):
        build_snippet_request({"snippets": [self.first] * 1000})
        with self.assertRaisesRegex(ValueError, "1,000"):
            build_snippet_request({"snippets": [self.first] * 1001})
        large = {"rows": [{"lineNumber": 1, "text": "x" * 200001}]}
        with self.assertRaisesRegex(ValueError, "400,000"):
            build_snippet_request({"snippets": [large, large]})

    def test_each_fragment_requires_increasing_line_numbers(self):
        invalid = {"rows": [{"lineNumber": 2, "text": "a"}, {"lineNumber": 1, "text": "b"}]}
        with self.assertRaisesRegex(ValueError, "increasing"):
            build_snippet_request({"snippets": [self.first, invalid]})

    def test_echo_and_avatar_receive_all_fragments(self):
        payload = {"snippets": [self.first, self.second]}
        echo = Mock(return_value="answer")
        explain_snippet({**payload, "recipient": "echo"}, echo_ask=echo)
        echo.assert_called_once()
        self.assertIn("Synthesize one integrated answer", echo.call_args.args[0])
        self.assertIn("[L10] first", echo.call_args.args[0])
        self.assertIn("[L10] second", echo.call_args.args[0])

        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))])
        create = Mock(return_value=response)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = explain_snippet(payload, client=client, model="test", include_metadata=True,
                                 skill_catalog=[{"name": "Second", "description": "Test skill",
                                                 "expert_rules": "Analyze the log.", "keywords": ["second"]}])
        self.assertEqual(result["applied_skills"][0]["name"], "Second")
        create.assert_called_once()
        messages = create.call_args.kwargs["messages"]
        self.assertIn("Synthesize one integrated answer", messages[0]["content"])
        self.assertTrue(any("[L10] first" in message["content"] and "[L10] second" in message["content"]
                            for message in messages))

    def test_adjacent_fragments_are_separate_for_tools(self):
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=Mock(return_value=response))))
        fragments = [
            {"rows": [{"lineNumber": 1, "text": "[prvLarStoreCurrentMcc] CurrMCC: US"}]},
            {"rows": [{"lineNumber": 2, "text": "channel"}]},
        ]
        skill = {"name": "Channel", "description": "Test", "keywords": ["channel"],
                 "expert_rules": "Use softAP_supported_channel"}
        with patch("utils.softAP_supported_channel.softAP_supported_channel", return_value="ok"):
            result = explain_snippet({"snippets": fragments}, client=client, model="test",
                                     include_metadata=True, skill_catalog=[skill])
        self.assertEqual([item["status"] for item in result["tool_results"]], ["success", "insufficient_data"])


if __name__ == "__main__":
    unittest.main()