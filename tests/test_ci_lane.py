#!/usr/bin/env python3
"""Fixture tests for ci_lane.py. No network: the GitHub API and the clock are fakes."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.dont_write_bytecode = True  # no __pycache__ beside the scripts

spec = importlib.util.spec_from_file_location("ci_lane", Path(__file__).resolve().parents[1] / "scripts" / "ci_lane.py")
ci_lane = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_lane)

SHA = "a" * 40
UPDATED = "2026-12-19T12:00:00Z"
TEST = "App | PR checks | Test - iOS"
BUILD = "App | PR checks | Build - iOS"


def check(name=TEST, conclusion="success", status="completed", started="2026-12-19T12:00:30Z", app="xcode-cloud", id=1,
          completed="2026-12-19T12:09:30Z"):
    return {
        "id": id, "name": name, "status": status, "conclusion": conclusion if status == "completed" else None,
        "started_at": started, "completed_at": completed if status == "completed" else None,
        "app": {"slug": app}, "details_url": f"https://example.invalid/build/{id}",
    }


def env(**overrides):
    values = {
        "GITHUB_REPOSITORY": "owner/repo", "HEAD_SHA": SHA, "PULL_NUMBER": "7", "GITHUB_RUN_ATTEMPT": "1",
        "XCODE_CLOUD_CHECKS": TEST, "PULL_UPDATED_AT": UPDATED,
    }
    values.update(overrides)
    return {key: value for key, value in values.items() if value is not None}


class FakeApi:
    """Each poll returns the next scripted answer; the last one repeats.
    An answer is a list of check runs, or an ApiError to raise."""

    def __init__(self, *polls, pull=None):
        self.polls = list(polls) or [[]]
        self.pull = pull if pull is not None else {"state": "open", "head": {"sha": SHA}}
        self.calls = 0

    def pull_request(self):
        return self.pull

    def check_runs(self):
        answer = self.polls[min(self.calls, len(self.polls) - 1)]
        self.calls += 1
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def wait(api, **overrides):
    clock = Clock()
    outcome = ci_lane.wait_for_verdict(ci_lane.Config(env(**overrides)), api, clock=clock, sleep=clock.sleep, log=lambda _: None)
    return outcome, clock.now


class LaneTests(unittest.TestCase):
    def lane(self, event="pull_request", variable="cloud", checks=TEST, attempt=1, same=True):
        return ci_lane.choose_lane(event, variable, checks, attempt, same)[0]

    def test_cloud_needs_every_condition(self):
        self.assertEqual(self.lane(), "cloud")
        self.assertEqual(self.lane(variable=" cloud\n"), "cloud")

    def test_anything_else_is_the_mac(self):
        for case in (
            {"variable": None}, {"variable": ""}, {"variable": "local"}, {"variable": "Cloud"}, {"variable": "true"},
            {"event": "push"}, {"event": "schedule"}, {"event": "workflow_dispatch"}, {"event": None},
            {"same": False}, {"same": None}, {"same": "true"},
            {"attempt": 2}, {"attempt": 0}, {"attempt": None},
            {"checks": None}, {"checks": ""}, {"checks": " \n \n"},
        ):
            with self.subTest(case):
                self.assertEqual(self.lane(**case), "local")

    def test_lane_command_writes_one_explicit_value(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder, "out")
            for values, expected in (
                ({"GITHUB_EVENT_NAME": "pull_request", "IOS_CI_LANE": "cloud", "XCODE_CLOUD_CHECKS": TEST,
                  "GITHUB_RUN_ATTEMPT": "1", "SAME_REPOSITORY": "true"}, "lane=cloud\n"),
                ({"GITHUB_EVENT_NAME": "pull_request", "IOS_CI_LANE": "cloud", "XCODE_CLOUD_CHECKS": TEST,
                  "GITHUB_RUN_ATTEMPT": "2", "SAME_REPOSITORY": "true"}, "lane=local\n"),
                ({"GITHUB_EVENT_NAME": "pull_request", "IOS_CI_LANE": "cloud", "XCODE_CLOUD_CHECKS": TEST,
                  "GITHUB_RUN_ATTEMPT": "", "SAME_REPOSITORY": "true"}, "lane=local\n"),
                ({"GITHUB_EVENT_NAME": "push"}, "lane=local\n"),
            ):
                output.write_text("")
                self.assertEqual(ci_lane.main(["lane"], {**values, "GITHUB_OUTPUT": str(output)}), 0)
                self.assertEqual(output.read_text(), expected)


class AssessTests(unittest.TestCase):
    def assess(self, runs, names=(TEST,)):
        config = ci_lane.Config(env(XCODE_CLOUD_CHECKS="\n".join(names)))
        return ci_lane.assess(runs, config.names, config.app_slug, config.not_before, config.min_failure)[0]

    def test_states(self):
        self.assertEqual(self.assess([]), "absent")
        self.assertEqual(self.assess([check(status="in_progress")]), "running")
        self.assertEqual(self.assess([check(status="queued")]), "running")
        self.assertEqual(self.assess([check()]), "passed")
        self.assertEqual(self.assess([check(conclusion="failure")]), "failed")
        self.assertEqual(self.assess([check(conclusion="action_required")]), "failed")
        for conclusion in ("cancelled", "skipped", "neutral", "timed_out", "stale", None, ""):
            with self.subTest(conclusion):
                self.assertEqual(self.assess([check(conclusion=conclusion)]), "inconclusive")

    def test_every_expected_check_is_needed(self):
        names = (BUILD, TEST)
        self.assertEqual(self.assess([check(BUILD)], names), "absent")
        self.assertEqual(self.assess([check(BUILD), check(TEST, status="in_progress")], names), "running")
        self.assertEqual(self.assess([check(BUILD), check(TEST)], names), "passed")
        self.assertEqual(self.assess([check(BUILD), check(TEST, conclusion="failure")], names), "failed")
        self.assertEqual(self.assess([check(BUILD, conclusion="failure"), check(TEST, status="in_progress")], names), "failed")
        self.assertEqual(self.assess([check(BUILD, conclusion="cancelled")], names), "inconclusive")

    def test_names_match_exactly(self):
        self.assertEqual(self.assess([check(TEST + " ")]), "absent")
        self.assertEqual(self.assess([check("PR checks")]), "absent")
        self.assertEqual(self.assess([check(TEST.lower())]), "absent")

    def test_only_the_xcode_cloud_app_counts(self):
        self.assertEqual(self.assess([check(app="github-actions")]), "absent")
        self.assertEqual(self.assess([{**check(), "app": None}]), "absent")
        self.assertEqual(self.assess([check(conclusion="failure"), check(app="github-actions", id=9, started="2026-12-19T12:30:00Z")]), "failed")

    def test_newest_check_of_a_name_wins(self):
        old_pass = check(started="2026-12-19T12:00:30Z", id=1)
        self.assertEqual(self.assess([old_pass, check(conclusion="failure", started="2026-12-19T12:20:00Z", completed="2026-12-19T12:29:00Z", id=2)]), "failed")
        self.assertEqual(self.assess([check(conclusion="failure", id=1), check(started="2026-12-19T12:20:00Z", id=2)]), "passed")
        self.assertEqual(self.assess([old_pass, check(status="in_progress", started="2026-12-19T12:20:00Z", id=2)]), "running")
        # Same start time: the higher id is newer, whatever the list order.
        self.assertEqual(self.assess([check(conclusion="failure", id=5), check(id=4)]), "failed")
        self.assertEqual(self.assess([check(id=4), check(conclusion="failure", id=5)]), "failed")
        # Higher id wins even when Xcode Cloud backdates started_at on the completed check run
        # to earlier than an earlier queued check run's started_at.
        stale_queued = check(status="queued", started="2026-12-19T12:00:25Z", id=10)
        newer_passed = check(status="completed", conclusion="success", started="2026-12-19T12:00:18Z", completed="2026-12-19T12:21:28Z", id=20)
        self.assertEqual(self.assess([stale_queued, newer_passed]), "passed")
        self.assertEqual(self.assess([newer_passed, stale_queued]), "passed")

    def test_old_or_undated_results_are_ignored(self):
        # 12:00 update, five minutes of allowed clock difference.
        self.assertEqual(self.assess([check(started="2026-12-19T11:54:59Z")]), "absent")
        self.assertEqual(self.assess([check(started="2026-12-19T11:55:00Z")]), "passed")
        self.assertEqual(self.assess([check(started=None)]), "absent")
        self.assertEqual(self.assess([check(started="yesterday")]), "absent")
        self.assertEqual(self.assess([check(started="2026-12-18T12:00:30Z"), check(status="queued", id=2)]), "running")

    def test_a_failure_before_anything_was_built_is_no_verdict(self):
        # Started 12:00:30. The default threshold is 90 seconds.
        self.assertEqual(self.assess([check(conclusion="failure", completed="2026-12-19T12:00:31Z")]), "inconclusive")
        self.assertEqual(self.assess([check(conclusion="action_required", completed="2026-12-19T12:00:31Z")]), "inconclusive")
        self.assertEqual(self.assess([check(conclusion="failure", completed="2026-12-19T12:01:59Z")]), "inconclusive")
        self.assertEqual(self.assess([check(conclusion="failure", completed="2026-12-19T12:02:00Z")]), "failed")
        self.assertEqual(self.assess([check(conclusion="action_required", completed="2026-12-19T12:02:00Z")]), "failed")
        # Without an end time it counts as a real failure.
        self.assertEqual(self.assess([check(conclusion="failure", completed=None)]), "failed")
        self.assertEqual(self.assess([check(conclusion="failure", completed="soon")]), "failed")
        # An end time before the start is nonsense, not a quick failure.
        self.assertEqual(self.assess([check(conclusion="failure", completed="2026-12-19T11:59:00Z")]), "failed")
        # A quick success is still a success, and a real failure beside a quick one still fails.
        self.assertEqual(self.assess([check(completed="2026-12-19T12:00:31Z")]), "passed")
        quick = check(BUILD, conclusion="failure", completed="2026-12-19T12:00:31Z")
        self.assertEqual(self.assess([quick, check(TEST, conclusion="failure")], (BUILD, TEST)), "failed")
        self.assertEqual(self.assess([quick, check(TEST)], (BUILD, TEST)), "inconclusive")

    def test_malformed_entries_are_ignored(self):
        self.assertEqual(self.assess([None, "x", {}, {"app": {"slug": "xcode-cloud"}}, check()]), "passed")


class WaitTests(unittest.TestCase):
    def test_pass(self):
        outcome, _ = wait(FakeApi([check()]))
        self.assertEqual(outcome.verdict, "pass")

    def test_waits_for_a_running_build(self):
        outcome, elapsed = wait(FakeApi([], [check(status="queued")], [check(status="in_progress")], [check()]))
        self.assertEqual(outcome.verdict, "pass")
        self.assertEqual(elapsed, 60)

    def test_does_not_pass_until_every_expected_check_passed(self):
        api = FakeApi([check(BUILD)], [check(BUILD)], [check(BUILD), check(TEST, status="in_progress")], [check(BUILD), check(TEST)])
        outcome, elapsed = wait(api, XCODE_CLOUD_CHECKS=f"{BUILD}\n{TEST}")
        self.assertEqual((outcome.verdict, elapsed), ("pass", 60))

    def test_failure_fails_the_job(self):
        outcome, _ = wait(FakeApi([check(conclusion="failure")]))
        self.assertIsNone(outcome.verdict)
        self.assertIn("failure", outcome.reason)

    def test_no_verdict_falls_back(self):
        for conclusion in ("cancelled", "skipped", "timed_out"):
            with self.subTest(conclusion):
                self.assertEqual(wait(FakeApi([check(conclusion=conclusion)]))[0].verdict, "fallback")

    def test_an_immediate_failure_falls_back_unless_the_threshold_is_off(self):
        quick = [check(conclusion="failure", completed="2026-12-19T12:00:40Z")]
        self.assertEqual(wait(FakeApi(quick))[0].verdict, "fallback")
        self.assertIsNone(wait(FakeApi(quick), XCODE_CLOUD_MIN_FAILURE_SECONDS="0")[0].verdict)
        self.assertEqual(wait(FakeApi(quick), XCODE_CLOUD_MIN_FAILURE_SECONDS="junk")[0].verdict, "fallback")

    def test_no_build_falls_back_after_the_start_timeout(self):
        outcome, elapsed = wait(FakeApi([]))
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 300))
        outcome, elapsed = wait(FakeApi([]), XCODE_CLOUD_START_TIMEOUT_SECONDS="60")
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 60))

    def test_a_build_that_starts_late_but_in_time_is_used(self):
        outcome, elapsed = wait(FakeApi(*([[]] * 14), [check()]))
        self.assertEqual((outcome.verdict, elapsed), ("pass", 280))

    def test_a_build_that_never_finishes_falls_back_after_the_wait_timeout(self):
        outcome, elapsed = wait(FakeApi([check(status="in_progress")]))
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 40 * 60))
        outcome, elapsed = wait(FakeApi([check(status="in_progress")]), XCODE_CLOUD_WAIT_MINUTES="10")
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 600))

    def test_a_result_that_arrives_on_the_last_poll_is_used(self):
        running = [check(status="in_progress")]
        outcome, elapsed = wait(FakeApi(*([running] * 30), [check()]), XCODE_CLOUD_WAIT_MINUTES="10")
        self.assertEqual((outcome.verdict, elapsed), ("pass", 600))

    def test_an_older_green_result_never_passes_a_later_run(self):
        outcome, elapsed = wait(FakeApi([check(started="2026-12-19T09:00:00Z")]))
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 300))

    def test_rerun_goes_to_the_mac_without_reading_anything(self):
        for attempt in ("2", "3", "", "x", None):
            with self.subTest(attempt):
                api = FakeApi([check()])
                self.assertEqual(wait(api, GITHUB_RUN_ATTEMPT=attempt)[0].verdict, "fallback")
                self.assertEqual(api.calls, 0)

    def test_missing_configuration_falls_back(self):
        for overrides in (
            {"XCODE_CLOUD_CHECKS": ""}, {"XCODE_CLOUD_CHECKS": None}, {"PULL_UPDATED_AT": ""}, {"PULL_UPDATED_AT": "soon"},
            {"HEAD_SHA": ""}, {"HEAD_SHA": "main"}, {"PULL_NUMBER": ""}, {"PULL_NUMBER": "0"}, {"GITHUB_REPOSITORY": ""},
        ):
            with self.subTest(overrides):
                api = FakeApi([check()])
                self.assertEqual(wait(api, **overrides)[0].verdict, "fallback")
                self.assertEqual(api.calls, 0)

    def test_a_superseded_commit_is_not_tested_further(self):
        moved = {"state": "open", "head": {"sha": "b" * 40}}
        for pull in (moved, {"state": "closed", "head": {"sha": SHA}}, {}):
            for runs in ([], [check(conclusion="cancelled")], [check()]):
                with self.subTest(pull=pull, runs=runs):
                    outcome, elapsed = wait(FakeApi(runs, pull=pull))
                    self.assertIsNone(outcome.verdict)
                    self.assertEqual(elapsed, 0)

    def test_github_errors_are_retried_then_fall_back(self):
        error = ci_lane.ApiError("boom")
        self.assertEqual(wait(FakeApi(error, error, [check()]))[0].verdict, "pass")
        outcome, elapsed = wait(FakeApi(error))
        self.assertEqual((outcome.verdict, elapsed), ("fallback", 80))

    def test_bad_timeouts_use_the_defaults(self):
        for value in ("0", "-5", "abc", "999999", ""):
            config = ci_lane.Config(env(XCODE_CLOUD_START_TIMEOUT_SECONDS=value, XCODE_CLOUD_WAIT_MINUTES=value))
            self.assertEqual((config.start_timeout, config.wait_timeout), (300, 2400))

    def test_timeout_and_minimum_failure_boundaries(self):
        for start, wait_minutes, minimum, expected in (
            (30, 1, 0, (30, 60, 0)), (1800, 60, 3600, (1800, 3600, 3600)),
            (29, 0, -1, (300, 2400, 90)), (1801, 61, 3601, (300, 2400, 90)),
        ):
            config = ci_lane.Config(env(
                XCODE_CLOUD_START_TIMEOUT_SECONDS=str(start),
                XCODE_CLOUD_WAIT_MINUTES=str(wait_minutes),
                XCODE_CLOUD_MIN_FAILURE_SECONDS=str(minimum),
            ))
            self.assertEqual((config.start_timeout, config.wait_timeout, config.min_failure), expected)


class WaitCommandTests(unittest.TestCase):
    def run_command(self, outcome=None, error=None):
        original = ci_lane.wait_for_verdict

        def fake(config, api):
            if error:
                raise error
            return outcome

        with tempfile.TemporaryDirectory() as folder:
            output, summary = Path(folder, "out"), Path(folder, "summary")
            output.write_text("")
            ci_lane.wait_for_verdict = fake
            try:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = ci_lane.main(["wait"], {**env(), "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)})
            finally:
                ci_lane.wait_for_verdict = original
            return code, output.read_text(), summary.read_text()

    def test_outputs(self):
        self.assertEqual(self.run_command(ci_lane.Outcome("pass", "ok", [check()]))[:2], (0, "verdict=pass\n"))
        self.assertEqual(self.run_command(ci_lane.Outcome("fallback", "none"))[:2], (0, "verdict=fallback\n"))

    def test_failure_exits_1_and_writes_no_verdict(self):
        code, output, summary = self.run_command(ci_lane.Outcome(None, "Xcode Cloud reported a failure.", [check(conclusion="failure")]))
        self.assertEqual((code, output), (1, ""))
        self.assertIn("https://example.invalid/build/1", summary)

    def test_an_unexpected_error_falls_back_to_the_mac(self):
        self.assertEqual(self.run_command(error=RuntimeError("surprise"))[:2], (0, "verdict=fallback\n"))


class ReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Real commit objects make the parent order and tree comparisons testable.
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.git_env = {
            "GIT_DIR": folder.name, "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test", "GIT_COMMITTER_EMAIL": "test",
        }

        def git(*args, data=""):
            return subprocess.check_output(["git", *args], input=data, text=True,
                                           env={**os.environ, **cls.git_env}).strip()

        git("init", "--bare", "--quiet")
        tree = git("mktree")
        other = git("mktree", data=f"040000 tree {tree}\tdir\n")
        base = git("commit-tree", other, "-m", "base")
        cls.pr = git("commit-tree", tree, "-p", base, "-m", "change")
        parents = ["-p", base, "-p", cls.pr]
        cls.merge = git("commit-tree", tree, *parents, "-m", "merge")
        cls.changed = git("commit-tree", other, *parents, "-m", "resolved")
        git("update-ref", "HEAD", cls.merge)

    def setUp(self):
        self.pull = {
            "merged_at": UPDATED, "merge_commit_sha": self.merge,
            "head": {"sha": self.pr, "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main"},
        }
        self.pulls = [self.pull]
        self.checks = []
        now = datetime.now(timezone.utc).isoformat()
        for i, name in enumerate(("Classify validation scope", "Swift package tests", "iOS unit and smoke UI tests",
                                  "CI required validation", "Xcode Cloud result"), 1):
            run = check("CI / " + name, app="github-actions", id=i, started=now, completed=now,
                        conclusion="skipped" if i == 5 else "success")
            run.update(head_sha=self.pr, check_suite={"id": 99},
                       details_url=f"https://github.com/owner/repo/actions/runs/11/job/{i}")
            self.checks.append(run)

    def decide(self, expected=False, *, responses=None, **overrides):
        with tempfile.TemporaryDirectory() as folder:
            output, summary = Path(folder, "out"), Path(folder, "summary")
            values = env(GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary),
                         GITHUB_SHA=self.merge, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main",
                         DEFAULT_BRANCH="main", ALLOW_PR_REUSE="true", HAS_PACKAGE_JOB="true", CODE_CHANGED="true")
            values.update(overrides)
            if responses is None:
                responses = [self.pulls, {"check_runs": self.checks}]
            with patch.dict(os.environ, self.git_env), patch.object(ci_lane.GitHubApi, "get", side_effect=responses) as get:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(ci_lane.main(["reuse"], values), 0)
            self.assertEqual(output.read_text(), f"pr_reuse={str(expected).lower()}\npr_reuse_sha={self.pr if expected else ''}\n",
                             summary.read_text())
            self.assertTrue(summary.read_text().strip())
            self.paths = [call.args[0] for call in get.call_args_list]
            return summary.read_text()

    def test_exact_merge_uses_only_commit_pulls_and_checks(self):
        self.decide(True)
        root = f"/repos/owner/repo/commits/{self.pr}"
        self.assertEqual(self.paths, [root + "/pulls", root + "/check-runs?filter=all&per_page=100&page=1"])
        for run in self.checks:
            run["name"] = run["name"].replace("CI / ", "Build / ")
            del run["check_suite"]
        self.decide()
        self.checks[1]["conclusion"] = "skipped"
        self.decide(True, CALLER_JOB_PREFIX="Build / ", HAS_PACKAGE_JOB="false")
        self.checks.pop(1)
        self.decide(True, CALLER_JOB_PREFIX="Build / ", HAS_PACKAGE_JOB="false")
        self.decide(CALLER_JOB_PREFIX="Build / ")

    def test_only_first_default_branch_code_push_can_reuse(self):
        for values in ({"ALLOW_PR_REUSE": "false"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_EVENT_NAME": "pull_request"},
                       {"DEFAULT_BRANCH": ""}, {"GITHUB_REF": "refs/heads/topic"}, {"CODE_CHANGED": "false"},
                       {"HAS_PACKAGE_JOB": "maybe"}, {"GITHUB_SHA": self.pr}):
            with self.subTest(values):
                self.decide(**values)
                self.assertEqual(self.paths, [])

    def test_non_merge_and_changed_merge_tree_never_read_github(self):
        for sha in (self.pr, self.changed):
            with patch.dict(os.environ, self.git_env):
                subprocess.run(["git", "update-ref", "HEAD", sha], check=True)
                try:
                    self.decide(GITHUB_SHA=sha)
                    self.assertEqual(self.paths, [])
                finally:
                    subprocess.run(["git", "update-ref", "HEAD", self.merge], check=True)

    def test_pr_must_be_unique_merged_and_from_this_repository(self):
        for replacement in ({"merged_at": None}, {"merge_commit_sha": SHA}, {"base": {"ref": "other"}},
                            {"head": {**self.pull["head"], "sha": SHA}},
                            {"head": {"sha": self.pr, "repo": {"full_name": "fork/repo"}}}):
            self.pulls = [{**self.pull, **replacement}]
            self.decide()
        self.pulls = [self.pull, self.pull]
        self.decide()

    def test_all_required_jobs_must_pass_on_one_head_run_and_suite(self):
        for change in ({"status": "in_progress"}, {"conclusion": "skipped"}, {"app": None}, {"head_sha": SHA},
                       {"details_url": "bad"}, {"details_url": "https://github.com/owner/repo/actions/runs/12/job/3"},
                       {"check_suite": {"id": 100}}, {"completed_at": None},
                       {"completed_at": (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()}):
            with self.subTest(change), patch.dict(self.checks[2], change):
                self.decide()
        self.checks[1]["conclusion"] = self.checks[2]["conclusion"] = "skipped"
        self.decide()  # docs only
        self.checks[4]["conclusion"] = "success"
        self.decide()  # cloud only

    def test_all_jobs_in_the_winning_run_count_and_newest_required_check_wins(self):
        extra = {**self.checks[0], "id": 10, "name": "Other"}
        self.checks.append(extra)
        for conclusion in ("failure", "cancelled", "skipped", None):
            extra["conclusion"] = conclusion
            self.decide()
        extra["details_url"] = "https://github.com/owner/repo/actions/runs/12/job/10"
        self.decide(True)
        extra.update(name=self.checks[2]["name"], conclusion="failure")
        self.decide()
        extra.update(app={"slug": "other"})
        self.decide(True)

    def test_max_age_is_bounded_and_applies_to_every_winner(self):
        self.checks[0]["completed_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.decide(PR_REUSE_MAX_AGE_HOURS="1")
        self.decide(True, PR_REUSE_MAX_AGE_HOURS="3")
        self.checks[3]["completed_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        self.decide(PR_REUSE_MAX_AGE_HOURS="99999")
        self.decide(True, PR_REUSE_MAX_AGE_HOURS="720")

    def test_pagination_and_api_errors_fall_back(self):
        page = {"check_runs": [check()] * 100}
        self.decide(True, responses=[self.pulls, page, {"check_runs": self.checks}])
        self.assertTrue(self.paths[-1].endswith("page=2"))
        self.decide(responses=[self.pulls] + [page] * 10)
        self.assertEqual(len(self.paths), 11)
        self.decide(responses=[self.pulls, {"check_runs": self.checks, "total_count": 6}])
        for error in (TimeoutError(), ValueError(), ci_lane.ApiError("HTTP 500"), {}, {"check_runs": None}):
            self.decide(responses=[self.pulls, error])
        for index, permission in enumerate(("pull-requests: read", "checks: read")):
            with patch("urllib.request.urlopen", side_effect=HTTPError("", 403, "Forbidden", {}, io.BytesIO())):
                with self.assertRaises(ci_lane.ApiError) as raised:
                    ci_lane.GitHubApi(ci_lane.Config(env())).get("/test")
            summary = self.decide(responses=[self.pulls] * index + [raised.exception])
            self.assertIn(permission, summary)
            self.assertIn("403", summary)


class GateTests(unittest.TestCase):
    def needs(self, lane="local", code="true", cloud="skipped", verdict=None, core="success", ios="success", tooling="success", scope="success"):
        outputs = {} if verdict is None else {"verdict": verdict}
        return {
            "scope": {"result": scope, "outputs": {"code": code, "lane": lane}},
            "tooling": {"result": tooling, "outputs": {}},
            "cloud": {"result": cloud, "outputs": outputs},
            "core": {"result": core, "outputs": {}},
            "ios": {"result": ios, "outputs": {}},
        }

    def errors(self, **values):
        return ci_lane.gate_errors(self.needs(**values), "code", ["tooling"], ["core", "ios"])

    def test_without_a_package_the_gate_only_requires_the_ios_job_on_the_mac(self):
        for options in ({}, {"lane": "cloud", "cloud": "success", "verdict": "fallback"}):
            needs = self.needs(core="skipped", **options)
            self.assertEqual(ci_lane.gate_errors(needs, "code", [], ["ios"]), [])
            self.assertTrue(ci_lane.gate_errors(needs, "code", [], ["core", "ios"]))
            needs["ios"]["result"] = "skipped"
            self.assertTrue(ci_lane.gate_errors(needs, "code", [], ["ios"]))
        cloud = self.needs(lane="cloud", cloud="success", verdict="pass", core="skipped", ios="skipped")
        self.assertEqual(ci_lane.gate_errors(cloud, "code", [], ["ios"]), [])

    def test_the_passing_outcomes(self):
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.errors(lane="cloud", cloud="success", verdict="pass", core="skipped", ios="skipped"), [])
        self.assertEqual(self.errors(lane="cloud", cloud="success", verdict="fallback"), [])
        self.assertEqual(self.errors(code="false", tooling="skipped", core="skipped", ios="skipped"), [])
        self.assertEqual(self.errors(lane="cloud", code="false", tooling="skipped", core="skipped", ios="skipped"), [])

    def test_everything_else_fails(self):
        for case in (
            {"scope": "failure"}, {"scope": "cancelled"}, {"code": ""}, {"code": None}, {"code": "yes"},
            {"lane": ""}, {"lane": None}, {"lane": "Cloud"}, {"lane": "true"},
            {"tooling": "failure"}, {"tooling": "skipped"}, {"tooling": "cancelled"},
            # Mac lane
            {"core": "failure"}, {"ios": "failure"}, {"ios": "skipped"}, {"core": "cancelled"}, {"ios": None},
            {"cloud": "success", "verdict": "pass"}, {"cloud": "failure"},
            # Cloud lane
            {"lane": "cloud", "cloud": "skipped"},
            {"lane": "cloud", "cloud": "failure", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "cancelled", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "cancelled"},
            {"lane": "cloud", "cloud": None},
            {"lane": "cloud", "cloud": "success", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "success", "verdict": "", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "success", "verdict": "Pass", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "success", "verdict": "true", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "success"},
            {"lane": "cloud", "cloud": "success", "verdict": ""},
            {"lane": "cloud", "cloud": "success", "verdict": "pass"},
            {"lane": "cloud", "cloud": "success", "verdict": "pass", "core": "skipped"},
            {"lane": "cloud", "cloud": "success", "verdict": "pass", "core": "skipped", "ios": "failure"},
            {"lane": "cloud", "cloud": "success", "verdict": "fallback", "core": "skipped", "ios": "skipped"},
            {"lane": "cloud", "cloud": "success", "verdict": "fallback", "ios": "failure"},
            {"lane": "cloud", "cloud": "success", "verdict": "fallback", "core": "cancelled"},
            # Docs-only change
            {"code": "false"},
            {"code": "false", "tooling": "skipped", "core": "skipped", "ios": "skipped", "cloud": "success", "verdict": "pass"},
            {"code": "false", "tooling": "skipped", "core": "success", "ios": "skipped"},
        ):
            with self.subTest(case):
                self.assertNotEqual(self.errors(**case), [])

    def test_missing_jobs_fail(self):
        for job in ("scope", "tooling", "cloud", "core", "ios"):
            with self.subTest(job):
                needs = self.needs()
                del needs[job]
                self.assertNotEqual(ci_lane.gate_errors(needs, "code", ["tooling"], ["core", "ios"]), [])
        self.assertNotEqual(ci_lane.gate_errors({}, "code", ["tooling"], ["core", "ios"]), [])

    def test_reuse_requires_explicit_gate_opt_in_and_consistent_results(self):
        args = ["gate", "--when", "code", "--job", "tooling", "--mac-job", "core", "--mac-job", "ios"]

        def gate(reuse=None, enabled=True, **kwargs):
            needs = self.needs(**kwargs)
            if reuse is not None:
                needs["scope"]["outputs"]["pr_reuse"] = reuse
            with redirect_stdout(io.StringIO()):
                return ci_lane.main(args + (["--allow-pr-reuse"] if enabled else []), {"NEEDS_JSON": json.dumps(needs)})

        skipped = {"core": "skipped", "ios": "skipped"}
        self.assertEqual(gate("true", **skipped), 0)
        self.assertEqual(gate("true", False, **skipped), 1)
        self.assertEqual(gate("false"), 0)
        self.assertEqual(gate("false", **skipped), 1)
        self.assertEqual(gate("false", lane="cloud", cloud="success", verdict="pass", **skipped), 0)
        self.assertEqual(gate(code="false", tooling="skipped", **skipped), 0)
        for value in (None, "", "yes", True):
            self.assertEqual(gate(value), 1)
        for change in ({"core": "success"}, {"ios": "failure"}, {"tooling": "skipped"}, {"scope": "failure"},
                       {"lane": "cloud"}, {"cloud": "success"}):
            self.assertEqual(gate("true", **{**skipped, **change}), 1)

    def test_gate_command(self):
        arguments = ["gate", "--when", "code", "--job", "tooling", "--mac-job", "core", "--mac-job", "ios"]
        self.assertEqual(ci_lane.main(arguments, {"NEEDS_JSON": json.dumps(self.needs())}), 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(ci_lane.main(arguments, {"NEEDS_JSON": json.dumps(self.needs(ios="failure"))}), 1)
            self.assertEqual(ci_lane.main(arguments, {"NEEDS_JSON": json.dumps(self.needs(lane="cloud", cloud="success"))}), 1)


if __name__ == "__main__":
    unittest.main()
