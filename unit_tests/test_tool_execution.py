"""Unit tests for services/chatbot/engine/tool_execution.py's run_powershell tool.

This is the first module-level (non-blueprint) test file for tool_execution.py --
every other test in unit_tests/ exercises a blueprint's routes, not the engine
module directly. Scope here is the pieces docs/workpad/pcap_tshark_tool/ added:

  * ``_guard_powershell_command`` -- the defense-in-depth allowlist, tested as
    a pure function (no subprocess involved).
  * ``_run_run_powershell`` -- dispatch, with ``subprocess.run`` patched so no
    real ``powershell.exe`` is ever spawned by this suite.
  * The registry itself -- ``run_powershell`` is present in ``TOOLS_BY_NAME``
    and its schema's advertised name matches (what ``_validate_registry()``
    already asserts at import time, pinned here as an explicit regression
    test rather than relying solely on "the app still imports").
  * Cross-profile gating -- ``run_powershell`` is offered by ``_build_tools()``
    for the generic profile and withheld for wifi/nw/bt/linux, per
    ``docs/workpad/pcap_tshark_tool/02_profile_gating.md``.
"""
import os
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.chatbot.engine import tool_execution as te
from services.chatbot.engine.system import (
    WIFI_AGENT_POLICY, NW_AGENT_POLICY, BT_AGENT_POLICY, LINUX_AGENT_POLICY,
    GENERIC_AGENT_POLICY,
)

MODULE = "services.chatbot.engine.tool_execution"
TSHARK_CMD = r'& "C:\Program Files\Wireshark\tshark.exe" -r "x.pcap" -Y "wlan.fc.type == 0"'


def _tool_names_for(policy) -> set:
    """The set of tool names _build_tools() offers an agent under ``policy``."""
    fake_agent = SimpleNamespace(skills={}, capabilities=policy)
    return {entry["function"]["name"] for entry in te.ToolExecutionMixin._build_tools(fake_agent)}


# ======================================================================
# Registry
# ======================================================================
class TestRegistry(unittest.TestCase):
    def test_run_powershell_is_registered(self):
        """run_powershell is a real, dispatchable registry entry.

        Input: the module-level TOOLS_BY_NAME table.
        Expected: "run_powershell" is a key, and its schema advertises the
        same name (the invariant _validate_registry() already enforces at
        import time, pinned here as an explicit test).
        """
        # Act
        tool = te.TOOLS_BY_NAME.get("run_powershell")

        # Assert
        self.assertIsNotNone(tool)
        self.assertEqual(
            tool.schema(SimpleNamespace(skills={}, capabilities=SimpleNamespace(ace_playbooks=True)))
            ["function"]["name"],
            "run_powershell",
        )

    def test_description_carries_the_powershell_cheat_sheet_intact(self):
        """The description keeps its load-bearing guidance, as complete sentences.

        The model has no other way to learn that this is Windows PowerShell 5.1
        (no head/tail, no && chaining), that tshark is not on PATH, or what the
        loaded file's path is. The description was once found with lines missing
        and the surviving fragments fused into one garbled sentence -- valid
        Python, so nothing failed. Pin the pieces and the sentence boundaries.
        """
        desc = te._schema_run_powershell(SimpleNamespace(skills={}))["function"]["description"]

        for needle in (
            "Windows PowerShell 5.1, NOT bash",
            "Select-Object -First N",
            "&& and || do not chain commands",
            "2>$null",
            "not on PATH",
            r"C:\Program Files\Wireshark\tshark.exe",
            "never invent or guess a file path",
            "BACKGROUND CONTEXT",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, desc)
        # The two sentences that were once fused: the path instruction must end
        # properly before the next paragraph starts.
        self.assertIn('use that exact path for any command that needs it; '
                      'never invent or guess a file path.\n\n', desc)

    def test_run_powershell_requires_command_argument(self):
        """The schema marks 'command' as the sole required parameter.

        Input: the run_powershell schema.
        Expected: parameters.required == ["command"].
        """
        schema = te._schema_run_powershell(SimpleNamespace(skills={}))
        params = schema["function"]["parameters"]
        self.assertEqual(params["required"], ["command"])
        self.assertIn("command", params["properties"])


