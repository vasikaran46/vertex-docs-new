import base64
import hashlib
import io
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from docx import Document as WordDocument
from fastapi import HTTPException
from openpyxl import load_workbook
from PIL import Image, UnidentifiedImageError
from pptx import Presentation as PowerPointPresentation
import pymupdf

from ..ocr import image_text_with_ocr, ocr_image, pdf_text_with_ocr

logger = logging.getLogger(__name__)

STORAGE_ENV = os.getenv("STORAGE_DIR", "").strip()
STORE_BASE = Path(STORAGE_ENV).resolve() if STORAGE_ENV else Path(__file__).resolve().parents[2] / "storage"
STORE_DIR = STORE_BASE / "chatbot_attachments"
STORE_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = STORE_DIR / "attachments_metadata.json"

MAX_FILE_BYTES = 50 * 1024 * 1024
CONTEXT_BUDGET_CHARS = 18000
CHUNK_SIZE = 2500

SUPPORTED_DOC_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".csv", ".pptx", ".xlsx", ".xlsm"}
SUPPORTED_IMG_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_EXTENSIONS = SUPPORTED_DOC_EXTENSIONS | SUPPORTED_IMG_EXTENSIONS


_META_LOCK = threading.RLock()
MAX_TABLE_ROWS = 5000
OCR_MAX_PAGES = int(os.getenv("OCR_MAX_PAGES", "60"))
MIN_PAGE_TEXT_CHARS = 25


def _load_meta_db() -> dict[str, dict[str, Any]]:
    with _META_LOCK:
        if not META_FILE.exists():
            return {}
        try:
            with META_FILE.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning("Could not read attachment metadata: %s", e)
            return {}


