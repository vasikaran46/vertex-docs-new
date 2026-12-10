"""Local IndicTrans2 translation service for Vertex Docs.

Runs in a Linux Python environment (WSL on Windows, because IndicTransToolkit
ships no Windows wheels) that has torch, transformers and IndicTransToolkit
installed, and loads the IndicTrans2 checkpoint from local disk only
(HF offline mode, no downloads at run time).

One-time setup:  scripts\\setup.ps1 -WithIndicTrans2   (runs setup_indictrans2.sh in WSL)
Start:           start-indictrans.bat                  (or scripts\\start.ps1 for everything)

Environment variables (all optional):
    INDICTRANS2_EN_INDIC_DIR  local en->Indic checkpoint (default ~/vertex-ai/models/indictrans2-en-indic)
    INDICTRANS2_INDIC_EN_DIR  local Indic->en checkpoint (default ~/vertex-ai/models/indictrans2-indic-en)
    INDICTRANS2_HOST / INDICTRANS2_PORT  bind address (default 127.0.0.1:7861)

API:
    GET  /health     -> {"status": "ok", "directions": {...}, "languages": [...]}
    POST /translate  {"texts": [...], "src_lang": "eng_Latn", "tgt_lang": "tam_Taml"}
                     -> {"translations": [...], "model": "..."}
"""

from __future__ import annotations

import os

# Hard offline: never contact the Hugging Face Hub from this process.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"

import re
import threading
import time
from pathlib import Path

import torch
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
from IndicTransToolkit.processor import IndicProcessor

HOME = Path.home()
EN_INDIC_DIR = Path(os.getenv("INDICTRANS2_EN_INDIC_DIR", HOME / "vertex-ai/models/indictrans2-en-indic"))
INDIC_EN_DIR = Path(os.getenv("INDICTRANS2_INDIC_EN_DIR", HOME / "vertex-ai/models/indictrans2-indic-en"))
HOST = os.getenv("INDICTRANS2_HOST", "127.0.0.1")
PORT = int(os.getenv("INDICTRANS2_PORT", "7861"))
BATCH_SIZE = int(os.getenv("INDICTRANS2_BATCH_SIZE", "8"))
MAX_SENTENCE_CHARS = 400

INDIC_LANGS = [
    "asm_Beng", "ben_Beng", "brx_Deva", "doi_Deva", "gom_Deva", "guj_Gujr", "hin_Deva", "kan_Knda",
    "kas_Arab", "kas_Deva", "mai_Deva", "mal_Mlym", "mar_Deva", "mni_Beng", "mni_Mtei", "npi_Deva",
    "ory_Orya", "pan_Guru", "san_Deva", "sat_Olck", "snd_Arab", "snd_Deva", "tam_Taml", "tel_Telu", "urd_Arab",
]

torch.set_num_threads(max(1, min(8, os.cpu_count() or 4)))
_processor = IndicProcessor(inference=True)
_models: dict[str, tuple] = {}
_lock = threading.Lock()


def _is_checkpoint(path: Path) -> bool:
    return path.is_dir() and (path / "config.json").is_file() and (
        (path / "model.safetensors").is_file() or (path / "pytorch_model.bin").is_file()
    )


def _load(direction: str):
    if direction in _models:
        return _models[direction]
    path = EN_INDIC_DIR if direction == "en-indic" else INDIC_EN_DIR
    if not _is_checkpoint(path):
        raise HTTPException(501, f"IndicTrans2 {direction} checkpoint is not installed at {path}.")
    started = time.time()
    tokenizer = AutoTokenizer.from_pretrained(str(path), trust_remote_code=True, local_files_only=True)
    model = AutoModelForSeq2SeqLM.from_pretrained(
        str(path), trust_remote_code=True, local_files_only=True, torch_dtype=torch.float32
    ).eval()
    _models[direction] = (tokenizer, model, path.name)
    print(f"[indictrans2] loaded {direction} from {path} in {time.time() - started:.1f}s", flush=True)
    return _models[direction]


_ABBREV = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Prof|Sr|Jr|St|No|Rs|vs|etc|Fig|Inc|Ltd|Co|Govt|Dept|approx|e\.g|i\.e)\.", re.I)
_RUNAWAY = re.compile(r"([.\-_~*·…])\1{3,}")


def _clean_output(text: str) -> str:
    """Remove degenerate repetitions occasionally produced by the decoder."""
    text = _RUNAWAY.sub(r"\1", text)
    text = re.sub(r"(\b\S+\b)(?:\s+\1\b){3,}", r"\1", text)
    return text.strip()


