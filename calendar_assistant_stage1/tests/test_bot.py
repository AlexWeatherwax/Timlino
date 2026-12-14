"""Обработчики Telegram проверяются без HTTP: подменяется только граница API."""

import threading
import tempfile
from pathlib import Path
from dataclasses import replace
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from calendar_assistant.bot import CalendarHandlers, identify
from calendar_assistant.domain import normalize_event
from calendar_assistant.errors import CalendarUnavailableError
from tests.support import raw_event, settings


def update(user_id: int = 10001, chat_type: str = "private"):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(type=chat_type),
        effective_user=SimpleNamespace(id=user_id),
        effective_message=SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=7))),
    )


class TelegramHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = replace(settings(), state_file=Path(temp.name) / "state.sqlite3")
        self.calendar = Mock()
        self.handlers = CalendarHandlers(self.settings, self.calendar)
        self.addCleanup(self.handlers.state.close)
        self.target = date(2026, 12, 7)

    async def test_group_never_receives_schedule_even_from_owner(self):
        message = update(chat_type="group")
        await self.handlers.show_day(message, self.target)
        self.calendar.get_events.assert_not_called()
        message.effective_message.reply_text.assert_not_awaited()

    async def test_other_user_does_not_trigger_google_request(self):
        message = update(user_id=20002)
        await self.handlers.show_day(message, self.target)
        self.calendar.get_events.assert_not_called()
        self.assertIn("Доступ ограничен", message.effective_message.reply_text.call_args.args[0])

    async def test_google_is_called_outside_event_loop_and_reply_is_plain_text(self):
        loop_thread = threading.get_ident()
        called_from = []
        raw = raw_event()
        raw["summary"] = "План <Q&A> _draft_"
        event = normalize_event(raw, "primary", self.settings.timezone)

        def get_events(start, end):
            called_from.append(threading.get_ident())
            return [event]

        self.calendar.get_events.side_effect = get_events
        message = update()
        await self.handlers.show_day(message, self.target)
        self.assertNotEqual(called_from[0], loop_thread)
        reply = message.effective_message.reply_text.call_args
        self.assertIn("План <Q&A> _draft_", reply.args[0])
        self.assertIsNone(reply.kwargs["parse_mode"])

    async def test_google_error_is_not_reported_as_empty_schedule(self):
        self.calendar.get_events.side_effect = CalendarUnavailableError("Временная ошибка сети.")
        message = update()
        await self.handlers.show_day(message, self.target)
        reply = message.effective_message.reply_text.call_args.args[0]
        self.assertIn("ошибка сети", reply)
        self.assertNotIn("событий нет", reply)

    async def test_identify_only_returns_the_senders_own_id(self):
        message = update(user_id=20002)
        await identify(message, None)
        self.assertIn("20002", message.effective_message.reply_text.call_args.args[0])
        self.calendar.get_events.assert_not_called()


if __name__ == "__main__":
    unittest.main()
