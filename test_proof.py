import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from config import Config
from main import AIBudget, TIRED_MESSAGE, make_router
from storage import Storage

GROUP = -100123
BOT_ID = 777
USERNAME = "test_proof_bot"

RESULTS = [
    {"title": "War Thunder — Википедия", "url": "https://ru.wikipedia.org/wiki/War_Thunder", "body": "симулятор"},
    {"title": "Обзор", "url": "https://example.com/review", "body": "лучшая игра"},
]


class FakeAI:
    def __init__(self):
        self.calls = []

    async def proof_reply(self, claim, results):
        self.calls.append((claim, results))
        return "Вердикт: прав автор [1]."


class ProofTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self.tmp.name, "t.db"))
        self.answers = []
        self.ai = FakeAI()
        self.search_calls = []
        self.search_results = list(RESULTS)
        self.search_exc = None
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME, search_fn=self.fake_search
        )
        self.cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_proof")
        self.triggers = [{"patterns": ["/proof"], "replies": ["Сейчас подумаю..."]}]
        self.trig_patcher = patch("main.load_triggers", side_effect=lambda *a, **k: self.triggers)
        self.trig_patcher.start()

    def fake_search(self, query, max_results=5):
        self.search_calls.append(query)
        if self.search_exc:
            raise self.search_exc
        return self.search_results

    def tearDown(self):
        self.trig_patcher.stop()
        self.storage.close()
        self.tmp.cleanup()

    def make_message(self, text="/proof war thunder лучше", reply=None):
        async def answer(t, **kw):
            self.answers.append(t)

        return SimpleNamespace(
            text=text, caption=None, reply_to_message=reply,
            chat=SimpleNamespace(id=GROUP, type="supergroup"),
            from_user=SimpleNamespace(id=1, is_bot=False, full_name="Вася", username="vasya"),
            message_id=1, message_thread_id=None,
            answer=answer,
        )

    def test_claim_from_args_verdict_and_real_links(self):
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(self.search_calls, ["war thunder лучше"])
        self.assertEqual(self.ai.calls[0][0], "war thunder лучше")
        self.assertEqual(len(self.answers), 2)
        self.assertEqual(self.answers[0], "Сейчас подумаю...")
        self.assertIn("Вердикт", self.answers[1])
        for r in RESULTS:
            self.assertIn(r["url"], self.answers[1])

    def test_claim_from_reply(self):
        reply = SimpleNamespace(text="тезис из спора", caption=None)
        asyncio.run(self.cb(self.make_message(text="/proof", reply=reply)))
        self.assertEqual(self.search_calls, ["тезис из спора"])
        self.assertEqual(len(self.answers), 2)

    def test_no_claim_hint(self):
        asyncio.run(self.cb(self.make_message(text="/proof")))
        self.assertEqual(self.search_calls, [])
        self.assertEqual(self.ai.calls, [])
        self.assertIn("На что пруф", self.answers[0])

    def test_empty_results_honest_note(self):
        self.search_results = []
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(self.ai.calls, [])
        self.assertIn("Не нашёл источников", self.answers[-1])

    def test_search_failure_honest_note(self):
        self.search_exc = RuntimeError("ddgs blocked")
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(self.ai.calls, [])
        self.assertIn("Поиск сейчас недоступен", self.answers[-1])

    def test_ai_failure_falls_back_to_sources(self):
        class BrokenAI:
            async def proof_reply(self, *a, **k):
                raise RuntimeError("нет связи")

        self.ai = BrokenAI()
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME, search_fn=self.fake_search
        )
        cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_proof")
        asyncio.run(cb(self.make_message()))
        self.assertIn("AI недоступен", self.answers[-1])
        self.assertIn(RESULTS[0]["url"], self.answers[-1])

    def test_cooldown_swallows_second_proof(self):
        asyncio.run(self.cb(self.make_message()))
        asyncio.run(self.cb(self.make_message(text="/proof другой тезис")))
        self.assertEqual(len(self.answers), 2)
        self.assertEqual(len(self.search_calls), 1)

    def test_without_trigger_entry_no_ack(self):
        self.triggers = []
        asyncio.run(self.cb(self.make_message()))
        self.assertEqual(len(self.answers), 1)
        self.assertIn("Вердикт", self.answers[0])

    def test_budget_exhausted_tired_no_search(self):
        budget = AIBudget(2, 1, clock=lambda: 0)
        budget.spend()
        cfg = Config(
            tg_token="x", group_id=GROUP, ai_api_key="", ai_base_url="", ai_model="",
            digest_hour=18, tz_offset_hours=3,
        )
        router = make_router(
            cfg, self.storage, self.ai, SimpleNamespace(), BOT_ID, USERNAME,
            search_fn=self.fake_search, budget=budget,
        )
        cb = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_proof")
        asyncio.run(cb(self.make_message()))
        self.assertEqual(self.answers, [TIRED_MESSAGE])
        self.assertEqual(self.search_calls, [])


if __name__ == "__main__":
    unittest.main()
