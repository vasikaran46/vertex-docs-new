"""MyMemory translation provider with up to three API keys.

The Language Bridge tries MyMemory first when it is enabled. Every request
walks the configured keys in order: if key 1 hits its quota (or is rejected),
key 2 is used, then key 3. When all keys fail the caller falls back to the
local engines (IndicTrans2 / Qwen), so a translation never silently
disappears.

MyMemory documents ``key`` as the optional API key parameter and ``de`` as the
contact e-mail used for higher anonymous limits. Keys are never returned by
the diagnostics endpoint.
"""

from __future__ import annotations

import logging
import re

import httpx

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "https://api.mymemory.translated.net/get"
MAX_KEYS = 3
MAX_QUERY_BYTES = 480  # MyMemory rejects queries over 500 bytes
SUPPORTED_CODES = {
    "en", "ta", "hi", "te", "ml", "kn", "bn", "mr", "gu", "pa", "or", "as", "sa", "ja", "de", "fr", "es",
}


class MyMemoryUnavailable(Exception):
    """MyMemory could not translate: every key failed or the pair is unsupported."""


class _KeyFailure(Exception):
    """This key is exhausted/rejected; another key may still work."""


class _PairFailure(Exception):
    """The language pair or request is invalid; another key will not help."""


def _setting(name: str, default: str = "") -> str:
    from .local_llm import setting

    return setting(name, default)


def endpoint() -> str:
    return _setting("MYMEMORY_ENDPOINT", DEFAULT_ENDPOINT).rstrip("/")


def api_keys() -> list[str]:
    """Return up to three keys: MYMEMORY_API_KEYS plus the numbered variants."""
    raw = _setting("MYMEMORY_API_KEYS", "")
    keys = [item for item in re.split(r"[\s,;]+", raw) if item]
    for name in ("MYMEMORY_API_KEY", "MYMEMORY_API_KEY_2", "MYMEMORY_API_KEY_3"):
        value = _setting(name, "").strip()
        if value and value not in keys:
            keys.append(value)
    return keys[:MAX_KEYS]


def contact_email() -> str:
    return _setting("MYMEMORY_EMAIL", "").strip()


def _allow_anonymous() -> bool:
    return _setting("MYMEMORY_ALLOW_ANONYMOUS", "false").strip().lower() in {"1", "true", "yes", "on"}


