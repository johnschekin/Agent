"""HTML text extraction and encoding-safe file reading.

Provides robust HTML-to-text conversion with optional character-level inverse
map for span provenance. The inverse map enables resolving any normalized-text
offset back to the raw HTML source.

Two extraction modes:
- ``strip_html`` — simple text extraction (no offset tracking).
- ``normalize_html`` — full normalization with character-level inverse map.

Additional extraction:
- ``extract_paragraph_metadata`` — extracts per-paragraph formatting metadata
  (margins, indentation, bold/underline, nbsp counts) from raw HTML before
  normalization destroys those signals.

Encoding-safe file reading handles EDGAR documents with mixed encodings
(UTF-8 -> CP1252 -> replace fallback).

Ported from vantage_platform/infra/html.py + vantage_platform/infra/io.py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup
from bs4.element import NavigableString

# ---------------------------------------------------------------------------
# Inverse map types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InverseMapEntry:
    """Single entry in an inverse map: normalized offset -> original offset."""

    normalized_start: int
    original_start: int
    length: int

    def __post_init__(self) -> None:
        if self.length < 0:
            raise ValueError(f"length must be non-negative, got {self.length}")


type InverseMap = tuple[InverseMapEntry, ...]


@dataclass(frozen=True, slots=True)
class ParagraphMeta:
    """Metadata extracted from an HTML <p> element before normalization.

    These signals are destroyed when normalize_html() flattens the HTML to
    plain text.  Extracting them beforehand lets downstream parsers (e.g.
    clause_parser) use indentation depth, bold/underline, and nbsp counts
    as structural signals.
    """

    char_offset: int          # Offset in normalized text where this paragraph starts
    margin_left_pt: float     # CSS margin-left converted to points (0 = flush left)
    text_indent_pt: float     # CSS text-indent in points
    is_bold: bool             # Content starts with <b>/<strong>
    is_underlined: bool       # Content wrapped in <u>
    nbsp_count: int           # Number of &nbsp; entities before first text


# ---------------------------------------------------------------------------
# Block-level tags that generate paragraph breaks
# ---------------------------------------------------------------------------

_BLOCK_TAGS: list[str] = [
    "p", "div", "br", "tr", "li",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "table",
]


# ---------------------------------------------------------------------------
# Image-overlay PDF detection
# ---------------------------------------------------------------------------


def _is_image_overlay_pdf(html: str) -> bool:
    """Detect image-overlay PDF format (scanned PDFs uploaded to EDGAR).

    These files have page images (<IMG>) with invisible text overlays in
    ``<FONT size="1" style="font-size:1pt;color:white">`` tags.
    """
    return bool(re.search(
        r'<FONT[^>]*(?:color:\s*white|font-size:\s*1pt)[^>]*>',
        html[:10_000],
        re.IGNORECASE,
    ))


# ---------------------------------------------------------------------------
# HTML text extraction
# ---------------------------------------------------------------------------


def strip_html(
    raw_html: str,
    *,
    preserve_newlines: bool = True,
) -> str:
    """Extract text from HTML with optional paragraph-break preservation.

    Args:
        raw_html: Raw HTML string.
        preserve_newlines: If True (default), insert newlines at block-level
            element boundaries.

    Returns:
        Cleaned text string. Empty string if *raw_html* is empty.
    """
    if not raw_html:
        return ""

    soup = BeautifulSoup(raw_html, "html.parser")

    if preserve_newlines:
        _insert_block_newlines(soup)
        text = soup.get_text(separator=" ")
        text = _collapse_whitespace(text)
    else:
        text = soup.get_text(separator=" ")
        text = re.sub(r"\s+", " ", text)

    text = text.strip()
    # Block-2 Imps 13-15: post-extraction cleanup
    text = strip_zero_width(text)
    text = strip_boilerplate(text)
    text = normalize_quotes(text)
    return text


def normalize_html(
    raw_html: str,
) -> tuple[str, InverseMap]:
    """Convert HTML to structured text with character-level inverse map.

    The inverse map allows resolving any normalized-text offset back to
    the raw HTML source — essential for UI highlighting, source-byte
    provenance, and section boundary anchoring.

    Algorithm:
        1. Parse HTML, handle image-overlay PDF format.
        2. Insert newlines before block-level elements.
        3. Get full text with space separator.
        4. Walk through text, applying whitespace collapse while recording
           which raw-text segments survive into the normalized output.
        5. Build InverseMapEntry runs from the surviving segments.
        6. Adjust for leading whitespace strip().
        7. Merge adjacent runs with contiguous offsets (RLE compression).

    Args:
        raw_html: Raw HTML string.

    Returns:
        Tuple of (normalized_text, inverse_map).
    """
    if not raw_html:
        return ("", ())

    soup = BeautifulSoup(raw_html, "html.parser")

    # Phase 0: Handle image-overlay PDFs
    if _is_image_overlay_pdf(raw_html):
        for font_tag in soup.find_all("font"):
            style = str(font_tag.get("style") or "").lower()
            size = str(font_tag.get("size") or "")
            if "color:white" in style or "font-size:1pt" in style or size == "1":
                for child in list(font_tag.children):
                    if isinstance(child, NavigableString) and "  " in str(child):
                        new_text = re.sub(r"  +", "\n", str(child))
                        child.replace_with(NavigableString(new_text))

    # Phase 1: Insert block-element newlines and extract full text.
    _insert_block_newlines(soup)
    raw_text = soup.get_text(separator=" ")

    # Phase 2: Walk raw_text, apply whitespace collapse, record segments.
    segments: list[tuple[int, int, str]] = []
    i = 0
    while i < len(raw_text):
        if raw_text[i] != "\n" and raw_text[i].isspace():
            j = i
            while j < len(raw_text) and raw_text[j] != "\n" and raw_text[j].isspace():
                j += 1
            segments.append((i, j, " "))
            i = j
        elif raw_text[i] == "\n":
            j = i
            while j < len(raw_text) and raw_text[j] == "\n":
                j += 1
            if j - i >= 3:
                segments.append((i, j, "\n\n"))
            else:
                segments.append((i, j, raw_text[i:j]))
            i = j
        else:
            j = i
            while j < len(raw_text) and not raw_text[j].isspace():
                j += 1
            segments.append((i, j, raw_text[i:j]))
            i = j

    # Phase 3: Build normalized text and InverseMapEntry runs.
    runs: list[InverseMapEntry] = []
    norm_pos = 0
    result_parts: list[str] = []

    for raw_start, raw_end, collapsed in segments:
        if not collapsed:
            continue
        seg_len = len(collapsed)

        if collapsed == raw_text[raw_start:raw_end]:
            runs.append(InverseMapEntry(
                normalized_start=norm_pos,
                original_start=raw_start,
                length=seg_len,
            ))
        else:
            runs.append(InverseMapEntry(
                normalized_start=norm_pos,
                original_start=raw_start,
                length=min(seg_len, 1),
            ))

        result_parts.append(collapsed)
        norm_pos += seg_len

    full_text = "".join(result_parts)
    normalized = full_text.strip()

    # Phase 4: Adjust for leading strip.
    strip_start = len(full_text) - len(full_text.lstrip())

    if strip_start > 0:
        adjusted: list[InverseMapEntry] = []
        for run in runs:
            new_start = run.normalized_start - strip_start
            if new_start + run.length <= 0:
                continue
            if new_start < 0:
                clip = -new_start
                adjusted.append(InverseMapEntry(
                    normalized_start=0,
                    original_start=run.original_start + clip,
                    length=run.length - clip,
                ))
            else:
                adjusted.append(InverseMapEntry(
                    normalized_start=new_start,
                    original_start=run.original_start,
                    length=run.length,
                ))
        runs = adjusted

    # Phase 5: Merge adjacent runs (RLE compression).
    merged: list[InverseMapEntry] = []
    for run in runs:
        if run.length <= 0:
            continue
        if (
            merged
            and merged[-1].normalized_start + merged[-1].length == run.normalized_start
            and merged[-1].original_start + merged[-1].length == run.original_start
        ):
            merged[-1] = InverseMapEntry(
                normalized_start=merged[-1].normalized_start,
                original_start=merged[-1].original_start,
                length=merged[-1].length + run.length,
            )
        else:
            merged.append(run)

    # Block-2 Imps 13-15: post-extraction cleanup.
    # Applied after inverse map construction.  Inverse map offsets may be
    # slightly off for stripped characters — acceptable trade-off since these
    # characters are invisible and don't affect section boundary anchoring.
    normalized = strip_zero_width(normalized)
    normalized = strip_boilerplate(normalized)
    normalized = normalize_quotes(normalized)

    return (normalized, tuple(merged))


# ---------------------------------------------------------------------------
# Paragraph metadata extraction
# ---------------------------------------------------------------------------

# CSS unit to points conversion factors
_CSS_UNIT_TO_PT: dict[str, float] = {
    "pt": 1.0,
    "px": 0.75,     # 1px = 0.75pt (at 96dpi)
    "in": 72.0,
    "cm": 28.3465,   # 1cm = 28.3465pt
    "mm": 2.83465,   # 1mm = 2.83465pt
    "em": 12.0,      # approximate: 1em ≈ 12pt for typical 10-12pt body text
    "pc": 12.0,      # 1 pica = 12pt
}

# Regex to parse a CSS length value like "36pt", "0.5in", "2cm", "5%", etc.
_CSS_LENGTH_RE = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*(pt|px|in|cm|mm|em|pc|%)?\s*$",
    re.IGNORECASE,
)


def _parse_css_length_to_pt(value: str) -> float:
    """Parse a CSS length value and convert it to points.

    Handles: pt, px, in, cm, mm, em, pc. Bare numbers are treated as px.
    Percentages are approximated as ``value * 6.12`` (assuming 8.5in page
    at 72pt/in = 612pt width).
    Returns 0.0 for unparseable values (including ``auto``).
    """
    m = _CSS_LENGTH_RE.match(value.strip())
    if not m:
        return 0.0
    numeric = float(m.group(1))
    unit = (m.group(2) or "px").lower()
    if unit == "%":
        # Approximate: 100% ≈ 612pt (8.5in page width at 72pt/in)
        return numeric * 6.12
    return numeric * _CSS_UNIT_TO_PT.get(unit, 1.0)


def _extract_css_property(style: str, prop: str) -> str:
    """Extract a single CSS property value from an inline style string.

    Returns empty string if property is not found.
    """
    # Match "prop: value" accounting for whitespace, ending at ; or end of string
    pattern = re.compile(
        rf"(?:^|;)\s*{re.escape(prop)}\s*:\s*([^;]+)",
        re.IGNORECASE,
    )
    m = pattern.search(style)
    return m.group(1).strip() if m else ""


# Regex matching a single CSS length token (e.g. "36pt", "0.5in", "0pt")
_CSS_LENGTH_TOKEN_RE = re.compile(
    r"-?\d+(?:\.\d+)?(?:pt|px|in|cm|mm|em|pc|%)",
    re.IGNORECASE,
)


def _extract_margin_left(style: str) -> float:
    """Extract the left margin from a CSS style string, in points.

    Checks ``margin-left`` first.  Falls back to the ``margin`` shorthand
    (which encodes top/right/bottom/left in 1-4 value syntax).

    Returns 0.0 when no margin-left can be determined.
    """
    # 1. Explicit margin-left property (highest priority)
    explicit = _extract_css_property(style, "margin-left")
    if explicit:
        return _parse_css_length_to_pt(explicit)

    # 2. Shorthand margin property
    shorthand = _extract_css_property(style, "margin")
    if not shorthand:
        return 0.0

    # Parse the shorthand values (1-4 tokens)
    tokens = _CSS_LENGTH_TOKEN_RE.findall(shorthand)
    if not tokens:
        return 0.0

    # CSS margin shorthand:
    #   1 value:  all sides
    #   2 values: top-bottom, left-right
    #   3 values: top, left-right, bottom
    #   4 values: top, right, bottom, left
    n = len(tokens)
    if n == 1:
        left_val = tokens[0]
    elif n == 2:
        left_val = tokens[1]  # left-right
    elif n == 3:
        left_val = tokens[1]  # left-right
    else:
        left_val = tokens[3]  # explicit left

    return _parse_css_length_to_pt(left_val)


def _count_leading_nbsp(tag) -> int:
    """Count &nbsp; entities at the start of a <p> tag's content.

    BeautifulSoup converts &nbsp; to U+00A0 (non-breaking space).
    """
    count = 0
    for child in tag.children:
        if isinstance(child, NavigableString):
            text = str(child)
            for ch in text:
                if ch == "\u00a0":
                    count += 1
                elif ch in (" ", "\t", "\r", "\n"):
                    # skip regular whitespace before nbsp
                    continue
                else:
                    return count
            # Entire string was whitespace/nbsp, continue to next child
        else:
            # Non-string element (tag) — check if it might contain nbsp
            inner_text = child.get_text()
            if inner_text.strip():
                return count
            # Empty tag, continue
    return count


def _check_starts_bold(tag) -> bool:
    """Check if the <p> tag's content starts with bold formatting."""
    for child in tag.children:
        if isinstance(child, NavigableString):
            if str(child).strip():
                return False
            # whitespace-only string, keep looking
        else:
            tag_name = getattr(child, "name", "")
            if tag_name in ("b", "strong"):
                return True
            # Check for font-weight:bold in style
            style = str(child.get("style") or "")
            if "font-weight" in style.lower() and "bold" in style.lower():
                return True
            if str(child.get_text()).strip():
                return False
    return False


