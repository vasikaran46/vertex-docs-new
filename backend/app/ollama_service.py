"""
Local Ollama integration for Vertex Docs.

Models:
- Qwen2.5 3B: chat, summarization and document Q&A
- BGE-M3: multilingual embeddings
- Bharat-Tanglish: Tanglish translation
"""

import os
import math
import httpx

from dotenv import dotenv_values
from pathlib import Path


ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
ENV_VALUES = dotenv_values(ENV_PATH)


def get_setting(name: str, default: str = "") -> str:
    return str(
        os.getenv(name)
        or ENV_VALUES.get(name)
        or default
    ).strip()


OLLAMA_URL = get_setting(
    "OLLAMA_BASE_URL",
    "http://127.0.0.1:11434"
).rstrip("/")

CHAT_MODEL = get_setting(
    "OLLAMA_CHAT_MODEL",
    "qwen2.5:3b"
)

EMBED_MODEL = get_setting(
    "OLLAMA_EMBED_MODEL",
    "bge-m3:latest"
)

TANGLISH_MODEL = get_setting(
    "OLLAMA_TANGLISH_MODEL",
    "bharat-tanglish:latest"
)

TIMEOUT = float(get_setting("OLLAMA_TIMEOUT", "240"))


class OllamaError(Exception):
    """Raised when the local Ollama service fails."""


async def get_available_models():
    """Return models currently installed in Ollama."""

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{OLLAMA_URL}/api/tags"
            )

            response.raise_for_status()

            data = response.json()

            return [
                model["name"]
                for model in data.get("models", [])
            ]

    except httpx.HTTPError as error:
        raise OllamaError(
            f"Cannot connect to Ollama: {error}"
        ) from error


async def chat(
    prompt: str,
    system: str = "You are a helpful AI assistant.",
    model: str | None = None
) -> str:
    """Generate a response using Qwen or another Ollama chat model."""

    selected_model = model or CHAT_MODEL

    if not prompt.strip():
        raise ValueError("Prompt cannot be empty.")

    payload = {
        "model": selected_model,
        "messages": [
            {
                "role": "system",
                "content": system
            },
            {
                "role": "user",
                "content": prompt
            }
        ],
        "stream": False,
        "options": {
            "temperature": 0.3
        }
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:

            response = await client.post(
                f"{OLLAMA_URL}/api/chat",
                json=payload
            )

            response.raise_for_status()

            result = response.json()

            answer = (
                result.get("message", {})
                .get("content", "")
                .strip()
            )

            if not answer:
                raise OllamaError(
                    "Ollama returned an empty response."
                )

            return answer

    except httpx.HTTPError as error:
        raise OllamaError(
            f"Qwen request failed: {error}"
        ) from error


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """Generate multilingual embeddings using BGE-M3."""

    if not texts:
        return []

    payload = {
        "model": EMBED_MODEL,
        "input": texts
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:

            response = await client.post(
                f"{OLLAMA_URL}/api/embed",
                json=payload
            )

            response.raise_for_status()

            result = response.json()

            embeddings = result.get("embeddings", [])

            if len(embeddings) != len(texts):
                raise OllamaError(
                    "Embedding count does not match input count."
                )

            return embeddings

    except httpx.HTTPError as error:
        raise OllamaError(
            f"BGE-M3 embedding failed: {error}"
        ) from error


def cosine_similarity(
    first: list[float],
    second: list[float]
) -> float:

    dot = sum(a * b for a, b in zip(first, second))

    norm_a = math.sqrt(sum(a * a for a in first))
    norm_b = math.sqrt(sum(b * b for b in second))

    if not norm_a or not norm_b:
        return 0.0

    return dot / (norm_a * norm_b)


async def semantic_search(
    question: str,
    passages: list[str],
    top_k: int = 4
) -> list[dict]:

    if not passages:
        return []

    vectors = await embed_texts(
        [question] + passages
    )

    query_vector = vectors[0]

    results = []

    for index, passage in enumerate(passages):

        score = cosine_similarity(
            query_vector,
            vectors[index + 1]
        )

        results.append({
            "passage": passage,
            "score": score
        })

    results.sort(
        key=lambda item: item["score"],
        reverse=True
    )

    return results[:top_k]


async def translate_tanglish(
    text: str,
    source_language: str,
    target_language: str
) -> str:
    """Translate text using Bharat-Tanglish."""

    system = f"""
You are a multilingual translation assistant.

Translate the given text from {source_language}
to {target_language}.

Rules:
1. Preserve the original meaning.
2. Do not explain the translation.
3. Return only the translated text.
4. Preserve names and technical terms.
5. Use natural, conversational language.
"""

    return await chat(
        prompt=text,
        system=system,
        model=TANGLISH_MODEL
    )


async def health_check():

    try:
        models = await get_available_models()

        return {
            "status": "connected",
            "backend": "ollama",
            "url": OLLAMA_URL,
            "models": {
                "qwen": {
                    "name": CHAT_MODEL,
                    "available": CHAT_MODEL in models
                },
                "bge": {
                    "name": EMBED_MODEL,
                    "available": EMBED_MODEL in models
                },
                "tanglish": {
                    "name": TANGLISH_MODEL,
                    "available": TANGLISH_MODEL in models
                }
            }
        }

    except OllamaError as error:

        return {
            "status": "disconnected",
            "error": str(error)
        }