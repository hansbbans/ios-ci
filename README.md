# Shared iOS CI and TestFlight

These reusable workflows run against the calling repository. Use a dedicated Apple silicon runner with Xcode, an iOS runtime, Python 3.9+, Node.js 22+ and XcodeGen. Set `xcodegen_mode` to `none` for a checked-in project that does not use XcodeGen, or `verify` to fail on tracked changes after generation.

## Validate a change

Save this as `.github/workflows/ci.yml` in the app repository. Keep the job name `CI` to use the default TestFlight evidence checks.

```yaml
name: CI
# Release-gated CI: manual workflow_dispatch only; release-testflight.yml
# automatically runs clean pre-release tests on main when no prior CI pass exists.
on:
  workflow_dispatch:

concurrency:
  group: example-app-ci-${{ github.ref }}
  cancel-in-progress: false
permissions:
  contents: read
  checks: read
  pull-requests: read
jobs:
  ci:
    name: CI
    uses: hansbbans/ios-ci/.github/workflows/ios-ci.yml@v1
    with:
      runner_label: example-app-ci
      scheme: ExampleApp
      simulator_name: ExampleApp CI
      simulator_slug: example-app
      package_path: Packages/ExampleKit
      bundle_id: com.example.app
```

Use a unique simulator name and slug per app. The slug starts with a lowercase letter or digit and accepts lowercase letters, digits, dots, underscores and hyphens. The default device is iPhone 17. `project_path` defaults to `<scheme>.xcodeproj` inside `ios_workdir`. `package_path` is relative to the repository root. Omit it to skip package tests. Existing pins are respected. `package_force_resolved` can also require pins. Use shell quoting for `xcodegen_verify_paths` and `xcodebuild_extra_args`. Set `test_plan` to select an Xcode test plan.

In `generate` mode, CI caches XcodeGen by simulator slug and Xcode build. It restores modification times for byte-identical project and workspace files, even after checkout removes an ignored project. This helps Xcode reuse incremental DerivedData builds. Reruns clear the XcodeGen cache and regenerate from scratch. In `verify` mode, CI always regenerates without the cache and restores the original project file timestamp only after a successful check with unchanged content.

Require **CI / CI required validation** in branch protection. Documentation-only changes can skip Mac tests. Changes inside `App/`, `Sources/` or a nested `ios_workdir` always count as code. Fork pull requests never run these Mac jobs and need a trusted branch for code validation.

### Reuse PR checks on merge

By default, `allow_pr_reuse: true` lets the first push run on the default branch skip duplicate Mac jobs. **Set `allow_pr_reuse: false` if main runs extra tests** or uses different build settings. Set `caller_job_prefix` to the exact prefix GitHub adds to CI job names (default `"CI / "`, including the trailing space). Use the same value for `ci_caller_job_prefix` in the release workflow.

For a code change, the scope job compares Git trees locally. The push must be a two-parent merge with the same tree as its second parent. GitHub must identify one merged PR from this repository with that head, target branch and merge commit. The newest scope, iOS, required validation and configured package checks must all have passed recently in the same GitHub Actions run. Every job in that run must pass except the cloud job and an unconfigured package job, which may be skipped. A cloud-only or documentation-only PR cannot supply Mac evidence.

CI uses the existing `contents: read`, `pull-requests: read` and `checks: read` permissions. It needs no Actions API access. If the caller omits a read permission and GitHub denies a lookup, the scope summary identifies the permission to check and Mac tests run. Missing, ambiguous or stale evidence, changed trees, squash merges and reruns also keep Mac tests enabled. The required gate checks the scope decision and actual job results before accepting a skip.

### Caller variables