def enabled() -> bool:
    flag = _setting("MYMEMORY_ENABLED", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    if flag in {"0", "false", "no", "off"}:
        return False
    if api_keys():
        return True
    providers = _setting("TRANSLATION_PROVIDERS", "")
    return "mymemory" in {item.strip().lower() for item in providers.split(",")}


def is_available() -> bool:
    """True when MyMemory is enabled and has at least one usable attempt (key or anonymous)."""
    return enabled() and (bool(api_keys()) or _allow_anonymous())


def supports(code: str) -> bool:
    return code in SUPPORTED_CODES


def status() -> dict:
    keys = api_keys()
    return {
        "enabled": enabled(),
        "available": is_available(),
        "keys_configured": len(keys),
        "anonymous": bool(not keys and _allow_anonymous()),
        "endpoint": endpoint(),
    }


def timeout() -> float:
    try:
        return float(_setting("MYMEMORY_TIMEOUT_SECONDS", "20"))
    except ValueError:
        return 20.0


def _split_line(line: str, limit: int = MAX_QUERY_BYTES) -> list[str]:
    """Split one line into UTF-8 byte-limited chunks, preferring word boundaries."""
    pieces: list[str] = []
    remaining = line
    while remaining:
        if len(remaining.encode("utf-8")) <= limit:
            pieces.append(remaining)
            break
        size = 0
        cut = 0
        for character in remaining:
            width = len(character.encode("utf-8"))
            if size + width > limit:
                break
            size += width
            cut += 1
        space = remaining.rfind(" ", 0, cut)
        if space > cut // 2:
            cut = space + 1
        pieces.append(remaining[:cut])
        remaining = remaining[cut:]
    return pieces


async def _call(text: str, src: str, tgt: str, key: str | None) -> str:
    params = {"q": text, "langpair": f"{src}|{tgt}"}
    if key:
        params["key"] = key
    email = contact_email()
    if email:
        params["de"] = email
    async with httpx.AsyncClient(timeout=timeout()) as client:
        response = await client.get(endpoint(), params=params)

    try:
        data = response.json()
    except ValueError as error:
        raise _KeyFailure(f"HTTP {response.status_code} (non-JSON response)") from error

    details = str(data.get("responseDetails") or "").strip()
    upper_details = details.upper()
    try:
        status_code = int(data.get("responseStatus") or response.status_code)
    except (TypeError, ValueError):
        status_code = response.status_code

    quota_problem = (
        bool(data.get("quotaFinished"))
        or "MYMEMORY WARNING" in upper_details
        or "QUOTA" in upper_details
        or "FREE TRANSLATIONS" in upper_details
        or "USAGE LIMIT" in upper_details
        or "INVALID KEY" in upper_details
        or "INVALID API KEY" in upper_details
    )
    pair_problem = "LANGUAGE" in upper_details or "PAIR" in upper_details or "SELECT TWO" in upper_details
    if pair_problem and not quota_problem:
        raise _PairFailure(details or f"HTTP {response.status_code}")
    if response.status_code in {401, 402, 403, 429} or status_code in {401, 402, 403, 429} or quota_problem:
        raise _KeyFailure(details or f"HTTP {response.status_code}")
    if response.status_code >= 400 or status_code != 200:
        raise _KeyFailure(details or f"HTTP {response.status_code}")

    response_data = data.get("responseData")
    translated = response_data.get("translatedText") if isinstance(response_data, dict) else ""
    translated = str(translated or "").strip()
    if not translated:
        raise _KeyFailure("empty translation")
    return translated


async def translate(text: str, src: str, tgt: str) -> str:
    """Translate with the first key that still has quota.

    Raises :class:`MyMemoryUnavailable` when MyMemory is disabled, the pair is
    unsupported, or every configured key failed. The caller then uses the local
    Qwen / IndicTrans2 chain.
    """
    text = text or ""
    if not text.strip():
        return ""
    if not is_available():
        raise MyMemoryUnavailable("MyMemory is not enabled or has no API key.")
    if src not in SUPPORTED_CODES or tgt not in SUPPORTED_CODES or src == tgt:
        raise MyMemoryUnavailable(f"MyMemory does not handle {src} -> {tgt}.")

    keys: list[str | None] = api_keys() or [None]
    used_key = 0
    out_lines: list[str] = []

    for line in text.split("\n"):
        if not line.strip():
            out_lines.append(line)
            continue
        translated_pieces: list[str] = []
        for piece in _split_line(line):
            if not piece.strip():
                translated_pieces.append(piece)
                continue
            translated = ""
            last_error = ""
            for offset in range(len(keys)):
                index = (used_key + offset) % len(keys)
                key = keys[index]
                try:
                    translated = await _call(piece, src, tgt, key)
                except _PairFailure as error:
                    raise MyMemoryUnavailable(str(error)) from error
                except _KeyFailure as error:
                    last_error = str(error)
                    continue
                used_key = index
                break
            if not translated:
                raise MyMemoryUnavailable(
                    "all MyMemory API keys failed" + (f" ({last_error})" if last_error else "")
                )
            if translated.strip().lower() == piece.strip().lower() and src != tgt:
                # MyMemory sometimes echoes the input for unsupported pairs. Short labels
                # and numbers legitimately stay the same, so only fail on real words.
                if sum(1 for character in piece if character.isalpha()) >= 3:
                    raise MyMemoryUnavailable("MyMemory returned the input unchanged.")
            translated_pieces.append(translated)
        out_lines.append(" ".join(part.strip() for part in translated_pieces if part.strip()))

    result = "\n".join(out_lines).strip()
    if not result:
        raise MyMemoryUnavailable("MyMemory returned an empty translation.")
    return result


async def probe(sample: str = "Good morning.", target: str = "hi") -> dict:
    """One real translation used by the diagnostics endpoint (no secret returned)."""
    if not is_available():
        return {"working": False, "detail": "Not configured. Add up to three keys to MYMEMORY_API_KEYS."}
    try:
        out = await translate(sample, "en", target)
    except MyMemoryUnavailable as error:
        return {"working": False, "detail": str(error)}
    except Exception as error:  # network errors are reported, never raised to the UI
        return {"working": False, "detail": f"{error.__class__.__name__}: {error}"}
    return {"working": True, "sample": out[:80], "detail": "Working."}
