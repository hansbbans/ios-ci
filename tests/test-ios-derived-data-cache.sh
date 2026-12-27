#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" >/dev/null && pwd -P)"
SCRIPT="$SCRIPT_DIR/../scripts/ios-derived-data-cache.sh"
TEST_ROOT="$(mktemp -d /tmp/example-app-dd-cache-test.XXXXXX)"
trap 'rm -rf "$TEST_ROOT"' EXIT

fail_test() {
  echo "FAIL: $1" >&2
  exit 1
}

CACHE_ROOT="$TEST_ROOT/cache"
OUT="$TEST_ROOT/github_output"

# 1. Prepare creates derived-data and spm paths and emits outputs.
: > "$OUT"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=50000000 GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 >/dev/null
dd_path="$(awk -F= '$1=="derived_data_path"{print $2}' "$OUT")"
spm_path="$(awk -F= '$1=="spm_cache_path"{print $2}' "$OUT")"
jobs="$(awk -F= '$1=="xcodebuild_jobs"{print $2}' "$OUT")"
[[ "$dd_path" == "$CACHE_ROOT/derived-data/sample-app-27C47" ]] || fail_test "unexpected dd_path: $dd_path"
[[ "$spm_path" == "$CACHE_ROOT/spm/sample-app-27C47" ]] || fail_test "unexpected spm_path: $spm_path"
[[ -d "$dd_path" && -d "$spm_path" ]] || fail_test "cache directories not created"
[[ "$jobs" =~ ^[0-9]+$ && "$jobs" -ge 2 && "$jobs" -le 6 ]] || fail_test "unexpected jobs: $jobs"

# 2. Warm artifacts persist on attempt 1 while Index.noindex and Logs are pruned.
mkdir -p "$dd_path/Build/Intermediates.noindex" "$dd_path/Index.noindex" "$dd_path/Logs"
touch "$dd_path/Build/Intermediates.noindex/keep.o" "$dd_path/Index.noindex/drop" "$dd_path/Logs/drop.log"
: > "$OUT"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=50000000 GITHUB_RUN_ATTEMPT=1 GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 >/dev/null
[[ -f "$dd_path/Build/Intermediates.noindex/keep.o" ]] || fail_test "warm build artifact was wiped on attempt 1"
[[ ! -e "$dd_path/Index.noindex" && ! -e "$dd_path/Logs" ]] || fail_test "Index/Logs were not pruned on prepare"

# 3. Attempt > 1 forces a clean DerivedData directory while keeping SPM intact.
touch "$spm_path/keep-spm"
: > "$OUT"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=50000000 GITHUB_RUN_ATTEMPT=2 GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 >/dev/null
[[ ! -f "$dd_path/Build/Intermediates.noindex/keep.o" ]] || fail_test "attempt > 1 did not clean DerivedData"
[[ -f "$spm_path/keep-spm" ]] || fail_test "attempt > 1 wiped SPM cache"

# 4. Eviction removes oldest inactive sibling cache when free space is below min_free_gb.
mkdir -p "$CACHE_ROOT/derived-data/old-repo-27C47" "$CACHE_ROOT/derived-data/newer-repo-27C47"
touch -t 202501010000 "$CACHE_ROOT/derived-data/old-repo-27C47"
touch -t 202601010000 "$CACHE_ROOT/derived-data/newer-repo-27C47"
: > "$OUT"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=100000 GITHUB_RUN_ATTEMPT=1 GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 --min-free-gb 1 >/dev/null
[[ ! -d "$CACHE_ROOT/derived-data/old-repo-27C47" ]] || fail_test "oldest sibling cache was not evicted"
[[ -d "$dd_path" ]] || fail_test "current repo cache was evicted"

# 5. Prune removes Logs/Index after build without deleting Build/.
mkdir -p "$dd_path/Build" "$dd_path/Logs" "$dd_path/Index.noindex"
touch "$dd_path/Build/artifact" "$dd_path/Logs/run.log"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" bash "$SCRIPT" prune --slug sample-app --xcode-build 27C47 >/dev/null
[[ -f "$dd_path/Build/artifact" ]] || fail_test "prune removed Build artifacts"
[[ ! -e "$dd_path/Logs" && ! -e "$dd_path/Index.noindex" ]] || fail_test "prune left Logs or Index"

# 6. Invalid slug or xcode-build is rejected.
if IOS_CI_CACHE_ROOT="$CACHE_ROOT" bash "$SCRIPT" prepare --slug "../escape" 2>/dev/null; then
  fail_test "unsafe slug was accepted"
fi
if IOS_CI_CACHE_ROOT="$CACHE_ROOT" bash "$SCRIPT" prepare --slug sample-app --xcode-build "../escape" 2>/dev/null; then
  fail_test "unsafe xcode-build was accepted"
fi

# 7. Symlinked cache directory is rejected.
mkdir -p "$TEST_ROOT/outside"
ln -s "$TEST_ROOT/outside" "$CACHE_ROOT/derived-data/symlink-app-27C47"
if IOS_CI_CACHE_ROOT="$CACHE_ROOT" bash "$SCRIPT" prepare --slug symlink-app --xcode-build 27C47 --clean 2>/dev/null; then
  fail_test "symlinked DerivedData path was accepted"
fi
[[ -d "$TEST_ROOT/outside" ]] || fail_test "symlink target was deleted"
rm -f "$CACHE_ROOT/derived-data/symlink-app-27C47"

# 8. Malformed GITHUB_RUN_ATTEMPT does not abort preparation.
: > "$OUT"
IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=50000000 GITHUB_RUN_ATTEMPT=invalid GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 >/dev/null
[[ -d "$dd_path" ]] || fail_test "malformed GITHUB_RUN_ATTEMPT aborted preparation"

# 9. Failed ps skips eviction rather than deleting sibling caches.
mkdir -p "$CACHE_ROOT/derived-data/keep-on-ps-fail-27C47" "$TEST_ROOT/fakebin"
touch -t 202501010000 "$CACHE_ROOT/derived-data/keep-on-ps-fail-27C47"
printf '#!/bin/sh\nexit 1\n' > "$TEST_ROOT/fakebin/ps"
chmod +x "$TEST_ROOT/fakebin/ps"
: > "$OUT"
PATH="$TEST_ROOT/fakebin:$PATH" IOS_CI_CACHE_ROOT="$CACHE_ROOT" IOS_CI_FREE_KB_OVERRIDE=100000 GITHUB_OUTPUT="$OUT" \
  bash "$SCRIPT" prepare --slug sample-app --xcode-build 27C47 --min-free-gb 1 >/dev/null
[[ -d "$CACHE_ROOT/derived-data/keep-on-ps-fail-27C47" ]] || fail_test "sibling cache was evicted when ps failed"

echo "ios_derived_data_cache test: PASS"
