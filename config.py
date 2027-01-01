import os
from dataclasses import dataclass

from dotenv import load_dotenv
#123

@dataclass
class Config:
    tg_token: str
    group_id: int
    ai_api_key: str
    ai_base_url: str
    ai_model: str
    digest_hour: int
    tz_offset_hours: int
    ai_daily_cap: int = 999999
    ai_digest_reserve: int = 99999
    morning_hour: int = 9
    home_thread_id: int = 0
    summary_hours: str = "9,14,18"
    cache_min_importance: int = 8
    ai_vision_fallback: str = "google/gemma-4-31b-it:free"
    ai_image_model: str = "openai/gpt-5.4-image-2"
    ai_service_image_model: str = ""
    chat_owner_id: int = 0


def load_config() -> Config:
    # .env — источник правды: переменные окружения процесса не должны перебивать файл
    load_dotenv(override=True)
    token = os.getenv("TG_BOT_TOKEN", "")
    if not token:
        raise SystemExit("Заполни TG_BOT_TOKEN в .env (шаблон: .env.example)")
    return Config(
        tg_token=token,
        group_id=int(os.getenv("TG_GROUP_ID", "0") or "0"),
        ai_api_key=os.getenv("AI_API_KEY", ""),
        ai_base_url=os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1"),
        ai_model=os.getenv("AI_MODEL", "google/gemma-4-31b-it:free"),
        digest_hour=int(os.getenv("DIGEST_HOUR", "21")),
        tz_offset_hours=int(os.getenv("TZ_OFFSET_HOURS", "3")),
        ai_daily_cap=int(os.getenv("AI_DAILY_CAP", "999999")),
        ai_digest_reserve=int(os.getenv("AI_DIGEST_RESERVE", "99999")),
        morning_hour=int(os.getenv("MORNING_HOUR", "9")),
        home_thread_id=int(os.getenv("HOME_THREAD_ID", "0")),
        summary_hours=os.getenv("SUMMARY_HOURS", "9,14,18"),
        cache_min_importance=int(os.getenv("CACHE_MIN_IMPORTANCE", "8")),
        ai_vision_fallback=os.getenv("AI_VISION_FALLBACK", "google/gemma-4-31b-it:free"),
        ai_image_model=os.getenv("AI_IMAGE_MODEL", "openai/gpt-5.4-image-2"),
        ai_service_image_model=os.getenv("AI_SERVICE_IMAGE_MODEL", ""),
        chat_owner_id=int(os.getenv("CHAT_OWNER_ID", "0") or "0"),
    )


def set_env_value(key: str, value: str, path: str = ".env"):
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    prefix = key + "="
    for i, line in enumerate(lines):
        if line.startswith(prefix):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def load_rules(path: str = "rules.md") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""