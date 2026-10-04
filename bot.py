"""
Telegram Task & Reminder Bot for Groups
Управление постоянными регулярными задачами и циклической ротацией ответственных.
Запуск одним файлом: python bot.py
"""

import argparse
import asyncio
from contextlib import contextmanager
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

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("task_bot")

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
                remind_at TEXT NOT NULL,
                is_completed INTEGER DEFAULT 0,
                is_reminded INTEGER DEFAULT 0,
                completed_at TEXT,
                completed_by TEXT,
                recurrence_rule TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_members (
                chat_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                order_idx INTEGER DEFAULT 0,
                PRIMARY KEY (chat_id, username)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat ON tasks (chat_id, is_completed)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders ON tasks (is_reminded, remind_at)")
    logger.info("База данных готова к работе: %s", DB_PATH.resolve())


def db_register_member(chat_id: int, username: str):
    """Регистрирует участника группы для последующей ротации."""
    if not username:
        return
    username = username.strip()
    if not username.startswith("@") and " " not in username:
        username = f"@{username}"

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("SELECT order_idx FROM chat_members WHERE chat_id = ? AND username = ?", (chat_id, username))
        if not cur.fetchone():
            cur.execute("SELECT COALESCE(MAX(order_idx), -1) as max_idx FROM chat_members WHERE chat_id = ?", (chat_id,))
            max_idx = cur.fetchone()["max_idx"]
            cur.execute(
                "INSERT OR IGNORE INTO chat_members (chat_id, username, order_idx) VALUES (?, ?, ?)",
                (chat_id, username, max_idx + 1),
            )


def db_set_chat_members(chat_id: int, members: list[str]):
    """Устанавливает точный порядок участников для ротации."""
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM chat_members WHERE chat_id = ?", (chat_id,))
        for idx, m in enumerate(members):
            tag = m.strip()
            if not tag.startswith("@") and " " not in tag:
                tag = f"@{tag}"
            cur.execute(
                "INSERT INTO chat_members (chat_id, username, order_idx) VALUES (?, ?, ?)",
                (chat_id, tag, idx),
            )


def db_get_chat_members(chat_id: int) -> list[str]:
    """Возвращает список участников группы в порядке ротации."""
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("SELECT username FROM chat_members WHERE chat_id = ? ORDER BY order_idx ASC", (chat_id,))
        return [row["username"] for row in cur.fetchall()]


def db_rotate_task_assignee(task_id: int) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Автоматически переключает ответственного на следующего участника по кругу.
    Возвращает (success, old_assignee, new_assignee).
    """
    task = db_get_task(task_id)
    if not task:
        return False, None, None

    chat_id = task["chat_id"]
    members = db_get_chat_members(chat_id)

    # Если в списке еще нет участников, но у задачи есть ответственный — добавляем его
    if not members and task["assignee"]:
        db_register_member(chat_id, task["assignee"])
        members = [task["assignee"]]

    if not members:
        return False, None, None

    curr = task["assignee"]
    if curr in members:
        idx = members.index(curr)
        next_member = members[(idx + 1) % len(members)]
    else:
        next_member = members[0]

    db_assign_task(task_id, next_member)
    return True, curr, next_member


def db_add_task(
    chat_id: int,
    text: str,
    assignee: Optional[str],
    creator_id: int,
    creator_name: str,
    remind_at: datetime,
    recurrence_rule: str,
) -> int:
    now_iso = datetime.now(BOT_TZ).isoformat()
    remind_iso = remind_at.isoformat()

    # Регистрируем ответственного в базу ротации, если он задан
    if assignee:
        db_register_member(chat_id, assignee)

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO tasks (
                chat_id, text, assignee, creator_id, creator_name,
                created_at, remind_at, recurrence_rule
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                text,
                assignee,
                creator_id,
                creator_name,
                now_iso,
                remind_iso,
                recurrence_rule,
            ),
        )
        return cur.lastrowid


def db_get_task(task_id: int) -> Optional[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return cur.fetchone()


def db_get_all_tasks(chat_id: int) -> list[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ?
            ORDER BY id ASC
            """,
            (chat_id,),
        )
        return cur.fetchall()


