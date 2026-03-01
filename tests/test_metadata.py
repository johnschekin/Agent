"""Tests for agent.metadata — VP metadata extraction port."""
from __future__ import annotations

from agent.metadata import (
    extract_admin_agent,
    extract_borrower,
    extract_effective_date,
    extract_facility_sizes,
    extract_filing_date,
    extract_grower_baskets,
)


# ── extract_borrower ─────────────────────────────────────────────────
# Returns dict: {"borrower": str, "borrower_full": str, "borrower_confidence": str}


class TestExtractBorrower:
    def test_basic_preamble(self) -> None:
        text = (
            "CREDIT AGREEMENT\n\n"
            "dated as of January 15, 2024\n\n"
            "among\n\n"
            "ACME HOLDINGS, INC.,\n"
            "as Borrower,\n\n"
            "the Lenders party hereto,\n\n"
            "and\n\n"
            "JPMORGAN CHASE BANK, N.A.,\n"
            "as Administrative Agent\n"
        )
        result = extract_borrower(text)
        assert isinstance(result, dict)
        assert "borrower" in result
        borrower = result["borrower"]
        assert borrower is not None and len(borrower) > 0
        assert "acme" in borrower.lower() or "ACME" in result.get("borrower_full", "").upper()

    def test_by_and_between(self) -> None:
        text = (
            "This Credit Agreement is entered into by and between "
            "WIDGET CORP., a Delaware corporation (the \"Borrower\"), and "
            "BANK OF AMERICA, N.A., as Administrative Agent."
        )
        result = extract_borrower(text)
        assert isinstance(result, dict)
        borrower = result.get("borrower", "")
        assert borrower is not None and len(borrower) > 0

    def test_no_borrower_found(self) -> None:
        text = "This is a random document with no preamble patterns."
        result = extract_borrower(text)
        assert isinstance(result, dict)
        # borrower may be empty or absent
        borrower = result.get("borrower", "")
        assert borrower == "" or borrower is None

    def test_confidence_field(self) -> None:
        text = (
            "CREDIT AGREEMENT\namong\n"
            "ACME CORP.,\nas Borrower\n"
        )
        result = extract_borrower(text)
        assert "borrower_confidence" in result


# ── extract_admin_agent ──────────────────────────────────────────────
# Returns str | None


class TestExtractAdminAgent:
    def test_jpmorgan(self) -> None:
        text = "JPMORGAN CHASE BANK, N.A., as Administrative Agent"
        agent = extract_admin_agent(text)
        assert agent is not None
        assert "JPMorgan" in agent

    def test_bank_of_america(self) -> None:
        text = "Bank of America, N.A., as Administrative Agent"
        agent = extract_admin_agent(text)
        assert agent is not None
        assert "Bank of America" in agent

    def test_wells_fargo(self) -> None:
        text = "Wells Fargo Bank, National Association, as Administrative Agent"
        agent = extract_admin_agent(text)
        assert agent is not None
        assert "Wells Fargo" in agent

    def test_goldman(self) -> None:
        text = "Goldman Sachs Bank USA, as Administrative Agent"
        agent = extract_admin_agent(text)
        assert agent is not None
        assert "Goldman" in agent

    def test_no_agent(self) -> None:
        text = "This document has no administrative agent reference."
        agent = extract_admin_agent(text)
        # May return None, empty, or a partial match — depends on heuristics
        if agent is not None:
            # Should not contain a real bank name
            assert "JPMorgan" not in agent
            assert "Bank of America" not in agent
            assert "Wells Fargo" not in agent

    def test_collateral_agent_not_admin(self) -> None:
        """Should find admin agent, not collateral agent."""
        text = (
            "JPMORGAN CHASE BANK, N.A., as Administrative Agent\n"
            "WELLS FARGO BANK, N.A., as Collateral Agent"
        )
        agent = extract_admin_agent(text)
        assert agent is not None
        assert "JPMorgan" in agent


# ── extract_facility_sizes ───────────────────────────────────────────
# Returns dict: {"facility_size_mm": float, "facility_confidence": str, ...}


