import os
import unittest
from datetime import datetime, timedelta
import tempfile
from pathlib import Path

test_dir = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = str(Path(test_dir.name) / "test_tasks.db")
os.environ["TIMEZONE"] = "Europe/Moscow"

import bot

class TestBotRotation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.DB_PATH = Path(test_dir.name) / f"test_{datetime.now().timestamp()}.db"
        bot.init_db()
        self.now = datetime(2026, 10, 4, 14, 0, 0, tzinfo=bot.BOT_TZ)

    def test_member_rotation_in_circle(self):
        chat_id = 777
        bot.db_register_member(chat_id, "@alex")
        bot.db_register_member(chat_id, "@ivan")
        bot.db_register_member(chat_id, "@masha")

        # Confirm members saved in order
        saved = bot.db_get_chat_members(chat_id)
        self.assertEqual(saved, ["@alex", "@ivan", "@masha"])

        # Add task with @alex
        task_id = bot.db_add_task(
            chat_id=chat_id,
            text="Пылесосить",
            assignee="@alex",
            creator_id=1,
            creator_name="@alex",
            remind_at=self.now + timedelta(days=5),
            recurrence_rule="weekly:4:12:00"
        )

        # 1-й клик: @alex -> @ivan
        ok, old_who, new_who = bot.db_rotate_task_assignee(task_id)
        self.assertTrue(ok)
        self.assertEqual(old_who, "@alex")
        self.assertEqual(new_who, "@ivan")
        self.assertEqual(bot.db_get_task(task_id)["assignee"], "@ivan")

        # 2-й клик: @ivan -> @masha
        ok, old_who, new_who = bot.db_rotate_task_assignee(task_id)
        self.assertTrue(ok)
        self.assertEqual(old_who, "@ivan")
        self.assertEqual(new_who, "@masha")
        self.assertEqual(bot.db_get_task(task_id)["assignee"], "@masha")

        # 3-й клик: @masha -> @alex (замыкание круга)
        ok, old_who, new_who = bot.db_rotate_task_assignee(task_id)
        self.assertTrue(ok)
        self.assertEqual(old_who, "@masha")
        self.assertEqual(new_who, "@alex")
        self.assertEqual(bot.db_get_task(task_id)["assignee"], "@alex")

    def test_keyboard_structure(self):
        bot.db_add_task(
            chat_id=999,
            text="Задача 1",
            assignee="@alex",
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="weekly:5:12:00"
        )
        tasks = bot.db_get_all_tasks(999)
        keyboard = bot.make_tasks_keyboard(tasks)

        # 3 кнопки в строке: название, мусорка, значок смены
        row = keyboard.inline_keyboard[0]
        self.assertEqual(len(row), 3)
        self.assertEqual(row[0].text, "Задача 1")
        self.assertTrue(row[0].callback_data.startswith("view:"))
        self.assertEqual(row[1].text, "🗑")
        self.assertTrue(row[1].callback_data.startswith("del:"))
        self.assertEqual(row[2].text, "👤")
        self.assertTrue(row[2].callback_data.startswith("rotate:"))

    def test_parse_friday_and_space_time(self):
        raw = "пылесосить каждую пятницу в 12 00 @alex"
        text, desc, who, rule, run = bot.parse_task_command_input(raw, self.now)
        self.assertEqual(text, "пылесосить")
        self.assertIsNone(desc)
        self.assertEqual(who, "@alex")
        self.assertEqual(rule, "weekly:4:12:00")
        self.assertEqual(run.weekday(), 4)
        self.assertEqual(run.hour, 12)

    def test_parse_task_with_pipe_description(self):
        raw = "пылесосить каждую пятницу в 12 00 @alex | Взять пылесос в шкафу"
        text, desc, who, rule, run = bot.parse_task_command_input(raw, self.now)
        self.assertEqual(text, "пылесосить")
        self.assertEqual(desc, "Взять пылесос в шкафу")
        self.assertEqual(who, "@alex")
        self.assertEqual(rule, "weekly:4:12:00")

    def test_parse_task_with_multiline_description(self):
        raw = "пылесосить каждую пятницу в 12 00 @alex\nВзять пылесос в шкафу\nПочистить фильтр"
        text, desc, who, rule, run = bot.parse_task_command_input(raw, self.now)
        self.assertEqual(text, "пылесосить")
        self.assertEqual(desc, "Взять пылесос в шкафу\nПочистить фильтр")
        self.assertEqual(who, "@alex")
        self.assertEqual(rule, "weekly:4:12:00")

    def test_parse_task_with_keyword_description(self):
        raw = "пылесосить каждую пятницу в 12 00 @alex описание: Взять пылесос в шкафу"
        text, desc, who, rule, run = bot.parse_task_command_input(raw, self.now)
        self.assertEqual(text, "пылесосить")
        self.assertEqual(desc, "Взять пылесос в шкафу")
        self.assertEqual(who, "@alex")
        self.assertEqual(rule, "weekly:4:12:00")

    def test_format_task_short_info_with_and_without_description(self):
        # Без описания
        tid1 = bot.db_add_task(
            chat_id=111,
            text="Помыть полы",
            assignee="@masha",
            creator_id=1,
            creator_name="@alex",
            remind_at=self.now,
            recurrence_rule="weekly:5:12:00"
        )
        task1 = bot.db_get_task(tid1)
        info1 = bot.format_task_short_info(task1)
        self.assertIn("Помыть полы", info1)
        self.assertIn("@masha", info1)
        self.assertNotIn("Описание:", info1)

        # С описанием
        tid2 = bot.db_add_task(
            chat_id=111,
            text="Помыть полы",
            assignee="@masha",
            creator_id=1,
            creator_name="@alex",
            remind_at=self.now,
            recurrence_rule="weekly:5:12:00",
            description="Использовать швабру из ванной"
        )
        task2 = bot.db_get_task(tid2)
        info2 = bot.format_task_short_info(task2)
        self.assertIn("Помыть полы", info2)
        self.assertIn("Использовать швабру из ванной", info2)
        self.assertIn("Описание:", info2)

    def test_advance_task_to_next_run(self):
        task_id = bot.db_add_task(
            chat_id=222,
            text="Вынести мусор",
            assignee="@ivan",
            creator_id=1,
            creator_name="@alex",
            remind_at=self.now,
            recurrence_rule="weekly:4:12:00"
        )
        next_run = bot.db_advance_task_to_next_run(task_id)
        self.assertIsNotNone(next_run)
        updated_task = bot.db_get_task(task_id)
        self.assertEqual(updated_task["remind_at"], next_run.isoformat())
        self.assertEqual(updated_task["is_reminded"], 0)

    def test_reminder_keyboard_has_no_done_button(self):
        kb = bot.make_reminder_keyboard(123)
        all_texts = [btn.text for row in kb.inline_keyboard for btn in row]
        all_callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertNotIn("✅ Выполнено", all_texts)
        self.assertFalse(any(c.startswith("done:") for c in all_callbacks))
        self.assertTrue(any(c.startswith("rotate_rem:") for c in all_callbacks))

    async def test_middleware_tracks_mentions_and_new_members(self):
        from unittest.mock import AsyncMock, MagicMock
        mw = bot.MemberTrackerMiddleware()
        handler = AsyncMock()

        chat_id = 888
        new_user = MagicMock()
        new_user.is_bot = False
        new_user.username = "newbie"

        event = MagicMock(spec=bot.types.Message)
        event.chat = MagicMock()
        event.chat.id = chat_id
        event.from_user = MagicMock()
        event.from_user.is_bot = False
        event.from_user.username = "inviter"
        event.new_chat_members = [new_user]
        event.reply_to_message = None
        event.text = "Добро пожаловать @guest!"
        event.caption = None

        await mw(handler, event, {})

        members = bot.db_get_chat_members(chat_id)
        self.assertIn("@inviter", members)
        self.assertIn("@newbie", members)
        self.assertIn("@guest", members)

if __name__ == "__main__":
    unittest.main()
