# Shared iOS CI and TestFlight

These reusable workflows run against the calling repository. Use a dedicated Apple silicon runner with Xcode, an iOS runtime, Python 3.9+, Node.js 22+ and XcodeGen. Set `xcodegen_mode` to `none` for a checked-in project that does not use XcodeGen, or `verify` to fail on tracked changes after generation.

## Validate a change

Save this as `.github/workflows/ci.yml` in the app repository. Keep the job name `CI` to use the default TestFlight evidence checks.

```yaml
name: CI
on:
  pull_request:
  push:
    branches: [main]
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

### Caller variables

Set [repository variables in the caller](https://docs.github.com/en/actions/reference/workflows-and-actions/variables#configuration-variable-precedence). All are optional.

| Variable | Purpose and default |
| --- | --- |
| `CI_UTILITY_RUNNER` | Runner for scope and gate on trusted events. Defaults to `ubuntu-latest`. |
| `IOS_CI_WAIT_RUNNER` | Runner for the cloud wait. Defaults to `ubuntu-latest`. |
| `IOS_CI_LANE` | Set to `cloud` to try Xcode Cloud on the first same-repository pull request attempt. Defaults to local. |
| `XCODE_CLOUD_CHECKS` | Exact required check names, one per line. An empty list selects the Mac. |
| `XCODE_CLOUD_APP_SLUG` | GitHub app that reports the checks. Defaults to `xcode-cloud`. |
| `XCODE_CLOUD_START_TIMEOUT_SECONDS` | 30–1800, default 300. |
| `XCODE_CLOUD_WAIT_MINUTES` | 1–60, default 40. |
| `XCODE_CLOUD_MIN_FAILURE_SECONDS` | 0–3600, default 90. Earlier failures trigger local tests. |

A missing cloud verdict falls back to the Mac. A confirmed cloud failure blocks validation. Reruns and main pushes use the Mac.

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

Keep the package and project settings consistent with CI. Internal builds can reuse successful smoke tests on the exact main commit. Set `force_full_tests: true` to run all tests. External builds require full-suite evidence or a fresh full run. For a different caller, set `ci_workflow_file` and `ci_caller_job_prefix` (default `"CI / "`, empty for unprefixed jobs). The release tags the uploaded commit and publishes a receipt only after Apple reports a valid build in the named group with at least one tester.

## Public sharing

- Keep signing material, account identifiers, private names and endpoints in the caller. Use neutral examples here.
- Use trusted runners and restrict releases to reviewed code on `main`. Never run untrusted pull request code with signing access.
- Protect the `v1` ref. Both workflows load their shared actions from that ref. Review and test changes before moving it.
- Run `actionlint` and the six test commands in [self-CI](.github/workflows/ci.yml) before publishing. These checks use local fixtures and require no Apple account.
