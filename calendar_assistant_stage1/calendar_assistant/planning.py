"""Разбор коротких русских записей и поиск свободного времени в одном календаре."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import Settings, parse_clock
from .domain import CalendarEvent, localize
from .formatting import format_schedule

EXAMPLES = (
    "Напиши, например, «Завтра в 15:00 стоматолог на 45 минут» "
    "или «Завтра подготовить отчёт на 1 час». Для интервала подойдёт "
    "«В пятницу 10:00–11:00 созвон»."
)
_WEEKDAYS = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")
_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря")
_DAYS = (
    r"послезавтра|завтра|сегодня|\d{4}-\d{2}-\d{2}|"
    r"\d{1,2}\.\d{1,2}(?:\.\d{4})?(?!\s*(?:час(?:а|ов)?|ч|минут(?:у|ы)?|мин)\b)|"
    + rf"\d{{1,2}}\s+(?:{'|'.join(_MONTHS)})(?:\s+\d{{4}}(?:\s+года)?)?|"
    + "|".join(_WEEKDAYS)
)
_DAY = re.compile(rf"(?<![\w.])(?:(?:на|во?)\s+)?(?P<day>{_DAYS})(?!\w|\.\d)", re.I)
_HOUR_OR_CLOCK = r"\d{1,2}(?::\d{2})?"
_PERIOD = r"утра|утром|дня|днём|днем|вечера|вечером|ночи|ночью"
_TIME = re.compile(
    rf"(?<![\w:.])(?:(?:в|с)\s+(?P<named>{_HOUR_OR_CLOCK})|(?:на\s+)?(?P<bare>\d{{1,2}}:\d{{2}}))"
    rf"(?![\d:])(?:\s+час(?:а|ов)?\b)?(?:\s+(?P<part>{_PERIOD})\b)?"
    rf"(?:\s*(?:[-–—]|до)\s*(?P<end>{_HOUR_OR_CLOCK})(?![\d:])(?:\s+(?P<end_part>{_PERIOD})\b)?)?",
    re.I,
)
_DURATION = re.compile(
    r"(?<!\w)(?:на\s+)?(?P<count>\d+(?:[.,]\d+)?)\s*(?P<unit>минут(?:у|ы)?|мин|час(?:а|ов)?|ч)\b"
    r"|(?<!\w)на\s+(?P<word>полтора\s+часа|полчаса|час)\b", re.I,
)


@dataclass(frozen=True)
class Appointment:
    title: str
    day: date
    duration: timedelta
    start: datetime | None


def parse_day(text: str, today: date) -> date:
    match = _DAY.fullmatch(text.strip())
    if not match:
        raise ValueError("Укажи день, например «завтра», «в пятницу» или «18.12.2026».")
    value = match["day"].lower()
    if value in ("сегодня", "завтра", "послезавтра"):
        return today + timedelta(days=("сегодня", "завтра", "послезавтра").index(value))
    if value in _WEEKDAYS:
        return today + timedelta(days=(_WEEKDAYS.index(value) - today.weekday()) % 7)
    try:
        if "-" in value:
            return date.fromisoformat(value)
        words = value.split()
        if len(words) > 1:
            return date(int(words[2]) if len(words) > 2 else today.year, _MONTHS.index(words[1]) + 1,
                        int(words[0]))
        parts = [int(item) for item in value.split(".")]
        return date(parts[2] if len(parts) == 3 else today.year, parts[1], parts[0])
    except ValueError as exc:
        raise ValueError("Такой даты в календаре нет. Проверь день, месяц и год.") from exc


def _without(text: str, match: re.Match) -> str:
    return text[:match.start()] + " " + text[match.end():]


def _spoken_clock(value: str, period: str | None) -> time:
    clock = parse_clock(value if ":" in value else f"{value}:00")
    if not period:
        return clock
    if not 1 <= clock.hour <= 12:
        raise ValueError("Укажи час в 24-часовом формате, например «в 18:00».")
    afternoon = period.lower() in ("дня", "днём", "днем", "вечера", "вечером")
    return time(clock.hour % 12 + (12 if afternoon else 0), clock.minute)


def _read_duration(match: re.Match) -> timedelta:
    if match["word"]:
        word = match["word"].lower().split()[0]
        minutes = {"час": 60, "полчаса": 30, "полтора": 90}[word]
    else:
        count = Decimal(match["count"].replace(",", "."))
        minutes = count * (60 if match["unit"].lower().startswith("ч") else 1)
    if not 1 <= minutes <= 1440 or minutes != int(minutes):
        raise ValueError("Укажи длительность в целых минутах от 1 до 1440.")
    return timedelta(minutes=int(minutes))


def parse_appointment(text: str, now: datetime, tz: ZoneInfo) -> Appointment:
    today = now.astimezone(tz).date()
    text = re.sub(r"^\s*(?:добавь|запиши|запланируй|напомни(?:\s+мне)?)\s+", "", text, flags=re.I)
    day_match = _DAY.search(text)
    day = parse_day(day_match[0], today) if day_match else today
    if day_match:
        text = _without(text, day_match)
        if _DAY.search(text):
            raise ValueError("Укажи одну дату для одного дела.")
    if re.search(r"\b\d{1,2}\.\d{1,2}\.\d+\b", text):
        raise ValueError("Укажи дату в формате ДД.ММ.ГГГГ, например «18.12.2026».")
    if day < today:
        raise ValueError("Эта дата уже прошла. Выбери сегодня или будущую дату.")

    start = end = None
    clock = _TIME.search(text)
    if clock:
        start_time = _spoken_clock(clock["named"] or clock["bare"], clock["part"])
        start = localize(datetime.combine(day, start_time), tz)
        if clock["end"]:
            end_time = _spoken_clock(clock["end"], clock["end_part"])
            end_day = day + timedelta(days=end_time < start_time)
            end = localize(datetime.combine(end_day, end_time), tz)
        text = _without(text, clock)
    if not day_match and not start:
        raise ValueError(EXAMPLES)
    if _TIME.search(text) or re.search(r"\b\d+:\d+", text):
        raise ValueError("Укажи одно время начала или интервал, например «14:00–15:30».")
    if not start and re.search(r"\b(?:утром|днём|днем|вечером|ночью)\b", text, re.I):
        raise ValueError("На какой час поставить дело? Напиши, например, «завтра в 18:30 прогулка».")
    if start and start.astimezone(UTC) <= now.astimezone(UTC):
        raise ValueError("Это время уже прошло. Укажи более позднее время или другую дату.")

    duration = timedelta(minutes=30)
    length = _DURATION.search(text)
    if length:
        if end:
            raise ValueError("Укажи длительность или время окончания один раз.")
        duration = _read_duration(length)
        text = _without(text, length)
        if _DURATION.search(text):
            raise ValueError("Укажи длительность одним числом, например «на 90 минут».")
    elif end is not None and start is not None:
        duration = end.astimezone(UTC) - start.astimezone(UTC)
        if duration <= timedelta(0):
            raise ValueError("Начало и конец дела совпадают. Укажи длительность.")

    title = " ".join(text.split()).strip(" ,;:–—-«»")
    if not title:
        raise ValueError("Как назвать дело? Например, «завтра в 15:00 стоматолог».")
    return Appointment(title, day, duration, start)


def event_bounds(event: CalendarEvent, tz: ZoneInfo) -> tuple[datetime, datetime]:
    if event.all_day:
        return (datetime.combine(event.start, time.min, tz).astimezone(UTC),
                datetime.combine(event.end, time.min, tz).astimezone(UTC))
    assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
    return event.start.astimezone(UTC), event.end.astimezone(UTC)


def conflicts(events: Sequence[CalendarEvent], start: datetime, end: datetime,
              tz: ZoneInfo) -> list[CalendarEvent]:
    left, right = start.astimezone(UTC), end.astimezone(UTC)
    result = []
    for event in events:
        begin, finish = event_bounds(event, tz)
        if event.blocks_time and begin < right and left < finish:
            result.append(event)
    return result


def free_windows(events: Sequence[CalendarEvent], day: date, now: datetime,
                 settings: Settings) -> list[tuple[datetime, datetime]]:
    tz = settings.timezone
    start = datetime.combine(day, settings.planning_start, tz).astimezone(UTC)
    end = datetime.combine(day, settings.planning_end, tz).astimezone(UTC)
    # Для сегодняшнего дня предлагаем целую будущую минуту.
    cursor = max(start, now.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1))
    windows = []
    for begin, finish in sorted(event_bounds(event, tz) for event in events if event.blocks_time):
        # Поиск и подтверждение в Telegram работают с точностью до минуты.
        begin = begin.replace(second=0, microsecond=0)
        if finish.second or finish.microsecond:
            finish = finish.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if finish <= cursor:
            continue
        if begin >= end:
            break
        if cursor < begin:
            windows.append((cursor, begin))
        cursor = max(cursor, finish)
    if cursor < end:
        windows.append((cursor, end))
    return windows


def choose_slot(request: Appointment, events: Sequence[CalendarEvent], now: datetime,
                settings: Settings) -> datetime | None:
    preferred = request.start.astimezone(UTC) if request.start else None
    if (preferred and preferred > now.astimezone(UTC)
            and not conflicts(events, preferred, preferred + request.duration, settings.timezone)):
        return preferred
    windows = free_windows(events, request.day, now, settings)
    if preferred:
        for begin, end in windows:
            candidate = max(preferred, begin)
            if candidate + request.duration <= end:
                return candidate
    return next((begin for begin, end in windows if begin + request.duration <= end), None)


def daily_plan(events: Sequence[CalendarEvent], day: date, now: datetime, settings: Settings) -> str:
    text = format_schedule(events, day, settings.timezone)
    if day < now.astimezone(settings.timezone).date():
        return text
    windows = free_windows(events, day, now, settings)
    labels = [interval_label(start, end, settings.timezone) for start, end in windows]
    hours = f"{settings.planning_start:%H:%M}–{settings.planning_end:%H:%M}"
    return f"{text}\n\nСвободное время для дел ({hours})\n" + (", ".join(labels) or "Свободных окон нет.")


def interval_label(start: datetime, end: datetime, tz: ZoneInfo) -> str:
    left, right = start.astimezone(tz), end.astimezone(tz)
    pattern = "%H:%M" if left.date() == right.date() else "%d.%m %H:%M"
    if left.utcoffset() != right.utcoffset():
        pattern += " %z"
    return f"{left:{pattern}}–{right:{pattern}}"
