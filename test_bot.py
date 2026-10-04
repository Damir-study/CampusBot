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

    def test_parse_group_task_command_input(self):
        raw = (
            "Генеральная уборка каждую субботу в 11:00 | Убраться тщательно\n"
            "1. Помыть кухню @alex\n"
            "2. Пропылесосить коридор @ivan\n"
            "3. Вымыть ванную @masha\n"
        )
        title, rule, first_run, subtasks, desc = bot.parse_group_task_command_input(raw, self.now)
        self.assertEqual(title, "Генеральная уборка")
        self.assertEqual(desc, "Убраться тщательно")
        self.assertEqual(rule, "weekly:5:11:00")
        self.assertEqual(len(subtasks), 3)
        self.assertEqual(subtasks[0], {"text": "Помыть кухню", "description": None, "assignee": "@alex"})
        self.assertEqual(subtasks[1], {"text": "Пропылесосить коридор", "description": None, "assignee": "@ivan"})
        self.assertEqual(subtasks[2], {"text": "Вымыть ванную", "description": None, "assignee": "@masha"})

    def test_parse_group_task_with_subtask_descriptions(self):
        raw = (
            "Уборка каждую субботу в 11:00\n"
            "1. Помыть кухню @alex | Тщательно вымыть плиту и раковину\n"
            "2. Пропылесосить коридор @ivan (взять пылесос в шкафу)\n"
            "3. Вымыть ванную @masha // синяя тряпка\n"
        )
        title, rule, first_run, subtasks, desc = bot.parse_group_task_command_input(raw, self.now)
        self.assertEqual(title, "Уборка")
        self.assertEqual(len(subtasks), 3)
        self.assertEqual(subtasks[0]["text"], "Помыть кухню")
        self.assertEqual(subtasks[0]["description"], "Тщательно вымыть плиту и раковину")
        self.assertEqual(subtasks[0]["assignee"], "@alex")
        self.assertEqual(subtasks[1]["text"], "Пропылесосить коридор")
        self.assertEqual(subtasks[1]["description"], "взять пылесос в шкафу")
        self.assertEqual(subtasks[1]["assignee"], "@ivan")
        self.assertEqual(subtasks[2]["text"], "Вымыть ванную")
        self.assertEqual(subtasks[2]["description"], "синяя тряпка")
        self.assertEqual(subtasks[2]["assignee"], "@masha")

    def test_parse_group_task_semicolon_format(self):
        raw = "Дежурство каждый понедельник в 10:00; 1. Полить цветы @alex; 2. Вынести мусор @masha"
        title, rule, first_run, subtasks, desc = bot.parse_group_task_command_input(raw, self.now)
        self.assertEqual(title, "Дежурство")
        self.assertEqual(rule, "weekly:0:10:00")
        self.assertEqual(len(subtasks), 2)
        self.assertEqual(subtasks[0]["assignee"], "@alex")
        self.assertEqual(subtasks[1]["assignee"], "@masha")

    def test_add_and_rotate_group_task(self):
        chat_id = 12345
        subtasks_data = [
            {"text": "Помыть кухню", "description": "Спецсредство под раковиной", "assignee": "@alex"},
            {"text": "Пропылесосить", "description": None, "assignee": "@ivan"},
            {"text": "Вымыть ванную", "description": "Зеркало протереть", "assignee": "@masha"},
        ]
        task_id = bot.db_add_group_task(
            chat_id=chat_id,
            text="Большая уборка",
            subtasks=subtasks_data,
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="weekly:5:11:00",
            description="Качественно!",
        )

        # Проверка создания
        task = bot.db_get_task(task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task["is_group"], 1)
        self.assertEqual(task["assignee"], "Групповая")
        self.assertEqual(task["description"], "Качественно!")

        # Проверка подзадач
        subs = bot.db_get_subtasks(task_id)
        self.assertEqual(len(subs), 3)
        self.assertEqual(subs[0]["assignee"], "@alex")
        self.assertEqual(subs[0]["description"], "Спецсредство под раковиной")
        self.assertEqual(subs[1]["assignee"], "@ivan")
        self.assertIsNone(subs[1]["description"])
        self.assertEqual(subs[2]["assignee"], "@masha")
        self.assertEqual(subs[2]["description"], "Зеркало протереть")

        # Проверка авторегистрации участников
        members = bot.db_get_chat_members(chat_id)
        self.assertIn("@alex", members)
        self.assertIn("@ivan", members)
        self.assertIn("@masha", members)

        # 1-я ротация: сдвиг по кругу на 1 шаг
        # 0: @masha, 1: @alex, 2: @ivan
        ok, old_subs, new_subs = bot.db_rotate_group_task(task_id)
        self.assertTrue(ok)
        self.assertEqual(new_subs[0]["assignee"], "@masha")
        self.assertEqual(new_subs[0]["description"], "Спецсредство под раковиной")
        self.assertEqual(new_subs[1]["assignee"], "@alex")
        self.assertEqual(new_subs[2]["assignee"], "@ivan")
        self.assertEqual(new_subs[2]["description"], "Зеркало протереть")

        # Проверка форматирования строки подзадачи с описанием
        formatted_line = bot.format_subtask_line(1, new_subs[0])
        self.assertIn("Помыть кухню — **@masha**", formatted_line)
        self.assertIn("📝 _Спецсредство под раковиной_", formatted_line)

        # 2-я ротация:
        # 0: @ivan, 1: @masha, 2: @alex
        ok, old_subs, new_subs = bot.db_rotate_group_task(task_id)
        self.assertTrue(ok)
        self.assertEqual(new_subs[0]["assignee"], "@ivan")
        self.assertEqual(new_subs[1]["assignee"], "@masha")
        self.assertEqual(new_subs[2]["assignee"], "@alex")

        # 3-я ротация: возврат в исходное состояние (полный цикл)
        # 0: @alex, 1: @ivan, 2: @masha
        ok, old_subs, new_subs = bot.db_rotate_group_task(task_id)
        self.assertTrue(ok)
        self.assertEqual(new_subs[0]["assignee"], "@alex")
        self.assertEqual(new_subs[1]["assignee"], "@ivan")
        self.assertEqual(new_subs[2]["assignee"], "@masha")

    def test_group_task_cannot_rotate_single_or_same_assignee(self):
        chat_id = 54321
        # Только 1 подзадача
        task_id1 = bot.db_add_group_task(
            chat_id=chat_id,
            text="Одиночная",
            subtasks=[{"text": "Дело", "assignee": "@alex"}],
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="daily:12:00",
        )
        ok1, _, _ = bot.db_rotate_group_task(task_id1)
        self.assertFalse(ok1)

        # 2 подзадачи с одинаковым исполнителем
        task_id2 = bot.db_add_group_task(
            chat_id=chat_id,
            text="Одинаковые",
            subtasks=[
                {"text": "Дело 1", "assignee": "@alex"},
                {"text": "Дело 2", "assignee": "@alex"},
            ],
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="daily:12:00",
        )
        ok2, _, _ = bot.db_rotate_group_task(task_id2)
        self.assertFalse(ok2)

    def test_group_task_cascade_delete(self):
        chat_id = 9999
        task_id = bot.db_add_group_task(
            chat_id=chat_id,
            text="Удаляемая",
            subtasks=[
                {"text": "Дело 1", "assignee": "@alex"},
                {"text": "Дело 2", "assignee": "@ivan"},
            ],
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="daily:12:00",
        )
        self.assertEqual(len(bot.db_get_subtasks(task_id)), 2)

        bot.db_delete_task(task_id)
        self.assertIsNone(bot.db_get_task(task_id))
        self.assertEqual(len(bot.db_get_subtasks(task_id)), 0)

    def test_format_group_task_short_info_and_keyboards(self):
        chat_id = 8888
        task_id = bot.db_add_group_task(
            chat_id=chat_id,
            text="Генеральная уборка",
            subtasks=[
                {"text": "Помыть кухню", "assignee": "@alex"},
                {"text": "Пропылесосить", "assignee": "@ivan"},
            ],
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="weekly:5:11:00",
            description="Чистящее средство в тумбе",
        )
        task = bot.db_get_task(task_id)
        info = bot.format_task_short_info(task)
        self.assertIn("Групповая задача", info)
        self.assertIn("Генеральная уборка", info)
        self.assertIn("Чистящее средство в тумбе", info)
        self.assertIn("Помыть кухню — **@alex**", info)
        self.assertIn("Пропылесосить — **@ivan**", info)

        # Клавиатура /tasks должна иметь префикс 👥
        all_tasks = bot.db_get_all_tasks(chat_id)
        kb = bot.make_tasks_keyboard(all_tasks)
        row = kb.inline_keyboard[0]
        self.assertTrue(row[0].text.startswith("👥 "))
        self.assertIn("Генеральная уборка", row[0].text)

        # Клавиатура напоминания для групповой задачи
        rem_kb = bot.make_reminder_keyboard(task_id, is_group=True)
        btn_text = rem_kb.inline_keyboard[0][0].text
        self.assertEqual(btn_text, "👤 Сдвинуть исполнителей")

    def test_parse_monthly_periodicity(self):
        # 1. каждый месяц 1 числа в 12:00
        raw1 = "Подать показания счетчиков каждый месяц 20 числа в 10:00 @alex"
        text1, desc1, who1, rule1, run1 = bot.parse_task_command_input(raw1, self.now)
        self.assertEqual(text1, "Подать показания счетчиков")
        self.assertEqual(who1, "@alex")
        self.assertEqual(rule1, "monthly:20:10:00")
        self.assertEqual(run1.day, 20)
        self.assertEqual(run1.month, 10)
        self.assertEqual(run1.hour, 10)

        # 2. 1 числа каждого месяца в 12:00 (так как 4 октября, 1-е число уже прошло -> 1 ноября)
        raw2 = "Оплатить интернет 1 числа каждого месяца в 12:00 @ivan"
        text2, desc2, who2, rule2, run2 = bot.parse_task_command_input(raw2, self.now)
        self.assertEqual(text2, "Оплатить интернет")
        self.assertEqual(rule2, "monthly:1:12:00")
        self.assertEqual(run2.day, 1)
        self.assertEqual(run2.month, 11)

        # 3. каждое 1 число в 11:00
        raw3 = "Генеральная уборка каждое 1 число в 11:00"
        text3, desc3, who3, rule3, run3 = bot.parse_task_command_input(raw3, self.now)
        self.assertEqual(text3, "Генеральная уборка")
        self.assertEqual(rule3, "monthly:1:11:00")
        self.assertEqual(run3.day, 1)
        self.assertEqual(run3.month, 11)

        # 4. каждый месяц в 14:00 (по умолчанию 1-е число)
        raw4 = "Проверка оборудования каждый месяц в 14:00"
        text4, desc4, who4, rule4, run4 = bot.parse_task_command_input(raw4, self.now)
        self.assertEqual(text4, "Проверка оборудования")
        self.assertEqual(rule4, "monthly:1:14:00")
        self.assertEqual(run4.day, 1)
        self.assertEqual(run4.month, 11)

    def test_format_and_calc_monthly_next_run(self):
        desc = bot.format_rule_desc("monthly:15:10:00")
        self.assertEqual(desc, "каждый месяц 15-го числа в 10:00")

        # Следующий запуск от 4 октября 2026:
        next_run = bot.calc_next_run("monthly:15:10:00", self.now)
        self.assertEqual(next_run.year, 2026)
        self.assertEqual(next_run.month, 11)
        self.assertEqual(next_run.day, 15)
        self.assertEqual(next_run.hour, 10)

        # Переход с 31 января на февраль (ограничение до 28 дней):
        jan31 = datetime(2027, 1, 31, 12, 0, tzinfo=bot.BOT_TZ)
        feb_run = bot.calc_next_run("monthly:31:12:00", jan31)
        self.assertEqual(feb_run.year, 2027)
        self.assertEqual(feb_run.month, 2)
        self.assertEqual(feb_run.day, 28)

        # Переход с декабря на следующий год:
        dec15 = datetime(2026, 12, 15, 12, 0, tzinfo=bot.BOT_TZ)
        jan_run = bot.calc_next_run("monthly:1:12:00", dec15)
        self.assertEqual(jan_run.year, 2027)
        self.assertEqual(jan_run.month, 1)
        self.assertEqual(jan_run.day, 1)

    def test_homoglyph_and_case_deduplication(self):
        chat_id = 4444
        # Регистрируем пользователя с заглавной I (как в реальном Telegram юзернейме)
        bot.db_register_member(chat_id, "@absoIuty")
        self.assertEqual(bot.db_get_chat_members(chat_id), ["@absoIuty"])

        # Пытаемся зарегистрировать со строчной l (@absoluty)
        bot.db_register_member(chat_id, "@absoluty")
        # Дубликат не должен создаваться!
        self.assertEqual(bot.db_get_chat_members(chat_id), ["@absoIuty"])

        # Пытаемся зарегистрировать в другом регистре (@ABSOIUTY)
        bot.db_register_member(chat_id, "@ABSOIUTY")
        self.assertEqual(bot.db_get_chat_members(chat_id), ["@absoIuty"])

        # При создании задачи с @absoluty ответственный резолвится к @absoIuty
        tid = bot.db_add_task(
            chat_id=chat_id,
            text="Тестовая задача",
            assignee="@absoluty",
            creator_id=1,
            creator_name="@boss",
            remind_at=self.now,
            recurrence_rule="daily:12:00",
        )
        task = bot.db_get_task(tid)
        self.assertEqual(task["assignee"], "@absoIuty")


if __name__ == "__main__":
    unittest.main()
