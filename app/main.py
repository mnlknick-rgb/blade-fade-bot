from __future__ import annotations

import asyncio
import csv
from datetime import datetime, time as dt_time, timedelta
import io
import logging
import os
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
)
import aiosqlite
from dotenv import load_dotenv
from logging.handlers import RotatingFileHandler

from app.loyalty import (
    accrue_for_booking,
    format_loyalty_block,
    get_loyalty_history,
    get_loyalty_profile,
    init_loyalty_tables,
    redeem_for_booking,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"]
DB_PATH = os.getenv("DB_PATH", "/data/blade_bot.db")
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", str(Path(DB_PATH).parent / "backups")))
BACKUP_KEEP_COUNT = int(os.getenv("BACKUP_KEEP_COUNT", "14"))
BACKUP_INTERVAL_SEC = int(os.getenv("BACKUP_INTERVAL_SEC", str(24 * 3600)))

APP_TZ = ZoneInfo(os.getenv("TZ", "Asia/Ho_Chi_Minh"))
REMINDER_WINDOWS = (
    ("24h", 2 * 3600, 24 * 3600, "за 24 часа"),
    ("2h", 0, 2 * 3600, "за 2 часа"),
)

QUIET_START = dt_time(23, 0)
QUIET_END = dt_time(8, 0)

SERVICES = {
    "haircut": ("Стрижка", "1 500 ₽"),
    "fade": ("Fade + укладка", "1 800 ₽"),
    "beard": ("Оформление бороды", "1 000 ₽"),
    "combo": ("Комплекс", "2 300 ₽"),
}
SERVICE_CODE_BY_TITLE = {title: code for code, (title, _) in SERVICES.items()}

SLOTS = ["10:00", "12:00", "14:00", "16:00", "18:00", "20:00"]

BARBERS = {
    "any": "Любой мастер",
    "alex": "Алексей",
    "max": "Максим",
}

SHOP_ADDRESS = "ул. Остоженка, 30 стр. 3"
SHOP_HOURS = "ежедневно с 09:00 до 22:00"
SHOP_PHONE = "+7 900 35 35 135"
SHOP_MAP_URL = "https://yandex.com/maps/-/CXh3NWyd"

ATTENDANCE_LABELS = {
    "unknown": "⏳ Ожидает отметки",
    "arrived": "✅ Визит завершён",
    "noshow": "❌ Неявка",
}
BOOKING_STATUS_LABELS = {
    "active": "🟢 Активна",
    "cancelled": "⚪ Отменена",
}
UI_MESSAGES = {
    "not_found": "Запись не найдена — возможно, она уже отменена или обновлена.",
    "no_rights": "Это действие доступно только администратору.",
    "already_cancelled": "Эта запись уже отменена. Откройте «Мои записи», чтобы выбрать новый слот.",
    "invalid_input": "Проверьте формат данных и попробуйте ещё раз.",
}

LOG_DIR = Path(os.getenv("LOG_DIR", "/app/logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

root_logger = logging.getLogger()
if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
    file_handler = RotatingFileHandler(
        LOG_DIR / "bot.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    )
    root_logger.addHandler(file_handler)


def _parse_service_price(service_val) -> int:
    if not service_val:
        return 0
    svc = SERVICES.get(service_val)
    if svc is None:
        code = SERVICE_CODE_BY_TITLE.get(service_val)
        if code:
            svc = SERVICES.get(code)
    raw = (
        svc.get("price", 0)
        if isinstance(svc, dict)
        else (svc[1] if isinstance(svc, (tuple, list)) and len(svc) >= 2 else svc)
    )
    if isinstance(raw, (int, float)):
        return int(raw)
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return int(digits) if digits else 0


class CallbackGuardMiddleware(BaseMiddleware):
    def __init__(self, ttl_seconds: float = 1.8) -> None:
        self.ttl_seconds = ttl_seconds
        self._seen: dict[tuple[int, str], float] = {}

    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery) and event.from_user:
            now = time.monotonic()
            key = (event.from_user.id, event.data or "")
            expired = [k for k, ts in self._seen.items() if now - ts > self.ttl_seconds]
            for k in expired:
                self._seen.pop(k, None)

            if key in self._seen:
                try:
                    await event.answer("Уже обрабатываю...", show_alert=False)
                except TelegramBadRequest:
                    pass
                return None

            self._seen[key] = now
            try:
                return await handler(event, data)
            except TelegramBadRequest as exc:
                logging.getLogger("callback_guard").warning("TelegramBadRequest: %s", exc)
                try:
                    await event.answer()
                except TelegramBadRequest:
                    pass
                return None
        return await handler(event, data)


dp = Dispatcher()
dp.callback_query.middleware(CallbackGuardMiddleware(ttl_seconds=1.8))


class BookingForm(StatesGroup):
    waiting_name = State()
    waiting_phone = State()


class RescheduleStates(StatesGroup):
    waiting_day = State()
    waiting_slot = State()


def is_future_slot(iso_day: str, slot: str) -> bool:
    try:
        slot_dt = datetime.fromisoformat(f"{iso_day}T{slot}:00").replace(tzinfo=APP_TZ)
    except ValueError:
        return False
    return slot_dt > datetime.now(APP_TZ)


def parse_admin_chat_id(raw_value: str) -> int | str:
    value = raw_value.strip()
    try:
        return int(value)
    except ValueError:
        return value


def is_admin(user_id: int | None, chat_id: int | None = None) -> bool:
    admin_id = parse_admin_chat_id(ADMIN_CHAT_ID)
    if isinstance(admin_id, int):
        return user_id == admin_id or chat_id == admin_id
    return str(chat_id) == admin_id


def is_quiet_hours(now_local: datetime | None = None) -> bool:
    now = now_local or datetime.now(APP_TZ)
    current = now.timetz().replace(tzinfo=None)
    if QUIET_START <= QUIET_END:
        return QUIET_START <= current < QUIET_END
    return current >= QUIET_START or current < QUIET_END


def format_client(user: User | None, client_name: str) -> str:
    if not user:
        return client_name or "Клиент"
    if user.username:
        return f"{client_name} (@{user.username}, ID: {user.id})"
    return f"{client_name} (ID: {user.id})"


async def notify_admin(bot: Bot, text: str) -> None:
    chat_id = parse_admin_chat_id(ADMIN_CHAT_ID)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception:
        logger.exception("Не удалось отправить уведомление администратору в %s", chat_id)


def get_days() -> list[tuple[str, str]]:
    today = datetime.now(APP_TZ).date()
    labels = ["Сегодня", "Завтра", "Послезавтра"]
    return [
        (
            (today + timedelta(days=offset)).isoformat(),
            f"{label} ({(today + timedelta(days=offset)).strftime('%d.%m')})",
        )
        for offset, label in enumerate(labels)
    ]


def format_day_label(iso_day: str) -> str:
    today_dt = datetime.now(APP_TZ).date()
    if iso_day == today_dt.isoformat():
        return "Сегодня"
    if iso_day == (today_dt + timedelta(days=1)).isoformat():
        return "Завтра"
    if iso_day == (today_dt + timedelta(days=2)).isoformat():
        return "Послезавтра"
    return iso_day


def _create_sqlite_backup_sync(db_path: str, backup_dir: Path, keep_count: int) -> Path:
    src_path = Path(db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"База данных не найдена: {db_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(APP_TZ).strftime("%Y%m%d_%H%M%S")
    target = backup_dir / f"blade_bot_{stamp}.db"

    with sqlite3.connect(str(src_path)) as src, sqlite3.connect(str(target)) as dst:
        src.backup(dst)

    backups = sorted(backup_dir.glob("blade_bot_*.db"), reverse=True)
    for old_file in backups[keep_count:]:
        try:
            old_file.unlink()
        except OSError:
            logger.warning("Не удалось удалить старый бэкап %s", old_file)
    return target


async def create_sqlite_backup() -> Path:
    return await asyncio.to_thread(
        _create_sqlite_backup_sync,
        DB_PATH,
        BACKUP_DIR,
        BACKUP_KEEP_COUNT,
    )


async def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                client_name TEXT NOT NULL DEFAULT '',
                service TEXT NOT NULL DEFAULT 'Стрижка',
                day TEXT NOT NULL,
                slot TEXT NOT NULL,
                barber_id TEXT NOT NULL DEFAULT 'any',
                status TEXT NOT NULL DEFAULT 'active',
                confirmation_status TEXT NOT NULL DEFAULT 'pending',
                confirmed_at TEXT,
                attendance_status TEXT NOT NULL DEFAULT 'unknown'
            )
            """
        )
        async with db.execute("PRAGMA table_info(bookings)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}

        migrations = {
            "client_name": "ALTER TABLE bookings ADD COLUMN client_name TEXT NOT NULL DEFAULT ''",
            "barber_id": "ALTER TABLE bookings ADD COLUMN barber_id TEXT NOT NULL DEFAULT 'any'",
            "status": "ALTER TABLE bookings ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
            "confirmation_status": "ALTER TABLE bookings ADD COLUMN confirmation_status TEXT NOT NULL DEFAULT 'pending'",
            "confirmed_at": "ALTER TABLE bookings ADD COLUMN confirmed_at TEXT",
            "attendance_status": "ALTER TABLE bookings ADD COLUMN attendance_status TEXT NOT NULL DEFAULT 'unknown'",
        }
        for col, sql in migrations.items():
            if col not in columns:
                await db.execute(sql)

        await db.execute("DROP INDEX IF EXISTS idx_bookings_slot")
        await db.execute("DROP INDEX IF EXISTS idx_bookings_day_slot")
        await db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_bookings_barber_day_slot
            ON bookings (barber_id, day, slot)
            WHERE status = 'active'
            """
        )

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders_sent (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                slot TEXT NOT NULL,
                kind TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE(user_id, day, slot, kind)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS crm_clients (
                user_id INTEGER PRIMARY KEY,
                client_name TEXT NOT NULL DEFAULT '',
                phone TEXT,
                tg_username TEXT,
                notes TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                noshow_count INTEGER NOT NULL DEFAULT 0,
                last_visit_day TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_crm_clients_phone ON crm_clients(phone)")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_crm_clients_last_visit ON crm_clients(last_visit_day)"
        )
        await db.commit()


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✂️ Записаться", callback_data="menu:services")],
            [InlineKeyboardButton(text="📅 Мои записи", callback_data="menu:my")],
            [InlineKeyboardButton(text="🎁 Бонусы", callback_data="menu:bonus")],
        ]
    )


def services_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{title} · {price}", callback_data=f"service:{code}")]
        for code, (title, price) in SERVICES.items()
    ]
    rows.append([InlineKeyboardButton(text="📍 Контакты", callback_data="menu:contacts")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def days_kb(service_code: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"day:{service_code}:{iso_day}")]
        for iso_day, label in get_days()
    ]
    rows.append([InlineKeyboardButton(text="◀️ К услугам", callback_data="menu:services")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def barbers_kb(service_code: str, iso_day: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=label,
                callback_data=f"barber:{service_code}:{iso_day}:{barber_id}",
            )
        ]
        for barber_id, label in BARBERS.items()
    ]
    rows.append(
        [InlineKeyboardButton(text="◀ К выбору дня", callback_data=f"service:{service_code}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _taken_slots(day: str, barber_id: str) -> set[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        if barber_id == "any":
            query = "SELECT slot FROM bookings WHERE day = ? AND status = 'active'"
            params = (day,)
        else:
            query = (
                "SELECT slot FROM bookings "
                "WHERE day = ? AND status = 'active' AND barber_id IN (?, 'any')"
            )
            params = (day, barber_id)
        async with db.execute(query, params) as cursor:
            return {row[0] for row in await cursor.fetchall()}


async def slots_kb(service_code: str, iso_day: str, barber_id: str) -> InlineKeyboardMarkup:
    taken = await _taken_slots(iso_day, barber_id)
    buttons = [
        InlineKeyboardButton(
            text=slot,
            callback_data=f"book:{service_code}:{iso_day}:{barber_id}:{slot}",
        )
        for slot in SLOTS
        if slot not in taken and is_future_slot(iso_day, slot)
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="◀️ К выбору дня", callback_data=f"service:{service_code}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def reschedule_slots_kb(
    iso_day: str, barber_id: str, old_day: str, old_slot: str
) -> InlineKeyboardMarkup:
    taken = await _taken_slots(iso_day, barber_id)
    buttons = [
        InlineKeyboardButton(text=slot, callback_data=f"resched_slot:{iso_day}:{slot}")
        for slot in SLOTS
        if (iso_day == old_day and slot == old_slot)
        or (slot not in taken and is_future_slot(iso_day, slot))
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append(
        [InlineKeyboardButton(text="◀️ К выбору дня", callback_data=f"resched:{old_day}:{old_slot}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ask_name_kb(user: User | None, service_code: str, iso_day: str) -> InlineKeyboardMarkup:
    rows = []
    if user and user.first_name:
        rows.append(
            [InlineKeyboardButton(text=f"Оставить «{user.first_name}»", callback_data="name:use_tg")]
        )
    rows.append(
        [InlineKeyboardButton(text="◀️ К выбору времени", callback_data=f"day:{service_code}:{iso_day}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reminder_kb(day: str, slot: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Подтвердить визит", callback_data=f"confirm:{day}:{slot}")]
        ]
    )


def attendance_kb(booking_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Пришёл", callback_data=f"attend:{booking_id}:arrived"),
                InlineKeyboardButton(text="Не пришёл", callback_data=f"attend:{booking_id}:noshow"),
            ]
        ]
    )


async def my_bookings_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT day, slot, service, client_name, COALESCE(barber_id, 'any')
            FROM bookings
            WHERE user_id = ? AND status = 'active' AND COALESCE(attendance_status, 'unknown') = 'unknown'
            ORDER BY day, slot
            """,
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()

    if not rows:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✂️ Записаться", callback_data="menu:services")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="menu:home")],
            ]
        )
        return "Активных записей пока нет.", kb

    buttons = [
        [
            InlineKeyboardButton(
                text=f"🔁 {format_day_label(day)} {slot}",
                callback_data=f"resched:{day}:{slot}",
            ),
            InlineKeyboardButton(text="❌", callback_data=f"cancel:{day}:{slot}"),
        ]
        for day, slot, _, _, _ in rows
    ]
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="menu:home")])
    lines = "\n".join(
        f"• {format_day_label(day)} · {slot} — {service} · Мастер: {BARBERS.get(barber_id or 'any', barber_id or 'any')}"
        + (f" ({name})" if name else "")
        for day, slot, service, name, barber_id in rows
    )
    return f"Ваши записи:\n{lines}", InlineKeyboardMarkup(inline_keyboard=buttons)


def _normalize_phone(raw_phone: str | None) -> str:
    if not raw_phone:
        return ""
    digits = "".join(ch for ch in raw_phone if ch.isdigit())
    return f"+{digits}" if digits else ""


async def _upsert_crm_contact(
    user_id: int,
    client_name: str,
    phone: str = "",
    tg_username: str = "",
) -> None:
    now_iso = datetime.now(APP_TZ).isoformat()
    clean_name = (client_name or "").strip()
    clean_phone = _normalize_phone(phone)
    clean_user = (tg_username or "").lstrip("@").strip()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO crm_clients (user_id, client_name, phone, tg_username, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                client_name = CASE
                    WHEN excluded.client_name != '' THEN excluded.client_name
                    ELSE crm_clients.client_name
                END,
                phone = CASE
                    WHEN excluded.phone != '' THEN excluded.phone
                    ELSE crm_clients.phone
                END,
                tg_username = CASE
                    WHEN excluded.tg_username != '' THEN excluded.tg_username
                    ELSE crm_clients.tg_username
                END,
                updated_at = excluded.updated_at
            """,
            (user_id, clean_name, clean_phone, clean_user, now_iso),
        )
        await db.commit()


def _phone_request_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Поделиться контактом", request_contact=True)],
            [KeyboardButton(text="Пропустить")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def _ask_phone_step(
    target_message: Message,
    state: FSMContext,
    user: User | None,
    client_name: str,
) -> None:
    tg_username = (user.username or "").lstrip("@") if user else ""
    await state.update_data(client_name=client_name, tg_username=tg_username)
    await state.set_state(BookingForm.waiting_phone)
    if user:
        await _upsert_crm_contact(user_id=user.id, client_name=client_name, tg_username=tg_username)
    await target_message.answer(
        "Оставьте номер для связи и подтверждения записи — нажмите кнопку ниже или «Пропустить».",
        reply_markup=_phone_request_kb(),
    )


async def finalize_booking(
    *,
    bot: Bot,
    user: User,
    client_name: str,
    service_code: str,
    iso_day: str,
    slot: str,
    barber_id: str = "any",
    redeem_points: int = 0,
) -> tuple[bool, str]:
    service_title, price = SERVICES.get(service_code, ("Стрижка", ""))
    day_label = format_day_label(iso_day)
    barber_key = barber_id if barber_id in BARBERS else "any"

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            if barber_key == "any":
                conflict_q = (
                    "SELECT 1 FROM bookings WHERE day = ? AND slot = ? AND status = 'active' LIMIT 1"
                )
                conflict_p = (iso_day, slot)
            else:
                conflict_q = (
                    "SELECT 1 FROM bookings "
                    "WHERE day = ? AND slot = ? AND status = 'active' AND barber_id IN (?, 'any') LIMIT 1"
                )
                conflict_p = (iso_day, slot, barber_key)

            async with db.execute(conflict_q, conflict_p) as cur_conf:
                if await cur_conf.fetchone():
                    await db.execute("ROLLBACK")
                    return False, "Этот слот уже заняли, выберите другое время."

            cursor = await db.execute(
                """
                INSERT INTO bookings (user_id, client_name, barber_id, service, day, slot, status)
                VALUES (?, ?, ?, ?, ?, ?, 'active')
                """,
                (user.id, client_name, barber_key, service_title, iso_day, slot),
            )
            booking_id = cursor.lastrowid
            await db.commit()
        except sqlite3.IntegrityError:
            await db.execute("ROLLBACK")
            return False, "Этот слот уже заняли, выберите другое время."
        except Exception:
            await db.execute("ROLLBACK")
            raise

    if redeem_points > 0 and booking_id:
        price_num = _parse_service_price(service_code)
        try:
            await redeem_for_booking(
                DB_PATH,
                user.id,
                int(booking_id),
                price_num,
                int(redeem_points),
                max_pct=30,
            )
        except Exception as err:
            logger.warning("Loyalty redeem error for booking=%s: %s", booking_id, err)

    await notify_admin(
        bot,
        "🆕 Новая запись — Blade & Fade\n"
        f"Клиент: {format_client(user, client_name)}\n"
        f"Услуга: {service_title} ({price})\n"
        f"Мастер: {BARBERS.get(barber_key, barber_key)}\n"
        f"Дата: {day_label} ({iso_day})\n"
        f"Время: {slot}",
    )
    return True, f"Готово, {client_name}! Ждём вас: {day_label.lower()} в {slot} ({service_title})."


async def reschedule_booking(
    user_id: int,
    old_day: str,
    old_slot: str,
    new_day: str,
    new_slot: str,
) -> tuple[bool, str, dict | None]:
    if old_day == new_day and old_slot == new_slot:
        return False, "Выбрано то же самое время.", None

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            SELECT id, service, client_name, COALESCE(barber_id, 'any')
            FROM bookings
            WHERE user_id = ? AND day = ? AND slot = ? AND status = 'active'
            """,
            (user_id, old_day, old_slot),
        )
        row = await cur.fetchone()
        if not row:
            await db.execute("ROLLBACK")
            return False, "Исходная запись не найдена.", None

        booking_id, service, client_name, barber_id = row

        if barber_id == "any":
            conflict_q = (
                "SELECT 1 FROM bookings "
                "WHERE day = ? AND slot = ? AND status = 'active' AND id != ? LIMIT 1"
            )
            conflict_p = (new_day, new_slot, booking_id)
        else:
            conflict_q = (
                "SELECT 1 FROM bookings "
                "WHERE day = ? AND slot = ? AND status = 'active' "
                "AND barber_id IN (?, 'any') AND id != ? LIMIT 1"
            )
            conflict_p = (new_day, new_slot, barber_id, booking_id)

        async with db.execute(conflict_q, conflict_p) as cur_conf:
            if await cur_conf.fetchone():
                await db.execute("ROLLBACK")
                return False, "Этот слот уже заняли, выберите другое время.", None

        try:
            await db.execute(
                """
                UPDATE bookings
                SET day = ?, slot = ?, confirmation_status = 'pending', confirmed_at = NULL
                WHERE id = ? AND status = 'active'
                """,
                (new_day, new_slot, booking_id),
            )
            await db.execute(
                "DELETE FROM reminders_sent WHERE user_id = ? AND day = ? AND slot = ?",
                (user_id, old_day, old_slot),
            )
            await db.commit()
        except sqlite3.IntegrityError:
            await db.execute("ROLLBACK")
            return False, "Этот слот уже заняли, выберите другое время.", None

        return (
            True,
            "Запись перенесена.",
            {
                "booking_id": booking_id,
                "service": service,
                "client_name": client_name,
                "barber_id": barber_id,
                "old_day": old_day,
                "old_slot": old_slot,
                "new_day": new_day,
                "new_slot": new_slot,
            },
        )


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Blade & Fade — барбершоп, где всё держится на точном фейде, чистой форме и спокойной атмосфере без спешки.\n\n"
        "Запишитесь онлайн, проверьте визиты и следите за бонусами в пару касаний.\n\n"
        "Выберите действие ниже:",
        reply_markup=main_menu_kb(),
    )


@dp.message(Command("today"))
async def cmd_today_attendance(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id, message.chat.id):
        await message.answer(UI_MESSAGES["no_rights"])
        return

    today_iso = datetime.now(APP_TZ).date().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT id, slot, client_name, user_id, service, COALESCE(barber_id, 'any') AS barber_id,
                   COALESCE(confirmation_status, 'pending') AS confirmation_status,
                   COALESCE(attendance_status, 'unknown') AS attendance_status
            FROM bookings
            WHERE day = ? AND status = 'active'
            ORDER BY slot ASC, id ASC
            """,
            (today_iso,),
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        await message.answer(f"На {today_iso} активных записей нет.")
        return

    await message.answer(f"Записи на {today_iso} ({len(rows)}):")
    for r in rows:
        barber = BARBERS.get(r["barber_id"], r["barber_id"])
        client = r["client_name"] or f"ID {r['user_id']}"
        await message.answer(
            f"#{r['id']} • <b>{r['slot']}</b> — {client}\n"
            f"Услуга: {r['service']} | Мастер: {barber}\n"
            f"Подтверждение: {r['confirmation_status']} | Явка: {r['attendance_status']}",
            parse_mode="HTML",
            reply_markup=attendance_kb(r["id"]),
        )


@dp.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id, message.chat.id):
        await message.answer(UI_MESSAGES["no_rights"])
        return

    try:
        backup_path = await create_sqlite_backup()
        await message.answer(f"Резервная копия создана: <code>{backup_path}</code>", parse_mode="HTML")
    except Exception as err:
        logger.exception("Ошибка ручного бэкапа")
        await message.answer(f"Не удалось создать бэкап: {err}")


@dp.message(Command("export_clients"))
async def cmd_export_clients(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id, message.chat.id):
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT
                COALESCE(c.user_id, b.user_id, lp.user_id) AS user_id,
                COALESCE(NULLIF(c.client_name, ''), b.last_name, '') AS client_name,
                COALESCE(c.phone, '') AS phone,
                COALESCE(c.tg_username, '') AS tg_username,
                COALESCE(lp.completed_visits, 0) AS completed_visits,
                COALESCE(lp.points, 0) AS points,
                COALESCE(c.noshow_count, 0) AS noshow_count,
                COALESCE(c.last_visit_day, '') AS last_visit_day,
                COALESCE(c.tags, '') AS tags,
                COALESCE(c.notes, '') AS notes
            FROM crm_clients c
            LEFT JOIN loyalty_profiles lp ON lp.user_id = c.user_id
            LEFT JOIN (
                SELECT user_id, client_name AS last_name
                FROM bookings
                WHERE id IN (SELECT MAX(id) FROM bookings GROUP BY user_id)
            ) b ON b.user_id = c.user_id
            UNION
            SELECT
                b.user_id,
                COALESCE(b.last_name, '') AS client_name,
                '' AS phone,
                '' AS tg_username,
                COALESCE(lp.completed_visits, 0) AS completed_visits,
                COALESCE(lp.points, 0) AS points,
                0 AS noshow_count,
                '' AS last_visit_day,
                '' AS tags,
                '' AS notes
            FROM (
                SELECT user_id, client_name AS last_name
                FROM bookings
                WHERE id IN (SELECT MAX(id) FROM bookings GROUP BY user_id)
            ) b
            LEFT JOIN crm_clients c ON c.user_id = b.user_id
            LEFT JOIN loyalty_profiles lp ON lp.user_id = b.user_id
            WHERE c.user_id IS NULL
            ORDER BY completed_visits DESC, user_id ASC
            """
        )
        rows = await cursor.fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([
        "user_id",
        "client_name",
        "phone",
        "tg_username",
        "completed_visits",
        "points",
        "noshow_count",
        "last_visit_day",
        "tags",
        "notes",
    ])
    for r in rows:
        writer.writerow([
            r["user_id"],
            r["client_name"],
            r["phone"],
            r["tg_username"],
            r["completed_visits"],
            r["points"],
            r["noshow_count"],
            r["last_visit_day"],
            r["tags"],
            r["notes"],
        ])

    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    doc = BufferedInputFile(data, filename="blade_crm_clients.csv")
    await message.answer_document(doc, caption=f"Выгрузка клиентов: {len(rows)} строк")


@dp.callback_query(F.data.startswith("confirm:"))
async def cb_confirm_booking(callback: CallbackQuery) -> None:
    if not callback.from_user:
        return
    raw = callback.data or ""
    parts = raw.split(":")
    if len(parts) == 3:
        _, day, slot = parts
    elif len(parts) == 4:
        _, day, slot_h, slot_m = parts
        slot = f"{slot_h}:{slot_m}"
    else:
        try:
            await callback.answer(UI_MESSAGES["invalid_input"], show_alert=True)
        except Exception:
            pass
        return

    now_iso = datetime.now(APP_TZ).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            UPDATE bookings
            SET confirmation_status = 'confirmed', confirmed_at = ?
            WHERE user_id = ? AND day = ? AND slot = ? AND status = 'active'
            """,
            (now_iso, callback.from_user.id, day, slot),
        )
        await db.commit()

    if cur.rowcount == 0:
        try:
            await callback.answer(UI_MESSAGES["not_found"], show_alert=True)
        except Exception:
            pass
        return

    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    try:
        await callback.answer("Запись подтверждена.")
    except Exception:
        pass


@dp.callback_query(F.data.startswith("attend:"))
async def cb_set_attendance(callback: CallbackQuery) -> None:
    chat_id = callback.message.chat.id if callback.message else 0
    if not callback.from_user or not is_admin(callback.from_user.id, chat_id):
        try:
            await callback.answer(UI_MESSAGES["no_rights"], show_alert=True)
        except Exception:
            pass
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        return
    _, booking_id_raw, status_val = parts
    try:
        booking_id = int(booking_id_raw)
    except ValueError:
        return
    if status_val not in ("arrived", "noshow"):
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT user_id, day, service FROM bookings WHERE id = ?",
            (booking_id,),
        ) as cur_info:
            booking_row = await cur_info.fetchone()

        if not booking_row:
            await db.execute("ROLLBACK")
            try:
                await callback.answer(UI_MESSAGES["not_found"], show_alert=True)
            except Exception:
                pass
            return

        await db.execute(
            "UPDATE bookings SET attendance_status = ? WHERE id = ?",
            (status_val, booking_id),
        )
        now_iso = datetime.now(APP_TZ).isoformat()
        if status_val == "arrived":
            await db.execute(
                """
                INSERT INTO crm_clients (user_id, last_visit_day, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    last_visit_day = excluded.last_visit_day,
                    updated_at = excluded.updated_at
                """,
                (booking_row["user_id"], booking_row["day"], now_iso),
            )
        elif status_val == "noshow":
            await db.execute(
                """
                INSERT INTO crm_clients (user_id, noshow_count, updated_at)
                VALUES (?, 1, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    noshow_count = crm_clients.noshow_count + 1,
                    updated_at = excluded.updated_at
                """,
                (booking_row["user_id"], now_iso),
            )
        await db.commit()

    if status_val == "arrived":
        try:
            price = _parse_service_price(booking_row["service"])
            res = await accrue_for_booking(DB_PATH, booking_id, price)
            if res.get("accrued"):
                logging.getLogger("loyalty").info("Accrued booking=%s res=%s", booking_id, res)
        except Exception as err:
            logging.getLogger("loyalty").warning("Loyalty accrue error: %s", err)

        if status_val == "arrived" and callback.message:
            try:
                user_id = int(booking_row["user_id"])
                price = _parse_service_price(booking_row["service"])
                profile = await get_loyalty_profile(DB_PATH, user_id)
                points = int(profile.get("points", 0))
                if points > 0 and price > 0:
                    await callback.message.answer(
                        f"Запись #{booking_id} ({price}): у клиента {points} баллов. Списать при закрытии?",
                        reply_markup=redeem_kb(booking_id),
                    )
            except Exception as err:
                logging.getLogger("loyalty").warning("Loyalty redeem prompt error: %s", err)

    if callback.message:
        try:
            label = ATTENDANCE_LABELS.get(status_val, status_val)
            base_text = callback.message.text or callback.message.caption or ""
            if base_text and "Статус:" not in base_text:
                await callback.message.edit_text(f"{base_text}\n\nСтатус: {label}", reply_markup=None)
            else:
                await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    try:
        await callback.answer(
            "Отмечено: клиент пришёл" if status_val == "arrived" else "Отмечено: неявка"
        )
    except Exception:
        pass



def redeem_kb(booking_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Списать макс. (30%)", callback_data=f"redeem:{booking_id}:max30"),
                InlineKeyboardButton(text="Списать 100", callback_data=f"redeem:{booking_id}:100"),
            ],
            [
                InlineKeyboardButton(text="Без списания", callback_data=f"redeem:{booking_id}:skip"),
            ],
        ]
    )


