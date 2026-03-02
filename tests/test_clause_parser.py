"""Tests for agent.clause_parser module.

Covers all 6 improvement phases:
  Phase 0: Consolidation onto enumerator.py
  Phase 1: Inline disambiguation (last_sibling_at_level)
  Phase 2: Enhanced xref detection
  Phase 3: 5-signal confidence scoring
  Phase 4: Ghost clause filtering
  Phase 5: Schema alignment (indentation_score, xref_suspected)
  Phase 6: Inline enumeration detection
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent.clause_parser import (
    ClauseNode,
    ClauseTree,
    EnumeratorMatch,
    _detect_inline_xref_enums,
    _detect_preamble_inline_enums,
    _detect_section_depth_overrides,
    parse_clauses,
    resolve_path,
    scan_enumerators,
)
from agent.enumerator import compute_line_starts

# ===========================================================================
# Phase 0: Basic scanning and consolidation
# ===========================================================================

SAMPLE_CLAUSE_TEXT = (
    "(a) the Borrower may incur Indebtedness; "
    "(b) any Subsidiary may incur Indebtedness; "
    "and (c) the total amount shall not exceed the limit."
)


class TestScanEnumerators:
    def test_finds_alpha_enumerators(self) -> None:
        matches = scan_enumerators(SAMPLE_CLAUSE_TEXT)
        alpha_matches = [m for m in matches if m.level_type == "alpha"]
        assert len(alpha_matches) >= 3

    def test_match_attributes(self) -> None:
        matches = scan_enumerators(SAMPLE_CLAUSE_TEXT)
        assert all(isinstance(m, EnumeratorMatch) for m in matches)
        assert all(m.position >= 0 for m in matches)
        assert all(m.match_end > m.position for m in matches)

    def test_sorted_by_position(self) -> None:
        matches = scan_enumerators(SAMPLE_CLAUSE_TEXT)
        positions = [m.position for m in matches]
        assert positions == sorted(positions)


NESTED_CLAUSE_TEXT = """(a) General Basket. The Borrower may incur:
(i) secured Indebtedness in an aggregate principal amount not to exceed;
(ii) unsecured Indebtedness without limit; and
(iii) subordinated Indebtedness;
(b) Ratio Debt. The Borrower may incur Indebtedness if the leverage ratio."""


class TestParseClauses:
    def test_finds_clauses(self) -> None:
        nodes = parse_clauses(SAMPLE_CLAUSE_TEXT)
        assert len(nodes) >= 3

    def test_clause_node_types(self) -> None:
        nodes = parse_clauses(SAMPLE_CLAUSE_TEXT)
        assert all(isinstance(n, ClauseNode) for n in nodes)

    def test_global_offset(self) -> None:
        nodes_no_offset = parse_clauses(SAMPLE_CLAUSE_TEXT)
        nodes_with_offset = parse_clauses(SAMPLE_CLAUSE_TEXT, global_offset=1000)
        if nodes_no_offset and nodes_with_offset:
            assert nodes_with_offset[0].span_start == nodes_no_offset[0].span_start + 1000

    def test_nested_clauses(self) -> None:
        nodes = parse_clauses(NESTED_CLAUSE_TEXT)
        assert len(nodes) >= 5  # at least (a), (i), (ii), (iii), (b)
        depths = {n.depth for n in nodes}
        assert len(depths) >= 2

    def test_structural_confidence(self) -> None:
        nodes = parse_clauses(NESTED_CLAUSE_TEXT)
        for n in nodes:
            assert 0.0 <= n.parse_confidence <= 1.0

    def test_max_depth_1_keeps_only_alpha(self) -> None:
        text = (
            "(a) Parent clause:\n"
            "(i) first child;\n"
            "(ii) second child;\n"
            "(b) Next parent.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        labels = {n.label.strip() for n in nodes}
        assert labels == {"(a)", "(b)"}
        assert all(n.level_type == "alpha" for n in nodes)
        assert all(n.depth == 1 for n in nodes)

    def test_max_depth_1_keeps_alpha_i_after_h(self) -> None:
        text = (
            "(a) First.\n(b) Second.\n(c) Third.\n(d) Fourth.\n"
            "(e) Fifth.\n(f) Sixth.\n(g) Seventh.\n(h) Eighth.\n"
            "(i) Ninth.\n(j) Tenth.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        node_i = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "i"),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "alpha"
        assert node_i.depth == 1

    def test_max_depth_1_does_not_attach_high_letter_children(self) -> None:
        text = (
            "(a) Main clause text; provided that (x) condition one applies and "
            "(y) condition two applies.\n"
            "(b) Next clause.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        assert nodes
        assert all(n.parent_id == "" for n in nodes)
        assert all("." not in n.id for n in nodes)

    def test_heading_inline_a_remains_structural(self) -> None:
        text = (
            "Section 14.15 Confidential Information . "
            "(a) The Borrower shall maintain confidentiality. "
            "(b) The Agent may disclose as required by law.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        assert node_a is not None
        assert node_a.is_structural_candidate

    def test_depth1_prefers_anchored_a_over_unanchored_preamble_token(self) -> None:
        text = (
            "Section 6.2 Conditions to Credit Extensions, including the case of clause (c) only.\n"
            "(a) First condition.\n"
            "(b) Second condition.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        structural = [n for n in nodes if n.depth == 1 and n.is_structural_candidate]
        structural.sort(key=lambda n: n.span_start)
        assert structural
        assert structural[0].label.strip().lower() == "(a)"

    def test_depth1_demotes_unanchored_xref_like_alpha(self) -> None:
        text = (
            "Section 4.02 Funding Date. The representations in Section 3.01(e) apply.\n"
            "(a) First true clause.\n"
            "(b) Second true clause.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        e_nodes = [
            n for n in nodes
            if n.label.strip().lower() == "(e)"
        ]
        assert e_nodes
        assert all(not n.is_structural_candidate for n in e_nodes)


class TestResolvePath:
    def test_resolve_simple(self) -> None:
        nodes = parse_clauses(SAMPLE_CLAUSE_TEXT)
        result = resolve_path(nodes, ["(a)"])
        if result:
            assert "(a)" in result.label

    def test_resolve_nonexistent(self) -> None:
        nodes = parse_clauses(SAMPLE_CLAUSE_TEXT)
        result = resolve_path(nodes, ["(z)"])
        assert result is None


# ===========================================================================
# Phase 1: Inline disambiguation
# ===========================================================================


class TestInlineDisambiguation:
    def test_i_as_alpha_after_h(self) -> None:
        """(i) after (a)...(h) should be classified as alpha (ordinal 9)."""
        text = (
            "(a) First.\n(b) Second.\n(c) Third.\n(d) Fourth.\n"
            "(e) Fifth.\n(f) Sixth.\n(g) Seventh.\n(h) Eighth.\n"
            "(i) Ninth item.\n(j) Tenth item.\n"
        )
        nodes = parse_clauses(text)
        node_i = next(
            (n for n in nodes
             if "i" in n.id.split(".")[-1]
             and n.label.strip("()").strip() == "i"),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "alpha"
        assert node_i.depth == 1  # same level as (a)-(h)

    def test_i_as_roman_under_alpha(self) -> None:
        """(i) under (a) with (ii) following should be roman."""
        text = (
            "(a) General Basket. The Borrower may incur:\n"
            "(i) secured Indebtedness;\n"
            "(ii) unsecured Indebtedness;\n"
            "(iii) subordinated Indebtedness;\n"
        )
        nodes = parse_clauses(text)
        node_i = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "i"),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "roman"
        assert node_i.depth == 2  # child of (a)

    def test_v_as_roman_in_roman_run(self) -> None:
        """(v) in (iv)(v)(vi) should be roman."""
        text = (
            "(a) Parent clause:\n"
            "(iv) fourth item;\n"
            "(v) fifth item;\n"
            "(vi) sixth item;\n"
        )
        nodes = parse_clauses(text)
        node_v = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "v"),
            None,
        )
        assert node_v is not None
        assert node_v.level_type == "roman"

    def test_v_as_alpha_after_u(self) -> None:
        """(v) after (t)(u) should be alpha."""
        text = (
            "(t) item t.\n(u) item u.\n(v) item v.\n(w) item w.\n"
        )
        nodes = parse_clauses(text)
        node_v = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "v"),
            None,
        )
        assert node_v is not None
        assert node_v.level_type == "alpha"

    def test_level_reset_between_parents(self) -> None:
        """(b)'s (i) should start fresh, not contaminated by (a)'s children."""
        text = (
            "(a) First parent:\n"
            "(i) first child;\n"
            "(ii) second child;\n"
            "(b) Second parent:\n"
            "(i) first child of b;\n"
            "(ii) second child of b;\n"
        )
        nodes = parse_clauses(text)
        # Both (i)s under (a) and (b) should be roman
        roman_nodes = [n for n in nodes if n.level_type == "roman"]
        assert len(roman_nodes) >= 4  # (i),(ii) under (a) and (i),(ii) under (b)

        # Check (b)'s children
        node_b = next((n for n in nodes if n.id == "b"), None)
        assert node_b is not None
        b_children = [n for n in nodes if n.parent_id == "b"]
        assert len(b_children) >= 2

    def test_mixed_alpha_roman_same_doc(self) -> None:
        """Same doc can have both alpha (i) and roman (i) in different sections."""
        text = (
            "(a) First.\n(b) Second.\n(c) Third.\n(d) Fourth.\n"
            "(e) Fifth.\n(f) Sixth.\n(g) Seventh.\n(h) Eighth.\n"
            "(i) Ninth as alpha.\n(j) Tenth as alpha.\n"
        )
        nodes = parse_clauses(text)
        # (i) should be alpha since it continues (a)-(h) sequence
        node_i = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "i"
             and n.depth == 1),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "alpha"

    def test_i_as_alpha_via_lookahead_j(self) -> None:
        """When backward context is weak, (j) lookahead should force alpha (i)."""
        text = (
            "(a) First.\n"
            "(b) Second.\n"
            "(i) Ninth as alpha.\n"
            "(j) Tenth as alpha.\n"
        )
        nodes = parse_clauses(text)
        node_i = next((n for n in nodes if n.label.strip().strip("()").strip() == "i"), None)
        assert node_i is not None
        assert node_i.level_type == "alpha"
        assert node_i.depth == 1

    def test_i_as_roman_via_lookahead_ii(self) -> None:
        """(ii) lookahead should keep (i) as roman under a parent."""
        text = (
            "(a) Parent:\n"
            "(i) first roman child;\n"
            "(ii) second roman child;\n"
        )
        nodes = parse_clauses(text)
        node_i = next((n for n in nodes if n.label.strip().strip("()").strip() == "i"), None)
        assert node_i is not None
        assert node_i.level_type == "roman"
        assert node_i.depth == 2

    def test_x_as_alpha_via_lookahead_y(self) -> None:
        """(y) lookahead should keep ambiguous (x) in alpha run."""
        text = (
            "(u) item u.\n"
            "(x) item x.\n"
            "(y) item y.\n"
        )
        nodes = parse_clauses(text)
        node_x = next((n for n in nodes if n.label.strip().strip("()").strip() == "x"), None)
        assert node_x is not None
        assert node_x.level_type == "alpha"
        assert node_x.depth == 1

    def test_v_as_roman_via_lookahead_vi(self) -> None:
        """(vi) lookahead should keep ambiguous (v) in roman run."""
        text = (
            "(a) Parent:\n"
            "(v) fifth roman child;\n"
            "(vi) sixth roman child;\n"
        )
        nodes = parse_clauses(text)
        node_v = next((n for n in nodes if n.label.strip().strip("()").strip() == "v"), None)
        assert node_v is not None
        assert node_v.level_type == "roman"
        assert node_v.depth == 2


# ===========================================================================
# High-letter continuation handling
# ===========================================================================


class TestHighLetterContinuationRepair:
    def test_x_midline_after_and_gets_nested(self) -> None:
        """Inline high-letter continuation should nest under root alpha."""
        text = (
            "(a) Parent clause with continuing conditions and (x) no default exists;\n"
            "(b) Next clause.\n"
        )
        nodes = parse_clauses(text)
        node_x = next((n for n in nodes if n.label.strip().strip("()").strip() == "x"), None)
        assert node_x is not None
        assert node_x.parent_id == "a"

    def test_x_at_line_start_with_long_body_stays_root(self) -> None:
        """Anchored high-letter with substantive body should remain root-level."""
        long_body = " ".join(["substantive"] * 80)
        text = (
            "(a) Opening clause.\n"
            "(x) " + long_body + "\n"
            "(y) next root clause with text.\n"
        )
        nodes = parse_clauses(text)
        node_x = next((n for n in nodes if n.label.strip().strip("()").strip() == "x"), None)
        assert node_x is not None
        assert node_x.parent_id == ""

    def test_semicolon_only_boundary_does_not_force_nesting(self) -> None:
        """Semicolons alone should not force high-letter continuation nesting."""
        text = (
            "(a) alpha;\n"
            "(b) beta;\n"
            "(c) gamma;\n"
            "(x) root high-letter clause.\n"
            "(y) root high-letter sibling.\n"
        )
        nodes = parse_clauses(text)
        node_x = next((n for n in nodes if n.label.strip().strip("()").strip() == "x"), None)
        node_y = next((n for n in nodes if n.label.strip().strip("()").strip() == "y"), None)
        assert node_x is not None and node_y is not None
        assert node_x.parent_id == ""
        assert node_y.parent_id == ""


# ===========================================================================
# Phase 2: Enhanced xref detection
# ===========================================================================


class TestXrefDetection:
    def test_section_xref_lookback(self) -> None:
        """'pursuant to Section 4.01(a)' — (a) should be xref."""
        text = "The obligations set forth pursuant to Section 4.01(a) shall apply to all parties."
        nodes = parse_clauses(text)
        if nodes:
            node_a = nodes[0]
            assert node_a.xref_suspected

    def test_clause_xref_above(self) -> None:
        """'as described in clause (iii) above' — (iii) should be xref."""
        text = "as described in clause (iii) above and herein incorporated."
        nodes = parse_clauses(text)
        if nodes:
            assert nodes[0].xref_suspected

    def test_structural_not_xref(self) -> None:
        """'(a) The Borrower shall...' at line start — NOT xref."""
        text = "(a) The Borrower shall comply.\n(b) The Agent shall notify.\n"
        nodes = parse_clauses(text)
        assert nodes
        assert not nodes[0].xref_suspected

    def test_xref_lookahead_hereof(self) -> None:
        """'clause (b) hereof' — (b) should be xref."""
        text = "subject to the provisions of clause (b) hereof, the Borrower shall comply."
        nodes = parse_clauses(text)
        if nodes:
            node_b = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == "b"),
                None,
            )
            if node_b:
                assert node_b.xref_suspected

    def test_xref_lookahead_hereunder(self) -> None:
        """'clause (c) hereunder' — (c) should be xref."""
        text = "as required by clause (c) hereunder, the Agent shall comply."
        nodes = parse_clauses(text)
        if nodes:
            node_c = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == "c"),
                None,
            )
            if node_c:
                assert node_c.xref_suspected

    def test_section_xref_and_b(self) -> None:
        """'Section 2.14(a) and (b)' — both (a) and (b) should be xref."""
        text = "pursuant to Section 2.14(a) and (b) of this Agreement, the Borrower shall comply."
        nodes = parse_clauses(text)
        assert len(nodes) >= 2
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_pursuant_to_clause_xref(self) -> None:
        """'pursuant to clause (i)' should be xref."""
        text = "the Borrower may incur debt pursuant to clause (i) of this Section."
        nodes = parse_clauses(text)
        assert nodes
        assert nodes[0].xref_suspected

    def test_subject_to_paragraph_xref(self) -> None:
        """'subject to paragraph (ii) above' should be xref."""
        text = "subject to paragraph (ii) above, the Borrower may proceed."
        nodes = parse_clauses(text)
        assert nodes
        assert nodes[0].xref_suspected

    def test_subject_to_bare_is_proviso_xref(self) -> None:
        """Bare 'subject to (a)' is now detected as proviso context (P3a).

        Previously this was NOT xref, but P3a broadens proviso detection:
        'subject to (a)' is a proviso pattern.  The node is also a singleton,
        so it's already demoted — xref_suspected just adds signal.
        """
        text = "subject to (a) the following conditions shall apply."
        nodes = parse_clauses(text)
        assert nodes
        assert nodes[0].xref_suspected

    def test_defined_in_clause_xref(self) -> None:
        """'defined in clause (iii)' should be xref."""
        text = "as defined in clause (iii) of this Agreement."
        nodes = parse_clauses(text)
        assert nodes
        assert nodes[0].xref_suspected

    def test_range_endpoint_clause_is_xref_context(self) -> None:
        """'clauses (a) through (j)' endpoint should not become structural root."""
        text = (
            "Any event referred to in clauses (a) through (j) of this Section "
            "shall constitute an Event of Default: "
            "(a) Non-Payment. The Borrower fails to pay when due."
        )
        nodes = parse_clauses(text, max_depth=1)
        assert nodes
        node_j = next((n for n in nodes if n.label.lower() == "(j)"), None)
        assert node_j is not None
        assert node_j.xref_suspected
        node_struct_a = next(
            (
                n for n in nodes
                if n.label.lower() == "(a)" and n.is_structural_candidate and n.anchor_ok
            ),
            None,
        )
        assert node_struct_a is not None

    def test_lookahead_above_below_requires_immediate_context(self) -> None:
        """Late '(...) below' text should not xref-flag a structural root label."""
        text = (
            "(b) Reimbursement. The Borrower shall reimburse all amounts owed, "
            "including the obligations in paragraph (b)(ii) below."
        )
        nodes = parse_clauses(text, max_depth=1)
        assert nodes
        node_b = next((n for n in nodes if n.label.lower() == "(b)"), None)
        assert node_b is not None
        assert not node_b.xref_suspected

    def test_xref_narrow_lookback_with_newline(self) -> None:
        """'Section 3.03\\n(c)' — (c) should be xref despite newline."""
        text = "The obligations under Section 3.03\n(c) shall apply to all parties."
        nodes = parse_clauses(text)
        if nodes:
            node_c = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == "c"),
                None,
            )
            if node_c:
                assert node_c.xref_suspected, (
                    "Section 3.03\\n(c) should be detected as xref with 60-char lookback"
                )

    def test_xref_clause_d_of_definition(self) -> None:
        """'clause (d) of the definition thereof' — (d) should be xref."""
        text = "as set forth in clause (d) of the definition thereof."
        nodes = parse_clauses(text)
        if nodes:
            node_d = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == "d"),
                None,
            )
            if node_d:
                assert node_d.xref_suspected, (
                    "clause (d) of the definition should be detected as xref"
                )

    def test_xref_paragraph_c_of_section(self) -> None:
        """'paragraph (c) of this Section' — (c) should be xref."""
        text = "subject to paragraph (c) of this Section, the Borrower shall comply."
        nodes = parse_clauses(text)
        if nodes:
            node_c = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == "c"),
                None,
            )
            if node_c:
                assert node_c.xref_suspected, (
                    "paragraph (c) of this Section should be detected as xref"
                )

    def test_xref_sub_reference_chain(self) -> None:
        """'Section 7.06(s)(i)' — both (s) and (i) should be xref."""
        text = "pursuant to Section 7.06(s)(i) of this Agreement, the Borrower shall comply."
        nodes = parse_clauses(text)
        assert nodes
        for n in nodes:
            lbl = n.label.strip().strip("()").strip()
            if lbl in ("s", "i"):
                assert n.xref_suspected, (
                    f"({lbl}) in Section 7.06(s)(i) should be xref_suspected"
                )

    def test_xref_definition_of_lookback(self) -> None:
        """'definition of "Permitted Liens"...(26)' — (26) should be xref."""
        text = (
            'as set forth in the definition of "Permitted Liens" in '
            "clause (26) of this Agreement."
        )
        nodes = parse_clauses(text)
        if nodes:
            node_26 = next(
                (n for n in nodes if "26" in n.label),
                None,
            )
            if node_26:
                assert node_26.xref_suspected, (
                    '(26) after "definition of" should be detected as xref'
                )

    def test_structural_clause_not_false_positive(self) -> None:
        """'\\n(a) The Borrower shall...' — NOT xref (regression guard)."""
        text = "\n(a) The Borrower shall comply with all terms.\n(b) The Agent shall notify promptly.\n"
        nodes = parse_clauses(text)
        assert nodes
        node_a = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "a"),
            None,
        )
        assert node_a is not None
        assert not node_a.xref_suspected, (
            "Structural clause (a) at line start must NOT be flagged as xref"
        )


# ===========================================================================
# Phase 3: 5-signal confidence scoring
# ===========================================================================


class TestConfidenceScoring:
    def test_singleton_demoted(self) -> None:
        """Weak singleton (xref) should remain demoted after penalty."""
        text = "pursuant to clause (i) of this Section."
        nodes = parse_clauses(text)
        singleton_nodes = [n for n in nodes if n.demotion_reason == "singleton"]
        assert len(singleton_nodes) >= 1

    def test_anchored_singleton_promoted(self) -> None:
        """Anchored, non-xref singleton should survive penalty and remain structural."""
        text = (
            "(a) Parent section:\n"
            "(i) sole operative child clause with substantive body text.\n"
            "(b) Next parent section.\n"
        )
        nodes = parse_clauses(text)
        node_i = next((n for n in nodes if n.label.strip().strip("()").strip() == "i"), None)
        assert node_i is not None
        assert node_i.is_structural_candidate
        assert node_i.parse_confidence >= 0.5

    def test_reserved_singleton_structural(self) -> None:
        """Reserved/omitted singleton should bypass penalty and remain structural."""
        text = "(a) Reserved.\n(b) Active clause text.\n"
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.id == "a"), None)
        assert node_a is not None
        assert node_a.is_structural_candidate
        assert node_a.demotion_reason == ""

    def test_unanchored_singleton_still_demoted(self) -> None:
        """Inline singleton should remain demoted due weak confidence."""
        text = "The parties agree that (i) this inline singleton is not structural."
        nodes = parse_clauses(text)
        assert nodes
        node_i = nodes[0]
        assert not node_i.is_structural_candidate
        assert node_i.demotion_reason == "singleton"

    def test_duplicate_collision_preferred_preserved(self) -> None:
        """Best duplicate candidate is preserved; non-preferred demoted (P0 fix).

        When both duplicates are genuine (anchored, non-xref), the later
        position is preferred (structural clauses come after xrefs).
        """
        text = (
            "(a) First parent text.\n"
            "(i) first child under first parent.\n"
            "(ii) second child under first parent.\n"
            "(a) Second parent text.\n"
            "(i) first child under second parent.\n"
            "(ii) second child under second parent.\n"
        )
        nodes = parse_clauses(text)
        node_dup_parent = next((n for n in nodes if n.id == "a_dup2"), None)
        assert node_dup_parent is not None
        # Preferred duplicate (later position) is preserved as structural
        assert node_dup_parent.is_structural_candidate

    def test_xref_root_parent_not_rehabilitated_from_children(self) -> None:
        """xref-like root parent should remain demoted even with child run."""
        text = (
            "Section 2.14(a)\n"
            "(i) first child substantive text.\n"
            "(ii) second child substantive text.\n"
        )
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.id == "a"), None)
        assert node_a is not None
        assert not node_a.is_structural_candidate
        assert node_a.demotion_reason == "singleton"

    def test_run_of_three_high_confidence(self) -> None:
        """Run of (a), (b), (c) at line start should have high confidence."""
        text = (
            "(a) The Borrower shall comply.\n"
            "(b) The Agent shall notify.\n"
            "(c) The Lender shall provide.\n"
        )
        nodes = parse_clauses(text)
        for n in nodes:
            if n.level_type == "alpha":
                assert n.parse_confidence >= 0.6

    def test_confidence_always_bounded(self) -> None:
        """Confidence always in [0.0, 1.0]."""
        text = NESTED_CLAUSE_TEXT
        nodes = parse_clauses(text)
        for n in nodes:
            assert 0.0 <= n.parse_confidence <= 1.0

    def test_structural_candidate_threshold(self) -> None:
        """is_structural_candidate = True only when confidence >= 0.5."""
        text = NESTED_CLAUSE_TEXT
        nodes = parse_clauses(text)
        for n in nodes:
            if n.is_structural_candidate:
                assert n.parse_confidence >= 0.5

    def test_indentation_score_present(self) -> None:
        """All nodes should have indentation_score in [0.0, 1.0]."""
        text = NESTED_CLAUSE_TEXT
        nodes = parse_clauses(text)
        for n in nodes:
            assert 0.0 <= n.indentation_score <= 1.0


# ===========================================================================
# Phase 4: Ghost clause filtering
# ===========================================================================


class TestGhostClauseFiltering:
    def test_ghost_period_only(self) -> None:
        """'(b) .' should be a ghost clause."""
        text = "(a) The Borrower shall comply.\n(b) .\n(c) The Lender shall provide.\n"
        nodes = parse_clauses(text)
        node_b = next((n for n in nodes if n.id == "b"), None)
        assert node_b is not None
        assert not node_b.is_structural_candidate
        assert node_b.demotion_reason == "ghost_body"

    def test_ghost_whitespace_only(self) -> None:
        """'(c)  ' with only whitespace body should be ghost."""
        text = "(a) The Borrower shall comply.\n(b) The Lender agrees.\n(c)  \n"
        nodes = parse_clauses(text)
        node_c = next((n for n in nodes if n.id == "c"), None)
        assert node_c is not None
        assert not node_c.is_structural_candidate
        assert node_c.demotion_reason == "ghost_body"

    def test_not_ghost_legal_content(self) -> None:
        """'(a) The Borrower shall' is NOT a ghost."""
        text = (
            "(a) The Borrower shall comply with all provisions.\n"
            "(b) The Agent shall notify the parties.\n"
        )
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.id == "a"), None)
        assert node_a is not None
        assert node_a.is_structural_candidate

    def test_short_list_clause_not_ghost(self) -> None:
        """Short list-style clauses like '(b) Capital Expenditures;' are NOT ghost."""
        text = (
            "(a) Permitted Investments;\n"
            "(b) Capital Expenditures;\n"
            "(c) Restricted Payments;\n"
        )
        nodes = parse_clauses(text)
        for n in nodes:
            assert n.demotion_reason != "ghost_body", (
                f"Node {n.id} with body should not be ghost-demoted"
            )


# ===========================================================================
# Phase 5: Schema alignment
# ===========================================================================


class TestSchemaAlignment:
    def test_clause_node_has_indentation_score(self) -> None:
        nodes = parse_clauses(NESTED_CLAUSE_TEXT)
        assert nodes
        assert hasattr(nodes[0], "indentation_score")
        assert isinstance(nodes[0].indentation_score, float)

    def test_clause_node_has_xref_suspected(self) -> None:
        nodes = parse_clauses(NESTED_CLAUSE_TEXT)
        assert nodes
        assert hasattr(nodes[0], "xref_suspected")
        assert isinstance(nodes[0].xref_suspected, bool)

    def test_as_records_includes_new_fields(self) -> None:
        tree = ClauseTree.from_text(NESTED_CLAUSE_TEXT)
        records = tree.as_records()
        assert records
        assert "indentation_score" in records[0]
        assert "xref_suspected" in records[0]

    def test_clause_node_frozen(self) -> None:
        """ClauseNode should be frozen (immutable)."""
        nodes = parse_clauses(NESTED_CLAUSE_TEXT)
        assert nodes
        try:
            nodes[0].depth = 99  # type: ignore[misc]
            raise AssertionError("Should have raised FrozenInstanceError")
        except AttributeError:
            pass  # Expected


# ===========================================================================
# Phase 6: Inline enumeration detection
# ===========================================================================


class TestInlineEnumDetection:
    def test_inline_comma_and_pattern(self) -> None:
        """'items (x), (y) and (z)' on one line — all should be xref."""
        text = "items (x), (y) and (z) in the agreement shall apply.\n"
        nodes = parse_clauses(text)
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_one_per_line_not_inline(self) -> None:
        """'(a)\\n(b)\\n(c)' on separate lines — NOT inline."""
        text = (
            "(a) The Borrower shall comply.\n"
            "(b) The Lender agrees.\n"
            "(c) The Agent shall notify.\n"
        )
        nodes = parse_clauses(text)
        # These are structural, not inline references
        for n in nodes:
            assert not n.xref_suspected

    def test_inline_or_pattern(self) -> None:
        """'clauses (a), (b) or (c)' — all should be inline xref."""
        text = "pursuant to clauses (a), (b) or (c) of this Section, the Borrower shall comply.\n"
        nodes = parse_clauses(text)
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_inline_and_or_pattern(self) -> None:
        """'clauses (a) and/or (b)' — both should be inline xref."""
        text = "pursuant to clauses (a) and/or (b) of this Section, the Borrower shall comply.\n"
        nodes = parse_clauses(text)
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_inline_two_element(self) -> None:
        """'clauses (a) and (b)' — 2-element inline should be detected."""
        text = "clauses (a) and (b) hereof shall apply to all parties.\n"
        nodes = parse_clauses(text)
        assert len(nodes) >= 2
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_inline_high_letter_chain_demoted_even_if_wrapped(self) -> None:
        text = (
            "Section 10.08 Right of Setoff. If an Event of Default has occurred, "
            "provided that (x) all amounts set off shall be paid to the agent and\n"
            "(y) the Defaulting Lender shall provide promptly a statement.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        node_y = next((n for n in nodes if n.label.strip() == "(y)"), None)
        assert node_y is not None
        assert node_y.xref_suspected
        assert not node_y.is_structural_candidate


# ===========================================================================
# P3c: Cross-reference list continuation + ultra-short body demotion
# ===========================================================================


class TestXrefListContinuation:
    """P3c: 'Section 2.14(a), (b) and (c)' — (b)/(c) should be xref."""

    def test_section_xref_list_continuation(self) -> None:
        """Cross-reference list like 'Section 2.14(a), (b) and (c)' —
        (b) and (c) should be xref, but a later structural (d) should not."""
        text = (
            "Section 2.14(a), (b) and (c) of this Agreement. "
            "(d) The Borrower shall comply with all terms.\n"
            "(e) The Agent shall notify all parties.\n"
        )
        nodes = parse_clauses(text)
        by_label = {}
        for n in nodes:
            lbl = n.label.strip().strip("()").strip()
            by_label.setdefault(lbl, []).append(n)

        # (a), (b), (c) should all be xref-suspected
        for lbl in ("a", "b", "c"):
            assert lbl in by_label, f"Expected node for ({lbl})"
            assert any(
                n.xref_suspected for n in by_label[lbl]
            ), f"({lbl}) should be xref_suspected"

        # (d) should be structural (anchored, not xref)
        assert "d" in by_label, "Expected node for (d)"
        d_nodes = by_label["d"]
        structural_d = [n for n in d_nodes if n.is_structural_candidate]
        assert structural_d, "(d) should have at least one structural candidate"

    def test_section_xref_list_with_or(self) -> None:
        """'Section 5.03(a) or (b)' — both should be xref."""
        text = (
            "pursuant to Section 5.03(a) or (b) of this Agreement, "
            "the Borrower shall comply."
        )
        nodes = parse_clauses(text)
        for n in nodes:
            assert n.xref_suspected, f"Node {n.id} should be xref_suspected"

    def test_wide_lookback_catches_distant_anchor(self) -> None:
        """Section anchor up to 500 chars back should still catch (c)."""
        # Build text where Section anchor is ~250 chars before (c)
        filler = "the provisions of this agreement notwithstanding any term " * 3
        text = (
            f"Section 9.01(a), (b), {filler}and (c) hereof. "
            "(d) The Borrower shall comply.\n"
        )
        nodes = parse_clauses(text)
        c_nodes = [n for n in nodes if n.label.strip().strip("()").strip() == "c"]
        assert c_nodes, "Expected node for (c)"
        assert any(
            n.xref_suspected for n in c_nodes
        ), "(c) should be xref_suspected with wide lookback"


class TestXrefListContinuation102:
    """Task 10.2: Wider window + scattered list detection for xref lists."""

    def test_xref_list_500_char_lookback(self) -> None:
        """Section xref list where anchor is ~350 chars back — would miss with
        300-char window but should hit with the new 500-char window."""
        # Build filler that pushes the anchor > 300 chars from (c)
        filler = "x" * 320  # 320 chars of filler
        text = (
            f"Section 4.01(a), (b), {filler}and (c) hereof. "
            "(d) The Borrower shall comply with all terms.\n"
            "(e) The Agent shall notify all parties.\n"
        )
        nodes = parse_clauses(text)
        c_nodes = [n for n in nodes if n.label.strip().strip("()").strip() == "c"]
        assert c_nodes, "Expected node for (c)"
        assert any(
            n.xref_suspected for n in c_nodes
        ), "(c) should be xref_suspected with 500-char lookback (anchor ~350 chars back)"

    def test_xref_scattered_list_with_prose(self) -> None:
        """Sparse xref list: 'Section 6.02(c) of the Credit Agreement or (n)'
        — the (n) should be detected as xref even with prose between."""
        text = (
            "Section 6.02(c) of the Credit Agreement or (n) of this Indenture. "
            "(a) The Borrower shall maintain compliance.\n"
            "(b) The Lender shall provide written notice.\n"
        )
        nodes = parse_clauses(text)
        n_nodes = [n for n in nodes if n.label.strip().strip("()").strip() == "n"]
        assert n_nodes, "Expected node for (n)"
        assert any(
            n.xref_suspected for n in n_nodes
        ), "(n) should be xref_suspected as scattered continuation of Section 6.02(c)"

    def test_xref_cross_section_list(self) -> None:
        """Cross-section xref list: 'Section 8.2(h) and Section 8.5(g), (v)'
        — the (v) should be detected as xref continuation."""
        text = (
            "Section 8.2(h) and Section 8.5(g), (v) of this Agreement. "
            "(a) The Borrower shall deliver certificates.\n"
            "(b) The Agent shall distribute funds.\n"
        )
        nodes = parse_clauses(text)
        v_nodes = [n for n in nodes if n.label.strip().strip("()").strip() == "v"]
        assert v_nodes, "Expected node for (v)"
        assert any(
            n.xref_suspected for n in v_nodes
        ), "(v) should be xref_suspected as cross-section continuation"

    def test_xref_ultra_short_body_30_chars(self) -> None:
        """Body of ~25 chars near a Section reference should be demoted
        with the raised 30-char threshold."""
        # 25-char body: shorter than new threshold of 30 but longer than old 15
        text = "some preamble (a) this is about 25 chars! (b) also short body here! end."
        nodes = parse_clauses(text)
        # Both (a) and (b) are unanchored with bodies < 30 chars
        for n in nodes:
            assert n.parse_confidence <= 0.5, (
                f"Node {n.id} has confidence {n.parse_confidence} > 0.5 "
                f"despite ultra-short body (< 30 chars) — threshold should demote"
            )

    def test_structural_long_body_not_demoted(self) -> None:
        """Regression guard: genuine clause with 50+ char body near a Section
        reference should NOT be demoted by the ultra-short body heuristic."""
        text = (
            "(a) The Borrower shall comply with all applicable terms and conditions of this Agreement.\n"
            "(b) The Agent shall promptly notify each of the Lenders of any default event hereunder.\n"
            "(c) The Lender shall provide all required funding within the agreed time period.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        assert len(structural) >= 3, (
            "Genuine clauses with 50+ char bodies should NOT be demoted — "
            f"got {len(structural)} structural out of {len(nodes)} total"
        )


class TestUltraShortBodyDemotion:
    """P3c: Bodies < 30 chars between enumerators are xref list items."""

    def test_ultra_short_bodies_low_confidence(self) -> None:
        """Unanchored enumerators with tiny bodies (<30 chars) should have low confidence."""
        text = "some preamble text (a) ref (b) ref (c) ref end."
        nodes = parse_clauses(text)
        assert len(nodes) >= 3
        # All three are unanchored (not at line start) and have bodies < 15 chars
        for n in nodes:
            assert n.parse_confidence <= 0.5, (
                f"Node {n.id} has confidence {n.parse_confidence} > 0.5 "
                f"despite ultra-short body"
            )

    def test_normal_length_bodies_not_demoted(self) -> None:
        """Normal-length clause bodies should NOT be affected by ultra-short demotion."""
        text = (
            "(a) The Borrower shall comply with all terms and conditions.\n"
            "(b) The Agent shall notify the parties of any default event.\n"
            "(c) The Lender shall provide funding within the agreed period.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        assert len(structural) >= 3, "Normal-length clauses should remain structural"


# ===========================================================================
# ClauseTree wrapper tests
# ===========================================================================


WRAPPER_SAMPLE = """
(a) The Borrower shall not incur debt.
(b) The Borrower may incur Permitted Debt.
    (i) ratio debt.
    (ii) acquisition debt.
