import asyncio
import html
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

from ai import LIMIT_MESSAGE
#123
MAX_TOPIC_CHARS = 24000
MAX_SUMMARY_CHARS = 3500
MAX_MESSAGE_CHARS = 3900
MAX_IMAGES_PER_TOPIC = 8
DAY_SECONDS = 86400
_TME_LINK = r"https://t\.me/c/\d+(?:/\d+)*"


def _linkify(text: str) -> str:
    text = re.sub(r"\[\[([^\]|]+)\|(" + _TME_LINK + r")\]\]", r'<a href="\2">\1</a>', text)
    text = re.sub(r"ссылка:\s*(" + _TME_LINK + r")", r'<a href="\1">пост</a>', text)
    text = re.sub(r'(?<!href=")(' + _TME_LINK + r")", r'<a href="\1">пост</a>', text)
    return text


def _message_link(group_id, thread_id, message_id):
    internal = str(group_id).replace("-100", "", 1)
    if thread_id is None:
        return f"https://t.me/c/{internal}/{message_id}"
    return f"https://t.me/c/{internal}/{thread_id}/{message_id}"


async def _topic_content(msgs, tz, bot, group_id, replies=None):
    lines = []
    images = []
    for m in msgs:
        marker = ""
        if replies:
            marker += f" [ответов: {replies.get(m['message_id'], 0)}]"
        if m["photo_file_id"]:
            if bot is not None and len(images) < MAX_IMAGES_PER_TOPIC:
                try:
                    buf = BytesIO()
                    await bot.download(m["photo_file_id"], destination=buf)
                    images.append(buf.getvalue())
                    marker = f" [фото {len(images)}]"
                except Exception:
                    marker = " [фото не загрузилось]"
            else:
                marker = " [фото]"
        text = m["text"] or ""
        link = _message_link(group_id, m["thread_id"], m["message_id"])
        lines.append(
            f"[{datetime.fromtimestamp(m['ts'], tz):%H:%M}] {m['sender']}: {text}{marker} ссылка: {link}"
        )
    return "\n".join(lines), images


def format_help(text: str) -> str:
    lines = []
    for ln in html.escape(text).split("\n"):
        s = ln.strip()
        if "|" in s and "-" in s and re.fullmatch(r"[\s|:\-]+", s):
            continue
        s = re.sub(r"^#{1,6}\s*", "", s)
        if s.startswith("|"):
            s = s.strip("|")
            s = re.sub(r"\s*\|\s*", " — ", s)
        lines.append(s)
    t = "\n".join(lines)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"https?://[^\s<]+", lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', t)
    return t


def _tidy_bullets(text: str) -> str:
    lines = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s in ("*", "•", "-"):
            continue
        lines.append(re.sub(r"^[*•]\s*", "- ", s))
    return "\n".join(lines)


def split_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


def _fit_one_message(header, sections, limit=MAX_MESSAGE_CHARS):
    # умещаем дайджест в одно сообщение: срезаем последние строки самых длинных секций
    secs = [s.split("\n") for s in sections]

    def size():
        return len(header) + sum(len("\n".join(s)) + 2 for s in secs)

    while secs and size() > limit:
        idx = max(range(len(secs)), key=lambda i: len("\n".join(secs[i])))
        if len(secs[idx]) <= 1:
            secs.pop(idx)
        else:
            secs[idx].pop()
    body = "\n\n".join("\n".join(s) for s in secs)
    return [f"{header}\n\n{body}" if body else header]


CACHE_KEYWORDS = (
    "куп", "заказ", "прода", "оплат", "руль", "заезд", "гонк", "встреч",
    "сбор", "правил", "анонс", "стрим", "эфир", "новост",
)


def heuristic_score(text: str, has_photo: bool) -> int:
    low = (text or "").lower()
    if any(k in low for k in ("правил", "анонс", "объяв", "продам", "продаю", "новост", "релиз", "обновлен")):
        return 9
    if has_photo or any(k in low for k in ("куп", "заказ", "заезд", "гонк", "встреч", "сбор", "стрим", "эфир")):
        return 7
    if "?" in (text or "") or len(text or "") >= 120:
        return 5
    return 1


def _important(m) -> bool:
    return heuristic_score(m["text"], bool(m["photo_file_id"])) >= 5


def build_pass_cache(sections: list[str], stamp: str) -> str:
    if not sections:
        return f"<b>Че там в чате</b> (саммари нейронки, {stamp})\n\nВажного ничего не случилось."
    return f"<b>Че там в чате</b> (саммари нейронки, {stamp})\n\n" + "\n\n".join(sections)


