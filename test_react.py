import asyncio
import os
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from config import Config
from main import AIBudget, fact_react_pass, looks_like_fact, make_router, next_react_time
from storage import Storage

GROUP = -100123
FACT_TEXT = "Да этот год тухловат по праздникам, я посчитал по календарю — стало меньше."


class LooksLikeFactTest(unittest.TestCase):
    def test_statement_with_keyword(self):
        self.assertTrue(looks_like_fact(FACT_TEXT))

    def test_digits_count_as_fact(self):
        self.assertTrue(looks_like_fact("За 70 тысяч посмотри в сторону моны, там база лучше."))

    def test_question_not_fact(self):
        self.assertFalse(looks_like_fact("А что в 2021 году было особенного, расскажи?"))

    def test_short_not_fact(self):
        self.assertFalse(looks_like_fact("купил руль"))

    def test_command_not_fact(self):
        self.assertFalse(looks_like_fact("/digest сейчас собери за 2021 год"))

    def test_banter_not_fact(self):
        self.assertFalse(looks_like_fact("ахаха ну ты даёшь, конечно, как всегда впрочем"))

    def test_mention_digit_not_fact(self):
        self.assertFalse(looks_like_fact("@By6Jla понял это он изверги, а не мы"))

    def test_bare_link_not_fact(self):
        self.assertFalse(looks_like_fact("https://youtube.com/shorts/9IJuQfeZsPk"))

    def test_fact_with_mention_still_fact(self):
        self.assertTrue(looks_like_fact("@user купил руль за 20000 рублей, вот это поворот"))


class FactReactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.sent = []
        self.ai_calls = []

        class AI:
            comment = "У россиян отобрали праздники."

            async def fact_react(ai_self, text, sender):
                ai_self.ai_calls.append((text, sender))
                return ai_self.comment

        self.ai = AI()
        self.ai.ai_calls = self.ai_calls

        class Bot:
            async def send_message(bot_self, chat_id, text, **kw):
                bot_self.sent.append((chat_id, text, kw))

        self.bot = Bot()
        self.bot.sent = self.sent
        self.cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=42,
        )

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def save_fact(self, message_id=1, thread_id=5, text=FACT_TEXT):
        self.storage.save_message(GROUP, message_id, thread_id, int(time.time()) - 10, "Вася", text)

    def test_posts_quote_comment_to_home(self):
        self.save_fact()
        posted = asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai))
        self.assertTrue(posted)
        self.assertEqual(len(self.sent), 1)
        chat_id, text, kw = self.sent[0]
        self.assertEqual(chat_id, GROUP)
        self.assertEqual(text, "У россиян отобрали праздники.")
        self.assertEqual(kw.get("message_thread_id"), 42)
        self.assertEqual(kw.get("reply_to_message_id"), 1)

    def test_home_thread_fact_not_reacted(self):
        self.save_fact(thread_id=42)
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.sent, [])

    def test_same_message_not_reacted_twice(self):
        self.save_fact()
        self.assertTrue(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertEqual(len(self.sent), 1)

    def test_no_candidates_no_ai_call(self):
        self.storage.save_message(GROUP, 1, 5, int(time.time()) - 10, "Вася", "ахаха привет")
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.sent, [])

    def test_ai_empty_means_no_fact_no_post(self):
        self.ai.comment = ""
        self.save_fact()
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertEqual(len(self.ai_calls), 1)
        self.assertEqual(self.sent, [])

    def test_ai_failure_silent_skip(self):
        class BrokenAI:
            async def fact_react(self, text, sender):
                raise RuntimeError("нет связи")

        self.save_fact()
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, BrokenAI())))
        self.assertEqual(self.sent, [])

    def test_budget_exhausted_no_ai_call(self):
        budget = AIBudget(2, 1, clock=lambda: 0)
        budget.spend()
        self.save_fact()
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai, budget)))
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.sent, [])

    def test_old_messages_out_of_window(self):
        self.storage.save_message(GROUP, 1, 5, int(time.time()) - 4 * 3600, "Вася", FACT_TEXT)
        self.assertFalse(asyncio.run(fact_react_pass(self.bot, self.cfg, self.storage, self.ai)))
        self.assertEqual(self.ai_calls, [])
    def test_manual_window_and_retry_after_empty_reply(self):
        replies = ["", "реакция"]

        class FlakyAI:
            async def fact_react(self, text, sender):
                return replies.pop(0)

        for message_id in (1, 2):
            self.storage.save_message(GROUP, message_id, 5, int(time.time()) - 10 * 3600, "Вася", FACT_TEXT)
        posted = asyncio.run(fact_react_pass(
            self.bot, self.cfg, self.storage, FlakyAI(), window=24 * 3600, attempts=5,
        ))
        self.assertTrue(posted)
        self.assertEqual(len(self.sent), 1)


class ReactCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.sent = []

        class AI:
            async def fact_react(self, text, sender):
                return "КРИЧАЛКА!⚡"

        class Bot:
            async def send_message(bot_self, chat_id, text, **kw):
                self.sent.append((chat_id, text, kw))

        self.cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3, home_thread_id=42,
        )
        router = make_router(self.cfg, self.storage, AI(), Bot(), 777, "testbot")
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_react")

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, thread_id=42):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text="/react", caption=None, entities=None, caption_entities=None,
            reply_to_message=None, photo=None, document=None, audio=None, voice=None,
            video=None, video_note=None, sticker=None, animation=None,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=thread_id,
            date=datetime.now(timezone.utc),
            answer=answer,
        )

    def test_react_posts_from_other_thread(self):
        self.storage.save_message(GROUP, 5, 7, int(time.time()) - 10, "Петя", FACT_TEXT)
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][2].get("message_thread_id"), 42)
        self.assertEqual(self.answers, [])

    def test_react_no_candidates_reports(self):
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.answers), 1)

    def test_react_silent_outside_home(self):
        self.storage.save_message(GROUP, 5, 7, int(time.time()) - 10, "Петя", FACT_TEXT)
        asyncio.run(self.cb(self.make_message(thread_id=99)))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answers, [])


class NextReactTimeTest(unittest.TestCase):
    def setUp(self):
        self.tz = timezone(timedelta(hours=3))

    def at(self, hour, minute=0, day=1):
        return datetime(2026, 12, day, hour, minute, tzinfo=self.tz)

    def fixed_rng(self, value):
        class Rng:
            def randint(self, a, b):
                return value

        return Rng()

    def test_random_slot_within_current_hour(self):
        now = self.at(9, 0)
        target = next_react_time(now, rng=self.fixed_rng(15))
        self.assertEqual((target.day, target.hour, target.minute), (1, 9, 15))
        self.assertGreater(target, now)

    def test_used_hour_skips_to_next_hour(self):
        now = self.at(9, 15)
        target = next_react_time(now, used_hour=(now.date(), 9), rng=self.fixed_rng(55))
        self.assertEqual((target.day, target.hour, target.minute), (1, 10, 55))

    def test_past_slot_of_current_hour_skips_to_next(self):
        now = self.at(9, 30)
        target = next_react_time(now, rng=self.fixed_rng(0))
        self.assertEqual(target.hour, 10)

    def test_before_window_starts_at_nine(self):
        now = self.at(3, 0)
        target = next_react_time(now, rng=self.fixed_rng(27))
        self.assertEqual((target.day, target.hour, target.minute), (1, 9, 27))

    def test_after_window_rolls_to_next_day(self):
        now = self.at(21, 30)
        target = next_react_time(now, rng=self.fixed_rng(15))
        self.assertEqual((target.day, target.hour, target.minute), (2, 9, 15))

    def test_last_hour_used_rolls_to_next_day(self):
        now = self.at(20, 59)
        target = next_react_time(now, used_hour=(now.date(), 20), rng=self.fixed_rng(55))
        self.assertEqual((target.day, target.hour), (2, 9))

    def test_sequence_one_slot_per_hour(self):
        rng = random.Random(7)
        now = self.at(8, 0)
        used = None
        slots = []
        for _ in range(14):
            target = next_react_time(now, used, rng=rng)
            self.assertGreater(target, now)
            self.assertTrue(9 <= target.hour < 21)
            slots.append((target.day, target.hour))
            used = (target.date(), target.hour)
            now = target
        self.assertEqual(len(slots), len(set(slots)))
        self.assertEqual(slots[0], (1, 9))
        self.assertEqual(slots[-1], (2, 10))


if __name__ == "__main__":
    unittest.main()
