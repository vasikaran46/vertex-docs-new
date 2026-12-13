"""Translation engine.

The Language Bridge tries the providers in this order:

* ``gemini`` - Google Gemini with up to three API keys (key 1 -> key 2 -> key 3);
  enabled with ``GEMINI_ENABLED`` / ``GEMINI_API_KEYS``
* ``mymemory`` - optional MyMemory provider with the same 3-key fallback
* ``indictrans`` - local AI4Bharat IndicTrans2 service (WSL, backend/services/indictrans2_server.py)
* ``bharat_tanglish`` - local Tanglish model in Ollama
* ``llm`` - local Qwen 2.5 via Ollama (the fallback when the cloud providers and IndicTrans2 cannot translate)

When Gemini fails (quota, invalid key, blocked answer) the next key is tried, then
MyMemory when enabled, then the local engines, so the answer is still produced by
Qwen / IndicTrans2 instead of being lost.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from . import gemini, language_service, mymemory

logger = logging.getLogger(__name__)

DEFAULT_ORDER = "indictrans,llm"
# Kept for API compatibility with routers/translation.py.
GOOGLE_CODES: dict[str, str] = {}
FLORES_CODES = {code: lang.flores for code, lang in language_service.LANGUAGES.items() if lang.flores}
ARGOS_CODES: set[str] = set()


class ProviderUnavailable(Exception):
    """Provider is not configured or cannot handle this language pair."""


class ProviderFailed(Exception):
    """Provider is configured but the call failed."""


@dataclass
class EngineResult:
    translation: str
    provider: str
    warnings: list[str] = field(default_factory=list)
    detected_source: str | None = None


def setting(name: str, default: str = "") -> str:
    from .local_llm import setting as _setting

    return _setting(name, default)


def provider_order() -> list[str]:
    order = ["gemini"] if gemini.enabled() else []
    if mymemory.enabled():
        order.append("mymemory")
    return order + ["indictrans", "bharat_tanglish", "llm"]


def configured_providers() -> list[str]:
    providers: list[str] = []
    if gemini.is_available():
        providers.append("gemini")
    if mymemory.is_available():
        providers.append("mymemory")
    return providers + ["indictrans"]


# --------------------------------------------------------------------------- tanglish
_TAMIL_TO_LATIN = {
    "அ": "a", "ஆ": "aa", "இ": "i", "ஈ": "ee", "உ": "u", "ஊ": "oo", "எ": "e", "ஏ": "ae", "ஐ": "ai",
    "ஒ": "o", "ஓ": "oa", "ஔ": "au", "ஃ": "h",
    "க": "k", "ங": "ng", "ச": "s", "ஞ": "nj", "ட": "t", "ண": "n", "த": "th", "ந": "n", "ப": "p",
    "ம": "m", "ய": "y", "ர": "r", "ல": "l", "வ": "v", "ழ": "zh", "ள": "l", "ற": "r", "ன": "n",
    "ஜ": "j", "ஷ": "sh", "ஸ": "s", "ஹ": "h",
}
_VOWEL_SIGNS = {
    "ா": "aa", "ி": "i", "ீ": "ee", "ு": "u", "ூ": "oo", "ெ": "e", "ே": "ae", "ை": "ai", "ொ": "o", "ோ": "oa", "ௌ": "au",
}
_PULLI = "்"


def tamil_to_latin(text: str) -> str:
    """Readable Latin-letter Tamil ('Tanglish' style) transliteration; non-Tamil characters pass through."""
    out: list[str] = []
    chars = list(text)
    for index, ch in enumerate(chars):
        if ch in _TAMIL_TO_LATIN:
            base = _TAMIL_TO_LATIN[ch]
            nxt = chars[index + 1] if index + 1 < len(chars) else ""
            if ch in "அஆஇஈஉஊஎஏஐஒஓஔஃ":
                out.append(base)
            elif nxt in _VOWEL_SIGNS or nxt == _PULLI:
                out.append(base)  # vowel sign / pulli follows and decides the vowel
            else:
                out.append(base + "a")
        elif ch in _VOWEL_SIGNS:
            out.append(_VOWEL_SIGNS[ch])
        elif ch == _PULLI:
            continue
        else:
            out.append(ch)
    return re.sub(r"\s+\n", "\n", "".join(out))


# --------------------------------------------------------------------------- public API
async def translate_with_providers(text: str, source: str, target: str) -> EngineResult | None:
    """Translate with local engines only. Raises ProviderFailed with a clear reason when they cannot."""
    if source != "auto" and source not in language_service.LANGUAGES:
        raise ProviderFailed(f"Language '{source}' is not supported offline.")
    if target not in language_service.LANGUAGES:
        raise ProviderFailed(f"Language '{target}' is not supported offline.")
    detected = language_service.detect_language(text) if source == "auto" else None
    src = detected or source
    if src == "ta" and target == "tanglish":
        return EngineResult(translation=tamil_to_latin(text), provider="transliteration", detected_source=detected)

    # Language Bridge: Gemini keys first (key 1 -> 2 -> 3), then optional MyMemory,
    # then the local engines (IndicTrans2 / Qwen fallback).
    cloud_warnings: list[str] = []
    if gemini.is_available() and src != target:
        try:
            translated = await gemini.translate(text, src, target)
            return EngineResult(translation=translated, provider="gemini", detected_source=detected)
        except gemini.GeminiUnavailable as error:
            cloud_warnings.append(f"Gemini failed ({error}); used the next provider.")
            logger.warning(cloud_warnings[-1])

    if mymemory.is_available() and src != target:
        try:
            translated = await mymemory.translate(text, src, target)
            return EngineResult(translation=translated, provider="mymemory", warnings=cloud_warnings,
                                detected_source=detected)
        except mymemory.MyMemoryUnavailable as error:
            cloud_warnings.append(f"MyMemory failed ({error}); used the local engine (Qwen/IndicTrans2).")
            logger.warning(cloud_warnings[-1])

    try:
        result = await language_service.translate(text, src, target)
    except language_service.TranslationUnavailable as error:
        raise ProviderFailed(str(error)) from error
    except Exception as error:  # LocalModelError etc.
        raise ProviderFailed(f"Local translation failed: {error}") from error
    warnings = cloud_warnings + list(result.warnings)
    if result.engine == "none" and src == target:
        warnings.append("Source and target language are the same.")
    return EngineResult(translation=result.text, provider=result.engine, warnings=warnings, detected_source=detected)


SUPPORTED_PAIRS_NOTE = {
    "gemini": "Cloud translation with up to three Gemini API keys (key 1 -> key 2 -> key 3). Failures fall back to MyMemory/local Qwen.",
    "mymemory": "Cloud translation with up to three MyMemory API keys (3-key fallback). Unsupported pairs use the local engines.",
    "indictrans": "English -> Tamil, Hindi, Telugu, Malayalam, Kannada, Bengali, Marathi, Gujarati, Punjabi, Odia, Assamese (local IndicTrans2).",
    "bharat_tanglish": "Tanglish output (local Tanglish model in Ollama).",
    "llm": "Indic -> English and other directions IndicTrans2 does not cover (local Qwen 2.5).",
}


async def probe_providers(sample: str = "Hello, how are you?", target: str = "hi") -> list[dict]:
    """Really call each translation engine once and report whether it works."""
    from . import local_llm

    report: list[dict] = []
    gm_status = gemini.status()
    gm_entry = {"provider": "gemini", "configured": bool(gm_status["available"]),
                "working": None, "keys_configured": gm_status["keys_configured"],
                "model": gm_status["model"],
                "detail": ("Enabled; probing the first working API key." if gm_status["available"]
                           else "Disabled. Set GEMINI_ENABLED=true and add GEMINI_API_KEYS."),
                "supports": SUPPORTED_PAIRS_NOTE["gemini"]}
    if gm_status["available"]:
        probe = await gemini.probe(sample, target)
        gm_entry["working"] = bool(probe.get("working"))
        gm_entry["detail"] = probe.get("detail", "")
        gm_entry["sample"] = probe.get("sample", "")
    report.append(gm_entry)

    mm_status = mymemory.status()
    mm_entry = {"provider": "mymemory", "configured": bool(mm_status["available"]),
                "working": None, "keys_configured": mm_status["keys_configured"],
                "anonymous": mm_status["anonymous"],
                "detail": ("Enabled; probing the first working API key." if mm_status["available"]
                           else "Disabled. Set MYMEMORY_ENABLED=true and add MYMEMORY_API_KEYS."),
                "supports": SUPPORTED_PAIRS_NOTE["mymemory"]}
    if mm_status["available"]:
        probe = await mymemory.probe(sample, target)
        mm_entry["working"] = bool(probe.get("working"))
        mm_entry["detail"] = probe.get("detail", "")
        mm_entry["sample"] = probe.get("sample", "")
    report.append(mm_entry)

    health = await language_service.indictrans_health()
    entry = {"provider": "indictrans", "configured": bool(health.get("available")), "working": False,
             "detail": health.get("error", ""), "sample": "", "supports": SUPPORTED_PAIRS_NOTE["indictrans"]}
    if health.get("available"):
        try:
            out = await language_service._translate_markdown_indictrans(sample, "en", target)
            entry["working"] = bool(out.strip()) and out.strip().lower() != sample.lower()
            entry["sample"] = out[:80]
            entry["detail"] = "Working." if entry["working"] else "Returned an empty or unchanged result."
        except Exception as error:
            entry["detail"] = str(error)
    report.append(entry)
    try:
        installed = await local_llm.list_models()
        for name, model in (("bharat_tanglish", local_llm.tanglish_model()), ("llm", local_llm.chat_model())):
            ok = local_llm.model_installed(model, installed)
            report.append({"provider": name, "configured": ok, "working": None, "model": model,
                           "detail": "Installed in Ollama." if ok else f"Model {model} not installed.",
                           "supports": SUPPORTED_PAIRS_NOTE[name]})
    except local_llm.LocalModelError as error:
        report.append({"provider": "llm", "configured": False, "working": False, "detail": str(error), "supports": SUPPORTED_PAIRS_NOTE["llm"]})
    return report


def split_text(text: str, limit: int = 4500) -> list[str]:
    """Split on paragraph / line / sentence / space boundaries so no chunk is larger than ``limit``."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            for separator in ("\n\n", "\n", ". ", "। ", " "):
                cut = text.rfind(separator, start + limit // 2, end)
                if cut != -1:
                    end = cut + len(separator)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        start = end
    return chunks
