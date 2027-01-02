#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" >/dev/null && pwd -P)"
SCRIPT="$SCRIPT_DIR/../scripts/ios-runner-lock.sh"
TEST_ROOT="$(mktemp -d /tmp/example-app-runner-lock-test.XXXXXX)"
LOCK="$TEST_ROOT/lock"
trap 'chmod -R u+w "$TEST_ROOT" 2>/dev/null; rm -rf "$TEST_ROOT"' EXIT

# Everything the script prints goes to a log that is shown only on failure, so
# its ::warning:: lines do not become annotations on every tooling run.
LOG="$TEST_ROOT/test-output.log"
exec 3>&1
exec > "$LOG" 2>&1

fail_test() {
  cat "$LOG" >&3
  echo "$1" >&3
  exit 1
}

# The background acquire needs a moment to create the lock; poll instead of
# assuming a fixed delay (hosted runners can be slow).
wait_for_owner_file() {
  for _ in $(seq 1 100); do
    if [[ -f "$LOCK/owner" ]] && (( $(wc -l < "$LOCK/owner") >= 2 )); then
      return 0
    fi
    sleep 0.1
  done
  fail_test "the background acquire never wrote its owner file"
}

wait_for_log() {
  local file="$1" pattern="$2"
  for _ in $(seq 1 100); do
    grep -q "$pattern" "$file" 2>/dev/null && return 0
    sleep 0.1
  done
  fail_test "log $file never reported '$pattern': $(cat "$file" 2>/dev/null || true)"
}

run_lock() {
  local owner="$1"
  shift
  IOS_RUNNER_LOCK_DIR="$LOCK" IOS_RUNNER_LOCK_OWNER="$owner" IOS_RUNNER_LOCK_POLL_SECONDS=1 \
    IOS_RUNNER_LOCK_SETTLE_SECONDS="${IOS_RUNNER_LOCK_SETTLE_SECONDS:-0}" bash "$SCRIPT" "$@"
}

assert_owner() {
  local actual
  # The owner file holds the owner on line 1 and the holder's job pid on line 2.
  actual="$(sed -n '1p' "$LOCK/owner" 2>/dev/null || true)"
  [[ -n "$actual" ]] || actual='<none>'
  [[ "$actual" == "$1" ]] || fail_test "expected lock owner $1, found $actual"
}

run_lock first acquire
assert_owner first

if IOS_RUNNER_LOCK_WAIT_SECONDS=2 run_lock second acquire; then
  fail_test "a second owner acquired a held lock"
fi
assert_owner first

run_lock second release
[[ -d "$LOCK" ]] || fail_test "a non-owner released the lock"
assert_owner first

run_lock first release
[[ ! -d "$LOCK" ]] || fail_test "the owner could not release the lock"

run_lock first acquire
IOS_RUNNER_LOCK_WAIT_SECONDS=30 run_lock second acquire > "$TEST_ROOT/second.log" 2>&1 &
waiter=$!
wait_for_log "$TEST_ROOT/second.log" "Waiting for the iOS runner lock held by first"
run_lock first release
wait "$waiter" || fail_test "the waiting owner failed to acquire the released lock"
assert_owner second
run_lock second release

mkdir "$LOCK"
printf '%s\n' 'vanished' > "$LOCK/owner"
touch -t 202001010000 "$LOCK"
IOS_RUNNER_LOCK_WAIT_SECONDS=5 run_lock third acquire
assert_owner third
run_lock third release

run_lock third release
[[ ! -d "$LOCK" ]] || fail_test "release recreated the lock"

mkdir "$LOCK"
if IOS_RUNNER_LOCK_WAIT_SECONDS=2 run_lock fourth acquire; then
  fail_test "a fresh ownerless lock (another job mid-acquire) was replaced"
fi
touch -t 202001010000 "$LOCK"
IOS_RUNNER_LOCK_WAIT_SECONDS=5 run_lock fourth acquire
assert_owner fourth
run_lock fourth release

