"""Сохранение токенов и различие между повторным входом и сетевой ошибкой."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from google.auth.exceptions import RefreshError, TransportError

from calendar_assistant.errors import CalendarAuthError, CalendarUnavailableError
from calendar_assistant.google_credentials import load_valid_credentials, save_credentials


class TokenStorageTests(unittest.TestCase):
    def test_atomic_save_and_private_file_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "secrets" / "token.json"
            credentials = MagicMock()
            credentials.to_json.return_value = '{"token": "synthetic-token"}'
            save_credentials(credentials, path)
            self.assertEqual(json.loads(path.read_text())["token"], "synthetic-token")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_failed_replace_preserves_previous_token(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "token.json"
            path.write_text("previous", encoding="utf-8")
            credentials = MagicMock()
            credentials.to_json.return_value = '{"token": "new"}'
            with patch("calendar_assistant.google_credentials.os.replace", side_effect=OSError):
                with self.assertRaises(CalendarAuthError):
                    save_credentials(credentials, path)
            self.assertEqual(path.read_text(), "previous")
            self.assertEqual(list(Path(folder).iterdir()), [path])


class TokenRefreshTests(unittest.TestCase):
    def setUp(self):
        self.credentials = MagicMock()
        self.credentials.has_scopes.return_value = True
        self.credentials.valid = False
        self.credentials.refresh_token = "synthetic-refresh-token"
        prefix = "calendar_assistant.google_credentials."
        patcher = patch(prefix + "Credentials.from_authorized_user_file", return_value=self.credentials)
        patcher.start()
        self.addCleanup(patcher.stop)
        request = patch(prefix + "Request")
        self.request_type = request.start()
        self.addCleanup(request.stop)
        save = patch(prefix + "save_credentials")
        self.save = save.start()
        self.addCleanup(save.stop)

    def test_valid_token_does_not_refresh(self):
        self.credentials.valid = True
        self.assertIs(load_valid_credentials(Path("unused.json"), 20), self.credentials)
        self.credentials.refresh.assert_not_called()
        self.save.assert_not_called()

    def test_existing_readonly_token_preserves_agenda_and_requests_new_consent_for_writes(self):
        self.credentials.has_scopes.side_effect = lambda scopes: scopes == [
            "https://www.googleapis.com/auth/calendar.events.readonly"
        ]
        self.credentials.valid = True
        self.assertIs(load_valid_credentials(Path("unused.json"), 20), self.credentials)
        with self.assertRaisesRegex(CalendarAuthError, "calendar.events"):
            load_valid_credentials(Path("unused.json"), 20, write=True)

    def test_refresh_persists_result_and_sets_network_timeout(self):
        self.credentials.refresh.side_effect = lambda request: request(url="https://example.invalid")
        load_valid_credentials(Path("unused.json"), 17)
        self.assertEqual(self.request_type.return_value.call_args.kwargs["timeout"], 17)
        self.request_type.return_value.session.close.assert_called_once()
        self.save.assert_called_once()

    def test_revoked_access_requires_reauthorization(self):
        self.credentials.refresh.side_effect = RefreshError("invalid_grant")
        with self.assertRaises(CalendarAuthError):
            load_valid_credentials(Path("unused.json"), 20)
        self.save.assert_not_called()

    def test_network_error_does_not_require_new_consent(self):
        self.credentials.refresh.side_effect = TransportError("offline")
        with self.assertRaises(CalendarUnavailableError):
            load_valid_credentials(Path("unused.json"), 20)

    def test_retryable_refresh_error_is_temporary(self):
        self.credentials.refresh.side_effect = RefreshError("backend", retryable=True)
        with self.assertRaises(CalendarUnavailableError):
            load_valid_credentials(Path("unused.json"), 20)


if __name__ == "__main__":
    unittest.main()
