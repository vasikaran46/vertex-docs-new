"""Unicode-safe PDF and DOCX writers for Vertex Assistant conversions.

Uses fpdf2 + uharfbuzz for OpenType complex-script shaping (Tamil, Devanagari,
Malayalam, Telugu, Kannada, Bengali) and automatic per-glyph font fallback
across all bundled Noto fonts, so mixed-language documents render without
missing-glyph boxes on both Windows and Linux (Render).
"""

from __future__ import annotations

import io
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi import HTTPException
from fontTools.ttLib import TTFont
from fpdf import FPDF

logger = logging.getLogger(__name__)

FONTS_DIR = Path(__file__).resolve().parent / "fonts"

PRIMARY_FONT_NAME = "NotoSans"
PRIMARY_REGULAR = "NotoSans-Regular.ttf"
PRIMARY_BOLD = "NotoSans-Bold.ttf"

FALLBACK_FONTS: list[tuple[str, str]] = [
    ("NotoTamil", "NotoSansTamil-Regular.ttf"),
    ("NotoDeva", "NotoSansDevanagari-Regular.ttf"),
    ("NotoMlym", "NotoSansMalayalam-Regular.ttf"),
    ("NotoTelu", "NotoSansTelugu-Regular.ttf"),
    ("NotoKnda", "NotoSansKannada-Regular.ttf"),
    ("NotoBeng", "NotoSansBengali-Regular.ttf"),
    ("NotoJP", "NotoSansJP-Regular.otf"),
]

SCRIPT_RANGES: list[tuple[str, int, int, str]] = [
    ("tamil", 0x0B80, 0x0BFF, "Noto Sans Tamil"),
    ("devanagari", 0x0900, 0x097F, "Noto Sans Devanagari"),
    ("bengali", 0x0980, 0x09FF, "Noto Sans Bengali"),
    ("malayalam", 0x0D00, 0x0D7F, "Noto Sans Malayalam"),
    ("telugu", 0x0C00, 0x0C7F, "Noto Sans Telugu"),
    ("kannada", 0x0C80, 0x0CFF, "Noto Sans Kannada"),
]

IGNORED_CONTROL_CODEPOINTS = {0x09, 0x0A, 0x0D, 0x20, 0xA0, 0x200B, 0x200C, 0x200D, 0xFEFF}


def _clean_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Remove ASCII control characters except tab and newline
    return "".join(ch for ch in text if ord(ch) >= 0x20 or ch in "\n\t")


def xml_safe_text(text: str) -> str:
    """Strip XML-incompatible control characters for DOCX/PPTX/XLSX writers."""
    return _clean_text(text)


@lru_cache(maxsize=1)
def _bundled_codepoints() -> set[int]:
    """Return the union of all Unicode codepoints covered by bundled Noto fonts."""
    codepoints: set[int] = set()
    font_files = [PRIMARY_REGULAR, PRIMARY_BOLD, *(fname for _, fname in FALLBACK_FONTS)]
    for fname in font_files:
        fpath = FONTS_DIR / fname
        if not fpath.is_file():
            logger.warning("Bundled font missing: %s", fpath)
            continue
        try:
            with TTFont(str(fpath), fontNumber=0) as tt:
                cmap = tt.getBestCmap()
                if cmap:
                    codepoints.update(cmap.keys())
        except Exception as exc:
            logger.warning("Could not inspect font cmap %s: %s", fpath, exc)
    return codepoints


def validate_renderable_text(text: str) -> None:
    """Verify every printable character has a glyph in the bundled Noto fonts."""
    if not text:
        return
    supported = _bundled_codepoints()
    if not supported:
        raise HTTPException(500, "Bundled Unicode fonts are missing on the server.")
    for ch in text:
        cp = ord(ch)
        if cp in IGNORED_CONTROL_CODEPOINTS or ch.isspace() or 0xFE00 <= cp <= 0xFE0F:
            continue
        if cp not in supported:
            raise HTTPException(
                400,
                f"Document contains an unsupported character '{ch}' (U+{cp:04X}) that cannot be rendered in PDF without missing-glyph boxes.",
            )


def _create_shaped_pdf() -> FPDF:
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(18, 18, 18)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()
    pdf.set_text_shaping(use_shaping_engine=True)

    reg_path = FONTS_DIR / PRIMARY_REGULAR
    bold_path = FONTS_DIR / PRIMARY_BOLD
    if not reg_path.is_file():
        raise HTTPException(500, f"Primary Unicode font not found: {reg_path.name}")

    pdf.add_font(PRIMARY_FONT_NAME, "", str(reg_path))
    if bold_path.is_file():
        pdf.add_font(PRIMARY_FONT_NAME, "B", str(bold_path))
    else:
        pdf.add_font(PRIMARY_FONT_NAME, "B", str(reg_path))

    loaded_fallbacks: list[str] = []
    for name, fname in FALLBACK_FONTS:
        fpath = FONTS_DIR / fname
        if fpath.is_file():
            pdf.add_font(name, "", str(fpath))
            loaded_fallbacks.append(name)

    if loaded_fallbacks:
        pdf.set_fallback_fonts(loaded_fallbacks, exact_match=False)

    pdf.set_font(PRIMARY_FONT_NAME, "", 11)
    return pdf


def _write_wrapped_text(pdf: FPDF, text: str, line_height: float) -> None:
    """Write text with word-wrapping, falling back to character-wrapping for ultra-long tokens."""
    cleaned = _clean_text(text)
    if not cleaned:
        return
    try:
        pdf.multi_cell(0, line_height, cleaned)
    except Exception:
        # Ultra-long unbroken tokens (e.g. URLs) can exceed page width under word wrap
        pdf.multi_cell(0, line_height, cleaned, wrapmode="CHAR")