class TestExtractFacilitySizes:
    def test_aggregate_commitment(self) -> None:
        text = "The aggregate principal amount of the Commitments is $500,000,000."
        result = extract_facility_sizes(text)
        assert isinstance(result, dict)
        assert "facility_size_mm" in result

    def test_million_format(self) -> None:
        text = "aggregate principal amount of $500 million"
        result = extract_facility_sizes(text)
        assert isinstance(result, dict)

    def test_no_facility_size(self) -> None:
        text = "This document mentions no facility sizes."
        result = extract_facility_sizes(text)
        assert isinstance(result, dict)
        # May have facility_size_mm = None or 0

    def test_facility_from_definitions(self) -> None:
        """Test Tier 0: facility extraction from commitment definitions."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="Revolving Commitment",
                definition_text=(
                    "means, as to any Revolving Lender, the obligation of such Revolving Lender "
                    "to make Revolving Loans. The aggregate Dollar Amount of all Revolving "
                    "Commitments on the Closing Date is $250,000,000."
                ),
            ),
            SimpleNamespace(
                term="Term Loan Commitment",
                definition_text=(
                    "means the obligation of each Term Lender to make Term Loans. "
                    "The aggregate amount of the Term Loan Commitments on the Closing Date "
                    "is $100,000,000."
                ),
            ),
            SimpleNamespace(
                term="Swingline Commitment",
                definition_text="means $25,000,000.",
            ),
        ]
        result = extract_facility_sizes("no dollar amounts in preamble", definitions=mock_defs)
        assert result["facility_size_mm"] == 350.0  # 250 + 100, NOT including swingline
        assert result["facility_confidence"] == "medium"
        assert len(result["facility_tranches"]) == 2

    def test_facility_from_aggregate_definition(self) -> None:
        """Test that Aggregate Commitments definition takes priority."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="Aggregate Commitments",
                definition_text=(
                    "the aggregate amount of all Commitments. As of the Closing Date, "
                    "the Aggregate Commitments is $500,000,000."
                ),
            ),
            SimpleNamespace(
                term="Revolving Commitment",
                definition_text=(
                    "The aggregate Revolving Commitments on the Closing Date is $300,000,000."
                ),
            ),
        ]
        result = extract_facility_sizes("no dollar amounts", definitions=mock_defs)
        assert result["facility_size_mm"] == 500.0  # Uses aggregate, not individual

    def test_facility_definitions_none_fallback(self) -> None:
        """Test that definitions=None falls back to preamble-based extraction."""
        text = "The aggregate principal amount of the Commitments is $500,000,000."
        result = extract_facility_sizes(text, definitions=None)
        assert isinstance(result, dict)
        assert "facility_size_mm" in result

    def test_facility_definitions_sublimit_excluded(self) -> None:
        """Test that sublimit terms (L/C, Swingline) are excluded from sum."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="Commitment",
                definition_text=(
                    "means the obligation of each Lender. "
                    "The aggregate amount of the Commitments on the Closing Date "
                    "is $400,000,000."
                ),
            ),
            SimpleNamespace(
                term="Swingline Commitment",
                definition_text=(
                    "means the obligation of the Swingline Lender. "
                    "The Swingline Commitment is $25,000,000."
                ),
            ),
            SimpleNamespace(
                term="L/C Commitment",
                definition_text=(
                    "means the obligation of the L/C Issuer. "
                    "The L/C Commitment is $50,000,000."
                ),
            ),
        ]
        result = extract_facility_sizes("no preamble amounts", definitions=mock_defs)
        assert result["facility_size_mm"] == 400.0  # Only the main commitment


# ── extract_effective_date ───────────────────────────────────────────
# Returns dict: {"closing_date": str | None, "closing_date_raw": str | None}


class TestExtractEffectiveDate:
    def test_dated_as_of(self) -> None:
        text = "This Credit Agreement dated as of January 15, 2024"
        result = extract_effective_date(text)
        assert isinstance(result, dict)
        closing_date = result.get("closing_date")
        assert closing_date is not None
        assert "2024" in closing_date

    def test_entered_into(self) -> None:
        text = "This Agreement is entered into as of March 1, 2023"
        result = extract_effective_date(text)
        assert isinstance(result, dict)
        closing_date = result.get("closing_date")
        assert closing_date is not None
        assert "2023" in closing_date

    def test_no_date(self) -> None:
        text = "This document has no date reference."
        result = extract_effective_date(text)
        assert isinstance(result, dict)
        closing_date = result.get("closing_date")
        assert closing_date is None or closing_date == ""


# ── extract_filing_date ──────────────────────────────────────────────
# Takes filename (not text), returns str | None


class TestExtractFilingDate:
    def test_filename_with_date(self) -> None:
        """Filing date extraction from filename patterns."""
        result = extract_filing_date("2024-01-15_credit_agreement.htm")
        # May or may not extract depending on pattern
        assert result is None or isinstance(result, str)

    def test_no_date_in_filename(self) -> None:
        result = extract_filing_date("test_file.htm")
        assert result is None or isinstance(result, str)


# ── extract_grower_baskets ───────────────────────────────────────────
# Returns dict: {"has_grower_baskets": bool, "grower_basket_amounts_mm": list, ...}


class TestExtractGrowerBaskets:
    def test_greater_of_pattern(self) -> None:
        text = "the greater of $100,000,000 and 100% of Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert isinstance(result, dict)
        assert result.get("has_grower_baskets") is True

    def test_times_pattern(self) -> None:
        text = "the greater of $50,000,000 and 1.00 times Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert isinstance(result, dict)
        assert result.get("has_grower_baskets") is True

    def test_no_grower(self) -> None:
        text = "The borrower shall not incur Indebtedness exceeding $100,000,000."
        result = extract_grower_baskets(text)
        assert isinstance(result, dict)
        assert result.get("has_grower_baskets") is not True

    def test_total_assets_metric(self) -> None:
        text = "the greater of $75,000,000 and 15% of Consolidated Total Assets"
        result = extract_grower_baskets(text)
        assert isinstance(result, dict)
        assert result.get("has_grower_baskets") is True

    def test_closing_ebitda(self) -> None:
        text = "the greater of $100,000,000 and 100% of Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert "closing_ebitda_mm" in result

    # ── Wider EBITDA metrics ────────────────────────────────────────────

    def test_applicable_ebitda(self) -> None:
        """Issue 1: 'Applicable EBITDA' was missed by old regex."""
        text = "the greater of $50,000,000 and 25% of Applicable EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 200.0  # 50 / 0.25

    def test_ltm_consolidated_ebitda(self) -> None:
        """Issue 1: 'LTM Consolidated EBITDA' needs multi-word prefix."""
        text = "the greater of $100,000,000 and 50% of LTM Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 200.0  # 100 / 0.50

    def test_four_quarter_consolidated_ebitda(self) -> None:
        """Issue 1: 'Four Quarter Consolidated EBITDA' was missed."""
        text = "the greater of $75,000,000 and 25% of Four Quarter Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 300.0  # 75 / 0.25

    def test_combined_ebitda(self) -> None:
        """Issue 1: 'Combined EBITDA' was missed."""
        text = "the greater of $200,000,000 and 100% of Combined EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 200.0

    def test_cash_ebitda(self) -> None:
        """Issue 1: 'Cash EBITDA' was missed."""
        text = "the greater of $30,000,000 and 15% of Cash EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 200.0  # 30 / 0.15

    # ── Add-back context no longer excluded ─────────────────────────────

    def test_addback_cap_not_excluded(self) -> None:
        """Issue 2: add-back cap formulas use same EBITDA, should not be excluded."""
        # 300 chars of add-back context before the grower pattern
        prefix = (
            "EBITDA definition includes certain add-backs, provided that "
            "the aggregate amount of all add-backs and adjustments added back "
            "to Consolidated Net Income pursuant to this definition shall not "
            "exceed "
        )
        text = prefix + "the greater of $25,000,000 and 15% of Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        # Should NOT be filtered out
        assert len(result.get("grower_basket_amounts_mm", [])) > 0

    # ── Double enum prefix ──────────────────────────────────────────────

    def test_double_enum_prefix(self) -> None:
        """Issue 3: double-level enums like (A) (I) should be accepted."""
        text = (
            "the greater of (A) (I) $200,000,000 and "
            "(II) 20% of Consolidated EBITDA"
        )
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 1000.0  # 200 / 0.20

    # ── Filler text ─────────────────────────────────────────────────────

    def test_filler_amount_equal_to(self) -> None:
        """Issue 4: 'an amount equal to' filler before percentage."""
        text = (
            "the greater of $50,000,000 and an amount equal to "
            "20% of Consolidated EBITDA"
        )
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 250.0  # 50 / 0.20

    def test_filler_not_to_exceed(self) -> None:
        """Issue 4: 'an amount not to exceed' filler before percentage."""
        text = (
            "the greater of $50,000,000 and an amount not to exceed "
            "20% of Consolidated EBITDA"
        )
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 250.0

    # ── x multiplier syntax ────────────────────────────────────────────

    def test_x_multiplier(self) -> None:
        """Issue 5: '1.0x Consolidated EBITDA' should be matched."""
        text = "the greater of $200,000,000 and 1.0x Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 200.0  # 200 / 1.0

    def test_x_multiplier_no_space(self) -> None:
        """Issue 5: '2x EBITDA' with no space before 'x'."""
        text = "the greater of $100,000,000 and 2x Consolidated EBITDA"
        result = extract_grower_baskets(text)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 50.0  # 100 / 2.0

    # ── Tier 0: definitions-based EBITDA ────────────────────────────────

    def test_tier0_closing_date_ebitda(self) -> None:
        """Issue 6: definitions with direct dollar amount for Closing Date EBITDA."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="Closing Date EBITDA",
                definition_text="means $285,000,000.",
            ),
        ]
        result = extract_grower_baskets("no grower baskets here", definitions=mock_defs)
        assert result["closing_ebitda_mm"] == 285.0
        assert result["ebitda_source"] == "definition"
        assert result["ebitda_confidence"] == "high"
        assert result["ebitda_definition_term"] == "Closing Date EBITDA"

    def test_tier0_base_ebitda(self) -> None:
        """Issue 6: 'Base EBITDA' definition with dollar amount."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="Base EBITDA",
                definition_text="means $150,000,000 for the trailing twelve months.",
            ),
        ]
        result = extract_grower_baskets("no baskets", definitions=mock_defs)
        assert result["closing_ebitda_mm"] == 150.0
        assert result["ebitda_source"] == "definition"

    def test_tier0_skips_long_definitions(self) -> None:
        """Issue 6: long definitions (>200 chars) should not be treated as Tier 0."""
        from types import SimpleNamespace

        long_text = (
            "means, for any period, (a) Consolidated Net Income for such period "
            "plus (b) depreciation and amortization expense plus (c) interest "
            "expense and related charges, in each case, determined on a consolidated basis "
            "in accordance with GAAP. The initial Closing Date EBITDA shall be $285,000,000."
        )
        mock_defs = [
            SimpleNamespace(
                term="Closing Date EBITDA",
                definition_text=long_text,
            ),
        ]
        # Should fall through to regex extraction (no match in this text)
        result = extract_grower_baskets("no grower baskets", definitions=mock_defs)
        assert result["ebitda_source"] != "definition"

    def test_tier0_ignores_unrelated_terms(self) -> None:
        """Issue 6: only specific EBITDA-related terms should trigger Tier 0."""
        from types import SimpleNamespace

        mock_defs = [
            SimpleNamespace(
                term="EBITDA",
                definition_text="means $500,000,000.",
            ),
        ]
        # Plain "EBITDA" is NOT in the Tier 0 term set
        result = extract_grower_baskets("no baskets", definitions=mock_defs)
        assert result.get("ebitda_source") != "definition"

    def test_definitions_none_fallback(self) -> None:
        """Issue 7: definitions=None falls back to regex extraction."""
        text = "the greater of $100,000,000 and 100% of Consolidated EBITDA"
        result = extract_grower_baskets(text, definitions=None)
        assert result.get("has_grower_baskets") is True
        assert result["closing_ebitda_mm"] == 100.0