# A lock whose holder process is gone is replaced immediately, before any age rule.
sleep 0.1 &
dead_pid=$!
wait "$dead_pid"
mkdir "$LOCK"
printf '%s\n%s\n' 'crashed-job' "$dead_pid" > "$LOCK/owner"
IOS_RUNNER_LOCK_WAIT_SECONDS=5 run_lock fifth acquire
assert_owner fifth
run_lock fifth release

# A lock whose holder process is alive is honored even if its mtime is ancient.
mkdir "$LOCK"
printf '%s\n%s\n' 'running-job' "$$" > "$LOCK/owner"
touch -t 202001010000 "$LOCK"
if IOS_RUNNER_LOCK_WAIT_SECONDS=2 run_lock sixth acquire; then
  fail_test "a lock with a live holder process was evicted by age"
fi
assert_owner running-job
rm -rf "$LOCK"

# Waiting jobs acquire the lock strictly in FIFO queue order.
run_lock first acquire
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock fifo-second acquire > "$TEST_ROOT/fifo-second.log" 2>&1 &
w2=$!
wait_for_log "$TEST_ROOT/fifo-second.log" "Waiting for the iOS runner lock held by first"
sleep 0.2
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock fifo-third acquire > "$TEST_ROOT/fifo-third.log" 2>&1 &
w3=$!
wait_for_log "$TEST_ROOT/fifo-third.log" "Queued at position 2 behind fifo-second"
run_lock first release
wait "$w2" || fail_test "fifo-second failed to acquire first"
assert_owner fifo-second
run_lock fifo-second release
wait "$w3" || fail_test "fifo-third failed to acquire after fifo-second"
assert_owner fifo-third
run_lock fifo-third release

# A dead queued waiter ahead in line does not block a live waiter behind it.
mkdir -p "${LOCK}.queue"
printf '%s\n%s\n%s\n' 'dead-waiter' "$dead_pid" "$dead_pid" > "${LOCK}.queue/000000000000001-000001-00001.ticket"
IOS_RUNNER_LOCK_WAIT_SECONDS=5 run_lock after-dead-waiter acquire
assert_owner after-dead-waiter
run_lock after-dead-waiter release

# A short-timeout waiter never deletes an older live waiter's ticket.
mkdir -p "${LOCK}.queue"
printf '%s\n%s\n%s\n' 'older-live-waiter' "$$" "$$" > "${LOCK}.queue/000000000000002-000001-00002.ticket"
touch -t 202001010000 "${LOCK}.queue/000000000000002-000001-00002.ticket"
if IOS_RUNNER_LOCK_WAIT_SECONDS=0 run_lock short-waiter acquire; then
  fail_test "short-timeout waiter bypassed or deleted a live older ticket"
fi
[[ -f "${LOCK}.queue/000000000000002-000001-00002.ticket" ]] || fail_test "older live ticket was deleted by short-timeout waiter"
rm -f "${LOCK}.queue/000000000000002-000001-00002.ticket"

# The acquired lock records a live job pid on its second line.
run_lock seventh acquire
recorded_pid="$(sed -n '2p' "$LOCK/owner")"
[[ "$recorded_pid" =~ ^[0-9]+$ ]] || fail_test "no job pid recorded: $(cat "$LOCK/owner")"
ps -p "$recorded_pid" >/dev/null || fail_test "recorded job pid $recorded_pid is not alive"
run_lock seventh release

# A waiter whose step shell has died stops waiting instead of taking the lock later.
run_lock first acquire
if IOS_RUNNER_LOCK_PARENT_PID="$dead_pid" IOS_RUNNER_LOCK_WAIT_SECONDS=30 run_lock eighth acquire 2>/dev/null; then
  fail_test "an orphaned waiter took the lock"
fi
assert_owner first
run_lock first release

