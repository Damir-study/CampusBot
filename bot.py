"""
Telegram Task & Reminder Bot for Groups
Управление постоянными регулярными задачами и циклической ротацией ответственных.
Запуск одним файлом: python bot.py
"""

import argparse
import asyncio
import calendar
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
                description TEXT,
                assignee TEXT,
                is_group INTEGER DEFAULT 0,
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
        # Миграция существующей БД: добавляем колонки description и is_group, если их нет
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(tasks)")
        columns = [row["name"] for row in cur.fetchall()]
        if "description" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN description TEXT")
        if "is_group" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN is_group INTEGER DEFAULT 0")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS subtasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                description TEXT,
                assignee TEXT,
                order_idx INTEGER DEFAULT 0,
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("PRAGMA table_info(subtasks)")
        sub_columns = [row["name"] for row in cur.fetchall()]
        if "description" not in sub_columns:
            conn.execute("ALTER TABLE subtasks ADD COLUMN description TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_subtasks ON subtasks (task_id, order_idx)")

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


def normalize_visual_username(s: str) -> str:
    # Приводит к нижнему регистру и нормализует визуально неразличимые символы (I -> l, 1 -> l)
    return s.lower().replace("i", "l").replace("1", "l")


def resolve_member_tag(chat_id: int, tag: Optional[str]) -> Optional[str]:
    """
    Сопоставляет указанный тег с уже существующими участниками чата
    (с учетом регистра и визуальных двойников вроде I и l).
    """
    if not tag:
        return tag
    tag_clean = tag.strip()
    if not tag_clean.startswith("@") and " " not in tag_clean:
        tag_clean = f"@{tag_clean}"

    members = db_get_chat_members(chat_id)
    # 1. Точное совпадение
    for m in members:
        if m == tag_clean:
            return m
    # 2. Без учета регистра
    for m in members:
        if m.lower() == tag_clean.lower():
            return m
    # 3. Визуальное совпадение (например, I vs l)
    norm = normalize_visual_username(tag_clean)
    for m in members:
        if normalize_visual_username(m) == norm:
            return m
    return tag_clean


def db_register_member(chat_id: int, username: str):
    """Регистрирует участника группы для последующей ротации."""
    if not username:
        return
    username = username.strip()
    if not username.startswith("@") and " " not in username:
        username = f"@{username}"

    # Проверяем, есть ли уже такой участник (включая нечувствительность к регистру и визуальные опечатки I/l)
    existing = resolve_member_tag(chat_id, username)
    members = db_get_chat_members(chat_id)
    if existing in members:
        return

    with db_session() as conn:
        cur = conn.cursor()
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

    # Если у задачи есть ответственный, но его еще нет в списке участников
    if task["assignee"]:
        resolved = resolve_member_tag(chat_id, task["assignee"])
        if resolved not in members:
            db_register_member(chat_id, task["assignee"])
            members = db_get_chat_members(chat_id)

    if not members:
        return False, None, None

    curr = resolve_member_tag(chat_id, task["assignee"]) if task["assignee"] else None
    if len(members) == 1 and curr == members[0]:
        return False, task["assignee"], members[0]

    if curr and curr in members:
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
    description: Optional[str] = None,
) -> int:
    now_iso = datetime.now(BOT_TZ).isoformat()
    remind_iso = remind_at.isoformat()

    # Регистрируем ответственного и автора (если не бот)
    if assignee:
        assignee = resolve_member_tag(chat_id, assignee)
        if not assignee.lower().endswith("bot"):
            db_register_member(chat_id, assignee)
    if creator_name and not creator_name.lower().endswith("bot"):
        db_register_member(chat_id, creator_name)

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO tasks (
                chat_id, text, description, assignee, creator_id, creator_name,
                created_at, remind_at, recurrence_rule
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                text,
                description,
                assignee,
                creator_id,
                creator_name,
                now_iso,
                remind_iso,
                recurrence_rule,
            ),
        )
        return cur.lastrowid


