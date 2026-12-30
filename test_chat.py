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
from ai import AI, EMPTY_REPLY
from emotes import extract_emote
from main import AIBudget, FILE_REPLIES, PRIVATE_MENU_TEXT, STICKER_REPLIES, TIRED_MESSAGE, _is_addressed, _thread_context, chat_answer, decorate_reply, looks_like_help, looks_like_style, make_router, is_on_topic, is_social, seed_topics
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

    def test_zekess_no_prefix(self):
        self.assertEqual(decorate_reply("[ок] совет", None, "Максим (Zekess)"), "совет")

    def test_zekess_refusal_no_prefix(self):
        self.assertEqual(decorate_reply("[отказ] не буду", "zekess", None), "не буду")

    def test_zekess_canned_refusal_no_prefix(self):
        self.assertEqual(decorate_reply(CODE_REFUSAL, "zekess", None), CODE_REFUSAL)

    def test_plain_user_marker_stripped(self):
        self.assertEqual(decorate_reply("[ок] привет", "someone", None), "привет")


class ChatFallbackTest(unittest.TestCase):
    def test_vision_fail_text_fallback(self):
        class NoVisionAI:
            async def vision_chat(self, rules, context, text, sender, images, calm=False):
                return None

            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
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
            async def vision_chat(self, rules, context, text, sender, images, calm=False):
                return "вижу фото"

            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
                return "вижу фото"

        answer, ok = asyncio.run(chat_answer(OkAI(), "", "", "привет", "Вася", [b"img"]))
        self.assertEqual(answer, "вижу фото")
        self.assertTrue(ok)


    def test_background_passed_to_ai(self):
        captured = {}

        class BgAI:
            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
                captured["bg"] = background
                return "[ок] привет"

        asyncio.run(chat_answer(BgAI(), "", "", "привет", "Вася", (), background="любит мозы"))
        self.assertEqual(captured["bg"], "любит мозы")

    def test_daily_limit_no_retry(self):
        class LimitAI:
            def __init__(self):
                self.calls = 0

            async def vision_chat(self, *a, **k):
                self.calls += 1
                raise RuntimeError("429 free-models-per-day")

            async def chat_reply(self, *a, **k):
                self.calls += 1
                raise RuntimeError("429 free-models-per-day")

        ai = LimitAI()
        answer, ok = asyncio.run(chat_answer(ai, "", "", "привет", "Вася", [b"img"]))
        self.assertEqual(ai.calls, 1)
        self.assertIn("партия вами недовольна", answer)
        self.assertFalse(ok)


class LooksLikeHelpTest(unittest.TestCase):
    def test_questions_and_keywords(self):
        self.assertTrue(looks_like_help("пришли рейтинг машин"))
        self.assertTrue(looks_like_help("как настроить мозу?"))
        self.assertTrue(looks_like_help("какие имбы"))
        self.assertFalse(looks_like_help("привет друг"))
        self.assertFalse(looks_like_help("ахаха"))


class HelpFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.storage.set_topic_name(GROUP, 41, "LMU")
        self.answers = []
        self.help_calls = []
        self.chat_calls = []
        self.search_calls = []
        self.search_results = [{"title": "t", "url": "https://example.com", "body": "b"}]

        class AI:
            async def help_reply(self, text, results, branch):
                self.help_calls.append((text, branch, list(results)))
                return self.help_answer

            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
                self.chat_calls.append(text)
                return "[ок] привет"

        self.ai = AI()
        self.ai.help_calls = self.help_calls
        self.ai.chat_calls = self.chat_calls
        self.ai.help_answer = "топ-3: [1]"
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=41,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME, search_fn=self.fake_search
        )
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def fake_search(self, query, max_results=5):
        self.search_calls.append(query)
        return self.search_results

    def make_message(self, text, thread_id):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID, full_name="Бот")),
            photo=None, document=None, audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=thread_id,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_home_help_recommends_without_search(self):
        asyncio.run(self.cb(self.make_message("3 имбы на воткинс глене в lmu?", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.help_calls[0][1], "общий чат")
        self.assertEqual(self.help_calls[0][2], [])
        self.assertEqual(self.chat_calls, [])

    def test_home_non_question_no_search(self):
        asyncio.run(self.cb(self.make_message("ну хоть что то щас поправлю", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, ["ну хоть что то щас поправлю"])

    def test_empty_help_falls_back_to_chat(self):
        self.ai.help_answer = EMPTY_REPLY
        asyncio.run(self.cb(self.make_message("как работает рейтинг?", 41)))
        self.assertEqual(len(self.help_calls), 1)
        self.assertEqual(self.chat_calls, ["как работает рейтинг?"])
        self.assertNotIn("Источники", self.answers[-1])

    def test_help_without_results_uses_knowledge(self):
        asyncio.run(self.cb(self.make_message("как работает рейтинг в симе?", 41)))
        self.assertEqual(len(self.help_calls), 1)
        self.assertEqual(self.help_calls[0][2], [])
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, [])
        self.assertNotIn("Источники", self.answers[-1])

    def test_home_question_helps(self):
        asyncio.run(self.cb(self.make_message("какие имбы в lmu?", 41)))
        self.assertEqual(len(self.help_calls), 1)
        self.assertEqual(self.search_calls, [])

    def test_home_banter_no_search(self):
        asyncio.run(self.cb(self.make_message("привет друг", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, ["привет друг"])

    def test_other_thread_silent_even_addressed(self):
        asyncio.run(self.cb(self.make_message("как работает рейтинг в симе?", 63)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.help_calls, [])
        self.assertEqual(self.chat_calls, [])
        self.assertEqual(self.answers, [])
        rows = self.storage.messages_between(GROUP, int(time.time()) - 60, int(time.time()) + 60)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["thread_id"], 63)

    def test_general_silent_now(self):
        asyncio.run(self.cb(self.make_message("привет друг", 1)))
        self.assertEqual(self.answers, [])

    def test_home_off_topic_free_chat(self):
        asyncio.run(self.cb(self.make_message("найди песни ивана золо", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, ["найди песни ивана золо"])

    def test_community_answered_from_rules(self):
        asyncio.run(self.cb(self.make_message("что это за чат, можешь объяснить?", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, ["что это за чат, можешь объяснить?"])

    def test_on_topic(self):
        self.assertFalse(is_on_topic("найди песни ивана золо"))
        self.assertTrue(is_on_topic("как работает рейтинг в симе"))

    def test_social_not_refused(self):
        self.assertTrue(is_social("как настроение? Может будем дружить?"))
        asyncio.run(self.cb(self.make_message("как настроение? Может будем дружить?", 41)))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.chat_calls, ["как настроение? Может будем дружить?"])


class HomeToneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        class CaptureAI:
            def __init__(self):
                self.calm = None

            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
                self.calm = calm
                return "[ок] полезно"

        self.ai = CaptureAI()
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=2,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME,
            search_fn=lambda query, max_results=5: [],
        )
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, thread_id):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text="помоги с выбором", caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID, full_name="Бот")),
            photo=None, document=None, audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=thread_id,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_home_not_calm(self):
        asyncio.run(self.cb(self.make_message(thread_id=2)))
        self.assertFalse(self.ai.calm)

    def test_other_thread_silent(self):
        asyncio.run(self.cb(self.make_message(thread_id=1)))
        self.assertEqual(self.answers, [])
        self.assertIsNone(self.ai.calm)


class VisionFallbackTest(unittest.TestCase):
    def test_fallback_model_used_after_429(self):
        ai = AI("key", "http://x", "primary", vision_fallback="fallback")
        calls = []

        async def fake_complete(system, text, images, temperature, max_tokens, model=None):
            calls.append(model)
            if model == "primary":
                raise RuntimeError("429 provider")
            return "вижу"

        with patch.object(ai, "_complete", new=fake_complete):
            reply = asyncio.run(ai.vision_chat("", "", "t", "s", [b"img"]))
        self.assertEqual(reply, "вижу")
        self.assertEqual(calls, ["primary", "fallback"])

    def test_all_fail_returns_none(self):
        ai = AI("key", "http://x", "primary", vision_fallback="fallback")

        async def fake_complete(*a, **k):
            raise RuntimeError("503 provider")

        with patch.object(ai, "_complete", new=fake_complete):
            reply = asyncio.run(ai.vision_chat("", "", "t", "s", [b"img"]))
        self.assertIsNone(reply)

    def test_per_day_propagates(self):
        ai = AI("key", "http://x", "primary", vision_fallback="fallback")

        async def fake_complete(*a, **k):
            raise RuntimeError("429 free-models-per-day")

        with patch.object(ai, "_complete", new=fake_complete):
            with self.assertRaises(RuntimeError):
                asyncio.run(ai.vision_chat("", "", "t", "s", [b"img"]))


class MediaShameTest(unittest.TestCase):
    class NoAI:
        async def chat_reply(self, *a, **k):
            raise AssertionError("AI не должен вызываться на вложение")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.reply_ids = []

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

    def make_sticker_message(self, chat_id=GROUP, sticker=True, addressed=True):
        async def answer(text, **kw):
            self.answers.append(text)
            self.reply_ids.append(kw.get("reply_to_message_id"))

        return SimpleNamespace(
            text=None, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID)) if addressed else None,
            photo=None, document=None,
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
        self.assertEqual(self.reply_ids, [1])

    def test_group_animation_shames(self):
        asyncio.run(self.group_cb(self.make_sticker_message(sticker=False)))
        self.assertEqual(len(self.answers), 1)
        self.assertIn(self.answers[0], STICKER_REPLIES)

    def test_unaddressed_sticker_silent(self):
        asyncio.run(self.group_cb(self.make_sticker_message(addressed=False)))
        self.assertEqual(self.answers, [])

    def test_cooldown_swallows_second_sticker(self):
        asyncio.run(self.group_cb(self.make_sticker_message()))
        asyncio.run(self.group_cb(self.make_sticker_message()))
        self.assertEqual(len(self.answers), 1)

    def test_private_sticker_gets_menu(self):
        asyncio.run(self.private_cb(self.make_sticker_message(chat_id=42)))
        self.assertEqual(self.answers, [PRIVATE_MENU_TEXT])

    def make_file_message(self, mime="text/plain", addressed=True):
        async def answer(text, **kw):
            self.answers.append(text)

        return SimpleNamespace(
            text=None, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID)) if addressed else None,
            photo=None,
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
        asyncio.run(self.group_cb(self.make_file_message(mime="image/png", addressed=False)))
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


class HomeGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        class NoAI:
            async def chat_reply(self, *a, **k):
                raise AssertionError("AI не должен вызываться в тесте гейта")

        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=2,
        )
        router = make_router(cfg, self.storage, NoAI(), SimpleNamespace(), BOT_ID, USERNAME)
        self.group_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")
        self.rules_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_rules")
        self.id_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_id")
        self.trig_patcher = patch(
            "main.load_triggers",
            return_value=[
                {"patterns": ["тест"], "replies": ["да"]},
                {"patterns": ["проверка"], "replies": ["да2"]},
            ],
        )
        self.trig_patcher.start()

    def tearDown(self):
        self.trig_patcher.stop()
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, text="тест", thread_id=2, chat_type="supergroup", chat_id=GROUP):
        async def answer(t, **kw):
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

    def test_general_now_silent(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=1)))
        asyncio.run(self.group_cb(self.make_message(thread_id=None)))
        self.assertEqual(self.answers, [])

    def test_home_trigger_replies(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=2)))
        self.assertEqual(self.answers, ["да"])

    def test_home_replies(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=2)))
        asyncio.run(self.group_cb(self.make_message(text="проверка", thread_id=2)))
        self.assertEqual(self.answers, ["да", "да2"])

    def test_private_replies(self):
        asyncio.run(self.group_cb(self.make_message(chat_type="private", chat_id=42, thread_id=None)))
        self.assertEqual(self.answers, ["да"])

    def test_command_gated_in_unlisted_thread(self):
        asyncio.run(self.rules_cb(self.make_message(text="/rules", thread_id=99)))
        self.assertEqual(self.answers, [])

    def test_id_gated_outside_home(self):
        asyncio.run(self.id_cb(self.make_message(text="/id", thread_id=99)))
        self.assertEqual(self.answers, [])
        asyncio.run(self.id_cb(self.make_message(text="/id", thread_id=2)))
        self.assertEqual(len(self.answers), 1)
        self.assertIn("chat_id", self.answers[0])

    def test_reads_all_threads(self):
        asyncio.run(self.group_cb(self.make_message(thread_id=99)))
        rows = self.storage.messages_between(GROUP, int(time.time()) - 60, int(time.time()) + 60)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["thread_id"], 99)


