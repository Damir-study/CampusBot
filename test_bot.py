import os
import unittest
from datetime import datetime, timedelta
import tempfile
from pathlib import Path
import zoneinfo

# Point DB to temporary path before importing
test_dir = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = str(Path(test_dir.name) / "test_tasks.db")
os.environ["TIMEZONE"] = "Europe/Moscow"

import bot

class TestBotLogic(unittest.TestCase):
    def setUp(self):
        bot.DB_PATH = Path(test_dir.name) / f"test_{datetime.now().timestamp()}.db"
        bot.init_db()
        self.now = datetime(2026, 10, 4, 14, 0, 0, tzinfo=bot.BOT_TZ)

    def test_database_crud(self):
        # 1. Add task
        task_id = bot.db_add_task(
            chat_id=12345,
            text="Купить кофе",
            assignee="@alex",
            creator_id=999,
            creator_name="@boss",
            remind_at=self.now + timedelta(hours=2)
        )
        self.assertIsInstance(task_id, int)

        # 2. Get task
        task = bot.db_get_task(task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task["text"], "Купить кофе")
        self.assertEqual(task["assignee"], "@alex")
        self.assertEqual(task["is_completed"], 0)

        # 3. Active tasks
        active = bot.db_get_active_tasks(12345)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], task_id)

        # 4. My tasks
        my_tasks = bot.db_get_my_tasks(12345, "alex")
        self.assertEqual(len(my_tasks), 1)

        other_tasks = bot.db_get_my_tasks(12345, "maria")
        self.assertEqual(len(other_tasks), 0)

        # 5. Pending reminders
        pending = bot.db_get_pending_reminders(self.now + timedelta(hours=3))
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], task_id)

        bot.db_mark_reminded(task_id)
        pending_after = bot.db_get_pending_reminders(self.now + timedelta(hours=3))
        self.assertEqual(len(pending_after), 0)

        # 6. Complete task
        ok = bot.db_complete_task(task_id, "@alex")
        self.assertTrue(ok)
        task_completed = bot.db_get_task(task_id)
        self.assertEqual(task_completed["is_completed"], 1)
        self.assertEqual(task_completed["completed_by"], "@alex")

        # Active tasks should now be empty
        self.assertEqual(len(bot.db_get_active_tasks(12345)), 0)

        # 7. Delete task
        self.assertTrue(bot.db_delete_task(task_id))
        self.assertIsNone(bot.db_get_task(task_id))

    def test_parse_task_input(self):
        # Case 1: text + assignee + relative minutes
        text, assignee, rem = bot.parse_task_input("сделать релиз @ivan через 30 минут", self.now)
        self.assertEqual(text, "сделать релиз")
        self.assertEqual(assignee, "@ivan")
        self.assertEqual(rem, self.now + timedelta(minutes=30))

        # Case 2: text + tomorrow HH:MM
        text, assignee, rem = bot.parse_task_input("позвонить в банк завтра 11:30", self.now)
        self.assertEqual(text, "позвонить в банк")
        self.assertIsNone(assignee)
        expected_time = (self.now + timedelta(days=1)).replace(hour=11, minute=30, second=0, microsecond=0)
        self.assertEqual(rem, expected_time)

        # Case 3: text + fixed date
        text, assignee, rem = bot.parse_task_input("дедлайн проекта 25.10 18:00 @team", self.now)
        self.assertEqual(text, "дедлайн проекта")
        self.assertEqual(assignee, "@team")
        expected_date = datetime(2026, 10, 25, 18, 0, 0, tzinfo=bot.BOT_TZ)
        self.assertEqual(rem, expected_date)

        # Case 4: task without time
        text, assignee, rem = bot.parse_task_input("простая задача без срока", self.now)
        self.assertEqual(text, "простая задача без срока")
        self.assertIsNone(assignee)
        self.assertIsNone(rem)

if __name__ == "__main__":
    unittest.main()
