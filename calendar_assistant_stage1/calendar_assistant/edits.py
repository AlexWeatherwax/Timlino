"""Правки одного события или билета. Даты и время проверяются кодом."""

import re
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .changes import Changed
from .config import parse_clock
from .domain import localize
from .planning import event_bounds, interval_label
from .tickets import Ticket


def matches(target, title):
    def words(value):
        return re.findall(r"[\w]+", value.casefold().replace("ё", "е"))
    keys = [w for w in words(target) if w not in {
        "на", "в", "у", "во", "к", "с", "со", "по", "из", "билет", "билете",
        "мою", "мое", "мой", "этот", "это", "его", "ее", "ту", "эту", "ему", "него", "нее",
    }]
    parts = words(title)
    def similar(key, part):
        if key == part:
            return True
        if key.isdigit() or part.isdigit() or min(len(key), len(part)) < 3:
            return False
        return (min(len(key), len(part)) >= 5 and key[:4] == part[:4]) or SequenceMatcher(None, key, part).ratio() >= .75
    return all(any(similar(key, part) for part in parts) for key in keys)


def day_of(event, tz):
    return event_bounds(event, tz)[0].astimezone(tz).date()


def event_ref(event, tz):
    return {"kind": "event", "id": event.id, "day": day_of(event, tz).isoformat(), "title": event.title}


def label(event, tz):
    if event.all_day:
        when = f"{event.start:%d.%m.%Y}"
        if (event.end - event.start).days > 1:
            when += f" – {event.end - timedelta(days=1):%d.%m.%Y}"
        when += ", весь день"
    else:
        when = f"{day_of(event, tz):%d.%m.%Y} · {interval_label(event.start, event.end, tz)}"
    return f"{event.title}\n{when}" + (f"\nМесто — {event.location}" if event.location else "")


def _zone(name, default):
    if not name:
        return default
    if re.fullmatch(r"[+-]\d\d:\d\d", name):
        hour, minute = map(int, name[1:].split(":"))
        if hour <= 14 and minute < 60:
            return timezone((1 if name[0] == "+" else -1) * timedelta(hours=hour, minutes=minute))
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Уточни часовой пояс, например «МСК» или «+05:00».") from exc


def _at(day, clock, zone):
    naive = datetime.combine(day, clock)
    return localize(naive, zone) if isinstance(zone, ZoneInfo) else naive.replace(tzinfo=zone)


def changed_times(start, end, fields, start_zone, end_zone):
    shift = fields.get("shift_minutes", 0)
    duration = fields.get("duration_minutes")
    if duration is not None and not 1 <= duration <= 31 * 1440:
        raise ValueError("Сколько времени займёт событие? Укажи длительность от минуты до 31 дня.")
    if abs(shift) > 366 * 1440:
        raise ValueError("На какую дату перенести событие?")
    local = start.astimezone(start_zone)
    original_end = end.astimezone(end_zone)
    start_zone = _zone(fields.get("origin_zone"), start_zone)
    end_zone = _zone(fields.get("destination_zone"), end_zone)
    day = date.fromisoformat(fields["day"]) if fields.get("day") else local.date()
    clock = parse_clock(fields["time"]) if fields.get("time") else local.time()
    if any(fields.get(k) for k in ("day", "time", "origin_zone")):
        local = _at(day, clock, start_zone)
    first = local.astimezone(UTC) + timedelta(minutes=shift)
    if fields.get("keep_end"):
        last = end.astimezone(UTC)
    elif fields.get("extend_minutes"):
        last = first + (end.astimezone(UTC) - start.astimezone(UTC)) + timedelta(minutes=fields["extend_minutes"])
    elif fields.get("end_time") or fields.get("end_day") or fields.get("destination_zone"):
        last_day = original_end.date() + (first.astimezone(start_zone).date() - start.astimezone(local.tzinfo).date())
        if fields.get("end_day"):
            last_day = date.fromisoformat(fields["end_day"])
        last_clock = parse_clock(fields["end_time"]) if fields.get("end_time") else original_end.time()
        last = _at(last_day, last_clock, end_zone).astimezone(UTC)
    elif duration:
        last = first + timedelta(minutes=duration)
    else:
        last = first + (end.astimezone(UTC) - start.astimezone(UTC))
    if last <= first:
        raise ValueError("Конец получается раньше начала. Уточни, пожалуйста, дату и время окончания.")
    return first.astimezone(start_zone), last.astimezone(end_zone)


