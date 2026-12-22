# Sub-task 01: Tool core — schema, guard, runner, and registration

Status: open. Folder: [README.md](README.md). Progress: [PROGRESS.md](PROGRESS.md).
Depends on: none.

## Goal

Today the `TOOLS` registry in `services/chatbot/engine/tool_execution.py` has no tool capable of
invoking an external process — every entry either reads from the already-loaded log text
(`fetch_filtered_logs`, `query_log_detail`), looks up a static table (`lookup_assert_code`), runs a
self-contained Python routine over the raw log (`softAP_supported_channel`), or is the terminal
`submit_final_report`. Add `run_powershell`: a tool that runs one PowerShell command line invoking
`tshark.exe` and returns its stdout as the tool result.

## Where

- `services/chatbot/engine/tool_execution.py`:
  - Add `import subprocess` near the top of the file (not currently imported there).
  - Add `_schema_run_powershell(agent) -> dict`, placed near `_schema_softap_supported_channel`
    (~line 93). Shape it the way `_schema_lookup_assert_code` (lines 58-90) already embeds a full
    reference doc in its `description` rather than relying on separate prose elsewhere — this
    schema's `description` should contain:
    - The constraint that the command must invoke `"C:\Program Files\Wireshark\tshark.exe"` and
      nothing else: no other executable, no chained commands, no redirection to files (stdout is
      captured and returned directly, so the skill's original `> output.txt` pattern must not
      appear here).
    - A condensed version of the frame-type/filter table from
      `C:\Users\kjfang\Downloads\codes\skills\.github\pcapParsing\SKILL.md` (management/control/
      data frame filters, the named subtype filters for beacon/auth/deauth/disassoc, BSSID/STA
      filters).
    - One or two example command lines (e.g. a `-V` verbose decode and a `-T fields` tabular
      extraction), each showing `<pcap_path>` as a placeholder the model fills in — since
      `pcap_path` is not a separate schema parameter (see the workpad's Rules: always explicit,
      embedded in the command string itself).
    - A single required parameter: `command` (string).
  - Add `_guard_powershell_command(command: str) -> Optional[str]` — the defense-in-depth allowlist
    described in the workpad's Rules section. Returns `None` when the command is acceptable, or a
    rejection message when not. Checks (case-insensitive except where noted):
    - The command must reference `tshark.exe` somewhere, or it is rejected outright.
    - The command must not contain any of: `;`, `|`, `&&`, `` ` ``, `$(`, `invoke-expression`,
      `iex ` (with trailing space, to avoid flagging the substring inside another word),
      `start-process`, `remove-item`, `new-item`, `set-content`, `>` (output redirection).
    - Return value is phrased for the model to read as a tool result and correct from, the same
      convention `validate_tool_args` already uses for its messages (`tool_execution.py:362-404`)
      — e.g. `"Rejected: command must invoke tshark.exe and nothing else."` /
      `"Rejected: command contains disallowed token ';'."`
  - Add `_run_run_powershell(agent, args: dict) -> str`:
    - Read `command = args.get("command", "")`.
    - Call `_guard_powershell_command(command)`; if it returns a non-`None` reason, return that
      reason immediately without invoking `subprocess`.
    - Otherwise: `subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
      command], capture_output=True, text=True, timeout=120)`.
    - Catch `subprocess.TimeoutExpired` and return `"ERROR: tshark command timed out after
      120s."` rather than letting the exception propagate.
    - On success, return `(proc.stdout or proc.stderr)`, clipped to
      `agent.MAX_TOOL_RESULT_CHARS_IN_MESSAGES` (the same cap `_handle_fetch_tool_call` applies at
      `tool_execution.py:583-586` via `_clip_for_prompt`, `log_scope.py:933`) — a `-V` verbose
      decode of a large capture can be very large.
  - Add `Tool("run_powershell", _run_run_powershell, _schema_run_powershell),` to the `TOOLS` tuple
    (`tool_execution.py:284-295`).

## Steps

1. Add `import subprocess`.
2. Write `_guard_powershell_command`.
3. Write `_schema_run_powershell`.
4. Write `_run_run_powershell`.
5. Register the new `Tool` entry in `TOOLS`.

## Validate

No existing test file imports `tool_execution.py` directly yet (sub-task 03 adds one). For this
sub-task, validate manually:

- `python -c "from services.chatbot.engine import tool_execution as t; print(t.TOOLS_BY_NAME['run_powershell'])"`
  succeeds — proves `_validate_registry()` accepted the new entry at import time (a mismatch
  between the `Tool(...)` key and the schema's advertised `function.name` raises `RuntimeError`
  here instead).
- `python -c "from services.chatbot.engine.tool_execution import _guard_powershell_command as g; print(g(r'& \"C:\Program Files\Wireshark\tshark.exe\" -r x.pcap -Y \"wlan.fc.type == 0\"')); print(g(r'tshark.exe -r x.pcap; Remove-Item C:\'))"`
  — first call prints `None` (command accepted), second prints a rejection string.
- Manually run the exact `_run_run_powershell` code path once against a real `.pcap`/`.pcapng` file
  with `tshark.exe` installed at the default path, and confirm its stdout comes back as the
  function's return value.

## Done when

The three checks above pass, and `python -c "import services.chatbot.engine.system"` still
imports cleanly. (No policy references `"run_powershell"` in `disabled_tools` yet — that's
sub-task 02 — so nothing can regress at this point; a clean import only confirms this sub-task's
own changes didn't break anything upstream.)
