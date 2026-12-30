import asyncio
import json
import os
import tempfile
import unittest

from config import Config
from digest import MAX_IMAGES_PER_TOPIC, MAX_MESSAGE_CHARS, build_digest, format_help
from main import AIBudget, seed_topics, send_digest
from storage import Storage

GROUP = -100123


class FakeAI:
    def __init__(self, summary_len=0):
        self.calls = []
        self.summary_len = summary_len

    async def summarize(self, topic_name, block, images=()):
        self.calls.append((topic_name, block, list(images)))
        if self.summary_len:
            return f"{topic_name}: " + "я" * self.summary_len
        return f"сводка: {topic_name}"

    async def vision_summarize(self, topic_name, block, images):
        return await self.summarize(topic_name, block, images)


class FakeBot:
    payload = b"\xff\xd8fakejpeg"

    def __init__(self):
        self.downloaded = []

    async def download(self, file_id, destination):
        self.downloaded.append(file_id)
        destination.write(self.payload)


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "test.db"))
        self.now = 1_800_000_000

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def save(self, message_id, ts, thread_id=None, text="привет", sender="Максим", photo_file_id=None):
        self.storage.save_message(GROUP, message_id, thread_id, ts, sender, text, photo_file_id)

    def test_window_bounds_and_grouping(self):
        self.save(1, self.now - 86401)
        self.save(2, self.now - 86400, thread_id=5, text="нижняя граница")
        self.save(3, self.now - 10, text="в general")
        self.save(4, self.now, text="верхняя граница")
        ai = FakeAI()
        parts = asyncio.run(build_digest(self.storage, GROUP, ai, now_ts=self.now))
        self.assertEqual([c[0] for c in ai.calls], ["General", "Ветка 5"])
        general_block = ai.calls[0][1]
        branch_block = ai.calls[1][1]
        self.assertIn("в general", general_block)
        self.assertNotIn("верхняя граница", general_block)
        self.assertIn("нижняя граница", branch_block)
        self.assertIn("сводка: General", "\n".join(parts))

    def test_general_thread_id_one(self):
        self.save(1, self.now - 5, thread_id=1)
        ai = FakeAI()
        asyncio.run(build_digest(self.storage, GROUP, ai, now_ts=self.now))
        self.assertEqual(ai.calls[0][0], "General")

    def test_topic_name_used(self):
        self.storage.set_topic_name(GROUP, 7, "Новости")
        self.save(1, self.now - 5, thread_id=7)
        ai = FakeAI()
        asyncio.run(build_digest(self.storage, GROUP, ai, now_ts=self.now))
        self.assertEqual(ai.calls[0][0], "Новости")

    def test_empty_day(self):
        parts = asyncio.run(build_digest(self.storage, GROUP, FakeAI(), now_ts=self.now))
        self.assertEqual(len(parts), 1)
        self.assertIn("Сообщений не было", parts[0])

    def test_edit_updates_text(self):
        self.save(1, self.now - 5, text="старый")
        self.save(1, self.now - 5, text="новый")
        rows = self.storage.messages_between(GROUP, self.now - 10, self.now)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "новый")

    def test_photo_only_message(self):
        self.save(1, self.now - 60, thread_id=5, text="", sender="user123", photo_file_id="ph1")
        ai = FakeAI()
        bot = FakeBot()
        asyncio.run(build_digest(self.storage, GROUP, ai, bot=bot, now_ts=self.now))
        self.assertEqual(bot.downloaded, ["ph1"])
        self.assertEqual(ai.calls[0][2], [FakeBot.payload])
        self.assertIn("[фото 1]", ai.calls[0][1])
        self.assertIn("user123", ai.calls[0][1])

    def test_photo_limit(self):
        for i in range(MAX_IMAGES_PER_TOPIC + 4):
            self.save(i + 1, self.now - 60, thread_id=5, text="", photo_file_id=f"ph{i}")
        ai = FakeAI()
        asyncio.run(build_digest(self.storage, GROUP, ai, bot=FakeBot(), now_ts=self.now))
        self.assertEqual(len(ai.calls[0][2]), MAX_IMAGES_PER_TOPIC)

    def test_split_long_digest(self):
        for i in range(30):
            self.storage.set_topic_name(GROUP, 100 + i, f"Тема {i}")
            self.save(i + 1, self.now - 60, thread_id=100 + i)
        parts = asyncio.run(
            build_digest(self.storage, GROUP, FakeAI(summary_len=2000), now_ts=self.now)
        )
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), MAX_MESSAGE_CHARS)
        joined = "\n".join(parts)
        for i in range(30):
            self.assertIn(f"Тема {i}", joined)

    def test_ai_error_fallback(self):
        class BrokenAI:
            async def summarize(self, topic_name, block, images=()):
                raise RuntimeError("нет связи")

        self.save(1, self.now - 5)
        parts = asyncio.run(build_digest(self.storage, GROUP, BrokenAI(), now_ts=self.now))
        self.assertIn("AI недоступен", parts[0])


    def test_photo_vision_fail_text_fallback_and_stub(self):
        class NoVisionAI:
            async def vision_summarize(self, topic_name, block, images):
                return None

            async def summarize(self, topic_name, block, images=()):
                return "сводка без фото"

        self.save(1, self.now - 60, thread_id=2, text="купил кокпит", photo_file_id="ph1")
        parts = asyncio.run(build_digest(self.storage, GROUP, NoVisionAI(), bot=FakeBot(), now_ts=self.now))
        joined = "\n".join(parts)
        self.assertIn("сводка без фото", joined)
        self.assertIn("Там прикреплено фото, но я пока еще глупый и слепой, так что смотрите сами.", joined)

    def test_format_help_bold_and_links(self):
        out = format_help("**iRating** — skill. https://iracing.com/x & y")
        self.assertIn("<b>iRating</b>", out)
        self.assertIn('<a href="https://iracing.com/x', out)
        self.assertIn("&amp;", out)
        self.assertNotIn("**", out)

    def test_format_help_strips_headers_and_tables(self):
        out = format_help("### Заголовок\n| Трек | Почему |\n|---|---|\n| Monza | прямые |")
        self.assertNotIn("###", out)
        self.assertNotIn("|---", out)
        self.assertIn("Заголовок", out)
        self.assertIn("Monza — прямые", out)

    def test_general_name_from_topics(self):
        path = os.path.join(self.tmp.name, "topics.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"None": "Флудилка"}, f)
        seed_topics(self.storage, GROUP, path)
        self.save(1, self.now - 60)
        parts = asyncio.run(build_digest(self.storage, GROUP, FakeAI(), now_ts=self.now))
        self.assertIn("Флудилка", "\n".join(parts))

    def test_message_links_in_context(self):
        self.save(1, self.now - 60, thread_id=2, text="купил кокпит")
        ai = FakeAI()
        asyncio.run(build_digest(self.storage, GROUP, ai, now_ts=self.now))
        self.assertIn("https://t.me/c/123/2/1", ai.calls[0][1])


    def test_links_formatted_as_anchors(self):
        class LinkAI:
            async def summarize(self, topic_name, block, images=()):
                return "Максим купил кокпит (https://t.me/c/123/2/1), ссылка: https://t.me/c/123/2/1"

        self.save(1, self.now - 60, thread_id=2, text="купил кокпит")
        parts = asyncio.run(build_digest(self.storage, GROUP, LinkAI(), now_ts=self.now))
        joined = "\n".join(parts)
        self.assertIn('<a href="https://t.me/c/123/2/1">пост</a>', joined)
        self.assertNotIn("ссылка: https://", joined)
        self.assertEqual(joined.count("https://t.me/c/"), joined.count('href="https://t.me/c/'))


    def test_event_text_as_anchor(self):
        class MarkerAI:
            async def summarize(self, topic_name, block, images=()):
                return "[[Максим купил кокпит|https://t.me/c/123/2/1]] — обсуждали настройки"

        self.save(1, self.now - 60, thread_id=2, text="купил кокпит")
        parts = asyncio.run(build_digest(self.storage, GROUP, MarkerAI(), now_ts=self.now))
        joined = "\n".join(parts)
        self.assertIn('<a href="https://t.me/c/123/2/1">Максим купил кокпит</a>', joined)
        self.assertNotIn("[[", joined)


    def test_all_failed_compact_note(self):
        class LimitAI:
            async def summarize(self, topic_name, block, images=()):
                raise RuntimeError("429 free-models-per-day")

        self.save(1, self.now - 60, thread_id=2, text="купил кокпит")
        self.save(2, self.now - 50, text="привет")
        parts = asyncio.run(build_digest(self.storage, GROUP, LimitAI(), now_ts=self.now))
        self.assertEqual(len(parts), 1)
        self.assertIn("партия вами недовольна", parts[0])
        self.assertNotIn("Технопорно", parts[0])


class DigestBudgetTest(unittest.TestCase):
    def test_skip_when_budget_exhausted(self):
        sent = []

        class Bot:
            async def send_message(self, chat_id, text, **kw):
                sent.append(text)

        budget = AIBudget(1, 0, clock=lambda: 0)
        budget.spend()
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        asyncio.run(send_digest(Bot(), cfg, None, None, budget))
        self.assertEqual(len(sent), 1)
        self.assertIn("бюджет AI исчерпан", sent[0])


if __name__ == "__main__":
    unittest.main()