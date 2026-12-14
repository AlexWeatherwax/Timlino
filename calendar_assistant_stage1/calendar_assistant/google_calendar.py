"""Синхронный адаптер Google Calendar; Telegram вызывает его через to_thread."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any
from zoneinfo import ZoneInfo

import httplib2
from google.oauth2.credentials import Credentials
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .changes import Changed, conflict_keys, overlapping, same_event
from .config import Settings
from .domain import CalendarEvent, day_bounds, normalize_event
from .errors import (
    CalendarAuthError,
    CalendarDataError,
    CalendarError,
    CalendarPermissionError,
    CalendarUnavailableError,
)
from .google_credentials import (
    REAUTHORIZE_MESSAGE,
    load_valid_credentials,
    save_credentials,
    translate_refresh_error,
)
from .planning import conflicts, event_bounds

LOGGER = logging.getLogger(__name__)


class TimeConflict(CalendarError):
    def __init__(self, day_events: list[CalendarEvent]):
        super().__init__("Выбранное время уже занято.")
        self.day_events = day_events


def translate_http_error(error: HttpError) -> CalendarError:
    """Переводим статус/машинную причину в сообщение без сырых данных API."""
    status = int(error.resp.status)
    reasons: set[str] = set()
    try:
        body = json.loads(error.content)
        reasons = {item.get("reason", "") for item in body["error"].get("errors", [])}
    except (ValueError, TypeError, KeyError, AttributeError):
        pass

    if status == 401:
        return CalendarAuthError(REAUTHORIZE_MESSAGE)
    if status == 429 or status >= 500 or reasons.intersection(
        {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "dailyLimitExceeded"}
    ):
        return CalendarUnavailableError(
            "Google Calendar временно недоступен или ограничил запросы. Попробуй позже."
        )
    if status == 403 and reasons.intersection({"accessNotConfigured", "serviceDisabled"}):
        return CalendarPermissionError("В проекте Google Cloud нужно включить Google Calendar API.")
    if status == 403:
        return CalendarPermissionError(
            "Google запретил операцию. Проверь доступ аккаунта к календарю, "
            "GOOGLE_CALENDAR_ID и разрешение calendar.events."
        )
    if status == 404:
        return CalendarPermissionError(
            "Календарь не найден или недоступен этому аккаунту. Проверь GOOGLE_CALENDAR_ID."
        )
    return CalendarError(f"Google Calendar вернул ошибку HTTP {status}. Повтори запрос.")


class GoogleCalendarClient:
    def __init__(self, settings: Settings, request_lock=None):
        self.settings = settings
        # У календарей разных пользователей независимые запросы и токены.
        self._request_lock = request_lock or threading.Lock()

    def set_credentials(self, credentials: Credentials | None) -> None:
        """Смена подключения и обновление токена используют одну блокировку пользователя."""
        with self._request_lock:
            if credentials is None:
                self.settings.token_file.unlink(missing_ok=True)
            else:
                save_credentials(credentials, self.settings.token_file)

    def get_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Полное расписание событий, пересекающих полуинтервал [start, end).

        timeMin в Google ограничивает конец события, timeMax — его начало:
        ночная встреча, начавшаяся вчера, тоже попадёт в сегодняшнюю выборку.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("Границы запроса должны содержать часовой пояс.")
        if start.astimezone(timezone.utc) >= end.astimezone(timezone.utc):
            raise ValueError("Конец интервала должен быть позже начала.")
        with self._request_lock, self._service() as service:
            return self._list_events(service, start, end)

    def book(self, draft: CalendarEvent, *, allow_conflicts: bool = False,
             description: str | None = None, accepted_conflicts=()) -> CalendarEvent:
        """Перепроверить интервал и записать подтверждённое дело с постоянным ID."""
        tz = self.settings.timezone
        first, last = event_bounds(draft, tz)
        start, _ = day_bounds(first.astimezone(tz).date(), tz)
        _, end = day_bounds(last.astimezone(tz).date(), tz)
        with self._request_lock, self._service(write=True) as service:
            events = self._list_events(service, start, end)
            for event in events:
                # Ответ на предыдущую запись мог потеряться после её выполнения.
                if event.id == draft.id:
                    return event
            busy = conflicts(events, first, last, tz)
            if not allow_conflicts and any(key not in accepted_conflicts for key in conflict_keys(busy, tz)):
                raise TimeConflict(events)
            body = {"id": draft.id, **self._body(draft)}
            if description is not None:
                body["description"] = description
            try:
                raw = service.events().insert(calendarId=self.settings.calendar_id,
                                              body=body).execute(num_retries=2)
            except HttpError as exc:
                if exc.resp.status != 409:
                    raise
                raw = service.events().get(calendarId=self.settings.calendar_id,
                                           eventId=draft.id).execute(num_retries=2)
            event = self._normalize(raw)
            if event is None:
                raise CalendarError("Это событие уже отменено в Google Календаре.")
            return event

    @staticmethod
    def _body(event):
        body = {"summary": event.title}
        if event.location:
            body["location"] = event.location
        for key, value in (("start", event.start), ("end", event.end)):
            if event.all_day:
                body[key] = {"date": value.isoformat()}
            else:
                body[key] = {"dateTime": value.isoformat()}
                if isinstance(value.tzinfo, ZoneInfo):
                    body[key]["timeZone"] = value.tzinfo.key
        return body

    def _get(self, service, ident):
        try:
            raw = service.events().get(calendarId=self.settings.calendar_id, eventId=ident).execute(num_retries=2)
        except HttpError as exc:
            if exc.resp.status in (404, 410):
                return None, None
            raise
        return self._normalize(raw), raw.get("etag")

    def find(self, ident, day=None):
        with self._request_lock, self._service() as service:
            return self._get(service, ident)[0]

    def change(self, previous, desired, accepted_conflicts=()):
        """Обновить одну запись, сохраняя описание, напоминания и остальные поля Google."""
        tz = self.settings.timezone
        with self._request_lock, self._service(write=True) as service:
            current, etag = self._get(service, previous.id)
            if same_event(current, desired):
                return current
            if not etag or not same_event(current, previous):
                raise Changed()
            params = {"calendarId": self.settings.calendar_id, "eventId": previous.id}
            if desired is None:
                request = service.events().delete(**params)
            else:
                bounds = event_bounds(desired, tz)
                moved = bounds != event_bounds(previous, tz) or previous.all_day != desired.all_day
                if moved:
                    busy = overlapping(self._list_events(service, *bounds), desired, tz)
                    if any(key not in accepted_conflicts for key in conflict_keys(busy, tz)):
                        raise TimeConflict(busy)
                body = {}
                if moved:
                    endpoints = self._body(desired)
                    body.update(start=endpoints["start"], end=endpoints["end"])
                if desired.title != previous.title:
                    body["summary"] = desired.title
                if desired.location != previous.location:
                    body["location"] = desired.location or ""
                request = service.events().patch(**params, body=body)
            request.headers["If-Match"] = etag
            try:
                raw = request.execute(num_retries=0)
            except HttpError as exc:
                if exc.resp.status in (404, 410, 412):
                    raise Changed() from exc
                raise
            if desired is None:
                return None
            saved = self._normalize(raw)
            if not same_event(saved, desired):
                raise Changed()
            return saved

    def _normalize(self, raw: dict) -> CalendarEvent | None:
        if not isinstance(raw, dict):
            raise CalendarDataError("Google вернул некорректное событие.")
        try:
            return normalize_event(raw, self.settings.calendar_id, self.settings.timezone)
        except (ValueError, KeyError, TypeError) as exc:
            raise CalendarDataError("Не удалось разобрать событие из Google Calendar.") from exc

    def _list_events(self, service: Any, start: datetime, end: datetime) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        parameters: dict[str, Any] = {
            "calendarId": self.settings.calendar_id, "timeMin": start.isoformat(),
            "timeMax": end.isoformat(), "timeZone": self.settings.timezone.key,
            "singleEvents": True, "orderBy": "startTime", "showDeleted": False, "maxResults": 250,
        }
        while True:
            page = service.events().list(**parameters).execute(num_retries=2)
            if not isinstance(page, dict) or not isinstance(page.get("items", []), list):
                raise CalendarDataError("Google вернул некорректный список событий.")
            for raw in page.get("items", []):
                if not isinstance(raw, dict):
                    raise CalendarDataError("Google вернул некорректное событие.")
                attendees = raw.get("attendees", [])
                if not isinstance(attendees, list) or not all(isinstance(a, dict) for a in attendees):
                    raise CalendarDataError("Google вернул некорректный список участников.")
                if any(a.get("self") is True and a.get("responseStatus") == "declined" for a in attendees):
                    continue
                event = self._normalize(raw)
                if event is not None:
                    events.append(event)
            if not page.get("nextPageToken"):
                return events
            parameters["pageToken"] = page["nextPageToken"]

    @contextmanager
    def _service(self, *, write: bool = False) -> Iterator[Any]:
        credentials = load_valid_credentials(
            self.settings.token_file, self.settings.http_timeout_seconds, write=write
        )
        original_token = credentials.token

        # httplib2.Http не потокобезопасен. Этот transport принадлежит только
        # текущему вызову и создаётся уже внутри рабочего потока.
        transport = httplib2.Http(timeout=self.settings.http_timeout_seconds)
        authorized_http = AuthorizedHttp(credentials, http=transport)
        request_failed = True
        try:
            service = build(
                "calendar", "v3", http=authorized_http,
                cache_discovery=False, static_discovery=True,
            )
            yield service
            request_failed = False
        except HttpError as exc:
            raise translate_http_error(exc) from exc
        except RefreshError as exc:
            raise translate_refresh_error(exc) from exc
        except (TransportError, httplib2.HttpLib2Error, HTTPException, OSError) as exc:
            raise CalendarUnavailableError(
                "Не удалось связаться с Google Calendar. Проверь соединение и повтори запрос."
            ) from exc
        finally:
            try:
                # AuthorizedHttp может обновить токен после HTTP 401. Сохраняем
                # его даже при сбое следующей страницы, иначе следующий запрос
                # снова прочитает устаревшие credentials с диска.
                if credentials.token != original_token:
                    try:
                        save_credentials(credentials, self.settings.token_file)
                    except CalendarAuthError:
                        if not request_failed:
                            raise
                        # Сохраняем исходную ошибку запроса, если возникли обе.
                        LOGGER.error("Не удалось сохранить обновлённый OAuth-токен после ошибки API.")
            finally:
                transport.close()