@dp.callback_query(F.data.startswith("redeem:"))
async def cb_redeem_booking(callback: CallbackQuery) -> None:
    chat_id = callback.message.chat.id if callback.message else 0
    if not callback.from_user or not is_admin(callback.from_user.id, chat_id):
        try:
            await callback.answer(UI_MESSAGES["no_rights"], show_alert=True)
        except Exception:
            pass
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        return
    _, booking_id_raw, mode = parts
    try:
        booking_id = int(booking_id_raw)
    except ValueError:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT user_id, service FROM bookings WHERE id = ?",
            (booking_id,),
        )
        row = await cur.fetchone()
    if not row:
        try:
            await callback.answer(UI_MESSAGES["not_found"], show_alert=True)
        except Exception:
            pass
        return

    user_id = int(row["user_id"])
    service_price = _parse_service_price(row["service"])

    if mode == "skip":
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.message.answer(f"Запись #{booking_id}: списание баллов пропущено.")
        try:
            await callback.answer("Без списания")
        except Exception:
            pass
        return

    profile = await get_loyalty_profile(DB_PATH, user_id)
    available = int(profile.get("points", 0))
    max_by_pct = int(service_price * 0.30)
    requested = min(available, max_by_pct) if mode == "max30" else 100

    res = await redeem_for_booking(
        DB_PATH,
        user_id=user_id,
        booking_id=booking_id,
        service_price=service_price,
        requested_points=requested,
        max_pct=30,
    )

    if res.get("redeemed"):
        spent = int(res.get("points_redeemed", res.get("redeemed_points", requested)))
        new_balance = int(res.get("balance", max(0, available - spent)))
        final_price = max(0, service_price - spent)
        msg = (
            f"Запись #{booking_id}: списано {spent} баллов.\n"
            f"Новый баланс: {new_balance} | К оплате: {final_price}"
        )
    elif res.get("reason") == "already_redeemed":
        msg = f"Запись #{booking_id}: баллы уже были списаны ранее."
    else:
        msg = f"Запись #{booking_id}: не удалось списать ({res.get('reason', 'check_balance')})."

    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer(msg)
    try:
        await callback.answer("Готово")
    except Exception:
        pass

