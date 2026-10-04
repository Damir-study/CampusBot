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


# ============================================================================
# РАБОТА С БАЗОЙ ДАННЫХ (SQLite)
# ============================================================================

def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Инициализация таблиц базы данных."""
    with get_db_connection() as conn:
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
                completed_by TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_active ON tasks (chat_id, is_completed)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reminders ON tasks (is_completed, is_reminded, remind_at)")
        conn.commit()
    logger.info("База данных инициализирована: %s", DB_PATH.resolve())


def db_add_task(
    chat_id: int,
    text: str,
    assignee: Optional[str],
    creator_id: int,
    creator_name: str,
    remind_at: Optional[datetime],
) -> int:
    now_iso = datetime.now(BOT_TZ).isoformat()
    remind_iso = remind_at.isoformat() if remind_at else None

    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO tasks (chat_id, text, assignee, creator_id, creator_name, created_at, remind_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, text, assignee, creator_id, creator_name, now_iso, remind_iso),
        )
        conn.commit()
        return cur.lastrowid


def db_get_task(task_id: int) -> Optional[sqlite3.Row]:
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return cur.fetchone()


def db_get_active_tasks(chat_id: int) -> list[sqlite3.Row]:
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ? AND is_completed = 0
            ORDER BY
                CASE WHEN remind_at IS NULL THEN 1 ELSE 0 END,
                remind_at ASC,
                id ASC
            """,
            (chat_id,),
        )
        return cur.fetchall()


