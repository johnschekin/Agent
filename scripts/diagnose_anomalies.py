#!/usr/bin/env python3
"""Run auto-diagnosis classifiers against the anomaly ledger.

Reads undiagnosed anomalies from anomaly_ledger.duckdb, applies
priority-ordered classifiers, and batch-updates matched anomalies
with diagnosis metadata.

Usage:
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --dry-run
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --metric-type clause_sibling_gap

Deep-classify mode (root-cause analysis of P5 anomalies):
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --deep-classify
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --deep-classify --dry-run
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import orjson

    def _dump_json(obj: Any) -> None:
        sys.stdout.buffer.write(orjson.dumps(obj, option=orjson.OPT_INDENT_2))
        sys.stdout.buffer.write(b"\n")

except ImportError:

    def _dump_json(obj: Any) -> None:
        json.dump(obj, sys.stdout, indent=2, default=str)
        print()


try:
    import duckdb
except ImportError:
    print("Error: duckdb is required. Install with: pip install duckdb", file=sys.stderr)
    sys.exit(1)

# Add src/ to path so we can import the agent package
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src"))

from agent.anomaly_classifiers import (
    ClassifierResult,
    get_classifiers,
)


DEFAULT_LEDGER_DB = Path("corpus_index/anomaly_ledger.duckdb")

BATCH_SIZE = 10_000

# Columns to fetch from the anomaly_instances table
_FETCH_COLS = [
    "anomaly_id", "fingerprint", "metric_type", "doc_id",
    "section_number", "clause_id", "article_num", "parent_id",
    "level_type", "gap_size", "expected_ordinal", "actual_ordinal",
    "label", "context_text",
]


DEFAULT_CORPUS_DB = Path("corpus_index/corpus.duckdb")

# Roman numeral table for ordinal conversion (1-based, up to 40 should suffice)
_ROMAN_TABLE = [
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"),
    (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
    (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
]


def _ordinal_to_label(ordinal: int, level_type: str) -> str:
    """Convert expected_ordinal + level_type to the label text expected in the document.

    Args:
        ordinal: 1-based ordinal number
        level_type: one of 'alpha', 'numeric', 'roman', 'caps'

    Returns:
        The label string (e.g., 'a', '3', 'iv', 'A')
    """
    if level_type == "alpha":
        if 1 <= ordinal <= 26:
            return chr(ord("a") + ordinal - 1)
        return str(ordinal)  # fallback
    elif level_type == "caps":
        if 1 <= ordinal <= 26:
            return chr(ord("A") + ordinal - 1)
        return str(ordinal)  # fallback
    elif level_type == "numeric":
        return str(ordinal)
    elif level_type == "roman":
        result = []
        n = ordinal
        for value, numeral in _ROMAN_TABLE:
            while n >= value:
                result.append(numeral)
                n -= value
        return "".join(result) if result else str(ordinal)
    else:
        return str(ordinal)


def _search_label_in_text(label: str, text: str, level_type: str) -> str:
    """Search for the expected label in section text using progressively broader patterns.

    Args:
        label: The expected label text (e.g., 'a', 'iv', '3', 'A')
        text: The section text to search in
        level_type: The level type (used for context, not currently needed for search)

    Returns:
        One of: "exact_match", "spaced_match", "case_variant", "not_found"
    """
    escaped = re.escape(label)

    # 1. Exact match: (label) literally
    if re.search(r"\(" + escaped + r"\)", text):
        return "exact_match"

    # 2. Spaced match: ( label ) with optional whitespace inside parens
    if re.search(r"\(\s*" + escaped + r"\s*\)", text):
        return "spaced_match"

    # 3. Case-insensitive match: ( label ) with optional whitespace, ignoring case
    if re.search(r"\(\s*" + escaped + r"\s*\)", text, re.IGNORECASE):
        return "case_variant"

    return "not_found"


def _detect_cascade_effects(
    anomalies_by_section: dict[tuple[str, str], list[dict[str, Any]]],
) -> set[str]:
    """Detect cascade effects: gaps that follow another gap in the same section.

    If a gap follows another gap within 3 ordinals in the same (doc_id, section_number),
    the later gap is likely a secondary effect of the upstream gap.

    Args:
        anomalies_by_section: dict mapping (doc_id, section_number) to list of anomaly dicts,
                              each list already sorted by expected_ordinal

    Returns:
        Set of anomaly_ids that are cascade effects
    """
    cascade_ids: set[str] = set()

    for _key, anomalies in anomalies_by_section.items():
        if len(anomalies) < 2:
            continue

        for i in range(1, len(anomalies)):
            prev = anomalies[i - 1]
            curr = anomalies[i]

            prev_ord = prev.get("expected_ordinal")
            curr_ord = curr.get("expected_ordinal")

            if prev_ord is not None and curr_ord is not None:
                if curr_ord - prev_ord <= 3:
                    cascade_ids.add(curr["anomaly_id"])

    return cascade_ids


def _fetch_diagnosed_p5(conn: "duckdb.DuckDBPyConnection") -> list[dict[str, Any]]:
    """Fetch all clause_sibling_gap anomalies diagnosed as P5 from the ledger."""
    query = (
        f"SELECT {', '.join(_FETCH_COLS)} FROM anomaly_instances "
        f"WHERE metric_type = 'clause_sibling_gap' "
        f"AND diagnosis_subcategory = 'P5'"
    )
    rows = conn.execute(query).fetchall()

    anomalies: list[dict[str, Any]] = []
    for row in rows:
        anomaly: dict[str, Any] = {}
        for i, col in enumerate(_FETCH_COLS):
            anomaly[col] = row[i]
        anomalies.append(anomaly)

    return anomalies


def _load_section_texts(
    corpus_conn: "duckdb.DuckDBPyConnection",
    doc_ids: set[str],
) -> dict[tuple[str, str], str]:
    """Load section texts from corpus.duckdb for the given doc_ids.

    Returns:
        dict mapping (doc_id, section_number) -> text
    """
    if not doc_ids:
        return {}

    # Build parameterized query with IN clause
    placeholders = ", ".join(["?"] * len(doc_ids))
    query = f"SELECT doc_id, section_number, text FROM section_text WHERE doc_id IN ({placeholders})"
    rows = corpus_conn.execute(query, list(doc_ids)).fetchall()

    result: dict[tuple[str, str], str] = {}
    for row in rows:
        result[(row[0], row[1])] = row[2]
    return result


def _batch_update_notes(
    conn: "duckdb.DuckDBPyConnection",
    updates: list[tuple[str, str]],
) -> int:
    """Append deep-classify result to diagnosis_notes for given anomalies.

    Args:
        conn: DuckDB connection (read-write)
        updates: list of (anomaly_id, note_to_append)

    Returns:
        Number of rows updated
    """
    if not updates:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    total = len(updates)
    updated = 0

    for batch_start in range(0, total, BATCH_SIZE):
        batch_end = min(batch_start + BATCH_SIZE, total)
        batch = updates[batch_start:batch_end]

        # SQL has 4 placeholders: note (THEN), note (ELSE concat), diagnosed_at, anomaly_id
        params_list = [[note, note, now, anomaly_id] for anomaly_id, note in batch]

        conn.executemany(
            """
            UPDATE anomaly_instances
            SET diagnosis_notes = CASE
                WHEN diagnosis_notes IS NULL OR diagnosis_notes = ''
                THEN ?
                ELSE diagnosis_notes || '; ' || ?
            END,
            diagnosed_at = ?
            WHERE anomaly_id = ?
            """,
            params_list,
        )
        updated += len(batch)

        if total > BATCH_SIZE:
            pct = 100 * updated / total
            print(
                f"    Updated notes {updated:,} / {total:,} ({pct:.1f}%)",
                file=sys.stderr,
            )

    return updated


def _run_deep_classify(args: argparse.Namespace) -> None:
    """Run deep-classify analysis on P5-diagnosed clause_sibling_gap anomalies."""
    ledger_db: Path = args.ledger_db.resolve()
    corpus_db: Path = args.corpus_db.resolve()

    if not corpus_db.exists():
        print(f"ERROR: Corpus DB not found: {corpus_db}", file=sys.stderr)
        sys.exit(2)

    mode_label = "DRY RUN" if args.dry_run else "LIVE"
    print(f"\n  Deep-Classify P5 Analysis ({mode_label})", file=sys.stderr)
    print(f"  Ledger: {ledger_db}", file=sys.stderr)
    print(f"  Corpus: {corpus_db}", file=sys.stderr)

    # 1. Fetch P5-diagnosed anomalies
    print(f"\n  Fetching P5-diagnosed clause_sibling_gap anomalies...", file=sys.stderr)
    t0 = time.monotonic()
    conn = duckdb.connect(str(ledger_db), read_only=True)
    try:
        p5_anomalies = _fetch_diagnosed_p5(conn)
    finally:
        conn.close()
    fetch_time = time.monotonic() - t0
    print(f"  Fetched {len(p5_anomalies):,} P5 anomalies in {fetch_time:.1f}s", file=sys.stderr)

    if not p5_anomalies:
        print("  No P5 anomalies to deep-classify.", file=sys.stderr)
        _dump_json({"deep_classify": True, "total_p5_analyzed": 0})
        return

    # 2. Load section texts from corpus
    print(f"  Loading section texts from corpus...", file=sys.stderr)
    t1 = time.monotonic()
    doc_ids = {a["doc_id"] for a in p5_anomalies if a.get("doc_id")}
    print(f"  Unique doc_ids: {len(doc_ids):,}", file=sys.stderr)

    corpus_conn = duckdb.connect(str(corpus_db), read_only=True)
    try:
        # Load in batches of 500 doc_ids to avoid query size limits
        section_texts: dict[tuple[str, str], str] = {}
        doc_id_list = sorted(doc_ids)
        batch_size = 500
        for i in range(0, len(doc_id_list), batch_size):
            batch_ids = set(doc_id_list[i : i + batch_size])
            batch_texts = _load_section_texts(corpus_conn, batch_ids)
            section_texts.update(batch_texts)
            if len(doc_id_list) > batch_size:
                loaded = min(i + batch_size, len(doc_id_list))
                print(
                    f"    Loaded texts for {loaded:,} / {len(doc_id_list):,} docs",
                    file=sys.stderr,
                )
    finally:
        corpus_conn.close()
    corpus_time = time.monotonic() - t1
    print(
        f"  Loaded {len(section_texts):,} section texts in {corpus_time:.1f}s",
        file=sys.stderr,
    )

    # 3. Group anomalies by (doc_id, section_number) for cascade detection
    anomalies_by_section: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for a in p5_anomalies:
        key = (a.get("doc_id", ""), a.get("section_number", ""))
        anomalies_by_section[key].append(a)

    # Sort each section's anomalies by expected_ordinal
    for key in anomalies_by_section:
        anomalies_by_section[key].sort(
            key=lambda x: x.get("expected_ordinal") or 0,
        )

    # 4. Detect cascade effects
    print(f"  Detecting cascade effects...", file=sys.stderr)
    cascade_ids = _detect_cascade_effects(anomalies_by_section)
    print(f"  Found {len(cascade_ids):,} cascade effects", file=sys.stderr)

    # 5. Classify each anomaly
    print(f"  Classifying anomalies...", file=sys.stderr)
    t2 = time.monotonic()

    counts = {
        "label_found_exact": 0,
        "label_found_variant": 0,
        "cascade_from_upstream": 0,
        "label_truly_absent": 0,
        "section_text_missing": 0,
    }
    by_level_type: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "label_found_exact": 0,
            "label_found_variant": 0,
            "cascade_from_upstream": 0,
            "label_truly_absent": 0,
            "section_text_missing": 0,
        }
    )

    # Track updates to apply (anomaly_id, note)
    notes_updates: list[tuple[str, str]] = []

    for idx, a in enumerate(p5_anomalies):
        doc_id = a.get("doc_id", "")
        section_number = a.get("section_number", "")
        level_type = a.get("level_type", "alpha")
        expected_ordinal = a.get("expected_ordinal")
        anomaly_id = a["anomaly_id"]

        if expected_ordinal is None:
            counts["label_truly_absent"] += 1
            by_level_type[level_type]["label_truly_absent"] += 1
            continue

        # Compute expected label
        label = _ordinal_to_label(expected_ordinal, level_type)

        # Look up section text
        text_key = (doc_id, section_number)
        section_text = section_texts.get(text_key)

        if section_text is None:
            counts["section_text_missing"] += 1
            by_level_type[level_type]["section_text_missing"] += 1
            continue

        # Search for label in text
        search_result = _search_label_in_text(label, section_text, level_type)

        # Determine classification
        if search_result == "exact_match":
            classification = "label_found_exact"
        elif search_result in ("spaced_match", "case_variant"):
            classification = "label_found_variant"
        elif anomaly_id in cascade_ids:
            classification = "cascade_from_upstream"
        else:
            classification = "label_truly_absent"

        counts[classification] += 1
        by_level_type[level_type][classification] += 1

        # Track note updates for non-dry-run
        if classification in ("label_found_variant", "cascade_from_upstream"):
            note = f"deep-classify:{classification}"
            if classification == "label_found_variant":
                note += f" ({search_result}: expected ({label}))"
            notes_updates.append((anomaly_id, note))

        # Progress reporting
        if (idx + 1) % 50_000 == 0:
            print(
                f"    Classified {idx + 1:,} / {len(p5_anomalies):,}",
                file=sys.stderr,
            )

    classify_time = time.monotonic() - t2
    print(
        f"  Classified {len(p5_anomalies):,} anomalies in {classify_time:.1f}s",
        file=sys.stderr,
    )

    # 6. Print summary to stderr
    print(f"\n  Deep-classify results:", file=sys.stderr)
    for classification, count in sorted(counts.items(), key=lambda x: -x[1]):
        pct = 100 * count / len(p5_anomalies) if p5_anomalies else 0
        print(f"    {classification:25s} {count:>8,} ({pct:5.1f}%)", file=sys.stderr)

    print(f"\n  By level_type:", file=sys.stderr)
    for lt in sorted(by_level_type.keys()):
        lt_counts = by_level_type[lt]
        lt_total = sum(lt_counts.values())
        print(f"    {lt} (total: {lt_total:,}):", file=sys.stderr)
        for cls, cnt in sorted(lt_counts.items(), key=lambda x: -x[1]):
            if cnt > 0:
                print(f"      {cls:25s} {cnt:>8,}", file=sys.stderr)

    # 7. Update DB (unless dry-run)
    update_time = 0.0
    if args.dry_run:
        print(
            f"\n  DRY RUN — {len(notes_updates):,} notes would be updated.",
            file=sys.stderr,
        )
    else:
        if notes_updates:
            print(
                f"\n  Updating diagnosis_notes for {len(notes_updates):,} anomalies...",
                file=sys.stderr,
            )
            t3 = time.monotonic()
            conn = duckdb.connect(str(ledger_db))
            try:
                updated = _batch_update_notes(conn, notes_updates)
            finally:
                conn.close()
            update_time = time.monotonic() - t3
            print(
                f"  Updated {updated:,} rows in {update_time:.1f}s",
                file=sys.stderr,
            )
        else:
            print(f"\n  No notes to update.", file=sys.stderr)

    # 8. Output JSON summary
    summary: dict[str, Any] = {
        "deep_classify": True,
        "total_p5_analyzed": len(p5_anomalies),
        **counts,
        "by_level_type": dict(by_level_type),
        "fetch_time_s": round(fetch_time, 2),
        "corpus_load_time_s": round(corpus_time, 2),
        "classify_time_s": round(classify_time, 2),
    }
    if not args.dry_run and notes_updates:
        summary["db_updated"] = True
        summary["notes_updated_count"] = len(notes_updates)
        summary["update_time_s"] = round(update_time, 2)

    print(f"\n  Done.", file=sys.stderr)
    _dump_json(summary)


def _fetch_undiagnosed(
    conn: duckdb.DuckDBPyConnection,
    metric_type: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch all undiagnosed anomalies, optionally filtered by metric_type."""
    where_clause = "WHERE diagnosis_status = 'undiagnosed'"
    params: list[Any] = []
    if metric_type:
        where_clause += " AND metric_type = ?"
        params.append(metric_type)

    query = f"SELECT {', '.join(_FETCH_COLS)} FROM anomaly_instances {where_clause}"
    rows = conn.execute(query, params).fetchall()

    anomalies: list[dict[str, Any]] = []
    for row in rows:
        anomaly: dict[str, Any] = {}
        for i, col in enumerate(_FETCH_COLS):
            anomaly[col] = row[i]
        anomalies.append(anomaly)

    return anomalies


