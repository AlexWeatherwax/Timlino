import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from icalendar import Calendar
from telegram import Update

from calendar_assistant.domain import CalendarEvent, day_bounds
from calendar_assistant.errors import CalendarDataError
from calendar_assistant.google_calendar import TimeConflict
from calendar_assistant.local_calendar import LocalCalendar
from calendar_assistant.state import AssistantState
from tests.support import settings
from tests.test_conversation import BotHarness


def weekly_snapshot():
    return b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:weekly
DTSTART:20261208T100000Z
DTEND:20261208T110000Z
RRULE:FREQ=WEEKLY;COUNT=4
EXDATE:20261222T100000Z
SUMMARY:Office
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261215
DTEND;VALUE=DATE:20261216
TRANSP:TRANSPARENT
SUMMARY:Holiday
END:VEVENT
END:VCALENDAR""".replace(b"\n", b"\r\n")


class LocalCalendarTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.s = replace(settings(), local_mode=True, calendar_id="local", state_file=Path(folder.name)/"state")
        self.state = AssistantState(self.s)
        self.state.db
        self.addCleanup(self.state.close)
        self.cal = LocalCalendar(self.s)
        self.bounds = day_bounds(date(2026, 12, 15), self.s.timezone)

    def test_import_confirmation_recurrence_exception_and_isolation(self):
        ident, count = self.cal.stage_import(weekly_snapshot())
        self.assertEqual(count, 2)
        self.assertEqual(self.cal.get_events(*self.bounds), [])
        other = LocalCalendar(replace(self.s, owner_telegram_id=222))
        self.assertFalse(other.finish_import(ident, True))
        self.assertTrue(self.cal.finish_import(ident, True))
        agenda = self.cal.get_events(*self.bounds)
        self.assertEqual({e.title for e in agenda}, {"Office", "Holiday"})
        self.assertFalse(next(e for e in agenda if e.all_day).blocks_time)
        self.assertEqual(self.cal.get_events(*day_bounds(date(2026, 12, 22), self.s.timezone)), [])
        self.assertEqual(other.get_events(*self.bounds), [])
        self.assertEqual({e.id for e in LocalCalendar(self.s).get_events(*self.bounds)}, {e.id for e in agenda})

    def test_move_only_one_imported_occurrence_and_preserve_other_instances(self):
        ident, _ = self.cal.stage_import(weekly_snapshot())
        self.cal.finish_import(ident, True)
        office = next(e for e in self.cal.get_events(*self.bounds) if not e.all_day)
        later = replace(office, start=office.start + timedelta(days=1), end=office.end + timedelta(days=1),
                        location="Новое место")
        self.cal.change(office, later)
        self.assertEqual([e.title for e in self.cal.get_events(*self.bounds)], ["Holiday"])
        next_day = day_bounds(date(2026, 12, 16), self.s.timezone)
        moved, = self.cal.get_events(*next_day)
        self.assertEqual(moved.id, office.id)
        self.assertEqual(moved.location, "Новое место")
        self.cal.change(moved, None)
        self.assertFalse(self.cal.get_events(*next_day))
        other_week = day_bounds(date(2026, 12, 29), self.s.timezone)
        another, = self.cal.get_events(*other_week)
        self.assertNotEqual(another.id, office.id)
        self.assertEqual(another.title, office.title)

    def test_collision_export_roundtrip_and_replacement_preserve_own_events(self):
        ident, _ = self.cal.stage_import(weekly_snapshot())
        self.cal.finish_import(ident, True)
        start = datetime(2026, 12, 15, 10, 15, tzinfo=UTC)
        draft = CalendarEvent("a"*32, "local", "Билет", start, start + timedelta(hours=2), False)
        with self.assertRaises(TimeConflict):
            self.cal.book(draft)
        self.cal.book(draft, allow_conflicts=True, description="https://t.me/example?start=ticket_test")
        self.cal.book(draft)
        ics = self.cal.export(draft.id)
        entry, = Calendar.from_ical(ics).walk("VEVENT")
        self.assertEqual(entry.decoded("DTSTART"), start)
        self.assertEqual(str(entry["SUMMARY"]), draft.title)
        self.assertIn("ticket_test", str(entry["DESCRIPTION"]))
        with self.assertRaises(CalendarDataError):
            self.cal.stage_import(b"broken")
        self.assertEqual(len(self.cal.get_events(*self.bounds)), 3)
        replacement, _ = self.cal.stage_import(ics)
        self.cal.finish_import(replacement, True)
        self.assertEqual([e.id for e in self.cal.get_events(*self.bounds)], [draft.id])
        other = LocalCalendar(replace(self.s, owner_telegram_id=222))
        self.assertIsNone(other.export(draft.id))
        self.assertFalse(other.remove(draft.id))
        self.assertTrue(self.cal.remove(draft.id))
        self.assertEqual(self.cal.get_events(*self.bounds), [])
        self.assertIsNone(self.cal.export())
        self.cal.book(draft)
        self.assertEqual([e.id for e in self.cal.get_events(*self.bounds)], [draft.id])


class LocalConversationTests(BotHarness):
    async def test_start_plan_ticket_reminders_export_and_stop_without_google(self):
        await self.send("/start")
        self.assertIn("Твоё личное расписание готово", self.last("sendMessage")["text"])
        self.ai.interpret.return_value = {"action": "add", "title": "отчёт"}
        await self.send("Завтра в 15:00 отчёт на час")
        buttons = self.last("sendMessage")["reply_markup"]["inline_keyboard"][0]
        await self.click(buttons[0]["callback_data"])
        result = self.last("editMessageText")
        self.assertIn("В твоём расписании", result["text"])
        await self.click(result["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        self.assertEqual(self.last("sendDocument")["chat_id"], self.owner)
        await self.send("/tomorrow")
        self.assertIn("15:00–16:00 — отчёт", self.last("sendMessage")["text"])
        service = self.app.post_init.__self__
        worker = service.session(service.profile(self.owner)[0]).reminders
        await worker.tick(self.app.bot, (self.now + timedelta(days=1)).replace(hour=14, minute=50))
        self.assertIn("отчёт", self.last("sendMessage")["text"])
        payload = self.message("", self.user)
        payload["document"] = {"file_id": "pdf-test", "file_unique_id": "pdf", "file_name": "theatre.pdf"}
        payload["caption"] = f"Театр | {self.tomorrow:%d.%m.%Y} 19:00 | 21:00"
        await self.app.process_update(Update.de_json({"update_id": 450, "message": payload}, self.app.bot))
        buttons = self.last("sendMessage")["reply_markup"]["inline_keyboard"]
        await self.click(next(b["callback_data"] for row in buttons for b in row if b["text"] == "В моё расписание"))
        self.assertIn("Добавлен в расписание бота", self.last("sendMessage")["text"])
        await self.send("/stop")
        self.assertTrue(service.profile(self.owner)[0].local_mode)
        self.assertEqual(service.store.db.execute("SELECT alerts_paused FROM profiles WHERE user_id=?",
                                                  (self.owner,)).fetchone()[0], 1)
        await self.send("/start")
        await self.send("/tomorrow")
        self.assertIn("Театр", self.last("sendMessage")["text"])
        self.assertEqual(self.reads, 0)
        self.assertEqual(self.inserts, [])

    async def test_telegram_calendar_upload_uses_import_not_wallet(self):
        await self.send("/start")
        payload = self.message("", self.user)
        payload["document"] = {"file_id": "ics1", "file_unique_id": "ics", "file_name": "my.ics",
                               "mime_type": "text/calendar"}
        file = SimpleNamespace(file_size=200, download_as_bytearray=AsyncMock(return_value=weekly_snapshot()))
        with patch("telegram.Document.get_file", new=AsyncMock(return_value=file)):
            await self.app.process_update(Update.de_json({"update_id": 451, "message": payload}, self.app.bot))
        preview = self.last("sendMessage")
        self.assertIn("В файле записей — 2", preview["text"])
        await self.click(preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        await self.send("/plan 15.12.2026")
        self.assertIn("Office", self.last("sendMessage")["text"])
        await self.send("/tickets")
        self.assertIn("пока нет", self.last("sendMessage")["text"])
