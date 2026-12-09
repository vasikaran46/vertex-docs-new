import os
from typing import Any


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def get_llm_config() -> dict[str, Any]:
    """
    Centralized configuration for LLM provider, base URL, API key, model, and temperature.
    Supports OpenRouter, Groq, Gemini, Ollama, and generic OpenAI-compatible providers.
    Reads from environment variables with sensible defaults.
    Never exposes or logs raw keys.
    """
    # 1. API Key resolution (check specific keys first, then fallback to LLM_API_KEY)
    groq_key = _env("GROQ_API_KEY")
    openrouter_key = _env("OPENROUTER_API_KEY")
    gemini_key = _env("GEMINI_API_KEY")
    generic_key = _env("LLM_API_KEY")

    # 2. Base URL & Provider detection
    configured_provider = _env("LLM_PROVIDER").lower()
    ollama_base = _env("OLLAMA_BASE_URL").rstrip("/")
    ollama_model = _env("OLLAMA_MODEL")
    configured_base = _env("LLM_BASE_URL").rstrip("/")
    configured_model = _env("LLM_MODEL")

    key = ""
    provider = "openrouter"
    base_url = "https://openrouter.ai/api/v1"
    model = "openai/gpt-4o-mini"

    if configured_provider == "ollama" or (ollama_base and not configured_provider and not configured_base):
        provider = "ollama"
        key = generic_key or "ollama"
        base = configured_base or ollama_base or "http://localhost:11434"
        # Ollama OpenAI-compatible endpoint lives at /v1
        base_url = base if base.endswith("/v1") else base.rstrip("/") + "/v1"
        model = configured_model or ollama_model or "qwen2.5:3b"
    elif configured_provider == "groq" or (not configured_provider and (groq_key or "groq.com" in configured_base)):
        provider = "groq"
        key = groq_key or generic_key
        base_url = configured_base or "https://api.groq.com/openai/v1"
        model = configured_model or "llama-3.3-70b-versatile"
    elif configured_provider == "gemini" or (not configured_provider and (gemini_key or "googleapis.com" in configured_base)):
        provider = "gemini"
        key = gemini_key or generic_key
        base_url = configured_base or "https://generativelanguage.googleapis.com/v1beta/openai"
        model = configured_model or "gemini-2.0-flash"
    elif configured_provider == "openrouter" or (not configured_provider and (openrouter_key or generic_key.startswith("sk-or-") or "openrouter.ai" in configured_base)):
        provider = "openrouter"
        key = openrouter_key or generic_key
        base_url = configured_base or "https://openrouter.ai/api/v1"
        model = configured_model or "openai/gpt-4o-mini"
    else:
        # Generic / OpenAI-compatible (includes local Ollama via LLM_BASE_URL)
        provider = configured_provider or "openai"
        key = generic_key or openrouter_key or groq_key or gemini_key
        base_url = configured_base or (ollama_base + "/v1" if ollama_base else "https://api.openai.com/v1")
        model = configured_model or ollama_model or "gpt-4o-mini"
        if provider == "ollama" and not key:
            key = "ollama"
        # If pointing at local ollama without explicit provider, keep it usable
        if "11434" in base_url and not key:
            key = "ollama"

    # Temperature
    try:
        temperature = float(_env("LLM_TEMPERATURE", "0.3"))
    except (ValueError, TypeError):
        temperature = 0.3

    # Timeout
    try:
        timeout = float(_env("LLM_TIMEOUT_SECONDS", "60"))
    except (ValueError, TypeError):
        timeout = 60.0

    return {
        "provider": provider,
        "key": key,
        "base_url": base_url,
        "model": model,
        "temperature": temperature,
        "timeout": timeout,
        "is_configured": bool(key),
    }


def get_embedding_config() -> dict[str, Any]:
    """Configuration for local embedding generation (Ollama / BGE-M3 by default)."""
    base = _env("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    # normalize: allow either http://host:11434 or http://host:11434/v1
    if base.endswith("/v1"):
        base = base[:-3]
    model = _env("OLLAMA_EMBEDDING_MODEL", "bge-m3:latest") or "bge-m3:latest"
    try:
        timeout = float(_env("OLLAMA_EMBED_TIMEOUT_SECONDS", "60"))
    except (ValueError, TypeError):
        timeout = 60.0
    return {"base_url": base, "model": model, "timeout": timeout}


def get_fallback_models(primary_model: str, provider: str) -> list[str]:
    """
    Returns an ordered list of fallback models for the given provider.
    """
    models = [primary_model]
    if provider == "openrouter":
        fallbacks = [
            "openai/gpt-4o-mini",
            "google/gemini-2.0-flash-001",
            "meta-llama/llama-3.3-70b-instruct",
            "meta-llama/llama-3.1-8b-instruct:free",
        ]
        for f in fallbacks:
            if f not in models:
                models.append(f)
    elif provider == "groq":
        fallbacks = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "mixtral-8x7b-32768",
        ]
        for f in fallbacks:
            if f not in models:
                models.append(f)
    elif provider == "gemini":
        fallbacks = [
            "gemini-2.0-flash",
            "gemini-1.5-flash",
            "gemini-1.5-pro",
        ]
        for f in fallbacks:
            if f not in models:
                models.append(f)
    return models
