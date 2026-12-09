"""Command-line interface for the BKK importer.

TLS invocation::

    # single text
    python -m bkk.importer --format tls --in <tls-root> --out <out-root> --text-id <id>

    # every text discoverable under <tls-root> (prompts for confirmation)
    python -m bkk.importer --format tls --in <tls-root> --out <out-root>

Expects the TLS repository layout:

    <tls-root>/
      tls-texts/data/.../<text-id>.xml      (searched recursively)
      tls-data/notes/swl/<text-id>-ann.xml
      tls-data/notes/doc/<text-id>-ann.xml

KRP invocation::

    # single text from a local kanripo mirror
    python -m bkk.importer --format krp --in <root> --text-id KR3a0013 --out <out>

    # single text fetched on demand from github.com/kanripo/<id>
    python -m bkk.importer --format krp --text-id KR3a0013 --out <out>

    # every text under a corpus prefix (prompts for confirmation; --yes skips)
    python -m bkk.importer --format krp --in <root> --text-prefix KR3a --out <out>

    # every discoverable text under SOURCE (prompts for confirmation)
    python -m bkk.importer --format krp --in <root> --out <out>

    # legacy recipe-driven path (overrides everything else)
    python -m bkk.importer --format krp --recipe <recipe.yaml>

Direct CBETA invocation::

    # select by CBETA old_id, write under the mapped KR id
    python -m bkk.importer --format cbeta --in <cbeta-xml-root> \\
                           --mapping catalog/KRtoCBETA-mapping.csv \\
                           --text-id J01nA001 --out <out>

Translation invocation::

    # every translation file under <in>/tls-data/translations/
    python -m bkk.importer --format translation --in <tls-root> --out <out>

    # narrow to one source text id (all languages / revisions for that id)
    python -m bkk.importer --format translation --in <tls-root> \\
                           --out <out> --text-id KR1h0004

    # narrow further by target language
    python -m bkk.importer --format translation --in <tls-root> \\
                           --out <out> --text-id KR1h0004 --lang en

Concept invocation::

    # import every TEI concept XML file from a concept directory
    python -m bkk.importer concepts --in <concept-xml-dir> --out <concepts-dir>

    # equivalent explicit form
    python -m bkk.importer --format concepts --in <concept-xml-dir> --out <concepts-dir>

Consolidated bkk-core invocation::

    # run all seven bkk-core sub-importers from one tls-data root.
    # Resolves <root>/concepts/, <root>/bibliography/, <root>/guangyun/,
    # <root>/words/, <root>/core/syntactic-functions.xml,
    # <root>/core/semantic-features.xml, <root>/core/rhetorical-devices.xml
    # automatically.
    python -m bkk.importer --format core --in <tls-data-root> --out <out> --yes

Each input XML file becomes one bundle at
``<out>/translations/<file-stem>/``; the stem (e.g.
``KR1h0004-en-588d9aad``) preserves snapshot suffixes so revisions are
imported as distinct bundles. See ``bunkankun.md`` §"Translations".

The recipe-less paths derive editions, master/imglist branches, witnesses,
title, and date from the source repo itself (branch list + ``Readme.org``).
See :mod:`bkk.importer.source` for the discovery + synthesis logic and
:mod:`bkk.importer.recipe` for the schema recipes still pin.

Either format emits a BKK bundle under ``<out-root>/<text-id>/``.

Cross-source co-existence (see ``docs/cross-source-merge.md``):

- TLS owns the surface (root) edition. If a TLS bundle already exists
  at the destination, a subsequent KRP import merges in: documentary
  editions land under ``editions/<short>/``, the synthesized KRP master
  is demoted to ``editions/krp/`` (variant + witness page-break
  markers retained), and the TLS root manifest's ``editions:`` list is
  extended.
- TLS into an existing KRP bundle is rejected with a hard error. The
  operator removes the bundle and re-imports in TLS-then-KRP order.
"""

from __future__ import annotations

import argparse
import copy
import csv
import re
import shutil
import sys
from pathlib import Path

from bkk.short_refs import text_id_arg
from bkk.short_refs import text_prefix_arg
from bkk.cli_common import warn_deprecated

from .diverge import diff_trees, render_report
from .read.tls import read_tls
from .recipe import Recipe, load_recipe
from .write.bundle import (
    write_bundle, write_krp_edition, write_krp_master, write_pua_map,
)
from .write.merge import (
    extend_master_editions, inspect_existing_bundle,
    project_krp_apparatus_onto_tls,
)


class BundleConflictError(Exception):
    """Raised when an importer refuses to write because the existing bundle
    on disk was produced by an incompatible source. Caught by the bulk
    loop so other texts can continue."""


_DEFAULT_GITHUB_USER = "kanripo"
_DEFAULT_CACHE_DIR = Path.home() / ".cache" / "bkk" / "krp"


def _effective_out_root(out_root: Path, text_id: str, by_section: bool) -> Path:
    """Apply the ``--by-section`` slicing layer.

    With section slicing, each text's bundle lands at
    ``<out>/<section>/<text-id>/`` (section = ``KRnX`` prefix); without it,
    at ``<out>/<text-id>/``. The KRP and TLS write paths use this once per
    text so every downstream call (writers, divergence reports, manifest
    rebuilds, existing-bundle inspection) sees the same effective root.
    """
    if not by_section:
        return out_root
    from .source import section_prefix
    return out_root / section_prefix(text_id)


def _on_exists_skip(args) -> bool:
    """True iff the user asked us to skip existing bundles.

    Tolerant of test fixtures that synthesize a fake args object without
    setting the attribute — defaults to ``False`` (the pre-existing
    "overwrite" behavior).
    """
    return getattr(args, "on_exists", "overwrite") in ("skip", "skip-merged")


def _on_exists_skip_merged_only(args) -> bool:
    """True iff --on-exists skip-merged: skip already-merged bundles but
    still process TLS-only bundles that haven't had KRP merged yet."""
    return getattr(args, "on_exists", "overwrite") == "skip-merged"


def _on_exists_wipe_before_overwrite(args) -> bool:
    return getattr(args, "on_exists", "overwrite") == "wipe-before-overwrite"


def _wipe_existing_bundle(out_root: Path, text_id: str) -> None:
    bundle_dir = out_root / text_id
    if not bundle_dir.is_dir():
        return
    for child in bundle_dir.iterdir():
        if child.name in {".git", ".gitignore"}:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _report_skipped(bundle_dir: Path, *, kind: str, label: str) -> None:
    """One-line stderr report for a bundle that was skipped on existence."""
    print(
        f"skipping {kind} {label}: bundle already exists at {bundle_dir}",
        file=sys.stderr,
    )


def _read_kanripo_idno(text_xml: Path) -> str | None:
    """Return the value of the first ``<idno type="kanripo">`` in ``text_xml``.

    Used to resolve a canonical text id to one or more split sub-files whose
    filename stems differ from the canonical id but whose TEI header declares
    it. Returns ``None`` on parse error or when no kanripo idno is present.
    """
    try:
        from lxml import etree
    except ImportError:
        return None
    try:
        tree = etree.parse(str(text_xml), etree.XMLParser(recover=True))
    except Exception:  # noqa: BLE001
        return None
    tei_ns = "http://www.tei-c.org/ns/1.0"
    for idno in tree.iter(f"{{{tei_ns}}}idno"):
        if (idno.get("type") or "").strip().lower() == "kanripo":
            val = (idno.text or "").strip()
            if val:
                return val
    return None


def _split_subfile_glob(text_id: str) -> str | None:
    """Return a glob pattern matching letter-suffix split sub-files for
    ``text_id``, or ``None`` if the id doesn't fit the canonical shape.

    Convention (see ``docs/repair.md``): a canonical id like ``KR2b0007``
    is delivered as ``KR2b007a.xml``, ``KR2b007b.xml``, … — i.e. one
    leading zero is dropped from the trailing digit run and a lowercase
    letter is appended. Mirror that here: strip one zero and append
    ``[a-z]``.
    """
    import re
    m = re.match(r"^(.*?)(0+)(\d*)$", text_id)
    if not m or not m.group(2):
        return None
    head, zeros, tail = m.group(1), m.group(2), m.group(3)
    return f"{head}{zeros[1:]}{tail}[a-z].xml"


