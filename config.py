import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def parse_admin_ids(value: str) -> set[int]:
    ids: set[int] = set()
    for item in value.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.add(int(item))
        except ValueError:
            pass
    return ids


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
BOT_USERNAME = os.getenv("BOT_USERNAME", "chatgpt54bot_bot")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@support")

DB_PATH = os.getenv("DB_PATH", "lux_gpt_bot.sqlite3")
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
ADMIN_IDS = parse_admin_ids(os.getenv("ADMIN_IDS", "6022052073,5033483887"))

AI_PROVIDER_FREE = "gemini"
AI_PROVIDER = os.getenv("AI_PROVIDER", "").strip().lower()
AI_PROVIDER_LUX = os.getenv("AI_PROVIDER_LUX", AI_PROVIDER or "nim").strip().lower()
AI_PROVIDER_LUX_FALLBACK = os.getenv("AI_PROVIDER_LUX_FALLBACK", "gemini").strip().lower()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
MODEL_FREE = os.getenv("MODEL_FREE", "gemini-3.1-flash-lite")
MODEL_LUX = os.getenv("MODEL_LUX", "gemini-3.5-flash")

NVIDIA_NIM_API_KEY = os.getenv("NVIDIA_NIM_API_KEY", "")
NVIDIA_NIM_BASE_URL = os.getenv("NVIDIA_NIM_BASE_URL", "https://integrate.api.nvidia.com/v1/chat/completions")
NVIDIA_NIM_MODEL_LUX = os.getenv("NVIDIA_NIM_MODEL_LUX", "deepseek-ai/deepseek-v4-pro")

WEB_SEARCH_ENABLED = os.getenv("WEB_SEARCH_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
WEB_SEARCH_MODE = os.getenv("WEB_SEARCH_MODE", "smart").strip().lower()
WEB_SEARCH_MAX_RESULTS = max(1, min(8, env_int("WEB_SEARCH_MAX_RESULTS", 3)))
WEB_SEARCH_RECOMMENDATION_RESULTS = max(WEB_SEARCH_MAX_RESULTS, min(25, env_int("WEB_SEARCH_RECOMMENDATION_RESULTS", 20)))
WEB_SEARCH_RECOMMENDATION_EXTRA_QUERIES = min(2, env_int("WEB_SEARCH_RECOMMENDATION_EXTRA_QUERIES", 2))
WEB_SEARCH_TIMEOUT_SEC = max(2.0, env_float("WEB_SEARCH_TIMEOUT_SEC", 8.0))
FACT_LOCK_REQUIRE_ALLOWED_ENTITY = env_bool("FACT_LOCK_REQUIRE_ALLOWED_ENTITY", True)
FACT_LOCK_REMOVE_META_REASONING = env_bool("FACT_LOCK_REMOVE_META_REASONING", True)
JINA_READER_ENABLED = env_bool("JINA_READER_ENABLED", True)
JINA_READER_URL = os.getenv("JINA_READER_URL", "https://r.jina.ai/").strip()
JINA_READER_MAX_CHARS = max(1000, env_int("JINA_READER_MAX_CHARS", 6000))
JINA_FREE_READ_RESULTS = max(0, min(2, env_int("JINA_FREE_READ_RESULTS", 2)))
JINA_LUX_READ_RESULTS = max(0, min(5, env_int("JINA_LUX_READ_RESULTS", 5)))
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
TAVILY_SEARCH_URL = os.getenv("TAVILY_SEARCH_URL", "https://api.tavily.com/search")
TAVILY_SEARCH_DEPTH = os.getenv("TAVILY_SEARCH_DEPTH", "basic").strip().lower()
TAVILY_RECOMMENDATION_SEARCH_DEPTH = os.getenv("TAVILY_RECOMMENDATION_SEARCH_DEPTH", "advanced").strip().lower()
TAVILY_ADVANCED_CHUNKS_PER_SOURCE = max(1, min(3, env_int("TAVILY_ADVANCED_CHUNKS_PER_SOURCE", 1)))
TAVILY_INCLUDE_ANSWER = env_bool("TAVILY_INCLUDE_ANSWER", False)
TAVILY_INCLUDE_RAW_CONTENT = os.getenv("TAVILY_INCLUDE_RAW_CONTENT", "0").strip().lower()
BRAVE_SEARCH_API_KEY = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
BRAVE_SEARCH_URL = os.getenv("BRAVE_SEARCH_URL", "https://api.search.brave.com/res/v1/web/search")

BASE_DAILY_LIMIT = env_int("BASE_DAILY_LIMIT", 25)
REFERRAL_DAILY_BONUS = env_int("REFERRAL_DAILY_BONUS", 2)
REFERRAL_STARS_PERCENT = env_int("REFERRAL_STARS_PERCENT", 10)
HISTORY_LIMIT = env_int("HISTORY_LIMIT", 12)
HISTORY_CONTEXT_RECENT_MESSAGES = env_int("HISTORY_CONTEXT_RECENT_MESSAGES", 4)
HISTORY_CONTEXT_RELEVANT_MESSAGES = env_int("HISTORY_CONTEXT_RELEVANT_MESSAGES", 4)
HISTORY_CONTEXT_MAX_CHARS = env_int("HISTORY_CONTEXT_MAX_CHARS", 4000)
MAX_USER_MESSAGE_LEN = env_int("MAX_USER_MESSAGE_LEN", 6000)
MAX_PHOTO_PROMPT_LEN = env_int("MAX_PHOTO_PROMPT_LEN", 1500)
BROADCAST_DELAY_SEC = env_float("BROADCAST_DELAY_SEC", 0.05)
POLLING_TASKS_CONCURRENCY_LIMIT = max(1, env_int("POLLING_TASKS_CONCURRENCY_LIMIT", 25))

TIKTOK_PROMO_CODE = os.getenv("TIKTOK_PROMO_CODE", "TIKTOK10").strip().upper()
TIKTOK_PROMO_BONUS_REQUESTS = env_int("TIKTOK_PROMO_BONUS_REQUESTS", 10)
TIKTOK_PROMO_MAX_USES = env_int("TIKTOK_PROMO_MAX_USES", 0)

FREE_USER_COOLDOWN_SEC = env_int("FREE_USER_COOLDOWN_SEC", 20)
LUX_USER_COOLDOWN_SEC = env_int("LUX_USER_COOLDOWN_SEC", 20)
FREE_AI_MIN_INTERVAL_SEC = env_float("FREE_AI_MIN_INTERVAL_SEC", 4.5)
LUX_AI_MIN_INTERVAL_SEC = env_float("LUX_AI_MIN_INTERVAL_SEC", 13.0)

PLANS: dict[str, dict[str, int | str]] = {
    "3d": {"days": 3, "stars": 35, "ref_bonus_requests": 10, "title": "3 дня"},
    "7d": {"days": 7, "stars": 70, "ref_bonus_requests": 25, "title": "7 дней"},
    "14d": {"days": 14, "stars": 135, "ref_bonus_requests": 55, "title": "14 дней"},
    "30d": {"days": 30, "stars": 250, "ref_bonus_requests": 120, "title": "30 дней"},
}
