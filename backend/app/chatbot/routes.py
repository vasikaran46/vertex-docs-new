import asyncio
import json
import re
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..database import get_db, SessionLocal
from ..activity import record_activity
from ..models import AssistantConversation, AssistantMessage, ChatSession, ChatMessage, Document
from ..schemas import ChatSessionCreate, ChatSessionRename, ChatMessageCreate, ChatSessionOut, ChatMessageOut, ChatSessionDetailOut
from ..security import current_user
from ..storage_service import read_document
from .attachments import (
    delete_attachment,
    public_attachment,
    unlink_attachment_from_session,
    ingest_attachment,
    get_attachment,
    get_attachment_bytes,
    get_conversation_attachments,
    link_attachment_to_conversation,
    build_system_prompt,
    format_chat_prompt,
    summarize_document_map_reduce,
)
from .config import get_llm_config, get_fallback_models
from .rag_chat import run_chat, sse
from .. import language_service, local_llm
from ..rag_service import delete_attachment_index, index_attachment
from .convert import (
    detect_conversion_language,
    get_conversion_options,
    run_chatbot_conversion,
    save_converted_document_for_user,
)
from .tools import (
    CHATBOT_TOOL_SCHEMAS,
    execute_tool_call,
    tool_convert_document,
    detect_fastpath_intent,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["Chatbot"])


async def _empty_lines():
    return
    yield  # pragma: no cover


@router.get("/health")
async def chat_health():
    """Real check of the local chat model (Ollama + Qwen). No cloud providers are used."""
    from ..routers.models_health import collect_health

    report = await collect_health(deep=False)
    comps = report["components"]
    ok = comps["ollama"]["available"] and comps["qwen"]["available"]
    out = {"ok": ok, "provider": "ollama", "model": comps["qwen"]["model"]}
    if not ok:
        out["error"] = comps["qwen"].get("detail") or comps["ollama"].get("detail")
    return out