def build_cache(storage, group_id, tz_offset_hours=3, now_ts=None) -> str:
    tz = timezone(timedelta(hours=tz_offset_hours))
    end = int(now_ts if now_ts is not None else time.time())
    start = end - DAY_SECONDS
    rows = storage.messages_between(group_id, start, end)
    stamp = f"{datetime.fromtimestamp(end, tz):%d.%m %H:%M}"
    if not rows:
        return f"<b>Че там в чате</b> (сводка без AI, {stamp})\n\nЗа сутки сообщений не было."
    topics = {}
    for row in rows:
        topics.setdefault(row["thread_id"], []).append(row)
    lines = [f"<b>Че там в чате</b> (сводка без AI, собрана {stamp}; только важное)", ""]
    for thread_id, msgs in topics.items():
        name = "General" if thread_id is None else (storage.topic_name(group_id, thread_id) or f"Ветка {thread_id}")
        counts = {}
        for m in msgs:
            counts[m["sender"]] = counts.get(m["sender"], 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:3]
        authors = ", ".join(f"{html.escape(n)} ({c})" for n, c in top)
        important = [m for m in msgs if _important(m)]
        lines.append(f"<b>{html.escape(name)}</b>: {len(msgs)} сообщений, важных {len(important)}. Активнее всех: {authors}.")
        for m in important[-3:]:
            # якорь должен быть однострочным: split_text режет по строкам и не должен рвать тег
            text = html.escape(" ".join((m["text"] or "[фото]").split())[:150])
            link = _message_link(group_id, m["thread_id"], m["message_id"])
            lines.append(f"  [{datetime.fromtimestamp(m['ts'], tz):%H:%M}] {html.escape(m['sender'])}: <a href=\"{link}\">{text}</a>")
        lines.append("")
    return "\n".join(lines)


async def build_digest(storage, group_id, ai, bot=None, now_ts=None, tz_offset_hours=3):
    tz = timezone(timedelta(hours=tz_offset_hours))
    end = int(now_ts if now_ts is not None else time.time())
    start = end - DAY_SECONDS
    rows = storage.messages_between(group_id, start, end)
    stamp = (
        f"{datetime.fromtimestamp(start, tz):%d.%m %H:%M} — "
        f"{datetime.fromtimestamp(end, tz):%d.%m %H:%M}"
    )
    if not rows:
        return [f"<b>Дайджест за сутки</b> ({stamp})\n\nСообщений не было."]

    topics = {}
    for row in rows:
        topics.setdefault(row["thread_id"], []).append(row)

    replies = {}
    for row in rows:
        if row.get("reply_to_id"):
            replies[row["reply_to_id"]] = replies.get(row["reply_to_id"], 0) + 1

    async def section(thread_id, msgs):
        if thread_id is None:
            name = storage.get_meta(f"general_name_{group_id}") or "General"
        else:
            name = storage.topic_name(group_id, thread_id) or f"Ветка {thread_id}"
        block, images = await _topic_content(msgs, tz, bot, group_id, replies)
        if len(block) > MAX_TOPIC_CHARS:
            block = block[-MAX_TOPIC_CHARS:]
        summary = None
        if images:
            try:
                summary = await ai.vision_summarize(name, block, images)
            except Exception as exc:
                if "per-day" in str(exc):
                    summary = "(AI недоступен: дневной лимит провайдера)"
        if summary is None:
            try:
                summary = await ai.summarize(name, block)
            except Exception as exc:
                if "per-day" in str(exc):
                    summary = "(AI недоступен: дневной лимит провайдера)"
                else:
                    summary = f"(AI недоступен: {str(exc)[:120]})"
        summary = (summary or "").strip()
        if not summary or summary == "(пустой ответ модели)":
            summary = "Тихо, без заметных событий."
        if len(summary) > MAX_SUMMARY_CHARS:
            summary = summary[:MAX_SUMMARY_CHARS] + "…"
        return f"<b>{html.escape(name)}</b>\n{_linkify(html.escape(_tidy_bullets(summary)))}"

    sections = await asyncio.gather(*(section(t, m) for t, m in topics.items()))
    if all("(AI недоступен" in s for s in sections):
        if all("дневной лимит" in s for s in sections):
            note = LIMIT_MESSAGE
        else:
            note = "AI недоступен — саммари не собрались (сбой провайдера). Попробуй /digest позже."
        return [f"<b>Дайджест за сутки</b> ({stamp})\n\n{note}"]

    header = f"<b>Дайджест за сутки</b> ({stamp})"
    return _fit_one_message(header, sections)