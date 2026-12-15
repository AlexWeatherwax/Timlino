from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock

from telegram import Update

from calendar_assistant.service import AssistantService
from calendar_assistant.tasks import Tasks
from tests.test_conversation import BotHarness


class TaskTests(BotHarness):
    @property
    def svc(self):
        return self.app.post_init.__self__

    def store(self, uid):
        return Tasks(self.svc.session(self.svc.profile(uid)[0]).agenda.state)

    def as_user(self, uid):
        self.user = {**self.user, "id": uid}
        self.chat = {"id": uid, "type": "private"}

    def button(self, row, column):
        return self.last("sendMessage")["reply_markup"]["inline_keyboard"][row][column]["callback_data"]

    async def test_tasks_keep_calendar_intact_and_use_local_dates(self):
        await self.send("/start")
        await self.send("/add завтра 15:00–16:00 Конференция")
        await self.click(self.button(0, 0))
        calendar = self.svc.session(self.svc.profile(self.owner)[0]).agenda.calendar
        before = calendar.export()
        await self.send("/task купить лампу")
        await self.send("Запиши в список дел завтра отправить смету")
        self.ai.interpret.assert_not_awaited()
        rows = self.store(self.owner).opened()
        self.assertEqual([(t.title, t.day) for t in rows], [
            ("отправить смету", self.tomorrow), ("купить лампу", None)])
        await self.send("/tomorrow")
        self.assertIn("отправить смету", self.last("sendMessage")["text"])
        self.assertNotIn("купить лампу", self.last("sendMessage")["text"])
        # DTSTAMP отражает секунду экспорта. Все поля самих событий должны совпасть.
        def contents(data):
            return [line for line in data.splitlines() if not line.startswith(b"DTSTAMP:")]

        self.assertEqual(contents(calendar.export()), contents(before))
        self.assertIn("Конференция".encode(), before)
        await self.send("/task сегодня в 13:15 встреча")
        self.assertIn("/add", self.last("sendMessage")["text"])
        self.assertEqual(len(self.store(self.owner).opened()), 2)

    async def test_owner_scope_replays_and_restart(self):
        alice, bob = self.owner, self.owner + 2
        await self.send("/start")
        msg = self.message("/task личная смета", self.user)
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": 5}]
        for _ in range(2):
            await self.app.process_update(Update.de_json({"update_id": 781, "message": msg}, self.app.bot))
        await self.send("/forget")
        await self.send("/tasks")
        done = self.button(0, 0)
        defer = self.button(0, 2)
        self.assertEqual(len(self.store(alice).opened()), 1)
        self.as_user(bob)
        await self.send("/start")
        own = {**msg, "from": self.user, "chat": self.chat, "text": "/task дело второго"}
        await self.app.process_update(Update.de_json({"update_id": 782, "message": own}, self.app.bot))
        await self.click(done)
        self.assertNotIn("личная смета", self.last("sendMessage")["text"])
        self.assertIn("дело второго", self.last("sendMessage")["text"])
        self.assertEqual(len(self.store(alice).opened()), 1)
        self.as_user(alice)
        await self.click(defer)
        self.assertEqual(self.store(alice).opened()[0].day, self.tomorrow)
        await self.click(done)
        self.assertEqual(len(self.store(alice).opened()), 1)
        await self.click(self.button(0, 0))
        self.assertEqual(self.store(alice).opened(), [])
        again = AssistantService(self.settings)
        self.addCleanup(again.store.close)
        fresh = Tasks(again.session(again.profile(bob)[0]).agenda.state)
        self.assertEqual([task.title for task in fresh.opened()], ["дело второго"])
        self.assertEqual(Tasks(again.session(again.profile(alice)[0]).agenda.state).opened(), [])

    async def test_evening_opt_in_no_calendar_no_duplicate_across_restart(self):
        await self.send("/start")
        await self.send("/task сегодня личная смета")
        profile = replace(self.svc.profile(self.owner)[0], morning_time=None, reminder_minutes=0)
        worker = self.svc.session(self.svc.profile(self.owner)[0]).reminders
        worker.settings = profile
        worker.calendar = AsyncMock()
        evening = datetime.combine(self.now.date(), time(20), profile.timezone)
        before = len(self.outputs)
        await worker.tick(self.app.bot, evening)
        self.assertEqual(len(self.outputs), before)
        await self.send("/taskreview вкл")
        before = len(self.outputs)
        await worker.tick(self.app.bot, evening - timedelta(minutes=1))
        self.assertEqual(len(self.outputs), before)
        await worker.tick(self.app.bot, evening)
        await worker.tick(self.app.bot, evening + timedelta(seconds=30))
        self.assertEqual(len(self.outputs), before + 1)
        self.assertNotIn("личная смета", self.last("sendMessage")["text"])
        worker.calendar.get_events.assert_not_called()
        again = AssistantService(replace(self.settings, morning_time=None, reminder_minutes=0))
        self.addCleanup(again.store.close)
        await again.session(again.profile(self.owner)[0]).reminders.tick(self.app.bot, evening)
        self.assertEqual(len(self.outputs), before + 1)
        self.assertEqual(self.store(self.owner).opened()[0].day, self.now.date())

    async def test_group_and_forwarded_command_are_not_accepted(self):
        before = len(self.outputs)
        self.chat = {"id": -123, "type": "group"}
        await self.send("/tasks")
        self.assertEqual(len(self.outputs), before)
        self.as_user(self.owner)
        msg = self.message("/task пересланное дело", self.user)
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": 5}]
        msg["forward_origin"] = {"type": "user", "date": msg["date"], "sender_user": self.bot_user}
        await self.app.process_update(Update.de_json({"update_id": 783, "message": msg}, self.app.bot))
        self.assertEqual(self.store(self.owner).opened(), [])

    async def test_morning_prioritizes_dated_tasks_for_each_owner(self):
        await self.send("/start")
        await self.send("/task сегодня первая")
        await self.send("/task сегодня вторая")
        await self.send("/task сегодня третья")
        await self.send("/task сегодня четвёртая")
        await self.send("/task купить лампу")
        await self.send("/task завтра будущая")
        alice = self.owner
        bob = alice + 2
        self.as_user(bob)
        await self.send("/start")
        await self.send("/task сегодня только второго")
        morning = datetime.combine(self.now.date(), time(8), self.settings.timezone)
        for uid, expected, excluded in (
            (alice, "первая", ["четвёртая", "купить лампу", "будущая", "только второго"]),
            (bob, "только второго", ["первая"]),
        ):
            await self.svc.session(self.svc.profile(uid)[0]).reminders.tick(self.app.bot, morning)
            sent = self.last("sendMessage")
            self.assertEqual(sent["chat_id"], uid)
            self.assertIn(expected, sent["text"])
            for title in excluded:
                self.assertNotIn(title, sent["text"])

    async def test_weekly_occurrences_independent_across_weeks_restart_and_two_users(self):
        alice, bob = self.owner, self.owner + 2
        monday = self.now.date() - timedelta(days=self.now.weekday())
        self.now = datetime.combine(monday, time(7), self.settings.timezone)
        await self.send("/start")
        msg = self.message("/task уборка кухни по понедельникам", self.user)
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": 5}]
        for _ in range(2):
            await self.app.process_update(Update.de_json({"update_id": 801, "message": msg}, self.app.bot))
        tasks = self.store(alice)
        first = tasks.opened(exact=monday)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].title, "уборка кухни")
        self.assertTrue(tasks.change(first[0].id, first[0].revision, self.now, done=True))
        tasks.materialize(monday, self.now)
        self.assertFalse(tasks.opened())
        await self.send("/taskweekly")
        stop = self.button(0, 0)
        self.as_user(bob)
        await self.send("/start")
        await self.send("/task каждую среду полить цветы")
        await self.click(stop)
        self.assertIn("полить цветы", self.last("sendMessage")["text"])
        self.assertNotIn("уборка кухни", self.last("sendMessage")["text"])
        self.assertEqual(len(tasks.weekly()), 1)
        again = AssistantService(self.settings)
        self.addCleanup(again.store.close)
        worker = again.session(again.profile(alice)[0]).reminders
        next_monday = monday + timedelta(days=7)
        morning = datetime.combine(next_monday, time(8), self.settings.timezone)
        await worker.tick(self.app.bot, morning)
        self.assertIn("уборка кухни", self.last("sendMessage")["text"])
        await worker.tick(self.app.bot, morning + timedelta(seconds=30))
        after = self.store(alice).opened(exact=next_monday)
        self.assertEqual(len(after), 1)
        self.assertNotEqual(first[0].id, after[0].id)
        self.assertEqual(self.store(bob).opened(exact=next_monday), [])
        self.as_user(alice)
        await self.click(stop)
        await worker.tick(self.app.bot, morning + timedelta(days=7))
        self.assertEqual(self.store(alice).opened(), after)

    async def test_weekly_starts_on_chosen_day_and_does_not_backfill_offline_weeks(self):
        monday = self.now.date() - timedelta(days=self.now.weekday())
        tuesday = monday + timedelta(days=1)
        self.now = datetime.combine(tuesday, time(21), self.settings.timezone)
        await self.send("/start")
        await self.send("Запиши в список дел уборка кухни по понедельникам")
        tasks = self.store(self.owner)
        self.assertFalse(tasks.opened())
        tasks.materialize(tuesday + timedelta(days=3), self.now + timedelta(days=3))
        self.assertFalse(tasks.opened())
        later = monday + timedelta(days=28)
        tasks.materialize(later, self.now + timedelta(days=27))
        self.assertEqual([task.day for task in tasks.opened()], [later])
        await self.send("/taskweekly уборка в 15:00 по понедельникам")
        self.assertIn("название без времени", self.last("sendMessage")["text"])
        self.assertEqual(len(tasks.weekly()), 1)

    async def test_delete_one_occurrence_then_delete_series_with_confirmation(self):
        alice, bob = self.owner, self.owner + 2
        monday = self.now.date() - timedelta(days=self.now.weekday())
        self.now = datetime.combine(monday, time(10), self.settings.timezone)
        await self.send("/start")
        await self.send("/taskweekly уборка кухни по понедельникам")
        tasks = self.store(alice)
        first = tasks.opened(exact=monday)[0]
        await self.send("/tasks")
        await self.click(self.button(0, 3))
        self.assertIn("только дело", self.last("sendMessage")["text"])
        confirm_one = self.button(0, 0)
        self.assertEqual(tasks.opened(exact=monday), [first])
        await self.click(confirm_one)
        tasks.materialize(monday, self.now)
        self.assertFalse(tasks.opened(exact=monday))
        self.assertEqual(len(tasks.weekly()), 1)
        next_monday = monday + timedelta(days=7)
        tasks.materialize(next_monday, self.now + timedelta(days=7))
        self.assertEqual(len(tasks.opened(exact=next_monday)), 1)
        await self.send("/task отдельно от серии")
        await self.send("/taskweekly")
        await self.click(self.button(0, 1))
        self.assertIn("все созданные", self.last("sendMessage")["text"])
        confirm_all = self.button(0, 0)
        self.as_user(bob)
        await self.send("/taskweekly полить цветы по средам")
        await self.click(confirm_all)
        self.assertIn("полить цветы", self.last("sendMessage")["text"])
        self.assertNotIn("уборка кухни", self.last("sendMessage")["text"])
        self.assertEqual(len(tasks.weekly()), 1)
        self.as_user(alice)
        await self.click(confirm_all)
        await self.click(confirm_all)
        tasks.materialize(next_monday + timedelta(days=7), self.now + timedelta(days=14))
        self.assertFalse(tasks.weekly())
        self.assertEqual([task.title for task in tasks.opened()], ["отдельно от серии"])
