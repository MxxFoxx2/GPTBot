# GPTBot

Приватный личный репозиторий Telegram-бота на `aiogram 3`.

Бот отвечает на текстовые запросы и фотографии через AI-провайдеров, ведет историю диалога в SQLite, поддерживает веб-поиск, реферальные бонусы, промокоды, подписку GPT5.4 через Telegram Stars и админ-панель.

## Возможности

- Режим GPT5.0: дневной лимит бесплатных запросов.
- Режим GPT5.4: подписка без дневного лимита на оплаченный срок.
- Ответы на текстовые сообщения и анализ фото с подписью.
- Контекст диалога с хранением истории в SQLite.
- Smart web search для актуальных запросов.
- Реферальная система с бонусами после первого успешного запроса приглашенного пользователя.
- Промокоды на дополнительные запросы.
- Оплата тарифов через Telegram Stars.
- Админ-команды: статистика, карточка пользователя, бан, выдача Lux, бонусы, промокоды и рассылка.

## Требования

- Python 3.11+.
- Telegram Bot API token от [@BotFather](https://t.me/BotFather).
- Ключ хотя бы одного AI-провайдера:
  - `GEMINI_API_KEY` для Gemini;
  - `NVIDIA_NIM_API_KEY` для NVIDIA NIM, если GPT5.4 работает через NIM.
- Опционально: ключи поисковых API для веб-поиска (`TAVILY_API_KEY` или `BRAVE_SEARCH_API_KEY`).

## Установка

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Настройка

Создайте файл `.env` в корне проекта:

```env
BOT_TOKEN=123456:telegram_bot_token
BOT_USERNAME=your_bot_username
SUPPORT_USERNAME=@support

GEMINI_API_KEY=your_gemini_key
MODEL_FREE=gemini-3.1-flash-lite
MODEL_LUX=gemini-3.5-flash

AI_PROVIDER_LUX=nim
AI_PROVIDER_LUX_FALLBACK=gemini
NVIDIA_NIM_API_KEY=your_nim_key
NVIDIA_NIM_MODEL_LUX=deepseek-ai/deepseek-v4-pro

ADMIN_IDS=6022052073,5033483887
DB_PATH=lux_gpt_bot.sqlite3
TIMEZONE=Europe/Moscow

WEB_SEARCH_ENABLED=1
WEB_SEARCH_MODE=smart
TAVILY_API_KEY=
BRAVE_SEARCH_API_KEY=
```

Минимально для запуска нужны `BOT_TOKEN` и `GEMINI_API_KEY`. Для Lux-режима через NVIDIA NIM также нужен `NVIDIA_NIM_API_KEY`.

## Основные переменные окружения

| Переменная | Назначение | Значение по умолчанию |
| --- | --- | --- |
| `BOT_TOKEN` | Токен Telegram-бота | пусто |
| `BOT_USERNAME` | Username бота для реферальных ссылок | `chatgpt54bot_bot` |
| `SUPPORT_USERNAME` | Контакт поддержки | `@support` |
| `DB_PATH` | Путь к SQLite-базе | `lux_gpt_bot.sqlite3` |
| `TIMEZONE` | Часовой пояс лимитов и дат | `Europe/Moscow` |
| `ADMIN_IDS` | ID администраторов через запятую | задано в `config.py` |
| `BASE_DAILY_LIMIT` | Базовый дневной лимит GPT5.0 | `25` |
| `REFERRAL_DAILY_BONUS` | Дневной бонус за реферала | `2` |
| `HISTORY_LIMIT` | Сколько сообщений истории хранить для пользователя | `12` |
| `MAX_USER_MESSAGE_LEN` | Лимит длины текстового запроса | `6000` |
| `MAX_PHOTO_PROMPT_LEN` | Лимит подписи к фото | `1500` |
| `FREE_USER_COOLDOWN_SEC` | Антиспам-пауза для free-пользователей | `20` |
| `LUX_USER_COOLDOWN_SEC` | Антиспам-пауза для Lux-пользователей | `20` |
| `POLLING_TASKS_CONCURRENCY_LIMIT` | Параллелизм polling-задач aiogram | `25` |

## AI-провайдеры

Бесплатный режим всегда использует Gemini:

```env
GEMINI_API_KEY=...
MODEL_FREE=gemini-3.1-flash-lite
```

Lux-режим можно направить в NVIDIA NIM или Gemini:

```env
AI_PROVIDER_LUX=nim
NVIDIA_NIM_API_KEY=...
NVIDIA_NIM_BASE_URL=https://integrate.api.nvidia.com/v1/chat/completions
NVIDIA_NIM_MODEL_LUX=deepseek-ai/deepseek-v4-pro
AI_PROVIDER_LUX_FALLBACK=gemini
```

Если NIM недоступен, код может использовать fallback-провайдера, заданный в `AI_PROVIDER_LUX_FALLBACK`.

## Веб-поиск

Веб-поиск включен по умолчанию:

```env
WEB_SEARCH_ENABLED=1
WEB_SEARCH_MODE=smart
WEB_SEARCH_MAX_RESULTS=3
WEB_SEARCH_TIMEOUT_SEC=8
```

Поддерживаются Tavily, Brave Search и чтение страниц через Jina Reader:

```env
TAVILY_API_KEY=
BRAVE_SEARCH_API_KEY=
JINA_READER_ENABLED=1
JINA_READER_URL=https://r.jina.ai/
```

Если ключи поисковых API не заданы, бот продолжит работать, но качество актуальных ответов будет зависеть от доступных источников и режима поиска.

## Запуск

```powershell
python bot.py
```

При старте бот:

1. Загружает `.env`.
2. Проверяет `BOT_TOKEN`.
3. Инициализирует SQLite-таблицы.
4. Настраивает AI-зависимости.
5. Запускает long polling.

## Команды пользователя

| Команда | Что делает |
| --- | --- |
| `/start` | Регистрация пользователя, обработка реферального параметра и главное меню |
| `/menu` | Главное меню |
| `/profile` | Профиль, лимиты, подписка и бонусы |
| `/buy` | Список Lux-тарифов и оплата через Telegram Stars |
| `/support` или `/paysupport` | Контакт поддержки |
| `/promo CODE` | Активация промокода |
| `/reset`, `/clear`, `/resetcontext` | Сброс контекста диалога |

Обычный текст отправляется в AI. Фото можно отправлять с подписью или без нее.

## Админ-команды

Доступны только пользователям из `ADMIN_IDS`.

| Команда | Что делает |
| --- | --- |
| `/admin` | Админ-панель |
| `/stats` | Статистика пользователей, подписок и платежей |
| `/user ID` или `/user @username` | Карточка пользователя |
| `/ban ID` | Забанить пользователя |
| `/unban ID` | Разбанить пользователя |
| `/givelux ID DAYS` | Выдать GPT5.4 на указанное число дней |
| `/addbonus ID COUNT` | Добавить бонусные запросы |
| `/addpromo CODE BONUS` | Создать промокод |
| `/addpromo CODE BONUS LIMIT` | Создать промокод с лимитом использований |
| `/broadcast TEXT` | Разослать сообщение всем незабаненным пользователям |

## Тарифы

Тарифы настраиваются в `PLANS` внутри `config.py`:

| Ключ | Срок | Stars |
| --- | --- | --- |
| `3d` | 3 дня | 35 |
| `7d` | 7 дней | 70 |
| `14d` | 14 дней | 135 |
| `30d` | 30 дней | 250 |

После успешной оплаты бот сохраняет платеж в таблицу `payments` и продлевает подписку пользователя.

## База данных

SQLite создается автоматически по пути `DB_PATH`. Используются таблицы:

- `users` - пользователи, лимиты, подписки, рефералы и бан.
- `chat_history` - история сообщений.
- `ai_rate_limits` - антиспам/кулдаун AI-запросов.
- `payments` - платежи Telegram Stars.
- `promo_codes` - промокоды.
- `promo_uses` - факты активации промокодов пользователями.

Файлы `*.sqlite3` и `*.db` игнорируются Git.

## Проверка

Запуск smoke-тестов:

```powershell
python -m unittest smoke_tests.py
```

Тесты покрывают реферальную механику, промокоды, бан, историю, web search и обработку ответов провайдеров.

## Структура проекта

| Файл | Назначение |
| --- | --- |
| `bot.py` | Основной aiogram-бот, команды, callbacks, платежи, SQLite |
| `ai_clients.py` | Gemini/NVIDIA NIM клиенты, сбор контекста и AI-запросы |
| `web_search.py` | Планирование, выполнение и валидация web search |
| `search_http.py` | HTTP-обертки для поисковых запросов |
| `config.py` | Переменные окружения, тарифы и лимиты |
| `formatting.py` | Безопасное форматирование HTML и разбиение длинных сообщений |
| `prompts.py` | Системные промпты и ответы на вопросы об идентичности |
| `utils.py` | Даты, timezone, проверка админов и подписок |
| `smoke_tests.py` | Smoke-тесты проекта |

## Заметки для приватного запуска

- Не коммитьте `.env`, ключи API и SQLite-базу.
- Проверяйте `ADMIN_IDS` перед запуском в продакшене.
- Для продакшена запускайте бота под отдельным пользователем/сервисом и настройте рестарт процесса.
- Если включаете web search, учитывайте лимиты и стоимость внешних API.