def _extract_docs_with_article_gaps(
    anomalies: list[dict[str, Any]],
) -> set[str]:
    """Extract doc_ids that have article_numbering_gap anomalies."""
    return {
        a["doc_id"]
        for a in anomalies
        if a.get("metric_type") == "article_numbering_gap" and a.get("doc_id")
    }


def _run_classification(
    anomalies: list[dict[str, Any]],
    docs_with_gaps: set[str],
) -> list[tuple[dict[str, Any], ClassifierResult, str]]:
    """Run classifiers on all anomalies. Returns list of (anomaly, result, rule_id)."""
    classifiers = get_classifiers(docs_with_gaps)

    diagnosed: list[tuple[dict[str, Any], ClassifierResult, str]] = []

    for anomaly in anomalies:
        metric_type = anomaly.get("metric_type", "")
        for clf in classifiers:
            if clf.metric_type != metric_type:
                continue
            result = clf.classify(anomaly)
            if result is not None:
                diagnosed.append((anomaly, result, clf.rule_id))
                break

    return diagnosed


def _batch_update_diagnoses(
    conn: duckdb.DuckDBPyConnection,
    diagnosed: list[tuple[dict[str, Any], ClassifierResult, str]],
) -> int:
    """Batch-update diagnosis fields on matched anomalies. Returns count updated."""
    if not diagnosed:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    total = len(diagnosed)
    updated = 0

    for batch_start in range(0, total, BATCH_SIZE):
        batch_end = min(batch_start + BATCH_SIZE, total)
        batch = diagnosed[batch_start:batch_end]

        params_list: list[list[Any]] = []
        for anomaly, result, rule_id in batch:
            params_list.append([
                "auto_diagnosed",
                result.diagnosis_category,
                result.diagnosis_subcategory,
                result.confidence,
                f"auto:{rule_id}",
                now,
                result.rationale,
                anomaly["anomaly_id"],
            ])

        conn.executemany(
            """
            UPDATE anomaly_instances
            SET diagnosis_status = ?,
                diagnosis_category = ?,
                diagnosis_subcategory = ?,
                diagnosis_confidence = ?,
                diagnosed_by = ?,
                diagnosed_at = ?,
                diagnosis_notes = ?
            WHERE anomaly_id = ?
            """,
            params_list,
        )
        updated += len(batch)

        if total > BATCH_SIZE:
            pct = 100 * updated / total
            print(
                f"    Updated {updated:,} / {total:,} ({pct:.1f}%)",
                file=sys.stderr,
            )

    return updated


