"""Smoke tests for the autopilot CLI. Standard library only: python3 -m unittest discover -s tests"""
import contextlib
import datetime as dt
import io
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "autopilot.py"
EXAMPLES = ROOT / "examples"

spec = importlib.util.spec_from_file_location("autopilot", SCRIPT)
autopilot = importlib.util.module_from_spec(spec)
sys.modules["autopilot"] = autopilot
spec.loader.exec_module(autopilot)


def run_cli(*args, cwd=None):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd,
                          capture_output=True, text=True, timeout=60)


class Helpers(unittest.TestCase):
    def test_fmt_dur(self):
        self.assertEqual(autopilot.fmt_dur(5 * 60), "5m")
        self.assertEqual(autopilot.fmt_dur(65 * 60), "1h05m")

    def test_progress_line(self):
        line = autopilot.progress_line({"done": 3, "failed": 1, "pending": 6}, 10, 4.5, 30 * 60, 4, 6)
        self.assertEqual(line, "📊 progress: 3/10 tasks done (30%) · 1 failed, 6 pending · $4.50 spent"
                               " · 30m elapsed · ~45m left for 6 tasks")
        done = autopilot.progress_line({"done": 2}, 2, 1.0, 120, 2, 0)
        self.assertEqual(done, "📊 progress: 2/2 tasks done (100%) · $1.00 spent · 2m elapsed")

    def test_fmt_secs(self):
        self.assertEqual(autopilot.fmt_secs(4.25), "4.2s")
        self.assertEqual(autopilot.fmt_secs(120), "2m")

    def test_tail_truncates(self):
        self.assertEqual(autopilot.tail("abc", 10), "abc")
        self.assertTrue(autopilot.tail("x" * 100, 10).endswith("x" * 10))

    def test_parse_limit_wait_relative(self):
        self.assertEqual(autopilot.parse_limit_wait("Usage limit reached. Try again in 25 minutes."), 26)

    def test_parse_limit_wait_unknown(self):
        self.assertIsNone(autopilot.parse_limit_wait("something unrelated"))

    def test_parse_limit_wait_capped(self):
        self.assertEqual(autopilot.parse_limit_wait("try again in 48 hours", dt.datetime.now()), 360)


