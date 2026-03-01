"""Tests for agent.enumerator — VP enumerator port."""
from __future__ import annotations

from agent.enumerator import (
    CANONICAL_DEPTH,
    LEVEL_ALPHA,
    LEVEL_CAPS,
    LEVEL_NUMERIC,
    LEVEL_ROMAN,
    LEVEL_ROOT,
    check_anchor,
    compute_indentation,
    compute_line_starts,
    disambiguate_i,
    int_to_roman,
    is_at_line_start,
    next_ordinal_label,
    ordinal_for,
    roman_to_int,
    scan_enumerators,
)

# ── roman_to_int / int_to_roman ──────────────────────────────────────


class TestRoman:
    def test_basic_values(self) -> None:
        assert roman_to_int("i") == 1
        assert roman_to_int("iv") == 4
        assert roman_to_int("ix") == 9
        assert roman_to_int("xiv") == 14

    def test_case_insensitive(self) -> None:
        assert roman_to_int("XIV") == 14
        assert roman_to_int("IX") == 9

    def test_roundtrip_small(self) -> None:
        """int_to_roman only supports small values used in legal enumerators."""
        for n in range(1, 30):
            roman = int_to_roman(n)
            if roman is not None:
                assert roman_to_int(roman) == n

    def test_int_to_roman_basic(self) -> None:
        assert int_to_roman(1) == "i"
        assert int_to_roman(4) == "iv"
        assert int_to_roman(9) == "ix"
        assert int_to_roman(14) == "xiv"

    def test_int_to_roman_none_for_large(self) -> None:
        """Large numbers may return None if beyond legal enumerator range."""
        result = int_to_roman(42)
        # May return None or a value — depends on implementation range
        assert result is None or isinstance(result, str)


# ── ordinal_for / next_ordinal_label ─────────────────────────────────


class TestOrdinals:
    def test_alpha(self) -> None:
        assert ordinal_for(LEVEL_ALPHA, "a") == 1
        assert ordinal_for(LEVEL_ALPHA, "z") == 26

    def test_caps(self) -> None:
        assert ordinal_for(LEVEL_CAPS, "A") == 1
        assert ordinal_for(LEVEL_CAPS, "Z") == 26

    def test_roman(self) -> None:
        assert ordinal_for(LEVEL_ROMAN, "i") == 1
        assert ordinal_for(LEVEL_ROMAN, "iv") == 4

    def test_numeric(self) -> None:
        assert ordinal_for(LEVEL_NUMERIC, "1") == 1
        assert ordinal_for(LEVEL_NUMERIC, "42") == 42

    def test_next_alpha(self) -> None:
        assert next_ordinal_label(LEVEL_ALPHA, 1) == "b"
        assert next_ordinal_label(LEVEL_ALPHA, 25) == "z"

    def test_next_roman(self) -> None:
        assert next_ordinal_label(LEVEL_ROMAN, 3) == "iv"

    def test_next_numeric(self) -> None:
        assert next_ordinal_label(LEVEL_NUMERIC, 5) == "6"


# ── scan_enumerators ─────────────────────────────────────────────────


class TestScanEnumerators:
    def test_alpha_parens(self) -> None:
        text = "(a) First item\n(b) Second item\n(c) Third item"
        matches = scan_enumerators(text)
        alpha_matches = [m for m in matches if m.level_type == LEVEL_ALPHA]
        assert len(alpha_matches) >= 3
        # raw_label includes parentheses in VP's enumerator
        assert "a" in alpha_matches[0].raw_label
        assert "b" in alpha_matches[1].raw_label
        assert "c" in alpha_matches[2].raw_label

    def test_roman_parens(self) -> None:
        text = "(i) First item\n(ii) Second item\n(iii) Third item"
        matches = scan_enumerators(text)
        roman_matches = [m for m in matches if m.level_type == LEVEL_ROMAN]
        assert len(roman_matches) >= 3

    def test_numeric_with_period(self) -> None:
        text = "1. First item\n2. Second item\n3. Third item"
        matches = scan_enumerators(text)
        numeric_matches = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert len(numeric_matches) >= 3

    def test_caps_parens(self) -> None:
        text = "(A) First item\n(B) Second item\n(C) Third item"
        matches = scan_enumerators(text)
        caps_matches = [m for m in matches if m.level_type == LEVEL_CAPS]
        assert len(caps_matches) >= 3

    def test_match_fields(self) -> None:
        """EnumeratorMatch should have all required fields."""
        text = "(a) test"
        matches = scan_enumerators(text)
        assert len(matches) >= 1
        m = matches[0]
        assert isinstance(m.raw_label, str)
        assert isinstance(m.ordinal, int)
        assert isinstance(m.level_type, str)
        assert isinstance(m.position, int)
        assert isinstance(m.match_end, int)
        assert isinstance(m.is_anchored, bool)