def db_add_group_task(
    chat_id: int,
    text: str,
    subtasks: list[dict],
    creator_id: int,
    creator_name: str,
    remind_at: datetime,
    recurrence_rule: str,
    description: Optional[str] = None,
) -> int:
    now_iso = datetime.now(BOT_TZ).isoformat()
    remind_iso = remind_at.isoformat()

    if creator_name and not creator_name.lower().endswith("bot"):
        db_register_member(chat_id, creator_name)

    for sub in subtasks:
        who = sub.get("assignee")
        if who:
            resolved_who = resolve_member_tag(chat_id, who)
            sub["assignee"] = resolved_who
            if not resolved_who.lower().endswith("bot"):
                db_register_member(chat_id, resolved_who)

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO tasks (
                chat_id, text, description, assignee, is_group, creator_id, creator_name,
                created_at, remind_at, recurrence_rule
            )
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                text,
                description,
                "Групповая",
                creator_id,
                creator_name,
                now_iso,
                remind_iso,
                recurrence_rule,
            ),
        )
        task_id = cur.lastrowid

        for idx, sub in enumerate(subtasks):
            cur.execute(
                """
                INSERT INTO subtasks (task_id, text, description, assignee, order_idx)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task_id, sub["text"], sub.get("description"), sub.get("assignee"), idx),
            )

        return task_id


def db_get_subtasks(task_id: int) -> list[sqlite3.Row]:
    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM subtasks WHERE task_id = ? ORDER BY order_idx ASC, id ASC",
            (task_id,),
        )
        return cur.fetchall()


def db_rotate_group_task(task_id: int) -> Tuple[bool, list[dict], list[dict]]:
    """
    Сдвигает исполнителей подзадач по кругу на 1 шаг.
    Возвращает (success, old_subtasks, new_subtasks).
    """
    subtasks = db_get_subtasks(task_id)
    if not subtasks:
        return False, [], []

    assignees = [s["assignee"] for s in subtasks]
    if len(subtasks) <= 1 or len(set(assignees)) <= 1:
        return False, [], []

    old_list = [
        {
            "id": s["id"],
            "text": s["text"],
            "description": s["description"] if "description" in s.keys() else None,
            "assignee": s["assignee"],
        }
        for s in subtasks
    ]

    # Сдвиг исполнителей по кругу: каждый участник переходит на следующую подзадачу (0 -> 1 -> 2 -> 0)
    shifted_assignees = [assignees[-1]] + assignees[:-1]

    new_list = []
    with db_session() as conn:
        cur = conn.cursor()
        for s, new_who in zip(subtasks, shifted_assignees):
            cur.execute("UPDATE subtasks SET assignee = ? WHERE id = ?", (new_who, s["id"]))
            new_list.append({
                "id": s["id"],
                "text": s["text"],
                "description": s["description"] if "description" in s.keys() else None,
                "assignee": new_who,
            })

    return True, old_list, new_list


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
        cur.execute("DELETE FROM subtasks WHERE task_id = ?", (task_id,))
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


def db_advance_task_to_next_run(task_id: int) -> Optional[datetime]:
    """Передвигает время напоминания постоянной задачи на следующий цикл."""
    task = db_get_task(task_id)
    if not task:
        return None

    now = datetime.now(BOT_TZ)
    next_run = calc_next_run(task["recurrence_rule"], now)
    next_iso = next_run.isoformat()

    with db_session() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE tasks
            SET remind_at = ?, is_reminded = 0
            WHERE id = ?
            """,
            (next_iso, task_id),
        )
        return next_run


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
    elif kind == "monthly":
        day = int(parts[1])
        hh = int(parts[2])
        mm = int(parts[3])
        return f"каждый месяц {day}-го числа в {hh:02d}:{mm:02d}"
    elif kind == "every_days":
        return f"каждые {parts[1]} дн. в {int(parts[2]):02d}:{int(parts[3]):02d}"
    elif kind == "every_hours":
        return f"каждые {parts[1]} ч."
    return rule


