#!/usr/bin/env bash
# Serialize iOS builds in FIFO order across every GitHub Actions runner on this Mac.
#
#   scripts/ios-runner-lock.sh acquire   # queue in FIFO order, then take the lock
#   scripts/ios-runner-lock.sh release   # drop the lock if this job holds it
#
# The lock is a directory (mkdir is atomic) shared by all runners on the
# machine. Its owner file records the job's owner string and Runner.Worker PID;
# a lock whose holder process is gone is abandoned and replaced at once. A lock
# with a live holder PID is never evicted by age. Age-based expiry applies only
# when no PID was recorded.
set -euo pipefail

action="${1:-}"
lock_dir="${IOS_RUNNER_LOCK_DIR:-/tmp/ios-ci-runner.lock}"
queue_dir="${IOS_RUNNER_LOCK_QUEUE_DIR:-${lock_dir}.queue}"
# Outside Actions the owner is the user name, so acquire and release from
# separate shells still agree. Inside Actions, include the job name when set.
default_owner="${GITHUB_REPOSITORY:-local}#${GITHUB_RUN_ID:-$(id -un)}-${GITHUB_RUN_ATTEMPT:-1}"
if [[ -n "${GITHUB_JOB:-}" ]]; then
  default_owner="${default_owner}:${GITHUB_JOB}"
fi
owner="${IOS_RUNNER_LOCK_OWNER:-$default_owner}"
wait_seconds="${IOS_RUNNER_LOCK_WAIT_SECONDS:-3600}"
stale_seconds="${IOS_RUNNER_LOCK_STALE_SECONDS:-10800}"
# A lock directory or ticket without an owner file is either mid-write or left
# over from a killed process; treat it as abandoned once it is this old.
ownerless_seconds="${IOS_RUNNER_LOCK_OWNERLESS_SECONDS:-60}"
poll_seconds="${IOS_RUNNER_LOCK_POLL_SECONDS:-5}"
# After taking the lock, wait this long and confirm it is still ours. A waiter
# that judged the previous lock abandoned a moment before we replaced it could
# otherwise rename ours away.
settle_seconds="${IOS_RUNNER_LOCK_SETTLE_SECONDS:-2}"
# The step's shell. When the runner cancels the step it kills that shell but
# not this script, so the script must notice and stop on its own.
parent_pid="${IOS_RUNNER_LOCK_PARENT_PID:-$PPID}"

ticket_file=""

cleanup_ticket() {
  if [[ -n "$ticket_file" && -f "$ticket_file" ]]; then
    rm -f "$ticket_file" 2>/dev/null || true
  fi
}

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
  grandparent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
  for _ in 1 2 3 4 5 6; do
    if [[ ! "$pid" =~ ^[0-9]+$ ]] || (( pid <= 1 )); then break; fi
    command="$(ps -o command= -p "$pid" 2>/dev/null || true)"
    if [[ "$command" == *Runner.Worker* ]]; then
      echo "$pid"
      return
    fi
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
  done
  echo "${grandparent:-$parent_pid}"
}

file_age() {
  # `date -r FILE` reports the modification time on both macOS and GNU
  # coreutils (the tooling tests run on Linux). An unreadable path counts as new.
  local modified
  modified="$(date -r "$1" +%s 2>/dev/null || true)"
  if [[ ! "$modified" =~ ^[0-9]+$ ]]; then
    echo 0
    return
  fi
  echo $(( $(date +%s) - modified ))
}

lock_age() {
  file_age "$lock_dir"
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
  if [[ "$holder_pid" =~ ^[0-9]+$ ]]; then
    if ! process_alive "$holder_pid"; then
      echo "holder process $holder_pid is gone"
    fi
    # A live holder PID is never evicted by age (e.g. long TestFlight releases).
    return 0
  fi
  (( age > stale_seconds )) && echo "held for ${age}s with no holder pid"
  return 0
}

