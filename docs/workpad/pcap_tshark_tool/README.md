# Workpad: a `run_powershell` tool so the generic chatbot can parse .pcap/.pcapng captures with tshark

Status: open. Proposed on 2026-12-01. Progress is tracked in [PROGRESS.md](PROGRESS.md). Each
sub-task below is developed and validated on its own before dependents start.

Parent: none.

## Task (from the owner)

The owner has a Claude-Code-style skill at
`C:\Users\kjfang\Downloads\codes\skills\.github\pcapParsing\SKILL.md` that parses 802.11 `.pcap`
captures with `tshark` (Wireshark CLI) via PowerShell, and wants that capability reachable from
this repo's own log chatbot. After design discussion, the agreed shape is: a generic
`run_powershell(command)` tool that the chatbot's LLM can call, with the model composing the
actual PowerShell/tshark command line itself (following reference docs embedded in the tool's own
schema) — enabled first for the `generic_chatbot` profile only, as the lowest-stakes surface to
prove the tool out before enabling it on `wifi`/`nw`/`bt`/`linux`.

## Background

- The skill file itself is written for an agentic coding tool (Claude Code): prose telling an
  agent "here is how to invoke `tshark.exe` yourself." This codebase's chatbot cannot read or act
  on that file — it is an OpenAI-style function-calling agent that can only call Python functions
  explicitly registered as tools.
- `services/chatbot/engine/tool_execution.py` holds the tool registry: a `TOOLS` tuple of
  `Tool(name, run, schema)` entries (dataclass at lines 275-281, tuple at lines 284-295), shared by
  every chatbot blueprint (`log_chatbot`/wifi, `bt_chatbot`, `linux_chatbot`, `generic_chatbot`,
  `nw_analysis`) through the one composed `WifiLogAgentSystem` class
  (`services/chatbot/engine/system.py:477-483`, built from `ToolExecutionMixin` and sibling
  mixins). Dispatch goes through `_invoke_tool()` (`tool_execution.py:441-458`); the menu offered
  to the LLM is built by `_build_tools()` (`tool_execution.py:786-794`).
- Per-profile gating is `AgentCapabilityPolicy.disabled_tools`
  (`services/chatbot/engine/system.py:144-234`): an opt-out frozenset, not an opt-in list, so a
  newly registered tool is enabled for every profile by default unless a policy explicitly
  disables it. The only two tools disabled today are `lookup_assert_code` and
  `softAP_supported_channel` — both Wi-Fi/firmware-specific, disabled for `bt`/`linux`/`generic`
  (see the reasoning comment at `system.py:225-229`).
- Every policy's `disabled_tools` is checked against the real registry at import time:
  `validate_disabled_tools()` (`tool_execution.py:301-314`) is called once per policy in a loop at
  `system.py:473-474`, and `_validate_registry()` (`tool_execution.py:325-345`) separately asserts
  that every schema's advertised `function.name` matches its own `Tool` entry's key. A typo in
  either place fails the whole app's import, not just the new tool.
- Tool-result size discipline already exists and should be reused rather than reinvented:
  `MAX_TOOL_RESULT_CHARS_IN_MESSAGES = 16000` (`system.py:514`) and `_clip_for_prompt()`
  (`services/chatbot/engine/log_scope.py:933`).
- No tool in the registry today shells out to an external process; this is the first one. No test
  file imports `tool_execution.py` directly either — every existing test is blueprint-level
  (`unit_tests/test_*_blueprint.py`), and none of them (including the already-existing
  `unit_tests/test_generic_chatbot_blueprint.py`, 24 tests) exercises `_build_tools()` or
  `disabled_tools` at all (confirmed by searching `unit_tests/` for both names — no hits).

## Cause / Goal

1. Give the chatbot's LLM an actual way to run `tshark` against a capture file — a registered
   `run_powershell` tool — instead of a markdown skill file no part of this codebase reads.
2. Ship it gated to `generic_chatbot` only at first: `wifi`, `nw`, `bt`, and `linux` all get it
   disabled from day one via their policies, to be flipped on profile-by-profile later once it's
   proven out on the lowest-stakes profile.
3. Be explicit about the tradeoff in the chosen design: the model composes the actual PowerShell
   command line itself (from reference docs embedded in the tool's schema `description`, the same
   way `lookup_assert_code`'s schema already embeds a full decoding reference at
   `tool_execution.py:58-90`), rather than picking a named recipe with typed parameters that Python
   renders into an argv list. A code-level allowlist/guard function is defense-in-depth against
   careless or adversarial commands (e.g. a hostile string embedded in the very log/pcap being
   analyzed) — it is not a sandbox, and the workpad must not let that distinction blur during
   implementation.

## Recommendation

Build bottom-up, in the order each piece becomes checkable:

1. **Tool core** — schema, guard, runner, and registry entry in `tool_execution.py`. Nothing else
   can exist yet (a policy cannot reference a tool name the registry doesn't have, or
   `validate_disabled_tools` raises at import).
2. **Profile gating** — the five `disabled_tools` edits in `system.py`, which depend on the tool
   name already being a valid registry key.
3. **Unit tests** — last, as the validation gate for both of the above, since nothing today tests
   `tool_execution.py` directly or tests `_build_tools()`/`disabled_tools` at any layer.

