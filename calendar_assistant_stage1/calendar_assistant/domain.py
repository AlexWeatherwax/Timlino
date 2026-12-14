"""Модель события и преобразование ответа Google Calendar в наши типы.

Модуль не зависит от Google SDK или Telegram: его удобно использовать в
командах бота, будущих инструментах агента и обычных модульных тестах.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    """Событие с сохранённой семантикой времени Google Calendar.

    У события на весь день ``start`` и ``end`` — даты, причём ``end`` не
    включён в диапазон. У остальных событий это datetime с часовым поясом.
    """

    id: str
    calendar_id: str
    title: str
    start: datetime | date
    end: datetime | date
    all_day: bool
    location: str | None = None
    html_link: str | None = None
    blocks_time: bool = True

    def __post_init__(self) -> None:
        # datetime наследует date, поэтому здесь нужна именно проверка type.
        if self.all_day:
            if type(self.start) is not date or type(self.end) is not date:
                raise ValueError("У события на весь день должны быть даты.")
            if self.end <= self.start:
                raise ValueError("Дата окончания должна быть позже начала.")
            return

        if not isinstance(self.start, datetime) or not isinstance(self.end, datetime):
            raise ValueError("У события со временем должны быть datetime.")
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("Начало и конец события должны содержать часовой пояс.")

        # Сравниваем абсолютные моменты: это важно во время перевода часов,
        # когда одно местное время может встретиться дважды (fold=0/fold=1).
        if self.end.astimezone(UTC) <= self.start.astimezone(UTC):
            raise ValueError("Время окончания должно быть позже начала.")


def day_bounds(target: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Вернуть полуоткрытый интервал [полночь дня, полночь следующего дня).

    Сначала прибавляем день к date и только затем создаём datetime. День
    перехода на летнее/зимнее время может длиться 23 или 25 реальных часов.
    """
    if type(target) is not date:
        raise ValueError("target должен быть датой без времени.")
    return (
        datetime.combine(target, time.min, tzinfo=tz),
        datetime.combine(target + timedelta(days=1), time.min, tzinfo=tz),
    )


def normalize_event(
    raw: Mapping[str, Any],
    calendar_id: str,
    default_timezone: ZoneInfo,
) -> CalendarEvent | None:
    """Преобразовать одно событие API; отменённые события вернуть как None.

    Повреждённые записи не превращаем в фиктивные встречи: ValueError
    позволяет вызывающему коду явно сообщить об ошибке данных.
    """
    if raw.get("status") == "cancelled":
        return None

    event_id = raw.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("В событии отсутствует строковый id.")
    if not isinstance(calendar_id, str) or not calendar_id:
        raise ValueError("calendar_id должен быть непустой строкой.")

    raw_start = _endpoint(raw, "start")
    raw_end = _endpoint(raw, "end")
    start_is_date = "date" in raw_start
    end_is_date = "date" in raw_end

    # Google использует либо date, либо dateTime. Смешанные варианты
    # означают некорректный ответ, а не повод угадывать нужный формат.
    if start_is_date != end_is_date:
        raise ValueError("Форматы начала и конца события различаются.")

    if start_is_date:
        if "dateTime" in raw_start or "dateTime" in raw_end:
            raise ValueError("В событии одновременно заданы date и dateTime.")
        start = _parse_date(raw_start.get("date"), "start.date")
        end = _parse_date(raw_end.get("date"), "end.date")
    else:
        start = _parse_datetime(raw_start, default_timezone, "start")
        end = _parse_datetime(raw_end, default_timezone, "end")

    summary = _optional_text(raw.get("summary"), "summary")
    title = summary.strip() if summary and summary.strip() else "(Без названия)"

    return CalendarEvent(
        id=event_id,
        calendar_id=calendar_id,
        title=title,
        start=start,
        end=end,
        all_day=start_is_date,
        location=_optional_text(raw.get("location"), "location"),
        html_link=_optional_text(raw.get("htmlLink"), "htmlLink"),
        blocks_time=raw.get("transparency") != "transparent",
    )


def _endpoint(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = raw.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"В событии отсутствует объект {key}.")
    return value


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Поле {label} должно быть строкой.")
    return value


def _parse_date(value: Any, label: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"Поле {label} должно содержать дату YYYY-MM-DD.")
    try:
        # fromisoformat принимает также компактную запись YYYYMMDD.
        # Проверяем round-trip, чтобы здесь остался именно формат API.
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except ValueError as exc:
        raise ValueError(f"Поле {label} содержит некорректную дату.") from exc


def _parse_datetime(
    endpoint: Mapping[str, Any], default_timezone: ZoneInfo, label: str
) -> datetime:
    value = endpoint.get("dateTime")
    if not isinstance(value, str) or ("T" not in value and "t" not in value):
        raise ValueError(f"Поле {label}.dateTime не содержит дату со временем.")
    try:
        # Суффикс Z означает UTC. Явное смещение в ответе Google имеет
        # приоритет: оно однозначно задаёт момент события.
        normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Поле {label}.dateTime содержит некорректное время.") from exc

    if parsed.utcoffset() is not None:
        return parsed

    timezone_name = endpoint.get("timeZone")
    if timezone_name is None:
        timezone = default_timezone
    else:
        if not isinstance(timezone_name, str):
            raise ValueError(f"Поле {label}.timeZone должно быть строкой.")
        try:
            timezone = ZoneInfo(timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"В поле {label}.timeZone неизвестный часовой пояс.") from exc

    return localize(parsed, timezone, f"Поле {label}.dateTime")


def localize(parsed: datetime, timezone: ZoneInfo, label: str = "Время") -> datetime:
    """Привязать местное время к однозначному моменту при переводе часов."""
    candidates = [parsed.replace(tzinfo=timezone, fold=fold) for fold in (0, 1)]
    valid = [
        candidate
        for candidate in candidates
        if candidate.astimezone(UTC).astimezone(timezone).replace(tzinfo=None) == parsed
    ]
    if not valid:
        raise ValueError(f"{label} попадает в пропущенное местное время.")
    if len({candidate.utcoffset() for candidate in valid}) > 1:
        raise ValueError(f"{label} неоднозначно без UTC-смещения.")
    return valid[0]
