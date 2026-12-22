# Sub-task 03: Unit tests for the guard, dispatch, and profile gating

Status: open. Folder: [README.md](README.md). Progress: [PROGRESS.md](PROGRESS.md).
Depends on: 01, 02.

## Goal

Add real automated coverage for everything sub-tasks 01-02 introduced. This is genuinely new
ground: no existing test file imports `services/chatbot/engine/tool_execution.py` directly, and
nothing in `unit_tests/` tests `_build_tools()` or `disabled_tools` at any layer today (confirmed
by searching `unit_tests/` for both names — no hits, including in the existing 24-test
`unit_tests/test_generic_chatbot_blueprint.py`).

## Where

- New file `unit_tests/test_tool_execution.py` — direct unit tests, since the guard and dispatch
  logic are pure functions that don't need a Flask app or blueprint around them:
  - `_guard_powershell_command`: one passing case (a plain tshark invocation with a `-Y` filter),
    and one rejection case per forbidden token (`;`, `|`, `&&`, backtick, `$(`,
    `invoke-expression`, `iex `, `start-process`, `remove-item`, `new-item`, `set-content`, `>`),
    plus a case where `tshark.exe` never appears in the command at all (also rejected).
  - `_run_run_powershell`: patch `subprocess.run` (never actually spawn `powershell.exe` in this
    suite) to verify:
    - a guard rejection short-circuits before `subprocess.run` is called at all,
    - a success path returns the (clipped) stdout,
    - a `subprocess.TimeoutExpired` raised by the patched call is caught and turned into the
      `"ERROR: tshark command timed out after 120s."` message rather than propagating,
    - output longer than `MAX_TOOL_RESULT_CHARS_IN_MESSAGES` is clipped.
  - Registry self-check: `TOOLS_BY_NAME["run_powershell"]` exists, and its schema's advertised
    `function.name` equals `"run_powershell"` — this mirrors what `_validate_registry()` already
    asserts at import time (`tool_execution.py:325-345`), but as an explicit test rather than
    relying solely on "the app still imports" to catch a regression.
- `unit_tests/test_generic_chatbot_blueprint.py` (or `test_tool_execution.py` — decide whichever
  reads better once writing it; either location is acceptable) — the cross-profile assertion that
  `"run_powershell"` appears in `_build_tools()`'s output for a `generic`-profile agent and does
  not for a `wifi`-profile agent. This is really testing `GENERIC_AGENT_POLICY` /
  `WIFI_AGENT_POLICY` wiring from sub-task 02, not the tool's own logic, which is why it may belong
  with the blueprint-level profile tests instead of the tool-level file.

## Steps

1. Write `unit_tests/test_tool_execution.py` covering the guard and dispatch cases above.
2. Add the registry self-check test to the same file.
3. Add the cross-profile `_build_tools()` assertion, in whichever of the two files above turns out
   to be the cheaper fit given existing fixtures.

## Validate

- `python -m unittest unit_tests.test_tool_execution -v` — all new tests pass.
- `python -m unittest discover -s unit_tests` (full suite) — no regression. If any failure
  surfaces, confirm whether it is pre-existing and unrelated (the same way the
  `generic_log_chatbot` workpad's `PROGRESS.md` documented one known-unrelated pre-existing
  failure it ran into) before treating it as caused by this work.

## Done when

Both commands above pass (or any failure is confirmed pre-existing/unrelated, documented the same
way), and the `PROGRESS.md` row for 03 is updated.
