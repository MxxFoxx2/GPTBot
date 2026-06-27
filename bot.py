import asyncio
import io
import logging
from datetime import datetime, timedelta
from typing import Any, Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message, PreCheckoutQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ai_clients import ask_ai, ask_ai_photo, close_ai_clients, configure_ai_dependencies
from config import (
    AI_PROVIDER_FREE,
    AI_PROVIDER_LUX,
    BASE_DAILY_LIMIT,
    BOT_TOKEN,
    BOT_USERNAME,
    BROADCAST_DELAY_SEC,
    DB_PATH,
    FREE_USER_COOLDOWN_SEC,
    HISTORY_LIMIT,
    LUX_USER_COOLDOWN_SEC,
    MAX_PHOTO_PROMPT_LEN,
    MAX_USER_MESSAGE_LEN,
    PLANS,
    POLLING_TASKS_CONCURRENCY_LIMIT,
    REFERRAL_DAILY_BONUS,
    SUPPORT_USERNAME,
    TIKTOK_PROMO_BONUS_REQUESTS,
    TIKTOK_PROMO_CODE,
    TIKTOK_PROMO_MAX_USES,
)
from formatting import render_text, safe, split_message
from prompts import identity_text, is_identity_question
from utils import (
    days_left,
    is_active_subscription,
    is_admin,
    iso,
    now_local,
    parse_dt,
    today_key,
    tomorrow_reset_text,
)

logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
ai_user_rate_lock = asyncio.Lock()


@dp.error()
async def global_error_handler(event: ErrorEvent) -> bool:
    exc = event.exception
    logger.error("Unhandled aiogram update error: %s", exc, exc_info=(type(exc), exc, exc.__traceback__))
    return True


@dp.shutdown()
async def shutdown_ai_clients() -> None:
    await close_ai_clients()

