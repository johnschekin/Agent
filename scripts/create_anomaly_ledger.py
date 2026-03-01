#!/usr/bin/env python3
"""Create the anomaly ledger DuckDB — a persistent store for structural anomalies.

The ledger survives corpus rebuilds and tracks every detected anomaly through its
lifecycle: undiagnosed -> auto_diagnosed/manually_diagnosed -> fixed/wont_fix.

Three tables:
  1) anomaly_instances  — one row per detected anomaly
  2) diagnosis_rules    — auto-classifier rules (priority-ordered)
  3) coverage_snapshots — per-build progress tracking

Usage:
    python3 scripts/create_anomaly_ledger.py
    python3 scripts/create_anomaly_ledger.py --db corpus_index/anomaly_ledger.duckdb
"""
from __future__ import annotations

import argparse
import json
import sys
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


DEFAULT_DB_PATH = Path("corpus_index/anomaly_ledger.duckdb")


# ── Schema DDL ───────────────────────────────────────────────────────

CREATE_ANOMALY_INSTANCES = """
CREATE TABLE IF NOT EXISTS anomaly_instances (
    anomaly_id           TEXT PRIMARY KEY,
    fingerprint          TEXT NOT NULL,
    metric_type          TEXT NOT NULL,
    doc_id               TEXT NOT NULL,
    section_number       TEXT,
    clause_id            TEXT,
    article_num          INTEGER,
    parent_id            TEXT,
    level_type           TEXT,
    gap_size             INTEGER,
    expected_ordinal     INTEGER,
    actual_ordinal       INTEGER,
    label                TEXT,
    context_text         TEXT,
    corpus_run_id        TEXT,
    detected_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    diagnosis_status     TEXT NOT NULL DEFAULT 'undiagnosed',
    diagnosis_category   TEXT,
    diagnosis_subcategory TEXT,
    diagnosis_confidence DOUBLE,
    diagnosed_by         TEXT,
    diagnosed_at         TIMESTAMP,
    diagnosis_notes      TEXT,
    fix_commit           TEXT,
    fix_verified_in_run  TEXT,
    fixed_at             TIMESTAMP
)
"""

CREATE_DIAGNOSIS_RULES = """
CREATE TABLE IF NOT EXISTS diagnosis_rules (
    rule_id              TEXT PRIMARY KEY,
    rule_name            TEXT NOT NULL,
    metric_type          TEXT NOT NULL,
    priority             INTEGER NOT NULL,
    match_level_type     TEXT,
    match_label_regex    TEXT,
    match_context_regex  TEXT,
    diagnosis_category   TEXT NOT NULL,
    diagnosis_subcategory TEXT NOT NULL,
    confidence           DOUBLE NOT NULL,
    rationale            TEXT
)
"""

