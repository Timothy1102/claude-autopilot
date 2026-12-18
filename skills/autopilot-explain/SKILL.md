---
name: autopilot-explain
description: Answer questions about an autopilot plan (its spec, tasks, progress, failures, retries, costs, worker decisions, the commits it produced) or about how the claude-autopilot tool works (planning, runs, verification tiers, fix-ups and model escalation, usage limits, herdr, tasks.json settings). Read-only. Use when the user runs /autopilot-explain or asks things like why a task failed, was skipped or ran on Opus, what a plan will do next, what it cost, or what an autopilot option means.
---

# Autopilot explain

Answer the user's question about one autopilot plan, or about the autopilot tool itself, from evidence. This skill is **read-only**: never edit SPEC.md, tasks.json, `run/state.json` or anything in the worktree, never start a run, and never commit, reset or check out anything. The only commands you run are ones that read: file reads, `git log` / `git show` / `git diff`, `autopilot status`, `autopilot validate`, and `autopilot run … --dry-run` (which starts nothing and writes no state).

If the answer leads to a change (answer a blocked question, fix a failing task, add work), say what would change and point to `/autopilot-revise`. To merge a finished plan, point to `/autopilot-publish`. To resume a stopped run unchanged, give the command; do not run it.

## Step 1: Which kind of question?

- **About the tool** ("how does escalation work?", "what does `full_verify_every` do?"): go to Step 2.
- **About a plan** ("why did T05 fail?", "what's left?", "how much did it cost?"): go to Step 3. If the user did not name the plan, list `.autopilot/*/tasks.json` in the current repo; if there are several, take the one they are most likely asking about (recently updated `run/state.json`) and say which you picked.