DB_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        referred_by INTEGER,
        referral_confirmed INTEGER NOT NULL DEFAULT 1,
        referred_count INTEGER NOT NULL DEFAULT 0,
        base_daily_limit INTEGER NOT NULL DEFAULT 25,
        referral_daily_bonus INTEGER NOT NULL DEFAULT 0,
        free_requests_left INTEGER NOT NULL DEFAULT 25,
        bonus_requests_left INTEGER NOT NULL DEFAULT 0,
        last_reset_date TEXT,
        subscription_until TEXT,
        mode TEXT NOT NULL DEFAULT 'free',
        created_at TEXT NOT NULL,
        is_banned INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_rate_limits (
        user_id INTEGER PRIMARY KEY,
        last_request_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        plan_key TEXT NOT NULL,
        charge_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS promo_codes (
        code TEXT PRIMARY KEY,
        bonus_requests INTEGER NOT NULL,
        max_uses INTEGER,
        used_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS promo_uses (
        code TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        used_at TEXT NOT NULL,
        PRIMARY KEY (code, user_id)
    )
    """,
)


def admin_only_text() -> str:
    return "Эта команда доступна только администратору."


def banned_text() -> str:
    return "Доступ к боту ограничен администратором."


async def safe_edit_text(message: Message, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def main_menu_kb(admin: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✦ GPT5.0", callback_data="mode:free"),
        InlineKeyboardButton(text="💎 GPT5.4", callback_data="mode:lux"),
    )
    kb.row(
        InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
        InlineKeyboardButton(text="💎 Купить Lux", callback_data="shop"),
    )
    kb.row(
        InlineKeyboardButton(text="🤝 Рефералка", callback_data="ref"),
        InlineKeyboardButton(text="ℹ️ Что внутри", callback_data="about"),
    )
    kb.row(
        InlineKeyboardButton(text="🧹 Сбросить контекст", callback_data="reset_context"),
        InlineKeyboardButton(text="🛟 Поддержка", callback_data="support"),
    )
    if admin:
        kb.row(InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin:home"))
    return kb.as_markup()


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="← Меню", callback_data="home")]])


def profile_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 Купить GPT5.4", callback_data="shop")],
            [InlineKeyboardButton(text="🧹 Сбросить контекст", callback_data="reset_context")],
            [InlineKeyboardButton(text="← Меню", callback_data="home")],
        ]
    )


def shop_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{p['title']} - {p['stars']}⭐", callback_data=f"buy:{key}")]
            for key, p in PLANS.items()]
    rows.append([InlineKeyboardButton(text="← Меню", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def paywall_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 Купить GPT5.4", callback_data="shop")],
            [InlineKeyboardButton(text="🤝 Получить бонусы", callback_data="ref")],
        ]
    )


def admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats"),
                InlineKeyboardButton(text="👥 Пользователи", callback_data="admin:users:0"),
            ],
            [
                InlineKeyboardButton(text="🎟 Промокоды", callback_data="admin:promos"),
                InlineKeyboardButton(text="📣 Рассылка", callback_data="admin:broadcast"),
            ],
            [
                InlineKeyboardButton(text="🛠 Команды", callback_data="admin:commands"),
                InlineKeyboardButton(text="← Меню", callback_data="home"),
            ],
        ]
    )


def admin_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="← Админ-панель", callback_data="admin:home")]]
    )


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        for statement in DB_SCHEMA_STATEMENTS:
            await db.execute(statement)
        cur = await db.execute("PRAGMA table_info(users)")
        user_columns = {row[1] for row in await cur.fetchall()}
        if "referral_confirmed" not in user_columns:
            await db.execute("ALTER TABLE users ADD COLUMN referral_confirmed INTEGER NOT NULL DEFAULT 1")
        if TIKTOK_PROMO_CODE and TIKTOK_PROMO_BONUS_REQUESTS > 0:
            await db.execute(
                """
                INSERT INTO promo_codes (code, bonus_requests, max_uses, used_count, created_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(code) DO UPDATE SET
                    bonus_requests = excluded.bonus_requests,
                    max_uses = excluded.max_uses
                """,
                (
                    TIKTOK_PROMO_CODE,
                    TIKTOK_PROMO_BONUS_REQUESTS,
                    TIKTOK_PROMO_MAX_USES if TIKTOK_PROMO_MAX_USES > 0 else None,
                    iso(now_local()),
                ),
            )
        await db.commit()


async def ensure_user(message_or_user: Any, referrer_id: Optional[int] = None) -> None:
    tg_user = message_or_user.from_user if hasattr(message_or_user, "from_user") else message_or_user
    if not tg_user:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT user_id FROM users WHERE user_id = ?", (tg_user.id,))
        exists = await cur.fetchone()
        if exists:
            await db.execute(
                "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                (tg_user.username, tg_user.first_name, tg_user.id),
            )
        else:
            real_referrer = None
            if referrer_id and referrer_id != tg_user.id:
                cur = await db.execute(
                    "SELECT user_id FROM users WHERE user_id = ? AND is_banned = 0",
                    (referrer_id,),
                )
                referrer = await cur.fetchone()
                real_referrer = int(referrer["user_id"]) if referrer else None
            await db.execute(
                """
                INSERT INTO users (
                    user_id, username, first_name, referred_by, referral_confirmed, base_daily_limit,
                    referral_daily_bonus, free_requests_left, bonus_requests_left,
                    last_reset_date, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?)
                """,
                (
                    tg_user.id,
                    tg_user.username,
                    tg_user.first_name,
                    real_referrer,
                    0 if real_referrer else 1,
                    BASE_DAILY_LIMIT,
                    BASE_DAILY_LIMIT,
                    today_key(),
                    iso(now_local()),
                ),
            )
        await db.commit()


async def confirm_referral_after_first_request(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT referred_by FROM users WHERE user_id = ? AND referral_confirmed = 0",
            (user_id,),
        )
        user = await cur.fetchone()
        if not user or not user["referred_by"]:
            await db.rollback()
            return
        referrer_id = int(user["referred_by"])
        cur = await db.execute(
            "UPDATE users SET referral_confirmed = 1 WHERE user_id = ? AND referral_confirmed = 0",
            (user_id,),
        )
        if cur.rowcount == 0:
            await db.rollback()
            return
        cur = await db.execute(
            """
            UPDATE users
            SET referred_count = referred_count + 1,
                referral_daily_bonus = referral_daily_bonus + ?,
                free_requests_left = free_requests_left + ?
            WHERE user_id = ? AND is_banned = 0
            """,
            (REFERRAL_DAILY_BONUS, REFERRAL_DAILY_BONUS, referrer_id),
        )
        if cur.rowcount == 0:
            await db.commit()
            return
        await db.commit()


async def safe_confirm_referral_after_first_request(user_id: int) -> None:
    try:
        await confirm_referral_after_first_request(user_id)
    except Exception as exc:
        logger.exception("Referral confirmation failed for user %s: %s", user_id, exc)


async def get_user(user_id: int) -> Optional[aiosqlite.Row]:
    await reset_daily_if_needed(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return await cur.fetchone()


async def reset_daily_if_needed(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        user = await cur.fetchone()
        if not user or user["last_reset_date"] == today_key():
            return
        total = int(user["base_daily_limit"]) + int(user["referral_daily_bonus"])
        await db.execute(
            "UPDATE users SET free_requests_left = ?, last_reset_date = ? WHERE user_id = ?",
            (total, today_key(), user_id),
        )
        await db.commit()


async def user_is_banned(user_id: int) -> bool:
    user = await get_user(user_id)
    return bool(user and int(user["is_banned"]) == 1)


async def consume_request(user_id: int) -> tuple[bool, str]:
    user = await get_user(user_id)
    if not user:
        return False, "none"
    if is_active_subscription(user["subscription_until"]):
        return True, "lux"
    async with aiosqlite.connect(DB_PATH) as db:
        if int(user["free_requests_left"]) > 0:
            await db.execute("UPDATE users SET free_requests_left = free_requests_left - 1 WHERE user_id = ?", (user_id,))
            await db.commit()
            return True, "free"
        if int(user["bonus_requests_left"]) > 0:
            await db.execute("UPDATE users SET bonus_requests_left = bonus_requests_left - 1 WHERE user_id = ?", (user_id,))
            await db.commit()
            return True, "bonus"
    return False, "none"


async def refund_request(user_id: int, source: str) -> None:
    if source not in {"free", "bonus"}:
        return
    column = "free_requests_left" if source == "free" else "bonus_requests_left"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE users SET {column} = {column} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()


async def reserve_user_ai_slot(user_id: int, lux: bool) -> int:
    cooldown = LUX_USER_COOLDOWN_SEC if lux else FREE_USER_COOLDOWN_SEC
    if cooldown <= 0:
        return 0
    async with ai_user_rate_lock:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT last_request_at FROM ai_rate_limits WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
            now = now_local()
            if row and (last := parse_dt(row["last_request_at"])):
                passed = (now - last).total_seconds()
                if passed < cooldown:
                    return max(1, int(cooldown - passed))
            await db.execute(
                """
                INSERT INTO ai_rate_limits (user_id, last_request_at)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET last_request_at = excluded.last_request_at
                """,
                (user_id, iso(now)),
            )
            await db.commit()
    return 0


async def save_chat_message(user_id: int, role: str, content: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO chat_history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content[:8000], iso(now_local())),
        )
        await db.commit()


async def get_history(user_id: int) -> list[aiosqlite.Row]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT role, content FROM chat_history
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, HISTORY_LIMIT),
        )
        rows = await cur.fetchall()
        return list(reversed(rows))


async def reset_context(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM chat_history WHERE user_id = ?", (user_id,))
        await db.commit()
        return cur.rowcount


def normalize_promo_code(code: str) -> str:
    return "".join(code.strip().upper().split())


async def redeem_promo_code(user_id: int, raw_code: str) -> tuple[bool, str, int]:
    code = normalize_promo_code(raw_code)
    if not code:
        return False, "Укажи промокод после команды: <code>/promo TIKTOK10</code>", 0
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM promo_codes WHERE code = ?", (code,))
        promo = await cur.fetchone()
        if not promo:
            await db.rollback()
            return False, "Промокод не найден.", 0
        max_uses = promo["max_uses"]
        if max_uses is not None and int(promo["used_count"]) >= int(max_uses):
            await db.rollback()
            return False, "У этого промокода закончились активации.", 0
        cur = await db.execute(
            "INSERT OR IGNORE INTO promo_uses (code, user_id, used_at) VALUES (?, ?, ?)",
            (code, user_id, iso(now_local())),
        )
        if cur.rowcount == 0:
            await db.rollback()
            return False, "Ты уже активировал этот промокод.", 0
        bonus_requests = int(promo["bonus_requests"])
        await db.execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE code = ?", (code,))
        await db.execute(
            "UPDATE users SET bonus_requests_left = bonus_requests_left + ? WHERE user_id = ?",
            (bonus_requests, user_id),
        )
        await db.commit()
        return True, code, bonus_requests


async def upsert_promo_code(code: str, bonus_requests: int, max_uses: Optional[int]) -> None:
    normalized = normalize_promo_code(code)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO promo_codes (code, bonus_requests, max_uses, used_count, created_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(code) DO UPDATE SET
                bonus_requests = excluded.bonus_requests,
                max_uses = excluded.max_uses
            """,
            (normalized, bonus_requests, max_uses, iso(now_local())),
        )
        await db.commit()


async def find_user_id(raw_target: str) -> Optional[int]:
    target = raw_target.strip()
    if not target:
        return None
    if target.lstrip("-").isdigit():
        return int(target)
    username = target.lstrip("@").lower()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT user_id FROM users WHERE lower(username) = ? LIMIT 1", (username,))
        row = await cur.fetchone()
        return int(row["user_id"]) if row else None


async def admin_stats_text() -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT
                COUNT(*) AS total_users,
                SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS new_today,
                SUM(CASE WHEN subscription_until IS NOT NULL AND subscription_until > ? THEN 1 ELSE 0 END) AS active_lux,
                SUM(CASE WHEN is_banned = 1 THEN 1 ELSE 0 END) AS banned_users,
                COALESCE(SUM(bonus_requests_left), 0) AS bonus_left
            FROM users
            """,
            (today_key(), iso(now_local())),
        )
        users = await cur.fetchone()
        cur = await db.execute(
            """
            SELECT
                COUNT(*) AS payments_count,
                COALESCE(SUM(CASE plan_key
                    WHEN '3d' THEN 35
                    WHEN '7d' THEN 70
                    WHEN '14d' THEN 135
                    WHEN '30d' THEN 250
                    ELSE 0
                END), 0) AS stars_total
            FROM payments
            """
        )
        payments = await cur.fetchone()
        cur = await db.execute("SELECT COUNT(*) AS messages_count FROM chat_history")
        messages = await cur.fetchone()
        cur = await db.execute("SELECT COUNT(*) AS promo_count, COALESCE(SUM(used_count), 0) AS promo_uses FROM promo_codes")
        promos = await cur.fetchone()
    return (
        "<b>📊 Админ-статистика</b>\n\n"
        f"<b>Пользователей:</b> {int(users['total_users'])}\n"
        f"<b>Новых сегодня:</b> {int(users['new_today'] or 0)}\n"
        f"<b>Активный Lux:</b> {int(users['active_lux'] or 0)}\n"
        f"<b>Забанено:</b> {int(users['banned_users'] or 0)}\n"
        f"<b>Бонусов на руках:</b> {int(users['bonus_left'] or 0)}\n\n"
        f"<b>Платежей:</b> {int(payments['payments_count'])}\n"
        f"<b>Stars примерно:</b> {int(payments['stars_total'])}\n"
        f"<b>Сообщений в истории:</b> {int(messages['messages_count'])}\n\n"
        f"<b>Промокодов:</b> {int(promos['promo_count'])}\n"
        f"<b>Активаций промо:</b> {int(promos['promo_uses'])}"
    )


async def admin_users_text(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    page_size = 8
    offset = max(0, page) * page_size
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT COUNT(*) AS total FROM users")
        total = int((await cur.fetchone())["total"])
        cur = await db.execute(
            """
            SELECT user_id, username, first_name, subscription_until, free_requests_left,
                   bonus_requests_left, referred_count, is_banned, created_at
            FROM users
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (page_size, offset),
        )
        users = await cur.fetchall()
    lines = [f"<b>👥 Пользователи</b> · страница {page + 1}", ""]
    if not users:
        lines.append("Пользователей пока нет.")
    for user in users:
        name = f"@{safe(user['username'])}" if user["username"] else safe(user["first_name"] or "без ника")
        lux = "Lux" if is_active_subscription(user["subscription_until"]) else "Free"
        banned = " · ban" if int(user["is_banned"]) == 1 else ""
        lines.append(
            f"<code>{int(user['user_id'])}</code> {name} · {lux}{banned}\n"
            f"запросы: {int(user['free_requests_left'])}, бонусы: {int(user['bonus_requests_left'])}, реф: {int(user['referred_count'])}"
        )
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"admin:users:{page - 1}"))
    if offset + page_size < total:
        nav.append(InlineKeyboardButton(text="Вперёд →", callback_data=f"admin:users:{page + 1}"))
    rows = [nav] if nav else []
    rows.append([InlineKeyboardButton(text="← Админ-панель", callback_data="admin:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def admin_promos_text() -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT code, bonus_requests, max_uses, used_count, created_at
            FROM promo_codes
            ORDER BY created_at DESC
            LIMIT 20
            """
        )
        promos = await cur.fetchall()
    lines = ["<b>🎟 Промокоды</b>", ""]
    if not promos:
        lines.append("Промокодов пока нет.")
    for promo in promos:
        limit = "∞" if promo["max_uses"] is None else str(int(promo["max_uses"]))
        lines.append(
            f"<code>{safe(promo['code'])}</code> · +{int(promo['bonus_requests'])} · "
            f"{int(promo['used_count'])}/{limit}"
        )
    lines.extend(["", "<b>Создать:</b> <code>/addpromo CODE 10</code> или <code>/addpromo CODE 10 100</code>"])
    return "\n".join(lines)


async def admin_user_text(user_id: int) -> str:
    user = await get_user(user_id)
    if not user:
        return "Пользователь не найден."
    username = f"@{safe(user['username'])}" if user["username"] else safe(user["first_name"] or "без ника")
    active = is_active_subscription(user["subscription_until"])
    return (
        "<b>👤 Пользователь</b>\n\n"
        f"<b>ID:</b> <code>{int(user['user_id'])}</code>\n"
        f"<b>Ник:</b> {username}\n"
        f"<b>Статус:</b> {'GPT5.4 Lux' if active else 'GPT5.0 Free'}\n"
        f"<b>Подписка до:</b> {safe(user['subscription_until'] or '-')}\n"
        f"<b>Бан:</b> {'да' if int(user['is_banned']) == 1 else 'нет'}\n\n"
        f"<b>Запросы сегодня:</b> {int(user['free_requests_left'])}\n"
        f"<b>Бонусные:</b> {int(user['bonus_requests_left'])}\n"
        f"<b>Рефералов:</b> {int(user['referred_count'])}\n"
        f"<b>Создан:</b> {safe(user['created_at'])}"
    )


async def set_user_ban(user_id: int, banned: bool) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if banned else 0, user_id))
        await db.commit()
        return cur.rowcount > 0


async def add_bonus_requests(user_id: int, amount: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE users SET bonus_requests_left = bonus_requests_left + ? WHERE user_id = ?",
            (amount, user_id),
        )
        await db.commit()
        return cur.rowcount > 0


def extended_subscription_until(subscription_until: Optional[str], days: int) -> datetime:
    current = parse_dt(subscription_until)
    now = now_local()
    start = current if current and current > now else now
    return start + timedelta(days=days)


async def set_lux_subscription(db: aiosqlite.Connection, user_id: int, until: datetime) -> None:
    await db.execute(
        "UPDATE users SET subscription_until = ?, mode = 'lux' WHERE user_id = ?",
        (iso(until), user_id),
    )


async def grant_lux_days(user_id: int, days: int) -> Optional[str]:
    user = await get_user(user_id)
    if not user:
        return None
    until = extended_subscription_until(user["subscription_until"], days)
    async with aiosqlite.connect(DB_PATH) as db:
        await set_lux_subscription(db, user_id, until)
        await db.commit()
    return iso(until)


async def all_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE is_banned = 0")
        rows = await cur.fetchall()
        return [int(row[0]) for row in rows]


async def add_subscription(user_id: int, plan_key: str, charge_id: str, payload: str) -> None:
    plan = PLANS[plan_key]
    user = await get_user(user_id)
    subscription_until = user["subscription_until"] if user else None
    until = extended_subscription_until(subscription_until, int(plan["days"]))
    async with aiosqlite.connect(DB_PATH) as db:
        await set_lux_subscription(db, user_id, until)
        await db.execute(
            "INSERT INTO payments (user_id, plan_key, charge_id, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, plan_key, charge_id, payload, iso(now_local())),
        )
        await db.commit()


def welcome_text() -> str:
    return (
        "<b>✦ ChatGPT ✦</b>\n"
        "<b>GPT5.0</b> - 25 запросов в день.\n"
        "<b>GPT5.4</b> - без дневного лимита на время подписки.\n\n"
        "Напиши любой вопрос - бот сразу ответит."
    )


async def about_text(user_id: int) -> str:
    user = await get_user(user_id)
    total = BASE_DAILY_LIMIT
    if user:
        total = int(user["base_daily_limit"]) + int(user["referral_daily_bonus"])
    plans = ", ".join(str(p["days"]) for p in PLANS.values())
    return (
        "<b>Что внутри</b>\n\n"
        f"<b>GPT5.0</b>\n• {total} запросов каждый день\n• web search по актуальным запросам\n\n"
        "<b>GPT5.4</b>\n• без дневного лимита на срок подписки\n• глубже ответы и лучше структура\n\n"
        f"<b>Подписки:</b> {plans} дней.\n<b>Оплата:</b> Telegram Stars."
    )


async def profile_text(user_id: int) -> str:
    user = await get_user(user_id)
    if not user:
        return "Профиль не найден. Нажми /start."
    active = is_active_subscription(user["subscription_until"])
    total = int(user["base_daily_limit"]) + int(user["referral_daily_bonus"])
    title = f"GPT5.4 активен: ещё {days_left(user['subscription_until'])} дн." if active else "Тариф: GPT5.0"
    username = f"@{safe(user['username'])}" if user["username"] else safe(user["first_name"] or user_id)
    return (
        "<b>👤 Профиль</b>\n\n"
        f"<b>Ник:</b> {username}\n"
        f"<b>{title}</b>\n\n"
        f"<b>Запросы сегодня:</b> {int(user['free_requests_left'])}/{total}\n"
        f"<b>Бонусные запросы:</b> {int(user['bonus_requests_left'])}\n"
        f"<b>Следующее обновление:</b> {tomorrow_reset_text()}\n"
        f"<b>Рефералов:</b> {int(user['referred_count'])}"
    )


async def referral_text(user_id: int) -> str:
    bot_name = BOT_USERNAME.strip().lstrip("@") or "your_bot"
    link = f"https://t.me/{bot_name}?start=ref_{user_id}"
    user = await get_user(user_id)
    return (
        "<b>🤝 Реферальная система</b>\n\n"
        f"За каждого приглашённого: <b>+{REFERRAL_DAILY_BONUS} запроса в день</b>.\n\n"
        f"<b>Твоя ссылка:</b>\n<code>{safe(link)}</code>\n\n"
        f"<b>Сейчас рефералов:</b> {int(user['referred_count']) if user else 0}"
    )


async def shop_text() -> str:
    lines = ["<b>💎 GPT5.4</b>", "<i>Без дневного лимита на время подписки</i>", "", "<b>Пакеты:</b>"]
    for plan in PLANS.values():
        lines.append(f"• {plan['title']} - <b>{plan['stars']}⭐</b>")
    return "\n".join(lines)


def support_text() -> str:
    return f"<b>Поддержка</b>\n\nПо оплатам и доступу пиши: {safe(SUPPORT_USERNAME)}"


def admin_home_text() -> str:
    return (
        "<b>🛠 Админ-панель</b>\n\n"
        "Выбери раздел ниже или используй команды управления."
    )


def admin_commands_text() -> str:
    return (
        "<b>🛠 Админ-команды</b>\n\n"
        "<code>/user ID</code> или <code>/user @username</code> — карточка пользователя\n"
        "<code>/ban ID</code> — забанить\n"
        "<code>/unban ID</code> — разбанить\n"
        "<code>/givelux ID DAYS</code> — выдать GPT5.4\n"
        "<code>/addbonus ID COUNT</code> — добавить бонусные запросы\n"
        "<code>/addpromo CODE BONUS</code> — создать промокод\n"
        "<code>/addpromo CODE BONUS LIMIT</code> — промокод с лимитом\n"
        "<code>/broadcast TEXT</code> — рассылка всем незабаненным"
    )


def admin_broadcast_text() -> str:
    return (
        "<b>📣 Рассылка</b>\n\n"
        "Отправь команду с текстом:\n"
        "<code>/broadcast Привет! Сегодня появился промокод TIKTOK10</code>\n\n"
        "Рассылка идёт всем незабаненным пользователям."
    )


@dp.message(CommandStart())
async def start(message: Message, command: CommandObject) -> None:
    referrer_id = None
    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args.removeprefix("ref_"))
        except ValueError:
            referrer_id = None
    await ensure_user(message, referrer_id)
    await message.answer(welcome_text(), reply_markup=main_menu_kb(is_admin(message.from_user.id)))


@dp.message(Command("menu"))
async def menu(message: Message) -> None:
    await ensure_user(message)
    await message.answer(welcome_text(), reply_markup=main_menu_kb(is_admin(message.from_user.id)))


@dp.message(Command("profile"))
async def profile_cmd(message: Message) -> None:
    await ensure_user(message)
    await message.answer(await profile_text(message.from_user.id), reply_markup=profile_kb())


@dp.message(Command("buy"))
async def buy_cmd(message: Message) -> None:
    await ensure_user(message)
    await message.answer(await shop_text(), reply_markup=shop_kb())


@dp.message(Command("support", "paysupport"))
async def support_cmd(message: Message) -> None:
    await message.answer(support_text(), reply_markup=back_kb())


@dp.message(Command("admin"))
async def admin_cmd(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    await message.answer(admin_home_text(), reply_markup=admin_kb())


@dp.message(Command("stats"))
async def admin_stats_cmd(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    await message.answer(await admin_stats_text(), reply_markup=admin_back_kb())


@dp.message(Command("user"))
async def admin_user_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    user_id = await find_user_id(command.args or "")
    if user_id is None:
        await message.answer("Формат: <code>/user ID</code> или <code>/user @username</code>")
        return
    await message.answer(await admin_user_text(user_id), reply_markup=admin_back_kb())


@dp.message(Command("ban"))
async def ban_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    user_id = await find_user_id(command.args or "")
    if user_id is None:
        await message.answer("Формат: <code>/ban ID</code>")
        return
    if is_admin(user_id):
        await message.answer("Администратора банить нельзя.")
        return
    ok = await set_user_ban(user_id, True)
    await message.answer("Пользователь забанен." if ok else "Пользователь не найден.")


@dp.message(Command("unban"))
async def unban_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    user_id = await find_user_id(command.args or "")
    if user_id is None:
        await message.answer("Формат: <code>/unban ID</code>")
        return
    ok = await set_user_ban(user_id, False)
    await message.answer("Пользователь разбанен." if ok else "Пользователь не найден.")


@dp.message(Command("givelux"))
async def give_lux_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    parts = (command.args or "").split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/givelux ID DAYS</code>")
        return
    user_id = await find_user_id(parts[0])
    try:
        days = int(parts[1])
    except ValueError:
        days = 0
    if user_id is None or days <= 0:
        await message.answer("ID должен существовать, DAYS должен быть больше 0.")
        return
    until = await grant_lux_days(user_id, days)
    await message.answer(f"GPT5.4 выдан до <b>{safe(until)}</b>." if until else "Пользователь не найден.")


@dp.message(Command("addbonus"))
async def add_bonus_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    parts = (command.args or "").split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/addbonus ID COUNT</code>")
        return
    user_id = await find_user_id(parts[0])
    try:
        amount = int(parts[1])
    except ValueError:
        amount = 0
    if user_id is None or amount <= 0:
        await message.answer("ID должен существовать, COUNT должен быть больше 0.")
        return
    ok = await add_bonus_requests(user_id, amount)
    await message.answer(f"Добавлено <b>+{amount}</b> бонусных запросов." if ok else "Пользователь не найден.")


@dp.message(Command("broadcast"))
async def broadcast_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("Формат: <code>/broadcast текст рассылки</code>")
        return
    user_ids = await all_user_ids()
    sent = 0
    failed = 0
    progress = await message.answer(f"Рассылка началась. Получателей: <b>{len(user_ids)}</b>.")
    for user_id in user_ids:
        try:
            await bot.send_message(user_id, safe(text))
            sent += 1
        except Exception as exc:
            failed += 1
            logger.info("Broadcast failed for user %s: %s", user_id, exc)
        if BROADCAST_DELAY_SEC > 0:
            await asyncio.sleep(BROADCAST_DELAY_SEC)
    await progress.edit_text(f"Рассылка завершена.\n\nОтправлено: <b>{sent}</b>\nОшибок: <b>{failed}</b>")


@dp.message(Command("promo", "promocode", "code"))
async def promo_cmd(message: Message, command: CommandObject) -> None:
    await ensure_user(message)
    ok, info, bonus = await redeem_promo_code(message.from_user.id, command.args or "")
    if not ok:
        await message.answer(info)
        return
    await message.answer(f"Промокод <b>{safe(info)}</b> активирован. Добавлено: <b>+{bonus}</b> запросов.")


@dp.message(Command("addpromo"))
async def add_promo_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(admin_only_text())
        return
    parts = (command.args or "").split()
    if len(parts) < 2:
        await message.answer("Формат: <code>/addpromo CODE 10</code> или <code>/addpromo CODE 10 100</code>")
        return
    code = normalize_promo_code(parts[0])
    try:
        bonus_requests = int(parts[1])
        max_uses = int(parts[2]) if len(parts) > 2 else None
    except ValueError:
        await message.answer("Бонус и лимит активаций должны быть числами.")
        return
    if not code or bonus_requests <= 0 or (max_uses is not None and max_uses <= 0):
        await message.answer("Код должен быть непустым, бонус больше 0, лимит активаций тоже больше 0.")
        return
    await upsert_promo_code(code, bonus_requests, max_uses)
    limit_text = "без лимита активаций" if max_uses is None else f"лимит: {max_uses}"
    await message.answer(f"Промокод <b>{safe(code)}</b> готов: +{bonus_requests} запросов, {limit_text}.")


@dp.message(Command("reset", "clear", "resetcontext"))
async def reset_context_cmd(message: Message) -> None:
    await ensure_user(message)
    count = await reset_context(message.from_user.id)
    await message.answer(f"Контекст очищен. Удалено сообщений: <b>{count}</b>.")


@dp.callback_query(F.data.startswith("admin:"))
async def admin_cb(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer(admin_only_text(), show_alert=True)
        return
    parts = callback.data.split(":")
    section = parts[1] if len(parts) > 1 else "home"
    if section == "home":
        await safe_edit_text(callback.message, admin_home_text(), reply_markup=admin_kb())
    elif section == "stats":
        await safe_edit_text(callback.message, await admin_stats_text(), reply_markup=admin_back_kb())
    elif section == "users":
        page = 0
        if len(parts) > 2 and parts[2].isdigit():
            page = int(parts[2])
        text, markup = await admin_users_text(page)
        await safe_edit_text(callback.message, text, reply_markup=markup)
    elif section == "promos":
        await safe_edit_text(callback.message, await admin_promos_text(), reply_markup=admin_back_kb())
    elif section == "broadcast":
        await safe_edit_text(callback.message, admin_broadcast_text(), reply_markup=admin_back_kb())
    elif section == "commands":
        await safe_edit_text(callback.message, admin_commands_text(), reply_markup=admin_back_kb())
    await callback.answer()


@dp.callback_query(F.data == "home")
async def home_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, welcome_text(), reply_markup=main_menu_kb(is_admin(callback.from_user.id)))
    await callback.answer()


@dp.callback_query(F.data == "about")
async def about_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, await about_text(callback.from_user.id), reply_markup=back_kb())
    await callback.answer()


@dp.callback_query(F.data == "profile")
async def profile_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, await profile_text(callback.from_user.id), reply_markup=profile_kb())
    await callback.answer()


@dp.callback_query(F.data == "support")
async def support_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, support_text(), reply_markup=back_kb())
    await callback.answer()


@dp.callback_query(F.data == "ref")
async def ref_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, await referral_text(callback.from_user.id), reply_markup=back_kb())
    await callback.answer()


@dp.callback_query(F.data == "shop")
async def shop_cb(callback: CallbackQuery) -> None:
    await safe_edit_text(callback.message, await shop_text(), reply_markup=shop_kb())
    await callback.answer()


@dp.callback_query(F.data == "reset_context")
async def reset_context_cb(callback: CallbackQuery) -> None:
    count = await reset_context(callback.from_user.id)
    await callback.answer(f"Контекст очищен: {count}", show_alert=True)


@dp.callback_query(F.data.startswith("mode:"))
async def mode_cb(callback: CallbackQuery) -> None:
    user = await get_user(callback.from_user.id)
    mode = callback.data.split(":", 1)[1]
    if mode == "lux" and not is_active_subscription(user["subscription_until"] if user else None):
        await callback.answer("GPT5.4 доступен после покупки подписки", show_alert=True)
        return
    await callback.answer("Активно: GPT5.4" if mode == "lux" else "Активно: GPT5.0")


@dp.callback_query(F.data.startswith("buy:"))
async def buy_cb(callback: CallbackQuery) -> None:
    plan_key = callback.data.split(":", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan:
        await callback.answer("Пакет не найден", show_alert=True)
        return
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title=f"GPT5.4 • {plan['title']}",
        description="Доступ к GPT5.4 без дневного лимита на срок подписки.",
        payload=f"lux:{plan_key}:{callback.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"GPT5.4 • {plan['title']}", amount=int(plan["stars"]))],
        start_parameter=f"gpt54_{plan_key}",
    )
    await callback.answer()


@dp.pre_checkout_query()
async def pre_checkout(pre_checkout_query: PreCheckoutQuery) -> None:
    payload = pre_checkout_query.invoice_payload or ""
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "lux" or parts[1] not in PLANS:
        await pre_checkout_query.answer(ok=False, error_message="Тариф не найден")
        return
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def successful_payment(message: Message) -> None:
    await ensure_user(message)
    payload = message.successful_payment.invoice_payload
    parts = payload.split(":")
    if len(parts) != 3 or parts[1] not in PLANS:
        await message.answer("Платёж прошёл, но тариф не найден. Напиши в поддержку.")
        return
    await add_subscription(
        message.from_user.id,
        parts[1],
        message.successful_payment.telegram_payment_charge_id,
        payload,
    )
    await message.answer("<b>💎 GPT5.4 активирован</b>", reply_markup=main_menu_kb(is_admin(message.from_user.id)))


@dp.message(F.photo)
async def handle_photo(message: Message) -> None:
    await ensure_user(message)
    if await user_is_banned(message.from_user.id) and not is_admin(message.from_user.id):
        await message.answer(banned_text())
        return
    prompt = (message.caption or "").strip()[:MAX_PHOTO_PROMPT_LEN]
    allowed, source = await consume_request(message.from_user.id)
    if not allowed:
        await message.answer(
            "<b>Лимит GPT5.0 закончился</b>\n\n"
            f"Новый лимит обновится: <b>{tomorrow_reset_text()}</b>",
            reply_markup=paywall_kb(),
        )
        return
    user = await get_user(message.from_user.id)
    lux = is_active_subscription(user["subscription_until"] if user else None)
    wait_seconds = await reserve_user_ai_slot(message.from_user.id, lux)
    if wait_seconds:
        await refund_request(message.from_user.id, source)
        await message.answer(f"Слишком быстро. Подожди ещё <b>{wait_seconds}</b> сек.")
        return
    waiting = await message.answer("<i>Рассматриваю фото...</i>")
    try:
        tg_file = await bot.get_file(message.photo[-1].file_id)
        buffer = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buffer)
        answer = await ask_ai_photo(message.from_user.id, prompt, buffer.getvalue(), lux=lux)
        await save_chat_message(message.from_user.id, "user", f"[photo] {prompt or 'Фото без подписи'}")
        await save_chat_message(message.from_user.id, "assistant", answer)
        await safe_confirm_referral_after_first_request(message.from_user.id)
    except Exception as exc:
        await refund_request(message.from_user.id, source)
        logger.warning("Photo request failed for user %s: %s", message.from_user.id, exc)
        await waiting.edit_text("<b>Фото сейчас не получилось разобрать.</b>\n\nПопробуй позже.")
        return
    chunks = split_message(render_text(answer))
    await waiting.edit_text(chunks[0])
    for chunk in chunks[1:]:
        await message.answer(chunk)


@dp.message(F.text)
async def handle_text(message: Message) -> None:
    await ensure_user(message)
    if await user_is_banned(message.from_user.id) and not is_admin(message.from_user.id):
        await message.answer(banned_text())
        return
    user_text = (message.text or "").strip()
    if not user_text:
        return
    if len(user_text) > MAX_USER_MESSAGE_LEN:
        await message.answer(f"Сообщение слишком длинное. Лимит: {MAX_USER_MESSAGE_LEN} символов.")
        return
    user = await get_user(message.from_user.id)
    lux = is_active_subscription(user["subscription_until"] if user else None)
    if is_identity_question(user_text):
        await message.answer(identity_text(lux))
        return
    allowed, source = await consume_request(message.from_user.id)
    if not allowed:
        await message.answer(
            "<b>Лимит GPT5.0 закончился</b>\n\n"
            f"Новый лимит обновится: <b>{tomorrow_reset_text()}</b>",
            reply_markup=paywall_kb(),
        )
        return
    waiting = await message.answer("<i>✦ Думаю...</i>")
    wait_seconds = await reserve_user_ai_slot(message.from_user.id, lux)
    if wait_seconds:
        await refund_request(message.from_user.id, source)
        await waiting.edit_text(f"Слишком быстро. Подожди ещё <b>{wait_seconds}</b> сек.")
        return
    try:
        answer = await ask_ai(message.from_user.id, user_text, lux=lux)
        await save_chat_message(message.from_user.id, "user", user_text)
        await save_chat_message(message.from_user.id, "assistant", answer)
        await safe_confirm_referral_after_first_request(message.from_user.id)
    except Exception as exc:
        await refund_request(message.from_user.id, source)
        logger.warning("Text request failed for user %s: %s", message.from_user.id, exc)
        await waiting.edit_text("<b>AI сейчас не ответил.</b>\n\nПопробуй повторить запрос чуть позже.")
        return
    chunks = split_message(render_text(answer))
    await waiting.edit_text(chunks[0])
    for chunk in chunks[1:]:
        await message.answer(chunk)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in .env")
    configure_ai_dependencies(get_history)
    await init_db()
    print(f"Lux GPT bot started with free={AI_PROVIDER_FREE}, lux={AI_PROVIDER_LUX}")
    await dp.start_polling(bot, tasks_concurrency_limit=POLLING_TASKS_CONCURRENCY_LIMIT)


if __name__ == "__main__":
    asyncio.run(main())
