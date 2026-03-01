#!/usr/bin/env python3
"""Run auto-diagnosis classifiers against the anomaly ledger.

Reads undiagnosed anomalies from anomaly_ledger.duckdb, applies
priority-ordered classifiers, and batch-updates matched anomalies
with diagnosis metadata.

Usage:
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --dry-run
    python3 scripts/diagnose_anomalies.py --ledger-db corpus_index/anomaly_ledger.duckdb --metric-type clause_sibling_gap
"""
from __future__ import annotations

import argparse
import json
import sys
import time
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
    args = parser.parse_args()

    ledger_db: Path = args.ledger_db.resolve()

    if not ledger_db.exists():
        print(f"ERROR: Ledger DB not found: {ledger_db}", file=sys.stderr)
        sys.exit(2)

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
