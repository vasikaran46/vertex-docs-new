"""Local-only Ollama client (Qwen 2.5 3B chat, BGE-M3 embeddings, bharat-tanglish).

All calls go to the Ollama server on this machine. Non-local hosts are refused so the
app can never silently fall back to a cloud API.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}


class LocalModelError(Exception):
    """A local model or the Ollama server is unavailable or failed."""


def setting(name: str, default: str = "") -> str:
    """Environment first, then backend/.env (so .env edits apply without a restart)."""
    value = os.getenv(name, "").strip()
    if value:
        return value
    if not os.getenv("VERTEX_IGNORE_ENV_FILE"):
        try:
            from dotenv import dotenv_values

            file_value = dotenv_values(ENV_FILE).get(name)
            if file_value and str(file_value).strip():
                return str(file_value).strip()
        except Exception:  # pragma: no cover
            pass
    return default


def assert_local_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host not in LOCAL_HOSTS and not host.endswith(".localhost"):
        raise LocalModelError(
            f"Refusing to use non-local AI endpoint '{host}'. Vertex Docs runs fully offline; point OLLAMA_BASE_URL at the local Ollama server."
        )
    return url


def ollama_base() -> str:
    configured = (setting("OLLAMA_BASE_URL") or setting("LLM_BASE_URL") or "").strip()
    base = (configured or "http://127.0.0.1:11434").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    base = base.replace("://localhost", "://127.0.0.1")
    host = (urlparse(base).hostname or "").lower()
    if host not in LOCAL_HOSTS and not host.endswith(".localhost"):
        logger.warning("Ignoring non-local AI endpoint %r (offline-only). Falling back to local Ollama.", host or configured)
        base = "http://127.0.0.1:11434"
    return base


def chat_model() -> str:
    return setting("OLLAMA_MODEL") or setting("OLLAMA_CHAT_MODEL") or setting("LLM_MODEL") or "qwen2.5:3b"


def embed_model() -> str:
    return setting("OLLAMA_EMBEDDING_MODEL") or setting("OLLAMA_EMBED_MODEL") or "bge-m3:latest"


def tanglish_model() -> str:
    return setting("OLLAMA_TANGLISH_MODEL") or "bharat-tanglish:latest"


def timeout() -> float:
    try:
        return float(setting("LLM_TIMEOUT_SECONDS", "300"))
    except ValueError:
        return 300.0


def num_ctx() -> int:
    try:
        return int(setting("OLLAMA_NUM_CTX", "8192"))
    except ValueError:
        return 8192


async def list_models(client_timeout: float = 5.0) -> list[str]:
    try:
        async with httpx.AsyncClient(timeout=client_timeout) as client:
            resp = await client.get(ollama_base() + "/api/tags")
            resp.raise_for_status()
            return [m.get("name", "") for m in resp.json().get("models", [])]
    except httpx.HTTPError as error:
        raise LocalModelError(f"Ollama is not running at {ollama_base()} ({error.__class__.__name__}). Start Ollama.") from error


def model_installed(name: str, installed: list[str]) -> bool:
    if name in installed:
        return True
    if ":" not in name:
        return f"{name}:latest" in installed
    return False


def _options(temperature: float | None) -> dict[str, Any]:
    opts: dict[str, Any] = {"num_ctx": num_ctx(), "repeat_penalty": 1.1, "num_predict": 1500}
    if temperature is not None:
        opts["temperature"] = temperature
    return opts


def _error_from_response(resp: httpx.Response, model: str) -> LocalModelError:
    try:
        detail = resp.json().get("error", "")
    except ValueError:
        detail = resp.text[:200]
    if resp.status_code == 404 or "not found" in str(detail).lower():
        return LocalModelError(f"Local model '{model}' is not installed in Ollama. Run: ollama pull {model}")
    return LocalModelError(f"Ollama error for '{model}' (HTTP {resp.status_code}): {detail}")


async def chat_complete(
    messages: list[dict[str, Any]],
    model: str | None = None,
    temperature: float | None = 0.3,
) -> str:
    model = model or chat_model()
    payload = {"model": model, "messages": messages, "stream": False, "options": _options(temperature)}
    try:
        async with httpx.AsyncClient(timeout=timeout()) as client:
            resp = await client.post(ollama_base() + "/api/chat", json=payload)
    except httpx.HTTPError as error:
        raise LocalModelError(f"Could not reach Ollama at {ollama_base()} ({error.__class__.__name__}). Is Ollama running?") from error
    if resp.status_code != 200:
        raise _error_from_response(resp, model)
    content = (resp.json().get("message") or {}).get("content", "").strip()
    if not content:
        raise LocalModelError(f"Local model '{model}' returned an empty response.")
    return content


async def chat_stream(
    messages: list[dict[str, Any]],
    model: str | None = None,
    temperature: float | None = 0.3,
) -> AsyncIterator[str]:
    """Yield tokens as Ollama generates them. Closing the generator aborts generation."""
    model = model or chat_model()
    payload = {"model": model, "messages": messages, "stream": True, "options": _options(temperature)}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout(), connect=10)) as client:
            async with client.stream("POST", ollama_base() + "/api/chat", json=payload) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise _error_from_response(resp, model)
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if data.get("error"):
                        raise LocalModelError(f"Ollama error: {data['error']}")
                    token = (data.get("message") or {}).get("content", "")
                    if token:
                        yield token
                    if data.get("done"):
                        return
        raise LocalModelError("The local model stream ended before completion. Try again.")
    except httpx.HTTPError as error:
        raise LocalModelError(f"Could not reach Ollama at {ollama_base()} ({error.__class__.__name__}). Is Ollama running?") from error


async def embed(texts: list[str], model: str | None = None) -> list[list[float]]:
    if not texts:
        return []
    model = model or embed_model()
    try:
        async with httpx.AsyncClient(timeout=timeout()) as client:
            resp = await client.post(ollama_base() + "/api/embed", json={"model": model, "input": texts})
    except httpx.HTTPError as error:
        raise LocalModelError(f"Could not reach Ollama for embeddings ({error.__class__.__name__}).") from error
    if resp.status_code != 200:
        raise _error_from_response(resp, model)
    vectors = resp.json().get("embeddings") or []
    if len(vectors) != len(texts):
        raise LocalModelError("Embedding count does not match input count.")
    return vectors


async def inspect_adapter(model: str, base: str) -> dict[str, Any]:
    """Check whether an Ollama model really carries a LoRA adapter (vs. the base weights + a prompt)."""
    async with httpx.AsyncClient(timeout=15) as client:
        a = await client.post(ollama_base() + "/api/show", json={"model": model})
        b = await client.post(ollama_base() + "/api/show", json={"model": base})
    if a.status_code != 200:
        raise LocalModelError(f"Model {model} not found in Ollama.")
    mf = a.json().get("modelfile", "")
    base_mf = b.json().get("modelfile", "") if b.status_code == 200 else ""
    from_line = next((l for l in mf.splitlines() if l.startswith("FROM ")), "")
    base_from = next((l for l in base_mf.splitlines() if l.startswith("FROM ")), "")
    has_adapter = any(l.startswith("ADAPTER ") for l in mf.splitlines())
    return {"has_adapter": has_adapter, "same_weights_as_base": bool(from_line) and from_line == base_from}