now_ms() {
  perl -MTime::HiRes=time -e 'printf "%015d\n", int(time()*1000)' 2>/dev/null || printf '%015d\n' "$(( $(date +%s) * 1000 ))"
}

enqueue_ticket() {
  local my_job_pid="$1" ts tmp
  mkdir -p "$queue_dir" 2>/dev/null || return 0
  ts="$(now_ms)"
  ticket_file="$(printf '%s/%s-%06d-%05d.ticket' "$queue_dir" "$ts" "$$" "$RANDOM")"
  tmp="${ticket_file}.tmp.$$"
  if printf '%s\n%s\n%s\n' "$owner" "$parent_pid" "$my_job_pid" > "$tmp" 2>/dev/null && mv "$tmp" "$ticket_file" 2>/dev/null; then
    trap cleanup_ticket EXIT
  else
    rm -f "$tmp" 2>/dev/null || true
    ticket_file=""
  fi
}

# Extract lowercase repo/project match keys from an owner string:
# - "example-org/example-app#123-1:job" -> full="example-org/example-app", short="example-app"
# - "local:example-app#42"              -> full="example-app", short="example-app"
# - "other"                             -> full="other", short="other"
owner_repo_keys() {
  local raw="$1" head short
  head="${raw%%#*}"
  if [[ "$head" == local:* ]]; then
    head="${head#local:}"
  fi
  head="$(printf '%s' "$head" | tr '[:upper:]' '[:lower:]')"
  short="${head##*/}"
  printf '%s\t%s\n' "$head" "$short"
}

# Compute sort rank for a ticket based on optional <queue_dir>/ticket-order
# and <queue_dir>/repo-order files. Outputs "<tier>\t<rank>\t<basename>".
# Tier 0: explicit ticket-order; Tier 1: repo-order; Tier 2: FIFO filename.
ticket_sort_key() {
  local entry="$1" t_owner="$2" base ticket_order_file repo_order_file idx line norm keys full_key short_key
  base="$(basename "$entry")"
  ticket_order_file="$queue_dir/ticket-order"
  repo_order_file="$queue_dir/repo-order"

  if [[ -f "$ticket_order_file" ]]; then
    idx=0
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%%#*}"
      line="$(printf '%s' "$line" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
      [[ -n "$line" ]] || continue
      if [[ "$line" == "$base" ]]; then
        printf '0\t%08d\t%s\n' "$idx" "$base"
        return 0
      fi
      idx=$(( idx + 1 ))
    done < "$ticket_order_file"
  fi

  if [[ -f "$repo_order_file" && -n "$t_owner" ]]; then
    keys="$(owner_repo_keys "$t_owner")"
    IFS=$'\t' read -r full_key short_key <<< "$keys"
    idx=0
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%%#*}"
      norm="$(printf '%s' "$line" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')"
      [[ -n "$norm" ]] || continue
      if [[ "$norm" == "$full_key" || "$norm" == "$short_key" ]]; then
        printf '1\t%08d\t%s\n' "$idx" "$base"
        return 0
      fi
      idx=$(( idx + 1 ))
    done < "$repo_order_file"
  fi

  printf '2\t00000000\t%s\n' "$base"
}