def _check_underlined(tag) -> bool:
    """Check if the <p> tag's content is wrapped in underline formatting."""
    for child in tag.children:
        if isinstance(child, NavigableString):
            if str(child).strip():
                return False
        else:
            tag_name = getattr(child, "name", "")
            if tag_name == "u":
                return True
            # Check for text-decoration:underline in style
            style = str(child.get("style") or "")
            if "text-decoration" in style.lower() and "underline" in style.lower():
                return True
            if str(child.get_text()).strip():
                return False
    return False


def extract_paragraph_metadata(
    raw_html: str,
    normalized_text: str | None = None,
) -> list[ParagraphMeta]:
    """Extract per-paragraph formatting metadata from raw HTML.

    These signals (margins, bold, underline, nbsp counts) are destroyed
    when ``normalize_html()`` flattens HTML to plain text.  Extracting
    them before normalization lets downstream parsers use them as
    structural signals.

    Args:
        raw_html: Raw HTML string (before normalization).
        normalized_text: The output of ``normalize_html()`` for this
            same HTML.  When provided, ``char_offset`` values are
            mapped to positions in this normalized text.  When ``None``,
            ``char_offset`` values are set to -1.

    Returns:
        List of ``ParagraphMeta``, one per ``<p>`` element, in document
        order.
    """
    if not raw_html:
        return []

    soup = BeautifulSoup(raw_html, "html.parser")
    p_tags = soup.find_all("p")
    if not p_tags:
        return []

    # Collect raw metadata from each <p> tag
    raw_entries: list[dict] = []
    for p_tag in p_tags:
        # Extract style properties
        style = str(p_tag.get("style") or "")
        margin_left = _extract_margin_left(style)
        text_indent = _parse_css_length_to_pt(
            _extract_css_property(style, "text-indent"),
        )

        # Check formatting
        is_bold = _check_starts_bold(p_tag)
        is_underlined = _check_underlined(p_tag)
        nbsp_count = _count_leading_nbsp(p_tag)

        # Extract the paragraph's text content for offset mapping
        para_text = p_tag.get_text()

        raw_entries.append({
            "margin_left_pt": margin_left,
            "text_indent_pt": text_indent,
            "is_bold": is_bold,
            "is_underlined": is_underlined,
            "nbsp_count": nbsp_count,
            "para_text": para_text,
        })

    # Map char_offsets to normalized text positions via sequential scan.
    #
    # Strategy: scan forward through the normalized text looking for each
    # paragraph's text content in order.  EDGAR documents repeat text in
    # headers/TOC, so we use a two-pass approach:
    #   Pass 1: scan forward with a limited window to avoid jumping ahead
    #           when a duplicate match is far away.
    #   Pass 2: for unmatched paragraphs, try again from position 0 with
    #           the constraint that the match must be after the previous
    #           matched paragraph and before the next matched paragraph.
    #
    # IMPORTANT: normalize_html() applies post-processing (smart quotes,
    # zero-width stripping, boilerplate removal) that changes the text.
    # We must apply normalize_quotes() + strip_zero_width() to search
    # snippets so they match the normalized output.
    results: list[ParagraphMeta] = []
    norm_len = len(normalized_text) if normalized_text else 0

    if normalized_text is not None and norm_len > 0:
        def _make_search_key(raw_para_text: str) -> str:
            """Build a whitespace-normalized search key from paragraph text.

            normalize_html() applies whitespace collapse, smart quotes,
            and zero-width stripping.  To match against its output we:
            1. Strip zero-width characters.
            2. Convert straight quotes to smart quotes.
            3. Collapse all whitespace (including newlines) to single
               spaces — this handles the mismatch between per-element
               get_text() and document-level normalize_html() whitespace.
            """
            s = raw_para_text.strip()
            if not s:
                return ""
            s = strip_zero_width(s)
            s = normalize_quotes(s)
            # Collapse all whitespace to single space (normalize_html
            # inserts block-level newlines that get_text() on a single
            # <p> doesn't see).
            s = re.sub(r"\s+", " ", s)
            return s

        def _find_key_in_text(
            key: str,
            text: str,
            start: int,
            end: int,
        ) -> int:
            """Find *key* in *text[start:end]* with whitespace flexibility.

            First tries exact match.  Falls back to a word-boundary
            search that tolerates whitespace differences.
            """
            if not key:
                return -1

            # Try direct match first (fastest path)
            snippet = key[:60]
            idx = text.find(snippet, start, end)
            if idx >= 0:
                return idx

            # Fallback: split key into first few words and build a
            # flexible regex that matches them separated by any
            # whitespace.
            words = key.split()[:6]  # first 6 words
            words = [w for w in words if len(w) >= 2]  # skip tiny words
            if not words:
                return -1

            pattern = r"\s+".join(re.escape(w) for w in words)
            m = re.search(pattern, text[start:end])
            if m:
                return start + m.start()

            # Last resort: try just first 2 significant words
            if len(words) >= 2:
                pattern2 = r"\s+".join(re.escape(w) for w in words[:2])
                m2 = re.search(pattern2, text[start:end])
                if m2:
                    return start + m2.start()

            return -1

        # Pass 1: sequential forward scan
        scan_pos = 0
        # Max chars to search ahead before giving up on this paragraph.
        # This prevents a wrong duplicate match from throwing off the
        # entire scan.  Average paragraph is ~200 chars of normalized
        # text, so 10000 chars is ~50 paragraphs lookahead.  Larger
        # windows improve match rate but risk false positives from
        # duplicate text appearing later in the document.
        MAX_LOOKAHEAD = 10000

        offsets: list[int] = []
        for entry in raw_entries:
            para_text: str = entry["para_text"]
            key = _make_search_key(para_text)
            char_offset = -1

            if key:
                search_end = min(scan_pos + MAX_LOOKAHEAD, norm_len)
                idx = _find_key_in_text(
                    key, normalized_text, scan_pos, search_end,
                )
                if idx >= 0:
                    char_offset = idx
                    scan_pos = idx + 1

            offsets.append(char_offset)

        # Pass 2: fill gaps using bracketed search.  For each unmatched
        # paragraph, search between the previous matched offset and the
        # next matched offset.
        for i, offset in enumerate(offsets):
            if offset >= 0:
                continue

            para_text = raw_entries[i]["para_text"]
            key = _make_search_key(para_text)
            if not key:
                continue

            # Find bracket: previous matched offset and next matched offset
            lower = 0
            for j in range(i - 1, -1, -1):
                if offsets[j] >= 0:
                    lower = offsets[j] + 1
                    break

            upper = norm_len
            for j in range(i + 1, len(offsets)):
                if offsets[j] >= 0:
                    upper = offsets[j]
                    break

            if lower >= upper:
                continue

            idx = _find_key_in_text(key, normalized_text, lower, upper)
            if idx >= 0:
                offsets[i] = idx

        for i, entry in enumerate(raw_entries):
            results.append(ParagraphMeta(
                char_offset=offsets[i],
                margin_left_pt=entry["margin_left_pt"],
                text_indent_pt=entry["text_indent_pt"],
                is_bold=entry["is_bold"],
                is_underlined=entry["is_underlined"],
                nbsp_count=entry["nbsp_count"],
            ))
    else:
        for entry in raw_entries:
            results.append(ParagraphMeta(
                char_offset=-1,
                margin_left_pt=entry["margin_left_pt"],
                text_indent_pt=entry["text_indent_pt"],
                is_bold=entry["is_bold"],
                is_underlined=entry["is_underlined"],
                nbsp_count=entry["nbsp_count"],
            ))

    return results


