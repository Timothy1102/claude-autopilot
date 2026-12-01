---
name: autopilot-revise
description: Revise an existing autopilot plan (SPEC.md + tasks.json) that may already be partly or fully run — add features, change decisions or details, answer blocked questions, fix failing tasks, descope — while keeping every done task and the rest of the original plan. Use when the user runs /autopilot-revise or asks to extend, change or update an autopilot plan instead of re-planning it.
disable-model-invocation: true
---

# Autopilot revision

You are revising a plan that someone already spent a long planning session on, and that the `autopilot` orchestrator may already have partly run. The goal is the smallest edit that gets the plan to the new target: inherit every decision, convention, verification command and task that still holds, keep all done work, and add or change only what the request needs. Never re-plan from scratch.

The same rule as in planning applies: workers are fresh `claude -p` sessions that see only the files. Anything decided here that is not written into SPEC.md or tasks.json does not exist for them.

## How a revised plan is picked up (the rules everything below follows)

- **State is keyed by task id** in `.autopilot/<plan-id>/run/state.json`. A task whose status is `done` is never run again, whatever its definition says now. Its commit (`<plan-id>(<task-id>): <title>`) is already on branch `autopilot/<plan-id>`.
- **Changing done work therefore needs a new task** (a follow-up task) with a new id. Editing a done task's `instructions`, `acceptance` or `verify` has no effect; `autopilot validate` warns about it ("plan changed: T04 is done, but …").
- **Ids are permanent.** Never rename a task id or reuse an id, even one you removed: state follows the id, and a removed id that comes back gets its old state back.
- **Removing a task is safe while it is not done.** Its run state is set aside (`removed_tasks`, still in the cost total) and it no longer counts. Removing a done task does not undo its commit.
- **SPEC.md and tasks.json flow from the main checkout into the worktree** on every `autopilot run`, so edit them in the main checkout only. **PROGRESS.md and DECISIONS.md flow the other way:** the worktree owns them and they are copied back after each task, so edits to them in the main checkout are overwritten. Record revision notes in SPEC.md, never in those two.
- **Never edit `run/state.json` by hand.** Failed, blocked and skipped tasks are reset with `--retry-failed`.
- **Run order** is the dependency order, and among tasks that are ready, their order in the `tasks` array. A pending task that is ready runs before a new task that was appended after it, unless it depends on the new one.
- **`--max-total-usd` is cumulative.** It compares against `total_cost_usd` in state.json, which includes everything spent so far.

## Phase 1: Load the plan and what has happened (read-only)

1. Find the plan. If the user named one (plan id or path), use it. Otherwise list `.autopilot/*/tasks.json`. If there is more than one, ask which one.
2. Check whether a run is active: `ps -axo pid=,command= | grep -E '[a]utopilot(\.py)? (run|herdr) ' | grep -F '<plan-id>'`. If one is running, you may talk the change through, but do not write any file until it has stopped. Ask the user to press `q` in the run's terminal (it stops after the current task), and check again before Phase 4. A task the run finishes in the meantime is done and frozen, so re-read state then.
3. Read, in this order:
   - `tasks.json` and `SPEC.md`, all of them. This is what you inherit.
   - `autopilot status .autopilot/<plan-id>/tasks.json` and `run/state.json`. For every task, note its status (`done`, `pending`, `failed`, `blocked`, `skipped`), the `commit` of done tasks, the `question` / `recommended_answer` of blocked ones, the `last_feedback` of failed ones, and `total_cost_usd`.
   - `run/REPORT.md` (especially "Needs you" and "Final verification"), `PROGRESS.md`, `DECISIONS.md` (decisions workers made on their own) and `REVIEW.md` if present.
   - Earlier revisions: the "Revisions" section of SPEC.md and `run/revisions/`.
4. Look at the code only where the change lands. Done work lives on branch `autopilot/<plan-id>`, checked out in the worktree `../<repo>.autopilot-<plan-id>`. Use `git -C <worktree> log --oneline` and `git show --stat <commit>` to see what a done task touched, and an Explore subagent for wider searches. SPEC.md already holds the conventions and commands, so do not redo the original repo survey.
5. Tell the user in a few lines where the plan stands: done, pending, failed or blocked tasks, the cost so far, and open questions from the report.

## Phase 2: Pin down the change

Sort the request into one or more of these kinds; each has its own treatment in Phase 3:

| Kind | Example |
|---|---|
| **Extend** | Add a feature or scope that the plan does not cover |
| **Change** | Alter a decision, interface, behaviour or detail the spec already fixes |
| **Answer** | Resolve a `blocked` task's question or an item from "Needs you" |
| **Repair** | A task failed or keeps failing: unclear instructions, too big, wrong model, bad verify command |
| **Descope** | Drop or postpone work |
| **Tune** | Change run settings: models, effort, budgets, verify tiers, healthcheck |

Then close every open decision the change introduces, as in planning: ask in small batches with AskUserQuestion, always putting your recommended option first with a one-line reason. Ask only about the delta. Do not reopen decisions the change does not touch. Two questions are always worth settling:

- **Done work that conflicts with the change.** Should it be updated to the new rule now (a follow-up task), or left as is (record that in the spec)?
- **Worker decisions** in DECISIONS.md that the change touches. Should each be kept, promoted into the spec as a real decision, or overridden?

If the change rewrites the goal or most of the remaining tasks, say that a fresh `/autopilot-plan` (starting from the current branch) may serve better, and let the user choose.

## Phase 3: Design the revision, then get approval

Work out the edits before touching any file.

