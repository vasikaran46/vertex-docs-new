"""Local model health monitoring.

Every status here comes from a real check: Ollama's model list, a 1-token
generation, a real embedding, a real IndicTrans2 /health call and the Tesseract
binary + language list. Results are cached briefly so the UI can poll cheaply.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter

from .. import language_service, local_llm
from ..ocr import available_languages, tesseract_executable

router = APIRouter(prefix="/api/models", tags=["Local model health"])

_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_SECONDS = 60


async def _probe_generate(model: str) -> tuple[bool, str]:
    try:
        started = time.time()
        await asyncio.wait_for(
            local_llm.chat_complete([{"role": "user", "content": "Reply with OK."}], model=model, temperature=0),
            timeout=120,
        )
        return True, f"Generated a reply in {time.time() - started:.1f}s."
    except asyncio.TimeoutError:
        return False, "Model did not answer within 120 s."
    except local_llm.LocalModelError as error:
        return False, str(error)


async def _probe_embed(model: str) -> tuple[bool, str]:
    try:
        vectors = await asyncio.wait_for(local_llm.embed(["health check"], model=model), timeout=60)
        return True, f"Embedding dimension {len(vectors[0])}."
    except asyncio.TimeoutError:
        return False, "Embedding did not finish within 60 s."
    except local_llm.LocalModelError as error:
        return False, str(error)


async def collect_health(deep: bool = True) -> dict:
    key = "deep" if deep else "fast"
    cached = _CACHE.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]

    report: dict = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "offline_mode": True, "components": {}}
    comps = report["components"]

    # Ollama + models
    try:
        installed = await local_llm.list_models()
        comps["ollama"] = {"available": True, "detail": f"{len(installed)} local models", "url": local_llm.ollama_base()}
    except local_llm.LocalModelError as error:
        installed = None
        comps["ollama"] = {"available": False, "detail": str(error)}

    for name, model, kind in (
        ("qwen", local_llm.chat_model(), "chat"),
        ("bge_m3", local_llm.embed_model(), "embed"),
        ("tanglish_lora", local_llm.tanglish_model(), "chat"),
    ):
        entry = {"model": model, "available": False}
        if installed is None:
            entry["detail"] = "Ollama is not running."
        elif not local_llm.model_installed(model, installed):
            entry["detail"] = f"Not installed in Ollama (ollama list does not show {model})."
        elif not deep:
            entry.update(available=True, detail="Installed (not test-run in fast mode).")
        else:
            ok, detail = await (_probe_embed(model) if kind == "embed" else _probe_generate(model))
            entry.update(available=ok, detail=detail)
        comps[name] = entry
    tl = comps.get("tanglish_lora")
    if tl and installed is not None and local_llm.model_installed(tl["model"], installed):
        try:
            info = await local_llm.inspect_adapter(tl["model"], local_llm.chat_model())
            tl.update(info, base_model=local_llm.chat_model())
            if not info["has_adapter"] and info["same_weights_as_base"]:
                tl["available"] = False
                tl["detail"] = (
                    f"{tl['model']} has no LoRA adapter: it uses exactly the same weights as {local_llm.chat_model()} "
                    "plus a Tanglish system prompt. No trained adapter file was found on this machine. "
                    "Tanglish output uses IndicTrans2 (Tamil) + transliteration instead."
                )
        except local_llm.LocalModelError as error:
            tl["detail"] = str(error)

    # IndicTrans2
    it = await language_service.indictrans_health()
    comps["indictrans2"] = {
        "available": bool(it.get("available")),
        "detail": it.get("error")
        or ("English->Indic ready" + ("; Indic->English ready" if it.get("indic_to_en") else "; Indic->English checkpoint not installed (Qwen used for that direction)")),
        "url": it.get("url"),
        "en_to_indic": it.get("en_to_indic", False),
        "indic_to_en": it.get("indic_to_en", False),
    }

    # OCR
    exe = tesseract_executable()
    langs = list(available_languages()) if exe else []
    comps["ocr"] = {
        "available": bool(exe and langs),
        "engine": "Tesseract",
        "path": exe,
        "languages": [lang for lang in langs if lang != "osd"],
        "detail": (f"Languages: {', '.join(lang for lang in langs if lang != 'osd')}" if exe else "Tesseract not installed."),
    }

    # Voice input (optional local faster-whisper model)
    from .. import speech_service
    if deep:
        from starlette.concurrency import run_in_threadpool
        sp = await run_in_threadpool(speech_service.health)
    else:
        installed = speech_service.package_installed()
        has_files = speech_service.whisper_download_root().exists() and any(speech_service.whisper_download_root().iterdir())
        sp = {"available": installed and has_files,
              "detail": ("faster-whisper and local model files present (loaded on first use)." if installed and has_files
                         else "Optional: run scripts\\setup.ps1 -WithSpeech to enable offline voice input.")}
    comps["speech"] = {**sp, "engine": "faster-whisper", "model": speech_service.whisper_model_name(), "optional": True}

    report["ready"] = all(comps[k]["available"] for k in ("ollama", "qwen", "bge_m3"))
    _CACHE[key] = (time.time(), report)
    return report


@router.get("/health")
async def models_health(deep: bool = True):
    return await collect_health(deep=deep)