Many questions are both ("why did T03 run on Opus?" needs the rule and the plan's history). Do both.

## Step 2: Questions about the tool

The installed kit is the source of truth. Find it with:

```bash
python3 -c "import os,shutil; p=shutil.which('autopilot'); print(os.path.dirname(os.path.realpath(p)) if p else 'not installed')"
```

In that directory:

| File | Covers |
|---|---|
| `README.md` | Workflow (plan, run, review), commands and options, safety, limitations |
| `docs/configuration.md` | Every `tasks.json` field, model and effort selection, verification tiers, cost and time savers |
| `docs/herdr.md` | Detached runs, sidebar state, notifications, auto-resume |
| `prompts/worker.md`, `prompts/reviewer.md` | The rules every worker and reviewer session gets |
| `skills/autopilot-plan/SKILL.md`, `skills/autopilot-revise/SKILL.md`, `skills/autopilot-publish/SKILL.md` | How plans are made, revised and published |
| `autopilot.py` | Exact behaviour. Use grep for specifics such as `DEFAULTS`, `pick_model`, `run_task`, `run_all`, `ensure_worktree` and `write_report`. When the docs and the code disagree, the code wins, so say so. |

The mental model, so you know where to look:

- **Plan, run, review.** `/autopilot-plan` (interactive, strong model) writes `.autopilot/<plan-id>/SPEC.md` and `tasks.json`. `autopilot run` (or `autopilot herdr` for a detached run) executes them unattended. The human reads `run/REPORT.md` and the branch the next morning. `/autopilot-revise` changes a plan and keeps the done work. `/autopilot-fix-review` checks the final review's findings, fixes the confirmed ones on the branch (commits titled `<plan-id>(review): …`) and logs each outcome in `REVIEW-FIXES.md`. `/autopilot-publish` merges the finished branch (or opens a PR), records it with `autopilot mark-published` and cleans up. `autopilot clean <plan-id>` removes what a finished plan left behind (herdr workspace, worktree, branch and, without `--keep-plan`, `.autopilot/<plan-id>/`), refusing while a run is active or when work is on no other branch.
- **One task is one fresh `claude -p` session** with its own model and effort, in a dedicated worktree `../<repo>.autopilot-<plan-id>` on branch `autopilot/<plan-id>`. Workers cannot ask questions. They decide, log the decision in DECISIONS.md, or return `blocked` with a question.
- **The orchestrator owns the gate.** After a worker reports done, the script runs the verify commands (the fast tier on every task, the full tier at checkpoints, the final gate at the end). Tasks with `review: true` also get a read-only reviewer session. Only then does the script commit, one commit per task: `<plan-id>(<task-id>): <title>`.
- **When a check fails,** the error first goes back to the same session for fix-up rounds (`fixups`). If those fail, the tree is reset and the next attempt escalates the model (Haiku → Sonnet → Opus, effort at least high), then the effort, or follows `escalate_to`. After `max_attempts` the task is `failed`, and tasks that depend on it are `skipped`.
- **Things that pause instead of failing:** usage limits (sleep until the reset, or switch to another `--claude-bin` account) and a down environment (`healthcheck`). Neither costs an attempt.
- **State lives in `run/state.json`**, keyed by task id, so re-running the same command resumes. `--retry-failed` resets failed, blocked and skipped tasks.

## Step 3: Questions about a plan

Where each kind of fact lives (paths relative to `.autopilot/<plan-id>/` unless noted):

| Source | What it tells you |
|---|---|
| `SPEC.md` | Goal, non-goals, numbered decisions (D1…), design, verification strategy, and the `## Revisions` log if the plan was revised |
| `tasks.json` | Tasks, `depends_on`, model and effort, verify commands, review flags, defaults |
| `run/state.json` | For each task: `status`, `attempts`, `commit`, `summary`, `reason` (why it was skipped), `question` and `recommended_answer` (when blocked), `last_feedback` (the last rejection), and `history` (per attempt: model, effort, fix-ups, minutes, cost, `outcome`, `session_id`). Run-wide: `total_cost_usd`, `elapsed_seconds`, `stop_reason`, `environment_error`, `final_verify`, `flaky`, `removed_tasks`, `published` (how, where and when the branch was merged or opened as a PR) and `earlier_publications`. |
| `run/REPORT.md` | The human summary, including "Needs you" |
| `run/autopilot.log`, `run/live.log` | The timeline: attempts, checks, fix-ups, escalations, waits; `live.log` also has the workers' streamed commentary |
| `run/logs/<task>-a<n>-0.jsonl` | The full session transcript of attempt n. Fix-up rounds and resumes after an outage are `<task>-a<n>-fix<k>-0.jsonl` and `<task>-a<n>-env<k>-0.jsonl`; the reviewer is `<task>-review-0.jsonl`. The trailing number goes up when the same call was restarted, for example after a usage limit. |
| `run/logs/<task>-a<n>.diff` | The full diff of a rejected attempt |
| `run/worker-rules.md` | The exact system prompt workers got (worker rules plus the inlined spec), when the spec was small enough to inline |
| `run/revisions/R<n>/` | The plan as it was before revision n |
| `PROGRESS.md`, `DECISIONS.md`, `REVIEW.md` / `REVIEW-R<n>.md` | What each done task did and passed on; decisions workers made on their own; reviewer findings |
| `REVIEW-FIXES.md` | What `/autopilot-fix-review` did with each finding (fixed with commit, wontfix, follow-up, rejected with evidence) and the final verification after the fixes |
| The branch and worktree | `git log --oneline <base>..autopilot/<plan-id>`, and `git show <commit>` for what a task actually changed |

`autopilot status .autopilot/<plan-id>/tasks.json --sessions` lists every session with its model, effort, time, cost and outcome. `autopilot run … --dry-run` lists the tasks in run order, with each task's status, its first-attempt and retry model, and its verify tier. To tell whether a run is active now, run `ps -axo pid=,command= | grep -E '[a]utopilot(\.py)? (run|herdr) '`. A task left in status `running` with no such process means the run was killed; the next run gives that attempt back.

Recipes for common questions:

- **Why did Tn fail?** Read `last_feedback`, the `outcome` of each `history` entry, and the end of the last attempt's `.jsonl` (the worker's own account). Then check `run/logs/Tn-a<n>.diff` to see what it tried. Say whether the failure is in the code, in the task (too big, unclear, contradicts the spec), or in the environment.
- **Why was Tn skipped?** Read its `reason`, then follow the chain to the dependency that failed or was blocked.
- **Why did Tn use model X?** Compare `history` against the task's model and effort and `pick_model`: attempt 1 uses the task's setting, later attempts escalate, and `max_model` / `max_effort` clamp everything.
- **What did Tn change?** `git show --stat <commit>` and the diff, plus its PROGRESS.md entry.
- **What decisions were made about X?** SPEC.md decisions first, then DECISIONS.md and the `Decision:` lines in PROGRESS.md. Say which ones the human made and which a worker made.
- **What happens next / what is left?** Tasks that are not done, in dependency order (`--dry-run` shows the order), and which of them are waiting on a failed or blocked task.
- **Why did the run stop?** `stop_reason` (budget, usage limit, environment down, stopped by you), `environment_error`, the end of `run/autopilot.log`, or `final_verify` when the final gate failed.
- **Cost and time:** `total_cost_usd` and `elapsed_seconds`, and per task `cost_usd` and the minutes in `history`. Costs are client-side estimates.

## How to answer

- Lead with the direct answer in one or two sentences. Then give the evidence: task ids, file paths, commit hashes, the exact `last_feedback` lines or log lines. Then the next step if there is one (a resume command, `--retry-failed`, or `/autopilot-revise` for a change).
- Keep three things apart: what the **plan** asked for (SPEC.md, tasks.json), what **happened** (state, logs, report), and what the **code** does now (the branch). Say which one each claim comes from.
- If the evidence does not settle it (a log rotated away, a session transcript missing), say what you checked and what is unknown rather than guessing.
- Quote short excerpts only; large logs go through `tail`, `grep` or a subagent so your context stays small.