def _find_tls_texts(in_root: Path, text_id: str) -> list[Path]:
    """Locate the TLS XML(s) for ``text_id`` under ``<in-root>/tls-texts/data/``.

    Two-step resolution:

    1. Exact filename match (``<text-id>.xml``). The TLS repo subdivides
       texts across classification subdirs, so we glob recursively. If
       multiple exact matches exist the shallowest path wins (warning
       to stderr).
    2. Letter-suffix split sub-files. A handful of TLS texts are split
       across files whose stems carry a trailing letter (``KR2b007a.xml``,
       ``KR2b007b.xml``, …) but whose TEI header declares the same
       canonical ``<idno type="kanripo">`` (``KR2b0007``). When the exact
       match fails, glob the heuristic shape and verify candidates by
       reading their kanripo idno.

    Returns the list of matched paths (empty when nothing resolves).
    """
    base = in_root / "tls-texts" / "data"
    if not base.exists():
        return []

    exact = sorted(base.rglob(f"{text_id}.xml"),
                   key=lambda p: (len(p.parts), str(p)))
    if exact:
        if len(exact) > 1:
            paths = "\n  ".join(str(p) for p in exact)
            print(
                f"warning: multiple matches for {text_id}.xml under {base}; "
                f"using {exact[0]}\n  {paths}",
                file=sys.stderr,
            )
        return [exact[0]]

    pattern = _split_subfile_glob(text_id)
    if pattern is None:
        return []
    candidates = sorted(base.rglob(pattern))
    matches = [p for p in candidates if _read_kanripo_idno(p) == text_id]
    return matches


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bkk.importer")
    p.add_argument("--format", choices=["tls", "krp", "cbeta", "translation", "core", "concepts", "bibliography", "graphs", "syntactic-functions", "semantic-features", "rhetorical-devices", "tax-chars", "words", "word-relations"], default=None,
                   help="source format: tls, krp, cbeta, translation, core, concepts, bibliography, graphs, syntactic-functions, semantic-features, rhetorical-devices, tax-chars, words, or word-relations "
                        "(required; or set import.format in .bkkrc). "
                        "'core' runs all bkk-core sub-importers against a single tls-data root, "
                        "resolving the conventional subdir for each.")
    p.add_argument("--recipe", type=Path, default=None,
                   help="recipe YAML pinning per-text knobs (krp); when given, "
                        "supplies --in/--out/--text-id defaults and overrides "
                        "the auto-discovery path")
    p.add_argument("--in", dest="in_root", type=Path, default=None,
                   help="source root: tls repo, or kanripo mirror "
                        "(parent of <prefix>/<text-id>/ clones)")
    p.add_argument("--out", dest="out_root", type=Path, default=None,
                   help="output directory (bundle written under "
                        "<out>/<text-id>/, or <out>/<section>/<text-id>/ "
                        "with --by-section)")
    p.add_argument("--annotations-out", dest="annotations_out", type=Path,
                   default=None,
                   help="root of the bkk-annotations archive. When given, "
                        "per-juan .ann.jsonl files are written under "
                        "<annotations-out>/<text-id>/. If omitted, the "
                        "annotation layer is skipped. (Or set "
                        "import.annotations_out in .bkkrc.)")
    p.add_argument(
        "--text-id", default=None, type=text_id_arg,
        help="single text id (e.g. KR6q0053 or shortcut 6q53)",
    )
    p.add_argument("--mapping", dest="mapping_csv", type=Path, default=None,
                   help="cbeta: CSV mapping old_id to kr_id "
                        "(default: cbeta.mapping in .bkkrc)")
    p.add_argument("--xml-element", dest="xml_elements", action="append",
                   default=None,
                   help="xml import: element name to emit as an xml-element "
                        "marker; repeatable, or set import.xml_elements "
                        "in .bkkrc")
    p.add_argument("--lang", default=None,
                   help="translation: filter to one BCP-47 language tag "
                        "(e.g. en, fr); applies only to --format translation")
    p.add_argument("--section", default=None,
                   help="deprecated; use --text-prefix. krp: import every "
                        "text under a corpus prefix (e.g. KR3a); requires "
                        "confirmation")
    p.add_argument("--text-prefix", dest="text_prefix", default=None,
                   type=text_prefix_arg,
                   help="krp: import every text under a corpus prefix "
                        "(e.g. KR3a); requires confirmation")
    p.add_argument("--exclude-section", dest="exclude_section", default=None,
                   help="deprecated; use --exclude-text-prefix. krp: skip all "
                        "texts whose id starts with this prefix (e.g. KR6); "
                        "applied after --text-prefix filtering")
    p.add_argument("--exclude-text-prefix", dest="exclude_text_prefix",
                   default=None, type=text_prefix_arg,
                   help="krp: skip all texts whose id starts with this prefix "
                        "(e.g. KR6); applied after --text-prefix filtering")
    p.add_argument("--by-section", dest="by_section", action="store_true",
                   default=False,
                   help="slice output by KR sub-section: bundles land under "
                        "<out>/<section>/<text-id>/ (e.g. KR6d/KR6d0001/) so "
                        "large corpora don't crowd a single directory; "
                        "applies to tls, krp, and cbeta formats")
    p.add_argument("--github", dest="github_user", default=None,
                   help=f"krp: github user/org to fetch from "
                        f"(default {_DEFAULT_GITHUB_USER!r} when --in is unset)")
    p.add_argument("--master-branch", default="master",
                   help="krp: branch carrying the curated master (default: master)")
    p.add_argument("--imglist-branch", default="_data",
                   help="krp: branch carrying imglist + imginfo (default: _data)")
    p.add_argument("--cache-dir", type=Path, default=_DEFAULT_CACHE_DIR,
                   help=f"krp: cache for github clones "
                        f"(default: {_DEFAULT_CACHE_DIR})")
    p.add_argument("--yes", action="store_true",
                   help="skip the bulk-import confirmation prompt")
    p.add_argument("--on-exists", dest="on_exists",
                   choices=[
                       "overwrite", "wipe-before-overwrite",
                       "skip", "skip-merged",
                   ],
                   default="overwrite",
                   help="behavior when a target bundle directory already "
                        "exists: 'overwrite' (default; pre-existing "
                        "behavior, including the KRP-into-TLS merge); "
                        "'wipe-before-overwrite' (remove existing bundle "
                        "files before writing a fresh import, preserving "
                        ".git and .gitignore); "
                        "'skip' (leave the on-disk bundle alone); "
                        "'skip-merged' (skip KRP-state bundles and "
                        "TLS bundles that already have KRP editions merged "
                        "in, but still merge into TLS-only bundles — "
                        "use this to resume an aborted bulk KRP merge run). "
                        "Import-order conflict errors are still reported; "
                        "unknown bundle state is overwritten only for "
                        "'overwrite' or removed first for "
                        "'wipe-before-overwrite'.")
    p.add_argument("--sample", type=Path, default=None,
                   help="optional sample tree to diff against; emits a "
                        "divergence-from-sample.md alongside the output")
    p.add_argument("--update-ids", dest="update_ids", action="store_true",
                   default=False,
                   help="tls: when a file's <idno type=\"kanripo\"> differs "
                        "from its filename stem, replace every occurrence of "
                        "the provisional id in the XML before importing "
                        "(default: off)")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   default=False,
                   help="tls: resolve and print the bundle names that would "
                        "be written (with --update-ids remapping applied) "
                        "without writing anything")
    return p


def run(argv: list[str] | None = None) -> int:
    from bkk.config import load_rc
    rc = load_rc()
    g = rc.get("global", {})
    imp = rc.get("import", {})
    cbeta = rc.get("cbeta", {})

    parser = build_parser()
    defaults: dict = {}
    if "in" in imp:
        defaults["in_root"] = imp["in"]
    for rc_key, dest in [
        ("out", "out_root"), ("format", "format"), ("cache_dir", "cache_dir"),
        ("github", "github_user"), ("master_branch", "master_branch"),
        ("imglist_branch", "imglist_branch"), ("lang", "lang"),
        ("on_exists", "on_exists"), ("mapping", "mapping_csv"),
        ("xml_elements", "xml_elements"),
        ("annotations_out", "annotations_out"),
    ]:
        if rc_key in imp:
            defaults[dest] = imp[rc_key]
    if "mapping" in cbeta and "mapping_csv" not in defaults:
        defaults["mapping_csv"] = cbeta["mapping"]
    if imp.get("by_section"):
        defaults["by_section"] = True
    if g.get("skip_confirm") or imp.get("skip_confirm"):
        defaults["yes"] = True
    if defaults:
        parser.set_defaults(**defaults)

    arg_list = list(sys.argv[1:] if argv is None else argv)
    if arg_list and arg_list[0] in (
        "core",
        "concepts", "bibliography", "graphs",
        "syntactic-functions", "semantic-features", "rhetorical-devices",
        "words", "word-relations",
    ):
        arg_list = ["--format", arg_list[0], *arg_list[1:]]
    args = parser.parse_args(arg_list)

    # If --in wasn't supplied by rc or CLI, derive it from the resolved format.
    if args.in_root is None and "in" not in imp and args.format is not None:
        if args.format == "krp":
            root_key = "krp_root"
            if root_key in g:
                args.in_root = g[root_key]
        elif args.format == "cbeta":
            if "root" in cbeta:
                args.in_root = cbeta["root"]
            elif "cbeta_root" in g:
                args.in_root = g["cbeta_root"]
        elif args.format in ("tls", "translation"):
            root_key = "tls_root"
            if root_key in g:
                args.in_root = g[root_key]

    if args.format is None:
        parser.error("--format is required (or set import.format in .bkkrc)")
    if args.section and args.text_prefix:
        parser.error("provide only one of --text-prefix or --section")
    if args.exclude_section and args.exclude_text_prefix:
        parser.error("provide only one of --exclude-text-prefix or --exclude-section")
    if args.section:
        warn_deprecated("--section", "--text-prefix")
        args.text_prefix = text_prefix_arg(args.section)
    if args.exclude_section:
        warn_deprecated("--exclude-section", "--exclude-text-prefix")
        args.exclude_text_prefix = text_prefix_arg(args.exclude_section)
    args.section = args.text_prefix
    args.exclude_section = args.exclude_text_prefix

    if args.format == "tls":
        return _run_tls(args)
    if args.format == "krp":
        return _run_krp(args)
    if args.format == "cbeta":
        return _run_cbeta(args)
    if args.format == "translation":
        return _run_translation(args)
    if args.format == "core":
        return _run_core(args)
    if args.format == "concepts":
        return _run_concepts(args)
    if args.format == "bibliography":
        return _run_bibliography(args)
    if args.format == "graphs":
        return _run_graphs(args)
    if args.format == "syntactic-functions":
        return _run_syntactic_functions(args)
    if args.format == "semantic-features":
        return _run_semantic_features(args)
    if args.format == "rhetorical-devices":
        return _run_rhetorical_devices(args)
    if args.format == "tax-chars":
        return _run_tax_chars(args)
    if args.format == "words":
        return _run_words(args)
    if args.format == "word-relations":
        return _run_word_relations(args)
    print(f"error: unknown format {args.format!r}", file=sys.stderr)
    return 2


