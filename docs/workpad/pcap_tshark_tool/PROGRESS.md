# Progress: pcap tshark tool (generic chatbot `run_powershell`)

Parent: [README.md](README.md).

| # | Sub-task | Workpad | Depends on | Status | Validated | Commit | Notes |
|---|---|---|---|---|---|---|---|
| 01 | Tool core: schema, guard, runner, registration | [01_tool_core.md](01_tool_core.md) | — | done | yes | — | `run_powershell` added to `tool_execution.py` (`_schema_run_powershell`, `_guard_powershell_command`, `_run_run_powershell`, `TOOLS` entry). Real end-to-end smoke test (not just mocked): `tshark.exe --version` through the actual `_run_run_powershell` → `subprocess.run(["powershell.exe", ...])` path returned real tshark output (`TShark (Wireshark) 4.6.4`) — confirms the whole pipeline, not only the guard logic. |
| 02 | Profile gating across the five capability policies | [02_profile_gating.md](02_profile_gating.md) | 01 | done | yes | — | `WIFI_AGENT_POLICY`/`NW_AGENT_POLICY`/`BT_AGENT_POLICY`/`LINUX_AGENT_POLICY` all gained `"run_powershell"` in `disabled_tools` (with a rollout-reason comment each); `GENERIC_AGENT_POLICY` left untouched. |
| 03 | Unit tests for the guard, dispatch, and profile gating | [03_unit_tests.md](03_unit_tests.md) | 01, 02 | done | yes | — | New `unit_tests/test_tool_execution.py`, 13 tests (registry self-check, schema shape, guard cases incl. every forbidden token, dispatch incl. timeout/clipping/stderr-fallback, cross-profile `_build_tools()` gating). Cross-profile check landed in the new file, not `test_generic_chatbot_blueprint.py` — it needed real `AgentCapabilityPolicy` instances and `ToolExecutionMixin._build_tools`, which the blueprint test's `MagicMock` agents don't carry. |

Next: all three sub-tasks are done. The owner is trying this out live in the generic chatbot before
deciding whether to close out this workpad (move to `docs/workpad/finished/`) or extend the staged
rollout to another profile.

## Log

- 2026-12-01: Workpad created after a multi-turn design discussion covering: why the
  `pcapParsing` Claude-Code skill can't be used as-is by this repo's own chatbot; the chatbot's
  actual extensibility point (`services/chatbot/engine/tool_execution.py`'s `TOOLS` registry,
  gated per profile by `AgentCapabilityPolicy.disabled_tools` in
  `services/chatbot/engine/system.py`); the choice of a generic `run_powershell(command)` tool
  (the model composes the PowerShell line itself) over a narrower recipe-plus-typed-params design,
  made with the security tradeoff stated explicitly; always-explicit `pcap_path` (no sibling-file
  auto-discovery); and a staged rollout enabled only for `generic_chatbot` first. Seeded by reading
  `services/chatbot/engine/tool_execution.py` and `system.py` in full, `utils/event_log_utils.py`
  (the auto-discovery pattern deliberately not reused), `services/etl_parser/bt_parser.py` and
  other existing `subprocess`-based external-tool call sites, the `pcapParsing/SKILL.md` reference
  doc, and the prior `docs/workpad/finished/generic_log_chatbot/` workpad as the structural and
  stylistic precedent for this one.
