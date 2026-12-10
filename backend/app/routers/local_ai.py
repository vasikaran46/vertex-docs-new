from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..ollama_service import (
    chat,
    semantic_search,
    translate_tanglish,
    health_check,
    OllamaError
)

router = APIRouter(
    prefix="/api/local-ai",
    tags=["Local AI - Ollama"]
)


class SummarizeRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100000)


class AskRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100000)
    question: str = Field(min_length=1, max_length=5000)
    top_k: int = Field(default=4, ge=1, le=10)


class TranslateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    source_language: str = "English"
    target_language: str = "Tanglish"


def split_into_chunks(text: str, size: int = 900):

    words = text.split()
    chunks = []
    current = []
    current_length = 0

    for word in words:

        if current_length + len(word) + 1 > size:

            chunks.append(" ".join(current))

            current = []
            current_length = 0

        current.append(word)
        current_length += len(word) + 1

    if current:
        chunks.append(" ".join(current))

    return chunks


@router.get("/health")
async def local_ai_health():

    return await health_check()


@router.post("/summarize")
async def summarize_document(request: SummarizeRequest):

    try:

        result = await chat(
            prompt=f"""
Summarize the following document.

Provide:
1. Main topic
2. Important points
3. Key findings
4. Conclusion

Document:

{request.text}
""",
            system="You are an expert document summarization assistant."
        )

        return {
            "success": True,
            "summary": result,
            "model": "qwen2.5:3b"
        }

    except OllamaError as error:

        raise HTTPException(
            status_code=503,
            detail=str(error)
        )


@router.post("/ask")
async def ask_document(request: AskRequest):

    try:

        passages = split_into_chunks(request.text)

        relevant = await semantic_search(
            question=request.question,
            passages=passages,
            top_k=request.top_k
        )

        context = "\n\n".join(
            item["passage"]
            for item in relevant
        )

        answer = await chat(
            prompt=f"""
Answer the question using the document context.

If the answer is not present in the document,
clearly say that it is not available.

DOCUMENT CONTEXT:

{context}

QUESTION:

{request.question}
""",
            system=(
                "You are a document question-answering assistant. "
                "Use the provided context and do not invent facts."
            )
        )

        return {
            "success": True,
            "answer": answer,
            "model": "qwen2.5:3b",
            "retrieval_model": "bge-m3:latest",
            "retrieved_passages": relevant
        }

    except OllamaError as error:

        raise HTTPException(
            status_code=503,
            detail=str(error)
        )


@router.post("/translate-tanglish")
async def tanglish_translation(request: TranslateRequest):

    try:

        translated = await translate_tanglish(
            text=request.text,
            source_language=request.source_language,
            target_language=request.target_language
        )

        return {
            "success": True,
            "original_text": request.text,
            "translated_text": translated,
            "model": "bharat-tanglish:latest"
        }

    except OllamaError as error:

        raise HTTPException(
            status_code=503,
            detail=str(error)
        )