import os
import unittest
from datetime import datetime, timedelta
import tempfile
from pathlib import Path

test_dir = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = str(Path(test_dir.name) / "test_tasks.db")
os.environ["TIMEZONE"] = "Europe/Moscow"

import bot

class TestBotRefactored(unittest.TestCase):
    def setUp(self):
        bot.DB_PATH = Path(test_dir.name) / f"test_{datetime.now().timestamp()}.db"
        bot.init_db()
        self.now = datetime(2026, 10, 4, 14, 0, 0, tzinfo=bot.BOT_TZ)  # Sunday 14:00

    def test_task_creation_and_lifecycle(self):
        # 1. Add permanent recurring task
        first_run = self.now + timedelta(days=6)  # next Saturday
        task_id = bot.db_add_task(
            chat_id=123,
            text="Пропылесосить",
            assignee="@alex",
            creator_id=1,
            creator_name="@boss",
            remind_at=first_run,
            recurrence_rule="weekly:5:12:00"
        )
        self.assertIsInstance(task_id, int)

        # 2. Get all tasks for /tasks
        tasks = bot.db_get_all_tasks(123)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["text"], "Пропылесосить")
        self.assertEqual(tasks[0]["assignee"], "@alex")

        # 3. Change assignee (3-я кнопка)
        bot.db_assign_task(task_id, "@maria")
        updated = bot.db_get_task(task_id)
        self.assertEqual(updated["assignee"], "@maria")

        # 4. Complete task (reschedules next run)
        success, next_run = bot.db_complete_task(task_id, "@maria")
        self.assertTrue(success)
        self.assertIsNotNone(next_run)
        self.assertEqual(next_run.weekday(), 5)

        # Task remains in active list because it is permanent
        tasks_after_done = bot.db_get_all_tasks(123)
        self.assertEqual(len(tasks_after_done), 1)

        # 5. Delete task (2-я кнопка)
        bot.db_delete_task(task_id)
        self.assertEqual(len(bot.db_get_all_tasks(123)), 0)

    def test_keyboard_structure(self):
        # Test that keyboard has exactly 3 buttons per task in each row
        bot.db_add_task(
            chat_id=999,
            text="Задача 1",
            assignee="@alex",
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="weekly:5:12:00"
        )
        bot.db_add_task(
            chat_id=999,
            text="Задача 2",
            assignee="@ivan",
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="daily:18:00"
        )
        tasks = bot.db_get_all_tasks(999)
        keyboard = bot.make_tasks_keyboard(tasks)

        # Row 1 (Task 1) -> 3 buttons
        self.assertEqual(len(keyboard.inline_keyboard[0]), 3)
        self.assertTrue(keyboard.inline_keyboard[0][0].callback_data.startswith("view:"))
        self.assertTrue(keyboard.inline_keyboard[0][1].callback_data.startswith("del:"))
        self.assertTrue(keyboard.inline_keyboard[0][2].callback_data.startswith("change_assignee:"))

        # Row 2 (Task 2) -> 3 buttons
        self.assertEqual(len(keyboard.inline_keyboard[1]), 3)

    def test_parse_task_command_input(self):
        # Parse Saturday weekly
        raw1 = "Пропылесосить каждую субботу в 12:00 @alex"
        text1, who1, rule1, run1 = bot.parse_task_command_input(raw1, self.now)
        self.assertEqual(text1, "Пропылесосить")
        self.assertEqual(who1, "@alex")
        self.assertEqual(rule1, "weekly:5:12:00")
        self.assertEqual(run1.weekday(), 5)
        self.assertEqual(run1.hour, 12)

        # Parse Friday weekly with space in time '12 00'
        raw3 = "пылесосить каждую пятницу в 12 00"
        text3, who3, rule3, run3 = bot.parse_task_command_input(raw3, self.now)
        self.assertEqual(text3, "пылесосить")
        self.assertEqual(rule3, "weekly:4:12:00")
        self.assertEqual(run3.weekday(), 4)  # Friday is 4
        self.assertEqual(run3.hour, 12)
        self.assertEqual(run3.minute, 0)

if __name__ == "__main__":
    unittest.main()
