#!/usr/bin/env python3
"""Enumerate every structural anomaly from corpus.duckdb into the anomaly ledger.

For each of the 4 key metrics (clause_sibling_gap, section_without_clauses,
article_numbering_gap, article_without_sections), generates one row per anomaly
instance with a stable fingerprint for cross-rebuild reconciliation.

Modes:
  --enumerate  (default) Fresh population — enumerate all anomalies, insert into ledger
  --reconcile            After corpus rebuild — carry forward diagnoses, mark fixes, add new

Usage:
    python3 scripts/populate_anomaly_ledger.py \\
        --corpus-db corpus_index/corpus.duckdb \\
        --ledger-db corpus_index/anomaly_ledger.duckdb

    python3 scripts/populate_anomaly_ledger.py \\
        --corpus-db corpus_index/corpus.duckdb \\
        --reconcile
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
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


DEFAULT_CORPUS_DB = Path("corpus_index/corpus.duckdb")
DEFAULT_LEDGER_DB = Path("corpus_index/anomaly_ledger.duckdb")

# ── Label-to-ordinal conversion (adapted from check_corpus_quality.py) ────

_ROMAN_MAP = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
    "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
    "xi": 11, "xii": 12, "xiii": 13, "xiv": 14, "xv": 15,
    "xvi": 16, "xvii": 17, "xviii": 18, "xix": 19, "xx": 20,
    "xxi": 21, "xxii": 22, "xxiii": 23, "xxiv": 24, "xxv": 25,
}


def _label_ordinal(label: str, level_type: str) -> int | None:
    """Convert a clause label like '(a)' or '(iii)' to an integer ordinal."""
    raw = label.strip().replace("(", "").replace(")", "").replace(" ", "").lower()
    if not raw:
        return None

    if level_type == "alpha":
        if len(raw) == 1 and raw.isalpha():
            return ord(raw) - ord("a") + 1
        return None

    if level_type == "roman":
        return _ROMAN_MAP.get(raw)

    if level_type == "caps":
        up = raw.upper()
        if len(up) == 1 and up.isalpha():
            return ord(up) - ord("A") + 1
        # Could be uppercase roman (I, II, III...)
        return _ROMAN_MAP.get(raw)

    if level_type == "numeric":
        try:
            return int(raw)
        except ValueError:
            return None

    if level_type == "ordinal_word":
        ordinal_map = {
            "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
            "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
        }
        return ordinal_map.get(raw)

    return None


# ── Helpers ───────────────────────────────────────────────────────────

def _anomaly_id(metric_type: str, fingerprint: str) -> str:
    """Generate deterministic anomaly_id: sha256(metric_type + '::' + fingerprint)[:16]."""
    raw = f"{metric_type}::{fingerprint}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _generate_corpus_run_id() -> str:
    """Generate a run identifier from timestamp + git short SHA if available."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            sha = result.stdout.strip()
            return f"{ts}_{sha}"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ts


