"""Снимок записи для показа и повторной проверки перед изменением."""

from datetime import UTC, date, datetime

from .domain import CalendarEvent
from .errors import CalendarError
from .planning import conflicts, event_bounds


class Changed(CalendarError):
    def __init__(self):
        super().__init__("Запись успела измениться. Открой её ещё раз, и я покажу актуальные данные.")


def event_data(event: CalendarEvent) -> dict:
    return {"id": event.id, "title": event.title, "start": event.start.isoformat(), "end": event.end.isoformat(),
            "all_day": event.all_day, "location": event.location or "", "blocks_time": event.blocks_time}


def to_event(data: dict, calendar_id: str) -> CalendarEvent:
    parse = date.fromisoformat if data["all_day"] else datetime.fromisoformat
    return CalendarEvent(data["id"], calendar_id, data["title"], parse(data["start"]), parse(data["end"]),
                         data["all_day"], data.get("location") or None, blocks_time=data.get("blocks_time", True))


def same_event(left, right):
    if left is None or right is None:
        return left is right
    def key(event):
        first, last = event.start, event.end
        if not event.all_day:
            first, last = first.astimezone(UTC), last.astimezone(UTC)
        return event.id, event.title, first, last, event.location or "", event.blocks_time
    return key(left) == key(right)


def overlapping(events, event, tz):
    first, last = event_bounds(event, tz)
    return conflicts([other for other in events if other.id != event.id], first, last, tz)


def conflict_keys(events, tz):
    return sorted([e.id, e.title, *(v.isoformat() for v in event_bounds(e, tz))] for e in events)
