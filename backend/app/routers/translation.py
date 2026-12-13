import asyncio
import time

from fastapi import APIRouter, Depends

from ..security import current_user
from .. import gemini, mymemory
from ..translation_engine import FLORES_CODES, probe_providers, provider_order
from ..translation_quality import PROBE_SOURCE_FOR_ENGLISH, PROBE_TEXT, verify_probe
from .ai import LANGUAGE_NAMES, ai_completion

router = APIRouter(prefix="/api/translation", tags=["Translation"])

# The 12 languages requested for the initial release, in the requested order.
INITIAL_LANGUAGES = ["en", "ta", "hi", "ml", "te", "ja", "de", "sa", "kn", "bn", "fr", "es"]
_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
CACHE_SECONDS = 600


async def _local_engines() -> dict:
    """Ask the local services which translation engines are really up right now."""
    from .. import local_llm
    from ..language_service import indictrans_health
    try:
        it2 = await indictrans_health()
    except Exception as error:  # noqa: BLE001 - reported to the user below
        it2 = {"available": False, "detail": str(error)}
    try:
        qwen = local_llm.model_installed(local_llm.chat_model(), await local_llm.list_models())
    except Exception:  # noqa: BLE001
        qwen = False
    return {"gemini": gemini.status(), "mymemory": mymemory.status(), "indictrans2": it2,
            "qwen": bool(qwen), "model": local_llm.chat_model()}


async def _probe(code: str) -> dict:
    name = LANGUAGE_NAMES[code]
    system = f"Translate the user's text into {name}. Return only the translation."
    text = PROBE_SOURCE_FOR_ENGLISH if code == "en" else PROBE_TEXT
    try:
        output = await ai_completion([{"role": "system", "content": system}, {"role": "user", "content": text}])
    except Exception as error:  # HTTPException from the local model
        detail = getattr(error, "detail", None) or "The local model could not be reached."
        return {"code": code, "name": name, "status": "unavailable", "detail": str(detail)}
    ok, detail = verify_probe(code, output)
    return {"code": code, "name": name, "status": "available" if ok else "unavailable", "detail": detail}


@router.get("/languages")
async def languages(probe: bool = False, u=Depends(current_user)):
    """List supported languages with the local engine that serves each one.

    Indian languages use IndicTrans2 (en->Indic) when its local service is up; other
    languages use the local Qwen model. Nothing here calls an online service.
    """
    state = await _local_engines()
    it2 = state["indictrans2"]
    it2_up = bool(it2.get("en_to_indic") or it2.get("available"))
    gm = state.get("gemini", {})
    gm_up = bool(gm.get("available"))
    mm = state.get("mymemory", {})
    mm_up = bool(mm.get("available"))
    codes = [*INITIAL_LANGUAGES, *[c for c in FLORES_CODES if c not in INITIAL_LANGUAGES and c in LANGUAGE_NAMES], "tanglish"]
    items = []
    for code in codes:
        name = LANGUAGE_NAMES.get(code, code)
        indic = code in FLORES_CODES and code != "en"
        if gm_up:
            items.append({"code": code, "name": name, "status": "available",
                          "detail": f"Translated with Gemini ({gm.get('model', 'gemini')}); key 1 -> 2 -> 3, then local Qwen."})
        elif mm_up and mymemory.supports(code):
            items.append({"code": code, "name": name, "status": "available",
                          "detail": "Translated with MyMemory (3-key API fallback); unusable keys fall back to local Qwen."})
        elif code == "en":
            ok = state["qwen"] or it2_up
            items.append({"code": code, "name": name, "status": "available" if ok else "unavailable",
                          "detail": "Source language; Indian-language to English uses MyMemory, then the local Qwen model." if ok
                          else "Start Ollama with the local Qwen model."})
        elif (indic or code == "tanglish") and it2_up:
            detail = "Translated locally with IndicTrans2." if indic else "IndicTrans2 Tamil + local transliteration."
            items.append({"code": code, "name": name, "status": "available", "detail": detail})
        elif state["qwen"]:
            items.append({"code": code, "name": name, "status": "unverified",
                          "detail": f"Translated locally by {state['model']} (lower quality than IndicTrans2)."
                          + ("" if not indic else " IndicTrans2 service is not running.")})
        else:
            items.append({"code": code, "name": name, "status": "unavailable",
                          "detail": "No local translation engine is running. Start Ollama and the IndicTrans2 service."})
    engines = (["gemini"] if gm_up else []) + (["mymemory"] if mm_up else []) + (["indictrans2"] if it2_up else []) + (["qwen (local)"] if state["qwen"] else [])
    if probe and state["qwen"]:
        unverified = [item for item in items if item["status"] == "unverified"]
        semaphore = asyncio.Semaphore(2)

        async def run(code: str) -> dict:
            async with semaphore:
                return await _probe(code)

        key = ("local", state["model"])
        cached = _CACHE.get(key)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            results = cached[1]
        else:
            results = await asyncio.gather(*(run(item["code"]) for item in unverified))
            _CACHE[key] = (time.time(), results)
        by_code = {r["code"]: r for r in results}
        items = [by_code.get(item["code"], item) for item in items]
    return {"provider_configured": bool(engines), "model": "engines: " + (", ".join(engines) or "none"),
            "engines": engines, "probed": probe, "languages": items}


@router.get("/diagnostics")
async def translation_diagnostics(u=Depends(current_user)):
    """Live check of every translation provider, in the order they are tried. Secret values are never returned."""
    providers = await probe_providers()
    return {
        "order": provider_order(),
        "providers": providers,
        "active": next((item["provider"] for item in providers if item.get("working")), None),
        "llm_configured": True,
    }
