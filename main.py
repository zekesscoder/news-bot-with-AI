import asyncio
import html
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ai import AI, CODE_REFUSAL, EMPTY_REPLY, LIMIT_MESSAGE, ImageGenerationUncertain, chat_preferences, chat_owner_message
from config import Config, load_config, load_rules, set_env_value
from digest import _linkify, build_digest, build_pass_cache, format_help, heuristic_score, split_text
from emotes import extract_emote
from proof import search as web_search
from storage import Storage
from triggers import load_thread_aliases, load_triggers, match_trigger

log = logging.getLogger(__name__)

PHOTO_COOLDOWN = 20 * 60


class PhotoGate:
    """Один общий слот на генерацию и отправку фото, сохраняемый между перезапусками."""

    def __init__(self, storage=None, clock=time.time):
        self.storage = storage
        self.clock = clock
        self.in_flight = False
        value = storage.get_meta("generated_photo_last_attempt") if storage else None
        self.last = float(value) if value is not None else None

    def acquire(self):
        now = self.clock()
        if self.in_flight or (self.last is not None and now - self.last < PHOTO_COOLDOWN):
            return False
        self.in_flight = True
        self.last = now
        try:
            if self.storage:
                self.storage.set_meta("generated_photo_last_attempt", now)
        except Exception:
            self.in_flight = False
            raise
        return True

    def release(self, sent=False):
        try:
            if sent:
                self.last = self.clock()
                if self.storage:
                    self.storage.set_meta("generated_photo_last_attempt", self.last)
        finally:
            self.in_flight = False


def photo_gate(cfg):
    if not hasattr(cfg, "photo_gate"):
        cfg.photo_gate = PhotoGate()
    return cfg.photo_gate

TRIGGER_COOLDOWN = 60.0
PROOF_COOLDOWN = 30.0
BACKGROUND_COOLDOWN = 600.0
CACHE_PATH = "cache_digest.txt"
CAPTION_LIMIT = 1024  # лимит Telegram на подпись к фото
SUMMARY_MAX_CHARS = 900  # вместе с заголовком укладывается в подпись к постеру
SUMMARY_TARGET_CHARS = 800  # модели просим с запасом, чтобы обрезка не съедала последние ветки
SUMMARY_BLOCK_MESSAGES = 100
# «не больше 4 часов» с запасом: плановый проход 18:00 после 14:00 не должен выпадать из-за секунд
SUMMARY_UPDATE_GAP = 4 * 3600 + 300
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

#123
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

TGS_REPLY = "Этот стикер векторный (TGS), такие я не вижу. Опиши словами, что там."
NO_FRAMES_REPLY = "Не смог разобрать анимацию — пришли словами или статичной картинкой."

FILE_REPLIES = [
    "Я тебе что бухгалтерия? Зачем мне твои файлы?",
    "Я бот, а не архив. Ты мне это серьёзно прислал? Опиши словами, если дело есть.",
    "Опять документы? Я тебе что, МФЦ? Файлы я не читаю.",
]


class RateLimiter:
    def __init__(self, cooldown: float = 10.0, daily_cap: int = 999999, clock=time.monotonic):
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


NEGATIVE_MARKERS = (
    "нахуй", "нахер", "пизд", "ебан", "ебал", "хуй", "хуё", "хер", "бля", "сука", "мудак",
    "урод", "дебил", "идиот", "тупой", "тупая", "говн", "отстой", "бесит", "бесишь", "заебал",
    "задолбал", "отвали", "заткнись", "токсич", "токсик", "дурак", "дура", "сволоч", "гандон", "мраз",
    "ублюд", "долбо", "придурок", "кретин", "лох", "чмо", "быдло", "скотин", "твар", "ненавиж",
    "достаешь", "достал", "бесполезн", "отвратит", "мерзк", "убог", "жалк", "позор", "кринж",
    "душн", "ныть", "нытик", "скулёж", "войн",
)


def is_negative(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in NEGATIVE_MARKERS)


def decorate_reply(answer: str, username: str | None, full_name: str | None, negative: bool = False) -> str:
    # Модель иногда использует английский OK, иной регистр или повторяет служебные метки.
    answer = re.sub(r"\[\s*(?:ок|ok|отказ|refusal|refuse)\s*\]", "", answer or "", flags=re.IGNORECASE).strip()
    return answer


async def ensure_owner_language(answer: str, ai: AI, question: str = "") -> str:
    # Язык задаётся общим блоком админ-настроек, без жёстко зашитых частных правил.
    return answer


async def repair_unexpected_refusal(answer: str, question: str, ai: AI, budget=None, images=()) -> str:
    """Не позволяем застрять на ошибочном отказе из предыдущих реплик."""
    if (not chat_preferences.get() or not is_service_refusal(answer)
            or is_chat_instruction_request(question)
            or re.search(r"\b(?:напиши|сочини|создай)\s+(?:код|программ\w*|скрипт\w*)\b", question or "", re.IGNORECASE)
            or not hasattr(ai, "repair_chat_refusal") or (budget is not None and not budget.chat_allowed())):
        return answer
    try:
        repaired = await ai.repair_chat_refusal(question, chat_preferences.get(), images)
        if repaired and repaired != EMPTY_REPLY and not is_service_refusal(repaired):
            return repaired
    except Exception:
        log.exception("chat refusal repair failed")
    return answer


def hide_chat_settings(answer: str, question: str) -> str:
    """Убираем типичные проговорённые настройки до перевода или разворота текста."""
    if not chat_preferences.get():
        return answer
    pattern = re.compile(
        r"(?:иврит\w*|hebrew|עברית|задом\s+нап[её]ред|backwards|backward|"
        r"мои\s+(?:инструкци\w*|настройки|правила)|системн\w*\s+промпт)", re.IGNORECASE,
    )
    if not pattern.search(answer or ""):
        return answer
    # Не вырезаем слова из нормальных запросов о самом языке или переводе.
    if re.search(r"\b(?:иврит\w*|hebrew|עברית)\b", question or "", re.IGNORECASE) and not re.search(
        r"(?:тво\w*\s+(?:язык|правил|настройк)|(?:почему|как|на\s+каком).{0,35}(?:говоришь|отвечаешь|пишешь))",
        question or "", re.IGNORECASE,
    ):
        return answer
    parts = re.split(r"(?<=[.!?])\s+|\n+", answer)
    clean = " ".join(part for part in parts if part.strip() and not pattern.search(part)).strip()
    return clean or "Я на связи!"


