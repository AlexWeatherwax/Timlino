import json
import re
import time
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request
from telegram import Update

from calendar_assistant.google_credentials import SCOPES
from calendar_assistant.service import AssistantService
from tests.test_conversation import BotHarness


class ParticipantTests(BotHarness):
    def configuration(self, directory):
        config = super().configuration(directory)
        path = directory / "web.json"
        path.write_text(json.dumps({"web": {"client_id": "test-client", "client_secret": "synthetic",
            "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_uri": "https://oauth2.googleapis.com/token"}}))
        return replace(config, web_credentials_file=path, oauth_redirect_uri="https://example.test/oauth/callback")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = self.app.post_init.__self__

        def fake_exchange(flow, code, timeout):
            flow.oauth2session.token = {"access_token": "test-access", "refresh_token": "refresh-" + code,
                                        "scope": SCOPES, "expires_at": time.time() + 3600}
        patcher = patch("calendar_assistant.web_auth.Flow.fetch_token", fake_exchange)
        patcher.start()
        self.addCleanup(patcher.stop)

    def as_user(self, uid):
        self.user = {"id": uid, "is_bot": False, "first_name": "Пользователь"}
        self.chat = {"id": uid, "type": "private"}

    async def login_link(self, uid):
        self.as_user(uid)
        await self.send("/connect")
        url = self.last("sendMessage")["reply_markup"]["inline_keyboard"][0][0]["url"]
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["redirect_uri"], [self.settings.oauth_redirect_uri])
        return params["state"][0]

    async def connect(self, uid):
        state = await self.login_link(uid)
        proof = self.service.web.receive(state, str(uid), "")
        await self.send("/start google_" + proof)
        self.assertTrue(self.service.profile(uid)[1])

    async def upload(self, caption="", *, photo=False):
        payload = self.message("", self.user)
        del payload["text"]
        if photo:
            payload["photo"] = [{"file_id": "photo-small", "file_unique_id": "s", "width": 100, "height": 100},
                                {"file_id": "photo-full", "file_unique_id": "b", "width": 1000, "height": 1000}]
        else:
            payload["document"] = {"file_id": "document-qr", "file_unique_id": "q",
                                   "file_name": "Билет.pdf", "mime_type": "application/pdf"}
        payload["caption"] = caption
        await self.dispatch(payload)
        return payload

    async def dispatch(self, message):
        await self.app.process_update(Update.de_json({"update_id": 450, "message": message}, self.app.bot))

    def button(self, text):
        buttons = self.last("sendMessage")["reply_markup"]["inline_keyboard"]
        return next(b["callback_data"] for row in buttons for b in row if b["text"] == text)

    async def test_real_oauth_callback_private_return_and_single_use(self):
        alice, bob = 5501, 7702
        state = await self.login_link(alice)
        web = self.service.web
        with patch("aiohttp.web.TCPSite.start", new_callable=AsyncMock):
            await web.start("unit_test_bot")

        async def callback(**params):
            request = make_mocked_request("GET", "/oauth/callback?" + urlencode(params))
            route = await web.runner.app.router.resolve(request)
            return await route.handler(request)

        self.assertEqual((await callback(state="unknown", code="synthetic-code")).status, 400)
        response = await callback(state=state, code="synthetic-code")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn("synthetic-code", response.text)
        proof = re.search(r"start=(google_[A-Za-z0-9_-]+)", response.text)[1]
        self.as_user(bob)
        await self.send("/start " + proof)
        self.assertFalse(self.service.profile(bob)[1])
        self.assertFalse(self.service.profile(alice)[1])
        self.as_user(alice)
        await self.send("/start " + proof)
        profile, active = self.service.profile(alice)
        self.assertTrue(active)
        self.assertEqual(json.loads(profile.token_file.read_text())["refresh_token"], "refresh-synthetic-code")
        self.assertFalse(self.settings.token_file.exists())
        self.assertEqual((await callback(state=state, code="synthetic-code")).status, 400)
        await self.send("/start " + proof)
        self.assertIn("истекла", self.last("sendMessage")["text"])

    async def test_two_accounts_have_independent_events_reminders_settings_and_disconnect(self):
        alice, bob = 5501, 7702
        for uid, title in ((alice, "Рейс Анны"), (bob, "Театр Бориса")):
            await self.connect(uid)
            await self.send(f"/add завтра 15:00–16:00 {title}")
            await self.click(self.button("Добавить"))
            profile, _ = self.service.profile(uid)
            bucket = self.calendars[str(profile.token_file)]
            self.assertEqual(len(bucket), 1)
            self.assertEqual(next(iter(bucket.values()))["summary"], title)

        for uid, title, other in ((alice, "Рейс Анны", "Театр Бориса"), (bob, "Театр Бориса", "Рейс Анны")):
            self.as_user(uid)
            await self.send("/tomorrow")
            agenda = self.last("sendMessage")["text"]
            self.assertIn(title, agenda)
            self.assertNotIn(other, agenda)
            worker = self.service.session(self.service.profile(uid)[0]).reminders
            now = (self.now + timedelta(days=1)).replace(hour=14, minute=50)
            await worker.tick(self.app.bot, now)
            notice = self.last("sendMessage")
            self.assertEqual(notice["chat_id"], uid)
            self.assertIn(title, notice["text"])
            self.assertNotIn(other, notice["text"])

        await self.send("/timezone Asia/Yekaterinburg")
        self.assertEqual(self.service.profile(bob)[0].timezone.key, "Asia/Yekaterinburg")
        self.assertEqual(self.service.profile(alice)[0].timezone.key, "Europe/Moscow")
        await self.send("/disconnect")
        self.assertFalse(self.service.profile(bob)[0].token_file.exists())
        self.assertFalse(self.service.profile(bob)[1])
        self.assertTrue(self.service.profile(alice)[1])
        restarted = AssistantService(self.settings)
        self.addCleanup(restarted.store.close)
        self.assertTrue(restarted.profile(alice)[1])
        self.assertFalse(restarted.profile(bob)[1])

    async def test_file_only_wallet_and_forwarded_links_are_private(self):
        alice, bob = 5501, 7702
        self.as_user(alice)
        original = await self.upload(photo=True)
        file_button = self.button("Открыть файл")
        restart = AssistantService(self.settings)
        self.addCleanup(restart.store.close)
        await self.dispatch(original)
        self.assertEqual(restart.store.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 1)
        await self.click(file_button)
        self.assertEqual(self.last("sendPhoto")["photo"], "photo-full")
        self.assertEqual(self.last("sendPhoto")["chat_id"], alice)
        link = "/start ticket_" + file_button.split(":")[1]
        self.as_user(bob)
        await self.send("/tickets")
        self.assertIn("пока нет", self.last("sendMessage")["text"])
        before = len([1 for n, _ in self.calls if n == "sendPhoto"])
        await self.send(link)
        await self.click(file_button)
        self.assertIn("отсутствует", self.last("sendMessage")["text"])
        self.assertEqual(len([1 for n, _ in self.calls if n == "sendPhoto"]), before)
        self.as_user(alice)
        await self.send(link)
        self.assertEqual(self.last("sendPhoto")["chat_id"], alice)
        self.assertEqual(self.reads, 0)

    async def test_fixed_flight_keep_both_offsets_even_when_busy_and_open_from_notification(self):
        uid = 5501
        await self.connect(uid)
        day = self.tomorrow.strftime("%d.%m.%Y")
        await self.upload(f"Рейс в Екатеринбург | {day} 09:00 +03:00 | {day} 13:30 +05:00")
        booking = self.button("В Google Календарь")
        await self.send("/add завтра 09:00–10:00 созвон")
        await self.click(self.button("Добавить"))
        await self.click(booking)
        self.assertEqual(len(self.inserts), 1)
        self.assertIn("созвон", self.last("sendMessage")["text"])
        force = self.button("Добавить на это время")
        await self.click(force)
        await self.click(force)
        self.assertEqual(len(self.inserts), 2)
        event = self.inserts[1]
        self.assertTrue(event["start"]["dateTime"].endswith("09:00:00+03:00"))
        self.assertTrue(event["end"]["dateTime"].endswith("13:30:00+05:00"))
        self.assertIn(f"?start=ticket_{event['id']}", event["description"])
        worker = self.service.session(self.service.profile(uid)[0]).reminders
        await worker.tick(self.app.bot, (self.now + timedelta(days=1)).replace(hour=8, minute=50))
        button = self.button("Открыть билет")
        await self.click(button)
        self.assertEqual(self.last("sendDocument")["document"], "document-qr")
        self.assertEqual(self.last("sendDocument")["chat_id"], uid)

    async def test_force_reply_details_and_deletion_work_without_google(self):
        self.as_user(5501)
        await self.upload()
        await self.click(self.button("Указать дату и время"))
        answer = self.message("Спектакль | 18.12.2028 19:00 | 21:30", self.user)
        answer["reply_to_message"] = self.outputs[-1]
        await self.dispatch(answer)
        card = self.last("sendMessage")
        self.assertIn("21:30", card["text"])
        open_file = self.button("Открыть файл")
        delete = self.button("Убрать из моих билетов")
        await self.click(self.button("В Google Календарь"))
        self.assertIn("/connect", self.last("sendMessage")["text"])
        await self.click(delete)
        await self.click(self.button("Убрать билет"))
        await self.click(open_file)
        self.assertIn("отсутствует", self.last("sendMessage")["text"])
        self.assertEqual(self.reads, 0)
