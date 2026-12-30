import asyncio
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ai import AI, CODE_REFUSAL, EMPTY_REPLY, LIMIT_MESSAGE
from config import Config, load_config, load_rules, set_env_value
from digest import _linkify, build_digest, build_pass_cache, format_help, heuristic_score, split_text
from emotes import extract_emote
from proof import search as web_search
from storage import Storage
from triggers import load_triggers, match_trigger

log = logging.getLogger(__name__)

TRIGGER_COOLDOWN = 60.0
PROOF_COOLDOWN = 30.0
BACKGROUND_COOLDOWN = 600.0
CACHE_PATH = "cache_digest.txt"
AVATAR_PATH = "avatar.png"
PRIVATE_MENU_TEXT = "Тут только всякие менюшки - общаюсь я в нашем чате"

SETTINGS = [
    ("AI_DAILY_CAP", "ai_daily_cap", "Всего AI-запросов в день", int),
    ("AI_DIGEST_RESERVE", "ai_digest_reserve", "Резерв запросов для дайджеста", int),
    ("DIGEST_HOUR", "digest_hour", "Час вечернего дайджеста (МСК)", int),
    ("MORNING_HOUR", "morning_hour", "Час утреннего отчёта (МСК)", int),
    ("SUMMARY_HOURS", "summary_hours", "Часы проходов нейронки через запятую", str),
    ("HOME_THREAD_ID", "home_thread_id", "Домашняя ветка бота (0 = General)", int),
    ("CACHE_MIN_IMPORTANCE", "cache_min_importance", "Минимальный уровень важности для саммари (0-10)", int),
]


def validate_setting(key: str, value) -> bool:
    if key in ("DIGEST_HOUR", "MORNING_HOUR"):
        return isinstance(value, int) and 0 <= value <= 23
    if key == "CACHE_MIN_IMPORTANCE":
        return isinstance(value, int) and 0 <= value <= 10
    if key == "SUMMARY_HOURS":
        parts = [p.strip() for p in str(value).split(",") if p.strip()]
        return bool(parts) and all(p.isdigit() and 0 <= int(p) <= 23 for p in parts)
    if key in ("AI_DAILY_CAP", "AI_DIGEST_RESERVE", "HOME_THREAD_ID"):
        return isinstance(value, int) and value >= 0
    return True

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
    answer = answer.removeprefix("[отказ]").removeprefix("[ок]").strip()
    name = f"{username or ''} {full_name or ''}".lower()
    if "karkusha" in name:
        return "Токсичный ты каркуша... " + answer
    return answer


async def chat_answer(ai: AI, rules: str, context: str, text: str, sender: str, images, background="", calm=False):
    vision_ok = False
    answer = None
    if images:
        try:
            answer = await ai.vision_chat(rules, context, text, sender, images, calm=calm)
            vision_ok = answer is not None
        except Exception as exc:
            if "per-day" in str(exc):
                answer = LIMIT_MESSAGE
    if answer is None:
        try:
            answer = await ai.chat_reply(rules, context, text, sender, background=background, calm=calm)
        except Exception as exc:
            if "per-day" in str(exc):
                answer = LIMIT_MESSAGE
            else:
                log.exception("chat reply failed")
                answer = "AI недоступен, попробуй позже."
    return answer, vision_ok


def home_thread(cfg: Config):
    return cfg.home_thread_id if cfg.home_thread_id > 1 else None


