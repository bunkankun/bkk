# Bundle release procedure

How to publish (re-)imported text bundles. Applies after any
`bkk import` run (krp, tls, cbeta) that creates or rewrites bundles
destined for the GitHub org.

## Why canonicalization is a separate step

Per bunkankun.md §Canonicalization the importer applies steps 1–4
(source reading, entity expansion, NFC, layout extraction) and computes
text hashes (step 6). **Step 5 — substitution against the canonical
character set — is not part of the importer.** It runs as
`bkk chars canonicalize`, which rewrites master text, emits
`substitution` markers pinning the mapping version and entry id, and
refreshes hashes and marker assets.

A release that skips step 5 publishes un-canonicalized text. This
happened on 2026-12-09, when 131 CBETA bundles were regenerated and
pushed without it; the corrected re-release followed on 2026-12-10.
Always use the script below (or the full manual sequence) so the step
cannot be missed.

## Quick path

```sh
scripts/release-bundles.sh --corpus /home/Shared/bkk/bkkbooks.gh KR6e0021 KR6n0007
```

The script runs, in order:

1. `bkk chars canonicalize --corpus ROOT --text-id … --jobs 4`
2. `bkk validate bundle <dir>` per bundle (any error aborts)
3. `bkk index build --corpus ROOT --text-id …` per bundle
4. `bkk repo --corpus ROOT update --text-prefix <id> -m "Canonicalization"`
   per bundle (commit + push)

Options: `--dry-run` (preview substitutions only, nothing written or
published), `-m MESSAGE` (commit message). `--corpus` is required and
must point at the corpus holding the bundles (flat or by-section
layout). The script aborts on the first failure; canonicalization
rewrites all named bundles before validation runs, so on failure
nothing is published and local bundles can be inspected or restored
via git.

## Manual sequence

```sh
# 1. step 5: substitution against bkk-cjk-v1
bkk chars canonicalize --corpus ROOT --text-id KR6e0021 --jobs 4
#    preview first with --dry-run if unsure
# 2. validation must be error-free
bkk validate bundle ROOT/KR6e/KR6e0021
# 3. keep the per-bundle search index current
bkk index build --corpus ROOT --text-id KR6e0021
# 4. commit and push
bkk repo --corpus ROOT update --text-prefix KR6e0021 -m "Canonicalization"
```

## Behaviour worth knowing

- **Unmapped codepoints.** A bundle containing characters outside the
  canonical set with no mapping entry is *not written*; the run reports
  it and exits non-zero. Inspect `chars-unmapped-report.tsv` (default
  name, cwd) and extend the charset/mapping assets before releasing.
- **Idempotent re-runs.** Bundles that already carry `substitution`
  markers are skipped, so re-running canonicalize after a partial
  failure is safe. `bkk chars revert` undoes step 5 entirely.
- **`--jobs` uses worker processes.** Bundle-level parallelism is
  process-based (the work is GIL-bound Python); on a multi-core machine
  `--jobs 8` gives roughly 8× the throughput of `--jobs 1`.
- **Edition manifests may be reformatted.** The externalize pass at the
  end of canonicalize re-dumps edition manifests in block-style YAML.
  The change is cosmetic (parsed content identical); edition *text* is
  never touched in v1.
- **Pre-existing validation errors block the script.** Resolve them
  first or release the affected bundle separately once fixed.
- **Other checkouts.** After publication, bring every other corpus
  checkout (local cache, production server) up to date with
  `scripts/sync-corpus.sh --corpus ROOT`: it pulls all bundle repos
  (`git pull --ff-only`, parallel), rebuilds only the per-bundle
  indexes whose files changed, and recompiles the merged corpus index.
  Diverged bundles abort the run; resolve them with
  `bkk repo sync-diverged` and re-run.
