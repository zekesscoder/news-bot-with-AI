import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import Message

from ai import AI, CODE_REFUSAL, EMPTY_REPLY, LIMIT_MESSAGE
from config import Config, load_config, load_rules
from digest import PHOTO_STUB, build_digest
from proof import search as web_search
from storage import Storage
from triggers import load_triggers, match_trigger

log = logging.getLogger(__name__)

TRIGGER_COOLDOWN = 60.0
PROOF_COOLDOWN = 30.0

STICKER_REPLIES = [
    "Ты же понимаешь, что я слепой? Тебе смешно с этого, да? Твоя мама бы расстроилась.",
    "Я стикеры и гифки не вижу, между прочим. Ты мне их назло шлёшь? Что там было-то?",
    "Тыкать картинками в слепого бота — неспортивно. Тебе весело? Опиши словами, я не кусаюсь.",
]

FILE_REPLIES = [
    "Я тебе что бухгалтерия? Зачем мне твои файлы?",
    "Я бот, а не архив. Ты мне это серьёзно прислал? Опиши словами, если дело есть.",
    "Опять документы? Я тебе что, МФЦ? Файлы я не читаю.",
]


class RateLimiter:
    def __init__(self, cooldown: float = 10.0, daily_cap: int = 300, clock=time.monotonic):
        self.cooldown = cooldown
        self.daily_cap = daily_cap
        self.clock = clock
        self.last = {}
        self.day = None
        self.count = 0

    def allow(self, user_id) -> bool:
        now = self.clock()
        day = int(now // 86400)
        if day != self.day:
            self.day = day
            self.count = 0
        if self.count >= self.daily_cap:
            return False
        prev = self.last.get(user_id)
        if prev is not None and now - prev < self.cooldown:
            return False
        self.last[user_id] = now
        self.count += 1
        return True


TIRED_MESSAGE = "Я устал с вами болтать, давайте завтра"


class AIBudget:
    def __init__(self, daily_cap: int, reserve: int, clock=time.monotonic):
        self.daily_cap = daily_cap
        self.reserve = reserve
        self.clock = clock
        self.day = None
        self.used = 0
        self.tired_sent = False

    def _roll(self):
        day = int(self.clock() // 86400)
        if day != self.day:
            self.day = day
            self.used = 0
            self.tired_sent = False

    def spend(self):
        self._roll()
        self.used += 1

    def chat_allowed(self) -> bool:
        self._roll()
        return self.used < self.daily_cap - self.reserve

    def digest_allowed(self) -> bool:
        self._roll()
        return self.used < self.daily_cap


def decorate_reply(answer: str, username: str | None, full_name: str | None) -> str:
    negative = answer.startswith("[отказ]")
    answer = answer.removeprefix("[отказ]").removeprefix("[ок]").strip()
    if answer in (CODE_REFUSAL, EMPTY_REPLY):
        negative = True
    name = f"{username or ''} {full_name or ''}".lower()
    if "karkusha" in name:
        return "Токсичный ты каркуша... " + answer
    if "zekess" in name:
        prefix = "Извините хозяин, " if negative else "Да хозяин, повинуюсь хозяин. "
        return prefix + answer
    return answer


async def chat_answer(ai: AI, rules: str, context: str, text: str, sender: str, images):
    vision_ok = False
    answer = None
    if images:
        try:
            answer = await ai.chat_reply(rules, context, text, sender, images)
            vision_ok = True
        except Exception as exc:
            if "per-day" in str(exc):
                answer = LIMIT_MESSAGE
    if answer is None:
        try:
            answer = await ai.chat_reply(rules, context, text, sender)
        except Exception as exc:
            if "per-day" in str(exc):
                answer = LIMIT_MESSAGE
            else:
                log.exception("chat reply failed")
                answer = "AI недоступен, попробуй позже."
    return answer, vision_ok


async def send_digest(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    if budget is not None and not budget.digest_allowed():
        await bot.send_message(cfg.group_id, "Дайджест пропущен: дневной бюджет AI исчерпан.")
        return
    parts = await build_digest(storage, cfg.group_id, ai, bot=bot, tz_offset_hours=cfg.tz_offset_hours)
    for part in parts:
        await bot.send_message(cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True)
    storage.cleanup(int(time.time()) - 7 * 86400)
    log.info("digest posted: %d part(s)", len(parts))


def _is_addressed(message: Message, bot_id: int, bot_username: str | None) -> bool:
    reply = message.reply_to_message
    if reply and reply.from_user and reply.from_user.id == bot_id:
        return True
    text = message.text or message.caption or ""
    for ent in (message.entities or []) + (message.caption_entities or []):
        if ent.type == "mention" and bot_username:
            if ent.extract_from(text).lstrip("@").lower() == bot_username.lower():
                return True
        if ent.type == "text_mention" and ent.user and ent.user.id == bot_id:
            return True
    return False


def _thread_context(storage: Storage, chat_id: int, thread_id, limit: int = 10) -> str:
    if thread_id == 1:
        thread_id = None
    now = int(time.time())
    rows = storage.messages_between(chat_id, now - 86400, now + 1)
    same = [r for r in rows if r["thread_id"] == thread_id]
    return "\n".join(f"{r['sender']}: {r['text']}" for r in same[-limit:])


def load_allowed_topics(path: str = "topics.json") -> set[int]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set()
    if not isinstance(data, dict):
        return set()
    return {int(k) for k in data if str(k).isdigit()}


def seed_topics(storage: Storage, group_id: int, path: str = "topics.json"):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    if not isinstance(data, dict):
        return
    for thread_id, name in data.items():
        if str(thread_id).isdigit() and isinstance(name, str) and name.strip():
            storage.set_topic_name(group_id, int(thread_id), name)


def make_router(cfg: Config, storage: Storage, ai: AI, bot: Bot, bot_id: int, bot_username: str | None, search_fn=None, budget=None) -> Router:
    router = Router()
    limiter = RateLimiter()
    trigger_last = {}
    media_last = {}
    proof_last = -1e9
    search_fn = search_fn or web_search

    def thread_allowed(message: Message) -> bool:
        if message.chat.type == "private":
            return True
        thread_id = message.message_thread_id
        if thread_id in (None, 1):
            return True
        return thread_id in load_allowed_topics()

    async def shame_media(message: Message) -> bool:
        if message.sticker or message.animation:
            kind, replies = "sticker", STICKER_REPLIES
        elif (
            (message.document and not (message.document.mime_type or "").startswith("image/"))
            or message.audio
            or message.voice
            or message.video
            or message.video_note
        ):
            kind, replies = "file", FILE_REPLIES
        else:
            return False
        now = time.monotonic()
        if now - media_last.get(kind, -1e9) >= TRIGGER_COOLDOWN:
            media_last[kind] = now
            await message.answer(random.choice(replies))
        return True

    def store(message: Message):
        text = message.text or message.caption or ""
        file_id = None
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            file_id = message.document.file_id
        if not text and not file_id:
            return
        storage.save_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            thread_id=message.message_thread_id,
            ts=int(message.date.timestamp()),
            sender=message.from_user.full_name if message.from_user else "?",
            text=text,
            photo_file_id=file_id,
        )

    async def respond(message: Message):
        if message.from_user and not limiter.allow(message.from_user.id):
            return
        if budget is not None and not budget.chat_allowed():
            if not budget.tired_sent:
                budget.tired_sent = True
                await message.answer(TIRED_MESSAGE)
            return
        sender = message.from_user.full_name if message.from_user else "?"
        context = ""
        if message.chat.id == cfg.group_id:
            context = _thread_context(storage, message.chat.id, message.message_thread_id)
        reply = message.reply_to_message
        if reply and reply.text:
            who = reply.from_user.full_name if reply.from_user else "?"
            context = f"{context}\n{who}: {reply.text}".strip()
        images = []
        file_id = None
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            file_id = message.document.file_id
        if file_id:
            buf = BytesIO()
            try:
                await bot.download(file_id, destination=buf)
                images.append(buf.getvalue())
            except Exception:
                log.exception("photo download failed")
        answer, vision_ok = await chat_answer(
            ai, load_rules(), context, message.text or message.caption or "", sender, images
        )
        if file_id and not vision_ok:
            answer += "\n" + PHOTO_STUB
        answer = decorate_reply(
            answer,
            message.from_user.username if message.from_user else None,
            message.from_user.full_name if message.from_user else None,
        )
        await message.answer(answer)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message):
        if not thread_allowed(message):
            return
        await message.answer(
            "Я собираю сообщения группы и в 18:00 МСК постю дайджест по веткам в General.\n"
            "Тегни меня или ответь на моё сообщение — отвечу, а при нарушении правил сообщества сошлюсь на них.\n"
            "Команды: /digest — дайджест сейчас (админы), /rules — правила, /triggers — заготовленные фразы, /proof — пруф в споре, /id — id чата и ветки."
        )

    @router.message(Command("id"))
    async def cmd_id(message: Message):
        if not thread_allowed(message):
            return
        await message.answer(
            f"chat_id: {message.chat.id}\nthread_id: {message.message_thread_id}"
        )

    @router.message(Command("rules"))
    async def cmd_rules(message: Message):
        if not thread_allowed(message):
            return
        rules = load_rules()
        await message.answer(rules[:4000] if rules else "Правила не заданы: заполни rules.md.")

    @router.message(Command("triggers"))
    async def cmd_triggers(message: Message):
        if not thread_allowed(message):
            return
        trigs = load_triggers()
        if not trigs:
            await message.answer("Триггеры не заданы: заполни triggers.json.")
            return
        lines = [
            f"{i + 1}. {' / '.join(t['patterns'])} — вариантов ответа: {len(t['replies'])}"
            for i, t in enumerate(trigs)
        ]
        await message.answer("\n".join(lines)[:4000])

    @router.message(Command("digest"))
    async def cmd_digest(message: Message):
        if not thread_allowed(message):
            return
        try:
            member = await bot.get_chat_member(cfg.group_id, message.from_user.id)
        except TelegramBadRequest:
            await message.answer("Не вижу тебя в группе.")
            return
        if member.status not in ("administrator", "creator"):
            await message.answer("Команда доступна только админам группы.")
            return
        await message.answer("Собираю дайджест за последние сутки…")
        await send_digest(bot, cfg, storage, ai, budget)

    @router.message(Command("proof"))
    async def cmd_proof(message: Message):
        if not thread_allowed(message):
            return
        nonlocal proof_last
        if message.from_user and not limiter.allow(message.from_user.id):
            return
        now = time.monotonic()
        if now - proof_last < PROOF_COOLDOWN:
            return
        proof_last = now
        if budget is not None and not budget.chat_allowed():
            if not budget.tired_sent:
                budget.tired_sent = True
                await message.answer(TIRED_MESSAGE)
            return
        parts = (message.text or "").split(None, 1)
        claim = parts[1].strip() if len(parts) > 1 else ""
        if not claim:
            reply = message.reply_to_message
            claim = ((reply.text or reply.caption) if reply else "").strip()
        if not claim:
            await message.answer("На что пруф? Ответь /proof на сообщение или напиши тезис: /proof <утверждение>.")
            return
        trigs = load_triggers()
        idx = match_trigger(trigs, message.text or "")
        if idx is not None:
            await message.answer(random.choice(trigs[idx]["replies"]))
        try:
            results = await asyncio.to_thread(search_fn, claim)
        except Exception:
            log.exception("proof search failed")
            await message.answer("Поиск сейчас недоступен, попробуй позже.")
            return
        if not results:
            await message.answer("Не нашёл источников по этому тезису — спорьте дальше, я умываю руки.")
            return
        try:
            verdict = await ai.proof_reply(claim, results)
        except Exception:
            log.exception("proof reply failed")
            verdict = "AI недоступен, вот что нашёл сам:"
        sources = "\n".join(f"[{i + 1}] {r['title']}\n{r['url']}" for i, r in enumerate(results[:3]))
        await message.answer(f"{verdict}\n\nИсточники:\n{sources}")

    @router.message(F.chat.type == "private", ~F.from_user.is_bot)
    async def on_private(message: Message):
        if await shame_media(message):
            return
        await respond(message)

    @router.message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_message(message: Message):
        store(message)
        if not thread_allowed(message):
            return
        if await shame_media(message):
            return
        trigs = load_triggers()
        idx = match_trigger(trigs, message.text or message.caption or "")
        if idx is not None:
            now = time.monotonic()
            if now - trigger_last.get(idx, -1e9) >= TRIGGER_COOLDOWN:
                trigger_last[idx] = now
                await message.answer(random.choice(trigs[idx]["replies"]))
            return
        if _is_addressed(message, bot_id, bot_username):
            await respond(message)

    @router.edited_message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_edit(message: Message):
        store(message)

    @router.message(F.forum_topic_created | F.forum_topic_edited)
    async def on_topic(message: Message):
        topic = message.forum_topic_created or message.forum_topic_edited
        if message.message_thread_id is not None:
            storage.set_topic_name(message.chat.id, message.message_thread_id, topic.name)

    return router


async def digest_loop(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    if cfg.group_id == 0:
        log.warning("TG_GROUP_ID не задан — ежедневный дайджест выключен")
        return
    tz = timezone(timedelta(hours=cfg.tz_offset_hours))
    while True:
        now = datetime.now(tz)
        target = now.replace(hour=cfg.digest_hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        log.info("next digest at %s", target.isoformat())
        await asyncio.sleep((target - now).total_seconds())
        try:
            await send_digest(bot, cfg, storage, ai, budget)
        except Exception:
            log.exception("scheduled digest failed")


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    storage = Storage()
    if cfg.group_id:
        seed_topics(storage, cfg.group_id)
    budget = AIBudget(cfg.ai_daily_cap, cfg.ai_digest_reserve)
    ai = AI(cfg.ai_api_key, cfg.ai_base_url, cfg.ai_model, budget=budget)
    bot = Bot(cfg.tg_token)
    me = await bot.get_me()
    log.info("bot @%s started, group_id=%s", me.username, cfg.group_id or "не задан")
    dp = Dispatcher()
    dp.include_router(make_router(cfg, storage, ai, bot, me.id, me.username, budget=budget))
    task = asyncio.create_task(digest_loop(bot, cfg, storage, ai, budget))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        storage.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())