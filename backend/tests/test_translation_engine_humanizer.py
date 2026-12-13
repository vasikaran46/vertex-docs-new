import asyncio
import io
import json
import os
import unittest
from unittest import mock

import httpx

from tests.support import ApiTestCase  # noqa: F401  (sets env + sqlite before app import)
from app import gemini, language_service, mymemory, translation_engine as engine
from app.humanizer import clean_model_output, humanize_local, looks_non_english
from app.doc_retrieval import extractive_answer, relevant_context


class SplitAndShortCircuitTests(unittest.TestCase):
    def test_long_text_is_chunked(self):
        text = ("Sentence number one is here. " * 400).strip()
        chunks = engine.split_text(text, 1000)
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_same_language_short_circuits(self):
        result = asyncio.run(engine.translate_with_providers("Hello", "en", "en"))
        self.assertEqual(result.translation, "Hello")


class HumanizerTests(unittest.TestCase):
    def test_wordy_phrases_are_simplified(self):
        text, edits = humanize_local("We utilize tools in order to help, due to the fact that it is needed.", "simple", 3)
        self.assertIn("use tools to help", text)
        self.assertIn("because", text)
        self.assertGreater(edits, 2)

    def test_participle_and_adjective_safe(self):
        text, _ = humanize_local("The team has demonstrated skill. The purchased items were fine.", "simple", 3)
        self.assertIn("has shown skill", text)
        self.assertIn("purchased items", text)

    def test_academic_expands_contractions_and_keeps_formal_openers(self):
        text, _ = humanize_local("We can't ignore this. Furthermore, it's clear.", "academic", 3)
        self.assertIn("cannot", text)
        self.assertIn("Furthermore", text)
        self.assertIn("it is clear", text)

    def test_conversational_contracts_but_not_mid_clause_pronouns(self):
        text, _ = humanize_local("We do not know what it is. It is fine.", "conversational", 3)
        self.assertIn("don't", text)
        self.assertIn("what it is", text)
        self.assertIn("It's fine", text)

    def test_filler_is_removed_and_next_word_capitalised(self):
        text, _ = humanize_local("It is important to note that dogs bark.", "simple", 3)
        self.assertEqual(text, "Dogs bark.")

    def test_long_sentence_is_split_but_lists_are_not(self):
        long = ("The committee reviewed the proposal for several weeks before it finally decided to approve the plan, "
                "and the team started working on the first phase of the project immediately after the announcement.")
        text, _ = humanize_local(long, "simple", 4)
        self.assertGreaterEqual(text.count("."), 2)
        listy = "We bought apples, oranges, bananas, grapes, mangoes, pears, plums, cherries, peaches, and lemons for the party this weekend at the market."
        text, _ = humanize_local(listy, "simple", 4)
        self.assertEqual(text.count("."), 1)

    def test_paragraphs_are_preserved(self):
        text, _ = humanize_local("First para.\n\nSecond para.", "simple", 3)
        self.assertEqual(text.count("\n\n"), 1)

    def test_helpers(self):
        self.assertTrue(looks_non_english("வணக்கம் நண்பா"))
        self.assertFalse(looks_non_english("Hello friend"))
        self.assertEqual(clean_model_output("Sure, here is the text:\n\nHello there"), "Hello there")
        self.assertEqual(clean_model_output('"Quoted"'), "Quoted")


class RetrievalTests(unittest.TestCase):
    DOC = "\n\n".join(
        [f"Section {i}. This paragraph talks about gardening topic number {i} and soil." for i in range(60)]
        + ["The refund policy allows returns within 30 days of purchase with a receipt."]
        + [f"Another filler paragraph {i} about weather and clouds." for i in range(60)]
    )

    def test_relevant_context_finds_the_needle_and_stays_small(self):
        context = relevant_context(self.DOC, "What is the refund policy for returns?", budget=1500)
        self.assertIn("refund policy", context)
        self.assertLess(len(context), 2400)

    def test_short_document_returned_whole(self):
        self.assertEqual(relevant_context("Tiny doc.", "anything"), "Tiny doc.")

    def test_extractive_answer(self):
        answer = extractive_answer(self.DOC, "refund policy returns days")
        self.assertIn("30 days", answer)
        self.assertEqual(extractive_answer("Nothing here.", "zebra"), "")


class EndpointTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, token = self.create_account()
        self.headers = {"Authorization": f"Bearer {token}"}

    def test_humanize_works_without_any_llm(self):
        response = self.client.post("/api/ai/humanize", headers=self.headers, json={
            "text": "Furthermore, we utilize numerous tools in order to facilitate work.", "writing_style": "simple", "strength": 3})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["engine"], "local")
        self.assertNotIn("utilize", body["humanized_text"])
        self.assertTrue(body["notice"])

    def test_new_theme_ids_are_accepted(self):
        for theme in ("violet", "aurora-pink", "forest-dark"):
            response = self.client.put("/api/settings/preferences", headers=self.headers, json={"theme": theme})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["theme"], theme)
        bad = self.client.put("/api/settings/preferences", headers=self.headers, json={"theme": "Not Valid!"})
        self.assertEqual(bad.status_code, 422)


if __name__ == "__main__":
    unittest.main()


class PdfPageTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, token = self.create_account()
        self.headers = {"Authorization": f"Bearer {token}"}

    def _pdf(self, pages=3):
        import pymupdf
        doc = pymupdf.open()
        for i in range(pages):
            page = doc.new_page(width=300 + i * 10, height=400)
            page.insert_text((50, 100), f"Original page {i + 1}")
        data = doc.tobytes()
        doc.close()
        return data

    def _texts(self, data):
        import pymupdf
        doc = pymupdf.open(stream=data, filetype="pdf")
        out = [p.get_text().strip() for p in doc]
        sizes = [(round(p.rect.width), round(p.rect.height)) for p in doc]
        doc.close()
        return out, sizes

    def test_insert_blank_page_in_the_middle_keeps_existing_pages(self):
        r = self.client.post("/api/pdf/insert-blank", headers=self.headers,
                             files={"file": ("a.pdf", self._pdf(3), "application/pdf")}, data={"position": "2"})
        self.assertEqual(r.status_code, 200, r.text)
        texts, sizes = self._texts(r.content)
        self.assertEqual(texts, ["Original page 1", "", "Original page 2", "Original page 3"])
        self.assertEqual(r.headers["X-Page-Count"], "4")
        self.assertEqual(sizes[1], sizes[2])  # new page matches the page it was inserted before

    def test_insert_at_first_and_last_position(self):
        r = self.client.post("/api/pdf/insert-blank", headers=self.headers,
                             files={"file": ("a.pdf", self._pdf(2), "application/pdf")}, data={"position": "1"})
        texts, _ = self._texts(r.content)
        self.assertEqual(texts, ["", "Original page 1", "Original page 2"])
        r = self.client.post("/api/pdf/insert-blank", headers=self.headers,
                             files={"file": ("a.pdf", self._pdf(2), "application/pdf")}, data={"position": "3"})
        texts, _ = self._texts(r.content)
        self.assertEqual(texts, ["Original page 1", "Original page 2", ""])

    def test_invalid_position_is_rejected(self):
        for position in ("0", "5", "-1"):
            r = self.client.post("/api/pdf/insert-blank", headers=self.headers,
                                 files={"file": ("a.pdf", self._pdf(2), "application/pdf")}, data={"position": position})
            self.assertEqual(r.status_code, 400, position)

    def test_blank_pdf(self):
        r = self.client.post("/api/pdf/blank", headers=self.headers, data={"pages": "2", "page_size": "Letter"})
        self.assertEqual(r.status_code, 200)
        texts, sizes = self._texts(r.content)
        self.assertEqual(len(texts), 2)
        self.assertEqual(sizes[0], (612, 792))
        self.assertEqual(self.client.post("/api/pdf/blank", headers=self.headers, data={"pages": "0"}).status_code, 400)

    def test_document_chat_falls_back_to_document_text_without_a_model(self):
        text = b"Intro paragraph about the company.\n\nThe refund policy allows returns within 30 days of purchase.\n\nClosing words."
        up = self.client.post("/api/documents/upload", headers=self.headers, files={"file": ("policy.txt", text, "text/plain")})
        self.assertEqual(up.status_code, 200, up.text)
        doc_id = up.json()["id"]
        r = self.client.post(f"/api/ai/documents/{doc_id}/chat", headers=self.headers,
                             json={"message": "What is the refund policy?", "language": "en"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["engine"], "extractive")
        self.assertIn("30 days", r.json()["reply"])


class SummarizeFileTests(ApiTestCase):
    def test_summarize_uploaded_text_file(self):
        _, token = self.create_account()
        h = {"Authorization": f"Bearer {token}"}
        text = " ".join(f"Sentence {i} explains important detail number {i} about the quarterly plan." for i in range(80))
        r = self.client.post("/api/ai/summarize-file", headers=h, files={"file": ("plan.txt", text.encode(), "text/plain")}, data={"length": "short"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertLess(body["summary_words"], body["words"])
        self.assertLessEqual(len(body["summary"]), 900)
        bad = self.client.post("/api/ai/summarize-file", headers=h, files={"file": ("plan.txt", b"hello", "text/plain")}, data={"length": "huge"})
        self.assertEqual(bad.status_code, 400)


class LocalTranslationRoutingTests(unittest.TestCase):
    """Offline translation routing: IndicTrans2 for en->Indic, local Qwen otherwise, never a cloud API."""

    def test_en_to_indic_uses_indictrans2(self):
        async def fake_it2(texts, src, tgt):
            self.assertEqual((src, tgt), ("en", "ta"))
            return ["வணக்கம்" for _ in texts]

        with mock.patch.object(language_service, "_indictrans", fake_it2):
            result = asyncio.run(language_service.translate("Hello", "en", "ta"))
        self.assertEqual(result.engine, "indictrans2")
        self.assertIn("வணக்கம்", result.text)

    def test_tanglish_target_uses_tamil_then_transliterates(self):
        async def fake_it2(texts, src, tgt):
            return ["வணக்கம்" for _ in texts]

        with mock.patch.object(language_service, "_indictrans", fake_it2):
            result = asyncio.run(language_service.translate("Hello", "en", "tanglish"))
        self.assertEqual(result.engine, "indictrans2+transliteration")
        self.assertTrue(result.text.isascii() and result.text.strip())

    def test_indic_to_indic_pivots_through_english_locally(self):
        async def fake_health(timeout=4.0):
            return {"available": True, "en_to_indic": True, "indic_to_en": False}

        async def fake_qwen(text, src, tgt, model=None):
            self.assertEqual((src, tgt), ("ta", "en"))
            return "Hello"

        async def fake_it2(texts, src, tgt):
            self.assertEqual((src, tgt), ("en", "hi"))
            return ["नमस्ते" for _ in texts]

        with mock.patch.object(language_service, "indictrans_health", fake_health), \
             mock.patch.object(language_service, "_qwen_translate", fake_qwen), \
             mock.patch.object(language_service, "_indictrans", fake_it2):
            result = asyncio.run(language_service.translate("வணக்கம்", "ta", "hi"))
        self.assertIn("नमस्ते", result.text)
        self.assertTrue(result.warnings)  # tells the user Qwen handled the Indic->English step

    def test_service_down_is_reported_not_sent_online(self):
        # tests/support.py points INDICTRANS_URL at a closed local port.
        with self.assertRaises(language_service.TranslationUnavailable):
            asyncio.run(language_service.translate("Hello", "en", "ta"))

    def test_provider_order_without_mymemory_is_local_only(self):
        self.assertEqual(engine.provider_order(), ["indictrans", "bharat_tanglish", "llm"])
        self.assertEqual(engine.GOOGLE_CODES, {})


class MyMemoryFallbackTests(unittest.TestCase):
    """The Language Bridge tries MyMemory keys 1 -> 2 -> 3 before local Qwen/IndicTrans2."""

    def test_three_keys_rotate_until_one_works(self):
        calls = []

        async def fake_call(text, src, tgt, key):
            calls.append(key)
            if key != "key3":
                raise mymemory._KeyFailure("quota finished")
            return "नमस्ते"

        with mock.patch.dict(os.environ, {"MYMEMORY_ENABLED": "true", "MYMEMORY_API_KEYS": "key1,key2,key3"}), \
             mock.patch.object(mymemory, "_call", fake_call):
            out = asyncio.run(mymemory.translate("Hello", "en", "hi"))
        self.assertEqual(out, "नमस्ते")
        self.assertEqual(calls, ["key1", "key2", "key3"])

    def test_all_keys_failing_raises_for_local_fallback(self):
        async def fake_call(text, src, tgt, key):
            raise mymemory._KeyFailure("quota finished")

        with mock.patch.dict(os.environ, {"MYMEMORY_ENABLED": "true", "MYMEMORY_API_KEYS": "k1,k2,k3"}), \
             mock.patch.object(mymemory, "_call", fake_call):
            with self.assertRaises(mymemory.MyMemoryUnavailable):
                asyncio.run(mymemory.translate("Hello", "en", "hi"))

    def test_provider_order_puts_mymemory_first_when_enabled(self):
        with mock.patch.dict(os.environ, {"MYMEMORY_ENABLED": "true", "MYMEMORY_API_KEYS": "k1"}):
            self.assertEqual(engine.provider_order()[0], "mymemory")

    def test_translate_with_providers_falls_back_to_local_engine(self):
        class FakeResult:
            text = "வணக்கம்"
            engine = "indictrans2"
            warnings = []

        async def fake_mymemory(text, src, tgt):
            raise mymemory.MyMemoryUnavailable("all MyMemory API keys failed")

        async def fake_local(text, src, tgt):
            return FakeResult()

        with mock.patch.object(mymemory, "is_available", lambda: True), \
             mock.patch.object(mymemory, "translate", fake_mymemory), \
             mock.patch.object(language_service, "translate", fake_local):
            result = asyncio.run(engine.translate_with_providers("Hello", "en", "ta"))
        self.assertEqual(result.provider, "indictrans2")
        self.assertEqual(result.translation, "வணக்கம்")
        self.assertTrue(any("MyMemory" in warning for warning in result.warnings))


class GeminiFallbackTests(unittest.TestCase):
    """The Language Bridge tries Gemini keys 1 -> 2 -> 3 before local Qwen/IndicTrans2."""

    def test_three_keys_rotate_until_one_works(self):
        calls = []

        async def fake_call(text, system, key):
            calls.append(key)
            if key != "key3":
                raise gemini._KeyFailure("quota exhausted")
            return "नमस्ते"

        with mock.patch.dict(os.environ, {"GEMINI_ENABLED": "true", "GEMINI_API_KEYS": "key1,key2,key3"}), \
             mock.patch.object(gemini, "_call", fake_call):
            out = asyncio.run(gemini.translate("Hello", "en", "hi"))
        self.assertEqual(out, "नमस्ते")
        self.assertEqual(calls, ["key1", "key2", "key3"])

    def test_all_keys_failing_raises_for_local_fallback(self):
        async def fake_call(text, system, key):
            raise gemini._KeyFailure("quota exhausted")

        with mock.patch.dict(os.environ, {"GEMINI_ENABLED": "true", "GEMINI_API_KEYS": "k1,k2,k3"}), \
             mock.patch.object(gemini, "_call", fake_call):
            with self.assertRaises(gemini.GeminiUnavailable):
                asyncio.run(gemini.translate("Hello", "en", "hi"))

    def test_provider_order_puts_gemini_first_when_enabled(self):
        with mock.patch.dict(os.environ, {"GEMINI_ENABLED": "true", "GEMINI_API_KEYS": "k1"}):
            self.assertEqual(engine.provider_order()[0], "gemini")

    def test_translate_with_providers_falls_back_to_local_engine(self):
        class FakeResult:
            text = "வணக்கம்"
            engine = "indictrans2"
            warnings = []

        async def fake_gemini(text, src, tgt):
            raise gemini.GeminiUnavailable("all Gemini API keys failed")

        async def fake_local(text, src, tgt):
            return FakeResult()

        with mock.patch.object(gemini, "is_available", lambda: True), \
             mock.patch.object(gemini, "translate", fake_gemini), \
             mock.patch.object(language_service, "translate", fake_local):
            result = asyncio.run(engine.translate_with_providers("Hello", "en", "ta"))
        self.assertEqual(result.provider, "indictrans2")
        self.assertEqual(result.translation, "வணக்கம்")
        self.assertTrue(any("Gemini" in warning for warning in result.warnings))


class LocalEndpointTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, token = self.create_account()
        self.headers = {"Authorization": f"Bearer {token}"}

    def test_translate_without_local_engines_gives_actionable_503(self):
        response = self.client.post("/api/ai/translate", headers=self.headers, json={
            "text": "Hello", "source_language": "en", "target_language": "ta"})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertNotIn("GOOGLE", response.json()["detail"])

    def test_translate_uses_indictrans2_and_reports_provider(self):
        async def fake_it2(texts, src, tgt):
            return ["வணக்கம்" for _ in texts]

        with mock.patch.object(language_service, "_indictrans", fake_it2):
            response = self.client.post("/api/ai/translate", headers=self.headers, json={
                "text": "Hello", "source_language": "en", "target_language": "ta"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("வணக்கம்", response.json()["translation"])
        self.assertIn("indictrans", response.json()["provider"])

    def test_language_check_reports_local_engines(self):
        async def engines():
            return {"indictrans2": {"available": True, "en_to_indic": True}, "qwen": True, "model": "qwen2.5:3b"}

        with mock.patch("app.routers.translation._local_engines", engines):
            body = self.client.get("/api/translation/languages", headers=self.headers).json()
        self.assertIn("indictrans2", body["engines"])
        statuses = {item["code"]: item["status"] for item in body["languages"]}
        self.assertEqual(statuses["ta"], "available")
        self.assertEqual(statuses["tanglish"], "available")

    def test_chat_reports_unreachable_local_model_as_event(self):
        session = self.client.post("/api/chat/sessions", headers=self.headers, json={"title": "t"}).json()
        response = self.client.post("/api/chat/message", headers=self.headers,
                                    json={"text": "hello there", "session_id": session["id"], "stream": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"error"', response.text)
        self.assertIn("Ollama", response.text)
