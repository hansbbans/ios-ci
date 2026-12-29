import { appendFile } from "node:fs/promises";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

// Internal releases can reuse a successful smoke run. Other releases need the full suite.
export const FULL_SUITE_STEP = "Run unit and full UI tests";
export const SMOKE_SUITE_STEP = "Run unit and smoke UI tests";
export const MAIN_EVENTS = new Set(["push", "schedule", "workflow_dispatch"]);
const MAX_CANDIDATE_RUNS = 20;

function jobRequirements(env) {
	const prefix = env.CI_CALLER_JOB_PREFIX ?? "CI / ";
	const hasPackage = env.CI_HAS_PACKAGE_JOB ?? "true";
	if (!["true", "false"].includes(hasPackage)) throw new Error("Invalid CI_HAS_PACKAGE_JOB.");
	const scope = prefix + (env.CI_SCOPE_JOB_NAME || "Classify validation scope");
	const required = prefix + (env.CI_REQUIRED_JOB_NAME || "CI required validation");
	const packageJob = prefix + (env.CI_PACKAGE_JOB_NAME || "Swift package tests");
	const native = prefix + (env.CI_NATIVE_JOB_NAME || "iOS unit and smoke UI tests");
	const cloud = prefix + (env.CI_CLOUD_JOB_NAME || "Xcode Cloud result");
	if (new Set([scope, required, packageJob, native, cloud]).size !== 5) {
		throw new Error("CI job names must be distinct.");
	}

	// These names mirror ios-ci.yml. The native suite is checked separately.
	const REQUIRED_STEPS = new Map([
		[scope, [env.CI_SCOPE_STEP_NAME || "Classify complete change range"]],
		[required, [env.CI_REQUIRED_STEP_NAME || "Require successful selected validation"]],
		[native, []],
	]);
	const optional = new Set([cloud]);
	if (hasPackage === "true") {
		REQUIRED_STEPS.set(packageJob, [env.CI_PACKAGE_STEP_NAME || "Test Swift package"]);
	} else {
		optional.add(packageJob); // A caller without a package still reports a skipped job.
	}
	return {
		required: REQUIRED_STEPS, optional, native, packageJob,
		fullStep: env.CI_FULL_SUITE_STEP_NAME || FULL_SUITE_STEP,
		smokeStep: env.CI_SMOKE_SUITE_STEP_NAME || SMOKE_SUITE_STEP,
	};
}

async function readPages(get, path, key) {
	const items = [];
	let total;
	for (let page = 1; ; page += 1) {
		if (page > 10) return null;
		const payload = await get(`${path}&per_page=100&page=${page}`);
		if (!Array.isArray(payload[key])) throw new Error(`Malformed CI ${key} response.`);
		items.push(...payload[key]);
		if ("total_count" in payload) {
			total ??= payload.total_count;
			if (!Number.isSafeInteger(total) || total !== payload.total_count || total < items.length) {
				throw new Error(`Inconsistent CI ${key} count.`);
			}
		}
		if (payload[key].length < 100) {
			if (total !== undefined && total !== items.length) throw new Error(`Incomplete CI ${key} response.`);
			return items;
		}
	}
}

function stepSucceeded(job, stepName) {
	const matchesSteps = job.steps?.filter((step) => step.name === stepName) ?? [];
	return matchesSteps.length === 1 && matchesSteps[0].status === "completed" && matchesSteps[0].conclusion === "success";
}

// A skipped Mac job can qualify a merge for further investigation. Only a
// successful job with the expected test steps can prove a suite.
function verifyJobs(run, jobs, sha, requirements, skippedMac = false) {
	const { required, optional, native, packageJob } = requirements;
	const macSkip = (name) => skippedMac && (name === native || name === packageJob);
	const unproven = (job) => job.status !== "completed" ||
		(job.conclusion !== "success" && !(job.conclusion === "skipped" && (optional.has(job.name) || macSkip(job.name))));
	if (jobs.some(unproven)) return { gap: "it contains an incomplete, unsuccessful, or skipped job" };
	let nativeJob;
	for (const [name, steps] of required) {
		const matches = jobs.filter((job) => job.name === name);
		if (matches.length !== 1 || matches[0].head_sha !== sha || matches[0].run_id !== run.id || matches[0].run_attempt !== run.run_attempt) {
			return { gap: `it has no single exact-commit job named ${name}` };
		}
		if (macSkip(name)) {
			if (matches[0].conclusion !== "skipped") return { gap: `expected skipped Mac job: ${name}` };
			continue;
		}
		for (const stepName of steps) {
			if (!stepSucceeded(matches[0], stepName)) return { gap: `required step did not succeed: ${stepName}` };
		}
		if (name === native) nativeJob = matches[0];
	}
	return { nativeJob };
}