CREATE_COVERAGE_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS coverage_snapshots (
    snapshot_id          INTEGER PRIMARY KEY,
    corpus_run_id        TEXT NOT NULL,
    snapshot_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    metric_type          TEXT NOT NULL,
    total_anomalies      INTEGER NOT NULL,
    diagnosed_count      INTEGER NOT NULL,
    fixed_count          INTEGER NOT NULL,
    undiagnosed_count    INTEGER NOT NULL
)
"""

# DuckDB doesn't support AUTOINCREMENT directly — we use a SEQUENCE for snapshot_id.
CREATE_SNAPSHOT_SEQUENCE = """
CREATE SEQUENCE IF NOT EXISTS coverage_snapshots_seq START 1
"""


# ── Seed data ────────────────────────────────────────────────────────

SEED_DIAGNOSIS_RULES: list[dict[str, Any]] = [
    # ── parser_error rules ──────────────────────────────────────────
    {
        "rule_id": "P0_multi_doc_conflation",
        "rule_name": "Multi-document conflation",
        "metric_type": "article_numbering_gap",
        "priority": 10,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P0",
        "confidence": 0.7,
        "rationale": "Parser merged multiple documents into one, causing article numbering resets",
    },
    {
        "rule_id": "P1_toc_body_confusion",
        "rule_name": "TOC/body confusion",
        "metric_type": "section_without_clauses",
        "priority": 10,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P1",
        "confidence": 0.6,
        "rationale": "Parser treated table of contents entries as actual sections",
    },
    {
        "rule_id": "P2_ocr_signal5_fp",
        "rule_name": "OCR Signal-5 false positive",
        "metric_type": "clause_sibling_gap",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P2",
        "confidence": 0.5,
        "rationale": "OCR-induced noise triggered false clause detection",
    },
    {
        "rule_id": "P3a_inline_proviso",
        "rule_name": "Inline proviso (x)(y)(z)",
        "metric_type": "clause_sibling_gap",
        "priority": 10,
        "match_level_type": "alpha",
        "match_label_regex": r"\([xyz]\)",
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P3a",
        "confidence": 0.95,
        "rationale": "Proviso markers (x)(y)(z) parsed as clause siblings, creating false gaps",
    },
    {
        "rule_id": "P3b_numeric_temporal",
        "rule_name": "Numeric temporal reference",
        "metric_type": "clause_sibling_gap",
        "priority": 20,
        "match_level_type": "numeric",
        "match_label_regex": None,
        "match_context_regex": r"(?i)(day|month|year|business|calendar|period)",
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P3b",
        "confidence": 0.85,
        "rationale": "Temporal numeric references (e.g. '30 days') parsed as clause labels",
    },
    {
        "rule_id": "P3c_crossref_suffix",
        "rule_name": "Cross-reference suffix",
        "metric_type": "clause_sibling_gap",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(section|clause|paragraph|article)\s+\d",
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P3c",
        "confidence": 0.8,
        "rationale": "Cross-reference suffixes parsed as clause labels",
    },
    {
        "rule_id": "P3d_plural_marker",
        "rule_name": "Plural marker",
        "metric_type": "clause_sibling_gap",
        "priority": 15,
        "match_level_type": "alpha",
        "match_label_regex": r"\(s\)",
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P3d",
        "confidence": 0.95,
        "rationale": "Plural marker '(s)' parsed as clause label",
    },
    {
        "rule_id": "P4_inline_enum_promotion",
        "rule_name": "Inline enumeration promoted to clause",
        "metric_type": "clause_sibling_gap",
        "priority": 30,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(and|or)\s*\(",
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P4",
        "confidence": 0.7,
        "rationale": "Inline enumeration (e.g. '(1) ... and (2) ...') promoted to clause level",
    },
    {
        "rule_id": "P5_depth_level_rigidity",
        "rule_name": "Depth/level type rigidity mismatch",
        "metric_type": "clause_sibling_gap",
        "priority": 30,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P5",
        "confidence": 0.6,
        "rationale": "Parser enforced rigid depth-to-level_type mapping that doesn't match document conventions",
    },
    {
        "rule_id": "P6_article_detection_gap",
        "rule_name": "Article detection gap",
        "metric_type": "article_numbering_gap",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P6",
        "confidence": 0.7,
        "rationale": "Parser failed to detect an article heading, causing numbering gap",
    },
    # ── legitimate_structure rules ──────────────────────────────────
    {
        "rule_id": "L1_reserved_placeholder",
        "rule_name": "Reserved/placeholder section",
        "metric_type": "section_without_clauses",
        "priority": 10,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(reserved|intentionally\s+(left\s+)?blank|not\s+used|\[reserved\])",
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L1",
        "confidence": 0.95,
        "rationale": "Section is explicitly reserved or left blank",
    },
    {
        "rule_id": "L2_single_paragraph",
        "rule_name": "Single-paragraph section",
        "metric_type": "section_without_clauses",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L2",
        "confidence": 0.7,
        "rationale": "Section has only a single paragraph with no sub-clauses",
    },
    {
        "rule_id": "L3_boilerplate_misc",
        "rule_name": "Boilerplate/miscellaneous section",
        "metric_type": "section_without_clauses",
        "priority": 30,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(governing\s+law|counterpart|entire\s+agreement|waiver|amendment|notice)",
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L3",
        "confidence": 0.8,
        "rationale": "Short boilerplate section that genuinely has no sub-clauses",
    },
    {
        "rule_id": "L4_basket_section",
        "rule_name": "Basket/exception section",
        "metric_type": "clause_sibling_gap",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(basket|exception|carve.?out|exclusion)",
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L4",
        "confidence": 0.75,
        "rationale": "Section contains baskets/exceptions with intentional numbering gaps",
    },
    {
        "rule_id": "L5_genuine_label_skip",
        "rule_name": "Genuine label skip in document",
        "metric_type": "clause_sibling_gap",
        "priority": 40,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L5",
        "confidence": 0.5,
        "rationale": "Document intentionally skips a label (e.g. no (d) between (c) and (e))",
    },
    {
        "rule_id": "L6_definition_section",
        "rule_name": "Definition section",
        "metric_type": "section_without_clauses",
        "priority": 10,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(definition|defined\s+term|interpretation)",
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L6",
        "confidence": 0.9,
        "rationale": "Definition sections hold defined terms, not clause trees",
    },
    {
        "rule_id": "P3e_numeric_reference_fp",
        "rule_name": "Numeric reference false positive",
        "metric_type": "clause_sibling_gap",
        "priority": 35,
        "match_level_type": "numeric",
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "parser_error",
        "diagnosis_subcategory": "P3e",
        "confidence": 0.55,
        "rationale": "Numeric references (dollar amounts, percentages, statutory refs) parsed as clause labels",
    },
    {
        "rule_id": "L7_minimal_article",
        "rule_name": "Minimal-structure article",
        "metric_type": "article_without_sections",
        "priority": 20,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": None,
        "diagnosis_category": "legitimate_structure",
        "diagnosis_subcategory": "L7",
        "confidence": 0.55,
        "rationale": "Legitimate single-paragraph article with no subsections",
    },
    # ── document_artifact rules ─────────────────────────────────────
    {
        "rule_id": "D1_multi_doc_subsidiary",
        "rule_name": "Multi-document subsidiary",
        "metric_type": "article_numbering_gap",
        "priority": 15,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(exhibit|schedule|annex|appendix|subsidiary|supplement)",
        "diagnosis_category": "document_artifact",
        "diagnosis_subcategory": "D1",
        "confidence": 0.8,
        "rationale": "Anomaly caused by subsidiary document appended to main document",
    },
    {
        "rule_id": "D2_amendment_skeleton",
        "rule_name": "Amendment skeleton",
        "metric_type": "article_without_sections",
        "priority": 10,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(amendment|restate|supplement|modification)",
        "diagnosis_category": "document_artifact",
        "diagnosis_subcategory": "D2",
        "confidence": 0.85,
        "rationale": "Amendment documents have skeletal article structure without full sections",
    },
    {
        "rule_id": "D3_exhibit_schedule",
        "rule_name": "Exhibit/schedule artifact",
        "metric_type": "section_without_clauses",
        "priority": 15,
        "match_level_type": None,
        "match_label_regex": None,
        "match_context_regex": r"(?i)(exhibit|schedule|annex|appendix|attachment)",
        "diagnosis_category": "document_artifact",
        "diagnosis_subcategory": "D3",
        "confidence": 0.8,
        "rationale": "Section is part of an exhibit/schedule with different structure conventions",
    },
]


# ── Core logic ───────────────────────────────────────────────────────

def _table_exists(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    """Check if a table already exists in the database."""
    return name in {r[0] for r in conn.execute("SHOW TABLES").fetchall()}


def _sequence_exists(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    """Check if a sequence already exists in the database."""
    result = conn.execute(
        "SELECT COUNT(*) FROM duckdb_sequences() WHERE sequence_name = ?", [name]
    ).fetchone()
    return result is not None and result[0] > 0


def _create_schema(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Create all tables and sequences. Returns status for each object."""
    status: dict[str, str] = {}

    # Tables
    for name, ddl in [
        ("anomaly_instances", CREATE_ANOMALY_INSTANCES),
        ("diagnosis_rules", CREATE_DIAGNOSIS_RULES),
        ("coverage_snapshots", CREATE_COVERAGE_SNAPSHOTS),
    ]:
        existed = _table_exists(conn, name)
        conn.execute(ddl)
        status[name] = "already_existed" if existed else "created"

    # Sequence for coverage_snapshots auto-increment
    seq_existed = _sequence_exists(conn, "coverage_snapshots_seq")
    conn.execute(CREATE_SNAPSHOT_SEQUENCE)
    status["coverage_snapshots_seq"] = "already_existed" if seq_existed else "created"

    return status


def _seed_diagnosis_rules(conn: duckdb.DuckDBPyConnection) -> int:
    """Seed diagnosis_rules with initial rules. Returns number of new rows inserted."""
    count_before = conn.execute("SELECT COUNT(*) FROM diagnosis_rules").fetchone()[0]  # type: ignore[index]

    for rule in SEED_DIAGNOSIS_RULES:
        # ON CONFLICT DO NOTHING — idempotent
        conn.execute(
            """
            INSERT INTO diagnosis_rules (
                rule_id, rule_name, metric_type, priority,
                match_level_type, match_label_regex, match_context_regex,
                diagnosis_category, diagnosis_subcategory, confidence, rationale
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (rule_id) DO NOTHING
            """,
            [
                rule["rule_id"],
                rule["rule_name"],
                rule["metric_type"],
                rule["priority"],
                rule["match_level_type"],
                rule["match_label_regex"],
                rule["match_context_regex"],
                rule["diagnosis_category"],
                rule["diagnosis_subcategory"],
                rule["confidence"],
                rule["rationale"],
            ],
        )

    count_after = conn.execute("SELECT COUNT(*) FROM diagnosis_rules").fetchone()[0]  # type: ignore[index]
    return count_after - count_before


def _get_table_counts(conn: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Get row counts for all tables."""
    counts: dict[str, int] = {}
    for table in ("anomaly_instances", "diagnosis_rules", "coverage_snapshots"):
        if _table_exists(conn, table):
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = row[0] if row else 0  # type: ignore[index]
        else:
            counts[table] = 0
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create the anomaly ledger DuckDB schema and seed diagnosis rules",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Path to anomaly ledger DuckDB (default: {DEFAULT_DB_PATH})",
    )
    args = parser.parse_args()

    db_path: Path = args.db.resolve()

    # Ensure parent directory exists
    db_path.parent.mkdir(parents=True, exist_ok=True)

    is_new_db = not db_path.exists()
    print(
        f"{'Creating' if is_new_db else 'Opening'} anomaly ledger: {db_path}",
        file=sys.stderr,
    )

    conn = duckdb.connect(str(db_path))
    try:
        # 1. Create schema
        schema_status = _create_schema(conn)
        for obj_name, obj_status in schema_status.items():
            print(f"  {obj_name}: {obj_status}", file=sys.stderr)

        # 2. Seed diagnosis rules
        rules_inserted = _seed_diagnosis_rules(conn)
        print(
            f"  diagnosis_rules: {rules_inserted} new rules seeded"
            f" ({len(SEED_DIAGNOSIS_RULES)} total defined)",
            file=sys.stderr,
        )

        # 3. Final counts
        counts = _get_table_counts(conn)
        print(f"\n  Table row counts:", file=sys.stderr)
        for table, count in counts.items():
            print(f"    {table}: {count:,}", file=sys.stderr)

    finally:
        conn.close()

    # Structured JSON to stdout
    summary: dict[str, Any] = {
        "db_path": str(db_path),
        "is_new_db": is_new_db,
        "schema": schema_status,
        "rules_seeded": rules_inserted,
        "total_rules_defined": len(SEED_DIAGNOSIS_RULES),
        "table_counts": counts,
    }
    _dump_json(summary)


if __name__ == "__main__":
    main()
