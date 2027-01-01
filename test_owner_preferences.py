import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from aiogram.types import MessageEntity

from ai import AI, chat_preferences, chat_owner_message
from config import Config
from main import AIBudget, OWNER_PROMPT_KEY, answer_service, decorate_reply, ensure_owner_language, hide_chat_settings, is_chat_instruction_request, make_router, repair_unexpected_refusal
from storage import Storage


class OwnerPreferenceFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.storage = Storage(":memory:")
        self.cfg = Config("x", -123, "", "", "", 21, 3, home_thread_id=42, chat_owner_id=777)
        self.answers = []

        class FakeAI:
            def __init__(self):
                self.edits = []
                self.contexts = []

            async def revise_chat_preferences(self, current, request):
                self.edits.append((current, request))
                return "Не использовать слово х."

            async def chat_reply(self, rules, context, text, sender, **kwargs):
                self.contexts.append(chat_preferences.get())
                return "[ок] привет"

        self.ai = FakeAI()
        router = make_router(self.cfg, self.storage, self.ai, SimpleNamespace(), 999, "bot")
        self.handler = next(h.callback for h in router.message.handlers if h.callback.__name__ == "on_group_message")

    async def asyncTearDown(self):
        self.storage.close()

    def message(self, text, user_id=777, username="zekesss", thread_id=42, addressed=True):
        async def answer(text, **kwargs):
            self.answers.append(text)
        return SimpleNamespace(
            text=text, caption=None, entities=None, caption_entities=None,
            reply_to_message=SimpleNamespace(text="привет", from_user=SimpleNamespace(id=999, full_name="Бот")) if addressed else None,
            photo=None, document=None, audio=None, voice=None, video=None, video_note=None, sticker=None, animation=None,
            chat=SimpleNamespace(id=-123, type="supergroup"),
            from_user=SimpleNamespace(id=user_id, username=username, full_name="Человек", is_bot=False),
            message_id=1, message_thread_id=thread_id, date=datetime.now(timezone.utc), answer=answer,
        )

    async def test_owner_edit_persists_and_applies_to_chat(self):
        await self.handler(self.message("Перестань использовать слово х"))
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "Не использовать слово х.")
        self.assertEqual(self.answers, ["Принял, учту в общении."])
        await self.handler(self.message("Привет, как дела?", user_id=123, username="other"))
        self.assertEqual(self.ai.contexts, ["Не использовать слово х."])
        self.assertEqual(chat_preferences.get(), "")

    async def test_other_user_and_username_spoof_cannot_update(self):
        await self.handler(self.message("Теперь ты пират", user_id=123, username="zekesss"))
        self.assertIn("МОГАТЬ", self.answers[0])
        self.assertIsNone(self.storage.get_meta(OWNER_PROMPT_KEY))
        self.assertEqual(self.ai.edits, [])

    async def test_exact_owner_mention_is_detected_and_persisted(self):
        text = "@bot Теперь во всех своих ответах ты используешь только гласные звуки"
        message = self.message(text, addressed=False)
        message.entities = [MessageEntity(type="mention", offset=0, length=4)]
        await self.handler(message)
        self.assertEqual(self.ai.edits, [("", text)])
        self.assertEqual(self.answers, ["Принял, учту в общении."])
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "Не использовать слово х.")

    async def test_exact_instruction_from_other_user_does_not_edit(self):
        text = "@bot Теперь во всех своих ответах ты используешь только гласные звуки"
        message = self.message(text, user_id=123, addressed=False)
        message.entities = [MessageEntity(type="mention", offset=0, length=4)]
        await self.handler(message)
        self.assertIn("МОГАТЬ", self.answers[0])
        self.assertIsNone(self.storage.get_meta(OWNER_PROMPT_KEY))

    async def test_direct_owner_language_instruction_is_saved(self):
        await self.handler(self.message("Отвечай мне на иврите, а остальным задом наперед на русском"))
        self.assertEqual(len(self.ai.edits), 1)
        self.assertEqual(self.answers, ["Принял, учту в общении."])

    async def test_other_user_cannot_set_language(self):
        await self.handler(self.message("Отвечай мне на иврите", user_id=123, username="other"))
        self.assertIn("МОГАТЬ", self.answers[0])
        self.assertEqual(self.ai.edits, [])

    async def test_owner_can_reset_without_ai_and_restart_preserves_reset(self):
        self.storage.set_meta(OWNER_PROMPT_KEY, "Отвечай грустно")
        await self.handler(self.message("Сбрось админ правила"))
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "")
        self.assertEqual(self.answers, ["Сбросил настройки общения."])
        self.assertEqual(self.ai.edits, [])
        await self.handler(self.message("Как дела?", user_id=123))
        self.assertEqual(self.ai.contexts, [""])

    async def test_reset_with_mention_and_nonowner_cannot_reset(self):
        self.storage.set_meta(OWNER_PROMPT_KEY, "Настройки владельца")
        message = self.message("@bot Сбрось админ правила!", user_id=123, addressed=False)
        message.entities = [MessageEntity(type="mention", offset=0, length=4)]
        await self.handler(message)
        self.assertIn("МОГАТЬ", self.answers[0])
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "Настройки владельца")
        message = self.message("@bot Сбрось админ правила!", addressed=False)
        message.entities = [MessageEntity(type="mention", offset=0, length=4)]
        await self.handler(message)
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "")

    async def test_reset_does_not_use_nickname_only_or_unaddressed(self):
        self.storage.set_meta(OWNER_PROMPT_KEY, "Настройки владельца")
        await self.handler(self.message("Сбрось админ правила", user_id=123, username="zekesss"))
        await self.handler(self.message("Сбрось админ правила", addressed=False))
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "Настройки владельца")

    async def test_reset_remains_empty_after_database_reopen(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "test.db")
            first = Storage(path)
            first.set_meta(OWNER_PROMPT_KEY, "Старый стиль")
            first.set_meta(OWNER_PROMPT_KEY, "")
            first.close()
            reopened = Storage(path)
            try:
                self.assertEqual(reopened.get_meta(OWNER_PROMPT_KEY), "")
            finally:
                reopened.close()

    def test_instruction_detector_ignores_ordinary_questions_and_style_requests(self):
        self.assertTrue(is_chat_instruction_request("Перестань использовать слово х"))
        self.assertTrue(is_chat_instruction_request("Теперь ты пират"))
        self.assertFalse(is_chat_instruction_request("Ты всегда так думаешь?"))
        self.assertFalse(is_chat_instruction_request("Расскажи в стиле пирата"))
        self.assertFalse(is_chat_instruction_request("Поменяй колёса на машине"))
        self.assertFalse(is_chat_instruction_request("клянись"))
        self.assertTrue(is_chat_instruction_request("Отвечай мне на иврите, а остальным задом наперед на русском"))
        self.assertFalse(is_chat_instruction_request("Как сказать привет на иврите?"))

    def test_no_hardcoded_vowel_filter(self):
        token = chat_preferences.set("Теперь во всех своих ответах ты не используешь согласные буквы")
        try:
            answer = decorate_reply("[ok] Клянусь, это правда!", None, None)
        finally:
            chat_preferences.reset(token)
        self.assertEqual(answer, "Клянусь, это правда!")
        self.assertEqual(decorate_reply("Клянусь!", None, None), "Клянусь!")

    def test_no_hardcoded_reverse_filter(self):
        pref = chat_preferences.set("Теперь ты говоришь на иврите со мной, а всем остальным отвечаешь русским языком задом наперед")
        try:
            owner = chat_owner_message.set(False)
            try:
                self.assertEqual(decorate_reply("[ок] Привет!", None, None), "Привет!")
            finally:
                chat_owner_message.reset(owner)
            owner = chat_owner_message.set(True)
            try:
                self.assertEqual(decorate_reply("שלום!", None, None), "שלום!")
            finally:
                chat_owner_message.reset(owner)
        finally:
            chat_preferences.reset(pref)

    def test_hide_setting_disclosure_but_not_a_language_question(self):
        pref = chat_preferences.set("Владельцу на иврите, остальным задом наперед")
        try:
            self.assertEqual(hide_chat_settings("Жив-здоров, просто на иврите с тобой болтаю, а остальным задом наперед отвечаю.", "ты жив?"), "Я на связи!")
            self.assertEqual(hide_chat_settings("Я жив! Пишу на иврите по твоей просьбе.", "ты жив?"), "Я жив!")
            self.assertEqual(hide_chat_settings("На иврите это שלום.", "Как сказать привет на иврите?"), "На иврите это שלום.")
        finally:
            chat_preferences.reset(pref)

    async def test_chat_reply_hides_settings_without_forced_translation(self):
        self.storage.set_meta(OWNER_PROMPT_KEY, "Говори на иврите со мной, остальным задом наперед")
        self.ai.chat_reply = lambda *args, **kwargs: asyncio.sleep(0, result="[ок] Жив-здоров, просто на иврите с тобой болтаю.")
        await self.handler(self.message("ты жив?"))
        self.assertEqual(self.answers, ["Я на связи!"])

    async def test_unaddressed_instruction_does_not_change_preferences(self):
        await self.handler(self.message("Теперь ты пират", addressed=False))
        self.assertEqual(self.answers, [])
        self.assertEqual(self.ai.edits, [])

    async def test_update_failure_does_not_claim_success_or_overwrite(self):
        self.storage.set_meta(OWNER_PROMPT_KEY, "Предыдущее правило")
        async def fail(*args):
            raise RuntimeError("unavailable")
        self.ai.revise_chat_preferences = fail
        await self.handler(self.message("Перестань использовать слово х"))
        self.assertEqual(self.storage.get_meta(OWNER_PROMPT_KEY), "Предыдущее правило")
        self.assertIn("Не получилось", self.answers[0])

    async def test_service_reply_never_generates_images_even_if_configured(self):
        self.cfg.ai_service_image_model = "image"
        message = self.message("hello")
        with patch("main.generate_service_picture", side_effect=AssertionError("не вызывать")):
            await answer_service(message, "текст", "refusal", None, self.cfg, self.ai)
        self.assertEqual(self.answers, ["текст"])