function provenSuite(run, jobs, sha, requirements, allowSmokeCiReuse) {
	const { fullStep, smokeStep } = requirements;
	const { nativeJob, gap } = verifyJobs(run, jobs, sha, requirements);
	if (gap) return { gap };
	if (stepSucceeded(nativeJob, fullStep)) return { suite: "full unit/UI" };
	if (allowSmokeCiReuse && stepSucceeded(nativeJob, smokeStep)) return { suite: "unit and smoke UI" };
	return {
		gap: allowSmokeCiReuse
			? `required step did not succeed: ${fullStep} or ${smokeStep}`
			: `required step did not succeed: ${fullStep}`,
	};
}

async function matchingParent(get, repository, sha) {
	const commits = `/repos/${repository}/commits`;
	const merge = await get(`${commits}/${sha}`);
	const tree = merge.commit?.tree?.sha;
	if (merge.sha !== undefined && merge.sha !== sha) return null;
	if (!Array.isArray(merge.parents) || merge.parents.length !== 2 || !/^[a-f0-9]{40}$/.test(tree)) return null;
	const prSha = merge.parents[1]?.sha;
	if (!/^[a-f0-9]{40}$/.test(prSha) || prSha === sha) return null;
	const parent = await get(`${commits}/${prSha}`);
	if (parent.sha !== undefined && parent.sha !== prSha) return null;
	return parent.commit?.tree?.sha === tree ? prSha : null;
}

function successful(run) {
	return run.status === "completed" && run.conclusion === "success";
}

async function currentAttempt(get, root, run) {
	const current = await get(`${root}/runs/${run.id}`);
	return successful(current) && current.id === run.id &&
		current.run_attempt === run.run_attempt && current.head_sha === run.head_sha;
}

// A newer failed or pending run blocks every older attempt. Green runs that
// did not execute the selected suite can be passed over.
async function inspectRuns({ get, repository, root, workflow, excludeRunId, requirements, allowSmokeCiReuse }, sha, isMain) {
	const query = isMain ? "branch=main" : "event=pull_request";
	const runs = await readPages(get, `${root}/workflows/${workflow.id}/runs?head_sha=${sha}&${query}`, "workflow_runs");
	if (!runs) return { gap: "CI run pagination exceeded the bounded evidence limit." };
	const trusted = runs.filter((run) =>
		run.workflow_id === workflow.id && run.path === workflow.path && run.head_sha === sha &&
		(isMain ? run.head_branch === "main" && MAIN_EVENTS.has(run.event) : run.event === "pull_request") &&
		run.repository?.full_name === repository && run.head_repository?.full_name === repository &&
		Number.isSafeInteger(run.id) && Number.isSafeInteger(run.run_attempt) && run.run_attempt > 0 &&
		run.id !== excludeRunId
	).sort((a, b) => b.id - a.id);
	if (!trusted.length) return { gap: `No authoritative ${isMain ? "main" : "PR"} CI run exists for this exact commit.` };

	const gaps = [];
	let skippedMerge;
	for (const run of trusted.slice(0, MAX_CANDIDATE_RUNS)) {
		if (!successful(run)) return { gap: `CI run ${run.id} is ${run.status}/${run.conclusion ?? "pending"}.` };
		const jobs = await readPages(get, `${root}/runs/${run.id}/attempts/${run.run_attempt}/jobs?`, "jobs");
		if (!jobs) return { gap: "CI job pagination exceeded the bounded evidence limit." };
		const { suite, gap } = provenSuite(run, jobs, sha, requirements, allowSmokeCiReuse);
		if (suite) {
			if (!await currentAttempt(get, root, run)) return { gap: "CI changed while evidence was being checked." };
			return { run, suite };
		}
		gaps.push(`run ${run.id} (${run.event}): ${gap}`);
		if (isMain && run === trusted[0] && run.event === "push" && !verifyJobs(run, jobs, sha, requirements, true).gap) {
			skippedMerge = run;
		}
	}
	const suiteLabel = allowSmokeCiReuse ? "qualifying UI suite" : "full UI suite";
	return { skippedMerge, gap: `No exact-commit CI run executed the ${suiteLabel} (${gaps.join("; ")}).` };
}

