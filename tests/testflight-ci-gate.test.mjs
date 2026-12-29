import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { evaluateCiEvidence } from "../scripts/testflight-ci-gate.mjs";

const REPOSITORY = "owner/example-app";
const SHA = "a".repeat(40);
const RUN = {
	id: 500, run_attempt: 1, workflow_id: 9, path: ".github/workflows/ci.yml", head_sha: SHA, head_branch: "main",
	event: "push", status: "completed", conclusion: "success",
	repository: { full_name: REPOSITORY }, head_repository: { full_name: REPOSITORY },
};

function job(name, steps, conclusion = "success") {
	return {
		name, status: "completed", conclusion, head_sha: SHA, run_id: RUN.id, run_attempt: RUN.run_attempt,
		steps: steps.map((step) => ({ name: step, status: "completed", conclusion: "success" })),
	};
}

function mainRunJobs(prefix = "CI / ") {
	return [
		job(prefix + "Classify validation scope", ["Classify complete change range", "Choose the Mac validation lane"]),
		job(prefix + "Xcode Cloud result", [], "skipped"),
		job(prefix + "Swift package tests", ["Test Swift package"]),
		job(prefix + "iOS unit and smoke UI tests", ["Run unit and smoke UI tests"]),
		job(prefix + "CI required validation", ["Require successful selected validation"]),
	];
}

function evaluate(jobs, env = {}, { run = RUN, current = run, newer = [], ...options } = {}) {
	const get = async (path) => {
		if (path.endsWith("/workflows/" + run.path.split("/").at(-1))) return { id: run.workflow_id, path: run.path };
		if (path.includes("/workflows/9/runs?")) return { workflow_runs: [run, ...newer] };
		if (path.includes("/runs/500/attempts/1/jobs?")) return { jobs };
		if (path.endsWith("/runs/500")) return current;
		throw new Error("Unexpected read: " + path);
	};
	return evaluateCiEvidence({ repository: REPOSITORY, sha: SHA, allowSmokeCiReuse: true, get, env, ...options });
}

test("a main run that skipped only the prefixed Xcode Cloud job is release evidence", async () => {
	const result = await evaluate(mainRunJobs());
	assert.equal(result.reuseCi, true, result.reason);
	assert.equal(result.runId, RUN.id);
	assert.equal(result.runAttempt, RUN.run_attempt);
});

test("the default job names and proof steps are present in the reusable workflow", () => {
	const source = readFileSync(new URL("../.github/workflows/ios-ci.yml", import.meta.url), "utf8");
	const names = source.split("\n").map((line) => line.trim());
	for (const entry of mainRunJobs("")) {
		assert.ok(names.includes("name: " + entry.name), entry.name);
		for (const step of entry.steps) assert.ok(names.includes("- name: " + step.name), step.name);
	}
});

test("an empty caller prefix matches a non-reusable workflow", async () => {
	assert.equal((await evaluate(mainRunJobs(""), { CI_CALLER_JOB_PREFIX: "" })).reuseCi, true);
	assert.equal((await evaluate(mainRunJobs(""))).reuseCi, false);
	const jobs = mainRunJobs();
	jobs[1].name = "Xcode Cloud result";
	assert.equal((await evaluate(jobs)).reuseCi, false);
});

test("any other skipped job invalidates CI evidence by default", async () => {
	for (const index of [0, 2, 3, 4]) {
		const jobs = mainRunJobs();
		jobs[index].conclusion = "skipped";
		assert.equal((await evaluate(jobs)).reuseCi, false, jobs[index].name);
	}
	assert.equal((await evaluate([...mainRunJobs(), job("Other", [], "skipped")])).reuseCi, false);
});

test("a caller without a package can skip or omit the package job, but cannot fail it", async () => {
	const env = { CI_HAS_PACKAGE_JOB: "false" };
	const jobs = mainRunJobs();
	jobs[2] = job("CI / Swift package tests", [], "skipped");
	assert.equal((await evaluate(jobs, env)).reuseCi, true);
	assert.equal((await evaluate(jobs, { CI_HAS_PACKAGE_JOB: "no" })).reuseCi, false);
	jobs[2].conclusion = "failure";
	assert.equal((await evaluate(jobs, env)).reuseCi, false);
	jobs.splice(2, 1);
	assert.equal((await evaluate(jobs, env)).reuseCi, true);
	assert.equal((await evaluate(jobs)).reuseCi, false);
});