@dp.callback_query(F.data == "menu:home")
async def cb_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            "Blade & Fade — барбершоп, где всё держится на точном фейде, чистой форме и спокойной атмосфере без спешки.\n\n"
            "Запишитесь онлайн, проверьте визиты и следите за бонусами в пару касаний.\n\n"
            "Выберите действие ниже:",
            reply_markup=main_menu_kb(),
        )
    await callback.answer()


@dp.callback_query(F.data == "menu:contacts")
async def cb_contacts(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text_body = (
        "📍 Контакты — Blade & Fade\n\n"
        f"Адрес: {SHOP_ADDRESS}\n"
        f"Часы работы: {SHOP_HOURS}\n"
        f"Телефон: {SHOP_PHONE}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗺 Открыть карту", url=SHOP_MAP_URL)],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="menu:home")],
        ]
    )
    if callback.message:
        await callback.message.edit_text(text_body, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "menu:services")
async def cb_services(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        await callback.message.edit_text("Выберите услугу:", reply_markup=services_kb())
    await callback.answer()


@dp.callback_query(F.data.startswith("service:"))
async def cb_service_days(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    service_code = (callback.data or "").split(":", 1)[1]
    service_title, price = SERVICES.get(service_code, ("Стрижка", ""))
    if callback.message:
        await callback.message.edit_text(
            f"{service_title} ({price}). Выберите день:",
            reply_markup=days_kb(service_code),
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("day:"))
async def cb_day_slots(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    _, service_code, iso_day = (callback.data or "").split(":", 2)
    service_title, _ = SERVICES.get(service_code, ("Стрижка", ""))
    kb = barbers_kb(service_code, iso_day)
    text = f"{service_title} · {format_day_label(iso_day)}. Выберите мастера:"
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("barber:"))
async def cb_barber_slots(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    _, service_code, iso_day, barber_id = (callback.data or "").split(":", 3)
    if barber_id not in BARBERS:
        barber_id = "any"
    service_title, _ = SERVICES.get(service_code, ("Стрижка", ""))
    barber_label = BARBERS[barber_id]
    kb = await slots_kb(service_code, iso_day, barber_id)
    text = (
        f"На {format_day_label(iso_day).lower()} у мастера «{barber_label}» свободных слотов нет."
        if len(kb.inline_keyboard) == 1
        else f"{service_title} · {barber_label} · {format_day_label(iso_day)}. Выберите время:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("book:"))
async def cb_ask_name(callback: CallbackQuery, state: FSMContext) -> None:
    _, service_code, iso_day, barber_id, slot = (callback.data or "").split(":", 4)
    if barber_id not in BARBERS:
        barber_id = "any"
    service_title, _ = SERVICES.get(service_code, ("Стрижка", ""))
    day_label = format_day_label(iso_day)

    await state.set_state(BookingForm.waiting_name)
    await state.update_data(
        service_code=service_code,
        iso_day=iso_day,
        barber_id=barber_id,
        slot=slot,
    )

    if callback.message:
        await callback.message.edit_text(
            f"{service_title} · {day_label}, {slot}\n\n"
            "Как к вам обращаться? Напишите имя сообщением или нажмите кнопку ниже:",
            reply_markup=ask_name_kb(callback.from_user, service_code, iso_day),
        )
    await callback.answer()


@dp.callback_query(BookingForm.waiting_name, F.data == "name:use_tg")
async def cb_use_tg_name(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data or not callback.from_user:
        await callback.answer()
        return
    client_name = (callback.from_user.first_name or "Клиент").strip()
    await callback.answer()
    if callback.message:
        await _ask_phone_step(
            target_message=callback.message,
            state=state,
            user=callback.from_user,
            client_name=client_name,
        )


@dp.message(BookingForm.waiting_name)
async def msg_enter_name(message: Message, state: FSMContext) -> None:
    client_name = (message.text or "").strip()
    if len(client_name) < 2 or len(client_name) > 50:
        await message.answer(
            "Введите имя (от 2 до 50 символов). Чтобы выйти, отправьте /start."
        )
        return
    await _ask_phone_step(
        target_message=message,
        state=state,
        user=message.from_user,
        client_name=client_name,
    )


async def _complete_booking_from_state(message: Message, state: FSMContext, user: User) -> None:
    data = await state.get_data()
    client_name = (data.get("client_name") or user.first_name or "Клиент").strip()
    service_code = data["service_code"]
    iso_day = data["iso_day"]
    slot = data["slot"]
    barber_id = data.get("barber_id", "any")
    redeem_points = int(data.get("redeem_points", 0) or 0)

    await state.clear()
    ok, text = await finalize_booking(
        bot=message.bot,
        user=user,
        client_name=client_name,
        service_code=service_code,
        iso_day=iso_day,
        slot=slot,
        barber_id=barber_id,
        redeem_points=redeem_points,
    )
    if ok:
        await message.answer(text, reply_markup=main_menu_kb())
    else:
        service_title, _ = SERVICES.get(service_code, ("Стрижка", ""))
        await message.answer(
            f"{text}\n{service_title} · {format_day_label(iso_day)}. Выберите время:",
            reply_markup=await slots_kb(service_code, iso_day, barber_id),
        )


@dp.message(BookingForm.waiting_phone, F.contact)
async def msg_contact_shared(message: Message, state: FSMContext) -> None:
    contact = message.contact
    user = message.from_user
    if not user:
        return
    if contact and contact.user_id and contact.user_id != user.id:
        await message.answer("Пожалуйста, нажмите кнопку и отправьте свой контакт.")
        return

    data = await state.get_data()
    client_name = (data.get("client_name") or user.first_name or "Клиент").strip()
    tg_username = (user.username or data.get("tg_username") or "").lstrip("@")
    phone = _normalize_phone(contact.phone_number if contact else "")
    await _upsert_crm_contact(
        user_id=user.id,
        client_name=client_name,
        phone=phone,
        tg_username=tg_username,
    )
    await message.answer("Контакт сохранён.", reply_markup=ReplyKeyboardRemove())
    await _complete_booking_from_state(message, state, user)


@dp.message(BookingForm.waiting_phone, F.text == "Пропустить")
async def msg_contact_skipped(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user:
        return
    data = await state.get_data()
    client_name = (data.get("client_name") or user.first_name or "Клиент").strip()
    tg_username = (user.username or data.get("tg_username") or "").lstrip("@")
    if tg_username:
        await _upsert_crm_contact(user_id=user.id, client_name=client_name, tg_username=tg_username)
    await message.answer("Ок, шаг пропущен.", reply_markup=ReplyKeyboardRemove())
    await _complete_booking_from_state(message, state, user)


@dp.callback_query(F.data == "menu:my")
async def cb_my_bookings(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not callback.from_user:
        return
    text, kb = await my_bookings_view(callback.from_user.id)
    if callback.message:
        try:
            _lp = await get_loyalty_profile(DB_PATH, callback.from_user.id)
            _loyalty_txt = format_loyalty_block(_lp)
        except Exception:
            _loyalty_txt = ""
        _body = f"{text}\n\n{_loyalty_txt}" if _loyalty_txt else text
        await callback.message.edit_text(_body, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("resched:"))
async def cb_reschedule_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user:
        return
    _, old_day, old_slot = (callback.data or "").split(":", 2)
    user_id = callback.from_user.id

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT service, COALESCE(barber_id, 'any')
            FROM bookings
            WHERE user_id = ? AND day = ? AND slot = ? AND status = 'active'
            """,
            (user_id, old_day, old_slot),
        ) as cursor:
            row = await cursor.fetchone()

    if not row:
        try:
            await callback.answer(UI_MESSAGES["not_found"], show_alert=True)
        except Exception:
            pass
        return

    service_title, barber_id = row
    await state.set_state(RescheduleStates.waiting_day)
    await state.update_data(
        old_day=old_day,
        old_slot=old_slot,
        barber_id=barber_id,
        service_title=service_title,
    )

    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"resched_day:{iso_day}")]
        for iso_day, label in get_days()
    ]
    rows.append([InlineKeyboardButton(text="◀️ К записям", callback_data="menu:my")])

    if callback.message:
        await callback.message.edit_text(
            f"Перенос записи ({service_title} · мастер: {BARBERS.get(barber_id, barber_id)}).\n"
            f"Текущее время: {format_day_label(old_day)} {old_slot}.\n"
            "Выберите новый день:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    await callback.answer()


@dp.callback_query(RescheduleStates.waiting_day, F.data.startswith("resched_day:"))
async def cb_reschedule_pick_day(callback: CallbackQuery, state: FSMContext) -> None:
    new_day = (callback.data or "").split(":", 1)[1]
    data = await state.get_data()
    old_day = data["old_day"]
    old_slot = data["old_slot"]
    barber_id = data["barber_id"]

    await state.set_state(RescheduleStates.waiting_slot)
    await state.update_data(new_day=new_day)

    kb = await reschedule_slots_kb(new_day, barber_id, old_day, old_slot)
    if callback.message:
        await callback.message.edit_text(
            f"Перенос на {format_day_label(new_day)} (мастер: {BARBERS.get(barber_id, barber_id)}). Выберите время:",
            reply_markup=kb,
        )
    await callback.answer()


@dp.callback_query(RescheduleStates.waiting_slot, F.data.startswith("resched_slot:"))
async def cb_reschedule_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.from_user:
        return
    _, new_day, new_slot = (callback.data or "").split(":", 2)
    data = await state.get_data()
    old_day = data["old_day"]
    old_slot = data["old_slot"]

    user = callback.from_user
    ok, msg, info = await reschedule_booking(user.id, old_day, old_slot, new_day, new_slot)
    await state.clear()

    if not ok or not info:
        try:
            await callback.answer(msg, show_alert=True)
        except Exception:
            pass
        text, kb = await my_bookings_view(user.id)
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb)
        return

    barber_label = BARBERS.get(info["barber_id"], info["barber_id"])
    service_code = SERVICE_CODE_BY_TITLE.get(info["service"], "")
    price = SERVICES[service_code][1] if service_code in SERVICES else ""
    price_part = f" ({price})" if price else ""

    await notify_admin(
        bot,
        "🔁 Перенос записи — Blade & Fade\n"
        f"Клиент: {format_client(user, info['client_name'] or (user.full_name or 'Клиент'))}\n"
        f"Услуга: {info['service']}{price_part}\n"
        f"Мастер: {barber_label}\n"
        f"Было: {format_day_label(old_day)} ({old_day}) в {old_slot}\n"
        f"Стало: {format_day_label(new_day)} ({new_day}) в {new_slot}",
    )

    try:
        await callback.answer("Запись перенесена!")
    except Exception:
        pass
    text, kb = await my_bookings_view(user.id)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("cancel:"))
async def cb_cancel_slot(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user:
        return
    _, iso_day, slot = (callback.data or "").split(":", 2)
    user = callback.from_user

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            """
            SELECT service, client_name
            FROM bookings
            WHERE user_id = ? AND day = ? AND slot = ? AND status = 'active'
            """,
            (user.id, iso_day, slot),
        ) as cursor:
            row = await cursor.fetchone()

        cursor = await db.execute(
            """
            UPDATE bookings
            SET status = 'cancelled'
            WHERE user_id = ? AND day = ? AND slot = ? AND status = 'active'
            """,
            (user.id, iso_day, slot),
        )
        await db.execute(
            "DELETE FROM reminders_sent WHERE user_id = ? AND day = ? AND slot = ?",
            (user.id, iso_day, slot),
        )
        await db.commit()
        updated = cursor.rowcount

    day_label = format_day_label(iso_day)
    if updated:
        try:
            await callback.answer(f"Запись на {day_label.lower()} {slot} отменена.")
        except Exception:
            pass
        service_title = row[0] if row else "не указана"
        saved_name = row[1] if row and row[1] else (user.full_name or "Клиент")
        await notify_admin(
            bot,
            "❌ Отмена записи — Blade & Fade\n"
            f"Клиент: {format_client(user, saved_name)}\n"
            f"Услуга: {service_title}\n"
            f"Дата: {day_label} ({iso_day})\n"
            f"Время: {slot}",
        )
    else:
        try:
            await callback.answer(UI_MESSAGES["already_cancelled"], show_alert=True)
        except Exception:
            pass

    text, kb = await my_bookings_view(user.id)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


async def reminders_worker(bot: Bot, poll_interval: int = 60) -> None:
    while True:
        try:
            now = datetime.now(APP_TZ)
            if not is_quiet_hours(now):
                async with aiosqlite.connect(DB_PATH) as db:
                    cur = await db.execute(
                        """
                        SELECT user_id, client_name, service, day, slot,
                               COALESCE(barber_id, 'any'),
                               COALESCE(confirmation_status, 'pending')
                        FROM bookings
                        WHERE status = 'active'
                        """
                    )
                    rows = await cur.fetchall()

                    for user_id, client_name, service, day, slot, barber_id, conf_status in rows:
                        try:
                            visit_dt = datetime.fromisoformat(f"{day}T{slot}:00").replace(tzinfo=APP_TZ)
                        except ValueError:
                            continue

                        seconds_left = (visit_dt - now).total_seconds()
                        if seconds_left <= 0:
                            continue

                        for kind, min_sec, max_sec, label in REMINDER_WINDOWS:
                            if not (min_sec < seconds_left <= max_sec):
                                continue

                            check = await db.execute(
                                """
                                SELECT 1 FROM reminders_sent
                                WHERE user_id = ? AND day = ? AND slot = ? AND kind = ?
                                """,
                                (user_id, day, slot, kind),
                            )
                            if await check.fetchone():
                                continue

                            barber_label = BARBERS.get(barber_id, barber_id)
                            name_part = f"{client_name}, " if client_name else ""
                            text = (
                                f"⏰ Напоминание — Blade & Fade\n"
                                f"{name_part}ждём вас {label}: {format_day_label(day).lower()} в {slot}\n"
                                f"Услуга: {service} · Мастер: {barber_label}"
                            )
                            reply_markup = reminder_kb(day, slot) if conf_status != "confirmed" else None
                            try:
                                await bot.send_message(
                                    chat_id=user_id,
                                    text=text,
                                    reply_markup=reply_markup,
                                )
                            except Exception:
                                logger.exception(
                                    "Не удалось отправить напоминание %s пользователю %s",
                                    kind,
                                    user_id,
                                )
                                continue

                            await db.execute(
                                """
                                INSERT OR IGNORE INTO reminders_sent (user_id, day, slot, kind, sent_at)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                (user_id, day, slot, kind, now.isoformat()),
                            )
                            await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка в цикле фоновых напоминаний")

        await asyncio.sleep(poll_interval)


async def backup_worker(interval_sec: int = BACKUP_INTERVAL_SEC) -> None:
    while True:
        await asyncio.sleep(max(60, interval_sec))
        try:
            backup_path = await create_sqlite_backup()
            logger.info("Автобэкап SQLite создан: %s", backup_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка автобэкапа SQLite")


async def _render_bonus_text(user_id: int) -> str:
    profile = await get_loyalty_profile(DB_PATH, user_id)
    block = format_loyalty_block(profile)
    history = await get_loyalty_history(DB_PATH, user_id, limit=12)
    nonzero = [row for row in history if int(row[1]) != 0][:8]
    if not nonzero:
        return f"{block}\n\nИстория операций пока пуста."
    lines = ["", "<b>Последние операции:</b>"]
    for booking_id, delta, reason, created_at in nonzero:
        delta_i = int(delta)
        sign = "+" if delta_i > 0 else ""
        label = (
            "Кэшбэк за визит"
            if reason == "arrived_cashback"
            else "Списание при записи"
            if reason == "redeem_booking"
            else reason
        )
        b_part = f" · #{booking_id}" if booking_id else ""
        lines.append(f"• {sign}{delta_i} б. — {label}{b_part} ({created_at})")
    return block + "\n".join(lines)


@dp.message(Command("bonus"))
async def cmd_bonus(message: Message) -> None:
    if not message.from_user:
        return
    text = await _render_bonus_text(message.from_user.id)
    await message.answer(text, parse_mode="HTML")


@dp.callback_query(F.data == "menu:bonus")
async def cb_menu_bonus(callback: CallbackQuery) -> None:
    if not callback.from_user:
        return
    text = await _render_bonus_text(callback.from_user.id)
    if callback.message:
        await callback.message.answer(text, parse_mode="HTML")
    await callback.answer()


async def main() -> None:
    await init_loyalty_tables(DB_PATH)
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    reminder_task = asyncio.create_task(reminders_worker(bot))
    backup_task = asyncio.create_task(backup_worker())
    try:
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        backup_task.cancel()
        await asyncio.gather(reminder_task, backup_task, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
