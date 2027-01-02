#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" >/dev/null && pwd -P)"
SCRIPT="$SCRIPT_DIR/../scripts/kill-orphaned-xcodebuild.sh"
TEST_ROOT="$(mktemp -d /tmp/another-app-orphan-test.XXXXXX)"
PROCESS_LIST="$TEST_ROOT/processes.txt"
DUMMY_PIDS=()
cleanup() {
  if (( ${#DUMMY_PIDS[@]} )); then
    kill "${DUMMY_PIDS[@]}" 2>/dev/null || true
  fi
  rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

# Everything the scripts print goes to a log that is shown only on failure, so
# their ::warning:: lines do not become annotations on every tooling run.
LOG="$TEST_ROOT/test-output.log"
exec 3>&1
exec > "$LOG" 2>&1

fail_test() {
  cat "$LOG" >&3
  echo "$1" >&3
  exit 1
}

cat > "$PROCESS_LIST" <<'LIST'
100 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/111-1/derived-data
101 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/222-1/derived-data
102 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-another-app/_work/_temp/another-app-ci-333-1
103 1 /Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator
104 1 /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/111-1/derived-data/Build/Products/Debug-iphonesimulator/ExampleAppUITests-Runner.app/PlugIns/ExampleAppUITests.xctest/ExampleAppUITests
105 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/developer/Library/Developer/Xcode/DerivedData/ExampleApp-abc
106 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -project ExampleApp.xcodeproj -scheme ExampleApp -configuration Release -archivePath /Users/ci/actions-runner-example-app/_work/example-app/example-app/build/ExampleApp.xcarchive archive
107 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -exportArchive -archivePath /Users/ci/actions-runner-another-app/_work/another-app/another-app/.release/another-app-testflight-1-1/AnotherApp.xcarchive
108 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/1222-1/derived-data
109 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/222-10/derived-data
110 1 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -derivedDataPath /Users/ci/actions-runner-example-app/_work/_temp/another-app-ci-222-1 -resultBundlePath /Users/ci/actions-runner-example-app/_work/_temp/AnotherAppTests-222-1.xcresult
not-a-pid 1 xcodebuild /Users/ci/actions-runner-example-app/_work/_temp/example-app-ci/111-1
111 100 /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift-frontend -frontend -c -primary-file /Users/ci/actions-runner-example-app/_work/example-app/example-app/Sources/ExampleAppCore/Store.swift
112 102 /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift-frontend -frontend -c -primary-file /Users/ci/actions-runner-another-app/_work/another-app/another-app/ios/AnotherApp/App.swift
113 111 /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang -cc1 something.m
LIST

output="$(
  RUNNER_TEMP=/Users/ci/actions-runner-example-app/_work/_temp \
  GITHUB_RUN_ID=222 GITHUB_RUN_ATTEMPT=1 \
  ORPHAN_PROCESS_LIST="$PROCESS_LIST" \
  bash "$SCRIPT"
)"

grep -q "(pid 100)" <<<"$output" || fail_test "earlier run's xcodebuild was not reported: $output"
grep -q "(pid 104)" <<<"$output" || fail_test "earlier run's xctest was not reported: $output"
grep -q "(pid 101)" <<<"$output" && fail_test "the current run's xcodebuild was reported"
grep -q "(pid 102)" <<<"$output" && fail_test "another runner's xcodebuild was reported"
grep -q "(pid 103)" <<<"$output" && fail_test "a manual Simulator session was reported"
grep -q "(pid 105)" <<<"$output" && fail_test "a local developer build was reported"
grep -q "(pid 106)" <<<"$output" || fail_test "an earlier release archive under the workspace was not reported: $output"
grep -q "(pid 107)" <<<"$output" && fail_test "another runner's release archive was reported"
grep -q "(pid 108)" <<<"$output" || fail_test "run 1222-1 was mistaken for the current run 222-1: $output"
grep -q "(pid 109)" <<<"$output" || fail_test "run 222-10 was mistaken for the current run 222-1: $output"
grep -q "(pid 110)" <<<"$output" && fail_test "the current run's suffix-style paths were reported"
grep -q "(pid 111, parent 100)" <<<"$output" || fail_test "the orphan's compiler child was not reported: $output"
grep -q "(pid 113, parent 111)" <<<"$output" || fail_test "the orphan's grandchild was not reported: $output"
grep -q "(pid 112" <<<"$output" && fail_test "another runner's compiler child was reported"
grep -q "handled: 7" <<<"$output" || fail_test "expected five orphans plus two descendants, got: $output"

# At the end of a job the current run's own leftovers are fair game too.
output="$(
  RUNNER_TEMP=/Users/ci/actions-runner-example-app/_work/_temp \
  GITHUB_RUN_ID=222 GITHUB_RUN_ATTEMPT=1 \
  ORPHAN_INCLUDE_CURRENT_RUN=1 \
  ORPHAN_PROCESS_LIST="$PROCESS_LIST" \
  bash "$SCRIPT"
)"
grep -q "(pid 101)" <<<"$output" || fail_test "the current run's xcodebuild was spared at job end: $output"
grep -q "(pid 110)" <<<"$output" || fail_test "the current run's xctest paths were spared at job end: $output"
grep -q "(pid 102)" <<<"$output" && fail_test "another runner's xcodebuild was reported at job end"
grep -q "handled: 9" <<<"$output" || fail_test "expected seven processes plus two descendants at job end, got: $output"

# GitHub Actions sets GITHUB_RUN_ID for every step, so drop it explicitly.
if env -u GITHUB_RUN_ID -u GITHUB_RUN_ATTEMPT RUNNER_TEMP=/Users/ci/actions-runner-example-app/_work/_temp ORPHAN_PROCESS_LIST="$PROCESS_LIST" bash "$SCRIPT" 2>/dev/null; then
  fail_test "missing GITHUB_RUN_ID was accepted"
fi

# A RUNNER_TEMP whose parent is not a runner work directory would scope the
# kill to the whole machine.
if RUNNER_TEMP=/tmp GITHUB_RUN_ID=222 ORPHAN_PROCESS_LIST="$PROCESS_LIST" bash "$SCRIPT" 2>/dev/null; then
  fail_test "a RUNNER_TEMP outside a _work directory was accepted"
fi

wait_for_child() {
  local child_pid=""
  for _ in $(seq 1 40); do
    child_pid="$(pgrep -P "$1" | head -1 || true)"
    if [[ "$child_pid" =~ ^[0-9]+$ ]]; then
      printf '%s\n' "$child_pid"
      return 0
    fi
    sleep 0.1
  done
  return 1
}

wait_for_exit() {
  for _ in $(seq 1 40); do
    kill -0 "$1" 2>/dev/null || return 0
    sleep 0.25
  done
  return 1
}

# The real kill path: a process whose command line names the work directory
# and "xcodebuild" is terminated; the current run's process survives until
# the job-end pass.
work_root="$TEST_ROOT/_work"
mkdir -p "$work_root/_temp/example-app-ci/999-1"
bash -c 'exec -a "$0" bash -c "sleep 300 & wait"' "$work_root/xcodebuild" &
orphan_pid=$!
bash -c 'exec -a "$0" sleep 300' "$work_root/_temp/example-app-ci/999-1/xcodebuild" &
current_pid=$!
DUMMY_PIDS=("$orphan_pid" "$current_pid")
# Drop the jobs from job control so bash does not report their termination.
disown -a
orphan_child_pid="$(wait_for_child "$orphan_pid" || true)"
[[ "$orphan_child_pid" =~ ^[0-9]+$ ]] || fail_test "the dummy orphan has no child to inherit"
DUMMY_PIDS+=("$orphan_child_pid")

output="$(RUNNER_TEMP="$work_root/_temp" GITHUB_RUN_ID=999 GITHUB_RUN_ATTEMPT=1 ORPHAN_KILL_GRACE_SECONDS=1 bash "$SCRIPT")"
grep -q "(pid $orphan_pid)" <<<"$output" || fail_test "the dummy orphan was not reported: $output"
grep -q "(pid $orphan_child_pid, parent $orphan_pid)" <<<"$output" || fail_test "the dummy orphan's child was not reported: $output"
wait_for_exit "$orphan_pid" || fail_test "the dummy orphan survived"
wait_for_exit "$orphan_child_pid" || fail_test "the dummy orphan's child survived"
kill -0 "$current_pid" 2>/dev/null || fail_test "the current run's dummy process was killed before job end"

output="$(RUNNER_TEMP="$work_root/_temp" GITHUB_RUN_ID=999 GITHUB_RUN_ATTEMPT=1 ORPHAN_INCLUDE_CURRENT_RUN=1 ORPHAN_KILL_GRACE_SECONDS=1 bash "$SCRIPT")"
grep -q "(pid $current_pid)" <<<"$output" || fail_test "the current run's dummy process was not reported at job end: $output"
wait_for_exit "$current_pid" || fail_test "the current run's dummy process survived job end"
DUMMY_PIDS=()

echo "kill_orphaned_xcodebuild test: PASS" >&3
