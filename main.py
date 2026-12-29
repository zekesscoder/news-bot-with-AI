import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import Message

from ai import AI
from config import Config, load_config
from digest import build_digest
from storage import Storage

log = logging.getLogger(__name__)


async def send_digest(bot: Bot, cfg: Config, storage: Storage, ai: AI):
    parts = await build_digest(storage, cfg.group_id, ai, bot=bot, tz_offset_hours=cfg.tz_offset_hours)
    for part in parts:
        await bot.send_message(cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True)
    storage.cleanup(int(time.time()) - 7 * 86400)
    log.info("digest posted: %d part(s)", len(parts))


def make_router(cfg: Config, storage: Storage, ai: AI, bot: Bot) -> Router:
    router = Router()

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message):
        await message.answer(
            "Я собираю сообщения группы и в 18:00 МСК постю дайджест по веткам в General.\n"
            "Команды: /digest — дайджест сейчас (админы группы), /id — id чата и ветки.\n"
            "Чат с AI — в следующем обновлении."
        )

    @router.message(Command("id"))
    async def cmd_id(message: Message):
        await message.answer(
            f"chat_id: {message.chat.id}\nthread_id: {message.message_thread_id}"
        )

    @router.message(Command("digest"))
    async def cmd_digest(message: Message):
        try:
            member = await bot.get_chat_member(cfg.group_id, message.from_user.id)
        except TelegramBadRequest:
            await message.answer("Не вижу тебя в группе.")
            return
        if member.status not in ("administrator", "creator"):
            await message.answer("Команда доступна только админам группы.")
            return
        await message.answer("Собираю дайджест за последние сутки…")
        await send_digest(bot, cfg, storage, ai)

    @router.message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_message(message: Message):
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

    @router.edited_message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_edit(message: Message):
        await on_group_message(message)

    @router.message(F.forum_topic_created | F.forum_topic_edited)
    async def on_topic(message: Message):
        topic = message.forum_topic_created or message.forum_topic_edited
        if message.message_thread_id is not None:
            storage.set_topic_name(message.chat.id, message.message_thread_id, topic.name)

    return router


async def digest_loop(bot: Bot, cfg: Config, storage: Storage, ai: AI):
    tz = timezone(timedelta(hours=cfg.tz_offset_hours))
    while True:
        now = datetime.now(tz)
        target = now.replace(hour=cfg.digest_hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        log.info("next digest at %s", target.isoformat())
        await asyncio.sleep((target - now).total_seconds())
        try:
            await send_digest(bot, cfg, storage, ai)
        except Exception:
            log.exception("scheduled digest failed")


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    storage = Storage()
    ai = AI(cfg.ai_api_key, cfg.ai_base_url, cfg.ai_model)
    bot = Bot(cfg.tg_token)
    dp = Dispatcher()
    dp.include_router(make_router(cfg, storage, ai, bot))
    task = asyncio.create_task(digest_loop(bot, cfg, storage, ai))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        storage.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())