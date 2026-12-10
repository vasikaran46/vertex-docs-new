"""LLM / embedding configuration for the chatbot.

Vertex Docs is strictly offline: the only supported provider is the local Ollama
server. Cloud providers (OpenRouter, Groq, Gemini, OpenAI) were removed so the
assistant can never silently fall back to an online API.
"""

from typing import Any

from .. import local_llm


def get_llm_config() -> dict[str, Any]:
    try:
        base_url = local_llm.ollama_base() + "/v1"
        error = None
    except local_llm.LocalModelError as exc:  # non-local URL configured
        base_url = ""
        error = str(exc)
    try:
        temperature = float(local_llm.setting("LLM_TEMPERATURE", "0.3"))
    except ValueError:
        temperature = 0.3
    return {
        "provider": "ollama",
        "key": "ollama",
        "base_url": base_url,
        "model": local_llm.chat_model(),
        "temperature": temperature,
        "timeout": local_llm.timeout(),
        "is_configured": error is None,
        "error": error,
    }


def get_embedding_config() -> dict[str, Any]:
    return {"base_url": local_llm.ollama_base(), "model": local_llm.embed_model(), "timeout": local_llm.timeout()}


def get_fallback_models(primary_model: str, provider: str) -> list[str]:
    """Local only: no cloud fallbacks."""
    return [primary_model]