def _run_tls(args) -> int:
    """Dispatch the TLS path.

    Two shapes:

    1. ``--text-id`` given → single text, resolved via :func:`_find_tls_text`.
    2. No ``--text-id`` → bulk: walk ``<in>/tls-texts/data/`` for every
       ``<id>.xml`` and import each. Prompts for confirmation unless
       ``--yes`` is set.
    """
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format tls",
              file=sys.stderr)
        return 2

    pairs = _resolve_tls_targets(args)
    if not pairs:
        print("error: no texts found to import", file=sys.stderr)
        return 2

    if getattr(args, "dry_run", False):
        return _dry_run_tls(args, pairs)

    # --on-exists skip: drop any text whose TLS bundle already exists on
    # disk before we prompt, so the bulk-confirm prompt only lists the
    # texts that will actually be (re)written. KRP/unknown states are
    # *not* filtered here — those still produce hard errors per-text.
    if _on_exists_skip(args) and args.text_id is None:
        pairs = _skip_filter_tls_pairs(args, pairs)
        if not pairs:
            print("nothing to import: all discovered texts already exist.",
                  file=sys.stderr)
            return 0

    # Bulk-mode confirmation: only when discovery (no --text-id) returned
    # multiple texts. A single --text-id that resolved to multiple split
    # sub-files is one logical text — no prompt.
    if args.text_id is None and len(pairs) > 1 and not args.yes:
        if not _confirm_bulk(pairs):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    canonical_ids: set[str] = set()
    for text_id, text_xml in pairs:
        try:
            canonical = _import_one_tls(
                args, text_id, text_xml,
                sample=args.sample if len(pairs) == 1 else None,
            )
            if canonical:
                canonical_ids.add(canonical)
        except Exception as exc:  # noqa: BLE001 — surface per-text failure, keep going
            print(f"error importing {text_id}: {exc}", file=sys.stderr)
            rc = 1

    # When --text-id resolved to multiple split sub-files, write_bundle
    # has overwritten the bundle's manifest on each call, leaving only
    # the last sub-file's juans listed. Rebuild it once so the manifest
    # reflects every imported part.
    if args.text_id is not None and len(pairs) > 1:
        from bkk.repair.manifest import rebuild_manifests
        for cid in sorted(canonical_ids):
            try:
                effective_out = _effective_out_root(
                    args.out_root, cid, args.by_section,
                )
                rebuild_manifests(effective_out / cid)
                print(
                    f"rebuilt manifest for {cid} "
                    f"(canonical id split across {len(pairs)} sub-files)"
                )
            except Exception as exc:  # noqa: BLE001
                print(f"error rebuilding manifest for {cid}: {exc}",
                      file=sys.stderr)
                rc = 1

    # Tail-end pass: emit rdl spans whose targets are legacy uuid-… ids to a
    # global orphan archive, and print a one-line stats summary. Bulk-only:
    # the orphan file is a property of rdl.xml, not of any single text.
    if args.text_id is None:
        _emit_rdl_orphans_and_stats(args)

    return rc


def _emit_rdl_orphans_and_stats(args) -> None:
    rdl_xml = args.in_root / "tls-data" / "notes" / "rdl" / "rdl.xml"
    if not rdl_xml.exists():
        return
    from .read.rdl import (
        rdl_import_stats, read_rdl_orphan_annotations,
    )
    from .write.annotations import write_rdl_orphan_annotations

    annotations_root = getattr(args, "annotations_out", None)
    if annotations_root is not None:
        orphans = read_rdl_orphan_annotations(rdl_xml)
        out = write_rdl_orphan_annotations(
            orphans, annotations_root=annotations_root,
        )
        if out is not None:
            print(f"wrote {len(orphans)} orphan rdl annotation(s) to {out}",
                  file=sys.stderr)

    stats = rdl_import_stats(rdl_xml)
    if stats:
        print(
            "rdl summary: "
            f"total={stats.get('total', 0)} "
            f"resolved={stats.get('resolved', 0)} "
            f"orphan={stats.get('orphan', 0)} "
            f"undefined={stats.get('undefined', 0)} "
            f"no_target={stats.get('no_target', 0)} "
            f"no_srcline={stats.get('no_srcline', 0)} "
            f"bad_marker={stats.get('bad_marker', 0)}",
            file=sys.stderr,
        )


def _resolve_tls_targets(args) -> list[tuple[str, Path]]:
    """Map TLS CLI flags → ``[(text_id, text_xml), ...]`` to import.

    With ``--text-id``: returns the matching XML(s). Single-element list
    in the common case; multi-element when the canonical id is split
    across letter-suffix sub-files (each sub-file is imported by its own
    filename stem — ``read_tls`` then keys the resulting Bundle by the
    kanripo idno, so all parts collapse into one bundle directory).
    Without ``--text-id``: enumerate every ``<id>.xml`` under
    ``<in>/tls-texts/data/``; skip with a warning any id we can't resolve.
    """
    from . import source

    if args.text_id is not None:
        matches = _find_tls_texts(args.in_root, args.text_id)
        if not matches:
            print(
                f"error: {args.text_id}.xml not found anywhere under "
                f"{args.in_root / 'tls-texts' / 'data'} "
                f"(also searched for split sub-files declaring "
                f"<idno type=\"kanripo\">{args.text_id}</idno>)",
                file=sys.stderr,
            )
            return []
        if len(matches) > 1:
            print(
                f"{args.text_id}: split across {len(matches)} sub-files; "
                f"importing all and rebuilding manifest",
                file=sys.stderr,
            )
        return [(p.stem, p) for p in matches]

    pairs: list[tuple[str, Path]] = []
    for tid in source.list_local_tls_text_ids(args.in_root):
        matches = _find_tls_texts(args.in_root, tid)
        if not matches:
            print(f"warning: skipping {tid}: xml not resolvable",
                  file=sys.stderr)
            continue
        pairs.append((tid, matches[0]))
    return pairs


def _dry_run_tls(args, pairs: list[tuple[str, Path]]) -> int:
    """Print the bundle names that would be written, without writing anything."""
    update_ids = getattr(args, "update_ids", False)
    for text_id, text_xml in pairs:
        canonical_id, effective_xml = _prepare_tls_xml(
            text_xml, text_id, update_ids=update_ids,
        )
        if effective_xml is not text_xml:
            effective_xml.unlink(missing_ok=True)
        if canonical_id != text_id:
            print(f"{text_id} → {canonical_id}")
        else:
            print(canonical_id)
    return 0


def _skip_filter_tls_pairs(
    args, pairs: list[tuple[str, Path]],
) -> list[tuple[str, Path]]:
    """Drop pairs whose target TLS bundle already exists on disk.

    KRP-shaped and unknown-shaped existing bundles are *not* filtered —
    those produce hard errors at write time and should remain visible to
    the user, even under ``--on-exists skip``.
    """
    kept: list[tuple[str, Path]] = []
    skipped = 0
    for tid, text_xml in pairs:
        effective_out = _effective_out_root(
            args.out_root, tid, args.by_section,
        )
        existing = inspect_existing_bundle(effective_out, tid)
        if existing.state == "tls":
            bundle_dir = (
                existing.manifest_path.parent if existing.manifest_path
                else effective_out / tid
            )
            _report_skipped(bundle_dir, kind="tls", label=tid)
            skipped += 1
            continue
        kept.append((tid, text_xml))
    if skipped:
        print(
            f"skipped {skipped} text(s) (already imported)",
            file=sys.stderr,
        )
    return kept


def _rewrite_ids(path: Path, old_id: str, new_id: str) -> Path:
    """Write a temp file with every occurrence of ``old_id`` replaced by
    ``new_id``. Returns the temp path; caller must delete it when done."""
    import os
    import tempfile

    content = path.read_text(encoding="utf-8", errors="replace")
    fd, tmp_str = tempfile.mkstemp(suffix=path.suffix)
    try:
        os.close(fd)
        tmp_path = Path(tmp_str)
        tmp_path.write_text(content.replace(old_id, new_id), encoding="utf-8")
    except Exception:
        os.unlink(tmp_str)
        raise
    return tmp_path


def _prepare_tls_xml(
    text_xml: Path, text_id: str, *, update_ids: bool,
) -> tuple[str, Path]:
    """Return ``(canonical_id, effective_xml_path)`` for import.

    When ``update_ids`` is True and the file's ``<idno type="kanripo">``
    differs from ``text_id``, returns the canonical id and a rewritten temp
    file. The caller must delete the temp file when done (it differs from
    ``text_xml`` iff a rename happened).

    When no renaming is needed, returns ``(text_id, text_xml)`` unchanged.
    """
    kanripo_id = _read_kanripo_idno(text_xml)
    if not kanripo_id or kanripo_id == text_id or not update_ids:
        return text_id, text_xml

    print(
        f"note: {text_id}: replacing provisional id with {kanripo_id} "
        f"before import",
        file=sys.stderr,
    )
    return kanripo_id, _rewrite_ids(text_xml, text_id, kanripo_id)


def _import_one_tls(args, text_id: str, text_xml: Path,
                    *, sample: Path | None) -> str:
    """Run read+write for one TLS text. Returns the canonical text id
    (from the file's ``<idno type="kanripo">``) under which the bundle
    was written — same as ``text_id`` for normal texts, but the parent
    canonical id for letter-suffix split sub-files."""
    # Annotation files are looked up by the provisional id (the filename stem).
    swl_xml = args.in_root / "tls-data" / "notes" / "swl" / f"{text_id}-ann.xml"
    doc_xml = args.in_root / "tls-data" / "notes" / "doc" / f"{text_id}-ann.xml"
    rdl_xml = args.in_root / "tls-data" / "notes" / "rdl" / "rdl.xml"

    update_ids = getattr(args, "update_ids", False)
    canonical_id, effective_xml = _prepare_tls_xml(
        text_xml, text_id, update_ids=update_ids,
    )
    # When renaming, patch annotation files too: their <seg xml:id="...">
    # attributes carry the provisional id and must match the rewritten body
    # markers for annotations to be linked correctly.
    renamed = effective_xml is not text_xml
    effective_swl = (
        _rewrite_ids(swl_xml, text_id, canonical_id)
        if renamed and swl_xml.exists() else swl_xml
    )
    effective_doc = (
        _rewrite_ids(doc_xml, text_id, canonical_id)
        if renamed and doc_xml.exists() else doc_xml
    )
    try:
        bundle = read_tls(
            effective_xml, effective_swl, effective_doc, canonical_id,
            source_xml=text_xml if renamed else None,
            source_swl=swl_xml if renamed and effective_swl is not swl_xml else None,
            source_doc=doc_xml if renamed and effective_doc is not doc_xml else None,
            xml_elements=getattr(args, "xml_elements", None),
            rdl_ann=rdl_xml,
        )
    finally:
        if renamed:
            effective_xml.unlink(missing_ok=True)
            if effective_swl is not swl_xml:
                effective_swl.unlink(missing_ok=True)
            if effective_doc is not doc_xml:
                effective_doc.unlink(missing_ok=True)

    # Use the canonical id from the bundle (split sub-files collapse onto
    # the parent id) so all parts of one logical text share one section
    # bucket even when the per-file ``text_id`` differs from the canonical.
    effective_out = _effective_out_root(
        args.out_root, bundle.text_id, args.by_section,
    )
    existing = inspect_existing_bundle(effective_out, bundle.text_id)
    if existing.state == "krp":
        bundle_dir = existing.manifest_path.parent
        raise BundleConflictError(
            f"{bundle.text_id}: a KRP-sourced bundle already exists at "
            f"{bundle_dir}. TLS imports must precede KRP. "
            f"Remedy: remove {bundle_dir} and re-import TLS first, "
            f"then KRP."
        )
    if existing.state == "unknown":
        bundle_dir = existing.manifest_path.parent
        raise BundleConflictError(
            f"{bundle.text_id}: a bundle already exists at {bundle_dir} but its "
            f"source can't be classified. Inspect manually or run "
            f"`bkk repair manifest {bundle_dir}` and retry."
        )

    # --on-exists skip: leave a pre-existing TLS bundle untouched. The
    # pre-filter in `_run_tls` already drops these from bulk runs; this
    # guard catches the single-text path (and any caller of
    # `_import_one_tls` directly).
    if existing.state == "tls" and _on_exists_skip(args):
        bundle_dir = (
            existing.manifest_path.parent if existing.manifest_path
            else effective_out / bundle.text_id
        )
        _report_skipped(bundle_dir, kind="tls", label=bundle.text_id)
        return ""

    summary = write_bundle(
        bundle, effective_out,
        annotations_root=getattr(args, "annotations_out", None),
    )
    print(
        f"wrote {len(summary['juans'])} juan(s) for {summary['text_id']} "
        f"under {summary['out_root']}"
    )

    if sample is not None:
        _emit_divergence(sample, Path(summary["out_root"]), effective_out)
    return bundle.text_id


