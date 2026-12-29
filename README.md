# news-bot-with-AI

Телеграм-бот: собирает сообщения закрытой группы по веткам (topics) и раз в сутки в 18:00 МСК постит AI-дайджест в General. Понимает фото: покупки и достижения участников попадают в сводку. Интерактивный чат с AI — второй этап.

Стек: Python 3.10+, aiogram 3, SQLite, OpenAI-совместимый AI API (Qwen/DashScope основной, Gemini запасной).

## Как работает

1. Бот добавлен в группу (админ или выключен privacy mode) и сохраняет все текстовые сообщения в SQLite.
2. В 18:00 МСК берёт сообщения за последние 24 часа (18:00 → 17:59), группирует по веткам и отправляет переписку вместе с фото в AI (vision-модель).
3. Постит дайджест в General. `/digest` — запуск вручную (админы группы).

Историю до добавления бота Bot API не видит — первый полный дайджест появится через сутки после добавления. Фото участников передаются во внешний AI API для распознавания.

## Настройка

### 1. Бот
1. У @BotFather: `/newbot` → токен → `TG_BOT_TOKEN` в `.env`.
2. `/setprivacy` → **Disable** (или сделай бота админом группы — админы видят все сообщения независимо от privacy mode).
3. Добавь бота в группу, лучше админом с правом отправлять сообщения.
4. Отправь `/id` в группе → бот ответит `chat_id` (вида `-100…`) → `TG_GROUP_ID` в `.env`.

### 2. Ключ Qwen (DashScope / Alibaba Model Studio)
1. Зарегистрируй международный аккаунт Alibaba Cloud: https://account.alibabacloud.com (почта + телефон).
2. Открой Model Studio: https://bailian.console.alibabacloud.com, активируй сервис (бесплатно), регион — Singapore.
3. Раздел API Key → Create API Key → ключ в `AI_API_KEY` в `.env`.
4. Новым аккаунтам даётся бесплатная квота токенов на модель (обычно 1 млн токенов с ограниченным сроком) — для дайджеста хватает.
5. Значения в `.env` по умолчанию уже настроены на Qwen: `AI_BASE_URL=https://dashscope-intl.aliyuncs.com/compatible-mode/v1`, `AI_MODEL=qwen-vl-max` (понимает и текст, и фото; чисто текстовый вариант — `qwen-plus`).

Если регистрация из РФ упрётся в геоблок — запасной вариант Gemini:
1. https://aistudio.google.com → Get API key (может понадобиться VPN), есть бесплатный тариф.
2. В `.env`: `AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/`, `AI_MODEL=gemini-2.5-flash`.

### 3. Запуск
```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
:: заполни .env
python main.py
```

## Секреты

`.env` исключён из git. В публичном репозитории ключей нет: локально они живут в `.env`, в CI — в GitHub Secrets.

## Тесты

```bat
python -m unittest test_digest -v
```