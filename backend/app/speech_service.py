"""Local speech-to-text with faster-whisper (optional component).

The model is loaded only from local files (``local_files_only=True``), so voice input
never sends audio to an online service. Download the model once with
``scripts/setup.ps1 -WithSpeech`` (or set WHISPER_MODEL to a folder that already holds a
CTranslate2 Whisper model). When the package or the model is missing, callers get a
clear ``SpeechUnavailable`` error instead of a silent online fallback.
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

from .local_llm import setting

BACKEND_DIR = Path(__file__).resolve().parents[1]
_MODEL = None
_MODEL_KEY: tuple[str, str] | None = None
_LOCK = threading.Lock()


class SpeechUnavailable(RuntimeError):
    pass


def whisper_model_name() -> str:
    return setting("WHISPER_MODEL", "small") or "small"


def whisper_download_root() -> Path:
    raw = setting("WHISPER_MODEL_DIR", "") or str(BACKEND_DIR / "models" / "whisper")
    path = Path(raw)
    return path if path.is_absolute() else (BACKEND_DIR / path)


def package_installed() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def _load():
    global _MODEL, _MODEL_KEY
    if not package_installed():
        raise SpeechUnavailable(
            "Local voice input is not installed. Run: scripts\\setup.ps1 -WithSpeech "
            "(installs faster-whisper and downloads the Whisper model once)."
        )
    from faster_whisper import WhisperModel

    name, root = whisper_model_name(), whisper_download_root()
    key = (name, str(root))
    with _LOCK:
        if _MODEL is not None and _MODEL_KEY == key:
            return _MODEL
        try:
            model = WhisperModel(
                name,
                device="cpu",
                compute_type=setting("WHISPER_COMPUTE_TYPE", "int8") or "int8",
                download_root=str(root),
                local_files_only=True,
            )
        except Exception as error:  # noqa: BLE001 - surfaced to the user
            raise SpeechUnavailable(
                f"Whisper model '{name}' is not on this computer ({root}). "
                "Run scripts\\setup.ps1 -WithSpeech once to download it."
            ) from error
        _MODEL, _MODEL_KEY = model, key
        return model


def health() -> dict:
    if not package_installed():
        return {"available": False, "detail": "faster-whisper not installed (optional; scripts\\setup.ps1 -WithSpeech)."}
    try:
        _load()
    except SpeechUnavailable as error:
        return {"available": False, "detail": str(error)}
    return {"available": True, "detail": f"faster-whisper '{whisper_model_name()}' loaded from local files."}


def transcribe(audio: bytes, suffix: str = ".webm", language: str | None = None) -> dict:
    model = _load()
    lang = None if language in (None, "", "auto") else ("ta" if language == "tanglish" else language)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        handle.write(audio)
        path = handle.name
    try:
        segments, info = model.transcribe(path, language=lang, vad_filter=True, beam_size=1)
        text = " ".join(segment.text.strip() for segment in segments).strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return {"text": text, "language": info.language, "probability": round(float(info.language_probability), 3)}
