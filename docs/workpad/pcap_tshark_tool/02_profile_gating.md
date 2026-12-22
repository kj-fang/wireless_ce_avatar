# Sub-task 02: Profile gating across the five capability policies

Status: open. Folder: [README.md](README.md). Progress: [PROGRESS.md](PROGRESS.md).
Depends on: 01.

## Goal

`disabled_tools` is an opt-out frozenset, not an opt-in list (`system.py:154`), so once
`run_powershell` exists in the registry it is enabled for every profile by default. Per the
owner's staged-rollout decision, it must ship disabled for `wifi`, `nw`, `bt`, and `linux`, and
enabled only for `generic` — the opposite of leaving it to default-enable everywhere.

## Where

All five edits are in `services/chatbot/engine/system.py`:

- `WIFI_AGENT_POLICY = AgentCapabilityPolicy()` (line 188) — today has no `disabled_tools` at all
  (relies on the dataclass default, an empty frozenset). Change to
  `AgentCapabilityPolicy(disabled_tools=frozenset({"run_powershell"}))`.
- `NW_AGENT_POLICY` (lines 189-207), `disabled_tools=frozenset({"softAP_supported_channel"})`
  (line 191) → `frozenset({"softAP_supported_channel", "run_powershell"})`.
- `BT_AGENT_POLICY` (lines 208-215), `disabled_tools=frozenset({"lookup_assert_code",
  "softAP_supported_channel"})` (line 210) → add `"run_powershell"` to the set.
- `LINUX_AGENT_POLICY` (lines 220-224), `disabled_tools=frozenset({"lookup_assert_code",
  "softAP_supported_channel"})` (line 222) → add `"run_powershell"` to the set.
- `GENERIC_AGENT_POLICY` (lines 230-234), `disabled_tools=frozenset({"lookup_assert_code",
  "softAP_supported_channel"})` (line 232) — **leave unchanged**. This is the one profile where
  `run_powershell` stays enabled.

Add a short comment next to each of the four edited `disabled_tools` lines explaining *why* it's
listed here — e.g. `# run_powershell: staged rollout, generic_chatbot exercises it first (see
docs/workpad/pcap_tshark_tool/)` — so a later reader doesn't mistake a temporary rollout gate for
a permanent "this subsystem doesn't apply here" exclusion like the existing
`lookup_assert_code`/`softAP_supported_channel` entries.

## Steps

1. Edit `WIFI_AGENT_POLICY`'s `disabled_tools`.
2. Edit `NW_AGENT_POLICY`'s `disabled_tools`.
3. Edit `BT_AGENT_POLICY`'s `disabled_tools`.
4. Edit `LINUX_AGENT_POLICY`'s `disabled_tools`.
5. Confirm `GENERIC_AGENT_POLICY`'s `disabled_tools` is untouched.
6. Add the rollout-reason comment next to each of the four edited lines.

## Validate

- `python -c "from services.chatbot.engine.system import WIFI_AGENT_POLICY, NW_AGENT_POLICY, BT_AGENT_POLICY, LINUX_AGENT_POLICY, GENERIC_AGENT_POLICY as G; assert 'run_powershell' not in G.disabled_tools; assert all('run_powershell' in p.disabled_tools for p in (WIFI_AGENT_POLICY, NW_AGENT_POLICY, BT_AGENT_POLICY, LINUX_AGENT_POLICY)); print('ok')"`
  prints `ok`.
- `python -c "import services.chatbot.engine.system"` still imports cleanly — the module's own
  import-time loop (`system.py:473-474`) calls `validate_disabled_tools()` for every policy and
  raises `RuntimeError` if any `disabled_tools` entry doesn't match a real registry key, so this
  import succeeding is itself a meaningful check that nothing was mistyped.

## Done when

Both checks above pass, and a diff review shows only the `disabled_tools` literals and their
accompanying comments changed — no other field on any of the five policies, and no new policy
instance.