def _save_meta_db(data: dict[str, dict[str, Any]]) -> None:
    with _META_LOCK:
        try:
            temp_file = META_FILE.with_suffix(".tmp")
            with temp_file.open("w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, default=str, ensure_ascii=False)
            temp_file.replace(META_FILE)
        except Exception as e:
            logger.error("Could not write attachment metadata: %s", e)


def update_attachment(attachment_id: str, **fields: Any) -> None:
    with _META_LOCK:
        db = _load_meta_db()
        if attachment_id in db:
            db[attachment_id].update(fields)
            _save_meta_db(db)


# --------------------------------------------------------------------------- structured extraction
def _clean(text: str) -> str:
    text = (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)  # de-hyphenate line breaks
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def _make_table(label: str, page: int | None, rows: list[list[Any]]) -> dict[str, Any] | None:
    rows = [[_cell(c) for c in row] for row in rows]
    rows = [r for r in rows if any(r)]
    if len(rows) < 2:
        return None
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    headers = [h or f"Column {i + 1}" for i, h in enumerate(rows[0])]
    return {"label": label, "page": page, "headers": headers, "rows": rows[1 : MAX_TABLE_ROWS + 1], "total_rows": len(rows) - 1}


def table_to_markdown(table: dict[str, Any], max_rows: int = 60) -> str:
    headers = table["headers"]
    lines = [f"Table: {table['label']}", "| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in table["rows"][:max_rows]:
        lines.append("| " + " | ".join(c.replace("|", "/") for c in row) + " |")
    if table.get("total_rows", 0) > max_rows:
        lines.append(f"(showing {max_rows} of {table['total_rows']} rows)")
    return "\n".join(lines)


def table_row_lines(table: dict[str, Any]) -> list[str]:
    """One self-describing line per row (header=value pairs) so any chunk keeps column meaning."""
    out = []
    for i, row in enumerate(table["rows"], start=1):
        pairs = [f"{h}: {v}" for h, v in zip(table["headers"], row) if v]
        if pairs:
            out.append(f"Row {i} — " + "; ".join(pairs))
    return out


def _ocr_page_image(page: "pymupdf.Page", language_code: str | None) -> str:
    scale = 300 / 72
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return ocr_image(pixmap.tobytes("png"), media_type="image/png", language_code=language_code)


def extract_pdf_structured(content: bytes, language_code: str | None = None) -> dict[str, Any]:
    try:
        doc = pymupdf.open(stream=content, filetype="pdf")
    except Exception as e:
        raise HTTPException(400, f"Could not read PDF file: {e}") from e
    if doc.needs_pass:
        doc.close()
        raise HTTPException(400, "Password-protected PDFs cannot be read. Please unlock the file or remove the password before attaching.")
    segments: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    ocr_pages: list[int] = []
    scanned_pages: list[int] = []  # pages without a text layer (OCR attempted or not)
    warnings: list[str] = []
    ocr_error: str | None = None
    try:
        for page_no, page in enumerate(doc, start=1):
            text = page.get_text("text").strip()
            page_tables: list[str] = []
            try:
                found = page.find_tables()
                for t_index, t in enumerate(found.tables, start=1):
                    table = _make_table(f"Page {page_no} table {t_index}", page_no, t.extract())
                    if table:
                        tables.append(table)
                        page_tables.append(table_to_markdown(table))
            except Exception as error:  # table detection is best effort
                logger.debug("Table detection failed on page %s: %s", page_no, error)
            if len(text) < MIN_PAGE_TEXT_CHARS and not page_tables:
                scanned_pages.append(page_no)
                if len(ocr_pages) >= OCR_MAX_PAGES:
                    warnings.append(f"OCR limited to the first {OCR_MAX_PAGES} scanned pages.")
                elif ocr_error is None:
                    try:
                        text = _ocr_page_image(page, language_code).strip()
                        ocr_pages.append(page_no)
                    except HTTPException as error:
                        ocr_error = str(error.detail)
                    except Exception as error:
                        ocr_error = f"OCR failed: {error}"
            body = _clean(text)
            if page_tables:
                body = (body + "\n\n" if body else "") + "\n\n".join(page_tables)
            if body:
                segments.append({"page": page_no, "label": f"Page {page_no}", "text": body})
        page_count = doc.page_count
    finally:
        doc.close()
    if ocr_error:
        warnings.append(ocr_error)
    return {"segments": segments, "tables": tables, "page_count": page_count, "ocr_pages": ocr_pages,
            "scanned_pages": scanned_pages, "warnings": warnings}


def extract_docx_structured(content: bytes) -> dict[str, Any]:
    try:
        doc = WordDocument(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Could not read DOCX file: {e}") from e
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph as DocxParagraph

    parts: list[str] = []
    tables: list[dict[str, Any]] = []
    t_count = 0
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = DocxParagraph(child, doc)
            text = para.text.strip()
            if not text:
                continue
            style = (para.style.name if para.style is not None else "") or ""
            if style.lower().startswith("heading"):
                level = re.findall(r"\d+", style)
                parts.append("#" * min(int(level[0]) if level else 1, 6) + " " + text)
            elif style.lower().startswith("title"):
                parts.append("# " + text)
            elif "list" in style.lower():
                parts.append("- " + text)
            else:
                parts.append(text)
        elif tag == "tbl":
            t_count += 1
            tbl = DocxTable(child, doc)
            rows = [[cell.text for cell in row.cells] for row in tbl.rows]
            table = _make_table(f"Table {t_count}", None, rows)
            if table:
                tables.append(table)
                parts.append(table_to_markdown(table))
    text = _clean("\n\n".join(parts))
    segments = [{"page": None, "label": "Document", "text": text}] if text else []
    return {"segments": segments, "tables": tables, "page_count": None, "ocr_pages": [], "warnings": []}


def extract_pptx_structured(content: bytes) -> dict[str, Any]:
    try:
        prs = PowerPointPresentation(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Could not read PowerPoint presentation: {e}") from e
    segments: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    for index, slide in enumerate(prs.slides, start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                table = _make_table(f"Slide {index} table", index, rows)
                if table:
                    tables.append(table)
                    lines.append(table_to_markdown(table))
            elif shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    if p.text.strip():
                        lines.append(p.text.strip())
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                lines.append(f"Speaker notes: {notes}")
        text = _clean("\n".join(lines))
        if text:
            segments.append({"page": index, "label": f"Slide {index}", "text": text})
    return {"segments": segments, "tables": tables, "page_count": len(prs.slides), "ocr_pages": [], "warnings": []}


def extract_xlsx_structured(content: bytes) -> dict[str, Any]:
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except Exception as e:
        raise HTTPException(400, f"Could not read Excel spreadsheet: {e}") from e
    segments: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    try:
        for sheet_no, sheet in enumerate(wb.worksheets, start=1):
            rows = [list(r) for r in sheet.iter_rows(values_only=True)]
            # Header = first row that has at least two non-empty cells.
            start = next((i for i, r in enumerate(rows) if sum(1 for c in r if c not in (None, "")) >= 2), None)
            if start is None:
                continue
            table = _make_table(f"Sheet '{sheet.title}'", sheet_no, rows[start:])
            if not table:
                continue
            tables.append(table)
            text = f"Spreadsheet sheet '{sheet.title}' with columns: {', '.join(table['headers'])} ({table['total_rows']} rows).\n" + "\n".join(table_row_lines(table))
            segments.append({"page": sheet_no, "label": f"Sheet {sheet.title}", "text": text, "kind": "table"})
    finally:
        wb.close()
    return {"segments": segments, "tables": tables, "page_count": len(segments), "ocr_pages": [], "warnings": []}


def extract_csv_structured(content: bytes) -> dict[str, Any]:
    import csv

    text = extract_plain_text(content)
    rows = list(csv.reader(io.StringIO(text)))
    table = _make_table("CSV", 1, rows)
    if not table:
        return {"segments": [{"page": None, "label": "Document", "text": _clean(text)}] if text.strip() else [], "tables": [], "page_count": None, "ocr_pages": [], "warnings": []}
    seg_text = f"CSV table with columns: {', '.join(table['headers'])} ({table['total_rows']} rows).\n" + "\n".join(table_row_lines(table))
    return {"segments": [{"page": 1, "label": "Table", "text": seg_text, "kind": "table"}], "tables": [table], "page_count": 1, "ocr_pages": [], "warnings": []}


def segments_to_text(segments: list[dict[str, Any]]) -> str:
    out = []
    for seg in segments:
        out.append(f"--- {seg['label']} ---\n{seg['text']}" if seg.get("page") else seg["text"])
    return "\n\n".join(out).strip()


# Backwards-compatible flat-text helpers (used by tools and older routes).
def extract_docx_text(content: bytes) -> str:
    return segments_to_text(extract_docx_structured(content)["segments"])


def extract_pdf_text(content: bytes) -> tuple[str, bool]:
    """Returns (extracted_text, is_scanned)"""
    result = extract_pdf_structured(content)
    text = segments_to_text(result["segments"])
    if text:
        return text, bool(result["ocr_pages"])
    return (
        "OCR not available: this PDF appears to be a scanned image or contains no selectable text. Please upload a document with readable text or convert it first.",
        True,
    )


def extract_pptx_text(content: bytes) -> str:
    return segments_to_text(extract_pptx_structured(content)["segments"])


def extract_xlsx_text(content: bytes) -> str:
    return segments_to_text(extract_xlsx_structured(content)["segments"])


def extract_plain_text(content: bytes) -> str:
    for encoding in ("utf-8", "utf-8-sig", "utf-16"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("cp1252", errors="replace")


def extract_image_payload(content: bytes, ext: str) -> str:
    try:
        with Image.open(io.BytesIO(content)) as img:
            img.verify()
        return base64.b64encode(content).decode("ascii")
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise HTTPException(400, "Attach a valid PNG, JPEG, or WebP image.") from e


def extract_structured(filename: str, content: bytes, language_code: str | None = None) -> dict[str, Any]:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return extract_pdf_structured(content, language_code)
    if ext == ".docx":
        return extract_docx_structured(content)
    if ext in {".pptx"}:
        return extract_pptx_structured(content)
    if ext in {".xlsx", ".xlsm"}:
        return extract_xlsx_structured(content)
    if ext == ".csv":
        return extract_csv_structured(content)
    if ext in {".txt", ".md"}:
        text = _clean(extract_plain_text(content))
        return {"segments": [{"page": None, "label": "Document", "text": text}] if text else [], "tables": [], "page_count": None, "ocr_pages": [], "warnings": []}
    if ext in SUPPORTED_IMG_EXTENSIONS:
        extract_image_payload(content, ext)
        try:
            text = _clean(image_text_with_ocr(content, language_code))
            return {"segments": [{"page": 1, "label": "Image", "text": text}] if text else [], "tables": [], "page_count": 1, "ocr_pages": [1], "warnings": []}
        except HTTPException as error:
            return {"segments": [], "tables": [], "page_count": 1, "ocr_pages": [], "warnings": [str(error.detail)]}
    if ext in {".ppt", ".xls"}:
        raise HTTPException(415, f"Legacy {ext} files are not supported offline. Save the file as {ext}x and upload again.")
    raise HTTPException(415, f"Unsupported file type '{ext}'.")


def _public_record(record: dict[str, Any], duplicate: bool = False) -> dict[str, Any]:
    text = record.get("extracted_text", "")
    return {
        "id": record["id"],
        "filename": record["filename"],
        "size": record["size"],
        "extension": record["extension"],
        "content_type": record["content_type"],
        "is_image": record.get("is_image", False),
        "is_scanned": record.get("is_scanned", False),
        "text_preview": (text[:300] + "...") if text else (record.get("error") or ""),
        "char_count": len(text),
        "page_count": record.get("page_count"),
        "table_count": len(record.get("tables") or []),
        "ocr_pages": record.get("ocr_pages", []),
        "status": record.get("status", "ready"),
        "chunk_count": record.get("chunk_count", 0),
        "warnings": record.get("warnings", []),
        "error": record.get("error"),
        "duplicate": duplicate,
        "created_at": record.get("created_at"),
    }


def ingest_attachment(
    filename: str,
    content: bytes,
    content_type: str,
    owner_id: int,
    conversation_id: int | None = None,
    language_code: str | None = None,
) -> dict[str, Any]:
    """Store and extract an attachment. Indexing (embeddings) is done by rag_service.index_attachment."""
    if len(content) == 0:
        raise HTTPException(400, "The attached file is empty (0 bytes). Please upload a valid document.")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "Files must be 50 MB or smaller.")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed_list = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise HTTPException(415, f"Unsupported file type '{ext}'. Supported: {allowed_list}")
    if ext in SUPPORTED_IMG_EXTENSIONS and len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Images must be 15 MB or smaller.")

    digest = hashlib.sha256(content).hexdigest()
    with _META_LOCK:
        db = _load_meta_db()
        for existing in db.values():
            if existing.get("owner_id") == owner_id and existing.get("sha256") == digest and existing.get("status") != "failed":
                path = STORE_DIR / f"{existing['id']}_{existing['filename']}"
                if path.is_file():
                    if conversation_id is not None:
                        ids = set(existing.get("session_ids") or [])
                        ids.add(conversation_id)
                        existing["session_ids"] = sorted(ids)
                        existing["conversation_id"] = conversation_id
                        _save_meta_db(db)
                    return _public_record(existing, duplicate=True)

    attachment_id = uuid.uuid4().hex
    safe_filename = re.sub(r"[^\w.\- ]", "_", Path(filename).name) or f"attachment{ext}"
    stored_path = STORE_DIR / f"{attachment_id}_{safe_filename}"
    stored_path.write_bytes(content)

    record: dict[str, Any] = {
        "id": attachment_id,
        "owner_id": owner_id,
        "conversation_id": conversation_id,
        "session_ids": [conversation_id] if conversation_id is not None else [],
        "filename": safe_filename,
        "extension": ext,
        "content_type": content_type or "application/octet-stream",
        "size": len(content),
        "sha256": digest,
        "is_image": ext in SUPPORTED_IMG_EXTENSIONS,
        "has_image_data": ext in SUPPORTED_IMG_EXTENSIONS,
        "created_at": datetime.utcnow().isoformat(),
        "status": "processing",
    }
    try:
        result = extract_structured(safe_filename, content, language_code)
    except HTTPException:
        stored_path.unlink(missing_ok=True)
        raise
    except Exception as error:
        stored_path.unlink(missing_ok=True)
        logger.exception("Extraction failed for %s", safe_filename)
        raise HTTPException(422, f"Could not read {safe_filename}: {error}") from error

    segments = result["segments"]
    record.update(
        segments=segments,
        tables=result["tables"],
        page_count=result["page_count"],
        ocr_pages=result["ocr_pages"],
        warnings=result["warnings"],
        is_scanned=record["extension"] == ".pdf" and bool(result.get("scanned_pages") or result["ocr_pages"]),
        extracted_text=segments_to_text(segments),
    )
    if not segments:
        record["status"] = "empty"
        record["error"] = (
            ("OCR not available: this PDF appears to be a scanned image and no text could be recognised."
             if record["is_scanned"] else "No readable text was found in this file.")
            + (" " + result["warnings"][0] if result["warnings"] else "")
        )
    else:
        record["status"] = "extracted"

    with _META_LOCK:
        db = _load_meta_db()
        db[attachment_id] = record
        _save_meta_db(db)
    return _public_record(record)


def delete_attachment(attachment_id: str, owner_id: int) -> dict[str, Any]:
    with _META_LOCK:
        db = _load_meta_db()
        record = db.get(attachment_id)
        if not record or record.get("owner_id") != owner_id:
            raise HTTPException(404, "Attachment not found.")
        (STORE_DIR / f"{attachment_id}_{record['filename']}").unlink(missing_ok=True)
        del db[attachment_id]
        _save_meta_db(db)
    return record


def unlink_attachment_from_session(attachment_id: str, session_id: int, owner_id: int) -> None:
    with _META_LOCK:
        db = _load_meta_db()
        record = db.get(attachment_id)
        if not record or record.get("owner_id") != owner_id:
            raise HTTPException(404, "Attachment not found.")
        record["session_ids"] = [s for s in (record.get("session_ids") or []) if s != session_id]
        if record.get("conversation_id") == session_id:
            record["conversation_id"] = record["session_ids"][-1] if record["session_ids"] else None
        _save_meta_db(db)


def public_attachment(record: dict[str, Any]) -> dict[str, Any]:
    return _public_record(record)


def get_attachment(attachment_id: str, owner_id: int) -> dict[str, Any]:
    db = _load_meta_db()
    record = db.get(attachment_id)
    if not record or record.get("owner_id") != owner_id:
        raise HTTPException(404, "Attachment not found.")
    return record


def get_attachment_bytes(attachment_id: str, owner_id: int) -> tuple[bytes, str]:
    record = get_attachment(attachment_id, owner_id)
    path = STORE_DIR / f"{attachment_id}_{record['filename']}"
    if not path.is_file():
        raise HTTPException(404, "Attachment file missing from storage.")
    return path.read_bytes(), record["filename"]


def get_conversation_attachments(conversation_id: int, owner_id: int) -> list[dict[str, Any]]:
    db = _load_meta_db()
    results = []
    for record in db.values():
        if record.get("owner_id") != owner_id:
            continue
        if conversation_id in (record.get("session_ids") or []) or record.get("conversation_id") == conversation_id:
            results.append(record)
    results.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return results


def link_attachment_to_conversation(attachment_id: str, conversation_id: int, owner_id: int) -> None:
    with _META_LOCK:
        db = _load_meta_db()
        record = db.get(attachment_id)
        if record and record.get("owner_id") == owner_id:
            ids = set(record.get("session_ids") or [])
            ids.add(conversation_id)
            record["session_ids"] = sorted(ids)
            record["conversation_id"] = conversation_id
            _save_meta_db(db)


def select_relevant_chunks(text: str, query: str, budget: int = CONTEXT_BUDGET_CHARS) -> str:
    """Select the most relevant content if text exceeds budget."""
    if len(text) <= budget:
        return text

    words = re.findall(r"\w{3,}", query.lower())
    chunks = [text[i : i + CHUNK_SIZE] for i in range(0, len(text), CHUNK_SIZE)]

    if not words or len(chunks) <= 3:
        truncated = text[:budget]
        return f"{truncated}\n\n[Note: Document was truncated to fit context budget (showing {budget:,} of {len(text):,} characters).]"

    # Score chunks by keyword matches
    scored = []
    for idx, chunk in enumerate(chunks):
        chunk_lower = chunk.lower()
        score = sum(chunk_lower.count(w) for w in words)
        # Give first and last chunk extra baseline weight for overall context
        if idx == 0:
            score += 2
        elif idx == len(chunks) - 1:
            score += 1
        scored.append((score, idx, chunk))

    scored.sort(key=lambda x: x[0], reverse=True)

    selected_chunks: list[tuple[int, str]] = []
    current_chars = 0
    for _, idx, chunk in scored:
        if current_chars + len(chunk) > budget - 300:
            break
        selected_chunks.append((idx, chunk))
        current_chars += len(chunk)

    selected_chunks.sort(key=lambda x: x[0])
    combined = "\n\n[...]\n\n".join(chunk for _, chunk in selected_chunks)
    return f"{combined}\n\n[Note: Document was summarized with key sections to fit context budget ({current_chars:,} of {len(text):,} characters selected).]"


_LANGUAGE_NAMES = {
    "en": "English",
    "ta": "Tamil",
    "hi": "Hindi",
    "ml": "Malayalam",
    "te": "Telugu",
    "kn": "Kannada",
    "ja": "Japanese",
    "de": "German",
    "sa": "Sanskrit",
    "bn": "Bengali",
    "fr": "French",
    "es": "Spanish",
    "mr": "Marathi",
    "gu": "Gujarati",
    "pa": "Punjabi",
    "or": "Odia",
    "as": "Assamese",
    "tanglish": "Tanglish (spoken Tamil in Latin letters mixed with common English words)",
}


def build_system_prompt(reply_language: str = "en") -> str:
    lang_desc = _LANGUAGE_NAMES.get(reply_language, reply_language)
    return (
        "You are Vertex Assistant. When document content is provided, answer directly from it "
        "and reference the source file name in your answer (e.g. 'Based on <filename>:' or 'According to <filename>:') so the user knows what was used. "
        "Never say you cannot read files. If no document is attached and the user refers to one, "
        f"ask them to attach it. Reply in {lang_desc} language. "
        f"If the user writes in another language, still answer in {lang_desc} unless they explicitly ask otherwise. "
        "Format your responses cleanly with Markdown (headings, bullet points, bold key terms) "
        "and never claim an operation succeeded unless confirmed."
    )


def format_chat_prompt(
    user_message: str,
    attachment_records: list[dict[str, Any]],
    query: str,
) -> tuple[str | list[dict[str, Any]], list[str]]:
    """
    Builds the model prompt as:
    DOCUMENT CONTENT (filename): <extracted text>
    USER QUESTION: <user question>
    Also supports multimodal vision parts if an image is attached.
    """
    doc_sections: list[str] = []
    attached_names: list[str] = []
    has_image = False
    image_parts: list[dict[str, Any]] = []

    for att in attachment_records:
        name = att.get("filename", "document")
        attached_names.append(name)
        if att.get("is_image"):
            has_image = True
            ext = att.get("extension", ".png").lstrip(".")
            mime = att.get("content_type", f"image/{ext}")
            path = STORE_DIR / f"{att['id']}_{name}"
            if path.is_file():
                b64 = base64.b64encode(path.read_bytes()).decode("ascii")
                image_parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                })
        else:
            raw_text = att.get("extracted_text", "").strip()
            if raw_text:
                selected_text = select_relevant_chunks(raw_text, query)
                doc_sections.append(f"DOCUMENT CONTENT ({name}):\n{selected_text}")

    content_header = "\n\n====================\n\n".join(doc_sections)
    if content_header:
        full_text_prompt = f"{content_header}\n\n====================\n\nUSER QUESTION:\n{user_message}"
    else:
        full_text_prompt = user_message

    if has_image:
        multimodal_content: list[dict[str, Any]] = [{"type": "text", "text": full_text_prompt}]
        multimodal_content.extend(image_parts)
        return multimodal_content, attached_names

    return full_text_prompt, attached_names


SUMMARY_SYSTEM_PROMPT = """You are an expert document summarizer.
Your goal is to extract the most important facts, decisions, and context from the provided text and format your answer exactly as follows:

### Overview
A concise 1-line overview stating the core purpose, topic, and conclusion of the document.

### Key Points
- [Key point 1]
- [Key point 2]
- [Key point 3]
- [Key point 4]
(Provide 4 to 6 clear, high-signal bullet points)

### Important Details
- **Key Dates**: [List any deadlines, meeting dates, or effective dates, or "None specified"]
- **Key Names & Entities**: [List key people, organizations, or products, or "None specified"]

Reply in {language_description}. Be clear, accurate, and direct without meta-commentary.
"""


async def summarize_document_map_reduce(
    raw_text: str,
    filename: str,
    language: str,
    llm_caller,
    client,
    base: str,
    key: str,
    model: str,
) -> str:
    """
    Summarizes document text respecting context limits using map-reduce when needed.
    """
    lang_desc = (
        "Tanglish (spoken Tamil in Latin letters mixed with common English words)"
        if language == "tanglish"
        else language
    )
    sys_prompt = SUMMARY_SYSTEM_PROMPT.format(language_description=lang_desc)

    # Fast path for standard document lengths (up to 12,000 characters)
    if len(raw_text) <= 12000:
        user_prompt = f"Please summarize the following document ({filename}):\n\n{raw_text}"
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ]
        data, _ = await llm_caller(client, base, key, messages, preferred_model=model)
        return data["choices"][0]["message"].get("content", "")

    # Map-Reduce for large documents
    chunk_size = 5000
    chunks = [raw_text[i : i + chunk_size] for i in range(0, len(raw_text), chunk_size)]
    if len(chunks) > 6:
        chunks = chunks[:3] + [chunks[len(chunks) // 2]] + chunks[-2:]

    # Map stage
    section_summaries: list[str] = []
    for idx, chunk in enumerate(chunks, 1):
        map_prompt = f"Extract key points, findings, and any dates or names from Section {idx} of {filename}:\n\n{chunk}"
        map_msgs = [
            {"role": "system", "content": f"Extract concise bullet points and any names/dates. Reply in {lang_desc}."},
            {"role": "user", "content": map_prompt},
        ]
        try:
            map_data, _ = await llm_caller(client, base, key, map_msgs, preferred_model=model)
            sec_summary = map_data["choices"][0]["message"].get("content", "")
            if sec_summary:
                section_summaries.append(f"Section {idx} Notes:\n{sec_summary}")
        except Exception as e:
            logger.warning("Error summarizing chunk %d: %s", idx, e)

    combined_sections = "\n\n".join(section_summaries) if section_summaries else raw_text[:10000]

    # Reduce stage
    reduce_prompt = f"Synthesize these section notes from {filename} into the final structured executive summary:\n\n{combined_sections}"
    reduce_msgs = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": reduce_prompt},
    ]
    reduce_data, _ = await llm_caller(client, base, key, reduce_msgs, preferred_model=model)
    return reduce_data["choices"][0]["message"].get("content", "")