class LooksLikeStyleTest(unittest.TestCase):
    def test_style_requests(self):
        self.assertTrue(looks_like_style("напиши дайджест в рифм"))
        self.assertTrue(looks_like_style("давай хотя бы два четверостишья про сегодняшние сообщения"))
        self.assertTrue(looks_like_style("ответь в рифму"))
        self.assertTrue(looks_like_style("сделай саммари в стиле пирата"))
        self.assertTrue(looks_like_style("напиши хайку про чат"))
        self.assertTrue(looks_like_style("зарифмуй итоги дня"))

    def test_non_style(self):
        self.assertFalse(looks_like_style("привет друг"))
        self.assertFalse(looks_like_style("какие имбы в lmu?"))
        self.assertFalse(looks_like_style("что за стихи ты знаешь?"))
        self.assertFalse(looks_like_style("найди песни ивана золо"))


class StyleFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.style_calls = []
        self.chat_calls = []

        class AI:
            async def style_reply(self, context, text, sender):
                self.style_calls.append((context, text, sender))
                if self.style_error:
                    raise self.style_error
                return self.style_answer

            async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
                self.chat_calls.append(text)
                return "[ок] привет"

        self.ai = AI()
        self.ai.style_calls = self.style_calls
        self.ai.chat_calls = self.chat_calls
        self.ai.style_answer = "рифмованный дайджест"
        self.ai.style_error = None
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=41,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME,
            search_fn=lambda query, max_results=5: [],
        )
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, text, thread_id=41):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID, full_name="Бот")),
            photo=None, document=None, audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=10, message_thread_id=thread_id,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_rhyme_digest_uses_day_context(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, 41, now - 100, "Вася", "купил руль")
        self.storage.save_message(GROUP, 2, 63, now - 50, "Петя", "леденец просрочен")
        asyncio.run(self.cb(self.make_message("напиши дайджест в рифм")))
        self.assertEqual(len(self.style_calls), 1)
        self.assertEqual(self.chat_calls, [])
        context = self.style_calls[0][0]
        self.assertIn("купил руль", context)
        self.assertIn("леденец просрочен", context)
        self.assertEqual(self.answers, ["рифмованный дайджест"])

    def test_quatrains_request(self):
        asyncio.run(self.cb(self.make_message("давай хотя бы два четверостишья про сегодняшние сообщения")))
        self.assertEqual(len(self.style_calls), 1)
        self.assertEqual(self.chat_calls, [])

    def test_style_error_falls_back_to_chat(self):
        self.ai.style_error = RuntimeError("сбой провайдера")
        asyncio.run(self.cb(self.make_message("напиши дайджест в рифм")))
        self.assertEqual(self.chat_calls, ["напиши дайджест в рифм"])
        self.assertEqual(self.answers, ["привет"])

    def test_empty_style_falls_back_to_chat(self):
        self.ai.style_answer = EMPTY_REPLY
        asyncio.run(self.cb(self.make_message("напиши дайджест в рифм")))
        self.assertEqual(self.chat_calls, ["напиши дайджест в рифм"])

    def test_non_style_goes_to_chat(self):
        asyncio.run(self.cb(self.make_message("привет друг")))
        self.assertEqual(self.style_calls, [])
        self.assertEqual(self.chat_calls, ["привет друг"])


class EmoteTest(unittest.TestCase):
    def test_extract_emote_tag(self):
        clean, name = extract_emote("[ок] привет [emo:happy]")
        self.assertEqual(clean, "[ок] привет")
        self.assertEqual(name, "happy")

    def test_extract_emote_default(self):
        clean, name = extract_emote("[отказ] не буду", "anyway")
        self.assertEqual(clean, "[отказ] не буду")
        self.assertEqual(name, "anyway")


if __name__ == "__main__":
    unittest.main()