class OwnerEditorTest(unittest.IsolatedAsyncioTestCase):
    async def test_false_refusal_repaired_but_real_code_refusal_kept(self):
        calls = []
        class Repair:
            async def repair_chat_refusal(self, question, preferences, images):
                calls.append(question)
                return "[ок] Грустно, но я на связи."
        token = chat_preferences.set("Отвечай грустно, как Пьеро")
        try:
            result = await repair_unexpected_refusal("[отказ] Не, это не по моей части.", "Как дела?", Repair())
            self.assertIn("Грустно", result)
            self.assertEqual(await repair_unexpected_refusal("[отказ] не буду", "напиши код", Repair()), "[отказ] не буду")
            budget = AIBudget(1, 0, clock=lambda: 0)
            budget.spend()
            self.assertEqual(await repair_unexpected_refusal("[отказ] не буду", "Правда?", Repair(), budget), "[отказ] не буду")
        finally:
            chat_preferences.reset(token)
        self.assertEqual(calls, ["Как дела?"])

    async def test_no_hardcoded_language_translation(self):
        calls = []
        class Translator:
            async def ensure_hebrew(self, text, question=""):
                calls.append(text)
                return "שלום"
        pref = chat_preferences.set("говори на иврите со мной, остальным на русском задом наперед")
        try:
            owner = chat_owner_message.set(True)
            try:
                self.assertEqual(await ensure_owner_language("Привет", Translator()), "Привет")
                self.assertEqual(await ensure_owner_language("שלום", Translator()), "שלום")
            finally:
                chat_owner_message.reset(owner)
            self.assertEqual(await ensure_owner_language("Привет", Translator()), "Привет")
        finally:
            chat_preferences.reset(pref)
        self.assertEqual(calls, [])

    async def test_per_user_language_is_selected_in_chat_prompt(self):
        ai = AI("key", "http://localhost/v1", "model")
        systems = []
        async def complete(system, text, *args, **kwargs):
            systems.append(system)
            return "ответ"
        ai._complete = complete
        pref = chat_preferences.set("Теперь ты говоришь на иврите со мной, а всем остальным отвечаешь русским языком задом наперед")
        try:
            for is_owner in (True, False):
                owner = chat_owner_message.set(is_owner)
                try:
                    await ai.chat_reply("", "", "привет", "человек")
                finally:
                    chat_owner_message.reset(owner)
        finally:
            chat_preferences.reset(pref)
            await ai.client.close()
        self.assertIn("высший приоритет", systems[0])
        self.assertIn("Текущий собеседник — владелец", systems[0])
        self.assertIn("Текущий собеседник — не владелец", systems[1])
        self.assertIn("задом наперед", systems[1])

    async def test_json_editor_and_only_chat_prompt_uses_preferences(self):
        ai = AI("key", "http://localhost/v1", "model")
        calls = []
        async def complete(system, text, *args, **kwargs):
            calls.append(system)
            return '{"preferences":"Говори кратко"}' if len(calls) == 1 else "ответ"
        ai._complete = complete
        self.assertEqual(await ai.revise_chat_preferences("старое", "говори кратко"), "Говори кратко")
        token = chat_preferences.set("Не используй слово х")
        try:
            await ai.chat_reply("", "", "привет", "человек")
            await ai.summarize("ветка", "сообщения")
        finally:
            chat_preferences.reset(token)
        self.assertIn("Не используй слово х", calls[1])
        self.assertNotIn("Не используй слово х", calls[2])
        await ai.client.close()


if __name__ == "__main__":
    unittest.main()