# ---------------------------------------------------------------------------
# Encoding-safe file reading
# ---------------------------------------------------------------------------


def read_file(fpath: Path, *, min_size: int = 0) -> str:
    """Read a text file with encoding fallback: UTF-8 -> CP1252 -> replace.

    CP1252 fallback handles law-firm Word docs with smart quotes (0x93/0x94).

    Args:
        fpath: Path to the file.
        min_size: Minimum file size in bytes. Returns empty string if smaller.

    Returns:
        File contents as a string. Empty string on failure or below min_size.
    """
    try:
        if min_size > 0 and fpath.stat().st_size < min_size:
            return ""
        try:
            return fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            try:
                return fpath.read_text(encoding="cp1252")
            except UnicodeDecodeError:
                with open(fpath, errors="replace") as f:
                    return f.read()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _insert_block_newlines(soup: BeautifulSoup) -> None:
    """Insert newline characters before block-level HTML elements."""
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")


def _collapse_whitespace(text: str) -> str:
    """Collapse horizontal whitespace (preserving newlines) and limit blanks."""
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


# ---------------------------------------------------------------------------
# Block-2 Imp 14: Zero-width character stripping
# ---------------------------------------------------------------------------

# U+200B (ZWSP), U+200C (ZWNJ), U+FEFF (BOM) — invisible characters from
# HTML/Word conversions that silently break regex matching.
_ZERO_WIDTH_RE = re.compile("[\u200b\u200c\ufeff]")


