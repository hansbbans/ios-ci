#!/usr/bin/env bash
# Manage a persistent per-repo, per-Xcode-build DerivedData and SwiftPM cache
# for self-hosted macOS CI runners with automatic disk-budget eviction and
# clean-on-rerun guarantees.
#
#   scripts/ios-derived-data-cache.sh prepare --slug <slug> [--xcode-build <ver>] [--clean]
#   scripts/ios-derived-data-cache.sh prune   --slug <slug> [--xcode-build <ver>]
set -euo pipefail

action="${1:-}"
shift || true

slug=""
xcode_build=""
clean="false"
max_cache_gb="${IOS_CI_CACHE_MAX_GB:-16}"
min_free_gb="${IOS_CI_CACHE_MIN_FREE_GB:-15}"
cache_root="${IOS_CI_CACHE_ROOT:-$HOME/Library/Caches/ios-ci}"

while (( $# )); do
  case "$1" in
    --slug) slug="${2:-}"; shift 2 ;;
    --xcode-build) xcode_build="${2:-}"; shift 2 ;;
    --clean) clean="true"; shift ;;
    --max-cache-gb) max_cache_gb="${2:-}"; shift 2 ;;
    --min-free-gb) min_free_gb="${2:-}"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 64 ;;
  esac
done

if [[ ! "$slug" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "Invalid cache slug: '$slug'" >&2
  exit 64
fi
if [[ -n "$xcode_build" && ! "$xcode_build" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "Invalid xcode-build identifier: '$xcode_build'" >&2
  exit 64
fi
if [[ ! "$max_cache_gb" =~ ^[0-9]+$ || ! "$min_free_gb" =~ ^[0-9]+$ ]]; then
  echo "max-cache-gb and min-free-gb must be non-negative integers" >&2
  exit 64
fi

reject_symlink() {
  local p="$1"
  if [[ -L "$p" ]]; then
    echo "Refusing symlinked cache path: $p" >&2
    exit 1
  fi
}

detect_xcode_build() {
  if [[ -n "$xcode_build" ]]; then
    echo "$xcode_build"
    return
  fi
  local ver
  ver="$(xcodebuild -version 2>/dev/null | awk '/Build version/ {print $3; exit}' || true)"
  ver="$(printf '%s' "$ver" | tr -cd 'A-Za-z0-9_.-')"
  if [[ -z "$ver" || ! "$ver" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "unknown"
    return
  fi
  echo "$ver"
}

detect_jobs() {
  if [[ -n "${IOS_CI_XCODEBUILD_JOBS:-}" && "${IOS_CI_XCODEBUILD_JOBS}" =~ ^[0-9]+$ ]]; then
    echo "$IOS_CI_XCODEBUILD_JOBS"
    return
  fi
  local pcores
  pcores="$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || true)"
  if [[ ! "$pcores" =~ ^[0-9]+$ || "$pcores" -lt 2 ]]; then
    pcores=4
  fi
  if (( pcores > 6 )); then
    pcores=6
  fi
  echo "$pcores"
}

dir_size_kb() {
  du -sk "$1" 2>/dev/null | awk '{print $1}' || echo 0
}

free_space_kb() {
  if [[ -n "${IOS_CI_FREE_KB_OVERRIDE:-}" && "${IOS_CI_FREE_KB_OVERRIDE}" =~ ^[0-9]+$ ]]; then
    echo "$IOS_CI_FREE_KB_OVERRIDE"
    return
  fi
  df -k "$1" 2>/dev/null | awk 'NR==2 {print $4}' || echo 0
}

prune_bloat() {
  local target="$1"
  reject_symlink "$target"
  [[ -d "$target" ]] || return 0
  for sub in Index.noindex Logs ModuleCache.noindex ModuleCache.noindex/Session.modulevalidation; do
    if [[ -L "$target/$sub" ]]; then
      echo "Refusing symlinked cache entry: $target/$sub" >&2
      exit 1
    fi
  done
  rm -rf "$target/Index.noindex" "$target/Logs" "$target/ModuleCache.noindex/Session.modulevalidation" 2>/dev/null || true
}

evict_old_caches() {
  local dd_root="$1" keep_name="$2"
  local max_kb=$(( max_cache_gb * 1024 * 1024 ))
  local min_free_kb=$(( min_free_gb * 1024 * 1024 ))
  local ps_out now
  if ! ps_out="$(ps -axo command= 2>/dev/null)"; then
    echo "::warning::Could not list active processes; skipping CI cache eviction"
    return 0
  fi
  now="$(date +%s)"

  local candidates=()
  while IFS=$'\t' read -r _mtime name; do
    [[ -n "$name" ]] || continue
    [[ "$name" == "$keep_name" ]] && continue
    candidates+=("$name")
  done < <(
    for entry in "$dd_root"/*; do
      [[ -d "$entry" && ! -L "$entry" ]] || continue
      local base mtime
      base="$(basename "$entry")"
      mtime="$(date -r "$entry" +%s 2>/dev/null || echo "$now")"
      printf '%012d\t%s\n' "$mtime" "$base"
    done | LC_ALL=C sort
  )

  (( ${#candidates[@]} > 0 )) || return 0
  for name in "${candidates[@]}"; do
    local total_kb avail_kb
    total_kb="$(dir_size_kb "$dd_root")"
    avail_kb="$(free_space_kb "$dd_root")"
    if (( total_kb <= max_kb && avail_kb >= min_free_kb )); then
      break
    fi
    local candidate="$dd_root/$name"
    reject_symlink "$candidate"
    # Never evict a cache referenced by a live xcodebuild process.
    if [[ "$ps_out" == *"$candidate"* ]]; then
      echo "Skipping active cache during eviction: $name"
      continue
    fi
    echo "Evicting inactive CI cache $name (total=${total_kb}KB, free=${avail_kb}KB)"
    rm -rf "$candidate"
  done
}

build_id="$(detect_xcode_build)"
dd_root="${cache_root}/derived-data"
spm_root="${cache_root}/spm"
cache_name="${slug}-${build_id}"
dd_path="${dd_root}/${cache_name}"
spm_path="${spm_root}/${cache_name}"
jobs="$(detect_jobs)"

for p in "$cache_root" "$dd_root" "$spm_root" "$dd_path" "$spm_path"; do
  reject_symlink "$p"
done

run_attempt="${GITHUB_RUN_ATTEMPT:-1}"
is_rerun="false"
if [[ "$run_attempt" =~ ^[0-9]+$ ]] && (( run_attempt > 1 )); then
  is_rerun="true"
fi

case "$action" in
  prepare)
    mkdir -p "$dd_root" "$spm_root"
    if [[ "$clean" == "true" || "$is_rerun" == "true" ]]; then
      echo "Cleaning CI DerivedData cache for ${cache_name} (clean=${clean}, attempt=${run_attempt})"
      rm -rf "$dd_path"
    fi
    mkdir -p "$dd_path" "$spm_path"
    prune_bloat "$dd_path"
    touch "$dd_path" "$spm_path"
    evict_old_caches "$dd_root" "$cache_name"
    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      {
        echo "derived_data_path=$dd_path"
        echo "spm_cache_path=$spm_path"
        echo "xcodebuild_jobs=$jobs"
        echo "xcode_build=$build_id"
      } >> "$GITHUB_OUTPUT"
    fi
    echo "Prepared CI cache: derived_data=$dd_path spm=$spm_path jobs=$jobs"
    ;;
  prune)
    prune_bloat "$dd_path"
    if [[ -d "$dd_path" ]]; then
      touch "$dd_path"
    fi
    echo "Pruned transient logs/index from $dd_path"
    ;;
  *)
    echo "usage: $0 prepare|prune --slug <slug> [--xcode-build <ver>] [--clean]" >&2
    exit 64
    ;;
esac