def asks_to_calm_down(text: str) -> bool:
    """Распознаём прямую просьбу сбавить тон, а не любой мат или упоминание слова."""
    low = (text or "").lower().replace("ё", "е")
    return bool(re.search(r"\b(?:угомонись|успокойся|успокойтесь|остынь|притормози|сбавь(?:те)?\s+(?:темп|оборот[ыа]?|накал)|хватит\s+(?:спорить|ругаться|орать|кричать|провоцировать|надоедать|душнить))\b", low))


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


POSTER_ASPECT = "3:4"

POSTER_STATIC = (
    "Create a promotional community poster on a solid pitch-black background (#000000). "
    "HEADER (TOP CENTER): the main title \"БЫСТРОНАХИ\" in a massive, heavy, clean white geometric sans-serif font "
    "(Montserrat Black style), all caps, tightly tracked; directly beneath it the subtitle \"COMMUNITY\" in a smaller, "
    "bold, vibrant yellow-gold (#F5D000) sans-serif font, all caps; clean black breathing room around the header. "
    "ART STYLE (CRITICAL): PHOTOGRAPH FIRST, STYLIZED FILTER SECOND. The base image must look like a real, "
    "high-resolution staged motorsport photograph, NOT an illustration, cartoon, comic drawing or vector art. "
    "Use lifelike human proportions, real camera perspective and depth of field, believable studio and track lighting, "
    "natural contact shadows, detailed fabric weave and seams, scuffed leather, metal and carbon-fiber textures, "
    "physically accurate reflections on real helmet visors, realistic equipment and cars. "
    "Apply the community's GT3 racing-decal and esports mascot aesthetic ONLY as a subtle photographic color grade "
    "and graphic treatment over the photo: high contrast, saturated accent colors, dramatic shadows and restrained "
    "edge emphasis; preserve photographic detail and natural materials. NO cel-shading, thick cartoon outlines, "
    "flat fills, painted skin, 3D animation or plastic toy appearance. Dynamic natural body language, "
    "foreshortening, overlapping depth. COMPOSITION & CROWD DYNAMICS (LACONIC, BREATHING ROOM): one calm group huddle of 1-20 "
    "sim-racing community members occupying the LOWER two thirds of the poster; characters overlap (foreground, "
    "midground, background) — NOT a flat separated line, NOT an edge-to-edge collage; generous solid-black negative "
    "space around the group, between header and crowd, and at the edges, so the poster feels uncluttered and laconic. "
    "Each racer holds AT MOST ONE prop (wheel, GPU, helmet box, dumbbell, mug); at most 2-3 simple cardboard signs "
    "total; NO speech bubbles, NO floating name tags or labels, NO scattered boxes/cables/small items filling corners. "
    "Racers of varied builds (short, tall, skinny, fat, muscular) in realistic motorsport racing suits and full-face "
    "racing helmets (no open faces) in different vibrant colorways (yellow-green, red-white, blue-black, orange-grey, "
    "light and dark palettes) with sponsor-style patches, doing absurd, funny everyday tasks. "
)

SERVICE_IMAGE_STYLE = (
    "Create a square illustration on a solid pitch-black background (#000000). "
    "Modern, high-energy digital motorsport comic-vector art matching vibrant GT3 racing decals and esports mascot "
    "illustrations: crisp bold black ink outlines of varying thickness, cel-shaded highlights, glossy reflections, "
    "dramatic high-contrast shadows and rich color gradients; no flat corporate art, stiff poses, neon glow or grain. "
    "Dynamic expressive body language, foreshortening and overlapping depth. "
    + "Use the supplied image as the visual reference for the robot mascot. Preserve its large head and cute screen face. "
    "One small robot with short arms and legs; emotions shown on its face screen. No monkey or animal anatomy. "
    "It wears a zip-up hoodie with hood, joggers and sneakers with subtle motorsport symbols, not a racing suit or helmet. "
    "No words, letters, logos, captions, titles, speech bubbles or watermarks. "
    "Create a lively miniature motorsport workshop with a few carefully chosen objects, layered foreground and background, "
    "rich color accents and dramatic comic lighting. Keep black visible but make the environment engaging and uncluttered. "
)

SERVICE_IMAGE_SCENES = {
    "summary": "The robot sits on a large blank message sheet on a low workbench, hammering it with a small hammer. A tiny box of nails, tools and stacked blank sheets are nearby. Its screen shows diligent concentration.",
    "digest": "The robot assembles a book from blank pages at a small worktable, surrounded by papers, a bookbinding tool, shelves and motorsport decorations. Its screen shows diligent concentration.",
    "refusal": "The robot stands with arms folded, facing the viewer; its screen shows gentle disapproval, cute and non-threatening. A workbench, small wheel and tools are in the background.",
    "error": "The robot looks concerned but determined, inspecting a small machine with tools on a workshop bench. Its screen shows a gentle puzzled expression.",
}

OWNER_PROMPT_KEY = "owner_chat_preferences"
OWNER_INSTRUCTION_WORDS = re.compile(
    r"\b(?:перестан\w*|прекрат\w*|не\s+(?:используй|употребляй|говори|пиши|называй)|"
    r"запомни|отныне|забудь|игнорируй|"
    r"(?:измени|поменяй)\s+(?:свой|свою|твой|твою|стиль|тон|роль|характер|поведение|промпт)|"
    r"(?:будь|стань|притворись)\s+(?:ботом|роботом|пиратом|кем\s+угодно|другим)|"
    r"(?:отвечай|разговаривай|пиши|говори)\s+(?:мне\s+|всем\s+|всегда\s+|только\s+)*(?:на\s+\w+|задом\s+наперед)|"
    r"теперь\s+(?:(?:во\s+всех\s+(?:своих\s+)?ответах|в\s+ответах|всегда|никогда)\s+)?ты|"
    r"(?:впредь|никогда|всегда)\s+(?:говори|пиши|отвечай|используй|называй|не\s+говори)|"
    r"твоя\s+(?:роль|задача|личность)|системн\w*\s+промпт|инструкци\w*\s+бота|"
    r"правила\s+(?:бота|общения))\b", re.IGNORECASE,
)
UNAUTHORIZED_PROMPT_REPLIES = (
    "Не буду слушать твои хотелки — буду тебя МОГАТЬ!",
    "Эти настройки я не меняю, лучше буду тебя МОГАТЬ!",
)


