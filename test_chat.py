import asyncio
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from aiogram.types import MessageEntity, User

from ai import CODE_REFUSAL
from config import load_rules
from main import _is_addressed, _thread_context, chat_answer, decorate_reply, seed_topics
from storage import Storage

BOT_ID = 777
USERNAME = "test_digest_bot"
GROUP = -100123


def make_message(text="привет", entities=None, reply=None, caption=None, caption_entities=None):
    return SimpleNamespace(
        text=text,
        caption=caption,
        entities=entities,
        caption_entities=caption_entities,
        reply_to_message=reply,
    )


class AddressedTest(unittest.TestCase):
    def test_mention(self):
        ent = MessageEntity(type="mention", offset=0, length=len(USERNAME) + 1)
        m = make_message(text=f"@{USERNAME} привет", entities=[ent])
        self.assertTrue(_is_addressed(m, BOT_ID, USERNAME))

    def test_other_mention(self):
        ent = MessageEntity(type="mention", offset=0, length=6)
        m = make_message(text="@other привет", entities=[ent])
        self.assertFalse(_is_addressed(m, BOT_ID, USERNAME))

    def test_mention_in_caption(self):
        ent = MessageEntity(type="mention", offset=0, length=len(USERNAME) + 1)
        m = make_message(text=None, caption=f"@{USERNAME} смотри", caption_entities=[ent])
        self.assertTrue(_is_addressed(m, BOT_ID, USERNAME))

    def test_text_mention(self):
        user = User(id=BOT_ID, is_bot=True, first_name="Bot")
        ent = MessageEntity(type="text_mention", offset=0, length=4, user=user)
        m = make_message(text="Бот привет", entities=[ent])
        self.assertTrue(_is_addressed(m, BOT_ID, USERNAME))

    def test_reply_to_bot(self):
        reply = SimpleNamespace(from_user=SimpleNamespace(id=BOT_ID))
        self.assertTrue(_is_addressed(make_message(reply=reply), BOT_ID, USERNAME))

    def test_reply_to_other(self):
        reply = SimpleNamespace(from_user=SimpleNamespace(id=1))
        self.assertFalse(_is_addressed(make_message(reply=reply), BOT_ID, USERNAME))

    def test_plain_message(self):
        self.assertFalse(_is_addressed(make_message(), BOT_ID, USERNAME))


class RulesTest(unittest.TestCase):
    def test_missing_file(self):
        self.assertEqual(load_rules("no_such_rules_file.md"), "")

    def test_reads_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rules.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write("  нельзя спамить  \n")
            self.assertEqual(load_rules(path), "нельзя спамить")


class ContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "test.db"))

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_thread_filter_and_limit(self):
        now = int(time.time())
        for i in range(15):
            self.storage.save_message(GROUP, i + 1, 5, now - 100 + i, "u", f"ветка5 msg{i}")
        self.storage.save_message(GROUP, 100, None, now - 50, "u", "general msg")
        context = _thread_context(self.storage, GROUP, 5, limit=10)
        self.assertNotIn("general msg", context)
        self.assertNotIn("msg0", context)
        self.assertIn("msg14", context)
        self.assertEqual(len(context.splitlines()), 10)

    def test_general_normalized(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, 1, now - 10, "u", "general msg")
        context = _thread_context(self.storage, GROUP, None)
        self.assertIn("general msg", context)


class SeedTopicsTest(unittest.TestCase):
    def test_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(os.path.join(tmp, "t.db"))
            path = os.path.join(tmp, "topics.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"2": "Технопорно", "bad": "x", "3": ""}, f)
            seed_topics(storage, GROUP, path)
            self.assertEqual(storage.topic_name(GROUP, 2), "Технопорно")
            self.assertIsNone(storage.topic_name(GROUP, 3))
            storage.close()

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(os.path.join(tmp, "t.db"))
            seed_topics(storage, GROUP, os.path.join(tmp, "nope.json"))
            self.assertIsNone(storage.topic_name(GROUP, 2))
            storage.close()


class PersonaTest(unittest.TestCase):
    def test_karkusha_prefix(self):
        self.assertEqual(decorate_reply("[ок] привет", "karkusha", None), "Токсичный ты каркуша... привет")

    def test_zekess_positive(self):
        self.assertEqual(
            decorate_reply("[ок] совет", None, "Максим (Zekess)"),
            "Да хозяин, повинуюсь хозяин. совет",
        )

    def test_zekess_refusal(self):
        self.assertEqual(decorate_reply("[отказ] не буду", "zekess", None), "Извините хозяин, не буду")

    def test_zekess_canned_refusal(self):
        self.assertTrue(decorate_reply(CODE_REFUSAL, "zekess", None).startswith("Извините хозяин"))

    def test_plain_user_marker_stripped(self):
        self.assertEqual(decorate_reply("[ок] привет", "someone", None), "привет")


class ChatFallbackTest(unittest.TestCase):
    def test_vision_fail_text_fallback(self):
        class NoVisionAI:
            async def chat_reply(self, rules, context, text, sender, images=()):
                if images:
                    raise RuntimeError("503")
                return "текстовый ответ"

        answer, ok = asyncio.run(chat_answer(NoVisionAI(), "", "", "привет", "Вася", [b"img"]))
        self.assertEqual(answer, "текстовый ответ")
        self.assertFalse(ok)

    def test_total_fail(self):
        class BrokenAI:
            async def chat_reply(self, *a, **k):
                raise RuntimeError("нет связи")

        answer, ok = asyncio.run(chat_answer(BrokenAI(), "", "", "привет", "Вася", [b"img"]))
        self.assertIn("AI недоступен", answer)
        self.assertFalse(ok)

    def test_vision_ok(self):
        class OkAI:
            async def chat_reply(self, rules, context, text, sender, images=()):
                return "вижу фото"

        answer, ok = asyncio.run(chat_answer(OkAI(), "", "", "привет", "Вася", [b"img"]))
        self.assertEqual(answer, "вижу фото")
        self.assertTrue(ok)


    def test_daily_limit_no_retry(self):
        class LimitAI:
            def __init__(self):
                self.calls = 0

            async def chat_reply(self, *a, **k):
                self.calls += 1
                raise RuntimeError("429 free-models-per-day")

        ai = LimitAI()
        answer, ok = asyncio.run(chat_answer(ai, "", "", "привет", "Вася", [b"img"]))
        self.assertEqual(ai.calls, 1)
        self.assertIn("партия вами недовольна", answer)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()