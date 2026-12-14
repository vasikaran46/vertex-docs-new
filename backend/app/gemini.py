"""Google Gemini translation provider with up to three API keys.

The Language Bridge tries Gemini first when it is enabled. Every request walks
the configured keys in order (key 1 -> key 2 -> key 3); a key that is out of
quota, revoked or rate-limited is skipped. When all keys fail the caller uses
the configured local Ollama model (qwen2.5:3b), so the translation is not lost.

Preferred key variables are ``LANGUAGE_BRIDGE_API_KEY_1`` / ``_2`` / ``_3``.
Legacy ``GEMINI_API_KEYS`` (comma separated) and numbered ``GEMINI_API_KEY``
variables remain supported for backward compatibility. Key values are never
returned by the diagnostics endpoint or written to logs.
"""

from __future__ import annotations

import logging
import re

import httpx

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
MAX_KEYS = 3
_PREFIX = re.compile(r"^\s*(?:here(?:'s| is) (?:the )?translation|translation)\s*[:\-]\s*", re.IGNORECASE)


class GeminiUnavailable(Exception):
    """Gemini could not translate: every key failed or the request is invalid."""


class _KeyFailure(Exception):
    """This key is exhausted/rejected; another key may still work."""


class _ConfigFailure(Exception):
    """The model or request is invalid; another key will not help."""


def _setting(name: str, default: str = "") -> str:
    from .local_llm import setting

    return setting(name, default)


def api_keys() -> list[str]:
    """Return up to three keys in the required rotation order.

    Priority: LANGUAGE_BRIDGE_API_KEY_1 -> _2 -> _3, then the comma-separated
    list variables, then the legacy numbered Gemini names.
    """
    keys: list[str] = []
    for name in (
        "LANGUAGE_BRIDGE_API_KEY_1",
        "LANGUAGE_BRIDGE_API_KEY_2",
        "LANGUAGE_BRIDGE_API_KEY_3",
    ):
        value = _setting(name, "").strip()
        if value and value not in keys:
            keys.append(value)
    for name in ("LANGUAGE_BRIDGE_API_KEYS", "GEMINI_API_KEYS"):
        raw = _setting(name, "")
        for item in re.split(r"[\s,;]+", raw):
            if item and item not in keys:
                keys.append(item)
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        value = _setting(name, "").strip()
        if value and value not in keys:
            keys.append(value)
    return keys[:MAX_KEYS]


def model() -> str:
    value = _setting("GEMINI_MODEL", DEFAULT_MODEL).strip()
    return value or DEFAULT_MODEL


def endpoint() -> str:
    base = _setting("GEMINI_ENDPOINT", DEFAULT_ENDPOINT).rstrip("/")
    return f"{base}/{model()}:generateContent"


def timeout() -> float:
    try:
        return float(_setting("GEMINI_TIMEOUT_SECONDS", "60"))
    except ValueError:
        return 60.0


def enabled() -> bool:
    flag = _setting("GEMINI_ENABLED", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    if flag in {"0", "false", "no", "off"}:
        return False
    if api_keys():
        return True
    providers = _setting("TRANSLATION_PROVIDERS", "")
    return "gemini" in {item.strip().lower() for item in providers.split(",")}


def is_available() -> bool:
    """Gemini needs a key; there is no anonymous mode."""
    return enabled() and bool(api_keys())


def status() -> dict:
    return {
        "enabled": enabled(),
        "available": is_available(),
        "keys_configured": len(api_keys()),
        "model": model(),
        "endpoint": endpoint(),
    }


def _language_name(code: str) -> str:
    if code == "tanglish":
        return "Tanglish (spoken Tamil written in Latin letters, mixed with common English words)"
    from .language_service import language_name

    try:
        return language_name(code)
    except Exception:  # noqa: BLE001 - unknown codes are forwarded to the model
        return code


def _system_prompt(src: str, tgt: str) -> str:
    target = _language_name(tgt)
    source = _language_name(src) if src != "auto" else "the detected language"
    tanglish_rule = (
        " Use natural spoken Tamil in Latin letters, mixed with common English words; do not use Tamil script."
        if tgt == "tanglish" else ""
    )
    return (
        f"You are a precise translator. Translate the user's text from {source} into {target}. "
        "Translate every sentence, whichever language it is written in. Keep Markdown formatting, numbers, "
        "names and citation markers like [1] unchanged. Preserve paragraphs, line breaks, lists and headings. "
        f"Return only the translation, with no notes or preamble.{tanglish_rule}"
    )


def _error_detail(data: dict, fallback: str) -> str:
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error.get("status") or fallback)
    return fallback


