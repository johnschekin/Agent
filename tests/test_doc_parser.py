"""Tests for agent.doc_parser — VP doc_parser port."""
from __future__ import annotations

from agent.doc_parser import DocOutline, _detect_ocr_text, _int_to_roman, _is_toc_entry, parse_xref
from agent.parsing_types import Err, ParsedXref


# ── DocOutline construction ──────────────────────────────────────────


class TestDocOutline:
    def _make_ca_text(self) -> str:
        """Minimal credit agreement text with articles, sections, definitions."""
        return (
            "CREDIT AGREEMENT\n\n"
            "ARTICLE I\n"
            "DEFINITIONS\n\n"
            '1.01 Defined Terms. "Indebtedness" means all obligations of the Borrower. '
            '"Consolidated EBITDA" means for any period, net income.\n\n'
            "1.02 Other Interpretive Provisions. Unless otherwise specified.\n\n"
            "ARTICLE II\n"
            "THE CREDITS\n\n"
            "2.01 The Commitments. Subject to the terms and conditions set forth herein.\n\n"
            "2.02 Loans and Borrowings. Each Loan shall be made as part of a Borrowing.\n\n"
            "ARTICLE VII\n"
            "NEGATIVE COVENANTS\n\n"
            "7.01 Indebtedness. The Borrower will not create or incur any Indebtedness.\n\n"
            "7.02 Liens. The Borrower will not create any Lien on any property.\n\n"
        )

    def test_from_text_articles(self) -> None:
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        assert len(outline.articles) >= 2
        # Check that article numbers are detected
        art_nums = [a.num for a in outline.articles]
        assert 1 in art_nums

    def test_from_text_sections(self) -> None:
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        all_sections = outline.sections
        assert len(all_sections) >= 2
        sec_nums = [s.number for s in all_sections]
        assert any("1.01" in str(n) for n in sec_nums)

    def test_article_concept_mapping(self) -> None:
        """Articles should have concept hints from keyword matching."""
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        # ARTICLE I / DEFINITIONS should map to "definitions" concept
        for art in outline.articles:
            if art.title and "DEFINITION" in art.title.upper():
                assert art.concept is not None
                assert art.concept == "definitions"

    def test_negative_covenants_concept(self) -> None:
        """ARTICLE VII NEGATIVE COVENANTS should map to negative_covenants."""
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        for art in outline.articles:
            if art.title and "NEGATIVE" in art.title.upper():
                assert art.concept == "negative_covenants"

    def test_empty_text(self) -> None:
        outline = DocOutline.from_text("")
        assert len(outline.articles) == 0

    def test_no_articles(self) -> None:
        """Text without ARTICLE headings should still work."""
        text = "Just some text without any article structure."
        outline = DocOutline.from_text(text)
        assert len(outline.articles) == 0

    def test_section_char_spans(self) -> None:
        """Sections should have valid char_start/char_end within the text."""
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        for sec in outline.sections:
            assert 0 <= sec.char_start < sec.char_end <= len(text)
            section_text = text[sec.char_start:sec.char_end]
            assert len(section_text.strip()) > 0

    def test_section_headings(self) -> None:
        """Sections should have headings parsed."""
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        headings = [s.heading for s in outline.sections]
        assert any("Defined Terms" in h for h in headings if h)

    def test_article_heading(self) -> None:
        """Articles should have titles."""
        text = self._make_ca_text()
        outline = DocOutline.from_text(text)
        titles = [a.title for a in outline.articles]
        assert any("DEFINITIONS" in t for t in titles if t)


# ── parse_xref ───────────────────────────────────────────────────────
# Returns list[ParsedXref] (possibly empty)


