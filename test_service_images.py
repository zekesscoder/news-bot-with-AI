import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai import AI, CODE_REFUSAL
from config import Config
from main import AIBudget, PHOTO_COOLDOWN, PhotoGate, SERVICE_IMAGE_SCENES, answer_service, answer_service_with_caption, is_service_refusal, post_report
from storage import Storage


def cfg(model="openai/gpt-image-2.5-sunburst"):
    return Config("x", -123, "", "", "", 21, 3, ai_service_image_model=model)


class ServiceImageTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skip("Служебные картинки отключены по запросу пользователя")
    async def test_command_waits_for_image_and_sends_one_captioned_photo(self):
        calls = []
        ready = asyncio.Event()

        class Bot:
            async def send_photo(self, chat_id, **kwargs):
                calls.append(("photo", chat_id, kwargs))

        class FakeAI:
            async def generate_image(self, prompt, model, **kwargs):
                calls.append(("generate", model, kwargs))
                await ready.wait()
                return b"image"

        async def answer(text, **kwargs):
            calls.append(("text", text, kwargs))

        message = SimpleNamespace(answer=answer, message_id=42, chat=SimpleNamespace(id=-123), message_thread_id=10)
        for scene in ("summary", "digest"):
            calls.clear()
            ready.clear()
            with tempfile.TemporaryDirectory() as tmp:
                avatar = Path(tmp) / "avatar.png"
                avatar.write_bytes(b"\x89PNGref")
                with patch("main.AVATAR_PATH", str(avatar)):
                    task = asyncio.create_task(answer_service_with_caption(message, "Собираю…", scene, Bot(), cfg(), FakeAI()))
                    await asyncio.sleep(0)
                    self.assertEqual([c[0] for c in calls], ["generate"])
                    ready.set()
                    await task
            self.assertEqual([c[0] for c in calls], ["generate", "photo"])
            self.assertEqual(calls[1][2]["caption"], "Собираю…")
            self.assertEqual(calls[1][2]["reply_to_message_id"], 42)
            self.assertEqual(calls[1][2]["message_thread_id"], 10)

    @unittest.skip("Служебные картинки отключены по запросу пользователя")
    async def test_command_uses_text_when_generation_or_send_fails(self):
        calls = []

        async def answer(text, **kwargs):
            calls.append(("text", text))

        class Bot:
            async def send_photo(self, *args, **kwargs):
                calls.append(("photo", kwargs["caption"]))
                raise RuntimeError("Telegram unavailable")

        message = SimpleNamespace(answer=answer, message_id=42, chat=SimpleNamespace(id=-123), message_thread_id=None)
        config = cfg()
        with patch("main.generate_service_picture", return_value=None):
            await answer_service_with_caption(message, "Собираю…", "digest", Bot(), config, None)
        self.assertEqual(calls, [("text", "Собираю…")])
        calls.clear()
        with patch("main.generate_service_picture", return_value=b"image"):
            await answer_service_with_caption(message, "Собираю…", "digest", Bot(), cfg(), None)
        self.assertEqual(calls, [("photo", "Собираю…"), ("text", "Собираю…")])

    @unittest.skip("Служебные картинки отключены по запросу пользователя")
    async def test_refusal_waits_for_image_and_sends_caption_once(self):
        calls = []
        reference = b"\x89PNG\r\n\x1a\nref"
        ready = asyncio.Event()

        class Bot:
            async def send_photo(self, chat_id, **kwargs):
                calls.append(("photo", chat_id, kwargs))

        class FakeAI:
            async def generate_image(self, prompt, model, **kwargs):
                calls.append(("generate", model, kwargs))
                await ready.wait()
                return b"image"

        async def answer(text, **kwargs):
            calls.append(("text", text, kwargs))
            return SimpleNamespace(message_id=99)

        message = SimpleNamespace(answer=answer, message_id=42, chat=SimpleNamespace(id=-123), message_thread_id=10)
        with tempfile.TemporaryDirectory() as tmp:
            avatar = Path(tmp) / "avatar.png"
            avatar.write_bytes(reference)
            with patch("main.AVATAR_PATH", str(avatar)):
                task = asyncio.create_task(answer_service(message, "Не могу", "refusal", Bot(), cfg(), FakeAI()))
                await asyncio.sleep(0)
                self.assertEqual(calls[0][0], "generate")
                ready.set()
                await task
        self.assertEqual([c[0] for c in calls], ["generate", "photo"])
        self.assertEqual(calls[0][2]["reference_image"], reference)
        self.assertEqual(calls[0][2]["aspect_ratio"], "1:1")
        self.assertEqual(calls[1][2]["caption"], "Не могу")
        self.assertEqual(calls[1][2]["reply_to_message_id"], 42)
        self.assertEqual(calls[1][2]["message_thread_id"], 10)

    async def test_error_does_not_affect_text(self):
        answers = []
        async def answer(text, **kwargs):
            answers.append(text)
            return SimpleNamespace(message_id=1)
        message = SimpleNamespace(answer=answer, message_id=2, chat=SimpleNamespace(id=-123), message_thread_id=None)
        with patch("main.AVATAR_PATH", "missing-avatar.png"):
            await answer_service(message, "текст", "refusal", None, cfg(), None)
        self.assertEqual(answers, ["текст"])

    async def test_disabled_or_budget_exhausted_does_not_generate(self):
        budget = AIBudget(1, 0, clock=lambda: 0)
        budget.spend()
        async def answer(text, **kwargs):
            return None
        message = SimpleNamespace(answer=answer, message_id=2, chat=SimpleNamespace(id=-123), message_thread_id=None)
        await answer_service(message, "text", "summary", None, cfg(""), None)
        await answer_service(message, "text", "summary", None, cfg(), None, budget)

    async def test_photo_gate_blocks_concurrent_and_cooldown_survives_restart(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "test.db"))
            try:
                gate = PhotoGate(storage, clock=lambda: now[0])
                self.assertTrue(gate.acquire())
                self.assertFalse(gate.acquire())
                gate.release(sent=True)
                gate = PhotoGate(storage, clock=lambda: now[0])
                self.assertFalse(gate.acquire())
                now[0] += PHOTO_COOLDOWN
                self.assertTrue(gate.acquire())
                gate.release()
            finally:
                storage.close()

    @unittest.skip("Служебные картинки отключены по запросу пользователя")
    async def test_concurrent_reply_and_report_generate_only_one_photo(self):
        config = cfg()
        started = asyncio.Event()
        ready = asyncio.Event()
        calls = []

        class FakeAI:
            async def generate_image(self, *args, **kwargs):
                calls.append("generate")
                started.set()
                await ready.wait()
                return b"image"

        class Bot:
            async def send_photo(self, chat_id, **kwargs):
                calls.append("photo")

            async def send_message(self, chat_id, text, **kwargs):
                calls.append("report text")

        async def answer(text, **kwargs):
            calls.append("reply text")

        message = SimpleNamespace(answer=answer, message_id=42, chat=SimpleNamespace(id=-123), message_thread_id=10)
        storage = Storage(":memory:")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                avatar = Path(tmp) / "avatar.png"
                avatar.write_bytes(b"\x89PNGref")
                with patch("main.AVATAR_PATH", str(avatar)):
                    task = asyncio.create_task(answer_service(message, "Не могу", "refusal", Bot(), config, FakeAI()))
                    await started.wait()
                    await post_report(Bot(), config, storage, "Саммари", FakeAI())
                    ready.set()
                    await task
            self.assertEqual(calls.count("generate"), 1)
            self.assertEqual(calls.count("photo"), 1)
            self.assertEqual(calls.count("report text"), 1)
        finally:
            storage.close()

    def test_refusal_detection(self):
        self.assertTrue(is_service_refusal("[отказ] Не, это не по моей части."))
        self.assertTrue(is_service_refusal(CODE_REFUSAL))
        self.assertFalse(is_service_refusal("[ок] Я помогу"))
        self.assertEqual(set(SERVICE_IMAGE_SCENES), {"summary", "digest", "refusal", "error"})


class ReferenceImageTest(unittest.TestCase):
    def test_polza_reference_is_included_in_media_request(self):
        class Client:
            async def post(self, path, **kwargs):
                self.body = kwargs["body"]
                return {"id": "job", "status": "completed", "data": [{"b64_json": "aW1hZ2U="}]}
        ai = AI("key", "https://polza.ai/api/v1", "text")
        ai.image_client = Client()
        self.assertEqual(asyncio.run(ai.generate_image("prompt", "img", "1:1", b"\x89PNGdata")), b"image")
        image = ai.image_client.body["input"]["images"][0]
        self.assertEqual(image["type"], "base64")
        self.assertTrue(image["data"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main()