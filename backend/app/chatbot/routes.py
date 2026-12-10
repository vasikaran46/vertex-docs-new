import asyncio
import json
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
    """
    Checks if an LLM key is configured and performs a lightweight test call.
    Returns { "ok": True/False, "provider": provider, "model": model }.
    """
    cfg = get_llm_config()
    if not cfg["is_configured"]:
        return {
            "ok": False,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "error": "AI API key is missing. Set LLM_API_KEY (or GROQ_API_KEY / OPENROUTER_API_KEY / GEMINI_API_KEY) in backend/.env",
        }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                cfg["base_url"] + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {cfg['key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": cfg["model"],
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 5,
                },
            )
            if resp.status_code == 200:
                return {
                    "ok": True,
                    "provider": cfg["provider"],
                    "model": cfg["model"],
                }
            if resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "provider": cfg["provider"],
                    "model": cfg["model"],
                    "error": f"AI provider rejected the API key (HTTP {resp.status_code}). Check your key in backend/.env.",
                }
            return {
                "ok": False,
                "provider": cfg["provider"],
                "model": cfg["model"],
                "error": f"Provider HTTP {resp.status_code}: {resp.text[:120]}",
            }
    except Exception as e:
        return {
            "ok": False,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "error": f"Could not connect to AI provider: {str(e)}",
        }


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
    language: Literal["en", "ta", "hi", "ml", "te", "kn", "ja", "de", "sa", "bn", "fr", "es", "tanglish"] = "en"
    conversation_id: int | None = None
    session_id: int | None = None
    action: str | None = None
    target_format: str | None = None
    target_language: str | None = None
    stream: bool = True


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


@router.post("/attachments")
async def upload_attachment(
    file: UploadFile = File(...),
    conversation_id: int | None = Form(None),
    u = Depends(current_user),
):
    limit = int(os.getenv("MAX_UPLOAD_MB", "50")) * 1024 * 1024
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, "Files must be 50 MB or smaller.")
    record = ingest_attachment(
        filename=file.filename or "attachment",
        content=content,
        content_type=file.content_type or "application/octet-stream",
        owner_id=u.id,
        conversation_id=conversation_id,
    )
    return record