// excludeRunId lets a run ask whether an earlier run already proved this commit.
// Never wait on a CI job that might be queued for this same Mac.
export async function evaluateCiEvidence({
	repository, sha, forceFullTests = false, allowSmokeCiReuse = false, get, excludeRunId = null, env = process.env,
}) {
	const fallback = (reason) => ({ reuseCi: false, reason });
	if (forceFullTests) return fallback("Full release tests explicitly requested.");
	if (!/^[\w.-]+\/[\w.-]+$/.test(repository) || !/^[a-f0-9]{40}$/.test(sha)) {
		return fallback("Invalid repository or exact commit identity.");
	}
	try {
		const workflowFile = env.CI_WORKFLOW_FILE ?? "ci.yml";
		if (!/^[a-zA-Z0-9_.-]+[.]ya?ml$/.test(workflowFile)) return fallback("Invalid CI workflow filename.");
		const requirements = jobRequirements(env);
		const root = `/repos/${repository}/actions`;
		const workflow = await get(`${root}/workflows/${workflowFile}`);
		if (workflow.path !== `.github/workflows/${workflowFile}` || !Number.isSafeInteger(workflow.id)) {
			return fallback("Authoritative CI workflow identity is unavailable.");
		}
		const context = { get, repository, root, workflow, excludeRunId, requirements, allowSmokeCiReuse };
		const main = await inspectRuns(context, sha, true);
		if (main.run) {
			const { run, suite } = main;
			return { reuseCi: true, reason: `Exact main commit passed all CI jobs and the ${suite} suite in ${run.event} run ${run.id}, attempt ${run.run_attempt}.`, runId: run.id, runAttempt: run.run_attempt };
		}
		if (!main.skippedMerge) return fallback(main.gap);
		const prSha = await matchingParent(get, repository, sha);
		if (!prSha) return fallback("Main is not a two-parent merge with an identical PR tree.");
		const { run, suite, gap } = await inspectRuns(context, prSha, false);
		if (!run) return fallback(gap);
		if (!await currentAttempt(get, root, main.skippedMerge)) return fallback("Main CI changed during PR verification.");
		return {
			reuseCi: true, runId: run.id, runAttempt: run.run_attempt,
			reason: `Main ${sha} passed CI run ${main.skippedMerge.id}. Tree-identical PR commit ${prSha} passed the ${suite} suite in run ${run.id}, attempt ${run.run_attempt}.`,
		};
	} catch (error) {
		return fallback(`CI evidence could not be verified; running full release tests (${error.message}).`);
	}
}

// The release workflow's reuse decision (reuse_ci output).
async function main() {
	const result = await evaluateCiEvidence({
		repository: process.env.GITHUB_REPOSITORY ?? "",
		sha: process.env.GITHUB_SHA ?? "",
		forceFullTests: process.env.FORCE_FULL_TESTS === "true",
		allowSmokeCiReuse: process.env.ALLOW_SMOKE_CI_REUSE === "true",
		get: async (path) => {
			const response = await fetch(`https://api.github.com${path}`, {
				headers: { Authorization: `Bearer ${process.env.GH_TOKEN}`, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28" },
				signal: AbortSignal.timeout(15_000),
			});
			if (!response.ok) throw new Error(`GitHub read returned HTTP ${response.status}`);
			return response.json();
		},
	});
	const reason = result.reason.replace(/[\r\n]+/g, " ");
	await appendFile(process.env.GITHUB_OUTPUT, `reuse_ci=${result.reuseCi}\nci_run_id=${result.runId ?? ""}\nci_run_attempt=${result.runAttempt ?? ""}\nreason=${reason}\n`);
	if (process.env.GITHUB_STEP_SUMMARY) await appendFile(process.env.GITHUB_STEP_SUMMARY, `### Release test evidence\n\n${result.reason}\n\nMode: ${result.reuseCi ? "reuse verified CI" : "full release tests"}.\n`);
	console.log(JSON.stringify(result));
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) await main();