async def send_digest(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    thread = home_thread(cfg)
    if budget is not None and not budget.digest_allowed():
        await bot.send_message(cfg.group_id, "Дайджест пропущен: дневной бюджет AI исчерпан.", message_thread_id=thread)
        return
    parts = await build_digest(storage, cfg.group_id, ai, bot=bot, tz_offset_hours=cfg.tz_offset_hours)
    for part in parts:
        await bot.send_message(
            cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True,
            disable_notification=True, message_thread_id=None,
        )
    await mail_parts(bot, storage, parts)
    storage.cleanup(int(time.time()) - 7 * 86400)
    log.info("digest posted to General: %d part(s)", len(parts))


async def mail_parts(bot: Bot, storage: Storage, parts: list[str]):
    for user_id in storage.subscriber_ids():
        try:
            for part in parts:
                await bot.send_message(user_id, part, parse_mode="HTML", disable_web_page_preview=True)
        except TelegramForbiddenError:
            storage.unsubscribe(user_id)
            log.info("subscriber %s blocked the bot, unsubscribed", user_id)
        except Exception:
            log.exception("mail to %s failed", user_id)


async def run_summary_pass(cfg: Config, storage: Storage, ai: AI, budget=None) -> str:
    now = int(time.time())
    tz = timezone(timedelta(hours=cfg.tz_offset_hours))
    stamp = f"{datetime.fromtimestamp(now, tz):%d.%m %H:%M}"
    if budget is not None and not budget.digest_allowed():
        log.info("summary pass skipped: daily AI budget exhausted")
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return build_pass_cache([], stamp)
    last = int(storage.get_meta("last_pass_ts", str(now - 86400)))
    rows = storage.messages_between(cfg.group_id, last, now + 1)
    storage.set_meta("last_pass_ts", now)
    if not rows:
        return build_pass_cache([], stamp)
    topics = {}
    for row in rows:
        topics.setdefault(row["thread_id"], []).append(row)
    sections = []
    for thread_id, msgs in topics.items():
        if thread_id is None:
            name = storage.get_meta(f"general_name_{cfg.group_id}") or "General"
        else:
            name = storage.topic_name(cfg.group_id, thread_id) or f"Ветка {thread_id}"
        # большие блоки reasoning-модель съедает размышлениями и отдаёт пустой JSON
        block = "\n".join(f"[{m['message_id']}] {m['sender']}: {m['text'] or '[фото]'}" for m in msgs[-40:])
        try:
            scores, summary = await ai.score_and_summarize(name, block, cfg.cache_min_importance)
        except Exception:
            log.exception("score pass failed for %s", name)
            scores = {m["message_id"]: heuristic_score(m["text"], bool(m["photo_file_id"])) for m in msgs}
            summary = ""
        storage.set_importance(cfg.group_id, scores)
        if summary:
            sections.append(f"<b>{html.escape(name)}</b>\n{_linkify(html.escape(summary))}")
    if not sections:
        act = []
        for thread_id, msgs in topics.items():
            if thread_id is None:
                name = storage.get_meta(f"general_name_{cfg.group_id}") or "General"
            else:
                name = storage.topic_name(cfg.group_id, thread_id) or f"Ветка {thread_id}"
            snippet = (msgs[-1]["text"] or "[фото]").strip().replace("\n", " ")[:80]
            act.append(f"{name}: {snippet}")
        sections = ["<b>Коротко по веткам</b>\n" + "\n".join(html.escape(a) for a in act)]
    return build_pass_cache(sections, stamp)


async def post_report(bot: Bot, cfg: Config, storage: Storage, text: str):
    thread = home_thread(cfg)
    parts = split_text(text)
    for part in parts:
        await bot.send_message(cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True, message_thread_id=thread)
    await mail_parts(bot, storage, parts)


async def morning_report(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    text = await run_summary_pass(cfg, storage, ai, budget)
    await post_report(bot, cfg, storage, text)
    log.info("morning report posted")


async def report_loop(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    if cfg.group_id == 0:
        log.warning("TG_GROUP_ID не задан — проходы саммари выключены")
        return
    tz = timezone(timedelta(hours=cfg.tz_offset_hours))
    while True:
        now = datetime.now(tz)
        hours = {cfg.morning_hour}
        hours.update(int(p) for p in cfg.summary_hours.split(",") if p.strip().isdigit())
        targets = []
        for h in hours:
            t = now.replace(hour=h % 24, minute=0, second=0, microsecond=0)
            if t <= now:
                t += timedelta(days=1)
            targets.append(t)
        target = min(targets)
        log.info("next summary pass at %s", target.isoformat())
        await asyncio.sleep((target - now).total_seconds())
        try:
            text = await run_summary_pass(cfg, storage, ai, budget)
            with open(CACHE_PATH, "w", encoding="utf-8") as f:
                f.write(text)
            await post_report(bot, cfg, storage, text)
        except Exception:
            log.exception("summary pass failed")


REACT_MIN_GAP = 5 * 60.0
REACT_MAX_GAP = 10 * 60.0
REACT_WINDOW = 3 * 3600
FACT_KEYWORDS = (
    "куп", "заказ", "прода", "вышел", "релиз", "обновлен", "анонс", "рекорд",
    "статистик", "цен", "руб", "доллар", "градус", "скорост", "процент",
    "год", "праздник", "новост", "оказалось", "исследован", "учёны", "ученые",
    "запрет", "отобрали", "закон", "правил", "км", "л.с",
)


def looks_like_fact(text: str) -> bool:
    t = (text or "").strip()
    if "?" in t or t.startswith("/"):
        return False
    # цифры внутри @-ника и голые ссылки — не законченный факт
    t = re.sub(r"@\w+", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = " ".join(t.split())
    if len(t) < 25:
        return False
    low = t.lower()
    return any(ch.isdigit() for ch in t) or any(k in low for k in FACT_KEYWORDS)


async def fact_react_pass(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None) -> bool:
    if budget is not None and not budget.chat_allowed():
        return False
    now = int(time.time())
    rows = storage.messages_between(cfg.group_id, now - REACT_WINDOW, now + 1)
    home = home_thread(cfg)
    candidates = [
        r for r in rows
        if r["thread_id"] != home
        and looks_like_fact(r["text"]) and not storage.get_meta(f"reacted_{cfg.group_id}_{r['message_id']}")
    ]
    if not candidates:
        log.info("react pass: no fact candidates in other threads (last 3h)")
        return False
    row = random.choice(candidates)
    try:
        comment = await ai.fact_react(row["text"], row["sender"])
    except Exception:
        log.exception("fact react failed")
        return False
    if not comment:
        log.info("react pass: empty model reply for message %s", row["message_id"])
        return False
    comment = decorate_reply(comment, None, row["sender"])
    await bot.send_message(
        cfg.group_id, comment, message_thread_id=home_thread(cfg),
        reply_to_message_id=row["message_id"], allow_sending_without_reply=True,
    )
    storage.set_meta(f"reacted_{cfg.group_id}_{row['message_id']}", "1")
    return True


async def react_loop(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    if cfg.group_id == 0:
        log.warning("TG_GROUP_ID не задан — случайные реакции на факты выключены")
        return
    while True:
        await asyncio.sleep(random.uniform(REACT_MIN_GAP, REACT_MAX_GAP))
        try:
            if await fact_react_pass(bot, cfg, storage, ai, budget):
                log.info("fact reaction posted")
        except Exception:
            log.exception("fact react pass failed")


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
        elif str(thread_id) in ("None", "1") and isinstance(name, str) and name.strip():
            storage.set_meta(f"general_name_{group_id}", name.strip())


def private_menu(storage: Storage, user_id: int, is_admin: bool = False) -> InlineKeyboardMarkup:
    subscribed = storage.is_subscribed(user_id)
    rows = [
        [InlineKeyboardButton(text="Че там в чате", callback_data="cache")],
        [InlineKeyboardButton(
            text="Отписаться от рассылки" if subscribed else "Подписаться на рассылку",
            callback_data="subscribe",
        )],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="Настройки бота", callback_data="settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


HELP_KEYWORDS = (
    "посоветуй", "подскажи", "помоги", "рейтинг", "какие", "какой", "какую", "какая",
    "что лучше", "пришли", "найди", "погугли", "как ", "чем ", "отличается",
)

TOPIC_KEYWORDS = (
    "сим", "sim", "iracing", "lmu", "acc", "assetto", "automobilista", "трек", "трасс",
    "машин", "авто", "гоноч", "рейтин", "irating", "setup", "настройк", "руль", "ffb",
    "шин", "болид", "порш", "porsche", "ferrari", "мерседес", "mercedes", "bmw",
    "игра", "игры", "war thunder", "beamng", "forza", "fh5", "кс", "cs2",
    "видеокарт", "процес", "железо", "комп", "пк", "монитор", "шлем", "vr",
    "джойстик", "хотас", "педал", "боп", "bop", "авиа", "самолёт", "вертол",
    "чат", "групп", "сообществ", "правил", "кто ты", "что ты",
)

COMMUNITY_KEYWORDS = ("чат", "групп", "сообществ", "правил", "кто ты", "что ты")

def is_community(text: str) -> bool:
    return any(k in (text or "").lower() for k in COMMUNITY_KEYWORDS)

SOCIAL_KEYWORDS = (
    "друж", "настроен", "как дела", "привет", "спасибо", "обним", "подруж",
    "как ты", "как жизнь", "настроени",
)


def is_social(text: str) -> bool:
    return any(k in (text or "").lower() for k in SOCIAL_KEYWORDS)


STYLE_KEYWORDS = (
    "рифм", "зарифм", "стих", "четверостиш", "хоку", "хайку", "рэп",
    "в стиле", "как поэт", "поэм", "баллад", "сонет", "частушк", "эпиграмм",
)

STYLE_VERBS = (
    "напиши", "написать", "сочини", "сделай", "давай", "ответь", "скажи",
    "расскажи", "перескажи", "дай", "хочу", "можешь", "можно", "оформи",
    "преврати", "зарифм",
)


def looks_like_style(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in STYLE_KEYWORDS) and any(v in low for v in STYLE_VERBS)


def is_on_topic(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in TOPIC_KEYWORDS)


def looks_like_help(text: str) -> bool:
    low = (text or "").lower()
    return "?" in low or any(k in low for k in HELP_KEYWORDS)


def pick_background(storage: Storage, user_id: int, username, last: dict, now: float) -> str:
    if now - last.get(user_id, -1e9) < BACKGROUND_COOLDOWN:
        return ""
    note = storage.get_user_note((username or "").lower()) or ""
    if note:
        last[user_id] = now
    return note


async def answer_to(message: Message, text: str, **kw):
    # ответ именно на конкретное сообщение, а не простынёй в ветку
    await message.answer(text, reply_to_message_id=message.message_id, allow_sending_without_reply=True, **kw)


async def is_group_admin(bot: Bot, cfg: Config, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(cfg.group_id, user_id)
    except TelegramBadRequest:
        return False
    return member.status in ("administrator", "creator")


def make_router(cfg: Config, storage: Storage, ai: AI, bot: Bot, bot_id: int, bot_username: str | None, search_fn=None, budget=None) -> Router:
    router = Router()
    limiter = RateLimiter()
    trigger_last = {}
    media_last = {}
    proof_last = -1e9
    background_last = {}
    search_fn = search_fn or web_search

    def thread_allowed(message: Message) -> bool:
        if message.chat.type == "private":
            return True
        # бот читает всю группу, но отвечает только в домашней ветке
        home = cfg.home_thread_id
        if home in (0, 1):
            return message.message_thread_id in (None, 1)
        return message.message_thread_id == home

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
            await answer_to(message, random.choice(replies))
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
            importance=heuristic_score(text, bool(file_id)),
            reply_to_id=getattr(message.reply_to_message, "message_id", None),
        )

    async def respond(message: Message, calm: bool = False):
        if message.from_user and not limiter.allow(message.from_user.id):
            return
        if budget is not None and not budget.chat_allowed():
            if not budget.tired_sent:
                budget.tired_sent = True
                await answer_to(message, TIRED_MESSAGE)
            return
        text = message.text or message.caption or ""
        if looks_like_style(text) and not (message.photo or message.document):
            sender = message.from_user.full_name if message.from_user else "?"
            now = int(time.time())
            rows = storage.messages_between(cfg.group_id, now - 86400, now + 1)
            context = "\n".join(f"{r['sender']}: {r['text']}" for r in rows[-40:])
            reply = message.reply_to_message
            if reply and reply.text:
                who = reply.from_user.full_name if reply.from_user else "?"
                context = f"{context}\n{who}: {reply.text}".strip()
            try:
                answer = await ai.style_reply(context, text, sender)
            except Exception as exc:
                if "per-day" in str(exc):
                    answer = LIMIT_MESSAGE
                else:
                    log.exception("style reply failed")
                    answer = None
            if answer and answer != EMPTY_REPLY:
                answer = decorate_reply(
                    answer,
                    message.from_user.username if message.from_user else None,
                    message.from_user.full_name if message.from_user else None,
                )
                await answer_to(message, answer)
                return
        if looks_like_help(text) and not is_social(text) and not (message.photo or message.document):
            if is_community(text):
                sender = message.from_user.full_name if message.from_user else "?"
                now = int(time.time())
                rows = storage.messages_between(cfg.group_id, now - 86400, now + 1)
                context = "\n".join(f"{r['sender']}: {r['text']}" for r in rows[-30:])
                try:
                    answer = await ai.chat_reply(load_rules(), context, text, sender, calm=calm)
                except Exception:
                    answer = None
                if answer:
                    answer = decorate_reply(
                        answer,
                        message.from_user.username if message.from_user else None,
                        message.from_user.full_name if message.from_user else None,
                    )
                    await answer_to(message, answer)
                    return
            elif is_on_topic(text):
                try:
                    answer = await ai.help_reply(text, [], "общий чат")
                except Exception:
                    log.exception("help reply failed")
                    answer = None
                if answer and answer != EMPTY_REPLY:
                    answer = decorate_reply(
                        answer,
                        message.from_user.username if message.from_user else None,
                        message.from_user.full_name if message.from_user else None,
                    )
                    try:
                        await answer_to(message, format_help(answer), parse_mode="HTML", disable_web_page_preview=True)
                    except TelegramBadRequest:
                        await answer_to(message, answer.replace("**", ""))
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
        background = (
            pick_background(storage, message.from_user.id, message.from_user.username, background_last, time.monotonic())
            if message.from_user else ""
        )
        answer, _ = await chat_answer(
            ai, load_rules(), context, message.text or message.caption or "", sender, images,
            background=background or "", calm=calm,
        )
        answer, _ = extract_emote(answer)
        answer = decorate_reply(
            answer,
            message.from_user.username if message.from_user else None,
            message.from_user.full_name if message.from_user else None,
        )
        await answer_to(message, answer)

    pending_settings = {}

    @router.message(Command("start"), F.chat.type == "private")
    async def cmd_private_start(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        admin = await is_group_admin(bot, cfg, user_id)
        text = "Тут у меня меню: сводка чата и подписка на рассылку отчётов. Живое общение — в домашней ветке нашей группы."
        markup = private_menu(storage, user_id, admin)
        if os.path.exists(AVATAR_PATH):
            await message.answer_photo(photo=FSInputFile(AVATAR_PATH), caption=text, reply_markup=markup)
        else:
            await message.answer(text, reply_markup=markup)

    @router.callback_query(F.data == "settings")
    async def cb_settings(query: CallbackQuery):
        user_id = query.from_user.id
        if not await is_group_admin(bot, cfg, user_id):
            await query.answer("Только админы группы.")
            return
        await query.answer()
        buttons = [
            [InlineKeyboardButton(text=f"{key} = {getattr(cfg, attr)}", callback_data=f"set:{key}")]
            for key, attr, desc, parser in SETTINGS
        ]
        await query.message.answer(
            "Настройки бота. Применяются живьём, без перезапуска; секреты — только в .env.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.callback_query(F.data.startswith("set:"))
    async def cb_set(query: CallbackQuery):
        user_id = query.from_user.id
        if not await is_group_admin(bot, cfg, user_id):
            await query.answer("Только админы группы.")
            return
        key = query.data.split(":", 1)[1]
        entry = next((s for s in SETTINGS if s[0] == key), None)
        if entry is None:
            await query.answer()
            return
        await query.answer()
        pending_settings[user_id] = key
        _, attr, desc, _parser = entry
        await query.message.answer(f"{desc}\nСейчас: {getattr(cfg, attr)}\nПришли новое значение сообщением.")

    @router.callback_query(F.data == "cache")
    async def cb_cache(query: CallbackQuery):
        await query.answer()
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = "Сводка ещё не собрана, попробуй через пару минут."
        for chunk in split_text(text):
            await query.message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)

    @router.callback_query(F.data == "subscribe")
    async def cb_subscribe(query: CallbackQuery):
        user_id = query.from_user.id
        if storage.is_subscribed(user_id):
            storage.unsubscribe(user_id)
            await query.answer("Отписал от рассылки.")
        else:
            storage.subscribe(user_id)
            await query.answer("Подписал на рассылку отчётов.")
        admin = await is_group_admin(bot, cfg, user_id)
        await query.message.edit_reply_markup(reply_markup=private_menu(storage, user_id, admin))

    @router.message(F.chat.type == "private", ~F.from_user.is_bot)
    async def on_private(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        if user_id in pending_settings:
            key = pending_settings.pop(user_id)
            _key, attr, desc, parser = next(s for s in SETTINGS if s[0] == key)
            raw = (message.text or "").strip()
            try:
                value = parser(raw)
            except (ValueError, TypeError):
                value = None
            if value is None or not validate_setting(key, value):
                pending_settings[user_id] = key
                await message.answer(f"Не подошло. {desc}. Пришли ещё раз.")
                return
            set_env_value(key, raw)
            setattr(cfg, attr, value)
            if budget is not None:
                if key == "AI_DAILY_CAP":
                    budget.daily_cap = value
                elif key == "AI_DIGEST_RESERVE":
                    budget.reserve = value
            await message.answer(f"Применил {key}={value} без перезапуска.")
            return
        await message.answer(PRIVATE_MENU_TEXT)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message):
        if not thread_allowed(message):
            return
        await message.answer(
            "Я читаю всю группу, но живу и отвечаю только в домашней ветке; туда же в 18:00 МСК постю дайджест по веткам и саммари.\n"
            "Тегни меня или ответь на моё сообщение — отвечу, а при нарушении правил сообщества сошлюсь на них.\n"
            "Могу и стилизованно: «напиши дайджест в рифм», «давай два четверостишья про сегодняшние сообщения», «ответь в стиле пирата».\n"
            "Команды: /digest — дайджест сейчас (админы), /summary — пересобрать саммари сейчас (админы), /user @nick текст — бэкграунд участника (админы), /rules — правила, /triggers — заготовленные фразы, /proof — пруф в споре, /react — кричалка на факт сейчас (таймер не сбрасывает), /id — id чата и ветки.\n"
            "В личке — меню: сводка без AI и подписка на рассылку."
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

    @router.message(Command("user"))
    async def cmd_user(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        if not await is_group_admin(bot, cfg, user_id):
            await message.answer("Команда доступна только админам группы.")
            return
        parts = (message.text or "").split(None, 2)
        if len(parts) < 2:
            await message.answer("Формат: /user @nick текст бэкграунда (перезапись с нуля). /user @nick — показать текущий.")
            return
        nick = parts[1].lstrip("@").lower()
        if len(parts) < 3 or not parts[2].strip():
            note = storage.get_user_note(nick)
            await message.answer(f"Бэкграунд @{nick}: {note or 'пусто'}")
            return
        storage.set_user_note(nick, parts[2].strip())
        await message.answer(f"Записал бэкграунд @{nick} с нуля.")

    @router.message(Command("summary"))
    async def cmd_summary(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        if not await is_group_admin(bot, cfg, user_id):
            await message.answer("Команда доступна только админам группы.")
            return
        await answer_to(message, "Пересобираю саммари…")
        text = await run_summary_pass(cfg, storage, ai, budget)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            f.write(text)
        await post_report(bot, cfg, storage, text)
        await answer_to(message, "Саммари обновлено, жми «Че там в чате».")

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
            await answer_to(message, "На что пруф? Ответь /proof на сообщение или напиши тезис: /proof <утверждение>.")
            return
        trigs = load_triggers()
        idx = match_trigger(trigs, message.text or "")
        if idx is not None:
            await message.answer(random.choice(trigs[idx]["replies"]))
        query = " ".join(claim.split())[:120]
        results = None
        for attempt in range(2):
            try:
                results = await asyncio.to_thread(search_fn, query)
                break
            except Exception:
                log.exception("proof search failed (attempt %d)", attempt + 1)
                if attempt == 0:
                    await asyncio.sleep(2)
        if results is None:
            await answer_to(message, "Поиск сейчас недоступен, попробуй позже.")
            return
        if not results:
            await answer_to(message, "Не нашёл источников по этому тезису — спорьте дальше, я умываю руки.")
            return
        try:
            verdict = await ai.proof_reply(claim, results)
        except Exception:
            log.exception("proof reply failed")
            verdict = "AI недоступен, вот что нашёл сам:"
        sources = "\n".join(f"[{i + 1}] {r['title']}\n{r['url']}" for i, r in enumerate(results[:3]))
        await answer_to(message, f"{verdict}\n\nИсточники:\n{sources}")

    @router.message(Command("react"))
    async def cmd_react(message: Message):
        if not thread_allowed(message):
            return
        if message.from_user and not limiter.allow(message.from_user.id):
            return
        posted = await fact_react_pass(bot, cfg, storage, ai, budget)
        if not posted:
            await answer_to(message, "Нет подходящего факта в чужих ветках за последние 3 часа (или чат-бюджет исчерпан).")

    @router.message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_message(message: Message):
        store(message)
        if not thread_allowed(message):
            return
        trigs = load_triggers()
        idx = match_trigger(trigs, message.text or message.caption or "")
        if idx is not None:
            now = time.monotonic()
            if now - trigger_last.get(idx, -1e9) >= TRIGGER_COOLDOWN:
                trigger_last[idx] = now
                await answer_to(message, random.choice(trigs[idx]["replies"]))
            return
        if _is_addressed(message, bot_id, bot_username):
            if await shame_media(message):
                return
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
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("bot.log", encoding="utf-8")],
    )
    cfg = load_config()
    storage = Storage()
    if cfg.group_id:
        seed_topics(storage, cfg.group_id)
    budget = AIBudget(cfg.ai_daily_cap, cfg.ai_digest_reserve)
    ai = AI(cfg.ai_api_key, cfg.ai_base_url, cfg.ai_model, budget=budget, vision_fallback=cfg.ai_vision_fallback)
    bot = Bot(cfg.tg_token)
    me = await bot.get_me()
    log.info("bot @%s started, group_id=%s", me.username, cfg.group_id or "не задан")
    dp = Dispatcher()
    dp.include_router(make_router(cfg, storage, ai, bot, me.id, me.username, budget=budget))
    tasks = [
        asyncio.create_task(digest_loop(bot, cfg, storage, ai, budget)),
        asyncio.create_task(report_loop(bot, cfg, storage, ai, budget)),
        asyncio.create_task(react_loop(bot, cfg, storage, ai, budget)),
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            task.cancel()
        storage.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())