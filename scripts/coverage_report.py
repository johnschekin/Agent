#!/usr/bin/env python3
"""Anomaly ledger coverage report — dashboard for the parser perfection campaign.

Reports four sections:
  1) Per-metric coverage table   (total, diagnosed, fixed, undiagnosed, coverage %)
  2) Root cause distribution     (by diagnosis_subcategory, sorted by count)
  3) Undiagnosed hotspots        (top 20 docs with most undiagnosed anomalies)
  4) Progress trend              (coverage_snapshots progression with deltas)

Human-readable tables go to stderr; structured JSON goes to stdout.

Usage:
    python3 scripts/coverage_report.py --ledger-db corpus_index/anomaly_ledger.duckdb
    python3 scripts/coverage_report.py --assert-zero-undiagnosed
    python3 scripts/coverage_report.py --json-out coverage_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import orjson

    def _dump_json(obj: Any) -> None:
        sys.stdout.buffer.write(orjson.dumps(obj, option=orjson.OPT_INDENT_2))
        sys.stdout.buffer.write(b"\n")

    def _serialize_json(obj: Any) -> str:
        return orjson.dumps(obj, option=orjson.OPT_INDENT_2).decode("utf-8")

except ImportError:

    def _dump_json(obj: Any) -> None:
        json.dump(obj, sys.stdout, indent=2, default=str)
        print()

    def _serialize_json(obj: Any) -> str:
        return json.dumps(obj, indent=2, default=str)


try:
    import duckdb
except ImportError:
    print("Error: duckdb is required. Install with: pip install duckdb", file=sys.stderr)
    sys.exit(1)


DEFAULT_DB_PATH = Path("corpus_index/anomaly_ledger.duckdb")

# Canonical metric ordering for display
METRIC_ORDER = [
    "article_numbering_gap",
    "article_without_sections",
    "section_without_clauses",
    "clause_sibling_gap",
]


# ── Section 1: Per-Metric Coverage ────────────────────────────────────


def _query_per_metric_coverage(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Query live per-metric coverage from anomaly_instances."""
    rows = con.execute("""
        SELECT
            metric_type,
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE diagnosis_status IN ('auto_diagnosed', 'manually_diagnosed')) AS diagnosed,
            COUNT(*) FILTER (WHERE diagnosis_status = 'fixed') AS fixed,
            COUNT(*) FILTER (WHERE diagnosis_status = 'undiagnosed') AS undiagnosed
        FROM anomaly_instances
        GROUP BY metric_type
        ORDER BY metric_type
    """).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        total = r[1]
        diagnosed = r[2]
        fixed = r[3]
        undiagnosed = r[4]
        coverage_pct = ((diagnosed + fixed) / total * 100) if total > 0 else 0.0
        results.append({
            "metric_type": r[0],
            "total": total,
            "diagnosed": diagnosed,
            "fixed": fixed,
            "undiagnosed": undiagnosed,
            "coverage_pct": round(coverage_pct, 1),
        })

    # Ensure canonical ordering
    metric_index = {m: i for i, m in enumerate(METRIC_ORDER)}
    results.sort(key=lambda x: metric_index.get(x["metric_type"], 999))
    return results


def _print_coverage_table(metrics: list[dict[str, Any]]) -> None:
    """Print per-metric coverage as an aligned ASCII table to stderr."""
    eprint = lambda s="": print(s, file=sys.stderr)

    # Compute grand totals
    g_total = sum(m["total"] for m in metrics)
    g_diagnosed = sum(m["diagnosed"] for m in metrics)
    g_fixed = sum(m["fixed"] for m in metrics)
    g_undiagnosed = sum(m["undiagnosed"] for m in metrics)
    g_coverage = ((g_diagnosed + g_fixed) / g_total * 100) if g_total > 0 else 0.0

    eprint()
    eprint("  Anomaly Ledger — Per-Metric Coverage")
    eprint()
    eprint("  ┌─────────────────────────────┬──────────┬───────────┬────────┬─────────────┬──────────┐")
    eprint("  │         Metric              │    Total │ Diagnosed │  Fixed │ Undiagnosed │ Coverage │")
    eprint("  ╞═════════════════════════════╪══════════╪═══════════╪════════╪═════════════╪══════════╡")

    for i, m in enumerate(metrics):
        name = m["metric_type"].replace("_", " ")
        eprint(
            f"  │ {name:<27s} │ {m['total']:>8,} │ {m['diagnosed']:>9,} │ {m['fixed']:>6,} │ {m['undiagnosed']:>11,} │ {m['coverage_pct']:>5.1f}%  │"
        )
        if i < len(metrics) - 1:
            eprint("  ├─────────────────────────────┼──────────┼───────────┼────────┼─────────────┼──────────┤")

    eprint("  ╞═════════════════════════════╪══════════╪═══════════╪════════╪═════════════╪══════════╡")
    eprint(
        f"  │ {'TOTAL':<27s} │ {g_total:>8,} │ {g_diagnosed:>9,} │ {g_fixed:>6,} │ {g_undiagnosed:>11,} │ {g_coverage:>5.1f}%  │"
    )
    eprint("  └─────────────────────────────┴──────────┴───────────┴────────┴─────────────┴──────────┘")
    eprint()


