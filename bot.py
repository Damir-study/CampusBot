"""
Telegram Task & Reminder Bot for Groups
Запуск одним файлом: python bot.py
"""

import argparse
import asyncio
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Optional, Tuple
import zoneinfo

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from dotenv import load_dotenv

# Загрузка переменных окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("task_bot")

# Конфигурация
DB_PATH = Path(os.getenv("DB_PATH", "tasks.db"))
DEFAULT_TZ_NAME = os.getenv("TIMEZONE", "Europe/Moscow")

try:
    BOT_TZ = zoneinfo.ZoneInfo(DEFAULT_TZ_NAME)
except Exception:
    logger.warning("Не удалось загрузить таймзону %s, используется UTC", DEFAULT_TZ_NAME)
    BOT_TZ = zoneinfo.ZoneInfo("UTC")

DAYS_MAP = {
    "пн": 0, "понедельник": 0,
    "вт": 1, "вторник": 1,
    "ср": 2, "среда": 2, "среду": 2,
    "чт": 3, "четверг": 3,
    "пт": 4, "пятница": 4, "пятницу": 4,
    "сб": 5, "суббота": 5, "субботу": 5,
    "вс": 6, "воскресенье": 6,
}

RECURRENCE_DAYS_DESC = {
    0: "каждый понедельник",
    1: "каждый вторник",
    2: "каждую среду",
    3: "каждый четверг",
    4: "каждую пятницу",
    5: "каждую субботу",
    6: "каждое воскресенье",
}


# ============================================================================
# РАБОТА С БАЗОЙ ДАННЫХ (SQLite)
# ============================================================================

from contextlib import contextmanager


@contextmanager
def db_session():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Инициализация и автоматическая миграция таблиц базы данных."""
    with db_session() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                assignee TEXT,
                creator_id INTEGER NOT NULL,
                creator_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                remind_at TEXT,
                is_completed INTEGER DEFAULT 0,
                is_reminded INTEGER DEFAULT 0,
                completed_at TEXT,
                completed_by TEXT,
                is_recurring INTEGER DEFAULT 0,
                recurrence_rule TEXT
            )
        """)
        # Миграция для ранее созданных баз
        for col, col_type in [("is_recurring", "INTEGER DEFAULT 0"), ("recurrence_rule", "TEXT")]:
            try:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError:
                pass  # Колонка уже существует

        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_active ON tasks (chat_id, is_completed)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders ON tasks (is_completed, is_reminded, remind_at)")
    logger.info("База данных готова к работе: %s", DB_PATH.resolve())


def db_add_task(
    chat_id: int,
    text: str,
    assignee: Optional[str],
    creator_id: int,
    creator_name: str,
    remind_at: Optional[datetime],
    is_recurring: int = 0,
    recurrence_rule: Optional[str] = None,
) -> int:
    now_iso = datetime.now(BOT_TZ).isoformat()
    remind_iso = remind_at.isoformat() if remind_at else None

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO tasks (
                chat_id, text, assignee, creator_id, creator_name,
                created_at, remind_at, is_recurring, recurrence_rule
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                text,
                assignee,
                creator_id,
                creator_name,
                now_iso,
                remind_iso,
                is_recurring,
                recurrence_rule,
            ),
        )
        return cur.lastrowid


def db_get_task(task_id: int) -> Optional[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return cur.fetchone()


def db_get_active_tasks(chat_id: int) -> list[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ? AND is_completed = 0
            ORDER BY
                is_recurring DESC,
                CASE WHEN remind_at IS NULL THEN 1 ELSE 0 END,
                remind_at ASC,
                id ASC
            """,
            (chat_id,),
        )
        return cur.fetchall()


def db_get_my_tasks(chat_id: int, username: Optional[str]) -> list[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        if username:
            user_tag = f"@{username.lstrip('@')}"
            cur.execute(
                """
                SELECT * FROM tasks
                WHERE chat_id = ? AND is_completed = 0 AND (assignee = ? OR assignee IS NULL)
                ORDER BY
                    is_recurring DESC,
                    CASE WHEN remind_at IS NULL THEN 1 ELSE 0 END,
                    remind_at ASC,
                    id ASC
                """,
                (chat_id, user_tag),
            )
        else:
            cur.execute(
                """
                SELECT * FROM tasks
                WHERE chat_id = ? AND is_completed = 0
                ORDER BY id ASC
                """,
                (chat_id,),
            )
        return cur.fetchall()


def db_complete_task(task_id: int, completed_by: str) -> Tuple[bool, bool, Optional[datetime]]:
    """
    Завершение задачи.
    Возвращает (success, is_recurring, next_run_dt).
    Для повторяющихся задач планирует следующее повторение и не закрывает задачу насовсем.
    """
    task = db_get_task(task_id)
    if not task or task["is_completed"]:
        return False, False, None

    now = datetime.now(BOT_TZ)
    now_iso = now.isoformat()

    if task["is_recurring"] and task["recurrence_rule"]:
        next_run = calc_next_run_from_rule(task["recurrence_rule"], now)
        next_iso = next_run.isoformat()
        with db_session() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE tasks
                SET remind_at = ?, is_reminded = 0, completed_at = ?, completed_by = ?
                WHERE id = ?
                """,
                (next_iso, now_iso, completed_by, task_id),
            )
            return True, True, next_run
    else:
        with db_session() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE tasks
                SET is_completed = 1, completed_at = ?, completed_by = ?
                WHERE id = ? AND is_completed = 0
                """,
                (now_iso, completed_by, task_id),
            )
            return True, False, None


def db_assign_task(task_id: int, new_assignee: str) -> bool:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE tasks SET assignee = ? WHERE id = ? AND is_completed = 0",
            (new_assignee, task_id),
        )
        return cur.rowcount > 0


def db_delete_task(task_id: int) -> bool:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def db_update_remind(task_id: int, new_remind_at: datetime) -> bool:
    remind_iso = new_remind_at.isoformat()
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE tasks
            SET remind_at = ?, is_reminded = 0
            WHERE id = ? AND is_completed = 0
            """,
            (remind_iso, task_id),
        )
        return cur.rowcount > 0


