"""Clause-level AST parser for contract provisions.

Parses enumerated clauses such as (a)/(b)/(c), (i)/(ii)/(iii), (A)/(B)/(C),
(1)/(2)/(3) into a multi-level tree. Every node is kept; low-confidence nodes
are demoted with is_structural_candidate=False.

Three-layer architecture:
  enumerator.py   — scanning, anchoring, ordinal utilities
  clause_parser.py — tree building, disambiguation, confidence, xref detection
  parsing_types.py — canonical ClauseNode type (forward-looking schema)
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

from agent.enumerator import (
    CANONICAL_DEPTH,
    LEVEL_CAPS_ROMAN,
    LEVEL_ROMAN,
    EnumeratorMatch,
    compute_indentation,
    compute_line_starts,
    next_ordinal_label,
    ordinal_for,
    scan_enumerators,
)
from agent.enumerator import (
    ROMAN_VALUES as ROMAN_VALUES,
)
from agent.enumerator import (
    check_anchor as check_anchor,
)
from agent.html_utils import ParagraphMeta

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Confidence weights (5-signal: anchor, run, gap, not_xref, indent)
_WEIGHT_ANCHOR = 0.30
_WEIGHT_RUN = 0.30
_WEIGHT_GAP = 0.20
_WEIGHT_NOT_XREF = 0.15
_WEIGHT_INDENT = 0.05

_HEADER_MAX_LEN = 80
_UNANCHORED_RUN_PENALTY = 0.60
_ROOT_HIGH_LETTER_PENALTY = 0.60
_INLINE_HIGH_LETTER_CONTINUATION_PENALTY = 0.35

# Upward structural propagation: promote non-structural parents when
# enough structural children provide evidence of genuine sub-structure.
_STRUCTURAL_CHILDREN_THRESHOLD = 2
_PROMOTION_CONFIDENCE_FLOOR = 0.10
_HARD_DEMOTION_KEYWORDS = frozenset({
    "ghost_body",
    "duplicate_id_collision",
    "duplicate_lineage_descendant",
})

# Labels whose inner text is ambiguous between alpha and roman
_AMBIGUOUS_ROMAN = frozenset({"i", "v", "x", "l", "c", "d", "m"})

# Labels whose inner text is ambiguous between caps and caps_roman
# I, V, X are valid both as uppercase alpha (A=1..I=9, V=22, X=24)
# and as uppercase roman numerals (I=1, V=5, X=10).
_AMBIGUOUS_CAPS_ROMAN = frozenset({"I", "V", "X"})


# ---------------------------------------------------------------------------
# Regex patterns (clause_parser's own — xref detection)
# ---------------------------------------------------------------------------

_XREF_CONTEXT_RE = re.compile(
    r"(?:"
    r"(?:Section|Sections|clause|clauses|Article|Articles|paragraph|paragraphs)"
    r"\s+\d+(?:\.\d+)*\s*\($"
    r"|(?:sub-?clauses?|paragraphs?)\s+\($"
    r"|(?:pursuant\s+to|in\s+accordance\s+with|subject\s+to|defined\s+in|under)"
    r"\s+(?:clauses?|paragraphs?|sub-?clauses?|sections?|articles?)\s*\($"
    r")",
    re.IGNORECASE,
)

_XREF_LOOKAHEAD_RE = re.compile(
    r"\)\s*(?:"
    r"of\s+(?:this\s+|the\s+)?(?:Section|Article|Agreement)"
    r"|above|below"
    r"|here(?:of|in|under|to)|there(?:of|in|under|to)"
    r")",
    re.IGNORECASE,
)
_XREF_RANGE_ENDPOINT_RE = re.compile(
    r"(?:clauses?|paragraphs?)\s+\([a-z0-9ivxlcdm]{1,6}\)\s*"
    r"(?:through|to|-)\s*\($",
    re.IGNORECASE,
)

# Fix 1 (ghost clause suppression): direct lookback for "Section X.XX(" pattern
# immediately preceding an enumerator. Catches cases _XREF_CONTEXT_RE misses
# due to whitespace/formatting variations.
_XREF_SECTION_IMMEDIATE_RE = re.compile(
    r"(?:"
    r"(?:Section|Sections|SECTION|SECTIONS|§|Sec\.)\s+\d+(?:\.\d+)*"
    r"|(?:clause|clauses|paragraph|paragraphs)(?:\s+\d+(?:\.\d+)*)?"
    r")\s*$",
    re.IGNORECASE,
)

# P3c: detect cross-reference list continuations like "Section 2.14(a), (b) and (c)"
# where the Section anchor is up to 500 chars back and intermediate labels are
# separated by commas, "and", or "or".
_XREF_LIST_CONTINUATION_RE = re.compile(
    r"(?:Section|Sections|SECTION|§|Sec\.)\s+\d+(?:\.\d+)*"
    r"\s*\([a-zA-Z0-9ivxlc]+\)"
    r"(?:\s*(?:,|and|or)\s*\([a-zA-Z0-9ivxlc]+\))*"
    r"\s*(?:,|and|or)\s*$",
    re.IGNORECASE,
)

# Scattered xref list detection: find ANY Section/clause anchor with a
# parenthesized label within the lookback window. Used as a fallback when
# the strict _XREF_LIST_CONTINUATION_RE doesn't match (e.g. prose between
# xref items, cross-section references like "Section 8.2(h) and Section 8.5(g), (v)").
_XREF_SCATTERED_ANCHOR_RE = re.compile(
    r"(?:Section|Sections|SECTION|SECTIONS|§|Sec\.|"
    r"clause|clauses|paragraph|paragraphs)\s+\d+(?:\.\d+)*"
    r"\s*\([a-zA-Z0-9ivxlc]+\)",
    re.IGNORECASE,
)

_XREF_SCATTERED_CONNECTOR_RE = re.compile(
    r"\s*(?:,|and|or)\s*$",
    re.IGNORECASE,
)

# Fix 3 (sub-reference chain): detect "(label)" immediately before current
# enumerator, e.g. Section 7.06(s)(i) — the (i) is preceded by (s) which is
# preceded by "Section 7.06". We check a 10-char window for a preceding paren
# label, then look 100 chars further back for a Section anchor.
_XREF_SUB_REF_CHAIN_RE = re.compile(
    r"\([a-zA-Z0-9]+\)\s*$",
)

# Fix 4 (definition-of lookback): detect "definition of "Term"...(26)" where
# the (26) is a clause number reference within the definition.
_XREF_DEFINITION_OF_RE = re.compile(
    r"definition\s+of\s+[\"'\u201c]?\w+",
    re.IGNORECASE,
)

# Task 10.6 Fix 1: xref proximity penalty — second-pass safety net.
# If a "Section X.Y" (or similar) pattern appears within 20 chars before
# the match position, apply a confidence penalty even if _is_xref() missed it.
_XREF_PROXIMITY_RE = re.compile(
    r"(?:Section|Clause|Paragraph|§|Sec\.)\s+[\d\w]+\.[\d\w]*",
    re.IGNORECASE,
)

_RESERVED_SECTION_RE = re.compile(
    r"(?i)\b(?:reserved|intentionally\s+omitted|intentionally\s+left\s+blank)\b",
)

_HIGH_LETTER_CONNECTOR_RE = re.compile(
    r"(?:\band\b|\bor\b|\band/or\b|provided\s+that|subject\s+to)\s*$",
    re.IGNORECASE,
)
_HIGH_LETTER_PUNCT_RE = re.compile(r"(?:,|;)\s*$")

# P3a: proviso/exception keyword detection for inline enumeration rejection.
# Matches "provided that", "except that/as/to the extent", "subject to",
# "on [the] condition that", "unless", "notwithstanding" at the end of a
# lookback window (trailing whitespace already stripped by caller).
_PROVISO_CONTEXT_RE = re.compile(
    r"(?:provided\s*,?\s*that|except\s+(?:that|as|to\s+the\s+extent)"
    r"|subject\s+to|on\s+(?:the\s+)?condition\s+that"
    r"|unless|notwithstanding)\s*$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

# Re-export EnumeratorMatch from enumerator for backward compatibility
__all__ = [
    "ClauseNode",
    "ClauseTree",
    "EnumeratorMatch",
    "ROMAN_VALUES",
    "check_anchor",
    "parse_clause_tree",
    "parse_clauses",
    "resolve_path",
    "scan_enumerators",
]


@dataclass(frozen=True, slots=True)
class ClauseNode:
    """A node in the clause tree AST."""

    id: str              # Path-style: "a", "a.i", "a.i.A", "a.i.A.1"
    label: str           # Raw: "(a)", "(i)", "(A)", "(1)"
    depth: int           # 0=root section, 1=alpha, 2=roman, 3=caps, 4=numeric
    level_type: str      # "alpha" | "roman" | "caps" | "numeric" | "root"
    span_start: int      # char offset (inclusive) -- ALWAYS global
    span_end: int        # char offset (exclusive)
    header_text: str     # first ~80 chars after label
    parent_id: str       # "" for root children
    children_ids: tuple[str, ...]
    # Per-constraint confidence flags
    anchor_ok: bool                # Enumerator at line start or after hard boundary
    run_length_ok: bool            # Level has >=2 sequential siblings
    gap_ok: bool                   # No ordinal skip >5 at this level
    indentation_score: float       # 0.0-1.0 (deeper = higher)
    xref_suspected: bool           # Pattern resembles inline cross-ref
    is_structural_candidate: bool  # True = high-confidence structural
    parse_confidence: float        # 0.0-1.0
    demotion_reason: str           # "" if structural, else reason


# ---------------------------------------------------------------------------
# Internal mutable builder (converted to frozen ClauseNode at the end)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class _MutableNode:
    """Internal mutable node used during tree construction."""

    id: str
    label: str
    depth: int
    level_type: str
    span_start: int
    span_end: int  # set in post-pass
    header_text: str
    parent_id: str
    children_ids: list[str]
    ordinal: int
    is_xref: bool
    is_inline_high_letter_continuation: bool
    is_anchored: bool
    indentation_score: float
    match_end_local: int  # end of match in local (non-offset) coords
    _proviso_xref: bool = False  # P3a: tagged when xref due to proviso context


# ---------------------------------------------------------------------------
# Xref detection (Phase 2)
# ---------------------------------------------------------------------------

def _is_xref(
    text: str,
    pos: int,
    match_end: int,
    *,
    level_type: str = "",
    ordinal: int = 0,
) -> bool:
    """Check if an enumerator at `pos` is part of a cross-reference.

    Uses both lookback (200 chars) and lookahead to detect xref context.
    """
    # Lookback: check for "Section 2.14(" pattern preceding
    lookback_start = max(0, pos - 200)
    window = text[lookback_start:pos + 1]
    if _XREF_CONTEXT_RE.search(window):
        return True
    # Range preambles like "clauses (a) through (j)" should classify the
    # endpoint token as xref-like context, not a structural root start.
    if _XREF_RANGE_ENDPOINT_RE.search(window):
        return True

    # Fix 1: Direct "Section X.XX(" lookback within 60 chars.
    # Catches inline xrefs like "Section 6.01(a)" that _XREF_CONTEXT_RE
    # misses due to whitespace, newlines, or formatting variations.
    narrow_start = max(0, pos - 60)
    narrow_window = text[narrow_start:pos]
    if _XREF_SECTION_IMMEDIATE_RE.search(narrow_window):
        return True

    # P3c: cross-reference list continuation — "Section 2.14(a), (b) and (c)"
    # Uses wider lookback (500 chars) to find the Section anchor with
    # intervening parenthesized labels separated by commas/and/or.
    wide_start = max(0, pos - 500)
    wide_window = text[wide_start:pos]
    if _XREF_LIST_CONTINUATION_RE.search(wide_window):
        return True

    # Scattered xref list fallback — find the LAST Section/clause anchor with
    # a parenthesized label in the 500-char lookback, then check whether the
    # text from that anchor to the current position ends with a connector
    # (, / and / or).  Handles sparse lists like "Section 6.02(c) ... or (n)"
    # and cross-section refs like "Section 8.2(h) and Section 8.5(g), (v)".
    last_anchor = None
    for _m in _XREF_SCATTERED_ANCHOR_RE.finditer(wide_window):
        last_anchor = _m
    if last_anchor is not None:
        tail = wide_window[last_anchor.end():]
        if _XREF_SCATTERED_CONNECTOR_RE.search(tail):
            return True

    # Fix 3: Sub-reference chain detection.
    # Pattern: Section 7.06(s)(i) — the (i) is immediately preceded by (s)
    # which is preceded by "Section 7.06". Check 10 chars before current pos
    # for a preceding paren label, then 100 chars before that for a Section anchor.
    sub_ref_start = max(0, pos - 10)
    sub_ref_window = text[sub_ref_start:pos]
    if _XREF_SUB_REF_CHAIN_RE.search(sub_ref_window):
        # Found a preceding "(label)" — now check wider context for Section anchor
        chain_start = max(0, pos - 100)
        chain_window = text[chain_start:pos]
        if _XREF_SECTION_IMMEDIATE_RE.search(chain_window):
            return True

    # Fix 4: "definition of" lookback.
    # Pattern: definition of "Permitted Liens"...(26) — the (26) is a clause
    # number reference within the definition.
    def_start = max(0, pos - 100)
    def_window = text[def_start:pos]
    if _XREF_DEFINITION_OF_RE.search(def_window):
        return True

    # Lookahead: check for "of this Section", "above", "hereof" etc.
    if match_end < len(text):
        lookahead_window = text[match_end - 1:min(match_end + 80, len(text))]
        # Require immediate lookahead context. Using search() can create
        # false positives when unrelated "... ) below" appears later.
        if _XREF_LOOKAHEAD_RE.match(lookahead_window.lstrip()):
            return True

    # Paired high-letter variable pattern: (x)...(y) or (x)...(y)...(z)
    # within a 600-char window.  Credit agreements use these as variable
    # placeholders like "the aggregate of amounts under (x) and (y)".
    if level_type == "alpha" and ordinal >= 23:  # w=23, x=24, y=25, z=26
        var_window = text[max(0, pos - 300):min(len(text), pos + 300)]
        high_letters = re.findall(r"\([wxyz]\)", var_window.lower())
        if len(high_letters) >= 2:
            return True

        # Connector-word patterns before high-letter labels
        lookback_60 = text[max(0, pos - 60):pos].lower()
        if re.search(
            r"(?:either|both|clauses?|amounts?|under|aggregate)\s*$",
            lookback_60,
        ):
            return True

    return False


# ---------------------------------------------------------------------------
# Inline enumeration detection (Phase 6)
# ---------------------------------------------------------------------------

def _detect_inline_enums(
    matches: list[EnumeratorMatch],
    text: str,
    line_starts: list[int],
) -> set[int]:
    """Detect inline enumerations like "(a), (b) and (c)" on a single line.

    Groups matches by line, then looks for 3+ same-type enumerators separated
    by ", " / " and " / " or " / " through " on the same line.

    Returns set of positions that should be marked as xref.
    """
    inline_positions: set[int] = set()

    # Group matches by line number
    by_line: dict[int, list[EnumeratorMatch]] = {}
    for em in matches:
        line_idx = bisect.bisect_right(line_starts, em.position) - 1
        by_line.setdefault(line_idx, []).append(em)

    for line_matches in by_line.values():
        # Group by level_type within same line
        by_type: dict[str, list[EnumeratorMatch]] = {}
        for em in line_matches:
            by_type.setdefault(em.level_type, []).append(em)

        for same_type in by_type.values():
            if len(same_type) < 2:
                continue

            # Check inter-match text for inline separators
            same_type_sorted = sorted(same_type, key=lambda m: m.position)
            is_inline = True
            for j in range(len(same_type_sorted) - 1):
                gap_start = same_type_sorted[j].match_end
                gap_end = same_type_sorted[j + 1].position
                gap_text = text[gap_start:gap_end].strip().lower()

                # Accept: ", " / " and " / " or " / " through " / ", and " / ", or "
                if gap_text in (
                    ",", "and", "or", "and/or", "through", ", and", ", or",
                ):
                    continue

                # High-letter inline continuations are frequently formatted as:
                # "(x) ... and (y) ..." (or "..., or (z) ..."), where gap text
                # includes substantial prose. Keep this narrow to high-letter alpha.
                left = same_type_sorted[j]
                right = same_type_sorted[j + 1]
                if (
                    left.level_type == "alpha"
                    and right.level_type == "alpha"
                    and left.ordinal >= 24
                    and right.ordinal >= 24
                    and len(gap_text) <= 220
                    and re.search(
                        r"(?:and|or|and/or|provided\s+that|subject\s+to)\s*$",
                        gap_text,
                        flags=re.IGNORECASE,
                    )
                ):
                    continue

                is_inline = False
                break

            if is_inline:
                for em in same_type_sorted:
                    inline_positions.add(em.position)

    return inline_positions


def _detect_preamble_inline_enums(
    matches: list[EnumeratorMatch],
    text: str,
    line_starts: list[int],
    depth_overrides: dict[str, int],
) -> set[int]:
    """Detect roman enumerators in a preamble before the first alpha clause.

    Some credit agreement sections have a short preamble paragraph containing
    inline enumerations like ``(i) ABC and (ii) DEF`` before the main clause
    structure starting with ``(a)``. These preamble ``(i)``/``(ii)`` markers
    are inline text references, NOT structural clauses. Without this function
    the parser treats them as structural roman clauses at depth 2, which creates
    false clause nodes and sibling gaps.

    Detection logic:
    1. Find the position of the first alpha ``(a)`` enumerator (ordinal=1).
    2. Collect all roman enumerators that appear BEFORE that position.
    3. Check if these pre-alpha roman enumerators look inline:
       - They have connective words between them (and, or, but, nor), OR
       - They are on the same line as other enumerators, OR
       - They have short body text (< 50 chars to next enumerator).
    4. If conditions met, return their positions for xref demotion.

    Guard: Skip detection when ``depth_overrides`` sets ``roman=1`` (basket
    section from Task 8) — in basket sections the roman numerals ARE the
    structural clauses.

    Returns:
        Set of positions that should be marked as xref.
    """
    # Guard: basket sections use roman as structural root — skip.
    if depth_overrides.get(LEVEL_ROMAN) == 1:
        return set()

    # Find first alpha (a) — ordinal 1, anchored preferred but any accepted.
    first_alpha_pos: int | None = None
    for em in sorted(matches, key=lambda m: m.position):
        if em.level_type == "alpha" and em.ordinal == 1:
            first_alpha_pos = em.position
            break

    if first_alpha_pos is None:
        # No alpha (a) found — nothing to do.
        return set()

    # Collect roman enumerators before first alpha (a).
    pre_alpha_romans: list[EnumeratorMatch] = []
    for em in matches:
        if em.level_type == LEVEL_ROMAN and em.position < first_alpha_pos:
            pre_alpha_romans.append(em)

    if not pre_alpha_romans:
        return set()

    pre_alpha_romans.sort(key=lambda m: m.position)

    # Check inline heuristics.  Any of these conditions qualifies the group:
    #  (A) Connective words between consecutive enumerators
    #  (B) Multiple enumerators on the same line
    #  (C) Short body text (< 50 chars) between consecutive enumerators

    # Build sorted list of ALL enumerator positions before first alpha for
    # computing body lengths.
    all_pre_alpha_positions = sorted(
        {em.position for em in matches if em.position < first_alpha_pos}
    )
    # Also include first_alpha_pos as a boundary.
    all_pre_alpha_positions.append(first_alpha_pos)

    has_connective = False
    has_same_line = False
    has_short_body = False

    for j in range(len(pre_alpha_romans) - 1):
        cur = pre_alpha_romans[j]
        nxt = pre_alpha_romans[j + 1]

        # (A) Check connective words between consecutive roman enumerators
        gap_text = text[cur.match_end:nxt.position].strip().lower()
        # Check if the gap ends with a connective word (prose before next enum)
        _connectives_re = re.compile(
            r"(?:and|or|but|nor|and/or)\s*$",
            flags=re.IGNORECASE,
        )
        if _connectives_re.search(gap_text):
            has_connective = True

        # Also check if gap IS just a connective (very short inline list)
        if gap_text in ("and", "or", "but", "nor", "and/or", ", and", ", or"):
            has_connective = True

        # (B) Check if on same line
        cur_line = bisect.bisect_right(line_starts, cur.position) - 1
        nxt_line = bisect.bisect_right(line_starts, nxt.position) - 1
        if cur_line == nxt_line:
            has_same_line = True

        # (C) Check short body text
        # Body = text from cur.match_end to next enumerator position
        next_enum_pos = first_alpha_pos  # default boundary
        for pos in all_pre_alpha_positions:
            if pos > cur.position:
                next_enum_pos = pos
                break
        body_len = next_enum_pos - cur.match_end
        if body_len < 50:
            has_short_body = True

    # For a single roman enumerator before alpha, check body length
    if len(pre_alpha_romans) == 1:
        em = pre_alpha_romans[0]
        body_len = first_alpha_pos - em.match_end
        if body_len < 50:
            has_short_body = True

    if has_connective or has_same_line or has_short_body:
        return {em.position for em in pre_alpha_romans}

    return set()


# Regex for detecting cross-reference anchors on a line (for inline xref enum
# detection).  Matches "Section X.Y", "clause", "paragraph", "definition of".
_XREF_INLINE_ANCHOR_RE = re.compile(
    r"(?:Section|Sections|SECTION|SECTIONS|§|Sec\.)\s+\d+(?:\.\d+)*"
    r"|(?:clause|clauses|paragraph|paragraphs)\s+"
    r"|definition\s+of\s+",
    re.IGNORECASE,
)


def _detect_inline_xref_enums(
    matches: list[EnumeratorMatch],
    text: str,
    line_starts: list[int],
) -> set[int]:
    """Detect inline enumerators on the same line as a cross-reference anchor.

    Catches patterns like:
      - ``Section 6.1(b), (c), (d), and (n)``
      - ``pursuant to clauses (9) or (11) and (26)``
      - ``definition of "Permitted Liens" clauses (3), (7) and (14)``

    Unlike ``_detect_inline_enums()``, this function does NOT require pure
    connector text between enumerators — it allows arbitrary prose as long as
    a cross-reference anchor (Section X.Y, clause, paragraph, definition of)
    appears somewhere on the same line.

    Guards against false positives:
      - An enumerator at the START of its line (preceded only by whitespace)
        is NOT marked as xref — it is a genuine structural clause start.
      - An enumerator that is **anchored** (at line start or after a hard
        boundary like ``:`` or ``.``) is NOT marked as xref — it indicates
        a genuine structural clause beginning mid-line.
      - Lines with only 1 enumerator match are skipped.

    Returns:
        Set of positions that should be marked as xref.
    """
    inline_xref_positions: set[int] = set()

    # Group matches by line number
    by_line: dict[int, list[EnumeratorMatch]] = {}
    for em in matches:
        line_idx = bisect.bisect_right(line_starts, em.position) - 1
        by_line.setdefault(line_idx, []).append(em)

    for line_idx, line_matches in by_line.items():
        if len(line_matches) < 2:
            continue

        # Extract the full line text
        line_start = line_starts[line_idx]
        if line_idx + 1 < len(line_starts):
            line_end = line_starts[line_idx + 1]
        else:
            line_end = len(text)
        line_text = text[line_start:line_end]

        # Check if the line contains a cross-reference anchor
        if not _XREF_INLINE_ANCHOR_RE.search(line_text):
            continue

        # Mark non-line-start, non-anchored enumerators on this line as xref
        for em in line_matches:
            # Check if the enumerator is at the start of its line
            # (preceded only by whitespace/indent).
            text_before_on_line = text[line_start:em.position]
            if text_before_on_line.strip() == "":
                # Enumerator is at line start — structural clause, skip
                continue
            # Skip anchored enumerators — they are after a hard boundary
            # (e.g., ": (a)" or ". (a)") which indicates structural clause start
            if em.is_anchored:
                continue
            inline_xref_positions.add(em.position)

    return inline_xref_positions


# ---------------------------------------------------------------------------
# Inline disambiguation (Phase 1)
# ---------------------------------------------------------------------------

def _classify_ambiguous(
    label_inner: str,
    depth: int,
    last_sibling_at_level: dict[int, str],
) -> str:
    """4-rule cascade for ambiguous alpha/roman labels.

    Returns "alpha" or "roman". Ported from TermIntel ca_chunker.py.
    """
    # Rule 1: continues letter sequence at same depth?
    #   e.g., last_sibling[1] == "h" and label == "i" -> alpha
    last_at_depth = last_sibling_at_level.get(depth)
    if last_at_depth is not None and len(last_at_depth) == 1 and last_at_depth.isalpha():
        expected_next = chr(ord(last_at_depth) + 1)
        if label_inner == expected_next:
            return "alpha"

    # Rule 2: active roman run at child depth?
    child_depth = depth + 1
    if last_sibling_at_level.get(child_depth) is not None:
        return "roman"

    # Rule 3: letter siblings exist at this depth but no sequential match?
    #   -> new roman child level
    if last_at_depth is not None:
        return "roman"

    # Rule 4: no context -> default roman (matches corpus convention)
    return "roman"


def _classify_ambiguous_with_lookahead(
    label_inner: str,
    depth: int,
    last_sibling_at_level: dict[int, str],
    remaining_enumerators: list[EnumeratorMatch],
    current_position: int,
    lookahead_chars: int = 5000,
    max_candidates: int = 24,
) -> str:
    """Resolve ambiguous labels using local lookahead before backward fallback.

    For a label that can be either alpha or roman (for example ``i``), look for
    the next alpha and roman successors ahead in the current section text:

    - If only the alpha successor appears in-window, classify as alpha.
    - If only the roman successor appears in-window, classify as roman.
    - If both (or neither) appear, fall back to backward-only cascade.
    """
    # Fix 2: If backward cascade Rule 1 matches (sequential predecessor like
    # h→i), trust it unconditionally. Lookahead seeing (ii) ahead is misleading
    # when (ii) is a roman sub-clause within the (i) clause itself.
    last_at_depth = last_sibling_at_level.get(depth)
    if last_at_depth is not None and len(last_at_depth) == 1 and last_at_depth.isalpha():
        expected_next = chr(ord(last_at_depth) + 1)
        if label_inner == expected_next:
            return "alpha"

    alpha_ord = ordinal_for("alpha", label_inner)
    roman_ord = ordinal_for("roman", label_inner)
    if alpha_ord <= 0 or roman_ord <= 0:
        return _classify_ambiguous(label_inner, depth, last_sibling_at_level)

    alpha_next = next_ordinal_label("alpha", alpha_ord)
    roman_next = next_ordinal_label("roman", roman_ord)
    if not alpha_next and not roman_next:
        return _classify_ambiguous(label_inner, depth, last_sibling_at_level)

    saw_alpha_successor = False
    saw_roman_successor = False

    scanned = 0
    for candidate in remaining_enumerators:
        distance = candidate.position - current_position
        if distance <= 0:
            continue
        if distance > lookahead_chars:
            break
        scanned += 1
        if scanned > max_candidates:
            break

        candidate_key = _label_key(candidate).lower()
        if alpha_next and candidate.level_type == "alpha" and candidate_key == alpha_next:
            saw_alpha_successor = True
        if roman_next and candidate.level_type == "roman" and candidate_key == roman_next:
            saw_roman_successor = True

        if saw_alpha_successor and saw_roman_successor:
            break

    if saw_alpha_successor and not saw_roman_successor:
        return "alpha"
    if saw_roman_successor and not saw_alpha_successor:
        return "roman"

    return _classify_ambiguous(label_inner, depth, last_sibling_at_level)


def _looks_like_inline_high_letter_continuation(
    text: str,
    pos: int,
    *,
    is_anchored: bool,
    primary_root_anchored: bool,
    allow_punctuation: bool = False,
) -> bool:
    """Heuristic for inline x/y/z continuations near legal connectors."""
    lookback = text[max(0, pos - 160):pos]
    normalized = re.sub(r"\s+", " ", lookback.lower()).rstrip()
    lookback_lines = [line.strip() for line in lookback.split("\n") if line.strip()]
    lookback_line = lookback_lines[-1] if lookback_lines else ""
    has_recent_high_letter_marker = bool(
        re.search(r"\(([wxyz])\)\s*[^()]{0,160}$", normalized),
    )
    has_word_connector = bool(_HIGH_LETTER_CONNECTOR_RE.search(normalized))
    has_punctuation_tail = bool(
        _HIGH_LETTER_PUNCT_RE.search(normalized),
    )
    has_punctuation_connector = (
        allow_punctuation
        and has_punctuation_tail
        and (has_recent_high_letter_marker or len(lookback_line) >= 60)
    )
    if not (has_word_connector or has_punctuation_connector):
        return False

    if not is_anchored:
        return True

    if not primary_root_anchored:
        return True

    # If both the candidate and root are anchored, only trust punctuation tails
    # when explicitly enabled by sparse root-alpha context.
    return has_word_connector or has_punctuation_connector


def _is_proviso_context(text: str, pos: int) -> bool:
    """Check if an enumerator at *pos* follows a proviso/exception keyword.

    Detects patterns like ``provided that (x)``, ``except that (a)``,
    ``subject to (i)`` using a 200-char lookback.  The lookback is
    normalised (whitespace collapsed) and tested against
    ``_PROVISO_CONTEXT_RE``.
    """
    lookback_start = max(0, pos - 200)
    lookback = text[lookback_start:pos]
    normalized = re.sub(r"\s+", " ", lookback).rstrip()
    return bool(_PROVISO_CONTEXT_RE.search(normalized))


# ---------------------------------------------------------------------------
# Header extraction
# ---------------------------------------------------------------------------

def _extract_header(text: str, start: int) -> str:
    """Extract header text from `start` up to 80 chars or first sentence end."""
    end = min(start + _HEADER_MAX_LEN, len(text))
    chunk = text[start:end]

    # Truncate at first period+space or semicolon
    for i, ch in enumerate(chunk):
        if ch == ";":
            return chunk[:i].strip()
        if ch == "." and i + 1 < len(chunk) and chunk[i + 1] == " ":
            return chunk[:i + 1].strip()

    return chunk.strip()


# ---------------------------------------------------------------------------
# Ghost clause filtering (Phase 4)
# ---------------------------------------------------------------------------

def _is_ghost_clause(body_text: str) -> bool:
    """Check if clause body is empty or near-empty (ghost clause).

    Conservative check — only catches truly empty/punctuation-only bodies
    to avoid false positives on short but legitimate clauses like
    "(b) Capital Expenditures;" or "(iv) ratio debt."
    """
    stripped = body_text.strip()
    if not stripped:
        return True
    # Strip all non-alphanumeric — if < 2 chars remain, it's ghost
    alpha_content = re.sub(r"[^a-zA-Z0-9]", "", stripped)
    return len(alpha_content) < 2


def _normalized_label_token(raw_label: str) -> str:
    """Normalize raw labels like '( A )' and 'a.' to a compact token."""
    token = re.sub(r"\s+", "", str(raw_label or "").lower())
    if token.startswith("(") and token.endswith(")"):
        token = token[1:-1]
    return token.rstrip(".")


# ---------------------------------------------------------------------------
# Tree construction (Phase 0 + Phase 1)
# ---------------------------------------------------------------------------

def _build_id(parent_id: str, label_key: str) -> str:
    """Build a path-style ID from parent and label key."""
    if parent_id:
        return f"{parent_id}.{label_key}"
    return label_key


def _label_key(em: EnumeratorMatch) -> str:
    """Extract the inner content of a label for use in IDs.

    (a) -> 'a', (iv) -> 'iv', (A) -> 'A', (12) -> '12'
    """
    inner = em.raw_label.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1].strip()
    inner = inner.rstrip(".")
    return inner


def _detect_section_depth_overrides(
    enumerators: list[EnumeratorMatch],
    text: str,
) -> dict[str, int]:
    """Pre-scan enumerators to detect basket sections needing depth overrides.

    Some credit agreement sections use roman numerals (i), (ii), (iii) as the
    top-level (root) clause enumeration instead of the usual alpha (a), (b), (c).
    These "basket sections" list conditions/carve-outs using roman numerals
    directly.

    Detection criteria:
    1. Every anchored position has a roman match, AND no anchored position has
       a non-ambiguous alpha-only match (i.e., pure alpha like (a), (b) that
       cannot also be roman).
    2. There are >= 3 sequential roman enumerators starting from (i).
    3. Each has a body > 50 chars (substantive clauses, not inline lists).

    Returns:
        dict mapping level_type -> overridden depth. Empty dict if no overrides.
    """
    anchored = [em for em in enumerators if em.is_anchored]
    if not anchored:
        return {}

    # Group anchored enumerators by position to handle ambiguous labels
    # (e.g., (i) appears as both alpha ord=9 and roman ord=1).
    anchored_by_pos: dict[int, set[str]] = {}
    for em in anchored:
        anchored_by_pos.setdefault(em.position, set()).add(em.level_type)

    # Every anchored position must have a roman match. If any position
    # lacks roman (e.g., pure alpha like (a), (b)), this is not a basket.
    for pos, types in anchored_by_pos.items():
        if LEVEL_ROMAN not in types:
            return {}

    # Filter to roman anchored, sorted by position (deduplicated by position)
    seen_positions: set[int] = set()
    roman_anchored: list[EnumeratorMatch] = []
    for em in sorted(anchored, key=lambda e: e.position):
        if em.level_type == LEVEL_ROMAN and em.position not in seen_positions:
            roman_anchored.append(em)
            seen_positions.add(em.position)

    # Must start from ordinal 1 (i.e. "(i)")
    if not roman_anchored or roman_anchored[0].ordinal != 1:
        return {}

    # Check sequential from (i) — need >= 3
    sequential_count = 0
    expected_ordinal = 1
    for em in roman_anchored:
        if em.ordinal == expected_ordinal:
            sequential_count += 1
            expected_ordinal += 1
        elif em.ordinal > expected_ordinal:
            # Gap — stop counting sequential run
            break

    if sequential_count < 3:
        return {}

    # Check body length for each sequential roman enumerator (> 50 chars)
    # Body = text between this enumerator's match_end and the next enumerator's
    # position (or end of text for the last one).
    all_positions = sorted({em.position for em in enumerators})
    for em in roman_anchored[:sequential_count]:
        # Find next enumerator position after this one
        next_pos = len(text)
        for pos in all_positions:
            if pos > em.position:
                next_pos = pos
                break
        body_len = next_pos - em.match_end
        if body_len <= 50:
            return {}

    return {LEVEL_ROMAN: 1}


def _build_tree(
    enumerators: list[EnumeratorMatch],
    text: str,
    global_offset: int,
    line_starts: list[int],
    inline_xref_positions: set[int],
    *,
    enable_high_letter_parent_repair: bool = True,
    depth_overrides: dict[str, int] | None = None,
    para_meta: list[ParagraphMeta] | None = None,
) -> list[_MutableNode]:
    """Stack-walk algorithm to build the clause tree with inline disambiguation.

    Key improvements over the original:
    - Inline alpha/roman disambiguation using last_sibling_at_level (Phase 1)
    - Level-reset when entering a new parent (Phase 1/6)
    - Enhanced xref detection with lookback+lookahead (Phase 2)
    - Indentation scoring per node (Phase 3)
    - Basket section depth overrides (Phase 5)
    """
    _depth_overrides = depth_overrides or {}
    nodes: list[_MutableNode] = []
    node_map: dict[str, _MutableNode] = {}
    # Stack entries: (depth, node_id)
    stack: list[tuple[int, str]] = []

    # Phase 1: track last sibling at each depth for disambiguation
    last_sibling_at_level: dict[int, str] = {}

    # Group matches by position — when both alpha and roman exist at the
    # same position, we need to pick one via _classify_ambiguous()
    by_pos: dict[int, list[EnumeratorMatch]] = {}
    for em in enumerators:
        by_pos.setdefault(em.position, []).append(em)

    # Process in position order
    seen_positions: set[int] = set()
    for em in enumerators:
        if em.position in seen_positions:
            continue
        seen_positions.add(em.position)

        overlapping = by_pos[em.position]

        # Resolve alpha/roman ambiguity inline
        chosen: EnumeratorMatch
        if len(overlapping) == 1:
            chosen = overlapping[0]
        else:
            # Check for alpha/roman conflict
            types_at_pos = {o.level_type for o in overlapping}
            if "alpha" in types_at_pos and "roman" in types_at_pos:
                alpha_em = next(o for o in overlapping if o.level_type == "alpha")
                roman_em = next(o for o in overlapping if o.level_type == "roman")

                # Get the inner text for disambiguation
                lk_inner = _label_key(alpha_em).lower()

                if len(lk_inner) > 1 and lk_inner in ROMAN_VALUES:
                    # Multi-char roman (ii, iii, iv, vi, etc.) — always roman.
                    # These never represent alpha ordinals in legal text.
                    chosen = roman_em
                elif lk_inner in _AMBIGUOUS_ROMAN:
                    # Single-char ambiguous (i, v, x, l, c, d, m) — use
                    # context-sensitive 4-rule cascade
                    alpha_depth = CANONICAL_DEPTH.get("alpha", 1)
                    current_pos = alpha_em.position
                    remaining = [e for e in enumerators if e.position > current_pos]
                    decision = _classify_ambiguous_with_lookahead(
                        lk_inner,
                        alpha_depth,
                        last_sibling_at_level,
                        remaining,
                        current_pos,
                    )
                    chosen = alpha_em if decision == "alpha" else roman_em
                else:
                    # Not ambiguous — keep alpha (e.g., "b", "e", "f")
                    chosen = alpha_em

            elif "caps" in types_at_pos and "caps_roman" in types_at_pos:
                # Caps vs caps_roman disambiguation — mirrors alpha/roman pattern
                caps_em = next(o for o in overlapping if o.level_type == "caps")
                caps_roman_em = next(o for o in overlapping if o.level_type == "caps_roman")
                lk_inner_caps = _label_key(caps_em)  # Keep uppercase for caps

                if len(lk_inner_caps) > 1 and lk_inner_caps.lower() in ROMAN_VALUES:
                    # Multi-char roman (II, III, IV, VI, etc.) — always caps_roman.
                    # These never represent sequential uppercase alpha in legal text.
                    chosen = caps_roman_em
                elif lk_inner_caps in _AMBIGUOUS_CAPS_ROMAN:
                    # Single-char ambiguous (I, V, X) — use context
                    caps_depth = CANONICAL_DEPTH.get("caps", 3)
                    last_at_caps_depth = last_sibling_at_level.get(caps_depth)
                    caps_roman_depth = CANONICAL_DEPTH.get("caps_roman", 2)
                    last_at_caps_roman_depth = last_sibling_at_level.get(caps_roman_depth)

                    # Rule 1: continues caps sequence at caps depth?
                    #   e.g., last_sibling[3] == "H" and label == "I" -> caps
                    if (last_at_caps_depth is not None
                            and len(last_at_caps_depth) == 1
                            and last_at_caps_depth.isupper()):
                        expected_next = chr(ord(last_at_caps_depth) + 1)
                        if lk_inner_caps == expected_next:
                            chosen = caps_em
                        else:
                            # Not sequential caps — check caps_roman context
                            if last_at_caps_roman_depth is not None:
                                chosen = caps_roman_em
                            else:
                                # Use lookahead: check if next caps_roman successor exists
                                cr_ord = ordinal_for("caps_roman", lk_inner_caps)
                                cr_next = next_ordinal_label("caps_roman", cr_ord) if cr_ord > 0 else None
                                caps_ord = ordinal_for("caps", lk_inner_caps)
                                caps_next = next_ordinal_label("caps", caps_ord) if caps_ord > 0 else None
                                saw_cr_successor = False
                                saw_caps_successor = False
                                current_pos = caps_em.position
                                scanned = 0
                                for candidate in enumerators:
                                    if candidate.position <= current_pos:
                                        continue
                                    if candidate.position - current_pos > 5000:
                                        break
                                    scanned += 1
                                    if scanned > 24:
                                        break
                                    ck = _label_key(candidate)
                                    if cr_next and candidate.level_type == "caps_roman" and ck == cr_next:
                                        saw_cr_successor = True
                                    if caps_next and candidate.level_type == "caps" and ck == caps_next:
                                        saw_caps_successor = True
                                    if saw_cr_successor and saw_caps_successor:
                                        break
                                if saw_cr_successor and not saw_caps_successor:
                                    chosen = caps_roman_em
                                elif saw_caps_successor and not saw_cr_successor:
                                    chosen = caps_em
                                else:
                                    # Default: caps_roman (uppercase roman is more common
                                    # than mid-alphabet caps enumeration starting at I/V/X)
                                    chosen = caps_roman_em
                    else:
                        # Rule 2: active caps_roman run at caps_roman depth?
                        if last_at_caps_roman_depth is not None:
                            chosen = caps_roman_em
                        else:
                            # Use lookahead
                            cr_ord = ordinal_for("caps_roman", lk_inner_caps)
                            cr_next = next_ordinal_label("caps_roman", cr_ord) if cr_ord > 0 else None
                            caps_ord = ordinal_for("caps", lk_inner_caps)
                            caps_next = next_ordinal_label("caps", caps_ord) if caps_ord > 0 else None
                            saw_cr_successor = False
                            saw_caps_successor = False
                            current_pos = caps_em.position
                            scanned = 0
                            for candidate in enumerators:
                                if candidate.position <= current_pos:
                                    continue
                                if candidate.position - current_pos > 5000:
                                    break
                                scanned += 1
                                if scanned > 24:
                                    break
                                ck = _label_key(candidate)
                                if cr_next and candidate.level_type == "caps_roman" and ck == cr_next:
                                    saw_cr_successor = True
                                if caps_next and candidate.level_type == "caps" and ck == caps_next:
                                    saw_caps_successor = True
                                if saw_cr_successor and saw_caps_successor:
                                    break
                            if saw_cr_successor and not saw_caps_successor:
                                chosen = caps_roman_em
                            elif saw_caps_successor and not saw_cr_successor:
                                chosen = caps_em
                            else:
                                # Default: caps_roman
                                chosen = caps_roman_em
                else:
                    # Not ambiguous — keep caps (e.g., "B", "C", "E", "F")
                    chosen = caps_em

            else:
                # No alpha/roman or caps/caps_roman conflict — pick first by depth order
                overlapping_sorted = sorted(
                    overlapping,
                    key=lambda o: CANONICAL_DEPTH.get(o.level_type, 99),
                )
                chosen = overlapping_sorted[0]

        depth = _depth_overrides.get(
            chosen.level_type,
            CANONICAL_DEPTH.get(chosen.level_type, 1),
        )

        # P5-3: Collapse level skips. If the canonical depth would skip levels
        # (e.g., alpha at depth 1 -> caps at depth 3 with no roman at depth 2),
        # collapse to parent_depth + 1 to maintain contiguous depth.
        if stack:
            parent_depth = stack[-1][0]
            if depth > parent_depth + 1:
                depth = parent_depth + 1

        lk = _label_key(chosen)
        xref = _is_xref(
            text, chosen.position, chosen.match_end,
            level_type=chosen.level_type, ordinal=chosen.ordinal,
        )
        forced_parent_id = ""
        is_inline_high_letter_continuation = False

        # Phase 6: mark inline enumerations as xref
        if chosen.position in inline_xref_positions:
            xref = True

        # Phase 3: compute indentation score
        indent_score = compute_indentation(chosen.position, text, line_starts)

        # High-letter continuation repair for inline (x)/(y)/(z)-style markers.
        # These often appear as continuations inside an existing root-alpha clause
        # and should not be promoted to new root-level branches.
        if chosen.level_type == "alpha" and chosen.ordinal >= 24:
            primary_root_alpha: _MutableNode | None = next(
                (
                    n for n in nodes
                    if n.level_type == "alpha" and n.depth == 1 and n.parent_id == ""
                ),
                None,
            )
            active_root_alpha: _MutableNode | None = None
            for stack_depth, stack_node_id in reversed(stack):
                if stack_depth != 1:
                    continue
                candidate = node_map.get(stack_node_id)
                if candidate and candidate.level_type == "alpha" and candidate.parent_id == "":
                    active_root_alpha = candidate
                    break

            root_alpha_ordinals = {
                n.ordinal
                for n in nodes
                if n.level_type == "alpha" and n.depth == 1 and n.parent_id == ""
            }
            sparse_root_alpha_context = len(root_alpha_ordinals) <= 5

            looks_inline = _looks_like_inline_high_letter_continuation(
                text,
                chosen.position,
                is_anchored=chosen.is_anchored,
                primary_root_anchored=bool(primary_root_alpha and primary_root_alpha.is_anchored),
                allow_punctuation=sparse_root_alpha_context,
            )
            if looks_inline:
                is_inline_high_letter_continuation = True
                # Treat these as cross-reference-like by default. Confidence
                # scoring applies an additional continuation penalty.
                xref = True
            next_pos = len(text)
            for future in enumerators:
                if future.position > chosen.position:
                    next_pos = future.position
                    break
            body_len = max(0, next_pos - chosen.match_end)
            anchored_long_body = chosen.is_anchored and body_len > 500

            if enable_high_letter_parent_repair:
                if active_root_alpha is not None and stack and stack[-1][0] >= 2:
                    forced_parent_id = active_root_alpha.id
                elif (
                    primary_root_alpha is not None
                    and looks_inline
                    and not anchored_long_body
                ):
                    forced_parent_id = (
                        active_root_alpha.id
                        if active_root_alpha is not None
                        else primary_root_alpha.id
                    )

        # P3a: proviso context detection — reject inline proviso enumerators.
        # Covers high-letter labels (t-z, ordinal >= 20) in proviso context
        # that the existing high-letter block may have missed, AND low-letter
        # labels like (a)/(b)/(c) following "except that", "subject to", etc.
        #
        # Two detection paths:
        #   1. Direct proviso keyword in 200-char lookback.
        #   2. Continuation: a preceding unanchored alpha sibling was already
        #      tagged as proviso-xref, so this label is part of the same
        #      inline enumeration (e.g., "except that (a)..., (b)..., (c)...").
        is_proviso = False
        if chosen.level_type == "alpha" and not xref:
            is_proviso = _is_proviso_context(text, chosen.position)
            # Continuation check: any prior root-alpha node marked proviso-xref?
            if not is_proviso and not chosen.is_anchored:
                for prev in reversed(nodes):
                    if prev.level_type != "alpha" or prev.depth != depth:
                        continue
                    if getattr(prev, "_proviso_xref", False):
                        is_proviso = True
                        break
                    # Stop if we hit an anchored structural node — different run
                    if prev.is_anchored and not prev.is_xref:
                        break
            if is_proviso:
                if chosen.ordinal >= 20:
                    # High-letter in proviso — always xref + inline penalty
                    xref = True
                    is_inline_high_letter_continuation = True
                elif not chosen.is_anchored:
                    # Low-letter in proviso — xref only when not at line start
                    # (anchored labels are more likely genuine structure)
                    xref = True

        # Pop stack until we find a node with depth < current depth
        while stack and stack[-1][0] >= depth:
            stack.pop()

        # Determine parent
        parent_id = forced_parent_id or (stack[-1][1] if stack else "")

        node_id = _build_id(parent_id, lk)

        # Handle duplicate IDs by appending a counter
        base_id = node_id
        counter = 2
        while node_id in node_map:
            node_id = f"{base_id}_dup{counter}"
            counter += 1

        header_start = chosen.match_end
        header = _extract_header(text, header_start)

        node = _MutableNode(
            id=node_id,
            label=chosen.raw_label,
            depth=depth,
            level_type=chosen.level_type,
            span_start=chosen.position + global_offset,
            span_end=len(text) + global_offset,  # Placeholder; fixed in post-pass
            header_text=header,
            parent_id=parent_id,
            children_ids=[],
            ordinal=chosen.ordinal,
            is_xref=xref,
            is_inline_high_letter_continuation=is_inline_high_letter_continuation,
            is_anchored=chosen.is_anchored,
            indentation_score=indent_score,
            match_end_local=chosen.match_end,
        )

        # P3a: tag node for proviso-continuation propagation
        if is_proviso and xref:
            node._proviso_xref = True

        # Register as child of parent
        if parent_id and parent_id in node_map:
            node_map[parent_id].children_ids.append(node_id)

        node_map[node_id] = node
        nodes.append(node)
        stack.append((depth, node_id))

        # Phase 1: update last_sibling_at_level
        last_sibling_at_level[depth] = lk

        # Phase 1/6: level-reset — purge deeper levels
        for deeper in list(last_sibling_at_level):
            if deeper > depth:
                del last_sibling_at_level[deeper]

    return nodes


# ---------------------------------------------------------------------------
# Span computation
# ---------------------------------------------------------------------------

def _compute_spans(nodes: list[_MutableNode], text_len: int, global_offset: int) -> None:
    """Set span_end for each node.

    span_end of a node = span_start of its next sibling, or parent's span_end,
    or end of text.
    """
    if not nodes:
        return

    # Build sibling groups: nodes sharing the same parent_id
    by_parent: dict[str, list[_MutableNode]] = {}
    for n in nodes:
        by_parent.setdefault(n.parent_id, []).append(n)

    # Sort each sibling group by span_start
    for siblings in by_parent.values():
        siblings.sort(key=lambda n: n.span_start)

    # Node lookup
    node_map = {n.id: n for n in nodes}

    # Process each sibling group
    for parent_id, siblings in by_parent.items():
        # Determine the end boundary for this group
        if parent_id and parent_id in node_map:
            group_end = node_map[parent_id].span_end
        else:
            group_end = text_len + global_offset

        for i, sib in enumerate(siblings):
            if i + 1 < len(siblings):
                sib.span_end = siblings[i + 1].span_start
            else:
                sib.span_end = group_end


# ---------------------------------------------------------------------------
# Confidence scoring (Phases 3 + 4)
# ---------------------------------------------------------------------------

def _compute_confidence(
    nodes: list[_MutableNode],
    text: str,
    global_offset: int,
    *,
    max_depth: int = 4,
    preamble_inline_positions: set[int] | None = None,
    para_meta: list[ParagraphMeta] | None = None,
) -> list[tuple[_MutableNode, bool, bool, bool, bool, float, str]]:
    """Compute per-node confidence flags with 5-signal scoring.

    Returns list of (node, anchor_ok, run_length_ok, gap_ok,
                      is_structural_candidate, parse_confidence, demotion_reason)

    Improvements:
    - 5th signal: indentation_score (weighted at 0.05)
    - Singleton handling uses confidence penalty (0.85x), not hard-kill
    - Threshold-based demotion: is_structural = confidence >= 0.5
    - Ghost clause filtering: empty/near-empty bodies get demoted
    """
    # Group siblings by (parent_id, level_type)
    sibling_groups: dict[tuple[str, str], list[_MutableNode]] = {}
    for n in nodes:
        key = (n.parent_id, n.level_type)
        sibling_groups.setdefault(key, []).append(n)

    # Sort each group by ordinal
    for group in sibling_groups.values():
        group.sort(key=lambda n: n.ordinal)

    # Pre-compute group properties
    group_run_ok: dict[tuple[str, str], bool] = {}

    # Per-node gap scoring: compute each node's gap from its nearest
    # predecessor sibling.  Unlike the old group-level boolean, this
    # lets (a)(b)(c) keep gap_ok=True while (x) gets gap_ok=False.
    node_gap_ok: dict[str, bool] = {}
    # Track nodes that are "orphan high-alpha" — high-letter alpha clauses
    # that follow low-letter structural siblings with a huge gap.
    # These are almost always variable placeholders like (x)/(y)/(z).
    orphan_high_alpha_ids: set[str] = set()

    for key, group in sibling_groups.items():
        # Run length: >= 2 siblings means the level is substantiated
        group_run_ok[key] = len(group) >= 2

        # Per-node gap: for each node, check distance to predecessor
        for i, n in enumerate(group):
            if i == 0:
                # First sibling — gap from 0 to its ordinal
                gap_from_pred = n.ordinal - 1  # ordinal 1 = no gap
            else:
                gap_from_pred = n.ordinal - group[i - 1].ordinal - 1

            node_gap_ok[n.id] = gap_from_pred <= 5

            # Orphan high-alpha detection: alpha clause at ordinal >= 20
            # with gap >= 8 from nearest predecessor.  The predecessor
            # must be at a low ordinal (< 15), confirming this is a
            # placeholder pattern like (a)(b)(c)...(x)(y)(z).
            if (
                n.level_type == "alpha"
                and n.ordinal >= 20
                and gap_from_pred >= 8
            ):
                pred_ordinal = group[i - 1].ordinal if i > 0 else 0
                if pred_ordinal < 15:
                    orphan_high_alpha_ids.add(n.id)

    # Section-level density signals (used for targeted penalties).
    anchored_ratio = (
        sum(1 for n in nodes if n.is_anchored) / len(nodes)
        if nodes else 0.0
    )
    is_dense_low_anchor_section = len(nodes) >= 120 and anchored_ratio <= 0.10

    # Capture duplicate IDs created during tree build (`_dupN` suffix).
    duplicate_ids = {
        n.id for n in nodes if re.search(r"_dup\d+$", n.id)
    }
    preferred_duplicate_ids: set[str] = set()
    if duplicate_ids:
        # When an xref mention claims an ID early, the later anchored
        # true clause gets `_dupN`. Preserve the best candidate for
        # each duplicate family so the genuine structural clause isn't
        # hard-demoted to confidence=0.0.
        by_base: dict[str, list[_MutableNode]] = {}
        for n in nodes:
            base_id = re.sub(r"_dup\d+$", "", n.id)
            by_base.setdefault(base_id, []).append(n)

        for group in by_base.values():
            if len(group) < 2:
                continue
            # Find the best candidate: anchored + non-xref preferred.
            # Tiebreaker: prefer LATER positions — structural clauses
            # come after their xrefs in introductory text.
            preferred = max(
                group,
                key=lambda n: (
                    1 if n.is_anchored else 0,
                    1 if not n.is_xref else 0,
                    n.span_start,  # later position wins
                ),
            )
            # Always select the best candidate as preferred, even if
            # imperfect — prevents demoting ALL candidates when none
            # are both anchored and non-xref.
            preferred_duplicate_ids.add(preferred.id)
    # Detect root high-letter branches that are followed by low root-alpha
    # ordinals shortly afterward (a common inline-reference artifact).
    root_high_letter_with_low_reset_ids: set[str] = set()
    root_alphas_by_pos = sorted(
        [
            n for n in nodes
            if n.level_type == "alpha" and n.parent_id == "" and n.ordinal > 0
        ],
        key=lambda n: n.span_start,
    )
    for idx, node in enumerate(root_alphas_by_pos):
        if node.ordinal < 24:
            continue
        for follower in root_alphas_by_pos[idx + 1: idx + 9]:
            if follower.ordinal <= 5:
                root_high_letter_with_low_reset_ids.add(node.id)
                break

    # High-alpha-start detection: when the FIRST root-level alpha in a
    # section starts at ordinal >= 23 (w), these are variable placeholders
    # like "(x) aggregate amounts and (y) outstanding balance" — not
    # structural clauses.  Demote all root-level high-letter alphas.
    high_alpha_start_ids: set[str] = set()
    if root_alphas_by_pos:
        first_root_alpha = root_alphas_by_pos[0]
        if first_root_alpha.ordinal >= 23:  # w=23, x=24, y=25, z=26
            for n in root_alphas_by_pos:
                if n.ordinal >= 23:
                    high_alpha_start_ids.add(n.id)
                    n.is_xref = True

    results: list[tuple[_MutableNode, bool, bool, bool, bool, float, str]] = []

    for n in nodes:
        key = (n.parent_id, n.level_type)
        anchor_ok = n.is_anchored
        run_length_ok = group_run_ok.get(key, False)
        gap_ok = node_gap_ok.get(n.id, True)
        not_xref = not n.is_xref

        # Enhanced indentation score using HTML paragraph metadata.
        # Structural labels are ALWAYS first content in their own <p>;
        # xref/variable labels are ALWAYS mid-paragraph.
        indent_score = n.indentation_score
        if para_meta:
            local_pos = n.span_start - global_offset
            containing = _find_containing_paragraph(local_pos, para_meta)
            if containing is not None and containing.char_offset >= 0:
                distance = local_pos - containing.char_offset
                if distance < 5:
                    # At paragraph start — strong structural signal
                    indent_score = 1.0
                else:
                    # Mid-paragraph — likely xref or variable
                    indent_score = 0.0

        # Full 5-signal scoring
        confidence = (
            _WEIGHT_ANCHOR * (1.0 if anchor_ok else 0.0)
            + _WEIGHT_RUN * (1.0 if run_length_ok else 0.0)
            + _WEIGHT_GAP * (1.0 if gap_ok else 0.0)
            + _WEIGHT_NOT_XREF * (1.0 if not_xref else 0.0)
            + _WEIGHT_INDENT * indent_score
        )

        # Singleton hard demotion: a single isolated enumerator at a
        # given (parent, level_type) is almost never structural in legal
        # contracts.  Cap confidence below threshold to force demotion.
        # Exceptions:
        #   1. [Reserved] / intentionally omitted sections
        #   2. Anchored + non-xref singletons with real body text — these
        #      are legitimate single-clause subsections (common in legal
        #      text, e.g., a section with only one sub-clause).
        if not run_length_ok:
            is_reserved = _RESERVED_SECTION_RE.search(n.header_text or "")
            is_anchored_genuine = anchor_ok and not_xref
            if not is_reserved and not is_anchored_genuine:
                confidence = min(confidence, 0.45)

        # Unanchored long runs in dense text are a frequent false-structure source.
        if is_dense_low_anchor_section and run_length_ok and not anchor_ok:
            confidence *= _UNANCHORED_RUN_PENALTY

        if n.is_inline_high_letter_continuation:
            confidence *= _INLINE_HIGH_LETTER_CONTINUATION_PENALTY

        # Unanchored root high-letter labels (x/y/z) are frequently inline
        # continuations lifted to root by formatting artifacts.
        if (
            n.level_type == "alpha"
            and n.parent_id == ""
            and n.ordinal >= 24
            and not anchor_ok
        ):
            confidence *= _ROOT_HIGH_LETTER_PENALTY
        if n.id in root_high_letter_with_low_reset_ids:
            confidence *= 0.55

        # High-alpha-start demotion: root-level (w)(x)(y)(z) when the
        # section's first alpha starts at ordinal >= 23.
        if n.id in high_alpha_start_ids:
            confidence = min(confidence, 0.35)

        # Orphan high-alpha demotion: alpha clauses at ordinal >= 20 that
        # create a gap >= 8 from their nearest low-ordinal predecessor.
        # Pattern: real (a)(b)(c) followed by variable placeholders (x)(y)(z).
        # Hard-demote — these are NEVER structural.
        if n.id in orphan_high_alpha_ids:
            confidence = min(confidence, 0.30)

        # Depth-1 strictness: unanchored xref-like alpha nodes are usually
        # inline references (e.g., "Section 2.14(a)") and should require
        # unusually strong body/header evidence to stay structural.
        if (
            max_depth == 1
            and n.depth == 1
            and n.level_type == "alpha"
            and n.is_xref
            and not anchor_ok
        ):
            body_end_local = n.span_end - global_offset
            body_len = max(0, body_end_local - n.match_end_local)
            heading_like = bool(
                re.search(r"[A-Za-z]{4,}\s+[A-Za-z]{4,}", n.header_text or ""),
            )
            if not (body_len >= 220 and heading_like):
                confidence = min(confidence, 0.45)

        # P3c: ultra-short clause body demotion — unanchored bodies < 30 chars
        # are almost certainly xref list items, not structural clauses.
        # Anchored short bodies (e.g. "(a) Reserved.") are legitimate and
        # handled by the ghost clause filter if truly empty.
        body_end_local_p3c = n.span_end - global_offset
        body_len_p3c = max(0, body_end_local_p3c - n.match_end_local)
        if body_len_p3c < 30 and not anchor_ok and confidence > 0.45:
            confidence = 0.45

        # P4-1: Preamble inline enumeration demotion — roman enumerators
        # detected as preamble inline text (before first alpha clause) should
        # not be structural regardless of run/gap signals.
        _preamble_set = preamble_inline_positions or set()
        local_pos = n.span_start - global_offset
        if local_pos in _preamble_set and confidence >= 0.5:
            confidence = 0.45

        # Task 10.6 Fix 1: Xref proximity penalty — second-pass safety net.
        # If "Section X.Y" (or similar) appears within 20 chars before the
        # match, penalise confidence even if _is_xref() didn't fire.  Uses
        # the raw text, not the lookback-based patterns in _is_xref().
        local_match_pos = n.span_start - global_offset
        prox_start = max(0, local_match_pos - 20)
        prox_window = text[prox_start:local_match_pos]
        if _XREF_PROXIMITY_RE.search(prox_window):
            confidence -= 0.15

        # Task 10.6 Fix 2: xref-suspected demotion at borderline confidence.
        # When _is_xref() flagged the label (even if other signals boosted
        # it) and the resulting confidence is still borderline (< 0.60),
        # cap at 0.45 (non-structural).
        if n.is_xref and confidence < 0.60:
            confidence = min(confidence, 0.45)

        # Threshold-based demotion
        is_structural = confidence >= 0.5

        # Phase 4: Ghost clause filtering
        demotion_reason = ""
        if is_structural:
            # Check body text for ghost clause
            body_start_local = n.match_end_local
            body_end_local = n.span_end - global_offset
            if 0 <= body_start_local <= body_end_local <= len(text):
                body_text = text[body_start_local:body_end_local]
                if _is_ghost_clause(body_text):
                    is_structural = False
                    demotion_reason = "ghost_body"

        if n.id in duplicate_ids and n.id not in preferred_duplicate_ids:
            is_structural = False
            demotion_reason = "duplicate_id_collision"
            confidence = 0.0

        if not is_structural and not demotion_reason:
            if not run_length_ok:
                demotion_reason = "singleton"
            else:
                reasons: list[str] = []
                if not anchor_ok:
                    reasons.append("not_anchored")
                if not gap_ok:
                    reasons.append("ordinal_gap")
                if n.is_xref:
                    reasons.append("cross_reference")
                if reasons:
                    demotion_reason = "; ".join(reasons)

        results.append((
            n, anchor_ok, run_length_ok, gap_ok,
            is_structural, round(confidence, 4), demotion_reason,
        ))

    # Depth-1 first-structural authority:
    # If an anchored non-xref "(a)" appears early, demote earlier unanchored
    # alpha roots that are likely preamble/xref noise.
    if max_depth == 1 and results:
        candidate_idxs: list[int] = []
        alpha_depth1_starts: list[int] = []
        for idx, (node, anchor_ok, _r, _g, is_struct, conf, _reason) in enumerate(results):
            if node.depth != 1 or node.level_type != "alpha":
                continue
            alpha_depth1_starts.append(node.span_start)
            if (
                _normalized_label_token(node.label) == "a"
                and anchor_ok
                and not node.is_xref
                and (is_struct or conf >= 0.45)
            ):
                candidate_idxs.append(idx)

        if candidate_idxs and alpha_depth1_starts:
            first_a_idx = min(candidate_idxs, key=lambda i: results[i][0].span_start)
            first_a_start = results[first_a_idx][0].span_start
            earliest_alpha_start = min(alpha_depth1_starts)
            if first_a_start - earliest_alpha_start <= 1200:
                for idx, (
                    node,
                    anchor_ok,
                    run_length_ok,
                    gap_ok,
                    is_structural,
                    confidence,
                    reason,
                ) in enumerate(results):
                    if idx == first_a_idx:
                        continue
                    if node.depth != 1 or node.level_type != "alpha":
                        continue
                    if node.span_start >= first_a_start:
                        continue
                    if anchor_ok:
                        continue
                    if not is_structural:
                        continue
                    demotion = "pre_anchor_noise" if not reason else f"{reason}; pre_anchor_noise"
                    results[idx] = (
                        node,
                        anchor_ok,
                        run_length_ok,
                        gap_ok,
                        False,
                        min(confidence, 0.49),
                        demotion,
                    )

    # ── P0: Duplicate-lineage demotion ─────────────────────────────
    # Any node whose ID contains _dup is an artifact of duplicate ID
    # collision.  Demote the entire lineage (root + descendants).
    # Preferred duplicates AND their descendants are protected.
    duplicate_lineage_ids = {n.id for n in nodes if "_dup" in n.id}
    duplicate_root_ids = {
        n.id for n in nodes if re.search(r"_dup\d+$", n.id)
    }
    # Expand preferred set to include descendants of preferred dups
    protected_dup_ids = set(preferred_duplicate_ids)
    for nid in duplicate_lineage_ids:
        for pref_id in preferred_duplicate_ids:
            if nid.startswith(pref_id + "."):
                protected_dup_ids.add(nid)
                break
    for idx, (node, a_ok, rl_ok, g_ok, _s, _c, _r) in enumerate(
        results,
    ):
        if (
            node.id in duplicate_lineage_ids
            and node.id not in protected_dup_ids
        ):
            results[idx] = (
                node, a_ok, rl_ok, g_ok,
                False, 0.0,
                "duplicate_id_collision"
                if node.id in duplicate_root_ids
                else "duplicate_lineage_descendant",
            )

    # ── Upward structural propagation (pass 1) ────────────────────
    # Promote non-structural parents with ≥N structural children when
    # demotion was for soft reasons.  Bottom-up so cascading works
    # naturally (deepest nodes processed first).
    children_of: dict[str, list[int]] = {}
    for idx, (node, *_rest) in enumerate(results):
        if node.parent_id:
            children_of.setdefault(node.parent_id, []).append(idx)

    promoted_ids: set[str] = set()

    def _upward_promote() -> int:
        """Single bottom-up pass; returns count of new promotions."""
        count = 0
        for idx in sorted(
            range(len(results)),
            key=lambda i: results[i][0].depth,
            reverse=True,
        ):
            nd, a, r, g, strukt, conf, rsn = results[idx]
            if strukt:
                continue
            if any(kw in rsn for kw in _HARD_DEMOTION_KEYWORDS):
                continue
            if conf < _PROMOTION_CONFIDENCE_FLOOR:
                continue
            child_indices = children_of.get(nd.id, [])
            sc = sum(1 for ci in child_indices if results[ci][4])
            # Low-confidence xref nodes need stronger child evidence
            # to override the heuristic (genuine xrefs like
            # "Section 2.14(a)" rarely have 3+ structural children).
            required = _STRUCTURAL_CHILDREN_THRESHOLD
            if nd.is_xref and conf < 0.20:
                required = max(required, 3)
            if sc >= required:
                results[idx] = (nd, a, r, g, True, conf, "")
                promoted_ids.add(nd.id)
                count += 1
        return count

    # ── Iterative upward promotion + parent-consistency ─────────
    # Loop: promote → demote → promote until no new promotions.
    # Handles multi-level chains (depth 3-4) that need cascading
    # propagation through intermediate levels.
    by_id = {node.id: idx for idx, (node, *_rest) in enumerate(results)}
    _MAX_PROMOTION_ROUNDS = 5

    for _round in range(_MAX_PROMOTION_ROUNDS):
        new_promotions = _upward_promote()
        if new_promotions == 0 and _round > 0:
            break

        # Parent-consistency: demote structural children of
        # non-structural parents using a SNAPSHOT to prevent
        # cascading within a single pass.
        structural_snapshot = {
            results[i][0].id: results[i][4]
            for i in range(len(results))
        }
        for idx, (
            node, anchor_ok, run_length_ok, gap_ok,
            is_structural, confidence, reason,
        ) in enumerate(results):
            if not is_structural:
                continue
            if node.id in promoted_ids:
                continue
            parent = node.parent_id
            if not parent:
                continue
            if parent not in by_id:
                continue
            if structural_snapshot.get(parent, True):
                continue
            # Keep strong anchored-run children structural —
            # unless parent is duplicate lineage.
            if (
                anchor_ok
                and run_length_ok
                and confidence >= 0.75
                and "_dup" not in parent
            ):
                continue
            demotion = "non_structural_ancestor"
            if reason:
                demotion = f"{reason}; {demotion}"
            results[idx] = (
                node, anchor_ok, run_length_ok, gap_ok,
                False, confidence, demotion,
            )

    return results


# ---------------------------------------------------------------------------
# Paragraph metadata helpers
# ---------------------------------------------------------------------------


def _find_containing_paragraph(
    pos: int,
    para_meta: list[ParagraphMeta],
) -> ParagraphMeta | None:
    """Find the ParagraphMeta whose char_offset region contains *pos*.

    Uses bisect for O(log n) lookup.  Paragraphs are assumed to be sorted
    by ``char_offset`` in ascending order, with each paragraph spanning
    from its ``char_offset`` to the next paragraph's ``char_offset``.

    Args:
        pos: Character position in the normalized text.
        para_meta: Sorted list of ParagraphMeta (by char_offset).

    Returns:
        The containing ParagraphMeta, or None if *pos* falls before all
        paragraphs or *para_meta* is empty.
    """
    if not para_meta:
        return None

    # Build list of offsets for bisect (only consider paragraphs with
    # valid char_offsets, i.e. >= 0)
    offsets = [m.char_offset for m in para_meta if m.char_offset >= 0]
    valid_metas = [m for m in para_meta if m.char_offset >= 0]

    if not offsets:
        return None

    # bisect_right gives us the index of the first offset > pos,
    # so the containing paragraph is at index - 1.
    idx = bisect.bisect_right(offsets, pos) - 1
    if idx < 0:
        return None
    return valid_metas[idx]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_clauses(
    text: str,
    *,
    global_offset: int = 0,
    max_depth: int = 4,
    para_meta: list[ParagraphMeta] | None = None,
) -> list[ClauseNode]:
    """Parse enumerated clauses in text into a flat list of ClauseNode.

    Algorithm:
    1. Scan text with 4 regex patterns (alpha, roman, caps, numeric)
       — both alpha and roman returned at ambiguous positions
    2. Detect inline enumerations (3+ same-type on one line with separators)
    3. Stack-walk: build tree with inline alpha/roman disambiguation
       using last_sibling_at_level context
    4. Compute span boundaries
    5. 5-signal confidence scoring with singleton hard invariant,
       threshold demotion, and ghost clause filtering

    Args:
        text: Section text to parse.
        global_offset: Offset to add to all positions (for global coordinates).
        max_depth: Maximum nesting depth to emit (1-4). Defaults to 4.
        para_meta: Optional paragraph metadata extracted from HTML before
            normalization.  Threaded to ``_build_tree`` and
            ``_compute_confidence`` for future use as a structural signal
            (Task 5).  Currently accepted but not used in scoring.

    Returns:
        Flat list of ClauseNode (tree structure via parent_id/children_ids).
    """
    if not text:
        return []

    if max_depth < 1:
        return []
    if max_depth > 4:
        max_depth = 4

    # Pre-compute line starts for anchor checking and indentation
    line_starts = compute_line_starts(text)

    # Step 1: Scan for all enumerators (both alpha and roman at same position)
    raw_matches = scan_enumerators(
        text, line_starts, deduplicate_alpha_roman=False,
    )
    if not raw_matches:
        return []

    # Depth-1 mode: keep alpha+roman for local disambiguation of ambiguous
    # labels (e.g., i/ii), but bypass high-letter parent-repair logic that
    # exists to support deeper stacks.
    if max_depth == 1:
        raw_matches = [
            m for m in raw_matches if m.level_type in {"alpha", "roman"}
        ]
        if not raw_matches:
            return []

    # Step 2: Detect inline enumerations
    inline_positions = _detect_inline_enums(raw_matches, text, line_starts)

    # Step 2.5: Detect basket section depth overrides (roman at depth 1)
    depth_overrides = _detect_section_depth_overrides(raw_matches, text)

    # Step 2.6: Detect preamble inline enumerations (roman before first alpha)
    preamble_positions = _detect_preamble_inline_enums(
        raw_matches, text, line_starts, depth_overrides,
    )
    inline_positions |= preamble_positions

    # Step 2.7: Detect inline cross-reference enumerations
    inline_xref_positions = _detect_inline_xref_enums(raw_matches, text, line_starts)
    inline_positions |= inline_xref_positions

    # Step 3: Build tree via stack-walk with inline disambiguation
    mutable_nodes = _build_tree(
        raw_matches,
        text,
        global_offset,
        line_starts,
        inline_positions,
        enable_high_letter_parent_repair=max_depth > 1,
        depth_overrides=depth_overrides,
        para_meta=para_meta,
    )
    if not mutable_nodes:
        return []

    # Step 4: Compute span boundaries
    _compute_spans(mutable_nodes, len(text), global_offset)

    # Optional depth cap: build full tree first (for robust disambiguation),
    # then prune deeper nodes from emitted output.
    if max_depth < 4:
        mutable_nodes = [node for node in mutable_nodes if node.depth <= max_depth]
        if not mutable_nodes:
            return []
        kept_ids = {node.id for node in mutable_nodes}
        for node in mutable_nodes:
            if node.parent_id and node.parent_id not in kept_ids:
                node.parent_id = ""
            node.children_ids = [
                child_id for child_id in node.children_ids if child_id in kept_ids
            ]

    # Step 5: Confidence scoring with ghost clause filtering
    scored = _compute_confidence(
        mutable_nodes,
        text,
        global_offset,
        max_depth=max_depth,
        preamble_inline_positions=preamble_positions,
        para_meta=para_meta,
    )

    # Convert to frozen ClauseNode
    result: list[ClauseNode] = []
    for node, anchor_ok, run_length_ok, gap_ok, is_structural, confidence, demotion in scored:
        clause = ClauseNode(
            id=node.id,
            label=node.label,
            depth=node.depth,
            level_type=node.level_type,
            span_start=node.span_start,
            span_end=node.span_end,
            header_text=node.header_text,
            parent_id=node.parent_id,
            children_ids=tuple(node.children_ids),
            anchor_ok=anchor_ok,
            run_length_ok=run_length_ok,
            gap_ok=gap_ok,
            indentation_score=round(node.indentation_score, 4),
            xref_suspected=node.is_xref,
            is_structural_candidate=is_structural,
            parse_confidence=confidence,
            demotion_reason=demotion,
        )
        result.append(clause)

    return result


def resolve_path(nodes: list[ClauseNode], path: list[str]) -> ClauseNode | None:
    """Resolve a clause path like ['(d)', '(iv)', '(A)'] to a node.

    The path elements are raw labels including parentheses.
    Walks the tree level by level, matching labels to children.

    Args:
        nodes: Flat list of ClauseNode (as returned by parse_clauses).
        path: List of raw labels, e.g. ['(d)', '(iv)', '(A)'].

    Returns:
        The matching ClauseNode, or None if not found.
    """
    if not path or not nodes:
        return None

    node_map = {n.id: n for n in nodes}

    # Normalize labels for comparison (strip internal whitespace)
    def _normalize_label(label: str) -> str:
        return re.sub(r"\s+", "", label)

    # Start: find root-level nodes matching the first path element
    target_label = _normalize_label(path[0])
    candidates = [
        n for n in nodes
        if n.parent_id == "" and _normalize_label(n.label) == target_label
    ]

    if not candidates:
        return None

    current = candidates[0]

    for step_label in path[1:]:
        target = _normalize_label(step_label)
        found = False
        for child_id in current.children_ids:
            child = node_map.get(child_id)
            if child and _normalize_label(child.label) == target:
                current = child
                found = True
                break
        if not found:
            return None

    return current


@dataclass(frozen=True, slots=True)
class ClauseTree:
    """Wrapper API around flat clause nodes for parity with VP-style consumers."""

    nodes: tuple[ClauseNode, ...]

    @classmethod
    def from_text(cls, text: str, *, global_offset: int = 0) -> ClauseTree:
        return cls(nodes=tuple(parse_clauses(text, global_offset=global_offset)))

    @property
    def roots(self) -> tuple[ClauseNode, ...]:
        return tuple(n for n in self.nodes if n.parent_id == "")

    def node_by_id(self, node_id: str) -> ClauseNode | None:
        for node in self.nodes:
            if node.id == node_id:
                return node
        return None

    def children_of(self, node_id: str) -> tuple[ClauseNode, ...]:
        return tuple(n for n in self.nodes if n.parent_id == node_id)

    def resolve(self, path: list[str]) -> ClauseNode | None:
        return resolve_path(list(self.nodes), path)

    def as_records(self) -> list[dict[str, object]]:
        return [
            {
                "id": n.id,
                "label": n.label,
                "depth": n.depth,
                "level_type": n.level_type,
                "span_start": n.span_start,
                "span_end": n.span_end,
                "header_text": n.header_text,
                "parent_id": n.parent_id,
                "children_ids": list(n.children_ids),
                "anchor_ok": n.anchor_ok,
                "run_length_ok": n.run_length_ok,
                "gap_ok": n.gap_ok,
                "indentation_score": n.indentation_score,
                "xref_suspected": n.xref_suspected,
                "is_structural_candidate": n.is_structural_candidate,
                "parse_confidence": n.parse_confidence,
                "demotion_reason": n.demotion_reason,
            }
            for n in self.nodes
        ]


def parse_clause_tree(text: str, *, global_offset: int = 0) -> ClauseTree:
    """Convenience wrapper returning a ClauseTree object."""
    return ClauseTree.from_text(text, global_offset=global_offset)