@router.post("/attachments/from-document")
def attach_from_workspace_document(
    payload: AttachFromDocumentIn,
    db: Session = Depends(get_db),
    u = Depends(current_user),
):
    """
    Attach an existing stored document from the user's workspace to the chatbot.
    """
    doc = db.query(Document).filter_by(id=payload.document_id, owner_id=u.id).first()
    if not doc:
        raise HTTPException(404, "Document not found in your workspace.")

    try:
        content = read_document(doc.stored_name)
    except Exception as e:
        raise HTTPException(404, f"Could not read document from storage: {e}")

    record = ingest_attachment(
        filename=doc.original_name,
        content=content,
        content_type=doc.content_type or "application/octet-stream",
        owner_id=u.id,
        conversation_id=payload.session_id or payload.conversation_id,
    )
    return record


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
    2. Document summarization (map-reduce for long files).
    3. LLM completion with document context and tool calling.
    """
    # 1. Ensure chat session exists
    target_id = payload.session_id or payload.conversation_id
    user_text = payload.text.strip()
    auto_title = (user_text.split("\n")[0][:40].strip() if user_text else "New chat") or "New chat"

    if target_id:
        session = db.query(ChatSession).filter_by(id=target_id, user_id=u.id).first()
        if not session:
            conv = db.query(AssistantConversation).filter_by(id=target_id, owner_id=u.id).first()
            if not conv:
                session = ChatSession(user_id=u.id, title=auto_title)
            else:
                session = ChatSession(user_id=u.id, title=conv.title)
            db.add(session)
            db.flush()
    else:
        session = ChatSession(user_id=u.id, title=auto_title)
        db.add(session)
        db.flush()

    sess_id = session.id
    sess_title = str(session.title or "Chat")

    # Mirror to legacy AssistantConversation for backwards compatibility.
    # NEVER force id=sess_id: the auto-increment IDs of the two tables are independent
    # and an explicit-ID INSERT causes UNIQUE constraint failures when that ID was
    # already issued to a different conversation.
    conv = db.query(AssistantConversation).filter_by(owner_id=u.id, title=sess_title).first()
    if not conv:
        conv = AssistantConversation(owner_id=u.id, title=sess_title)
        db.add(conv)
        db.flush()
    conv_id = conv.id
    conv_title = sess_title

    # Save user message BEFORE calling conversion or LLM
    user_chat_msg = ChatMessage(session_id=sess_id, role="user", content=user_text or "Request", language=payload.language)
    db.add(user_chat_msg)
    db.add(AssistantMessage(conversation_id=conv_id, role="user", content=user_text or "Request"))
    session.updated_at = datetime.utcnow()
    conv.updated_at = datetime.utcnow()
    db.commit()

    # 2. Link attachments to this conversation & session
    for att_id in payload.attachment_ids:
        link_attachment_to_conversation(att_id, sess_id, u.id)
        if conv_id != sess_id:
            link_attachment_to_conversation(att_id, conv_id, u.id)

    attachments = get_conversation_attachments(sess_id, u.id)
    if not attachments and conv_id != sess_id:
        attachments = get_conversation_attachments(conv_id, u.id)
    if not attachments and payload.attachment_ids:
        attachments = []
        for att_id in payload.attachment_ids:
            try:
                attachments.append(get_attachment(att_id, u.id))
            except Exception:
                pass

    # 3. Deterministic Fast Path:
    # If action is 'convert' or user text matches conversion intent
    fastpath = detect_fastpath_intent(payload.text)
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

    # 4. Check LLM Configuration
    cfg = get_llm_config()
    if not cfg["is_configured"]:
        raise HTTPException(503, "Add LLM_API_KEY (or GROQ_API_KEY / OPENROUTER_API_KEY / GEMINI_API_KEY) to backend/.env")

    base = cfg["base_url"]
    key = cfg["key"]
    model = cfg["model"]
    temperature = cfg["temperature"]
    timeout_sec = cfg["timeout"]

    # 5. Summarization Request Handler
    is_summarize = (
        payload.action == "summarize"
        or (fastpath and fastpath[0] == "summarize")
        or payload.text.strip().lower().startswith(("/summarize", "summarize", "summarise"))
    )

    if is_summarize:
        if attachments:
            target_att = attachments[0]
            if target_att.get("is_scanned") and (not target_att.get("extracted_text") or "OCR not available" in target_att.get("extracted_text", "")):
                summary_reply = "OCR not available: this document appears to be a scanned image or contains no selectable text. Please upload a document with readable text or perform OCR before summarizing."
            else:
                raw_text = target_att.get("extracted_text", "").strip()
                if not raw_text:
                    summary_reply = f"The attached file **{target_att['filename']}** contains no extractable text to summarize."
                else:
                    try:
                        async with httpx.AsyncClient(timeout=timeout_sec) as client:
                            summary_reply = await summarize_document_map_reduce(
                                raw_text=raw_text,
                                filename=target_att["filename"],
                                language=payload.language,
                                llm_caller=llm_chat,
                                client=client,
                                base=base,
                                key=key,
                                model=model,
                            )
                    except HTTPException as e:
                        if payload.stream:
                            async def stream_sum_err():
                                yield f"data: {json.dumps({'error': e.detail, 'code': e.status_code})}\n\n"
                            return StreamingResponse(stream_sum_err(), media_type="text/event-stream")
                        raise
        else:
            # No attachment: check previous assistant message or pasted text
            last_assistant_msg = (
                db.query(AssistantMessage)
                .filter_by(conversation_id=conv_id, role="assistant")
                .order_by(desc(AssistantMessage.id))
                .first()
            )
            clean_text = re.sub(r"^/?summar(?:ize|ise)\s*", "", payload.text, flags=re.IGNORECASE).strip()
            if clean_text and len(clean_text) > 30:
                try:
                    async with httpx.AsyncClient(timeout=timeout_sec) as client:
                        summary_reply = await summarize_document_map_reduce(
                            raw_text=clean_text,
                            filename="Pasted Text",
                            language=payload.language,
                            llm_caller=llm_chat,
                            client=client,
                            base=base,
                            key=key,
                            model=model,
                        )
                except HTTPException as e:
                    if payload.stream:
                        async def stream_sum_err():
                            yield f"data: {json.dumps({'error': e.detail, 'code': e.status_code})}\n\n"
                        return StreamingResponse(stream_sum_err(), media_type="text/event-stream")
                    raise
            elif last_assistant_msg and last_assistant_msg.content:
                try:
                    async with httpx.AsyncClient(timeout=timeout_sec) as client:
                        summary_reply = await summarize_document_map_reduce(
                            raw_text=last_assistant_msg.content,
                            filename="Previous Message",
                            language=payload.language,
                            llm_caller=llm_chat,
                            client=client,
                            base=base,
                            key=key,
                            model=model,
                        )
                except HTTPException as e:
                    if payload.stream:
                        async def stream_sum_err():
                            yield f"data: {json.dumps({'error': e.detail, 'code': e.status_code})}\n\n"
                        return StreamingResponse(stream_sum_err(), media_type="text/event-stream")
                    raise
            else:
                summary_reply = "Please attach a document or ask a question first to summarize."

        db.add(ChatMessage(session_id=sess_id, role="assistant", content=summary_reply, language=payload.language))
        db.add(AssistantMessage(conversation_id=conv_id, role="assistant", content=summary_reply))
        session.updated_at = datetime.utcnow()
        conv.updated_at = datetime.utcnow()
        db.commit()

        if payload.stream:
            async def stream_summary():
                yield f"data: {json.dumps({'token': summary_reply, 'delta': summary_reply})}\n\n"
                yield f"data: {json.dumps({'done': True, 'reply': summary_reply, 'artifacts': [], 'session_id': sess_id, 'conversation_id': conv_id, 'title': conv_title})}\n\n"

            return StreamingResponse(stream_summary(), media_type="text/event-stream")

        return {
            "text": summary_reply,
            "reply": summary_reply,
            "artifacts": [],
            "session_id": sess_id,
            "conversation_id": conv_id,
            "title": conv_title,
        }

    # 6. Standard Conversational Prompt with Document Context & History
    system_instruction = build_system_prompt(payload.language)
    msgs: list[dict[str, Any]] = [{"role": "system", "content": system_instruction}]

    # Load history (trimmed to last 10 messages for context budget, excluding current user message)
    previous = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == sess_id, ChatMessage.id != user_chat_msg.id)
        .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id))
        .limit(10)
        .all()
    )
    if previous:
        msgs.extend({"role": item.role, "content": item.content} for item in reversed(previous))

    # Format user prompt with injected document content
    formatted_user_prompt, attached_names = format_chat_prompt(payload.text, attachments, query=payload.text)
    msgs.append({"role": "user", "content": formatted_user_prompt})

    user_text = payload.text

    # Streaming mode
    if payload.stream:
        async def stream_generator():
            artifacts_collected = []
            reply_accumulator = []
            try:
                async with httpx.AsyncClient(timeout=timeout_sec) as client:
                    resp_data, model_used = await llm_chat(
                        client, base, key, msgs, CHATBOT_TOOL_SCHEMAS, temperature=temperature, preferred_model=model
                    )
                    choice = resp_data["choices"][0]
                    message = choice["message"]

                    # Check if the model called a tool
                    if message.get("tool_calls"):
                        msgs.append(message)
                        for tool_call in message["tool_calls"]:
                            fn = tool_call["function"]
                            t_name = fn["name"]
                            try:
                                t_args = json.loads(fn.get("arguments", "{}"))
                            except Exception:
                                t_args = {}

                            # Inject attachment_id if missing and single attachment present
                            if "attachment_id" not in t_args and attachments:
                                t_args["attachment_id"] = attachments[0]["id"]

                            with SessionLocal() as tool_db:
                                try:
                                    t_res, t_art = execute_tool_call(t_name, t_args, u.id, tool_db)
                                    if t_art:
                                        artifacts_collected.append(t_art)
                                except HTTPException as te:
                                    t_res = {"error": te.detail}

                            msgs.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": json.dumps(t_res),
                            })

                        # Stream the final answer after tool execution
                        provider_stream_completed = False
                        async with client.stream(
                            "POST",
                            base + "/chat/completions",
                            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                            json={"model": model_used, "messages": msgs, "stream": True, "temperature": temperature},
                        ) as follow_up_resp:
                            if follow_up_resp.status_code != 200:
                                fallback_data, _ = await llm_chat(client, base, key, msgs, temperature=temperature, preferred_model=model)
                                fallback_text = fallback_data["choices"][0]["message"].get("content") or ""
                                reply_accumulator.append(fallback_text)
                                yield f"data: {json.dumps({'token': fallback_text, 'delta': fallback_text})}\n\n"
                                provider_stream_completed = True
                            async for line in (follow_up_resp.aiter_lines() if follow_up_resp.status_code == 200 else _empty_lines()):
                                if line.startswith("data: "):
                                    raw = line[6:].strip()
                                    if raw == "[DONE]":
                                        provider_stream_completed = True
                                        break
                                    try:
                                        p = json.loads(raw)
                                        delta = p["choices"][0]["delta"].get("content", "")
                                        if delta:
                                            reply_accumulator.append(delta)
                                            yield f"data: {json.dumps({'token': delta, 'delta': delta})}\n\n"
                                    except Exception:
                                        pass
                        if not provider_stream_completed:
                            yield f"data: {json.dumps({'error': 'Assistant error: AI provider stream ended before completion.', 'code': 500})}\n\n"
                            return
                    else:
                        # Direct content without tool call
                        content = message.get("content") or ""
                        reply_accumulator.append(content)
                        yield f"data: {json.dumps({'token': content, 'delta': content})}\n\n"

                final_text = "".join(reply_accumulator)
                with SessionLocal() as save_db:
                    s = save_db.query(ChatSession).filter_by(id=sess_id).first()
                    c = save_db.query(AssistantConversation).filter_by(id=conv_id).first()
                    title_res = "Chat"
                    if s:
                        if s.title == "New chat":
                            clean_t = user_text.split("\n")[0][:40].strip()
                            s.title = clean_t or "Chat"
                        s.updated_at = datetime.utcnow()
                        save_db.add(ChatMessage(session_id=sess_id, role="assistant", content=final_text, language=payload.language))
                        title_res = s.title
                    if c:
                        if c.title == "New chat":
                            c.title = title_res
                        c.updated_at = datetime.utcnow()
                        save_db.add(AssistantMessage(conversation_id=conv_id, role="assistant", content=final_text))
                    save_db.commit()

                _record_conversion_artifacts(u.id, artifacts_collected)
                record_activity(u.id, "assistant.message", "chat_session", sess_id, {
                    "mode": "stream", "language": payload.language,
                    "streamed": True, "attachment_count": len(attachments),
                    "tool_count": len(artifacts_collected),
                })
                yield f"data: {json.dumps({'done': True, 'reply': final_text, 'artifacts': artifacts_collected, 'session_id': sess_id, 'conversation_id': conv_id, 'title': title_res})}\n\n"

            except HTTPException as e:
                yield f"data: {json.dumps({'error': e.detail, 'code': e.status_code})}\n\n"
            except Exception as e:
                logger.exception("Error in send_chat_message stream")
                err_text = f"Assistant error: {str(e)}"
                with SessionLocal() as err_db:
                    partial_text = "".join(reply_accumulator).strip()
                    if partial_text:
                        err_db.add(ChatMessage(session_id=sess_id, role="assistant", content=partial_text, language=payload.language))
                        err_db.add(AssistantMessage(conversation_id=conv_id, role="assistant", content=partial_text))
                    s = err_db.query(ChatSession).filter_by(id=sess_id).first()
                    if s:
                        s.updated_at = datetime.utcnow()
                    err_db.commit()
                yield f"data: {json.dumps({'error': err_text, 'code': 500, 'session_id': sess_id, 'conversation_id': sess_id})}\n\n"

        return StreamingResponse(stream_generator(), media_type="text/event-stream")

    # Non-streaming fallback
    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        resp_data, model_used = await llm_chat(client, base, key, msgs, CHATBOT_TOOL_SCHEMAS, temperature=temperature, preferred_model=model)
        message = resp_data["choices"][0]["message"]
        artifacts = []

        if message.get("tool_calls"):
            msgs.append(message)
            for tool_call in message["tool_calls"]:
                fn = tool_call["function"]
                try:
                    t_args = json.loads(fn.get("arguments", "{}"))
                except Exception:
                    t_args = {}
                if "attachment_id" not in t_args and attachments:
                    t_args["attachment_id"] = attachments[0]["id"]
                try:
                    t_res, t_art = execute_tool_call(fn["name"], t_args, u.id, db)
                except HTTPException as tool_error:
                    t_res, t_art = {"error": tool_error.detail}, None
                if t_art:
                    artifacts.append(t_art)
                msgs.append({"role": "tool", "tool_call_id": tool_call["id"], "content": json.dumps(t_res)})

            follow_up, _ = await llm_chat(client, base, key, msgs, temperature=temperature, preferred_model=model)
            final_text = follow_up["choices"][0]["message"].get("content") or ""
        else:
            final_text = message.get("content") or ""

        db.add(ChatMessage(session_id=sess_id, role="assistant", content=final_text, language=payload.language))
        db.add(AssistantMessage(conversation_id=conv_id, role="assistant", content=final_text))
        session.updated_at = datetime.utcnow()
        conv.updated_at = datetime.utcnow()
        db.commit()
        _record_conversion_artifacts(u.id, artifacts)
        record_activity(u.id, "assistant.message", "chat_session", sess_id, {
            "mode": "chat", "language": payload.language,
            "attachment_count": len(attachments), "tool_count": len(artifacts),
        })

        return {
            "text": final_text,
            "reply": final_text,
            "artifacts": artifacts,
            "session_id": sess_id,
            "conversation_id": conv_id,
            "title": session.title,
        }
