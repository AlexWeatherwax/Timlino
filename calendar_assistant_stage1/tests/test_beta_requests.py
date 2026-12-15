import unittest
from dataclasses import replace
from unittest.mock import patch

from telegram import Bot
from telegram.error import Forbidden

from calendar_assistant.service import AssistantService
from tests import test_beta_access
from tests.test_conversation import BotHarness


class AdminSettingsTests(unittest.TestCase):
    config = test_beta_access.BetaSettingsTests.config

    def test_admin_requires_beta_and_numeric_id(self):
        from calendar_assistant.errors import ConfigError

        self.assertEqual(self.config(BETA_MODE="1", BETA_CONTACT="@beta_contact",
                                     BETA_ADMIN_TELEGRAM_ID="501").beta_admin_id, 501)
        private = self.config(BETA_MODE="1", BETA_ADMIN_TELEGRAM_ID="501", BETA_CONTACT="")
        self.assertEqual(private.beta_admin_id, 501)
        self.assertFalse(private.beta_contact)
        for env in (
            dict(BETA_ADMIN_TELEGRAM_ID="501"),
            dict(BETA_MODE="1", BETA_CONTACT="@beta_contact", BETA_ADMIN_TELEGRAM_ID="@admin"),
        ):
            with self.assertRaises(ConfigError):
                self.config(**env)


class BetaRequestsTests(BotHarness):
    ADMIN, APPLICANT, OUTSIDER = 5501, 7702, 7703

    def configuration(self, directory):
        return replace(super().configuration(directory), beta_mode=True, beta_admin_id=self.ADMIN,
                       beta_contact="@beta_contact")

    @property
    def service(self):
        return self.app.post_init.__self__

    def as_user(self, uid):
        self.user = {**self.user, "id": uid}
        self.chat = {"type": "private", "id": uid}

    def last_for(self, uid):
        return next(params for method, params in reversed(self.calls)
                    if method == "sendMessage" and params["chat_id"] == uid)

    def button(self, uid, index=0):
        return self.last_for(uid)["reply_markup"]["inline_keyboard"][0][index]["callback_data"]

    async def request(self):
        self.as_user(self.APPLICANT)
        await self.send("/start")
        await self.click(self.button(self.APPLICANT))
        return self.button(self.ADMIN), self.button(self.ADMIN, 1)

    async def test_only_admin_can_approve_once_and_restart_persists_access(self):
        approve, deny = await self.request()
        await self.click("beta:req")
        self.assertEqual(sum(m == "sendMessage" and p["chat_id"] == self.ADMIN for m,p in self.calls), 1)
        self.assertIsNone(self.service.store.db.execute(
            "SELECT user_id FROM profiles WHERE user_id=?", (self.APPLICANT,)).fetchone())
        await self.click(approve)
        self.assertFalse(self.service.admitted(self.APPLICANT))
        self.as_user(self.OUTSIDER)
        await self.click(deny)
        self.assertFalse(self.service.admitted(self.APPLICANT))
        self.as_user(self.ADMIN)
        await self.click(approve)
        self.assertTrue(self.service.admitted(self.APPLICANT))
        self.assertIn("одобрена", self.last_for(self.APPLICANT)["text"])
        count = len(self.outputs)
        await self.click(deny)
        self.assertEqual(len(self.outputs), count)
        again = AssistantService(self.settings)
        self.addCleanup(again.store.close)
        self.assertTrue(again.admitted(self.APPLICANT))
        self.as_user(self.APPLICANT)
        await self.send("/start")
        await self.send("/task Проверить доступ")
        self.assertIn("Дело добавлено", self.last_for(self.APPLICANT)["text"])

    async def test_public_contact_mode_has_no_private_request_button(self):
        self.as_user(self.APPLICANT)
        await self.send("/privacy")
        self.assertIn("@beta_contact", self.last_for(self.APPLICANT)["text"])
        self.assertNotIn("reply_markup", self.last_for(self.APPLICANT))
        await self.click("beta:privacy")
        self.assertFalse(any(m == "sendMessage" and p["chat_id"] == self.ADMIN for m,p in self.calls))
        self.assertEqual(self.service.store.db.execute("SELECT COUNT(*) FROM privacy_requests").fetchone()[0], 0)

    async def test_failed_admin_notification_retains_request_and_denial_blocks_retry(self):
        self.as_user(self.APPLICANT)
        await self.send("/start")
        button = self.button(self.APPLICANT)
        original = Bot.send_message

        async def send_message(bot, *args, **kwargs):
            if kwargs.get("chat_id") == self.ADMIN:
                raise Forbidden("Synthetic: admin has not started the bot")
            return await original(bot, *args, **kwargs)

        with patch.object(Bot, "send_message", send_message):
            await self.click(button)
        self.assertFalse(self.service.admitted(self.APPLICANT))
        self.as_user(self.ADMIN)
        await self.send("/requests")
        await self.click(self.button(self.ADMIN, 1))
        self.assertIn("отклонена", self.last_for(self.APPLICANT)["text"])
        self.as_user(self.APPLICANT)
        await self.click(button)
        self.assertIn("через сутки", self.last("answerCallbackQuery")["text"])
        self.assertFalse(self.service.admitted(self.APPLICANT))

    async def test_revoke_retires_session_without_deleting_user_data(self):
        approve, _ = await self.request()
        self.as_user(self.ADMIN)
        await self.click(approve)
        self.as_user(self.APPLICANT)
        await self.send("/start")
        await self.send("/task Сохранить после отзыва")
        self.service.session(self.service.profile(self.APPLICANT)[0])
        self.assertIn(self.APPLICANT, self.service.sessions)
        self.as_user(self.ADMIN)
        await self.send("/betausers")
        await self.click(self.button(self.ADMIN))
        self.assertFalse(self.service.admitted(self.APPLICANT))
        self.assertNotIn(self.APPLICANT, self.service.sessions)
        self.assertEqual(self.service.store.db.execute(
            "SELECT title FROM untimed_tasks WHERE user_id=?", (self.APPLICANT,)
        ).fetchone(), ("Сохранить после отзыва",))
        self.as_user(self.APPLICANT)
        await self.send("/tasks")
        self.assertIn("отозван", self.last_for(self.APPLICANT)["text"])


