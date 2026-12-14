import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from calendar_assistant.domain import CalendarEvent, normalize_event
from calendar_assistant.planning import choose_slot, conflicts, daily_plan, parse_appointment, parse_day
from tests.support import raw_event, settings


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()
        self.tz = self.settings.timezone
        self.now = datetime(2026, 12, 6, 14, tzinfo=self.tz)
        self.day = date(2026, 12, 7)
        self.meeting = normalize_event(raw_event(), "primary", self.tz)  # 10:00–11:00

    def parse(self, text):
        return parse_appointment(text, self.now, self.tz)

    def chosen(self, text, events):
        result = choose_slot(self.parse(text), events, self.now, self.settings)
        return result.astimezone(self.tz).time() if result else None

    def test_examples_title_before_or_after_date(self):
        for text in ("Запиши стоматолог на завтра в 15:00 на 45 минут",
                     "Завтра в 15:00 стоматолог на 45 минут",
                     "Напомни мне в 15:00 завтра стоматолог на 45 минут"):
            with self.subTest(text=text):
                req = self.parse(text)
                self.assertEqual((req.day, req.title, req.start.hour, req.duration),
                                 (self.day, "стоматолог", 15, timedelta(minutes=45)))

    def test_parse_relative_weekday_date_and_range(self):
        for text in ("в понедельник", "завтра", "07.12", "07.12.2026", "2026-12-07", "на 7 декабря"):
            self.assertEqual(parse_day(text, self.now.date()), self.day)
        for text in ("07.12.2026 10:00–11:00 созвон", "завтра с 10 до 11 созвон"):
            req = self.parse(text)
            self.assertEqual((req.title, req.duration), ("созвон", timedelta(hours=1)))
        self.assertEqual(self.parse("завтра в 6 вечера созвон").start.hour, 18)
        actual = self.parse("запиши на 7 декабря 2026 года в 6:30 вечера созвон на полтора часа")
        self.assertEqual((actual.title, actual.start.time(), actual.duration),
                         ("созвон", time(18, 30), timedelta(minutes=90)))
        for duration in ("1,5 часа", "1.5 часа"):
            self.assertEqual(self.parse(f"завтра отчёт на {duration}").duration, timedelta(minutes=90))
        mixed = self.parse("завтра с 14:15 до 15 урок")
        self.assertEqual((mixed.title, mixed.duration), ("урок", timedelta(minutes=45)))
        self.assertEqual(self.parse("завтра 23:45–00:15 поезд").duration, timedelta(minutes=30))

    def test_malformed_and_past_input_does_not_create_a_different_slot(self):
        for text in ("завтра в 25:00 замер", "вчера", "30.02.2027 обед", "сегодня в 8 завтрак",
                     "завтра в 11:00", "завтра отчёт на 0 минут", "завтра 15:00–15:00 обед",
                     "сегодня завтра дело", "07.12.26 в 18:00 дело"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.parse(text)

    def test_flexible_tasks_fit_in_first_gap_of_requested_length(self):
        self.assertEqual(self.chosen("завтра отчёт на час", [self.meeting]), time(9))
        self.assertEqual(self.chosen("завтра отчёт на 90 минут", [self.meeting]), time(11))
        self.assertEqual(self.chosen("завтра в 10:45 отчёт", [self.meeting]), time(11))
        self.assertEqual(self.chosen("завтра в 21:00 отчёт", [self.meeting]), time(21))
        self.assertEqual(self.chosen("сегодня отчёт", []), time(14, 1))

    def test_all_day_free_status_and_midnight_boundaries(self):
        all_day = CalendarEvent("trip", "primary", "Отпуск", self.day, self.day + timedelta(days=1), True)
        self.assertIsNone(self.chosen("завтра отчёт", [all_day]))
        holiday = replace(all_day, blocks_time=False)
        text = daily_plan([holiday, self.meeting], self.day, self.now, self.settings)
        for part in ("Отпуск", "09:00–10:00", "11:00–20:00"):
            self.assertIn(part, text)
        next_day = datetime(2026, 12, 8, 0, tzinfo=self.tz)
        self.assertFalse(conflicts([all_day], next_day, next_day + timedelta(minutes=30), self.tz))
        self.assertTrue(conflicts([all_day], next_day - timedelta(minutes=5), next_day, self.tz))

    def test_overlapping_events_use_latest_end_and_respect_adjacent_slots(self):
        additional = replace(self.meeting, start=self.meeting.start + timedelta(minutes=30),
                             end=self.meeting.end + timedelta(hours=1))
        text = daily_plan([additional, self.meeting], self.day, self.now, self.settings)
        self.assertIn("09:00–10:00, 12:00–20:00", text)
        self.assertEqual(self.chosen("завтра в 09:00–10:00 дело", [self.meeting]), time(9))

    def test_suggested_minute_is_clear_even_if_google_end_has_seconds(self):
        precise = replace(self.meeting, end=self.meeting.end + timedelta(seconds=12, microseconds=300))
        self.assertEqual(self.chosen("завтра в 10:00 дело", [precise]), time(11, 1))

    def test_dst_durations_use_elapsed_time(self):
        berlin = ZoneInfo("Europe/Berlin")
        previous = datetime(2026, 3, 28, 12, tzinfo=berlin)
        with self.assertRaises(ValueError):
            parse_appointment("завтра в 02:30 дело", previous, berlin)
        req = parse_appointment("завтра 01:30–03:30 дело", previous, berlin)
        self.assertEqual(req.duration, timedelta(hours=1))
        picked = choose_slot(req, [], previous, replace(self.settings, timezone=berlin))
        self.assertEqual((picked.astimezone(UTC) + req.duration).astimezone(berlin).time(), time(3, 30))