# ======================================================================
# _guard_powershell_command
# ======================================================================
class TestGuardPowershellCommand(unittest.TestCase):
    def test_well_formed_tshark_command_passes(self):
        """A plain tshark invocation with a filter is accepted.

        Input: a single-line command invoking tshark.exe with a -Y filter.
        Expected: None (no rejection).
        """
        self.assertIsNone(te._guard_powershell_command(TSHARK_CMD))

    def test_blank_command_is_rejected(self):
        """An empty or whitespace-only command is rejected.

        Input: "" and "   ".
        Expected: a non-None message for both.
        """
        self.assertIsNotNone(te._guard_powershell_command(""))
        self.assertIsNotNone(te._guard_powershell_command("   "))

    def test_non_tshark_command_is_allowed(self):
        """run_powershell is general-purpose, not limited to tshark.

        Input: a plain diagnostic command that never mentions tshark.exe
        (e.g. an IP configuration lookup) and contains no forbidden token.
        Expected: None (no rejection) -- the guard only polices shape
        (chaining/redirection/destructive cmdlets), not which executable.
        """
        self.assertIsNone(te._guard_powershell_command("ipconfig /all"))
        self.assertIsNone(te._guard_powershell_command("Get-NetIPAddress"))

    def test_forbidden_tokens_are_each_rejected(self):
        """Every token in the forbidden list is individually rejected.

        Input: the base tshark command with one forbidden token appended at a
        time, OUTSIDE any quotes -- both the raw-matched tokens (backtick,
        '$(', 'Invoke-Expression', 'iex ', 'Start-Process', 'Remove-Item',
        'New-Item', 'Set-Content') and the chain tokens (';', '&&') that are
        only checked outside quotes. File redirection ('>') is tested
        separately below, since it is a regex check, not a plain substring.
        Expected: each variant is rejected (non-None), case-insensitively.
        """
        all_tokens = te._POWERSHELL_FORBIDDEN_TOKENS + te._POWERSHELL_CHAIN_TOKENS
        for token in all_tokens:
            with self.subTest(token=token):
                variant = f"{TSHARK_CMD} {token} something"
                self.assertIsNotNone(te._guard_powershell_command(variant))
                # Case-insensitivity: upper-cased token still rejected.
                self.assertIsNotNone(
                    te._guard_powershell_command(f"{TSHARK_CMD} {token.upper()} something")
                )

    def test_wireshark_filter_operators_inside_quotes_are_allowed(self):
        """Wireshark filter operators in the quoted -Y argument are not shell syntax.

        Input: the exact rejected command from a live run -- a -Y filter using
        '&&' (filter AND) and '!(...)' -- plus filters using '>' and ';' inside
        the quotes.
        Expected: None (no rejection) for all. This was a real regression:
        '&&' was matched as a raw substring and rejected a valid filter, the
        same class as '||', '2>&1' and '2>$null' before it. Matching these
        only outside quotes fixes the whole class, including '>' in
        'frame.len > 100', which would have been the next one to break.
        """
        base = '& "C:/Program Files/Wireshark/tshark.exe" -r "x.pcap"'
        for filt in (
            'wlan.fc.type_subtype in {0 1 2 3 8 10 11 12} && !(wlan.fc.type_subtype==8)',
            'frame.len > 100',
            'wlan.fc.type_subtype >= 0x08 && frame.len < 400',
            'a ; b',
        ):
            with self.subTest(filter=filt):
                self.assertIsNone(
                    te._guard_powershell_command(f'{base} -Y "{filt}" -T fields -e frame.number')
                )

    def test_chain_and_redirect_outside_quotes_are_still_rejected(self):
        """Stripping quotes must not let real shell syntax through.

        Input: ';', '&&' and a '>' redirect placed outside the quoted filter,
        including a redirect whose target filename is itself quoted.
        Expected: each rejected -- the shape checks only ignore what is inside
        quotes, never what is next to it.
        """
        base = '& "C:/Program Files/Wireshark/tshark.exe" -r "x.pcap" -Y "frame.len > 1"'
        for suffix in ('; ipconfig', '&& ipconfig', '> out.txt', '> "out.txt"', '>> "out.txt"'):
            with self.subTest(suffix=suffix):
                self.assertIsNotNone(te._guard_powershell_command(f'{base} {suffix}'))

    def test_subexpression_inside_quotes_is_still_rejected(self):
        """Quoting must not hide '$(' or a backtick, which are live inside quotes.

        Input: a double-quoted -Y filter containing '$(Remove-Item ...)' and one
        containing a backtick escape; also a quoted cmdlet name after '&'.
        Expected: each rejected. A PowerShell double-quoted string expands
        '$(...)', so the raw-matched tokens must stay raw-matched.
        """
        base = '& "C:/Program Files/Wireshark/tshark.exe" -r "x.pcap"'
        self.assertIsNotNone(te._guard_powershell_command(f'{base} -Y "$(Get-Date)"'))
        self.assertIsNotNone(te._guard_powershell_command(f'{base} -Y "a`nb"'))
        self.assertIsNotNone(te._guard_powershell_command('& "Remove-Item" C:/x'))

    def test_unbalanced_quote_fails_closed(self):
        """An unterminated quote cannot be used to hide a chain operator.

        Input: a command with an opening quote that is never closed, followed
        by '&&'.
        Expected: rejected -- an unmatched quote is not stripped, so what
        follows it stays visible to the check.
        """
        self.assertIsNotNone(te._guard_powershell_command(
            '& "C:/Program Files/Wireshark/tshark.exe" -Y "a && b'))

    def test_pipe_to_benign_cmdlet_is_allowed(self):
        """Piping tshark output to limit it is allowed, not rejected.

        Input: a command piping to 'head -80' (self-limiting output size),
        the exact shape a model used that was previously rejected and then
        presumably retried unbounded, causing a large token bill.
        Expected: None (no rejection) -- piping itself is not dangerous; the
        destructive verbs below are still blocked by name regardless of a
        preceding pipe.
        """
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} | head -80"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} | Select-Object -First 80"))

    def test_pipe_to_destructive_cmdlet_is_still_rejected(self):
        """A pipe into a named destructive cmdlet is still caught by the verb.

        Input: a command piping into 'Remove-Item'.
        Expected: a non-None rejection -- caught because 'remove-item' is a
        forbidden token checked against the whole command string, independent
        of whether a pipe precedes it.
        """
        reason = te._guard_powershell_command(f"{TSHARK_CMD} | Remove-Item C:\\")
        self.assertIsNotNone(reason)
        self.assertIn("remove-item", reason.lower())

    def test_double_pipe_logical_or_is_allowed(self):
        """Wireshark's '||' OR operator in a filter is not rejected.

        Input: the association-flow MAC-discovery filter from the tool's own
        schema, which combines four frame-subtype conditions with '||'.
        Expected: None (no rejection) -- this was a real regression once,
        when a plain substring check for '|' also matched inside '||' and
        rejected every multi-condition filter the schema itself recommends;
        pinned here even though piping is no longer blocked at all, since
        '||' must never be mistaken for a forbidden token again.
        """
        cmd = (
            '& "C:\\Program Files\\Wireshark\\tshark.exe" -r "x.pcap" '
            '-Y "wlan.fc.type_subtype == 0x00 || wlan.fc.type_subtype == 0x01 || '
            'wlan.fc.type_subtype == 0x02 || wlan.fc.type_subtype == 0x03" '
            '-T fields -e wlan.sa -e wlan.da -e wlan.bssid'
        )
        self.assertIsNone(te._guard_powershell_command(cmd))

    def test_file_redirection_is_rejected(self):
        """A plain file redirect ('>' or '>>') is still rejected.

        Input: commands ending in '> output.txt' and '>> output.txt'.
        Expected: a non-None rejection naming file redirection, for both.
        """
        for variant in ("tshark -r x.pcap > output.txt", "tshark -r x.pcap >> output.txt"):
            with self.subTest(variant=variant):
                reason = te._guard_powershell_command(variant)
                self.assertIsNotNone(reason)
                self.assertIn("redirection", reason)

    def test_stream_merge_redirect_is_allowed(self):
        """'2>&1' (merge stderr into stdout) is not treated as file redirection.

        Input: the exact idiom from a real rejected command -- tshark piped
        through '2>&1 | head -80' to merge streams before limiting output.
        Expected: None (no rejection). This was a real regression: a plain
        substring check for '>' also matched inside '2>&1' and rejected a
        completely benign, extremely common idiom, right alongside the pipe
        the model was using to self-limit output -- together they forced the
        model to retry unbounded, which is what caused a large token bill.
        """
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 2>&1"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 2>&1 | head -80"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 1>&2"))

    def test_stream_discard_to_null_is_allowed(self):
        """'2>$null' (discard stderr) is not treated as file redirection.

        Input: the exact idiom from a real rejected command -- tshark piped
        through '2>$null | head -80' to suppress stderr noise before limiting
        output. Case-insensitive ('$NULL' too), and the no-digit form ('>$null',
        discarding stdout) is allowed the same way.
        Expected: None (no rejection) for all variants. Same class of
        regression as '2>&1': '$null' is PowerShell's native equivalent of
        Unix '2>/dev/null', never writes a file, and was blocked by the same
        plain substring check for '>'.
        """
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 2>$null"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 2>$null | head -80"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} 2>$NULL"))
        self.assertIsNone(te._guard_powershell_command(f"{TSHARK_CMD} >$null"))