def render_blocks_to_pdf(blocks: list[dict[str, Any]]) -> bytes:
    """Render structured blocks (heading, paragraph, spacer, table) to a shaped Unicode PDF.

    Block formats:
      - {"type": "heading", "level": 1|2|3|0 (0=title), "text": str}
      - {"type": "paragraph", "text": str}
      - {"type": "spacer", "mm": float}
      - {"type": "table", "rows": list[list[str]]}
    """
    all_text_parts: list[str] = []
    for blk in blocks:
        btype = blk.get("type")
        if btype in {"heading", "paragraph"}:
            all_text_parts.append(str(blk.get("text", "")))
        elif btype == "table":
            for row in blk.get("rows", []):
                all_text_parts.extend(str(c) for c in row)
    validate_renderable_text("".join(all_text_parts))

    pdf = _create_shaped_pdf()

    heading_sizes = {0: (18, 8.0), 1: (15, 7.0), 2: (13, 6.5), 3: (11.5, 6.0)}

    for blk in blocks:
        btype = blk.get("type")
        if btype == "spacer":
            pdf.ln(float(blk.get("mm", 3.0)))
        elif btype == "heading":
            text = _clean_text(str(blk.get("text", "")))
            if not text:
                continue
            level = int(blk.get("level", 1))
            size, lh = heading_sizes.get(level, (12, 6.0))
            pdf.set_font(PRIMARY_FONT_NAME, "B", size)
            _write_wrapped_text(pdf, text, lh)
            pdf.ln(2.5)
            pdf.set_font(PRIMARY_FONT_NAME, "", 11)
        elif btype == "paragraph":
            text = _clean_text(str(blk.get("text", "")))
            if not text:
                pdf.ln(3.5)
                continue
            pdf.set_font(PRIMARY_FONT_NAME, "", 11)
            _write_wrapped_text(pdf, text, 6.0)
            pdf.ln(2.0)
        elif btype == "table":
            rows = blk.get("rows") or []
            if not rows:
                continue
            pdf.set_font(PRIMARY_FONT_NAME, "", 10)
            with pdf.table(
                first_row_as_headings=True,
                borders_layout="ALL",
                cell_fill_color=(245, 245, 248),
                cell_fill_mode="ROWS",
                line_height=5.5,
                padding=2.0,
            ) as table:
                for row in rows:
                    t_row = table.row()
                    for cell in row:
                        t_row.cell(_clean_text(str(cell)))
            pdf.ln(3.0)
            pdf.set_font(PRIMARY_FONT_NAME, "", 11)

    return bytes(pdf.output())


def render_plain_text_to_pdf(text: str) -> bytes:
    """Render plain text preserving paragraphs, blank lines, and line breaks."""
    cleaned = _clean_text(text)
    if not cleaned.strip():
        cleaned = "Empty document"
    validate_renderable_text(cleaned)

    pdf = _create_shaped_pdf()
    pdf.set_font(PRIMARY_FONT_NAME, "", 11)

    paragraphs = re.split(r"\n\s*\n", cleaned)
    for idx, para in enumerate(paragraphs):
        if idx > 0:
            pdf.ln(3.5)
        para_clean = para.strip("\n")
        if para_clean.strip():
            _write_wrapped_text(pdf, para_clean, 6.0)

    return bytes(pdf.output())


def _complex_script_font_for_text(text: str) -> str:
    counts = {name: 0 for name, _, _, _ in SCRIPT_RANGES}
    font_map = {name: font_name for name, _, _, font_name in SCRIPT_RANGES}
    for ch in text:
        cp = ord(ch)
        for name, start, end, _ in SCRIPT_RANGES:
            if start <= cp <= end:
                counts[name] += 1
                break
    best_name, best_count = max(counts.items(), key=lambda item: item[1])
    return font_map[best_name] if best_count > 0 else "Noto Sans Devanagari"


def _set_element_rfonts(rPr, ascii_font: str, east_asia_font: str, cs_font: str) -> None:
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_asia_font)
    rFonts.set(qn("w:cs"), cs_font)


def apply_docx_unicode_fonts(word_doc, sample_text: str = "") -> None:
    """Configure Latin, East Asian, and Complex-Script fonts on DOCX styles and runs."""
    cs_font = _complex_script_font_for_text(sample_text)
    for style_name in ("Normal", "Heading 1", "Heading 2", "Heading 3", "Title"):
        if style_name in word_doc.styles:
            style_el = word_doc.styles[style_name].element
            rPr = style_el.get_or_add_rPr()
            _set_element_rfonts(rPr, "Noto Sans", "Noto Sans JP", cs_font)

    for paragraph in word_doc.paragraphs:
        p_text = paragraph.text
        p_cs = _complex_script_font_for_text(p_text) if p_text else cs_font
        for run in paragraph.runs:
            rPr = run._r.get_or_add_rPr()
            r_cs = _complex_script_font_for_text(run.text) if run.text else p_cs
            _set_element_rfonts(rPr, "Noto Sans", "Noto Sans JP", r_cs)

    for table in word_doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        rPr = run._r.get_or_add_rPr()
                        r_cs = _complex_script_font_for_text(run.text) if run.text else cs_font
                        _set_element_rfonts(rPr, "Noto Sans", "Noto Sans JP", r_cs)