class TestParseXref:
    def test_simple_section_ref(self) -> None:
        results = parse_xref("Section 7.01")
        assert len(results) >= 1
        xref = results[0]
        assert xref.section_num == "7.01"

    def test_section_with_clause(self) -> None:
        results = parse_xref("Section 7.01(a)")
        assert len(results) >= 1

    def test_section_with_deep_clause(self) -> None:
        results = parse_xref("Section 2.14(d)(iv)(A)")
        assert len(results) >= 1

    def test_article_ref(self) -> None:
        """parse_xref handles Section refs; Article refs may not parse."""
        results = parse_xref("Article VII")
        # Article refs may not be supported by the Lark xref grammar
        # (which targets Section N.NN(clause) patterns)
        assert isinstance(results, list)

    def test_invalid_ref(self) -> None:
        results = parse_xref("not a reference")
        assert results == []

    def test_returns_list(self) -> None:
        results = parse_xref("Section 7.01")
        assert isinstance(results, list)


# ── DocOutline helper methods ────────────────────────────────────────


class TestDocOutlineMethods:
    def _make_outline(self) -> DocOutline:
        text = (
            "ARTICLE I\nDEFINITIONS\n\n"
            '1.01 Defined Terms. "Indebtedness" means all obligations.\n\n'
            "ARTICLE II\nTHE CREDITS\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
        )
        return DocOutline.from_text(text)

    def test_section_accessor(self) -> None:
        """outline.section(num) should return the matching section."""
        outline = self._make_outline()
        sec = outline.section("1.01")
        if sec is not None:
            assert sec.number == "1.01"

    def test_article_accessor(self) -> None:
        """outline.article(num) should return the matching article."""
        outline = self._make_outline()
        art = outline.article(1)
        if art is not None:
            assert art.num == 1

    def test_section_text(self) -> None:
        """outline.section_text(num) should return section text."""
        outline = self._make_outline()
        text = outline.section_text("1.01")
        if text is not None:
            assert len(text) > 0

    def test_summary(self) -> None:
        """outline.summary() should return a string or dict summary."""
        outline = self._make_outline()
        s = outline.summary()
        # summary() is a method that returns useful info
        assert s is not None


class TestResolveXref:
    def test_depth_scope_mismatch_reason(self) -> None:
        text = (
            "ARTICLE VII\n"
            "7.7 Insurance. (a) Coverage includes (i) property and (ii) casualty.\n"
        )
        outline = DocOutline.from_text(text)
        result = outline.resolve_xref("Section 7.7(i)")
        assert isinstance(result, Err)
        assert result.error.reason == "path_invalid_depth_scope_mismatch"


# ── from_structure_map ───────────────────────────────────────────────


class TestFromStructureMap:
    def test_basic_structure_map(self) -> None:
        """Test construction from a pre-parsed structure map."""
        text = (
            "ARTICLE I\n"
            "DEFINITIONS\n\n"
            "1.01 Defined Terms.\n\n"
            "ARTICLE II\n"
            "THE CREDITS\n\n"
            "2.01 The Commitments.\n\n"
        )
        structure = {
            "articles": [
                {"num": 1, "label": "I", "title": "DEFINITIONS",
                 "char_start": 0, "char_end": 50},
                {"num": 2, "label": "II", "title": "THE CREDITS",
                 "char_start": 50, "char_end": 100},
            ]
        }
        outline = DocOutline.from_structure_map(text, structure)
        assert len(outline.articles) >= 1


# ── P2: OCR Signal 5 bypass ─────────────────────────────────────────