# ======================================================================
# _run_run_powershell
# ======================================================================
class TestRunRunPowershell(unittest.TestCase):
    def setUp(self):
        self.agent = SimpleNamespace(MAX_TOOL_RESULT_CHARS_IN_MESSAGES=16000)
        # The pcap auto-save feature (TestMaybeSaveFilteredPcap below) is a
        # separate concern with its own subprocess.run call; mock it out here
        # so these tests only exercise _run_run_powershell's own dispatch,
        # clipping, and timeout handling -- not the auto-save side effect.
        patcher = patch(f"{MODULE}._maybe_save_filtered_pcap", return_value="")
        self.mock_save = patcher.start()
        self.addCleanup(patcher.stop)

    def test_guard_rejection_short_circuits_before_subprocess(self):
        """A guarded-out command never reaches subprocess.run.

        Input: args={"command": "ipconfig; Remove-Item C:\\"} -- a forbidden
        token (';', 'Remove-Item'), not a missing-tshark rejection (that no
        longer applies -- run_powershell is general-purpose).
        Expected: the guard's rejection message is returned; subprocess.run is
        never called.
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            result = te._run_run_powershell(self.agent, {"command": "ipconfig; Remove-Item C:\\"})

        self.assertIn("Rejected", result)
        run.assert_not_called()

    def test_success_returns_clipped_stdout(self):
        """A successful call returns subprocess stdout, clipped to the agent's limit.

        Input: a valid command; subprocess.run returns stdout longer than the
        agent's MAX_TOOL_RESULT_CHARS_IN_MESSAGES.
        Expected: the returned string is exactly that many characters, taken
        from the start of stdout; subprocess.run is called with the expected
        powershell.exe argv.
        """
        self.agent.MAX_TOOL_RESULT_CHARS_IN_MESSAGES = 10
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="0123456789ABCDEF", stderr="", returncode=0)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertEqual(result, "0123456789")
        run.assert_called_once_with(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TSHARK_CMD],
            capture_output=True, text=True, timeout=120,
        )

    def test_empty_stdout_falls_back_to_stderr(self):
        """When tshark prints nothing to stdout, stderr is returned instead.

        Input: subprocess.run returns stdout="" and a non-empty stderr.
        Expected: stderr is returned.
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(
                stdout="", stderr="tshark: capture file not found", returncode=0)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertEqual(result, "tshark: capture file not found")

    def test_timeout_is_caught_and_reported(self):
        """A subprocess timeout is turned into a message, not an exception.

        Input: subprocess.run raises subprocess.TimeoutExpired.
        Expected: an "ERROR: ... timed out" string is returned; no exception
        propagates out of _run_run_powershell.
        """
        with patch(f"{MODULE}.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(cmd="tshark", timeout=120)):
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertIn("timed out", result)

    def test_missing_max_result_attribute_falls_back_to_default(self):
        """An agent without MAX_TOOL_RESULT_CHARS_IN_MESSAGES still works.

        Input: an agent object with no such attribute at all.
        Expected: no AttributeError; output is returned unclipped (shorter
        than the 16000-char default).
        """
        bare_agent = SimpleNamespace()
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="short output", stderr="", returncode=0)
            result = te._run_run_powershell(bare_agent, {"command": TSHARK_CMD})

        self.assertEqual(result, "short output")

    def test_stdout_and_stderr_are_both_returned_when_both_exist(self):
        """A command that prints rows AND a warning shows the model both.

        Input: stdout with rows and a non-empty stderr, exit code 0.
        Expected: stdout first, then a labeled [stderr] section. Before, the
        result was `stdout or stderr`, so the warning was silently dropped.
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(
                stdout="row 1\nrow 2\n", stderr="warning: truncated capture\n", returncode=0)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertTrue(result.startswith("row 1\nrow 2\n"))
        self.assertIn("[stderr]\nwarning: truncated capture", result)
        self.assertNotIn("[exit code", result)

    def test_nonzero_exit_code_is_reported(self):
        """A failing command tells the model its exit code.

        Input: a non-zero returncode, with error text only on stderr.
        Expected: the stderr text (unlabeled, since stdout is empty) followed by
        "[exit code: 1]". A zero exit code adds nothing (covered above).
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="", stderr="tshark: bad filter", returncode=1)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertTrue(result.startswith("tshark: bad filter"))
        self.assertTrue(result.endswith("[exit code: 1]"))

    def test_exit_code_survives_clipping(self):
        """The exit code is appended after the clip, so long output can't cut it off.

        Input: stdout far longer than the limit, returncode 2.
        Expected: body clipped to the limit, then the exit-code line intact.
        """
        self.agent.MAX_TOOL_RESULT_CHARS_IN_MESSAGES = 10
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="x" * 500, stderr="", returncode=2)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertEqual(result, "x" * 10 + "\n\n[exit code: 2]")

    def test_saved_pcap_path_is_appended_to_the_result(self):
        """When a filtered pcap is saved, its path is appended to the output.

        Input: _maybe_save_filtered_pcap mocked to return a path.
        Expected: the main command's output is followed by a
        "[Filtered capture saved: <path>]" line.
        """
        self.mock_save.return_value = r"C:\temp\run_powershell_pcap_filters\x\filter_1.pcap"
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="frame 1\nframe 2\n", stderr="", returncode=0)
            result = te._run_run_powershell(self.agent, {"command": TSHARK_CMD})

        self.assertTrue(result.startswith("frame 1\nframe 2\n"))
        self.assertIn(
            r"[Filtered capture saved: C:\temp\run_powershell_pcap_filters\x\filter_1.pcap]",
            result,
        )