test("custom workflow file, caller prefix, job and step names must match exactly", async () => {
	const env = {
		CI_WORKFLOW_FILE: "validate.yaml", CI_CALLER_JOB_PREFIX: "Checks / ",
		CI_SCOPE_JOB_NAME: "Scope", CI_CLOUD_JOB_NAME: "Cloud", CI_PACKAGE_JOB_NAME: "Package",
		CI_NATIVE_JOB_NAME: "Native", CI_REQUIRED_JOB_NAME: "Gate", CI_PACKAGE_STEP_NAME: "Run package",
	};
	const run = { ...RUN, path: ".github/workflows/validate.yaml" };
	const jobs = mainRunJobs();
	["Scope", "Cloud", "Package", "Native", "Gate"].forEach((name, i) => { jobs[i].name = "Checks / " + name; });
	jobs[2].steps[0].name = "Run package";
	assert.equal((await evaluate(jobs, env, { run })).reuseCi, true);
	for (const key of Object.keys(env)) {
		assert.equal((await evaluate(jobs, { ...env, [key]: "other" }, { run })).reuseCi, false, key);
	}
	jobs[2].conclusion = "skipped";
	assert.equal((await evaluate(jobs, { ...env, CI_HAS_PACKAGE_JOB: "false" }, { run })).reuseCi, true);
});

test("the Xcode Cloud wait may only be skipped or successful", async () => {
	for (const conclusion of ["failure", "cancelled", "timed_out", "success"]) {
		const jobs = mainRunJobs();
		jobs[1].conclusion = conclusion;
		assert.equal((await evaluate(jobs)).reuseCi, conclusion === "success", conclusion);
	}
});

test("custom names cannot hide a required package job or merge two roles", async () => {
	const jobs = mainRunJobs("");
	const env = { CI_CALLER_JOB_PREFIX: "", CI_PACKAGE_JOB_NAME: "__proto__" };
	jobs.splice(2, 1);
	assert.equal((await evaluate(jobs, env)).reuseCi, false);
	jobs.push(job("__proto__", ["Test Swift package"]));
	assert.equal((await evaluate(jobs, env)).reuseCi, true);
	assert.equal((await evaluate(jobs, { ...env, CI_NATIVE_JOB_NAME: "__proto__" })).reuseCi, false);
});

test("a cloud pass with skipped Mac jobs does not prove a main run", async () => {
	const jobs = mainRunJobs();
	jobs[1].conclusion = "success";
	jobs[2].conclusion = jobs[3].conclusion = "skipped";
	assert.equal((await evaluate(jobs)).reuseCi, false);
	assert.equal((await evaluate(jobs, { CI_HAS_PACKAGE_JOB: "false" })).reuseCi, false);
});

test("missing, duplicate and stale jobs or proof steps require full tests", async () => {
	for (const index of [0, 2, 3, 4]) {
		for (const change of [
			(jobs) => jobs.splice(index, 1),
			(jobs) => jobs.push(jobs[index]),
			(jobs) => { jobs[index].head_sha = "b".repeat(40); },
			(jobs) => { jobs[index].run_attempt = 2; },
			(jobs) => { jobs[index].steps = []; },
			(jobs) => jobs[index].steps.push(jobs[index].steps[0]),
			(jobs) => { jobs[index].steps[0].conclusion = "skipped"; },
		]) {
			const jobs = mainRunJobs();
			change(jobs);
			assert.equal((await evaluate(jobs)).reuseCi, false);
		}
	}
});

test("smoke evidence cannot replace full tests for an external release", async () => {
	const jobs = mainRunJobs();
	assert.equal((await evaluate(jobs, {}, { allowSmokeCiReuse: false })).reuseCi, false);
	jobs[3].steps[0].name = "Run unit and full UI tests";
	assert.equal((await evaluate(jobs, {}, { allowSmokeCiReuse: false })).reuseCi, true);
	assert.equal((await evaluate(jobs, {}, { forceFullTests: true })).reuseCi, false);
});