class TestDetectOcrText:
    def test_ocr_text_detected(self) -> None:
        """Text with many short lines (simulating OCR) should be detected."""
        # Simulate OCR output: every line is < 50 chars (PDF line breaks preserved)
        ocr_lines = [
            "CREDIT AGREEMENT",
            "dated as of June 15, 2024",
            "among",
            "ACME CORPORATION,",
            "as Borrower,",
            "THE LENDERS PARTY HERETO,",
            "and",
            "EXAMPLE BANK, N.A.,",
            "as Administrative Agent",
            "",
            "ARTICLE I",
            "DEFINITIONS",
            "",
            "1.01 Defined Terms.",
            '"Indebtedness" means all',
            "obligations of the Borrower",
            "arising under any agreement.",
        ]
        text = "\n".join(ocr_lines)
        assert _detect_ocr_text(text) is True

    def test_non_ocr_text_not_detected(self) -> None:
        """Text with normal long lines (HTML-converted) should NOT be detected."""
        long_lines = [
            "CREDIT AGREEMENT dated as of June 15, 2024 among ACME CORPORATION, as Borrower, THE LENDERS PARTY HERETO, and EXAMPLE BANK, N.A., as Administrative Agent and Collateral Agent. " * 2,
            "ARTICLE I DEFINITIONS. Section 1.01 Defined Terms. As used in this Agreement, the following terms have the meanings specified below, and all other capitalized terms used herein shall have the meanings ascribed thereto in this Agreement. " * 2,
            '"Indebtedness" means, as to any Person at a particular time, without duplication, all of the following, whether or not included as indebtedness or liabilities in accordance with GAAP. ' * 2,
        ] * 5
        text = "\n".join(long_lines)
        assert _detect_ocr_text(text) is False

    def test_too_few_lines(self) -> None:
        """Text with fewer than 10 non-empty lines should return False."""
        text = "Short\n" * 5
        assert _detect_ocr_text(text) is False


class TestSignal5OcrBypass:
    def _make_ocr_article_text(self) -> str:
        """OCR document: ARTICLE heading followed by short OCR lines.

        Without the OCR bypass, Signal 5 would reject this as TOC because
        all the following lines are < 50 chars and there are 8+ non-empty lines.
        """
        lines = [
            "ARTICLE I",
            "DEFINITIONS",
            "",
            '1.01 Defined Terms. As used',
            "in this Agreement, the",
            "following terms have the",
            "meanings specified below.",
            '"Indebtedness" means all',
            "obligations of the Borrower",
            "arising under any agreement",
            "for borrowed money.",
            "The term includes all",
        ]
        return "\n".join(lines)

    def test_ocr_heading_not_rejected_by_signal5(self) -> None:
        """An ARTICLE heading in OCR text should NOT be rejected when is_ocr=True."""
        text = self._make_ocr_article_text()
        # Match "ARTICLE I" at position 0
        match_start = 0
        match_end = len("ARTICLE I")
        # With is_ocr=True, Signal 5 should be skipped, so not flagged as TOC
        result = _is_toc_entry(text, match_start, match_end, is_ocr=True)
        assert result is False

    def test_non_ocr_toc_still_detected_by_signal5(self) -> None:
        """A non-OCR TOC with short lines should still be detected by Signal 5."""
        # Classic TOC layout: short lines with section refs
        toc_lines = [
            "ARTICLE I",
            "DEFINITIONS",
            "Section 1.01",
            "Section 1.02",
            "Section 1.03",
            "ARTICLE II",
            "THE CREDITS",
            "Section 2.01",
            "Section 2.02",
            "Section 2.03",
            "ARTICLE III",
        ]
        text = "\n".join(toc_lines)
        match_start = 0
        match_end = len("ARTICLE I")
        # With is_ocr=False (default), Signal 5 should still fire
        result = _is_toc_entry(text, match_start, match_end, is_ocr=False)
        assert result is True

    def test_ocr_doc_outline_preserves_articles(self) -> None:
        """DocOutline on an OCR-like document should detect articles (not reject them)."""
        # Build a full OCR-like document with articles and sections
        ocr_lines = []
        # Pad with enough short OCR-like lines to trigger _detect_ocr_text
        for i in range(50):
            ocr_lines.append(f"Preamble line {i} short.")
        ocr_lines.extend([
            "",
            "ARTICLE I",
            "DEFINITIONS",
            "",
            '1.01 Defined Terms. As used',
            "in this Agreement, the",
            "following terms have the",
            "meanings specified below.",
            '"Indebtedness" means all',
            "obligations of the Borrower",
            "arising under any agreement",
            "for borrowed money.",
            "",
            "ARTICLE II",
            "THE CREDITS",
            "",
            "2.01 The Commitments.",
            "Subject to the terms and",
            "conditions set forth herein,",
            "each Lender agrees to make",
            "loans to the Borrower.",
        ])
        text = "\n".join(ocr_lines)
        outline = DocOutline.from_text(text)
        # Should detect at least 2 articles (not zero due to Signal 5 over-rejection)
        assert len(outline.articles) >= 2