def calc_monthly_candidate(day: int, hh: int, mm: int, now: datetime) -> datetime:
    year = now.year
    month = now.month
    max_days = calendar.monthrange(year, month)[1]
    actual_day = min(day, max_days)
    candidate = now.replace(year=year, month=month, day=actual_day, hour=hh, minute=mm, second=0, microsecond=0)
    if candidate > now:
        return candidate
    next_year = year + (month // 12)
    next_month = (month % 12) + 1
    max_days_next = calendar.monthrange(next_year, next_month)[1]
    actual_day_next = min(day, max_days_next)
    return now.replace(year=next_year, month=next_month, day=actual_day_next, hour=hh, minute=mm, second=0, microsecond=0)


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
    elif kind == "monthly":
        day = int(parts[1])
        hh = int(parts[2])
        mm = int(parts[3])
        next_year = now.year + (now.month // 12)
        next_month = (now.month % 12) + 1
        max_days = calendar.monthrange(next_year, next_month)[1]
        actual_day = min(day, max_days)
        return now.replace(year=next_year, month=next_month, day=actual_day, hour=hh, minute=mm, second=0, microsecond=0)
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
    - каждый месяц 1 числа в 12:00 / каждое 1 число в 12:00 / каждый месяц в 12:00
    - каждые 3 дня / каждые 12 часов
    """
    # 0. Ежемесячные повторения:
    # Вариант A: "1 числа каждого месяца в 12:00"
    p_m1 = (
        r'\b(\d{1,2})(?:-?(?:е|го|ье|ья))?\s+числа\s+(?:кажд(?:ого\s+месяца|ый\s+месяц)|в\s+месяц)'
        r'(?:\s+(?:в\s+)?(\d{1,2})(?:[:.\s](\d{2}))?)?\b'
    )
    m_m1 = re.search(p_m1, text, re.IGNORECASE)
    if m_m1:
        day = int(m_m1.group(1))
        hh = int(m_m1.group(2)) if m_m1.group(2) else 12
        mm = int(m_m1.group(3)) if m_m1.group(3) else 0
        if 1 <= day <= 31:
            clean = (text[:m_m1.start()] + " " + text[m_m1.end():]).strip()
            rule = f"monthly:{day}:{hh:02d}:{mm:02d}"
            first_run = calc_monthly_candidate(day, hh, mm, now)
            return clean, rule, first_run

    # Вариант B: "каждое 1 число в 12:00" / "каждого 15 числа в 12:00"
    p_m2 = (
        r'\bкажд(?:ое|ого)\s+(\d{1,2})(?:-?(?:е|го|ье|ья))?\s+числ(?:о|а)'
        r'(?:\s+(?:в\s+)?(\d{1,2})(?:[:.\s](\d{2}))?)?\b'
    )
    m_m2 = re.search(p_m2, text, re.IGNORECASE)
    if m_m2:
        day = int(m_m2.group(1))
        hh = int(m_m2.group(2)) if m_m2.group(2) else 12
        mm = int(m_m2.group(3)) if m_m2.group(3) else 0
        if 1 <= day <= 31:
            clean = (text[:m_m2.start()] + " " + text[m_m2.end():]).strip()
            rule = f"monthly:{day}:{hh:02d}:{mm:02d}"
            first_run = calc_monthly_candidate(day, hh, mm, now)
            return clean, rule, first_run

    # Вариант C: "каждый месяц 1 числа в 12:00" / "каждый месяц 1-го числа" / "раз в месяц 5 числа"
    p_m3 = (
        r'\b(?:кажд(?:ый|ого)\s+месяц(?:а)?|раз\s+в\s+месяц)\s+(\d{1,2})(?:-?(?:е|го|ье|ья))?(?:\s+числ(?:а|о))?'
        r'(?:\s+(?:в\s+)?(\d{1,2})(?:[:.\s](\d{2}))?)?\b'
    )
    m_m3 = re.search(p_m3, text, re.IGNORECASE)
    if m_m3:
        day = int(m_m3.group(1))
        hh = int(m_m3.group(2)) if m_m3.group(2) else 12
        mm = int(m_m3.group(3)) if m_m3.group(3) else 0
        if 1 <= day <= 31:
            clean = (text[:m_m3.start()] + " " + text[m_m3.end():]).strip()
            rule = f"monthly:{day}:{hh:02d}:{mm:02d}"
            first_run = calc_monthly_candidate(day, hh, mm, now)
            return clean, rule, first_run

    # Вариант D: "каждый месяц в 12:00" / "раз в месяц в 12:00" / "каждый месяц" (число по умолчанию 1-е)
    p_m4 = (
        r'\b(?:кажд(?:ый|ого)\s+месяц(?:а)?|раз\s+в\s+месяц)'
        r'(?:\s+(?:в\s+)?(\d{1,2})(?:[:.\s](\d{2}))?)?\b'
    )
    m_m4 = re.search(p_m4, text, re.IGNORECASE)
    if m_m4:
        day = 1
        hh = int(m_m4.group(1)) if m_m4.group(1) else 12
        mm = int(m_m4.group(2)) if m_m4.group(2) else 0
        clean = (text[:m_m4.start()] + " " + text[m_m4.end():]).strip()
        rule = f"monthly:{day}:{hh:02d}:{mm:02d}"
        first_run = calc_monthly_candidate(day, hh, mm, now)
        return clean, rule, first_run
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


def extract_title_and_description(text: str) -> Tuple[str, Optional[str]]:
    """
    Разделяет текст задачи на краткое название и опциональное подробное описание.
    Поддерживает форматы:
    1) С новой строки:
       Пропылесосить
       Взять пылесос в шкафу
    2) Через разделитель | или //:
       Пропылесосить | Взять пылесос в шкафу
    3) Через ключевое слово 'описание:' / 'desc:':
       Пропылесосить описание: Взять пылесос в шкафу
    """
    text = text.strip()

    # 1. Многострочный ввод
    if "\n" in text:
        lines = [line.strip() for line in text.split("\n")]
        non_empty = [line for line in lines if line]
        if len(non_empty) > 1:
            title = non_empty[0]
            desc = "\n".join(non_empty[1:])
            desc = re.sub(r'^(?:описание|desc|description)\s*[:\-–—]?\s*', '', desc, flags=re.IGNORECASE).strip()
            title = re.sub(r'[\s\-–—:]+$', '', title).strip()
            title = re.sub(r'[ \t]+', ' ', title).strip()
            return title, (desc if desc else None)
        elif len(non_empty) == 1:
            text = non_empty[0]

    # 2. Разделители | или //
    delim = None
    if "|" in text:
        delim = "|"
    elif "//" in text:
        delim = "//"

    if delim:
        parts = text.split(delim, 1)
        cand_title = parts[0].strip()
        cand_desc = parts[1].strip()
        if cand_title and cand_desc:
            cand_desc = re.sub(r'^(?:описание|desc|description)\s*[:\-–—]?\s*', '', cand_desc, flags=re.IGNORECASE).strip()
            cand_title = re.sub(r'[\s\-–—:]+$', '', cand_title).strip()
            cand_title = re.sub(r'[ \t]+', ' ', cand_title).strip()
            return cand_title, (cand_desc if cand_desc else None)

    # 3. Ключевое слово 'описание:' / 'desc:'
    m = re.search(r'(?:^|[\s\-–—])(?:описание|desc|description)\s*[:\-–—]\s*(.+)$', text, re.IGNORECASE | re.DOTALL)
    if m:
        cand_title = text[:m.start()].strip()
        cand_desc = m.group(1).strip()
        if cand_title.endswith("(") and cand_desc.endswith(")"):
            cand_title = cand_title[:-1].strip()
            cand_desc = cand_desc[:-1].strip()
        cand_title = re.sub(r'[\s\-–—:]+$', '', cand_title).strip()
        cand_title = re.sub(r'[ \t]+', ' ', cand_title).strip()
        if cand_title and cand_desc:
            return cand_title, cand_desc

    # 4. В скобках в конце строки: Название (Описание)
    m_paren = re.search(r'\(([^)]+)\)\s*$', text)
    if m_paren:
        cand_title = text[:m_paren.start()].strip()
        cand_desc = m_paren.group(1).strip()
        cand_desc = re.sub(r'^(?:описание|desc|description)\s*[:\-–—]?\s*', '', cand_desc, flags=re.IGNORECASE).strip()
        cand_title = re.sub(r'[\s\-–—:]+$', '', cand_title).strip()
        cand_title = re.sub(r'[ \t]+', ' ', cand_title).strip()
        if cand_title and cand_desc:
            return cand_title, cand_desc

    text = re.sub(r'[ \t]+', ' ', text).strip()
    return text, None


def parse_task_command_input(
    raw: str,
    now: datetime,
    reply_user: Optional[types.User] = None,
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[datetime]]:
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
        title, description = extract_title_and_description(clean_text)
        return title, description, assignee, rule, first_run

    title, description = extract_title_and_description(text)
    return title, description, assignee, None, None


def parse_group_task_command_input(
    raw: str,
    now: datetime,
) -> Tuple[Optional[str], Optional[str], Optional[datetime], list[dict], Optional[str]]:
    """
    Парсит групповую задачу с подзадачами:
    /gtask Генеральная уборка каждую субботу в 11:00
    1. Помыть кухню @alex | Тщательно вымыть плиту и раковину
    2. Пропылесосить @ivan (взять пылесос в шкафу)
    3. Помыть ванную @masha // использовать синюю тряпку

    Возвращает (title, rule, first_run, subtasks, description).
    """
    raw = raw.strip()
    if not raw:
        return None, None, None, [], None

    lines = [line.strip() for line in raw.split("\n")]
    lines = [line for line in lines if line]

    if not lines:
        return None, None, None, [], None

    header = lines[0]
    subtask_lines = lines[1:]

    # Если введено всё в одну строку через точку с запятой
    if not subtask_lines and ";" in header:
        parts = header.split(";")
        header = parts[0].strip()
        subtask_lines = [p.strip() for p in parts[1:] if p.strip()]

    period_res = parse_periodicity(header, now)
    if not period_res:
        return header, None, None, [], None

    clean_header, rule, first_run = period_res
    title, description = extract_title_and_description(clean_header)

    subtasks = []
    for sub_line in subtask_lines:
        line_text = sub_line.strip()
        user_match = re.search(r'@([a-zA-Z0-9_]{3,32})', line_text)
        assignee = None
        if user_match:
            assignee = "@" + user_match.group(1)
            line_text = (line_text[:user_match.start()] + " " + line_text[user_match.end():]).strip()

        # Убираем нумерацию и маркеры списка
        line_text = re.sub(r'^(?:\d+[\.\)]|[-•*])\s*', '', line_text).strip()
        line_text = re.sub(r'[ \t]+', ' ', line_text).strip()

        if line_text:
            sub_title, sub_desc = extract_title_and_description(line_text)
            subtasks.append({
                "text": sub_title,
                "description": sub_desc,
                "assignee": assignee,
            })

    return title, rule, first_run, subtasks, description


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
    1) Название задачи (раскрывает таску полностью)
    2) Мусорка (🗑)
    3) Значок смены выполняющего (👤)
    """
    rows = []
    for t in tasks:
        tid = t["id"]
        is_group = bool(t["is_group"]) if "is_group" in t.keys() else False
        prefix = "👥 " if is_group else ""
        task_name = prefix + t["text"].strip()
        if len(task_name) > 24:
            task_name = task_name[:21] + "..."

        row = [
            InlineKeyboardButton(text=task_name, callback_data=f"view:{tid}"),
            InlineKeyboardButton(text="🗑", callback_data=f"del:{tid}"),
            InlineKeyboardButton(text="👤", callback_data=f"rotate:{tid}"),
        ]
        rows.append(row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_subtask_line(idx: int, s: sqlite3.Row | dict) -> str:
    text = s["text"]
    assignee = s["assignee"] if "assignee" in s.keys() else None
    desc = s["description"] if ("description" in s.keys() and s["description"]) else None
    who = f"**{assignee}**" if assignee else "*не назначен*"
    line = f"{idx}. {text} — {who}"
    if desc:
        line += f"\n   📝 _{desc}_"
    return line


def format_task_short_info(task: sqlite3.Row) -> str:
    """Форматирует краткую информацию: задача, описание (если есть), исполнитель/подзадачи и следующий срок."""
    next_time = format_dt(task["remind_at"])
    is_group = bool(task["is_group"]) if "is_group" in task.keys() else False

    if is_group:
        lines = [f"👥 **Групповая задача:** {task['text']}"]
        if "description" in task.keys() and task["description"]:
            lines.append(f"📝 **Описание:** {task['description']}")
        lines.append(f"⏰ **В следующий раз:** {next_time}\n")
        lines.append("📋 **Подзадачи:**")
        subtasks = db_get_subtasks(task["id"])
        if subtasks:
            for idx, s in enumerate(subtasks, 1):
                lines.append(format_subtask_line(idx, s))
        else:
            lines.append("*(нет подзадач)*")
        return "\n".join(lines)

    who = task["assignee"] if task["assignee"] else "не назначен"
    lines = [f"📌 **Задача:** {task['text']}"]
    if "description" in task.keys() and task["description"]:
        lines.append(f"📝 **Описание:** {task['description']}")
    lines.append(f"👤 **Исполнитель:** {who}")
    lines.append(f"⏰ **В следующий раз:** {next_time}")
    return "\n".join(lines)


def make_reminder_keyboard(task_id: int, is_group: bool = False) -> InlineKeyboardMarkup:
    btn_text = "👤 Сдвинуть исполнителей" if is_group else "👤 Сменить исполнителя"
    buttons = [
        [
            InlineKeyboardButton(text=btn_text, callback_data=f"rotate_rem:{task_id}"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ============================================================================
# ДИСПЕТЧЕР И ОБРАБОТЧИКИ
# ============================================================================

from aiogram import BaseMiddleware


class MemberTrackerMiddleware(BaseMiddleware):
    """Автоматически регистрирует участников группы при сообщениях, событиях входа и кликах."""
    async def __call__(self, handler, event, data):
        if isinstance(event, types.Message):
            chat_id = event.chat.id

            # 1. Автор сообщения
            if event.from_user and not event.from_user.is_bot:
                tag = f"@{event.from_user.username}" if event.from_user.username else event.from_user.full_name
                db_register_member(chat_id, tag)

            # 2. Добавленные в группу участники (сервисное сообщение Telegram)
            if event.new_chat_members:
                for new_m in event.new_chat_members:
                    if not new_m.is_bot:
                        tag = f"@{new_m.username}" if new_m.username else new_m.full_name
                        db_register_member(chat_id, tag)

            # 3. Автор сообщения, на которое ответили (reply)
            if event.reply_to_message and event.reply_to_message.from_user and not event.reply_to_message.from_user.is_bot:
                ru = event.reply_to_message.from_user
                tag = f"@{ru.username}" if ru.username else ru.full_name
                db_register_member(chat_id, tag)

            # 4. Любые упомянутые в тексте @username
            text = event.text or event.caption or ""
            for mention in re.findall(r'@([a-zA-Z0-9_]{3,32})', text):
                if not mention.lower().endswith("bot"):
                    db_register_member(chat_id, f"@{mention}")

        elif isinstance(event, types.CallbackQuery):
            if event.from_user and not event.from_user.is_bot and event.message:
                tag = f"@{event.from_user.username}" if event.from_user.username else event.from_user.full_name
                db_register_member(event.message.chat.id, tag)

        return await handler(event, data)


async def sync_chat_admins(bot: Bot, chat_id: int):
    """Синхронизирует администраторов чата через Telegram API."""
    try:
        admins = await bot.get_chat_administrators(chat_id)
        for admin in admins:
            if admin.user and not admin.user.is_bot:
                tag = f"@{admin.user.username}" if admin.user.username else admin.user.full_name
                db_register_member(chat_id, tag)
    except Exception as e:
        logger.debug("Не удалось получить администраторов чата %d: %s", chat_id, e)


dp = Dispatcher()
dp.message.outer_middleware(MemberTrackerMiddleware())
dp.callback_query.outer_middleware(MemberTrackerMiddleware())


@dp.chat_member()
async def handle_chat_member_updated(event: types.ChatMemberUpdated):
    """Автоматически регистрирует нового участника при вступлении или добавлении в группу."""
    if event.new_chat_member and event.new_chat_member.user and not event.new_chat_member.user.is_bot:
        if event.new_chat_member.status in ("member", "administrator", "creator", "restricted"):
            u = event.new_chat_member.user
            tag = f"@{u.username}" if u.username else u.full_name
            db_register_member(event.chat.id, tag)
            logger.info("Новый участник добавлен в круг группы %d: %s", event.chat.id, tag)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    greeting = (
        "👋 **Бот для управления постоянными задачами в группе!**\n\n"
        "📌 **Основные команды:**\n"
        "• `/tasks` — список всех задач с 3 кнопками управления\n"
        "• `/task <текст> <периодичность> [@ответственный] [| описание]` — одиночная задача\n"
        "• `/gtask <текст> <периодичность>` (со списком подзадач) — групповая задача\n"
        "• `/help` — примеры и справка\n\n"
        "В списке `/tasks` для каждой задачи:\n"
        "1️⃣ **📖** — раскрыть задачу полностью\n"
        "2️⃣ **🗑** — удалить задачу\n"
        "3️⃣ **👤** — **переключить на следующего участника группы по кругу!**"
    )
    await message.answer(greeting, parse_mode="Markdown")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    help_text = (
        "📖 **Гайд по использованию:**\n\n"
        "1️⃣ **Одиночная задача (`/task`):**\n"
        "• `/task Пропылесосить каждую пятницу в 12:00 @alex`\n"
        "• `/task Оплатить интернет каждый месяц 1 числа в 12:00 @ivan`\n"
        "• С описанием:\n"
        "  `/task Пропылесосить каждую пятницу в 12:00 @alex | Взять пылесос в шкафу`\n\n"
        "2️⃣ **Групповая задача с подзадачами (`/gtask`):**\n"
        "Одна большая задача, у которой есть подзадачи, и у каждой подзадачи свой исполнитель.\n"
        "Для подзадач тоже можно указывать описание (через `|`, `//` или в скобках `(...)`)!\n"
        "```text\n"
        "/gtask Генеральная уборка каждую субботу в 11:00\n"
        "1. Помыть кухню @alex | Вымыть плиту и раковину\n"
        "2. Пропылесосить коридор @ivan (взять пылесос в шкафу)\n"
        "3. Вымыть ванную @masha // синяя тряпка\n"
        "```\n"
        "3️⃣ **Форматы расписания:**\n"
        "• Ежемесячно: `каждый месяц 1 числа в 12:00`, `20 числа каждого месяца в 10:00`, `каждое 1 число в 12:00`, `каждый месяц в 12:00`\n"
        "• По дням недели: `каждую пятницу в 12:00`, `каждый понедельник 09:30`\n"
        "• Каждый день: `каждый день в 19:00`\n"
        "• Интервалы: `каждые 3 дня`, `каждые 12 часов`\n\n"
        "4️⃣ **Автоматическая смена ответственного:**\n"
        "• Для обычной задачи: переключает исполнителя по кругу.\n"
        "• Для групповой задачи: **сдвигает все подзадачи по кругу на 1 шаг** (каждый переходит на следующую обязанность)!\n\n"
        "5️⃣ **Управление (`/tasks`):**\n"
        "• `[Название / 👥 Название]` — открыть задачу с подробностями и подзадачами\n"
        "• `🗑` — удалить задачу\n"
        "• `👤` — сдвинуть исполнителей по кругу"
    )
    await message.answer(help_text, parse_mode="Markdown")


@dp.message(Command("task"))
async def cmd_task(message: types.Message, command: CommandObject):
    raw_args = command.args
    if not raw_args:
        await message.reply(
            "❗ Укажите, что нужно делать, как часто и кто ответственный.\n\n"
            "**Примеры:**\n"
            "• `/task Пропылесосить каждую пятницу в 12:00 @alex`\n"
            "• `/task Оплатить интернет каждый месяц 1 числа в 12:00 @ivan`\n"
            "• `/task Пропылесосить каждую пятницу в 12:00 @alex | Взять пылесос в шкафу` (с описанием)\n"
            "• Или со следующей строки:\n"
            "`/task Пропылесосить каждую пятницу в 12:00 @alex`\n"
            "`Взять пылесос в шкафу`",
            parse_mode="Markdown",
        )
        return

    now = datetime.now(BOT_TZ)
    reply_user = message.reply_to_message.from_user if message.reply_to_message else None

    text, description, assignee, rule, first_run = parse_task_command_input(raw_args, now, reply_user)

    if not text:
        await message.reply("❗ Текст задачи не может быть пустым.")
        return

    if not rule or not first_run:
        await message.reply(
            "❗ Укажите периодичность задачи!\n\n"
            "**Примеры:**\n"
            "• `каждый месяц 1 числа в 12:00` (или `20 числа каждого месяца в 10:00`)\n"
            "• `каждую пятницу в 12:00` (или `каждую пятницу в 12 00`)\n"
            "• `каждый понедельник 09:30`\n"
            "• `каждый день в 19:00`\n"
            "• `каждые 3 дня`\n\n"
            "**С описанием:**\n"
            "• `/task Пропылесосить каждую пятницу в 12:00 @alex | Взять пылесос в шкафу`",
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
        description=description,
        assignee=assignee,
        creator_id=message.from_user.id,
        creator_name=creator_name,
        remind_at=first_run,
        recurrence_rule=rule,
    )

    who_str = f"👤 Ответственный: **{assignee}**" if assignee else "👤 Ответственный: *не назначен*"
    lines = [
        f"✅ **Постоянная задача #{task_id} создана!**\n",
        f"📌 **{text}**",
    ]
    if description:
        lines.append(f"📝 **Описание:** {description}")
    lines.append(who_str)
    lines.append(f"🔁 Периодичность: **{format_rule_desc(rule)}**")
    lines.append(f"⏰ Первое напоминание: **{format_dt(first_run.isoformat())}**")
    desc = "\n".join(lines)

    detail_btn = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📖 Открыть в /tasks", callback_data=f"view:{task_id}")]]
    )
    try:
        await message.answer(desc, reply_markup=detail_btn, parse_mode="Markdown")
    except Exception:
        await message.answer(desc, reply_markup=detail_btn)


@dp.message(Command("gtask"))
async def cmd_gtask(message: types.Message, command: CommandObject):
    raw_args = command.args
    if not raw_args:
        await message.reply(
            "👥 **Создание групповой задачи с подзадачами:**\n\n"
            "**Формат:**\n"
            "`/gtask <Название> <расписание>`\n"
            "`1. <Подзадача 1> @ответственный1`\n"
            "`2. <Подзадача 2> @ответственный2`\n"
            "`3. <Подзадача 3> @ответственный3`\n\n"
            "**Пример:**\n"
            "```text\n"
            "/gtask Генеральная уборка каждую субботу в 11:00\n"
            "1. Помыть кухню @alex | Вымыть плиту и раковину\n"
            "2. Пропылесосить коридор @ivan (взять пылесос в шкафу)\n"
            "3. Вымыть ванную @masha // синяя тряпка\n"
            "```",
            parse_mode="Markdown",
        )
        return

    now = datetime.now(BOT_TZ)
    await sync_chat_admins(message.bot, message.chat.id)

    title, rule, first_run, subtasks, description = parse_group_task_command_input(raw_args, now)

    if not title:
        await message.reply("❗ Укажите название групповой задачи.")
        return

    if not rule or not first_run:
        await message.reply(
            "❗ Укажите периодичность для групповой задачи в первой строке!\n\n"
            "**Пример:**\n"
            "• `каждый месяц 1 числа в 11:00`\n"
            "• `каждую субботу в 11:00`\n"
            "• `каждую пятницу в 12:00`\n"
            "• `каждый понедельник 09:30`",
            parse_mode="Markdown",
        )
        return

    if not subtasks:
        await message.reply(
            "❗ Укажите хотя бы одну подзадачу со следующей строки!\n\n"
            "**Пример:**\n"
            "```text\n"
            "/gtask Генеральная уборка каждую субботу в 11:00\n"
            "1. Помыть кухню @alex | Вымыть плиту и раковину\n"
            "2. Пропылесосить коридор @ivan (взять пылесос в шкафу)\n"
            "3. Вымыть ванную @masha // синяя тряпка\n"
            "```",
            parse_mode="Markdown",
        )
        return

    creator_name = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else message.from_user.full_name
    )

    task_id = db_add_group_task(
        chat_id=message.chat.id,
        text=title,
        subtasks=subtasks,
        creator_id=message.from_user.id,
        creator_name=creator_name,
        remind_at=first_run,
        recurrence_rule=rule,
        description=description,
    )

    lines = [
        f"✅ **Групповая задача #{task_id} создана!**\n",
        f"👥 **{title}**",
    ]
    if description:
        lines.append(f"📝 **Описание:** {description}")
    lines.append(f"🔁 Периодичность: **{format_rule_desc(rule)}**")
    lines.append(f"⏰ Первое напоминание: **{format_dt(first_run.isoformat())}**\n")
    lines.append("📋 **Подзадачи:**")
    for idx, s in enumerate(subtasks, 1):
        lines.append(format_subtask_line(idx, s))

    desc = "\n".join(lines)
    detail_btn = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📖 Открыть в /tasks", callback_data=f"view:{task_id}")]]
    )
    try:
        await message.answer(desc, reply_markup=detail_btn, parse_mode="Markdown")
    except Exception:
        await message.answer(desc, reply_markup=detail_btn)


@dp.message(Command("tasks"))
async def cmd_tasks(message: types.Message):
    await sync_chat_admins(message.bot, message.chat.id)
    tasks = db_get_all_tasks(message.chat.id)

    if not tasks:
        await message.answer(
            "ℹ️ **Задач пока нет.**\n"
            "Создайте новую: `/task Пропылесосить каждую пятницу в 12:00 @alex`",
            parse_mode="Markdown",
        )
        return

    keyboard = make_tasks_keyboard(tasks)
    await message.answer("📋 **Задачи:**", reply_markup=keyboard, parse_mode="Markdown")


# ============================================================================
# ОБРАБОТЧИКИ CALLBACK КНОПОК
# ============================================================================

# 1) НАЖАТИЕ НА НАЗВАНИЕ / ОПИСАНИЕ ЗАДАЧИ
@dp.callback_query(F.data.startswith("view:"))
async def callback_view_task(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)

    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    await callback.answer()
    text = format_task_short_info(task)
    try:
        await callback.message.answer(text, parse_mode="Markdown")
    except Exception:
        await callback.message.answer(text)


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

    keyboard = make_tasks_keyboard(tasks)
    await callback.message.edit_text("📋 **Задачи:**", reply_markup=keyboard, parse_mode="Markdown")


# 3) ПОМЕНЯТЬ ОТВЕТСТВЕННОГО АВТОМАТИЧЕСКИ ПО КРУГУ (ИЗ СПИСКА /tasks)
@dp.callback_query(F.data.startswith("rotate:"))
async def callback_rotate_assignee_list(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)
    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    is_group = bool(task["is_group"]) if "is_group" in task.keys() else False
    if is_group:
        success, old_subs, new_subs = db_rotate_group_task(task_id)
        if not success:
            await callback.answer(
                "ℹ️ Невозможно сдвинуть исполнителей (нужно минимум 2 разные подзадачи с разными исполнителями).",
                show_alert=True,
            )
            return

        await callback.answer("👤 Обязанности сдвинуты по кругу!")
        lines = [
            "🔄 **Исполнители подзадач обновлены!**\n",
            f"👥 **Задача:** {task['text']}",
        ]
        if "description" in task.keys() and task["description"]:
            lines.append(f"📝 **Описание:** {task['description']}")
        lines.append(f"⏰ **В следующий раз:** {format_dt(task['remind_at'])}\n")
        lines.append("📋 **Новое распределение:**")
        for idx, s in enumerate(new_subs, 1):
            lines.append(format_subtask_line(idx, s))
        text = "\n".join(lines)
        try:
            await callback.message.answer(text, parse_mode="Markdown")
        except Exception:
            await callback.message.answer(text)
        return

    await sync_chat_admins(callback.bot, callback.message.chat.id)
    success, old_who, new_who = db_rotate_task_assignee(task_id)

    if not success:
        await callback.answer(
            "ℹ️ В круге пока только 1 участник.\n"
            "Чтобы добавить других, пусть они напишут любое сообщение в группу или упомяните их через @юзернейм!",
            show_alert=True,
        )
        return

    await callback.answer(f"👤 Назначен {new_who}")

    task = db_get_task(task_id)
    lines = [
        "🔄 **Исполнитель обновлен!**\n",
        f"📌 **Задача:** {task['text']}",
    ]
    if "description" in task.keys() and task["description"]:
        lines.append(f"📝 **Описание:** {task['description']}")
    lines.append(f"👤 **Исполнитель:** {new_who}")
    lines.append(f"⏰ **В следующий раз:** {format_dt(task['remind_at'])}")
    text = "\n".join(lines)
    try:
        await callback.message.answer(text, parse_mode="Markdown")
    except Exception:
        await callback.message.answer(text)


# СМЕНА ПОД НАПОМИНАНИЕМ
@dp.callback_query(F.data.startswith("rotate_rem:"))
async def callback_rotate_assignee_reminder(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    task = db_get_task(task_id)
    if not task:
        await callback.answer("Задача не найдена!", show_alert=True)
        return

    is_group = bool(task["is_group"]) if "is_group" in task.keys() else False
    if is_group:
        success, old_subs, new_subs = db_rotate_group_task(task_id)
        if not success:
            await callback.answer(
                "ℹ️ Невозможно сдвинуть исполнителей (нужно минимум 2 разные подзадачи с разными исполнителями).",
                show_alert=True,
            )
            return

        rule_desc = format_rule_desc(task["recurrence_rule"])
        await callback.answer("👤 Обязанности сдвинуты!")

        lines = [
            f"🔔 **НАПОМИНАНИЕ ПО ГРУППОВОЙ ЗАДАЧЕ #{task_id}!**\n",
            f"👥 **{task['text']}**",
        ]
        if "description" in task.keys() and task["description"]:
            lines.append(f"📝 {task['description']}")
        lines.append(f"🔁 Расписание: **{rule_desc}**\n")
        lines.append("📋 **Подзадачи (сдвинуты по кругу):**")
        for idx, s in enumerate(new_subs, 1):
            lines.append(format_subtask_line(idx, s))
        text = "\n".join(lines)
        keyboard = make_reminder_keyboard(task_id, is_group=True)
        try:
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
        except Exception:
            await callback.message.edit_text(text, reply_markup=keyboard)
        return

    await sync_chat_admins(callback.bot, callback.message.chat.id)
    success, old_who, new_who = db_rotate_task_assignee(task_id)

    if not success:
        await callback.answer(
            "ℹ️ В круге пока только 1 участник.\n"
            "Чтобы добавить других, пусть они напишут любое сообщение в группу или упомяните их через @юзернейм!",
            show_alert=True,
        )
        return

    rule_desc = format_rule_desc(task["recurrence_rule"])
    await callback.answer(f"👤 Ответственный: {new_who}")

    lines = [
        f"🔔 **НАПОМИНАНИЕ ПО ПОСТОЯННОЙ ЗАДАЧЕ #{task_id}!**\n",
        f"📌 **{task['text']}**",
    ]
    if "description" in task.keys() and task["description"]:
        lines.append(f"📝 {task['description']}")
    lines.append(f"👤 Ответственный: **{new_who}** (сменился: {old_who} ➡️ {new_who})")
    lines.append(f"🔁 Расписание: **{rule_desc}**")
    text = "\n".join(lines)
    keyboard = make_reminder_keyboard(task_id, is_group=False)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="Markdown")
    except Exception:
        await callback.message.edit_text(text, reply_markup=keyboard)


# ОБРАБОТЧИК ДЛЯ УСТАРЕВШИХ КНОПОК
@dp.callback_query(F.data.startswith("done:"))
async def callback_done(callback: types.CallbackQuery):
    await callback.answer("Кнопка 'Выполнено' больше не используется.", show_alert=True)


# КНОПКА "ОБНОВИТЬ СПИСОК"
# КНОПКА "ОБНОВИТЬ СПИСОК / НАЗАД"
@dp.callback_query(F.data == "refresh_tasks")
async def callback_refresh_tasks(callback: types.CallbackQuery):
    tasks = db_get_all_tasks(callback.message.chat.id)

    if not tasks:
        await callback.answer("Список задач пуст")
        await callback.message.edit_text("ℹ️ **Задач пока нет.**", parse_mode="Markdown")
        return

    keyboard = make_tasks_keyboard(tasks)
    try:
        await callback.message.edit_text("📋 **Задачи:**", reply_markup=keyboard, parse_mode="Markdown")
        await callback.answer()
    except Exception:
        await callback.answer()


# ============================================================================
# РЕГИСТРАЦИЯ КОМАНД В ТЕЛЕГРАМ
# ============================================================================

async def setup_bot_commands(bot: Bot):
    commands = [
        BotCommand(command="tasks", description="Список задач (с 3 кнопками управления)"),
        BotCommand(command="task", description="Создать одиночную задачу: /task <текст>"),
        BotCommand(command="gtask", description="Создать групповую задачу: /gtask <текст>"),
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
                is_group = bool(task["is_group"]) if "is_group" in task.keys() else False

                if is_group:
                    subtasks = db_get_subtasks(task_id)
                    lines = [
                        f"🔔 **НАПОМИНАНИЕ ПО ГРУППОВОЙ ЗАДАЧЕ #{task_id}!**\n",
                        f"👥 **{task_text}**",
                    ]
                    if "description" in task.keys() and task["description"]:
                        lines.append(f"📝 {task['description']}")
                    lines.append(f"🔁 Расписание: **{rule_desc}**\n")
                    lines.append("📋 **Подзадачи:**")
                    if subtasks:
                        for idx, s in enumerate(subtasks, 1):
                            lines.append(format_subtask_line(idx, s))
                    else:
                        lines.append("*(нет подзадач)*")
                    text = "\n".join(lines)
                else:
                    assignee_tag = assignee if assignee else "Коллеги (не назначен)"
                    lines = [
                        f"🔔 **НАПОМИНАНИЕ ПО ПОСТОЯННОЙ ЗАДАЧЕ #{task_id}!**\n",
                        f"📌 **{task_text}**",
                    ]
                    if "description" in task.keys() and task["description"]:
                        lines.append(f"📝 {task['description']}")
                    lines.append(f"👤 Ответственный: **{assignee_tag}**")
                    lines.append(f"🔁 Расписание: **{rule_desc}**")
                    text = "\n".join(lines)

                keyboard = make_reminder_keyboard(task_id, is_group=is_group)

                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        reply_markup=keyboard,
                        parse_mode="Markdown",
                    )
                    db_advance_task_to_next_run(task_id)
                    logger.info("Напоминание по задаче #%d отправлено в чат %d (передвинуто на следующий цикл)", task_id, chat_id)
                except Exception as send_err:
                    try:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=text,
                            reply_markup=keyboard,
                        )
                        db_advance_task_to_next_run(task_id)
                    except Exception as fallback_err:
                        logger.error("Ошибка отправки напоминания #%d в чат %d: %s", task_id, chat_id, fallback_err)
                        db_advance_task_to_next_run(task_id)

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
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
