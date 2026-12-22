"""Unit tests for services/chatbot/engine/conversation.py's _background_context_section.

First direct (non-blueprint) test file for conversation.py. Scope here is the
fix from docs/workpad/pcap_tshark_tool/: current_log_path must appear in the
BACKGROUND CONTEXT block the system prompt opens with, unconditionally (not
gated behind issue_context), so a tool whose argument is a free-form string
the model composes itself (run_powershell) has a real path to use instead of
fabricating one.
"""
import unittest
from types import SimpleNamespace

from services.chatbot.engine.conversation import ConversationMixin


def _section(issue_context=None, current_log_path="") -> str:
    fake_self = SimpleNamespace(
        issue_context=issue_context or {},
        current_log_path=current_log_path,
    )
    return ConversationMixin._background_context_section(fake_self)


class TestBackgroundContextSection(unittest.TestCase):
    def test_empty_context_and_no_log_path_returns_empty_string(self):
        """No issue_context and no log path produces no block at all.

        Input: issue_context={}, current_log_path="".
        Expected: "".
        """
        self.assertEqual(_section(), "")

    def test_log_path_alone_produces_a_block(self):
        """current_log_path alone (no case context) still produces a block.

        Input: issue_context={}, current_log_path set.
        Expected: a non-empty block naming the loaded file -- this is the
        regression case: previously the whole method short-circuited to ""
        whenever issue_context was empty, even with a log loaded.
        """
        section = _section(current_log_path=r"C:\Captures\real_capture.pcap")

        self.assertIn("=== BACKGROUND CONTEXT ===", section)
        self.assertIn("**Loaded File:**", section)
        self.assertIn(r"C:\Captures\real_capture.pcap", section)

    def test_issue_context_alone_still_works_as_before(self):
        """case_nbr/issue_type/subject still render without a log path.

        Input: issue_context with all three fields, current_log_path="".
        Expected: all three fields appear; no "Loaded File" line.
        """
        section = _section(issue_context={
            "case_nbr": "00123456",
            "issue_type": "Wi-Fi",
            "subject": "Drops on resume",
        })

        self.assertIn("**Case Number:** 00123456", section)
        self.assertIn("**Issue Type:** Wi-Fi", section)
        self.assertIn("**Subject:** Drops on resume", section)
        self.assertNotIn("Loaded File", section)

    def test_issue_context_and_log_path_both_present(self):
        """Case context and the loaded file coexist in one block.

        Input: issue_context with case_nbr, current_log_path set.
        Expected: both appear in the same BACKGROUND CONTEXT block.
        """
        section = _section(
            issue_context={"case_nbr": "00123456"},
            current_log_path=r"C:\fake\logs\wifi.etl.log",
        )

        self.assertIn("**Case Number:** 00123456", section)
        self.assertIn(r"**Loaded File:** C:\fake\logs\wifi.etl.log", section)


if __name__ == "__main__":
    unittest.main()