test("wrong source, changed attempt and newer unsuccessful run invalidate evidence", async () => {
	for (const options of [
		{ run: { ...RUN, event: "pull_request" } },
		{ run: { ...RUN, head_repository: { full_name: "fork/example-app" } } },
		{ run: { ...RUN, head_branch: "other" } },
		{ run: { ...RUN, head_sha: "c".repeat(40) } },
		{ current: { ...RUN, run_attempt: 2 } },
		{ newer: [{ ...RUN, id: 501, conclusion: "failure" }] },
		{ excludeRunId: RUN.id },
	]) {
		assert.equal((await evaluate(mainRunJobs(), {}, options)).reuseCi, false);
	}
});

test("the CLI supplies all four action outputs even when forced to run full tests", (t) => {
	const directory = mkdtempSync(join(tmpdir(), "ci-gate-"));
	t.after(() => rmSync(directory, { recursive: true, force: true }));
	const output = join(directory, "output");
	const summary = join(directory, "summary");
	const script = fileURLToPath(new URL("../scripts/testflight-ci-gate.mjs", import.meta.url));
	execFileSync(process.execPath, [script], {
		env: { GITHUB_OUTPUT: output, GITHUB_STEP_SUMMARY: summary, FORCE_FULL_TESTS: "true" },
	});
	assert.equal(readFileSync(output, "utf8"), "reuse_ci=false\nci_run_id=\nci_run_attempt=\nreason=Full release tests explicitly requested.\n");
	assert.match(readFileSync(summary, "utf8"), /full release tests/);
});

const PR_SHA = "b".repeat(40);
const TREE = "c".repeat(40);
const PR_RUN = { ...RUN, id: 410, run_attempt: 2, head_sha: PR_SHA, head_branch: "topic", event: "pull_request" };

function skippedMainJobs() {
	const jobs = mainRunJobs();
	for (const index of [2, 3]) jobs[index] = job(jobs[index].name, [], "skipped");
	return jobs;
}

function prJobs() {
	return mainRunJobs().map((entry) => ({
		...entry, head_sha: PR_SHA, run_id: PR_RUN.id, run_attempt: PR_RUN.run_attempt,
	}));
}

function evaluateMerge({
	main = [RUN], mainJobs = skippedMainJobs(), pr = [PR_RUN], jobs = prJobs(), currentPr = PR_RUN,
	currentMain = RUN, parents = [{ sha: "d".repeat(40) }, { sha: PR_SHA }], tree = TREE, prTree = TREE,
	failAt, reads = [], env = {}, prCount = pr.length, ...options
} = {}) {
	const get = async (path) => {
		reads.push(path);
		if (failAt && path.includes(failAt)) throw new Error("HTTP 403");
		const root = "/repos/" + REPOSITORY;
		switch (path.slice(root.length)) {
			case "/actions/workflows/ci.yml": return { id: RUN.workflow_id, path: RUN.path };
			case "/actions/workflows/9/runs?head_sha=" + SHA + "&branch=main&per_page=100&page=1":
				return { workflow_runs: main };
			case "/actions/runs/500/attempts/1/jobs?&per_page=100&page=1": return { jobs: mainJobs };
			case "/actions/runs/500": return currentMain;
			case "/commits/" + SHA: return { sha: SHA, parents, commit: { tree: { sha: tree } } };
			case "/commits/" + PR_SHA: return { sha: PR_SHA, commit: { tree: { sha: prTree } } };
			case "/actions/workflows/9/runs?head_sha=" + PR_SHA + "&event=pull_request&per_page=100&page=1":
				return { workflow_runs: pr, total_count: prCount };
			case "/actions/runs/410/attempts/2/jobs?&per_page=100&page=1": return { jobs };
			case "/actions/runs/410": return currentPr;
			default: throw new Error("Unexpected read: " + path);
		}
	};
	return evaluateCiEvidence({ repository: REPOSITORY, sha: SHA, allowSmokeCiReuse: true, get, env, ...options });
}