class Cli(unittest.TestCase):
    def test_version_matches_module(self):
        r = run_cli("--version")
        self.assertEqual(r.returncode, 0)
        self.assertIn(autopilot.__version__, r.stdout + r.stderr)

    def test_help(self):
        r = run_cli("--help")
        self.assertEqual(r.returncode, 0)
        for cmd in ("validate", "run", "herdr", "status"):
            self.assertIn(cmd, r.stdout)

    def test_example_plan_validates_and_dry_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(EXAMPLES, repo / "examples")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            plan = repo / "examples" / "tasks.example.json"
            r = run_cli("validate", str(plan), cwd=repo)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("OK", r.stdout)
            r = run_cli("run", str(plan), "--dry-run", cwd=repo)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("T01", r.stdout)

    def test_invalid_plan_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "tasks.json"
            plan.write_text(json.dumps({"plan_id": "x", "tasks": []}))
            r = run_cli("validate", str(plan), cwd=tmp)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("INVALID", r.stdout + r.stderr)


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class PlanRepo:
    """A throwaway git repo with the example plan at .autopilot/demo/."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve() / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "t@example.com")
        sh(self.repo, "git", "config", "user.name", "t")
        (self.repo / "app.txt").write_text("hello\n")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "init")
        self.plan_dir = self.repo / ".autopilot" / "demo"
        self.plan_dir.mkdir(parents=True)
        shutil.copy(EXAMPLES / "tasks.example.json", self.plan_dir / "tasks.json")
        plan = json.loads((self.plan_dir / "tasks.json").read_text())
        plan["plan_id"] = "demo"
        plan["defaults"]["setup"] = []
        (self.plan_dir / "tasks.json").write_text(json.dumps(plan))
        (self.plan_dir / "SPEC.md").write_text("# spec\n")

    def runner(self, retry_failed=False):
        args = autopilot.argparse.Namespace(dry_run=True, retry_failed=retry_failed, force_clean=False,
                                            claude_bin="claude")
        return autopilot.Runner(self.plan_dir / "tasks.json", args)


class PlanStaysLocal(PlanRepo, unittest.TestCase):
    """`.autopilot/` is git-ignored: never committed, but fully present in the worktree."""

    def test_validate_ignores_the_whole_directory(self):
        r = run_cli("validate", str(self.plan_dir / "tasks.json"), cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("/.autopilot/", (self.repo / ".git" / "info" / "exclude").read_text())
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), "")
        self.assertEqual(sh(self.repo, "git", "ls-files", ".autopilot"), "")

    def test_ignore_is_idempotent(self):
        self.assertEqual(autopilot.ignore_plan_dirs(self.plan_dir), ["/.autopilot/"])
        self.assertEqual(autopilot.ignore_plan_dirs(self.plan_dir), [])

    def test_worktree_has_the_plan_but_never_commits_it(self):
        r = self.runner()
        r.ensure_worktree()
        wt_plan = r.wt / ".autopilot" / "demo"
        self.assertEqual((wt_plan / "SPEC.md").read_text(), "# spec\n")
        self.assertTrue((wt_plan / "tasks.json").exists())
        self.assertTrue((wt_plan / "PROGRESS.md").exists())
        self.assertEqual(sh(r.wt, "git", "status", "--porcelain"), "")
        # no "sync plan" commit and nothing tracked from the plan directory
        self.assertEqual(sh(r.wt, "git", "rev-parse", "HEAD"), sh(self.repo, "git", "rev-parse", "main"))
        self.assertEqual(sh(r.wt, "git", "ls-files", ".autopilot"), "")

        # a commit made for a task contains the code change but not the plan; PROGRESS.md is mirrored back
        (r.wt / "new.txt").write_text("x\n")
        (wt_plan / "REVIEW.md").write_text("review\n")
        task = {"id": "T01", "title": "Do it"}
        ok, problem = r.commit_task(task, 1, "m", "low", {"decisions": ["D"]}, "did it")
        self.assertTrue(ok, problem)
        files = sh(r.wt, "git", "show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(files, ["new.txt"])
        self.assertIn("did it", (wt_plan / "PROGRESS.md").read_text())
        self.assertIn("did it", (self.plan_dir / "PROGRESS.md").read_text())
        self.assertEqual((self.plan_dir / "REVIEW.md").read_text(), "review\n")
        self.assertEqual(sh(r.wt, "git", "status", "--porcelain"), "")

        # reset keeps the (ignored) plan files; a task without code changes still gets a commit
        r.reset_clean()
        self.assertTrue((wt_plan / "SPEC.md").exists())
        ok, problem = r.commit_task({"id": "T02", "title": "Review"}, 1, "m", "low", {}, "read only")
        self.assertTrue(ok, problem)
        self.assertEqual(sh(r.wt, "git", "show", "--name-only", "--format=", "HEAD"), "")

    def test_rerun_picks_up_plan_edits_and_keeps_logs(self):
        r = self.runner()
        r.ensure_worktree()
        wt_plan = r.wt / ".autopilot" / "demo"
        (wt_plan / "PROGRESS.md").write_text("worktree owns this\n")
        (self.plan_dir / "SPEC.md").write_text("# spec v2\n")
        r2 = self.runner()
        r2.ensure_worktree()
        self.assertEqual((wt_plan / "SPEC.md").read_text(), "# spec v2\n")
        self.assertEqual((wt_plan / "PROGRESS.md").read_text(), "worktree owns this\n")
        self.assertEqual(sh(r2.wt, "git", "status", "--porcelain"), "")

    def test_recreated_worktree_is_seeded_with_the_mirrored_logs(self):
        (self.plan_dir / "PROGRESS.md").write_text("earlier work\n")
        r = self.runner()
        r.ensure_worktree()
        self.assertEqual((r.wt / ".autopilot" / "demo" / "PROGRESS.md").read_text(), "earlier work\n")

    def test_legacy_tracked_plan_is_never_staged(self):
        (self.plan_dir / "PROGRESS.md").write_text("old\n")
        sh(self.repo, "git", "add", "-f", ".autopilot")
        sh(self.repo, "git", "commit", "-q", "-m", "legacy: plan committed")
        r = self.runner()
        r.ensure_worktree()
        self.assertEqual(sh(r.wt, "git", "status", "--porcelain", "--", ".", r.plan_excl), "")
        (r.wt / ".autopilot" / "demo" / "PROGRESS.md").write_text("changed\n")
        (r.wt / "new.txt").write_text("x\n")
        ok, problem = r.commit_task({"id": "T01", "title": "t"}, 1, "m", "low", {}, "s")
        self.assertTrue(ok, problem)
        self.assertEqual(sh(r.wt, "git", "show", "--name-only", "--format=", "HEAD").split(), ["new.txt"])

    def test_tree_key_ignores_the_plan_directory(self):
        r = self.runner()
        r.ensure_worktree()
        before = r.tree_key()
        (r.wt / ".autopilot" / "demo" / "PROGRESS.md").write_text("more\n")
        self.assertEqual(r.tree_key(), before)
        (r.wt / "new.txt").write_text("x\n")
        self.assertNotEqual(r.tree_key(), before)


class RevisedPlan(PlanRepo, unittest.TestCase):
    """tasks.json edited after a run started (e.g. by /autopilot-revise): done work is kept."""

    def plan(self):
        return json.loads((self.plan_dir / "tasks.json").read_text())

    def write_plan(self, plan):
        (self.plan_dir / "tasks.json").write_text(json.dumps(plan))

    def write_state(self, tasks, **extra):
        run_dir = self.plan_dir / "run"
        run_dir.mkdir(exist_ok=True)
        st = {"plan_id": "demo", "total_cost_usd": 3.0, "elapsed_seconds": 0.0, "tasks": tasks, **extra}
        (run_dir / "state.json").write_text(json.dumps(st))

    @staticmethod
    def entry(status, **kw):
        return {"status": status, "attempts": 1, "cost_usd": 1.0, "history": [], **kw}

    def test_removed_task_is_set_aside_and_comes_back_with_its_state(self):
        t01 = self.plan()["tasks"][0]
        self.write_state({"T01": self.entry("done", fingerprint=autopilot.task_fingerprint(t01)),
                          "T99": self.entry("failed", last_feedback="boom")})
        r = self.runner()
        self.assertNotIn("T99", r.state["tasks"])
        self.assertEqual(r.state["removed_tasks"]["T99"]["last_feedback"], "boom")
        self.assertEqual(r.state["tasks"]["T01"]["status"], "done")
        self.assertEqual(r.state["total_cost_usd"], 3.0)
        # only tasks of the current plan count, so a removed task cannot hold back the final gate
        self.assertEqual(set(r.state["tasks"]), {t["id"] for t in self.plan()["tasks"]})
        r.write_report()
        self.assertIn("Removed from the plan (cost still counted): T99 (failed)",
                      (self.plan_dir / "run" / "REPORT.md").read_text())

        plan = self.plan()
        plan["tasks"].append({"id": "T99", "title": "back", "instructions": "x"})
        self.write_plan(plan)
        self.write_state(r.state["tasks"], removed_tasks=r.state["removed_tasks"])
        r2 = self.runner()
        self.assertEqual(r2.state["tasks"]["T99"]["status"], "failed")
        self.assertNotIn("removed_tasks", r2.state)

    def test_dry_run_shows_where_each_task_stands_once_started(self):
        tasks_json = str(self.plan_dir / "tasks.json")
        r = run_cli("run", tasks_json, "--dry-run", cwd=self.repo)
        self.assertNotIn("pending", r.stdout)
        self.write_state({"T01": self.entry("done")})
        r = run_cli("run", tasks_json, "--dry-run", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"T01\s+done\s")
        self.assertRegex(r.stdout, r"T02\s+pending\s")

    def test_running_task_that_was_removed_still_counts_as_a_crash(self):
        self.write_state({"T99": self.entry("running")})
        r = self.runner()
        self.assertTrue(r.crashed)
        self.assertEqual(r.state["removed_tasks"]["T99"]["status"], "pending")

    def test_done_task_gets_a_fingerprint_when_state_predates_them(self):
        self.write_state({"T01": self.entry("done")})
        r = self.runner()
        self.assertEqual(r.state["tasks"]["T01"]["fingerprint"],
                         autopilot.task_fingerprint(self.plan()["tasks"][0]))

    def test_fingerprint_ignores_model_and_deps(self):
        t = {"id": "T01", "instructions": "do x", "acceptance": ["a"], "model": "m1", "depends_on": []}
        fp = autopilot.task_fingerprint(t)
        self.assertEqual(autopilot.task_fingerprint({**t, "model": "m2", "effort": "high",
                                                     "depends_on": ["T00"]}), fp)
        self.assertNotEqual(autopilot.task_fingerprint({**t, "instructions": "do y"}), fp)

    def test_validate_warns_about_edits_to_done_tasks_and_removed_tasks(self):
        plan = self.plan()
        t01 = plan["tasks"][0]
        self.write_state({"T01": self.entry("done", fingerprint=autopilot.task_fingerprint(t01)),
                          "T02": self.entry("pending"),
                          "T99": self.entry("done")})
        tasks_json = str(self.plan_dir / "tasks.json")
        r = run_cli("validate", tasks_json, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("T01 is done", r.stdout)
        self.assertIn("T99 (done) is no longer in tasks.json", r.stdout)

        t01["instructions"] += " Also do something else."
        plan["tasks"][1]["instructions"] += " Pending tasks may change freely."
        self.write_plan(plan)
        r = run_cli("validate", tasks_json, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("T01 is done, but its instructions / acceptance / verify changed", r.stdout)
        self.assertNotIn("T02", r.stdout)


class Publish(PlanRepo, unittest.TestCase):
    """`autopilot mark-published` records a finished branch that was merged or opened as a PR."""

    def finish(self, final_ok=True):
        """Run every task of the plan for real enough: worktree, one commit per task, final gate result."""
        r = self.runner()
        r.ensure_worktree()
        for i, t in enumerate(r.plan["tasks"]):
            (r.wt / f"f{i}.txt").write_text(t["id"])
            ok, problem = r.commit_task(t, 1, "m", "low", {}, f"did {t['id']}")
            self.assertTrue(ok, problem)
            r.state["tasks"][t["id"]].update(status="done", commit=sh(r.wt, "git", "rev-parse", "--short", "HEAD"),
                                             fingerprint=autopilot.task_fingerprint(t))
        r.state["final_verify"] = {"ok": final_ok, "at": "now", "commit": sh(r.wt, "git", "rev-parse", "--short", "HEAD")}
        r.save()
        return r

    def mark(self, *args):
        return run_cli("mark-published", str(self.plan_dir / "tasks.json"), *args, cwd=self.repo)

    def report(self):
        return (self.plan_dir / "run" / "REPORT.md").read_text()

    def state(self):
        return json.loads((self.plan_dir / "run" / "state.json").read_text())

    def test_refuses_until_the_plan_is_finished(self):
        r = self.runner()
        r.save()
        res = self.mark("--into", "main")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("tasks not done", res.stderr)
        self.assertIn("/autopilot-publish", self.report())

    def test_refuses_a_failed_or_stale_final_verification(self):
        r = self.finish(final_ok=False)
        res = self.mark("--into", "main")
        self.assertIn("final verification failed", res.stderr)
        r.state["final_verify"]["ok"] = True
        r.save()
        sh(r.wt, "git", "commit", "-q", "--allow-empty", "-m", "later")
        res = self.mark("--into", "main")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("has moved", res.stderr)

    def test_refuses_a_merge_that_did_not_happen(self):
        self.finish()
        res = self.mark("--into", "main")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("is not merged into main", res.stderr)

    def test_records_a_merge(self):
        r = self.finish()
        sh(self.repo, "git", "merge", "-q", "--no-ff", "autopilot/demo", "-m", "Merge autopilot/demo")
        (r.wt / ".autopilot" / "demo" / "DECISIONS.md").write_text("worker decision\n")
        res = self.mark("--into", "main")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        pub = self.state()["published"]
        self.assertEqual(pub["method"], "merge")
        self.assertEqual(pub["commit"], sh(self.repo, "git", "rev-parse", "main")[:12])
        self.assertEqual(pub["tasks"], [t["id"] for t in r.plan["tasks"]])
        report = self.report()
        self.assertIn("- Published: merged into `main`", report)
        self.assertIn("Nothing left: the plan is published.", report)
        self.assertIn("git worktree remove", report)
        self.assertIn("git branch -d autopilot/demo", report)
        # mirrored back before the worktree is removed, and logged in both copies of PROGRESS.md
        self.assertEqual((self.plan_dir / "DECISIONS.md").read_text(), "worker decision\n")
        self.assertIn("## Published", (self.plan_dir / "PROGRESS.md").read_text())
        self.assertIn("## Published", (r.wt / ".autopilot" / "demo" / "PROGRESS.md").read_text())
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), "")
        self.assertIn("published: merged into `main`",
                      run_cli("status", str(self.plan_dir / "tasks.json"), cwd=self.repo).stdout)

        # cleaned up: the report stops suggesting it; work added later is flagged as not published
        sh(self.repo, "git", "worktree", "remove", str(r.wt))
        sh(self.repo, "git", "branch", "-d", "autopilot/demo")
        r2 = self.runner()
        r2.write_report()
        self.assertNotIn("git worktree remove", self.report())
        plan = json.loads((self.plan_dir / "tasks.json").read_text())
        plan["tasks"].append({"id": "T99", "title": "more", "instructions": "x"})
        (self.plan_dir / "tasks.json").write_text(json.dumps(plan))
        r3 = self.runner()
        r3.write_report()
        self.assertIn("work added since then is NOT published yet", self.report())

    def test_records_an_open_pr_then_its_squash_merge(self):
        r = self.finish()
        self.assertNotEqual(self.mark("--into", "main", "--method", "pr").returncode, 0)   # needs --pr
        url = "https://github.com/o/r/pull/7"
        res = self.mark("--into", "main", "--method", "pr", "--pr", url)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("pull request opened against `main`, not merged yet", self.report())
        self.assertIn("run `/autopilot-publish` again", self.report())
        sh(self.repo, "git", "merge", "-q", "--squash", "autopilot/demo")
        sh(self.repo, "git", "commit", "-q", "-m", "squashed")
        res = self.mark("--into", "main", "--method", "squash", "--pr", url)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = self.state()
        self.assertEqual(st["published"]["method"], "squash")
        self.assertEqual(st["earlier_publications"][0]["method"], "pr")
        self.assertIn(f"squash-merged into `main` as {st['published']['commit']} via {url}", self.report())
        self.assertIn("git branch -D autopilot/demo", self.report())
        self.assertTrue(r.wt.exists())

    def test_report_points_to_fix_review_when_a_review_exists(self):
        r = self.finish()
        self.assertNotIn("/autopilot-fix-review", self.report())
        (r.wt / ".autopilot" / "demo" / "REVIEW.md").write_text("F1 bug\n")
        (self.plan_dir / "REVIEW-FIXES.md").write_text("# Review fixes\n")
        r.mirror_plan_back()
        r.write_report()
        report = self.report()
        self.assertIn("findings in REVIEW.md with `/autopilot-fix-review`", report)
        self.assertNotIn("REVIEW-FIXES.md, ", report)
        sh(self.repo, "git", "merge", "-q", "--no-ff", "autopilot/demo", "-m", "m")
        self.assertEqual(self.mark("--into", "main").returncode, 0)
        self.assertNotIn("/autopilot-fix-review", self.report())   # published: nothing left to fix here

    def test_force_records_what_was_skipped(self):
        self.finish(final_ok=False)
        sh(self.repo, "git", "merge", "-q", "--no-ff", "autopilot/demo", "-m", "m")
        res = self.mark("--into", "main", "--force")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("final verification failed", self.state()["published"]["forced"][0])
        self.assertIn("(recorded with --force)", self.report())


class Clean(PlanRepo, unittest.TestCase):
    """`autopilot clean` removes a plan's herdr workspace, worktree, branch and plan directory, without losing work."""

    finish = Publish.finish

    def clean(self, *args, cwd=None):
        env = {**os.environ, "HERDR_BIN_PATH": "/nonexistent/herdr"}   # never touch a real herdr server
        return subprocess.run([sys.executable, str(SCRIPT), "clean", "demo", *args],
                              cwd=cwd or self.repo, capture_output=True, text=True, timeout=60, env=env,
                              stdin=subprocess.DEVNULL)

    def has_branch(self):
        return bool(subprocess.run(["git", "rev-parse", "--verify", "--quiet", "autopilot/demo"],
                                   cwd=self.repo, capture_output=True).stdout.strip())

    def publish(self, r):
        sh(self.repo, "git", "merge", "-q", "--no-ff", "autopilot/demo", "-m", "Merge autopilot/demo")
        self.assertEqual(run_cli("mark-published", str(self.plan_dir / "tasks.json"), "--into", "main",
                                 cwd=self.repo).returncode, 0)

    def test_refuses_to_lose_unpublished_commits(self):
        r = self.finish()
        res = self.clean("--yes")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("commit(s) that are on no other branch; the plan is not published", res.stderr)
        self.assertTrue(r.wt.exists() and self.has_branch() and self.plan_dir.exists())

    def test_asks_for_confirmation(self):
        r = self.finish()
        self.publish(r)
        res = self.clean()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(f"worktree {r.wt}", res.stdout)
        self.assertIn("branch autopilot/demo", res.stdout)
        self.assertIn("cannot be undone", res.stdout)
        self.assertIn("Pass --yes", res.stderr)
        self.assertTrue(r.wt.exists() and self.has_branch() and self.plan_dir.exists())

    def test_removes_everything_once_published(self):
        r = self.finish()
        self.publish(r)
        res = self.clean("--yes")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(r.wt.exists())
        self.assertFalse(self.has_branch())
        self.assertFalse(self.plan_dir.exists())
        self.assertNotIn(str(r.wt), sh(self.repo, "git", "worktree", "list"))
        self.assertIn("autopilot/demo", sh(self.repo, "git", "log", "--oneline", "-1", "main"))   # the work stays

    def test_keep_plan_mirrors_back_and_updates_the_report(self):
        r = self.finish()
        self.publish(r)
        (r.wt / ".autopilot" / "demo" / "DECISIONS.md").write_text("late decision\n")
        res = self.clean("--yes", "--keep-plan")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(r.wt.exists() or self.has_branch())
        self.assertEqual((self.plan_dir / "DECISIONS.md").read_text(), "late decision\n")
        report = (self.plan_dir / "run" / "REPORT.md").read_text()
        self.assertNotIn("git worktree remove", report)
        self.assertNotIn("git branch -d", report)
        self.assertIn("Nothing to clean up", self.clean("--yes", "--keep-plan").stdout)

    def test_squash_is_safe_until_the_branch_moves(self):
        r = self.finish()
        sh(self.repo, "git", "merge", "-q", "--squash", "autopilot/demo")
        sh(self.repo, "git", "commit", "-q", "-m", "squashed")
        self.assertEqual(run_cli("mark-published", str(self.plan_dir / "tasks.json"), "--into", "main",
                                 "--method", "squash", cwd=self.repo).returncode, 0)
        sh(r.wt, "git", "commit", "-q", "--allow-empty", "-m", "after publishing")
        res = self.clean("--yes", "--keep-plan")
        self.assertIn("they were added after it was published", res.stderr)
        sh(r.wt, "git", "reset", "-q", "--hard", "HEAD~1")
        res = self.clean("--yes", "--keep-plan")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.has_branch())

    def test_uncommitted_changes_need_force(self):
        r = self.finish()
        self.publish(r)
        (r.wt / "app.txt").write_text("edited\n")
        res = self.clean("--yes")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("uncommitted changes", res.stderr)
        self.assertIn("app.txt", res.stderr)
        res = self.clean("--yes", "--force")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(r.wt.exists() or self.has_branch() or self.plan_dir.exists())

    def test_force_deletes_unpublished_work(self):
        r = self.finish()
        res = self.clean("--yes", "--force")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("and loses (--force)", res.stdout)
        self.assertFalse(r.wt.exists() or self.has_branch() or self.plan_dir.exists())

    def test_finds_the_plan_by_id_or_path(self):
        sub = self.repo / "src"
        sub.mkdir()
        self.assertEqual(autopilot.find_plan("demo", sub), self.plan_dir / "tasks.json")
        self.assertEqual(autopilot.find_plan(str(self.plan_dir)), self.plan_dir / "tasks.json")
        self.assertEqual(autopilot.find_plan(str(self.plan_dir / "tasks.json")), self.plan_dir / "tasks.json")
        renamed = self.repo / ".autopilot" / "renamed"
        self.plan_dir.rename(renamed)
        self.assertEqual(autopilot.find_plan("demo", sub), renamed / "tasks.json")   # by plan_id inside
        with self.assertRaises(SystemExit) as e:
            autopilot.find_plan("nope", sub)
        self.assertIn("no plan 'nope'", str(e.exception))
        self.assertIn("plans: renamed", str(e.exception))

    def test_by_path_from_anywhere(self):
        env = {**os.environ, "HERDR_BIN_PATH": "/nonexistent/herdr"}
        res = subprocess.run([sys.executable, str(SCRIPT), "clean", str(self.plan_dir / "tasks.json"), "--yes"],
                             cwd=self.tmp.name, capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.plan_dir.exists())

    def test_plan_that_never_ran(self):
        res = self.clean("--yes")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("worktree", res.stdout)
        self.assertFalse(self.plan_dir.exists())

    def opts(self, **kw):
        return autopilot.argparse.Namespace(**{"yes": True, "force": False, "keep_plan": False, **kw})

    def test_refuses_while_a_run_is_active(self):
        patch(self, "_ps", lambda: "4242 python3 /x/autopilot.py run .autopilot/demo/tasks.json --no-hold\n"
                                   "4343 python3 /x/autopilot.py run .autopilot/other/tasks.json\n"
                                   "4444 /bin/zsh -c autopilot run .autopilot/demo/tasks.json\n"
                                   "4545 /Users/me/.local/bin/autopilot herdr /r/.autopilot/demo/tasks.json\n")
        patch(self, "herdr_call", lambda *a: None)
        with self.assertRaises(SystemExit) as e:
            self.runner().clean(self.opts())
        self.assertIn("4242", str(e.exception))
        self.assertIn("4545", str(e.exception))
        self.assertNotIn("4343", str(e.exception))   # another plan
        self.assertNotIn("4444", str(e.exception))   # a shell that only mentions it
        self.assertTrue(self.plan_dir.exists())

    def test_closes_the_plans_herdr_workspace_but_not_the_one_it_runs_in(self):
        listing = json.dumps({"result": {"workspaces": [
            {"workspace_id": "w1", "label": "autopilot demo"}, {"workspace_id": "w2", "label": "autopilot other"},
            {"workspace_id": "w3", "label": "autopilot demo"}]}})
        calls = []
        patch(self, "_ps", lambda: "")
        patch(self, "herdr_call", lambda *a: calls.append(a) or (listing if a[1] == "list" else ""))
        with mock.patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_PANE_ID": "w3:t1:p1"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.runner().clean(self.opts())
        self.assertIn(("workspace", "close", "w1"), calls)
        self.assertNotIn(("workspace", "close", "w2"), calls)
        self.assertNotIn(("workspace", "close", "w3"), calls)
        self.assertIn("this command runs inside it", out.getvalue())