def field_value(fields, name, original):
    value = fields.get(name, original)
    return "" if value == "-" else value


def edit_event(event, fields, tz):
    title = fields.get("title") or event.title
    place = field_value(fields, "location", event.location) or None
    if fields.get("all_day") or (event.all_day and not fields.get("time")):
        if fields.get("shift_minutes", 0) % 1440 or any(fields.get(k) for k in ("end_time", "duration_minutes", "extend_minutes")):
            raise ValueError("Дело занимает весь день. На какой час поставить начало?")
        first = date.fromisoformat(fields["day"]) if fields.get("day") else day_of(event, tz)
        first += timedelta(days=fields.get("shift_minutes", 0) // 1440)
        end = first + (event.end - event.start if event.all_day else timedelta(days=1))
        if fields.get("end_day"):
            end = date.fromisoformat(fields["end_day"]) + timedelta(days=1)
        return replace(event, title=title, location=place, start=first, end=end, all_day=True)
    start, end = event_bounds(event, tz)
    if event.all_day:
        end = start + timedelta(minutes=30)
    first, last = changed_times(start, end, fields, tz, tz)
    return replace(event, title=title, location=place, start=first, end=last, all_day=False)


def edit_ticket(ticket, fields, facts):
    start, end = ticket.start, ticket.end
    if fields.get("all_day"):
        raise ValueError("Для билета нужно точное время. Во сколько начинается событие?")
    if any(k in fields for k in ("time", "day", "end_day", "end_time", "shift_minutes",
                                 "duration_minutes", "extend_minutes", "origin_zone", "destination_zone")):
        if not start or not end:
            raise ValueError("Сначала уточни дату и время в карточке билета.")
        first_zone = _zone(facts.get("origin_zone"), start.tzinfo)
        last_zone = _zone(facts.get("destination_zone"), end.tzinfo)
        start, end = changed_times(start, end, fields, first_zone, last_zone)
    return replace(ticket, title=fields.get("title") or ticket.title, start=start, end=end,
                   place=field_value(fields, "location", ticket.place), note=field_value(fields, "note", ticket.note))


def ticket_data(ticket):
    if ticket is None:
        return None
    return {**asdict(ticket), "start": ticket.start.isoformat() if ticket.start else None,
            "end": ticket.end.isoformat() if ticket.end else None}


def to_ticket(data):
    if data is None:
        return None
    return Ticket(**{**data, "start": datetime.fromisoformat(data["start"]) if data["start"] else None,
                     "end": datetime.fromisoformat(data["end"]) if data["end"] else None})


def save_ticket(db, wallet, previous, desired):
    """Проверка и запись в той же транзакции, что и изменение локального события."""
    if ticket_data(wallet.get(previous["id"], db)) != previous:
        raise Changed()
    key = wallet.uid, previous["id"]
    db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", key)
    if desired is None:
        db.execute("DELETE FROM ticket_intake WHERE user_id=? AND ticket_id=?", key)
        db.execute("DELETE FROM tickets WHERE user_id=? AND id=?", key)
        return
    db.execute(f"UPDATE tickets SET title=?,starts=?,ends=?,place=?,note=?,file_id=?,file_kind=?,{wallet.saved_column}=? "
               "WHERE user_id=? AND id=?", (desired["title"], desired["start"], desired["end"], desired["place"],
                                            desired["note"], desired["file_id"], desired["kind"], desired["saved"], *key))
    if desired["start"] and desired["end"]:
        # Точные значения теперь в карточке. Старый незавершённый разбор больше не нужен.
        db.execute("DELETE FROM ticket_intake WHERE user_id=? AND ticket_id=?", key)
    else:
        db.execute("UPDATE ticket_intake SET facts=json_set(facts,'$.title',?) WHERE user_id=? AND ticket_id=?",
                   (desired["title"], *key))
