import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from telegram.error import NetworkError

from calendar_assistant.domain import CalendarEvent
from calendar_assistant.errors import CalendarUnavailableError
from calendar_assistant.reminders import Reminders
from calendar_assistant.state import AssistantState
from tests.support import settings


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = replace(settings(), state_file=Path(folder.name) / "state.sqlite3")
        self.tz = self.settings.timezone
        self.now = datetime(2026, 12, 7, 8, tzinfo=self.tz)
        self.bot = AsyncMock()
        self.calendar = Mock()
        self.calendar.get_events.return_value = []
        self.state = AssistantState(self.settings)
        self.addCleanup(self.state.close)
        self.worker = Reminders(self.settings, self.calendar, self.state)

    def event(self, when, title="Встреча", ident="meeting"):
        return CalendarEvent(ident, "primary", title, when, when + timedelta(minutes=30), False)

    def texts(self):
        return [call.kwargs["text"] for call in self.bot.send_message.await_args_list]

    async def test_daily_digest_and_exact_boundary_reminder_are_distinct(self):
        self.calendar.get_events.return_value = [self.event(self.now + timedelta(minutes=15))]
        await self.worker.tick(self.bot, self.now)
        digest, reminder = self.texts()
        self.assertIn("Доброе утро!", digest)
        self.assertIn("08:15–08:45", digest)
        self.assertIn("Свободное время", digest)
        self.assertIn("08:15", reminder)
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], self.settings.owner_telegram_id)
        await self.worker.tick(self.bot, self.now + timedelta(seconds=30))
        self.state.close()
        restarted = Reminders(self.settings, self.calendar, self.state)
        await restarted.tick(self.bot, self.now + timedelta(minutes=2))
        self.assertEqual(len(self.texts()), 2)

    async def test_rescheduled_event_gets_new_reminder_and_cancelled_disappears(self):
        self.now = self.now.replace(hour=13)
        self.calendar.get_events.return_value = [self.event(self.now + timedelta(minutes=10))]
        await self.worker.tick(self.bot, self.now)
        self.calendar.get_events.return_value = []
        await self.worker.tick(self.bot, self.now + timedelta(minutes=1))
        self.calendar.get_events.return_value = [self.event(self.now + timedelta(hours=2))]
        await self.worker.tick(self.bot, self.now + timedelta(hours=2, minutes=-14))
        self.assertEqual(len(self.texts()), 2)
        self.assertIn("15:00", self.texts()[-1])

    async def test_late_start_skips_expired_routines_and_past_or_all_day_events(self):
        noon = self.now.replace(hour=12)
        self.calendar.get_events.return_value = [
            self.event(noon - timedelta(minutes=1)),
            CalendarEvent("all", "primary", "Отпуск", noon.date(), noon.date() + timedelta(days=1), True),
        ]
        await self.worker.tick(self.bot, noon)
        self.assertEqual(self.texts(), [])

    async def test_midnight_reminder_uses_correct_next_date(self):
        late = self.now.replace(hour=23, minute=55)
        next_day = self.event(late + timedelta(minutes=10))
        self.calendar.get_events.return_value = [next_day]
        await self.worker.tick(self.bot, late)
        start, end = self.calendar.get_events.call_args.args
        self.assertLess(start, next_day.start)
        self.assertGreater(end, next_day.start)
        self.assertIn("08.12 в 00:05", self.texts()[0])

    async def test_failed_event_send_retries(self):
        self.calendar.get_events.return_value = [self.event(self.now.replace(hour=11, minute=12))]
        self.bot.send_message.side_effect = [NetworkError("offline"), None]
        late = self.now.replace(hour=11, minute=2)
        for delay in (0, 1, 2):
            await self.worker.tick(self.bot, late + timedelta(minutes=delay))
        self.assertEqual(len(self.texts()), 2)
        self.assertTrue(all("Встреча" in text for text in self.texts()))

    async def test_morning_recovers_without_sending_incorrect_empty_plan(self):
        self.calendar.get_events.side_effect = [CalendarUnavailableError("offline"), []]
        await self.worker.tick(self.bot, self.now)
        self.assertEqual(self.texts(), [])
        await self.worker.tick(self.bot, self.now + timedelta(minutes=1))
        self.assertIn("событий нет", self.texts()[0])

    async def test_disabled_reminders_use_no_calendar_requests(self):
        disabled = replace(self.settings, morning_time=None, exercise_times=(), reminder_minutes=0)
        await Reminders(disabled, self.calendar, self.state).tick(self.bot, self.now)
        self.assertEqual(self.texts(), [])
        self.calendar.get_events.assert_not_called()

    async def test_deferred_reminders_keep_their_settings_but_are_silent(self):
        with self.state.db as db:
            db.execute("INSERT INTO meal_reminders VALUES (?, ?)", (self.settings.owner_telegram_id, "11:00"))
        worker = Reminders(replace(self.settings, exercise_times=(time(11), time(16))), self.calendar, self.state)
        for hour in (11, 11, 16, 16):
            await worker.tick(self.bot, self.now.replace(hour=hour))
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.state.db.execute("SELECT at FROM meal_reminders").fetchone()[0], "11:00")