class PrivateContactTests(BotHarness):
    ADMIN, GUEST = 5501, 7702

    def configuration(self, directory):
        return replace(super().configuration(directory), beta_mode=True, beta_admin_id=self.ADMIN)

    def as_user(self, uid):
        self.user = {**self.user, "id": uid}
        self.chat = {"type": "private", "id": uid}

    async def test_admin_menu_only_in_admin_chat(self):
        await self.app.post_init(self.app)
        menus = [p for m,p in self.calls if m == "setMyCommands"]
        private, admin = menus
        self.assertEqual(private["scope"]["type"], "all_private_chats")
        self.assertEqual(admin["scope"], {"type": "chat", "chat_id": self.ADMIN})
        for cmd in ("requests", "betausers"):
            self.assertNotIn(cmd, [c["command"] for c in private["commands"]])
            self.assertIn(cmd, [c["command"] for c in admin["commands"]])
        self.as_user(self.ADMIN)
        await self.send("/start")
        self.assertIn("Ты администратор", self.last("sendMessage")["text"])
        self.as_user(self.GUEST)
        await self.send("/start")
        self.assertNotIn(str(self.ADMIN), self.last("sendMessage")["text"])
        self.assertNotIn("/requests", self.last("sendMessage")["text"])
        count = len(self.outputs)
        await self.send("/requests")
        await self.send("/betausers")
        self.assertEqual(len(self.outputs), count)

    async def test_privacy_requests_are_separate_from_access_and_only_admin_can_close(self):
        service = self.app.post_init.__self__
        db = service.store.db
        self.as_user(self.GUEST)
        await self.send("/privacy")
        info = self.last("sendMessage")
        self.assertNotIn("@", info["text"])
        self.assertNotIn(str(self.ADMIN), info["text"])
        button = info["reply_markup"]["inline_keyboard"][0][0]
        self.assertIn("удаление данных", button["text"])
        await self.click(button["callback_data"])
        card = self.last("sendMessage")
        self.assertEqual(card["chat_id"], self.ADMIN)
        self.assertIn(str(self.GUEST), card["text"])
        close = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertFalse(service.admitted(self.GUEST))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM beta_requests").fetchone()[0], 0)
        count = len(self.outputs)
        await self.click(button["callback_data"])
        self.assertEqual(len(self.outputs), count)
        await self.click(close)
        self.assertIn("администратора", self.last("answerCallbackQuery")["text"])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM privacy_requests").fetchone()[0], 1)
        await self.click("beta:req")
        approve = self.last("sendMessage")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.as_user(self.ADMIN)
        await self.click(approve)
        self.as_user(self.GUEST)
        await self.send("/start")
        await self.send("/task Тестовое дело")
        self.as_user(self.ADMIN)
        await self.send("/requests")
        self.assertIn("удаление данных", self.last("sendMessage")["text"])
        await self.click(close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM privacy_requests").fetchone()[0], 0)
        self.assertTrue(service.admitted(self.GUEST))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM untimed_tasks WHERE user_id=?", (self.GUEST,)).fetchone()[0], 1)
        await self.click(close)
        self.assertIn("уже закрыто", self.last("answerCallbackQuery")["text"])

    async def test_privacy_request_survives_failed_admin_notification(self):
        self.as_user(self.GUEST)
        with patch.object(Bot, "send_message", side_effect=Forbidden("Test")):
            await self.click("beta:privacy")
        self.as_user(self.ADMIN)
        await self.send("/requests")
        self.assertIn(str(self.GUEST), self.last("sendMessage")["text"])
        self.assertIn("Закрыть обращение", self.last("sendMessage")["reply_markup"]["inline_keyboard"][0][0]["text"])

    async def test_guest_gets_invite_instead_of_silence_without_reading_the_calendar(self):
        service = self.app.post_init.__self__
        self.as_user(self.GUEST)
        await self.send("Что на завтра?")
        button = self.last("sendMessage")["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "Запросить доступ")
        self.assertEqual(service.store.db.execute("SELECT COUNT(*) FROM beta_requests").fetchone()[0], 0)
        await self.click(button["callback_data"])
        await self.send("/today")
        self.assertIn("на рассмотрении", self.last("sendMessage")["text"])
        self.assertEqual(service.store.db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 0)
        self.assertEqual(self.reads, 0)
        self.ai.interpret.assert_not_awaited()