# ---------- CBETA direct ----------------------------------------------------


def _run_cbeta(args) -> int:
    """Dispatch the direct CBETA path.

    The selector is CBETA's ``old_id`` from ``KRtoCBETA-mapping.csv``; the
    output bundle is written under the mapped ``kr_id``. The reader is the
    same CBETA-aware TEI parser used by the TLS path, but source resolution
    comes straight from a CBETA XML tree.
    """
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format cbeta",
              file=sys.stderr)
        return 2
    if args.mapping_csv is None:
        print("error: --mapping is required for --format cbeta "
              "(or set cbeta.mapping in .bkkrc)", file=sys.stderr)
        return 2

    try:
        rows = _load_cbeta_mapping(args.mapping_csv)
        pairs = _resolve_cbeta_targets(args, rows)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not pairs:
        print("error: no texts found to import", file=sys.stderr)
        return 2

    if _on_exists_skip(args) and args.text_id is None:
        pairs = _skip_filter_cbeta_pairs(args, pairs)
        if not pairs:
            print("nothing to import: all discovered texts already exist.",
                  file=sys.stderr)
            return 0

    if len(pairs) > 1 and not args.yes:
        if not _confirm_bulk([(row["kr_id"], path) for row, path in pairs]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    targets: dict[str, list[tuple[dict[str, str], Path]]] = {}
    for row, text_xml in pairs:
        targets.setdefault(row["kr_id"], []).append((row, text_xml))
    for kr_id, sources in targets.items():
        try:
            _import_one_cbeta(
                args, sources,
                sample=args.sample if len(pairs) == 1 else None,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {kr_id}: {exc}", file=sys.stderr)
            rc = 1
    return rc


def _load_cbeta_mapping(mapping_csv: Path) -> list[dict[str, str]]:
    if not mapping_csv.is_file():
        raise FileNotFoundError(f"mapping CSV not found: {mapping_csv}")
    rows: list[dict[str, str]] = []
    with mapping_csv.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        required = {"kr_id", "old_id"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"{mapping_csv}: missing required column(s) "
                f"{sorted(missing)!r}"
            )
        for raw in reader:
            row = {k: (v or "").strip() for k, v in raw.items()}
            kr_id = row.get("kr_id", "")
            old_id = row.get("old_id", "")
            if not kr_id or kr_id.startswith("#") or not old_id:
                continue
            rows.append(row)
    return rows


def _resolve_cbeta_targets(
    args, rows: list[dict[str, str]],
) -> list[tuple[dict[str, str], Path]]:
    if args.text_id is not None:
        needle = args.text_id.strip()
        matches = [
            r for r in rows
            if r.get("old_id") == needle or r.get("kr_id") == needle
        ]
        if not matches:
            raise ValueError(
                f"{needle!r} not found as old_id or kr_id in "
                f"{args.mapping_csv}"
            )
        if len(matches) > 1:
            raise ValueError(
                f"{needle!r} maps to multiple rows in {args.mapping_csv}"
            )
        row = matches[0]
        return [
            ({**row, "old_id": p.stem}, p)
            for p in _find_cbeta_texts(args.in_root, row["old_id"])
        ]

    selected = rows
    if args.section:
        selected = [
            r for r in rows
            if r.get("kr_id", "").startswith(args.section)
            or r.get("kr_subsection") == args.section
        ]

    pairs: list[tuple[dict[str, str], Path]] = []
    for row in selected:
        try:
            for p in _find_cbeta_texts(args.in_root, row["old_id"]):
                pairs.append(({**row, "old_id": p.stem}, p))
        except FileNotFoundError as exc:
            print(f"warning: skipping {row['old_id']}: {exc}",
                  file=sys.stderr)
    return pairs


def _cbeta_collection(old_id: str) -> str:
    m = re.match(r"^([A-Za-z]+)", old_id)
    return m.group(1) if m else old_id[:1]


def _cbeta_volume(old_id: str) -> str:
    m = re.match(r"^([A-Za-z]+\d+)", old_id)
    return m.group(1) if m else old_id


def _find_cbeta_texts(in_root: Path, old_id: str) -> list[Path]:
    """Return all CBETA XML files that belong to ``old_id``.

    When ``old_id`` already ends in a letter (e.g. ``T08n0236a``) the text is
    a separate KR entry and only the exact file is returned.  Otherwise the
    collection directory is globbed for every volume-file with the same text
    number — covering both letter-suffix multi-part texts (T05n0220a …
    T07n0220o) and plain cross-volume companions (X81n1571 + X82n1571).
    Falls back to :func:`_find_cbeta_text` if the glob yields nothing.
    """
    if re.search(r"[a-z]$", old_id):
        return [_find_cbeta_text(in_root, old_id)]

    collection = _cbeta_collection(old_id)
    m = re.match(r"^[A-Za-z]+\d+n(\d+)$", old_id)
    if not m:
        return [_find_cbeta_text(in_root, old_id)]
    number = m.group(1)

    coll_roots = [
        in_root / collection,
        in_root / "xml" / collection,
        in_root / "CBETA_XML" / collection,
    ]
    # Stop at the first layout root that contains results, mirroring the
    # priority order of _find_cbeta_text() so we don't mix paths from
    # different root layouts (e.g. B/B10/ and xml/B/B10/).
    paths: set[Path] = set()
    for cr in coll_roots:
        if not cr.is_dir():
            continue
        paths.update(cr.glob(f"*/{collection}*n{number}.xml"))
        paths.update(cr.glob(f"*/{collection}*n{number}[a-z].xml"))
        if paths:
            break

    if not paths:
        return [_find_cbeta_text(in_root, old_id)]

    def _sort_key(p: Path) -> tuple:
        stem = p.stem
        lm = re.search(r"[a-z]+$", stem)
        return (1, lm.group()) if lm else (0, stem)

    return sorted(paths, key=_sort_key)


def _find_cbeta_text(in_root: Path, old_id: str) -> Path:
    """Derive the common CBETA XML path for ``old_id``.

    CBETA trees conventionally group files by collection letter:
    ``<root>/<collection>/<volume>/<old_id>.xml`` (for example
    ``xml-p5/B/B10/B10n0049.xml``). We check that derived path first, then
    common wrapper directories, older collection-only layouts, and finally a
    recursive fallback.
    """
    collection = _cbeta_collection(old_id)
    volume = _cbeta_volume(old_id)
    filename = f"{old_id}.xml"
    candidates = [
        in_root / collection / volume / filename,
        in_root / "xml" / collection / volume / filename,
        in_root / "CBETA_XML" / collection / volume / filename,
        in_root / collection / filename,
        in_root / "xml" / collection / filename,
        in_root / "CBETA_XML" / collection / filename,
        in_root / filename,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand

    matches = sorted(
        in_root.rglob(filename),
        key=lambda p: (len(p.parts), str(p)),
    )
    if not matches:
        raise FileNotFoundError(
            f"{filename} not found under {in_root} "
            f"(derived path {collection}/{volume}/{filename})"
        )
    if len(matches) > 1:
        paths = "\n  ".join(str(p) for p in matches)
        print(
            f"warning: multiple matches for {filename} under {in_root}; "
            f"using {matches[0]}\n  {paths}",
            file=sys.stderr,
        )
    return matches[0]


def _skip_filter_cbeta_pairs(
    args, pairs: list[tuple[dict[str, str], Path]],
) -> list[tuple[dict[str, str], Path]]:
    kept: list[tuple[dict[str, str], Path]] = []
    skipped = 0
    for row, text_xml in pairs:
        kr_id = row["kr_id"]
        effective_out = _effective_out_root(
            args.out_root, kr_id, args.by_section,
        )
        existing = inspect_existing_bundle(effective_out, kr_id)
        if existing.state == "tls":
            bundle_dir = (
                existing.manifest_path.parent if existing.manifest_path
                else effective_out / kr_id
            )
            _report_skipped(bundle_dir, kind="cbeta", label=row["old_id"])
            skipped += 1
            continue
        kept.append((row, text_xml))
    if skipped:
        print(
            f"skipped {skipped} text(s) (already imported)",
            file=sys.stderr,
        )
    return kept


def _import_one_cbeta(
    args, sources: list[tuple[dict[str, str], Path]], *,
    sample: Path | None,
) -> str:
    row, text_xml = sources[0]
    kr_id = row["kr_id"]
    old_id = row["old_id"]

    from .read.cbeta import read_cbeta

    bundle = read_cbeta(
        text_xml, row, xml_elements=getattr(args, "xml_elements", None),
    )
    if len(sources) > 1:
        editions = {entry["short"]: entry for entry in bundle.metadata.get("editions", [])}
        companions = []
        for companion_row, companion_path in sources[1:]:
            companion = read_cbeta(
                companion_path, companion_row,
                xml_elements=getattr(args, "xml_elements", None),
            )
            if companion.edition_short != bundle.edition_short:
                raise ValueError(f"{companion_path.name}: inconsistent CBETA base edition")
            for juan in companion.juans:
                if bundle.juans:
                    juan.seq = max(juan.seq, bundle.juans[-1].seq + 1)
                bundle.juans.append(juan)
            for entry in companion.metadata.get("editions", []):
                editions.setdefault(entry["short"], entry)
            companions.append(companion.source_info)
        if editions:
            bundle.metadata["editions"] = list(editions.values())
            bundle.witnesses = list(editions)
        bundle.source_info["companion_volumes"] = companions

    effective_out = _effective_out_root(args.out_root, kr_id, args.by_section)
    existing = inspect_existing_bundle(effective_out, kr_id)
    if (
        _on_exists_wipe_before_overwrite(args)
        and existing.state != "empty"
    ):
        _wipe_existing_bundle(effective_out, kr_id)
        existing = inspect_existing_bundle(effective_out, kr_id)
    if existing.state == "krp":
        bundle_dir = existing.manifest_path.parent
        raise BundleConflictError(
            f"{kr_id}: a KRP-sourced bundle already exists at "
            f"{bundle_dir}. CBETA imports must precede KRP. "
            f"Remedy: remove {bundle_dir} and re-import CBETA first, "
            f"then KRP."
        )
    if (
        existing.state == "unknown"
        and getattr(args, "on_exists", "overwrite") != "overwrite"
    ):
        bundle_dir = existing.manifest_path.parent
        raise BundleConflictError(
            f"{kr_id}: a bundle already exists at {bundle_dir} but its "
            f"source can't be classified. Inspect manually or run "
            f"`bkk repair manifest {bundle_dir}` and retry."
        )
    if existing.state == "tls" and _on_exists_skip(args):
        bundle_dir = (
            existing.manifest_path.parent if existing.manifest_path
            else effective_out / kr_id
        )
        _report_skipped(bundle_dir, kind="cbeta", label=old_id)
        return ""

    summary = write_bundle(
        bundle, effective_out,
        annotations_root=getattr(args, "annotations_out", None),
    )
    print(
        f"wrote {len(summary['juans'])} juan(s) for {summary['text_id']} "
        f"from CBETA {old_id} under {summary['out_root']}"
    )

    if sample is not None:
        _emit_divergence(sample, Path(summary["out_root"]), effective_out)
    return kr_id


# ---------- KRP --------------------------------------------------------------


def _run_krp(args) -> int:
    """Dispatch the KRP path.

    Three shapes:

    1. ``--recipe`` given → legacy: load the recipe verbatim and run it.
       Preserves every existing test fixture.
    2. ``--text-id`` given → single text. Source comes from ``--in`` if set,
       otherwise github.com/<--github|kanripo>/<id>.
    3. No ``--text-id`` → bulk. ``--section`` narrows to one corpus prefix;
       omitting both walks the whole source. Both bulk modes prompt for
       confirmation unless ``--yes`` is set.
    """
    if args.recipe is not None:
        return _run_krp_recipe(args)

    if args.out_root is None:
        print("error: --out is required for --format krp (without --recipe)",
              file=sys.stderr)
        return 2
    if args.text_id is not None and args.section is not None:
        print("error: --text-id and --text-prefix are mutually exclusive",
              file=sys.stderr)
        return 2
    if args.in_root is not None and args.github_user is not None:
        print("error: --in and --github are mutually exclusive",
              file=sys.stderr)
        return 2

    # Resolve the (text_id, repo_path) pairs to import.
    try:
        pairs = _resolve_targets(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not pairs:
        print("error: no texts found to import", file=sys.stderr)
        return 2

    if _on_exists_skip(args) and args.text_id is None:
        pairs = _skip_filter_krp_pairs(args, pairs)
        if not pairs:
            print("nothing to import: all discovered texts already exist.",
                  file=sys.stderr)
            return 0

    if len(pairs) > 1 and not args.yes:
        if not _confirm_bulk(pairs):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    for text_id, repo_path in pairs:
        try:
            recipe = _synthesize(args, text_id, repo_path)
            effective_out = _effective_out_root(
                args.out_root, text_id, args.by_section,
            )
            _import_one(
                recipe, effective_out,
                args.sample if len(pairs) == 1 else None,
                on_exists=getattr(args, "on_exists", "overwrite"),
            )
        except Exception as exc:  # noqa: BLE001 — surface per-text failure, keep going
            print(f"error importing {text_id}: {exc}", file=sys.stderr)
            rc = 1
    return rc


def _run_krp_recipe(args) -> int:
    """Legacy path: --recipe is authoritative. Preserves prior behaviour."""
    recipe = load_recipe(args.recipe)
    if recipe.format != "krp":
        print(f"error: recipe at {args.recipe} declares format "
              f"{recipe.format!r}, expected krp", file=sys.stderr)
        return 2

    out_root = args.out_root or recipe.output_bundle
    if out_root is None:
        print("error: no output directory: pass --out or set "
              "`output.bundle` in the recipe", file=sys.stderr)
        return 2

    effective_out = _effective_out_root(
        out_root, recipe.text_id or "", args.by_section,
    )
    _import_one(
        recipe, effective_out, args.sample,
        on_exists=getattr(args, "on_exists", "overwrite"),
    )
    return 0


def _skip_filter_krp_pairs(
    args, pairs: list[tuple[str, Path]],
) -> list[tuple[str, Path]]:
    """Drop pairs whose bundle should be skipped given --on-exists.

    ``skip``: skip KRP- and TLS-state bundles.
    ``skip-merged``: skip KRP-state bundles and TLS bundles that already
    have KRP editions merged in (non-empty editions list); pass through
    TLS-only bundles so the merge can still run.

    Unknown-state bundles are *not* filtered: those produce a hard
    error in ``_import_one`` and should remain visible.
    """
    resume_mode = _on_exists_skip_merged_only(args)
    kept: list[tuple[str, Path]] = []
    skipped = 0
    for tid, repo_path in pairs:
        effective_out = _effective_out_root(
            args.out_root, tid, args.by_section,
        )
        existing = inspect_existing_bundle(effective_out, tid)
        if existing.state == "krp":
            should_skip = True
        elif existing.state == "tls":
            # skip-merged: only skip if KRP editions are already present
            should_skip = not resume_mode or bool(existing.editions)
        else:
            should_skip = False
        if should_skip:
            bundle_dir = (
                existing.manifest_path.parent if existing.manifest_path
                else effective_out / tid
            )
            _report_skipped(bundle_dir, kind=existing.state, label=tid)
            skipped += 1
            continue
        kept.append((tid, repo_path))
    if skipped:
        print(
            f"skipped {skipped} text(s) (already imported)",
            file=sys.stderr,
        )
    return kept


def _resolve_targets(args) -> list[tuple[str, Path]]:
    """Map CLI flags → ``[(text_id, repo_path), ...]`` to import.

    Resolution rules match the docstring on :func:`_run_krp`. Local sources
    are walked from ``--in``; github sources land in ``--cache-dir``.
    """
    # Lazy import: keeps the CLI startup snappy and lets the tls path run
    # without `requests` installed.
    from . import source

    use_github = args.in_root is None
    github_user = args.github_user or (_DEFAULT_GITHUB_USER if use_github else None)

    if args.text_id:
        if use_github:
            repo = source.resolve_github_repo(
                github_user, args.text_id, args.cache_dir,
            )
        else:
            repo = source.resolve_local_repo(args.in_root, args.text_id)
        return [(args.text_id, repo)]

    # Bulk: list ids first, then resolve each.
    if use_github:
        ids = source.list_github_text_ids(github_user, args.section)
    else:
        ids = source.list_local_text_ids(args.in_root, args.section)

    if args.exclude_section:
        ids = [tid for tid in ids if not tid.startswith(args.exclude_section)]

    pairs: list[tuple[str, Path]] = []
    for tid in ids:
        if use_github:
            repo = source.resolve_github_repo(github_user, tid, args.cache_dir)
        else:
            repo = source.resolve_local_repo(args.in_root, tid)
        pairs.append((tid, repo))
    return pairs


def _synthesize(args, text_id: str, repo: Path) -> Recipe:
    from . import source
    return source.synthesize_recipe(
        repo, text_id,
        master_branch=args.master_branch,
        imglist_branch=args.imglist_branch,
    )


def _confirm_bulk(pairs: list[tuple[str, Path]]) -> bool:
    """Print the discovered ids and ask once. Returns True on yes."""
    print(f"about to import {len(pairs)} text(s):", file=sys.stderr)
    for tid, repo in pairs:
        print(f"  {tid}  ({repo})", file=sys.stderr)
    try:
        ans = input(f"Import {len(pairs)} texts? [y/N] ").strip().lower()
    except EOFError:
        return False
    return ans in {"y", "yes"}


def _import_one(
    recipe: Recipe, out_root: Path, sample: Path | None,
    *, on_exists: str = "overwrite",
) -> None:
    """Run read+write for one synthesized or loaded recipe.

    If a TLS-sourced bundle already exists at ``<out_root>/<text-id>/``,
    the KRP master is demoted to a regular edition under
    ``editions/krp/`` and the existing TLS surface is preserved. The
    TLS master manifest's ``editions:`` list is extended with the new
    KRP edition shorts.

    Per the plan, an ``unknown`` state at the destination is treated as
    a conflict (the user must investigate before any KRP write touches
    the directory).

    ``on_exists="skip"`` short-circuits the import when a KRP- or TLS-
    shaped bundle already exists at the destination. Unknown-state
    bundles still error.
    """
    # Lazy: keep the lxml/TLS path independent of the krp reader.
    from .read.krp import read_krp

    text_id = recipe.text_id or ""
    existing = inspect_existing_bundle(out_root, text_id) if text_id else None
    if existing is not None and existing.state == "unknown":
        bundle_dir = existing.manifest_path.parent
        raise BundleConflictError(
            f"{text_id}: a bundle already exists at {bundle_dir} but its "
            f"source can't be classified. Inspect manually or run "
            f"`bkk repair manifest {bundle_dir}` and retry."
        )
    if existing is not None and on_exists in ("skip", "skip-merged"):
        e = existing
        skip = (
            e.state == "krp"
            or (e.state == "tls" and (on_exists == "skip" or bool(e.editions)))
        )
        if skip:
            bundle_dir = (
                e.manifest_path.parent if e.manifest_path
                else out_root / text_id
            )
            _report_skipped(bundle_dir, kind=e.state, label=text_id)
            return
    merge_into_tls = bool(existing and existing.state == "tls")

    documentary, master = read_krp(recipe)

    protected: set[str] = (
        existing.tls_owned_editions if merge_into_tls else set()
    )
    if merge_into_tls:
        # Defensive: don't let a documentary edition collide with the
        # demoted KRP master's ``krp`` short.
        for bundle in documentary:
            if bundle.edition_short == "krp":
                raise BundleConflictError(
                    f"{text_id}: KRP recipe declares a documentary edition "
                    f"with short 'krp', which would collide with the "
                    f"demoted KRP master in merge mode. Rename the witness."
                )

    new_edition_entries: list[dict] = []

    for bundle in documentary:
        if bundle.edition_short in protected:
            print(
                f"skipping KRP edition {bundle.edition_short} for "
                f"{bundle.text_id}: short already owned by the TLS surface "
                f"under editions/{bundle.edition_short}/",
                file=sys.stderr,
            )
            continue
        s = write_krp_edition(bundle, out_root)
        print(
            f"wrote {len(s['juans'])} juan(s) for {s['text_id']} "
            f"edition {s['edition']} under {s['out_root']}"
        )
        entry: dict = {"short": bundle.edition_short}
        label = bundle.metadata.get("edition_label")
        if label:
            entry["label"] = label
        new_edition_entries.append(entry)

    if master is not None:
        if merge_into_tls:
            # Demote: write the synthesized master as a regular edition
            # under ``editions/krp/``, preserving variant + witness
            # page-break markers. PUA-map still belongs at the bundle root.
            if master.edition_short in protected:
                raise BundleConflictError(
                    f"{text_id}: TLS surface already owns "
                    f"editions/{master.edition_short}/, but the demoted "
                    f"KRP master would land there. Resolve manually."
                )
            s = write_krp_edition(master, out_root)
            pua_filename = write_pua_map(master, out_root)
            print(
                f"wrote {len(s['juans'])} juan(s) for {s['text_id']} "
                f"krp-master demoted to edition {s['edition']} under "
                f"{s['out_root']}"
                + (f" (+ {pua_filename})" if pua_filename else "")
            )
            new_edition_entries.append({"short": master.edition_short})
        else:
            s = write_krp_master(master, out_root)
            print(
                f"wrote {len(s['juans'])} juan(s) for {s['text_id']} "
                f"master under {s['out_root']}"
                + (f" (+ {s['pua_map']})" if "pua_map" in s else "")
            )

    if merge_into_tls and new_edition_entries:
        final = extend_master_editions(
            existing.manifest_path, new_edition_entries,
        )
        print(
            f"updated {existing.manifest_path.name}: editions list now "
            f"{[e.get('short') for e in final if isinstance(e, dict)]}"
        )

        # Project KRP master's apparatus (variants + witness page-breaks)
        # onto the TLS surface so the reading text carries the union of
        # every edition's apparatus, not just the TLS-side punctuation.
        # The TLS surface keeps a single TLS-owned documentary edition;
        # use its short to preserve the existing canonical_identifier.
        surface_short = (
            next(iter(existing.tls_owned_editions))
            if existing.tls_owned_editions else "bkk"
        )
        proj = project_krp_apparatus_onto_tls(
            out_root, text_id, surface_short, master, documentary,
        )
        print(
            f"projected onto {text_id} surface: "
            f"{proj['variants_added']} variants, "
            f"{proj['page_breaks_added']} witness page-breaks"
        )

    if sample is not None and text_id:
        ours_root = out_root / text_id
        _emit_divergence(sample, ours_root, out_root)


# ---------- Translation ----------------------------------------------------


# Filename grammar: <text-id>-<lang>[-<tail>]
#   text-id: uppercase-letter prefix + alphanumerics (KR1h0004, CH7x2024,
#            T48n2016, EX1a0001, B…). Lazy so the first '-' boundary wins.
#   lang:    2-3 lowercase letters (en, fr, ja, com, ogr, …). Real-world
#            TLS filenames carry no BCP-47 region/variant subtag here; any
#            extra dash-separated token (variant like 'ku', translator
#            code like 'ge'/'ds'/'oa', revision hash) lands in <tail>.
#   tail:    optional free-form suffix preserved verbatim in the bundle id.
_TRANSLATION_STEM_RE = re.compile(
    r"^(?P<text>[A-Z][A-Za-z0-9]+?)-"
    r"(?P<lang>[a-z]{2,3})"
    r"(?:-(?P<tail>.+))?$"
)


def _run_translation(args) -> int:
    """Dispatch the translation path.

    Walks ``<in>/tls-data/translations/`` for ``<text-id>-<lang>[-<rev>].xml``
    files and imports each as its own bundle under
    ``<out>/translations/<file-stem>/``. ``--text-id`` and ``--lang``
    narrow the discovery set; both are optional.
    """
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format translation",
              file=sys.stderr)
        return 2

    paths = _resolve_translation_targets(args)
    if not paths:
        print("error: no translation files found to import", file=sys.stderr)
        return 2

    # --on-exists skip: filename match already gives us text-id, lang and
    # the bundle id (== stem), so we can compute the expected output
    # directory without parsing the XML.
    if _on_exists_skip(args):
        paths = _skip_filter_translation_paths(args, paths)
        if not paths:
            print(
                "nothing to import: all discovered bundles already exist.",
                file=sys.stderr,
            )
            return 0

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    for xml_path in paths:
        try:
            _import_one_translation(args, xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1
    return rc


def _skip_filter_translation_paths(
    args, paths: list[Path],
) -> list[Path]:
    """Drop translation files whose bundle dir already exists on disk."""
    from .write.translation import translation_bundle_dir

    kept: list[Path] = []
    skipped = 0
    for xml_path in paths:
        spec = _prepare_translation_xml(args, xml_path, materialize=False)
        try:
            bundle_dir = translation_bundle_dir(
                args.out_root,
                source_text_id=spec.source_text_id,
                language=spec.language,
                bundle_id=spec.bundle_id,
                by_section=args.by_section,
            )
        finally:
            spec.cleanup()
        if bundle_dir.exists():
            _report_skipped(
                bundle_dir, kind="translation", label=xml_path.stem,
            )
            skipped += 1
            continue
        kept.append(xml_path)
    if skipped:
        print(
            f"skipped {skipped} bundle(s) (already imported)",
            file=sys.stderr,
        )
    return kept


def _resolve_translation_targets(args) -> list[Path]:
    """Map translation CLI flags → list of XML paths to import."""
    base = args.in_root / "tls-data" / "translations"
    if not base.exists():
        print(
            f"error: {base} does not exist "
            f"(expected <in>/tls-data/translations/)",
            file=sys.stderr,
        )
        return []

    lang_filter = (args.lang or "").strip() or None
    text_filter = (args.text_id or "").strip() or None

    matches: list[Path] = []
    for path in sorted(base.rglob("*.xml")):
        m = _TRANSLATION_STEM_RE.match(path.stem)
        if not m:
            continue
        if lang_filter and m.group("lang") != lang_filter:
            continue
        if text_filter and m.group("text") != text_filter:
            if not getattr(args, "update_ids", False):
                continue
            canonical = _translation_canonical_source_id(args, path, m)
            if canonical != text_filter:
                continue
        matches.append(path)
    return matches


class _PreparedTranslation:
    def __init__(
        self,
        *,
        xml_path: Path,
        source_text_id: str,
        language: str | None,
        bundle_id: str,
        rewritten: bool = False,
    ) -> None:
        self.xml_path = xml_path
        self.source_text_id = source_text_id
        self.language = language
        self.bundle_id = bundle_id
        self.rewritten = rewritten

    def cleanup(self) -> None:
        if self.rewritten:
            self.xml_path.unlink(missing_ok=True)


def _read_translation_source_corresp(xml_path: Path) -> str | None:
    """Return the first ``sourceDesc//bibl/@corresp`` target, if present."""
    try:
        from lxml import etree
    except ImportError:
        return None
    try:
        tree = etree.parse(str(xml_path), etree.XMLParser(recover=True))
    except Exception:  # noqa: BLE001
        return None
    tei_ns = "http://www.tei-c.org/ns/1.0"
    for bibl in tree.iter(f"{{{tei_ns}}}bibl"):
        corresp = (bibl.get("corresp") or "").strip()
        if corresp.startswith("#") and len(corresp) > 1:
            return corresp[1:]
    return None


def _translation_canonical_source_id(args, xml_path: Path, m) -> str:
    """Resolve the canonical source id for a translation file.

    ``--update-ids`` exists for TLS split files whose filename carries a
    provisional id (for example ``KR2b007a``) while the source TEI declares
    the canonical Kanripo id (for example ``KR2b0007``). Translation files
    can follow either the provisional filename or the canonical header, so
    prefer the source TEI idno when available and fall back to the translation
    header's ``bibl/@corresp``.
    """
    text_id = m.group("text")
    if not getattr(args, "update_ids", False):
        return text_id

    if getattr(args, "in_root", None) is not None:
        matches = _find_tls_texts(args.in_root, text_id)
        if matches:
            kanripo_id = _read_kanripo_idno(matches[0])
            if kanripo_id:
                return kanripo_id

    header_id = _read_translation_source_corresp(xml_path)
    return header_id or text_id


def _translation_bundle_id_for(
    m,
    source_text_id: str,
) -> str:
    """Build the bundle id from a parsed translation stem and source id."""
    tail = m.group("tail")
    parts = [source_text_id, m.group("lang")]
    if tail:
        parts.append(tail)
    return "-".join(parts)


def _prepare_translation_xml(
    args, xml_path: Path, *, materialize: bool = True,
) -> _PreparedTranslation:
    """Return the effective XML path and bundle naming for translation import."""
    m = _TRANSLATION_STEM_RE.match(xml_path.stem)
    if not m:
        return _PreparedTranslation(
            xml_path=xml_path,
            source_text_id="",
            language=None,
            bundle_id=xml_path.stem,
        )

    source_text_id = _translation_canonical_source_id(args, xml_path, m)
    bundle_id = _translation_bundle_id_for(m, source_text_id)
    language = m.group("lang")
    provisional_id = m.group("text")
    if (
        not getattr(args, "update_ids", False)
        or source_text_id == provisional_id
        or not materialize
    ):
        return _PreparedTranslation(
            xml_path=xml_path,
            source_text_id=source_text_id,
            language=language,
            bundle_id=bundle_id,
        )

    print(
        f"note: {xml_path.stem}: replacing provisional id with "
        f"{source_text_id} before import",
        file=sys.stderr,
    )
    return _PreparedTranslation(
        xml_path=_rewrite_ids(xml_path, provisional_id, source_text_id),
        source_text_id=source_text_id,
        language=language,
        bundle_id=bundle_id,
        rewritten=True,
    )


def _import_one_translation(args, xml_path: Path) -> None:
    """Read one translation XML and write its bundle."""
    from .read.translation import read_translation
    from .write.translation import translation_bundle_dir, write_translation

    spec = _prepare_translation_xml(args, xml_path)
    try:
        bundle = read_translation(
            spec.xml_path,
            language_hint=spec.language,
            bundle_id_hint=spec.bundle_id,
        )
        if spec.rewritten and bundle.source_info:
            bundle.source_info["source_files"] = [
                {"role": "translation", "path": xml_path.name}
            ]
    finally:
        spec.cleanup()

    # --on-exists skip: per-text guard, mirrors the bulk pre-filter so
    # direct callers and single-file invocations are protected too.
    if _on_exists_skip(args):
        bundle_dir = translation_bundle_dir(
            args.out_root,
            source_text_id=bundle.source_text_id,
            language=bundle.language,
            bundle_id=bundle.bundle_id,
            by_section=args.by_section,
        )
        if bundle_dir.exists():
            _report_skipped(
                bundle_dir, kind="translation", label=bundle.bundle_id,
            )
            return

    source_bundle_root = _effective_out_root(
        args.out_root, bundle.source_text_id, args.by_section,
    )
    summary = write_translation(
        bundle, args.out_root,
        source_bundle_root=source_bundle_root,
        by_section=args.by_section,
    )
    print(
        f"wrote translation bundle {summary['bundle_id']} "
        f"({len(summary['juans'])} juan file(s)) under {summary['out_root']}"
    )


_CORE_SUBPATHS: list[tuple[str, str]] = [
    ("concepts", "concepts"),
    ("bibliography", "bibliography"),
    ("graphs", "guangyun"),
    ("syntactic-functions", "core/syntactic-functions.xml"),
    ("semantic-features", "core/semantic-features.xml"),
    ("rhetorical-devices", "core/rhetorical-devices.xml"),
    ("tax-chars", "core/taxchar.xml"),
    ("words", "words"),
    ("word-relations", "core/word-relations.xml"),
]


def _run_core(args) -> int:
    """Run all seven bkk-core sub-importers against a single tls-data root.

    Each sub-format's source is resolved by appending its conventional
    subdir (or specific XML file) to ``args.in_root``. A single ``--out``
    receives every collection. ``--text-id`` and ``--on-exists`` propagate
    to every sub-runner.
    """
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in (tls-data root) and --out are required for "
            "--format core",
            file=sys.stderr,
        )
        return 2
    core_root = args.in_root
    if not core_root.exists() or not core_root.is_dir():
        print(
            f"error: {core_root} is not a directory (expected a tls-data root)",
            file=sys.stderr,
        )
        return 2

    runners = {
        "concepts": _run_concepts,
        "bibliography": _run_bibliography,
        "graphs": _run_graphs,
        "syntactic-functions": _run_syntactic_functions,
        "semantic-features": _run_semantic_features,
        "rhetorical-devices": _run_rhetorical_devices,
        "tax-chars": _run_tax_chars,
        "words": _run_words,
        "word-relations": _run_word_relations,
    }

    rc = 0
    for fmt, sub in _CORE_SUBPATHS:
        sub_in = core_root / sub
        if not sub_in.exists():
            print(
                f"warning: {fmt}: {sub_in} does not exist; skipping",
                file=sys.stderr,
            )
            continue
        sub_args = copy.copy(args)
        sub_args.in_root = sub_in
        sub_args.format = fmt
        print(f"\n=== --format {fmt} --in {sub_in} ===", file=sys.stderr)
        try:
            result = runners[fmt](sub_args)
        except Exception as exc:  # noqa: BLE001
            print(f"error in {fmt}: {exc}", file=sys.stderr)
            result = 1
        if result:
            rc = result
    return rc


def _run_concepts(args) -> int:
    """Dispatch the concept-note import path."""
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format concepts",
              file=sys.stderr)
        return 2

    paths = _resolve_concept_targets(args)
    if not paths:
        print("error: no concept XML files found to import", file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            did_write = _import_one_concept(args, xml_path)
            if did_write:
                written += 1
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(f"wrote {written} concept note(s) under {args.out_root / 'concepts'}")
    return rc


def _collect_xml_paths(base: Path) -> list[Path]:
    """Return the XML files under ``base``.

    Accepts either a directory (recursive ``*.xml`` glob, for sharded layouts
    like ``bibliography/6/uuid-....xml``) or a single ``.xml`` file (used by
    the consolidated ``--format core`` mode to point at e.g.
    ``<root>/core/syntactic-functions.xml``).
    """
    if not base.exists():
        print(f"error: {base} does not exist", file=sys.stderr)
        return []
    if base.is_file():
        if base.suffix.lower() != ".xml":
            print(f"error: {base} is not an XML file", file=sys.stderr)
            return []
        return [base]
    if not base.is_dir():
        print(f"error: {base} is not a directory or file", file=sys.stderr)
        return []
    return sorted(base.rglob("*.xml"))


def _resolve_core_note_targets(args, *, label: str) -> list[Path]:
    """Map core-note CLI flags to XML files.

    ``--in`` is the source XML directory (or a single XML file). ``--text-id``
    is accepted as a practical single-file filter by source stem or by the
    prefixless UUID stem.
    """
    paths = _collect_xml_paths(args.in_root)
    text_filter = (args.text_id or "").strip() or None
    if text_filter is None:
        return paths
    return [
        p for p in paths
        if p.stem == text_filter
        or (
            p.stem.startswith("uuid-")
            and p.stem[len("uuid-"):] == text_filter
        )
    ]


def _resolve_concept_targets(args) -> list[Path]:
    """Map concept CLI flags to XML files."""
    return _resolve_core_note_targets(args, label="concept")


def _import_one_concept(args, xml_path: Path) -> bool:
    """Read one concept XML and write its Markdown note.

    Returns ``True`` when a file was written, ``False`` when skipped.
    """
    from .read.concept import read_concept
    from .write.concept import concept_note_path, write_concept

    concept = read_concept(xml_path)
    out_path = concept_note_path(args.out_root, concept.uuid)

    if _on_exists_skip(args) and out_path.exists():
        _report_skipped(out_path, kind="concept", label=concept.concept)
        return False

    written = write_concept(concept, args.out_root)
    print(f"wrote concept {concept.concept} under {written}")
    return True


def _run_bibliography(args) -> int:
    """Dispatch the bibliography-note import path."""
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format bibliography",
              file=sys.stderr)
        return 2

    paths = _resolve_core_note_targets(args, label="bibliography")
    if not paths:
        print("error: no bibliography XML files found to import",
              file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            did_write = _import_one_bibliography(args, xml_path)
            if did_write:
                written += 1
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} bibliography note(s) under "
        f"{args.out_root / 'bibliography'}"
    )
    return rc


def _import_one_bibliography(args, xml_path: Path) -> bool:
    """Read one MODS bibliography XML file and write its Markdown note."""
    from .read.bibliography import read_bibliography
    from .write.bibliography import (
        bibliography_note_path, write_bibliography,
    )

    entry = read_bibliography(xml_path)
    out_path = bibliography_note_path(args.out_root, entry.uuid)

    if _on_exists_skip(args) and out_path.exists():
        label = entry.citation_label or entry.uuid
        _report_skipped(out_path, kind="bibliography", label=label)
        return False

    written = write_bibliography(entry, args.out_root)
    print(
        f"wrote bibliography {entry.citation_label or entry.uuid} "
        f"under {written}"
    )
    return True


def _run_graphs(args) -> int:
    """Dispatch the graph-note import path."""
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format graphs",
              file=sys.stderr)
        return 2

    paths = _resolve_core_note_targets(args, label="graphs")
    if not paths:
        print("error: no graph XML files found to import", file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            did_write = _import_one_graph(args, xml_path)
            if did_write:
                written += 1
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(f"wrote {written} graph note(s) under {args.out_root / 'graphs'}")
    return rc


def _import_one_graph(args, xml_path: Path) -> bool:
    """Read one graph XML file and write its Markdown note."""
    from .read.graph import read_graph
    from .write.graph import graph_note_path, write_graph

    graph = read_graph(xml_path)
    out_path = graph_note_path(args.out_root, graph.uuid)

    if _on_exists_skip(args) and out_path.exists():
        label = graph.graphs.get("attested") or graph.uuid
        _report_skipped(out_path, kind="graph", label=label)
        return False

    written = write_graph(graph, args.out_root)
    print(
        f"wrote graph {graph.graphs.get('attested') or graph.uuid} "
        f"under {written}"
    )
    return True


def _run_syntactic_functions(args) -> int:
    """Dispatch the syntactic-function import path."""
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in and --out are required for "
            "--format syntactic-functions",
            file=sys.stderr,
        )
        return 2

    paths = _resolve_syntactic_function_sources(args)
    if not paths:
        print("error: no syntactic-function XML files found to import",
              file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            written += _import_one_syntactic_functions_file(args, xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} syntactic-function note(s) under "
        f"{args.out_root / 'syntactic-functions'}"
    )
    return rc


