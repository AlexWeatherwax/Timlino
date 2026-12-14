"""Проверки видимого расписания и безопасного разбиения длинных ответов."""

import unittest
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from calendar_assistant.domain import CalendarEvent
from calendar_assistant.formatting import format_schedule, split_message


class FormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tz = ZoneInfo("Europe/Moscow")
        self.target = date(2026, 12, 7)

    def timed(self, title: str, start: datetime, end: datetime) -> CalendarEvent:
        return CalendarEvent(title, "primary", title, start, end, False)

    def test_empty_day_is_explicit(self) -> None:
        text = format_schedule([], self.target, self.tz)
        self.assertIn("07.12.2026 (понедельник)", text)
        self.assertIn("Europe/Moscow", text)
        self.assertIn("событий нет", text)

    def test_all_day_before_timed_and_timed_events_in_order(self) -> None:
        later = self.timed("Позже", datetime(2026, 12, 7, 14, tzinfo=self.tz),
                           datetime(2026, 12, 7, 15, tzinfo=self.tz))
        earlier = self.timed("Раньше", datetime(2026, 12, 7, 10, tzinfo=self.tz),
                             datetime(2026, 12, 7, 11, tzinfo=self.tz))
        all_day = CalendarEvent("day", "primary", "Праздник", self.target,
                                date(2026, 12, 8), True)
        text = format_schedule([later, all_day, earlier], self.target, self.tz)
        self.assertLess(text.index("Праздник"), text.index("Раньше"))
        self.assertLess(text.index("Раньше"), text.index("Позже"))

    def test_multiday_all_day_range_uses_inclusive_last_date(self) -> None:
        event = CalendarEvent("trip", "primary", "Поездка", date(2026, 12, 6),
                              date(2026, 12, 9), True)
        text = format_schedule([event], self.target, self.tz)
        self.assertIn("06.12.2026–08.12.2026", text)
        self.assertNotIn("09.12.2026", text)
        next_day_text = format_schedule([event], date(2026, 12, 9), self.tz)
        self.assertIn("событий нет", next_day_text)

    def test_overnight_event_has_explicit_dates(self) -> None:
        event = self.timed("Ночной перелёт", datetime(2026, 12, 6, 23, tzinfo=self.tz),
                           datetime(2026, 12, 7, 1, tzinfo=self.tz))
        text = format_schedule([event], self.target, self.tz)
        self.assertIn("06.12.2026 23:00–07.12.2026 01:00", text)

    def test_event_ending_at_midnight_is_not_in_next_day(self) -> None:
        event = self.timed("Вчера", datetime(2026, 12, 6, 23, tzinfo=self.tz),
                           datetime(2026, 12, 7, 0, tzinfo=self.tz))
        text = format_schedule([event], self.target, self.tz)
        self.assertIn("событий нет", text)

    def test_utc_event_is_shown_in_user_timezone(self) -> None:
        event = self.timed("Утро", datetime(2026, 12, 7, 7, tzinfo=UTC),
                           datetime(2026, 12, 7, 8, tzinfo=UTC))
        text = format_schedule([event], self.target, self.tz)
        self.assertIn("10:00–11:00", text)

    def test_html_and_markdown_characters_remain_literal(self) -> None:
        title = "<b>Обсудить</b> [план](https://example.test) & _дизайн_"
        event = self.timed(title, datetime(2026, 12, 7, 10, tzinfo=self.tz),
                           datetime(2026, 12, 7, 11, tzinfo=self.tz))
        self.assertIn(title, format_schedule([event], self.target, self.tz))

    def test_dst_offset_change_is_explicit_in_display(self) -> None:
        event = self.timed("Перевод часов", datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
                           datetime(2026, 10, 25, 1, 15, tzinfo=UTC))
        text = format_schedule([event], date(2026, 10, 25), ZoneInfo("Europe/Berlin"))
        self.assertIn("02:30 (UTC+02:00)–02:15 (UTC+01:00)", text)


class SplitMessageTests(unittest.TestCase):
    def test_empty_string_creates_no_messages(self) -> None:
        self.assertEqual(split_message(""), [])

    def test_small_string_is_preserved(self) -> None:
        self.assertEqual(split_message("Привет!"), ["Привет!"])

    def test_long_lines_and_emoji_preserve_every_character(self) -> None:
        text = "Начало\n" + "🗓️" * 2400 + "\n" + "а" * 5000 + "\nКонец"
        chunks = split_message(text)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)
        for chunk in chunks:
            self.assertTrue(chunk)
            self.assertLessEqual(len(chunk.encode("utf-16-le")) // 2, 3500)

    def test_line_boundaries_are_preferred(self) -> None:
        self.assertEqual(split_message("abc\ndefgh", max_length=6), ["abc\n", "defgh"])

    def test_single_codepoint_is_never_split(self) -> None:
        self.assertEqual(split_message("😀😀😀", max_length=3), ["😀", "😀", "😀"])
        with self.assertRaises(ValueError):
            split_message("😀", max_length=1)

    def test_invalid_limit_is_rejected(self) -> None:
        for limit in (0, -1, 4097, True, 2.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                split_message("text", max_length=limit)


if __name__ == "__main__":
    unittest.main()
