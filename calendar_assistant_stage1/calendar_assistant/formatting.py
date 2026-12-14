"""Представление расписания обычным текстом для Telegram."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from .domain import CalendarEvent, day_bounds


_WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг",
    "пятница", "суббота", "воскресенье",
)


def format_schedule(
    events: Sequence[CalendarEvent], target: date, tz: ZoneInfo
) -> str:
    """Собрать расписание дня; строка предназначена для parse_mode=None.

    Названия событий и места могут содержать символы HTML/Markdown.
    Обычный текст позволяет показать их буквально без ошибок разметки.
    """
    day_start, day_end = day_bounds(target, tz)
    day_start_utc, day_end_utc = day_start.astimezone(UTC), day_end.astimezone(UTC)
    all_day: list[CalendarEvent] = []
    timed: list[CalendarEvent] = []

    for event in events:
        if event.all_day:
            # Даты событий на весь день не переводим в пользовательский
            # timezone: это календарные даты, а не полночь в UTC.
            if event.start <= target < event.end:
                all_day.append(event)
        else:
            assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
            # Событие, закончившееся ровно в полночь, относится к предыдущему
            # дню. Переходящая через полночь встреча видна в обоих днях.
            if (
                event.start.astimezone(UTC) < day_end_utc
                and event.end.astimezone(UTC) > day_start_utc
            ):
                timed.append(event)

    all_day.sort(key=lambda event: (event.start, event.title.casefold(), event.id))
    timed.sort(key=lambda event: (_utc_start(event), event.title.casefold(), event.id))

    parts = [
        f"Расписание на {target:%d.%m.%Y} ({_WEEKDAYS[target.weekday()]})",
        f"Часовой пояс: {tz.key}",
    ]
    if not all_day and not timed:
        parts.extend(["", "На этот день событий нет."])
        return "\n".join(parts)

    if all_day:
        parts.extend(["", "Весь день:"])
        for event in all_day:
            # В Google end исключительный: для человека показываем последний
            # включённый день диапазона, вычитая один календарный день.
            last_date = event.end - timedelta(days=1)
            period = ""
            if last_date != event.start:
                period = f" ({event.start:%d.%m.%Y}–{last_date:%d.%m.%Y})"
            parts.append(f"• {event.title}{period}")
            if event.location:
                parts.append(f"  Место: {event.location}")

    if timed:
        parts.extend(["", "По времени:"])
        for event in timed:
            assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
            start = event.start.astimezone(tz)
            end = event.end.astimezone(tz)
            offset_changed = start.utcoffset() != end.utcoffset()
            if start.date() == target and end.date() == target:
                start_label, end_label = f"{start:%H:%M}", f"{end:%H:%M}"
            else:
                # Для многодневной встречи обе даты явные: иначе 23:00–01:00
                # можно ошибочно принять за некорректный интервал сегодня.
                start_label, end_label = f"{start:%d.%m.%Y %H:%M}", f"{end:%d.%m.%Y %H:%M}"
            if offset_changed:
                # Во время осеннего перевода часов 02:30–02:15 может быть
                # корректным интервалом. Явные смещения убирают двусмысленность.
                start_label += f" ({_offset_label(start)})"
                end_label += f" ({_offset_label(end)})"
            period = f"{start_label}–{end_label}"
            parts.append(f"• {period} — {event.title}")
            if event.location:
                parts.append(f"  Место: {event.location}")

    return "\n".join(parts)


def _utc_start(event: CalendarEvent) -> datetime:
    assert isinstance(event.start, datetime)
    return event.start.astimezone(UTC)


def _offset_label(moment: datetime) -> str:
    offset = moment.strftime("%z")
    return f"UTC{offset[:3]}:{offset[3:]}"


def split_message(text: str, max_length: int = 3500) -> list[str]:
    """Разбить длинный текст, предпочитая границы строк и сохраняя содержимое.

    Считаем UTF-16 единицы консервативно: символ вне BMP (например, многие
    emoji) занимает две единицы. Внутри Unicode code point не разрезаем.
    Склеивание полученных частей точно восстанавливает исходную строку.
    """
    if isinstance(max_length, bool) or not isinstance(max_length, int):
        raise ValueError("max_length должен быть целым числом.")
    if not 1 <= max_length <= 4096:
        raise ValueError("max_length должен быть от 1 до 4096.")

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = start
        units = 0
        while end < len(text):
            width = 2 if ord(text[end]) > 0xFFFF else 1
            if units + width > max_length:
                break
            units += width
            end += 1

        if end == start:
            raise ValueError("max_length слишком мал для одного символа текста.")
        if end < len(text):
            # Включаем перевод строки в предыдущую часть; ничего не strip-им.
            newline = text.rfind("\n", start, end)
            if newline >= start:
                end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks
