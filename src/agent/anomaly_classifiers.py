"""Auto-diagnosis classifiers for structural anomalies in the anomaly ledger.

Each classifier examines an undiagnosed anomaly (as a dict) and returns a
ClassifierResult if the anomaly matches its pattern, or None otherwise.

Classifiers are priority-ordered: lower priority numbers run first, and
the first match wins.

Usage:
    from agent.anomaly_classifiers import get_classifiers, classify_anomaly

    classifiers = get_classifiers()
    result = classify_anomaly(anomaly_dict, classifiers)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol


# ── Contracts ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ClassifierResult:
    """Result of a successful classification."""

    matched: bool
    diagnosis_category: str        # parser_error | legitimate_structure | document_artifact
    diagnosis_subcategory: str     # P3a, L1, etc.
    confidence: float              # 0.0-1.0
    rationale: str                 # explanation for this specific match


class AnomalyClassifier(Protocol):
    """Protocol for anomaly classifiers."""

    rule_id: str
    priority: int
    metric_type: str  # which anomaly type this classifier handles

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        """Return ClassifierResult if this classifier matches, None otherwise."""
        ...


# ── Helpers ──────────────────────────────────────────────────────────

def _ctx(anomaly: dict[str, Any]) -> str:
    """Get context_text, defaulting to empty string."""
    return anomaly.get("context_text") or ""


def _label(anomaly: dict[str, Any]) -> str:
    """Get label, defaulting to empty string."""
    return anomaly.get("label") or ""


# ── Compiled regex patterns (module-level for performance) ───────────

_RE_TEMPORAL = re.compile(
    r"(?i)\b(day|month|year|business|calendar|period|quarter|annual|maturity|date|interest)\b"
)
_RE_PROVISO = re.compile(
    r"(?i)(provided\s+that|except\s+that|subject\s+to|so\s+long\s+as)"
)
_RE_XREF = re.compile(
    r"(?i)(Section|Clause|Article|Paragraph)\s+\d"
)
_RE_RESERVED = re.compile(
    r"(?i)\b(Reserved|Intentionally|Not\s+Used)\b|\[Reserved\]|\[Intentionally"
)
_RE_DEFINITION = re.compile(
    r"(?i)\b(Definition|Defined\s+Term|Interpretation)\b"
)
_RE_BOILERPLATE = re.compile(
    r"(?i)\b(Miscellaneous|Notices|Counterpart|Governing\s+Law|Entire\s+Agreement"
    r"|Severability|Waiver|Amendment)\b"
)
_RE_AMENDMENT = re.compile(
    r"(?i)\b(Amendment|Supplement|Restatement|Modification)\b"
)
_RE_EXHIBIT = re.compile(
    r"(?i)\b(Exhibit|Schedule|Annex|Appendix)\b"
)
_RE_CLAUSE_LABELS = re.compile(r"\([abci]\)")
_RE_BODY_START_WORDS = re.compile(
    r"(?i)^(the|each|any|all|for|such|with|if|no|in|on|at)\b"
)
_RE_CLAUSE_MARKERS = re.compile(
    r"(?i)\b(shall|means|herein|hereby|hereinafter)\b"
)
_RE_LETTERSPACE = re.compile(r"(?:[A-Z]\s){3,}[A-Z]")
_RE_NON_CORPORATE_ENTITY = re.compile(
    r"(?i)\b(trust|fund|city|county|state|university|hospital|authority"
    r"|government|municipality|district)\b"
)
_BORROWER_NOISE_WORDS = frozenset({"the", "each", "collectively", "s"})

# ── Extended regex patterns for expanded classifiers ──────────────
_RE_PROVISO_BROAD = re.compile(
    r"(?i)(provided\s+that|provided,?\s+however|except\s+that|subject\s+to"
    r"|so\s+long\s+as|notwithstanding|unless\s|;\s*provided|,\s*provided)"
)
_RE_XREF_BROAD = re.compile(
    r"(?i)(section|clause|article|paragraph|subsection)\s+[\d\w]"
)
_RE_TEMPORAL_BROAD = re.compile(
    r"(?i)\b(day|month|year|week|quarter|annual|period|calendar|business"
    r"|interest|maturity|date|closing|expiry|expiration|anniversary"
    r"|termination|fiscal|semi-annual)\b"
)
# Common temporal numbers that appear in financial/legal text
_TEMPORAL_ORDINALS = frozenset({
    5, 7, 10, 12, 14, 15, 20, 21, 28, 30, 31,
    45, 60, 90, 120, 180, 270, 360, 365,
})


# ── Classifier Implementations ──────────────────────────────────────

class P3bTemporalClassifier:
    """Numeric temporal value parsed as clause label."""

    rule_id = "P3b_temporal"
    priority = 20
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "numeric":
            return None
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_TEMPORAL.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3b",
            confidence=0.85,
            rationale=f"Temporal phrase near clause boundary — parser likely created false "
            f"boundary at temporal marker: '{ctx[:80]}...'",
        )


class P3aProvisoClassifier:
    """Proviso `(x)/(y)/(z)` context — high alpha ordinals in proviso context."""

    rule_id = "P3a_proviso"
    priority = 30
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "alpha":
            return None
        expected = anomaly.get("expected_ordinal")
        if expected is None:
            return None
        # x=24, y=25, z=26
        if expected < 24:
            return None
        ctx = _ctx(anomaly)
        # Match if expected_ordinal in {24, 25, 26} (proviso range) OR
        # context matches proviso patterns
        if expected in (24, 25, 26):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P3a",
                confidence=0.95,
                rationale=f"Proviso marker ordinal {expected} (x/y/z range) "
                f"likely parsed as clause label",
            )
        if ctx and _RE_PROVISO.search(ctx):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P3a",
                confidence=0.90,
                rationale=f"High alpha ordinal ({expected}) with proviso context: "
                f"'{ctx[:60]}...'",
            )
        return None


class P3cXrefClassifier:
    """Cross-reference suffix parsed as clause label."""

    rule_id = "P3c_xref"
    priority = 35
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_XREF.search(ctx):
            return None
        gap_size = anomaly.get("gap_size") or 0
        if gap_size > 3:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3c",
            confidence=0.70,
            rationale=f"Cross-reference in context — parser likely misidentified xref ordinal "
            f"as clause boundary (gap_size={gap_size}): '{ctx[:80]}...'",
        )


class P0MultiDocClassifier:
    """Multi-document conflation — article_num > 15 or gap_size > 5."""

    rule_id = "P0_multi_doc"
    priority = 50
    metric_type = "article_numbering_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        article_num = anomaly.get("article_num")
        gap_size = anomaly.get("gap_size") or 0
        if article_num is not None and article_num > 15:
            return ClassifierResult(
                matched=True,
                diagnosis_category="document_artifact",
                diagnosis_subcategory="D3",
                confidence=0.80,
                rationale=f"Article {article_num} > 15 suggests multi-document "
                f"appendix structure (gap_size={gap_size})",
            )
        if gap_size > 5:
            return ClassifierResult(
                matched=True,
                diagnosis_category="document_artifact",
                diagnosis_subcategory="D3",
                confidence=0.75,
                rationale=f"Large article gap (gap_size={gap_size}) suggests "
                f"multi-document appendix structure",
            )
        return None


class P0MultiDocAwsClassifier:
    """Multi-doc: articles without sections in docs that have article numbering gaps.

    This classifier requires cross-anomaly context: it checks if the
    same doc_id has article_numbering_gap anomalies. If so, high article
    numbers are likely from a conflated subsidiary document.

    Must be initialized with the set of doc_ids that have article_numbering_gap
    anomalies and their max "normal" article numbers.
    """

    rule_id = "P0_multi_doc_aws"
    priority = 55
    metric_type = "article_without_sections"

    def __init__(self, docs_with_article_gaps: set[str] | None = None) -> None:
        self._docs_with_article_gaps: set[str] = docs_with_article_gaps or set()

    def set_docs_with_article_gaps(self, doc_ids: set[str]) -> None:
        """Set the doc_ids that have article_numbering_gap anomalies."""
        self._docs_with_article_gaps = doc_ids

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        doc_id = anomaly.get("doc_id", "")
        if doc_id not in self._docs_with_article_gaps:
            return None
        article_num = anomaly.get("article_num")
        if article_num is not None and article_num > 15:
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P0",
                confidence=0.75,
                rationale=f"Article {article_num} without sections in doc "
                f"with article numbering gaps — likely multi-doc conflation",
            )
        return None


class P1TocClassifier:
    """TOC/body confusion — heading looks like a TOC artifact, not real content.

    Only matches headings that are genuinely TOC-like: empty headings,
    bare numbers/dotted numbers (e.g. "1.01", "2"), or very short
    non-alphabetic headings.  Most short headings (e.g. "Solvency",
    "Reinstatement") are legitimate section titles and should fall
    through to L2SingleParaClassifier instead.
    """

    rule_id = "P1_toc"
    priority = 60
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            # Empty heading is suspicious — might be a TOC artifact
            return ClassifierResult(
                matched=True,
                diagnosis_category="legitimate_structure",
                diagnosis_subcategory="L23",
                confidence=0.60,
                rationale="Table of Contents section — no clauses expected in index/ToC",
            )
        if len(ctx) >= 30:
            return None
        # Don't steal from more-specific classifiers
        if _RE_RESERVED.search(ctx):
            return None
        if _RE_DEFINITION.search(ctx):
            return None
        if _RE_EXHIBIT.search(ctx):
            return None
        if _RE_BOILERPLATE.search(ctx):
            return None
        # Only classify as P1 if heading looks like a TOC entry:
        # bare numbers, dotted numbers, or very short non-word headings
        stripped = ctx.strip()
        # Bare number or dotted number (e.g., "1.01", "2", "10.3")
        if re.match(r'^[\d.]+$', stripped):
            return ClassifierResult(
                matched=True,
                diagnosis_category="legitimate_structure",
                diagnosis_subcategory="L23",
                confidence=0.70,
                rationale="Table of Contents section — no clauses expected in index/ToC",
            )
        # Very short non-alphabetic heading (< 5 chars)
        if len(stripped) < 5 and stripped and not stripped[0].isalpha():
            return ClassifierResult(
                matched=True,
                diagnosis_category="legitimate_structure",
                diagnosis_subcategory="L23",
                confidence=0.60,
                rationale="Table of Contents section — no clauses expected in index/ToC",
            )
        # Otherwise, this is likely a legitimate short section heading
        return None


class L1ReservedClassifier:
    """Reserved placeholder section."""

    rule_id = "L1_reserved"
    priority = 70
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_RESERVED.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L1",
            confidence=0.95,
            rationale=f"Section is reserved/placeholder: '{ctx}'",
        )


class L6DefinitionClassifier:
    """Definition section — holds defined terms, not clause trees."""

    rule_id = "L6_definition"
    priority = 75
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_DEFINITION.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L6",
            confidence=0.90,
            rationale=f"Definition/interpretation section: '{ctx}'",
        )


class L2SingleParaClassifier:
    """Single-paragraph section — no clause labels found in context.

    Runs at priority 55 (before P1 at 60) so that legitimate short
    section headings like "Solvency" or "Reinstatement" are classified
    as L2 first, leaving P1 to catch only genuine TOC artifacts.

    Excludes headings that match more specific classifiers (boilerplate,
    exhibit) so those can be caught at their own priority level.
    """

    rule_id = "L2_single_para"
    priority = 55
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        # Check that context doesn't contain clause labels like (a), (b), (i)
        if _RE_CLAUSE_LABELS.search(ctx):
            return None
        # Don't steal from more-specific classifiers that run later
        if _RE_BOILERPLATE.search(ctx):
            return None
        if _RE_EXHIBIT.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L2",
            confidence=0.70,
            rationale=f"Section has no clause labels in context — "
            f"likely single-paragraph: '{ctx[:60]}'",
        )


class L3BoilerplateClassifier:
    """Boilerplate section — common boilerplate heading patterns."""

    rule_id = "L3_boilerplate"
    priority = 90
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_BOILERPLATE.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L3",
            confidence=0.80,
            rationale=f"Boilerplate section heading: '{ctx}'",
        )


class D2AmendmentClassifier:
    """Amendment skeleton — articles without sections in amendment documents."""

    rule_id = "D2_amendment"
    priority = 95
    metric_type = "article_without_sections"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_AMENDMENT.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="document_artifact",
            diagnosis_subcategory="D2",
            confidence=0.85,
            rationale=f"Amendment skeleton article: '{ctx}'",
        )


class D3ExhibitClassifier:
    """Exhibit/schedule artifact for section_without_clauses."""

    rule_id = "D3_exhibit"
    priority = 100
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_EXHIBIT.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="document_artifact",
            diagnosis_subcategory="D3",
            confidence=0.80,
            rationale=f"Exhibit/schedule section: '{ctx}'",
        )


# ── Expanded Classifiers (higher priority = lower precedence) ──────


class P3aProvisoBroadClassifier:
    """Proviso pattern in context for alpha-level gaps at ANY ordinal.

    Broader than the original P3a which required expected_ordinal >= 24.
    """

    rule_id = "P3a_proviso_broad"
    priority = 105
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "alpha":
            return None
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_PROVISO_BROAD.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3a",
            confidence=0.55,
            rationale=f"Proviso clause in gap context — parser likely misidentified "
            f"proviso as new clause boundary at ordinal "
            f"{anomaly.get('expected_ordinal')}: '{ctx[:80]}...'",
        )


class P3cXrefBroadClassifier:
    """Cross-reference in context — any level_type, no gap_size limit.

    Broader than the original P3c which required gap_size <= 3.
    """

    rule_id = "P3c_xref_broad"
    priority = 110
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if not _RE_XREF_BROAD.search(ctx):
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3c",
            confidence=0.60,
            rationale=f"Cross-reference in clause context — parser likely misidentified "
            f"xref ordinal as clause boundary ({anomaly.get('level_type')} "
            f"level, gap_size={anomaly.get('gap_size')})",
        )


class P3bTemporalBroadClassifier:
    """Expanded temporal patterns for numeric gaps.

    Matches broader temporal vocabulary and common temporal ordinals
    (e.g. 30, 60, 90, 365) that the original P3b missed.
    """

    rule_id = "P3b_temporal_broad"
    priority = 115
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "numeric":
            return None
        ctx = _ctx(anomaly)
        expected = anomaly.get("expected_ordinal")

        # Match if context has temporal language
        if ctx and _RE_TEMPORAL_BROAD.search(ctx):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P3b",
                confidence=0.75,
                rationale=f"Temporal phrase in clause context — parser likely created "
                f"false boundary at temporal marker: '{ctx[:80]}...'",
            )

        # Match if expected_ordinal is a common temporal number
        if expected is not None and expected in _TEMPORAL_ORDINALS:
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P3b",
                confidence=0.70,
                rationale=f"Numeric ordinal {expected} is a common temporal number — "
                f"parser likely mistook date/period value for clause label",
            )

        return None


class P3eNumericRefClassifier:
    """Numeric reference false positive — remaining numeric gaps.

    Catches numeric labels in financial context (dollar amounts,
    percentages, statutory references) with moderate gaps.
    """

    rule_id = "P3e_numeric_ref"
    priority = 120
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "numeric":
            return None
        expected = anomaly.get("expected_ordinal")
        gap_size = anomaly.get("gap_size") or 0
        if expected is None or expected <= 3:
            return None
        if gap_size < 3:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3e",
            confidence=0.55,
            rationale=f"Numeric reference misidentified as clause label — ordinal {expected}, "
            f"gap_size={gap_size} suggests financial/statutory number",
        )


class P4InlineShortClassifier:
    """Very short context text — likely inline text promoted to clause.

    Context under 15 characters is too short to be a real clause body.
    """

    rule_id = "P4_inline_short"
    priority = 125
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if len(ctx) >= 15:
            return None
        if not ctx:
            # Empty context is also a signal, but less confident
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P4",
                confidence=0.50,
                rationale="Empty context_text — likely promoted inline text",
            )
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P4",
            confidence=0.60,
            rationale=f"Very short context ({len(ctx)} chars) suggests "
            f"promoted inline text: '{ctx}'",
        )


class P5RomanDepthClassifier:
    """Roman numeral depth/disambiguation issues.

    Roman numeral labels are ambiguous (i/v/x are also letters) and
    the parser's rigid depth mapping creates systematic misparses.
    """

    rule_id = "P5_roman_depth"
    priority = 130
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "roman":
            return None
        gap = anomaly.get("gap_size") or 1
        if gap == 1:
            confidence = 0.45
            rationale = (f"Single-step roman numeral gap — parser likely missed one clause "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        elif gap <= 5:
            confidence = 0.60
            rationale = (f"Roman numeral gap of {gap} — parser missed multiple clauses "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        else:
            confidence = 0.80
            rationale = (f"Large roman numeral gap of {gap} — significant parser miss "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P5",
            confidence=confidence,
            rationale=rationale,
        )


class P5CapsDepthClassifier:
    """Uppercase letter depth/disambiguation issues.

    Uppercase letters used as clause labels can be confused with
    article/section headings by the parser.
    """

    rule_id = "P5_caps_depth"
    priority = 135
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "caps":
            return None
        ctx = _ctx(anomaly).lower()
        gap = anomaly.get("gap_size") or 1
        # Signature block sub-diagnosis
        sig_signals = ("witness", "signature", "executed", "in witness", "duly authorized", "name:", "title:")
        if any(s in ctx for s in sig_signals):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P5",
                confidence=0.70,
                rationale="Signature block content misidentified as clause boundary by parser",
            )
        if gap == 1:
            confidence = 0.45
        elif gap <= 5:
            confidence = 0.60
        else:
            confidence = 0.80
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P5",
            confidence=confidence,
            rationale=f"CAPS-level gap of {gap} — parser depth-mapping error "
            f"(expected_ordinal={anomaly.get('expected_ordinal')})",
        )


class P5AlphaCatchallClassifier:
    """Remaining alpha-level gaps — parser architecture issues.

    These are genuine false clause boundaries created by the parser's
    rigid depth-to-level mapping in running legal prose.
    """

    rule_id = "P5_alpha_catchall"
    priority = 140
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "alpha":
            return None
        gap = anomaly.get("gap_size") or 1
        if gap == 1:
            confidence = 0.45
            rationale = (f"Single-step alpha gap — parser likely missed one clause "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        elif gap <= 5:
            confidence = 0.60
            rationale = (f"Alpha gap of {gap} — parser missed multiple clauses "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        else:
            confidence = 0.80
            rationale = (f"Large alpha gap of {gap} — significant parser miss, "
                        f"likely depth-mapping error "
                        f"(expected_ordinal={anomaly.get('expected_ordinal')})")
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P5",
            confidence=confidence,
            rationale=rationale,
        )


class P3eNumericCatchallClassifier:
    """Remaining numeric gaps — catch-all for numeric level_type.

    These are numeric labels in legal prose (statutory references,
    enumerated lists, financial figures) that the parser mistakenly
    treated as clause labels.
    """

    rule_id = "P3e_numeric_catchall"
    priority = 145
    metric_type = "clause_sibling_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        if anomaly.get("level_type") != "numeric":
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P3e",
            confidence=0.50,
            rationale=f"Numeric pattern misidentified as clause label — ordinal "
            f"{anomaly.get('expected_ordinal')}, "
            f"gap_size={anomaly.get('gap_size')}",
        )


class P6ArticleGapClassifier:
    """Article numbering gap from missed heading detection.

    Small gaps (gap_size <= 5) at low article numbers (expected <= 15)
    indicate the parser failed to detect an article heading, not
    multi-document conflation.
    """

    rule_id = "P6_article_gap"
    priority = 110
    metric_type = "article_numbering_gap"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        gap_size = anomaly.get("gap_size") or 0
        expected = anomaly.get("expected_ordinal")
        if gap_size > 5:
            return None
        if expected is not None and expected > 15:
            return None
        if gap_size == 1:
            confidence = 0.40
            rationale = f"Single-step article numbering gap — parser may have missed one article heading (expected_ordinal={expected})"
        elif gap_size <= 3:
            confidence = 0.55
            rationale = f"Article gap of {gap_size} — parser likely missed article headings (expected_ordinal={expected})"
        else:
            confidence = 0.70
            rationale = f"Moderate article gap of {gap_size} — parser missed multiple article headings (expected_ordinal={expected})"
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P6",
            confidence=confidence,
            rationale=rationale,
        )


class L7MinimalArticleClassifier:
    """Minimal-structure article — legitimate article with no subsections.

    Short articles that genuinely have just a paragraph and no sections.
    """

    rule_id = "L7_minimal_article"
    priority = 110
    metric_type = "article_without_sections"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L7",
            confidence=0.55,
            rationale=f"Minimal-structure article (article_num="
            f"{anomaly.get('article_num')}) — legitimate single-paragraph "
            f"article with no subsections",
        )


class L2SingleParaBroadClassifier:
    """Remaining sections without clauses — short operational sections.

    Catch-all for section_without_clauses that weren't matched by
    more specific classifiers.
    """

    rule_id = "L2_single_para_broad"
    priority = 110
    metric_type = "section_without_clauses"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L2",
            confidence=0.50,
            rationale=f"Short operational section without clause structure: "
            f"'{_ctx(anomaly)[:60]}'",
        )


# ── Classifiers for alpha_not_starting_at_a (priorities 195-210) ────

_DEFINITIONS_SECTIONS = {"1.01", "1.1", "1.01.", "1.1."}


class L8DefinitionsSectionClassifier:
    """Definitions section — alpha enumeration starts at embedded definition.

    Sections 1.01/1.1 are definitions sections where alpha labels begin at
    whatever letter the first defined term starts with, not (a).
    """

    rule_id = "L8_definitions_section"
    priority = 195
    metric_type = "alpha_not_starting_at_a"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        section = anomaly.get("section_number") or ""
        if section not in _DEFINITIONS_SECTIONS:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L8",
            confidence=0.90,
            rationale=f"Section {section} is a definitions section — alpha "
            f"enumeration starts at embedded definition, not (a)",
        )


class L8LateAlphaClassifier:
    """Late-alphabet first alpha — likely cross-section continuation.

    If the first alpha label is late in the alphabet (k or later, ordinal >= 11)
    and the section is not a definitions section, it likely continues from a
    prior section or is an exception clause.
    """

    rule_id = "L8_late_alpha"
    priority = 198
    metric_type = "alpha_not_starting_at_a"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        section = anomaly.get("section_number") or ""
        if section in _DEFINITIONS_SECTIONS:
            return None
        actual = anomaly.get("actual_ordinal")
        if actual is None or actual < 11:
            return None
        label = _label(anomaly)
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L8",
            confidence=0.65,
            rationale=f"First alpha is late-alphabet '{label}' — likely "
            f"cross-section continuation or exception clause",
        )


class P7AlphaSkipXrefClassifier:
    """Alpha sequence not starting at (a) — upstream xref false positive.

    If a non-definitions section has structural clauses but the first alpha
    label isn't (a), a preceding cross-reference likely consumed (a) as its
    suffix.
    """

    rule_id = "P7_alpha_skip_xref"
    priority = 200
    metric_type = "alpha_not_starting_at_a"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        section = anomaly.get("section_number") or ""
        if section in _DEFINITIONS_SECTIONS:
            return None
        label = _label(anomaly)
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P7",
            confidence=0.45,
            rationale=f"First alpha label is '{label}' — (a) likely consumed "
            f"by cross-reference false positive (73% of these are xref FP cascades)",
        )


class P7AlphaCatchallClassifier:
    """Catch-all for remaining alpha_not_starting_at_a anomalies.

    Matches any alpha_not_starting_at_a anomaly not caught by more specific
    classifiers above.
    """

    rule_id = "P7_alpha_catchall"
    priority = 205
    metric_type = "alpha_not_starting_at_a"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        label = _label(anomaly)
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P7",
            confidence=0.60,
            rationale=f"First alpha is '{label}', expected (a) — likely "
            f"parser error",
        )


# ── Classifiers for heading_bleed (priorities 210-220) ─────────────


class P8HeadingBleedBodyStartClassifier:
    """Heading text starts with a lowercase body word.

    If the heading text starts with common sentence-starter words
    (the, each, any, etc.), it's likely body text that bled into
    the heading.
    """

    rule_id = "P8_heading_bleed_body_start"
    priority = 210
    metric_type = "heading_bleed"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly).strip()
        if not ctx:
            return None
        ctx_lower = ctx.lower()
        # Check if heading starts with a common body-text word
        body_starters = ('the ', 'each ', 'any ', 'all ', 'for ', 'such ', 'with ', 'if ', 'no ', 'in ', 'on ', 'at ')
        if not any(ctx_lower.startswith(s) for s in body_starters):
            return None
        # Only flag as parser error if ALSO contains body-language signals
        # (words that indicate actual clause body text leaked into heading)
        body_signals = (' shall ', ' means ', ' herein ', ' hereby ', ' agrees ', ' represents ')
        if any(s in ctx_lower for s in body_signals):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P8",
                confidence=0.85,
                rationale=f"Heading starts with body word AND contains body-language signal — likely body text bleed",
            )
        return None  # L9 descriptive heading classifier will catch as legitimate


class P8HeadingBleedClauseMarkerClassifier:
    """Heading text contains clause-body markers.

    Legal clause markers like "shall", "means", "herein" indicate
    this is body text, not heading text.
    """

    rule_id = "P8_heading_bleed_clause_marker"
    priority = 212
    metric_type = "heading_bleed"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        m = _RE_CLAUSE_MARKERS.search(ctx)
        if not m:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P8",
            confidence=0.80,
            rationale=f"Heading contains clause marker '{m.group(1)}' "
            f"— likely body text bled into heading",
        )


class L9DescriptiveHeadingClassifier:
    """Legitimately descriptive heading.

    Catch-all for remaining heading_bleed — some headings like
    "Each Credit Event" are legitimate descriptive titles.
    """

    rule_id = "L9_descriptive_heading"
    priority = 215
    metric_type = "heading_bleed"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L9",
            confidence=0.50,
            rationale="Heading may be legitimately descriptive",
        )


# ── Classifiers for bad_borrower (priorities 220-240) ──────────────


class P9BorrowerPreambleClassifier:
    """Preamble text captured as borrower name.

    If context starts with "agreement" or "credit" or contains "dated",
    it's preamble text, not a borrower name.
    """

    rule_id = "P9_borrower_preamble"
    priority = 220
    metric_type = "bad_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly).strip().lower()
        if not ctx:
            return None
        if ctx.startswith("agreement") or ctx.startswith("credit") or "dated" in ctx or "among" in ctx:
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P9a",
                confidence=0.95,
                rationale="Preamble text captured as borrower",
            )
        return None


class P9BorrowerNoiseClassifier:
    """Noise word or very short string captured as borrower.

    Strings of 2 characters or fewer, or common noise words like
    "the", "each", "collectively", "s" are not borrower names.
    """

    rule_id = "P9_borrower_noise"
    priority = 222
    metric_type = "bad_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly).strip()
        if not ctx:
            return None
        if len(ctx) <= 2 or ctx.lower() in _BORROWER_NOISE_WORDS:
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P9b",
                confidence=0.95,
                rationale="Noise word captured as borrower",
            )
        return None


class P9BorrowerRoleClassifier:
    """Role descriptor captured as borrower name.

    Words like "lender" or "agent" are role descriptors, not borrower
    names. Excludes cases where these appear as part of a company name.
    """

    rule_id = "P9_borrower_role"
    priority = 224
    metric_type = "bad_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly).strip()
        if not ctx:
            return None
        ctx_lower = ctx.lower()
        if re.search(r"\blender\b", ctx_lower) or re.search(r"\bagent\b", ctx_lower):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P9c",
                confidence=0.80,
                rationale="Role descriptor captured as borrower",
            )
        return None


class P9BorrowerLetterspaceClassifier:
    """Letter-spaced HTML artifact captured as borrower.

    Text with 3+ uppercase letters separated by spaces (e.g., "D Ated",
    "A Greement") indicates an HTML rendering artifact.
    """

    rule_id = "P9_borrower_letterspace"
    priority = 226
    metric_type = "bad_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        if _RE_LETTERSPACE.search(ctx):
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P9d",
                confidence=0.90,
                rationale="Letter-spaced HTML artifact",
            )
        return None


class P9BorrowerDebtorClassifier:
    """Debtor/merger language captured as borrower.

    Strings containing "debtor" or "be merged" are legal terminology,
    not borrower names.
    """

    rule_id = "P9_borrower_debtor"
    priority = 228
    metric_type = "bad_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly).strip().lower()
        if not ctx:
            return None
        if "debtor" in ctx or "be merged" in ctx:
            found = "debtor" if "debtor" in ctx else "be merged"
            return ClassifierResult(
                matched=True,
                diagnosis_category="parser_error",
                diagnosis_subcategory="P9e",
                confidence=0.85,
                rationale=f"'{found}' found — legal terminology, "
                f"not a borrower name",
            )
        return None


# ── Classifiers for missing_borrower (priorities 250-255) ──────────


class L10MissingBorrowerClassifier:
    """Missing borrower — document may not have extractable borrower.

    Catch-all: some documents genuinely don't have extractable borrower
    names in their preamble text.
    """

    rule_id = "L10_missing_borrower"
    priority = 250
    metric_type = "missing_borrower"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L10",
            confidence=0.60,
            rationale="Document may not contain extractable borrower "
            "in preamble",
        )


# ── Classifiers for borrower_no_suffix (priorities 258-265) ────────


class L10NoSuffixLegitClassifier:
    """Non-corporate entity borrower — no suffix expected.

    Trusts, funds, municipalities, and other non-corporate entities
    legitimately lack corporate suffixes (Inc., LLC, etc.).
    """

    rule_id = "L10_no_suffix_legit"
    priority = 258
    metric_type = "borrower_no_suffix"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = _ctx(anomaly)
        if not ctx:
            return None
        m = _RE_NON_CORPORATE_ENTITY.search(ctx)
        if not m:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L10",
            confidence=0.70,
            rationale=f"Borrower appears to be a {m.group(1)} entity — "
            f"corporate suffix not expected",
        )


class P9NoSuffixClassifier:
    """Borrower name without corporate suffix — possible extraction error.

    If a borrower name lacks a corporate suffix (Inc., LLC, etc.),
    the extraction may have truncated the name.
    """

    rule_id = "P9_no_suffix"
    priority = 265
    metric_type = "borrower_no_suffix"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L20",
            confidence=0.50,
            rationale="Borrower name lacks corporate suffix — "
            "may indicate international entity or non-corporate borrower",
        )


# ── Classifiers for missing_facility (priorities 270-280) ──────────


class L11NoFacilityLegitClassifier:
    """Missing facility size — legitimate for many agreement types.

    Many credit agreements don't state facility size in the preamble
    (amendments, restated agreements, multi-tranche deals).
    """

    rule_id = "L11_no_facility_legit"
    priority = 270
    metric_type = "missing_facility"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L11",
            confidence=0.50,
            rationale="Facility size may not be stated in preamble text",
        )


# ── Classifiers for missing_ebitda (priorities 280-290) ────────────


class L12NoEbitdaLegitClassifier:
    """Missing EBITDA reference — legitimate for investment-grade deals.

    Many credit agreements don't have grower baskets or EBITDA
    references, especially investment-grade deals.
    """

    rule_id = "L12_no_ebitda_legit"
    priority = 280
    metric_type = "missing_ebitda"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L12",
            confidence=0.50,
            rationale="Deal may not include grower baskets or EBITDA reference",
        )


# ── Classifiers for bad_admin_agent (priority 290) ─────────────────


class P9AdminAgentNoiseClassifier:
    """Admin agent name is noise or contains wrong-party identifiers."""

    rule_id = "P9_admin_agent_noise"
    priority = 290
    metric_type = "bad_admin_agent"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        ctx = (anomaly.get("context_text") or "").strip()
        if not ctx:
            return None
        return ClassifierResult(
            matched=True,
            diagnosis_category="parser_error",
            diagnosis_subcategory="P9",
            confidence=0.90,
            rationale=f"Admin agent name is noise or wrong party: {ctx[:50]}",
        )


# ── Classifiers for missing_admin_agent (priority 295) ─────────────


class L13MissingAdminAgentClassifier:
    """Missing admin agent — many docs legitimately have no named admin agent."""

    rule_id = "L13_missing_admin_agent"
    priority = 295
    metric_type = "missing_admin_agent"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L13",
            confidence=0.70,
            rationale="Admin agent not found — may be unnamed or use different terminology",
        )


# ── Classifiers for missing_borrower_counsel (priority 300) ────────


class L14MissingBorrowerCounselClassifier:
    """Missing borrower counsel — many CAs don't name borrower's counsel in conditions precedent."""

    rule_id = "L14_missing_borrower_counsel"
    priority = 300
    metric_type = "missing_borrower_counsel"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L14",
            confidence=0.65,
            rationale="Borrower counsel not found in conditions precedent — may not be named or uses different format",
        )


# ── Classifiers for missing_agent_counsel (priority 305) ───────────


class L15MissingAgentCounselClassifier:
    """Missing agent counsel — many CAs don't include 'with a copy to' for agent's counsel."""

    rule_id = "L15_missing_agent_counsel"
    priority = 305
    metric_type = "missing_agent_counsel"

    def classify(self, anomaly: dict[str, Any]) -> ClassifierResult | None:
        return ClassifierResult(
            matched=True,
            diagnosis_category="legitimate_structure",
            diagnosis_subcategory="L15",
            confidence=0.65,
            rationale="Agent counsel not found in notice section — may not be named or uses different format",
        )


# ── Registry ─────────────────────────────────────────────────────────

def get_classifiers(
    docs_with_article_gaps: set[str] | None = None,
) -> list[AnomalyClassifier]:
    """Return all classifiers sorted by priority (lowest first = runs first).

    Args:
        docs_with_article_gaps: Set of doc_ids that have article_numbering_gap
            anomalies. Required for the P0_multi_doc_aws classifier. If None,
            that classifier will match nothing.
    """
    classifiers: list[AnomalyClassifier] = [
        # ── Original classifiers (priorities 20-100) ──
        P3bTemporalClassifier(),
        P3aProvisoClassifier(),
        P3cXrefClassifier(),
        P0MultiDocClassifier(),
        P0MultiDocAwsClassifier(docs_with_article_gaps),
        P1TocClassifier(),
        L1ReservedClassifier(),
        L6DefinitionClassifier(),
        L2SingleParaClassifier(),
        L3BoilerplateClassifier(),
        D2AmendmentClassifier(),
        D3ExhibitClassifier(),
        # ── Expanded classifiers (priorities 105-140) ──
        P3aProvisoBroadClassifier(),
        P3cXrefBroadClassifier(),
        P3bTemporalBroadClassifier(),
        P3eNumericRefClassifier(),
        P4InlineShortClassifier(),
        P5RomanDepthClassifier(),
        P5CapsDepthClassifier(),
        P5AlphaCatchallClassifier(),
        P3eNumericCatchallClassifier(),
        P6ArticleGapClassifier(),
        L7MinimalArticleClassifier(),
        L2SingleParaBroadClassifier(),
        # ── alpha_not_starting_at_a classifiers (priorities 195-205) ──
        L8DefinitionsSectionClassifier(),
        L8LateAlphaClassifier(),
        P7AlphaSkipXrefClassifier(),
        P7AlphaCatchallClassifier(),
        # ── heading_bleed classifiers (priorities 210-220) ──
        P8HeadingBleedBodyStartClassifier(),
        P8HeadingBleedClauseMarkerClassifier(),
        L9DescriptiveHeadingClassifier(),
        # ── bad_borrower classifiers (priorities 220-240) ──
        P9BorrowerPreambleClassifier(),
        P9BorrowerNoiseClassifier(),
        P9BorrowerRoleClassifier(),
        P9BorrowerLetterspaceClassifier(),
        P9BorrowerDebtorClassifier(),
        # ── missing_borrower classifiers (priority 250) ──
        L10MissingBorrowerClassifier(),
        # ── borrower_no_suffix classifiers (priorities 258-265) ──
        L10NoSuffixLegitClassifier(),
        P9NoSuffixClassifier(),
        # ── missing_facility classifiers (priority 270) ──
        L11NoFacilityLegitClassifier(),
        # ── missing_ebitda classifiers (priority 280) ──
        L12NoEbitdaLegitClassifier(),
        # ── bad_admin_agent classifiers (priority 290) ──
        P9AdminAgentNoiseClassifier(),
        # ── missing_admin_agent classifiers (priority 295) ──
        L13MissingAdminAgentClassifier(),
        # ── missing_borrower_counsel classifiers (priority 300) ──
        L14MissingBorrowerCounselClassifier(),
        # ── missing_agent_counsel classifiers (priority 305) ──
        L15MissingAgentCounselClassifier(),
    ]
    # Sort by priority (stable sort preserves declaration order for ties)
    classifiers.sort(key=lambda c: c.priority)
    return classifiers


def classify_anomaly(
    anomaly: dict[str, Any],
    classifiers: list[AnomalyClassifier],
) -> ClassifierResult | None:
    """Run classifiers against a single anomaly. First match wins.

    Only runs classifiers whose metric_type matches the anomaly.
    """
    metric_type = anomaly.get("metric_type", "")
    for clf in classifiers:
        if clf.metric_type != metric_type:
            continue
        result = clf.classify(anomaly)
        if result is not None:
            return result
    return None


def classify_batch(
    anomalies: list[dict[str, Any]],
    classifiers: list[AnomalyClassifier] | None = None,
) -> list[tuple[dict[str, Any], ClassifierResult | None, str | None]]:
    """Classify a batch of anomalies. Returns list of (anomaly, result, rule_id).

    Automatically extracts docs_with_article_gaps from the anomalies to
    initialize the P0_multi_doc_aws classifier.
    """
    # Extract doc_ids with article_numbering_gap anomalies
    docs_with_gaps: set[str] = set()
    for a in anomalies:
        if a.get("metric_type") == "article_numbering_gap":
            doc_id = a.get("doc_id")
            if doc_id:
                docs_with_gaps.add(doc_id)

    if classifiers is None:
        classifiers = get_classifiers(docs_with_gaps)
    else:
        # Update the P0_multi_doc_aws classifier if present
        for clf in classifiers:
            if isinstance(clf, P0MultiDocAwsClassifier):
                clf.set_docs_with_article_gaps(docs_with_gaps)

    results: list[tuple[dict[str, Any], ClassifierResult | None, str | None]] = []
    for anomaly in anomalies:
        metric_type = anomaly.get("metric_type", "")
        matched_result: ClassifierResult | None = None
        matched_rule_id: str | None = None
        for clf in classifiers:
            if clf.metric_type != metric_type:
                continue
            result = clf.classify(anomaly)
            if result is not None:
                matched_result = result
                matched_rule_id = clf.rule_id
                break
        results.append((anomaly, matched_result, matched_rule_id))

    return results
