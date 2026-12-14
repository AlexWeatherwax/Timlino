"""Проверки времени и нормализации, для которых не нужен доступ к Google."""

import unittest
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from calendar_assistant.domain import CalendarEvent, day_bounds, normalize_event


class DomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tz = ZoneInfo("Europe/Moscow")

    def test_timed_event_preserves_offset_and_optional_fields(self) -> None:
        event = normalize_event({
            "id": "meeting", "summary": "Созвон", "location": "Офис",
            "htmlLink": "https://calendar.google.com/example",
            "start": {"dateTime": "2026-12-07T10:00:00+03:00"},
            "end": {"dateTime": "2026-12-07T11:00:00+03:00"},
        }, "primary", self.tz)
        self.assertIsNotNone(event)
        self.assertFalse(event.all_day)
        self.assertEqual(event.start.astimezone(UTC).hour, 7)
        self.assertEqual(event.location, "Офис")

    def test_all_day_end_is_exclusive_and_remains_date(self) -> None:
        event = normalize_event({
            "id": "holiday", "summary": "Отпуск",
            "start": {"date": "2026-12-07"}, "end": {"date": "2026-12-10"},
        }, "primary", self.tz)
        self.assertTrue(event.all_day)
        self.assertIs(type(event.start), date)
        self.assertIs(type(event.end), date)
        self.assertEqual(event.end, date(2026, 12, 10))

    def test_cancelled_event_needs_no_start_or_end(self) -> None:
        self.assertIsNone(normalize_event({"status": "cancelled"}, "primary", self.tz))

    def test_missing_summary_has_explicit_placeholder(self) -> None:
        event = normalize_event({
            "id": "no-title", "start": {"date": "2026-12-07"},
            "end": {"date": "2026-12-08"},
        }, "primary", self.tz)
        self.assertEqual(event.title, "(Без названия)")

    def test_z_suffix_and_timezone_conversion(self) -> None:
        event = normalize_event({
            "id": "utc", "start": {"dateTime": "2026-12-07T07:00:00Z"},
            "end": {"dateTime": "2026-12-07T08:00:00Z"},
        }, "primary", self.tz)
        self.assertEqual(event.start.astimezone(self.tz).hour, 10)

    def test_datetime_without_offset_uses_endpoint_timezone(self) -> None:
        event = normalize_event({
            "id": "local",
            "start": {"dateTime": "2026-12-07T10:00:00", "timeZone": "Europe/Berlin"},
            "end": {"dateTime": "2026-12-07T11:00:00", "timeZone": "Europe/Berlin"},
        }, "primary", self.tz)
        self.assertEqual(event.start.utcoffset(), timedelta(hours=1))
        self.assertEqual(event.start.astimezone(self.tz).hour, 12)

    def test_datetime_without_timezone_uses_default(self) -> None:
        event = normalize_event({
            "id": "local", "start": {"dateTime": "2026-12-07T10:00:00"},
            "end": {"dateTime": "2026-12-07T11:00:00"},
        }, "primary", self.tz)
        self.assertEqual(event.start.utcoffset(), timedelta(hours=3))

    def test_day_bounds_account_for_short_and_long_dst_days(self) -> None:
        berlin = ZoneInfo("Europe/Berlin")
        for target, expected_hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
            with self.subTest(target=target):
                start, end = day_bounds(target, berlin)
                self.assertEqual(start.hour, 0)
                self.assertEqual(end.hour, 0)
                self.assertEqual(end.date(), target + timedelta(days=1))
                self.assertEqual(
                    end.astimezone(UTC) - start.astimezone(UTC),
                    timedelta(hours=expected_hours),
                )

    def test_nonexistent_local_time_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "пропущенное"):
            normalize_event({
                "id": "spring",
                "start": {"dateTime": "2026-03-29T02:30:00", "timeZone": "Europe/Berlin"},
                "end": {"dateTime": "2026-03-29T04:00:00", "timeZone": "Europe/Berlin"},
            }, "primary", self.tz)

    def test_ambiguous_local_time_is_rejected_without_offset(self) -> None:
        with self.assertRaisesRegex(ValueError, "неоднозначно"):
            normalize_event({
                "id": "autumn",
                "start": {"dateTime": "2026-10-25T02:30:00", "timeZone": "Europe/Berlin"},
                "end": {"dateTime": "2026-10-25T04:00:00", "timeZone": "Europe/Berlin"},
            }, "primary", self.tz)

    def test_mixed_date_and_datetime_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_event({
                "id": "broken", "start": {"date": "2026-12-07"},
                "end": {"dateTime": "2026-12-08T10:00:00Z"},
            }, "primary", self.tz)

    def test_end_must_be_after_start(self) -> None:
        with self.assertRaises(ValueError):
            normalize_event({
                "id": "broken", "start": {"dateTime": "2026-12-07T10:00:00Z"},
                "end": {"dateTime": "2026-12-07T09:00:00Z"},
            }, "primary", self.tz)

    def test_invalid_missing_fields_are_errors(self) -> None:
        for raw in ({}, {"id": "x"}, {
            "id": "x", "start": {"date": "wrong"}, "end": {"date": "2026-12-08"},
        }):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_event(raw, "primary", self.tz)

    def test_dataclass_rejects_naive_datetime(self) -> None:
        with self.assertRaises(ValueError):
            CalendarEvent(
                id="x", calendar_id="primary", title="X",
                start=datetime(2026, 12, 7, 10), end=datetime(2026, 12, 7, 11),
                all_day=False,
            )


if __name__ == "__main__":
    unittest.main()
