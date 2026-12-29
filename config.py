import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    tg_token: str
    group_id: int
    ai_api_key: str
    ai_base_url: str
    ai_model: str
    digest_hour: int
    tz_offset_hours: int


def load_config() -> Config:
    load_dotenv()
    token = os.getenv("TG_BOT_TOKEN", "")
    if not token:
        raise SystemExit("Заполни TG_BOT_TOKEN в .env (шаблон: .env.example)")
    return Config(
        tg_token=token,
        group_id=int(os.getenv("TG_GROUP_ID", "0") or "0"),
        ai_api_key=os.getenv("AI_API_KEY", ""),
        ai_base_url=os.getenv("AI_BASE_URL", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        ai_model=os.getenv("AI_MODEL", "qwen-vl-max"),
        digest_hour=int(os.getenv("DIGEST_HOUR", "18")),
        tz_offset_hours=int(os.getenv("TZ_OFFSET_HOURS", "3")),
    )


def load_rules(path: str = "rules.md") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""