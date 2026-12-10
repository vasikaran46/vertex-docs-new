"""Offline RAG chat pipeline for Vertex Assistant.

Question -> language detection -> (Tanglish normalisation) -> BGE-M3 retrieval over every
document in the conversation -> exact table facts -> Qwen 2.5 3B streaming answer with [n]
citations -> IndicTrans2 / Tanglish-LoRA translation into the requested language ->
persisted message with sources.

Yields Server-Sent Events. Event payloads (JSON):
  {"status": "..."}                     progress text
  {"token": "...", "delta": "..."}      streamed answer tokens
  {"replace": "..."}                    full replacement text (after translation)
  {"sources": [...]}                    retrieved passages
  {"warning": "..."}                    non-fatal issue (e.g. model unavailable)
  {"done": true, ...}                   final message
  {"error": "...", "code": 503}         fatal error
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, AsyncIterator

from ..database import SessionLocal
from ..models import ChatMessage, ChatSession
from .. import language_service, local_llm
from ..rag_service import index_attachment, rag_settings, retrieve_attachments
from ..table_tools import compute_table_facts, wants_calculation

logger = logging.getLogger(__name__)

SMALLTALK = re.compile(
    r"^\s*(hi+|hello|hey|thanks|thank you|thx|ok(ay)?|cool|great|vanakkam|namaste|namaskar|bye|good (morning|afternoon|evening|night))\b[\s!.?]*$",
    re.I,
)
FOLLOWUP_HINTS = re.compile(
    r"\b(it|its|this|that|these|those|they|them|he|she|above|previous|same|more|also|again|why|explain)\b|அது|இது|அவை|इस|उस|ये|वो|athu|idhu|ithu",
    re.I,
)
SUMMARY_RE = re.compile(r"^\s*/?(summari[sz]e|summary|சுருக்கம்|सारांश)\b", re.I)
TRANSLATE_PREV_RE = re.compile(
    r"\btranslate\b.*\b(previous|last|above|your)\b.*\b(response|answer|reply|message)\b|"
    r"\btranslate\b\s+(that|this|it)\b",
    re.I,
)
TRANSLATE_DOC_RE = re.compile(r"\btranslate\b.*\b(document|file|pdf|content)\b", re.I)
NOT_FOUND_TOKEN = "NOT_FOUND"
HISTORY_TURNS = 6


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _system_prompt(has_sources: bool, gen_lang: str) -> str:
    lang = (
        "Tanglish (spoken Tamil in English letters mixed with English words)"
        if gen_lang == "tanglish"
        else language_service.language_name(gen_lang)
    )
    base = (
        "You are Vertex Assistant, an offline AI document assistant running entirely on the user's computer. "
        f"Write your whole answer in {lang}. Use clean Markdown (short paragraphs, bullet points, bold key terms). "
    )
    if has_sources:
        return base + (
            "You are given numbered SOURCES extracted from the user's documents. Rules:\n"
            "1. Answer ONLY with information found in the SOURCES. Do not use outside knowledge for document facts.\n"
            "2. Write a normal answer. End each sentence that states a fact with its source number in square brackets, "
            "e.g. 'Capacity is 22 MW [2].' Never start a line with a source number and never list the sources one by one.\n"
            "3. When COMPUTED TABLE FACTS are given, use those exact numbers; never recompute them yourself.\n"
            "4. When comparing documents, name each document and cite each one.\n"
            f"5. Only if NONE of the sources contain the answer, reply with exactly {NOT_FOUND_TOKEN} and nothing else. "
            "If some sources are irrelevant, simply ignore them.\n"
            "6. Be accurate and concise."
        )
    return base + (
        "Answer the user's question helpfully and accurately. If you are not sure about a fact, say so. "
        "No documents are attached to this conversation."
    )


def _format_sources(passages: list[dict[str, Any]]) -> str:
    blocks = []
    for n, p in enumerate(passages, start=1):
        where = p["filename"] + (f", {p['section']}" if p.get("section") else "")
        blocks.append(f"[{n}] {where}\n{p['text']}")
    return "SOURCES:\n\n" + "\n\n".join(blocks)


def _public_sources(passages: list[dict[str, Any]], answer: str) -> list[dict[str, Any]]:
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer or "")}
    out = []
    for n, p in enumerate(passages, start=1):
        out.append(
            {
                "n": n,
                "attachment_id": p["attachment_id"],
                "filename": p["filename"],
                "page": p.get("page"),
                "section": p.get("section"),
                "score": p.get("score"),
                "cited": n in cited,
                "snippet": re.sub(r"\s+", " ", p["text"])[:280],
            }
        )
    if cited:
        out.sort(key=lambda s: (not s["cited"], s["n"]))
    return out


def _load_history(db, session_id: int, exclude_ids: set[int]) -> list[dict[str, str]]:
    rows = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(HISTORY_TURNS + 2)
        .all()
    )
    history = []
    for row in reversed(rows):
        if row.id in exclude_ids:
            continue
        content = row.content
        if row.role == "assistant" and isinstance(row.meta, dict) and row.meta.get("original_text"):
            content = row.meta["original_text"]  # English working copy keeps the model consistent
        history.append({"role": row.role, "content": content[:1500]})
    return history[-HISTORY_TURNS:]


async def _translation_capabilities() -> dict[str, bool]:
    caps = {"indictrans": False, "tanglish": False}
    health = await language_service.indictrans_health(timeout=3)
    caps["indictrans"] = bool(health.get("en_to_indic"))
    caps["tanglish"] = caps["indictrans"]  # Tanglish = IndicTrans2 Tamil + transliteration
    return caps


async def _summarize_messages(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Map step for long documents: per-section notes with the local model."""
    parts = []
    for rec in records[:5]:
        text = rec.get("extracted_text", "")
        if len(text) <= 9000:
            parts.append(f"DOCUMENT: {rec['filename']}\n{text}")
            continue
        chunks = [text[i : i + 6000] for i in range(0, len(text), 6000)]
        if len(chunks) > 8:
            chunks = chunks[:4] + chunks[len(chunks) // 2 : len(chunks) // 2 + 1] + chunks[-3:]
        notes = []
        for idx, chunk in enumerate(chunks, start=1):
            note = await local_llm.chat_complete(
                [
                    {"role": "system", "content": "Extract the key facts, numbers, names and dates as concise English bullet points."},
                    {"role": "user", "content": chunk},
                ],
                temperature=0.2,
            )
            notes.append(f"Section {idx} notes:\n{note}")
        parts.append(f"DOCUMENT: {rec['filename']} (long document, section notes)\n" + "\n\n".join(notes))
    return [
        {
            "role": "system",
            "content": (
                "You summarize documents. Use Markdown with: ### Overview (1-2 sentences), ### Key Points (4-7 bullets), "
                "### Important Details (numbers, dates, names). If several documents are given, summarize each under its own heading. "
                "Write in English. Use only the given content."
            ),
        },
        {"role": "user", "content": "\n\n=====\n\n".join(parts)},
    ]


async def run_chat(
    *,
    user_id: int,
    session_id: int,
    question: str,
    requested_language: str,
    attachments: list[dict[str, Any]],
    user_message_id: int | None,
    action: str | None = None,
) -> AsyncIterator[str]:
    state: dict[str, Any] = {"text": "", "saved": False, "meta": {}}
    try:
        async for event in _run(user_id, session_id, question, requested_language, attachments, user_message_id, action, state):
            yield event
    except (asyncio.CancelledError, GeneratorExit):
        # The user pressed Stop / closed the tab: keep what was generated so far.
        if not state["saved"] and state["text"].strip():
            state["meta"]["stopped"] = True
            _save_assistant(session_id, state["text"] + "\n\n_(stopped)_", requested_language, state["meta"], question)
        raise
    except local_llm.LocalModelError as error:
        yield sse({"error": str(error), "code": 503})
    except Exception as error:  # pragma: no cover - surfaced to the UI
        logger.exception("Chat pipeline failed")
        if not state["saved"] and state["text"].strip():
            _save_assistant(session_id, state["text"], requested_language, state["meta"], question)
        yield sse({"error": f"Assistant error: {error}", "code": 500})


def _save_assistant(session_id: int, text: str, language: str, meta: dict[str, Any], question: str) -> str:
    with SessionLocal() as db:
        session = db.query(ChatSession).filter_by(id=session_id).first()
        title = "Chat"
        if session:
            if session.title in ("New chat", "", None):
                session.title = (question.split("\n")[0][:60].strip() or "Chat")
            session.updated_at = datetime.utcnow()
            title = session.title
        db.add(ChatMessage(session_id=session_id, role="assistant", content=text, language=language, meta=meta))
        db.commit()
    return title


async def _run(user_id, session_id, question, requested_language, attachments, user_message_id, action, state):
    cfg = rag_settings()
    input_lang = language_service.detect_language(question)
    out_lang = input_lang if requested_language in ("auto", "", None) else requested_language
    if out_lang not in language_service.LANGUAGES:
        out_lang = "en"
    meta: dict[str, Any] = state["meta"]
    meta.update({"input_language": input_lang, "output_language": out_lang, "model": local_llm.chat_model()})

    # Decide how the answer language is produced.
    caps = await _translation_capabilities()
    translate_engine: str | None = None
    gen_lang = out_lang
    if out_lang == "tanglish" and caps["tanglish"]:
        gen_lang, translate_engine = "en", "tanglish"
    elif out_lang in language_service.INDIC_CODES and caps["indictrans"]:
        gen_lang, translate_engine = "en", "indictrans"
    elif out_lang != "en":
        yield sse({"warning": f"Local translation for {language_service.language_name(out_lang)} is unavailable; Qwen will answer directly in that language (lower quality)."})

    is_summary = action == "summarize" or bool(SUMMARY_RE.match(question))
    docs = [a for a in attachments if a.get("status") not in ("failed",)]

    with SessionLocal() as db:
        history = _load_history(db, session_id, {user_message_id} if user_message_id else set())

        # Make sure every document of the conversation is indexed (lazy re-index after upgrades).
        for rec in docs:
            if rec.get("status") != "ready" and rec.get("status") != "empty":
                yield sse({"status": f"Indexing {rec['filename']} with BGE-M3…"})
                await index_attachment(db, rec)
                rec["status"] = "ready"
        ready_docs = [d for d in docs if d.get("status") != "empty"]
        empty_docs = [d for d in docs if d.get("status") == "empty"]
        if empty_docs and not ready_docs:
            yield sse({"warning": "; ".join(f"{d['filename']}: {d.get('error') or 'no readable text'}" for d in empty_docs)})

        passages: list[dict[str, Any]] = []
        facts = ""
        english_question = question
        trust_english = False
        # Tanglish -> English is used for generation; for Indic scripts the English rendering is only an
        # extra retrieval query (Qwen 3B's Indic->English is not reliable enough to replace the question).
        if input_lang != "en" and len(question) <= 1500:
            label = "Tanglish" if input_lang == "tanglish" else language_service.language_name(input_lang)
            yield sse({"status": f"Understanding the {label} question…"})
            try:
                english_question = (await language_service.to_english_question(question, input_lang)).strip() or question
                meta["english_question"] = english_question
                # Cross-lingual BGE-M3 check: is the English rendering faithful to the original?
                if english_question != question:
                    v = await local_llm.embed([question, english_question])
                    a, b = v[0], v[1]
                    sim = sum(x * y for x, y in zip(a, b)) / ((sum(x * x for x in a) ** 0.5) * (sum(y * y for y in b) ** 0.5) or 1)
                    meta["question_translation_similarity"] = round(sim, 3)
                    trust_english = input_lang == "tanglish" or sim >= 0.72
            except Exception as error:  # keep going with the original text
                logger.info("Question normalisation failed: %s", error)

        # "/translate" and "translate your previous response into X": translate the last answer
        # with the local engines instead of searching the documents again.
        wants_prev = bool(TRANSLATE_PREV_RE.search(english_question) or TRANSLATE_PREV_RE.search(question))
        wants_doc = bool(ready_docs) and bool(TRANSLATE_DOC_RE.search(question)) and not wants_prev
        if action == "translate" or wants_prev:
            named = _named_target_language(question)
            if named:
                out_lang = named
                meta["output_language"] = out_lang
                gen_lang, translate_engine = out_lang, None
                if out_lang == "tanglish" and caps["tanglish"]:
                    gen_lang, translate_engine = "en", "tanglish"
                elif out_lang in language_service.INDIC_CODES and caps["indictrans"]:
                    gen_lang, translate_engine = "en", "indictrans"
        if (action == "translate" and not wants_doc) or wants_prev:
            meta["mode"] = "translate_previous"
            prev = next((h["content"] for h in reversed(history) if h["role"] == "assistant"), None)
            if not prev:
                answer = "There is no previous response in this chat to translate yet."
                async for ev in _finish(answer, out_lang, translate_engine, [], meta, state, session_id, question, requested_language):
                    yield ev
                return
            src = language_service.detect_language(prev)
            final = prev
            if src != out_lang:
                yield sse({"status": f"Translating the previous response to {language_service.language_name(out_lang)}…"})
                try:
                    result = await language_service.translate(prev, src, out_lang)
                    final = result.text
                    meta["translation_engine"] = result.engine
                    for w in result.warnings:
                        yield sse({"warning": w})
                except Exception as error:  # noqa: BLE001 - reported, never silently online
                    yield sse({"error": f"Local translation failed: {error}"})
                    return
            if src == "en":
                meta["original_text"] = prev
            async for ev in _finish(final, out_lang, None, [], meta, state, session_id, question, requested_language):
                yield ev
            return
        if action == "translate" and wants_doc:
            is_summary = True  # translate the document's core content: summarize, then translate

        use_docs = bool(ready_docs) and not SMALLTALK.match(question)
        if use_docs and is_summary:
            yield sse({"status": f"Summarizing {len(ready_docs)} document(s) with Qwen…"})
            messages = await _summarize_messages(ready_docs)
            if gen_lang != "en":
                messages[0]["content"] = messages[0]["content"].replace("Write in English.", f"Write in {language_service.language_name(gen_lang)}.")
            passages = []
            meta["mode"] = "summary"
        elif use_docs:
            queries = [question]
            if english_question != question:
                queries.append(english_question)
            last_user = next((h["content"] for h in reversed(history) if h["role"] == "user"), None)
            if last_user and (len(question.split()) <= 8 or FOLLOWUP_HINTS.search(question)):
                queries.append(f"{last_user}\n{english_question}")
            yield sse({"status": f"Searching {len(ready_docs)} document(s) with BGE-M3…"})
            passages = await retrieve_attachments(db, owner_id=user_id, records=ready_docs, queries=queries)
            best = max((p["semantic_score"] for p in passages), default=0.0)
            meta["retrieval"] = {"engine": "bge-m3", "best_score": best, "candidates": len(passages), "threshold": cfg["min_score"]}
            relevant = [p for p in passages if p["semantic_score"] >= cfg["min_score"] - 0.08]
            if wants_calculation(english_question):
                tables = [(d["filename"], t) for d in ready_docs for t in (d.get("tables") or [])]
                facts = compute_table_facts(english_question + " " + question, tables)
                if facts:
                    meta["table_facts"] = True
            if best < cfg["min_score"] and not facts:
                names = ", ".join(f"**{d['filename']}**" for d in ready_docs)
                answer_en = (
                    f"I could not find information about this in the uploaded document(s): {names}. "
                    "Try rephrasing the question, or start a new chat for general questions."
                )
                meta["mode"] = "rejected"
                async for ev in _finish(answer_en, out_lang, translate_engine, [], meta, state, session_id, question, requested_language):
                    yield ev
                return
            passages = relevant or passages[:3]
            meta["mode"] = "rag"
            messages = [{"role": "system", "content": _system_prompt(True, gen_lang)}]
            messages.extend(history)
            context = _format_sources(passages)
            if facts:
                context += "\n\n" + facts
            if english_question != question and trust_english:
                user_block = f"{context}\n\n=====\nQUESTION: {english_question}\n(Original {language_service.language_name(input_lang)} wording: {question})"
            else:
                user_block = f"{context}\n\n=====\nQUESTION: {question}"
            messages.append({"role": "user", "content": user_block})
            yield sse({"sources": _public_sources(passages, "")})
        else:
            meta["mode"] = "general"
            messages = [{"role": "system", "content": _system_prompt(False, gen_lang)}]
            messages.extend(history)
            q = question if (english_question == question or not trust_english) else f"{english_question}\n(Original {language_service.language_name(input_lang)} wording: {question})"
            messages.append({"role": "user", "content": q})

    # ---- generation (streamed) ----
    yield sse({"status": f"Generating with {local_llm.chat_model()}…"})
    buffer = ""
    released = False
    async for token in local_llm.chat_stream(messages, temperature=0.2 if passages else 0.4):
        if not released:
            buffer += token
            stripped = buffer.lstrip()
            if NOT_FOUND_TOKEN.startswith(stripped[: len(NOT_FOUND_TOKEN)]) and len(stripped) < len(NOT_FOUND_TOKEN) + 2:
                continue  # might be the NOT_FOUND sentinel: hold it back
            released = True
            token = buffer
        state["text"] += token
        yield sse({"token": token, "delta": token})
    if not released:
        state["text"] = buffer
    answer = state["text"].strip()

    streamed_text = answer
    # Drop stray sentinel lines (small models sometimes mark individual sources as NOT_FOUND).
    if NOT_FOUND_TOKEN in answer and len(re.sub(r"[\W_]", "", answer)) > len(NOT_FOUND_TOKEN) + 25:
        answer = "\n".join(l for l in answer.split("\n") if NOT_FOUND_TOKEN not in l).strip()
    if passages and (not answer or re.sub(r"[\W_]", "", answer).upper() == NOT_FOUND_TOKEN.replace("_", "")):
        names = ", ".join(f"**{n}**" for n in sorted({p["filename"] for p in passages}))
        answer = f"The uploaded document(s) ({names}) do not contain an answer to this question."
        meta["mode"] = "rejected"
        passages = []
    if not answer:
        raise local_llm.LocalModelError("The local model returned an empty answer.")
    async for ev in _finish(answer, out_lang, translate_engine, passages, meta, state, session_id, question, requested_language,
                            streamed=answer == streamed_text):
        yield ev


def _named_target_language(text: str) -> str | None:
    """Language named after 'into'/'to'/'in' (e.g. 'translate ... into Tamil')."""
    lowered = text.lower()
    for code, lang in language_service.LANGUAGES.items():
        name = lang.name.lower()
        if re.search(rf"\b(into|to|in)\s+{re.escape(name)}\b", lowered):
            return code
    return None


async def _finish(answer, out_lang, translate_engine, passages, meta, state, session_id, question, requested_language, streamed=False):
    final = answer
    if translate_engine and language_service.detect_language(answer) == out_lang:
        translate_engine = None  # the model already answered in the requested language
        meta["translation_engine"] = "none (model answered in target language)"
    if translate_engine:
        label = "IndicTrans2" if translate_engine == "indictrans" else "IndicTrans2 + transliteration"
        yield sse({"status": f"Translating to {language_service.language_name(out_lang)} with {label}…"})
        try:
            result = await language_service.translate(answer, "en", out_lang)
            final = result.text
            meta["translation_engine"] = result.engine
            meta["original_text"] = answer
            for w in result.warnings:
                yield sse({"warning": w})
        except Exception as error:
            meta["translation_error"] = str(error)
            yield sse({"warning": f"Translation failed ({error}); showing the English answer."})
    sources = _public_sources(passages, final) if passages else []
    meta["sources"] = sources
    state["text"] = final
    title = _save_assistant(session_id, final, requested_language, meta, question)
    state["saved"] = True
    if final != answer or not streamed:
        yield sse({"replace": final})
    if sources:
        yield sse({"sources": sources})
    yield sse({"done": True, "reply": final, "sources": sources, "meta": {k: v for k, v in meta.items() if k != "sources"},
               "session_id": session_id, "conversation_id": session_id, "title": title, "artifacts": []})
