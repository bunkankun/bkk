#!/usr/bin/env bash
# Release (re-)imported bundles: canonicalize -> validate -> index -> commit+push.
#
# The importer applies canonicalization steps 1-4 only. Step 5 (substitution
# against the canonical character set) is the separate `bkk chars canonicalize`
# command and MUST run before publication; skipping it publishes wrong data.
# This script chains the whole post-import release procedure so the step
# cannot be missed. See docs/release.md.
#
# Usage: release-bundles.sh --corpus ROOT [--dry-run] [-m MESSAGE] <text-id>...
#
#   --corpus ROOT   corpus root containing the bundles (flat or by-section)
#   --dry-run       report what canonicalization would substitute; no writes,
#                   no validation, no publication
#   -m MESSAGE    commit message (default: Canonicalization)
#
# Aborts on the first failure (unmapped characters, validation errors, git
# errors). Canonicalization rewrites all named bundles before validation
# runs; on failure nothing is published and the local bundles can be
# inspected or restored via git. Pre-existing validation errors block the
# release too: resolve them (or drop the affected id) first.

set -euo pipefail

corpus=""
dry_run=0
message="Canonicalization"
ids=()

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --corpus) corpus="${2:?--corpus needs a value}"; shift 2 ;;
        --dry-run) dry_run=1; shift ;;
        -m|--message) message="${2:?-m needs a value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
        *) ids+=("$1"); shift ;;
    esac
done

if [ -z "$corpus" ] || [ ${#ids[@]} -eq 0 ]; then
    usage >&2
    exit 2
fi

id_args=()
for id in "${ids[@]}"; do
    id_args+=(--text-id "$id")
done

echo "== canonicalize (step 5): ${ids[*]}"
if [ "$dry_run" = 1 ]; then
    bkk chars canonicalize --corpus "$corpus" "${id_args[@]}" --jobs 4 --dry-run
    exit 0
fi
bkk chars canonicalize --corpus "$corpus" "${id_args[@]}" --jobs 4

for id in "${ids[@]}"; do
    if [ -d "$corpus/$id" ]; then
        dir="$corpus/$id"
    else
        dir="$corpus/${id:0:4}/$id"
    fi
    if [ ! -d "$dir" ]; then
        echo "bundle not found under $corpus: $id" >&2
        exit 1
    fi
    echo "== validate $id"
    bkk validate bundle "$dir"
    echo "== index $id"
    bkk index build --corpus "$corpus" --text-id "$id"
done

for id in "${ids[@]}"; do
    echo "== publish $id"
    bkk repo --corpus "$corpus" update --text-prefix "$id" -m "$message"
done

echo "released ${#ids[@]} bundle(s)"