async def llm_chat(
    client: httpx.AsyncClient,
    base: str,
    key: str,
    messages: list[dict[str, Any]],
    tools: list | None = None,
    temperature: float = 0.3,
    preferred_model: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Call the chat model with configured fallbacks and error handling.
    """
    cfg = get_llm_config()
    models = get_fallback_models(preferred_model or cfg["model"], cfg["provider"])

    problems: list[str] = []
    rate_limited = False
    for model in models:
        for use_tools in ([True, False] if tools else [False]):
            body: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
            }
            if use_tools:
                body["tools"] = tools
                body["tool_choice"] = "auto"
            try:
                response = await client.post(
                    base + "/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=body,
                )
            except httpx.RequestError as error:
                problems.append(f"{model}: could not connect ({error.__class__.__name__})")
                break

            if response.status_code == 200:
                try:
                    data = response.json()
                    data["choices"][0]["message"]
                    return data, model
                except (ValueError, KeyError, IndexError, TypeError):
                    problems.append(f"{model}: unexpected response shape")
                    break

            problems.append(f"{model}: HTTP {response.status_code} {response.text[:120]}")
            if response.status_code in (401, 403):
                raise HTTPException(401, "AI service key is missing or invalid. Check LLM_API_KEY in backend/.env.")
            if response.status_code == 429:
                rate_limited = True
                break
            if use_tools and response.status_code in (400, 404, 422):
                continue  # retry the same model without tool calling
            break

    if rate_limited:
        raise HTTPException(429, "All configured AI models are currently rate-limited. Please try again later.")
    raise HTTPException(502, "No configured AI model answered. " + " | ".join(problems[-3:]))


def _record_conversion_artifacts(user_id: int, artifacts: list[dict[str, Any]]) -> None:
    for artifact in artifacts:
        document_id = artifact.get("document_id")
        if type(document_id) is not int or document_id <= 0:
            continue
        filename = artifact.get("filename")
        output_format = Path(filename).suffix.lstrip(".") if isinstance(filename, str) else None
        record_activity(
            user_id,
            "assistant.document_conversion",
            "document",
            document_id,
            {
                "output_format": output_format,
                "output_size_bytes": artifact.get("size"),
                "mode": "tool",
            },
        )


class ChatMessageIn(BaseModel):
    text: str = Field(default="", max_length=12000)
    attachment_ids: list[str] = Field(default_factory=list)
    language: str = "en"  # any code in language_service.LANGUAGES, or "auto"
    conversation_id: int | None = None
    session_id: int | None = None
    action: str | None = None
    target_format: str | None = None
    target_language: str | None = None
    stream: bool = True
    regenerate: bool = False


class RenameConversationIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class AttachFromDocumentIn(BaseModel):
    document_id: int
    conversation_id: int | None = None
    session_id: int | None = None


def _get_owned_conversation(conversation_id: int, db: Session, user_id: int) -> AssistantConversation:
    conv = db.query(AssistantConversation).filter_by(id=conversation_id, owner_id=user_id).first()
    if not conv:
        raise HTTPException(404, "Conversation not found.")
    return conv


def _get_owned_session(session_id: int, db: Session, user_id: int) -> ChatSession:
    sess = db.query(ChatSession).filter_by(id=session_id, user_id=user_id).first()
    if not sess:
        raise HTTPException(404, "Chat session not found.")
    return sess


# ============================================================================
# JWT-Protected, Owner-Scoped Chat Sessions Endpoints
# ============================================================================

@router.get("/sessions", response_model=list[ChatSessionOut])
def list_sessions(db: Session = Depends(get_db), u = Depends(current_user)):
    return (
        db.query(ChatSession)
        .filter_by(user_id=u.id)
        .order_by(desc(ChatSession.updated_at))
        .all()
    )


@router.post("/sessions", response_model=ChatSessionOut)
def create_session(
    payload: ChatSessionCreate | None = None,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    title = (payload.title if payload and payload.title else "New chat").strip() or "New chat"
    session = ChatSession(user_id=u.id, title=title)
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


@router.get("/sessions/{session_id}", response_model=ChatSessionDetailOut)
def get_session_detail(session_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    session = _get_owned_session(session_id, db, u.id)
    messages = (
        db.query(ChatMessage)
        .filter_by(session_id=session.id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .all()
    )
    return {
        "id": session.id,
        "title": session.title,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "messages": messages,
    }


@router.get("/sessions/{session_id}/messages", response_model=list[ChatMessageOut])
def list_session_messages(session_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    session = _get_owned_session(session_id, db, u.id)
    return (
        db.query(ChatMessage)
        .filter_by(session_id=session.id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .all()
    )


@router.patch("/sessions/{session_id}", response_model=ChatSessionOut)
def rename_session(
    session_id: int,
    payload: ChatSessionRename,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    session = _get_owned_session(session_id, db, u.id)
    session.title = payload.title.strip()
    session.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(session)
    return session


@router.delete("/sessions/{session_id}")
def delete_session(session_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    session = _get_owned_session(session_id, db, u.id)
    db.query(ChatMessage).filter_by(session_id=session.id).delete()
    db.delete(session)
    db.commit()
    return {"status": "ok", "deleted_id": session_id}


@router.post("/sessions/{session_id}/messages", response_model=ChatMessageOut)
def add_session_message(
    session_id: int,
    payload: ChatMessageCreate,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    session = _get_owned_session(session_id, db, u.id)
    msg = ChatMessage(
        session_id=session.id,
        role=payload.role,
        content=payload.content,
        language=payload.language,
        document_id=payload.document_id,
        attachment_name=payload.attachment_name,
    )
    db.add(msg)
    session.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(msg)
    return msg


@router.get("/conversations/{conversation_id}/messages")
def get_conversation_messages_compat(conversation_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    # Support both session_id and conversation_id
    sess = db.query(ChatSession).filter_by(id=conversation_id, user_id=u.id).first()
    if sess:
        msgs = (
            db.query(ChatMessage)
            .filter_by(session_id=sess.id)
            .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
            .all()
        )
        return [
            {
                "id": m.id,
                "role": m.role,
                "text": m.content,
                "content": m.content,
                "created_at": m.created_at.isoformat(),
            }
            for m in msgs
        ]
    conv = _get_owned_conversation(conversation_id, db, u.id)
    msgs = db.query(AssistantMessage).filter_by(conversation_id=conv.id).order_by(AssistantMessage.id).all()
    return [
        {
            "id": m.id,
            "role": m.role,
            "text": m.content,
            "content": m.content,
            "created_at": m.created_at.isoformat(),
        }
        for m in msgs
    ]


@router.get("/conversations")
def list_conversations(db: Session = Depends(get_db), u = Depends(current_user)):
    sessions = (
        db.query(ChatSession)
        .filter_by(user_id=u.id)
        .order_by(desc(ChatSession.updated_at))
        .limit(50)
        .all()
    )
    if sessions:
        return [{"id": s.id, "title": s.title, "updated_at": s.updated_at.isoformat()} for s in sessions]
    items = (
        db.query(AssistantConversation)
        .filter_by(owner_id=u.id)
        .order_by(desc(AssistantConversation.updated_at))
        .limit(50)
        .all()
    )
    return [{"id": item.id, "title": item.title, "updated_at": item.updated_at.isoformat()} for item in items]


@router.post("/conversations")
def create_conversation(db: Session = Depends(get_db), u = Depends(current_user)):
    conv = AssistantConversation(owner_id=u.id, title="New chat")
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return {"id": conv.id, "title": conv.title, "updated_at": conv.updated_at.isoformat()}


@router.get("/conversations/{conversation_id}")
def get_conversation_detail(conversation_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    conv = _get_owned_conversation(conversation_id, db, u.id)
    messages = (
        db.query(AssistantMessage)
        .filter_by(conversation_id=conv.id)
        .order_by(AssistantMessage.id)
        .all()
    )
    attachments = get_conversation_attachments(conv.id, u.id)

    formatted_msgs = []
    for m in messages:
        artifacts = []
        clean_text = m.content
        card_match = m.content.find("[DOWNLOAD_CARD:")
        if card_match != -1:
            try:
                card_end = m.content.find("]", card_match)
                card_json = m.content[card_match + len("[DOWNLOAD_CARD:") : card_end]
                card_data = json.loads(card_json)
                artifacts.append(card_data)
                clean_text = m.content[:card_match].strip()
            except Exception:
                pass
        formatted_msgs.append({
            "id": m.id,
            "role": m.role,
            "text": clean_text,
            "created_at": m.created_at.isoformat(),
            "artifacts": artifacts,
        })

    return {
        "id": conv.id,
        "title": conv.title,
        "attachments": [
            {
                "id": a["id"],
                "filename": a["filename"],
                "size": a["size"],
                "extension": a["extension"],
                "is_image": a.get("is_image", False),
                "is_scanned": a.get("is_scanned", False),
            }
            for a in attachments
        ],
        "messages": formatted_msgs,
    }


@router.patch("/conversations/{conversation_id}")
def rename_conversation(
    conversation_id: int,
    payload: RenameConversationIn,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    conv = _get_owned_conversation(conversation_id, db, u.id)
    conv.title = payload.title.strip()[:117]
    conv.updated_at = datetime.utcnow()
    db.commit()
    return {"id": conv.id, "title": conv.title}


@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    conv = _get_owned_conversation(conversation_id, db, u.id)
    db.query(AssistantMessage).filter_by(conversation_id=conv.id).delete()
    db.delete(conv)
    db.commit()
    return {"success": True}


async def _index_and_describe(record_public: dict[str, Any], owner_id: int, db: Session) -> dict[str, Any]:
    """Embed a freshly extracted attachment with BGE-M3 so it is searchable immediately."""
    record = get_attachment(record_public["id"], owner_id)
    if record.get("status") in ("extracted", "processing", "indexing", "failed") or (
        record.get("status") == "ready" and record_public.get("duplicate")
    ):
        try:
            await index_attachment(db, record)
        except local_llm.LocalModelError as error:
            record = get_attachment(record_public["id"], owner_id)
            out = public_attachment(record)
            out["duplicate"] = record_public.get("duplicate", False)
            out["error"] = f"Saved, but not searchable yet: {error}"
            return out
    out = public_attachment(get_attachment(record_public["id"], owner_id))
    out["duplicate"] = record_public.get("duplicate", False)
    return out


@router.post("/attachments")
async def upload_attachment(
    file: UploadFile = File(...),
    conversation_id: int | None = Form(None),
    language: str | None = Form(None),
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    limit = int(os.getenv("MAX_UPLOAD_MB", "50")) * 1024 * 1024
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, "Files must be 50 MB or smaller.")
    if conversation_id is not None:
        _get_owned_session(conversation_id, db, u.id)
    record = await run_in_threadpool(
        ingest_attachment,
        filename=file.filename or "attachment",
        content=content,
        content_type=file.content_type or "application/octet-stream",
        owner_id=u.id,
        conversation_id=conversation_id,
        language_code=language if language in language_service.LANGUAGES else None,
    )
    return await _index_and_describe(record, u.id, db)


@router.post("/attachments/from-document")
async def attach_from_workspace_document(
    payload: AttachFromDocumentIn,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    """Attach an existing stored document from the user's workspace to the chatbot."""
    doc = db.query(Document).filter_by(id=payload.document_id, owner_id=u.id).first()
    if not doc:
        raise HTTPException(404, "Document not found in your workspace.")
    try:
        content = read_document(doc.stored_name)
    except Exception as e:
        raise HTTPException(404, f"Could not read document from storage: {e}")
    session_id = payload.session_id or payload.conversation_id
    if session_id is not None:
        _get_owned_session(session_id, db, u.id)
    record = await run_in_threadpool(
        ingest_attachment,
        filename=doc.original_name,
        content=content,
        content_type=doc.content_type or "application/octet-stream",
        owner_id=u.id,
        conversation_id=session_id,
    )
    return await _index_and_describe(record, u.id, db)


@router.get("/attachments")
def list_my_attachments(u = Depends(current_user)):
    """All documents the user has given to the assistant (document management)."""
    from .attachments import _load_meta_db

    items = [public_attachment(r) | {"session_ids": r.get("session_ids", [])} for r in _load_meta_db().values() if r.get("owner_id") == u.id]
    items.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return items


@router.get("/sessions/{session_id}/attachments")
def list_session_attachments(session_id: int, db: Session = Depends(get_db), u = Depends(current_user)):
    _get_owned_session(session_id, db, u.id)
    return [public_attachment(r) for r in get_conversation_attachments(session_id, u.id)]


@router.delete("/sessions/{session_id}/attachments/{attachment_id}")
def detach_attachment(session_id: int, attachment_id: str, db: Session = Depends(get_db), u = Depends(current_user)):
    _get_owned_session(session_id, db, u.id)
    unlink_attachment_from_session(attachment_id, session_id, u.id)
    return {"status": "ok"}


@router.delete("/attachments/{attachment_id}")
def remove_attachment(attachment_id: str, db: Session = Depends(get_db), u = Depends(current_user)):
    """Delete the file, its extracted text and its vector index."""
    delete_attachment(attachment_id, u.id)
    removed = delete_attachment_index(db, u.id, attachment_id)
    return {"status": "ok", "deleted_chunks": removed}


@router.post("/attachments/{attachment_id}/reindex")
async def reindex_attachment(attachment_id: str, db: Session = Depends(get_db), u = Depends(current_user)):
    """Re-extract (incl. OCR) and re-embed an attachment."""
    from .attachments import STORE_DIR, extract_structured, segments_to_text, update_attachment

    record = get_attachment(attachment_id, u.id)
    path = STORE_DIR / f"{attachment_id}_{record['filename']}"
    if not path.is_file():
        raise HTTPException(404, "Attachment file missing from storage.")
    result = await run_in_threadpool(extract_structured, record["filename"], path.read_bytes())
    update_attachment(
        attachment_id,
        segments=result["segments"], tables=result["tables"], page_count=result["page_count"],
        ocr_pages=result["ocr_pages"], warnings=result["warnings"], extracted_text=segments_to_text(result["segments"]),
        status="extracted" if result["segments"] else "empty",
        error=None if result["segments"] else "No readable text was found in this file.",
    )
    record = get_attachment(attachment_id, u.id)
    if record["status"] == "extracted":
        try:
            await index_attachment(db, record, force=True)
        except local_llm.LocalModelError as error:
            raise HTTPException(503, f"Re-indexing failed: {error}") from error
    return public_attachment(get_attachment(attachment_id, u.id))


@router.get("/attachments/{attachment_id}")
def get_attachment_info(attachment_id: str, u = Depends(current_user)):
    record = get_attachment(attachment_id, u.id)
    return {
        "id": record["id"],
        "filename": record["filename"],
        "size": record["size"],
        "extension": record["extension"],
        "content_type": record["content_type"],
        "is_image": record.get("is_image", False),
        "is_scanned": record.get("is_scanned", False),
        "char_count": len(record.get("extracted_text", "")),
        "created_at": record.get("created_at"),
        "status": record.get("status", "ready"),
        "page_count": record.get("page_count"),
        "table_count": len(record.get("tables") or []),
    }


@router.get("/convert/options")
def get_conversion_options_endpoint(
    attachment_id: str,
    u = Depends(current_user),
):
    """
    Returns valid conversion target options for the specified attachment.
    """
    record = get_attachment(attachment_id, u.id)
    ext = record.get("extension", "")
    options = get_conversion_options(ext)
    return {
        "attachment_id": attachment_id,
        "extension": ext,
        "options": options,
    }


async def _translate_text_for_conversion(raw_text: str, target_language: str) -> str:
    """Translate text using the existing translation service before writing the converted file."""
    from ..routers.ai import TranslationIn, translate_text

    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise HTTPException(400, "No readable text found in the document to translate.")

    max_chunk = 18000
    chunks: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(start + max_chunk, len(cleaned))
        if end < len(cleaned):
            cut = cleaned.rfind("\n\n", start, end)
            if cut <= start:
                cut = cleaned.rfind("\n", start, end)
            if cut <= start:
                cut = cleaned.rfind(" ", start, end)
            if cut > start:
                end = cut
        part = cleaned[start:end].strip()
        if part:
            chunks.append(part)
        start = end

    translated_parts: list[str] = []
    for chunk in chunks:
        res = await translate_text(
            TranslationIn(text=chunk, source_language="auto", target_language=target_language)
        )
        translated = (res.get("translation") or "").strip()
        if not translated:
            raise HTTPException(502, "Translation returned empty text.")
        translated_parts.append(translated)
    return "\n\n".join(translated_parts)


async def _convert_attachment_with_optional_translation(
    attachment: dict[str, Any],
    target_format: str,
    owner_id: int,
    db: Session,
    target_language: str | None = None,
    source_language: str | None = None,
) -> dict[str, Any]:
    if not target_language:
        return await run_in_threadpool(
            tool_convert_document,
            attachment["id"],
            target_format,
            owner_id,
            db,
            source_language,
        )

    raw_text = (attachment.get("extracted_text") or "").strip()
    if not raw_text or "OCR not available:" in raw_text:
        raise HTTPException(400, "No readable text could be extracted from this file to translate.")

    translated = await _translate_text_for_conversion(raw_text, target_language)
    stem = Path(attachment["filename"]).stem
    src_name = f"{stem}_{target_language}.txt"

    def _write_translated() -> dict[str, Any]:
        res = run_chatbot_conversion(translated.encode("utf-8"), src_name, target_format)
        out_bytes, media_type, out_filename = res
        approximate = getattr(res, "approximate", False)
        saved_doc = save_converted_document_for_user(out_bytes, out_filename, media_type, owner_id, db)
        note = "Layout is approximate - review the result." if approximate else None
        return {
            "status": "success",
            "file_id": saved_doc.id,
            "filename": saved_doc.original_name,
            "size": saved_doc.size,
            "download_url": f"/api/documents/{saved_doc.id}/download",
            "approximate": approximate,
            "artifact": {
                "type": "download",
                "document_id": saved_doc.id,
                "filename": saved_doc.original_name,
                "size": saved_doc.size,
                "content_type": saved_doc.content_type,
                "url": f"/api/documents/{saved_doc.id}/download",
                "approximate": approximate,
                "note": note,
            },
            "message": f"Translated to {target_language} and converted {attachment['filename']} to {target_format.upper()}.",
        }

    return await run_in_threadpool(_write_translated)


@router.post("/convert")
async def convert_attachment_direct(
    attachment_id: str = Form(...),
    target_format: str = Form(...),
    conversation_id: int | None = Form(None),
    session_id: int | None = Form(None),
    target_language: str | None = Form(None),
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    """
    Dedicated endpoint for the Convert button & dropdown.
    Executes real server-side conversion directly without touching the LLM.
    """
    att = get_attachment(attachment_id, u.id)
    res = await _convert_attachment_with_optional_translation(
        att, target_format, u.id, db, target_language=target_language
    )
    artifact = res["artifact"]
    approximate = res.get("approximate", False)

    note_text = "\n*Note: Layout is approximate - review the result.*" if approximate else ""
    reply_text = f"Your {target_format.upper()} conversion of **{artifact['filename']}** is ready!{note_text}\n\n[DOWNLOAD_CARD:{json.dumps(artifact)}]"

    target_id = session_id or conversation_id
    sess = db.query(ChatSession).filter_by(id=target_id, user_id=u.id).first() if target_id else None
    conv = db.query(AssistantConversation).filter_by(id=target_id, owner_id=u.id).first() if (target_id and not sess) else None

    if not sess:
        title_text = (conv.title if conv else f"Convert {artifact['filename']}"[:40]) or "Document conversion"
        sess = ChatSession(user_id=u.id, title=title_text)
        db.add(sess)
        db.flush()

    db.add(ChatMessage(session_id=sess.id, role="assistant", content=reply_text, document_id=artifact.get("document_id"), attachment_name=artifact.get("filename")))
    sess.updated_at = datetime.utcnow()

    if conv:
        db.add(AssistantMessage(conversation_id=conv.id, role="assistant", content=reply_text))
        conv.updated_at = datetime.utcnow()

    db.commit()

    record_activity(
        u.id,
        "assistant.document_conversion",
        "document",
        artifact.get("document_id") if type(artifact.get("document_id")) is int else None,
        {
            "output_format": target_format,
            "output_size_bytes": artifact.get("size"),
            "mode": "conversion",
            "approximate": approximate,
        },
    )

    return {
        "status": "success",
        "file_id": artifact.get("document_id"),
        "filename": artifact.get("filename"),
        "size": artifact.get("size"),
        "download_url": artifact.get("url"),
        "approximate": approximate,
        "artifact": artifact,
        "message": res["message"],
        "session_id": sess.id,
        "conversation_id": conv.id if conv else sess.id,
        "title": sess.title,
    }


@router.post("")
@router.post("/message")
async def send_chat_message(
    payload: ChatMessageIn,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    """
    Primary chatbot message endpoint (available at both /api/chat and /api/chat/message):
    1. Deterministic fast-path conversion (no LLM risk).
    2. Offline RAG pipeline: BGE-M3 retrieval over all documents in the chat, Qwen 2.5 streaming,
       IndicTrans2 / Tanglish translation, cited sources (see rag_chat.py).
    """
    if payload.language != "auto" and payload.language not in language_service.LANGUAGES:
        raise HTTPException(422, f"Unsupported language '{payload.language}'. Use one of: auto, {', '.join(language_service.LANGUAGES)}.")

    # 1. Ensure chat session exists
    target_id = payload.session_id or payload.conversation_id
    user_text = payload.text.strip()
    auto_title = (user_text.split("\n")[0][:60].strip() if user_text else "New chat") or "New chat"

    session = db.query(ChatSession).filter_by(id=target_id, user_id=u.id).first() if target_id else None
    if not session:
        session = ChatSession(user_id=u.id, title=auto_title)
        db.add(session)
        db.flush()
    sess_id = session.id
    sess_title = str(session.title or "Chat")

    # Legacy AssistantConversation mirror (kept for the older /api/chat/conversations endpoints).
    conv = db.query(AssistantConversation).filter_by(owner_id=u.id, title=sess_title).first()
    if not conv:
        conv = AssistantConversation(owner_id=u.id, title=sess_title)
        db.add(conv)
        db.flush()
    conv_id = conv.id
    conv_title = sess_title

    user_msg_id: int | None = None
    if payload.regenerate:
        # Regenerate: drop the last assistant answer and answer the last user message again.
        last_user = (
            db.query(ChatMessage).filter_by(session_id=sess_id, role="user")
            .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id)).first()
        )
        if not last_user:
            raise HTTPException(400, "Nothing to regenerate in this chat.")
        db.query(ChatMessage).filter(
            ChatMessage.session_id == sess_id, ChatMessage.role == "assistant", ChatMessage.id > last_user.id
        ).delete(synchronize_session=False)
        question_text = last_user.content
        user_msg_id = last_user.id
        db.commit()
    else:
        question_text = user_text or "Request"
        user_chat_msg = ChatMessage(session_id=sess_id, role="user", content=question_text, language=payload.language)
        db.add(user_chat_msg)
        db.add(AssistantMessage(conversation_id=conv_id, role="user", content=question_text))
        session.updated_at = datetime.utcnow()
        conv.updated_at = datetime.utcnow()
        db.commit()
        user_msg_id = user_chat_msg.id

    # 2. Link attachments to this chat session (attachments belong to sessions, many-to-many).
    for att_id in payload.attachment_ids:
        get_attachment(att_id, u.id)  # 404 if not owned
        link_attachment_to_conversation(att_id, sess_id, u.id)
    attachments = get_conversation_attachments(sess_id, u.id)

    # 3. Deterministic Fast Path:
    # If action is 'convert' or user text matches conversion intent
    fastpath = detect_fastpath_intent(question_text) if not payload.regenerate else None
    is_conversion_action = payload.action == "convert" or (fastpath and fastpath[0] == "convert")

    if is_conversion_action and not attachments:
        tgt_fmt = (payload.target_format or (fastpath[1] if fastpath else "pdf") or "pdf").upper()
        missing_msg = f"Please attach a file or choose one from your workspace documents before converting to {tgt_fmt}."
        if payload.stream:
            async def stream_missing_att():
                yield f"data: {json.dumps({'error': missing_msg, 'code': 400})}\n\n"
            return StreamingResponse(stream_missing_att(), media_type="text/event-stream")
        raise HTTPException(400, missing_msg)

    if is_conversion_action and attachments:
        tgt_fmt = payload.target_format or (fastpath[1] if fastpath else "pdf") or "pdf"
        req_lang = payload.target_language or detect_conversion_language(payload.text)
        target_att = attachments[0]
        try:
            res = await _convert_attachment_with_optional_translation(
                target_att,
                tgt_fmt,
                u.id,
                db,
                target_language=req_lang,
                source_language=payload.language,
            )
            artifact = res["artifact"]
            approximate = res.get("approximate", False)
            note_text = "\n*Note: Layout is approximate - review the result.*" if approximate else ""
            reply_text = f"I've converted **{target_att['filename']}** to **{tgt_fmt.upper()}** for you!{note_text}\n\n[DOWNLOAD_CARD:{json.dumps(artifact)}]"

            db.add(ChatMessage(session_id=sess_id, role="assistant", content=reply_text, language=payload.language, document_id=artifact.get("document_id"), attachment_name=artifact.get("filename")))
            db.add(AssistantMessage(conversation_id=conv_id, role="assistant", content=reply_text))
            session.updated_at = datetime.utcnow()
            conv.updated_at = datetime.utcnow()
            db.commit()
            record_activity(
                u.id,
                "assistant.conversion",
                "document",
                artifact.get("document_id") if type(artifact.get("document_id")) is int else None,
                {"output_format": tgt_fmt, "output_size_bytes": artifact.get("size"), "mode": "conversion", "attachment_count": 1, "approximate": approximate},
            )

            if payload.stream:
                async def stream_artifact():
                    yield f"data: {json.dumps({'token': reply_text, 'delta': reply_text, 'artifacts': [artifact]})}\n\n"
                    yield f"data: {json.dumps({'done': True, 'reply': reply_text, 'artifacts': [artifact], 'session_id': sess_id, 'conversation_id': conv_id, 'title': conv_title})}\n\n"

                return StreamingResponse(stream_artifact(), media_type="text/event-stream")

            return {
                "text": reply_text,
                "reply": reply_text,
                "artifacts": [artifact],
                "session_id": sess_id,
                "conversation_id": conv_id,
                "title": conv_title,
            }
        except HTTPException as e:
            detail_msg = e.detail.get("message") if isinstance(e.detail, dict) else str(e.detail)
            err_msg = f"Conversion error: {detail_msg}"
            if payload.stream:
                async def stream_err():
                    yield f"data: {json.dumps({'error': err_msg, 'code': e.status_code})}\n\n"
                return StreamingResponse(stream_err(), media_type="text/event-stream")
            raise
        except Exception as e:
            logger.exception("Unexpected error during fastpath conversion")
            err_msg = f"Conversion error: {e}"
            if payload.stream:
                async def stream_unexp_err():
                    yield f"data: {json.dumps({'error': err_msg, 'code': 500})}\n\n"
                return StreamingResponse(stream_unexp_err(), media_type="text/event-stream")
            raise HTTPException(500, err_msg) from e

    # 4. Local model pipeline (RAG + multilingual), streamed.
    cfg = get_llm_config()
    if not cfg["is_configured"]:
        raise HTTPException(503, cfg.get("error") or "Local Ollama server is not configured.")

    stream = run_chat(
        user_id=u.id,
        session_id=sess_id,
        question=question_text,
        requested_language=payload.language,
        attachments=attachments,
        user_message_id=user_msg_id,
        action=payload.action,
    )
    def log_completed() -> None:
        # Logged only once a complete answer was produced and saved.
        record_activity(u.id, "assistant.message", "chat_session", sess_id, {
            "mode": "stream" if payload.stream else "chat", "language": payload.language,
            "attachment_count": len(attachments), "regenerate": payload.regenerate,
        })

    if payload.stream:
        async def with_session_header():
            yield sse({"session": True, "session_id": sess_id, "conversation_id": sess_id, "title": sess_title})
            async for event in stream:
                if event.startswith('data: {"done": true'):
                    log_completed()
                yield event

        return StreamingResponse(
            with_session_header(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Non-streaming: run the same pipeline and return the final message.
    final: dict[str, Any] = {}
    error: dict[str, Any] | None = None
    async for event in stream:
        data = json.loads(event[len("data: "):])
        if data.get("done"):
            final = data
        elif data.get("error"):
            error = data
    if error and not final:
        raise HTTPException(error.get("code", 500), error["error"])
    log_completed()
    return {
        "text": final.get("reply", ""),
        "reply": final.get("reply", ""),
        "sources": final.get("sources", []),
        "meta": final.get("meta", {}),
        "artifacts": [],
        "session_id": sess_id,
        "conversation_id": sess_id,
        "title": final.get("title", sess_title),
    }
