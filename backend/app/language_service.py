"""Offline language detection and translation routing for Vertex Docs.

Everything here runs locally:

* Detection is script/keyword based (Unicode blocks + Tanglish/Marathi/Assamese markers).
* English -> Indic translation uses the local IndicTrans2 service (WSL, see
  backend/services/indictrans2_server.py).
* Indic -> English uses IndicTrans2 when its indic-en checkpoint is installed,
  otherwise the local Qwen model (Ollama) - reported as such, never hidden.
* Tanglish output uses the local ``bharat-tanglish`` Ollama model (Qwen2.5-3B +
  Tanglish LoRA, merged), with IndicTrans2 Tamil + transliteration as backup.

No cloud service is ever called.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import httpx

from . import local_llm

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Language:
    code: str
    name: str
    native: str
    flores: str | None
    tesseract: str | None


LANGUAGES: dict[str, Language] = {
    lang.code: lang
    for lang in [
        Language("en", "English", "English", "eng_Latn", "eng"),
        Language("ta", "Tamil", "தமிழ்", "tam_Taml", "tam"),
        Language("hi", "Hindi", "हिन्दी", "hin_Deva", "hin"),
        Language("te", "Telugu", "తెలుగు", "tel_Telu", "tel"),
        Language("ml", "Malayalam", "മലയാളം", "mal_Mlym", "mal"),
        Language("kn", "Kannada", "ಕನ್ನಡ", "kan_Knda", "kan"),
        Language("bn", "Bengali", "বাংলা", "ben_Beng", "ben"),
        Language("mr", "Marathi", "मराठी", "mar_Deva", "mar"),
        Language("gu", "Gujarati", "ગુજરાતી", "guj_Gujr", "guj"),
        Language("pa", "Punjabi", "ਪੰਜਾਬੀ", "pan_Guru", "pan"),
        Language("or", "Odia", "ଓଡ଼ିଆ", "ory_Orya", "ori"),
        Language("as", "Assamese", "অসমীয়া", "asm_Beng", "asm"),
        Language("tanglish", "Tanglish", "Tanglish (Tamil in English letters)", None, None),
    ]
}
INDIC_CODES = [c for c, lang in LANGUAGES.items() if lang.flores and c != "en"]
SUPPORTED_CODES = list(LANGUAGES)

# Unicode block ranges -> language code (Bengali script is shared by bn/as, Devanagari by hi/mr).
_SCRIPT_RANGES = [
    ("ta", 0x0B80, 0x0BFF),
    ("hi", 0x0900, 0x097F),
    ("bn", 0x0980, 0x09FF),
    ("pa", 0x0A00, 0x0A7F),
    ("gu", 0x0A80, 0x0AFF),
    ("or", 0x0B00, 0x0B7F),
    ("te", 0x0C00, 0x0C7F),
    ("kn", 0x0C80, 0x0CFF),
    ("ml", 0x0D00, 0x0D7F),
]
_MARATHI_MARKERS = ("आहे", "आणि", "नाही", "आहेत", "होते", "मध्ये", "काय", "कसे", "तुम्ही", "आम्ही", "ळ")
_ASSAMESE_MARKERS = ("ৰ", "ৱ")
# Frequent romanized Tamil words; two or more hits (or one in a short message) => Tanglish.
_TANGLISH_WORDS = {
    "enna", "epdi", "eppadi", "enga", "yenna", "irukku", "iruku", "irukka", "illa", "illai", "venum", "vendam",
    "pannu", "pannunga", "panna", "pannalam", "sollu", "sollunga", "theriyum", "theriyala", "therla", "nalla",
    "romba", "konjam", "naan", "nee", "neenga", "avan", "aval", "avanga", "ithu", "idhu", "athu", "adhu", "inga",
    "anga", "eppo", "ippo", "appo", "yaaru", "yaar", "evlo", "evvalavu", "da", "di", "machan", "macha", "seri",
    "sari", "aama", "ama", "vaa", "vanga", "ponga", "po", "solli", "paaru", "paru", "kudu", "kodu", "mudiyuma",
    "mudiyum", "mudiyathu", "pathi", "patthi", "enakku", "unakku", "ungalukku", "kitta", "thaan", "dhaan",
    "ennoda", "unnoda", "sapadu", "saapadu", "vela", "velai", "padam", "pesu", "pesunga", "theriyuma", "edhu",
    "ethu", "yen", "en", "ennachu", "aachu", "achu", "poitu", "vandhu", "vanthu", "kaasu", "panam",
}


def language_name(code: str) -> str:
    lang = LANGUAGES.get(code)
    return lang.name if lang else code


def detect_language(text: str) -> str:
    """Return the most likely language code for ``text`` (offline, deterministic)."""
    sample = (text or "").strip()
    if not sample:
        return "en"
    counts: dict[str, int] = {}
    latin = 0
    for ch in sample:
        cp = ord(ch)
        if ch.isascii():
            if ch.isalpha():
                latin += 1
            continue
        for code, start, end in _SCRIPT_RANGES:
            if start <= cp <= end:
                counts[code] = counts.get(code, 0) + 1
                break
    if counts:
        code, hits = max(counts.items(), key=lambda kv: kv[1])
        if hits >= max(2, latin * 0.15):
            if code == "hi" and any(marker in sample for marker in _MARATHI_MARKERS):
                return "mr"
            if code == "bn" and any(marker in sample for marker in _ASSAMESE_MARKERS):
                return "as"
            return code
    words = re.findall(r"[a-zA-Z]+", sample.lower())
    if words:
        hits = sum(1 for w in words if w in _TANGLISH_WORDS)
        if hits >= 2 or (hits >= 1 and len(words) <= 4 and words[-1] in _TANGLISH_WORDS):
            return "tanglish"
    return "en"


# --------------------------------------------------------------------------- IndicTrans2 client
def indictrans_base_url() -> str:
    url = local_llm.setting("INDICTRANS_URL", "http://127.0.0.1:7861/translate").rstrip("/")
    return url[: -len("/translate")] if url.endswith("/translate") else url


async def indictrans_health(timeout: float = 4.0) -> dict:
    """Real check of the IndicTrans2 service (no guessing)."""
    base = indictrans_base_url()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(base + "/health")
        if resp.status_code != 200:
            return {"available": False, "url": base, "error": f"HTTP {resp.status_code}"}
        data = resp.json()
        directions = data.get("directions", {})
        return {
            "available": bool(directions.get("en-indic", {}).get("installed")),
            "url": base,
            "en_to_indic": bool(directions.get("en-indic", {}).get("installed")),
            "indic_to_en": bool(directions.get("indic-en", {}).get("installed")),
            "loaded": bool(directions.get("en-indic", {}).get("loaded")),
            "device": data.get("device"),
        }
    except (httpx.HTTPError, ValueError) as error:
        return {
            "available": False,
            "url": base,
            "error": f"IndicTrans2 service not reachable ({error.__class__.__name__}). Start it with start-indictrans.bat.",
        }


class TranslationUnavailable(Exception):
    pass


async def _indictrans(texts: list[str], src: str, tgt: str) -> list[str]:
    base = indictrans_base_url()
    timeout = float(local_llm.setting("INDICTRANS_TIMEOUT", "300"))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                base + "/translate",
                json={"texts": texts, "src_lang": LANGUAGES[src].flores, "tgt_lang": LANGUAGES[tgt].flores},
            )
    except httpx.HTTPError as error:
        raise TranslationUnavailable(f"IndicTrans2 service not reachable at {base}: {error.__class__.__name__}") from error
    if resp.status_code != 200:
        raise TranslationUnavailable(f"IndicTrans2 returned HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    out = data.get("translations")
    if not isinstance(out, list) or len(out) != len(texts):
        raise TranslationUnavailable("IndicTrans2 returned an unexpected response.")
    return [str(x) for x in out]


@dataclass
class TranslationResult:
    text: str
    engine: str
    warnings: list[str] = field(default_factory=list)


_MD_PREFIX = re.compile(r"^(\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+)?)(.*)$")
_CITATION = re.compile(r"\s*\[(\d+(?:\s*,\s*\d+)*)\]")


def _split_markdown(text: str) -> list[tuple[str, str, str]]:
    """(prefix, body, suffix) per line.

    prefix keeps list/heading markers; every [n] citation is removed from the body (so the
    translator never sees it) and re-attached at the end of the line in ``suffix``.
    """
    parts = []
    for line in text.split("\n"):
        m = _MD_PREFIX.match(line)
        prefix, body = (m.group(1) or "", m.group(2) or "") if m else ("", line)
        cites: list[str] = []
        for c in _CITATION.findall(body):
            for n in re.split(r"\s*,\s*", c):
                if f"[{n}]" not in cites:
                    cites.append(f"[{n}]")
        body = _CITATION.sub("", body)
        body = re.sub(r"\s+([.,;:!?।])", r"\1", body)
        parts.append((prefix, body, (" " + "".join(cites)) if cites else ""))
    return parts


async def _translate_markdown_indictrans(text: str, src: str, tgt: str) -> str:
    parts = _split_markdown(text)
    bodies = [b.replace("**", "").strip() for _, b, _ in parts]
    idx = [i for i, b in enumerate(bodies) if re.search(r"[^\W\d_]", b)]
    translated = await _indictrans([bodies[i] for i in idx], src, tgt) if idx else []
    out_bodies = list(bodies)
    for i, t in zip(idx, translated):
        out_bodies[i] = t
    return "\n".join(f"{p}{b}{s}" for (p, _, s), b in zip(parts, out_bodies))


async def _qwen_translate(text: str, src: str, tgt: str, model: str | None = None) -> str:
    target_desc = (
        "Tanglish (spoken Tamil written in English/Latin letters, mixed naturally with English words)"
        if tgt == "tanglish"
        else language_name(tgt)
    )
    system = (
        f"You are a precise translator. Translate the user's text from {language_name(src)} into {target_desc}. "
        "Keep Markdown formatting, numbers, names and citation markers like [1] unchanged. "
        "Output only the translation."
    )
    return await local_llm.chat_complete(
        [{"role": "system", "content": system}, {"role": "user", "content": text}],
        model=model,
        temperature=0.1,
    )


_TANGLISH_SHOTS = [
    ("Indha file la enna irukku?", "What is in this file?"),
    ("Project manager yaaru?", "Who is the project manager?"),
    ("Evlo cost aachu?", "How much did it cost?"),
    ("Enna problems irundhuchu? Sollunga", "What problems were there? Please tell me."),
    ("Meeting eppo nadakkum?", "When will the meeting happen?"),
]


async def _tanglish_to_english(text: str) -> str:
    messages = [{"role": "system", "content": (
        "Translate Tanglish (Tamil written in English letters, mixed with English words) into plain English. "
        "yaaru/yaar = who, enna = what, eppo = when, enga = where, evlo = how much, epdi = how, "
        "irukku = is/there is, irundhuchu = was/there were, sollunga = please tell. Output only the English sentence."
    )}]
    for tg, en in _TANGLISH_SHOTS:
        messages += [{"role": "user", "content": tg}, {"role": "assistant", "content": en}]
    messages.append({"role": "user", "content": text})
    return await local_llm.chat_complete(messages, temperature=0)


async def to_english_question(text: str, src: str) -> str:
    """Short questions only: normalise an Indic / Tanglish question to English for the generator."""
    if src == "en":
        return text
    if src == "tanglish":
        return await _tanglish_to_english(text)
    return (await translate(text, src, "en")).text


async def translate(text: str, src: str, tgt: str) -> TranslationResult:
    """Translate locally. Raises TranslationUnavailable with a clear reason if no local engine can do it."""
    text = text or ""
    if not text.strip():
        return TranslationResult("", "none")
    if src == "auto":
        src = detect_language(text)
    if src == tgt:
        return TranslationResult(text, "none")
    if src not in LANGUAGES or tgt not in LANGUAGES:
        raise TranslationUnavailable(f"Unsupported language pair {src} -> {tgt}.")

    # Tanglish target: IndicTrans2 (en->ta) + Tamil->Latin transliteration. Measured to be far more
    # accurate than prompting Qwen 3B for Tanglish (the installed bharat-tanglish model has no LoRA adapter).
    if tgt == "tanglish":
        from .translation_engine import tamil_to_latin

        english = text if src == "en" else (await translate(text, src, "en")).text
        try:
            tamil = await _translate_markdown_indictrans(english, "en", "ta")
            return TranslationResult(tamil_to_latin(tamil), "indictrans2+transliteration")
        except TranslationUnavailable as error:
            out = await _qwen_translate(english, "en", "tanglish")
            return TranslationResult(out, "qwen2.5 (local)", [f"IndicTrans2 unavailable ({error}); Qwen used for Tanglish."])

    # Tanglish source: Qwen with Tanglish examples normalises it to English.
    if src == "tanglish":
        english = await _tanglish_to_english(text)
        if tgt == "en":
            return TranslationResult(english, "qwen2.5 (local)")
        return await translate(english, "en", tgt)

    if src == "en":
        out = await _translate_markdown_indictrans(text, "en", tgt)
        return TranslationResult(out, "indictrans2")

    if tgt == "en":
        health = await indictrans_health()
        if health.get("indic_to_en"):
            out = await _translate_markdown_indictrans(text, src, "en")
            return TranslationResult(out, "indictrans2")
        out = await _qwen_translate(text, src, "en")
        return TranslationResult(
            out, "qwen2.5 (local)", ["IndicTrans2 indic->en checkpoint is not installed; used local Qwen for this direction."]
        )

    # Indic -> Indic: pivot through English.
    english = await translate(text, src, "en")
    final = await translate(english.text, "en", tgt)
    return TranslationResult(final.text, f"{english.engine} -> {final.engine}", english.warnings + final.warnings)