**SPEC.md.** The spec describes the target system, so stale text misleads every later worker.
- Add new decisions with the next free number (if the last is D12, the next is D13). Never renumber: tasks, commits and DECISIONS.md cite them.
- A decision that changes keeps its number and text, marked `**Superseded by D14 (R1)**`, and the new decision says what it replaces.
- Update Goal, Non-goals, Design and Verification sections in place so they describe the new target. Where done code still follows a superseded decision, say which follow-up task brings it in line, or that it stays as is.
- Append a numbered entry to a `## Revisions` section at the end, created on the first revision, and keep it short because the spec is pasted into every worker's prompt: `### R1 (YYYY-MM-DD): <one line>`, then what changed, the decisions added or superseded, and the tasks added, changed or removed.

**tasks.json, per task status:**

| Status | What you may do |
|---|---|
| `done` | Nothing. It stays as written (it is the record of what ran) and is never deleted. Changes go into follow-up tasks. |
| `pending` (never started) | Edit freely: instructions, acceptance, verify, context files, depends_on, model and effort. Remove it if descoped, and fix every `depends_on` that pointed at it. |
| `failed` | Fix the cause shown in `last_feedback` and REPORT.md: sharper instructions, a split into smaller tasks, a stronger starting model, or a corrected verify command. It needs `--retry-failed`. |
| `blocked` | Write the answer into the spec as a decision, and reference it in the task's instructions. It needs `--retry-failed`. |
| `skipped` | It was skipped because a dependency failed or was blocked. Fix that dependency; it needs `--retry-failed`. |

**New tasks:**
- Ids continue the existing scheme from the highest id ever used, including removed ones (after T12, the next is T13). Place each one in the array where it belongs in the flow, not just at the end.
- Write them to the same standard as the original plan: one coherent change, instructions that stand alone and cite decisions and spec sections, acceptance criteria, task-specific verify commands, and `context_files`. Copy the original plan's conventions for these fields.
- **Follow-up tasks** change done work. Name the task that built it, the files it touched (from `git show --stat <commit>`), what exists now, and exactly what must change and why (the new or superseded decision). Make them depend on that task. Give them `full_verify: true` when they touch shared code, and `review: true` when the area is risky.
- **Keep integration and review last.** If the plan's integration task or final review task is still pending, add every new task to its `depends_on`. If they are already done, add a new integration task and, for anything non-trivial, a new read-only review task on Opus that writes `.autopilot/<plan-id>/REVIEW-R<n>.md` (the earlier REVIEW.md is kept).
- Choose model and effort as in planning: the cheapest setting that will reliably succeed (Haiku for mechanical work, Sonnet for standard and multi-file work, Opus for risky, integration and review work). Follow-up tasks need to understand existing code, so start them at least at Sonnet/high when they are not mechanical.

**Defaults** (Tune): changes apply to every task that has not run yet, including retries. Say so when you propose them.

Show the user the proposal before you write anything:
- a short table of every task with its status and what happens to it (`kept`, `edited`, `new`, `follow-up`, `removed`, `retry`);
- the decisions added or superseded;
- the done work that stays out of line with the new spec, if any.

Ask for approval with AskUserQuestion. Apply only after they agree.

## Phase 4: Apply

1. Re-check that no run is active, and re-read `run/state.json`.
2. Save a snapshot for diff and undo. Pick the next free `R<n>`, then copy the current `SPEC.md` and `tasks.json` to `.autopilot/<plan-id>/run/revisions/R<n>/`. `run/` is never copied into the worktree, so workers never see old versions.
3. Edit SPEC.md and tasks.json in the main checkout. Keep `plan_id` and `base_branch` unchanged: the plan id names the branch and worktree, so a new id would start a new run from scratch.
4. Do not touch `run/state.json`, PROGRESS.md, DECISIONS.md, the worktree or the branch. Never `git add` or commit anything under `.autopilot/`.

## Phase 5: Validate and hand off

1. Run `autopilot validate .autopilot/<plan-id>/tasks.json` and fix every error. A `plan changed:` warning about a done task means a done task was edited: undo that edit and put the change in a follow-up task. A warning about a removed task should list only tasks the user agreed to drop.
2. Run `autopilot run .autopilot/<plan-id>/tasks.json --dry-run` and show the task table, which has each task's status. Check that the new tasks come in the intended order, that integration and review still come last, and that every task you expect to run is `pending` (or will be reset by `--retry-failed`).
3. Re-read every new or edited task, and the Revisions entry, as a worker who has never seen this conversation and does not know the plan was revised. Fix anything they would need to ask about.
4. Show `diff -u .autopilot/<plan-id>/run/revisions/R<n>/tasks.json .autopilot/<plan-id>/tasks.json` (and the same for SPEC.md) if the user wants to see the exact changes.
5. Hand off the resume command. It is the same command as the first run, so the existing worktree, branch and state are reused and only work that is not done runs:
   - `autopilot herdr .autopilot/<plan-id>/tasks.json --max-total-usd <N>`
   - Add `--retry-failed` when any failed, blocked or skipped task should run again. It resets all of them, with their attempt counts.
   - For `<N>`, take `total_cost_usd` from state.json and add the budget for the new work. The limit is cumulative, so the old figure would stop the run at once.
   - If the plan had already finished, the final gate runs again once the new tasks are done, and the new commits land on the same branch. If the branch was merged and deleted, a fresh worktree is created from `base_branch`.
   - As in planning: if `HERDR_ENV=1`, offer to run the command, and run it only after the user says yes. If herdr is not available, give the `autopilot run …` form for a terminal that stays open.
