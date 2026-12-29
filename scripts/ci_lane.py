#!/usr/bin/env python3
"""Where a pull request's Mac validation runs: Xcode Cloud first, the Mac runner as fallback.

This file is shared unchanged by every repo that has the two lanes. Commands:

  lane   scope job. Writes lane=cloud|local to $GITHUB_OUTPUT.
  reuse  scope job. Check a default-branch merge against the PR's Mac checks.
  wait   cloud job. Waits for Xcode Cloud's result on the pull request's head
         commit and writes verdict=pass|fallback to $GITHUB_OUTPUT. Exits 1 when
         Xcode Cloud reports a failure, or when the commit is no longer the head
         of an open pull request.
  gate   required job. Checks that all selected validation passed.

Rules:
  - The cloud lane needs all of: a pull request from this repository, the first
    attempt of the run, the repository variable IOS_CI_LANE set to "cloud", and
    XCODE_CLOUD_CHECKS naming the checks Xcode Cloud posts. Anything else is the
    Mac ("local") lane, so a re-run always goes to the Mac.
  - "pass" needs every check named in XCODE_CLOUD_CHECKS, posted by the Xcode
    Cloud GitHub app on the head commit, started no earlier than this pull
    request update, and concluded "success". Only the newest check of each name
    counts.
  - "fallback" means Xcode Cloud gave no verdict (no build, cancelled, timed out,
    GitHub unreadable, any error in this script). The Mac jobs then decide.
  - A failure that ends within XCODE_CLOUD_MIN_FAILURE_SECONDS of starting is no
    verdict either: nothing was built, which is how running out of hours or a
    broken connection can look. A real build or test failure fails the job.
  - The gate fails closed: a missing or unexpected value is never a pass.

Only GitHub's API is read, with the job's own token. No Apple credentials.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

CLOUD, LOCAL = "cloud", "local"
PASS, FALLBACK = "pass", "fallback"
PASSED, FAILED, INCONCLUSIVE, ABSENT, RUNNING = "passed", "failed", "inconclusive", "absent", "running"
DEFAULT_APP_SLUG = "xcode-cloud"
# A check that started this long before the pull request update still counts as
# belonging to it (clock differences between GitHub and Apple).
FRESHNESS_SKEW = timedelta(minutes=5)


def parse_checks(value):
    """XCODE_CLOUD_CHECKS: one exact check name per line."""
    return [line.strip() for line in (value or "").splitlines() if line.strip()]


def parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def bounded_int(value, default, low, high):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


# ---------------------------------------------------------------- lane


def choose_lane(event_name, lane_variable, checks_variable, run_attempt, same_repository):
    """Returns (lane, reason). Anything unexpected is the Mac lane."""
    if (lane_variable or "").strip() != CLOUD:
        return LOCAL, "IOS_CI_LANE is not set to cloud."
    if event_name != "pull_request":
        return LOCAL, "Only pull requests use Xcode Cloud."
    if same_repository is not True:
        return LOCAL, "Pull requests from forks do not use Xcode Cloud."
    if run_attempt != 1:
        return LOCAL, "A re-run always uses the Mac."
    if not parse_checks(checks_variable):
        return LOCAL, "XCODE_CLOUD_CHECKS does not name the checks to wait for."
    return CLOUD, "Xcode Cloud first; the Mac runs only if Xcode Cloud gives no verdict."


def lane_command(env):
    lane, reason = choose_lane(
        env.get("GITHUB_EVENT_NAME"),
        env.get("IOS_CI_LANE"),
        env.get("XCODE_CLOUD_CHECKS"),
        bounded_int(env.get("GITHUB_RUN_ATTEMPT"), 0, 1, 10**6),
        env.get("SAME_REPOSITORY") == "true",
    )
    with open(env["GITHUB_OUTPUT"], "a") as output:
        output.write(f"lane={lane}\n")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"### Mac validation lane\n\n**{lane}**: {reason}\n\n")
    print(f"lane={lane}: {reason}")
    return 0


# ---------------------------------------------------------------- gate


def lane_errors(needs, mac_jobs, required, cloud_job="cloud"):
    """Gate errors for the jobs that run on Xcode Cloud or, failing that, on the Mac.

    needs is the required job's toJSON(needs). mac_jobs are the Mac jobs the cloud
    lane replaces. required says whether scope selected them for this change.
    """
    errors = []
    lane = ((needs.get("scope") or {}).get("outputs") or {}).get("lane")
    cloud = needs.get(cloud_job) or {}
    cloud_result = cloud.get("result")
    verdict = (cloud.get("outputs") or {}).get("verdict")
    results = {job: (needs.get(job) or {}).get("result") for job in mac_jobs}

    def expect(job, result, wanted, why):
        if result != wanted:
            errors.append(f"{job}: expected {wanted} ({why}), received {result}")

    if lane not in (CLOUD, LOCAL):
        return [f"Missing/invalid lane: {lane!r}"]
    if not required:
        expect(cloud_job, cloud_result, "skipped", "not selected for this change")
        for job, result in results.items():
            expect(job, result, "skipped", "not selected for this change")
    elif lane == LOCAL:
        expect(cloud_job, cloud_result, "skipped", "Mac lane")
        for job, result in results.items():
            expect(job, result, "success", "Mac lane")
    elif cloud_result != "success":
        errors.append(f"{cloud_job}: {cloud_result} (Xcode Cloud reported a failure, or its result could not be used)")
    elif verdict == PASS:
        for job, result in results.items():
            expect(job, result, "skipped", "Xcode Cloud passed")
    elif verdict == FALLBACK:
        for job, result in results.items():
            expect(job, result, "success", "Xcode Cloud gave no verdict, so the Mac decides")
    else:
        errors.append(f"{cloud_job}: missing/invalid verdict {verdict!r}")
    return errors


def gate_errors(needs, when, jobs, mac_jobs, allow_pr_reuse=False):
    """The whole gate for a repo with one scope flag: `when` is the scope output
    that says whether code validation was selected."""
    errors = []
    scope = needs.get("scope") or {}
    if scope.get("result") != "success":
        errors.append("scope must succeed")
    flag = (scope.get("outputs") or {}).get(when)
    if flag not in ("true", "false"):
        return errors + [f"Missing/invalid {when} classification"]
    for job in jobs:
        result = (needs.get(job) or {}).get("result")
        wanted = "success" if flag == "true" else "skipped"
        if result != wanted:
            errors.append(f"{job}: expected {wanted}, received {result}")
    if allow_pr_reuse and flag == "true":
        outputs = scope["outputs"]
        reuse = outputs.get("pr_reuse")
        if reuse not in ("true", "false"):
            return errors + ["Missing/invalid pr_reuse decision"]
        if reuse == "true":
            if outputs.get("lane") != LOCAL:
                errors.append("PR reuse requires the local lane")
            for job in ["cloud", *mac_jobs]:
                if (needs.get(job) or {}).get("result") != "skipped":
                    errors.append(f"{job}: expected skipped for PR reuse")
            return errors
    return errors + lane_errors(needs, mac_jobs, flag == "true")


def gate_command(env, when, jobs, mac_jobs, allow_pr_reuse=False):
    errors = gate_errors(json.loads(env["NEEDS_JSON"]), when, jobs, mac_jobs, allow_pr_reuse)
    for error in errors:
        print("::error::" + error)
    if errors:
        return 1
    print("All selected validation passed")
    return 0


# ---------------------------------------------------------------- wait


class Config:
    def __init__(self, env):
        self.repository = env.get("GITHUB_REPOSITORY", "")
        self.sha = env.get("HEAD_SHA", "")
        self.pull_number = bounded_int(env.get("PULL_NUMBER"), 0, 1, 10**9)
        self.run_attempt = bounded_int(env.get("GITHUB_RUN_ATTEMPT"), 0, 1, 10**6)
        self.names = parse_checks(env.get("XCODE_CLOUD_CHECKS"))
        self.app_slug = (env.get("XCODE_CLOUD_APP_SLUG") or "").strip() or DEFAULT_APP_SLUG
        updated = parse_time(env.get("PULL_UPDATED_AT"))
        self.not_before = updated - FRESHNESS_SKEW if updated else None
        # No build posted within this long: give up on Xcode Cloud for this run.
        self.start_timeout = bounded_int(env.get("XCODE_CLOUD_START_TIMEOUT_SECONDS"), 300, 30, 1800)
        # Longest wait for a verdict once this job has started.
        self.wait_timeout = 60 * bounded_int(env.get("XCODE_CLOUD_WAIT_MINUTES"), 40, 1, 60)
        # A failure this soon after starting cannot be a build or test result.
        self.min_failure = bounded_int(env.get("XCODE_CLOUD_MIN_FAILURE_SECONDS"), 90, 0, 3600)
        self.interval = 20
        self.max_api_errors = 5
        self.api_url = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
        self.token = env.get("GITHUB_TOKEN", "")

    def problem(self):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repository):
            return "The repository name is missing."
        if not re.fullmatch(r"[0-9a-f]{40}", self.sha):
            return "The pull request's head commit is missing."
        if not self.pull_number:
            return "The pull request number is missing."
        if self.not_before is None:
            return "The pull request's update time is missing, so a fresh result cannot be told from an old one."
        return None


class Outcome:
    """verdict is PASS, FALLBACK, or None. None fails the job."""

    def __init__(self, verdict, reason, checks=()):
        self.verdict = verdict
        self.reason = reason
        self.checks = list(checks)


class ApiError(Exception):
    pass


class GitHubApi:
    def __init__(self, config):
        self.config = config

    def get(self, path):
        request = urllib.request.Request(self.config.api_url + path, headers={
            "Authorization": f"Bearer {self.config.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-lane",
        })
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except (urllib.error.URLError, OSError, ValueError) as error:
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            raise ApiError(f"{path}: {error}") from error

    def pull_request(self):
        return self.get(f"/repos/{self.config.repository}/pulls/{self.config.pull_number}")

    def check_runs(self, *, verify_count=False):
        runs = []
        total = None
        for page in range(1, 11):
            payload = self.get(
                f"/repos/{self.config.repository}/commits/{self.config.sha}/check-runs?filter=all&per_page=100&page={page}")
            batch = payload.get("check_runs") if isinstance(payload, dict) else None
            if not isinstance(batch, list):
                raise ApiError("Malformed check-runs response")
            runs.extend(batch)
            if verify_count and "total_count" in payload:
                if total is None:
                    total = payload["total_count"]
                if type(total) is not int or total != payload["total_count"] or total < len(runs):
                    raise ApiError("Inconsistent check-runs count")
            if len(batch) < 100:
                if total is not None and total != len(runs):
                    raise ApiError("Incomplete check-runs response")
                return runs
        raise ApiError("Too many check runs to read")


# ---------------------------------------------------------------- reuse


def git(*args):
    return subprocess.check_output(["git", *args], text=True, timeout=10, stderr=subprocess.PIPE).strip()


def verified_run(checks, sha, prefix, has_package, max_age):
    required = {prefix + name for name in (
        "Classify validation scope", "iOS unit and smoke UI tests", "CI required validation",
    )}
    optional = {prefix + "Xcode Cloud result"}
    (required if has_package else optional).add(prefix + "Swift package tests")

    newest = {}
    actions = []
    for check in checks:
        if (check.get("app") or {}).get("slug") != "github-actions" or check.get("head_sha") != sha:
            continue
        match = re.search(r"/actions/runs/([1-9][0-9]*)/job/[1-9][0-9]*$", check.get("details_url") or "")
        if not match:
            raise ApiError("Cannot identify the workflow run for a GitHub Actions check.")
        run_id = match.group(1)
        actions.append((run_id, check))
        name = check["name"]
        if name in required:
            if type(check.get("id")) is not int or check["id"] <= 0:
                raise ApiError("Missing or invalid check ID.")
            key = (check["id"], parse_time(check.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))
            if name not in newest or key > newest[name][0]:
                newest[name] = (key, run_id, check)

    if newest.keys() != required:
        raise ApiError("Missing a required PR check. Check the caller job prefix and package configuration.")
    run_ids = {entry[1] for entry in newest.values()}
    suites = {(check.get("check_suite") or {}).get("id") for _, _, check in newest.values()}
    if len(run_ids) != 1 or len(suites - {None}) > 1:
        raise ApiError("The newest required checks do not share one workflow run and check suite.")
    winner = run_ids.pop()
    now = datetime.now(timezone.utc)
    for _, _, check in newest.values():
        completed = parse_time(check.get("completed_at"))
        if not completed or not now - max_age <= completed <= now + FRESHNESS_SKEW:
            raise ApiError("A required PR check has no recent completion time.")
    for run_id, check in actions:
        if run_id != winner:
            continue
        skipped = check["name"] in optional and check.get("conclusion") == "skipped"
        if check.get("status") != "completed" or not (check.get("conclusion") == "success" or skipped):
            raise ApiError(f"PR run {winner} has an unsuccessful, incomplete or unexpectedly skipped check.")
    return winner


def reuse_decision(env):
    branch = env.get("DEFAULT_BRANCH")
    if env.get("ALLOW_PR_REUSE") != "true":
        return "", "PR reuse is disabled."
    if env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_RUN_ATTEMPT") != "1":
        return "", "Only the first push attempt can reuse PR checks."
    if not branch or env.get("GITHUB_REF") != f"refs/heads/{branch}":
        return "", "The push does not target the default branch."
    if env.get("CODE_CHANGED") != "true":
        return "", "Code validation was not selected."
    if env.get("HAS_PACKAGE_JOB") not in ("true", "false"):
        return "", "Unknown package configuration."

    head = env.get("GITHUB_SHA", "")
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return "", "Invalid commit or repository."
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()
    if len(parents) != 3 or parents[0] != head:
        return "", "HEAD is not the expected two-parent merge."
    pr_sha = parents[2]
    if git("rev-parse", head + "^{tree}") != git("rev-parse", pr_sha + "^{tree}"):
        return "", "The merge changed the PR tree."

    api = GitHubApi(Config({**env, "HEAD_SHA": pr_sha}))
    permission = "pull-requests: read"
    try:
        pulls = api.get(f"/repos/{repo}/commits/{pr_sha}/pulls")
        if not isinstance(pulls, list) or len(pulls) != 1:
            return "", "No unique PR associated with the second parent."
        pull = pulls[0]
        source = pull.get("head") or {}
        if not (pull.get("merged_at") and pull.get("merge_commit_sha") == head and source.get("sha") == pr_sha
                and (source.get("repo") or {}).get("full_name") == repo and (pull.get("base") or {}).get("ref") == branch):
            return "", "The PR does not prove this same-repository merge."
        permission = "checks: read"
        checks = api.check_runs(verify_count=True)
    except ApiError as error:
        return "", f"GitHub read failed ({error}). Check caller permission `{permission}`."
    hours = bounded_int(env.get("PR_REUSE_MAX_AGE_HOURS"), 168, 1, 720)
    run_id = verified_run(checks, pr_sha, env.get("CALLER_JOB_PREFIX", "CI / "),
                          env["HAS_PACKAGE_JOB"] == "true", timedelta(hours=hours))
    return pr_sha, f"PR run {run_id} passed the Mac checks for the identical tree at `{pr_sha}`."


def reuse_command(env):
    try:
        sha, reason = reuse_decision(env)
    except ApiError as error:
        sha, reason = "", str(error)
    except Exception as error:  # Any unreadable Git or API evidence leaves Mac validation enabled.
        sha, reason = "", f"Could not verify Git or PR evidence ({type(error).__name__})."
    reuse = "true" if sha else "false"
    with open(env["GITHUB_OUTPUT"], "a") as output:
        output.write(f"pr_reuse={reuse}\npr_reuse_sha={sha}\n")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"### PR validation reuse: {reuse}\n\n{reason}\n\n")
    print(f"pr_reuse={reuse}: {reason}")
    return 0


# ---------------------------------------------------------------- wait


def ended_too_soon(run, seconds):
    started, completed = parse_time(run.get("started_at")), parse_time(run.get("completed_at"))
    return bool(started and completed and 0 <= (completed - started).total_seconds() < seconds)


def assess(check_runs, names, app_slug, not_before, min_failure=0):
    """Returns (state, checks). Looks only at the newest fresh check of each
    expected name from the Xcode Cloud app."""
    newest = {}
    for run in check_runs:
        if not isinstance(run, dict) or (run.get("app") or {}).get("slug") != app_slug:
            continue
        name = run.get("name")
        started = parse_time(run.get("started_at"))
        if name not in names or started is None or started < not_before:
            continue
        # GitHub check run IDs increase monotonically as new check runs are created;
        # Xcode Cloud posts a new check run on completion whose started_at is the
        # action's actual start time (which can be earlier than a prior queued check
        # run's started_at), so id takes precedence over started_at.
        key = (run["id"] if isinstance(run.get("id"), int) else 0, started)
        if name not in newest or key > newest[name][0]:
            newest[name] = (key, run)
    runs = [newest[name][1] for name in names if name in newest]
    done = [run for run in runs if run.get("status") == "completed"]
    # Xcode Cloud reports test failures with conclusion "action_required" and build/error
    # failures with "failure"; both count as real failures once past min_failure seconds.
    failed = [run for run in done if run.get("conclusion") in ("failure", "action_required") and not ended_too_soon(run, min_failure)]
    if failed:
        return FAILED, failed
    other = [run for run in done if run.get("conclusion") != "success"]
    if other:
        return INCONCLUSIVE, other
    if len(runs) < len(names):
        return ABSENT, [{"name": name} for name in names if name not in newest]
    if len(done) < len(runs):
        return RUNNING, runs
    return PASSED, runs


def wait_for_verdict(config, api, clock=time.monotonic, sleep=time.sleep, log=print):
    if config.run_attempt != 1:
        return Outcome(FALLBACK, "This is a re-run, and a re-run always uses the Mac.")
    if not config.names:
        return Outcome(FALLBACK, "XCODE_CLOUD_CHECKS does not name the checks to wait for.")
    problem = config.problem()
    if problem:
        return Outcome(FALLBACK, problem)
    started = clock()
    api_errors = 0
    last_state = None
    while True:
        elapsed = clock() - started
        try:
            pull = api.pull_request()
            runs = api.check_runs()
            api_errors = 0
        except ApiError as error:
            api_errors += 1
            log(f"GitHub read failed ({api_errors}/{config.max_api_errors}): {error}")
            if api_errors >= config.max_api_errors or elapsed >= config.wait_timeout:
                return Outcome(FALLBACK, "GitHub could not be read for Xcode Cloud's result.")
            sleep(config.interval)
            continue
        if pull.get("state") != "open" or (pull.get("head") or {}).get("sha") != config.sha:
            return Outcome(None, "This commit is no longer the head of an open pull request, so it is not tested further.")
        state, checks = assess(runs, config.names, config.app_slug, config.not_before, config.min_failure)
        if state != last_state:
            log(f"{int(elapsed)}s: Xcode Cloud is {state}: " + ", ".join(str(check.get("name")) for check in checks))
            last_state = state
        if state == FAILED:
            return Outcome(None, "Xcode Cloud reported a failure. To test this commit on the Mac instead, re-run the failed jobs.", checks)
        if state == PASSED:
            return Outcome(PASS, "Xcode Cloud passed every expected check.", checks)
        if state == INCONCLUSIVE:
            return Outcome(FALLBACK, "Xcode Cloud ended without a verdict (cancelled, skipped, or failed before anything was built).", checks)
        if state == ABSENT and elapsed >= config.start_timeout:
            return Outcome(FALLBACK, f"Xcode Cloud posted no build within {config.start_timeout} seconds.", checks)
        if elapsed >= config.wait_timeout:
            return Outcome(FALLBACK, f"Xcode Cloud gave no verdict within {config.wait_timeout // 60} minutes.", checks)
        sleep(config.interval)


def report(outcome, env):
    lines = [f"- {check.get('name')}: {check.get('conclusion') or check.get('status') or 'not posted'}"
             + (f" ([build]({check.get('details_url') or check.get('html_url')}))"
                if check.get("details_url") or check.get("html_url") else "")
             for check in outcome.checks]
    heading = {PASS: "passed", FALLBACK: "no verdict, the Mac decides"}.get(outcome.verdict, "failed")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"### Xcode Cloud: {heading}\n\n{outcome.reason}\n\n" + "\n".join(lines) + "\n")
    print(outcome.reason)
    print("\n".join(lines))
    if outcome.verdict is None:
        print("::error::" + outcome.reason)
        return 1
    with open(env["GITHUB_OUTPUT"], "a") as output:
        output.write(f"verdict={outcome.verdict}\n")
    return 0


def wait_command(env):
    try:
        config = Config(env)
        outcome = wait_for_verdict(config, GitHubApi(config))
    except Exception as error:  # noqa: BLE001 - when this script cannot decide, the Mac does
        traceback.print_exc()
        outcome = Outcome(FALLBACK, f"The wait for Xcode Cloud stopped on an error ({type(error).__name__}).")
    return report(outcome, env)


def main(argv=None, env=None):
    env = os.environ if env is None else env
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # show progress while waiting, not at the end
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("lane")
    commands.add_parser("wait")
    commands.add_parser("reuse")
    gate = commands.add_parser("gate")
    gate.add_argument("--allow-pr-reuse", action="store_true")
    gate.add_argument("--when", required=True, help="scope output that selects code validation")
    gate.add_argument("--job", action="append", default=[], help="job that must succeed when selected")
    gate.add_argument("--mac-job", action="append", default=[], help="Mac job the cloud lane replaces")
    args = parser.parse_args(argv)
    if args.command == "lane":
        return lane_command(env)
    if args.command == "wait":
        return wait_command(env)
    if args.command == "reuse":
        return reuse_command(env)
    return gate_command(env, args.when, args.job, args.mac_job, args.allow_pr_reuse)


if __name__ == "__main__":
    sys.exit(main())