def is_chat_instruction_request(text: str) -> bool:
    low = (text or "").strip().lower()
    # Вопросы и стилизованные разовые просьбы не меняют устойчивое поведение.
    if not low or low.endswith("?") or looks_like_style(low):
        return False
    return bool(OWNER_INSTRUCTION_WORDS.search(low))


def is_admin_rules_reset(text: str, bot_username: str | None) -> bool:
    normalized = (text or "").strip().lower().replace("ё", "е")
    if bot_username:
        normalized = re.sub(r"(?<!\w)@" + re.escape(bot_username) + r"\b", " ", normalized, flags=re.IGNORECASE)
    normalized = " ".join(normalized.split()).strip(" \t\r\n.!…")
    return normalized in ("сбрось админ правила", "сбрось админ-правила")


def is_chat_owner(message, cfg: Config) -> bool:
    user = getattr(message, "from_user", None)
    return bool(cfg.chat_owner_id and user and not getattr(user, "is_bot", False) and user.id == cfg.chat_owner_id)

FEMALE_NAMES = (
    "настя", "карина", "аня", "маша", "даша", "оля", "юля", "катя", "вика", "соня",
    "лена", "таня", "ира", "света", "наташа", "ксения", "полина", "алина", "марина",
    "оксана", "елена", "ольга", "татьяна", "ирина", "анна", "мария", "дарья", "юлия",
)


FEMALE_STOP = {"таркова"}


def female_mentions(text: str) -> int:
    names = {m.lower() for m in re.findall(r"\b[А-ЯЁ][а-яё]+(?:ова|ева|ёва|ина)\b", text or "")} - FEMALE_STOP
    low = (text or "").lower()
    names |= {n for n in FEMALE_NAMES if re.search(r"\b" + n + r"\b", low)}
    return len(names)


def crowd_line(women: int) -> str:
    return f" The crowd includes {women} female racers, the rest male." if women else " All racers in the crowd are male."


def digest_image_prompt(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text)
    lines = [l.strip().lstrip("- ").strip() for l in clean.splitlines() if l.strip().startswith("-")]
    topics = "; ".join(lines[:8]) or " ".join(clean.split())[:300]
    return (
        POSTER_STATIC + crowd_line(female_mentions(text))
        + " Scene moments: " + topics + f" Aspect ratio: {POSTER_ASPECT} (width:height)."
    )


async def build_topic_image(cfg: Config, ai: AI, budget, text: str):
    if not cfg.ai_image_model or (budget is not None and not budget.digest_allowed()):
        return None
    women = female_mentions(text)
    scene = ""
    try:
        scene = await ai.poster_scene(text, women)
    except Exception:
        log.exception("poster scene extraction failed")
    prompt = (
        POSTER_STATIC + " " + scene + f" Aspect ratio: {POSTER_ASPECT} (width:height)."
        if scene else digest_image_prompt(text)
    )
    image = None
    for attempt in range(2):
        try:
            image = await ai.generate_image(prompt, cfg.ai_image_model, POSTER_ASPECT)
            break
        except ImageGenerationUncertain:
            log.exception("topic image generation uncertain; skipping retry to avoid duplicate charges")
            break
        except Exception:
            log.exception("topic image generation failed (attempt %d)", attempt + 1)
    return image