# Check queue position among live tickets (honoring optional ticket-order and
# repo-order files, falling back to FIFO filename order). Outputs
# "<pos>\t<head_owner>" and returns 0 when this waiter is at the head of the
# queue (or if queueing is unavailable), and returns 1 when another live waiter
# is ahead of us.
queue_status() {
  if [[ -z "$ticket_file" ]]; then
    printf '1\t%s\n' "$owner"
    return 0
  fi
  if [[ ! -f "$ticket_file" ]]; then
    printf '0\t\n'
    return 1
  fi
  local pos=0 head_owner="" entry t_owner t_parent t_job t_age has_live_pid sort_key
  local sorted_entries=""
  while IFS= read -r entry; do
    [[ -n "$entry" && -f "$entry" ]] || continue
    if [[ "$entry" == "$ticket_file" ]]; then
      sort_key="$(ticket_sort_key "$entry" "$owner")"
      sorted_entries="${sorted_entries}${sort_key}"$'\t'"${entry}"$'\t'"${owner}"$'\n'
      continue
    fi
    t_owner="$(sed -n '1p' "$entry" 2>/dev/null || true)"
    t_parent="$(sed -n '2p' "$entry" 2>/dev/null || true)"
    t_job="$(sed -n '3p' "$entry" 2>/dev/null || true)"
    t_age="$(file_age "$entry")"
    if [[ -z "$t_owner" ]]; then
      (( t_age > ownerless_seconds )) && rm -f "$entry" 2>/dev/null || true
      continue
    fi
    has_live_pid=0
    if [[ "$t_parent" =~ ^[0-9]+$ ]]; then
      if ! process_alive "$t_parent"; then
        rm -f "$entry" 2>/dev/null || true
        continue
      fi
      has_live_pid=1
    fi
    if [[ "$t_job" =~ ^[0-9]+$ ]]; then
      if ! process_alive "$t_job"; then
        rm -f "$entry" 2>/dev/null || true
        continue
      fi
      has_live_pid=1
    fi
    # Never delete a ticket whose waiter PIDs are alive; expire by age only when no PID was recorded.
    if (( has_live_pid == 0 && t_age > stale_seconds )); then
      rm -f "$entry" 2>/dev/null || true
      continue
    fi
    sort_key="$(ticket_sort_key "$entry" "$t_owner")"
    sorted_entries="${sorted_entries}${sort_key}"$'\t'"${entry}"$'\t'"${t_owner}"$'\n'
  done < <(LC_ALL=C find "$queue_dir" -maxdepth 1 -type f -name '*.ticket' 2>/dev/null | LC_ALL=C sort)

  local _tier _rank _base s_entry s_owner
  while IFS=$'\t' read -r _tier _rank _base s_entry s_owner; do
    [[ -n "$s_entry" ]] || continue
    pos=$(( pos + 1 ))
    [[ -n "$head_owner" ]] || head_owner="$s_owner"
    if [[ "$s_entry" == "$ticket_file" ]]; then
      printf '%d\t%s\n' "$pos" "$head_owner"
      (( pos == 1 )) && return 0 || return 1
    fi
  done < <(printf '%s' "$sorted_entries" | LC_ALL=C sort -t $'\t' -k1,1n -k2,2n -k3,3)

  printf '1\t%s\n' "$owner"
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
    marker_age="$(file_age "$marker")"
    if (( marker_age > ownerless_seconds )); then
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
  local waited=0 age holder holder_pid reason judged_inode my_job_pid q_out q_pos q_head
  my_job_pid="$(job_pid)"
  enqueue_ticket "$my_job_pid"
  while true; do
    while true; do
      if ! process_alive "$parent_pid"; then
        echo "The step that started this wait is gone; not taking the iOS runner lock" >&2
        exit 1
      fi
      if [[ -n "$ticket_file" && ! -f "$ticket_file" ]]; then
        enqueue_ticket "$my_job_pid"
      fi
      if q_out="$(queue_status "$my_job_pid")"; then
        if mkdir "$lock_dir" 2>/dev/null; then
          break
        fi
        holder="$(current_owner)"
        holder_pid="$(current_holder_pid)"
        if [[ "$holder" == "$owner" && "$holder_pid" == "$my_job_pid" ]]; then
          # A racing waiter renamed our fresh lock away and then put it back.
          cleanup_ticket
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
      else
        IFS=$'\t' read -r q_pos q_head <<< "$q_out"
        holder="$(current_owner)"
        if (( waited >= wait_seconds )); then
          echo "Gave up after waiting ${waited}s at queue position ${q_pos} behind ${q_head:-unknown}" >&2
          exit 1
        fi
        echo "Queued at position ${q_pos} behind ${q_head:-unknown} (lock held by ${holder:-free}, waited ${waited}s)"
      fi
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
  cleanup_ticket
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
