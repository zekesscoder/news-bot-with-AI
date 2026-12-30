import asyncio
import html
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

MAX_TOPIC_CHARS = 24000
MAX_SUMMARY_CHARS = 3500
MAX_MESSAGE_CHARS = 3900
MAX_IMAGES_PER_TOPIC = 8
DAY_SECONDS = 86400


async def _topic_content(msgs, tz, bot):
    lines = []
    images = []
    for m in msgs:
        marker = ""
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
        lines.append(f"[{datetime.fromtimestamp(m['ts'], tz):%H:%M}] {m['sender']}: {text}{marker}")
    return "\n".join(lines), images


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

    async def section(thread_id, msgs):
        if thread_id is None:
            name = "General"
        else:
            name = storage.topic_name(group_id, thread_id) or f"Ветка {thread_id}"
        block, images = await _topic_content(msgs, tz, bot)
        if len(block) > MAX_TOPIC_CHARS:
            block = block[-MAX_TOPIC_CHARS:]
        try:
            summary = await ai.summarize(name, block, images)
        except Exception as exc:
            summary = f"(AI недоступен: {exc})"
        if len(summary) > MAX_SUMMARY_CHARS:
            summary = summary[:MAX_SUMMARY_CHARS] + "…"
        return f"<b>{html.escape(name)}</b>\n{html.escape(summary)}"

    sections = await asyncio.gather(*(section(t, m) for t, m in topics.items()))

    header = f"<b>Дайджест за сутки</b> ({stamp})"
    parts = []
    current = header
    for section in sections:
        if len(current) + len(section) + 2 > MAX_MESSAGE_CHARS:
            parts.append(current)
            current = ""
        current = f"{current}\n\n{section}" if current else section
    if current:
        parts.append(current)
    return parts