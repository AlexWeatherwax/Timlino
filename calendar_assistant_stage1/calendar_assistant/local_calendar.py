"""Личное расписание с проверкой занятости по подтверждённой копии календаря iCalendar."""

import hashlib
import re
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import recurring_ical_events
from icalendar import Calendar, Event

from .config import Settings
from .changes import Changed, conflict_keys, overlapping, same_event
from .domain import CalendarEvent, day_bounds, localize
from .errors import CalendarDataError
from .google_calendar import TimeConflict
from .planning import conflicts, event_bounds

MAX_ICS_BYTES = 4 * 1024 * 1024
UID_SUFFIX = "@timlino-calendar"
_COLUMNS = "id,title,start_at,end_at,location,first_day,last_day,blocks_time"


class LocalCalendar:
    def __init__(self, settings: Settings, request_lock=None):
        self.settings = settings
        self.uid = settings.owner_telegram_id
        assert self.uid is not None
        self.lock = request_lock or threading.Lock()
        self.snapshot_id = None
        self.query = None

    def _db(self):
        return closing(sqlite3.connect(self.settings.state_file, timeout=15))

    def _from_ical(self, raw) -> CalendarEvent | None:
        if str(raw.get("STATUS", "")).upper() == "CANCELLED":
            return None
        uid = str(raw["UID"])
        start = raw.decoded("DTSTART")
        if isinstance(start, datetime) and start.tzinfo is None:
            start = localize(start, self.settings.timezone)
        timed = isinstance(start, datetime)
        if "DTEND" in raw:
            end = raw.decoded("DTEND")
        else:
            duration = raw.decoded("DURATION") if "DURATION" in raw else (
                timedelta(minutes=1) if timed else timedelta(days=1)
            )
            end = start + duration
        if isinstance(end, datetime) and end.tzinfo is None:
            end = localize(end, self.settings.timezone)
        if timed and isinstance(end, datetime) and end.astimezone(UTC) == start.astimezone(UTC):
            end = start.astimezone(UTC) + timedelta(minutes=1)
        original = raw.decoded("RECURRENCE-ID") if "RECURRENCE-ID" in raw else start
        if isinstance(original, datetime) and original.tzinfo is not None:
            original = original.astimezone(UTC)
        ident = hashlib.sha256(f"{uid}\0{original.isoformat()}".encode()).hexdigest()
        if re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})" + re.escape(UID_SUFFIX), uid):
            ident = uid.removesuffix(UID_SUFFIX)
        return CalendarEvent(ident, "local", str(raw.get("SUMMARY") or "(Без названия)"),
                             start, end, not timed, str(raw.get("LOCATION") or "") or None,
                             blocks_time=str(raw.get("TRANSP", "")).upper() != "TRANSPARENT")

    def _parse(self, contents: bytes):
        if len(contents) > MAX_ICS_BYTES:
            raise CalendarDataError("Файл больше 4 МБ. Экспортируй один календарь.")
        try:
            cal = Calendar.from_ical(contents)
            if cal.name != "VCALENDAR":
                raise ValueError
            entries = cal.walk("VEVENT")
            for entry in entries:
                # Публичный бот планирует дела с точностью до минуты. Плотные
                # технические серии не разворачиваем в тысячи уведомлений.
                rules = entry.get("RRULE", [])
                for rule in rules if isinstance(rules, list) else [rules]:
                    if (str(rule["FREQ"][0]).upper() in {"SECONDLY", "MINUTELY"}
                            or len(rule.get("BYSECOND", [])) > 1 or len(rule.get("BYMINUTE", [])) > 1):
                        raise CalendarDataError("Календарь содержит слишком частые повторы. "
                                                "Для расписания подойдёт календарь встреч и дел.")
                self._from_ical(entry)
            if "X-WR-TIMEZONE" not in cal:
                cal.add("X-WR-TIMEZONE", self.settings.timezone.key)
            return recurring_ical_events.of(cal), len(entries)
        except CalendarDataError:
            raise
        except Exception as exc:
            raise CalendarDataError("Не удалось прочитать файл .ics. Экспортируй календарь в формате iCalendar.") from exc

    def stage_import(self, contents: bytes) -> tuple[str, int]:
        _, count = self._parse(contents)
        ident = uuid4().hex
        with self.lock, self._db() as db, db:
            db.execute("INSERT OR REPLACE INTO calendar_imports VALUES (?,'pending',?,?)",
                       (self.uid, ident, contents))
        return ident, count

    def finish_import(self, ident: str, accept: bool) -> bool:
        with self.lock, self._db() as db, db:
            if not accept:
                return db.execute("DELETE FROM calendar_imports WHERE user_id=? AND phase='pending' AND id=?",
                                  (self.uid, ident)).rowcount == 1
            changed = db.execute(
                "INSERT OR REPLACE INTO calendar_imports SELECT user_id,'active',id,contents FROM calendar_imports "
                "WHERE user_id=? AND phase='pending' AND id=?", (self.uid, ident),
            ).rowcount
            if changed:
                db.execute("DELETE FROM calendar_imports WHERE user_id=? AND phase='pending'", (self.uid,))
            return bool(changed)

    def _local_event(self, row) -> CalendarEvent:
        ident, title, first, last, location, first_day, last_day, busy = row
        if first_day:
            return CalendarEvent(ident, "local", title, date.fromisoformat(first_day), date.fromisoformat(last_day),
                                 True, location, blocks_time=bool(busy))
        return CalendarEvent(ident, "local", title, datetime.fromtimestamp(first, UTC),
                             datetime.fromtimestamp(last, UTC), False, location, blocks_time=bool(busy))

    def _events(self, db, start: datetime, end: datetime) -> list[CalendarEvent]:
        rows = db.execute(f"SELECT {_COLUMNS} FROM local_events WHERE user_id=? AND "
                          "((start_at<? AND end_at>?) OR (first_day<=? AND last_day>?))",
                          (self.uid, end.timestamp(), start.timestamp(), end.astimezone(self.settings.timezone).date().isoformat(),
                           start.astimezone(self.settings.timezone).date().isoformat()))
        events = []
        for row in rows:
            event = self._local_event(row)
            first, last = event_bounds(event, self.settings.timezone)
            if first < end.astimezone(UTC) and start.astimezone(UTC) < last:
                events.append(event)
        active = db.execute("SELECT id FROM calendar_imports WHERE user_id=? AND phase='active'",
                            (self.uid,)).fetchone()
        if not active:
            return events
        if active[0] != self.snapshot_id:
            contents, = db.execute("SELECT contents FROM calendar_imports WHERE user_id=? AND id=?",
                                   (self.uid, active[0])).fetchone()
            self.query, _ = self._parse(contents)
            self.snapshot_id = active[0]
        local_ids = {row[0] for row in db.execute(
            "SELECT id FROM local_events WHERE user_id=? UNION ALL "
            "SELECT id FROM removed_local_events WHERE user_id=?", (self.uid, self.uid),
        )}
        tz = self.settings.timezone
        try:
            for item in self.query.between(start.astimezone(tz), end.astimezone(tz)):
                event = self._from_ical(item)
                if event is not None and event.id not in local_ids:
                    first, last = event_bounds(event, tz)
                    if first < end.astimezone(UTC) and start.astimezone(UTC) < last:
                        events.append(event)
        except Exception as exc:
            raise CalendarDataError("Не удалось разобрать повторения в загруженном календаре.") from exc
        return events

    def get_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        with self.lock, self._db() as db:
            return self._events(db, start, end)

    def _find(self, db, ident, day):
        row = db.execute(f"SELECT {_COLUMNS} FROM local_events WHERE user_id=? AND id=?", (self.uid, ident)).fetchone()
        if row:
            return self._local_event(row)
        if day:
            return next((e for e in self._events(db, *day_bounds(day, self.settings.timezone)) if e.id == ident), None)
        return None

    def find(self, ident, day=None):
        with self.lock, self._db() as db:
            return self._find(db, ident, day)

    def _put(self, db, event):
        start, end = event_bounds(event, self.settings.timezone)
        db.execute("INSERT INTO local_events(user_id,id,title,start_at,end_at,location,first_day,last_day,blocks_time) "
                   "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,id) DO UPDATE SET title=excluded.title,"
                   "start_at=excluded.start_at,end_at=excluded.end_at,location=excluded.location,"
                   "first_day=excluded.first_day,last_day=excluded.last_day,blocks_time=excluded.blocks_time",
                   (self.uid, event.id, event.title, int(start.timestamp()), int(end.timestamp()), event.location,
                    event.start.isoformat() if event.all_day else None, event.end.isoformat() if event.all_day else None,
                    int(event.blocks_time)))

    def change(self, previous, desired, accepted_conflicts=(), *, related=None):
        tz = self.settings.timezone
        with self.lock, self._db() as db, db:
            db.execute("BEGIN IMMEDIATE")
            source_day = event_bounds(previous, tz)[0].astimezone(tz).date()
            current = self._find(db, previous.id, source_day)
            if not same_event(current, desired):
                if not same_event(current, previous):
                    raise Changed()
                if desired is None:
                    db.execute("DELETE FROM local_events WHERE user_id=? AND id=?", (self.uid, previous.id))
                    db.execute("INSERT OR IGNORE INTO removed_local_events VALUES (?,?)", (self.uid, previous.id))
                else:
                    bounds = event_bounds(desired, tz)
                    if bounds != event_bounds(previous, tz):
                        busy = overlapping(self._events(db, *bounds), desired, tz)
                        if any(k not in accepted_conflicts for k in conflict_keys(busy, tz)):
                            raise TimeConflict(busy)
                    self._put(db, desired)
            if related:
                related(db)
            return desired

    def book(self, draft: CalendarEvent, *, allow_conflicts: bool = False,
             description: str | None = None, accepted_conflicts=()) -> CalendarEvent:
        tz = self.settings.timezone
        with self.lock, self._db() as db, db:
            db.execute("BEGIN IMMEDIATE")
            own = db.execute(f"SELECT {_COLUMNS} FROM local_events WHERE user_id=? AND id=?",
                             (self.uid, draft.id)).fetchone()
            if own:
                return self._local_event(own)
            if not allow_conflicts:
                begin, finish = event_bounds(draft, tz)
                first, _ = day_bounds(begin.astimezone(tz).date(), tz)
                _, last = day_bounds(finish.astimezone(tz).date(), tz)
                events = self._events(db, first, last)
                busy = conflicts(events, begin, finish, tz)
                if any(key not in accepted_conflicts for key in conflict_keys(busy, tz)):
                    raise TimeConflict(events)
            self._put(db, draft)
            if description:
                db.execute("UPDATE local_events SET description=? WHERE user_id=? AND id=?", (description, self.uid, draft.id))
            return draft

    def export(self, ident: str | None = None) -> bytes | None:
        query = f"SELECT {_COLUMNS},description FROM local_events WHERE user_id=?"
        args = (self.uid,)
        if ident is not None:
            query += " AND id=?"
            args = (self.uid, ident)
        with self._db() as db:
            rows = db.execute(query + " ORDER BY start_at", args).fetchall()
        if not rows:
            return None
        cal = Calendar()
        cal.add("prodid", "-//Timlino//Calendar Assistant//RU")
        cal.add("version", "2.0")
        for row in rows:
            event = self._local_event(row[:-1])
            description = row[-1]
            item = Event()
            item.add("uid", event.id + UID_SUFFIX)
            item.add("dtstamp", datetime.now(UTC))
            item.add("summary", event.title)
            item.add("dtstart", event.start)
            item.add("dtend", event.end)
            if event.location:
                item.add("location", event.location)
            if not event.blocks_time:
                item.add("transp", "TRANSPARENT")
            if description:
                item.add("description", description)
            cal.add_component(item)
        return cal.to_ical()

    def remove(self, ident: str) -> bool:
        with self.lock, self._db() as db, db:
            deleted = db.execute("DELETE FROM local_events WHERE user_id=? AND id=?", (self.uid, ident)).rowcount
            if deleted:
                # Экспорт этого дела мог вернуться в загруженной копии Google.
                db.execute("INSERT OR IGNORE INTO removed_local_events VALUES (?,?)", (self.uid, ident))
                db.execute("UPDATE tickets SET local_saved=0 WHERE user_id=? AND id=?", (self.uid, ident))
            return bool(deleted)