def db_get_pending_reminders(now_dt: datetime) -> list[sqlite3.Row]:
    now_iso = now_dt.isoformat()
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE is_completed = 0
              AND is_reminded = 0
              AND remind_at IS NOT NULL
              AND remind_at <= ?
            ORDER BY remind_at ASC
            """,
            (now_iso,),
        )
        return cur.fetchall()


def db_mark_reminded(task_id: int):
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE tasks SET is_reminded = 1 WHERE id = ?", (task_id,))


def db_get_recent_completed(chat_id: int, limit: int = 5) -> list[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ? AND completed_at IS NOT NULL
            ORDER BY completed_at DESC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        return cur.fetchall()


# ============================================================================
# РАСЧЕТ И ПАРСИНГ РЕГУЛЯРНЫХ (ПОСТОЯННЫХ) ЗАДАЧ
# ============================================================================

def calc_next_weekly(target_weekday: int, hour: int, minute: int, current_dt: datetime) -> datetime:
    """Вычисляет следующий день недели (0=пн ... 6=вс) в указанное время."""
    days_ahead = target_weekday - current_dt.weekday()
    candidate = current_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if days_ahead < 0 or (days_ahead == 0 and candidate <= current_dt):
        days_ahead += 7
    return candidate + timedelta(days=days_ahead)


def calc_next_daily(hour: int, minute: int, current_dt: datetime) -> datetime:
    candidate = current_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= current_dt:
        candidate += timedelta(days=1)
    return candidate


def calc_next_run_from_rule(rule: str, current_dt: datetime) -> datetime:
    """Вычисляет дату следующего запуска по правилу повторения."""
    parts = rule.split(":")
    if parts[0] == "weekly":
        target_day = int(parts[1])
        hour = int(parts[2])
        minute = int(parts[3])
        # При завершении задачи сегодня ищем следующее появление через 7 дней
        days_ahead = target_day - current_dt.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        return (current_dt + timedelta(days=days_ahead)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
    elif parts[0] == "daily":
        hour = int(parts[1])
        minute = int(parts[2])
        return (current_dt + timedelta(days=1)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
    return current_dt + timedelta(days=7)


def format_recurrence_rule(rule: Optional[str]) -> str:
    if not rule:
        return ""
    parts = rule.split(":")
    if parts[0] == "weekly":
        day_idx = int(parts[1])
        desc = RECURRENCE_DAYS_DESC.get(day_idx, "каждую неделю")
        time_str = f"{int(parts[2]):02d}:{int(parts[3]):02d}"
        return f"{desc} в {time_str}"
    elif parts[0] == "daily":
        time_str = f"{int(parts[1]):02d}:{int(parts[2]):02d}"
        return f"каждый день в {time_str}"
    return rule


def parse_recurring_phrase(text: str, now: datetime) -> Optional[Tuple[str, str, datetime]]:
    """
    Распознает постоянное повторение:
    - "каждую субботу в 12:00", "каждый понедельник 10:00", "каждый день 20:00"
    Возвращает (очищенный_текст, rule_str, first_run_dt) или None.
    """
    pattern = (
        r'\bкажд(?:ый|ую|ое|ые)\s+'
        r'(день|понедельник|пн|вторник|вт|среду|среда|ср|четверг|чт|пятницу|пятница|пт|субботу|суббота|сб|воскресенье|вс)'
        r'\s+(?:в\s+)?(\d{1,2})[:.](\d{2})\b'
    )
    m = re.search(pattern, text, re.IGNORECASE)
    if m:
        period = m.group(1).lower()
        hh = int(m.group(2))
        mm = int(m.group(3))
        cleaned = (text[:m.start()] + " " + text[m.end():]).strip()

        if period == "день":
            rule = f"daily:{hh:02d}:{mm:02d}"
            first_run = calc_next_daily(hh, mm, now)
        else:
            day_idx = DAYS_MAP[period]
            rule = f"weekly:{day_idx}:{hh:02d}:{mm:02d}"
            first_run = calc_next_weekly(day_idx, hh, mm, now)

        return cleaned, rule, first_run

    return None


# ============================================================================
# ПАРСЕР ДАТЫ И ПАРАМЕТРОВ ЗАДАЧИ
# ============================================================================

def parse_datetime_russian(raw_time_str: str, now: datetime) -> Optional[Tuple[str, datetime]]:
    """Распознает русские конструкции времени в строке."""
    text = raw_time_str

    # 1. Относительное время: "через N мин / часов / дней"
    m = re.search(
        r'\bчерез\s+(\d+)\s*(м(?:ин(?:ут[уы]?)?)?|ч(?:ас(?:а|ов)?)?|д(?:н(?:я|ей)?)?)\b',
        text,
        re.IGNORECASE,
    )
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        if unit.startswith('м'):
            delta = timedelta(minutes=val)
        elif unit.startswith('ч'):
            delta = timedelta(hours=val)
        elif unit.startswith('д'):
            delta = timedelta(days=val)
        else:
            delta = timedelta(hours=val)

        target = now + delta
        cleaned = (text[:m.start()] + ' ' + text[m.end():]).strip()
        return cleaned, target

    # 2. Относительные дни: "сегодня/завтра/послезавтра [в] HH:MM"
    m = re.search(
        r'\b(сегодня|завтра|послезавтра)\s+(?:в\s+)?(\d{1,2})[:.](\d{2})\b',
        text,
        re.IGNORECASE,
    )
    if m:
        day_word = m.group(1).lower()
        hour = int(m.group(2))
        minute = int(m.group(3))
        days_ahead = 0 if day_word == 'сегодня' else (1 if day_word == 'завтра' else 2)
        base = (now + timedelta(days=days_ahead)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        cleaned = (text[:m.start()] + ' ' + text[m.end():]).strip()
        return cleaned, base

    # 3. Фиксированная дата: "DD.MM[.YYYY] [в] HH:MM"
    m = re.search(
        r'\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\s+(?:в\s+)?(\d{1,2})[:.](\d{2})\b',
        text,
    )
    if m:
        day = int(m.group(1))
        month = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if year < 100:
            year += 2000
        hour = int(m.group(4))
        minute = int(m.group(5))
        try:
            target = datetime(year, month, day, hour, minute, 0, tzinfo=BOT_TZ)
            cleaned = (text[:m.start()] + ' ' + text[m.end():]).strip()
            return cleaned, target
        except ValueError:
            pass

    # 4. Просто время: "[в] HH:MM"
    m = re.search(r'\b(?:в\s+)?(\d{1,2})[:.](\d{2})\b', text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            cleaned = (text[:m.start()] + ' ' + text[m.end():]).strip()
            return cleaned, target

    return None


def parse_task_input(
    raw: str,
    now: datetime,
    reply_user: Optional[types.User] = None,
) -> Tuple[str, Optional[str], Optional[datetime], int, Optional[str]]:
    """
    Разбирает строку задачи.
    Возвращает (очищенный_текст, assignee, remind_at, is_recurring, recurrence_rule).
    """
    text = raw.strip()
    assignee = None

    # Поиск @username
    user_match = re.search(r'@([a-zA-Z0-9_]{3,32})', text)
    if user_match:
        assignee = '@' + user_match.group(1)
        text = (text[:user_match.start()] + ' ' + text[user_match.end():]).strip()
    elif reply_user and not reply_user.is_bot:
        if reply_user.username:
            assignee = f"@{reply_user.username}"
        else:
            assignee = reply_user.full_name

    # Проверка на регулярное повторение ("каждую субботу в 12:00")
    rec_res = parse_recurring_phrase(text, now)
    if rec_res:
        cleaned_text, rule, remind_at = rec_res
        cleaned_text = re.sub(r'\s+', ' ', cleaned_text).strip()
        return cleaned_text, assignee, remind_at, 1, rule

    # Обычное время
    parsed_time = parse_datetime_russian(text, now)
    remind_at = None
    if parsed_time:
        text, remind_at = parsed_time

    text = re.sub(r'\s+', ' ', text).strip()
    return text, assignee, remind_at, 0, None


def format_dt(iso_str: Optional[str]) -> str:
    """Форматирует дату ISO в читаемый вид с днем недели."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str)
        now = datetime.now(BOT_TZ)
        days_ru = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
        day_tag = days_ru[dt.weekday()]

        if dt.date() == now.date():
            return f"сегодня ({day_tag}) в {dt.strftime('%H:%M')}"
        elif dt.date() == (now + timedelta(days=1)).date():
            return f"завтра ({day_tag}) в {dt.strftime('%H:%M')}"
        return f"{dt.strftime('%d.%m.%Y')} ({day_tag}) в {dt.strftime('%H:%M')}"
    except Exception:
        return iso_str


