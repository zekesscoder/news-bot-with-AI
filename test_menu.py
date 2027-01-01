import asyncio
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from ai import parse_score_reply
from config import Config
from config import set_env_value as real_set_env_value
from digest import build_cache, split_text
from main import AIBudget, BACKGROUND_COOLDOWN, PRIVATE_MENU_TEXT, fits_caption, mail_parts, make_router, morning_report, pick_background, post_report, run_summary_pass
from storage import Storage

GROUP = -100123
BOT_ID = 777
USERNAME = "test_menu_bot"


class FakeAI:
    async def poster_scene(self, text, women=0):
        return ""

    async def generate_image(self, prompt, model, aspect_ratio="4:3"):
        return None

    async def summarize(self, *a, **k):
        return "тестовое саммари"

    async def score_and_summarize(self, name, block, threshold):
        return {1: 9}, "тестовое саммари"

    async def brief_summary(self, notes, previous, limit):
        self.brief_calls = getattr(self, "brief_calls", []) + [(notes, previous)]
        return notes

    async def chat_reply(self, rules, context, text, sender, images=(), background="", calm=False):
        self.last_background = background
        self.last_calm = calm
        return "[ок] привет"


def make_cfg(**kw):
    base = dict(
        tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
        digest_hour=18, tz_offset_hours=3,
    )
    base.update(kw)
    return Config(**base)


class SubscriptionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_toggle_and_list(self):
        self.assertFalse(self.storage.is_subscribed(1))
        self.storage.subscribe(2)
        self.storage.subscribe(1)
        self.storage.subscribe(1)
        self.assertTrue(self.storage.is_subscribed(1))
        self.assertEqual(self.storage.subscriber_ids(), [1, 2])
        self.storage.unsubscribe(1)
        self.assertFalse(self.storage.is_subscribed(1))
        self.assertEqual(self.storage.subscriber_ids(), [2])


class BuildCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_counts_authors_hidden_links(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, None, now - 100, "Вася", "привет")
        self.storage.save_message(GROUP, 2, None, now - 50, "Вася", "как дела")
        self.storage.save_message(GROUP, 3, 7, now - 10, "Петя", "гонка")
        self.storage.set_topic_name(GROUP, 7, "гонка5")
        text = build_cache(self.storage, GROUP)
        self.assertIn("без AI", text)
        self.assertIn("General</b>: 2 сообщений, важных 0", text)
        self.assertIn("Вася (2)", text)
        self.assertIn('<a href="https://t.me/c/', text)
        self.assertNotIn("привет", text)
        self.assertIn("гонка</a>", text)

    def test_importance_selection(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, None, now - 500, "Вася", "ахаха")
        self.storage.save_message(GROUP, 2, None, now - 400, "Вася", "какую базу потянет moza?")
        self.storage.save_message(GROUP, 3, None, now - 300, "Петя", "купил руль")
        self.storage.save_message(GROUP, 4, None, now - 200, "Петя", "", photo_file_id="ph")
        text = build_cache(self.storage, GROUP)
        self.assertNotIn("ахаха", text)
        self.assertIn("какую базу потянет moza?", text)
        self.assertIn("купил руль", text)
        self.assertIn("[фото]", text)

    def test_multiline_anchor_survives_split(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, None, now - 100, "Вася", "строка раз\n\nстрока два?")
        text = build_cache(self.storage, GROUP)
        anchors = re.findall(r'<a href="[^"]+">(.*?)</a>', text, re.S)
        self.assertTrue(anchors)
        self.assertTrue(all("\n" not in a for a in anchors))
        for chunk in split_text(text):
            self.assertEqual(chunk.count("<a "), chunk.count("</a>"))
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))

    def test_cap_three_important_per_thread(self):
        now = int(time.time())
        self.storage.save_message(GROUP, 1, None, now - 500, "Вася", "какую базу потянет moza?")
        self.storage.save_message(GROUP, 2, None, now - 400, "Петя", "купил руль")
        self.storage.save_message(GROUP, 3, None, now - 300, "Петя", "", photo_file_id="ph")
        self.storage.save_message(GROUP, 4, None, now - 200, "Катя", "длинный пост " + "я" * 130)
        text = build_cache(self.storage, GROUP)
        self.assertNotIn("какую базу потянет moza?", text)
        self.assertIn("длинный пост", text)

    def test_empty(self):
        text = build_cache(self.storage, GROUP)
        self.assertIn("сообщений не было", text)


class MenuHandlersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.markups = []

        class Bot:
            async def get_chat_member(self, chat_id, user_id):
                raise TelegramBadRequest(None, "not in group")

        router = make_router(make_cfg(), self.storage, FakeAI(), Bot(), BOT_ID, USERNAME)
        self.private_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_private")
        self.start_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_private_start")
        self.cache_cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_cache")
        self.sub_cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_subscribe")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self):
        async def answer(t, **kw):
            self.answers.append(t)
            if "reply_markup" in kw:
                self.markups.append(kw["reply_markup"])

        async def answer_photo(photo=None, caption=None, **kw):
            self.answers.append(caption)
            if "reply_markup" in kw:
                self.markups.append(kw["reply_markup"])

        return SimpleNamespace(
            text="привет", chat=SimpleNamespace(id=42, type="private"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            answer=answer, answer_photo=answer_photo,
        )

    def make_query(self):
        async def answer(t, **kw):
            self.answers.append(t)

        async def edit_reply_markup(**kw):
            self.markups.append(kw.get("reply_markup"))

        async def qanswer(*a, **kw):
            pass

        return SimpleNamespace(
            from_user=SimpleNamespace(id=1),
            answer=qanswer,
            message=SimpleNamespace(answer=answer, edit_reply_markup=edit_reply_markup),
        )

    def test_private_text_canned(self):
        asyncio.run(self.private_cb(self.make_message()))
        self.assertEqual(self.answers, [PRIVATE_MENU_TEXT])

    def test_private_start_menu(self):
        asyncio.run(self.start_cb(self.make_message()))
        self.assertEqual(len(self.answers), 1)
        self.assertEqual(len(self.markups), 1)

    def test_private_start_without_avatar_falls_back_to_text(self):
        with patch("main.AVATAR_PATH", os.path.join(self.tmp.name, "nope.png")):
            asyncio.run(self.start_cb(self.make_message()))
        self.assertEqual(len(self.answers), 1)
        self.assertEqual(len(self.markups), 1)

    def test_cache_button_sends_file(self):
        path = os.path.join(self.tmp.name, "cache.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("сводка тест")
        with patch("main.CACHE_PATH", path):
            asyncio.run(self.cache_cb(self.make_query()))
        self.assertEqual(self.answers, ["сводка тест"])

    def test_cache_missing_file(self):
        with patch("main.CACHE_PATH", os.path.join(self.tmp.name, "nope.txt")):
            asyncio.run(self.cache_cb(self.make_query()))
        self.assertIn("Сводка ещё не собрана", self.answers[0])

    def test_subscribe_toggle(self):
        asyncio.run(self.sub_cb(self.make_query()))
        self.assertTrue(self.storage.is_subscribed(1))
        asyncio.run(self.sub_cb(self.make_query()))
        self.assertFalse(self.storage.is_subscribed(1))
        self.assertEqual(len(self.markups), 2)


class MailPartsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.sent = []

        class Bot:
            async def send_message(bot_self, chat_id, text, **kw):
                if chat_id == 2:
                    raise TelegramForbiddenError(None, "bot was blocked by the user")
                bot_self.sent.append((chat_id, text))

            async def send_photo(bot_self, chat_id, photo=None, caption=None, **kw):
                if chat_id == 2:
                    raise TelegramForbiddenError(None, "bot was blocked by the user")
                bot_self.photos.append((chat_id, caption))

        self.bot = Bot()
        self.bot.sent = self.sent
        self.bot.photos = []

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_mail_and_auto_unsubscribe_blocked(self):
        self.storage.subscribe(1)
        self.storage.subscribe(2)
        asyncio.run(mail_parts(self.bot, self.storage, ["часть 1", "часть 2"]))
        self.assertEqual(self.sent, [(1, "часть 1"), (1, "часть 2")])
        self.assertEqual(self.storage.subscriber_ids(), [1])

    def test_mail_with_image_photo_then_full_text(self):
        self.storage.subscribe(1)
        asyncio.run(mail_parts(self.bot, self.storage, ["часть 1", "часть 2"], image=b"\x89PNGfake"))
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(self.sent, [(1, "часть 1"), (1, "часть 2")])
        chat_id, caption = self.bot.photos[0]
        self.assertEqual(chat_id, 1)
        self.assertIn("описание", caption)


class MorningReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.storage.save_message(GROUP, 1, None, int(time.time()) - 10, "Вася", "привет")
        self.sent = []

        class Bot:
            async def send_message(bot_self, chat_id, text, **kw):
                bot_self.sent.append((chat_id, kw.get("message_thread_id")))

        self.bot = Bot()
        self.bot.sent = self.sent

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_general_when_home_zero(self):
        asyncio.run(morning_report(self.bot, make_cfg(home_thread_id=0), self.storage, FakeAI()))
        self.assertTrue(self.sent)
        self.assertTrue(all(thread is None for _, thread in self.sent))

    def test_home_thread_when_set(self):
        asyncio.run(morning_report(self.bot, make_cfg(home_thread_id=42), self.storage, FakeAI()))
        self.assertTrue(self.sent)
        self.assertTrue(all(thread == 42 for chat, thread in self.sent if chat == GROUP))


class PassTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        now = int(time.time())
        self.storage.save_message(GROUP, 1, None, now - 100, "Вася", "продам модель порше")
        self.storage.save_message(GROUP, 2, None, now - 50, "Вася", "ахаха")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_pass_scores_and_summary(self):
        text = asyncio.run(run_summary_pass(make_cfg(), self.storage, FakeAI()))
        self.assertIn("саммари нейронки", text)
        self.assertIn("тестовое саммари", text)
        row = self.storage.db.execute("SELECT importance FROM messages WHERE message_id = 1").fetchone()
        self.assertEqual(row["importance"], 9)
        self.assertIsNotNone(self.storage.get_meta("last_pass_ts"))

    def test_recent_summary_is_updated(self):
        ai = FakeAI()
        asyncio.run(run_summary_pass(make_cfg(), self.storage, ai))
        self.storage.set_meta("last_pass_ts", int(time.time()) - 3600)
        self.storage.save_message(GROUP, 50, None, int(time.time()) - 5, "Петя", "свежая новость")
        asyncio.run(run_summary_pass(make_cfg(), self.storage, ai))
        self.assertIn("тестовое саммари", ai.brief_calls[-1][1])

    def test_old_summary_is_not_reused(self):
        ai = FakeAI()
        asyncio.run(run_summary_pass(make_cfg(), self.storage, ai))
        self.storage.set_meta("last_pass_ts", int(time.time()) - 5 * 3600)
        self.storage.save_message(GROUP, 50, None, int(time.time()) - 5, "Петя", "свежая новость")
        asyncio.run(run_summary_pass(make_cfg(), self.storage, ai))
        self.assertEqual(ai.brief_calls[-1][1], "")

    def test_summary_fits_limit(self):
        class VerboseAI(FakeAI):
            async def brief_summary(self, notes, previous, limit):
                return "\n".join(f"Ветка {i} — " + "слово " * 60 for i in range(30))

        text = asyncio.run(run_summary_pass(make_cfg(), self.storage, VerboseAI()))
        self.assertTrue(fits_caption(text))

    def test_summary_photo_and_text_in_one_message(self):
        photos, messages = [], []

        class Bot:
            async def send_photo(self, chat_id, photo=None, caption=None, **kw):
                photos.append((chat_id, caption))

            async def send_message(self, chat_id, text, **kw):
                messages.append(text)

        async def fake_image(*args):
            return b"\x89PNGfake"

        self.storage.subscribe(1)
        with patch("main.build_topic_image", fake_image):
            asyncio.run(post_report(Bot(), make_cfg(), self.storage, "<b>саммари</b>", FakeAI()))
        self.assertEqual(photos, [(GROUP, "<b>саммари</b>")])
        self.assertEqual(messages, ["<b>саммари</b>"])

    def test_second_pass_keeps_day_window(self):
        asyncio.run(run_summary_pass(make_cfg(), self.storage, FakeAI()))
        text = asyncio.run(run_summary_pass(make_cfg(), self.storage, FakeAI()))
        self.assertIn("тестовое саммари", text)

    def test_ai_failure_fallback_scores(self):
        class BrokenAI:
            async def score_and_summarize(self, *a, **k):
                raise RuntimeError("нет связи")

        text = asyncio.run(run_summary_pass(make_cfg(), self.storage, BrokenAI()))
        self.assertIn("Коротко по веткам", text)
        row = self.storage.db.execute("SELECT importance FROM messages WHERE message_id = 1").fetchone()
        self.assertEqual(row["importance"], 9)

    def test_parse_score_reply_clamps(self):
        scores, summary = parse_score_reply('{"scores": {"1": 15, "2": -3}, "summary": " ok "}')
        self.assertEqual(scores, {1: 10, 2: 0})
        self.assertEqual(summary, "ok")
        with self.assertRaises(Exception):
            parse_score_reply("не json")

    def test_parse_score_reply_fenced_and_preamble(self):
        scores, summary = parse_score_reply('```json\n{"scores": {"1": 9}, "summary": "s"}\n```')
        self.assertEqual(scores, {1: 9})
        scores, summary = parse_score_reply('Вот JSON: {"scores": {"2": 7}, "summary": "t"} hope it helps')
        self.assertEqual(scores, {2: 7})
        self.assertEqual(summary, "t")

    def test_parse_score_reply_skips_placeholder_keys(self):
        scores, summary = parse_score_reply('{"scores": {"id": 7, "5": 6}, "summary": "s"}')
        self.assertEqual(scores, {5: 6})
        self.assertEqual(summary, "s")


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.query_answers = []
        self.env_path = os.path.join(self.tmp.name, ".env")
        with open(self.env_path, "w", encoding="utf-8") as f:
            f.write("AI_DAILY_CAP=1000\n")
        self.cfg = make_cfg()
        self.budget = AIBudget(1000, 400, clock=lambda: 0)
        self.sent = []

        async def get_chat_member(chat_id, user_id):
            return SimpleNamespace(status="administrator")

        async def send_message(chat_id, text, **kw):
            self.sent.append((chat_id, kw.get("message_thread_id")))

        bot = SimpleNamespace(get_chat_member=get_chat_member, send_message=send_message)
        self.router = make_router(self.cfg, self.storage, FakeAI(), bot, BOT_ID, USERNAME, budget=self.budget)
        router = self.router
        self.settings_cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_settings")
        self.set_cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_set")
        self.private_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_private")
        self.env_patcher = patch(
            "main.set_env_value", side_effect=lambda k, v: real_set_env_value(k, v, self.env_path)
        )
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()
        self.storage.close()
        self.tmp.cleanup()

    def make_query(self, data):
        async def answer(t, **kw):
            self.answers.append(t)

        async def qanswer(t=None, **kw):
            self.query_answers.append(t)

        return SimpleNamespace(
            data=data, from_user=SimpleNamespace(id=1), answer=qanswer,
            message=SimpleNamespace(answer=answer),
        )

    def make_message(self, text):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=42, type="private"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1,
            answer=answer,
        )

    def test_settings_lists_current_values(self):
        asyncio.run(self.settings_cb(self.make_query("settings")))
        self.assertIn("Настройки бота", self.answers[-1])

    def test_set_flow_applies_live(self):
        asyncio.run(self.set_cb(self.make_query("set:AI_DAILY_CAP")))
        asyncio.run(self.private_cb(self.make_message("500")))
        self.assertEqual(self.cfg.ai_daily_cap, 500)
        self.assertEqual(self.budget.daily_cap, 500)
        with open(self.env_path, encoding="utf-8") as f:
            self.assertIn("AI_DAILY_CAP=500", f.read())
        self.assertIn("Применил AI_DAILY_CAP=500", self.answers[-1])

    def test_invalid_value_reprompts(self):
        asyncio.run(self.set_cb(self.make_query("set:CACHE_MIN_IMPORTANCE")))
        asyncio.run(self.private_cb(self.make_message("99")))
        self.assertIn("Не подошло", self.answers[-1])
        self.assertEqual(self.cfg.cache_min_importance, 8)
        asyncio.run(self.private_cb(self.make_message("7")))
        self.assertEqual(self.cfg.cache_min_importance, 7)

    def test_summary_command_updates_cache(self):
        cb = next(h.callback for h in self.router.message.handlers if h.callback.__name__ == "cmd_summary")
        path = os.path.join(self.tmp.name, "cache.txt")
        with patch("main.CACHE_PATH", path):
            asyncio.run(cb(self.make_message("/summary")))
        self.assertEqual(self.answers, ["Пересобираю саммари…"])
        with open(path, encoding="utf-8") as f:
            self.assertIn("саммари нейронки", f.read())
        self.assertTrue(self.sent)
        self.assertTrue(all(thread is None for _, thread in self.sent))

    def test_summary_posts_to_home_thread(self):
        self.cfg.home_thread_id = 42
        cb = next(h.callback for h in self.router.message.handlers if h.callback.__name__ == "cmd_summary")
        path = os.path.join(self.tmp.name, "cache_home.txt")
        with patch("main.CACHE_PATH", path):
            asyncio.run(cb(self.make_message("/summary")))
        self.assertTrue(self.sent)
        self.assertTrue(all(thread == 42 for _, thread in self.sent))

    def test_non_admin_denied(self):
        class OutsiderBot:
            async def get_chat_member(self, chat_id, user_id):
                raise TelegramBadRequest(None, "not in group")

        router = make_router(self.cfg, self.storage, FakeAI(), OutsiderBot(), BOT_ID, USERNAME)
        cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_settings")
        asyncio.run(cb(self.make_query("settings")))
        self.assertIn("Только админы группы.", self.query_answers)


class UserNoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []

        async def get_chat_member(chat_id, user_id):
            return SimpleNamespace(status="administrator")

        bot = SimpleNamespace(get_chat_member=get_chat_member)
        self.ai = FakeAI()
        router = make_router(make_cfg(), self.storage, self.ai, bot, BOT_ID, USERNAME)
        self.user_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_user")
        self.group_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, text, username="vasya"):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="реплика бота", from_user=SimpleNamespace(id=BOT_ID, full_name="Бот")),
            photo=None, document=None, audio=None, voice=None, video=None, video_note=None,
            sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username=username),
            message_id=1, message_thread_id=None,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_set_show_overwrite(self):
        asyncio.run(self.user_cb(self.make_message("/user @Vasya любит мозы и симрейсинг")))
        self.assertEqual(self.storage.get_user_note("vasya"), "любит мозы и симрейсинг")
        asyncio.run(self.user_cb(self.make_message("/user @vasya")))
        self.assertIn("любит мозы", self.answers[-1])
        asyncio.run(self.user_cb(self.make_message("/user @vasya теперь только гонки")))
        self.assertEqual(self.storage.get_user_note("vasya"), "теперь только гонки")

    def test_background_reaches_ai(self):
        self.storage.set_user_note("vasya", "боится клоунов")
        asyncio.run(self.group_cb(self.make_message("привет")))
        self.assertEqual(self.ai.last_background, "боится клоунов")

    def test_background_not_every_message(self):
        self.storage.set_user_note("vasya", "боится клоунов")
        last = {}
        self.assertEqual(pick_background(self.storage, 1, "vasya", last, 1000.0), "боится клоунов")
        self.assertEqual(pick_background(self.storage, 1, "vasya", last, 1001.0), "")
        self.assertEqual(pick_background(self.storage, 1, "vasya", last, 1000.0 + BACKGROUND_COOLDOWN), "боится клоунов")


class SayPhraseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.sent = []
        self.answers = []

        class Bot:
            async def send_message(bot_self, chat_id, text, **kw):
                bot_self.sent.append((chat_id, text, kw))

        self.bot = Bot()
        self.bot.sent = self.sent
        self.cfg = Config(
            tg_token="x", group_id=-1001234567890, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=2,
        )
        router = make_router(self.cfg, self.storage, FakeAI(), self.bot, BOT_ID, USERNAME)
        self.private_cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_private")
        self.say_cb = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == "cb_say")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_query(self, username="Zekesss"):
        async def answer(t=None, **kw):
            self.answers.append(t)

        async def msg_answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            from_user=SimpleNamespace(id=1, username=username),
            answer=answer, message=SimpleNamespace(answer=msg_answer),
        )

    def make_private(self, text):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, from_user=SimpleNamespace(id=1, username="Zekesss", is_bot=False),
            chat=SimpleNamespace(id=1, type="private"), answer=answer,
        )

    def test_parse_link(self):
        from main import parse_message_link
        self.assertEqual(parse_message_link("https://t.me/c/1234567890/42/7", -1001234567890), 7)
        self.assertEqual(parse_message_link("https://t.me/c/1234567890/7", -1001234567890), 7)
        self.assertIsNone(parse_message_link("https://t.me/c/999/7", -1001234567890))
        self.assertIsNone(parse_message_link("привет", -1001234567890))

    def test_say_flow_posts_quote(self):
        asyncio.run(self.say_cb(self.make_query()))
        asyncio.run(self.private_cb(self.make_private("https://t.me/c/1234567890/42/7")))
        asyncio.run(self.private_cb(self.make_private("тест фраза")))
        self.assertEqual(len(self.sent), 1)
        chat, text, kw = self.sent[0]
        self.assertEqual(chat, -1001234567890)
        self.assertEqual(text, "тест фраза")
        self.assertEqual(kw.get("reply_to_message_id"), 7)
        self.assertEqual(kw.get("message_thread_id"), 2)

    def test_say_restricted_to_zekesss(self):
        asyncio.run(self.say_cb(self.make_query(username="someone")))
        asyncio.run(self.private_cb(self.make_private("https://t.me/c/1234567890/42/7")))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
