#!/usr/bin/env bash
# Serialize iOS builds across every GitHub Actions runner on this Mac.
#
#   scripts/ios-runner-lock.sh acquire   # wait until the lock is free, then take it
#   scripts/ios-runner-lock.sh release   # drop the lock if this job holds it
#
# The lock is a directory (mkdir is atomic) shared by all runners on the
# machine. Its owner file records the job's Runner.Worker PID; a lock whose
# holder process is gone is abandoned and replaced at once. Age-based rules
# are the backstop when no PID is available.
set -euo pipefail

action="${1:-}"
lock_dir="${IOS_RUNNER_LOCK_DIR:-/tmp/ios-ci-runner.lock}"
# Outside Actions the owner is the user name, so acquire and release from
# separate shells still agree.
owner="${IOS_RUNNER_LOCK_OWNER:-${GITHUB_REPOSITORY:-local}#${GITHUB_RUN_ID:-$(id -un)}-${GITHUB_RUN_ATTEMPT:-1}}"
wait_seconds="${IOS_RUNNER_LOCK_WAIT_SECONDS:-3600}"
stale_seconds="${IOS_RUNNER_LOCK_STALE_SECONDS:-10800}"
# A lock directory without an owner file is either mid-acquire (a few
# milliseconds) or left over from a killed acquire; treat it as abandoned once
# it is this old.
ownerless_seconds="${IOS_RUNNER_LOCK_OWNERLESS_SECONDS:-60}"
poll_seconds="${IOS_RUNNER_LOCK_POLL_SECONDS:-15}"
# After taking the lock, wait this long and confirm it is still ours. A waiter
# that judged the previous lock abandoned a moment before we replaced it could
# otherwise rename ours away.
settle_seconds="${IOS_RUNNER_LOCK_SETTLE_SECONDS:-2}"
# The step's shell. When the runner cancels the step it kills that shell but
# not this script, so the script must notice and stop on its own.
parent_pid="${IOS_RUNNER_LOCK_PARENT_PID:-$PPID}"

process_alive() {
  local pid="$1" status
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  # kill -0 is a builtin, so it answers without forking even when the Mac is
  # too loaded to spawn ps. It fails both for a dead process and for another
  # user's process, so ask ps before declaring a holder dead.
  kill -0 "$pid" 2>/dev/null && return 0
  ps -p "$pid" >/dev/null 2>&1
  status=$?
  # ps exits 1 when the pid is gone. Any other failure is ps itself failing,
  # which is no evidence that the holder is dead.
  [[ "$status" -ne 1 ]]
}

# The PID that lives for the whole job: the Runner.Worker above the step
# shell. Falls back to the grandparent when no worker is found (local use).
job_pid() {
  if [[ -n "${IOS_RUNNER_LOCK_HOLDER_PID:-}" ]]; then
    echo "$IOS_RUNNER_LOCK_HOLDER_PID"
    return
  fi
  local pid="$parent_pid" command grandparent
  grandparent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
  for _ in 1 2 3 4 5 6; do
    if [[ ! "$pid" =~ ^[0-9]+$ ]] || (( pid <= 1 )); then break; fi
    command="$(ps -o command= -p "$pid" 2>/dev/null || true)"
    if [[ "$command" == *Runner.Worker* ]]; then
      echo "$pid"
      return
    fi
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
  done
  echo "${grandparent:-$parent_pid}"
}

lock_age() {
  # `date -r FILE` reports the modification time on both macOS and GNU
  # coreutils (the tooling tests run on Linux). An unreadable lock counts as new.
  local modified
  modified="$(date -r "$lock_dir" +%s 2>/dev/null || true)"
  if [[ ! "$modified" =~ ^[0-9]+$ ]]; then
    echo 0
    return
  fi
  echo $(( $(date +%s) - modified ))
}

# The inode identifies a lock directory across a rename, so a waiter can tell
# the directory it judged abandoned from one another job created since.
dir_inode() {
  # Read only the inode, never the filename. The same flags work on macOS and Linux.
  # shellcheck disable=SC2012
  ls -di "$1" 2>/dev/null | awk '{print $1}' || true
}

current_owner() {
  sed -n '1p' "$lock_dir/owner" 2>/dev/null || true
}

current_holder_pid() {
  sed -n '2p' "$lock_dir/owner" 2>/dev/null || true
}

abandoned_reason() {
  local holder="$1" holder_pid="$2" age="$3"
  if [[ -z "$holder" ]]; then
    (( age > ownerless_seconds )) && echo "no owner was recorded for ${age}s"
    return 0
  fi
  if [[ "$holder_pid" =~ ^[0-9]+$ ]] && ! process_alive "$holder_pid"; then
    echo "holder process $holder_pid is gone"
    return 0
  fi
  (( age > stale_seconds )) && echo "held for ${age}s"
  return 0
}