# An abandoned lock that cannot be renamed away is waited on, then given up
# on, rather than retried in a tight loop.
mkdir -p "$TEST_ROOT/ro/lock"
printf '%s\n%s\n' 'vanished' "$dead_pid" > "$TEST_ROOT/ro/lock/owner"
chmod 555 "$TEST_ROOT/ro"
if output="$(IOS_RUNNER_LOCK_DIR="$TEST_ROOT/ro/lock" IOS_RUNNER_LOCK_OWNER=ninth IOS_RUNNER_LOCK_POLL_SECONDS=1 \
    IOS_RUNNER_LOCK_WAIT_SECONDS=2 IOS_RUNNER_LOCK_SETTLE_SECONDS=0 bash "$SCRIPT" acquire 2>&1)"; then
  chmod 755 "$TEST_ROOT/ro"
  fail_test "took an abandoned lock it could not rename away"
fi
chmod 755 "$TEST_ROOT/ro"
grep -q "Gave up" <<<"$output" || fail_test "an unrenamable abandoned lock did not reach the wait cap: $output"

# A lock renamed away by a racing waiter right after acquisition is noticed
# during the settle period instead of being treated as held.
( if IOS_RUNNER_LOCK_SETTLE_SECONDS=3 IOS_RUNNER_LOCK_WAIT_SECONDS=2 run_lock tenth acquire > "$TEST_ROOT/tenth.log" 2>&1; then
    echo 0 > "$TEST_ROOT/tenth.status"
  else
    echo $? > "$TEST_ROOT/tenth.status"
  fi ) &
wait_for_owner_file
printf '%s\n%s\n' 'thief' "$$" > "$LOCK/owner"
wait
[[ "$(cat "$TEST_ROOT/tenth.status")" != 0 ]] || fail_test "acquire reported success after its lock was taken over: $(cat "$TEST_ROOT/tenth.log")"
grep -q "taken over" "$TEST_ROOT/tenth.log" || fail_test "the takeover was not noticed: $(cat "$TEST_ROOT/tenth.log")"
assert_owner thief
rm -rf "$LOCK"
[[ -f "$TEST_ROOT/tenth.status" ]] || fail_test "the takeover test did not record an exit status"

# A lock renamed away during the settle period and then put back by the racing
# waiter still belongs to this job; acquire notices instead of waiting on itself.
( if IOS_RUNNER_LOCK_SETTLE_SECONDS=2 IOS_RUNNER_LOCK_WAIT_SECONDS=10 run_lock twelfth acquire > "$TEST_ROOT/twelfth.log" 2>&1; then
    echo 0 > "$TEST_ROOT/twelfth.status"
  else
    echo $? > "$TEST_ROOT/twelfth.status"
  fi ) &
wait_for_owner_file
saved_owner="$(cat "$LOCK/owner")"
printf '%s\n%s\n' 'thief' "$$" > "$LOCK/owner"
wait_for_log "$TEST_ROOT/twelfth.log" "taken over"
printf '%s\n' "$saved_owner" > "$LOCK/owner"
wait
[[ "$(cat "$TEST_ROOT/twelfth.status")" == 0 ]] || fail_test "acquire did not recognise its own restored lock: $(cat "$TEST_ROOT/twelfth.log")"
grep -q "restored after a racing rename" "$TEST_ROOT/twelfth.log" || fail_test "the restored lock was not reported: $(cat "$TEST_ROOT/twelfth.log")"
assert_owner twelfth
run_lock twelfth release
[[ ! -d "$LOCK" ]] || fail_test "the restored lock could not be released"

# A waiter that judged the old lock abandoned must not steal a lock another
# job acquired in the meantime: the renamed directory is put back untouched.
mkdir "$LOCK"
printf '%s\n%s\n' 'fresh-holder' "$$" > "$LOCK/owner"
if IOS_RUNNER_LOCK_WAIT_SECONDS=2 run_lock eleventh acquire; then
  fail_test "a lock with a live holder was stolen"
fi
assert_owner fresh-holder
rm -rf "$LOCK"