This mirrors the order the `generic_log_chatbot` workpad used (engine code, then wiring, then
tests as the closing gate) — see `docs/workpad/finished/generic_log_chatbot/README.md` for that
precedent in this same engine.

## Workflow

Current state — no tool in the registry can execute anything external, and every registered tool
is available to every profile by default:

```mermaid
flowchart LR
    llm["Chatbot LLM<br/>(any profile)"] -->|function-calling| TOOLS["TOOLS registry<br/>tool_execution.py"]
    TOOLS --> fetch["fetch_filtered_logs"]
    TOOLS --> assert["lookup_assert_code<br/>(disabled: bt/linux/generic)"]
    TOOLS --> softap["softAP_supported_channel<br/>(disabled: bt/linux/generic)"]
    TOOLS --> submit["submit_final_report"]
```

Target state and sub-task order:

```mermaid
flowchart TD
    subgraph "01 Tool core"
        T1["_schema_run_powershell<br/>(embeds tshark filter/command reference)"]
        T2["_guard_powershell_command<br/>(allowlist: must invoke tshark.exe,<br/>reject chaining/redirection tokens)"]
        T3["_run_run_powershell<br/>(subprocess.run powershell.exe -Command,<br/>clipped output)"]
        T4["Tool('run_powershell', ...) added to TOOLS"]
    end
    01 --> 02
    subgraph "02 Profile gating"
        P1["WIFI/NW/BT/LINUX_AGENT_POLICY:<br/>disabled_tools += run_powershell"]
        P2["GENERIC_AGENT_POLICY: unchanged<br/>(run_powershell stays enabled)"]
    end
    01 --> 03
    02 --> 03
    subgraph "03 Unit tests"
        U1["test_tool_execution.py (new):<br/>guard cases, dispatch, registry self-check"]
        U2["test_generic_chatbot_blueprint.py:<br/>tool present for generic, absent for wifi"]
    end
```

## Sub-tasks

| # | Sub-task | Workpad |
|---|---|---|
| 01 | Tool core: schema, guard, runner, registration | [01_tool_core.md](01_tool_core.md) |
| 02 | Profile gating across the five capability policies | [02_profile_gating.md](02_profile_gating.md) |
| 03 | Unit tests for the guard, dispatch, and profile gating | [03_unit_tests.md](03_unit_tests.md) |

## Known issues (deferred — not yet planned)

- **Raw driver-log pre-scan runs unconditionally, even in pure air-sniffer mode, and is noise on a
  `.pcap`.** Regardless of what the active system prompt says, `conversation.py`'s `chat()`
  unconditionally calls `_ensure_raw_log_cache()` and runs the Segment1/Segment2 driver-log
  pre-scan against `current_log_path` as text, on every first turn
  (`services/chatbot/engine/conversation.py:515-544`). When `current_log_path` is a binary `.pcap`,
  that read decodes garbage (`errors="replace"`), so the UI shows "📂 Reading raw log…" /
  "🔍 Pre-Analysis Scan Complete" steps that are meaningless here. The pure air-sniffer prompt
  (see the chat discussion that produced it) never asks the model to use that output — `fetch_filtered_logs`
  and the Segment1/Segment2 scan are driver-log concepts the air-sniffer persona ignores entirely —
  so today this is **cosmetic noise, not a correctness bug**: it doesn't feed bad evidence to the
  model, it just confuses whoever is watching the step stream. Deferred because a real fix needs a
  decision first: skip the pre-scan based on file extension/content sniffing, gate it on a
  capability flag (mirroring how `AgentCapabilityPolicy` already gates other per-profile behavior),
  or something else — not decided yet, discuss before planning a sub-task for it.

## Rules

- The guard function is defense-in-depth, not a sandbox — do not let implementation, comments, or
  tests imply it is a security boundary. A determined adversarial prompt has more ways to smuggle
  intent through PowerShell than any token blocklist enumerates; this was raised explicitly in
  design discussion and the owner chose this tradeoff deliberately (over a narrower
  recipe-plus-typed-params tool that would have given a real guarantee).
- `pcap_path` is always explicit, supplied inside the `command` string itself — no sibling-file
  auto-discovery (the codebase already has a working pattern for that,
  `utils/event_log_utils.find_event_log_for_log`, for `.evtx` files, but it was deliberately not
  reused here per the owner's decision).
- `AgentCapabilityPolicy` instances (`system.py:144`) are frozen dataclasses — the five
  `disabled_tools` edits in sub-task 02 are literal-value edits to the five existing module-level
  instances, never a mutation path or a new policy instance.
- Every edit in sub-tasks 01-02 is additive only: no existing tool's schema/runner, no existing
  policy's other fields, and no existing test's behavior should change as a side effect.
- Sub-task 03 is genuinely new ground, not an extension of an existing convention: no test file
  touches `tool_execution.py` today, and nothing tests `_build_tools()`/`disabled_tools` at any
  layer. Decide at implementation time whether the cross-profile "tool present for generic, absent
  for wifi" assertion reads better in the new `test_tool_execution.py` or as an addition to
  `test_generic_chatbot_blueprint.py` — either location is acceptable as long as the assertion
  exists.
- Do not expand `disabled_tools` rollout to `wifi`/`nw`/`bt`/`linux` as part of this workpad —
  enabling it beyond `generic_chatbot` is explicitly out of scope, left for a later one-line
  policy edit once this is proven out.
