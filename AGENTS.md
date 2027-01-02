# ios-ci

Shared reusable GitHub Actions workflows and scripts for iOS CI and TestFlight releases.

## Testing rules

- Before adding a test, name the real bug it would catch—if you cannot, do not add it.
- While iterating, run only the tests your change affects:
  - Shell tests: `bash tests/<script>.sh` (for example, `bash tests/test-kill-orphaned-xcodebuild.sh`)
  - Python tests: `python3 -m unittest tests/<file>.py` (or `python3 tests/<file>.py`)
  - Node tests: `node --test tests/testflight-ci-gate.test.mjs`
  - Workflow lint: `actionlint` (if installed)
- Run the full suite once before merge:

```sh
python3 tests/test_ci_lane.py
python3 tests/test_ios_simulator_session.py
bash tests/test-ios-runner-lock.sh
bash tests/test-ios-derived-data-cache.sh
bash tests/test-ios-xcodegen.sh
bash tests/test-kill-orphaned-xcodebuild.sh
node --test tests/testflight-ci-gate.test.mjs
python3 tests/test_public_hygiene.py
```

## Public repository hygiene

- Keep signing material, account identifiers, private names, and private endpoints out of this repository. Always verify `python3 tests/test_public_hygiene.py` passes before pushing.