def _resolve_syntactic_function_sources(args) -> list[Path]:
    """Return TEI XML files that may contain syn-func divisions.

    Unlike the one-record-per-file core importers, ``--text-id`` is applied
    after parsing because one source XML file contains many records.
    """
    return _collect_xml_paths(args.in_root)


def _import_one_syntactic_functions_file(args, xml_path: Path) -> int:
    """Read one TEI file and write every contained syn-func note."""
    from .read.syntactic_function import read_syntactic_functions
    from .write.syntactic_function import (
        syntactic_function_note_path,
        write_syntactic_function,
    )

    records = read_syntactic_functions(xml_path)
    text_filter = (args.text_id or "").strip() or None
    if text_filter:
        records = [
            record for record in records
            if record.uuid == text_filter
            or f"uuid-{record.uuid}" == text_filter
            or record.code == text_filter
        ]

    written = 0
    for record in records:
        out_path = syntactic_function_note_path(args.out_root, record.uuid)
        if _on_exists_skip(args) and out_path.exists():
            _report_skipped(
                out_path, kind="syntactic-function", label=record.code,
            )
            continue
        written_path = write_syntactic_function(record, args.out_root)
        print(f"wrote syntactic-function {record.code} under {written_path}")
        written += 1
    return written


def _run_semantic_features(args) -> int:
    """Dispatch the semantic-feature import path."""
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in and --out are required for "
            "--format semantic-features",
            file=sys.stderr,
        )
        return 2

    paths = _resolve_semantic_feature_sources(args)
    if not paths:
        print("error: no semantic-feature XML files found to import",
              file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            written += _import_one_semantic_features_file(args, xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} semantic-feature note(s) under "
        f"{args.out_root / 'semantic-features'}"
    )
    return rc