# ── Section 2: Root Cause Distribution ────────────────────────────────


def _query_root_cause_distribution(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Query diagnosis subcategory distribution."""
    rows = con.execute("""
        SELECT
            COALESCE(diagnosis_subcategory, '(none)') AS subcategory,
            COALESCE(diagnosis_category, '(none)') AS category,
            COUNT(*) AS cnt
        FROM anomaly_instances
        WHERE diagnosis_status IN ('auto_diagnosed', 'manually_diagnosed', 'fixed')
        GROUP BY diagnosis_subcategory, diagnosis_category
        ORDER BY cnt DESC
    """).fetchall()

    return [
        {
            "subcategory": r[0],
            "category": r[1],
            "count": r[2],
        }
        for r in rows
    ]


def _print_root_cause_table(root_causes: list[dict[str, Any]]) -> None:
    """Print root cause distribution as an ASCII table to stderr."""
    eprint = lambda s="": print(s, file=sys.stderr)

    if not root_causes:
        eprint("  Root Cause Distribution: (no diagnosed anomalies)")
        eprint()
        return

    total_diagnosed = sum(rc["count"] for rc in root_causes)

    eprint("  Root Cause Distribution")
    eprint()
    eprint("  ┌────────────────┬─────────────────────────┬──────────┬────────┐")
    eprint("  │  Subcategory   │       Category          │    Count │    %   │")
    eprint("  ╞════════════════╪═════════════════════════╪══════════╪════════╡")

    for i, rc in enumerate(root_causes):
        pct = (rc["count"] / total_diagnosed * 100) if total_diagnosed > 0 else 0.0
        eprint(
            f"  │ {rc['subcategory']:<14s} │ {rc['category']:<23s} │ {rc['count']:>8,} │ {pct:>5.1f}% │"
        )
        if i < len(root_causes) - 1:
            eprint("  ├────────────────┼─────────────────────────┼──────────┼────────┤")

    eprint("  └────────────────┴─────────────────────────┴──────────┴────────┘")
    eprint()


# ── Section 3: Undiagnosed Hotspots ───────────────────────────────────


def _query_undiagnosed_hotspots(
    con: duckdb.DuckDBPyConnection,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Query top N documents with most undiagnosed anomalies."""
    # Get top N docs by undiagnosed count
    top_docs = con.execute(f"""
        SELECT doc_id, COUNT(*) AS cnt
        FROM anomaly_instances
        WHERE diagnosis_status = 'undiagnosed'
        GROUP BY doc_id
        ORDER BY cnt DESC
        LIMIT {limit}
    """).fetchall()

    if not top_docs:
        return []

    doc_ids = [r[0] for r in top_docs]
    doc_counts = {r[0]: r[1] for r in top_docs}

    # Get per-metric breakdown for each top doc
    placeholders = ", ".join(f"'{d}'" for d in doc_ids)
    breakdowns = con.execute(f"""
        SELECT doc_id, metric_type, COUNT(*) AS cnt
        FROM anomaly_instances
        WHERE diagnosis_status = 'undiagnosed'
          AND doc_id IN ({placeholders})
        GROUP BY doc_id, metric_type
    """).fetchall()

    per_doc_metrics: dict[str, dict[str, int]] = {}
    for r in breakdowns:
        doc_id, metric_type, cnt = r[0], r[1], r[2]
        if doc_id not in per_doc_metrics:
            per_doc_metrics[doc_id] = {}
        per_doc_metrics[doc_id][metric_type] = cnt

    results: list[dict[str, Any]] = []
    for doc_id in doc_ids:
        results.append({
            "doc_id": doc_id,
            "undiagnosed_count": doc_counts[doc_id],
            "by_metric": per_doc_metrics.get(doc_id, {}),
        })

    return results


def _print_hotspots_table(hotspots: list[dict[str, Any]]) -> None:
    """Print undiagnosed hotspots as an ASCII table to stderr."""
    eprint = lambda s="": print(s, file=sys.stderr)

    if not hotspots:
        eprint("  Undiagnosed Hotspots: (none — all anomalies diagnosed!)")
        eprint()
        return

    eprint("  Undiagnosed Hotspots (top documents)")
    eprint()
    eprint("  ┌────┬──────────────────┬───────┬────────────┬────────────┬────────────┬────────────┐")
    eprint("  │  # │     doc_id       │ Count │ art_gap    │ art_no_sec │ sec_no_cls │ cls_gap    │")
    eprint("  ╞════╪══════════════════╪═══════╪════════════╪════════════╪════════════╪════════════╡")

    for i, hs in enumerate(hotspots):
        rank = i + 1
        doc_short = hs["doc_id"][:16]
        by_m = hs["by_metric"]
        ag = by_m.get("article_numbering_gap", 0)
        aws = by_m.get("article_without_sections", 0)
        swc = by_m.get("section_without_clauses", 0)
        csg = by_m.get("clause_sibling_gap", 0)
        eprint(
            f"  │ {rank:>2} │ {doc_short:<16s} │ {hs['undiagnosed_count']:>5,} │ {ag:>10,} │ {aws:>10,} │ {swc:>10,} │ {csg:>10,} │"
        )
        if i < len(hotspots) - 1:
            eprint("  ├────┼──────────────────┼───────┼────────────┼────────────┼────────────┼────────────┤")

    eprint("  └────┴──────────────────┴───────┴────────────┴────────────┴────────────┴────────────┘")
    eprint()


# ── Section 4: Progress Trend ─────────────────────────────────────────


def _query_progress_trend(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Query coverage_snapshots for progress over time."""
    # Check if table has data
    count = con.execute("SELECT COUNT(*) FROM coverage_snapshots").fetchone()
    if count is None or count[0] == 0:
        return []

    rows = con.execute("""
        SELECT
            corpus_run_id,
            snapshot_at,
            metric_type,
            total_anomalies,
            diagnosed_count,
            fixed_count,
            undiagnosed_count
        FROM coverage_snapshots
        ORDER BY snapshot_at, metric_type
    """).fetchall()

    # Group by corpus_run_id
    runs: dict[str, dict[str, Any]] = {}
    for r in rows:
        run_id = r[0]
        if run_id not in runs:
            runs[run_id] = {
                "corpus_run_id": run_id,
                "snapshot_at": r[1].isoformat() if hasattr(r[1], "isoformat") else str(r[1]),
                "metrics": {},
            }
        total = r[3]
        diagnosed = r[4]
        fixed = r[5]
        coverage_pct = ((diagnosed + fixed) / total * 100) if total > 0 else 0.0
        runs[run_id]["metrics"][r[2]] = {
            "total": total,
            "diagnosed": diagnosed,
            "fixed": fixed,
            "undiagnosed": r[6],
            "coverage_pct": round(coverage_pct, 1),
        }

    # Return in chronological order
    return list(runs.values())


def _print_progress_trend(snapshots: list[dict[str, Any]]) -> None:
    """Print progress trend as an ASCII table to stderr."""
    eprint = lambda s="": print(s, file=sys.stderr)

    if not snapshots:
        eprint("  Progress Trend: (no coverage snapshots recorded)")
        eprint()
        return

    if len(snapshots) < 2:
        eprint("  Progress Trend: (single snapshot — need >=2 for trend)")
        eprint()
        # Still show the one snapshot
        snap = snapshots[0]
        eprint(f"    Run: {snap['corpus_run_id']}")
        eprint(f"    Date: {snap['snapshot_at']}")
        for mt in METRIC_ORDER:
            if mt in snap["metrics"]:
                m = snap["metrics"][mt]
                label = mt.replace("_", " ")
                eprint(f"      {label}: {m['coverage_pct']:.1f}% ({m['diagnosed'] + m['fixed']:,}/{m['total']:,})")
        eprint()
        return

    eprint("  Progress Trend")
    eprint()
    eprint("  ┌─────────────────────────────┬──────────┬──────────┬──────────┬──────────┐")
    eprint("  │         Run ID              │ art_gap  │ art_sec  │ sec_cls  │ cls_gap  │")
    eprint("  ╞═════════════════════════════╪══════════╪══════════╪══════════╪══════════╡")

    prev_metrics: dict[str, float] = {}
    for i, snap in enumerate(snapshots):
        run_label = snap["corpus_run_id"][:27]
        cells: list[str] = []
        for mt in METRIC_ORDER:
            m = snap["metrics"].get(mt)
            if m is None:
                cells.append("    —    ")
                continue
            pct = m["coverage_pct"]
            prev = prev_metrics.get(mt)
            if prev is not None:
                delta = pct - prev
                if abs(delta) < 0.05:
                    cell = f"{pct:5.1f}%  ="
                elif delta > 0:
                    cell = f"{pct:5.1f}%+{delta:.0f}"
                else:
                    cell = f"{pct:5.1f}%{delta:.0f}"
            else:
                cell = f"{pct:5.1f}%   "
            cells.append(cell)
            prev_metrics[mt] = pct

        eprint(
            f"  │ {run_label:<27s} │{cells[0]:>9s} │{cells[1]:>9s} │{cells[2]:>9s} │{cells[3]:>9s} │"
        )
        if i < len(snapshots) - 1:
            eprint("  ├─────────────────────────────┼──────────┼──────────┼──────────┼──────────┤")

    eprint("  └─────────────────────────────┴──────────┴──────────┴──────────┴──────────┘")
    eprint()


# ── Main ──────────────────────────────────────────────────────────────


def run(args: argparse.Namespace) -> None:
    db_path = Path(args.ledger_db)
    if not db_path.exists():
        print(f"Error: Ledger database not found: {db_path}", file=sys.stderr)
        sys.exit(1)

    con = duckdb.connect(str(db_path), read_only=True)

    # Check if ledger has any data
    total_count = con.execute("SELECT COUNT(*) FROM anomaly_instances").fetchone()
    if total_count is None or total_count[0] == 0:
        print("  Anomaly Ledger: (no data — run populate_anomaly_ledger.py first)", file=sys.stderr)
        report: dict[str, Any] = {
            "schema_version": "coverage_report_v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "per_metric_coverage": [],
            "root_cause_distribution": [],
            "undiagnosed_hotspots": [],
            "progress_trend": [],
            "summary": {
                "total_anomalies": 0,
                "total_diagnosed": 0,
                "total_fixed": 0,
                "total_undiagnosed": 0,
                "overall_coverage_pct": 0.0,
            },
        }
        _dump_json(report)
        con.close()
        return

    # Section 1: Per-metric coverage
    metrics = _query_per_metric_coverage(con)
    _print_coverage_table(metrics)

    # Section 2: Root cause distribution
    root_causes = _query_root_cause_distribution(con)
    _print_root_cause_table(root_causes)

    # Section 3: Undiagnosed hotspots
    hotspots = _query_undiagnosed_hotspots(con, limit=20)
    _print_hotspots_table(hotspots)

    # Section 4: Progress trend
    trend = _query_progress_trend(con)
    _print_progress_trend(trend)

    con.close()

    # Build summary
    g_total = sum(m["total"] for m in metrics)
    g_diagnosed = sum(m["diagnosed"] for m in metrics)
    g_fixed = sum(m["fixed"] for m in metrics)
    g_undiagnosed = sum(m["undiagnosed"] for m in metrics)
    g_coverage = ((g_diagnosed + g_fixed) / g_total * 100) if g_total > 0 else 0.0

    report = {
        "schema_version": "coverage_report_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "per_metric_coverage": metrics,
        "root_cause_distribution": root_causes,
        "undiagnosed_hotspots": hotspots,
        "progress_trend": trend,
        "summary": {
            "total_anomalies": g_total,
            "total_diagnosed": g_diagnosed,
            "total_fixed": g_fixed,
            "total_undiagnosed": g_undiagnosed,
            "overall_coverage_pct": round(g_coverage, 1),
        },
    }

    # Output JSON to stdout
    _dump_json(report)

    # Optionally save JSON to file
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(_serialize_json(report) + "\n")
        print(f"  Report saved to: {out_path}", file=sys.stderr)

    # Gate: assert zero undiagnosed
    if args.assert_zero_undiagnosed:
        if g_undiagnosed > 0:
            print(
                f"\n  GATE FAILED: {g_undiagnosed:,} undiagnosed anomalies remain",
                file=sys.stderr,
            )
            sys.exit(1)
        else:
            print(
                "\n  GATE PASSED: zero undiagnosed anomalies",
                file=sys.stderr,
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Anomaly ledger coverage report — dashboard for the parser perfection campaign.",
    )
    parser.add_argument(
        "--ledger-db",
        type=str,
        default=str(DEFAULT_DB_PATH),
        help=f"Path to anomaly_ledger.duckdb (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--assert-zero-undiagnosed",
        action="store_true",
        help="Exit with code 1 if any undiagnosed anomalies remain",
    )
    parser.add_argument(
        "--json-out",
        type=str,
        default=None,
        help="Save full report as JSON file",
    )
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