def db_assign_task(task_id: int, new_assignee: str) -> bool:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (new_assignee, task_id))
        return cur.rowcount > 0


def db_delete_task(task_id: int) -> bool:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def db_complete_task(task_id: int, completed_by: str) -> Tuple[bool, Optional[datetime]]:
    task = db_get_task(task_id)
    if not task:
        return False, None

    now = datetime.now(BOT_TZ)
    now_iso = now.isoformat()
    next_run = calc_next_run(task["recurrence_rule"], now)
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
        return True, next_run


def db_get_pending_reminders(now_dt: datetime) -> list[sqlite3.Row]:
    now_iso = now_dt.isoformat()
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE is_reminded = 0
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


# ============================================================================
# РАСЧЕТ И ПАРСИНГ ПЕРИОДИЧНОСТИ
# ============================================================================

def format_rule_desc(rule: str) -> str:
    if not rule:
        return "по расписанию"
    parts = rule.split(":")
    kind = parts[0]
    if kind == "weekly":
        day_idx = int(parts[1])
        day_name = RECURRENCE_DAYS_DESC.get(day_idx, "каждую неделю")
        return f"{day_name} в {int(parts[2]):02d}:{int(parts[3]):02d}"
    elif kind == "daily":
        return f"каждый день в {int(parts[1]):02d}:{int(parts[2]):02d}"
    elif kind == "every_days":
        return f"каждые {parts[1]} дн. в {int(parts[2]):02d}:{int(parts[3]):02d}"
    elif kind == "every_hours":
        return f"каждые {parts[1]} ч."
    return rule