def _resolve_semantic_feature_sources(args) -> list[Path]:
    """Return TEI XML files that may contain sem-feat divisions.

    Like syntactic functions, semantic features are currently stored as many
    records in a single XML file, so ``--text-id`` is applied after parsing.
    """
    return _collect_xml_paths(args.in_root)


def _import_one_semantic_features_file(args, xml_path: Path) -> int:
    """Read one TEI file and write every contained sem-feat note."""
    from .read.semantic_feature import read_semantic_features
    from .write.semantic_feature import (
        semantic_feature_note_path,
        write_semantic_feature,
    )

    records = read_semantic_features(xml_path)
    text_filter = (args.text_id or "").strip() or None
    if text_filter:
        records = [
            record for record in records
            if record.uuid == text_filter
            or f"uuid-{record.uuid}" == text_filter
            or record.code == text_filter
        ]

    written = 0
    for record in records:
        out_path = semantic_feature_note_path(args.out_root, record.uuid)
        if _on_exists_skip(args) and out_path.exists():
            _report_skipped(
                out_path, kind="semantic-feature", label=record.code,
            )
            continue
        written_path = write_semantic_feature(record, args.out_root)
        print(f"wrote semantic-feature {record.code} under {written_path}")
        written += 1
    return written


def _run_tax_chars(args) -> int:
    """Dispatch the tax-char import path."""
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in and --out are required for --format tax-chars",
            file=sys.stderr,
        )
        return 2

    paths = _collect_xml_paths(args.in_root)
    if not paths:
        print("error: no tax-char XML files found to import", file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            written += _import_one_tax_chars_file(args, xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} tax-char note(s) under "
        f"{args.out_root / 'tax-chars'}"
    )
    return rc


