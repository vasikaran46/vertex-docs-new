"""Local AI utility APIs (all offline): language detection, translation, OCR,
embeddings and semantic retrieval. Authenticated like the rest of the API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import language_service, local_llm
from ..chatbot.attachments import extract_structured, get_attachment, get_conversation_attachments, segments_to_text
from ..database import get_db
from ..rag_service import retrieve_attachments
from ..security import current_user
from .models_health import collect_health

router = APIRouter(prefix="/api/local-ai", tags=["Local AI (offline)"])


class TranslateIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    source_language: str = "auto"
    target_language: str


class DetectIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class EmbedIn(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=64)


class RetrieveIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    attachment_ids: list[str] = Field(default_factory=list)
    session_id: int | None = None
    top_k: int = Field(default=6, ge=1, le=20)


@router.get("/health")
async def local_ai_health(deep: bool = False):
    return await collect_health(deep=deep)


@router.get("/languages")
def supported_languages():
    return [
        {"code": lang.code, "name": lang.name, "native": lang.native, "flores": lang.flores}
        for lang in language_service.LANGUAGES.values()
    ]


@router.post("/detect-language")
def detect_language(body: DetectIn, u=Depends(current_user)):
    code = language_service.detect_language(body.text)
    return {"language": code, "name": language_service.language_name(code)}


@router.post("/translate")
async def translate(body: TranslateIn, u=Depends(current_user)):
    if body.target_language not in language_service.LANGUAGES:
        raise HTTPException(422, f"Unsupported target language '{body.target_language}'.")
    src = body.source_language if body.source_language != "auto" else language_service.detect_language(body.text)
    try:
        result = await language_service.translate(body.text, src, body.target_language)
    except language_service.TranslationUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except local_llm.LocalModelError as error:
        raise HTTPException(503, str(error)) from error
    return {"translation": result.text, "engine": result.engine, "warnings": result.warnings,
            "source_language": src, "target_language": body.target_language}


@router.post("/embed")
async def embed(body: EmbedIn, u=Depends(current_user)):
    try:
        vectors = await local_llm.embed(body.texts)
    except local_llm.LocalModelError as error:
        raise HTTPException(503, str(error)) from error
    return {"model": local_llm.embed_model(), "dimension": len(vectors[0]) if vectors else 0, "embeddings": vectors}


@router.post("/retrieve")
async def retrieve(body: RetrieveIn, db: Session = Depends(get_db), u=Depends(current_user)):
    records = [get_attachment(a, u.id) for a in body.attachment_ids]
    if body.session_id is not None:
        records += get_conversation_attachments(body.session_id, u.id)
    if not records:
        raise HTTPException(400, "Give attachment_ids or a session_id that has documents.")
    unique = list({r["id"]: r for r in records}.values())
    try:
        passages = await retrieve_attachments(db, owner_id=u.id, records=unique, queries=[body.question], top_k=body.top_k)
    except local_llm.LocalModelError as error:
        raise HTTPException(503, str(error)) from error
    return {"model": local_llm.embed_model(), "passages": passages}


@router.post("/ocr")
async def ocr(file: UploadFile = File(...), language: str | None = Form(None), u=Depends(current_user)):
    """Extract text (with local Tesseract OCR for images / scanned pages) without storing the file."""
    content = await file.read(50 * 1024 * 1024 + 1)
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(413, "Files must be 50 MB or smaller.")
    result = await run_in_threadpool(extract_structured, file.filename or "upload", content,
                                     language if language in language_service.LANGUAGES else None)
    return {"text": segments_to_text(result["segments"]), "pages": result["segments"], "ocr_pages": result["ocr_pages"],
            "tables": result["tables"], "warnings": result["warnings"]}


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...), language: str | None = Form(None), u=Depends(current_user)):
    """Offline speech-to-text with a local faster-whisper model (audio never leaves this computer)."""
    from .. import speech_service

    audio = await file.read(25 * 1024 * 1024 + 1)
    if not audio:
        raise HTTPException(400, "No audio was recorded.")
    if len(audio) > 25 * 1024 * 1024:
        raise HTTPException(413, "Recordings must be 25 MB or smaller.")
    suffix = "." + (file.filename or "audio.webm").rsplit(".", 1)[-1][:5]
    try:
        return await run_in_threadpool(speech_service.transcribe, audio, suffix, language)
    except speech_service.SpeechUnavailable as error:
        raise HTTPException(503, str(error)) from error