def db_get_my_tasks(chat_id: int, username: Optional[str]) -> list[sqlite3.Row]:
    with get_db_connection() as conn:
        cur = conn.cursor()
        if username:
            user_tag = f"@{username.lstrip('@')}"
            cur.execute(
                """
                SELECT * FROM tasks
                WHERE chat_id = ? AND is_completed = 0 AND (assignee = ? OR assignee IS NULL)
                ORDER BY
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


def db_complete_task(task_id: int, completed_by: str) -> bool:
    now_iso = datetime.now(BOT_TZ).isoformat()
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE tasks
            SET is_completed = 1, completed_at = ?, completed_by = ?
            WHERE id = ? AND is_completed = 0
            """,
            (now_iso, completed_by, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


def db_delete_task(task_id: int) -> bool:
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
        return cur.rowcount > 0


def db_update_remind(task_id: int, new_remind_at: datetime) -> bool:
    remind_iso = new_remind_at.isoformat()
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE tasks
            SET remind_at = ?, is_reminded = 0
            WHERE id = ? AND is_completed = 0
            """,
            (remind_iso, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


def db_get_pending_reminders(now_dt: datetime) -> list[sqlite3.Row]:
    now_iso = now_dt.isoformat()
    with get_db_connection() as conn:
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
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE tasks SET is_reminded = 1 WHERE id = ?", (task_id,))
        conn.commit()


def db_get_recent_completed(chat_id: int, limit: int = 5) -> list[sqlite3.Row]:
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ? AND is_completed = 1
            ORDER BY completed_at DESC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        return cur.fetchall()


# ============================================================================
# ПАРСЕР ДАТЫ И ПАРАМЕТРОВ ЗАДАЧИ
# ============================================================================

def parse_datetime_russian(raw_time_str: str, now: datetime) -> Optional[Tuple[str, datetime]]:
    """
    Распознает русские конструкции времени в строке.
    Возвращает (очищенный_текст_без_времени, datetime_объект) или None.
    """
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
) -> Tuple[str, Optional[str], Optional[datetime]]:
    """
    Разбирает входную строку задачи:
    - Извлекает @username (или берет пользователя из reply)
    - Извлекает время дедлайна/напоминания
    - Возвращает (очищенный_текст, assignee, remind_at)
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

    # Поиск времени
    parsed_time = parse_datetime_russian(text, now)
    remind_at = None
    if parsed_time:
        text, remind_at = parsed_time

    # Очистка двойных пробелов
    text = re.sub(r'\s+', ' ', text).strip()
    return text, assignee, remind_at


def format_dt(iso_str: Optional[str]) -> str:
    """Форматирует дату ISO в компактный читаемый вид."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str)
        now = datetime.now(BOT_TZ)
        if dt.date() == now.date():
            return f"сегодня в {dt.strftime('%H:%M')}"
        elif dt.date() == (now + timedelta(days=1)).date():
            return f"завтра в {dt.strftime('%H:%M')}"
        return dt.strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso_str


# ============================================================================
# INLINE КЛАВИАТУРЫ
# ============================================================================

def make_task_list_keyboard(tasks: list[sqlite3.Row], chat_id: int) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру со списком быстрых кнопок закрытия задач."""
    buttons = []
    row = []

    # Кнопки для завершения задач (до 6 задач в кнопках быстрого доступа)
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

    # Кнопка обновления списка
    buttons.append([
        InlineKeyboardButton(text="🔄 Обновить список", callback_data=f"refresh:{chat_id}")
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def make_reminder_keyboard(task_id: int) -> InlineKeyboardMarkup:
    """Кнопки под сработавшим напоминанием: быстрое закрытие или перенос."""
    buttons = [
        [
            InlineKeyboardButton(text="✅ Выполнено", callback_data=f"rem_done:{task_id}"),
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
        "Я отлично подхожу для небольших рабочих групп (например, на 3 человек)!\n\n"
        "📌 **Основные команды:**\n"
        "• `/add <текст>` — добавить задачу (понимает дедлайн и @исполнителя)\n"
        "• `/tasks` — показать список активных задач\n"
        "• `/my` — задачи, назначенные на вас\n"
        "• `/done <номер>` — отметить задачу выполненной\n"
        "• `/del <номер>` — удалить задачу\n"
        "• `/remind <номер> <время>` — перенести или добавить напоминание\n"
        "• `/completed` — последние выполненные задачи\n"
        "• `/help` — примеры и подробная инструкция\n\n"
        "💡 *В группе можно отвечать на сообщение коллеги командой `/add ...`, "
        "и бот автоматически назначит его исполнителем!*"
    )
    await message.answer(greeting, parse_mode="Markdown")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    help_text = (
        "📖 **Гайд по использованию бота:**\n\n"
        "➕ **Как добавлять задачи (`/add`):**\n"
        "Вы можете указывать время и исполнителя прямо в тексте задачи в свободном формате:\n\n"
        "1. `/add Помыть кофемашину @alex завтра 12:00`\n"
        "2. `/add Созвониться с клиентом через 30 минут`\n"
        "3. `/add Отправить договор @masha сегодня в 17:30`\n"
        "4. `/add Обновить сервер 10.10 22:00 @dev`\n"
        "5. `/add Купить чай на кухню` *(без срока)*\n\n"
        "⏰ **Форматы времени, которые понимает бот:**\n"
        "• `через 15м`, `через 2ч`, `через 1д`\n"
        "• `сегодня 18:00`, `завтра 11:30`, `послезавтра 15:00`\n"
        "• `15.10 14:00` или `15.10.2026 14:00`\n"
        "• `в 19:00` (если время уже прошло сегодня, будет назначено на завтра)\n\n"
        "🔔 **Напоминания:**\n"
        "Когда наступает указанное время, бот отправляет напоминание в группу и тегает ответственного, "
        "а под сообщением появляются кнопки переноса (+15 мин, +1 час, на завтра) или завершения."
    )
    await message.answer(help_text, parse_mode="Markdown")


@dp.message(Command("add"))
async def cmd_add(message: types.Message, command: CommandObject):
    raw_args = command.args

    if not raw_args:
        await message.reply(
            "❗ Укажите текст задачи.\n"
            "Пример: `/add Подготовить отчет @ivan завтра 15:00`",
            parse_mode="Markdown",
        )
        return

    now = datetime.now(BOT_TZ)
    reply_user = message.reply_to_message.from_user if message.reply_to_message else None

    task_text, assignee, remind_at = parse_task_input(raw_args, now, reply_user)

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
    )

    assignee_str = f"👤 Ответственный: **{assignee}**\n" if assignee else "👤 Ответственный: *не назначен*\n"
    remind_str = (
        f"⏰ Напоминание: **{format_dt(remind_at.isoformat())}**\n"
        if remind_at
        else "⏰ Напоминание: *без срока*\n"
    )

    response = (
        f"📋 **Задача #{task_id} добавлена!**\n\n"
        f"📌 **{task_text}**\n"
        f"{assignee_str}"
        f"{remind_str}"
    )

    btn_done = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Выполнено", callback_data=f"done:{task_id}")]]
    )

    await message.answer(response, reply_markup=btn_done, parse_mode="Markdown")


@dp.message(Command("tasks", "list"))
async def cmd_tasks(message: types.Message):
    tasks = db_get_active_tasks(message.chat.id)

    if not tasks:
        await message.answer("🎉 **Все задачи выполнены! Открытых задач нет.**", parse_mode="Markdown")
        return

    lines = [f"📋 **Список открытых задач ({len(tasks)}):**\n"]

    for t in tasks:
        rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"
        who = f"({t['assignee']})" if t['assignee'] else ""
        lines.append(f"• **#{t['id']}** {t['text']} {who}\n  └ {rem_text}")

    lines.append("\n_Нажмите кнопку ниже для быстрого закрытия или введите `/done <номер>`_")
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
        rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"
        lines.append(f"• **#{t['id']}** {t['text']}\n  └ {rem_text}")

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
    db_complete_task(task_id, user_name)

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
    await message.answer(f"🗑 **Задача #{task_id} удалена.**\n📌 *{task['text']}*", parse_mode="Markdown")


@dp.message(Command("remind"))
async def cmd_remind(message: types.Message, command: CommandObject):
    """Перенос или установка напоминания: /remind 1 завтра 15:00"""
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
        lines.append(f"• ✅ **#{t['id']}** {t['text']} {by}\n  └ завершено: {done_time}")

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

    if task["is_completed"]:
        await callback.answer("Задача уже выполнена.")
        return

    user_name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    db_complete_task(task_id, user_name)

    await callback.answer("✅ Задача выполнена!")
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
    db_complete_task(task_id, user_name)

    await callback.answer("✅ Отлично! Задача закрыта.")
    await callback.message.edit_text(
        f"✅ **Задача #{task_id} выполнена!**\n"
        f"📌 *{task['text']}*\n"
        f"Закрыл: {user_name}",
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
        rem_text = f"⏰ {format_dt(t['remind_at'])}" if t['remind_at'] else "⏰ без срока"
        who = f"({t['assignee']})" if t['assignee'] else ""
        lines.append(f"• **#{t['id']}** {t['text']} {who}\n  └ {rem_text}")

    lines.append("\n_Нажмите кнопку ниже для быстрого закрытия или введите `/done <номер>`_")
    text = "\n".join(lines)
    keyboard = make_task_list_keyboard(tasks, chat_id)

    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
        await callback.answer("Список обновлен")
    except Exception:
        await callback.answer("Изменений нет")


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

                assignee_tag = assignee if assignee else "Коллеги"
                text = (
                    f"🔔 **НАПОМИНАНИЕ ПО ЗАДАЧЕ #{task_id}!**\n\n"
                    f"📌 **{task_text}**\n"
                    f"👤 Ответственный: **{assignee_tag}**\n\n"
                    f"_Пожалуйста, отметьте выполнение или отложите задачу:_"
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
                    # Чтобы не застревать в цикле при недоступности чата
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
