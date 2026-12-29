#!/usr/bin/env bash
# Generate with a persistent cache, or verify tracked output with a fresh run.
set -euo pipefail
unset CDPATH

mode=generate
slug=""
working_directory=.
project_path=""
scheme=""
verify_paths=""
xcode_build=""
clean=false
cache_root="${IOS_CI_CACHE_ROOT:-$HOME/Library/Caches/ios-ci}"

usage_error() { echo "$1" >&2; exit 64; }
while (( $# )); do
  case "$1" in
    --mode) mode="$2" ;;
    --slug) slug="$2" ;;
    --working-directory) working_directory="$2" ;;
    --project-path) project_path="$2" ;;
    --scheme) scheme="$2" ;;
    --verify-paths) verify_paths="$2" ;;
    --xcode-build) xcode_build="$2" ;;
    --clean)
      clean=true
      if [[ $# -eq 1 || "$2" == --* ]]; then shift; continue; fi
      clean="$2" ;;
    *) usage_error "Unknown option: $1" ;;
  esac
  shift 2
done

[[ "$mode" == generate || "$mode" == verify ]] || usage_error "Expected generate or verify"
[[ "$clean" == true || "$clean" == false ]] || usage_error "Expected true or false for clean"
[[ -n "$project_path" || -n "$scheme" ]] || usage_error "Expected project path or scheme"
identifier='^[A-Za-z0-9][A-Za-z0-9_.-]*$'
[[ "$slug" =~ $identifier ]] || usage_error "Invalid cache slug"
if [[ -z "$xcode_build" ]]; then
  xcode_build="$(xcodebuild -version 2>/dev/null | awk '/Build version/ {print $3; exit}' || true)"
  xcode_build="${xcode_build:-unknown}"
fi
[[ "$xcode_build" =~ $identifier ]] || usage_error "Invalid Xcode build identifier"

reject_symlink() {
  local path="$1"
  if [[ -L "$path" ]]; then
    echo "Refusing symlink: $path" >&2
    exit 1
  fi
}

reject_symlinks_under() {
  local base="$1" path="$2"
  reject_symlink "$base"
  while [[ -n "$path" && "$path" != "$base" ]]; do
    reject_symlink "$path"
    [[ "$path" == */* ]] || break
    path="${path%/*}"
  done
}

sha256() {
  if command -v shasum >/dev/null; then
    shasum -a 256 < "$1"
  else
    sha256sum < "$1"
  fi | awk '{print $1}'
}

preserve_mtime() {
  local file="$1" hash="$cache_dir/$2.sha256" stamp="$cache_dir/$2.stamp" digest
  reject_symlinks_under "$project_base" "$file"
  [[ -f "$file" ]] || return 0
  reject_symlinks_under "$cache_root" "$hash"
  reject_symlinks_under "$cache_root" "$stamp"
  digest="$(sha256 "$file")"
  if [[ -f "$hash" && -f "$stamp" && "$(< "$hash")" == "$digest" ]]; then
    touch -r "$stamp" "$file"
  else
    # An interrupted update must never pair an old digest with a new stamp.
    rm -f "$hash"
    touch -r "$file" "$stamp"
    printf '%s\n' "$digest" > "$hash"
  fi
}

[[ "$cache_root" == /* ]] || cache_root="$PWD/$cache_root"
cache_dir="$cache_root/xcodegen/$slug-$xcode_build"
cd -- "$working_directory"
project_path="${project_path:-$scheme.xcodeproj}"
if [[ "$project_path" == /* ]]; then
  project_base="$project_path"
else
  project_path="./$project_path"
  project_base="."
fi
pbxproj="$project_path/project.pbxproj"
workspace="$project_path/project.xcworkspace/contents.xcworkspacedata"
reject_symlinks_under "$project_base" "$pbxproj"
reject_symlinks_under "$project_base" "$workspace"
reject_symlinks_under "$cache_root" "$cache_dir"

# Match decimal integers greater than one without octal parsing or overflow.
if [[ "$clean" == true || "${GITHUB_RUN_ATTEMPT:-1}" =~ ^0*([2-9]|[1-9][0-9]+)$ ]]; then
  clean=true
  rm -rf "$cache_dir"
fi

if [[ "$mode" == verify ]]; then
  before=""
  if [[ -f "$pbxproj" ]]; then
    ref="$(mktemp)"
    trap 'rm -f "$ref"' EXIT
    before="$(sha256 "$pbxproj")"
    touch -r "$pbxproj" "$ref"
  fi
  xcodegen generate
  python3 - "$verify_paths" <<'PY'
import shlex, subprocess, sys
paths = shlex.split(sys.argv[1]) or ["."]
sys.exit(subprocess.call(["git", "diff", "--exit-code", "--", *paths]))
PY
  reject_symlinks_under "$project_base" "$pbxproj"
  if [[ -n "$before" && -f "$pbxproj" && "$(sha256 "$pbxproj")" == "$before" ]]; then
    touch -r "$ref" "$pbxproj"
  fi
  exit 0
fi

mkdir -p "$cache_dir"
if [[ "$clean" == true ]]; then
  xcodegen generate
else
  reject_symlinks_under "$cache_root" "$cache_dir/xcodegen.cache"
  xcodegen generate --use-cache --cache-path "$cache_dir/xcodegen.cache"
fi
preserve_mtime "$pbxproj" pbxproj
preserve_mtime "$workspace" workspace