def _split_sentences(text: str) -> list[str]:
    """Split a paragraph into sentence-sized pieces that fit the 256-token model window."""
    protected = _ABBREV.sub(lambda m: m.group(0).replace(".", "\u2024"), text)  # one-dot leader as placeholder
    pieces = [p.strip().replace("\u2024", ".") for p in re.split(r"(?<=[.!?।])\s+", protected) if p.strip()]
    out: list[str] = []
    for piece in pieces:
        while len(piece) > MAX_SENTENCE_CHARS:
            cut = piece.rfind(" ", 0, MAX_SENTENCE_CHARS)
            cut = cut if cut > MAX_SENTENCE_CHARS // 2 else MAX_SENTENCE_CHARS
            out.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        if piece:
            out.append(piece)
    return out


def _translate_sentences(sentences: list[str], src: str, tgt: str, direction: str) -> list[str]:
    tokenizer, model, _ = _load(direction)
    results: list[str] = []
    for i in range(0, len(sentences), BATCH_SIZE):
        batch = _processor.preprocess_batch(sentences[i : i + BATCH_SIZE], src_lang=src, tgt_lang=tgt)
        encoded = tokenizer(batch, truncation=True, padding="longest", return_tensors="pt", return_attention_mask=True)
        with torch.inference_mode():
            generated = model.generate(**encoded, use_cache=True, min_length=0, max_length=256, num_beams=4, num_return_sequences=1)
        decoded = tokenizer.batch_decode(generated, skip_special_tokens=True, clean_up_tokenization_spaces=True)
        results.extend(_clean_output(t) for t in _processor.postprocess_batch(decoded, lang=tgt))
    return results


def translate_texts(texts: list[str], src: str, tgt: str) -> list[str]:
    if src == tgt:
        return list(texts)
    if src == "eng_Latn" and tgt in INDIC_LANGS:
        direction = "en-indic"
    elif tgt == "eng_Latn" and src in INDIC_LANGS:
        direction = "indic-en"
    else:
        raise HTTPException(400, f"Unsupported direction {src} -> {tgt}. Use English as one side (pivot through English for Indic-Indic).")

    # Translate line by line so paragraph / list structure survives.
    flat: list[str] = []
    layout: list[list[tuple[int, int] | None]] = []
    for text in texts:
        lines_layout: list[tuple[int, int] | None] = []
        for line in (text or "").split("\n"):
            sentences = _split_sentences(line)
            if not sentences:
                lines_layout.append(None)
                continue
            lines_layout.append((len(flat), len(sentences)))
            flat.extend(sentences)
        layout.append(lines_layout)

    with _lock:  # the model is not thread-safe; requests are serialized
        translated = _translate_sentences(flat, src, tgt, direction) if flat else []

    outputs: list[str] = []
    for lines_layout in layout:
        lines = []
        for entry in lines_layout:
            if entry is None:
                lines.append("")
            else:
                start, count = entry
                lines.append(" ".join(translated[start : start + count]))
        outputs.append("\n".join(lines))
    return outputs


class TranslateIn(BaseModel):
    texts: list[str] | None = None
    text: str | None = None
    src_lang: str = Field(default="eng_Latn")
    tgt_lang: str


app = FastAPI(title="Vertex Docs IndicTrans2 (local)")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "engine": "IndicTrans2",
        "offline": True,
        "device": "cpu" if not torch.cuda.is_available() else "cuda",
        "directions": {
            "en-indic": {"installed": _is_checkpoint(EN_INDIC_DIR), "loaded": "en-indic" in _models, "path": str(EN_INDIC_DIR)},
            "indic-en": {"installed": _is_checkpoint(INDIC_EN_DIR), "loaded": "indic-en" in _models, "path": str(INDIC_EN_DIR)},
        },
        "languages": INDIC_LANGS,
    }


@app.post("/translate")
def translate(body: TranslateIn):
    texts = body.texts if body.texts else ([body.text] if body.text else [])
    if not texts:
        raise HTTPException(422, "Provide 'texts' or 'text'.")
    started = time.time()
    translations = translate_texts(texts, body.src_lang, body.tgt_lang)
    return {"translations": translations, "model": "indictrans2-dist-200M", "seconds": round(time.time() - started, 2)}


if __name__ == "__main__":
    if _is_checkpoint(EN_INDIC_DIR):
        _load("en-indic")  # warm up so the first chat request is fast
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