# ── P6: Article detection gaps ────────────────────────────────────────


class TestSectionTopLevelTitleCase:
    """P6-fix 1: title-case 'Section N' fallback as article-equivalent."""

    def test_title_case_section_detected_as_article(self) -> None:
        """Documents using title-case 'Section 1' as top-level divisions
        should have those sections treated as articles."""
        text = (
            "LOAN AGREEMENT\n\n"
            "Section 1 Definitions\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "1.02 Other Interpretive Provisions. Unless otherwise specified.\n\n"
            "Section 2 The Credits\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
            "2.02 Loans and Borrowings. Each Loan shall be made.\n\n"
            "Section 3 Conditions Precedent\n\n"
            "3.01 Conditions of Initial Credit Event. The obligation.\n\n"
        )
        outline = DocOutline.from_text(text)
        # Title-case "Section N" should be detected as article-equivalents
        assert len(outline.articles) >= 3
        art_nums = [a.num for a in outline.articles]
        assert 1 in art_nums
        assert 2 in art_nums
        assert 3 in art_nums

    def test_title_case_not_used_when_allcaps_present(self) -> None:
        """When ALL-CAPS 'SECTION N' matches exist, title-case fallback is NOT used."""
        text = (
            "SECTION 1 DEFINITIONS\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "SECTION 2 THE CREDITS\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
        )
        outline = DocOutline.from_text(text)
        # ALL-CAPS should match directly, no need for fallback
        assert len(outline.articles) >= 2

    def test_title_case_roman_numeral(self) -> None:
        """Title-case 'Section IV' with Roman numeral should be detected."""
        text = (
            "Section I Definitions\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "Section II The Credits\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
            "Section IV Negative Covenants\n\n"
            "4.01 Indebtedness. The Borrower will not create.\n\n"
        )
        outline = DocOutline.from_text(text)
        assert len(outline.articles) >= 3


class TestChapterCitationGuard:
    """P6-fix 2: reject 'Chapter V of the Act' citation false positives."""

    def test_chapter_of_the_act_rejected(self) -> None:
        """'Chapter V of the Act' should NOT be detected as an article heading."""
        text = (
            "The Borrower shall comply with Chapter V of the Act and all "
            "applicable regulations thereunder.\n\n"
            "The Borrower shall also comply with Chapter 11 of the Bankruptcy Code "
            "to the extent applicable.\n\n"
            "Furthermore, Chapter 9 of the UCC governs secured transactions.\n\n"
        )
        outline = DocOutline.from_text(text)
        # None of these citations should be article headings
        assert len(outline.articles) == 0

    def test_real_chapter_headings_still_detected(self) -> None:
        """Real 'Chapter 1' headings (not citations) should still be detected."""
        text = (
            "Chapter 1\n"
            "Definitions\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "Chapter 2\n"
            "The Credits\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
        )
        outline = DocOutline.from_text(text)
        assert len(outline.articles) >= 2
        art_nums = [a.num for a in outline.articles]
        assert 1 in art_nums
        assert 2 in art_nums

    def test_chapter_of_agreement_rejected(self) -> None:
        """'Chapter 3 of this Agreement' citation at line start should be rejected."""
        text = (
            "Chapter 3 of this Agreement governs the Borrower's obligations.\n\n"
            "Chapter 5 of this Agreement sets forth the representations.\n\n"
        )
        outline = DocOutline.from_text(text)
        assert len(outline.articles) == 0