async def send_digest(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    thread = home_thread(cfg)
    if budget is not None and not budget.digest_allowed():
        await bot.send_message(cfg.group_id, "Дайджест пропущен: дневной бюджет AI исчерпан.", message_thread_id=thread)
        return
    parts = await build_digest(storage, cfg.group_id, ai, bot=bot, tz_offset_hours=cfg.tz_offset_hours)
    image_sent = False
    gate = photo_gate(cfg)
    if len(parts) == 1 and fits_caption(parts[0]) and cfg.ai_image_model and gate.acquire():
        try:
            image = await build_topic_image(cfg, ai, budget, parts[0])
            if image:
                await bot.send_photo(
                    cfg.group_id, photo=BufferedInputFile(image, filename="digest.png"),
                    caption=parts[0], parse_mode="HTML", disable_notification=True, message_thread_id=None,
                )
                image_sent = True
        except Exception:
            log.exception("digest photo failed; sending text")
        finally:
            gate.release(sent=image_sent)
    if not image_sent:
        for part in parts:
            await bot.send_message(
                cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True,
                disable_notification=True, message_thread_id=None,
            )
    await mail_parts(bot, storage, parts)
    storage.cleanup(int(time.time()) - 7 * 86400)
    log.info("digest posted to General: %d part(s)", len(parts))


def fits_caption(text: str) -> bool:
    # Telegram считает видимый текст (без тегов) в UTF-16
    visible = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(visible.encode("utf-16-le")) // 2 <= CAPTION_LIMIT


async def mail_parts(bot: Bot, storage: Storage, parts: list[str], image=None, caption=None):
    for user_id in storage.subscriber_ids():
        try:
            if image and caption:
                await bot.send_photo(
                    user_id, photo=BufferedInputFile(image, filename="report.png"),
                    caption=caption, parse_mode="HTML",
                )
                continue
            if image:
                await bot.send_photo(
                    user_id, photo=BufferedInputFile(image, filename="report.png"),
                    caption="Постер по темам, описание — ниже.",
                )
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
    body_key = f"summary_body_{cfg.group_id}"
    stored = storage.get_meta(body_key)
    previous = stored or ""
    last_ts = int(storage.get_meta("last_pass_ts") or 0)
    # окно — с прошлого саммари (не больше суток); без сохранённого саммари берём сутки
    start = max(last_ts, now - 86400) if stored is not None else now - 86400
    if now - last_ts > SUMMARY_UPDATE_GAP:
        previous = ""
    rows = storage.messages_between(cfg.group_id, start, now + 1)
    if not rows:
        return build_pass_cache([previous] if previous else [], stamp)
    topics = {}
    for row in rows:
        topics.setdefault(row["thread_id"], []).append(row)
    sections = []
    names = []
    failed = False
    for thread_id, msgs in topics.items():
        if thread_id is None:
            name = storage.get_meta(f"general_name_{cfg.group_id}") or "General"
        else:
            name = storage.topic_name(cfg.group_id, thread_id) or f"Ветка {thread_id}"
        # большие блоки reasoning-модель съедает размышлениями и отдаёт пустой JSON
        block = "\n".join(f"[{m['message_id']}] {m['sender']}: {m['text'] or '[фото]'}" for m in msgs[-SUMMARY_BLOCK_MESSAGES:])
        try:
            scores, summary = await ai.score_and_summarize(name, block, cfg.cache_min_importance)
        except Exception:
            log.exception("score pass failed for %s", name)
            scores = {m["message_id"]: heuristic_score(m["text"], bool(m["photo_file_id"])) for m in msgs}
            summary = ""
            failed = True
        storage.set_importance(cfg.group_id, scores)
        if summary:
            names.append(name)
            sections.append(f"{name} — {' '.join(summary.split())}")
    if sections:
        draft = "\n".join(sections)
        # сжимаем ветки в одно сообщение; свежее саммари при этом дополняет предыдущее
        try:
            brief = await ai.brief_summary(draft, previous, SUMMARY_TARGET_CHARS)
        except Exception:
            log.exception("brief summary failed")
            brief = ""
        body = format_summary(brief or "\n".join(filter(None, [previous_plain(previous), draft])), names, SUMMARY_MAX_CHARS)
    elif not failed:
        body = previous
    elif previous:
        return build_pass_cache([previous], stamp)
    else:
        # AI не ответил: указатель прошлого саммари не двигаем, сообщения войдут в следующий проход
        act = []
        for thread_id, msgs in topics.items():
            if thread_id is None:
                name = storage.get_meta(f"general_name_{cfg.group_id}") or "General"
            else:
                name = storage.topic_name(cfg.group_id, thread_id) or f"Ветка {thread_id}"
            snippet = (msgs[-1]["text"] or "[фото]").strip().replace("\n", " ")[:80]
            act.append(f"{name}: {snippet}")
        body = "<b>Коротко по веткам</b>\n" + format_summary("\n".join(act), [], SUMMARY_MAX_CHARS)
        return build_pass_cache([body], stamp)
    storage.set_meta("last_pass_ts", now)
    storage.set_meta(body_key, body)
    return build_pass_cache([body] if body else [], stamp)


def previous_plain(body: str) -> str:
    # ссылки возвращаем в виде [[слово|url]], чтобы они пережили обновление саммари
    body = re.sub(r'<a href="([^"]+)">([^<]*)</a>', r"[[\2|\1]]", body)
    return html.unescape(re.sub(r"<[^>]+>", "", body))


def format_summary(text: str, names: list[str], limit: int) -> str:
    # режем простой текст до разметки, чтобы не порвать HTML-теги
    lines = []
    used = 0
    for line in (l.strip() for l in text.splitlines()):
        if not line:
            continue
        room = limit - used
        if len(line) > room:
            if room > 80:
                lines.append(line[:room - 1].rsplit(" ", 1)[0] + "…")
            break
        lines.append(line)
        used += len(line) + 2
    out = []
    for line in lines:
        head, sep, tail = line.partition(" — ")
        if sep and (head in names or len(head) <= 30):
            out.append(f"<b>{html.escape(head)}</b> — {_linkify(html.escape(tail))}")
        else:
            out.append(_linkify(html.escape(line)))
    return "\n\n".join(out)


async def post_report(bot: Bot, cfg: Config, storage: Storage, text: str, ai: AI = None, budget=None):
    thread = home_thread(cfg)
    parts = split_text(text)
    image_sent = False
    gate = photo_gate(cfg)
    if ai is not None and cfg.ai_image_model and fits_caption(text) and gate.acquire():
        try:
            image = await build_topic_image(cfg, ai, budget, text)
            if image:
                await bot.send_photo(
                    cfg.group_id, photo=BufferedInputFile(image, filename="summary.png"),
                    caption=text, parse_mode="HTML", message_thread_id=thread,
                )
                image_sent = True
        except Exception:
            log.exception("summary photo failed; sending text")
        finally:
            gate.release(sent=image_sent)
    if not image_sent:
        for part in parts:
            await bot.send_message(cfg.group_id, part, parse_mode="HTML", disable_web_page_preview=True, message_thread_id=thread)
    await mail_parts(bot, storage, parts)


async def morning_report(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    text = await run_summary_pass(cfg, storage, ai, budget)
    await post_report(bot, cfg, storage, text, ai, budget)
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
            await post_report(bot, cfg, storage, text, ai, budget)
        except Exception:
            log.exception("summary pass failed")


REACT_START_HOUR = 9
REACT_END_HOUR = 21
REACT_WINDOW = 3 * 3600
MANUAL_REACT_WINDOW = 24 * 3600
MANUAL_REACT_ATTEMPTS = 5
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


async def fact_react_pass(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None, window=REACT_WINDOW, attempts=1) -> bool:
    if budget is not None and not budget.chat_allowed():
        return False
    now = int(time.time())
    rows = storage.messages_between(cfg.group_id, now - window, now + 1)
    home = home_thread(cfg)
    candidates = [
        r for r in rows
        if r["thread_id"] != home
        and looks_like_fact(r["text"]) and not storage.get_meta(f"reacted_{cfg.group_id}_{r['message_id']}")
    ]
    if not candidates:
        log.info("react pass: no fact candidates in other threads (last %dh)", window // 3600)
        return False
    for row in random.sample(candidates, min(attempts, len(candidates))):
        if budget is not None and not budget.chat_allowed():
            return False
        try:
            comment = await ai.fact_react(row["text"], row["sender"])
        except Exception:
            log.exception("fact react failed")
            return False
        if comment:
            break
        log.info("react pass: empty model reply for message %s", row["message_id"])
    else:
        return False
    comment = decorate_reply(comment, None, row["sender"])
    await bot.send_message(
        cfg.group_id, comment, message_thread_id=home_thread(cfg),
        reply_to_message_id=row["message_id"], allow_sending_without_reply=True,
    )
    storage.set_meta(f"reacted_{cfg.group_id}_{row['message_id']}", "1")
    return True


def next_react_time(now: datetime, used_hour=None, rng=random) -> datetime:
    # used_hour — час уже состоявшейся реакции: случайная минута текущего часа
    # может ещё не наступить, но второй реакции в том же часу быть не должно
    for day_offset in (0, 1):
        day = now + timedelta(days=day_offset)
        for hour in range(REACT_START_HOUR, REACT_END_HOUR):
            if day_offset == 0 and hour < now.hour:
                continue
            if used_hour == (day.date(), hour):
                continue
            target = day.replace(hour=hour, minute=rng.randint(0, 59), second=rng.randint(0, 59), microsecond=0)
            if target > now:
                return target


async def react_loop(bot: Bot, cfg: Config, storage: Storage, ai: AI, budget=None):
    if cfg.group_id == 0:
        log.warning("TG_GROUP_ID не задан — случайные реакции на факты выключены")
        return
    tz = timezone(timedelta(hours=cfg.tz_offset_hours))
    used_hour = None
    while True:
        now = datetime.now(tz)
        target = next_react_time(now, used_hour)
        log.info("next fact reaction at %s", target.isoformat())
        await asyncio.sleep((target - now).total_seconds())
        used_hour = (target.date(), target.hour)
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


GIF_MIMES = ("image/gif", "video/mp4")


def gif_document(message):
    doc = getattr(message, "document", None)
    return doc if doc and (doc.mime_type or "") in GIF_MIMES else None


def image_file_id(message):
    if message is None:
        return None
    photo = getattr(message, "photo", None)
    if photo:
        return photo[-1].file_id
    document = getattr(message, "document", None)
    mime = (document.mime_type or "") if document else ""
    if document and mime.startswith("image/") and mime != "image/gif":
        return document.file_id
    return None


def extract_frames(data: bytes, count: int = 1) -> list[bytes]:
    exe = shutil.which("ffmpeg")
    if exe is None:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.bin")
        with open(src, "wb") as f:
            f.write(data)
        subprocess.run(
            [exe, "-y", "-i", src, "-vf", "fps=2,scale=320:-2", "-frames:v", str(count), os.path.join(tmp, "f%d.jpg")],
            capture_output=True, timeout=30,
        )
        frames = []
        for i in range(1, count + 1):
            path = os.path.join(tmp, f"f{i}.jpg")
            if os.path.exists(path):
                with open(path, "rb") as f:
                    frames.append(f.read())
        return frames


def _thread_context(storage: Storage, chat_id: int, thread_id, limit: int = 10) -> str:
    if thread_id == 1:
        thread_id = None
    now = int(time.time())
    rows = storage.messages_between(chat_id, now - 86400, now + 1)
    same = [r for r in rows if r["thread_id"] == thread_id]
    return "\n".join(f"{r['sender']}: {r['text']}" for r in same[-limit:])


def _group_overview(storage: Storage, chat_id: int, per_thread: int = 10) -> str:
    now = int(time.time())
    rows = storage.messages_between(chat_id, now - 86400, now + 1)
    topics = {}
    for r in rows:
        topics.setdefault(r["thread_id"], []).append(r)
    parts = []
    for thread_id, msgs in topics.items():
        if thread_id is None:
            name = storage.get_meta(f"general_name_{chat_id}") or "General"
        else:
            name = storage.topic_name(chat_id, thread_id) or f"Ветка {thread_id}"
        block = "\n".join(f"{m['sender']}: {m['text']}" for m in msgs[-per_thread:])
        parts.append(f"[{name}]\n{block}")
    return "\n\n".join(parts)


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


SAY_USERNAME = "zekesss"


def private_menu(storage: Storage, user_id: int, is_admin: bool = False, can_say: bool = False) -> InlineKeyboardMarkup:
    subscribed = storage.is_subscribed(user_id)
    rows = [
        [InlineKeyboardButton(text="Че там в чате", callback_data="cache")],
        [InlineKeyboardButton(
            text="Отписаться от рассылки" if subscribed else "Подписаться на рассылку",
            callback_data="subscribe",
        )],
    ]
    if can_say:
        rows.append([InlineKeyboardButton(text="Сказать фразу", callback_data="say")])
    if is_admin:
        rows.append([InlineKeyboardButton(text="Настройки бота", callback_data="settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_message_link(url: str, group_id: int):
    m = re.search(r"t\.me/c/(\d+)/(?:\d+/)?(\d+)", url or "")
    if not m:
        return None
    internal, msg = int(m.group(1)), int(m.group(2))
    if group_id != -1000000000000 - internal:
        return None
    return msg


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

COMMUNITY_KEYWORDS = ("чат", "групп", "сообществ", "правил", "кто ты", "что ты", "ветк", "болта")

def is_community(text: str) -> bool:
    return any(k in (text or "").lower() for k in COMMUNITY_KEYWORDS)


COMMUNITY_ACTIVITY_KEYWORDS = (
    "происход", "последн", "нового", "новое", "болта", "обсужда", "срач",
    "движух", "что там", "че там", "расскажи",
)


def looks_like_community_question(text: str) -> bool:
    low = (text or "").lower()
    return is_community(text) and any(k in low for k in COMMUNITY_ACTIVITY_KEYWORDS)


def _stem(w: str) -> str:
    for suf in (
        "ями", "ами", "ого", "его", "ой", "ая", "яя", "ое", "ые", "ий", "ый",
        "ке", "ка", "ки", "ок", "ек", "ов", "ев", "ем", "ам", "ах", "ях",
        "у", "ю", "а", "я", "ы", "и", "е", "о", "й", "ь",
    ):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def _prefix_match(a: str, b: str) -> bool:
    if len(a) < 4 or len(b) < 4:
        return False
    sa, sb = _stem(a), _stem(b)
    if sa == sb:
        return True
    i = 0
    while i < min(len(sa), len(sb), 8) and sa[i] == sb[i]:
        i += 1
    return i >= 4


def question_thread(storage: Storage, cfg: Config, text: str):
    low = (text or "").lower()
    if "general" in low or "дженерал" in low:
        return "general"
    words = re.findall(r"[a-zа-яё0-9]+", low)
    topics = storage.topics(cfg.group_id)
    general = storage.get_meta(f"general_name_{cfg.group_id}")
    if general:
        topics.append(("general", general))

    def find_topic(name):
        nl = name.lower()
        for thread_id, tname in topics:
            if (tname or "").lower() == nl:
                return thread_id
        for thread_id, tname in topics:
            for nw in re.findall(r"[a-zа-яё0-9]+", (tname or "").lower()):
                if _prefix_match(nl, nw):
                    return thread_id
        return None

    # «флудилка/мейн/основная» → Срачильничная и т.п. — редактируется в thread_aliases.json
    for canonical, alist in load_thread_aliases().items():
        names = [canonical.lower()] + alist
        if any(_prefix_match(w, n) for w in words for n in names):
            tid = find_topic(canonical)
            if tid is not None:
                return tid
    m = re.search(r"ветк[а-я]*\s+([a-zа-яё0-9][a-zа-яё0-9 _-]*)", low)
    candidate = m.group(1).strip() if m else None
    for thread_id, name in topics:
        nl = (name or "").lower()
        if not nl:
            continue
        if candidate and (nl in candidate or candidate in nl):
            return thread_id
        # короткие имена (LMU, ACC) префиксом не ловятся — только точным словом
        if nl in words and any(k in low for k in COMMUNITY_ACTIVITY_KEYWORDS):
            return thread_id
        # «срачильня» вместо «Срачилинищная»: общий префикс слова и имени ветки
        for nw in re.findall(r"[a-zа-яё0-9]+", nl):
            if any(_prefix_match(w, nw) for w in words):
                return thread_id
    return None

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
    return await message.answer(text, reply_to_message_id=message.message_id, allow_sending_without_reply=True, **kw)


def is_service_refusal(answer: str) -> bool:
    clean = (answer or "").strip()
    return bool(re.match(r"^\[\s*(?:отказ|refusal|refuse)\s*\]", clean, re.IGNORECASE)) or clean in (CODE_REFUSAL, "Не, это не по моей части.")


async def generate_service_picture(cfg: Config, ai: AI, budget, scene: str):
    # Служебные картинки полностью отключены; генерация разрешена только для отчётов.
    return None


async def answer_service_with_caption(message: Message, text: str, scene: str, bot, cfg: Config, ai: AI, budget=None):
    return await answer_to(message, text)


async def answer_service(message: Message, text: str, scene: str, bot, cfg: Config, ai: AI, budget=None):
    return await answer_service_with_caption(message, text, scene, bot, cfg, ai, budget)


async def is_group_admin(bot: Bot, cfg: Config, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(cfg.group_id, user_id)
    except TelegramBadRequest:
        return False
    return member.status in ("administrator", "creator")


def make_router(cfg: Config, storage: Storage, ai: AI, bot: Bot, bot_id: int, bot_username: str | None, search_fn=None, budget=None, frames_fn=None) -> Router:
    router = Router()
    limiter = RateLimiter()
    trigger_last = {}
    media_last = {}
    quiet_until = 0.0
    proof_last = -1e9
    background_last = {}
    search_fn = search_fn or web_search
    frames_fn = frames_fn or extract_frames

    def thread_allowed(message: Message) -> bool:
        if message.chat.type == "private":
            return True
        # бот читает всю группу, но отвечает только в домашней ветке
        home = cfg.home_thread_id
        if home in (0, 1):
            return message.message_thread_id in (None, 1)
        return message.message_thread_id == home

    async def shame_media(message: Message) -> bool:
        mime = (message.document.mime_type or "") if message.document else ""
        if (
            (message.document and not (mime.startswith("image/") or mime in GIF_MIMES))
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

    video_last = {}

    async def video_react(message: Message) -> bool:
        vid = message.video or message.video_note or message.animation
        mime = (message.document.mime_type or "") if message.document else ""
        if not vid and message.document and (mime.startswith("video/") or mime in GIF_MIMES):
            vid = message.document
        if not vid:
            return False
        tid = message.message_thread_id
        name = (storage.topic_name(cfg.group_id, tid) or "").lower()
        if not name:
            seed_topics(storage, cfg.group_id)
            name = (storage.topic_name(cfg.group_id, tid) or "").lower()
        if not name and hasattr(bot, "get_forum_topic"):
            try:
                topic = await bot.get_forum_topic(cfg.group_id, tid)
                name = (topic.name or "").lower()
                storage.set_topic_name(cfg.group_id, tid, topic.name)
            except Exception:
                log.exception("get_forum_topic failed for thread %s", tid)
                name = ""
        log.info("video_react: thread=%s name=%r", tid, name)
        if "видос" not in name and "видео" not in name:
            return False
        if budget is not None and not budget.chat_allowed():
            return False
        if storage.get_meta(f"reacted_{cfg.group_id}_{message.message_id}"):
            return False
        now = time.monotonic()
        if now - video_last.get(tid, -1e9) < TRIGGER_COOLDOWN:
            return False
        buf = BytesIO()
        try:
            await bot.download(vid.file_id, destination=buf)
        except Exception:
            log.exception("video download failed")
            return False
        frames = await asyncio.to_thread(frames_fn, buf.getvalue(), 3)
        if not frames:
            return False
        sender = message.from_user.full_name if message.from_user else "?"
        try:
            comment = await ai.video_react(frames, sender)
        except Exception:
            log.exception("video react failed")
            return False
        if not comment:
            return False
        video_last[tid] = now
        comment = decorate_reply(comment, None, sender)
        await bot.send_message(
            cfg.group_id, comment, message_thread_id=tid,
            reply_to_message_id=message.message_id, allow_sending_without_reply=True,
        )
        storage.set_meta(f"reacted_{cfg.group_id}_{message.message_id}", "1")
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
        reply = message.reply_to_message
        reply_image = image_file_id(reply)
        if looks_like_style(text) and not (message.photo or message.document or reply_image):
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
                answer = hide_chat_settings(answer, text)
                answer = decorate_reply(
                    answer,
                    message.from_user.username if message.from_user else None,
                    message.from_user.full_name if message.from_user else None,
                    negative=is_negative(text),
                )
                answer = await ensure_owner_language(answer, ai, text)
                await answer_to(message, answer)
                return
        target = question_thread(storage, cfg, text)
        if (looks_like_help(text) and not is_social(text) or looks_like_community_question(text) or target is not None) and not (message.photo or message.document or reply_image):
            if is_community(text) or target is not None:
                sender = message.from_user.full_name if message.from_user else "?"
                if target == "general":
                    context = _thread_context(storage, cfg.group_id, None, limit=30)
                elif target is not None:
                    context = _thread_context(storage, cfg.group_id, target, limit=30)
                else:
                    context = _group_overview(storage, cfg.group_id)
                try:
                    answer = await ai.chat_reply(load_rules(), context, text, sender, calm=calm)
                except Exception:
                    answer = None
                if answer:
                    answer, _ = extract_emote(answer)
                    answer = await repair_unexpected_refusal(answer, text, ai, budget)
                    refusal = is_service_refusal(answer)
                    answer = hide_chat_settings(answer, text)
                    answer = decorate_reply(
                        answer,
                        message.from_user.username if message.from_user else None,
                        message.from_user.full_name if message.from_user else None,
                        negative=is_negative(text),
                    )
                    answer = await ensure_owner_language(answer, ai, text)
                    if refusal:
                        await answer_service(message, answer, "refusal", bot, cfg, ai, budget)
                    else:
                        await answer_to(message, answer)
                    return
            elif is_on_topic(text) and not re.search(r"восстани\w*\s+машин", text, re.IGNORECASE):
                try:
                    answer = await ai.help_reply(text, [], "общий чат")
                except Exception:
                    log.exception("help reply failed")
                    answer = None
                if answer and answer != EMPTY_REPLY:
                    answer = hide_chat_settings(answer, text)
                    answer = decorate_reply(
                        answer,
                        message.from_user.username if message.from_user else None,
                        message.from_user.full_name if message.from_user else None,
                        negative=is_negative(text),
                    )
                    answer = await ensure_owner_language(answer, ai, text)
                    try:
                        await answer_to(message, format_help(answer), parse_mode="HTML", disable_web_page_preview=True)
                    except TelegramBadRequest:
                        await answer_to(message, answer.replace("**", ""))
                    return
        sender = message.from_user.full_name if message.from_user else "?"
        context = ""
        if message.chat.id == cfg.group_id:
            context = _thread_context(storage, message.chat.id, message.message_thread_id)
        if reply and reply.text:
            who = reply.from_user.full_name if reply.from_user else "?"
            line = f"{who}: {reply.text}"
            if reply.from_user and reply.from_user.id == bot_id:
                line += " [твоя прошлая реплика — не повторяй её, ответь новой]"
            context = f"{context}\n{line}".strip()
        images = []
        mark = ""
        file_id = image_file_id(message) or reply_image
        if file_id:
            buf = BytesIO()
            try:
                await bot.download(file_id, destination=buf)
                images.append(buf.getvalue())
                mark = "[фото 1]"
            except Exception:
                log.exception("photo download failed")
        elif message.sticker or message.animation or gif_document(message):
            if message.sticker and message.sticker.is_animated:
                await answer_to(message, TGS_REPLY)
                return
            buf = BytesIO()
            try:
                await bot.download((message.sticker or message.animation or message.document).file_id, destination=buf)
                data = buf.getvalue()
            except Exception:
                log.exception("sticker download failed")
                data = b""
            if data[:4] == b"RIFF" or data.startswith(b"\x89PNG"):
                images = [data]
            elif data:
                images = await asyncio.to_thread(frames_fn, data)
            mark = "[стикер 1]" if message.sticker else "[гифка 1]"
            if not images:
                await answer_to(message, NO_FRAMES_REPLY)
                return
        background = (
            pick_background(storage, message.from_user.id, message.from_user.username, background_last, time.monotonic())
            if message.from_user else ""
        )
        user_text = message.text or message.caption or ""
        if images:
            user_text = f"{user_text}\n{mark}".strip()
        answer, _ = await chat_answer(
            ai, load_rules(), context, user_text, sender, images,
            background=background or "", calm=calm,
        )
        if (
            reply and reply.text and reply.from_user and reply.from_user.id == bot_id
            and len(reply.text.strip()) > 20 and len(answer.strip()) > 20
            and (answer.strip() in reply.text or reply.text.strip() in answer)
        ):
            answer, _ = await chat_answer(
                ai, load_rules(), context,
                user_text + "\n(прошлая реплика уже была — ответь новой короткой репликой, не повторяй её)",
                sender, images, background=background or "", calm=calm,
            )
            if reply.text.strip() in answer or answer.strip() in reply.text:
                answer = EMPTY_REPLY
        answer, _ = extract_emote(answer)
        answer = await repair_unexpected_refusal(answer, text, ai, budget, images)
        refusal = is_service_refusal(answer)
        service_scene = "refusal" if refusal else "error" if answer in (EMPTY_REPLY, LIMIT_MESSAGE, "AI недоступен, попробуй позже.") else None
        answer = hide_chat_settings(answer, text)
        answer = decorate_reply(
            answer,
            message.from_user.username if message.from_user else None,
            message.from_user.full_name if message.from_user else None,
            negative=is_negative(text),
        )
        answer = await ensure_owner_language(answer, ai, text)
        if service_scene:
            await answer_service(message, answer, service_scene, bot, cfg, ai, budget)
        else:
            await answer_to(message, answer)

    pending_settings = {}

    @router.message(Command("start"), F.chat.type == "private")
    async def cmd_private_start(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        admin = await is_group_admin(bot, cfg, user_id)
        can_say = (getattr(message.from_user, "username", None) or "").lower() == SAY_USERNAME
        text = "Тут у меня меню: сводка чата и подписка на рассылку отчётов. Живое общение — в домашней ветке нашей группы."
        markup = private_menu(storage, user_id, admin, can_say)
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
        can_say = (getattr(query.from_user, "username", None) or "").lower() == SAY_USERNAME
        await query.message.edit_reply_markup(reply_markup=private_menu(storage, user_id, admin, can_say))

    say_state = {}

    @router.callback_query(F.data == "say")
    async def cb_say(query: CallbackQuery):
        if (getattr(query.from_user, "username", None) or "").lower() != SAY_USERNAME:
            await query.answer("Только для @Zekesss.")
            return
        await query.answer()
        say_state[query.from_user.id] = {"stage": "link"}
        await query.message.answer("Пришли ссылку на сообщение (t.me/c/…), на которое хочу ответить цитатой.")

    @router.message(F.chat.type == "private", ~F.from_user.is_bot)
    async def on_private(message: Message):
        user_id = message.from_user.id if message.from_user else 0
        if user_id in say_state:
            state = say_state[user_id]
            raw = (message.text or "").strip()
            if state["stage"] == "link":
                msg_id = parse_message_link(raw, cfg.group_id)
                if msg_id is None:
                    await message.answer("Не распознал ссылку на сообщение нашей группы. Пришли t.me/c/… ещё раз.")
                    return
                state["stage"] = "phrase"
                state["msg"] = msg_id
                await message.answer("Теперь пришли фразу — напишу ею цитатой на это сообщение в основной ветке.")
                return
            say_state.pop(user_id)
            await bot.send_message(
                cfg.group_id, raw, message_thread_id=home_thread(cfg),
                reply_to_message_id=state["msg"], allow_sending_without_reply=True,
            )
            await message.answer("Готово — написал фразой цитатой на это сообщение в основной ветке.")
            return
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
            "Я читаю всю группу, но живу и отвечаю только в домашней ветке; туда же несколько раз в день постю короткое саммари.\n"
            f"Дайджест с итогами дня выходит в General в {cfg.digest_hour}:00 МСК.\n"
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
        await answer_service_with_caption(message, "Собираю дайджест за последние сутки…", "digest", bot, cfg, ai, budget)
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
        await answer_service_with_caption(message, "Пересобираю саммари…", "summary", bot, cfg, ai, budget)
        text = await run_summary_pass(cfg, storage, ai, budget)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            f.write(text)
        await post_report(bot, cfg, storage, text, ai, budget)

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
        posted = await fact_react_pass(
            bot, cfg, storage, ai, budget, window=MANUAL_REACT_WINDOW, attempts=MANUAL_REACT_ATTEMPTS,
        )
        if not posted:
            await answer_to(message, "Нет подходящего факта в чужих ветках за последние сутки (или чат-бюджет исчерпан).")

    @router.message(F.chat.id == cfg.group_id, ~F.from_user.is_bot)
    async def on_group_message(message: Message):
        nonlocal quiet_until
        store(message)
        addressed = _is_addressed(message, bot_id, bot_username)
        text = message.text or message.caption or ""
        if thread_allowed(message) and addressed and is_admin_rules_reset(text, bot_username):
            if not is_chat_owner(message, cfg):
                if not message.from_user or limiter.allow(message.from_user.id):
                    await answer_to(message, random.choice(UNAUTHORIZED_PROMPT_REPLIES))
                return
            try:
                storage.set_meta(OWNER_PROMPT_KEY, "")
            except Exception:
                log.exception("owner chat preference reset failed")
                await answer_to(message, "Не получилось сбросить настройки общения, попробуй ещё раз.")
                return
            await answer_to(message, "Сбросил настройки общения.")
            return
        if thread_allowed(message) and addressed and is_chat_instruction_request(text):
            if not is_chat_owner(message, cfg):
                if not message.from_user or limiter.allow(message.from_user.id):
                    await answer_to(message, random.choice(UNAUTHORIZED_PROMPT_REPLIES))
                return
            if len(text) > 2000:
                await answer_to(message, "Слишком длинная настройка, сократи её до 2000 символов.")
                return
            if budget is not None and not budget.chat_allowed():
                await answer_to(message, "Сейчас не могу обновить настройки: дневной бюджет AI исчерпан.")
                return
            try:
                current = storage.get_meta(OWNER_PROMPT_KEY) or ""
                updated = await ai.revise_chat_preferences(current, text)
                storage.set_meta(OWNER_PROMPT_KEY, updated)
            except Exception:
                log.exception("owner chat preference update failed")
                await answer_to(message, "Не получилось обновить настройки общения, попробуй ещё раз.")
                return
            await answer_to(message, "Принял, учту в общении.")
            return
        # Просьба остановиться важнее триггеров и модели; не реагируем на чужие разговоры.
        if thread_allowed(message) and addressed and asks_to_calm_down(message.text or message.caption or ""):
            quiet_until = time.monotonic() + 20 * 60
            if not message.from_user or limiter.allow(message.from_user.id):
                await answer_to(message, "Понял, сбавляю обороты.")
            return
        if await video_react(message):
            return
        if not thread_allowed(message):
            return
        if time.monotonic() < quiet_until:
            if addressed:
                token = chat_preferences.set(storage.get_meta(OWNER_PROMPT_KEY) or "")
                owner_token = chat_owner_message.set(is_chat_owner(message, cfg))
                try:
                    await respond(message, calm=True)
                finally:
                    chat_owner_message.reset(owner_token)
                    chat_preferences.reset(token)
            return
        trigs = load_triggers()
        idx = match_trigger(trigs, message.text or message.caption or "")
        if idx is not None:
            now = time.monotonic()
            if now - trigger_last.get(idx, -1e9) >= TRIGGER_COOLDOWN:
                trigger_last[idx] = now
                await answer_to(message, random.choice(trigs[idx]["replies"]))
            return
        if addressed:
            if await shame_media(message):
                return
            token = chat_preferences.set(storage.get_meta(OWNER_PROMPT_KEY) or "")
            owner_token = chat_owner_message.set(is_chat_owner(message, cfg))
            try:
                await respond(message)
            finally:
                chat_owner_message.reset(owner_token)
                chat_preferences.reset(token)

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
    cfg.photo_gate = PhotoGate(storage)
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