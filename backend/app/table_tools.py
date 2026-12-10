"""Exact calculations over tables extracted from documents (XLSX/CSV/PDF/DOCX/PPTX).

Small local models are unreliable at arithmetic, so when a question asks for a
total / average / maximum / comparison, Vertex Docs computes the numbers here
from the real extracted cells and gives them to the model as verified facts.
"""

from __future__ import annotations

import re
from typing import Any

_CALC_WORDS = (
    "total", "sum", "add up", "average", "avg", "mean", "maximum", "max", "highest", "largest", "most", "top",
    "minimum", "min", "lowest", "smallest", "least", "count", "how many", "number of", "compare", "comparison",
    "difference", "more than", "less than", "greater", "percentage", "percent", "ratio", "calculate", "statistics",
    # Tamil / Hindi / Tanglish cues
    "மொத்த", "சராசரி", "அதிக", "குறைந்த", "எத்தனை", "ஒப்பிடு", "कुल", "औसत", "सबसे", "अधिकतम", "न्यूनतम", "कितने",
    "तुलना", "evlo", "evvalavu", "mothama", "motham", "athigam", "kammi",
)
_NUM = re.compile(r"^[\s(]*[-+]?(?:₹|rs\.?|inr|\$|€|£)?\s*[-+]?\d[\d,]*(?:\.\d+)?\s*%?\s*(?:cr|crore|lakh|k|m)?[\s)]*$", re.I)


def wants_calculation(question: str) -> bool:
    q = (question or "").lower()
    return any(word in q for word in _CALC_WORDS)


def parse_number(value: str) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or not _NUM.match(text):
        return None
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"(?i)₹|rs\.?|inr|\$|€|£|,|%|\(|\)|\s", "", text)
    mult = 1.0
    for suffix, factor in (("crore", 1e7), ("cr", 1e7), ("lakh", 1e5), ("k", 1e3), ("m", 1e6)):
        if cleaned.lower().endswith(suffix):
            cleaned, mult = cleaned[: -len(suffix)], factor
            break
    try:
        number = float(cleaned) * mult
    except ValueError:
        return None
    return -number if negative else number


def _fmt(x: float) -> str:
    if abs(x - round(x)) < 1e-9:
        return f"{int(round(x)):,}"
    return f"{x:,.2f}"


def _numeric_columns(table: dict[str, Any]) -> list[int]:
    cols = []
    for ci, _ in enumerate(table["headers"]):
        values = [row[ci] for row in table["rows"] if ci < len(row) and row[ci].strip()]
        if not values:
            continue
        numeric = sum(1 for v in values if parse_number(v) is not None)
        if numeric >= max(1, 0.6 * len(values)):
            cols.append(ci)
    return cols


def _label_column(table: dict[str, Any], numeric: list[int]) -> int | None:
    for ci in range(len(table["headers"])):
        if ci not in numeric:
            return ci
    return None


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w\u0900-\u0DFF]{3,}", (text or "").lower())}


def _relevance(question: str, table: dict[str, Any]) -> int:
    q = question.lower()
    qwords = _words(q)
    score = sum(2 for h in table["headers"] if _words(h) & qwords)
    score += 1 if _words(table.get("label", "")) & qwords else 0
    for row in table["rows"][:500]:
        score += sum(1 for c in row if c and len(c) > 2 and c.lower() in q)
    return score


def compute_table_facts(question: str, sources: list[tuple[str, dict[str, Any]]], max_tables: int = 4) -> str:
    """Return a block of exact facts for the most relevant tables, or '' when not applicable.

    ``sources`` is a list of (filename, table) pairs.
    """
    if not sources or not wants_calculation(question):
        return ""
    scored = sorted(((_relevance(question, t), f, t) for f, t in sources), key=lambda x: x[0], reverse=True)
    ranked = [(f, t) for score, f, t in scored if score > 0][:max_tables]
    if not ranked and len(sources) <= 2:  # e.g. a single spreadsheet and a generic "what is the total?"
        ranked = [(f, t) for _, f, t in scored]
    q = question.lower()
    lines: list[str] = []
    for filename, table in ranked:
        numeric = _numeric_columns(table)
        if not numeric:
            continue
        label_ci = _label_column(table, numeric)
        lines.append(f"Table {table['label']} in {filename} ({len(table['rows'])} data rows):")
        for ci in numeric:
            header = table["headers"][ci]
            pairs = [(parse_number(row[ci]), row[label_ci] if label_ci is not None else f"row {i + 1}")
                     for i, row in enumerate(table["rows"]) if ci < len(row)]
            pairs = [(v, lbl) for v, lbl in pairs if v is not None]
            if not pairs:
                continue
            values = [v for v, _ in pairs]
            hi = max(pairs, key=lambda p: p[0])
            lo = min(pairs, key=lambda p: p[0])
            lines.append(
                f"  - column '{header}': count={len(values)}, total={_fmt(sum(values))}, average={_fmt(sum(values) / len(values))}, "
                f"maximum={_fmt(hi[0])} ({hi[1]}), minimum={_fmt(lo[0])} ({lo[1]})"
            )
        # Group / filter by category values that the question mentions.
        for gi, gheader in enumerate(table["headers"]):
            if gi in numeric:
                continue
            groups: dict[str, list[list[str]]] = {}
            for row in table["rows"]:
                if gi < len(row) and row[gi]:
                    groups.setdefault(row[gi], []).append(row)
            if not (1 < len(groups) <= 50):
                continue
            mentioned = [g for g in groups if len(g) > 1 and g.lower() in q]
            group_by = any(w in q for w in ("each", "per ", "by ", "every", "group", "wise", "ஒவ்வொரு", "प्रत्येक"))
            targets = mentioned or (list(groups) if group_by and len(groups) < len(table["rows"]) else [])
            for g in targets[:20]:
                rows = groups[g]
                parts = []
                for ci in numeric:
                    vals = [parse_number(r[ci]) for r in rows if ci < len(r)]
                    vals = [v for v in vals if v is not None]
                    if vals:
                        parts.append(f"{table['headers'][ci]} total={_fmt(sum(vals))}, average={_fmt(sum(vals) / len(vals))}")
                if parts:
                    lines.append(f"  - where {gheader} = {g} ({len(rows)} rows): " + "; ".join(parts))
    if not lines:
        return ""
    return (
        "COMPUTED TABLE FACTS (exact values calculated by Vertex Docs from the extracted table cells; "
        "use these numbers instead of doing arithmetic yourself):\n" + "\n".join(lines)
    )