Set [repository variables in the caller](https://docs.github.com/en/actions/reference/workflows-and-actions/variables#configuration-variable-precedence). All are optional.

| Variable | Purpose and default |
| --- | --- |
| `CI_UTILITY_RUNNER` | Runner for scope and gate on trusted events. Defaults to `ubuntu-latest`. |
| `IOS_CI_WAIT_RUNNER` | Runner for the cloud wait. Defaults to `ubuntu-latest`. |
| `PR_REUSE_MAX_AGE_HOURS` | Maximum age of each required PR check in hours, 1–720. Defaults to 168 (seven days). |
| `IOS_CI_LANE` | Set to `cloud` to try Xcode Cloud on the first same-repository pull request attempt. Defaults to local. |
| `XCODE_CLOUD_CHECKS` | Exact required check names, one per line. An empty list selects the Mac. |
| `XCODE_CLOUD_APP_SLUG` | GitHub app that reports the checks. Defaults to `xcode-cloud`. |
| `XCODE_CLOUD_START_TIMEOUT_SECONDS` | 30–1800, default 300. |
| `XCODE_CLOUD_WAIT_MINUTES` | 1–60, default 40. |
| `XCODE_CLOUD_MIN_FAILURE_SECONDS` | 0–3600, default 90. Earlier failures trigger local tests. |

A missing cloud verdict falls back to the Mac. A confirmed cloud failure blocks validation.

## Release from main

Save this as `.github/workflows/release-testflight.yml`. Configure the seven secrets below in the caller and protect the `testflight` environment. Supply the distribution certificate and App Store provisioning profile as Base64 and the API private key as multiline text. [Explicit mapping or supported secret inheritance](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows#passing-inputs-and-secrets-to-a-reusable-workflow) works with the environment selected by `environment_name`.

```yaml
name: Release to TestFlight
on:
  workflow_dispatch:
permissions:
  actions: read
  contents: write
jobs:
  release:
    uses: hansbbans/ios-ci/.github/workflows/release-testflight.yml@v1
    with:
      runner_label: example-app-ci
      app_name: ExampleApp
      scheme: ExampleApp
      bundle_id: com.example.app
      beta_group_name: ExampleApp Internal
      simulator_name: ExampleApp CI
      simulator_slug: example-app
      package_path: Packages/ExampleKit
      expected_sha: ${{ github.sha }}
    secrets:
      APPLE_TEAM_ID: ${{ secrets.APPLE_TEAM_ID }}
      APP_PROVISION_PROFILE_BASE64: ${{ secrets.APP_PROVISION_PROFILE_BASE64 }}
      APP_STORE_CONNECT_ISSUER_ID: ${{ secrets.APP_STORE_CONNECT_ISSUER_ID }}
      APP_STORE_CONNECT_KEY_ID: ${{ secrets.APP_STORE_CONNECT_KEY_ID }}
      APP_STORE_CONNECT_PRIVATE_KEY: ${{ secrets.APP_STORE_CONNECT_PRIVATE_KEY }}
      BUILD_CERTIFICATE_BASE64: ${{ secrets.BUILD_CERTIFICATE_BASE64 }}
      P12_PASSWORD: ${{ secrets.P12_PASSWORD }}
```

Use `secrets: inherit` in place of the mapping only where GitHub supports it and all inherited secrets may be shared. Set the app target's Release provisioning profile specifier to `$(APP_PROFILE_NAME)`, or pass its setting name in `profile_specifier_env_var`. The workflow installs one app profile. Targets needing separate profiles require additional signing support.

Keep package and project settings consistent with CI. For a different caller, set `ci_workflow_file` and `ci_caller_job_prefix` (default `"CI / "`, empty for unprefixed jobs).

TestFlight first looks for the required suite on the exact main commit. If the newest main push passed scope and required validation but skipped the Mac jobs, the release gate independently compares the merge and second-parent trees. It checks the same repository's PR runs for the configured workflow, verifies the exact jobs and test steps, then rechecks both run attempts. The receipt identifies the PR run that executed the tests. These lookups use the release workflow's existing Actions and contents access.

A missing, pending or failed latest main run prevents PR reuse. A newer unsuccessful PR run blocks older PR evidence. Internal releases can reuse smoke tests. External releases always require a full suite. Missing proof or `force_full_tests: true` runs full release tests.

The release tags the uploaded commit and publishes a receipt only after Apple reports a valid build in the named group with at least one tester.

## Public sharing

- Keep signing material, account identifiers, private names and endpoints in the caller. Use neutral examples here.
- Use trusted runners and restrict releases to reviewed code on `main`. Never run untrusted pull request code with signing access.
- Protect the `v1` ref. Both workflows load their shared actions from that ref. Review and test changes before moving it.
- Run `actionlint` and the test commands in [self-CI](.github/workflows/ci.yml) before publishing. These checks use local fixtures and require no Apple account.