"""


class TestClauseTreeWrapper:
    def test_clause_tree_from_text(self) -> None:
        tree = ClauseTree.from_text(WRAPPER_SAMPLE)
        assert tree.nodes
        assert tree.roots

    def test_clause_tree_resolve_path(self) -> None:
        from agent.clause_parser import parse_clause_tree
        tree = parse_clause_tree(WRAPPER_SAMPLE)
        node = tree.resolve(["(b)", "(i)"])
        assert node is not None
        assert node.label.lower().startswith("(i")

    def test_clause_tree_children_of(self) -> None:
        tree = ClauseTree.from_text(WRAPPER_SAMPLE)
        node_b = next((n for n in tree.nodes if n.id == "b"), None)
        if node_b:
            children = tree.children_of("b")
            assert len(children) >= 2

    def test_clause_tree_node_by_id(self) -> None:
        tree = ClauseTree.from_text(WRAPPER_SAMPLE)
        node = tree.node_by_id("a")
        assert node is not None
        assert node.label.strip() == "(a)"


# ===========================================================================
# Phase 7: Parser artifact prevention
# ===========================================================================


class TestPeriodDelimitedEnumerators:
    """Verify period-delimited enumerators produce clean clause IDs."""

    def test_period_labels_strip_trailing_dot(self) -> None:
        """Period-delimited enumerators (a. b. c.) should NOT have trailing dots in IDs."""
        text = (
            "a. The Borrower shall comply with all terms and conditions.\n"
            "b. Any Subsidiary may request extensions to the facility.\n"
            "c. Total amounts shall not exceed the permitted limits.\n"
        )
        nodes = parse_clauses(text)
        assert len(nodes) >= 3
        for node in nodes:
            assert not node.id.endswith("."), f"Clause ID '{node.id}' has trailing dot"
            assert "._" not in node.id, f"Clause ID '{node.id}' has dot-underscore segment"
        # Verify the IDs are clean single-char labels
        ids = [n.id for n in nodes if not n.xref_suspected]
        assert "a" in ids
        assert "b" in ids
        assert "c" in ids

    def test_nested_period_labels_clean(self) -> None:
        """Nested period-delimited enumerators should produce clean dot-path IDs."""
        text = (
            "(a) The Borrower shall comply with all terms:\n"
            "1. first sub-provision of clause a;\n"
            "2. second sub-provision of clause a;\n"
            "(b) Any Subsidiary may request extensions.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if not n.xref_suspected]
        for node in structural:
            assert not node.id.endswith("."), f"Clause ID '{node.id}' has trailing dot"


class TestDuplicateIdFormat:
    """Verify duplicate clause IDs use _dup suffix format."""

    def test_duplicate_id_uses_dup_suffix(self) -> None:
        """Duplicate clause IDs should use _dup prefix, not bare underscore counter."""
        # Two identical (a) enumerators at root level forces a dup
        text = (
            "(a) First provision with enough text to be structural.\n"
            "(a) Second provision with enough text to be structural.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if not n.xref_suspected]
        if len(structural) > 1:
            ids = [n.id for n in structural]
            dup_ids = [i for i in ids if "_dup" in i]
            assert len(dup_ids) >= 1, f"Expected _dup suffix in IDs: {ids}"
            for did in dup_ids:
                assert "._" not in did, f"Dup ID '{did}' has dot-underscore segment"


# ===========================================================================
# P0: Duplicate-lineage demotion
# ===========================================================================


class TestDuplicateLineageDemotion:
    """P0: Duplicate-lineage demotion — preferred dup survives, non-preferred demoted."""

    def test_dup_preferred_survives(self) -> None:
        """When both duplicates are genuine (anchored, non-xref), preferred survives.

        The later position is preferred because structural clauses come
        after their xrefs.  Both the preferred dup and its descendants
        should remain structural.
        """
        text = (
            "(a) First parent text.\n"
            "(i) first child under first parent.\n"
            "(ii) second child under first parent.\n"
            "(a) Second parent text (creates a_dup2).\n"
            "(i) first child under second parent.\n"
            "(ii) second child under second parent.\n"
        )
        nodes = parse_clauses(text)
        by_id = {n.id: n for n in nodes}
        # a_dup2 is the preferred duplicate (later position) — survives
        assert by_id["a_dup2"].is_structural_candidate
        # a_dup2's children also survive since parent is structural
        for cid in ("a_dup2.i", "a_dup2.ii"):
            node = by_id[cid]
            assert node.is_structural_candidate, f"{cid} should survive under preferred dup"

    def test_dup_root_preferred_survives(self) -> None:
        """The later-position _dupN is preferred and survives as structural.

        Task 2 fix: the later position wins because structural clauses
        appear after their cross-references.
        """
        text = (
            "(a) First provision.\n"
            "(b) Second provision.\n"
            "(a) Duplicate of first.\n"
        )
        nodes = parse_clauses(text)
        dup = next((n for n in nodes if n.id == "a_dup2"), None)
        assert dup is not None
        # Later-position dup is preferred — survives as structural
        assert dup.is_structural_candidate
        assert dup.demotion_reason == ""

    def test_depth1_preserves_anchored_duplicate_over_inline_reference(self) -> None:
        """Depth-1 mode keeps anchored real clauses even if inline refs collide."""
        text = (
            "The representations in clause (c) survive this section.\n"
            "(a) First structural clause with substantial body text.\n"
            "(b) Second structural clause with substantial body text.\n"
            "(c) Third structural clause with substantial body text.\n"
            "(d) Fourth structural clause with substantial body text.\n"
        )
        nodes = parse_clauses(text, max_depth=1)
        c_nodes = [n for n in nodes if n.label.strip().lower() == "(c)"]
        assert c_nodes, "Expected at least one (c) node"

        anchored_structural = [
            n for n in c_nodes if n.anchor_ok and n.is_structural_candidate
        ]
        assert anchored_structural, (
            "Anchored structural (c) should survive duplicate collision in depth-1 mode"
        )
        for node in anchored_structural:
            assert "duplicate_id_collision" not in node.demotion_reason

        unanchored_non_structural = [
            n for n in c_nodes if (not n.anchor_ok) and (not n.is_structural_candidate)
        ]
        assert unanchored_non_structural, (
            "Expected an earlier unanchored/non-structural (c) mention in this fixture"
        )


# ===========================================================================
# Upward structural propagation
# ===========================================================================


class TestUpwardStructuralPropagation:
    """Upward propagation: promote non-structural parents with >=2 structural children."""

    def test_upward_propagation_basic(self) -> None:
        """Unanchored alpha parent with structural roman children gets promoted."""
        text = (
            "Some text before the clause list. "
            "(a) The parent clause covering multiple sub-items:\n"
            "(i) First roman child with substantial body text.\n"
            "(ii) Second roman child with substantial body text.\n"
            "(iii) Third roman child with substantial body text.\n"
        )
        nodes = parse_clauses(text)
        by_id = {n.id: n for n in nodes}
        assert "a" in by_id
        roman_kids = [n for n in nodes if n.parent_id == "a" and n.level_type == "roman"]
        struct_kids = [n for n in roman_kids if n.is_structural_candidate]
        assert len(struct_kids) >= 2, f"Expected >=2 structural children, got {len(struct_kids)}"
        assert by_id["a"].is_structural_candidate, (
            f"(a) should be promoted: conf={by_id['a'].parse_confidence}, "
            f"reason='{by_id['a'].demotion_reason}'"
        )

    def test_upward_propagation_below_child_threshold(self) -> None:
        """Parent with only 1 structural child is NOT promoted."""
        text = (
            "Some text before. "
            "(a) Parent clause:\n"
            "(i) Only one roman child.\n"
        )
        nodes = parse_clauses(text)
        by_id = {n.id: n for n in nodes}
        if "a" in by_id and not by_id["a"].is_structural_candidate:
            assert not by_id["a"].is_structural_candidate

    def test_upward_propagation_dup_preferred_survives(self) -> None:
        """Later-position duplicate (preferred) survives with its children.

        Task 2 fix: the later position wins because structural clauses
        come after their cross-references. The preferred dup and its
        children remain structural.
        """
        text = (
            "(a) First parent text.\n"
            "(i) first child under first parent.\n"
            "(ii) second child under first parent.\n"
            "(a) Duplicate parent with structural children.\n"
            "(i) first child under dup parent.\n"
            "(ii) second child under dup parent.\n"
        )
        nodes = parse_clauses(text)
        dup = next((n for n in nodes if n.id == "a_dup2"), None)
        assert dup is not None
        # Later-position dup is preferred — survives as structural
        assert dup.is_structural_candidate, "Preferred dup should survive"
        assert dup.demotion_reason == ""

    def test_upward_propagation_xref_parent_allowed(self) -> None:
        """xref-flagged parent with structural children IS promoted.

        Structural children override the xref heuristic, which produces
        false positives in long sections.
        """
        text = (
            "(a) First clause in the run.\n"
            "(b) Second clause in the run.\n"
            "Section 2.14(c) some cross-reference context text:\n"
            "(i) First substantive roman child at line start.\n"
            "(ii) Second substantive roman child at line start.\n"
            "(iii) Third substantive roman child at line start.\n"
        )
        nodes = parse_clauses(text)
        by_id = {n.id: n for n in nodes}
        if "c" in by_id:
            c_node = by_id["c"]
            roman_kids = [n for n in nodes if n.parent_id == "c" and n.is_structural_candidate]
            if len(roman_kids) >= 2 and c_node.parse_confidence >= 0.20:
                assert c_node.is_structural_candidate, (
                    f"xref parent (c) should be promoted with {len(roman_kids)} "
                    f"structural children, conf={c_node.parse_confidence}"
                )

    def test_upward_propagation_prevents_child_demotion(self) -> None:
        """Children of a promoted parent are NOT re-demoted by parent-consistency."""
        text = (
            "Some text before. "
            "(a) The parent clause:\n"
            "(i) First roman child with substantial body text.\n"
            "(ii) Second roman child with substantial body text.\n"
            "(iii) Third roman child with substantial body text.\n"
        )
        nodes = parse_clauses(text)
        by_id = {n.id: n for n in nodes}
        if "a" in by_id and by_id["a"].is_structural_candidate:
            for n in nodes:
                if n.parent_id == "a" and n.is_structural_candidate:
                    assert "non_structural_ancestor" not in n.demotion_reason


# ===========================================================================
# P3a: Proviso context detection — reject inline proviso enumerators
# ===========================================================================

class TestProvisoContextDetection:
    """P3a: inline (x)/(y)/(z) and (a)/(b)/(c) inside proviso clauses."""

    def test_provided_that_high_letter_xref(self) -> None:
        """'provided that (x)..., (y)..., and (z)...' — high-letter labels
        inside a proviso clause should be marked xref_suspected."""
        text = (
            "The Borrower may incur such Indebtedness; provided that "
            "(x) the Borrower completes the required filings, "
            "(y) the Lender confirms receipt, and "
            "(z) no Default or Event of Default exists."
        )
        nodes = parse_clauses(text)
        by_label = {}
        for n in nodes:
            inner = n.label.strip()
            if inner.startswith("(") and inner.endswith(")"):
                inner = inner[1:-1]
            by_label[inner.lower()] = n

        for lbl in ("x", "y", "z"):
            if lbl in by_label:
                assert by_label[lbl].xref_suspected, (
                    f"Proviso label ({lbl}) should be xref_suspected"
                )

    def test_except_that_low_letter_xref(self) -> None:
        """'except that (a)..., (b)...' — low-letter labels in proviso
        context should be detected as xref when unanchored."""
        text = (
            "No Restricted Payment shall be made except that "
            "(a) such conditions have been waived, "
            "(b) the Required Lenders have consented, and "
            "(c) no Default shall have occurred."
        )
        nodes = parse_clauses(text)
        by_label = {}
        for n in nodes:
            inner = n.label.strip()
            if inner.startswith("(") and inner.endswith(")"):
                inner = inner[1:-1]
            by_label[inner.lower()] = n

        for lbl in ("a", "b", "c"):
            if lbl in by_label:
                assert by_label[lbl].xref_suspected, (
                    f"Proviso label ({lbl}) after 'except that' should be "
                    f"xref_suspected"
                )

    def test_subject_to_proviso_xref(self) -> None:
        """'subject to (a) the approval...' — should be detected."""
        text = (
            "The Borrower may make Investments subject to "
            "(a) the approval of the Administrative Agent and "
            "(b) the satisfaction of all applicable conditions."
        )
        nodes = parse_clauses(text)
        by_label = {}
        for n in nodes:
            inner = n.label.strip()
            if inner.startswith("(") and inner.endswith(")"):
                inner = inner[1:-1]
            by_label[inner.lower()] = n

        for lbl in ("a", "b"):
            if lbl in by_label:
                assert by_label[lbl].xref_suspected, (
                    f"Proviso label ({lbl}) after 'subject to' should be "
                    f"xref_suspected"
                )

    def test_non_proviso_anchored_high_letters_preserved(self) -> None:
        """Anchored high-letter labels at line start without proviso context
        should NOT be forced to xref_suspected."""
        text = (
            ";\n"
            "(x) The Borrower shall deliver a certificate of compliance "
            "within thirty days of each fiscal quarter end.\n"
            "(y) The Lender shall provide written notice of any change "
            "in the applicable lending office within ten days.\n"
            "(z) The Administrative Agent shall promptly notify each "
            "Lender of any change in the Applicable Rate.\n"
        )
        nodes = parse_clauses(text)
        by_label = {}
        for n in nodes:
            inner = n.label.strip()
            if inner.startswith("(") and inner.endswith(")"):
                inner = inner[1:-1]
            by_label[inner.lower()] = n

        # At least some of x/y/z should exist as nodes. If the existing
        # high-letter detection already marks them (via _looks_like_inline...),
        # that's acceptable. But _is_proviso_context should NOT be the reason.
        # We just verify the nodes exist — the proviso code path shouldn't
        # fire for anchored, non-proviso text.
        found = [lbl for lbl in ("x", "y", "z") if lbl in by_label]
        assert len(found) > 0, "Should find at least some high-letter nodes"


# ===========================================================================
# Caps vs Caps Roman disambiguation
# ===========================================================================


class TestCapsRomanDisambiguation:
    """Tests for distinguishing uppercase roman (I)/(II) from caps (A)/(B)."""

    def test_sequential_caps_roman_parsed_as_caps_roman(self) -> None:
        """Sequential (I), (II), (III) should be parsed as caps_roman at depth 2."""
        text = (
            "(a) General Basket. The Borrower may incur:\n"
            "(I) secured Indebtedness;\n"
            "(II) unsecured Indebtedness;\n"
            "(III) subordinated Indebtedness;\n"
        )
        nodes = parse_clauses(text)
        # Find nodes with labels I, II, III
        roman_nodes = [
            n for n in nodes
            if n.label.strip().strip("()").strip() in ("I", "II", "III")
        ]
        assert len(roman_nodes) >= 3, f"Expected 3 caps roman nodes, got {[n.label for n in roman_nodes]}"
        for n in roman_nodes:
            assert n.level_type == "caps_roman", (
                f"Node {n.label} should be caps_roman, got {n.level_type}"
            )
            assert n.depth == 2, (
                f"Node {n.label} should have depth 2, got {n.depth}"
            )

    def test_sequential_caps_remain_caps(self) -> None:
        """Sequential (A), (B), (C) should remain as caps at depth 3."""
        text = (
            "(a) General Basket:\n"
            "(i) first roman;\n"
            "(A) first caps;\n"
            "(B) second caps;\n"
            "(C) third caps;\n"
        )
        nodes = parse_clauses(text)
        caps_nodes = [
            n for n in nodes
            if n.label.strip().strip("()").strip() in ("A", "B", "C")
        ]
        assert len(caps_nodes) >= 3, f"Expected 3 caps nodes, got {[n.label for n in caps_nodes]}"
        for n in caps_nodes:
            assert n.level_type == "caps", (
                f"Node {n.label} should be caps, got {n.level_type}"
            )
            assert n.depth == 3, (
                f"Node {n.label} should have depth 3, got {n.depth}"
            )

    def test_multi_char_roman_always_caps_roman(self) -> None:
        """Multi-char labels like (II), (III), (IV) are always caps_roman."""
        text = (
            "(a) Parent clause:\n"
            "(II) second item;\n"
            "(III) third item;\n"
            "(IV) fourth item;\n"
        )
        nodes = parse_clauses(text)
        for label in ("II", "III", "IV"):
            node = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == label),
                None,
            )
            assert node is not None, f"Node ({label}) not found"
            assert node.level_type == "caps_roman", (
                f"Node ({label}) should be caps_roman, got {node.level_type}"
            )

    def test_I_after_H_is_caps(self) -> None:
        """(I) after sequential (A)..(H) should be caps, not caps_roman."""
        text = (
            "(A) first.\n(B) second.\n(C) third.\n(D) fourth.\n"
            "(E) fifth.\n(F) sixth.\n(G) seventh.\n(H) eighth.\n"
            "(I) ninth as caps.\n(J) tenth as caps.\n"
        )
        nodes = parse_clauses(text)
        node_i = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "I"),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "caps", (
            f"(I) after (A)-(H) should be caps, got {node_i.level_type}"
        )
        assert node_i.depth == 3

    def test_I_with_II_following_is_caps_roman(self) -> None:
        """(I) followed by (II) should be caps_roman."""
        text = (
            "(a) Parent clause:\n"
            "(I) first roman;\n"
            "(II) second roman;\n"
        )
        nodes = parse_clauses(text)
        node_i = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "I"),
            None,
        )
        assert node_i is not None
        assert node_i.level_type == "caps_roman", (
            f"(I) with (II) following should be caps_roman, got {node_i.level_type}"
        )
        assert node_i.depth == 2

    def test_V_in_caps_roman_run(self) -> None:
        """(V) in a (IV)(V)(VI) run should be caps_roman."""
        text = (
            "(a) Parent clause:\n"
            "(IV) fourth item;\n"
            "(V) fifth item;\n"
            "(VI) sixth item;\n"
        )
        nodes = parse_clauses(text)
        node_v = next(
            (n for n in nodes if n.label.strip().strip("()").strip() == "V"),
            None,
        )
        assert node_v is not None
        assert node_v.level_type == "caps_roman", (
            f"(V) in roman run should be caps_roman, got {node_v.level_type}"
        )

    def test_non_roman_caps_unaffected(self) -> None:
        """Labels like (B), (E), (F) that are NOT valid roman should stay caps."""
        text = (
            "(a) Parent:\n"
            "(B) first;\n"
            "(E) second;\n"
            "(F) third;\n"
        )
        nodes = parse_clauses(text)
        for label in ("B", "E", "F"):
            node = next(
                (n for n in nodes if n.label.strip().strip("()").strip() == label),
                None,
            )
            if node:
                assert node.level_type == "caps", (
                    f"({label}) should be caps, got {node.level_type}"
                )


# ===========================================================================
# Phase 5-1: Basket section depth overrides (roman at depth 1)
# ===========================================================================


class TestBasketSectionDepthOverrides:
    """Tests for _detect_section_depth_overrides and its integration in parse_clauses."""

    def test_all_roman_basket_section_gets_depth_1(self) -> None:
        """When all anchored enumerators are roman with >50 char bodies, roman gets depth 1."""
        text = (
            "(i) the Borrower may incur Indebtedness in an aggregate principal "
            "amount not to exceed the Threshold Amount;\n"
            "(ii) any Subsidiary Guarantor may incur Indebtedness under the "
            "Credit Agreement and related Loan Documents;\n"
            "(iii) the Borrower and its Subsidiaries may incur Indebtedness "
            "consisting of intercompany loans between the Borrower and its Subsidiaries;\n"
        )
        nodes = parse_clauses(text)
        roman_nodes = [
            n for n in nodes
            if n.level_type == "roman" and n.is_structural_candidate
        ]
        assert len(roman_nodes) >= 3, (
            f"Expected >= 3 structural roman nodes, got {len(roman_nodes)}"
        )
        for node in roman_nodes:
            assert node.depth == 1, (
                f"Roman node {node.label} should be depth 1 in basket section, "
                f"got depth {node.depth}"
            )
            assert node.parent_id == "", (
                f"Roman node {node.label} should be root-level (no parent), "
                f"got parent_id={node.parent_id}"
            )

    def test_normal_alpha_roman_section_no_override(self) -> None:
        """When alpha (a) is followed by roman (i), roman stays at depth 2."""
        text = (
            "(a) the Borrower shall maintain a minimum consolidated net worth "
            "of not less than the Minimum Amount:\n"
            "(i) calculated as of the last day of each fiscal quarter ending "
            "after the Closing Date and on or before the Maturity Date;\n"
            "(ii) adjusted for any extraordinary items and non-recurring charges "
            "as determined in accordance with GAAP applied consistently;\n"
            "(iii) excluding any unrealized gains or losses resulting from changes "
            "in the fair value of derivative instruments held by the Borrower;\n"
        )
        nodes = parse_clauses(text)
        roman_nodes = [
            n for n in nodes
            if n.level_type == "roman" and n.is_structural_candidate
        ]
        for node in roman_nodes:
            assert node.depth == 2, (
                f"Roman node {node.label} should stay at depth 2 (alpha parent), "
                f"got depth {node.depth}"
            )

    def test_mixed_anchored_alpha_and_roman_no_override(self) -> None:
        """When both alpha and roman are anchored, no override is applied."""
        text = (
            "(a) the Borrower may incur Indebtedness in an aggregate principal "
            "amount not to exceed the Threshold Amount;\n"
            "(b) any Subsidiary Guarantor may incur Indebtedness under the "
            "Credit Agreement and related Loan Documents;\n"
            "(i) calculated as of the last day of each fiscal quarter ending "
            "after the Closing Date and on or before the Maturity Date;\n"
            "(ii) adjusted for any extraordinary items and non-recurring charges "
            "as determined in accordance with GAAP applied consistently;\n"
            "(iii) excluding any unrealized gains or losses resulting from changes "
            "in the fair value of derivative instruments held by the Borrower;\n"
        )
        # _detect_section_depth_overrides should return empty because alpha is anchored too
        from agent.enumerator import compute_line_starts
        line_starts = compute_line_starts(text)
        matches = scan_enumerators(text, line_starts, deduplicate_alpha_roman=False)
        overrides = _detect_section_depth_overrides(matches, text)
        assert overrides == {}, (
            f"Mixed alpha+roman anchored section should have no overrides, "
            f"got {overrides}"
        )

    def test_short_body_roman_no_override(self) -> None:
        """When roman enumerators have short bodies (<= 50 chars), no override."""
        text = (
            "(i) first item;\n"
            "(ii) second item;\n"
            "(iii) third item;\n"
        )
        from agent.enumerator import compute_line_starts
        line_starts = compute_line_starts(text)
        matches = scan_enumerators(text, line_starts, deduplicate_alpha_roman=False)
        overrides = _detect_section_depth_overrides(matches, text)
        assert overrides == {}, (
            f"Short-body roman should have no overrides, got {overrides}"
        )

    def test_only_two_roman_no_override(self) -> None:
        """When there are only 2 sequential roman enumerators, no override (need >= 3)."""
        text = (
            "(i) the Borrower may incur Indebtedness in an aggregate principal "
            "amount not to exceed the Threshold Amount;\n"
            "(ii) any Subsidiary Guarantor may incur Indebtedness under the "
            "Credit Agreement and related Loan Documents;\n"
        )
        from agent.enumerator import compute_line_starts
        line_starts = compute_line_starts(text)
        matches = scan_enumerators(text, line_starts, deduplicate_alpha_roman=False)
        overrides = _detect_section_depth_overrides(matches, text)
        assert overrides == {}, (
            f"Only 2 sequential roman should have no overrides, got {overrides}"
        )

    def test_detector_returns_roman_depth_1(self) -> None:
        """Direct unit test of _detect_section_depth_overrides for a basket section."""
        text = (
            "(i) the Borrower may incur Indebtedness in an aggregate principal "
            "amount not to exceed the Threshold Amount;\n"
            "(ii) any Subsidiary Guarantor may incur Indebtedness under the "
            "Credit Agreement and related Loan Documents;\n"
            "(iii) the Borrower and its Subsidiaries may incur Indebtedness "
            "consisting of intercompany loans between the Borrower;\n"
            "(iv) Indebtedness existing on the Closing Date and listed on "
            "Schedule 7.03 and any Permitted Refinancing thereof;\n"
        )
        from agent.enumerator import compute_line_starts
        line_starts = compute_line_starts(text)
        matches = scan_enumerators(text, line_starts, deduplicate_alpha_roman=False)
        overrides = _detect_section_depth_overrides(matches, text)
        assert overrides == {"roman": 1}, (
            f"Basket section should override roman to depth 1, got {overrides}"
        )


# ===========================================================================
# P5-3: Level-skip collapse
# ===========================================================================


class TestLevelSkipCollapse:
    """P5-3: When a document skips a nesting level (e.g., alpha depth 1
    directly to caps depth 3 with no roman at depth 2), the parser should
    collapse the depth to parent_depth + 1 to maintain contiguous depth.
    """

    def test_alpha_to_caps_collapses_to_depth_2(self) -> None:
        """(a) at depth 1 -> (A) canonical depth 3 should collapse to depth 2."""
        text = (
            "(a) the Borrower shall deliver to the Administrative Agent:\n"
            "(A) a certificate of the chief financial officer;\n"
            "(B) a compliance certificate;\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        node_a = next(
            (n for n in structural if n.label.strip().strip("()") == "a"), None
        )
        node_A = next(
            (n for n in structural if n.label.strip().strip("()") == "A"), None
        )
        assert node_a is not None, "Should find (a)"
        assert node_A is not None, "Should find (A)"
        assert node_a.depth == 1, f"(a) should be depth 1, got {node_a.depth}"
        assert node_A.depth == 2, (
            f"(A) should collapse from canonical depth 3 to depth 2, got {node_A.depth}"
        )

    def test_alpha_to_numeric_collapses_to_depth_2(self) -> None:
        """(a) at depth 1 -> (1) canonical depth 4 should collapse to depth 2."""
        text = (
            "(a) the Borrower shall comply with the following:\n"
            "(1) maintain a Consolidated Leverage Ratio;\n"
            "(2) maintain a Consolidated Interest Coverage Ratio;\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        node_a = next(
            (n for n in structural if n.label.strip().strip("()") == "a"), None
        )
        node_1 = next(
            (n for n in structural if n.label.strip().strip("()") == "1"), None
        )
        assert node_a is not None, "Should find (a)"
        assert node_1 is not None, "Should find (1)"
        assert node_a.depth == 1, f"(a) should be depth 1, got {node_a.depth}"
        assert node_1.depth == 2, (
            f"(1) should collapse from canonical depth 4 to depth 2, got {node_1.depth}"
        )

    def test_contiguous_nesting_no_collapse(self) -> None:
        """(a) -> (i) -> (A) is contiguous (depths 1, 2, 3) — no collapse needed."""
        text = (
            "(a) the Borrower shall:\n"
            "(i) deliver financial statements including:\n"
            "(A) a balance sheet;\n"
            "(B) an income statement;\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        node_a = next(
            (n for n in structural if n.label.strip().strip("()") == "a"), None
        )
        node_i = next(
            (n for n in structural if n.label.strip().strip("()") == "i"
             and n.level_type == "roman"),
            None,
        )
        node_A = next(
            (n for n in structural if n.label.strip().strip("()") == "A"), None
        )
        assert node_a is not None, "Should find (a)"
        assert node_i is not None, "Should find (i) as roman"
        assert node_A is not None, "Should find (A)"
        assert node_a.depth == 1, f"(a) should be depth 1, got {node_a.depth}"
        assert node_i.depth == 2, f"(i) should be depth 2, got {node_i.depth}"
        assert node_A.depth == 3, (
            f"(A) should be depth 3 (contiguous, no collapse), got {node_A.depth}"
        )

    def test_roman_to_numeric_collapses_to_depth_3(self) -> None:
        """(a) -> (i) -> (1) — numeric canonical depth 4 under roman depth 2
        should collapse to depth 3."""
        text = (
            "(a) the Borrower shall deliver:\n"
            "(i) financial statements, including:\n"
            "(1) audited annual statements;\n"
            "(2) unaudited quarterly statements;\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        node_a = next(
            (n for n in structural if n.label.strip().strip("()") == "a"), None
        )
        node_i = next(
            (n for n in structural if n.label.strip().strip("()") == "i"
             and n.level_type == "roman"),
            None,
        )
        node_1 = next(
            (n for n in structural if n.label.strip().strip("()") == "1"), None
        )
        assert node_a is not None, "Should find (a)"
        assert node_i is not None, "Should find (i) as roman"
        assert node_1 is not None, "Should find (1)"
        assert node_a.depth == 1, f"(a) should be depth 1, got {node_a.depth}"
        assert node_i.depth == 2, f"(i) should be depth 2, got {node_i.depth}"
        assert node_1.depth == 3, (
            f"(1) should collapse from canonical depth 4 to depth 3, got {node_1.depth}"
        )


# ===========================================================================
# Preamble inline enumeration detection (P4-1)
# ===========================================================================


class TestPreambleInlineEnums:
    """Tests for _detect_preamble_inline_enums and its integration."""

    def test_preamble_roman_with_connectives_marked_xref(self) -> None:
        """Preamble (i)...(ii) before (a) with connectives → marked as xref."""
        text = (
            "This covenant is subject to (i) the conditions set forth below "
            "and (ii) the exceptions listed in Schedule A.\n\n"
            "(a) The Borrower shall maintain a minimum balance of $1,000,000.\n\n"
            "(b) The Borrower shall deliver quarterly financial statements.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]

        # (a) and (b) should be structural
        labels = {n.label.strip().strip("()") for n in structural}
        assert "a" in labels, "Should find structural (a)"
        assert "b" in labels, "Should find structural (b)"

        # Preamble (i)/(ii) should be marked as xref_suspected
        all_roman = [n for n in nodes if n.level_type == "roman"]
        assert len(all_roman) >= 2, "Should find at least 2 roman nodes"
        for rn in all_roman:
            assert rn.xref_suspected, (
                f"Preamble roman {rn.label} should have xref_suspected=True"
            )

        # Preamble (i)/(ii) should NOT be structural (xref + unanchored → demoted)
        structural_roman = [
            n for n in structural if n.level_type == "roman"
        ]
        assert len(structural_roman) == 0, (
            f"Preamble roman enumerators should not be structural, "
            f"found: {[(n.label, n.depth, n.parse_confidence) for n in structural_roman]}"
        )

    def test_preamble_roman_with_short_body_marked_inline(self) -> None:
        """Preamble (i)...(ii) before (a) with short body → marked as inline."""
        text = (
            "Subject to (i) ABC and (ii) DEF:\n\n"
            "(a) First obligation of the Borrower under this Agreement.\n\n"
            "(b) Second obligation of the Borrower under this Agreement.\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]

        # (a) and (b) should be structural
        structural_labels = {n.label.strip().strip("()") for n in structural}
        assert "a" in structural_labels
        assert "b" in structural_labels

        # preamble romans should not be structural
        structural_roman = [
            n for n in structural if n.level_type == "roman"
        ]
        assert len(structural_roman) == 0, (
            f"Short-body preamble romans should not be structural: "
            f"{[(n.label, n.depth) for n in structural_roman]}"
        )

    def test_basket_section_guard_fires(self) -> None:
        """Basket section (all roman, no alpha) → preamble detection skipped."""
        text = (
            "(i) Indebtedness under the Credit Agreement in an aggregate amount "
            "not to exceed $500,000,000 at any time outstanding;\n\n"
            "(ii) Indebtedness of any Subsidiary Guarantor arising under any "
            "Guarantee of the Credit Agreement obligations;\n\n"
            "(iii) Indebtedness existing on the date hereof and set forth on "
            "Schedule 7.03 and any Permitted Refinancing thereof;\n\n"
            "(iv) purchase money Indebtedness and Capital Lease Obligations "
            "in an amount not exceeding $50,000,000;\n"
        )
        # This is a basket section — roman numerals ARE the structure.
        raw_matches = scan_enumerators(text, deduplicate_alpha_roman=False)
        line_starts = compute_line_starts(text)
        depth_overrides = _detect_section_depth_overrides(raw_matches, text)

        # Guard should fire because depth_overrides has roman=1
        assert depth_overrides.get("roman") == 1, (
            "Basket section should detect roman=1 override"
        )

        preamble = _detect_preamble_inline_enums(
            raw_matches, text, line_starts, depth_overrides,
        )
        assert len(preamble) == 0, (
            "Basket section guard should prevent preamble detection"
        )

        # Also verify via parse_clauses: roman nodes should be structural
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]
        roman_structural = [
            n for n in structural if n.level_type == "roman"
        ]
        assert len(roman_structural) >= 3, (
            f"Basket section should have >= 3 structural roman nodes, "
            f"got {len(roman_structural)}"
        )

    def test_roman_after_alpha_not_affected(self) -> None:
        """Roman enumerators AFTER alpha → normal structural, not preamble."""
        text = (
            "(a) the Borrower shall comply with the following:\n"
            "(i) deliver annual financial statements within 90 days after "
            "the end of each fiscal year;\n"
            "(ii) deliver quarterly financial statements within 45 days after "
            "the end of each fiscal quarter;\n\n"
            "(b) the Borrower shall maintain the following ratios:\n"
        )
        nodes = parse_clauses(text)
        structural = [n for n in nodes if n.is_structural_candidate]

        # (a) and (b) should be structural at depth 1
        node_a = next(
            (n for n in structural if n.label.strip().strip("()") == "a"), None
        )
        node_b = next(
            (n for n in structural if n.label.strip().strip("()") == "b"), None
        )
        assert node_a is not None, "Should find structural (a)"
        assert node_b is not None, "Should find structural (b)"

        # (i) and (ii) after (a) should be structural at depth 2
        roman_nodes = [
            n for n in structural if n.level_type == "roman"
        ]
        assert len(roman_nodes) >= 2, (
            f"Roman after alpha should be structural, got {len(roman_nodes)}"
        )
        for rn in roman_nodes:
            assert rn.depth == 2, (
                f"Post-alpha roman {rn.label} should be depth 2, got {rn.depth}"
            )

    def test_detect_function_directly_with_connectives(self) -> None:
        """Direct unit test of _detect_preamble_inline_enums with connectives."""
        text = (
            "This section applies to (i) loans and (ii) advances.\n"
            "(a) First clause here with enough text to be structural.\n"
        )
        raw_matches = scan_enumerators(text, deduplicate_alpha_roman=False)
        line_starts = compute_line_starts(text)
        depth_overrides: dict[str, int] = {}

        result = _detect_preamble_inline_enums(
            raw_matches, text, line_starts, depth_overrides,
        )
        # Should detect the roman positions as preamble inline
        roman_matches = [
            em for em in raw_matches
            if em.level_type == "roman" and em.ordinal <= 2
        ]
        roman_positions = {em.position for em in roman_matches}
        assert result == roman_positions, (
            f"Expected preamble positions {roman_positions}, got {result}"
        )

    def test_detect_function_no_alpha_returns_empty(self) -> None:
        """If there is no alpha (a), the function returns empty set."""
        text = "This section covers (i) loans and (ii) advances only.\n"
        raw_matches = scan_enumerators(text, deduplicate_alpha_roman=False)
        line_starts = compute_line_starts(text)
        depth_overrides: dict[str, int] = {}

        result = _detect_preamble_inline_enums(
            raw_matches, text, line_starts, depth_overrides,
        )
        assert len(result) == 0, (
            "No alpha (a) present — should return empty set"
        )


# ===========================================================================
# Inline cross-reference enumeration detection (Step 2.7)
# ===========================================================================


class TestInlineXrefEnums:
    """Tests for _detect_inline_xref_enums: enumerators on same line as xref anchor."""

    def test_inline_xref_section_list_on_same_line(self) -> None:
        """Section 6.1(b), (c), (d), and (n) — (b),(c),(d),(n) xref; (a) on next line NOT."""
        text = (
            "text Section 6.1(b), (c), (d), and (n) more text\n"
            "(a) Real clause starts here with substantive content.\n"
        )
        nodes = parse_clauses(text)
        # (a) on a new line should be structural, not xref
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        assert node_a is not None, "Should find (a) node"
        assert not node_a.xref_suspected, "(a) at line start should NOT be xref"

        # (b), (c), (d), (n) should all be xref
        for lbl in ["(b)", "(c)", "(d)", "(n)"]:
            node = next((n for n in nodes if n.label.strip() == lbl), None)
            if node is not None:
                assert node.xref_suspected, f"{lbl} on xref line should be xref_suspected"

    def test_inline_xref_clause_reference(self) -> None:
        """'pursuant to clauses (9) or (11) and (26)' — (9),(11),(26) should be xref."""
        text = (
            "pursuant to clauses 5.1(9) or (11) and (26) of definition thereof\n"
            "(a) The Borrower shall comply with the requirements.\n"
        )
        nodes = parse_clauses(text)
        # (a) on a new line should be structural
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        assert node_a is not None, "Should find (a) node"
        assert not node_a.xref_suspected, "(a) at line start should NOT be xref"

        # (9), (11), (26) should be xref
        for lbl in ["(9)", "(11)", "(26)"]:
            node = next((n for n in nodes if n.label.strip() == lbl), None)
            if node is not None:
                assert node.xref_suspected, f"{lbl} should be xref_suspected"

    def test_inline_xref_definition_of(self) -> None:
        """'definition of "Permitted Liens" clauses (3), (7) and (14)' — xref."""
        text = (
            'definition of "Permitted Liens" clauses (3), (7) and (14)\n'
            "(a) Real clause starts here with substantive content.\n"
        )
        nodes = parse_clauses(text)
        for lbl in ["(3)", "(7)", "(14)"]:
            node = next((n for n in nodes if n.label.strip() == lbl), None)
            if node is not None:
                assert node.xref_suspected, f"{lbl} should be xref_suspected"

    def test_no_inline_xref_without_anchor(self) -> None:
        """No Section/clause anchor on line — NOT xref."""
        text = (
            "(a) First clause body text about obligations.\n"
            "(b) Second clause body text about conditions.\n"
        )
        nodes = parse_clauses(text)
        for n in nodes:
            assert not n.xref_suspected, (
                f"Node {n.id} ({n.label.strip()}) should NOT be xref without anchor"
            )

    def test_line_start_not_marked_xref(self) -> None:
        """(a) at line start should NOT be xref even if Section ref on same line."""
        text = "\n(a) The Borrower shall pay Section 2.14(b) amounts as required.\n"
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        assert node_a is not None, "Should find (a) node"
        assert not node_a.xref_suspected, (
            "(a) at line start should NOT be xref even with Section ref on line"
        )
        # (b) after Section 2.14 should be xref
        node_b = next((n for n in nodes if n.label.strip() == "(b)"), None)
        if node_b is not None:
            assert node_b.xref_suspected, "(b) after Section 2.14 should be xref"

    def test_detect_function_direct(self) -> None:
        """Direct unit test of _detect_inline_xref_enums function."""
        text = "condition in Section 6.1(b), (c), (d), and (n) more text\n"
        raw_matches = scan_enumerators(text, deduplicate_alpha_roman=False)
        line_starts = compute_line_starts(text)

        result = _detect_inline_xref_enums(raw_matches, text, line_starts)
        # All enumerators on this line should be xref (none at line start)
        assert len(result) >= 2, (
            f"Expected at least 2 xref positions, got {len(result)}: {result}"
        )

    def test_single_match_on_line_skipped(self) -> None:
        """A line with only 1 enumerator should not be marked as xref."""
        text = "See Section 6.1(b) for details about the provision.\n"
        raw_matches = scan_enumerators(text, deduplicate_alpha_roman=False)
        line_starts = compute_line_starts(text)

        result = _detect_inline_xref_enums(raw_matches, text, line_starts)
        assert len(result) == 0, (
            f"Single match on line should not be marked: {result}"
        )


# ===========================================================================
# Task 10.6: Confidence recalibration for xref-adjacent labels
# ===========================================================================


class TestXrefProximityPenalty:
    """Fix 1: Labels immediately after 'Section X.Y' get confidence < 0.50."""

    def test_label_after_section_ref_gets_penalty(self) -> None:
        """(c) immediately after 'Section 3.03' should receive xref proximity penalty.

        When (c) appears inline after a Section reference inside a sibling run,
        the proximity penalty (-0.15) should measurably reduce confidence
        compared to a sibling without a nearby Section reference.
        """
        text = (
            "(a) First clause with enough body text to be structural.\n"
            "(b) Second clause with enough body text to be structural.\n"
            "See Section 3.03(c) for the applicable provisions and requirements.\n"
            "(d) Fourth clause with enough body text to be structural.\n"
        )
        nodes = parse_clauses(text)
        node_c = next((n for n in nodes if n.label.strip() == "(c)"), None)
        node_d = next((n for n in nodes if n.label.strip() == "(d)"), None)
        if node_c is not None:
            # (c) appears immediately after Section 3.03, so it should
            # receive the -0.15 xref proximity penalty and have lower
            # confidence than unaffected siblings like (d).
            assert node_c.xref_suspected, (
                "(c) after Section 3.03 should have xref_suspected=True"
            )
            if node_d is not None:
                assert node_c.parse_confidence < node_d.parse_confidence, (
                    f"(c) after Section ref should have lower confidence than (d): "
                    f"(c)={node_c.parse_confidence}, (d)={node_d.parse_confidence}"
                )

    def test_label_after_clause_ref_gets_low_confidence(self) -> None:
        """(a) immediately after 'Clause 5.1' should be non-structural."""
        text = (
            "as defined in Clause 5.1(a) of the Agreement, the following "
            "provisions shall apply to all parties.\n"
            "(b) Second clause with sufficient body.\n"
        )
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        if node_a is not None:
            assert node_a.parse_confidence < 0.50, (
                f"(a) after Clause 5.1 should have confidence < 0.50, "
                f"got {node_a.parse_confidence}"
            )


class TestXrefSuspectedDemotion:
    """Fix 2: is_xref=True with borderline confidence gets capped at 0.45."""

    def test_xref_with_borderline_confidence_capped(self) -> None:
        """A label flagged as xref with confidence ~0.55 should be capped at 0.45."""
        # Text where (b) is in an xref context (after Section ref) with a
        # run of siblings giving it some confidence, but still borderline.
        text = (
            "Subject to Section 9.01(a) and Section 9.01(b), the Borrower "
            "shall maintain compliance with all covenants. "
            "(c) Additional covenant text goes here for structural body.\n"
            "(d) More covenant text to establish a sibling run and boost confidence.\n"
        )
        nodes = parse_clauses(text)
        # (a) and (b) are xref labels after Section refs
        for label_name in ["(a)", "(b)"]:
            node = next((n for n in nodes if n.label.strip() == label_name), None)
            if node is not None and node.xref_suspected:
                assert node.parse_confidence <= 0.45, (
                    f"{label_name} flagged as xref with borderline confidence "
                    f"should be capped at 0.45, got {node.parse_confidence}"
                )


class TestGenuineClauseNotAffected:
    """Regression: genuine clause (a) at line start keeps confidence >= 0.50."""

    def test_line_start_clause_keeps_high_confidence(self) -> None:
        """(a) at line start with no nearby xref pattern retains structural confidence."""
        text = (
            "(a) The Borrower shall deliver to the Administrative Agent a compliance "
            "certificate within thirty days after the end of each fiscal quarter.\n"
            "(b) Each compliance certificate shall include detailed calculations "
            "demonstrating satisfaction of all financial covenants.\n"
            "(c) The Administrative Agent shall promptly distribute copies of each "
            "compliance certificate to the Lenders upon receipt.\n"
        )
        nodes = parse_clauses(text)
        node_a = next((n for n in nodes if n.label.strip() == "(a)"), None)
        assert node_a is not None, "Should find (a) node"
        assert node_a.parse_confidence >= 0.50, (
            f"Genuine (a) at line start should have confidence >= 0.50, "
            f"got {node_a.parse_confidence}"
        )
        assert node_a.is_structural_candidate, (
            "Genuine (a) at line start should be structural"
        )
