#!/usr/bin/env bash
set -euo pipefail

script="$(cd "$(dirname "$0")/../scripts" >/dev/null && pwd -P)/ios-xcodegen.sh"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
# macOS temporary directories can start with a system symlink.
root="$(cd "$root" && pwd -P)"
work="$root/Project Sources"
export IOS_CI_CACHE_ROOT="$root/cache root" GITHUB_RUN_ATTEMPT=1
export PATH="$root/bin:$PATH" LOG="$root/args" PROJECT="Sample App.xcodeproj"
cache="$IOS_CI_CACHE_ROOT/xcodegen/sample-27C47"
pbx="$work/$PROJECT/project.pbxproj"
workspace="$work/$PROJECT/project.xcworkspace/contents.xcworkspacedata"
mkdir -p "$root/bin" "$work"
cat > "$root/bin/xcodebuild" <<'MOCK'
#!/bin/sh
[ "$1" = -version ] || exit 1
[ -z "${NO_XCODE:-}" ] || exit 1
echo 'Build version 27C47'
MOCK
cat > "$root/bin/xcodegen" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$@" > "$LOG"
if [[ $# -eq 4 ]]; then
  touch "$4"
fi
mkdir -p "$PROJECT/project.xcworkspace"
printf '%s\n' "${CONTENT:-original}" > "$PROJECT/project.pbxproj"
printf '%s\n' "${WORKSPACE:-original}" > "$PROJECT/project.xcworkspace/contents.xcworkspacedata"
touch -t "$GENERATED" "$PROJECT/project.pbxproj" "$PROJECT/project.xcworkspace/contents.xcworkspacedata"
MOCK
chmod +x "$root/bin/"*

fail() { echo "FAIL: $*" >&2; exit 1; }
run() {
  bash "$script" --working-directory "$work" --slug sample --scheme "Sample App" "$@"
}
expect_cached() {
  printf '%s\n' generate --use-cache --cache-path "$cache/xcodegen.cache" | cmp - "$LOG" || fail "cache arguments"
}
expect_fresh() {
  printf '%s\n' generate | cmp - "$LOG" || fail "expected fresh generation"
}
expect_time() {
  touch -t "$2" "$root/ref"
  [[ -f "$1" && ! "$1" -nt "$root/ref" && ! "$1" -ot "$root/ref" ]] || fail "wrong mtime on $1"
}
reject() {
  rm -f "$LOG"
  if run "$@" 2>/dev/null; then fail "accepted unsafe inputs: $*"; fi
  [[ ! -e "$LOG" ]] || fail "ran XcodeGen with unsafe inputs"
}

first=202401010000
second=202402010000
third=202403010000
export GENERATED="$first"
run
expect_cached
expect_time "$cache/pbxproj.stamp" "$first"

# Simulate checkout deleting the ignored project between jobs.
rm -rf "${work:?}/$PROJECT"
export GENERATED="$second"
run
expect_cached
expect_time "$pbx" "$first"
expect_time "$workspace" "$first"

CONTENT=changed run
expect_time "$pbx" "$second"
expect_time "$cache/pbxproj.stamp" "$second"
python3 - "$pbx" "$cache/pbxproj.sha256" <<'PY'
import hashlib, pathlib, sys
project, digest = map(pathlib.Path, sys.argv[1:])
assert digest.read_text().strip() == hashlib.sha256(project.read_bytes()).hexdigest()
PY
expect_time "$workspace" "$first"
export GENERATED="$third"
CONTENT=changed WORKSPACE=changed GITHUB_RUN_ATTEMPT=invalid run
expect_cached
expect_time "$pbx" "$second"
expect_time "$workspace" "$third"

rm "$cache/pbxproj.stamp"
CONTENT=changed run --clean false
expect_time "$pbx" "$third"
expect_time "$cache/pbxproj.stamp" "$third"
NO_XCODE=1 run
[[ -f "$IOS_CI_CACHE_ROOT/xcodegen/sample-unknown/xcodegen.cache" ]] || fail "missing fallback build"

for attempt in 2 08; do
  touch "$cache/stale"
  GITHUB_RUN_ATTEMPT="$attempt" run
  expect_fresh
  [[ ! -e "$cache/stale" && ! -e "$cache/xcodegen.cache" ]] || fail "rerun reused cache"
  expect_time "$pbx" "$third"
done
run
GENERATED="$first" run --clean true
expect_fresh
[[ ! -e "$cache/xcodegen.cache" ]] || fail "explicit clean retained cache"
expect_time "$pbx" "$first"

# Git compares the generated files with the index. No commit is needed.
git -C "$work" init -q
echo tracked > "$work/Info File.plist"
git -C "$work" add -f .
touch "$cache/stale"
bash "$script" --mode verify --slug sample --working-directory "$work" --project-path "$PROJECT"
expect_fresh
expect_time "$pbx" "$first"
[[ -f "$cache/stale" ]] || fail "verification cleared the generation cache"
GITHUB_RUN_ATTEMPT=2 run --mode verify
expect_fresh
[[ ! -d "$cache" ]] || fail "verification rerun retained the cache"
expect_time "$pbx" "$first"

echo drift > "$work/Info File.plist"
if run --mode verify --verify-paths "'Info File.plist'" > "$root/diff"; then fail "missed plist drift"; fi
expect_fresh
grep -q '+drift' "$root/diff" || fail "wrong diff"
expect_time "$pbx" "$third"
if CONTENT=changed run --mode verify > "$root/diff"; then fail "missed project drift"; fi
grep -q '+changed' "$root/diff" || fail "missing project diff"
# A scoped check can pass with a changed project. Keep the new timestamp.
GENERATED="$second" run --mode verify --verify-paths "'$PROJECT/project.pbxproj'"
expect_time "$pbx" "$second"

reject --slug ../outside
reject --xcode-build ../outside
reject --mode invalid
reject --clean maybe
mkdir -p "$root/outside"
touch "$root/outside/keep"
ln -s "$root/outside" "$root/link"
IOS_CI_CACHE_ROOT="$root/link" reject --clean true
IOS_CI_CACHE_ROOT="$root/link" reject
mkdir "$root/linked"
ln -s "$root/outside" "$root/linked/xcodegen"
IOS_CI_CACHE_ROOT="$root/linked" reject
ln -s "$root/outside" "$IOS_CI_CACHE_ROOT/xcodegen/other-27C47"
reject --slug other --clean true
mkdir "$cache"
ln -s "$root/outside/keep" "$cache/xcodegen.cache"
reject
[[ -f "$root/outside/keep" && ! -e "$root/outside/cache" ]] || fail "modified symlink target"

# Cache roots under system temp symlinks (such as /tmp on macOS) remain usable.
tmp_cache="$(mktemp -d /tmp/example-app-xg-cache.XXXXXX)"
trap 'rm -rf "$root" "$tmp_cache"' EXIT
IOS_CI_CACHE_ROOT="$tmp_cache/cache" run
[[ -f "$tmp_cache/cache/xcodegen/sample-27C47/xcodegen.cache" ]] || fail "rejected /tmp cache root"

echo "ios_xcodegen test: PASS"