def _import_one_tax_chars_file(args, xml_path: Path) -> int:
    """Read one TEI file and write every contained taxchar note."""
    from .read.tax_char import read_tax_chars
    from .write.tax_char import tax_char_note_path, write_tax_char

    records = read_tax_chars(xml_path)
    text_filter = (args.text_id or "").strip() or None
    if text_filter:
        records = [
            record for record in records
            if record.uuid == text_filter
            or f"uuid-{record.uuid}" == text_filter
            or text_filter in record.heads
        ]

    written = 0
    for record in records:
        out_path = tax_char_note_path(args.out_root, record.uuid)
        label = record.heads[0] if record.heads else record.uuid
        if _on_exists_skip(args) and out_path.exists():
            _report_skipped(out_path, kind="tax-char", label=label)
            continue
        written_path = write_tax_char(record, args.out_root)
        print(f"wrote tax-char {label} under {written_path}")
        written += 1
    return written


def _run_rhetorical_devices(args) -> int:
    """Dispatch the rhetorical-device import path."""
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in and --out are required for "
            "--format rhetorical-devices",
            file=sys.stderr,
        )
        return 2

    paths = _resolve_rhetorical_device_sources(args)
    if not paths:
        print("error: no rhetorical-device XML files found to import",
              file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            written += _import_one_rhetorical_devices_file(args, xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} rhetorical-device note(s) under "
        f"{args.out_root / 'rhetorical-devices'}"
    )
    return rc


