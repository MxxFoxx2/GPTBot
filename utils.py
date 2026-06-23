from datetime import datetime, timedelta, time
from math import ceil
from typing import Optional

from config import ADMIN_IDS, BOT_USERNAME, TIMEZONE


def public_model_name(lux: bool) -> str:
    return "GPT5.4" if lux else "GPT5.0"


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


def today_key() -> str:
    return now_local().date().isoformat()


def tomorrow_reset_text() -> str:
    tomorrow = now_local().date() + timedelta(days=1)
    reset_dt = datetime.combine(tomorrow, time.min, tzinfo=TIMEZONE)
    return reset_dt.strftime("%d.%m.%Y %H:%M")


def iso(dt: datetime) -> str:
    return dt.astimezone(TIMEZONE).isoformat()


def parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TIMEZONE)
        return dt.astimezone(TIMEZONE)
    except ValueError:
        return None


def bot_public_username() -> str:
    username = BOT_USERNAME.strip()
    if not username:
        return "@"
    return username if username.startswith("@") else f"@{username}"


def is_admin(user_id: Optional[int]) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


def is_active_subscription(subscription_until: Optional[str]) -> bool:
    dt = parse_dt(subscription_until)
    return bool(dt and dt > now_local())


def days_left(subscription_until: Optional[str]) -> int:
    dt = parse_dt(subscription_until)
    if not dt:
        return 0
    return max(0, ceil((dt - now_local()).total_seconds() / 86400))
