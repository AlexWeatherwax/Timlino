"""Проверяем контракт с API на искусственных многостраничных ответах."""

import json
import unittest
from dataclasses import replace
from datetime import date
from http.client import BadStatusLine
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httplib2
from googleapiclient.errors import HttpError

from calendar_assistant.changes import Changed
from calendar_assistant.domain import day_bounds, normalize_event
from calendar_assistant.errors import (
    CalendarAuthError, CalendarDataError, CalendarPermissionError, CalendarUnavailableError,
)
from calendar_assistant.google_calendar import GoogleCalendarClient, translate_http_error
from tests.support import raw_event, settings


def http_error(status: int, reason: str) -> HttpError:
    return HttpError(
        httplib2.Response({"status": str(status)}),
        json.dumps({"error": {"errors": [{"reason": reason}]}}).encode(),
    )


class CalendarClientTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()
        self.client = GoogleCalendarClient(self.settings)
        self.start, self.end = day_bounds(date(2026, 12, 7), self.settings.timezone)
        self.credentials = SimpleNamespace(token="fake-access-token")
        self.service = MagicMock()
        self.execute = self.service.events.return_value.list.return_value.execute
        self.transport = MagicMock()
        prefix = "calendar_assistant.google_calendar."
        for name, result in (
            ("load_valid_credentials", self.credentials),
            ("httplib2.Http", self.transport),
            ("AuthorizedHttp", MagicMock()),
            ("build", self.service),
        ):
            patcher = patch(prefix + name, return_value=result)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_change_only_named_fields_and_detect_external_conflict(self):
        raw = dict(raw_event("instance_20261207"), etag='"v1"', description="Моя заметка")
        api = self.service.events.return_value
        api.get.return_value.execute.return_value = raw
        initial = self.client.find(raw["id"])
        target = replace(initial, title="Планёрка", location="Зал 2")
        update = api.patch.return_value
        update.headers = {}
        update.execute.return_value = {**raw, "summary": target.title, "location": target.location}
        self.assertEqual(self.client.change(initial, target), target)
        self.assertEqual(update.headers["If-Match"], raw["etag"])
        self.assertEqual(api.patch.call_args.kwargs["body"], {"summary": "Планёрка", "location": "Зал 2"})
        self.assertEqual(api.patch.call_args.kwargs["eventId"], raw["id"])
        update.execute.side_effect = http_error(412, "conditionNotMet")
        with self.assertRaises(Changed):
            self.client.change(initial, target)

    def test_delete_uses_event_version_and_can_retry(self):
        raw = dict(raw_event("instance_20261207"), etag='"v1"')
        api = self.service.events.return_value
        api.get.return_value.execute.return_value = raw
        api.delete.return_value.headers = {}
        initial = self.client.find(raw["id"])
        self.assertIsNone(self.client.change(initial, None))
        self.assertEqual(api.delete.return_value.headers["If-Match"], raw["etag"])
        api.get.return_value.execute.side_effect = http_error(410, "gone")
        self.assertIsNone(self.client.change(initial, None))
        api.delete.assert_called_once()

    def test_reads_past_an_empty_page_with_next_token(self):
        self.execute.side_effect = [
            {"items": [raw_event("first")], "nextPageToken": "page-2"},
            {"items": [], "nextPageToken": "page-3"},
            {"items": [raw_event("last")]},
        ]
        events = self.client.get_events(self.start, self.end)
        self.assertEqual([event.id for event in events], ["first", "last"])
        calls = self.service.events.return_value.list.call_args_list
        self.assertEqual(calls[0].kwargs["timeMin"], "2026-12-07T00:00:00+03:00")
        self.assertEqual(calls[0].kwargs["timeMax"], "2026-12-08T00:00:00+03:00")
        self.assertTrue(calls[0].kwargs["singleEvents"])
        self.assertEqual(calls[2].kwargs["pageToken"], "page-3")
        self.transport.close.assert_called_once()

    def test_failure_on_second_page_does_not_return_partial_schedule(self):
        self.execute.side_effect = [
            {"items": [raw_event()], "nextPageToken": "page-2"},
            http_error(503, "backendError"),
        ]
        with self.assertRaises(CalendarUnavailableError):
            self.client.get_events(self.start, self.end)
        self.transport.close.assert_called_once()

    def test_omits_cancelled_and_declined_but_keeps_accepted(self):
        declined = raw_event("declined")
        declined["attendees"] = [{"self": True, "responseStatus": "declined"}]
        active = raw_event("active")
        active["attendees"] = [{"self": False, "responseStatus": "declined"}]
        self.execute.return_value = {
            "items": [{"id": "cancelled", "status": "cancelled"}, declined, active]
        }
        self.assertEqual([e.id for e in self.client.get_events(self.start, self.end)], ["active"])

    def test_invalid_event_fails_instead_of_silently_disappearing(self):
        self.execute.return_value = {"items": [{"id": "broken", "summary": "Нет времени"}]}
        with self.assertRaises(CalendarDataError):
            self.client.get_events(self.start, self.end)

    def test_retry_after_ambiguous_network_result_does_not_duplicate_event(self):
        raw = raw_event("1122334455")
        draft = normalize_event(raw, "primary", self.settings.timezone)
        self.execute.return_value = {"items": [raw]}
        self.assertEqual(self.client.book(draft), draft)
        self.service.events.return_value.insert.assert_not_called()

    def test_duplicate_insert_response_recovers_actual_event_by_id(self):
        raw = raw_event("1122334455")
        draft = normalize_event(raw, "primary", self.settings.timezone)
        self.execute.return_value = {"items": []}
        resources = self.service.events.return_value
        resources.insert.return_value.execute.side_effect = http_error(409, "duplicate")
        moved = dict(raw, summary="Обновлённое название")
        resources.get.return_value.execute.return_value = moved
        self.assertEqual(self.client.book(draft).title, moved["summary"])
        resources.get.assert_called_once_with(calendarId="primary", eventId=draft.id)

    def test_second_page_error_prevents_write(self):
        draft = normalize_event(raw_event(), "primary", self.settings.timezone)
        self.execute.side_effect = [{"items": [], "nextPageToken": "next"}, http_error(503, "backendError")]
        with self.assertRaises(CalendarUnavailableError):
            self.client.book(draft)
        self.service.events.return_value.insert.assert_not_called()

    def test_network_failure_is_not_an_empty_day(self):
        self.execute.side_effect = TimeoutError("synthetic timeout")
        with self.assertRaises(CalendarUnavailableError):
            self.client.get_events(self.start, self.end)

    def test_broken_http_response_is_reported_as_temporary_error(self):
        self.execute.side_effect = BadStatusLine("synthetic broken response")
        with self.assertRaises(CalendarUnavailableError):
            self.client.get_events(self.start, self.end)

    def test_token_refreshed_during_api_call_is_saved(self):
        def result(**kwargs):
            self.credentials.token = "another-fake-token"
            return {"items": []}

        self.execute.side_effect = result
        with patch("calendar_assistant.google_calendar.save_credentials") as save:
            self.client.get_events(self.start, self.end)
        save.assert_called_once_with(self.credentials, self.settings.token_file)

    def test_refreshed_token_is_saved_even_when_later_page_fails(self):
        def result(**kwargs):
            self.credentials.token = "another-fake-token"
            raise http_error(503, "backendError")

        self.execute.side_effect = result
        with patch("calendar_assistant.google_calendar.save_credentials") as save:
            with self.assertRaises(CalendarUnavailableError):
                self.client.get_events(self.start, self.end)
        save.assert_called_once_with(self.credentials, self.settings.token_file)

    def test_token_save_failure_does_not_hide_existing_api_error(self):
        def result(**kwargs):
            self.credentials.token = "another-fake-token"
            raise http_error(503, "backendError")

        self.execute.side_effect = result
        with patch(
            "calendar_assistant.google_calendar.save_credentials",
            side_effect=CalendarAuthError("synthetic disk error"),
        ):
            with self.assertRaises(CalendarUnavailableError):
                self.client.get_events(self.start, self.end)


class HttpErrorTests(unittest.TestCase):
    def test_auth_permission_and_temporary_errors_are_distinct(self):
        cases = [
            (401, "authError", CalendarAuthError),
            (403, "forbidden", CalendarPermissionError),
            (403, "userRateLimitExceeded", CalendarUnavailableError),
            (404, "notFound", CalendarPermissionError),
            (429, "rateLimitExceeded", CalendarUnavailableError),
        ]
        for status, reason, expected in cases:
            with self.subTest(status=status, reason=reason):
                self.assertIsInstance(translate_http_error(http_error(status, reason)), expected)


if __name__ == "__main__":
    unittest.main()
