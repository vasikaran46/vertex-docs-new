"""Translation engine.

The Language Bridge tries the providers in this order:

* ``gemini`` - Google Gemini with three API keys: LANGUAGE_BRIDGE_API_KEY_1 ->
  _2 -> _3 (legacy GEMINI_* names still work); enabled with GEMINI_ENABLED.
* ``llm`` - local Qwen 2.5 via Ollama at http://127.0.0.1:11434. This is the
  fallback used only after all three API keys fail.
* ``mymemory`` - optional provider used only when Gemini is not configured.
* ``indictrans`` / ``bharat_tanglish`` - existing local engines used when
  Gemini is not configured (unchanged local-only behavior).

The API always gets first priority. A retryable key failure rotates to the next
key; when all keys fail the local model is used without changing the response
format. Invalid/unsupported requests are not retried with every key.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from . import gemini, language_service, local_llm, mymemory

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
    """Order shown in diagnostics, matching translate_with_providers()."""
    if gemini.is_available():
        return ["gemini", "llm"]
    order = ["mymemory"] if mymemory.is_available() else []
    return order + ["llm", "indictrans", "bharat_tanglish"]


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


# --------------------------------------------------------------------------- local fallback
async def _translate_with_local_qwen(text: str, src: str, tgt: str) -> str:
    """Translate with the configured local Ollama chat model after API keys fail."""
    model = local_llm.chat_model()
    try:
        installed = await local_llm.list_models()
    except local_llm.LocalModelError as error:
        raise ProviderFailed(f"Local Ollama fallback unavailable: {error}") from error
    if not local_llm.model_installed(model, installed):
        raise ProviderFailed(
            f"Local fallback model '{model}' is not installed in Ollama. Run: ollama pull {model}"
        )
    try:
        output = await language_service._qwen_translate(text, src, tgt, model=model)
    except Exception as error:  # noqa: BLE001 - report any local failure clearly
        raise ProviderFailed(f"Local Ollama fallback failed: {error}") from error
    output = (output or "").strip()
    if not output:
        raise ProviderFailed("Local Ollama fallback returned an empty translation.")
    return output


# --------------------------------------------------------------------------- public API
async def translate_with_providers(text: str, source: str, target: str) -> EngineResult | None:
    """Translate API-first (Gemini key 1 -> 2 -> 3), then local Ollama fallback.

    Raises ProviderFailed with a clear reason when no provider can translate.
    """
    if source != "auto" and source not in language_service.LANGUAGES:
        raise ProviderFailed(f"Language '{source}' is not supported offline.")
    if target not in language_service.LANGUAGES:
        raise ProviderFailed(f"Language '{target}' is not supported offline.")
    detected = language_service.detect_language(text) if source == "auto" else None
    src = detected or source
    if src == target:
        return EngineResult(
            translation=text,
            provider="none",
            warnings=["Source and target language are the same."],
            detected_source=detected,
        )

    warnings: list[str] = []
    gemini_configured = gemini.is_available()

    # Language Bridge priority: Gemini key 1 -> key 2 -> key 3 -> local Ollama.
    if gemini_configured:
        try:
            translated = await gemini.translate(text, src, target)
            return EngineResult(translation=translated, provider="gemini", detected_source=detected)
        except gemini.GeminiUnavailable as error:
            message = f"Gemini failed ({error}); using the local model."
            warnings.append(message)
            logger.warning(message)
        # All API keys failed: go straight to the local Ollama fallback. MyMemory is
        # intentionally skipped here so the required priority order is preserved.
    elif mymemory.is_available():
        try:
            translated = await mymemory.translate(text, src, target)
            return EngineResult(translation=translated, provider="mymemory", warnings=warnings,
                                detected_source=detected)
        except mymemory.MyMemoryUnavailable as error:
            message = f"MyMemory failed ({error}); using the local model."
            warnings.append(message)
            logger.warning(message)

    # Fallback: verify Ollama and use the configured local model (qwen2.5:3b).
    try:
        translated = await _translate_with_local_qwen(text, src, target)
        return EngineResult(
            translation=translated,
            provider="qwen2.5 (local)",
            warnings=warnings,
            detected_source=detected,
        )
    except ProviderFailed as qwen_error:
        warnings.append(str(qwen_error))
        logger.warning(qwen_error)

    # When no API was configured, preserve the existing local engine chain.
    # With API keys configured, the required fallback is Ollama only: if Ollama
    # is unavailable, return a clear error instead of silently trying another API.
    if not gemini_configured:
        if src == "ta" and target == "tanglish":
            return EngineResult(
                translation=tamil_to_latin(text),
                provider="transliteration",
                warnings=warnings,
                detected_source=detected,
            )
        try:
            result = await language_service.translate(text, src, target)
        except language_service.TranslationUnavailable as error:
            raise ProviderFailed("; ".join(warnings + [str(error)])) from error
        except Exception as error:  # LocalModelError etc.
            raise ProviderFailed("; ".join(warnings + [f"Local translation failed: {error}"])) from error
        return EngineResult(
            translation=result.text,
            provider=result.engine,
            warnings=warnings + list(result.warnings),
            detected_source=detected,
        )

    raise ProviderFailed("; ".join(warnings))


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
                           else "Disabled. Set GEMINI_ENABLED=true and add LANGUAGE_BRIDGE_API_KEY_1/2/3."),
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