# A takeover marker left by a waiter that died mid-replacement does not block
# the next waiter once it is old.
mkdir -p "$LOCK/takeover"
printf '%s\n%s\n' 'crashed-job' "$dead_pid" > "$LOCK/owner"
touch -t 202001010000 "$LOCK/takeover"
IOS_RUNNER_LOCK_WAIT_SECONDS=5 run_lock thirteenth acquire
assert_owner thirteenth
run_lock thirteenth release

# Outside Actions, acquire and release run in separate shells with no explicit owner.
IOS_RUNNER_LOCK_DIR="$LOCK" IOS_RUNNER_LOCK_POLL_SECONDS=1 bash "$SCRIPT" acquire
IOS_RUNNER_LOCK_DIR="$LOCK" IOS_RUNNER_LOCK_POLL_SECONDS=1 bash "$SCRIPT" release
[[ ! -d "$LOCK" ]] || fail_test "the default local owner could not release its own lock"

# Explicit ticket-order lets a later queued waiter jump ahead of an earlier waiter.
run_lock first acquire
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock "example-org/alpha#1-1:build" acquire > "$TEST_ROOT/prio-alpha.log" 2>&1 &
p_alpha=$!
wait_for_log "$TEST_ROOT/prio-alpha.log" "Waiting for the iOS runner lock held by first"
sleep 0.2
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock "example-org/beta#2-1:build" acquire > "$TEST_ROOT/prio-beta.log" 2>&1 &
p_beta=$!
wait_for_log "$TEST_ROOT/prio-beta.log" "Queued at position 2 behind example-org/alpha#1-1:build"
beta_ticket="$(grep -l "example-org/beta#2-1:build" "${LOCK}.queue"/*.ticket | head -n 1)"
[[ -n "$beta_ticket" ]] || fail_test "could not locate beta ticket"
printf '%s\n' "$(basename "$beta_ticket")" > "${LOCK}.queue/ticket-order"
wait_for_log "$TEST_ROOT/prio-alpha.log" "Queued at position 2 behind example-org/beta#2-1:build"
run_lock first release
wait "$p_beta" || fail_test "beta failed to acquire first after ticket-order promotion"
assert_owner "example-org/beta#2-1:build"
rm -f "${LOCK}.queue/ticket-order"
run_lock "example-org/beta#2-1:build" release
wait "$p_alpha" || fail_test "alpha failed to acquire after beta"
assert_owner "example-org/alpha#1-1:build"
run_lock "example-org/alpha#1-1:build" release

# repo-order prioritizes queued jobs by repository across projects.
mkdir -p "${LOCK}.queue"
printf '%s\n%s\n' "example-org/priority-app" "example-org/secondary-app" > "${LOCK}.queue/repo-order"
run_lock first acquire
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock "example-org/secondary-app#10-1:build" acquire > "$TEST_ROOT/repo-secondary.log" 2>&1 &
r_secondary=$!
wait_for_log "$TEST_ROOT/repo-secondary.log" "Waiting for the iOS runner lock held by first"
sleep 0.2
IOS_RUNNER_LOCK_WAIT_SECONDS=30 IOS_RUNNER_LOCK_POLL_SECONDS=1 run_lock "example-org/priority-app#11-1:build" acquire > "$TEST_ROOT/repo-priority.log" 2>&1 &
r_priority=$!
wait_for_log "$TEST_ROOT/repo-secondary.log" "Queued at position 2 behind example-org/priority-app#11-1:build"
run_lock first release
wait "$r_priority" || fail_test "priority-app failed to acquire before secondary-app under repo-order"
assert_owner "example-org/priority-app#11-1:build"
run_lock "example-org/priority-app#11-1:build" release
wait "$r_secondary" || fail_test "secondary-app failed to acquire after priority-app"
assert_owner "example-org/secondary-app#10-1:build"
run_lock "example-org/secondary-app#10-1:build" release
rm -f "${LOCK}.queue/repo-order"

if run_lock third frobnicate 2>/dev/null; then
  fail_test "unknown action was accepted"
fi

echo "ios_runner_lock test: PASS" >&3