# Replace an abandoned lock. Only the waiter that creates the takeover marker
# inside it proceeds, and it re-checks right before the rename that the
# directory is still the one it judged (same inode, same owner line), so a
# lock another job acquired in the meantime is never touched. Returns 0 when
# the judged lock is gone and mkdir may be retried.
replace_abandoned_lock() {
  local holder="$1" judged_inode="$2" marker="$lock_dir/takeover" stale_dir marker_age
  if ! mkdir "$marker" 2>/dev/null; then
    # A waiter that died between marking and renaming leaves the marker behind.
    marker_age="$(date -r "$marker" +%s 2>/dev/null || true)"
    if [[ "$marker_age" =~ ^[0-9]+$ ]] && (( $(date +%s) - marker_age > ownerless_seconds )); then
      rmdir "$marker" 2>/dev/null || true
    fi
    return 1
  fi
  if [[ "$(dir_inode "$lock_dir")" != "$judged_inode" || "$(current_owner)" != "$holder" ]]; then
    rmdir "$marker" 2>/dev/null || true
    return 1
  fi
  stale_dir="$lock_dir.stale.$$.$RANDOM"
  if ! mv "$lock_dir" "$stale_dir" 2>/dev/null; then
    rmdir "$marker" 2>/dev/null || true
    return 1
  fi
  if [[ "$(dir_inode "$stale_dir")" == "$judged_inode" ]]; then
    rm -rf "$stale_dir"
    return 0
  fi
  # The lock changed in the instant between the re-check and the rename. Put
  # it back if the path is still free (rename(2) overwrites only an empty
  # directory) and never delete it: its holder's settle check will notice.
  if ! perl -e 'rename $ARGV[0], $ARGV[1] or exit 1' "$stale_dir" "$lock_dir" 2>/dev/null; then
    echo "::warning::Displaced another job's fresh iOS runner lock to $stale_dir; leaving it in place"
  fi
  return 1
}

acquire() {
  local waited=0 age holder holder_pid reason judged_inode my_job_pid
  my_job_pid="$(job_pid)"
  while true; do
    while ! mkdir "$lock_dir" 2>/dev/null; do
      if ! process_alive "$parent_pid"; then
        echo "The step that started this wait is gone; not taking the iOS runner lock" >&2
        exit 1
      fi
      holder="$(current_owner)"
      holder_pid="$(current_holder_pid)"
      if [[ "$holder" == "$owner" && "$holder_pid" == "$my_job_pid" ]]; then
        # A racing waiter renamed our fresh lock away and then put it back.
        echo "Acquired the iOS runner lock as $owner (job pid $my_job_pid; restored after a racing rename)"
        return
      fi
      judged_inode="$(dir_inode "$lock_dir")"
      age="$(lock_age)"
      reason="$(abandoned_reason "$holder" "$holder_pid" "$age")"
      if [[ -n "$reason" ]]; then
        echo "::warning::Replacing an abandoned iOS runner lock (${holder:-no owner}): $reason"
        if replace_abandoned_lock "$holder" "$judged_inode"; then
          continue
        fi
      fi
      if (( waited >= wait_seconds )); then
        echo "Gave up after waiting ${waited}s for the iOS runner lock held by ${holder:-unknown}" >&2
        exit 1
      fi
      echo "Waiting for the iOS runner lock held by ${holder:-unknown} (${age}s old, waited ${waited}s)"
      sleep "$poll_seconds"
      waited=$(( waited + poll_seconds ))
    done
    if ! process_alive "$parent_pid"; then
      rmdir "$lock_dir" 2>/dev/null || true
      echo "The step that started this wait is gone; released the iOS runner lock again" >&2
      exit 1
    fi
    if ! printf '%s\n%s\n' "$owner" "$my_job_pid" > "$lock_dir/owner" 2>/dev/null; then
      echo "::warning::The iOS runner lock directory vanished right after we created it; waiting again"
      continue
    fi
    sleep "$settle_seconds"
    if [[ "$(current_owner)" == "$owner" ]]; then
      break
    fi
    echo "::warning::The iOS runner lock was taken over by $(current_owner) right after we acquired it; waiting again"
  done
  echo "Acquired the iOS runner lock as $owner (job pid $(sed -n '2p' "$lock_dir/owner"))"
}

release() {
  if [[ ! -d "$lock_dir" ]]; then
    echo "No iOS runner lock to release"
    return
  fi
  local holder
  holder="$(current_owner)"
  if [[ "$holder" != "$owner" ]]; then
    echo "The iOS runner lock belongs to ${holder:-nobody yet}; leaving it in place"
    return
  fi
  rm -rf "$lock_dir"
  echo "Released the iOS runner lock held by $owner"
}

case "$action" in
  acquire) acquire ;;
  release) release ;;
  *)
    echo "usage: $0 acquire|release" >&2
    exit 64
    ;;
esac