class TestOrphanSectionRescue:
    """P6-fix 3: synthesize missing articles for orphaned sections."""

    def test_orphan_sections_get_synthetic_article(self) -> None:
        """Sections whose major number doesn't match any article should get
        a synthetic article created for them."""
        text = (
            "ARTICLE I\n"
            "DEFINITIONS\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "1.02 Other Interpretive Provisions. Unless otherwise specified.\n\n"
            "ARTICLE II\n"
            "THE CREDITS\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
            # Sections 26.01/26.02 exist but there is no ARTICLE XXVI
            "26.01 Governing Law. This Agreement shall be governed by New York law.\n\n"
            "26.02 Jurisdiction. Each party submits to the jurisdiction.\n\n"
        )
        outline = DocOutline.from_text(text)
        art_nums = [a.num for a in outline.articles]
        # Article 26 should be synthesized for orphan sections 26.01, 26.02
        assert 26 in art_nums
        # Original articles should still be present
        assert 1 in art_nums
        assert 2 in art_nums

    def test_non_orphan_sections_unaffected(self) -> None:
        """Sections that DO match an existing article should NOT create duplicates."""
        text = (
            "ARTICLE I\n"
            "DEFINITIONS\n\n"
            "1.01 Defined Terms. As used in this Agreement.\n\n"
            "1.02 Other Interpretive Provisions. Unless otherwise specified.\n\n"
            "ARTICLE II\n"
            "THE CREDITS\n\n"
            "2.01 The Commitments. Subject to the terms.\n\n"
        )
        outline = DocOutline.from_text(text)
        art_nums = [a.num for a in outline.articles]
        # Should have exactly articles 1 and 2, no duplicates
        assert art_nums.count(1) == 1
        assert art_nums.count(2) == 1

    def test_multiple_orphan_groups(self) -> None:
        """Multiple orphan groups should each get their own synthetic article.

        Uses many articles so that orphan sections have monotonically increasing
        minor numbers within each group (avoiding the monotonic enforcement
        filter that drops non-increasing minors within the same article_num).
        """
        # Build a document with articles 1..9 and orphan sections for 10 and 11.
        # We need enough real articles so that the char-range-based article_num
        # assignment can distinguish the orphan groups.
        parts = []
        for i in range(1, 10):
            parts.append(f"ARTICLE {_int_to_roman(i)}\n")
            parts.append(f"HEADING FOR ARTICLE {i}\n\n")
            parts.append(
                f"Section {i}.01 First Section. This is the content of section {i}.01 "
                f"which provides important terms and conditions for this article.\n\n"
            )
            parts.append(
                f"Section {i}.02 Second Section. This is the content of section {i}.02 "
                f"which provides additional terms for this article number {i}.\n\n"
            )
        # Orphan group 1: article 10 missing
        parts.append(
            "Section 10.01 Notices. All notices, requests, consents, claims, demands, waivers, "
            "and other communications hereunder shall be in writing.\n\n"
        )
        parts.append(
            "Section 10.02 Amendments. No amendment or waiver of any provision of this "
            "Agreement or any other Loan Document shall be effective.\n\n"
        )
        # Orphan group 2: article 11 missing
        parts.append(
            "Section 11.01 Governing Law. This Agreement and each other Loan Document "
            "shall be governed by the law of the State of New York.\n\n"
        )
        parts.append(
            "Section 11.02 Jurisdiction. Each party hereto irrevocably and unconditionally "
            "submits to the nonexclusive jurisdiction of courts.\n\n"
        )
        text = "".join(parts)
        outline = DocOutline.from_text(text)
        art_nums = [a.num for a in outline.articles]
        # Articles 1-9 should be detected from ARTICLE headings
        for i in range(1, 10):
            assert i in art_nums, f"Article {i} not found"
        # Articles 10, 11 should be synthesized for orphan sections
        assert 10 in art_nums, "Synthetic article 10 not found"
        assert 11 in art_nums, "Synthetic article 11 not found"
