import asyncio
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from types import SimpleNamespace

from aiogram.types import MessageEntity, User

from ai import CODE_REFUSAL
from config import Config, load_rules
from main import AIBudget, FILE_REPLIES, PRIVATE_MENU_TEXT, STICKER_REPLIES, TIRED_MESSAGE, _is_addressed, _thread_context, chat_answer, decorate_reply, load_allowed_topics, make_router, seed_topics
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


class MediaShameTest(unittest.TestCase):
    class NoAI:
        async def chat_reply(self, *a, **k):
            raise AssertionError("AI не должен вызываться на вложение")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        self.cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        self.build_callbacks()

    def build_callbacks(self):
        router = make_router(self.cfg, self.storage, self.NoAI(), SimpleNamespace(), BOT_ID, USERNAME)
        self.group_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")
        self.private_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_private")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_sticker_message(self, chat_id=GROUP, sticker=True):
        async def answer(text):
            self.answers.append(text)

        return SimpleNamespace(
            text=None, caption=None, entities=None, caption_entities=None,
            reply_to_message=None, photo=None, document=None,
            audio=None, voice=None, video=None, video_note=None,
            sticker=SimpleNamespace(file_id="s") if sticker else None,
            animation=None if sticker else SimpleNamespace(file_id="a"),
            chat=SimpleNamespace(id=chat_id, type="supergroup" if chat_id == GROUP else "private"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=None,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_group_sticker_shames_without_ai(self):
        asyncio.run(self.group_cb(self.make_sticker_message()))
        self.assertEqual(len(self.answers), 1)
        self.assertIn(self.answers[0], STICKER_REPLIES)

    def test_group_animation_shames(self):
        asyncio.run(self.group_cb(self.make_sticker_message(sticker=False)))
        self.assertEqual(len(self.answers), 1)
        self.assertIn(self.answers[0], STICKER_REPLIES)

    def test_cooldown_swallows_second_sticker(self):
        asyncio.run(self.group_cb(self.make_sticker_message()))
        asyncio.run(self.group_cb(self.make_sticker_message()))
        self.assertEqual(len(self.answers), 1)

    def test_private_sticker_gets_menu(self):
        asyncio.run(self.private_cb(self.make_sticker_message(chat_id=42)))
        self.assertEqual(self.answers, [PRIVATE_MENU_TEXT])

    def make_file_message(self, mime="text/plain"):
        async def answer(text):
            self.answers.append(text)

        return SimpleNamespace(
            text=None, caption=None, entities=None, caption_entities=None,
            reply_to_message=None, photo=None,
            document=SimpleNamespace(mime_type=mime, file_id="f"),
            audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=2, message_thread_id=None,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def make_media_message(self, field):
        m = self.make_sticker_message()
        m.sticker = None
        m.animation = None
        setattr(m, field, SimpleNamespace(file_id="x"))
        return m

    def test_group_file_shames_without_ai(self):
        asyncio.run(self.group_cb(self.make_file_message()))
        self.assertEqual(len(self.answers), 1)
        self.assertIn(self.answers[0], FILE_REPLIES)

    def test_private_file_gets_menu(self):
        asyncio.run(self.private_cb(self.make_file_message()))
        self.assertEqual(self.answers, [PRIVATE_MENU_TEXT])

    def test_image_document_not_shamed(self):
        asyncio.run(self.group_cb(self.make_file_message(mime="image/png")))
        self.assertEqual(self.answers, [])

    def test_audio_voice_video_video_note_shame(self):
        for field in ("audio", "voice", "video", "video_note"):
            with self.subTest(field=field):
                self.answers.clear()
                self.build_callbacks()
                asyncio.run(self.group_cb(self.make_media_message(field)))
                self.assertEqual(len(self.answers), 1)
                self.assertIn(self.answers[0], FILE_REPLIES)

    def test_sticker_and_file_cooldowns_independent(self):
        asyncio.run(self.group_cb(self.make_sticker_message()))
        asyncio.run(self.group_cb(self.make_file_message()))
        self.assertEqual(len(self.answers), 2)


class BudgetGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        class NoAI:
            async def chat_reply(self, *a, **k):
                raise AssertionError("AI не должен вызываться при исчерпанном бюджете")

            async def summarize(self, *a, **k):
                raise AssertionError("AI не должен вызываться при исчерпанном бюджете")

        self.budget = AIBudget(2, 1, clock=lambda: 0)
        self.budget.spend()
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        router = make_router(cfg, self.storage, NoAI(), SimpleNamespace(), BOT_ID, USERNAME, budget=self.budget)
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, user_id=1):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text="привет", caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID)),
            photo=None, document=None,
            audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=user_id, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=None,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_tired_message_once_per_day(self):
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(self.answers, [TIRED_MESSAGE])
        asyncio.run(self.cb(self.make_message(user_id=2)))
        self.assertEqual(self.answers, [TIRED_MESSAGE])


class AllowedTopicsLoadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "topics.json")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, content):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(content)

    def test_valid_keys(self):
        self.write(json.dumps({"2": "Технопорно", "bad": "x", "3": ""}))
        self.assertEqual(load_allowed_topics(self.path), {2, 3})

    def test_broken_json(self):
        self.write("{не json")
        self.assertEqual(load_allowed_topics(self.path), set())

    def test_missing_file(self):
        self.assertEqual(load_allowed_topics(self.path), set())


class TopicGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        class NoAI:
            async def chat_reply(self, *a, **k):
                raise AssertionError("AI не должен вызываться в тесте гейта")

        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        router = make_router(cfg, self.storage, NoAI(), SimpleNamespace(), BOT_ID, USERNAME)
        self.group_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")
        self.id_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_id")
        self.trig_patcher = patch(
            "main.load_triggers",
            return_value=[
                {"patterns": ["тест"], "replies": ["да"]},
                {"patterns": ["проверка"], "replies": ["да2"]},
            ],
        )
        self.trig_patcher.start()
        self.topics_patcher = patch("main.load_allowed_topics", return_value={2})
        self.topics_patcher.start()

    def tearDown(self):
        self.trig_patcher.stop()
        self.topics_patcher.stop()
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, text="тест", thread_id=2, chat_type="supergroup", chat_id=GROUP):
        async def answer(t):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None,
            reply_to_message=None, photo=None, document=None,
            audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=chat_id, type=chat_type),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=thread_id,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_unlisted_thread_silent(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=99)))
        self.assertEqual(self.answers, [])

    def test_listed_thread_replies(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=2)))
        self.assertEqual(self.answers, ["да"])

    def test_general_replies(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=1)))
        asyncio.run(self.group_cb(self.make_message(text="проверка", thread_id=None)))
        self.assertEqual(self.answers, ["да", "да2"])

    def test_private_replies(self):
        asyncio.run(self.group_cb(self.make_message(chat_type="private", chat_id=42, thread_id=None)))
        self.assertEqual(self.answers, ["да"])

    def test_command_gated_in_unlisted_thread(self):
        asyncio.run(self.id_cb(self.make_message(text="/id", thread_id=99)))
        self.assertEqual(self.answers, [])


if __name__ == "__main__":
    unittest.main()