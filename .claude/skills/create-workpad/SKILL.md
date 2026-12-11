---
name: create-workpad
description: Turn a feature/fix plan into a shared workpad (README + numbered sub-tasks + PROGRESS.md) under docs/workpad/<slug>/, for work that needs progress tracking across more than one sitting or more than one developer. Use when the user wants to co-develop something, asks for a shared tracker/workpad, or a plan has multiple independent sub-tasks that will be picked up over time. Skip for anything one person can finish in the current session — do the work directly instead.
---

# Create workpad

Generic, repo-wide process for turning a plan into a trackable workpad. Not tied to any one
feature — the TAT log viewer workpad at `docs/workpad/tat_log_viewer/` is a worked example this
skill produced, not something this skill is specific to.

## 0. Decide a workpad is actually warranted

A workpad adds overhead (a README, N sub-task files, a progress dashboard to keep in sync). Only
create one when at least one of these is true:

- More than one developer will touch this work, and they need a shared view of what's done,
  in-progress, or blocked.
- The work will span more than one sitting/session and needs state that survives a context reset.
- The plan naturally splits into sub-tasks with real dependencies between them (so "what can I pick
  up right now" isn't obvious from the plan alone).

If none of these hold — a single person doing it in one sitting — just do the work. Don't create a
workpad for its own sake. If unsure, ask the user rather than guessing.

## 1. Start from a plan

A workpad documents a plan; it doesn't replace making one. Before generating workpad files:

- If a plan already exists (e.g. from Plan mode, or the user described one), use it as-is.
- If not, produce one first: read the relevant code, identify the actual cause/gap/goal, and get
  it to a state where it could stand alone as a design doc. Do not generate workpad scaffolding
  around an unresearched plan — the README's "Cause"/"Goal" section must be backed by reading the
  code, not guessed.

## 2. Pick a slug and location

`docs/workpad/<slug>/` where `<slug>` is a short, stable, lowercase-with-underscores name for the
effort (e.g. `tat_log_viewer`, not `fix_logviewer_v2`). Check `docs/workpad/` for naming
conventions already in use before inventing a new style.

## 3. Generate the files

### `README.md`

```markdown
# Workpad: <one-line description of the end state>

Status: open. Proposed on <date>. Progress is tracked in [PROGRESS.md](PROGRESS.md). Each
sub-task below is developed and validated on its own before dependents start.

Parent: <link to a prior workpad this builds on, or "none">.

## Task (from the owner)

<what was asked, in the requester's own framing>

## Background

<what exists today; link every file/function named, with repo-relative paths>

## Cause / Goal

<the verified-by-reading-code reason this is needed, or the concrete goal if it's new work —
not a guess. Number concrete gaps/requirements if there are several.>

## Recommendation

<the proposed ordering/approach and why — e.g. fix correctness before adding features, or land
shared infra before building on it>

## Workflow

<a mermaid flowchart of the current state, and a second one showing sub-task order/dependencies
and validation gates — see docs/workpad/tat_log_viewer/README.md for the pattern>

## Sub-tasks

| # | Sub-task | Workpad |
|---|---|---|
| 01 | <name> | [01_<slug>.md](01_<slug>.md) |

## Rules

<constraints specific to THIS workpad, discovered while researching it — e.g. test tooling that
does/doesn't exist for the touched code, sensitive data that must never be committed or used as a
literal fixture, ordering constraints, when to archive. Do not copy another workpad's rules
verbatim — rediscover what's true for this code.>
```

### `NN_<subtask>.md` (one per sub-task)

```markdown
# Sub-task NN: <name>

Status: open. Folder: [README.md](README.md). Progress: [PROGRESS.md](PROGRESS.md).
Depends on: <other sub-task numbers, or "none">.

## Goal

<what's wrong or missing today, with a concrete example of the failure/gap if possible>

## Where

<exact files and functions/line ranges to touch, for every place this sub-task's logic lives —
if the same bug/logic is duplicated across files, name every copy>

## Steps

<ordered, concrete steps>

## Validate

<how to confirm it works. Check what actually exists for the touched code before writing this:
- if there's a real test suite covering it, say so and name the command
- if there isn't (common for front-end-only or script-only changes), say so explicitly and write
  a manual checklist instead — never assert test coverage that doesn't exist>

## Done when

<the validate checklist/tests pass, and the PROGRESS.md row for this sub-task is updated>
```

### `PROGRESS.md`

```markdown
# Progress: <effort name>

Parent: [README.md](README.md).

| # | Sub-task | Workpad | Depends on | Status | Validated | Commit | Notes |
|---|---|---|---|---|---|---|---|
| 01 | <name> | [01_<slug>.md](01_<slug>.md) | — | open | no | — | |

Next: <which sub-task(s) can start right now, i.e. have no unmet dependencies>

## Log

- <date>: Workpad created. <one line on what was researched to seed it>
```

## 4. Finish

- Verify every relative link in every generated file actually resolves (the sub-task table in
  `README.md`, the back-links in each sub-task file, `PROGRESS.md`'s links) — don't leave dangling
  links from copy-pasting a number wrong.
- Show the user a short summary: files created, the verified cause/goal, and sub-task order.
- Writing a workpad never changes code. Do not start implementing sub-tasks as part of this skill
  — that's separate work, picked up later per the workpad's own process.
- Don't commit unless the user asks.

## Ongoing use (for whoever picks up a sub-task later)

1. Read `PROGRESS.md` first — it's the source of truth for what's done/blocked, not this skill.
2. Pick a sub-task whose `Depends on` entries are all `done`.
3. Read that sub-task's file in full before touching code.
4. Implement exactly what it describes, in every location its `Where` section names.
5. Run its `Validate` section (real tests if they exist, otherwise the manual checklist).
6. Update its `PROGRESS.md` row (`Status`, `Validated`, `Commit`, `Notes`) and commit with a
   message summarizing what was checked.
7. When every sub-task is `done`: set `README.md`'s Status to `fixed`/`shipped` and
   `git mv docs/workpad/<slug> docs/workpad/finished/<slug>`.