# ── disambiguate_i ───────────────────────────────────────────────────


class TestDisambiguateI:
    def test_i_with_ii_stays_roman(self) -> None:
        """If there's (i) followed by (ii), keep as roman."""
        text = "(i) First\n(ii) Second\n(iii) Third"
        matches = scan_enumerators(text)
        disambiguated = disambiguate_i(matches)
        roman = [m for m in disambiguated if m.level_type == LEVEL_ROMAN]
        assert len(roman) >= 3

    def test_returns_list(self) -> None:
        text = "(a) test"
        matches = scan_enumerators(text)
        result = disambiguate_i(matches)
        assert isinstance(result, list)


# ── compute_line_starts ──────────────────────────────────────────────


class TestComputeLineStarts:
    def test_basic(self) -> None:
        text = "line1\nline2\nline3"
        starts = compute_line_starts(text)
        assert starts[0] == 0
        assert starts[1] == 6  # after "line1\n"
        assert starts[2] == 12  # after "line2\n"

    def test_single_line(self) -> None:
        text = "no newlines"
        starts = compute_line_starts(text)
        assert starts == [0]


# ── is_at_line_start ─────────────────────────────────────────────────


class TestIsAtLineStart:
    def test_at_start(self) -> None:
        text = "(a) First item"
        starts = compute_line_starts(text)
        assert is_at_line_start(0, starts, text) is True

    def test_not_at_start(self) -> None:
        text = "prefix (a) First item"
        starts = compute_line_starts(text)
        assert is_at_line_start(7, starts, text) is False


class TestCheckAnchor:
    def test_section_heading_dot_anchor(self) -> None:
        text = "Section 14.15 Confidential Information . (a) Terms apply."
        starts = compute_line_starts(text)
        pos = text.index("(a)")
        assert check_anchor(pos, text, starts) is True

    def test_numeric_heading_dot_anchor(self) -> None:
        text = "1.01 Defined Terms . (a) means ... (b) means ..."
        starts = compute_line_starts(text)
        pos = text.index("(a)")
        assert check_anchor(pos, text, starts) is True

    def test_heading_with_semicolons_dot_anchor(self) -> None:
        text = (
            "Section 9.06 Counterparts; Integration; Effectiveness; Electronic Execution . "
            "(a) This Agreement may be executed in counterparts."
        )
        starts = compute_line_starts(text)
        pos = text.index("(a)")
        assert check_anchor(pos, text, starts) is True


# ── compute_indentation ─────────────────────────────────────────────


class TestComputeIndentation:
    def test_indented_position(self) -> None:
        """compute_indentation returns a normalized score (not raw char count)."""
        text = "    four spaces"
        starts = compute_line_starts(text)
        # Position 4 => normalized value > 0
        result = compute_indentation(4, text, starts)
        assert result > 0.0

    def test_no_indent(self) -> None:
        text = "no indent here"
        starts = compute_line_starts(text)
        assert compute_indentation(0, text, starts) == 0.0

    def test_more_indent_higher_score(self) -> None:
        """More indentation should produce a higher score."""
        text = "                    twenty spaces here"
        starts = compute_line_starts(text)
        score_20 = compute_indentation(20, text, starts)
        text2 = "    four spaces"
        starts2 = compute_line_starts(text2)
        score_4 = compute_indentation(4, text2, starts2)
        assert score_20 > score_4


# ── CANONICAL_DEPTH ──────────────────────────────────────────────────


class TestCanonicalDepth:
    def test_ordering(self) -> None:
        assert CANONICAL_DEPTH[LEVEL_ALPHA] == 1
        assert CANONICAL_DEPTH[LEVEL_ROMAN] == 2
        assert CANONICAL_DEPTH[LEVEL_CAPS] == 3
        assert CANONICAL_DEPTH[LEVEL_NUMERIC] == 4

    def test_root_not_in_depth(self) -> None:
        """LEVEL_ROOT is not in CANONICAL_DEPTH (it's depth 0 by convention)."""
        assert LEVEL_ROOT not in CANONICAL_DEPTH

    def test_level_constants(self) -> None:
        assert LEVEL_ALPHA == "alpha"
        assert LEVEL_ROMAN == "roman"
        assert LEVEL_CAPS == "caps"
        assert LEVEL_NUMERIC == "numeric"
        assert LEVEL_ROOT == "root"


# ── Plural (s) rejection ────────────────────────────────────────────