test("tree-identical PR smoke evidence returns the PR attempt and both commits", async () => {
	const result = await evaluateMerge();
	assert.equal(result.reuseCi, true, result.reason);
	assert.equal(result.runId, PR_RUN.id);
	assert.equal(result.runAttempt, PR_RUN.run_attempt);
	assert.ok(result.reason.includes(SHA) && result.reason.includes(PR_SHA));
	const jobs = prJobs();
	jobs.splice(2, 1);
	assert.equal((await evaluateMerge({ jobs, env: { CI_HAS_PACKAGE_JOB: "false" } })).reuseCi, true);
	assert.equal((await evaluateMerge({ jobs })).reuseCi, false);
});

test("external releases still require the full suite on the PR", async () => {
	const jobs = prJobs();
	const options = { jobs, allowSmokeCiReuse: false };
	assert.equal((await evaluateMerge(options)).reuseCi, false);
	jobs[3].steps[0].name = "Run unit and full UI tests";
	assert.equal((await evaluateMerge(options)).reuseCi, true);
	assert.equal((await evaluateMerge({ ...options, forceFullTests: true })).reuseCi, false);
});

test("direct main proof takes priority and a missing or unsuccessful main never looks up the PR", async () => {
	const reads = [];
	assert.equal((await evaluateMerge({ mainJobs: mainRunJobs(), reads })).runId, RUN.id);
	for (const main of [[], ...["failure", "cancelled", null].map((conclusion) => [
		RUN, { ...RUN, id: 501, status: conclusion ? "completed" : "in_progress", conclusion },
	])]) {
		assert.equal((await evaluateMerge({ main, reads })).reuseCi, false);
	}
	assert.ok(!reads.some((path) => path.includes("/commits/")));
});

test("the skipped main run must prove scope and gate and have no unrelated gaps", async () => {
	for (const change of [
		(jobs) => { jobs[0].steps = []; },
		(jobs) => { jobs[4].steps[0].conclusion = "skipped"; },
		(jobs) => { jobs[4].run_attempt = 2; },
		(jobs) => { jobs[2].conclusion = "failure"; },
		(jobs) => { jobs[3].status = "queued"; },
		(jobs) => { jobs[0].conclusion = "cancelled"; },
		(jobs) => jobs.push(job("Other", [], "skipped")),
		(jobs) => jobs.splice(3, 1),
	]) {
		const mainJobs = skippedMainJobs();
		change(mainJobs);
		const reads = [];
		assert.equal((await evaluateMerge({ mainJobs, reads })).reuseCi, false);
		assert.ok(!reads.some((path) => path.includes("/commits/")));
	}
});

test("a non-merge, malformed identity, mismatched tree or unreadable evidence falls back", async () => {
	for (const options of [
		{ parents: [{ sha: PR_SHA }] }, { parents: [{}, { sha: "bad" }] },
		{ prTree: SHA }, { tree: "bad", prTree: "bad" },
		...["/commits/" + SHA, "/commits/" + PR_SHA, "event=pull_request", "/runs/410/attempts", "/runs/410"]
			.map((failAt) => ({ failAt })),
	]) assert.equal((await evaluateMerge(options)).reuseCi, false);
});

test("PR proof must be from the trusted workflow, same repository and current attempts", async () => {
	for (const change of [
		{ head_repository: { full_name: "fork/example-app" } }, { repository: null }, { head_sha: SHA },
		{ workflow_id: 10 }, { path: ".github/workflows/other.yml" }, { event: "push" },
	]) assert.equal((await evaluateMerge({ pr: [{ ...PR_RUN, ...change }] })).reuseCi, false);
	for (const options of [
		{ pr: [] }, { prCount: 2 }, { excludeRunId: PR_RUN.id },
		{ pr: [PR_RUN, { ...PR_RUN, id: 411, conclusion: "failure" }] },
		{ currentPr: { ...PR_RUN, id: 411 } }, { currentPr: { ...PR_RUN, run_attempt: 3 } }, { currentMain: { ...RUN, status: "in_progress" } },
	]) assert.equal((await evaluateMerge(options)).reuseCi, false);
	for (const index of [0, 2, 3, 4]) {
		const jobs = prJobs();
		jobs[index].steps[0].conclusion = "skipped";
		assert.equal((await evaluateMerge({ jobs })).reuseCi, false);
	}
});