async def _call(text: str, system: str, key: str) -> str:
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {"temperature": 0.1},
    }
    try:
        async with httpx.AsyncClient(timeout=timeout()) as client:
            response = await client.post(endpoint(), params={"key": key}, json=body)
    except httpx.HTTPError as error:
        raise _KeyFailure(f"network error ({error.__class__.__name__})") from error

    try:
        data = response.json()
    except ValueError as error:
        raise _KeyFailure(f"HTTP {response.status_code} (non-JSON response)") from error

    if response.status_code >= 400:
        detail = _error_detail(data, f"HTTP {response.status_code}")
        upper = detail.upper()
        key_problem = (
            response.status_code in {401, 403, 408, 429}
            or response.status_code >= 500
            or "API KEY" in upper
            or "API_KEY" in upper
            or "QUOTA" in upper
            or "RESOURCE_EXHAUSTED" in upper
            or "RATE LIMIT" in upper
            or "PERMISSION_DENIED" in upper
            or "UNAUTHENTICATED" in upper
        )
        if key_problem:
            raise _KeyFailure(detail)
        raise _ConfigFailure(detail)

    feedback = data.get("promptFeedback") or {}
    if feedback.get("blockReason"):
        raise _ConfigFailure(f"prompt blocked ({feedback['blockReason']})")

    candidates = data.get("candidates") or []
    if not candidates:
        raise _KeyFailure("Gemini returned no candidates")
    candidate = candidates[0] or {}
    finish = str(candidate.get("finishReason") or "")
    if finish in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"}:
        raise _ConfigFailure(f"answer blocked ({finish})")
    parts = (candidate.get("content") or {}).get("parts") or []
    output = "".join(
        str(part.get("text") or "") for part in parts if isinstance(part, dict) and not part.get("thought")
    ).strip()
    output = _PREFIX.sub("", output).strip()
    if not output:
        raise _KeyFailure("Gemini returned an empty translation")
    return output


async def translate(text: str, src: str, tgt: str) -> str:
    """Translate with the first Gemini key that still works.

    Raises :class:`GeminiUnavailable` when no key can translate. The caller then
    falls back to local Qwen / IndicTrans2.
    """
    text = text or ""
    if not text.strip():
        return ""
    keys = api_keys()
    if not enabled() or not keys:
        raise GeminiUnavailable("Gemini is not enabled or has no API key.")
    if src == tgt:
        return text

    system = _system_prompt(src, tgt)
    last_error = ""
    for index, key in enumerate(keys):
        try:
            output = await _call(text, system, key)
        except _ConfigFailure as error:
            raise GeminiUnavailable(str(error)) from error
        except _KeyFailure as error:
            last_error = str(error)
            logger.warning("Gemini key %s failed: %s", index + 1, last_error)
            continue
        if output.strip().lower() == text.strip().lower() and sum(1 for c in text if c.isalpha()) >= 3:
            raise GeminiUnavailable("Gemini returned the input unchanged.")
        return output
    raise GeminiUnavailable("all Gemini API keys failed" + (f" ({last_error})" if last_error else ""))


async def probe(sample: str = "Good morning. Please send me the report by tomorrow.", target: str = "hi") -> dict:
    """One real translation used by the diagnostics endpoint (no secret returned)."""
    if not is_available():
        return {"working": False, "detail": "Not configured. Add LANGUAGE_BRIDGE_API_KEY_1/2/3 (or legacy GEMINI_API_KEYS)."}
    try:
        out = await translate(sample, "en", target)
    except GeminiUnavailable as error:
        return {"working": False, "detail": str(error)}
    except Exception as error:  # network errors are reported, never raised to the UI
        return {"working": False, "detail": f"{error.__class__.__name__}: {error}"}
    return {"working": True, "sample": out[:80], "detail": "Working."}
