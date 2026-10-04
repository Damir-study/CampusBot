import os
import unittest
from datetime import datetime, timedelta
import tempfile
from pathlib import Path

test_dir = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = str(Path(test_dir.name) / "test_tasks.db")
os.environ["TIMEZONE"] = "Europe/Moscow"

import bot

class TestBotLogic(unittest.TestCase):
    def setUp(self):
        bot.DB_PATH = Path(test_dir.name) / f"test_{datetime.now().timestamp()}.db"
        bot.init_db()
        self.now = datetime(2026, 10, 4, 14, 0, 0, tzinfo=bot.BOT_TZ)  # Sunday 14:00

    def test_database_crud(self):
        task_id = bot.db_add_task(
            chat_id=12345,
            text="Купить кофе",
            assignee="@alex",
            creator_id=999,
            creator_name="@boss",
            remind_at=self.now + timedelta(hours=2),
        )
        self.assertIsInstance(task_id, int)

        task = bot.db_get_task(task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task["text"], "Купить кофе")
        self.assertEqual(task["assignee"], "@alex")
        self.assertEqual(task["is_completed"], 0)

        # Test changing assignee
        bot.db_assign_task(task_id, "@maria")
        task_updated = bot.db_get_task(task_id)
        self.assertEqual(task_updated["assignee"], "@maria")

        active = bot.db_get_active_tasks(12345)
        self.assertEqual(len(active), 1)

        ok, is_rec, next_run = bot.db_complete_task(task_id, "@maria")
        self.assertTrue(ok)
        self.assertFalse(is_rec)
        self.assertIsNone(next_run)

        task_completed = bot.db_get_task(task_id)
        self.assertEqual(task_completed["is_completed"], 1)

    def test_recurring_task_lifecycle(self):
        # Add recurring weekly task on Saturday 12:00
        # self.now is Sunday 2026-10-04 -> next Saturday is 2026-10-10 12:00
        first_run = bot.calc_next_weekly(5, 12, 0, self.now)
        task_id = bot.db_add_task(
            chat_id=777,
            text="Пропылесосить",
            assignee="@alex",
            creator_id=1,
            creator_name="@admin",
            remind_at=first_run,
            is_recurring=1,
            recurrence_rule="weekly:5:12:00",
        )

        task = bot.db_get_task(task_id)
        self.assertEqual(task["is_recurring"], 1)
        self.assertEqual(task["recurrence_rule"], "weekly:5:12:00")

        # When completed, it must NOT close completely, but advance to next week (+7 days)
        ok, is_rec, next_run = bot.db_complete_task(task_id, "@alex")
        self.assertTrue(ok)
        self.assertTrue(is_rec)
        self.assertIsNotNone(next_run)

        # Task remains active (is_completed == 0)
        task_after = bot.db_get_task(task_id)
        self.assertEqual(task_after["is_completed"], 0)
        self.assertEqual(task_after["is_reminded"], 0)
        self.assertEqual(datetime.fromisoformat(task_after["remind_at"]).date(), (self.now + timedelta(days=6)).date())

    def test_parse_recurring_task_input(self):
        # Case 1: recurring weekly on Saturday
        raw = "Пропылесосить каждую субботу в 12:00 @alex"
        text, assignee, rem, is_rec, rule = bot.parse_task_input(raw, self.now)
        self.assertEqual(text, "Пропылесосить")
        self.assertEqual(assignee, "@alex")
        self.assertEqual(is_rec, 1)
        self.assertEqual(rule, "weekly:5:12:00")
        self.assertEqual(rem.weekday(), 5)
        self.assertEqual(rem.hour, 12)
        self.assertEqual(rem.minute, 0)

        # Case 2: recurring Monday
        raw = "Вынести мусор каждый понедельник в 09:30"
        text, assignee, rem, is_rec, rule = bot.parse_task_input(raw, self.now)
        self.assertEqual(text, "Вынести мусор")
        self.assertIsNone(assignee)
        self.assertEqual(is_rec, 1)
        self.assertEqual(rule, "weekly:0:09:30")
        self.assertEqual(rem.weekday(), 0)

    def test_parse_normal_task_input(self):
        text, assignee, rem, is_rec, rule = bot.parse_task_input("купить хлеб завтра 15:00", self.now)
        self.assertEqual(text, "купить хлеб")
        self.assertEqual(is_rec, 0)
        self.assertIsNone(rule)
        self.assertEqual(rem.hour, 15)

if __name__ == "__main__":
    unittest.main()
