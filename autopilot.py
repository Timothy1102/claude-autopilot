#!/usr/bin/env python3
"""
autopilot — run a multi-session Claude Code plan unattended (e.g. overnight).

Each task in tasks.json runs as its own fresh `claude -p` session, with its own
model and effort, inside a dedicated git worktree. The orchestrator (this
script, not Claude) runs the verification commands, optionally asks a reviewer
session to check the diff, commits on success, retries with a stronger model on
failure, and skips work that depends on a failed or blocked task.

Usage:
  autopilot validate <tasks.json>
  autopilot run      <tasks.json> [--dry-run] [--retry-failed] [--only T03,T04]
                                  [--max-total-usd 40] [--notify-cmd "..."]
                                  [--force-clean] [--no-hold] [--allow-sleep] [--claude-bin claude]
  autopilot herdr    <tasks.json> [same options as run]   # start the run in a new herdr workspace
  autopilot status   <tasks.json>
  autopilot mark-published <tasks.json> --into main [--method merge|ff|squash|rebase|pr]
                                  [--commit SHA] [--pr URL]   # record a publish (used by /autopilot-publish)
  autopilot clean    <plan-id>    [--keep-plan] [--yes] [--force]
                                  # delete the plan's herdr workspace, worktree, branch and plan directory

Inside a herdr pane (HERDR_ENV=1) the run reports its state to the herdr sidebar
(working / blocked / done), registers a resume command so herdr restarts it after
a server restart, sends a herdr notification at the end, and stays open so the
final state is still visible when you come back.

On macOS the run keeps the Mac from idle-sleeping until it ends (caffeinate), since
sleep pauses every task; --allow-sleep turns this off.

Python 3.9+, standard library only.
"""
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

__version__ = "0.1.0"  # single source of truth; bump per release (see CHANGELOG.md)

KIT_DIR = Path(__file__).resolve().parent
PROMPTS_DIR = KIT_DIR / "prompts"

MODEL_LADDER = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
EFFORT_LADDER = ["low", "medium", "high", "xhigh", "max"]
# Hard ceiling over every session (workers, fix-ups, reviewer). Anything above is clamped down.
MODEL_RANK = ["haiku", "sonnet", "opus", "fable"]   # weakest -> strongest family

DEFAULTS = {
    "model": "claude-sonnet-5-5",
    "effort": "medium",
    "max_model": "claude-opus-5-5",  # highest model any session may use (clamps tasks, escalation, reviewer)
    "max_effort": "xhigh",           # highest effort any session may use
    "max_attempts": 3,
    "max_budget_usd": 8.0,          # per worker session (passed to --max-budget-usd)
    "timeout_minutes": 90,          # per worker session
    # Verification. `verify` is the fast tier that gates every task; `full_verify` is the heavy tier
    # (full test suite, build) that only runs at checkpoints; `final_verify` gates the finished plan.
    "verify": [],                   # shell commands run after every task; may use {changed_files}
    "verify_timeout_minutes": 30,
    "verify_parallel": True,        # run the commands of one verification concurrently
    "verify_fail_fast": True,       # on the first failing command cancel the rest (False: report every failure)
    "verify_cache": True,           # skip a command that already passed on a content-identical tree
    "verify_max_parallel": 0,       # cap on concurrently running checks (0 = all at once, at most 8)
    "verify_flaky_retries": 1,      # re-run failed checks alone (one at a time) before rejecting the work
    "full_verify": [],              # heavy commands: tasks with "full_verify": true, every Nth task, final gate
    "full_verify_every": 0,         # also run full_verify after every Nth completed task (0 = off)
    "final_verify": None,           # list; run once when every task is done (default: verify + full_verify)
    "setup": [],                    # shell commands run once when the worktree is created
    # Environment health (database, Docker, local services). Checked before every attempt and whenever
    # verification fails or a worker reports "blocked": a broken environment pauses the run instead of
    # failing the task and escalating to a stronger model for a reason that has nothing to do with code.
    "healthcheck": [],              # shell commands; all must exit 0 (e.g. "docker info", "pg_isready -h ...")
    "healthcheck_timeout_seconds": 60,
    "healthcheck_wait_minutes": 5,  # pause between checks while the environment is down
    "max_health_waits": 12,         # then stop the run (task stays pending, attempt not counted)
    "review": False,               # run a reviewer session on every task's diff
    "reviewer": {"model": "claude-opus-5-5", "effort": "high", "max_budget_usd": 4.0},
    "permission_mode": "auto",      # auto | acceptEdits | dontAsk | bypassPermissions
    "limit_wait_minutes": 30,       # sleep when a usage/rate limit is hit and the message gives no reset time
    "max_limit_waits": 16,
    "extra_args": [],               # appended to every `claude` call
    "stream": True,                 # stream-json: live view of what each worker is thinking/doing
    "stream_tools": False,          # also show every tool call (Bash commands, file paths) in the live view
    # Cost/time controls. A rejected attempt (verify failed, reviewer asked for changes, commit hook
    # failed) is first handed back to the *same* session, which already holds the context and the
    # uncommitted work, before the tree is reset and a stronger model starts from scratch.
    "fixups": 2,                    # fix-up rounds per attempt (0 = always reset and escalate)
    "fixup_budget_usd": 4.0,        # extra budget each fix-up round may spend
    "fixup_timeout_minutes": 30,
    "inline_spec_kb": 48,           # paste SPEC/PROGRESS/DECISIONS into the prompt when SPEC.md is at most this size
    "inline_context_kb": 24,        # paste the current contents of task.context_files (files only) up to this total
    "review_inline_diff_kb": 120,   # larger diffs are truncated; the reviewer runs `git diff` for the rest
    "retry_diff_kb": 40,            # show a retry the rejected attempt's diff, up to this size (0 = off)
}

ENV_RECOVERED_MESSAGE = (
    "The orchestrator found that the environment (database, Docker or another local service) was down, "
    "waited until its health checks passed again, and is handing the task back to you. Your changes are "
    "still in the working tree. Continue the task, re-run the verification commands, and end with the "
    "structured result again.\n"
)

INTERRUPTED_NOTE = (
    "\n\n## Note: this task was already started\n"
    "A previous session working on this task was cut off by a usage limit on another account. Its partial "
    "changes are still in the working tree: look at `git status` and `git diff` first and continue from "
    "there instead of starting over.\n"
)

FIXUP_MESSAGE = (
    "The orchestrator checked your work and rejected it. Your changes are still in the working tree, "
    "nothing was reset. Fix the problem below, re-run the verification commands until they pass, and end "
    "with the structured result again. Never make a check pass by weakening it.\n\n"
)


class LimitExhausted(Exception):
    """The usage limit did not clear within max_limit_waits; the run should stop, not escalate."""


class EnvironmentDown(Exception):
    """defaults.healthcheck kept failing for max_health_waits; the run should stop, not blame the code."""

# Workers must never touch git history; the orchestrator owns commits. Nor may they schedule
# wake-ups: a `claude -p` worker that "checks back later" just sits idle while the clock runs.
DENIED_TOOLS = ",".join([
    "Bash(git push)", "Bash(git push *)", "Bash(git commit)", "Bash(git commit *)",
    "Bash(git reset *)", "Bash(git rebase *)", "Bash(git switch *)",
    "Bash(git checkout -b *)", "Bash(git worktree *)", "Bash(git merge *)",
    "ScheduleWakeup", "CronCreate",
])

RESULT_SCHEMA = {
    "type": "object",
    "required": ["status", "summary"],
    "properties": {
        "status": {"type": "string", "enum": ["done", "blocked", "failed"]},
        "summary": {"type": "string"},
        "notes_for_next_tasks": {"type": "string"},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "question": {"type": "string"},
        "recommended_answer": {"type": "string"},
    },
}

