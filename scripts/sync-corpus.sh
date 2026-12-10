#!/usr/bin/env bash
# Pull bundle updates from GitHub and refresh the search indexes.
# Run on each machine holding a corpus checkout (local cache, prod server).
#
#   1. git pull --ff-only in every bundle repository, in parallel (the same
#      operation as `bkk repo pull --all`, but concurrent). Bundles without
#      an upstream are skipped; diverged or dirty bundles are reported and
#      abort the run before indexing — resolve them (e.g. with
#      `bkk repo sync-diverged`) and re-run.
#   2. bkk index merge: rebuilds only the per-bundle .bkkx indexes that are
#      missing or stale (i.e. the bundles whose files the pull changed),
#      then recompiles the merged corpus index from all bundles.
#
# Usage: sync-corpus.sh --corpus ROOT [--pull-jobs N] [--jobs N]
#
#   --corpus ROOT   corpus root containing the bundles (flat or by-section)
#   --pull-jobs N   concurrent git pulls (default: 8)
#   --jobs N        worker processes for per-bundle index builds (default: 4)
#
# The merged index is written to the configured default (index.out in
# .bkkrc, else <corpus>/_corpus.bkkx), matching what `bkk serve` reads.

set -euo pipefail

corpus=""
pull_jobs=8
jobs=4

usage() {
    sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --corpus) corpus="${2:?--corpus needs a value}"; shift 2 ;;
        --pull-jobs) pull_jobs="${2:?--pull-jobs needs a value}"; shift 2 ;;
        --jobs) jobs="${2:?--jobs needs a value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [ -z "$corpus" ] || [ ! -d "$corpus" ]; then
    usage >&2
    exit 2
fi

results=$(mktemp /tmp/bkk-sync-results.XXXXXX)
trap 'rm -f "$results"' EXIT

# Bundle dirs = parents of per-bundle .git dirs (flat: <corpus>/<id>,
# by-section: <corpus>/<section>/<id>).
bundles=()
while IFS= read -r gitdir; do
    bundles+=("$(dirname "$gitdir")")
done < <(find "$corpus" -mindepth 2 -maxdepth 3 -type d -name .git | sort)

if [ ${#bundles[@]} -eq 0 ]; then
    echo "no bundle repositories found under $corpus" >&2
    exit 1
fi

echo "== pulling ${#bundles[@]} bundle repos ($pull_jobs concurrent)"

pull_one() {
    d="$1"
    if ! git -C "$d" rev-parse --abbrev-ref '@{u}' >/dev/null 2>&1; then
        printf 'SKIP %s (no upstream)\n' "$d" >> "$results"
        return 0
    fi
    if out=$(git -C "$d" pull --ff-only 2>&1); then
        if printf '%s' "$out" | grep -q 'Already up to date'; then
            printf 'UPTODATE %s\n' "$d" >> "$results"
        else
            printf 'UPDATED %s\n' "$d" >> "$results"
        fi
    else
        msg=$(printf '%s' "$out" | grep -m1 -E 'fatal:|error:' || printf '%s' "$out" | head -1)
        printf 'FAIL %s :: %s\n' "$d" "$msg" >> "$results"
    fi
}
export -f pull_one
export results

printf '%s\n' "${bundles[@]}" \
    | xargs -P "$pull_jobs" -I{} bash -c 'pull_one "$@"' _ {}

updated=$(grep -c '^UPDATED ' "$results" || true)
uptodate=$(grep -c '^UPTODATE ' "$results" || true)
skipped=$(grep -c '^SKIP ' "$results" || true)
failed=$(grep -c '^FAIL ' "$results" || true)
echo "updated: $updated | up-to-date: $uptodate | skipped: $skipped | failed: $failed"

if [ "$updated" -gt 0 ]; then
    echo "-- updated bundles:"
    grep '^UPDATED ' "$results" | sed 's/^UPDATED //'
fi

if [ "$failed" -gt 0 ]; then
    echo "-- pull failures (resolve and re-run; see bkk repo sync-diverged):" >&2
    grep '^FAIL ' "$results" >&2
    exit 1
fi

echo "== index: rebuild changed per-bundle indexes + recompile merged index"
bkk index merge "$corpus" --jobs "$jobs"

echo "sync complete"