# ======================================================================
# Filtered-pcap auto-save (docs/workpad/pcap_tshark_tool/)
# ======================================================================
class TestPcapFilterSaveDir(unittest.TestCase):
    def test_same_source_path_yields_the_same_directory(self):
        """The save directory is stable for a given source path.

        Input: the same pcap_path passed twice.
        Expected: identical directory both times (so repeated filters against
        one capture accumulate in one place).
        """
        first = te._pcap_filter_save_dir(r"C:\caps\capture.pcap")
        second = te._pcap_filter_save_dir(r"C:\caps\capture.pcap")
        self.assertEqual(first, second)
        self.addCleanup(shutil.rmtree, first, True)

    def test_directory_is_actually_created(self):
        """The returned directory exists on disk after the call.

        Input: a source path unlikely to collide with a real capture.
        Expected: os.path.isdir() is True for the returned directory.
        """
        out_dir = te._pcap_filter_save_dir(r"C:\caps\unit_test_only_capture.pcap")
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.assertTrue(os.path.isdir(out_dir))


class TestMaybeSaveFilteredPcap(unittest.TestCase):
    def test_non_tshark_command_saves_nothing(self):
        """A non-tshark command never triggers a save attempt.

        Input: "ipconfig /all".
        Expected: "" (nothing saved); subprocess.run is never called.
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            result = te._maybe_save_filtered_pcap("ipconfig /all")

        self.assertEqual(result, "")
        run.assert_not_called()

    def test_tshark_without_a_filter_saves_nothing(self):
        """A tshark command with -r but no -Y (no filter) saves nothing.

        Input: a bare read with no display filter.
        Expected: "" -- only an actual filter is worth saving a subset for;
        subprocess.run is never called.
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            result = te._maybe_save_filtered_pcap(f'& "{te._TSHARK_DEFAULT_EXE}" -r "x.pcap"')

        self.assertEqual(result, "")
        run.assert_not_called()

    def test_filter_triggers_an_independent_save_command(self):
        """A tshark read+filter triggers a second, code-controlled save call.

        Input: TSHARK_CMD (has -r "x.pcap" and -Y "wlan.fc.type == 0").
        Expected: subprocess.run is called with a command built from the
        known default tshark exe and the extracted -r/-Y values plus -w --
        independent of whatever else was in the model's own command (here,
        -T fields is in TSHARK_CMD's... actually TSHARK_CMD has none, but the
        save command must never carry over unrelated flags like -T fields
        from the original). The saved path is returned once the file is
        confirmed to exist (os.path mocked here, not a real file).
        """
        with patch(f"{MODULE}.subprocess.run") as run, \
             patch(f"{MODULE}.os.path.isfile", return_value=True), \
             patch(f"{MODULE}.os.path.getsize", return_value=108):
            result = te._maybe_save_filtered_pcap(TSHARK_CMD)

        self.assertTrue(result.endswith(".pcap"))
        save_argv = run.call_args.args[0]
        save_cmd = save_argv[-1]
        self.assertEqual(save_argv[0], "powershell.exe")
        self.assertIn(te._TSHARK_DEFAULT_EXE, save_cmd)
        self.assertIn('-r "x.pcap"', save_cmd)
        self.assertIn('-Y "wlan.fc.type == 0"', save_cmd)
        self.assertIn("-w ", save_cmd)
        self.assertNotIn("-T fields", save_cmd)

    def test_save_subprocess_failure_is_swallowed(self):
        """A save-side failure never raises or breaks the main tool call.

        Input: subprocess.run (for the save attempt) raises an exception.
        Expected: "" is returned, not an exception.
        """
        with patch(f"{MODULE}.subprocess.run", side_effect=OSError("disk full")):
            result = te._maybe_save_filtered_pcap(TSHARK_CMD)

        self.assertEqual(result, "")

    def test_no_file_actually_written_returns_empty(self):
        """If the save command runs but no file appears on disk, "" is returned.

        Input: subprocess.run succeeds (mocked), with no os.path mocking --
        the real filesystem is checked against a path that was never created.
        Expected: "" (never a fabricated path).
        """
        with patch(f"{MODULE}.subprocess.run") as run:
            run.return_value = SimpleNamespace(stdout="", stderr="")
            result = te._maybe_save_filtered_pcap(TSHARK_CMD)

        self.assertEqual(result, "")


# ======================================================================
# Cross-profile gating (docs/workpad/pcap_tshark_tool/02_profile_gating.md)
# ======================================================================
class TestProfileGating(unittest.TestCase):
    def test_generic_profile_offers_run_powershell(self):
        """GENERIC_AGENT_POLICY leaves run_powershell enabled.

        Input: GENERIC_AGENT_POLICY.
        Expected: "run_powershell" is among the tool names _build_tools()
        offers.
        """
        self.assertIn("run_powershell", _tool_names_for(GENERIC_AGENT_POLICY))

    def test_other_profiles_withhold_run_powershell(self):
        """wifi/nw/bt/linux all disable run_powershell for the staged rollout.

        Input: WIFI_AGENT_POLICY, NW_AGENT_POLICY, BT_AGENT_POLICY,
        LINUX_AGENT_POLICY.
        Expected: "run_powershell" is absent from each one's _build_tools()
        output.
        """
        for policy in (WIFI_AGENT_POLICY, NW_AGENT_POLICY, BT_AGENT_POLICY, LINUX_AGENT_POLICY):
            with self.subTest(profile=policy.profile):
                self.assertNotIn("run_powershell", _tool_names_for(policy))


if __name__ == "__main__":
    unittest.main()