def strip_zero_width(text: str) -> str:
    """Remove zero-width Unicode characters that break regex matching."""
    return _ZERO_WIDTH_RE.sub("", text)


# ---------------------------------------------------------------------------
# Block-2 Imp 13: Straight→smart quote normalization
# ---------------------------------------------------------------------------


def normalize_quotes(text: str) -> str:
    """Convert straight double quotes to smart quotes (U+201C / U+201D).

    Credit agreements use quotes exclusively for defined terms.  Normalizing
    straight quotes to smart quotes makes the definition extractor more
    reliable when EDGAR filings mix quoting styles.

    Handles paragraph-spanning definitions by not resetting quote state at
    line breaks unless the next content line starts a new quoted term.
    """
    result: list[str] = []
    open_quote = False

    for i, c in enumerate(text):
        if c == '"':
            if not open_quote:
                result.append("\u201c")  # Left smart quote
                open_quote = True
            else:
                result.append("\u201d")  # Right smart quote
                open_quote = False
        else:
            if c == "\n" and open_quote:
                rest = text[i + 1:i + 200]
                next_content = rest.lstrip("\n ")
                if not next_content or next_content[0] == '"':
                    open_quote = False
            result.append(c)

    return "".join(result)


# ---------------------------------------------------------------------------
# Block-2 Imp 15: EDGAR boilerplate removal
# ---------------------------------------------------------------------------