def calc_next_run(rule: str, now: datetime) -> datetime:
    parts = rule.split(":")
    kind = parts[0]
    if kind == "weekly":
        day_idx = int(parts[1])
        hh = int(parts[2])
        mm = int(parts[3])
        days_ahead = day_idx - now.weekday()
        if days_ahead <= 0:
            days_ahead += 7
        return (now + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    elif kind == "daily":
        hh = int(parts[1])
        mm = int(parts[2])
        return (now + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    elif kind == "every_days":
        days = int(parts[1])
        hh = int(parts[2])
        mm = int(parts[3])
        return (now + timedelta(days=days)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    elif kind == "every_hours":
        hours = int(parts[1])
        return now + timedelta(hours=hours)
    return now + timedelta(days=7)


def parse_periodicity(text: str, now: datetime) -> Optional[Tuple[str, str, datetime]]:
    """
    Распознает периодичность:
    - каждую пятницу в 12 00 / 12:00 / 12.00 / в 12
    - каждый понедельник 09:30
    - каждый день в 18:00
    - каждые 3 дня / каждые 12 часов
    """
    p1 = (
        r'\bкажд(?:ый|ую|ое|ые)\s+'
        r'(день|понедельник|пн|вторник|вт|среду|среда|ср|четверг|чт|пятницу|пятница|пт|субботу|суббота|сб|воскресенье|вс)'
        r'(?:\s+(?:в\s+)?(\d{1,2})(?:[:.\s](\d{2}))?)?\b'
    )
    m1 = re.search(p1, text, re.IGNORECASE)
    if m1:
        period = m1.group(1).lower()
        hh = int(m1.group(2)) if m1.group(2) else 12
        mm = int(m1.group(3)) if m1.group(3) else 0
        clean = (text[:m1.start()] + " " + text[m1.end():]).strip()
        if period == "день":
            rule = f"daily:{hh:02d}:{mm:02d}"
            candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            return clean, rule, candidate
        else:
            day_idx = DAYS_MAP[period]
            rule = f"weekly:{day_idx}:{hh:02d}:{mm:02d}"
            days_ahead = day_idx - now.weekday()
            candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if days_ahead < 0 or (days_ahead == 0 and candidate <= now):
                days_ahead += 7
            first_run = candidate + timedelta(days=days_ahead)
            return clean, rule, first_run

    p2 = r'\bкаждые\s+(\d+)\s*(дн(?:я|ей)?|ч(?:ас(?:а|ов)?)?)\b'
    m2 = re.search(p2, text, re.IGNORECASE)
    if m2:
        val = int(m2.group(1))
        unit = m2.group(2).lower()
        clean = (text[:m2.start()] + " " + text[m2.end():]).strip()
        if unit.startswith("д"):
            rule = f"every_days:{val}:12:00"
            first_run = (now + timedelta(days=val)).replace(hour=12, minute=0, second=0, microsecond=0)
        else:
            rule = f"every_hours:{val}"
            first_run = now + timedelta(hours=val)
        return clean, rule, first_run

    return None


def parse_task_command_input(
    raw: str,
    now: datetime,
    reply_user: Optional[types.User] = None,
) -> Tuple[str, Optional[str], Optional[str], Optional[datetime]]:
    text = raw.strip()
    assignee = None

    user_match = re.search(r'@([a-zA-Z0-9_]{3,32})', text)
    if user_match:
        assignee = "@" + user_match.group(1)
        text = (text[:user_match.start()] + " " + text[user_match.end():]).strip()
    elif reply_user and not reply_user.is_bot:
        if reply_user.username:
            assignee = f"@{reply_user.username}"
        else:
            assignee = reply_user.full_name

    period_res = parse_periodicity(text, now)
    if period_res:
        clean_text, rule, first_run = period_res
        clean_text = re.sub(r'\s+', ' ', clean_text).strip()
        return clean_text, assignee, rule, first_run

    text = re.sub(r'\s+', ' ', text).strip()
    return text, assignee, None, None


def format_dt(iso_str: Optional[str]) -> str:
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
# КЛАВИАТУРЫ
# ============================================================================

def make_tasks_keyboard(tasks: list[sqlite3.Row]) -> InlineKeyboardMarkup:
    """
    В каждой строке ровно 3 кнопки:
    1) Раскрыть таску полностью (📖)
    2) Удалить ее (🗑)
    3) Поменять ответственного на следующего по кругу (👤)
    """
    rows = []
    for t in tasks:
        tid = t["id"]
        row = [
            InlineKeyboardButton(text=f"📖 #{tid}", callback_data=f"view:{tid}"),
            InlineKeyboardButton(text=f"🗑 #{tid}", callback_data=f"del:{tid}"),
            InlineKeyboardButton(text=f"👤 #{tid}", callback_data=f"rotate:{tid}"),
        ]
        rows.append(row)

    rows.append([
        InlineKeyboardButton(text="🔄 Обновить список", callback_data="refresh_tasks")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_task_detail_keyboard(task_id: int) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(text="✅ Отметить выполненной", callback_data=f"done:{task_id}"),
        ],
        [
            InlineKeyboardButton(text="👤 Сменить на следующего", callback_data=f"rotate_detail:{task_id}"),
            InlineKeyboardButton(text="🗑 Удалить задачу", callback_data=f"del:{task_id}"),
        ],
        [
            InlineKeyboardButton(text="🔙 Назад к списку всех задач", callback_data="refresh_tasks"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def make_reminder_keyboard(task_id: int) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(text="✅ Выполнено", callback_data=f"done:{task_id}"),
            InlineKeyboardButton(text="👤 Сменить на следующего", callback_data=f"rotate_rem:{task_id}"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ============================================================================
# ДИСПЕТЧЕР И ОБРАБОТЧИКИ
# ============================================================================

from aiogram import BaseMiddleware


class MemberTrackerMiddleware(BaseMiddleware):
    """Автоматически регистрирует участников группы при сообщениях и кликах."""
    async def __call__(self, handler, event, data):
        if isinstance(event, types.Message):
            if event.from_user and not event.from_user.is_bot:
                tag = f"@{event.from_user.username}" if event.from_user.username else event.from_user.full_name
                db_register_member(event.chat.id, tag)
        elif isinstance(event, types.CallbackQuery):
            if event.from_user and not event.from_user.is_bot and event.message:
                tag = f"@{event.from_user.username}" if event.from_user.username else event.from_user.full_name
                db_register_member(event.message.chat.id, tag)
        return await handler(event, data)


dp = Dispatcher()
dp.message.outer_middleware(MemberTrackerMiddleware())
dp.callback_query.outer_middleware(MemberTrackerMiddleware())


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    greeting = (
        "👋 **Бот для управления постоянными задачами в группе!**\n\n"
        "📌 **Основные команды:**\n"
        "• `/tasks` — список всех задач с 3 кнопками управления\n"
        "• `/task <текст> <периодичность> [@ответственный]` — создать постоянную задачу\n"
        "• `/members @alex @ivan @masha` — настроить порядок ротации троих участников\n"
        "• `/help` — примеры и справка\n\n"
        "В списке `/tasks` для каждой задачи:\n"
        "1️⃣ **📖** — раскрыть задачу полностью\n"
        "2️⃣ **🗑** — удалить задачу\n"
        "3️⃣ **👤** — **переключить на следующего человека по кругу в 1 клик!**"
    )
    await message.answer(greeting, parse_mode="Markdown")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    help_text = (
        "📖 **Гайд по использованию:**\n\n"
        "1️⃣ **Создание задачи (`/task`):**\n"
        "• `/task Пропылесосить каждую пятницу в 12:00 @alex`\n"
        "• `/task Вынести мусор каждый понедельник в 09:30 @ivan`\n"
        "• `/task Полить цветы каждую среду в 18:00 @masha`\n\n"
        "2️⃣ **Циклическая ротация участников:**\n"
        "Задайте троих участников командой:\n"
        "`/members @alex @ivan @masha`\n\n"
        "После этого при каждом нажатии на кнопку **`👤`** (в `/tasks` или под напоминанием) "
        "ответственный **автоматически меняется на следующего по кругу**!\n\n"
        "3️⃣ **Управление (`/tasks`):**\n"
        "• `📖` — открыть задачу со всеми подробностями\n"
        "• `🗑` — удалить задачу\n"
        "• `👤` — переключить на следующего человека"
    )
    await message.answer(help_text, parse_mode="Markdown")


@dp.message(Command("members", "team"))
async def cmd_members(message: types.Message, command: CommandObject):
    """Настройка или просмотр списка участников для ротации."""
    args = command.args
    chat_id = message.chat.id

    if args:
        # Извлекаем всех указанных пользователей
        found = re.findall(r'@?[a-zA-Z0-9_]{3,32}', args)
        if not found:
            await message.reply("❗ Укажите юзернеймы участников. Пример: `/members @alex @ivan @masha`", parse_mode="Markdown")
            return

        db_set_chat_members(chat_id, found)
        members_str = "\n".join([f"{i + 1}. {m if m.startswith('@') else '@' + m}" for i, m in enumerate(found)])
        await message.answer(
            f"👥 **Участники для круговой ротации успешно настроены!**\n\n"
            f"{members_str}\n\n"
            f"💡 *Теперь кнопка 👤 у задач будет циклически переключать ответственного в этом порядке.*",
            parse_mode="Markdown",
        )
        return

    # Если без аргументов — показываем текущих
    members = db_get_chat_members(chat_id)
    if not members:
        await message.answer(
            "ℹ️ Список участников группы пока пуст.\n"
            "Задайте порядок ротации командой:\n"
            "`/members @alex @ivan @masha`",
            parse_mode="Markdown",
        )
        return

    members_str = "\n".join([f"{i + 1}. {m}" for i, m in enumerate(members)])
    await message.answer(
        f"👥 **Текущий порядок ротации участников ({len(members)}):**\n\n"
        f"{members_str}\n\n"
        f"Для изменения порядка напишите: `/members @alex @ivan @masha`",
        parse_mode="Markdown",
    )


@dp.message(Command("task"))
async def cmd_task(message: types.Message, command: CommandObject):
    raw_args = command.args
    if not raw_args:
        await message.reply(
            "❗ Укажите, что нужно делать, как часто и кто ответственный.\n\n"
            "**Пример:**\n"
            "`/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    now = datetime.now(BOT_TZ)
    reply_user = message.reply_to_message.from_user if message.reply_to_message else None

    text, assignee, rule, first_run = parse_task_command_input(raw_args, now, reply_user)

    if not text:
        await message.reply("❗ Текст задачи не может быть пустым.")
        return

    if not rule or not first_run:
        await message.reply(
            "❗ Укажите периодичность задачи!\n\n"
            "**Примеры:**\n"
            "• `каждую пятницу в 12:00` (или `каждую пятницу в 12 00`)\n"
            "• `каждый понедельник 09:30`\n"
            "• `каждый день в 19:00`\n\n"
            "Попробуйте: `/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    creator_name = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else message.from_user.full_name
    )

    task_id = db_add_task(
        chat_id=message.chat.id,
        text=text,
        assignee=assignee,
        creator_id=message.from_user.id,
        creator_name=creator_name,
        remind_at=first_run,
        recurrence_rule=rule,
    )

    who_str = f"👤 Ответственный: **{assignee}**" if assignee else "👤 Ответственный: *не назначен*"
    desc = (
        f"✅ **Постоянная задача #{task_id} создана!**\n\n"
        f"📌 **{text}**\n"
        f"{who_str}\n"
        f"🔁 Периодичность: **{format_rule_desc(rule)}**\n"
        f"⏰ Первое напоминание: **{format_dt(first_run.isoformat())}**"
    )

    detail_btn = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📖 Открыть в /tasks", callback_data=f"view:{task_id}")]]
    )
    await message.answer(desc, reply_markup=detail_btn, parse_mode="Markdown")


@dp.message(Command("tasks"))
async def cmd_tasks(message: types.Message):
    tasks = db_get_all_tasks(message.chat.id)

    if not tasks:
        await message.answer(
            "ℹ️ **Список задач пуст.**\n"
            "Создайте новую задачу: `/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    lines = [f"📋 **Список задач ({len(tasks)}):**\n"]
    for t in tasks:
        who = f"({t['assignee']})" if t['assignee'] else "(не назначен)"
        rule_desc = format_rule_desc(t['recurrence_rule'])
        lines.append(f"• **#{t['id']}** {t['text']} {who} — {rule_desc}")

    lines.append(
        "\n_Кнопки в каждой строке:_\n"
        "📖 — раскрыть задачу полностью\n"
        "🗑 — удалить\n"
        "👤 — переключить на следующего человека"
    )

    text = "\n".join(lines)
    keyboard = make_tasks_keyboard(tasks)
    await message.answer(text, reply_markup=keyboard, parse_mode="Markdown")


# ============================================================================
# ОБРАБОТЧИКИ CALLBACK КНОПОК
# ============================================================================

# 1) РАСКРЫТЬ ТАСКУ ПОЛНОСТЬЮ
@dp.callback_query(F.data.startswith("view:"))
async def callback_view_task(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    who = f"**{task['assignee']}**" if task['assignee'] else "*не назначен*"
    last_done = format_dt(task['completed_at']) if task['completed_at'] else "еще не выполнялась"
    last_by = f"({task['completed_by']})" if task['completed_by'] else ""

    text = (
        f"📋 **Полная информация о задаче #{task['id']}:**\n\n"
        f"📌 **Что делать:** {task['text']}\n"
        f"👤 **Ответственный:** {who}\n"
        f"🔁 **Периодичность:** {format_rule_desc(task['recurrence_rule'])}\n"
        f"⏰ **Следующее напоминание:** {format_dt(task['remind_at'])}\n"
        f"📅 **Создана:** {format_dt(task['created_at'])} (автор: {task['creator_name']})\n"
        f"🏁 **Последний раз выполнена:** {last_done} {last_by}\n"
    )

    await callback.answer()
    keyboard = make_task_detail_keyboard(task_id)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")


# 2) УДАЛИТЬ ТАСКУ
@dp.callback_query(F.data.startswith("del:"))
async def callback_delete_task(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    db_delete_task(task_id)
    await callback.answer(f"🗑 Задача #{task_id} удалена!", show_alert=True)

    tasks = db_get_all_tasks(callback.message.chat.id)
    if not tasks:
        await callback.message.edit_text(
            "🎉 **Список задач пуст.**\n"
            "Создайте новую задачу: `/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    lines = [f"📋 **Список задач ({len(tasks)}):**\n"]
    for t in tasks:
        who = f"({t['assignee']})" if t['assignee'] else "(не назначен)"
        rule_desc = format_rule_desc(t['recurrence_rule'])
        lines.append(f"• **#{t['id']}** {t['text']} {who} — {rule_desc}")

    lines.append(
        "\n_Кнопки в каждой строке:_\n"
        "📖 — раскрыть задачу полностью\n"
        "🗑 — удалить\n"
        "👤 — переключить на следующего человека"
    )

    text = "\n".join(lines)
    keyboard = make_tasks_keyboard(tasks)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")


# 3) ПОМЕНЯТЬ ОТВЕТСТВЕННОГО АВТОМАТИЧЕСКИ ПО КРУГУ (ИЗ СПИСКА /tasks)
@dp.callback_query(F.data.startswith("rotate:"))
async def callback_rotate_assignee_list(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    success, old_who, new_who = db_rotate_task_assignee(task_id)

    if not success:
        await callback.answer(
            "❗ Участники группы не настроены.\n"
            "Задайте их командой: /members @alex @ivan @masha",
            show_alert=True,
        )
        return

    await callback.answer(f"👤 Ответственный: {new_who}")

    # Мгновенно обновляем список задач на экране
    tasks = db_get_all_tasks(callback.message.chat.id)
    lines = [f"📋 **Список задач ({len(tasks)}):**\n"]
    for t in tasks:
        who = f"({t['assignee']})" if t['assignee'] else "(не назначен)"
        rule_desc = format_rule_desc(t['recurrence_rule'])
        lines.append(f"• **#{t['id']}** {t['text']} {who} — {rule_desc}")

    lines.append(
        "\n_Кнопки в каждой строке:_\n"
        "📖 — раскрыть задачу полностью\n"
        "🗑 — удалить\n"
        "👤 — переключить на следующего человека"
    )

    text = "\n".join(lines)
    keyboard = make_tasks_keyboard(tasks)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
    except Exception:
        pass


# СМЕНА В ПОДРОБНОМ ВИДЕ
@dp.callback_query(F.data.startswith("rotate_detail:"))
async def callback_rotate_assignee_detail(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    success, old_who, new_who = db_rotate_task_assignee(task_id)

    if not success:
        await callback.answer(
            "❗ Участники группы не настроены.\n"
            "Задайте их командой: /members @alex @ivan @masha",
            show_alert=True,
        )
        return

    await callback.answer(f"👤 Назначен {new_who}!")
    task = db_get_task(task_id)

    who = f"**{task['assignee']}**" if task['assignee'] else "*не назначен*"
    last_done = format_dt(task['completed_at']) if task['completed_at'] else "еще не выполнялась"
    last_by = f"({task['completed_by']})" if task['completed_by'] else ""

    text = (
        f"📋 **Полная информация о задаче #{task['id']}:**\n\n"
        f"📌 **Что делать:** {task['text']}\n"
        f"👤 **Ответственный:** {who}\n"
        f"🔁 **Периодичность:** {format_rule_desc(task['recurrence_rule'])}\n"
        f"⏰ **Следующее напоминание:** {format_dt(task['remind_at'])}\n"
        f"📅 **Создана:** {format_dt(task['created_at'])} (автор: {task['creator_name']})\n"
        f"🏁 **Последний раз выполнена:** {last_done} {last_by}\n"
    )
    keyboard = make_task_detail_keyboard(task_id)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")


# СМЕНА ПОД НАПОМИНАНИЕМ
@dp.callback_query(F.data.startswith("rotate_rem:"))
async def callback_rotate_assignee_reminder(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    success, old_who, new_who = db_rotate_task_assignee(task_id)

    if not success:
        await callback.answer(
            "❗ Участники не настроены.\n"
            "Задайте их: /members @alex @ivan @masha",
            show_alert=True,
        )
        return

    task = db_get_task(task_id)
    rule_desc = format_rule_desc(task["recurrence_rule"])
    await callback.answer(f"👤 Ответственный: {new_who}")

    text = (
        f"🔔 **НАПОМИНАНИЕ ПО ПОСТОЯННОЙ ЗАДАЧЕ #{task_id}!**\n\n"
        f"📌 **{task['text']}**\n"
        f"👤 Ответственный: **{new_who}** (сменился: {old_who} ➡️ {new_who})\n"
        f"🔁 Расписание: **{rule_desc}**\n\n"
        f"_Пожалуйста, отметьте выполнение после завершения:_"
    )
    keyboard = make_reminder_keyboard(task_id)
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")


# ОТМЕТИТЬ ВЫПОЛНЕННОЙ
@dp.callback_query(F.data.startswith("done:"))
async def callback_done(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    success, next_run = db_complete_task(task_id, user_name)

    if not success:
        await callback.answer("Не удалось обновить задачу.")
        return

    await callback.answer("✅ Задача выполнена!")
    next_time_str = format_dt(next_run.isoformat()) if next_run else "—"
    await callback.message.edit_text(
        f"✅ **Задача #{task_id} выполнена!**\n"
        f"📌 *{task['text']}*\n"
        f"Выполнил: **{user_name}**\n\n"
        f"🔄 *Следующее повторение: {next_time_str}*",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔙 К списку задач", callback_data="refresh_tasks")]]
        ),
        parse_mode="Markdown",
    )


# КНОПКА "ОБНОВИТЬ СПИСОК"
@dp.callback_query(F.data == "refresh_tasks")
async def callback_refresh_tasks(callback: types.CallbackQuery):
    tasks = db_get_all_tasks(callback.message.chat.id)

    if not tasks:
        await callback.answer("Список задач пуст")
        await callback.message.edit_text(
            "ℹ️ **Список задач пуст.**\n"
            "Создайте новую задачу: `/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    lines = [f"📋 **Список задач ({len(tasks)}):**\n"]
    for t in tasks:
        who = f"({t['assignee']})" if t['assignee'] else "(не назначен)"
        rule_desc = format_rule_desc(t['recurrence_rule'])
        lines.append(f"• **#{t['id']}** {t['text']} {who} — {rule_desc}")

    lines.append(
        "\n_Кнопки в каждой строке:_\n"
        "📖 — раскрыть задачу полностью\n"
        "🗑 — удалить\n"
        "👤 — переключить на следующего человека"
    )

    text = "\n".join(lines)
    keyboard = make_tasks_keyboard(tasks)

    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
        await callback.answer("Список обновлен")
    except Exception:
        await callback.answer("Изменений нет")


# ============================================================================
# РЕГИСТРАЦИЯ КОМАНД В ТЕЛЕГРАМ
# ============================================================================

async def setup_bot_commands(bot: Bot):
    commands = [
        BotCommand(command="tasks", description="Список задач (с 3 кнопками управления)"),
        BotCommand(command="task", description="Создать постоянную задачу: /task <текст>"),
        BotCommand(command="members", description="Настроить порядок троих участников: /members"),
        BotCommand(command="help", description="Справка по использованию"),
    ]
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
        await bot.set_my_commands(commands, scope=BotCommandScopeAllGroupChats())
        logger.info("Подсказки команд Telegram зарегистрированы!")
    except Exception as e:
        logger.warning("Не удалось зарегистрировать подсказки команд: %s", e)


# ============================================================================
# ФОНОВЫЙ ВОРКЕР НАПОМИНАНИЙ
# ============================================================================

async def reminder_worker(bot: Bot):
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
                rule_desc = format_rule_desc(task["recurrence_rule"])

                assignee_tag = assignee if assignee else "Коллеги (не назначен)"

                text = (
                    f"🔔 **НАПОМИНАНИЕ ПО ПОСТОЯННОЙ ЗАДАЧЕ #{task_id}!**\n\n"
                    f"📌 **{task_text}**\n"
                    f"👤 Ответственный: **{assignee_tag}**\n"
                    f"🔁 Расписание: **{rule_desc}**\n\n"
                    f"_Пожалуйста, отметьте выполнение после завершения:_"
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

    await setup_bot_commands(bot)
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