def _table_exists(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    """Check if a table exists in the database."""
    return name in {r[0] for r in conn.execute("SHOW TABLES").fetchall()}


def _truncate(text: str | None, max_len: int = 200) -> str | None:
    """Truncate text to max_len characters."""
    if text is None:
        return None
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[:max_len - 3] + "..."


# ── Anomaly Enumeration ──────────────────────────────────────────────

AnomalyRow = dict[str, Any]


def _enumerate_clause_sibling_gaps(
    corpus: duckdb.DuckDBPyConnection,
) -> list[AnomalyRow]:
    """Enumerate every clause sibling gap as individual anomaly instances.

    For each sibling group (doc_id, section_number, parent_id, level_type),
    ordered by span_start, emit one anomaly per missing ordinal between
    consecutive clauses.

    Skips (x), (y), (z) in alpha level_type (proviso markers).
    """
    print("  Enumerating clause_sibling_gap anomalies...", file=sys.stderr)

    rows = corpus.execute("""
        SELECT c.doc_id, c.section_number, c.parent_id, c.level_type,
               c.label, c.span_start, c.clause_id,
               LEFT(COALESCE(c.clause_text, ''), 200) AS context_snippet
        FROM clauses c
        WHERE c.is_structural = true
        ORDER BY c.doc_id, c.section_number, c.parent_id, c.level_type, c.span_start
    """).fetchall()

    total_rows = len(rows)
    print(f"    Fetched {total_rows:,} clause rows", file=sys.stderr)

    # Use dict keyed by fingerprint to deduplicate — non-monotonic ordinals
    # within a group (e.g. proviso markers causing out-of-order labels) can
    # produce the same missing ordinal from multiple consecutive pairs.
    seen: dict[str, AnomalyRow] = {}
    prev_key: tuple[str, str, str, str] | None = None
    # Each group element: (ordinal, label, clause_id, context_snippet)
    group: list[tuple[int, str, str, str | None]] = []

    def _flush_group(
        key: tuple[str, str, str, str],
        members: list[tuple[int, str, str, str | None]],
    ) -> None:
        if len(members) < 2:
            return
        doc_id, section_number, parent_id, level_type = key
        for i in range(1, len(members)):
            prev_ord = members[i - 1][0]
            curr_ord = members[i][0]
            diff = curr_ord - prev_ord
            if diff > 1:
                # Emit one anomaly per missing ordinal
                for missing_ord in range(prev_ord + 1, curr_ord):
                    fp = f"{doc_id}::{section_number}::{parent_id}::{level_type}::{missing_ord}"
                    if fp in seen:
                        continue  # Already recorded from an earlier pair
                    seen[fp] = {
                        "anomaly_id": _anomaly_id("clause_sibling_gap", fp),
                        "fingerprint": fp,
                        "metric_type": "clause_sibling_gap",
                        "doc_id": doc_id,
                        "section_number": section_number,
                        "clause_id": None,
                        "article_num": None,
                        "parent_id": parent_id or None,
                        "level_type": level_type,
                        "gap_size": diff - 1,
                        "expected_ordinal": missing_ord,
                        "actual_ordinal": curr_ord,
                        "label": members[i][1],
                        "context_text": _truncate(members[i][3]),
                    }

    for doc_id, sec_num, parent_id, level_type, label, _span, clause_id, ctx in rows:
        key = (doc_id, sec_num, parent_id or "", level_type)

        if key != prev_key:
            if prev_key is not None:
                _flush_group(prev_key, group)
            prev_key = key
            group = []

        # Skip (x), (y), (z) for alpha — proviso markers
        if level_type == "alpha":
            raw = label.strip().replace("(", "").replace(")", "").lower()
            if raw in ("x", "y", "z"):
                continue

        ordinal = _label_ordinal(label, level_type)
        if ordinal is not None:
            group.append((ordinal, label, clause_id, ctx))

    # Flush last group
    if prev_key is not None:
        _flush_group(prev_key, group)

    anomalies = list(seen.values())
    print(f"    Found {len(anomalies):,} clause_sibling_gap anomalies", file=sys.stderr)
    return anomalies


def _enumerate_sections_without_clauses(
    corpus: duckdb.DuckDBPyConnection,
) -> list[AnomalyRow]:
    """Enumerate sections that have no matching clauses.

    Excludes definition sections (heading NOT LIKE '%definition%').
    """
    print("  Enumerating section_without_clauses anomalies...", file=sys.stderr)

    rows = corpus.execute("""
        SELECT s.doc_id, s.section_number, s.heading, s.article_num
        FROM sections s
        LEFT JOIN (
            SELECT DISTINCT doc_id, section_number FROM clauses
            WHERE is_structural = true
        ) c ON s.doc_id = c.doc_id AND s.section_number = c.section_number
        WHERE c.doc_id IS NULL
          AND LOWER(TRIM(s.heading)) NOT LIKE '%definition%'
    """).fetchall()

    anomalies: list[AnomalyRow] = []
    for doc_id, section_number, heading, article_num in rows:
        fp = f"{doc_id}::{section_number}"
        anomalies.append({
            "anomaly_id": _anomaly_id("section_without_clauses", fp),
            "fingerprint": fp,
            "metric_type": "section_without_clauses",
            "doc_id": doc_id,
            "section_number": section_number,
            "clause_id": None,
            "article_num": article_num,
            "parent_id": None,
            "level_type": None,
            "gap_size": None,
            "expected_ordinal": None,
            "actual_ordinal": None,
            "label": None,
            "context_text": _truncate(heading),
        })

    print(f"    Found {len(anomalies):,} section_without_clauses anomalies", file=sys.stderr)
    return anomalies


def _enumerate_article_numbering_gaps(
    corpus: duckdb.DuckDBPyConnection,
) -> list[AnomalyRow]:
    """Enumerate article numbering gaps — one anomaly per missing article number.

    For each doc, find consecutive articles where article_num diff > 1.
    """
    print("  Enumerating article_numbering_gap anomalies...", file=sys.stderr)

    if not _table_exists(corpus, "articles"):
        print("    articles table not found — skipping", file=sys.stderr)
        return []

    rows = corpus.execute("""
        WITH ranked AS (
            SELECT
                doc_id,
                article_num,
                title,
                LAG(article_num) OVER (
                    PARTITION BY doc_id ORDER BY article_num
                ) AS prev_num
            FROM articles
        )
        SELECT doc_id, article_num, prev_num, title
        FROM ranked
        WHERE prev_num IS NOT NULL
          AND article_num - prev_num > 1
        ORDER BY doc_id, article_num
    """).fetchall()

    anomalies: list[AnomalyRow] = []
    for doc_id, article_num, prev_num, title in rows:
        # Emit one anomaly per missing article number
        for missing_num in range(prev_num + 1, article_num):
            fp = f"{doc_id}::{missing_num}"
            anomalies.append({
                "anomaly_id": _anomaly_id("article_numbering_gap", fp),
                "fingerprint": fp,
                "metric_type": "article_numbering_gap",
                "doc_id": doc_id,
                "section_number": None,
                "clause_id": None,
                "article_num": missing_num,
                "parent_id": None,
                "level_type": None,
                "gap_size": article_num - prev_num - 1,
                "expected_ordinal": missing_num,
                "actual_ordinal": article_num,
                "label": None,
                "context_text": _truncate(title),
            })

    print(f"    Found {len(anomalies):,} article_numbering_gap anomalies", file=sys.stderr)
    return anomalies


def _enumerate_articles_without_sections(
    corpus: duckdb.DuckDBPyConnection,
) -> list[AnomalyRow]:
    """Enumerate articles that have no matching sections."""
    print("  Enumerating article_without_sections anomalies...", file=sys.stderr)

    if not _table_exists(corpus, "articles"):
        print("    articles table not found — skipping", file=sys.stderr)
        return []

    rows = corpus.execute("""
        SELECT a.doc_id, a.article_num, a.title
        FROM articles a
        LEFT JOIN (
            SELECT DISTINCT doc_id, article_num FROM sections
            WHERE article_num IS NOT NULL
        ) s ON a.doc_id = s.doc_id AND a.article_num = s.article_num
        WHERE s.doc_id IS NULL
    """).fetchall()

    anomalies: list[AnomalyRow] = []
    for doc_id, article_num, title in rows:
        fp = f"{doc_id}::{article_num}"
        anomalies.append({
            "anomaly_id": _anomaly_id("article_without_sections", fp),
            "fingerprint": fp,
            "metric_type": "article_without_sections",
            "doc_id": doc_id,
            "section_number": None,
            "clause_id": None,
            "article_num": article_num,
            "parent_id": None,
            "level_type": None,
            "gap_size": None,
            "expected_ordinal": None,
            "actual_ordinal": None,
            "label": None,
            "context_text": _truncate(title),
        })

    print(f"    Found {len(anomalies):,} article_without_sections anomalies", file=sys.stderr)
    return anomalies


def _enumerate_all_anomalies(
    corpus: duckdb.DuckDBPyConnection,
) -> list[AnomalyRow]:
    """Enumerate all anomaly types and return combined list."""
    all_anomalies: list[AnomalyRow] = []
    all_anomalies.extend(_enumerate_clause_sibling_gaps(corpus))
    all_anomalies.extend(_enumerate_sections_without_clauses(corpus))
    all_anomalies.extend(_enumerate_article_numbering_gaps(corpus))
    all_anomalies.extend(_enumerate_articles_without_sections(corpus))
    return all_anomalies


# ── Batch Insert ──────────────────────────────────────────────────────

_INSERT_COLS = [
    "anomaly_id", "fingerprint", "metric_type", "doc_id",
    "section_number", "clause_id", "article_num", "parent_id",
    "level_type", "gap_size", "expected_ordinal", "actual_ordinal",
    "label", "context_text", "corpus_run_id",
]

_INSERT_SQL = f"""
    INSERT OR IGNORE INTO anomaly_instances ({', '.join(_INSERT_COLS)})
    VALUES ({', '.join('?' for _ in _INSERT_COLS)})
"""

BATCH_SIZE = 10_000


def _batch_insert(
    ledger: duckdb.DuckDBPyConnection,
    anomalies: list[AnomalyRow],
    corpus_run_id: str,
) -> int:
    """Insert anomalies into the ledger in batches. Returns number of rows inserted."""
    total = len(anomalies)
    inserted = 0

    for batch_start in range(0, total, BATCH_SIZE):
        batch_end = min(batch_start + BATCH_SIZE, total)
        batch = anomalies[batch_start:batch_end]

        params_list: list[list[Any]] = []
        for a in batch:
            params_list.append([
                a["anomaly_id"],
                a["fingerprint"],
                a["metric_type"],
                a["doc_id"],
                a["section_number"],
                a["clause_id"],
                a["article_num"],
                a["parent_id"],
                a["level_type"],
                a["gap_size"],
                a["expected_ordinal"],
                a["actual_ordinal"],
                a["label"],
                a["context_text"],
                corpus_run_id,
            ])

        ledger.executemany(_INSERT_SQL, params_list)
        inserted += len(batch)

        if total > BATCH_SIZE:
            pct = 100 * inserted / total
            print(
                f"    Inserted {inserted:,} / {total:,} ({pct:.1f}%)",
                file=sys.stderr,
            )

    return inserted


# ── Coverage Snapshot ─────────────────────────────────────────────────

METRIC_TYPES = [
    "clause_sibling_gap",
    "section_without_clauses",
    "article_numbering_gap",
    "article_without_sections",
]


def _take_coverage_snapshot(
    ledger: duckdb.DuckDBPyConnection,
    corpus_run_id: str,
) -> list[dict[str, Any]]:
    """Insert coverage snapshot rows and return the data for reporting."""
    snapshots: list[dict[str, Any]] = []

    for mt in METRIC_TYPES:
        row = ledger.execute("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE diagnosis_status NOT IN ('undiagnosed', 'fixed')) AS diagnosed,
                COUNT(*) FILTER (WHERE diagnosis_status = 'fixed') AS fixed,
                COUNT(*) FILTER (WHERE diagnosis_status = 'undiagnosed') AS undiagnosed
            FROM anomaly_instances
            WHERE metric_type = ?
        """, [mt]).fetchone()

        if row is None:
            print(f"  ERROR: no coverage data for metric_type={mt}", file=sys.stderr)
            continue
        total, diagnosed, fixed, undiagnosed = row

        ledger.execute("""
            INSERT INTO coverage_snapshots (
                snapshot_id, corpus_run_id, metric_type,
                total_anomalies, diagnosed_count, fixed_count, undiagnosed_count
            ) VALUES (nextval('coverage_snapshots_seq'), ?, ?, ?, ?, ?, ?)
        """, [corpus_run_id, mt, total, diagnosed, fixed, undiagnosed])

        snapshots.append({
            "metric_type": mt,
            "total": total,
            "diagnosed": diagnosed,
            "fixed": fixed,
            "undiagnosed": undiagnosed,
        })

    return snapshots


# ── Enumerate Mode ────────────────────────────────────────────────────

def _run_enumerate(
    corpus_db: Path,
    ledger_db: Path,
    corpus_run_id: str,
) -> dict[str, Any]:
    """Fresh population: enumerate all anomalies and insert into ledger."""
    print(f"\n  Mode: ENUMERATE (fresh population)", file=sys.stderr)
    print(f"  Corpus: {corpus_db}", file=sys.stderr)
    print(f"  Ledger: {ledger_db}", file=sys.stderr)
    print(f"  Run ID: {corpus_run_id}", file=sys.stderr)

    # Check that ledger is empty or warn
    ledger = duckdb.connect(str(ledger_db))
    existing = ledger.execute("SELECT COUNT(*) FROM anomaly_instances").fetchone()
    if existing and existing[0] > 0:
        print(
            f"\n  WARNING: Ledger already has {existing[0]:,} anomalies. "
            f"Use --reconcile for incremental updates.",
            file=sys.stderr,
        )
        print(f"  Clearing existing anomalies for fresh population...", file=sys.stderr)
        ledger.execute("DELETE FROM anomaly_instances")
    ledger.close()

    # Enumerate from corpus
    t0 = time.monotonic()
    corpus = duckdb.connect(str(corpus_db), read_only=True)
    try:
        all_anomalies = _enumerate_all_anomalies(corpus)
    finally:
        corpus.close()
    enum_time = time.monotonic() - t0

    # Count by type
    counts_by_type: dict[str, int] = {}
    for a in all_anomalies:
        mt = a["metric_type"]
        counts_by_type[mt] = counts_by_type.get(mt, 0) + 1

    print(f"\n  Enumeration complete in {enum_time:.1f}s", file=sys.stderr)
    print(f"  Total anomalies: {len(all_anomalies):,}", file=sys.stderr)
    for mt in METRIC_TYPES:
        print(f"    {mt}: {counts_by_type.get(mt, 0):,}", file=sys.stderr)

    # Insert into ledger
    print(f"\n  Inserting into ledger...", file=sys.stderr)
    t1 = time.monotonic()
    ledger = duckdb.connect(str(ledger_db))
    try:
        inserted = _batch_insert(ledger, all_anomalies, corpus_run_id)
        insert_time = time.monotonic() - t1
        print(f"  Inserted {inserted:,} rows in {insert_time:.1f}s", file=sys.stderr)

        # Coverage snapshot
        print(f"\n  Taking coverage snapshot...", file=sys.stderr)
        snapshots = _take_coverage_snapshot(ledger, corpus_run_id)
        for s in snapshots:
            print(
                f"    {s['metric_type']}: {s['total']:,} total, "
                f"{s['diagnosed']:,} diagnosed, {s['fixed']:,} fixed, "
                f"{s['undiagnosed']:,} undiagnosed",
                file=sys.stderr,
            )
    finally:
        ledger.close()

    return {
        "mode": "enumerate",
        "corpus_db": str(corpus_db),
        "ledger_db": str(ledger_db),
        "corpus_run_id": corpus_run_id,
        "total_anomalies": len(all_anomalies),
        "counts_by_type": counts_by_type,
        "inserted": inserted,
        "enum_time_s": round(enum_time, 2),
        "insert_time_s": round(insert_time, 2),
        "coverage_snapshots": snapshots,
    }


# ── Reconcile Mode ───────────────────────────────────────────────────

def _run_reconcile(
    corpus_db: Path,
    ledger_db: Path,
    corpus_run_id: str,
) -> dict[str, Any]:
    """Reconciliation after corpus rebuild.

    1. Read existing fingerprints from ledger (with diagnosis state)
    2. Enumerate current anomalies from corpus
    3. Fingerprints in BOTH → keep diagnosis, update corpus_run_id
    4. In ledger but NOT in corpus → mark as 'fixed'
    5. In corpus but NOT in ledger → insert as 'undiagnosed'
    6. Take coverage snapshot
    """
    print(f"\n  Mode: RECONCILE (post-rebuild)", file=sys.stderr)
    print(f"  Corpus: {corpus_db}", file=sys.stderr)
    print(f"  Ledger: {ledger_db}", file=sys.stderr)
    print(f"  Run ID: {corpus_run_id}", file=sys.stderr)

    # 1. Read existing fingerprints from ledger
    ledger = duckdb.connect(str(ledger_db))
    existing_rows = ledger.execute("""
        SELECT anomaly_id, fingerprint, metric_type, diagnosis_status
        FROM anomaly_instances
        WHERE diagnosis_status != 'fixed'
    """).fetchall()
    ledger.close()

    existing_fps: dict[str, tuple[str, str, str]] = {}  # fp -> (anomaly_id, metric_type, status)
    for aid, fp, mt, status in existing_rows:
        existing_fps[fp] = (aid, mt, status)

    print(f"  Existing active anomalies in ledger: {len(existing_fps):,}", file=sys.stderr)

    # 2. Enumerate current anomalies from corpus
    t0 = time.monotonic()
    corpus = duckdb.connect(str(corpus_db), read_only=True)
    try:
        current_anomalies = _enumerate_all_anomalies(corpus)
    finally:
        corpus.close()
    enum_time = time.monotonic() - t0

    current_fps: dict[str, AnomalyRow] = {}
    for a in current_anomalies:
        current_fps[a["fingerprint"]] = a

    print(f"  Current anomalies from corpus: {len(current_fps):,}", file=sys.stderr)

    # 3. Classify into: still_present, fixed, new
    still_present = set(existing_fps.keys()) & set(current_fps.keys())
    fixed_fps = set(existing_fps.keys()) - set(current_fps.keys())
    new_fps = set(current_fps.keys()) - set(existing_fps.keys())

    print(f"  Still present: {len(still_present):,}", file=sys.stderr)
    print(f"  Fixed (no longer in corpus): {len(fixed_fps):,}", file=sys.stderr)
    print(f"  New anomalies: {len(new_fps):,}", file=sys.stderr)

    # Apply changes to ledger
    t1 = time.monotonic()
    ledger = duckdb.connect(str(ledger_db))
    try:
        now = datetime.now(timezone.utc).isoformat()

        # 3a. Still present — update corpus_run_id
        if still_present:
            fps_list = list(still_present)
            for batch_start in range(0, len(fps_list), BATCH_SIZE):
                batch = fps_list[batch_start:batch_start + BATCH_SIZE]
                placeholders = ", ".join("?" for _ in batch)
                ledger.execute(
                    f"""
                    UPDATE anomaly_instances
                    SET corpus_run_id = ?
                    WHERE fingerprint IN ({placeholders})
                    """,
                    [corpus_run_id] + batch,
                )
            print(f"  Updated corpus_run_id for {len(still_present):,} persisting anomalies", file=sys.stderr)

        # 4. Fixed — mark as fixed
        if fixed_fps:
            fps_list = list(fixed_fps)
            for batch_start in range(0, len(fps_list), BATCH_SIZE):
                batch = fps_list[batch_start:batch_start + BATCH_SIZE]
                placeholders = ", ".join("?" for _ in batch)
                ledger.execute(
                    f"""
                    UPDATE anomaly_instances
                    SET diagnosis_status = 'fixed',
                        fixed_at = ?,
                        corpus_run_id = ?
                    WHERE fingerprint IN ({placeholders})
                    """,
                    [now, corpus_run_id] + batch,
                )
            print(f"  Marked {len(fixed_fps):,} anomalies as fixed", file=sys.stderr)

        # 5. New — insert as undiagnosed
        if new_fps:
            new_anomalies = [current_fps[fp] for fp in new_fps]
            inserted = _batch_insert(ledger, new_anomalies, corpus_run_id)
            print(f"  Inserted {inserted:,} new anomalies", file=sys.stderr)
        else:
            inserted = 0

        # 6. Coverage snapshot
        print(f"\n  Taking coverage snapshot...", file=sys.stderr)
        snapshots = _take_coverage_snapshot(ledger, corpus_run_id)
        for s in snapshots:
            print(
                f"    {s['metric_type']}: {s['total']:,} total, "
                f"{s['diagnosed']:,} diagnosed, {s['fixed']:,} fixed, "
                f"{s['undiagnosed']:,} undiagnosed",
                file=sys.stderr,
            )

    finally:
        ledger.close()

    reconcile_time = time.monotonic() - t1

    # Count by type for new
    new_by_type: dict[str, int] = {}
    for fp in new_fps:
        mt = current_fps[fp]["metric_type"]
        new_by_type[mt] = new_by_type.get(mt, 0) + 1

    return {
        "mode": "reconcile",
        "corpus_db": str(corpus_db),
        "ledger_db": str(ledger_db),
        "corpus_run_id": corpus_run_id,
        "existing_active": len(existing_fps),
        "current_from_corpus": len(current_fps),
        "still_present": len(still_present),
        "marked_fixed": len(fixed_fps),
        "new_inserted": inserted,
        "new_by_type": new_by_type,
        "enum_time_s": round(enum_time, 2),
        "reconcile_time_s": round(reconcile_time, 2),
        "coverage_snapshots": snapshots,
    }


# ── CLI ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Populate anomaly ledger from corpus.duckdb",
    )
    parser.add_argument(
        "--corpus-db",
        type=Path,
        default=DEFAULT_CORPUS_DB,
        help=f"Path to corpus DuckDB (default: {DEFAULT_CORPUS_DB})",
    )
    parser.add_argument(
        "--ledger-db",
        type=Path,
        default=DEFAULT_LEDGER_DB,
        help=f"Path to anomaly ledger DuckDB (default: {DEFAULT_LEDGER_DB})",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        default=False,
        help="Reconcile mode: carry forward diagnoses, mark fixes, add new",
    )
    args = parser.parse_args()

    corpus_db: Path = args.corpus_db.resolve()
    ledger_db: Path = args.ledger_db.resolve()

    # Validate paths
    if not corpus_db.exists():
        print(f"ERROR: Corpus DB not found: {corpus_db}", file=sys.stderr)
        sys.exit(2)
    if not ledger_db.exists():
        print(f"ERROR: Ledger DB not found: {ledger_db}", file=sys.stderr)
        print(
            "  Run: python3 scripts/create_anomaly_ledger.py first",
            file=sys.stderr,
        )
        sys.exit(2)

    corpus_run_id = _generate_corpus_run_id()

    if args.reconcile:
        result = _run_reconcile(corpus_db, ledger_db, corpus_run_id)
    else:
        result = _run_enumerate(corpus_db, ledger_db, corpus_run_id)

    print(f"\n  Done.", file=sys.stderr)
    _dump_json(result)


if __name__ == "__main__":
    main()