def _resolve_rhetorical_device_sources(args) -> list[Path]:
    """Return TEI XML files that may contain rhet-dev divisions.

    Like syntactic/semantic features, rhetorical devices live as many records
    in a single XML file, so ``--text-id`` is applied after parsing.
    """
    return _collect_xml_paths(args.in_root)


def _import_one_rhetorical_devices_file(args, xml_path: Path) -> int:
    """Read one TEI file and write every contained rhet-dev note."""
    from .read.rhetorical_device import read_rhetorical_devices
    from .write.rhetorical_device import (
        rhetorical_device_note_path,
        write_rhetorical_device,
    )

    records = read_rhetorical_devices(xml_path)
    text_filter = (args.text_id or "").strip() or None
    if text_filter:
        records = [
            record for record in records
            if record.uuid == text_filter
            or f"uuid-{record.uuid}" == text_filter
            or record.code == text_filter
        ]

    written = 0
    for record in records:
        out_path = rhetorical_device_note_path(args.out_root, record.uuid)
        if _on_exists_skip(args) and out_path.exists():
            _report_skipped(
                out_path, kind="rhetorical-device", label=record.code,
            )
            continue
        written_path = write_rhetorical_device(record, args.out_root)
        print(f"wrote rhetorical-device {record.code} under {written_path}")
        written += 1
    return written


def _run_words(args) -> int:
    """Dispatch the word-note import path."""
    if args.in_root is None or args.out_root is None:
        print("error: --in and --out are required for --format words",
              file=sys.stderr)
        return 2

    paths = _resolve_word_targets(args)
    if not paths:
        print("error: no word XML files found to import", file=sys.stderr)
        return 2

    if len(paths) > 1 and not args.yes:
        if not _confirm_bulk([(p.stem, p) for p in paths]):
            print("aborted.", file=sys.stderr)
            return 1

    rc = 0
    written = 0
    for xml_path in paths:
        try:
            did_write = _import_one_word(args, xml_path)
            if did_write:
                written += 1
        except Exception as exc:  # noqa: BLE001
            print(f"error importing {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1

    if args.sample is not None:
        _emit_divergence(args.sample, args.out_root, args.out_root)

    print(
        f"wrote {written} word import(s) under "
        f"{args.out_root / 'super-entries'} and {args.out_root / 'words'}"
    )
    return rc


def _resolve_word_targets(args) -> list[Path]:
    """Map word CLI flags to XML files.

    Filename/UUID filters can be applied before parse; orthograph filters are
    applied in ``_import_one_word`` because they require reading the XML.
    """
    return _collect_xml_paths(args.in_root)


def _import_one_word(args, xml_path: Path) -> bool:
    """Read one word XML file and write its Markdown note."""
    from .read.word import read_word
    from .write.word import write_word

    word = read_word(xml_path)
    text_filter = (args.text_id or "").strip() or None
    selected_entries = None
    if text_filter:
        parent_match = (
            word.uuid == text_filter
            or f"uuid-{word.uuid}" == text_filter
            or xml_path.stem == text_filter
            or (
                xml_path.stem.startswith("uuid-")
                and xml_path.stem[len("uuid-"):] == text_filter
            )
            or word.orth == text_filter
        )
        if not parent_match:
            selected_entries = [
                entry for entry in word.entries
                if entry.uuid == text_filter
                or f"uuid-{entry.uuid}" == text_filter
                or entry.concept == text_filter
            ]
            if not selected_entries:
                return False

    written = write_word(
        word,
        args.out_root,
        entries=selected_entries,
        skip_existing=_on_exists_skip(args),
    )
    if not written:
        _report_skipped(
            args.out_root / "super-entries",
            kind="word",
            label=word.orth or word.uuid,
        )
        return False

    print(
        f"wrote word {word.orth or word.uuid}: "
        f"{len(written)} note(s)"
    )
    return True


def _run_word_relations(args) -> int:
    """Dispatch the word-relations import path.

    Reads one ``word-relations.xml`` and writes one YAML per ``<word-rel-ref>``
    under ``<out>/word-relations/<hex>/<uuid>.yml``, then rebuilds the
    ``word_relations:`` back-reference list on every word YAML that
    participates in a relation. Words that were touched in a previous run
    but no longer participate have their back-ref cleared so the field
    reflects the *current* XML input.
    """
    if args.in_root is None or args.out_root is None:
        print(
            "error: --in and --out are required for --format word-relations",
            file=sys.stderr,
        )
        return 2

    from .read.word_relation import read_word_relations
    from .write.word_relation import (
        discover_stale_word_backrefs,
        patch_word_backrefs,
        word_relation_note_path,
        write_word_relation,
    )

    paths = _resolve_word_relation_sources(args)
    if not paths:
        print("error: no word-relations XML files found to import",
              file=sys.stderr)
        return 2

    rc = 0
    written = 0
    by_word_uuid: dict[str, list[str]] = {}

    for xml_path in paths:
        try:
            records = read_word_relations(xml_path)
        except Exception as exc:  # noqa: BLE001
            print(f"error reading {xml_path.name}: {exc}", file=sys.stderr)
            rc = 1
            continue

        text_filter = (args.text_id or "").strip() or None
        if text_filter:
            records = [
                r for r in records
                if r.uuid == text_filter
                or f"uuid-{r.uuid}" == text_filter
                or r.group_uuid == text_filter
            ]

        for record in records:
            out_path = word_relation_note_path(args.out_root, record.uuid)
            if _on_exists_skip(args) and out_path.exists():
                _report_skipped(
                    out_path, kind="word-relation", label=record.uuid,
                )
            else:
                try:
                    write_word_relation(record, args.out_root)
                    written += 1
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"error writing word-relation {record.uuid}: {exc}",
                        file=sys.stderr,
                    )
                    rc = 1
                    continue
            for item in (record.left, record.right):
                if item is None or not item.word_uuid:
                    continue
                by_word_uuid.setdefault(item.word_uuid, []).append(record.uuid)

    stale = discover_stale_word_backrefs(args.out_root, set(by_word_uuid))
    for word_uuid in stale:
        by_word_uuid[word_uuid] = []

    patched = patch_word_backrefs(args.out_root, by_word_uuid)

    print(
        f"wrote {written} word-relation note(s) under "
        f"{args.out_root / 'word-relations'}; "
        f"patched word_relations on {patched} word YAML(s)"
    )
    return rc


def _resolve_word_relation_sources(args) -> list[Path]:
    """Return the list of word-relations XML files to read.

    Like rhetorical/syntactic/semantic features, all records live in a
    single file, so ``--text-id`` is applied after parsing.
    """
    return _collect_xml_paths(args.in_root)


def _emit_divergence(sample: Path, ours_root: Path, out_root: Path) -> None:
    divergences = diff_trees(sample, ours_root)
    report = render_report(divergences)
    report_path = out_root / "divergence-from-sample.md"
    report_path.write_text(report, encoding="utf-8")
    unexpected = sum(1 for d in divergences if d.status == "unexpected")
    expected = len(divergences) - unexpected
    print(
        f"divergence report at {report_path} "
        f"({expected} expected, {unexpected} unexpected)"
    )


def main() -> None:
    raise SystemExit(run())