_BOILERPLATE_PATTERNS: list[re.Pattern[str]] = [
    # Timestamps: "1/16/26, 1:44 PM"
    re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4},\s+\d{1,2}:\d{2}\s+[AP]M\s*$", re.MULTILINE),
    # SEC EDGAR URLs
    re.compile(r"^https?://www\.sec\.gov/Archives/.*$", re.MULTILINE),
    # Page markers: "Page 1 of 252"
    re.compile(r"^Page\s+\d+\s+of\s+\d+\s*$", re.MULTILINE),
    # Exhibit headers: "EX-10.1" standalone
    re.compile(r"^EX-\d+\.\d+\s*$", re.MULTILINE),
    # Exhibit header with filename: "EX-10.1 2 exh101.htm EX-10.1"
    re.compile(r"^EX-\d+\.\d+\s+\d+\s+\S+\.htm\s+EX-\d+", re.MULTILINE),
    # "Exhibit 10.1" standalone
    re.compile(r"^Exhibit\s+\d+\.\d+\s*$", re.MULTILINE),
]


def strip_boilerplate(text: str) -> str:
    """Remove EDGAR boilerplate lines (timestamps, SEC URLs, page markers)."""
    for pattern in _BOILERPLATE_PATTERNS:
        text = pattern.sub("", text)
    return text