def _build_summary(
    diagnosed: list[tuple[dict[str, Any], ClassifierResult, str]],
    total_undiagnosed: int,
) -> dict[str, Any]:
    """Build summary statistics from classification results."""
    # Per-rule counts
    rule_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    for _anomaly, result, rule_id in diagnosed:
        rule_counts[rule_id] = rule_counts.get(rule_id, 0) + 1
        category_counts[result.diagnosis_category] = (
            category_counts.get(result.diagnosis_category, 0) + 1
        )

    # Sort rule_counts by count descending
    sorted_rules = sorted(rule_counts.items(), key=lambda x: x[1], reverse=True)

    return {
        "total_undiagnosed_input": total_undiagnosed,
        "total_diagnosed": len(diagnosed),
        "remaining_undiagnosed": total_undiagnosed - len(diagnosed),
        "diagnosis_rate_pct": round(
            100 * len(diagnosed) / total_undiagnosed, 2
        ) if total_undiagnosed > 0 else 0,
        "per_rule": [
            {"rule_id": rule_id, "count": count}
            for rule_id, count in sorted_rules
        ],
        "per_category": category_counts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run auto-diagnosis classifiers against the anomaly ledger",
    )
    parser.add_argument(
        "--ledger-db",
        type=Path,
        default=DEFAULT_LEDGER_DB,
        help=f"Path to anomaly ledger DuckDB (default: {DEFAULT_LEDGER_DB})",
    )
    parser.add_argument(
        "--metric-type",
        type=str,
        default=None,
        choices=[
            "clause_sibling_gap",
            "section_without_clauses",
            "article_numbering_gap",
            "article_without_sections",
        ],
        help="Only classify anomalies of this metric type",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print what would be classified but don't write to DB",
    )
    parser.add_argument(
        "--deep-classify",
        action="store_true",
        default=False,
        help="Deep-classify P5 anomalies: search section text for format-variant labels",
    )
    parser.add_argument(
        "--corpus-db",
        type=Path,
        default=DEFAULT_CORPUS_DB,
        help=f"Path to corpus DuckDB (default: {DEFAULT_CORPUS_DB})",
    )
    args = parser.parse_args()

    ledger_db: Path = args.ledger_db.resolve()

    if not ledger_db.exists():
        print(f"ERROR: Ledger DB not found: {ledger_db}", file=sys.stderr)
        sys.exit(2)

    # Dispatch to deep-classify mode if requested
    if args.deep_classify:
        _run_deep_classify(args)
        return

    mode_label = "DRY RUN" if args.dry_run else "LIVE"
    print(f"\n  Auto-Diagnosis Classifiers ({mode_label})", file=sys.stderr)
    print(f"  Ledger: {ledger_db}", file=sys.stderr)
    if args.metric_type:
        print(f"  Filter: metric_type={args.metric_type}", file=sys.stderr)

    # 1. Fetch undiagnosed anomalies
    print(f"\n  Fetching undiagnosed anomalies...", file=sys.stderr)
    t0 = time.monotonic()

    # We always need ALL anomalies to extract docs_with_article_gaps,
    # even if filtering by metric_type for classification.
    conn = duckdb.connect(str(ledger_db), read_only=True)
    try:
        all_undiagnosed = _fetch_undiagnosed(conn)
        if args.metric_type:
            target_anomalies = [
                a for a in all_undiagnosed if a["metric_type"] == args.metric_type
            ]
        else:
            target_anomalies = all_undiagnosed
    finally:
        conn.close()

    fetch_time = time.monotonic() - t0
    print(
        f"  Fetched {len(all_undiagnosed):,} total undiagnosed "
        f"({len(target_anomalies):,} targeted) in {fetch_time:.1f}s",
        file=sys.stderr,
    )

    if not target_anomalies:
        print("  No undiagnosed anomalies to classify.", file=sys.stderr)
        _dump_json({"total_undiagnosed_input": 0, "total_diagnosed": 0})
        return

    # 2. Extract cross-anomaly context
    docs_with_gaps = _extract_docs_with_article_gaps(all_undiagnosed)
    print(f"  Docs with article numbering gaps: {len(docs_with_gaps):,}", file=sys.stderr)

    # 3. Run classifiers
    print(f"  Running classifiers...", file=sys.stderr)
    t1 = time.monotonic()
    diagnosed = _run_classification(target_anomalies, docs_with_gaps)
    classify_time = time.monotonic() - t1
    print(
        f"  Classified {len(diagnosed):,} / {len(target_anomalies):,} "
        f"anomalies in {classify_time:.1f}s",
        file=sys.stderr,
    )

    # 4. Build summary
    summary = _build_summary(diagnosed, len(target_anomalies))

    # Print per-rule breakdown
    print(f"\n  Per-rule breakdown:", file=sys.stderr)
    for entry in summary["per_rule"]:
        print(f"    {entry['rule_id']:25s} {entry['count']:>8,}", file=sys.stderr)
    print(f"\n  Per-category breakdown:", file=sys.stderr)
    for cat, count in sorted(summary["per_category"].items()):
        print(f"    {cat:25s} {count:>8,}", file=sys.stderr)
    print(
        f"\n  Total diagnosed: {summary['total_diagnosed']:,} / "
        f"{summary['total_undiagnosed_input']:,} "
        f"({summary['diagnosis_rate_pct']:.1f}%)",
        file=sys.stderr,
    )
    print(
        f"  Remaining undiagnosed: {summary['remaining_undiagnosed']:,}",
        file=sys.stderr,
    )

    # 5. Update DB (unless dry-run)
    if args.dry_run:
        print(f"\n  DRY RUN — no changes written to DB.", file=sys.stderr)
    else:
        print(f"\n  Writing diagnoses to ledger...", file=sys.stderr)
        t2 = time.monotonic()
        conn = duckdb.connect(str(ledger_db))
        try:
            updated = _batch_update_diagnoses(conn, diagnosed)
        finally:
            conn.close()
        update_time = time.monotonic() - t2
        print(
            f"  Updated {updated:,} rows in {update_time:.1f}s",
            file=sys.stderr,
        )
        summary["db_updated"] = True
        summary["update_time_s"] = round(update_time, 2)

    summary["fetch_time_s"] = round(fetch_time, 2)
    summary["classify_time_s"] = round(classify_time, 2)

    print(f"\n  Done.", file=sys.stderr)
    _dump_json(summary)


if __name__ == "__main__":
    main()