REVIEW_SCHEMA = {
    "type": "object",
    "required": ["verdict", "issues"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes_requested"]},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
}

LIMIT_RE = re.compile(
    r"usage limit|rate[ _-]?limit|\b429\b|overloaded|quota|limit (reached|resets?)|try again (at|later|in)",
    re.I,
)


# --------------------------------------------------------------------------- utils

def ts() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_dur(seconds: float) -> str:
    m = int(round(seconds / 60))
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def fmt_secs(seconds: float) -> str:
    """Like fmt_dur but with second resolution below a minute (for checks that take seconds)."""
    return f"{seconds:.1f}s" if seconds < 60 else fmt_dur(seconds)


def progress_line(counts: dict, total: int, cost: float, elapsed: float, ran: int, left: int) -> str:
    """One-line plan progress, logged after each task: done/total, other states, spend, time, ETA.

    ran = tasks run so far in this invocation, left = pending tasks still in scope; the ETA
    extrapolates this invocation's average time per task."""
    done = counts.get("done", 0)
    pct = int(100 * done / total) if total else 100
    others = ", ".join(f"{counts[k]} {k}" for k in ("failed", "blocked", "skipped", "pending") if counts.get(k))
    line = f"📊 progress: {done}/{total} tasks done ({pct}%)" + (f" · {others}" if others else "")
    line += f" · ${cost:.2f} spent · {fmt_dur(elapsed)} elapsed"
    if ran and left:
        line += f" · ~{fmt_dur(elapsed / ran * left)} left for {left} task{'s' if left != 1 else ''}"
    return line


def tail(text: str, n: int = 6000) -> str:
    text = text or ""
    return text if len(text) <= n else "…(truncated)…\n" + text[-n:]


def parse_limit_wait(text: str, now: dt.datetime | None = None):
    """Minutes to wait when a limit message states a reset time ("try again in 25 minutes",
    "resets at 3am"); None when it gives no usable time. Capped at 6 hours."""
    t = " ".join((text or "").lower().split())
    m = re.search(r"(?:try again|retry|reset\w*|available|wait)[^.\n]{0,40}?\bin (?:about |~)?(\d+)\s*"
                  r"(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        mins = n / 60 if unit.startswith("s") else n * 60 if unit.startswith("h") else n
        return max(1, min(int(mins) + 1, 6 * 60))
    m = re.search(r"reset\w*(?: at| by| around)? (\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", t)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if ampm:
            hour = hour % 12 + (12 if ampm == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        now = now or dt.datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += dt.timedelta(days=1)
        return max(1, min(int((target - now).total_seconds() / 60) + 1, 6 * 60))
    return None


STOP_KEY = "q"


class Logger:
    """Prints timestamped lines (and appends them to the log file). `footer` is drawn on the bottom row of
    the terminal, outside the scrolling region, so it stays put while everything else scrolls above it."""

    FOOTER_GAP = 2      # blank rows between the scrolling output and the footer

    def __init__(self, path: Path | None):
        self.path = path
        self.footer = ""
        self.pinned = False
        self._lock = threading.RLock()

    def _rows(self) -> int:
        return shutil.get_terminal_size((80, 24)).lines

    def _draw(self) -> None:
        rows = self._rows()
        sys.stdout.write(f"\0337\033[{rows};1H\033[2K\033[2m{self.footer}\033[0m\0338")
        sys.stdout.flush()

    def pin(self, text: str) -> None:
        """Reserve the bottom rows of the terminal for `text`."""
        if not sys.stdout.isatty():
            return
        with self._lock:
            rows, reserve = self._rows(), self.FOOTER_GAP + 1
            if not self.pinned:
                sys.stdout.write("\n" * reserve)      # scroll existing output up to make room
            self.footer, self.pinned = text, True
            sys.stdout.write(f"\033[1;{rows - reserve}r\033[{rows - reserve};1H")
            self._draw()

    def set_footer(self, text: str) -> None:
        with self._lock:
            self.footer = text
            if self.pinned:
                self._draw()

    def unpin(self) -> None:
        with self._lock:
            if not self.pinned:
                return
            rows = self._rows()
            self.pinned, self.footer = False, ""
            sys.stdout.write(f"\033[r\033[{rows};1H\033[2K")
            sys.stdout.flush()

    def __call__(self, msg: str) -> None:
        line = f"[{ts()}] {msg}"
        with self._lock:
            print(line, flush=True)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


class StopKey:
    """Watches the terminal for STOP_KEY (no Enter needed). Ctrl+C keeps working as usual."""

    def __init__(self, log: Logger):
        self.log, self.requested, self._old, self._fd = log, False, None, None
        self._done = threading.Event()

    def start(self) -> None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
        try:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)          # unlike raw mode, keeps Ctrl+C -> SIGINT
        except Exception:  # noqa: BLE001
            self._old = None
            return
        self.log.pin(self._help())
        signal.signal(signal.SIGWINCH, lambda *_: self.log.pin(self.log.footer))
        threading.Thread(target=self._watch, daemon=True).start()

    def _help(self) -> str:
        if self.requested:
            return "⏳ stopping once the running task is finished (Ctrl+C to stop immediately)"
        return f"Ctrl+C to stop immediately, '{STOP_KEY}' to stop when the running task is finished"

    def _watch(self) -> None:
        import select
        while not self._done.is_set():
            try:
                if select.select([sys.stdin], [], [], 0.2)[0]:
                    ch = os.read(self._fd, 1).decode(errors="ignore")
                    if ch.lower() == STOP_KEY and not self.requested:
                        self.requested = True
                        self.log("stop requested: finishing the running task, then stopping")
                        self.log.set_footer(self._help())
            except Exception:  # noqa: BLE001
                return

    def close(self) -> None:
        self._done.set()
        if self._old is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)
            self._old = None
        self.log.unpin()


def _split_env_prefix(tokens):
    """Split leading VAR=value tokens off a command: (['A=1','B=2','claude'] -> ({'A':'1','B':'2'}, ['claude']))."""
    env = {}
    while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
        k, v = tokens[0].split("=", 1)
        env[k] = os.path.expandvars(os.path.expanduser(v))
        tokens = tokens[1:]
    return env, tokens


def _shell_alias(name: str):
    """Expansion of the shell alias `name` as defined in the user's interactive shell, or None."""
    shell = os.environ.get("SHELL") or "/bin/zsh"
    try:
        out = subprocess.run([shell, "-ic", f"alias -- {shlex.quote(name)}"], capture_output=True,
                             text=True, timeout=20, stdin=subprocess.DEVNULL).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("alias "):          # bash: alias name='...'
            line = line[len("alias "):]
        if line.startswith(name + "="):
            try:
                return shlex.split(line[len(name) + 1:])[0]
            except (ValueError, IndexError):
                return None
    return None


def resolve_claude(spec: str, _depth: int = 0):
    """Turn --claude-bin into (argv_prefix, extra_env).

    Accepts a binary name/path, a command with env assignments
    ("CLAUDE_CONFIG_DIR=~/.claude-work claude"), or the name of a shell alias such as
    `claude-work` (looked up in your interactive shell, since aliases are invisible to subprocesses).
    """
    env, argv = _split_env_prefix(shlex.split(spec))
    if not argv:
        raise SystemExit(f"invalid --claude-bin {spec!r}")
    exe = os.path.expanduser(argv[0])
    if shutil.which(exe) or Path(exe).exists():
        return [exe] + argv[1:], env
    if _depth < 3 and len(argv) == 1:
        expansion = _shell_alias(argv[0])
        if expansion:
            inner_argv, inner_env = resolve_claude(expansion, _depth + 1)
            return inner_argv, {**inner_env, **env}
    raise SystemExit(f"'{argv[0]}' is not a program on PATH or a shell alias "
                     f"(shell functions are not supported; use a command like "
                     f"\"CLAUDE_CONFIG_DIR=~/.claude-x claude\")")


def split_accounts(spec: str):
    """--claude-bin may list several accounts, comma-separated ("claude,claude-personal"): the run
    switches to the next one when the current one hits its usage limit instead of sleeping."""
    parts = [p.strip() for p in (spec or "").split(",") if p.strip()]
    return parts or ["claude"]


def child_env() -> dict:
    """Environment for workers, verify and setup commands.

    HERDR_* variables are removed so that herdr's Claude Code integration hooks
    (if installed) don't fire inside `claude -p` workers and overwrite the state
    that autopilot itself reports for its pane.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}


def run(cmd, cwd, check=True, timeout=None, input_text=None, shell=False, extra_env=None):
    p = subprocess.run(
        cmd, cwd=str(cwd), input=input_text, capture_output=True, text=True,
        timeout=timeout, shell=shell, executable="/bin/bash" if shell else None,
        env={**child_env(), **(extra_env or {})},
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {cmd}\n{p.stdout}\n{p.stderr}")
    return p


CHANGED_FILES = "{changed_files}"
MAX_CHANGED_ARG = 100_000   # bytes of file names we are willing to put on one command line


def dedupe(items):
    return list(dict.fromkeys(items))


def expand_cmd(cmd, files):
    """Substitute {changed_files}. Returns (command, None) or (None, reason it has to be skipped).

    `files` is None when the change set cannot be determined. A command without the placeholder is
    returned unchanged. Skipping is safe because the full tier and the final gate still run."""
    if CHANGED_FILES not in cmd:
        return cmd, None
    if files is None:
        return None, "cannot determine the changed files"
    if not files:
        return None, "no changed files"
    joined = " ".join(shlex.quote(f) for f in files)
    if len(joined) > MAX_CHANGED_ARG:
        return None, f"{len(files)} changed files do not fit on a command line"
    return cmd.replace(CHANGED_FILES, joined), None


KILL_GRACE_S = 5   # seconds a stopped check gets to exit on SIGTERM before it is SIGKILLed


def _signal_group(p, sig) -> bool:
    """Send `sig` to the process group of `p` (the shell and everything it spawned); False if it is gone."""
    try:
        os.killpg(p.pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _group_alive(p) -> bool:
    p.poll()    # reaps the shell once it exits, so a zombie leader does not keep its group "alive"
    return _signal_group(p, 0)


def _kill_groups(procs, grace=None):
    """Stop checks: SIGTERM to each group, then SIGKILL to whatever is still there after `grace` seconds.

    SIGTERM comes first so programs can clean up after themselves. git deletes its `index.lock` on
    SIGTERM but leaves it behind on SIGKILL, and a leftover lock makes every later `git add` fail."""
    grace = KILL_GRACE_S if grace is None else grace
    live = [p for p in procs if p.poll() is None and _signal_group(p, signal.SIGTERM)]
    deadline = time.monotonic() + grace
    while live and time.monotonic() < deadline:
        time.sleep(0.05)
        live = [p for p in live if _group_alive(p)]
    for p in live:
        _signal_group(p, signal.SIGKILL)


def _kill_group(p):
    _kill_groups([p])


def run_checks(cmds, cwd, timeout_s, parallel=True, fail_fast=True, max_parallel=0):
    """Run shell commands and return one result per command, in input order.

    Each result: {"cmd", "state", "rc", "out", "secs"} with state one of ok / failed / timeout /
    cancelled (killed because another command failed first) / notrun (never started, same reason).
    With parallel=True all commands start together, so the wall time is that of the slowest one;
    with fail_fast the first failure kills the others. Sequential mode stops at the first failure.
    max_parallel > 0 caps how many run at once (heavy suites that each saturate the CPU).
    """
    results = [{"cmd": c, "state": "notrun", "rc": None, "out": "", "secs": 0.0, "cancelled": False}
               for c in cmds]
    procs, lock, stop = {}, threading.Lock(), threading.Event()

    def one(i):
        r = results[i]
        with lock:
            if stop.is_set():   # set only by a fail-fast failure or by kill_all()
                return
            r["state"] = "running"
            p = procs[i] = subprocess.Popen(
                r["cmd"], cwd=str(cwd), shell=True, executable="/bin/bash", stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                env=child_env(), start_new_session=True,
            )
        t0 = time.time()
        try:
            out, _ = p.communicate(timeout=timeout_s)
            state = "ok" if p.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            _kill_group(p)
            out, _ = p.communicate()
            state = "timeout"
        victims = []
        with lock:
            if r["cancelled"]:
                # Stopped because another check failed. Whatever it exited with (a program may exit 0 on
                # SIGTERM), it did not finish, so it never counts as a pass.
                state = "cancelled"
            r.update(state=state, rc=p.returncode, out=out or "", secs=time.time() - t0)
            if fail_fast and state in ("failed", "timeout"):
                stop.set()
                for j, q in procs.items():
                    if j != i and results[j]["state"] == "running":
                        results[j]["cancelled"] = True
                        victims.append(q)
        _kill_groups(victims)   # outside the lock: the SIGTERM grace period must not hold up other checks

    def kill_all():
        # Ctrl+C: the checks run in their own sessions and never see the terminal's SIGINT.
        with lock:
            stop.set()
            victims = list(procs.values())
        _kill_groups(victims)

    width = min(len(cmds), 8, max_parallel if max_parallel and max_parallel > 0 else 8)
    if parallel and width > 1:
        # kill_all() must run before the pool's __exit__, which would wait for the running checks
        with concurrent.futures.ThreadPoolExecutor(max_workers=width) as pool:
            try:
                list(pool.map(one, range(len(cmds))))
            except BaseException:
                kill_all()
                raise
    else:
        try:
            for i in range(len(cmds)):
                one(i)
        except BaseException:
            kill_all()
            raise
    return results


def format_check_failures(results, shown, timeout_s, limit=6000):
    """Message for the worker: every failed command with the tail of its output."""
    bad = [(shown[i], r) for i, r in enumerate(results) if r["state"] in ("failed", "timeout")]
    per = max(1500, limit // max(1, len(bad)))
    chunks = []
    for label, r in bad:
        head = f"$ {label}\n" + (f"(timed out after {fmt_secs(timeout_s)})" if r["state"] == "timeout"
                                 else f"(exit {r['rc']})")
        chunks.append(head + "\n" + tail(r["out"], per))
    n_other = sum(1 for r in results if r["state"] in ("cancelled", "notrun"))
    if n_other:
        chunks.append(f"({n_other} other check(s) were cancelled or not run because of the failure above)")
    return "\n\n".join(chunks)


def parse_json_output(stdout: str):
    """`claude -p --output-format json` prints one JSON object; fall back to the last JSON line."""
    stdout = (stdout or "").strip()
    candidates = [stdout] + [ln for ln in reversed(stdout.splitlines()) if ln.startswith("{")]
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except Exception:  # noqa: BLE001
            continue
    return None


def parse_stream_result(lines):
    """Return the final `result` event from stream-json output, if any."""
    for line in reversed(lines):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            return obj
    return None


def describe_event(ev: dict, show_tools: bool = False):
    """Human-readable messages for one worker event, for the live view.

    By default only the model's own words are shown (its reasoning and running commentary); the raw
    tool calls (Bash commands, file paths, ...) are noise and appear only with `stream_tools`."""
    if ev.get("type") != "assistant":
        return []
    indent = "↳ " if ev.get("parent_tool_use_id") else ""
    out = []
    for block in (ev.get("message") or {}).get("content") or []:
        kind = block.get("type")
        if kind == "thinking" and (block.get("thinking") or "").strip():
            out.append(f"{indent}💭 " + " ".join(block["thinking"].split())[:600])
        elif kind == "text" and (block.get("text") or "").strip():
            out.append(f"{indent}💬 " + " ".join(block["text"].split())[:600])
        elif kind == "tool_use" and show_tools:
            inp = block.get("input") or {}
            detail = next((str(inp[k]) for k in ("description", "command", "file_path", "pattern", "path",
                                                   "url", "query", "prompt") if inp.get(k)), "")
            detail = " ".join(detail.split())[:110]
            out.append(f"{indent}🔧 {block.get('name', '?')} {detail}".rstrip())
    return out


def wrap_live(msg: str, prefix: str = "   │ ", max_lines: int = 4, stamp: bool = True):
    """Wrap one live-view message to the terminal width; continuation lines align under the text.
    With `stamp`, the first line starts with the current time (HH:MM:SS) in place of the leading indent."""
    first = f"{dt.datetime.now():%H:%M:%S} │ " if stamp else prefix
    pad = " " * (len(first) - 2) + "│ " if stamp else prefix
    width = max(50, shutil.get_terminal_size((110, 24)).columns - len(first) - 1)
    lines = textwrap.wrap(msg, width=width, subsequent_indent="   ", break_long_words=True) or [msg]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][:width - 1].rstrip() + "…"
    return [(first if i == 0 else pad) + ln for i, ln in enumerate(lines)]


class Herdr:
    """Best-effort reporting to herdr (https://herdr.dev) when running inside a herdr pane."""

    SOURCE = "autopilot"
    AGENT = "autopilot"

    def __init__(self, disabled=False):
        self.bin = os.environ.get("HERDR_BIN_PATH")
        self.pane = os.environ.get("HERDR_PANE_ID")
        self.enabled = (not disabled and os.environ.get("HERDR_ENV") == "1"
                        and bool(self.bin) and bool(self.pane))

    def _call(self, *args):
        if not self.enabled:
            return None
        try:
            return subprocess.run([self.bin, *args], capture_output=True, text=True, timeout=10)
        except Exception:  # noqa: BLE001  — herdr must never break the run
            return None

    @staticmethod
    def _seq():
        return str(time.time_ns() // 1000)

    def report(self, state, message=None, resume_argv=None):
        args = ["pane", "report-agent", self.pane, "--source", self.SOURCE, "--agent", self.AGENT,
                "--state", state, "--seq", self._seq()]
        if message:
            args += ["--message", message[:200]]
        if resume_argv:
            args += ["--"] + resume_argv
        self._call(*args)

    def title(self, text, summary=None):
        args = ["pane", "report-metadata", self.pane, "--source", "autopilot-display",
                "--title", text[:80], "--seq", self._seq()]
        if summary:
            args += ["--token", f"summary={summary[:80]}"]
        self._call(*args)

    def notify(self, title, body, sound="done"):
        self._call("notification", "show", title[:80], "--body", body[:300], "--sound", sound)

    def release(self):
        self._call("pane", "release-agent", self.pane, "--source", self.SOURCE, "--agent", self.AGENT,
                   "--seq", self._seq())


class KeepAwake:
    """Keeps a Mac from idle-sleeping while the run lasts: a sleeping Mac pauses every worker, check
    and usage-limit wait. Runs `caffeinate -i -w <our pid>`, so caffeinate also ends by itself when this
    process dies, even on a crash or SIGKILL. A no-op on other systems or without caffeinate."""

    def __init__(self):
        self.proc = None

    def start(self) -> bool:
        exe = shutil.which("caffeinate") if sys.platform == "darwin" else None
        if not exe:
            return False
        try:
            # Own session: Ctrl+C in the terminal must not end it while the run saves its state.
            self.proc = subprocess.Popen([exe, "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
        except OSError:
            return False
        return True

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p is None or p.poll() is not None:
            return
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


GIT_INDEX_LOCK_IN_ERROR = re.compile(r"'([^'\n]*index\.lock)'")   # "Unable to create '…/index.lock': File exists"
GIT_LOCK_WAIT_S = 15    # how long an index.lock in the way may take to go away before git() gives up
GIT_LOCK_MIN_AGE_S = 2  # a younger lock is still being used: don't even look for its owner

# Where module-level helpers report what they did; the Runner points it at its log.
_note = print


def set_note(fn):
    global _note
    _note = fn


def _lsof(args):
    """stdout of `lsof args` ("" when nothing matched), or None when lsof is missing or fails."""
    try:
        p = subprocess.run(["lsof", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode in (0, 1) else None   # 1 = nothing matched


def _checkout_of_index_lock(lock: Path):
    """The working tree whose index `lock` guards, or None for a layout this does not know."""
    admin = lock.parent
    link = admin / "gitdir"             # a linked worktree's admin dir: points at <worktree>/.git
    if link.is_file():
        target = Path(link.read_text(encoding="utf-8").strip())
        return Path(os.path.realpath(admin / target)).parent   # an absolute target replaces admin
    if admin.name == ".git":
        return Path(os.path.realpath(admin.parent))
    return None


def git_lock_abandoned(lock: Path) -> bool:
    """True only when nothing can still own `lock`, an index.lock.

    git keeps a lock file open while it holds it, except while `git commit` runs its hooks (the index
    lock is closed then, but that git process still runs in the checkout). So: no process has the file
    open AND no git process has its working directory in that checkout. Without lsof, or for a layout
    this does not recognise, nothing is ever declared abandoned."""
    top = _checkout_of_index_lock(lock) if lock.name == "index.lock" else None
    if top is None:
        return False
    holders = _lsof(["-t", "--", str(lock)])
    if holders is None or holders.strip():
        return False
    cwds = _lsof(["-a", "-c", "git", "-d", "cwd", "-Fn"])
    if cwds is None:
        return False
    for line in cwds.splitlines():
        if line.startswith("n"):
            d = Path(os.path.realpath(line[1:]))
            if d == top or top in d.parents:
                return False
    return True


def clear_git_lock(lock: Path, wait_s=None) -> bool:
    """A git command failed because `lock` exists. True when it is gone now and the command can be retried.

    A lock owned by a live git goes away by itself within moments, so this waits up to `wait_s`. A lock
    nothing owns any more (its git was SIGKILLed, ran out of memory, or the machine lost power) would
    fail every git command in the checkout until someone deletes it, so it is deleted
    (git_lock_abandoned says when that is certain)."""
    wait_s = GIT_LOCK_WAIT_S if wait_s is None else wait_s
    deadline = time.monotonic() + wait_s
    while True:
        try:
            age = time.time() - lock.stat().st_mtime
        except FileNotFoundError:
            return True
        if age >= GIT_LOCK_MIN_AGE_S and git_lock_abandoned(lock):
            try:
                lock.unlink()
            except FileNotFoundError:
                pass
            _note(f"removed a stale git lock left behind by a git process that was killed: {lock}")
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def git(cwd, *args, check=True) -> str:
    cmd = ["git", *args]
    p = run(cmd, cwd, check=False)
    lock = GIT_INDEX_LOCK_IN_ERROR.search(p.stderr) if p.returncode != 0 else None
    if lock and clear_git_lock(Path(cwd) / lock.group(1)):
        p = run(cmd, cwd, check=False)
        lock = GIT_INDEX_LOCK_IN_ERROR.search(p.stderr) if p.returncode != 0 else None
    if check and p.returncode != 0:
        hint = (f"\n{lock.group(1)} is still there. If no git command is running in that checkout, a git process "
                "that was killed left it behind: delete it and rerun the same command.") if lock else ""
        raise RuntimeError(f"command failed ({p.returncode}): {cmd}\n{p.stdout}\n{p.stderr}{hint}")
    return p.stdout.strip()


PLAN_ROOT = ".autopilot"
PLAN_LOGS = {"PROGRESS.md": "# Progress log\n", "DECISIONS.md": "# Decisions made by workers\n"}


def ignore_plan_dirs(plan_dir: Path) -> list:
    """Keep plans out of git for good: add `.autopilot/` (and the plan's own directory when it lives
    elsewhere) to the repo's .git/info/exclude. That file is local and shared by every worktree of
    the repo, so no tracked file changes and nothing under it is ever committed or pushed.
    Returns the repo-relative patterns that were added."""
    repo = Path(git(plan_dir, "rev-parse", "--show-toplevel"))
    rel = plan_dir.resolve().relative_to(repo.resolve())
    wanted = [f"/{PLAN_ROOT}/"]
    if rel.parts and rel.parts[0] != PLAN_ROOT:
        wanted.append(f"/{rel.as_posix()}/")
    exclude = Path(git(repo, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = repo / exclude
    have = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    added = [w for w in wanted if w not in have]
    if added:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as f:
            f.write("\n" + "\n".join(added) + "\n")
    return added


# --------------------------------------------------------------------------- plan

def load_plan(tasks_path: Path):
    errors, warnings = [], []
    try:
        plan = json.loads(tasks_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return None, None, [f"cannot parse {tasks_path}: {e}"], []

    d = {**DEFAULTS, **plan.get("defaults", {})}
    d["reviewer"] = {**DEFAULTS["reviewer"], **plan.get("defaults", {}).get("reviewer", {})}

    pid = plan.get("plan_id", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", pid or ""):
        errors.append("plan_id is required and may only contain letters, digits, . _ -")
    tasks = plan.get("tasks") or []
    if not tasks:
        errors.append("tasks is empty")
    ids = [t.get("id") for t in tasks]
    if len(ids) != len(set(ids)) or not all(ids):
        errors.append("every task needs a unique, non-empty id")
    idset = set(ids)

    def cmd_list(where, obj, key):
        v = obj.get(key)
        if v is not None and not (isinstance(v, list) and all(isinstance(c, str) and c for c in v)):
            errors.append(f"{where}: '{key}' must be a list of non-empty command strings")

    for key in ("verify", "full_verify", "final_verify", "setup", "healthcheck"):
        cmd_list("defaults", d, key)
    for key in ("full_verify_every", "verify_max_parallel", "verify_flaky_retries", "max_health_waits",
                "inline_context_kb", "retry_diff_kb"):
        n = d.get(key)
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            errors.append(f"defaults: '{key}' must be an integer >= 0")
    for key in ("healthcheck_timeout_seconds", "healthcheck_wait_minutes"):
        if isinstance(d[key], bool) or not isinstance(d[key], (int, float)) or d[key] <= 0:
            errors.append(f"defaults: '{key}' must be a positive number")
    if not isinstance(d["verify_timeout_minutes"], (int, float)) or d["verify_timeout_minutes"] <= 0:
        errors.append("defaults: 'verify_timeout_minutes' must be a positive number")
    for key in ("verify_parallel", "verify_fail_fast", "verify_cache", "stream_tools"):
        if not isinstance(d[key], bool):
            errors.append(f"defaults: '{key}' must be true or false")

    uses_changed = any(CHANGED_FILES in c for c in (d.get("verify") or []) if isinstance(c, str))
    for t in tasks:
        tid = t.get("id")
        for key in ("title", "instructions"):
            if not t.get(key):
                errors.append(f"{tid}: missing '{key}'")
        for dep in t.get("depends_on", []):
            if dep not in idset:
                errors.append(f"{tid}: depends_on unknown task {dep}")
        cmd_list(str(tid), t, "verify")
        for key in ("skip_default_verify", "full_verify"):
            if t.get(key) is not None and not isinstance(t[key], bool):
                errors.append(f"{tid}: '{key}' must be true or false")
        own = [c for c in (t.get("verify") or []) if isinstance(c, str)]
        uses_changed = uses_changed or any(CHANGED_FILES in c for c in own)
        effective = own + ([] if t.get("skip_default_verify") else list(d.get("verify") or []))
        if not effective:
            warnings.append(f"{tid}: no verify commands — only the worker's self-report will be checked")
        if t.get("full_verify") and not d.get("full_verify"):
            warnings.append(f"{tid}: full_verify is true but defaults.full_verify is empty")
        if not t.get("acceptance"):
            warnings.append(f"{tid}: no acceptance criteria")
        m = t.get("model", d["model"])
        if m not in MODEL_LADDER and m not in ("opus", "sonnet", "haiku", "fable"):
            warnings.append(f"{tid}: model '{m}' is not in the known ladder; escalation will only bump effort")
    if uses_changed and not (d.get("full_verify") or d.get("final_verify")):
        warnings.append("verify uses {changed_files} but there is no full_verify / final_verify command: "
                        "nothing will run the whole suite. Add defaults.full_verify (or final_verify)")
    if d.get("verify") and not d.get("full_verify") and not uses_changed and len(tasks) >= 6:
        warnings.append(f"defaults.verify runs in full after each of the {len(tasks)} tasks, and every worker "
                        "runs it too. If it contains the whole test suite or a build, keep only cheap checks "
                        "there (typecheck, lint, tests of {changed_files}) and move the rest to "
                        "defaults.full_verify with full_verify_every 3-4; the final gate still runs everything")
    spec = tasks_path.parent / "SPEC.md"
    if not spec.exists():
        errors.append(f"missing {spec}")
    if not errors:
        try:
            topo_order(tasks)
        except ValueError as e:
            errors.append(str(e))
    return plan, d, errors, warnings


def topo_order(tasks):
    by_id = {t["id"]: t for t in tasks}
    indeg = {t["id"]: len(t.get("depends_on", [])) for t in tasks}
    order, ready = [], [t["id"] for t in tasks if indeg[t["id"]] == 0]
    while ready:
        tid = ready.pop(0)
        order.append(by_id[tid])
        for t in tasks:
            if tid in t.get("depends_on", []):
                indeg[t["id"]] -= 1
                if indeg[t["id"]] == 0:
                    ready.append(t["id"])
    if len(order) != len(tasks):
        raise ValueError("dependency cycle in tasks")
    return order


# What a task asks for. Recorded when it is done, so an edit made afterwards can be flagged:
# a done task is never run again, so editing it changes nothing (a follow-up task is needed).
FINGERPRINT_KEYS = ("instructions", "acceptance", "verify")


def task_fingerprint(task) -> str:
    blob = json.dumps({k: task.get(k) for k in FINGERPRINT_KEYS}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def plan_drift(plan, state) -> list:
    """How tasks.json was edited since the run started, as warnings: done tasks whose definition
    changed (they are not redone) and tasks with run state that are no longer in the plan."""
    tasks = {t.get("id"): t for t in (plan or {}).get("tasks") or []}
    notes = []
    for tid, s in ((state or {}).get("tasks") or {}).items():
        t, status = tasks.get(tid), s.get("status")
        if t is None:
            notes.append(f"{tid} ({status}) is no longer in tasks.json; its run state is set aside"
                         + ("; its commit stays on the branch (removing a done task does not undo it)"
                            if status == "done" else ""))
        elif status == "done" and s.get("fingerprint") and s["fingerprint"] != task_fingerprint(t):
            notes.append(f"{tid} is done, but its instructions / acceptance / verify changed since. Done tasks "
                         "are never run again, so the edit has no effect: add a follow-up task for the change")
    return notes


PUBLISH_METHODS = ("merge", "ff", "squash", "rebase", "pr")


def describe_publication(rec) -> str:
    """One line for REPORT.md / status: how and where the finished branch was published."""
    into, commit, pr = rec.get("into", "?"), rec.get("commit", "?"), rec.get("pr")
    text = {"merge": f"merged into `{into}` ({commit})",
            "ff": f"fast-forwarded `{into}` to {commit}",
            "squash": f"squash-merged into `{into}` as {commit}",
            "rebase": f"rebased onto `{into}` (now at {commit})",
            "pr": f"pull request opened against `{into}`, not merged yet: {pr}"}.get(rec.get("method"), "?")
    if pr and rec.get("method") != "pr":
        text += f" via {pr}"
    return f"{text} on {rec.get('at', '?')}" + (" (recorded with --force)" if rec.get("forced") else "")


def _family(model):
    for i, fam in enumerate(MODEL_RANK):
        if fam in model:
            return i
    return None


def clamp(model, effort, d):
    """Enforce defaults.max_model / max_effort; unknown models are treated as over the cap."""
    cap_m, cap_e = d.get("max_model"), d.get("max_effort")
    if cap_m:
        fm, fc = _family(model), _family(cap_m)
        if fc is not None and (fm is None or fm > fc):
            model = cap_m
    if cap_e and effort in EFFORT_LADDER and cap_e in EFFORT_LADDER \
            and EFFORT_LADDER.index(effort) > EFFORT_LADDER.index(cap_e):
        effort = cap_e
    return model, effort


def pick_model(task, d, attempt):
    model = task.get("model", d["model"])
    effort = task.get("effort", d["effort"])
    if attempt <= 1:
        return model, effort
    esc = task.get("escalate_to") or d.get("escalate_to")
    if esc:
        return esc.get("model", model), esc.get("effort", effort)
    # automatic ladder: stronger model first, then more effort
    if model in MODEL_LADDER and MODEL_LADDER.index(model) < len(MODEL_LADDER) - 1:
        return MODEL_LADDER[MODEL_LADDER.index(model) + 1], "high" if effort in ("low", "medium") else effort
    if effort in EFFORT_LADDER and EFFORT_LADDER.index(effort) < EFFORT_LADDER.index("xhigh"):
        return model, EFFORT_LADDER[EFFORT_LADDER.index(effort) + 1]
    return model, effort


# --------------------------------------------------------------------------- runner

class Runner:
    def __init__(self, tasks_path: Path, args):
        self.args = args
        self.tasks_path = tasks_path
        self.plan_dir = tasks_path.parent
        self.repo = Path(git(self.plan_dir, "rev-parse", "--show-toplevel"))
        self.rel = self.plan_dir.relative_to(self.repo)
        self.plan_excl = f":(exclude){self.rel.as_posix()}"   # pathspec: leave the plan directory alone
        self.plan, self.d, errors, warnings = load_plan(tasks_path)
        if errors:
            raise SystemExit("Plan is invalid:\n  " + "\n  ".join(errors))
        self.pid = self.plan["plan_id"]
        self.run_dir = self.plan_dir / "run"
        self.log = Logger(None if args.dry_run else self.run_dir / "autopilot.log")
        set_note(self.log)
        for w in warnings:
            self.log("warning: " + w)
        self.wt = self.repo.parent / f"{self.repo.name}.autopilot-{self.pid}"
        self.branch = f"autopilot/{self.pid}"
        self.state_path = self.run_dir / "state.json"
        self.crashed = False            # set by _load_state when a task was mid-run last time
        self.state = self._load_state()
        # One entry per account (--claude-bin "claude,claude-personal"): {"label", "argv", "env"}.
        self.accounts = [{"label": spec, "argv": [spec], "env": {}} if args.dry_run else
                         {"label": spec, **dict(zip(("argv", "env"), resolve_claude(spec)))}
                         for spec in split_accounts(args.claude_bin)]
        self.acct = 0                   # index of the account in use
        self.limited_until = {}         # account index -> epoch seconds its usage limit is expected to reset
        self.session_acct = {}          # session id -> account index (a session only resumes on its account)
        self.herdr = Herdr(disabled=args.dry_run)
        self.awake = KeepAwake()
        self.current = ""               # short description of what is running, for herdr
        self._elapsed_base = self.state["elapsed_seconds"]   # time from earlier invocations
        self._run_t0 = time.time()

    # ---- state
    def _load_state(self):
        st = {"plan_id": None, "total_cost_usd": 0.0, "elapsed_seconds": 0.0, "tasks": {}}
        if self.state_path.exists():
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
        st["plan_id"] = self.plan["plan_id"]
        st.setdefault("elapsed_seconds", 0.0)
        st.setdefault("first_started_at", ts())
        for w in plan_drift(self.plan, st):
            self.log("warning: plan changed: " + w)
        # Tasks taken out of tasks.json (a revised plan) keep their history and cost under
        # removed_tasks, so they no longer hold back the final gate; a task id that comes back gets
        # its old state back. Their cost stays in total_cost_usd.
        ids = [t["id"] for t in self.plan["tasks"]]
        removed = st.get("removed_tasks", {})
        for tid in ids:
            if tid not in st["tasks"] and tid in removed:
                st["tasks"][tid] = removed.pop(tid)
        for tid, s in st["tasks"].items():
            if s["status"] == "running":
                s["status"] = "pending"
                self._refund_attempt(s)
                self.crashed = True     # its leftovers in the worktree get discarded
        for tid in [x for x in st["tasks"] if x not in ids]:
            removed[tid] = st["tasks"].pop(tid)
        if removed:
            st["removed_tasks"] = removed
        else:
            st.pop("removed_tasks", None)
        for t in self.plan["tasks"]:
            s = st["tasks"].setdefault(t["id"], {"status": "pending", "attempts": 0, "cost_usd": 0.0, "history": []})
            if s["status"] == "done" and not s.get("fingerprint"):
                s["fingerprint"] = task_fingerprint(t)   # state from before fingerprints: take it as is
            if getattr(self.args, "retry_failed", False) and s["status"] in ("failed", "blocked", "skipped"):
                s.update(status="pending", attempts=0)
                s.pop("reason", None)
        return st

    @staticmethod
    def _refund_attempt(s):
        """Give back an attempt that was cut short (Ctrl+C, crash, server restart) so the rerun
        uses the same model/effort instead of escalating."""
        h = s.get("history") or []
        if h and "outcome" not in h[-1] and s.get("attempts", 0) > 0:
            h.pop()
            s["attempts"] -= 1

    def save(self):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        # Active run time, summed over invocations (downtime between resumes is not counted).
        self.state["elapsed_seconds"] = round(self._elapsed_base + time.time() - self._run_t0, 1)
        self.state["updated_at"] = ts()
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.state_path)
        self.write_report()

    # ---- worktree
    def ensure_worktree(self):
        ignore_plan_dirs(self.plan_dir)
        if git(self.repo, "ls-files", "--", str(self.rel)):
            self.log(f"warning: {self.rel.as_posix()} is already tracked by git, so ignoring it has no effect "
                     f"there. Untrack it with `git rm -r --cached {self.rel.as_posix()}` (autopilot itself "
                     "never commits it).")

        created = False
        if not self.wt.exists():
            base = self.plan.get("base_branch") or git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
            has_branch = run(["git", "rev-parse", "--verify", "--quiet", self.branch], self.repo, check=False).returncode == 0
            if has_branch:
                git(self.repo, "worktree", "add", str(self.wt), self.branch)
            else:
                git(self.repo, "worktree", "add", "-b", self.branch, str(self.wt), base)
            created = True
            if not has_branch:
                self.state["base_commit"] = git(self.wt, "rev-parse", "HEAD")   # for {changed_files} in the final gate
            self.log(f"created worktree {self.wt} on branch {self.branch} (from {base})")
        elif git(self.wt, "status", "--porcelain", "--", ".", self.plan_excl):
            if self.crashed or self.args.force_clean:
                # Leftovers of an unverified attempt from a run that was killed (e.g. herdr server
                # restart or reboot); they were never committed, so discarding them is safe.
                self.log("discarding uncommitted leftovers from the interrupted attempt")
                self.reset_clean()
            else:
                raise SystemExit(
                    f"Worktree {self.wt} has uncommitted changes. Commit them there yourself, "
                    "or rerun with --force-clean to discard them."
                )

        # The plan is ignored by git, so a fresh worktree does not have it: copy it in (SPEC.md,
        # tasks.json, anything else in the plan directory) on every run so edits are picked up.
        # PROGRESS.md / DECISIONS.md are only seeded, never overwritten, since the worktree owns them.
        self.wt_plan = self.wt / self.rel
        self.wt_plan.mkdir(parents=True, exist_ok=True)
        for src in self.plan_dir.rglob("*"):
            relp = src.relative_to(self.plan_dir)
            if src.is_dir() or relp.parts[0] == "run":
                continue
            dst = self.wt_plan / relp
            if relp.name in PLAN_LOGS and dst.exists():
                continue
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        for name, header in PLAN_LOGS.items():
            p = self.wt_plan / name
            if not p.exists():
                p.write_text(header, encoding="utf-8")

        # A failed setup leaves a half-prepared worktree; remember that so the next run retries it
        # instead of silently skipping setup because the worktree already exists.
        marker = Path(git(self.wt, "rev-parse", "--absolute-git-dir")) / "autopilot-setup-failed"
        if created or marker.exists():
            if not created:
                self.log("previous setup failed; running setup again")
            marker.write_text("setup did not complete\n")
            for cmd in self.d["setup"]:
                self.log(f"setup: {cmd}")
                p = run(cmd, self.wt, check=False, shell=True, timeout=self.d["verify_timeout_minutes"] * 60)
                if p.returncode != 0:
                    raise SystemExit(f"setup command failed: {cmd}\n{tail(p.stdout + p.stderr)}\n"
                                     "Fix the setup command and rerun; setup will be retried.")
            marker.unlink()

    def stage(self):
        """Stage everything in the worktree except the plan directory, which is local-only: it is
        git-ignored, and the pathspec keeps it out even if a branch from an older version tracks it."""
        git(self.wt, "add", "-A")
        git(self.wt, "reset", "-q", "--", str(self.rel), check=False)

    def reset_clean(self):
        git(self.wt, "reset", "--hard", "-q", "HEAD")
        git(self.wt, "clean", "-fdq")

    # ---- claude
    def worker_env(self, acct):
        """Environment of a claude session. BASH_MAX_TIMEOUT_MS lets a worker run a verification command
        in the foreground for as long as the orchestrator would allow it, instead of starting it in the
        background and polling it with sleep (the Bash tool's own cap is 10 minutes)."""
        env = {**child_env(), **self.accounts[acct]["env"]}
        env.setdefault("BASH_MAX_TIMEOUT_MS", str(int(self.d["verify_timeout_minutes"] * 60_000)))
        return env

    def _spawn(self, cmd, text_in, out_path, timeout_s, live, acct=0):
        """Run a worker, tee its stdout to out_path, print a live view, kill the group on timeout."""
        err_path = out_path.with_suffix(".stderr.txt")
        with open(err_path, "w", encoding="utf-8") as err_f, open(out_path, "w", encoding="utf-8") as out_f:
            proc = subprocess.Popen(cmd, cwd=str(self.wt), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=err_f, text=True, env=self.worker_env(acct),
                                    start_new_session=True)
            timed_out = threading.Event()

            def kill():
                timed_out.set()
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    time.sleep(10)
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            timer = threading.Timer(timeout_s, kill)
            timer.daemon = True
            timer.start()
            try:
                proc.stdin.write(text_in)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            lines = []
            live_log = self.run_dir / "live.log"
            with open(live_log, "a", encoding="utf-8") as live_f:
                for line in proc.stdout:
                    lines.append(line)
                    out_f.write(line)
                    if not live or not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    for msg in describe_event(ev, bool(self.d.get("stream_tools"))):
                        print("\n".join(wrap_live(msg)), flush=True)
                        live_f.write(f"[{ts()}] {self.current} {msg}\n")
            proc.wait()
            timer.cancel()
        stderr = err_path.read_text(encoding="utf-8")
        if timed_out.is_set():
            return -1, lines, stderr + "\nTIMEOUT: worker exceeded its time limit"
        return proc.returncode, lines, stderr

    def _free_account(self, preferred=None):
        """Index of an account that is not waiting for a usage-limit reset (preferring `preferred`,
        then the one in use), or None when every account is limited."""
        now = time.time()
        free = [i for i in range(len(self.accounts)) if self.limited_until.get(i, 0) <= now]
        for i in (preferred, self.acct):
            if i in free:
                return i
        return free[0] if free else None

    def claude_call(self, *, prompt, model, effort, schema, rules_file, budget, tag,
                    permission_mode=None, allowed_tools=None, timeout_min=None,
                    resume_sid=None, prev_total=0.0, fresh_prompt=None, resume_note=INTERRUPTED_NOTE):
        """Runs claude -p; on usage/rate limits switches account or waits. Returns (data|None, raw, cost_delta).

        resume_sid continues an existing session (fix-up rounds); prev_total is what that session had
        already reported as total_cost_usd, so only the new spend is counted. A session can only be
        resumed on the account that created it, so when that account is limited and another one is
        free the call starts a new session there with fresh_prompt (default: `prompt` for a new
        session; without it a resumed call waits for its own account). resume_note is appended to the
        fresh prompt when an interrupted session already did part of the work. Raises LimitExhausted
        when the limit does not clear within max_limit_waits sleeps."""
        model, effort = clamp(model, effort, self.d)
        waits, cost, text_in = 0, 0.0, prompt
        fresh = fresh_prompt if fresh_prompt is not None else (None if resume_sid else prompt)
        noted = False
        while True:
            if resume_sid:
                own = self.session_acct.get(resume_sid, self.acct)
                acct = own if self.limited_until.get(own, 0) <= time.time() else None
                if acct is None and fresh is not None:
                    acct = self._free_account()
                    if acct is not None:
                        self.log(f"{tag}: {self.accounts[own]['label']} is at its usage limit; continuing "
                                 f"in a new session on {self.accounts[acct]['label']}")
                        resume_sid, prev_total, text_in = None, 0.0, fresh
                reset_at = self.limited_until.get(own, 0)
            else:
                acct = self._free_account()
                if acct is not None and acct != self.acct:
                    self.log(f"{tag}: switching to {self.accounts[acct]['label']} "
                             f"({self.accounts[self.acct]['label']} is at its usage limit)")
                reset_at = min(self.limited_until.values()) if self.limited_until else 0
            if acct is None:
                if waits >= self.d["max_limit_waits"]:
                    raise LimitExhausted(f"{tag}: usage limit still in place after {waits} waits")
                waits += 1
                wait_min = max(1, int(round((reset_at - time.time()) / 60)))
                self.log(f"{tag}: usage/rate limit hit, sleeping {wait_min} min "
                         f"(wait {waits}/{self.d['max_limit_waits']})")
                self.herdr.report("working", f"{self.current}: waiting {wait_min} min for usage limit reset")
                time.sleep(max(0.0, reset_at - time.time()))
                continue
            self.acct = acct
            stream = bool(self.d.get("stream", True))
            cmd = [
                *self.accounts[acct]["argv"], "-p",
                "--model", model, "--effort", effort,
                "--permission-mode", permission_mode or self.d["permission_mode"],
                "--permission-prompts", "none",
                "--output-format", "stream-json" if stream else "json",
                "--json-schema", json.dumps(schema),
                "--append-system-prompt-file", str(rules_file),
                "--max-budget-usd", str(budget),
                "--disallowedTools", DENIED_TOOLS,
            ]
            if stream:
                cmd.append("--verbose")
            if allowed_tools:
                cmd += ["--allowedTools", allowed_tools]
            cmd += list(self.d["extra_args"])
            if resume_sid:
                cmd += ["--resume", resume_sid]
            logs = self.run_dir / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            n = len(list(logs.glob(f"{tag}-*.jsonl")))
            out_path = logs / f"{tag}-{n}.jsonl"
            rc, lines, stderr = self._spawn(cmd, text_in, out_path,
                                            (timeout_min or self.d["timeout_minutes"]) * 60, live=stream, acct=acct)
            stdout = "".join(lines)
            data = parse_stream_result(lines) if stream else None
            if data is None:
                data = parse_json_output(stdout)
            if isinstance(data, dict):
                total = float(data.get("total_cost_usd") or 0)
                # Claude Code >= 2.1.277 reports the cumulative session cost on --resume (older
                # versions restart at zero). A resumed process always makes at least one API call,
                # so a cumulative total strictly grows; anything else is this process's own spend.
                cost += total - prev_total if total > prev_total else total
                prev_total = total
                if data.get("session_id"):
                    self.session_acct[data["session_id"]] = acct
            raw = f"{stdout}\n{stderr}"
            errored = rc != 0 or (isinstance(data, dict) and data.get("is_error"))
            # Only look for limit messages in stderr and the final result, never in tool output
            # (a worker reading code about rate limiting must not look like a usage limit).
            limit_text = tail(stderr + "\n" + "".join(lines[-2:]) + "\n" + str((data or {}).get("result", "")), 4000)
            if errored and LIMIT_RE.search(limit_text):
                wait_min = parse_limit_wait(limit_text) or self.d["limit_wait_minutes"]
                self.limited_until[acct] = time.time() + wait_min * 60
                self.log(f"{tag}: usage/rate limit hit on {self.accounts[acct]['label']} "
                         f"(resets in about {wait_min} min)")
                if isinstance(data, dict) and data.get("session_id"):
                    resume_sid = data["session_id"]
                    text_in = "You were interrupted by a usage/rate limit. Continue the task exactly where you left off."
                    if fresh is not None and resume_note and not noted:
                        fresh, noted = fresh + resume_note, True
                continue
            if errored:
                return None, raw, cost
            return data, raw, cost

    # ---- verification
    def wants_full(self, task, done_before=None):
        """Does this task's verification include the heavy tier (defaults.full_verify)?

        task.full_verify true/false decides; otherwise every full_verify_every-th completed task does."""
        flag = task.get("full_verify")
        if flag is not None:
            return bool(flag)
        every = int(self.d["full_verify_every"] or 0)
        if every <= 0:
            return False
        if done_before is None:
            done_before = sum(1 for s in self.state["tasks"].values() if s["status"] == "done")
        return (done_before + 1) % every == 0

    def check_list(self, task):
        """(fast, heavy): fast commands the worker should run itself, heavy ones only the orchestrator runs."""
        fast = list(task.get("verify", []))
        if not task.get("skip_default_verify"):
            fast += self.d["verify"]
        fast = dedupe(fast)
        heavy = [c for c in dedupe(self.d["full_verify"]) if c not in fast] if self.wants_full(task) else []
        return fast, heavy

    def _is_plan_log(self, path):
        rel = self.rel.as_posix()
        return path == rel or path.startswith(rel + "/")

    def tree_key(self):
        """Fingerprint of the content of the worktree (tracked + untracked, not ignored files), ignoring
        the plan directory (the orchestrator itself appends to the logs in it). Equal key = a passed check is still valid."""
        self.stage()
        entries = git(self.wt, "ls-files", "-s").splitlines()
        keep = [e for e in entries if not self._is_plan_log(e.split("\t", 1)[-1])]
        return hashlib.sha256("\n".join(keep).encode()).hexdigest()

    def base_commit(self):
        b = self.state.get("base_commit")
        if b:
            return b
        base = self.plan.get("base_branch")
        if base:
            r = run(["git", "merge-base", "HEAD", base], self.wt, check=False)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        return None

    def changed_files(self, base):
        """Files added, copied, modified or renamed in the worktree relative to `base` (None if unknown)."""
        if not base:
            return None
        self.stage()
        out = git(self.wt, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", base)
        return [f for f in out.split("\0") if f and not self._is_plan_log(f)]

    def run_verify(self, cmds, base, label):
        """Run check commands against the current worktree. Returns (ok, message for the worker).

        Applies {changed_files}, skips commands that already passed on this exact tree, and runs
        the rest in parallel (defaults.verify_parallel / verify_fail_fast)."""
        d = self.d
        key = self.tree_key() if d["verify_cache"] else None
        cache = self.state.setdefault("verify_cache", {})
        files = self.changed_files(base) if any(CHANGED_FILES in c for c in cmds) else None
        todo, n_cached = [], 0                      # todo: (shown, expanded, cache key)
        for raw in cmds:
            cmd, why = expand_cmd(raw, files)
            if cmd is None:
                self.log(f"{label}: skipped `{raw}` ({why})")
                continue
            ck = hashlib.sha256(f"{cmd}\0{key}".encode()).hexdigest() if key else None
            if ck and ck in cache:
                n_cached += 1
                self.log(f"{label}: ✓ `{raw}` (cached: tree unchanged since it last passed)")
                continue
            todo.append((raw, cmd, ck))
        if not todo:
            self.log(f"{label}: 🔍 verification passed ({n_cached} check(s), all cached)" if n_cached
                     else f"{label}: 🔍 verification: nothing to check")
            return True, ""
        timeout_s = d["verify_timeout_minutes"] * 60
        mode = "in parallel" if d["verify_parallel"] and len(todo) > 1 else "sequentially"
        self.log(f"{label}: 🔍 verification started: {len(todo)} check(s) {mode}"
                 + (f", {n_cached} cached" if n_cached else ""))
        t0 = time.time()
        results = run_checks([c for _, c, _ in todo], self.wt, timeout_s,
                             parallel=d["verify_parallel"], fail_fast=d["verify_fail_fast"],
                             max_parallel=d["verify_max_parallel"])
        for (raw, _, ck), r in zip(todo, results):
            mark = {"ok": "✓", "failed": "✗", "timeout": "✗"}.get(r["state"])
            if mark:
                self.log(f"{label}: {mark} `{raw}` ({fmt_secs(r['secs'])})")
            if r["state"] == "ok" and ck:
                cache[ck] = ts()
        results = self._retry_flaky(todo, results, timeout_s, label, cache)
        while len(cache) > 500:                     # keep state.json small; oldest entries go first
            cache.pop(next(iter(cache)))
        took = fmt_secs(time.time() - t0)
        if all(r["state"] == "ok" for r in results):
            self.log(f"{label}: 🔍 verification passed in {took}")
            return True, ""
        n_bad = sum(1 for r in results if r["state"] in ("failed", "timeout"))
        self.log(f"{label}: 🔍 verification FAILED in {took} ({n_bad} failing check(s))")
        return False, format_check_failures(results, [raw for raw, _, _ in todo], timeout_s)

    def _retry_flaky(self, todo, results, timeout_s, label, cache):
        """Re-run failed checks one at a time, on a quieter machine, before calling the work broken.

        Parallel suites can push the load so high that timing-sensitive tests time out; sending such a
        failure to the worker costs a fix-up round or a full retry on a stronger model. A check that
        fails and then passes alone is accepted, recorded under "flaky" in state.json and REPORT.md,
        and not cached, so the final gate runs it again. Timeouts are not retried (a hang would
        cost another full timeout); checks cancelled by the failure run again so the verdict is complete."""
        failed = [i for i, r in enumerate(results) if r["state"] == "failed"]
        if not failed or any(r["state"] == "timeout" for r in results):
            return results
        for round_ in range(int(self.d["verify_flaky_retries"])):
            idx = [i for i in failed if results[i]["state"] != "ok"] + \
                  [i for i, r in enumerate(results) if r["state"] in ("cancelled", "notrun")]
            if not idx:
                break
            self.log(f"{label}: re-running {len(idx)} check(s) one at a time to rule out flakiness"
                     + (f" (round {round_ + 1})" if round_ else ""))
            again = run_checks([todo[i][1] for i in idx], self.wt, timeout_s, parallel=False, fail_fast=True)
            for i, r in zip(idx, again):
                if r["state"] == "notrun":
                    continue
                raw, _, ck = todo[i]
                first = results[i]
                if r["state"] == "ok" and first["state"] == "failed":
                    self.log(f"{label}: ⚠️ `{raw}` failed, then passed when run alone ({fmt_secs(r['secs'])}): "
                             "accepted, recorded as flaky")
                    flaky = self.state.setdefault("flaky", [])
                    flaky.append({"at": ts(), "where": label, "cmd": raw, "output": tail(first["out"], 1500)})
                    del flaky[:-50]
                else:
                    mark = "✓" if r["state"] == "ok" else "✗"
                    self.log(f"{label}: {mark} `{raw}` ({fmt_secs(r['secs'])}, re-run)")
                    if r["state"] == "ok" and ck:
                        cache[ck] = ts()
                results[i] = r
            if any(results[i]["state"] in ("failed", "timeout") for i in idx):
                break
        return results

    def healthy(self):
        """(ok, failure text) of defaults.healthcheck; (True, "") when none is configured."""
        cmds = list(self.d["healthcheck"])
        if not cmds:
            return True, ""
        timeout_s = float(self.d["healthcheck_timeout_seconds"])
        res = run_checks(cmds, self.wt, timeout_s, parallel=False, fail_fast=True)
        if all(r["state"] == "ok" for r in res):
            return True, ""
        return False, format_check_failures(res, cmds, timeout_s, limit=2000)

    def wait_healthy(self, where):
        """Block while the environment is down. Returns True if it was down and came back, False if it
        was fine (or no healthcheck is configured). Raises EnvironmentDown after max_health_waits."""
        ok, out = self.healthy()
        if ok:
            return False
        wait_min, n_max = self.d["healthcheck_wait_minutes"], int(self.d["max_health_waits"])
        self.log(f"{where}: 🩺 environment health check FAILED; not the code's fault, so nothing is retried "
                 f"or escalated while it is down\n{tail(out, 1200)}")
        for n in range(1, n_max + 1):
            self.log(f"{where}: 🩺 waiting {wait_min} min for the environment (wait {n}/{n_max})")
            self.herdr.report("blocked", f"{self.current}: environment down ({self.d['healthcheck'][0]} "
                              f"fails), waiting; fix it and the run continues", resume_argv=self.resume_argv())
            time.sleep(wait_min * 60)
            ok, out = self.healthy()
            if ok:
                self.log(f"{where}: 🩺 environment healthy again")
                self.herdr_progress(f"{self.current}: environment back, continuing")
                return True
        raise EnvironmentDown(f"environment health check still failing after {n_max} waits "
                              f"of {wait_min} min:\n{tail(out, 1500)}")

    def verify(self, task, start_head):
        fast, heavy = self.check_list(task)
        if heavy:
            self.log(f"{task['id']}: full verification checkpoint ({len(heavy)} extra command(s))")
        return self.run_verify(fast + heavy, start_head, task["id"])

    def final_commands(self):
        return dedupe(self.d.get("final_verify") or (list(self.d["verify"]) + list(self.d["full_verify"])))

    def final_gate(self):
        """Once every task is done: verify the finished branch as a whole. Returns True/False, or None
        when there is nothing to run. The result is recorded in state.json and REPORT.md."""
        cmds = self.final_commands()
        if not cmds:
            return None
        self.herdr_progress("final verification")
        self.current = "final verification"
        self.log(f"all tasks done; running final verification ({len(cmds)} command(s))")
        ok, out = self.run_verify(cmds, self.base_commit(), "final")
        self.state["final_verify"] = {"ok": ok, "at": ts(), "commit": git(self.wt, "rev-parse", "--short", "HEAD"),
                                      "output": "" if ok else out}
        self.log("final verification " + ("passed" if ok else
                 "FAILED; every task passed its own gate, so look for an interaction between tasks "
                 f"(`git bisect` on {self.branch} with the failing command)"))
        self.save()
        return ok

    def review(self, task, start_head):
        self.stage()
        stat = git(self.wt, "diff", "--cached", "--stat", start_head)
        diff = git(self.wt, "diff", "--cached", start_head)
        cap = int(self.d["review_inline_diff_kb"]) * 1024
        if len(diff) > cap:
            diff = diff[:cap] + (f"\n…(diff truncated at {cap // 1024} KB; the files above are the hot spots. "
                                 f"Run `git diff --cached {start_head} -- <path>` for any file you need in full)…")
        prompt = (
            f"Review task {task['id']}: {task['title']}\n\n"
            f"Spec: {self.rel.as_posix()}/SPEC.md\n\nInstructions given to the worker:\n{task['instructions']}\n\n"
            "Acceptance criteria:\n" + "\n".join(f"- {a}" for a in task.get("acceptance", [])) +
            f"\n\nDiff stat:\n{stat}\n\nStaged diff:\n{diff}\n"
        )
        r = self.d["reviewer"]
        self.log(f"{task['id']}: 🧐 review started ({r['model'].replace('claude-', '')}/{r['effort']})")
        data, raw, cost = self.claude_call(
            prompt=prompt, model=r["model"], effort=r["effort"], schema=REVIEW_SCHEMA,
            rules_file=PROMPTS_DIR / "reviewer.md", budget=r["max_budget_usd"], tag=f"{task['id']}-review",
            permission_mode="dontAsk", timeout_min=30, resume_note="",
            allowed_tools="Read,Grep,Glob,Bash(git diff *),Bash(git show *),Bash(git log *)",
        )
        so = (data or {}).get("structured_output") or {}
        if not so:
            self.log(f"{task['id']}: reviewer produced no verdict; accepting on verification alone")
            return True, [], cost, "reviewer unavailable"
        if so.get("verdict") == "approve":
            self.log(f"{task['id']}: 🧐 review approved")
        return so.get("verdict") == "approve", so.get("issues", []), cost, None

    # ---- one task
    def _plan_file(self, name, limit_kb, tail_only=False):
        """Contents of a plan file for inlining into the prompt; None if missing or too big."""
        try:
            text = (self.wt_plan / name).read_text(encoding="utf-8")
        except OSError:
            return None
        if len(text) > limit_kb * 1024:
            return tail(text, limit_kb * 1024) if tail_only else None
        return text

    def worker_rules(self):
        """System-prompt file for worker sessions: prompts/worker.md, plus SPEC.md when it is small
        enough to inline. The spec is the same for every task of the run, so in the system prompt it
        is part of the prefix that later sessions read from the prompt cache instead of paying for it
        again (in the task message it would be re-written to the cache by every session)."""
        spec = self._plan_file("SPEC.md", int(self.d["inline_spec_kb"] or 0))
        if spec is None:
            return PROMPTS_DIR / "worker.md", False
        path = self.run_dir / "worker-rules.md"
        text = ((PROMPTS_DIR / "worker.md").read_text(encoding="utf-8")
                + f"\n\n# SPEC.md of plan `{self.pid}` (`{self.rel.as_posix()}/SPEC.md`)\n\n"
                "The spec below is binding for every task of this plan.\n\n" + spec)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return path, True

    def _context_contents(self, task):
        """Current contents of the task's context_files (files only, not directories), up to
        inline_context_kb in total, so the worker does not spend its first turns reading them."""
        budget = int(self.d["inline_context_kb"] or 0) * 1024
        out = []
        for f in task.get("context_files") or []:
            p = self.wt / f
            try:
                if not p.is_file() or p.stat().st_size > budget:
                    continue
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            budget -= len(text.encode("utf-8"))
            fence = "~~~~~" if "~~~~" in text else "~~~~"
            out.append(f"### `{f}`\n{fence}\n{text.rstrip()}\n{fence}")
        return out

    def build_prompt(self, task, feedback, prev_diff=None):
        rel = self.rel.as_posix()
        _, spec_in_system = self.worker_rules()
        files = f"`{rel}/SPEC.md`, `{rel}/PROGRESS.md`, `{rel}/DECISIONS.md`"
        parts = [
            f"# Autopilot task {task['id']}: {task['title']}",
            (f"Plan `{self.pid}`. The spec is in your system prompt; the progress log and decisions log are "
             f"included at the end of this message (files: {files}). Do not re-read them unless a log is "
             "marked truncated.")
            if spec_in_system else f"Plan `{self.pid}`. Read first: {files}.",
            "## What to do\n" + task["instructions"],
        ]
        if task.get("acceptance"):
            parts.append("## Acceptance criteria\n" + "\n".join(f"- {a}" for a in task["acceptance"]))
        if task.get("context_files"):
            parts.append("## Files likely relevant\n" + "\n".join(f"- `{f}`" for f in task["context_files"]))
        fast, heavy = self.check_list(task)
        if fast:
            parts.append("## Verification (run these yourself before you finish; the orchestrator re-runs them and all must pass)\n"
                         + "\n".join(f"- `{c}`" for c in fast))
        if heavy:
            parts.append("## Checked by the orchestrator only\n"
                         "These heavy checks run after you finish, together with the ones above. You do not need to "
                         "run them yourself unless you are chasing a failure they would catch; a failure is sent back "
                         "to you.\n" + "\n".join(f"- `{c}`" for c in heavy))
        if self.d["healthcheck"]:
            parts.append("## If the environment breaks\n"
                         "If a check fails because the environment is down (database or Docker not reachable, a local "
                         "service not running) rather than because of your code, do not try to repair infrastructure "
                         "or wait for it: return status \"blocked\" at once and say what is down. The orchestrator "
                         "runs its own health checks, waits for the environment to recover and then hands the task "
                         "back to this same session.")
        if any(CHANGED_FILES in c for c in fast + heavy):
            parts.append(f"`{CHANGED_FILES}` in a command stands for the space-separated, shell-quoted list of files "
                         "this task added or changed (for example from `git status --porcelain`); substitute it when "
                         "you run the command yourself. If it would be empty the orchestrator skips that command.")
        if feedback:
            parts.append("## A previous attempt at this task was rejected\n"
                         "The working tree was reset to the last good commit. Avoid repeating the problem below.\n\n"
                         + feedback)
        if feedback and prev_diff:
            parts.append("## The rejected attempt's diff (reference only)\n"
                         "This is what the previous attempt wrote before it was rejected for the reason above; none of it "
                         "is in the tree any more. Reuse the parts that are right instead of rediscovering them, but "
                         "judge every line yourself: the attempt was rejected, and the cause may be anywhere in it.\n\n"
                         "~~~~diff\n" + prev_diff.rstrip() + "\n~~~~")
        ctx = self._context_contents(task)
        if ctx:
            parts.append("## Contents of the relevant files at the start of this task\n"
                         "Already read for you; you still have to open a file with the Read tool before editing it.\n\n"
                         + "\n\n".join(ctx))
        if spec_in_system:
            parts.append("## PROGRESS.md (what earlier tasks did)\n" + (self._plan_file("PROGRESS.md", 12, True) or ""))
            parts.append("## DECISIONS.md\n" + (self._plan_file("DECISIONS.md", 8, True) or ""))
        return "\n\n".join(parts) + "\n"

    def attempt_diff(self, tid, attempt, start_head):
        """Save the diff of a rejected attempt (before the tree is reset) and return it, bounded by
        retry_diff_kb, for the next attempt's prompt; None when off or empty."""
        cap = int(self.d["retry_diff_kb"] or 0) * 1024
        if not cap:
            return None
        self.stage()
        diff = git(self.wt, "diff", "--cached", start_head, "--", ".", self.plan_excl, check=False)
        if not diff.strip():
            return None
        path = self.run_dir / "logs" / f"{tid}-a{attempt}.diff"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(diff + "\n", encoding="utf-8")
        if len(diff) > cap:
            stat = git(self.wt, "diff", "--cached", "--stat", start_head, check=False)
            diff = (f"(diff of {len(diff) // 1024} KB truncated to {cap // 1024} KB; diff stat first)\n{stat}\n\n"
                    + diff[:cap] + "\n…(truncated)…")
        return diff

    def gate(self, task, start_head, entry, account):
        """Orchestrator-side checks of a worker's 'done'. Returns (ok, problem, outcome)."""
        ok, out = self.verify(task, start_head)
        if not ok and self.wait_healthy(task["id"]):
            # The environment was down, so that failure says nothing about the code: check again.
            ok, out = self.verify(task, start_head)
        if not ok:
            return False, "Verification failed:\n" + out, "verify-failed"
        if task.get("review", self.d["review"]):
            approved, issues, rcost, note = self.review(task, start_head)
            account(rcost)
            if note:
                entry["review_note"] = note
            if not approved:
                self.log(f"{task['id']}: 🧐 review requested changes ({len(issues)} issue(s))")
                return False, "A reviewer requested changes:\n" + "\n".join(f"- {i}" for i in issues), "review-rejected"
        return True, "", ""

    def commit_task(self, task, attempt, model, effort, so, summary):
        """Commit the task, then append to PROGRESS.md. Returns (ok, problem).
        PROGRESS.md lives in the git-ignored plan directory, so it is not part of the commit; the
        commit is allowed to be empty (e.g. a read-only review task) so every task still gets one."""
        tid = task["id"]
        self.stage()
        c = run(["git", "commit", "--allow-empty", "-m", f"{self.pid}({tid}): {task['title']}", "-m", summary[:3000]],
                self.wt, check=False)
        if c.returncode != 0:
            return False, "The git pre-commit hook rejected the change:\n" + tail(c.stdout + c.stderr, 3000)
        with (self.wt_plan / "PROGRESS.md").open("a", encoding="utf-8") as f:
            f.write(f"\n## {tid} — {task['title']}\n- Done on attempt {attempt} ({model}, {effort})\n"
                    f"- Summary: {summary}\n")
            if so.get("notes_for_next_tasks"):
                f.write(f"- Notes for next tasks: {so['notes_for_next_tasks']}\n")
            for dcs in so.get("decisions", []):
                f.write(f"- Decision: {dcs}\n")
        self.mirror_plan_back()
        return True, ""

    def mirror_plan_back(self):
        """Copy what workers wrote in the plan directory (PROGRESS.md, DECISIONS.md, REVIEW.md, ...)
        back to the plan directory of the main checkout, so it can be read there. The inputs
        (SPEC.md, tasks.json) always flow the other way and are never overwritten."""
        for src in self.wt_plan.rglob("*"):
            relp = src.relative_to(self.wt_plan)
            if src.is_dir() or relp.parts[0] == "run" or relp.as_posix() in ("SPEC.md", self.tasks_path.name):
                continue
            dst = self.plan_dir / relp
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def _resume(self, *, task, model, effort, rules, tag, data, message, first_prompt):
        """Hand a message back to the worker's own session (fix-up round, environment recovered).
        If that session's account is at its usage limit, a new session on another account gets the
        original task message plus this one instead."""
        fresh = (first_prompt + "\n\n## Your work so far\nAn earlier session did this task; its changes are "
                 "still in the working tree (see `git status` and `git diff`). The orchestrator then sent it "
                 "this message, which is now yours to act on:\n\n" + message)
        return self.claude_call(
            prompt=message, model=model, effort=effort, schema=RESULT_SCHEMA, rules_file=rules, tag=tag,
            # --max-budget-usd counts only this process's spend, not the resumed session's past.
            budget=float(self.d["fixup_budget_usd"]), timeout_min=self.d["fixup_timeout_minutes"],
            resume_sid=data.get("session_id"), prev_total=float(data.get("total_cost_usd") or 0),
            fresh_prompt=fresh,
        )

    def run_task(self, task):
        tid, st = task["id"], self.state["tasks"][task["id"]]
        st["status"] = "running"
        self.save()
        feedback = st.get("last_feedback")
        prev_diff = st.get("last_diff")
        max_fixups = int(task.get("fixups", self.d["fixups"]))
        budget = float(task.get("max_budget_usd", self.d["max_budget_usd"]))
        while st["attempts"] < task.get("max_attempts", self.d["max_attempts"]):
            # A broken environment is not the code's fault: wait for it before the attempt counts.
            self.wait_healthy(tid)
            st["attempts"] += 1
            attempt = st["attempts"]
            model, effort = pick_model(task, self.d, attempt)
            self.reset_clean()
            start_head = git(self.wt, "rev-parse", "HEAD")
            self.log(f"{tid} {task['title']} · attempt {attempt}: {model} / {effort}")
            self.current = f"{tid} a{attempt}"
            label = f"{tid} {task['title']} · attempt {attempt} · {model.replace('claude-', '')}/{effort}"
            self.herdr_progress(label)
            started = time.time()
            entry = {"attempt": attempt, "model": model, "effort": effort, "cost_usd": 0.0, "fixups": 0,
                     "started_at": dt.datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M:%S"),
                     "minutes": 0.0, "session_id": None}
            st["history"].append(entry)

            def account(cost):
                st["cost_usd"] += cost
                self.state["total_cost_usd"] += cost
                entry["cost_usd"] = round(entry["cost_usd"] + cost, 4)

            def finish(outcome):
                entry["outcome"] = outcome
                entry["minutes"] = round((time.time() - started) / 60, 1)
                self.save()

            rules, _ = self.worker_rules()
            first_prompt = self.build_prompt(task, feedback, prev_diff)
            try:
                data, raw, cost = self.claude_call(
                    prompt=first_prompt, model=model, effort=effort,
                    schema=RESULT_SCHEMA, rules_file=rules, budget=budget,
                    tag=f"{tid}-a{attempt}", timeout_min=task.get("timeout_minutes"),
                )
            except LimitExhausted:
                # Nothing of this attempt is usable; give it back so the resume does not escalate.
                st["history"].pop()
                st["attempts"] -= 1
                st["status"] = "pending"
                self.save()
                raise
            account(cost)
            entry["session_id"] = (data or {}).get("session_id")

            fixups, env_resumes = 0, 0
            while True:
                # One worker result per iteration: the first from a fresh session, later ones from
                # fix-up rounds in the same session. Leaving this loop means reset + next attempt.
                if data is None:
                    feedback = "The session crashed, timed out or hit its budget cap:\n" + tail(raw, 3000)
                    self.log(f"{tid}: session error")
                    finish("error")
                    break
                so = data.get("structured_output") or {}
                status = so.get("status", "unreported")
                summary = so.get("summary") or tail(data.get("result", ""), 1500)

                if status == "blocked" and data.get("session_id") and env_resumes < 2 and self.wait_healthy(tid):
                    # The worker was stuck on a database/Docker/service outage that is now over.
                    env_resumes += 1
                    self.log(f"{tid}: the worker reported blocked while the environment was down; "
                             "it is back, so the task goes back to the same session")
                    try:
                        data, raw, cost = self._resume(task=task, model=model, effort=effort, rules=rules,
                                                       tag=f"{tid}-a{attempt}-env{env_resumes}", data=data,
                                                       message=ENV_RECOVERED_MESSAGE, first_prompt=first_prompt)
                    except LimitExhausted:
                        st["status"] = "pending"
                        finish("limit")
                        raise
                    account(cost)
                    continue
                if status == "blocked":
                    st.update(status="blocked", question=so.get("question", summary),
                              recommended_answer=so.get("recommended_answer", ""))
                    self.log(f"{tid}: BLOCKED — {st['question']}")
                    self.reset_clean()
                    finish("blocked")
                    return
                if status == "failed":
                    feedback = "The previous worker gave up and reported:\n" + summary
                    finish("worker-failed")
                    break

                ok, problem, outcome = self.gate(task, start_head, entry, account)
                if ok:
                    ok, problem = self.commit_task(task, attempt, model, effort, so, summary)
                    outcome = "" if ok else "commit-hook-failed"
                if ok:
                    st.update(status="done", summary=summary, commit=git(self.wt, "rev-parse", "--short", "HEAD"),
                              fingerprint=task_fingerprint(task))
                    st.pop("last_feedback", None)
                    st.pop("last_diff", None)
                    finish("done")
                    self.log(f"✅ {tid}: DONE ({st['commit']}, ${st['cost_usd']:.2f}, {fmt_dur(time.time() - started)})")
                    return

                if fixups < max_fixups and data.get("session_id"):
                    fixups += 1
                    entry["fixups"] = fixups
                    self.log(f"{tid}: {outcome}; asking the same session to fix it (fix-up {fixups}/{max_fixups})")
                    self.current = f"{tid} a{attempt} fix{fixups}"
                    self.herdr_progress(f"{label} · fix-up {fixups}")
                    try:
                        data, raw, cost = self._resume(task=task, model=model, effort=effort, rules=rules,
                                                       tag=f"{tid}-a{attempt}-fix{fixups}", data=data,
                                                       message=FIXUP_MESSAGE + problem, first_prompt=first_prompt)
                    except LimitExhausted:
                        st["status"] = "pending"
                        finish("limit")
                        raise
                    account(cost)
                    continue
                feedback = problem
                self.log(f"{tid}: {outcome}")
                finish(outcome)
                break

            # Keep what the rejected attempt wrote, so the next one can reuse the good parts.
            prev_diff = self.attempt_diff(tid, attempt, start_head)
            if prev_diff:
                st["last_diff"] = prev_diff
            else:
                st.pop("last_diff", None)

        st.update(status="failed", last_feedback=feedback)
        self.reset_clean()
        self.log(f"❌ {tid}: FAILED after {st['attempts']} attempts")
        self.save()

    # ---- whole plan
    def run_all(self):
        order = topo_order(self.plan["tasks"])
        only = set(self.args.only.split(",")) if self.args.only else None
        if self.args.dry_run:
            print(f"Plan {self.pid}: {len(order)} tasks, worktree would be {self.wt}, branch {self.branch}")
            print(f"  fix-ups per attempt: {self.d['fixups']} (same session, +${self.d['fixup_budget_usd']:.2f} "
                  f"budget each, {self.d['fixup_timeout_minutes']} min); then reset and escalate\n")
            d = self.d
            print(f"  verification: {'parallel' if d['verify_parallel'] else 'sequential'}"
                  f"{', fail-fast' if d['verify_fail_fast'] else ''}"
                  f"{', cached on unchanged tree' if d['verify_cache'] else ''}; "
                  f"full tier ({len(d['full_verify'])} cmd) every {d['full_verify_every'] or 'no'} task(s) "
                  f"or where task.full_verify; final gate: {len(self.final_commands())} cmd; "
                  f"failed checks re-run alone {d['verify_flaky_retries']}x before rejecting\n")
            print(f"  environment healthcheck: {len(d['healthcheck'])} cmd"
                  f"{' before every attempt and on failures' if d['healthcheck'] else ' (none: outages fail tasks)'}"
                  f"; accounts: {', '.join(a['label'] for a in self.accounts)}\n")
            started = self.state_path.exists()     # a plan that already ran: show where each task stands
            for i, t in enumerate(order):
                m, e = pick_model(t, self.d, 1)
                m2, e2 = pick_model(t, self.d, 2)
                deps = ",".join(t.get("depends_on", [])) or "-"
                tier = "full" if d["full_verify"] and self.wants_full(t, i) else "fast"
                if t.get("skip_default_verify"):
                    tier += "*"
                status = f"{self.state['tasks'][t['id']]['status']:<8} " if started else ""
                print(f"  {t['id']:<6} {status}{m}/{e:<7} (retry: {m2}/{e2})  verify={tier:<5} deps={deps}  {t['title']}")
            print("\n  verify=fast* means defaults.verify is skipped for that task (skip_default_verify)")
            return
        for a in self.accounts:
            version = run([*a["argv"], "--version"], self.repo, check=False, extra_env=a["env"])
            if version.returncode != 0:
                raise SystemExit(f"cannot run '{' '.join(a['argv'])} --version' (from --claude-bin {a['label']})")
        self.log(f"claude {version.stdout.strip()} — starting plan {self.pid}"
                 + (f" (accounts: {', '.join(a['label'] for a in self.accounts)})" if len(self.accounts) > 1 else ""))
        if self.herdr.enabled:
            self.log(f"herdr detected (pane {self.herdr.pane}): reporting state to the sidebar")
        if not getattr(self.args, "allow_sleep", False) and self.awake.start():
            atexit.register(self.awake.stop)
            self.log("keeping this Mac awake until the run ends (caffeinate; --allow-sleep turns this off). "
                     "Closing a MacBook's lid still puts it to sleep")
        self.herdr_progress("preparing worktree")
        self.ensure_worktree()
        self.state.pop("final_verify", None)    # stale once the plan is run again
        self.state.pop("stop_reason", None)
        self.save()
        self.stopkey = StopKey(self.log)
        self.stopkey.start()
        atexit.register(self.stopkey.close)
        run_started, ran = time.time(), 0
        try:
            while True:
                if self.stopkey.requested:
                    self.state["stop_reason"] = "stopped by you"
                    self.log("stopped as requested; rerun the same command to resume")
                    raise StopIteration
                progressed = False
                for t in order:
                    st = self.state["tasks"][t["id"]]
                    if st["status"] != "pending" or (only and t["id"] not in only):
                        continue
                    dep_status = {dd: self.state["tasks"][dd]["status"] for dd in t.get("depends_on", [])}
                    bad = [f"{k} {v}" for k, v in dep_status.items() if v in ("failed", "blocked", "skipped")]
                    if bad:
                        st.update(status="skipped", reason="dependency " + ", ".join(bad))
                        self.log(f"{t['id']}: skipped ({st['reason']})")
                        self.save()
                        continue
                    if any(v != "done" for v in dep_status.values()):
                        continue
                    if self.args.max_total_usd and self.state["total_cost_usd"] >= self.args.max_total_usd:
                        self.state["stop_reason"] = "budget"
                        self.log(f"total budget ${self.args.max_total_usd} reached; stopping")
                        raise StopIteration
                    self.run_task(t)
                    ran += 1
                    self.log_progress(run_started, ran, only)
                    self.herdr_progress(f"{t['id']} {self.state['tasks'][t['id']]['status']}")
                    progressed = True
                    break
                if not progressed:
                    break
        except StopIteration:
            pass
        except LimitExhausted as e:
            self.state["stop_reason"] = "usage limit"
            self.log(f"{e}; stopping instead of escalating. Rerun the same command once your usage limit resets.")
        except EnvironmentDown as e:
            # The interrupted attempt is given back (it says nothing about the code) and its unverified
            # changes are discarded, so the rerun starts the task again on the same model.
            for s in self.state["tasks"].values():
                if s["status"] == "running":
                    s["status"] = "pending"
                    self._refund_attempt(s)
            self.reset_clean()
            self.state["stop_reason"] = "environment down"
            self.state["environment_error"] = str(e)
            self.save()
            self.log(f"{e}\nstopping: fix the environment (see defaults.healthcheck), then rerun the same command")
        except KeyboardInterrupt:
            for s in self.state["tasks"].values():
                if s["status"] == "running":
                    s["status"] = "pending"
                    self._refund_attempt(s)
            self.save()
            self.stopkey.close()
            self.log("interrupted; state saved, rerun the same command to resume")
            self.herdr.release()
            sys.exit(130)
        if all(s["status"] == "done" for s in self.state["tasks"].values()) and not self.stopkey.requested:
            try:
                self.final_gate()
            except KeyboardInterrupt:
                self.stopkey.close()
                self.log("interrupted during final verification; rerun the same command to repeat it")
                self.herdr.release()
                sys.exit(130)
        self.save()
        self.stopkey.close()
        self.awake.stop()       # the Mac may sleep again while the pane waits for Enter
        summary = self.short_summary()
        self.log(f"finished. {summary}. Report: {self.run_dir / 'REPORT.md'}")
        if self.args.notify_cmd:
            run(self.args.notify_cmd, self.repo, check=False, shell=True, input_text=summary)
        self.finish_in_herdr(summary)

    # ---- publishing
    def _commit_of(self, ref):
        r = run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], self.repo, check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    def publish_problems(self):
        """Why the finished branch is not ready to be published (an empty list when it is)."""
        out = []
        not_done = [f"{tid} ({s['status']})" for tid, s in self.state["tasks"].items() if s["status"] != "done"]
        if not_done:
            out.append("tasks not done: " + ", ".join(not_done))
        fv = self.state.get("final_verify")
        if self.final_commands():
            head = self._commit_of(self.branch)
            if not fv:
                out.append(f"the final verification has not run; `autopilot run {self.tasks_path}` runs it")
            elif not fv["ok"]:
                out.append(f"the final verification failed at {fv['commit']}")
            elif head and self._commit_of(fv["commit"]) != head:
                out.append(f"the final verification passed at {fv['commit']}, but {self.branch} has moved to "
                           f"{head[:12]} since; `autopilot run {self.tasks_path}` runs it again")
        out += ["plan changed: " + w for w in plan_drift(self.plan, self.state)]
        return out

    def mark_published(self, a):
        """Record that the finished branch was merged into `a.into` (or opened as a PR against it):
        state.json gets `published`, PROGRESS.md an entry, and REPORT.md shows it from now on."""
        problems = self.publish_problems()
        if problems and not a.force:
            raise SystemExit("Not ready to publish:\n  " + "\n  ".join(problems)
                             + "\nFix that first, or pass --force to record it anyway.")
        into = a.into or self.plan.get("base_branch")
        if not into:
            raise SystemExit("--into is required: tasks.json has no base_branch")
        if a.method == "pr" and not a.pr:
            raise SystemExit("--method pr needs --pr <url>")
        head = self._commit_of(self.branch)
        rec = {"at": ts(), "method": a.method, "into": into,
               "tasks": [t["id"] for t in self.plan["tasks"] if self.state["tasks"][t["id"]]["status"] == "done"]}
        if head:
            rec["branch_head"] = head[:12]
        if a.pr:
            rec["pr"] = a.pr
        if a.method != "pr":
            tip = self._commit_of(into)
            if not tip:
                raise SystemExit(f"branch {into} not found")
            commit = self._commit_of(a.commit) if a.commit else tip
            if not commit:
                raise SystemExit(f"commit {a.commit} not found")
            if a.method in ("merge", "ff") and head and not a.force and \
                    run(["git", "merge-base", "--is-ancestor", head, tip], self.repo, check=False).returncode != 0:
                raise SystemExit(f"{self.branch} ({head[:12]}) is not merged into {into}. Merge it first, "
                                 "or pass the method you used (--method squash / rebase).")
            rec["commit"] = commit[:12]
        if problems:
            rec["forced"] = problems
        if self.state.get("published"):
            self.state.setdefault("earlier_publications", []).append(self.state["published"])
        self.state["published"] = rec

        # Bring back what workers wrote in the worktree's plan directory first: removing the worktree
        # deletes it (it is git-ignored). Then log the publication in both copies of PROGRESS.md.
        self.wt_plan = self.wt / self.rel
        if self.wt_plan.is_dir():
            self.mirror_plan_back()
        entry = (f"\n## Published — {rec['at']}\n- {describe_publication(rec)}\n"
                 f"- Tasks: {', '.join(rec['tasks']) or '-'}\n")
        for d in (self.plan_dir, self.wt_plan):
            if d.is_dir():
                p = d / "PROGRESS.md"
                with p.open("a", encoding="utf-8") as f:
                    f.write(("" if p.stat().st_size else PLAN_LOGS["PROGRESS.md"]) + entry)
        self.save()
        print(f"Recorded: {describe_publication(rec)}\nReport: {self.run_dir / 'REPORT.md'}")

    # ---- cleaning up
    def _worktree_registered(self):
        out = git(self.repo, "worktree", "list", "--porcelain")
        wt = os.path.realpath(self.wt)
        return any(os.path.realpath(line[9:]) == wt for line in out.splitlines() if line.startswith("worktree "))

    def unsaved_work(self):
        """Why removing the branch and worktree would lose work (an empty list when nothing would be lost).

        The branch is safe to delete when every commit on it is on another branch too (merged, or never
        moved past its base), or when it was published by squash / rebase and has not moved since."""
        out = []
        head = self._commit_of(self.branch)
        pub = self.state.get("published") or {}
        if head:
            unique = int(git(self.repo, "rev-list", "--count", head, "--not",
                             f"--exclude={self.branch}", "--branches", "--remotes"))
            squashed = pub.get("method") in ("squash", "rebase") and pub.get("branch_head") \
                and head.startswith(pub["branch_head"])
            if unique and not squashed:
                where = (f"a pull request was opened ({pub.get('pr')}) but its merge is not recorded: run "
                         "/autopilot-publish once it is merged" if pub.get("method") == "pr"
                         else "they were added after it was published" if pub
                         else "the plan is not published: /autopilot-publish merges it or opens a PR")
                out.append(f"{self.branch} has {unique} commit(s) that are on no other branch; {where}")
        if self.wt.exists() and self._worktree_registered():
            dirty = git(self.wt, "status", "--porcelain")
            if dirty:
                out.append(f"the worktree {self.wt} has uncommitted changes:\n    "
                           + "\n    ".join(dirty.splitlines()[:10]))
        return out

    def clean(self, a):
        """Remove everything the plan left behind: its herdr workspace, worktree, branch and, unless
        --keep-plan, the plan directory itself. Refuses while a run is active, and (unless --force)
        when that would lose work that is not on another branch."""
        runs = active_runs(self.plan_dir)
        if runs:
            raise SystemExit("A run of this plan is still active; stop it first:\n  " + "\n  ".join(runs))
        problems = self.unsaved_work()
        if problems and not a.force:
            raise SystemExit("Not removing it, that would lose work:\n  " + "\n  ".join(problems)
                             + "\nPublish it first, or pass --force to delete it anyway.")
        workspaces = herdr_workspaces(f"autopilot {self.pid}")
        has_wt = self.wt.exists() or self._worktree_registered()
        targets = ([f"herdr workspace '{w['label']}' ({w['workspace_id']})" for w in workspaces]
                   + ([f"worktree {self.wt}"] if has_wt else [])
                   + ([f"branch {self.branch}"] if self._commit_of(self.branch) else [])
                   + ([] if a.keep_plan else [f"plan directory {self.plan_dir} (tasks, spec, logs, reviews, "
                                               "run history and costs: not in git, cannot be undone)"]))
        if not targets:
            print(f"Nothing to clean up for plan {self.pid}.")
            return
        print(f"Plan {self.pid}: this removes\n  - " + "\n  - ".join(targets))
        if problems:
            print("  and loses (--force):\n  - " + "\n  - ".join(problems))
        if not a.yes:
            if not sys.stdin.isatty():
                raise SystemExit("Pass --yes to confirm.")
            if input("Delete these? [y/N] ").strip().lower() not in ("y", "yes"):
                raise SystemExit("Nothing removed.")

        here = os.environ.get("HERDR_PANE_ID", "") if os.environ.get("HERDR_ENV") == "1" else ""
        for w in workspaces:
            if here.startswith(w["workspace_id"] + ":"):
                print(f"kept herdr workspace '{w['label']}': this command runs inside it; close it yourself")
            elif herdr_call("workspace", "close", w["workspace_id"]) is not None:
                print(f"closed herdr workspace '{w['label']}'")
        if has_wt:
            if a.keep_plan:
                self.wt_plan = self.wt / self.rel
                if self.wt_plan.is_dir():
                    self.mirror_plan_back()     # what workers wrote there would go with the worktree
            if self._worktree_registered():
                git(self.repo, "worktree", "remove", *(["--force"] if a.force else []), str(self.wt))
            elif self.wt.exists():
                print(f"left {self.wt} alone: it exists but is not a worktree of this repo")
            git(self.repo, "worktree", "prune")
            print(f"removed worktree {self.wt}")
        if self._commit_of(self.branch):
            git(self.repo, "branch", "-D", self.branch)
            print(f"deleted branch {self.branch}")
        if a.keep_plan:
            if self.run_dir.is_dir():
                self.write_report()             # its next steps stop pointing at the worktree and branch
            print(f"kept plan directory {self.plan_dir}")
        else:
            shutil.rmtree(self.plan_dir)
            print(f"deleted plan directory {self.plan_dir}")

    # ---- herdr
    def resume_argv(self):
        """Command herdr re-runs in this pane after a herdr server restart (no apostrophes allowed)."""
        a = self.args
        argv = ["autopilot", "run", str(self.tasks_path)]
        if a.only:
            argv += ["--only", a.only]
        if a.max_total_usd:
            argv += ["--max-total-usd", str(a.max_total_usd)]
        if a.notify_cmd and "'" not in a.notify_cmd:
            argv += ["--notify-cmd", a.notify_cmd]
        if a.no_hold:
            argv.append("--no-hold")
        if getattr(a, "allow_sleep", False):
            argv.append("--allow-sleep")
        if a.claude_bin != "claude" and "/" not in a.claude_bin:
            argv += ["--claude-bin", a.claude_bin]
        if any("'" in x or any(ord(c) < 32 for c in x) for x in argv) or len(" ".join(argv)) > 8000:
            return None
        return argv

    def counts(self):
        c = {}
        for s in self.state["tasks"].values():
            c[s["status"]] = c.get(s["status"], 0) + 1
        return c

    def log_progress(self, run_started, ran, only=None):
        left = sum(1 for tid, s in self.state["tasks"].items()
                   if s["status"] == "pending" and (not only or tid in only))
        self.log(progress_line(self.counts(), len(self.plan["tasks"]), self.state["total_cost_usd"],
                               time.time() - run_started, ran, left))

    def herdr_progress(self, message):
        if not self.herdr.enabled:
            return
        c, total = self.counts(), len(self.plan["tasks"])
        summary = f"{c.get('done', 0)}/{total} done · ${self.state['total_cost_usd']:.2f}"
        self.herdr.report("working", message, resume_argv=self.resume_argv())
        self.herdr.title(f"autopilot {self.pid} · {summary}", summary=summary)

    def finish_in_herdr(self, summary):
        if not self.herdr.enabled:
            return
        c = self.counts()
        final_failed = self.state.get("final_verify", {}).get("ok") is False
        needs_you = c.get("failed", 0) + c.get("blocked", 0)
        if needs_you or c.get("pending", 0) or final_failed:
            msg = (f"{needs_you} task(s) need you" if needs_you
                   else "final verification failed" if final_failed
                   else f"stopped early ({self.state.get('stop_reason') or 'budget or usage limit'}), "
                        f"{c['pending']} task(s) pending")
            msg += f": see {self.rel.as_posix()}/run/REPORT.md"
            self.herdr.report("blocked", msg, resume_argv=self.resume_argv())
            self.herdr.notify(f"autopilot {self.pid} needs you", summary, sound="request")
        else:
            self.herdr.report("idle", "all tasks done", resume_argv=self.resume_argv())
            self.herdr.notify(f"autopilot {self.pid} finished", summary, sound="done")
        self.herdr.title(f"autopilot {self.pid} · {summary.split(': ', 1)[-1]}")
        if self.args.no_hold or not sys.stdin.isatty():
            self.herdr.release()
            return
        # Stay in the pane so the sidebar keeps showing done/blocked until you have looked at it.
        print(f"\nRun finished — {summary}\nReport: {self.run_dir / 'REPORT.md'}\n"
              f"Worktree: {self.wt}\nPress Enter to close this autopilot pane.", flush=True)
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
        self.herdr.release()

    # ---- reporting
    def short_summary(self):
        parts = ", ".join(f"{v} {k}" for k, v in sorted(self.counts().items()))
        fv = self.state.get("final_verify")
        final = "" if not fv else ", final verify passed" if fv["ok"] else ", final verify FAILED"
        return f"autopilot {self.pid}: {parts}{final}; ${self.state['total_cost_usd']:.2f}"

    def _final_line(self):
        fv = self.state.get("final_verify")
        if fv:
            return f"{'passed' if fv['ok'] else 'FAILED'} at {fv['commit']} ({fv['at']})"
        if not self.final_commands():
            return "not configured"
        return "not run yet (runs once every task is done)"

    def write_report(self):
        n_done = sum(1 for s in self.state["tasks"].values() if s["status"] == "done")
        done_tasks = [t["id"] for t in self.plan["tasks"]
                      if self.state["tasks"][t["id"]]["status"] == "done"]
        todo_tasks = [t["id"] for t in self.plan["tasks"]
                      if self.state["tasks"][t["id"]]["status"] != "done"]
        pub = self.state.get("published")
        # Published and nothing done since: tasks added and run after publishing are not published yet.
        pub_current = bool(pub) and not todo_tasks and set(pub.get("tasks", [])) == set(done_tasks)
        lines = [f"# Autopilot report — {self.pid}", "",
                 f"- Updated: {ts()}", f"- Progress: {n_done}/{len(self.plan['tasks'])} tasks done",
                 f"- Tasks done: {', '.join(done_tasks) or '-'}",
                 f"- Tasks NOT done: {', '.join(todo_tasks) or '-'}",
                 f"- Final verification: {self._final_line()}",
                 *([f"- Published: {describe_publication(pub)}"
                    + ("" if pub_current else "; work added since then is NOT published yet")] if pub else []),
                 *([f"- Stopped early: {self.state['stop_reason']}"] if self.state.get("stop_reason") else []),
                 *(["- Removed from the plan (cost still counted): "
                    + ", ".join(f"{k} ({v['status']})" for k, v in self.state["removed_tasks"].items())]
                   if self.state.get("removed_tasks") else []),
                 f"- Branch: `{self.branch}`", f"- Worktree: `{self.wt}`",
                 f"- Estimated cost so far: ${self.state['total_cost_usd']:.2f}",
                 f"- Run time so far: {fmt_dur(self.state['elapsed_seconds'])} "
                 f"(started {self.state.get('first_started_at', '-')})", "",
                 "| Task | Status | Attempts (fix-ups) | Last model / effort | Time | Cost | Note |",
                 "|---|---|---|---|---|---|---|"]
        for t in self.plan["tasks"]:
            s = self.state["tasks"][t["id"]]
            last = s["history"][-1] if s["history"] else {}
            note = s.get("commit") or s.get("reason") or (s.get("question", "")[:80])
            fix = sum(h.get("fixups", 0) for h in s["history"])
            mins = sum(h.get("minutes", 0) for h in s["history"])
            lines.append(f"| {t['id']} {t['title']} | {s['status']} | {s['attempts']} ({fix}) | "
                         f"{last.get('model', '-')} / {last.get('effort', '-')} | {fmt_dur(mins * 60)} | "
                         f"${s['cost_usd']:.2f} | {note} |")
        blocked = [(t, self.state["tasks"][t["id"]]) for t in self.plan["tasks"]
                   if self.state["tasks"][t["id"]]["status"] in ("blocked", "failed")]
        fv = self.state.get("final_verify")
        env_err = self.state.get("environment_error") if self.state.get("stop_reason") == "environment down" else None
        if blocked or (fv and not fv["ok"]) or env_err:
            lines += ["", "## Needs you"]
            if env_err:
                lines.append("\n### The environment is down\n- `defaults.healthcheck` kept failing, so the run "
                             "stopped instead of failing tasks. Fix it (Docker, database, services), then rerun "
                             "the same command.\n\n```\n" + tail(env_err, 2000) + "\n```")
            if fv and not fv["ok"]:
                lines.append(f"\n### Final verification failed (commit {fv['commit']})\n"
                             "- Every task passed its own gate, so this is probably an interaction between tasks. "
                             f"Fix it in the worktree or add a task to tasks.json, then rerun; "
                             f"`git bisect` on `{self.branch}` with the failing command finds the task.\n"
                             "- Output:\n\n```\n" + tail(fv.get("output", ""), 3000) + "\n```")
            for t, s in blocked:
                lines.append(f"\n### {t['id']} — {t['title']} ({s['status']})")
                if s.get("question"):
                    lines.append(f"- Question: {s['question']}")
                    if s.get("recommended_answer"):
                        lines.append(f"- Worker's proposed answer: {s['recommended_answer']}")
                if s.get("last_feedback"):
                    lines.append("- Last failure:\n\n```\n" + tail(s["last_feedback"], 2000) + "\n```")
        flaky = self.state.get("flaky") or []
        if flaky:
            lines += ["", "## Flaky checks",
                      "These failed, then passed when re-run alone, and were accepted. Usually load-sensitive "
                      "timeouts; a real race condition looks the same, so check any that repeat.", ""]
            for f in flaky[-20:]:
                lines.append(f"- {f['at']} · {f['where']} · `{f['cmd']}`")
        lines += ["", "## Next steps"]
        if pub_current and pub["method"] == "pr":
            lines += [f"- Get the pull request reviewed and merged: {pub['pr']}",
                      "- Then run `/autopilot-publish` again to record the merge and clean up"]
        elif pub_current:
            lines.append("- Nothing left: the plan is published.")
            if self.wt.exists():
                lines.append(f"- Remove the worktree: `git worktree remove {self.wt}`")
            if self._commit_of(self.branch):
                lines.append(f"- Delete the branch: `git branch {'-d' if pub['method'] in ('merge', 'ff') else '-D'} "
                             f"{self.branch}`")
            lines.append(f"- Or remove everything the plan left behind, this plan directory included: "
                         f"`autopilot clean {self.pid}` (`--keep-plan` keeps this directory)")
        else:
            lines += [f"- Review: `git log --oneline {self.branch}` and `git diff <base>...{self.branch}`",
                      "- Ask about anything with `/autopilot-explain`; change the plan, answer questions or fix "
                      f"failed tasks with `/autopilot-revise`, then `autopilot run {self.tasks_path} --retry-failed`"]
            reviews = sorted(p.name for p in self.plan_dir.glob("REVIEW*.md") if p.name != "REVIEW-FIXES.md")
            if reviews:
                lines.append(f"- Work through the reviewer's findings in {', '.join(reviews)} with "
                             "`/autopilot-fix-review`: it checks each one, fixes the confirmed ones on the branch "
                             "and logs the outcome in REVIEW-FIXES.md")
            lines += [f"- When every task is done and the final verification passed: `/autopilot-publish` merges "
                      f"`{self.branch}` (or opens a PR), records it here and cleans up the worktree"]
        (self.run_dir / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- cli

def add_run_options(p):
    p.add_argument("tasks")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--retry-failed", action="store_true", help="reset failed/blocked/skipped tasks to pending")
    p.add_argument("--only", help="comma-separated task ids")
    p.add_argument("--max-total-usd", type=float, default=0.0)
    p.add_argument("--notify-cmd", help="shell command; receives a one-line summary on stdin when the run ends")
    p.add_argument("--force-clean", action="store_true", help="discard uncommitted changes in the worktree")
    p.add_argument("--no-hold", action="store_true", help="inside herdr: exit when done instead of waiting for Enter")
    p.add_argument("--allow-sleep", action="store_true",
                   help="macOS: let the Mac sleep during the run (by default caffeinate keeps it awake "
                        "until the run ends, since sleep pauses every task)")
    p.add_argument("--claude-bin", "--claude", default=os.environ.get("AUTOPILOT_CLAUDE", "claude"),
                   help="claude command to run workers with: a binary, a shell alias such as claude-work, "
                        "or 'VAR=val claude'. Comma-separate several accounts (claude,claude-work) to switch "
                        "to the next one on a usage limit instead of sleeping (default: $AUTOPILOT_CLAUDE or claude)")


def passthrough(args):
    out = []
    for flag in ("retry_failed", "force_clean", "no_hold", "allow_sleep", "dry_run"):
        if getattr(args, flag):
            out.append("--" + flag.replace("_", "-"))
    for flag in ("only", "notify_cmd"):
        if getattr(args, flag):
            out += ["--" + flag.replace("_", "-"), getattr(args, flag)]
    if args.max_total_usd:
        out += ["--max-total-usd", str(args.max_total_usd)]
    if args.claude_bin != "claude":
        out += ["--claude-bin", args.claude_bin]
    return out


def _ps():
    """`pid command` for every process, or "" when ps fails."""
    try:
        return subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def active_runs(plan_dir: Path) -> list:
    """`autopilot run` / `autopilot herdr` processes of the plan in `plan_dir` (as "pid command" lines).
    Only the program a process runs counts: a shell whose command line merely mentions it does not."""
    out = []
    for line in _ps().splitlines():
        pid, _, cmd = line.strip().partition(" ")
        argv = cmd.split()
        if argv and Path(argv[0]).name.startswith("python"):
            argv = [a for a in argv[1:] if not a.startswith("-")][:3]
        if (pid.isdigit() and int(pid) != os.getpid() and len(argv) >= 3
                and Path(argv[0]).name in ("autopilot", "autopilot.py") and argv[1] in ("run", "herdr")
                and Path(argv[2]).name == "tasks.json" and Path(argv[2]).parent.name == plan_dir.name):
            out.append(line.strip())
    return out


def herdr_call(*args):
    """stdout of a herdr command, or None when herdr is missing, its server is down, or it fails."""
    herdr = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr")
    if not herdr:
        return None
    try:
        p = subprocess.run([herdr, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def herdr_workspaces(label) -> list:
    """Open herdr workspaces named `label` (what `autopilot herdr` created for a plan)."""
    try:
        found = json.loads(herdr_call("workspace", "list") or "{}")["result"]["workspaces"]
    except (ValueError, KeyError, TypeError):
        return []
    return [w for w in found if w.get("label") == label and w.get("workspace_id")]


def find_plan(ref, cwd=None) -> Path:
    """tasks.json for `ref`: a path to a tasks.json or to its directory, or a plan id, looked up as
    .autopilot/<plan-id>/tasks.json in the repo that contains `cwd` (any .autopilot/*/tasks.json
    whose plan_id matches, if the directory is named differently)."""
    p = Path(ref).expanduser()
    if p.is_file():
        return p.resolve()
    if (p / "tasks.json").is_file():
        return (p / "tasks.json").resolve()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", ref):
        raise SystemExit(f"{ref}: no such tasks.json")
    try:
        repo = Path(git(cwd or Path.cwd(), "rev-parse", "--show-toplevel"))
    except RuntimeError:
        raise SystemExit(f"{ref}: not a tasks.json, and not inside a git repo to look up a plan id in")
    root = repo / PLAN_ROOT
    if (root / ref / "tasks.json").is_file():
        return (root / ref / "tasks.json").resolve()
    for t in sorted(root.glob("*/tasks.json")):
        try:
            if json.loads(t.read_text(encoding="utf-8")).get("plan_id") == ref:
                return t.resolve()
        except (ValueError, OSError):
            continue
    have = sorted(t.parent.name for t in root.glob("*/tasks.json"))
    raise SystemExit(f"no plan '{ref}' in {root}" + (f" (plans: {', '.join(have)})" if have else ""))


def launch_in_herdr(args, tasks_path: Path):
    """Create a herdr workspace for this plan and start `autopilot run` in its root pane."""
    herdr = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr")
    if not herdr:
        raise SystemExit("herdr not found. Install it from https://herdr.dev (brew install herdr).")
    plan, _, errors, _ = load_plan(tasks_path)
    if errors:
        raise SystemExit("Plan is invalid:\n  " + "\n  ".join(errors))
    if not args.dry_run:
        resolve_claude(args.claude_bin)   # fail now, not inside the pane
    repo = Path(git(tasks_path.parent, "rev-parse", "--show-toplevel"))
    me = ["autopilot"] if shutil.which("autopilot") else [sys.executable, str(Path(__file__).resolve())]
    cmd = shlex.join(me + ["run", str(tasks_path)] + passthrough(args))

    created = subprocess.run([herdr, "workspace", "create", "--cwd", str(repo),
                              "--label", f"autopilot {plan['plan_id']}", "--no-focus"],
                             capture_output=True, text=True)
    if created.returncode != 0:
        raise SystemExit("Could not create a herdr workspace. Is the herdr server running? "
                         "Start it with `herdr` (or `herdr server` for a headless one).\n"
                         + created.stdout + created.stderr)
    try:
        pane = json.loads(created.stdout)["result"]["root_pane"]["pane_id"]
    except Exception:  # noqa: BLE001
        raise SystemExit("Unexpected response from `herdr workspace create`:\n" + created.stdout)
    started = subprocess.run([herdr, "pane", "run", pane, cmd], capture_output=True, text=True)
    if started.returncode != 0:
        raise SystemExit("`herdr pane run` failed:\n" + started.stdout + started.stderr)
    print(f"Started in herdr workspace 'autopilot {plan['plan_id']}' (pane {pane}).\n"
          f"  watch:   open herdr and select that workspace\n"
          f"  peek:    herdr pane read {pane} --source recent --lines 40\n"
          f"  report:  {tasks_path.parent / 'run' / 'REPORT.md'}\n"
          "You can close this terminal; the run lives in the herdr server.")


def main():
    ap = argparse.ArgumentParser(prog="autopilot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-V", "--version", action="version", version=f"autopilot {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("tasks")
    add_run_options(sub.add_parser("run", help="run the plan in this terminal"))
    add_run_options(sub.add_parser("herdr", help="start the run in a new herdr workspace and return"))
    s = sub.add_parser("status")
    s.add_argument("tasks")
    s.add_argument("--sessions", action="store_true", help="list every session (attempt) with time, cost and session id")
    m = sub.add_parser("mark-published", help="record that the finished branch was merged, or opened as a PR "
                                              "(used by /autopilot-publish); does no git work itself")
    m.add_argument("tasks")
    m.add_argument("--into", help="branch the work landed on, or the PR's base (default: base_branch)")
    m.add_argument("--method", choices=PUBLISH_METHODS, default="merge",
                   help="merge (merge commit), ff (fast-forward), squash, rebase, or pr (opened, not merged yet)")
    m.add_argument("--commit", help="commit on --into that contains the work (default: the tip of --into)")
    m.add_argument("--pr", help="pull request URL")
    m.add_argument("--force", action="store_true",
                   help="record it although tasks are not done or the final verification did not pass")
    c = sub.add_parser("clean", help="delete the plan's herdr workspace, worktree, branch and plan directory "
                                     "(refuses to lose work that is on no other branch)")
    c.add_argument("tasks", metavar="plan", help="plan id (looked up in .autopilot/), or a path to its tasks.json")
    c.add_argument("--keep-plan", action="store_true",
                   help="keep .autopilot/<plan-id>/ (the record of the plan, its run and costs)")
    c.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    c.add_argument("--force", action="store_true",
                   help="also delete unpublished commits and uncommitted changes in the worktree")
    args = ap.parse_args()

    tasks_path = find_plan(args.tasks) if args.cmd == "clean" else Path(args.tasks).resolve()
    if args.cmd == "validate":
        plan, _, errors, warnings = load_plan(tasks_path)
        state_path = tasks_path.parent / "run" / "state.json"
        if plan and state_path.exists():
            try:
                warnings += ["plan changed: " + w
                             for w in plan_drift(plan, json.loads(state_path.read_text(encoding="utf-8")))]
            except ValueError:
                warnings.append(f"cannot parse {state_path}")
        try:
            ignore_plan_dirs(tasks_path.parent)
        except (RuntimeError, ValueError, OSError):
            pass    # not inside a git repo: nothing to ignore
        for w in warnings:
            print("warning:", w)
        for e in errors:
            print("error:", e)
        print("OK" if not errors else "INVALID")
        sys.exit(1 if errors else 0)
    if args.cmd == "status":
        state_path = tasks_path.parent / "run" / "state.json"
        if not state_path.exists():
            print("not started")
            return
        st = json.loads(state_path.read_text(encoding="utf-8"))
        if args.sessions:
            print(f"{'TASK':<7}{'#':<3}{'FIX':<4}{'MODEL':<20}{'EFFORT':<8}{'STARTED':<20}{'TIME':>7} {'COST':>8}  "
                  f"{'OUTCOME':<16}SESSION")
            for tid, s in st["tasks"].items():
                for h in s["history"]:
                    print(f"{tid:<7}{h['attempt']:<3}{h.get('fixups', 0):<4}{h['model']:<20}{h['effort']:<8}"
                          f"{h.get('started_at', '-'):<20}{fmt_dur(h['minutes'] * 60):>7} ${h['cost_usd']:>7.2f}  "
                          f"{h.get('outcome', 'running'):<16}{h.get('session_id') or '-'}")
            print()
        for tid, s in st["tasks"].items():
            t = sum(h["minutes"] for h in s["history"])
            print(f"{tid:<8} {s['status']:<8} attempts={s['attempts']} time={fmt_dur(t * 60)} ${s['cost_usd']:.2f}")
        print(f"total ${st['total_cost_usd']:.2f}, run time {fmt_dur(st.get('elapsed_seconds', 0))}"
              f" (started {st.get('first_started_at', '-')})")
        if st.get("published"):
            print("published: " + describe_publication(st["published"]))
        return
    if args.cmd == "mark-published":
        # dry_run: no log file, no claude accounts to resolve, no herdr; only state.json and the report change
        opts = argparse.Namespace(dry_run=True, retry_failed=False, force_clean=False, claude_bin="claude")
        Runner(tasks_path, opts).mark_published(args)
        return
    if args.cmd == "clean":
        opts = argparse.Namespace(dry_run=True, retry_failed=False, force_clean=False, claude_bin="claude")
        Runner(tasks_path, opts).clean(args)
        return
    if args.cmd == "herdr":
        launch_in_herdr(args, tasks_path)
        return
    if args.cmd == "run":
        Runner(tasks_path, args).run_all()


if __name__ == "__main__":
    main()