- 2026-12-01: All three sub-tasks implemented and validated in one session.
  - Sub-task 01: added `import subprocess`, `_schema_run_powershell`, `_guard_powershell_command`,
    `_run_run_powershell`, and the `Tool("run_powershell", ...)` registry entry to
    `services/chatbot/engine/tool_execution.py`.
  - Sub-task 02: added `"run_powershell"` to `disabled_tools` on `WIFI_AGENT_POLICY`,
    `NW_AGENT_POLICY`, `BT_AGENT_POLICY`, `LINUX_AGENT_POLICY` in
    `services/chatbot/engine/system.py`, each with a rollout-reason comment; `GENERIC_AGENT_POLICY`
    left unchanged.
  - Sub-task 03: added `unit_tests/test_tool_execution.py` (13 tests, all pass).
  - Validation: `python -m unittest unit_tests.test_tool_execution -v` — 13/13 pass. Full suite
    (`python -m unittest discover -s unit_tests`) — 717 tests, 8 failures + 57 errors, identical in
    count and in exact test names to a baseline run with this workpad's two edited files stashed out
    (confirmed via `git stash push` on just `system.py`/`tool_execution.py`, re-running, and diffing
    the sorted ERROR/FAIL lines byte-for-byte: 65 lines, zero differences). All 65 are pre-existing
    and unrelated: `test_nw_analysis_blueprint` (57 errors) fails in `setUp()` on
    `AttributeError: ... does not have the attribute 'find_event_log_for_log'` (a stale import
    expectation unrelated to this change); `test_log_chatbot_blueprint`'s structure test fails
    because the blueprint already has routes (`/preview_log_chunk`, `/preview_log`, `/echo_chat`,
    `/default_tat_filter`, `/explain_snippet`) the test's `ALL_RULES` set predates; `test_case_info_service`
    (6 failures) is Selenium-related and was already modified/untracked before this session started
    (see this repo's git status at session start); `test_main_blueprint.TestIndex
    .test_get_renders_case_form` is the same pre-existing `dashboard_now`-kwarg failure the
    `generic_log_chatbot` workpad already documented.
  - Real (non-mocked) smoke test: with `tshark.exe` confirmed present at the default path, called
    `_run_run_powershell` directly with `& "C:\Program Files\Wireshark\tshark.exe" --version` — the
    guard passed (`None`) and the real subprocess call returned actual tshark output
    (`TShark (Wireshark) 4.6.4`). No `.pcap` file was available to test a real filtered capture read,
    so that part of sub-task 01's Validate section (a real `.pcap`/`.pcapng` filter pass) is still
    outstanding — worth doing once a sample capture is on hand.
  - Environment note (same issue the `generic_log_chatbot` workpad hit): the repo's own `.venv` is
    Python 3.14 and is missing `selenium` (and likely other) dependencies, causing 15
    blueprint-test modules to fail to import outright; all validation above used the system
    Python 3.10 install instead (`C:\Users\kjfang\AppData\Local\Programs\Python\Python310\python.exe`),
    with `PYTHONIOENCODING=utf-8` set (a pre-existing cp1252 console-encoding issue, same as
    documented there).
  - Branch note: this session found the repo on `main` (not `feat/sleepstudy-driver-cli`, which is
    what this conversation's initial git-status snapshot named) with no commits made by this
    session. All of this workpad's changes remain uncommitted in the working tree; the owner should
    branch before committing, per this repo's own convention of not committing feature work directly
    to `main`.
- 2026-12-03: Two follow-up fixes from live trial feedback, both out of this workpad's original
  three-sub-task scope but logged here rather than a new workpad, since they're small and directly
  caused by trying the tool out.
  1. **Path-hallucination bug.** The model called `run_powershell` with a fabricated path
     (`C:\Captures\capture.pcap`) instead of the file actually loaded via the web UI. Root cause:
     `_background_context_section()` (`services/chatbot/engine/conversation.py`) never included
     `current_log_path` -- every other tool (`fetch_filtered_logs`, `query_log_detail`, etc.) reads
     `self.current_log_path` internally in Python and never asks the model to name it, so
     `run_powershell` is the first tool whose free-form `command` argument requires the model to
     know a real path at all. This is shared engine code with no per-profile override, so the gap
     was universal across all five profiles (`wifi`/`bt`/`nw`/`linux`/`generic`), just invisible
     everywhere else because no other enabled tool takes a path argument. Fix: `current_log_path` is
     now included in the `BACKGROUND CONTEXT` block unconditionally (previously gated behind
     `issue_context` being non-empty, which left it off entirely for a no-case standalone session).
     `run_powershell`'s schema description now also points the model at that block by name ("use
     that exact path; never invent or guess a file path"). Considered and rejected a stronger
     code-level fix (have the code overwrite whatever path the model wrote, the same way
     `fetch_filtered_logs` owns the path outright) -- rejected because `run_powershell` was being
     widened (see next item) to run commands that have nothing to do with the loaded file at all, so
     unconditionally rewriting a `-r`-style argument would corrupt unrelated commands.
  2. **Widened scope: general-purpose, not tshark-only.** The owner wants `run_powershell` usable
     for diagnostics unrelated to pcap analysis (e.g. an IP-configuration lookup). `_guard_powershell_command`
     previously hard-rejected any command that didn't mention `tshark.exe`; that check is removed --
     the guard now only polices shape (chaining/redirection/destructive cmdlets via
     `_POWERSHELL_FORBIDDEN_TOKENS`), never which executable. `_schema_run_powershell`'s description
     and the `command` parameter's description were reworded from tshark-only to general-purpose
     (tshark instructions kept, now framed as "most common case" rather than the only case). The
     generic timeout message was also de-tshark-ified ("ERROR: command timed out after 120s.").
  - New test coverage: `unit_tests/test_tool_execution.py` updated (`test_command_missing_tshark_is_rejected`
    replaced with `test_non_tshark_command_is_allowed`; the guard-rejection dispatch test switched
    from a "missing tshark" example to an actual forbidden-token example, since missing-tshark no
    longer rejects). New `unit_tests/test_conversation_engine.py` (4 tests) -- the first direct test
    file for `conversation.py`, covering `_background_context_section()`'s new unconditional
    `current_log_path` inclusion alongside its existing `issue_context` behavior.
  - Validation: `python -m unittest unit_tests.test_tool_execution unit_tests.test_conversation_engine -v`
    -- 17/17 pass (13 + 4 new). Full suite: 721 tests, same 8 failures/57 errors as before, confirmed
    byte-for-byte identical failing-test set via the same stash-and-diff method as the first
    validation pass. Real (non-mocked) smoke test: `ipconfig` run through the actual
    `_run_run_powershell` → `subprocess.run(["powershell.exe", ...])` path returned real adapter
    output; a chained command (`ipconfig; Remove-Item C:\`) was still rejected; and
    `ConversationMixin._background_context_section()` with no `issue_context` and
    `current_log_path=r"C:\Captures\real_capture.pcap"` produced a `BACKGROUND CONTEXT` block naming
    that exact file.
- 2026-12-03: Logged a known issue, deferred (no fix planned yet, owner wants to discuss first): the
  Segment1/Segment2 driver-log pre-scan in `conversation.py`'s `chat()` runs unconditionally against
  `current_log_path` as text on every first turn, even under the pure air-sniffer prompt, which
  never uses that output. On a binary `.pcap` this decodes garbage and produces confusing "Reading
  raw log…" / "Pre-Analysis Scan Complete" UI noise -- cosmetic, not a correctness bug, since nothing
  in the air-sniffer flow consumes that output. See README.md's "Known issues (deferred)" section
  for the detail; no sub-task opened yet pending that discussion.
- 2026-12-03: Fixed a real guard bug found via a live rejection ("Rejected: command contains
  disallowed token '|'") on a command that was actually correct. `_guard_powershell_command`'s
  forbidden-token check did a plain substring scan for `|` to block PowerShell's pipeline operator,
  but Wireshark's own display-filter OR operator is `||` -- exactly what `run_powershell`'s own
  schema documents and recommends for every multi-condition filter (the association/reassociation
  MAC-discovery recipe alone has three `||`s). A substring check for `|` also matches inside `||`,
  so the guard was rejecting every multi-condition filter the schema itself told the model to write.
  Fix: `|` removed from the plain `_POWERSHELL_FORBIDDEN_TOKENS` list; a new regex
  (`_SINGLE_PIPE_RE = re.compile(r'(?<!\|)\|(?!\|)')`) checks specifically for a pipe that is NOT
  immediately adjacent to another pipe, so `||` passes while a real standalone `cmd | cmd` pipe is
  still rejected. New tests in `unit_tests/test_tool_execution.py`:
  `test_standalone_pipe_is_rejected` and `test_double_pipe_logical_or_is_allowed` (the regression
  case, using the exact association-flow filter from the schema). Validated: 19/19 in the two
  module-level test files; real (non-mocked) check confirmed the schema's own OR-filter example now
  passes the guard while the same command with a real `| Select-Object` appended is still rejected;
  full suite 723 tests, same pre-existing 8 failures/57 errors as every prior run in this workpad.
- 2026-12-03: UX improvement -- the live step stream only ever showed "🔍 Invoking `run_powershell`..."
  with no indication of what command the model actually composed. `conversation.py`'s generic
  tool-dispatch branch (~line 1009) now checks `args.get("command")` before emitting that step: if
  present, the step shows the full command in a fenced ```powershell block instead of just the tool
  name; every other tool (`query_log_detail`, etc., none of which has a `command` arg) keeps the
  original "Invoking `name`..." message unchanged. No existing test asserted on that step's text
  (confirmed by searching `unit_tests/` for "Invoking" -- no hits), so nothing needed updating.
  Validated: module imports cleanly, a standalone check of both branches produces the expected
  fenced-command vs. plain-name output, and the full suite is still 723 tests / same 65 pre-existing
  failures+errors.
- 2026-12-03: Separated tshark/pcap domain knowledge out of `run_powershell`'s schema and into the
  system-prompt layer, per the owner's observation that the schema's own description -- despite the
  guard no longer being tshark-only -- still read as "the tshark tool, which can technically also do
  other things": one disclaimer sentence followed by ~40 lines of tshark-only cookbook. Considered
  moving the cookbook into the codebase's YAML "skills" system first, then ruled it out again for the
  same mechanical reason raised earlier in this workpad: a skill is only reachable via
  `fetch_filtered_logs(skill_name)`, which filters the already-loaded driver-log *text* -- it has no
  path to influence a `run_powershell` call at all, and its `expert_rules` only reach the model
  conditionally after it separately decides to fetch that skill. The system prompt (the "pure air
  sniffer" override already in the Prompt Editor from earlier in this conversation) is the layer that
  actually already carries equivalent domain knowledge (reason codes, association-discovery
  workflow) unconditionally for the whole conversation -- so the schema's cookbook was pure
  duplication of content that already lived there. `_schema_run_powershell`'s `description` is now
  ~660 chars (was ~2300): generic mechanics only (read-only, no chaining/redirection, use the
  BACKGROUND CONTEXT path) plus one line pointing out that domain-specific instructions belong in
  the system prompt, not here. Deliberately NOT baked into `GENERIC_PROMPT`'s code-level default --
  that prompt must stay domain-neutral per the `generic_log_chatbot` workpad's original design
  constraint, so the cookbook now lives only in whichever system prompt is actively applied (today,
  the owner's air-sniffer Prompt Editor override for the `generic` profile; a conversation running on
  the plain `GENERIC_PROMPT` default has no pcap cookbook at all, same as before this tool existed).
  Validated: `unit_tests/test_tool_execution.py`'s schema test still passes unchanged (it checks
  `required`/parameter shape only, nothing content-specific); full suite 723 tests, same 65
  pre-existing failures/errors.
- 2026-12-03: A real rejected command from live use ("Rejected: command contains disallowed token
  '|'") traced to the actual cause of a large token bill (17,826 input tokens on step 1 alone, ~76K
  total for one turn): the model tried `tshark ... 2>&1 | head -80` to self-limit a large result
  (piping to `head` to cap output at 80 lines), got rejected on the pipe, and presumably retried the
  same filter unbounded afterward, pulling every matching frame instead of 80. Fixed in two parts,
  both the same shape as the earlier `||` regression:
  1. **Pipe block removed entirely.** `_SINGLE_PIPE_RE` and its check deleted; piping is no longer
     restricted at all. Destructive chaining through a pipe is still caught -- `remove-item`,
     `new-item`, `set-content`, `invoke-expression`, `start-process` are checked as plain substrings
     against the whole command regardless of a preceding pipe, so blocking the pipe itself only ever
     protected against chaining to some *other*, unnamed cmdlet -- marginal value for a cost that
     turned out to be real.
  2. **`>` narrowed to file redirection only.** Even with the pipe fixed, the exact same command was
     still rejected -- this time on `2>&1` (merge stderr into stdout, completely benign, no file
     touched), which a plain substring check for `>` can't distinguish from `tshark ... > output.txt`
     (a real file write). New `_UNSAFE_REDIRECT_RE = re.compile(r'>(?!&\d)')` only flags a `>` NOT
     immediately followed by `&<digit>` -- `2>&1`/`1>&2` pass, `>`/`>>` to a filename are still
     rejected.
  New tests: `test_pipe_to_benign_cmdlet_is_allowed`, `test_pipe_to_destructive_cmdlet_is_still_rejected`,
  `test_file_redirection_is_rejected`, `test_stream_merge_redirect_is_allowed` (22 tests total in
  `test_tool_execution.py` now). Validated: 22/22 pass; real (non-mocked) check confirmed the exact
  command from the transcript now passes the guard, and `tshark --version 2>&1 | Select-Object -First 1`
  actually executes end-to-end through `_run_run_powershell` → real `powershell.exe`, returning real
  tshark output; full suite 726 tests, same 65 pre-existing failures/errors as every prior run.
- 2026-12-03: Another live transcript ("tshark : The term 'tshark' is not recognized...") surfaced a
  knowledge gap left by the schema slimdown earlier today: `tshark` is not on PATH in this
  environment at all (confirmed with `Get-Command tshark` -- nothing found), so a bare `tshark ...`
  invocation fails outright; only the full `"C:\Program Files\Wireshark\tshark.exe"` path works. The
  air-sniffer system prompt that now owns all pcap-specific guidance never states this, since it was
  written assuming the schema's old cookbook (which did name the full path in every example) still
  covered it. Not a guard bug -- the command was rejected by PowerShell itself, not by
  `_guard_powershell_command`. Fix: added one generic paragraph back to `_schema_run_powershell`'s
  description -- "external executables are often not on PATH; if a bare command name fails... retry
  with its full install path" with tshark's path as the example. Framed as infrastructure/mechanics
  (like the BACKGROUND CONTEXT file-path note), not domain cookbook, so it stays consistent with the
  earlier decision to keep pcap analysis *technique* out of the schema -- this is "where things are,"
  not "how to analyze a capture." Validated: 22/22 in the two module-level test files (schema content
  isn't asserted on, so nothing needed updating); full suite 726 tests, same 65 pre-existing
  failures/errors.
- 2026-12-04: New feature, not a bugfix: auto-save the filtered packet subset as a real `.pcap` every
  time the model's `run_powershell` command reads a capture with a tshark filter, so a human can
  reopen exactly what the model looked at in Wireshark GUI. Two decisions made with the owner before
  implementing (both as recommended): save the actual filtered `.pcap` (via tshark `-w`), not just a
  text/log record; and make it fully automatic/code-driven (the code always does it when it detects a
  tshark read+filter), not something the model has to remember to ask for.
  - `services/chatbot/engine/tool_execution.py`: new `_pcap_filter_save_dir(pcap_path)` (a per-source
    temp directory under `tempfile.gettempdir()/run_powershell_pcap_filters/<stem>_<md5[:12]>`, keyed
    by a hash of the source path so repeated filters against one capture -- across turns, even across
    separate conversations loading the same file -- accumulate in one place) and
    `_maybe_save_filtered_pcap(command)` (extracts `-r "..."` and `-Y "..."` via regex from a tshark
    command, re-runs *just that read+filter* as a separate, code-controlled command with `-w <path>`
    appended, using the known default tshark path regardless of what executable name the model's own
    command used). `_run_run_powershell` calls this after the main command and appends
    `[Filtered capture saved: <path>]` to the result when something was saved.
  - Deliberately a SEPARATE invocation, not a modification of the model's own command string: the
    model's command runs exactly as written (preserving whatever `-T fields`/`-V`/pipe/`head`-limiting
    it chose), and the save command is built fresh from just the extracted `-r`/`-Y` values -- avoids
    the fragile problem of inserting `-w` into an arbitrary string that may already have pipes/
    redirects appended, at the cost of running tshark twice (noticeable on a large capture; not
    measured here, no real capture was available to benchmark against).
  - Scope/limits, by design: only triggers when "tshark" appears AND both `-r "..."` and `-Y "..."`
    are present with double-quoted values (the quoting style every observed transcript has used) --
    a command that filters a different way (single quotes, no quotes, multiple `-Y` pieces) is simply
    not matched, and nothing is saved. This is an audit convenience, not a guarantee; failures
    (subprocess error, no file produced) are swallowed silently (server-side `print` only) so this
    extra step can never break or slow down reporting of the model's own real result.
  - New tests in `unit_tests/test_tool_execution.py`: `TestPcapFilterSaveDir` (2 tests: stable
    directory for a given source, directory actually created) and `TestMaybeSaveFilteredPcap` (5
    tests: non-tshark/no-filter commands save nothing, a real filter triggers the expected independent
    save command, a save-side failure is swallowed, a command that runs but produces no file returns
    "" rather than a fabricated path). `TestRunRunPowershell` now mocks `_maybe_save_filtered_pcap` in
    `setUp` so its existing tests -- which assert exact `subprocess.run` call counts/args using
    `TSHARK_CMD`, which itself matches the new trigger pattern -- aren't broken by the new second
    `subprocess.run` call; one new integration test confirms the saved path IS appended to the
    `_run_run_powershell` result when a save occurs. 34 tests total in the file now.
  - Validated three ways: 34/34 unit tests pass; a real (non-mocked) end-to-end run against a
    hand-crafted minimal valid `.pcap` (24-byte classic-pcap global header, zero packets, written via
    `struct.pack` since no real capture was available) confirmed the actual `tshark.exe` on this
    machine produces a real, valid output file (pcapng format, tshark's modern write default, even
    though the input was classic-pcap format) at the expected per-capture temp path, both for a plain
    tshark invocation and for one using the model's own `2>&1 | Select-Object -First N` idiom; full
    suite 734 tests -- failures varied 8/3 and errors stayed 57 across two consecutive runs, confirmed
    to be the pre-existing Selenium `test_case_info_service.py` flakiness (unrelated file, already
    modified before this session started, confirmed by diffing it directly) rather than a regression --
    every failure/error outside that one file matched the known 59-item baseline exactly on both runs.
- 2026-12-04: A third real rejected command ("Rejected: command contains disallowed token '>'") hit
  the same bug class as `2>&1`, with a different benign idiom: `2>$null` -- PowerShell's native
  equivalent of Unix `2>/dev/null`, discarding a stream rather than merging or writing it, and used
  the same way the model had used `2>&1` before: suppressing noise right alongside `| head -80` to
  limit output. `_UNSAFE_REDIRECT_RE` extended from `r'>(?!&\d)'` to `r'>(?!&\d|\$null\b)'` (now
  case-insensitive, since `$NULL`/`$Null`/`$null` are all equivalent in PowerShell) -- a `>` is now
  only flagged when followed by neither a stream merge (`&<digit>`) nor a stream discard (`$null`).
  New test `test_stream_discard_to_null_is_allowed` (31 tests total in `test_tool_execution.py` now):
  covers `2>$null`, `2>$null | head -80`, case-insensitivity (`2>$NULL`), and the no-digit stdout-discard
  form (`>$null`). Validated: 31/31 pass; the exact command from the transcript now passes the guard;
  a real (non-mocked) end-to-end run using the model's exact `2>$null | Select-Object -First 80` idiom
  executed successfully through the real `tshark.exe`, with the pcap auto-save feature still firing
  alongside it; full suite 735 tests, same known failure/error breakdown (60 total, matching the
  established pre-existing set plus the `test_case_info_service` flakiness already documented).
  No further redirect/pipe idioms have been reported as of this entry, but given three real rejections
  found this way in one day, it would not be surprising if another PowerShell idiom containing `>` or
  another special character surfaces later from live use -- worth treating the next one the same way:
  a surgical regex exception for the specific benign idiom, not a broader loosening of the blocklist.
- 2026-12-22: Branch/base change: this work moved off `release/2.0` onto `feature/run-powershell-pcap`
  created from `origin/main` (`4ac9d66a0`), per `VERSION_CONTROL.md` (features go to `main` via
  `feature/*`; `release/X.Y` is hotfix-only). The three tracked engine edits merged cleanly with newer
  `origin/main` changes to `conversation.py`/`system.py`. A stray, syntactically broken one-line edit to
  `app.py` (not part of this work) was left in `stash@{0}` ("stray app.py edit") rather than carried over.
- 2026-12-22: Fourth rejected-valid-command, and this time the whole class is fixed instead of one idiom.
  A live command was rejected with "disallowed token '&&'": `&&` is Wireshark's display-filter AND
  operator, living inside the quoted `-Y "..."` argument. Same root cause as `||`, `2>&1` and `2>$null`
  before it -- plain substring matching of shell operators against the raw command string -- and the
  next one was already visible (`>` in `-Y "frame.len > 100"`). Fix: the guard now matches the
  shape-only tokens (`;`, `&&`, and the `>` redirect regex) against the command with quoted strings
  stripped (`_strip_quoted`, a left-to-right `"[^"]*"|'[^']*'` pass), so filter operators inside quotes
  are literal text while the same characters outside quotes are still rejected. The tokens that are
  live even inside a PowerShell double-quoted string -- backtick, `$(`, and the destructive verbs
  (`remove-item`, `invoke-expression`, ...) -- stay matched against the RAW command, so quoting cannot
  hide them. An unterminated quote does not match the strip pattern, so what follows it stays visible
  (fails closed). `_POWERSHELL_FORBIDDEN_TOKENS` now holds only the raw-matched tokens; new
  `_POWERSHELL_CHAIN_TOKENS = (";", "&&")` holds the quote-aware ones. New/changed tests in
  `test_tool_execution.py` (35 tests across the two module-level files now): filter operators inside
  quotes allowed (the exact rejected command, `>`, `>=`/`<`, `;`); `;`/`&&`/`>`/`>> "quoted file"`
  outside quotes still rejected; `$(`, backtick and a quoted `& "Remove-Item"` still rejected; an
  unbalanced quote fails closed; the token-loop test now covers both tuples.
  Validated: 35/35 pass. Real end-to-end through `powershell.exe` + `tshark.exe` on a crafted empty
  802.11 capture: the guard passes the exact command, and tshark executes the `&&` filter with the
  auto-save still firing. Full suite on the new base: 957 tests, 65 failing/erroring, all in the known
  set (57 `test_nw_analysis_blueprint`, `test_log_chatbot_blueprint` 1, `test_main_blueprint` 1,
  flaky `test_case_info_service` 2) plus 4 in `test_llm_blueprint` (`analyze_desc` JSON-retry) that are
  new to this base -- confirmed NOT caused by this work by re-running that file with the three engine
  files stashed (clean `origin/main`): the same 4 fail there.
  Side finding (not fixed -- belongs in the system prompt, not code): the model wrote the filter with
  Wireshark 3.x set syntax, `in {0 1 2 3 8 10 11 12}`. Wireshark 4.x (this machine runs tshark 4.6.4)
  requires commas, `in {0,1,2,3,8,10,11,12}`, and rejects the spaced form with `"1" was unexpected in
  this context`. tshark's error text comes back to the model as the tool result, so it can self-correct,
  but it costs a step. Worth one line in the air-sniffer prompt: "set membership uses commas:
  `in {0,1,2,3}`".
- 2026-12-22: PowerShell-5.1 cheat sheet in the tool description, plus stderr and exit code in the
  result. Motivated by the owner's question of why my own shell tools never hit the `head` failure:
  the model writing for this tool has no idea which shell it is in, so it defaults to Unix idioms, and
  every failure so far has been one (`| head`, `&&`, bare `tshark`, Wireshark-3 `in {0 1 2}` syntax).
  - `head` is environment-dependent, not simply absent: it resolves only when Git's `usr\bin` is on the
    launching process's PATH (true when Python is started from Git Bash, false from PowerShell, a
    shortcut, or presumably the packaged exe). Demonstrated through the real code path both ways. So it
    can work on a developer machine and fail on a user's. Target users are on Windows, where PowerShell
    5.1 is the only shell guaranteed to exist, so the decision is to stay on PowerShell and teach the
    model its dialect, not to move the tool to bash (Git Bash is not guaranteed on user machines, and
    POSIX shells mangle `C:\Program Files\...` paths).
  - `_schema_run_powershell` description now says: this is Windows PowerShell 5.1, NOT bash; use
    `Select-Object -First/-Last N` instead of `head`/`tail`; `&&`/`||` do not chain commands (but are
    fine inside a quoted tshark filter); drop `2>&1` (stderr and exit code are returned) and use
    `2>$null` to hide stderr; external programs are often off PATH, use the full install path.
  - FOUND DAMAGED ON DISK, restored: before editing, the description was missing its middle. The
    sentence "...use that exact" ran straight into "Domain-specific instructions...", and the
    "never invent or guess a file path" sentence and the whole "not on PATH" paragraph were gone, so
    the model was reading one fused, garbled sentence. It is still valid Python, and no test asserted
    on description text, so the suite stayed green. The full text was last seen intact in the 12-03
    smoke test; what removed it since then is unknown (not `git stash pop`, which does not drop
    lines). Restored as part of this edit, and a new test pins the key phrases and the sentence
    boundary so a repeat fails loudly.
  - `_run_run_powershell` previously returned `stdout or stderr`, hiding stderr whenever a command
    also printed output, and never reported failure. It now returns stdout, then a labeled `[stderr]`
    section when both exist (bare stderr when stdout is empty), then `[exit code: N]` on a non-zero
    exit. Clipping applies to the body only, so the exit-code and saved-pcap lines are appended after
    it and cannot be cut off. Real check: a tshark call on a missing file now returns the error text
    plus `[exit code: 1]`.
  - Tests: 39 in the two module-level files (was 35). Existing fake results gained `returncode=0`
    (real `subprocess` results always have one); new tests cover both-streams, non-zero exit code,
    exit code surviving a clip, and the description pin. Full suite 961 tests, same 65 failing/erroring
    as the previous entry (57 `test_nw_analysis_blueprint`, 4 `test_llm_blueprint` that also fail on
    clean `origin/main`, 2 flaky `test_case_info_service`, 1 each `test_log_chatbot_blueprint` and
    `test_main_blueprint`).
