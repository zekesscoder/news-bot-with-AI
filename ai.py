import base64

from openai import AsyncOpenAI

SYSTEM_PROMPT = (
    "Ты редактор дайджеста телеграм-группы. По переписке ветки сделай краткую сводку на русском: "
    "основные темы, важные решения, ссылки и договорённости. Пиши по пунктам, без воды и приветствий. "
    "Фотографии помечены в тексте как [фото N] и приложены в том же порядке — учитывай, что на них. "
    "Если участник делится покупкой или достижением (например, показывает новый руль или видеокарту), "
    "отметь это доброжелательно, с именем автора. "
    "Если обсуждение пустое или бессодержательное, так и скажи одной строкой."
)


def _image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


class AI:
    def __init__(self, api_key: str, base_url: str, model: str):
        self.model = model
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url) if api_key else None

    async def summarize(self, topic_name: str, messages_block: str, images=()) -> str:
        if self.client is None:
            return "(AI не настроен: заполни AI_API_KEY в .env)"
        text = f"Ветка: {topic_name}\n\nПереписка:\n{messages_block}"
        if images:
            content = [{"type": "text", "text": text}]
            for img in images:
                b64 = base64.b64encode(img).decode()
                content.append(
                    {"type": "image_url", "image_url": {"url": f"data:{_image_mime(img)};base64,{b64}"}}
                )
        else:
            content = text
        resp = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
            temperature=0.3,
        )
        return (resp.choices[0].message.content or "").strip()