class Skills(unittest.TestCase):
    """Every skill in skills/ is installable: frontmatter with a matching name and a description."""

    def test_skills_have_frontmatter(self):
        dirs = sorted(p for p in (ROOT / "skills").iterdir() if p.is_dir())
        self.assertEqual([p.name for p in dirs], ["autopilot-explain", "autopilot-fix-review", "autopilot-plan", "autopilot-publish",
                          "autopilot-revise"])
        for d in dirs:
            text = (d / "SKILL.md").read_text()
            self.assertTrue(text.startswith("---\n"), d.name)
            front = text.split("---\n", 2)[1]
            fields = dict(line.split(": ", 1) for line in front.strip().splitlines())
            self.assertEqual(fields.get("name"), d.name)
            self.assertGreater(len(fields.get("description", "")), 40, d.name)

    def test_install_script_installs_every_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": tmp,
                   "BIN_DIR": f"{tmp}/bin", "CLAUDE_CONFIG_DIR": f"{tmp}/cfg"}
            r = subprocess.run(["bash", str(ROOT / "install.sh")], env=env, capture_output=True, text=True,
                               timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            for name in ("autopilot-plan", "autopilot-revise", "autopilot-explain", "autopilot-publish",
                         "autopilot-fix-review"):
                self.assertTrue((Path(tmp) / "cfg" / "skills" / name / "SKILL.md").exists(), name)


def patch(test, name, value):
    p = mock.patch.object(autopilot, name, value)
    p.start()
    test.addCleanup(p.stop)


class StoppingChecks(unittest.TestCase):
    """A stopped check gets SIGTERM before SIGKILL, so programs (git and its index.lock) can clean up."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.marker = self.tmp / "cleaned-up"
        self.cleans_up = f"trap 'touch {self.marker}; exit 143' TERM; sleep 30 & wait $!"

    def test_check_cancelled_by_a_failure_gets_sigterm(self):
        results = autopilot.run_checks([self.cleans_up, "sleep 0.5; exit 1"], self.tmp, 60)
        self.assertEqual([r["state"] for r in results], ["cancelled", "failed"])
        self.assertTrue(self.marker.exists(), "the cancelled check never saw SIGTERM")

    def test_check_that_times_out_gets_sigterm(self):
        results = autopilot.run_checks([self.cleans_up], self.tmp, 1)
        self.assertEqual(results[0]["state"], "timeout")
        self.assertTrue(self.marker.exists(), "the timed-out check never saw SIGTERM")

    def test_check_that_ignores_sigterm_is_killed_after_the_grace_period(self):
        patch(self, "KILL_GRACE_S", 0.5)
        t0 = time.time()
        results = autopilot.run_checks(["trap '' TERM; sleep 30", "sleep 0.3; exit 1"], self.tmp, 60)
        self.assertEqual([r["state"] for r in results], ["cancelled", "failed"])
        self.assertLess(time.time() - t0, 10)

    def test_cancelled_check_that_exits_0_on_sigterm_is_not_a_pass(self):
        results = autopilot.run_checks(["trap 'exit 0' TERM; sleep 30 & wait $!", "sleep 0.5; exit 1"],
                                       self.tmp, 60)
        self.assertEqual([r["state"] for r in results], ["cancelled", "failed"])


class KeepAwake(unittest.TestCase):
    """On macOS the run holds off idle sleep with caffeinate for as long as the process lives."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def fake_caffeinate(self):
        argv_file = self.tmp / "argv"
        exe = self.tmp / "caffeinate"
        exe.write_text(f'#!/bin/sh\necho "$@" > {argv_file}\nexec sleep 30\n')
        exe.chmod(0o755)
        p = mock.patch.object(autopilot.sys, "platform", "darwin")
        p.start()
        self.addCleanup(p.stop)
        patch_which = mock.patch.object(autopilot.shutil, "which", lambda name: str(exe))
        patch_which.start()
        self.addCleanup(patch_which.stop)
        return argv_file

    def test_does_nothing_off_macos(self):
        with mock.patch.object(autopilot.sys, "platform", "linux"):
            awake = autopilot.KeepAwake()
            self.assertFalse(awake.start())
            self.assertIsNone(awake.proc)
            awake.stop()    # harmless

    def test_caffeinate_watches_this_process_and_stops_with_the_run(self):
        argv_file = self.fake_caffeinate()
        awake = autopilot.KeepAwake()
        self.assertTrue(awake.start())
        proc = awake.proc
        deadline = time.time() + 10
        while not argv_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(argv_file.read_text().split(), ["-i", "-w", str(os.getpid())])
        awake.stop()
        self.assertIsNotNone(proc.poll(), "caffeinate still running after stop()")
        self.assertIsNone(awake.proc)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("caffeinate"), "needs macOS caffeinate")
    def test_real_caffeinate_ends_when_the_run_is_killed(self):
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import importlib.util, sys, time\n"
             f"spec = importlib.util.spec_from_file_location('autopilot', {str(SCRIPT)!r})\n"
             "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
             "a = m.KeepAwake(); a.start(); print(a.proc.pid, flush=True); time.sleep(60)\n"],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        caff = int(child.stdout.readline())
        child.kill()
        child.wait()
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                os.kill(caff, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(caff, 9)
        self.fail("caffeinate outlived the killed run")

    def test_allow_sleep_survives_herdr_launch_and_resume(self):
        args = autopilot.argparse.Namespace(
            retry_failed=False, force_clean=False, no_hold=False, allow_sleep=True, dry_run=False,
            only=None, notify_cmd=None, max_total_usd=0.0, claude_bin="claude")
        self.assertIn("--allow-sleep", autopilot.passthrough(args))
        runner = mock.Mock(args=args, tasks_path=Path("/x/tasks.json"))
        self.assertIn("--allow-sleep", autopilot.Runner.resume_argv(runner))


@unittest.skipUnless(shutil.which("lsof"), "needs lsof")
class StaleGitLock(unittest.TestCase):
    """An index.lock nothing owns any more is removed and the git command retried; a live one never is."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.repo = tmp / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "t@example.com")
        sh(self.repo, "git", "config", "user.name", "t")
        sh(self.repo, "git", "commit", "-q", "--allow-empty", "-m", "init")
        (self.repo / "new.txt").write_text("x\n")
        self.lock = self.repo / ".git" / "index.lock"
        self.notes = []
        patch(self, "GIT_LOCK_WAIT_S", 1)
        patch(self, "_note", self.notes.append)

    @staticmethod
    def leave_stale_lock(lock):
        lock.write_bytes(b"\0" * 64)   # a half-written index, as a SIGKILLed git leaves it
        old = time.time() - 60
        os.utime(lock, (old, old))

    def test_abandoned_lock_is_removed_and_the_command_retried(self):
        self.leave_stale_lock(self.lock)
        autopilot.git(self.repo, "add", "-A")
        self.assertFalse(self.lock.exists())
        self.assertEqual(sh(self.repo, "git", "diff", "--cached", "--name-only"), "new.txt")
        self.assertEqual(len(self.notes), 1)
        self.assertIn("stale git lock", self.notes[0])

    def test_lock_held_open_is_left_alone(self):
        self.leave_stale_lock(self.lock)
        with open(self.lock, "rb"):          # this process holds it open, as a live git would
            with self.assertRaises(RuntimeError) as cm:
                autopilot.git(self.repo, "add", "-A")
        self.assertTrue(self.lock.exists())
        self.assertIn("is still there", str(cm.exception))
        self.assertEqual(self.notes, [])

    def test_lock_of_a_checkout_with_git_running_in_it_is_left_alone(self):
        self.leave_stale_lock(self.lock)

        def lsof_with_git_in(cwd):
            return lambda args: "" if "-t" in args else f"p123\nfcwd\nn{cwd}\n"

        with mock.patch.object(autopilot, "_lsof", lsof_with_git_in(self.repo / "apps")):
            self.assertFalse(autopilot.git_lock_abandoned(self.lock))   # e.g. `git commit` running hooks
        with mock.patch.object(autopilot, "_lsof", lsof_with_git_in(self.repo.parent)):
            self.assertTrue(autopilot.git_lock_abandoned(self.lock))    # another checkout's git

    def test_without_lsof_nothing_is_removed(self):
        self.leave_stale_lock(self.lock)
        with mock.patch.object(autopilot, "_lsof", lambda args: None):
            self.assertFalse(autopilot.git_lock_abandoned(self.lock))

    def test_linked_worktree_lock(self):
        wt = self.repo.parent / "wt"
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "side", str(wt))
        lock = Path(sh(wt, "git", "rev-parse", "--absolute-git-dir")) / "index.lock"
        self.assertEqual(autopilot._checkout_of_index_lock(lock), Path(os.path.realpath(wt)))
        (wt / "new.txt").write_text("x\n")
        self.leave_stale_lock(lock)
        autopilot.git(wt, "add", "-A")
        self.assertFalse(lock.exists())
        self.assertEqual(sh(wt, "git", "diff", "--cached", "--name-only"), "new.txt")


class Repo(unittest.TestCase):
    def test_example_plan_ids_are_unique_and_deps_exist(self):
        plan = json.loads((EXAMPLES / "tasks.example.json").read_text())
        ids = [t["id"] for t in plan["tasks"]]
        self.assertEqual(len(ids), len(set(ids)))
        for t in plan["tasks"]:
            for d in t.get("depends_on", []):
                self.assertIn(d, ids)

    def test_changelog_mentions_unreleased(self):
        self.assertIn("## Unreleased", (ROOT / "CHANGELOG.md").read_text())


if __name__ == "__main__":
    unittest.main()