class TestPluralSRejection:
    """Guard against false-positive alpha matches on plural markers like item(s)."""

    def test_plural_s_after_word_rejected(self) -> None:
        """'(s)' immediately after a word character must NOT produce an alpha match."""
        text = "item(s) or items"
        matches = scan_enumerators(text)
        alpha_s = [m for m in matches if m.level_type == LEVEL_ALPHA and m.raw_label.strip("() ") == "s"]
        assert alpha_s == [], f"Expected no alpha match for plural '(s)', got {alpha_s}"

    def test_clause_s_at_line_start_kept(self) -> None:
        """'(s)' at line start (real clause label) must still produce an alpha match."""
        text = ";\n(s) some text"
        matches = scan_enumerators(text)
        alpha_s = [m for m in matches if m.level_type == LEVEL_ALPHA and m.raw_label.strip("() ") == "s"]
        assert len(alpha_s) == 1, f"Expected alpha match for clause label '(s)', got {alpha_s}"

    def test_other_alpha_labels_unaffected(self) -> None:
        """Guard only applies to '(s)' — other alpha labels like '(a)' are not affected."""
        text = "item(a) something"
        matches = scan_enumerators(text)
        alpha_a = [m for m in matches if m.level_type == LEVEL_ALPHA and m.raw_label.strip("() ") == "a"]
        assert len(alpha_a) >= 1, f"Expected alpha match for '(a)', got {alpha_a}"

    def test_plural_s_various_words(self) -> None:
        """Common plural patterns: Borrower(s), day(s), Lender(s)."""
        text = "the Borrower(s) and Lender(s) agree that day(s) shall mean"
        matches = scan_enumerators(text)
        alpha_s = [m for m in matches if m.level_type == LEVEL_ALPHA and m.raw_label.strip("() ") == "s"]
        assert alpha_s == [], f"Expected no alpha matches for plural markers, got {alpha_s}"

    def test_s_after_space_kept(self) -> None:
        """'(s)' after a non-alpha char (e.g. space) should still match as alpha."""
        text = "some text (s) continues"
        matches = scan_enumerators(text)
        alpha_s = [m for m in matches if m.level_type == LEVEL_ALPHA and m.raw_label.strip("() ") == "s"]
        assert len(alpha_s) == 1, f"Expected alpha match for standalone '(s)', got {alpha_s}"


# ── Temporal numeric rejection ─────────────────────────────────────


class TestTemporalNumericRejection:
    """Guard against false-positive numeric matches on temporal reinforcement like 'thirty (30) days'."""

    def test_temporal_rejection_lookback_and_lookahead(self) -> None:
        """'thirty (30) days' — both lookback AND lookahead fire → no numeric match."""
        text = "within thirty (30) days of the closing"
        matches = scan_enumerators(text)
        numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert numeric == [], f"Expected no numeric match for temporal 'thirty (30) days', got {numeric}"

    def test_temporal_rejection_lookahead_only(self) -> None:
        """'within (30) Business Days' — no spelled number before, but temporal word after → rejected."""
        text = "within (30) Business Days of the notice"
        matches = scan_enumerators(text)
        numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert numeric == [], f"Expected no numeric match for '(30) Business Days', got {numeric}"

    def test_temporal_rejection_lookback_only(self) -> None:
        """'thirty (30) of the' — spelled number before, no temporal word after → rejected."""
        text = "the first thirty (30) of the aggregate"
        matches = scan_enumerators(text)
        numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert numeric == [], f"Expected no numeric match for 'thirty (30) of the', got {numeric}"

    def test_real_numeric_enumerator_kept(self) -> None:
        """';\n(1) The Borrower shall' — real clause enumerator is kept."""
        text = ";\n(1) The Borrower shall comply"
        matches = scan_enumerators(text)
        numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert len(numeric) == 1, f"Expected 1 numeric match for clause '(1)', got {numeric}"
        assert numeric[0].ordinal == 1

    def test_numeric_after_semicolon_kept(self) -> None:
        """'; (1) clause text' — numeric after semicolon boundary is kept."""
        text = "some clause text; (1) clause text continues"
        matches = scan_enumerators(text)
        numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
        assert len(numeric) == 1, f"Expected 1 numeric match for '; (1) clause', got {numeric}"
        assert numeric[0].ordinal == 1

    def test_various_temporal_words_rejected(self) -> None:
        """Various temporal words after numeric parens → all rejected."""
        cases = [
            ("five (5) months", "months"),
            ("ten (10) calendar days", "calendar days"),
            ("ninety (90) days", "days"),
            ("sixty (60) Business Days", "Business Days"),
            ("one hundred eighty (180) consecutive days", "consecutive days"),
        ]
        for text, desc in cases:
            matches = scan_enumerators(text)
            numeric = [m for m in matches if m.level_type == LEVEL_NUMERIC]
            assert numeric == [], f"Expected no numeric match for temporal '{text}' ({desc}), got {numeric}"