# ============================================================================
# INLINE КЛАВИАТУРЫ
# ============================================================================

def make_task_list_keyboard(tasks: list[sqlite3.Row], chat_id: int) -> InlineKeyboardMarkup:
    """Генерация кнопок под списком задач."""
    buttons = []
    row = []

    # До 6 быстрых кнопок закрытия
    for task in tasks[:6]:
        btn = InlineKeyboardButton(
            text=f"✅ #{task['id']}",
            callback_data=f"done:{task['id']}",
        )
        row.append(btn)
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    # Кнопка обновления
    buttons.append([
        InlineKeyboardButton(text="🔄 Обновить список", callback_data=f"refresh:{chat_id}")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def make_reminder_keyboard(task_id: int) -> InlineKeyboardMarkup:
    """Кнопки под сработавшим напоминанием."""
    buttons = [
        [
            InlineKeyboardButton(text="✅ Выполнено", callback_data=f"rem_done:{task_id}"),
            InlineKeyboardButton(text="✋ Взять на себя", callback_data=f"take:{task_id}"),
        ],
        [
            InlineKeyboardButton(text="+15 мин", callback_data=f"snooze:{task_id}:15"),
            InlineKeyboardButton(text="+1 час", callback_data=f"snooze:{task_id}:60"),
            InlineKeyboardButton(text="+3 часа", callback_data=f"snooze:{task_id}:180"),
            InlineKeyboardButton(text="На завтра", callback_data=f"snooze:{task_id}:1440"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ============================================================================
# ОБРАБОТЧИКИ КОМАНД
# ============================================================================

dp = Dispatcher()


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    greeting = (
        "👋 **Привет! Я бот для управления задачами и напоминаниями.**\n\n"
        "Отлично подхожу для совместной работы в чате на 3 человек!\n\n"
        "📌 **Основные возможности:**\n"
        "• `/tasks` — список всех открытых задач с кнопками закрытия\n"
        "• `/add <текст>` — добавить разовую задачу\n"
        "• `/repeat <текст>` — добавить **постоянную задачу** (напр. пропылесосить каждую субботу)\n"
        "• `/assign <номер> @user` — назначить или сменить ответственного\n"
        "• `/done <номер>` — отметить задачу выполненной\n"
        "• `/remind <номер> <время>` — перенести срок напоминания\n"
        "• `/my` — ваши личные задачи\n"
        "• `/help` — подробная справка с примерами\n\n"
        "💡 *В группе просто наберите `/` — Telegram сам покажет список всех команд!*"
    )
    await message.answer(greeting, parse_mode="Markdown")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    help_text = (
        "📖 **Гайд по использованию команд:**\n\n"
        "1️⃣ **Обычные задачи (`/add`):**\n"
        "• `/add Купить пиццу @alex завтра 19:00`\n"
        "• `/add Проверить логи через 30 минут`\n"
        "• `/add Отправить отчет @masha в 18:00`\n"
        "• `/add Заказать бумагу` *(без срока)*\n\n"
        "2️⃣ **Постоянные регулярные задачи (`/repeat`):**\n"
        "Идеально для уборки, дежурств и регулярных дел:\n"
        "• `/repeat Пропылесосить каждую субботу в 12:00 @alex`\n"
        "• `/repeat Вынести мусор каждый понедельник 09:30 @ivan`\n"
        "• `/repeat Полить цветы каждую среду в 18:00`\n"
        "• `/repeat Выпить витамины каждый день в 10:00`\n\n"
        "3️⃣ **Смена ответственного (`/assign`):**\n"
        "• `/assign 2 @ivan` — передать задачу #2 Ивану\n"
        "• Или нажмите кнопку **«✋ Взять на себя»** под любым напоминанием!\n\n"
        "4️⃣ **Завершение повторяющейся задачи:**\n"
        "Когда вы отмечаете выполненной постоянную задачу (`/done 2` или кнопкой), "
        "она автоматически переносится на следующую неделю в то же самое время!"
    )
    await message.answer(help_text, parse_mode="Markdown")


@dp.message(Command("add"))
async def cmd_add(message: types.Message, command: CommandObject):
    raw_args = command.args

    if not raw_args:
        await message.reply(
            "❗ Укажите текст задачи.\n"
            "Пример: `/add Подготовить отчет @ivan завтра 15:00`\n"
            "Или для постоянной: `/repeat Пропылесосить каждую субботу 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    now = datetime.now(BOT_TZ)
    reply_user = message.reply_to_message.from_user if message.reply_to_message else None

    task_text, assignee, remind_at, is_rec, rec_rule = parse_task_input(raw_args, now, reply_user)

    if not task_text:
        await message.reply("❗ Текст задачи не может быть пустым.")
        return

    creator_name = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else message.from_user.full_name
    )

    task_id = db_add_task(
        chat_id=message.chat.id,
        text=task_text,
        assignee=assignee,
        creator_id=message.from_user.id,
        creator_name=creator_name,
        remind_at=remind_at,
        is_recurring=is_rec,
        recurrence_rule=rec_rule,
    )

    assignee_str = f"👤 Ответственный: **{assignee}**\n" if assignee else "👤 Ответственный: *не назначен* (сменить: `/assign {task_id} @user`)\n"

    if is_rec:
        rule_desc = format_recurrence_rule(rec_rule)
        remind_str = (
            f"🔄 Повторение: **{rule_desc}**\n"
            f"⏰ Ближайшее напоминание: **{format_dt(remind_at.isoformat())}**\n"
        )
        title = f"🔄 **Постоянная задача #{task_id} добавлена!**"
    else:
        remind_str = (
            f"⏰ Напоминание: **{format_dt(remind_at.isoformat())}**\n"
            if remind_at
            else "⏰ Напоминание: *без срока*\n"
        )
        title = f"📋 **Задача #{task_id} добавлена!**"

    response = (
        f"{title}\n\n"
        f"📌 **{task_text}**\n"
        f"{assignee_str}"
        f"{remind_str}"
    )

    btn_row = [InlineKeyboardButton(text="✅ Выполнено", callback_data=f"done:{task_id}")]
    if not assignee or (message.from_user.username and f"@{message.from_user.username}" != assignee):
        btn_row.append(InlineKeyboardButton(text="✋ Взять на себя", callback_data=f"take:{task_id}"))

    await message.answer(response, reply_markup=InlineKeyboardMarkup(inline_keyboard=[btn_row]), parse_mode="Markdown")


@dp.message(Command("repeat", "recurring"))
async def cmd_repeat(message: types.Message, command: CommandObject):
    """Явная команда добавления постоянной задачи."""
    raw_args = command.args
    if not raw_args:
        await message.reply(
            "❗ Укажите текст регулярной задачи, день недели и время.\n\n"
            "**Примеры:**\n"
            "• `/repeat Пропылесосить каждую субботу в 12:00 @alex`\n"
            "• `/repeat Вынести мусор каждый понедельник в 09:30`\n"
            "• `/repeat Полить цветы каждый день в 20:00`",
            parse_mode="Markdown",
        )
        return

    # Перенаправляем в логику добавления задачи
    await cmd_add(message, command)


@dp.message(Command("assign"))
async def cmd_assign(message: types.Message, command: CommandObject):
    """Смена ответственного за задачу: /assign <id> @username"""
    args = command.args
    if not args:
        await message.reply(
            "❗ Формат команды: `/assign <номер_задачи> @username`\n"
            "Пример: `/assign 2 @alex`\n"
            "Или ответьте этой командой на сообщение коллеги в группе!",
            parse_mode="Markdown",
        )
        return

    parts = args.strip().split(maxsplit=1)
    if not parts[0].isdigit():
        await message.reply("❗ Первый параметр должен быть номером задачи. Пример: `/assign 2 @alex`")
        return

    task_id = int(parts[0])
    task = db_get_task(task_id)
    if not task:
        await message.reply(f"❌ Задача #{task_id} не найдена.")
        return

    new_assignee = None
    if len(parts) >= 2:
        new_assignee = parts[1].strip()
        if not new_assignee.startswith("@"):
            new_assignee = f"@{new_assignee}"
    elif message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        new_assignee = f"@{u.username}" if u.username else u.full_name
    else:
        await message.reply(
            "❗ Укажите ответственного: `/assign {task_id} @username` или сделайте reply на сообщение человека."
        )
        return

    db_assign_task(task_id, new_assignee)

    rec_tag = "🔄 (постоянная задача)" if task["is_recurring"] else ""
    await message.answer(
        f"👤 **Ответственный за задачу #{task_id} изменен!** {rec_tag}\n"
        f"📌 *{task['text']}*\n"
        f"Новый исполнитель: **{new_assignee}**",
        parse_mode="Markdown",
    )


@dp.message(Command("tasks", "list"))
async def cmd_tasks(message: types.Message):
    tasks = db_get_active_tasks(message.chat.id)

    if not tasks:
        await message.answer("🎉 **Все задачи выполнены! Открытых задач нет.**", parse_mode="Markdown")
        return

    lines = [f"📋 **Список открытых задач ({len(tasks)}):**\n"]

    for t in tasks:
        rec_icon = "🔄 " if t["is_recurring"] else ""
        if t["is_recurring"] and t["recurrence_rule"]:
            rem_text = f"⏰ {format_recurrence_rule(t['recurrence_rule'])} (ближайшее: {format_dt(t['remind_at'])})"
        else:
            rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"

        who = f"👤 {t['assignee']}" if t['assignee'] else "👤 *не назначен*"
        lines.append(f"• **#{t['id']}** {rec_icon}{t['text']}\n  └ {who} | {rem_text}")

    lines.append("\n_Кнопки внизу — быстрое завершение. Сменить ответственного: `/assign <id> @user`_")
    text = "\n".join(lines)
    keyboard = make_task_list_keyboard(tasks, message.chat.id)

    await message.answer(text, reply_markup=keyboard, parse_mode="Markdown")


@dp.message(Command("my"))
async def cmd_my(message: types.Message):
    username = message.from_user.username
    tasks = db_get_my_tasks(message.chat.id, username)

    if not tasks:
        await message.answer("👍 **У вас нет открытых персональных задач!**", parse_mode="Markdown")
        return

    lines = [f"👤 **Ваши открытые задачи ({len(tasks)}):**\n"]
    for t in tasks:
        rec_icon = "🔄 " if t["is_recurring"] else ""
        rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"
        lines.append(f"• **#{t['id']}** {rec_icon}{t['text']}\n  └ {rem_text}")

    text = "\n".join(lines)
    keyboard = make_task_list_keyboard(tasks, message.chat.id)
    await message.answer(text, reply_markup=keyboard, parse_mode="Markdown")


@dp.message(Command("done"))
async def cmd_done(message: types.Message, command: CommandObject):
    if not command.args or not command.args.strip().isdigit():
        await message.reply("❗ Укажите номер задачи. Пример: `/done 1`", parse_mode="Markdown")
        return

    task_id = int(command.args.strip())
    task = db_get_task(task_id)

    if not task:
        await message.reply(f"❌ Задача #{task_id} не найдена.")
        return

    if task["is_completed"]:
        await message.reply(f"ℹ️ Задача #{task_id} уже была выполнена.")
        return

    user_name = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    success, is_recurring, next_run = db_complete_task(task_id, user_name)

    if not success:
        await message.reply("Не удалось обновить задачу.")
        return

    if is_recurring and next_run:
        next_formatted = format_dt(next_run.isoformat())
        await message.answer(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Отметил: {user_name}\n\n"
            f"🔄 *Это регулярная задача.* Следующее напоминание: **{next_formatted}**",
            parse_mode="Markdown",
        )
    else:
        await message.answer(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Отметил: {user_name}",
            parse_mode="Markdown",
        )


@dp.message(Command("del", "delete"))
async def cmd_del(message: types.Message, command: CommandObject):
    if not command.args or not command.args.strip().isdigit():
        await message.reply("❗ Укажите номер задачи. Пример: `/del 1`", parse_mode="Markdown")
        return

    task_id = int(command.args.strip())
    task = db_get_task(task_id)

    if not task:
        await message.reply(f"❌ Задача #{task_id} не найдена.")
        return

    db_delete_task(task_id)
    rec_note = " (постоянная задача)" if task["is_recurring"] else ""
    await message.answer(f"🗑 **Задача #{task_id} удалена{rec_note}.**\n📌 *{task['text']}*", parse_mode="Markdown")


@dp.message(Command("remind"))
async def cmd_remind(message: types.Message, command: CommandObject):
    args = command.args
    if not args:
        await message.reply(
            "❗ Формат: `/remind <номер_задачи> <время>`\n"
            "Пример: `/remind 1 через 2 часа` или `/remind 1 завтра 10:00`",
            parse_mode="Markdown",
        )
        return

    parts = args.strip().split(maxsplit=1)
    if not parts[0].isdigit() or len(parts) < 2:
        await message.reply(
            "❗ Укажите корректный номер задачи и время.\n"
            "Пример: `/remind 2 через 1 час`",
            parse_mode="Markdown",
        )
        return

    task_id = int(parts[0])
    task = db_get_task(task_id)
    if not task:
        await message.reply(f"❌ Задача #{task_id} не найдена.")
        return

    now = datetime.now(BOT_TZ)
    parsed = parse_datetime_russian(parts[1], now)
    if not parsed or not parsed[1]:
        await message.reply(
            "❗ Не удалось распознать время.\n"
            "Попробуйте формат: `через 1 час`, `завтра 12:00`, `15.10 18:00`.",
            parse_mode="Markdown",
        )
        return

    new_time = parsed[1]
    db_update_remind(task_id, new_time)

    await message.answer(
        f"⏰ **Напоминание для задачи #{task_id} установлено!**\n"
        f"📌 *{task['text']}*\n"
        f"Новое время: **{format_dt(new_time.isoformat())}**",
        parse_mode="Markdown",
    )


@dp.message(Command("completed"))
async def cmd_completed(message: types.Message):
    tasks = db_get_recent_completed(message.chat.id, limit=5)
    if not tasks:
        await message.answer("ℹ️ Выполненных задач пока нет.")
        return

    lines = ["🏁 **Последние выполненные задачи:**\n"]
    for t in tasks:
        done_time = format_dt(t["completed_at"])
        by = f"({t['completed_by']})" if t["completed_by"] else ""
        rec_tag = " 🔄" if t["is_recurring"] else ""
        lines.append(f"• ✅ **#{t['id']}**{rec_tag} {t['text']} {by}\n  └ завершено: {done_time}")

    await message.answer("\n".join(lines), parse_mode="Markdown")


# ============================================================================
# ОБРАБОТКА CALLBACK КНОПОК
# ============================================================================

@dp.callback_query(F.data.startswith("done:"))
async def callback_done(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    success, is_recurring, next_run = db_complete_task(task_id, user_name)

    if not success:
        await callback.answer("Задача уже закрыта.")
        return

    await callback.answer("✅ Задача выполнена!")
    if is_recurring and next_run:
        await callback.message.edit_text(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Исполнитель: {user_name}\n\n"
            f"🔄 *Следующее повторение: {format_dt(next_run.isoformat())}*",
            parse_mode="Markdown",
        )
    else:
        await callback.message.edit_text(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Исполнитель: {user_name}",
            parse_mode="Markdown",
        )


@dp.callback_query(F.data.startswith("rem_done:"))
async def callback_rem_done(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    success, is_recurring, next_run = db_complete_task(task_id, user_name)

    if not success:
        await callback.answer("Задача уже закрыта.")
        return

    await callback.answer("✅ Отлично! Задача закрыта.")
    if is_recurring and next_run:
        await callback.message.edit_text(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Закрыл: {user_name}\n\n"
            f"🔄 *Следующее повторение: {format_dt(next_run.isoformat())}*",
            parse_mode="Markdown",
        )
    else:
        await callback.message.edit_text(
            f"✅ **Задача #{task_id} выполнена!**\n"
            f"📌 *{task['text']}*\n"
            f"Закрыл: {user_name}",
            parse_mode="Markdown",
        )


@dp.callback_query(F.data.startswith("take:"))
async def callback_take(callback: types.CallbackQuery):
    """Любой участник группы может в один клик взять задачу на себя."""
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    db_assign_task(task_id, user_name)

    await callback.answer("👤 Вы назначены ответственным!")
    await callback.message.answer(
        f"👤 {user_name} взял задачу **#{task_id}** на себя!\n"
        f"📌 *{task['text']}*",
        parse_mode="Markdown",
    )


@dp.callback_query(F.data.startswith("snooze:"))
async def callback_snooze(callback: types.CallbackQuery):
    _, task_id_str, minutes_str = callback.data.split(":")
    task_id = int(task_id_str)
    minutes = int(minutes_str)

    task = db_get_task(task_id)
    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    if task["is_completed"]:
        await callback.answer("Задача уже закрыта.")
        return

    now = datetime.now(BOT_TZ)
    new_remind_at = now + timedelta(minutes=minutes)
    db_update_remind(task_id, new_remind_at)

    snooze_label = (
        f"{minutes} мин." if minutes < 60 else (f"{minutes // 60} ч." if minutes < 1440 else "1 день")
    )
    await callback.answer(f"⏰ Напоминание отложено на {snooze_label}")

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    await callback.message.edit_text(
        f"⏰ **Напоминание по задаче #{task_id} перенесено** (+{snooze_label})\n"
        f"📌 *{task['text']}*\n"
        f"Новый срок: **{format_dt(new_remind_at.isoformat())}**\n"
        f"Перенес: {user_name}",
        parse_mode="Markdown",
    )


@dp.callback_query(F.data.startswith("refresh:"))
async def callback_refresh(callback: types.CallbackQuery):
    chat_id = int(callback.data.split(":")[1])
    tasks = db_get_active_tasks(chat_id)

    if not tasks:
        await callback.answer("Все задачи выполнены!")
        await callback.message.edit_text("🎉 **Все задачи выполнены! Открытых задач нет.**", parse_mode="Markdown")
        return

    lines = [f"📋 **Список открытых задач ({len(tasks)}):**\n"]
    for t in tasks:
        rec_icon = "🔄 " if t["is_recurring"] else ""
        if t["is_recurring"] and t["recurrence_rule"]:
            rem_text = f"⏰ {format_recurrence_rule(t['recurrence_rule'])}"
        else:
            rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"

        who = f"👤 {t['assignee']}" if t['assignee'] else "👤 *не назначен*"
        lines.append(f"• **#{t['id']}** {rec_icon}{t['text']}\n  └ {who} | {rem_text}")

    lines.append("\n_Кнопки внизу — быстрое завершение. Сменить ответственного: `/assign <id> @user`_")
    text = "\n".join(lines)
    keyboard = make_task_list_keyboard(tasks, chat_id)

    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
        await callback.answer("Список обновлен")
    except Exception:
        await callback.answer("Изменений нет")


# ============================================================================
# РЕГИСТРАЦИЯ КОМАНД В МЕНЮ TELEGRAM (ПОДСКАЗКИ ПРИ ВВОДЕ "/")
# ============================================================================

async def setup_bot_commands(bot: Bot):
    """
    Регистрирует список команд в Telegram, чтобы при вводе '/'
    в группах и личных чатах всплывало меню подсказок.
    """
    commands = [
        BotCommand(command="tasks", description="Список всех открытых задач"),
        BotCommand(command="add", description="Добавить задачу: /add <текст>"),
        BotCommand(command="repeat", description="Постоянная задача (еженедельно/ежедневно)"),
        BotCommand(command="assign", description="Сменить ответственного: /assign <id> @user"),
        BotCommand(command="done", description="Завершить задачу: /done <номер>"),
        BotCommand(command="my", description="Мои задачи"),
        BotCommand(command="remind", description="Перенести напоминание: /remind <id> <время>"),
        BotCommand(command="del", description="Удалить задачу: /del <номер>"),
        BotCommand(command="completed", description="История выполненных задач"),
        BotCommand(command="help", description="Справка и примеры"),
    ]

    try:
        # Для личных сообщений
        await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
        # Для всех групп и супергрупп
        await bot.set_my_commands(commands, scope=BotCommandScopeAllGroupChats())
        logger.info("Подсказки команд Telegram (меню '/') успешно зарегистрированы!")
    except Exception as e:
        logger.warning("Не удалось зарегистрировать подсказки команд: %s", e)


# ============================================================================
# ФОНОВЫЙ ВОРКЕР НАПОМИНАНИЙ
# ============================================================================

async def reminder_worker(bot: Bot):
    """
    Фоновая задача, проверяющая наступление дедлайнов и отправляющая напоминания в чат.
    """
    logger.info("Фоновый воркер напоминаний запущен.")
    while True:
        try:
            now = datetime.now(BOT_TZ)
            pending = db_get_pending_reminders(now)

            for task in pending:
                chat_id = task["chat_id"]
                task_id = task["id"]
                task_text = task["text"]
                assignee = task["assignee"]
                is_rec = task["is_recurring"]
                rule_desc = format_recurrence_rule(task["recurrence_rule"])

                assignee_tag = assignee if assignee else "Коллеги (не назначен)"
                rec_header = "🔄 **ПОСТОЯННАЯ ЗАДАЧА**" if is_rec else "📋 **ЗАДАЧА**"
                rule_line = f"🔁 Расписание: **{rule_desc}**\n" if is_rec else ""

                text = (
                    f"🔔 **НАПОМИНАНИЕ ПО ЗАДАЧЕ #{task_id}!**\n\n"
                    f"{rec_header}: **{task_text}**\n"
                    f"👤 Ответственный: **{assignee_tag}**\n"
                    f"{rule_line}\n"
                    f"_Отметьте выполнение, смените ответственного или отложите:_"
                )

                keyboard = make_reminder_keyboard(task_id)

                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        reply_markup=keyboard,
                        parse_mode="Markdown",
                    )
                    db_mark_reminded(task_id)
                    logger.info("Напоминание по задаче #%d отправлено в чат %d", task_id, chat_id)
                except Exception as send_err:
                    logger.error("Ошибка отправки напоминания #%d в чат %d: %s", task_id, chat_id, send_err)
                    db_mark_reminded(task_id)

        except Exception as e:
            logger.error("Ошибка в reminder_worker: %s", e, exc_info=True)

        await asyncio.sleep(20)


# ============================================================================
# ТОЧКА ВХОДА
# ============================================================================

async def main():
    parser = argparse.ArgumentParser(description="Telegram Task & Reminder Bot")
    parser.add_argument("--token", "-t", type=str, help="Telegram Bot Token from @BotFather")
    args = parser.parse_args()

    token = args.token or os.getenv("BOT_TOKEN")

    if not token or token == "your_bot_token_here":
        print("\n" + "=" * 60)
        print("ОШИБКА: Не задан токен Telegram-бота!")
        print("=" * 60)
        print("1. Получите токен у официального бота @BotFather в Telegram.")
        print("2. Укажите его в файле .env (BOT_TOKEN=...) или запустите:")
        print("   python bot.py --token ВАШ_ТОКЕН")
        print("=" * 60 + "\n")
        sys.exit(1)

    init_db()

    bot = Bot(token=token)

    # Регистрация всплывающего списка команд для меню "/"
    await setup_bot_commands(bot)

    # Запуск фонового планировщика напоминаний
    asyncio.create_task(reminder_worker(bot))

    logger.info("Бот запускается... (Таймзона: %s)", BOT_TZ)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
