"""Сообщения и кнопки проходят через настоящие диспетчер Telegram и SDK Google."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httplib2
from telegram import Update

from calendar_assistant.bot import build_application
from calendar_assistant.reminders import Reminders
from tests.support import settings


class BotHarness(unittest.IsolatedAsyncioTestCase):
    def configuration(self, directory):
        return replace(settings(), state_file=directory / "state.sqlite3", token_file=directory / "legacy.json")

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = self.configuration(Path(folder.name))
        self.now = datetime.now(self.settings.timezone)
        self.tomorrow = self.now.date() + timedelta(days=1)
        self.owner = self.settings.owner_telegram_id
        self.user = {"id": self.owner, "is_bot": False, "first_name": "Владелец"}
        self.bot_user = {"id": 123456, "is_bot": True, "first_name": "Бот", "username": "unit_test_bot"}
        self.chat = {"id": self.owner, "type": "private"}
        self.calls = []
        self.events = {}
        self.calendars = {str(self.settings.token_file): self.events}
        self.counter = 0
        self.outputs = []
        self.inserts = []
        self.reads = 0

        async def telegram_request(_request, url, method, request_data=None, **kwargs):
            name = url.rsplit("/", 1)[-1]
            params = request_data.parameters if request_data is not None else {}
            self.calls.append((name, params))
            if name == "getMe":
                result = self.bot_user
            elif name == "getWebhookInfo":
                result = {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
            elif name == "setMyCommands":
                result = True
            elif name in ("answerCallbackQuery", "sendChatAction"):
                result = True
            elif name in ("sendMessage", "editMessageText", "sendDocument", "sendPhoto"):
                result = self.message(params.get("text", ""), self.bot_user)
                result["chat"] = {"type": "private", "id": params["chat_id"]}
                self.outputs.append(result)
            else:
                raise AssertionError(name)
            return 200, json.dumps({"ok": True, "result": result}).encode()

        def google_request(events, uri, method="GET", body=None, **kwargs):
            self.assertTrue(urlsplit(uri).path.endswith("/calendars/primary/events"))
            if method == "POST":
                result = json.loads(body)
                self.inserts.append(result)
                events[result["id"]] = result
            else:
                self.assertEqual(method, "GET")
                self.reads += 1
                result = {"items": list(events.values())}
            return httplib2.Response({"status": "200"}), json.dumps(result).encode()

        for patcher in (
            patch("telegram.request.HTTPXRequest.do_request", telegram_request),
            patch("calendar_assistant.google_calendar.load_valid_credentials",
                  side_effect=lambda path, timeout, **kw: SimpleNamespace(token=str(path))),
            patch("calendar_assistant.google_calendar.AuthorizedHttp",
                  side_effect=lambda creds, http: SimpleNamespace(request=lambda *args, **kw: google_request(
                      self.calendars.setdefault(creds.token, {}), *args, **kw))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = build_application(self.settings)
        self.ai = self.app.post_init.__self__.ai
        self.ai.warmup = AsyncMock()
        self.ai.interpret = AsyncMock(return_value={"action": "fill_ticket"})
        reader = patch("calendar_assistant.tickets.read_attachment", AsyncMock(return_value=""))
        reader.start()
        self.addCleanup(reader.stop)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.addAsyncCleanup(self.app.post_shutdown, self.app)

    def message(self, text, sender):
        self.counter += 1
        return {"message_id": self.counter, "date": int(self.now.timestamp()), "chat": self.chat,
                "from": sender, "text": text}

    async def send(self, text):
        message = self.message(text, self.user)
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        update = Update.de_json({"update_id": 100, "message": message}, self.app.bot)
        await self.app.process_update(update)

    async def click(self, data, sender=None):
        query = {"id": "test", "from": sender or self.user, "chat_instance": "private",
                 "message": self.message("Предложение", self.bot_user), "data": data}
        update = Update.de_json({"update_id": 101, "callback_query": query}, self.app.bot)
        await self.app.process_update(update)

    def last(self, name):
        return next(params for method, params in reversed(self.calls) if method == name)

    def add_external_event(self, title, hour, end_hour):
        start = datetime.combine(self.tomorrow, time(hour), self.settings.timezone)
        self.events[title] = {"id": title, "summary": title, "start": {"dateTime": start.isoformat()},
                              "end": {"dateTime": start.replace(hour=end_hour).isoformat()}}


class ConversationTests(BotHarness):
    def configuration(self, directory):
        config = super().configuration(directory)
        config.token_file.write_text('{"token": "synthetic"}')
        return config

    async def test_preview_changed_day_confirmation_replay_and_updated_agenda(self):
        self.add_external_event("Почта", 10, 11)
        self.ai.interpret.return_value = {"action": "add", "title": "стоматолог"}
        await self.send("Завтра в 15:00 стоматолог на 45 минут")
        self.ai.interpret.assert_awaited_once()
        preview = self.last("sendMessage")
        self.assertIn("Почта", preview["text"])
        self.assertIn("15:00–15:45", preview["text"])
        save = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(self.inserts, [])

        self.add_external_event("Новая встреча", 15, 16)
        await self.click(save)
        updated = self.last("sendMessage")
        self.assertIn("уже занято", updated["text"])
        self.assertIn("16:00–16:45", updated["text"])
        second = updated["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertNotEqual(second, save)
        self.assertEqual(self.inserts, [])

        await self.click(second)
        await self.click(second)
        self.assertEqual(len(self.inserts), 1)
        self.assertEqual(self.inserts[0]["id"], second.split(":")[1])
        self.assertEqual(self.inserts[0]["summary"], "стоматолог")
        self.assertIn("16:00–16:45", self.last("editMessageText")["text"])
        await self.send("/tomorrow")
        self.assertIn("16:00–16:45 — стоматолог", self.last("sendMessage")["text"])

    async def test_cancel_and_private_access_for_buttons(self):
        await self.send("/add завтра подготовить отчёт на час")
        buttons = self.last("sendMessage")["reply_markup"]["inline_keyboard"][0]
        self.assertIn("09:00–10:00", self.last("sendMessage")["text"])
        reads = self.reads
        await self.click(buttons[0]["callback_data"], dict(self.user, id=self.owner + 1))
        self.assertEqual(self.reads, reads)
        self.assertEqual(self.inserts, [])
        await self.click(buttons[1]["callback_data"])
        await self.click(buttons[0]["callback_data"])
        self.assertEqual(self.inserts, [])
        self.assertIn("отменено", self.last("editMessageText")["text"])
        self.ai.interpret.return_value = {"action": "plan"}
        await self.send("Что у меня на завтра?")
        self.assertIn(self.tomorrow.strftime("%d.%m.%Y"), self.last("sendMessage")["text"])
        self.assertIn("событий нет", self.last("sendMessage")["text"])
        await self.send("Составь мне расписание на день")
        self.assertIn(self.now.strftime("%d.%m.%Y"), self.last("sendMessage")["text"])

    async def test_application_lifecycle_starts_and_stops_morning_delivery(self):
        delivered = asyncio.Event()
        tick = Reminders.tick
        morning = self.now.replace(hour=8, minute=0, second=0, microsecond=0)

        async def morning_tick(worker, bot):
            await tick(worker, bot, morning)
            delivered.set()

        with patch.object(Reminders, "tick", morning_tick):
            await self.app.post_init(self.app)
            await asyncio.wait_for(delivered.wait(), timeout=5)
            await self.app.post_stop(self.app)
        self.assertIn("Доброе утро!", self.last("sendMessage")["text"])
        identify = build_application(replace(self.settings, owner_telegram_id=None), identify_only=True)
        self.assertIsNone(identify.post_init)
