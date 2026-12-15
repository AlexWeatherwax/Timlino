import os
import unittest
from dataclasses import replace
from unittest.mock import patch

from telegram import Update

from calendar_assistant.config import load_settings
from calendar_assistant.errors import ConfigError
from calendar_assistant.reminders import Reminders
from tests.test_conversation import BotHarness


class BetaSettingsTests(unittest.TestCase):
    def config(self, **env):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:test", **env}, clear=True), \
                patch("calendar_assistant.config.load_dotenv"):
            return load_settings()

    def test_default_preserves_personal_mode(self):
        self.assertFalse(self.config().beta_mode)
        self.assertEqual(self.config().beta_allowed_ids, frozenset())

    def test_beta_empty_list_fails_closed_and_parses_ids(self):
        config = self.config(BETA_MODE="1", BETA_CONTACT="@beta_contact")
        self.assertTrue(config.beta_mode)
        self.assertFalse(config.beta_allowed_ids)
        large_id = 2 ** 31
        config = self.config(BETA_MODE="1", BETA_CONTACT="@beta_contact",
                             BETA_ALLOWED_TELEGRAM_IDS=f"101, {large_id}, 101")
        self.assertEqual(config.beta_allowed_ids, frozenset({101, large_id}))

    def test_invalid_mode_contact_and_ids_do_not_open_access(self):
        for env in (
            {"BETA_MODE": "yes"},
            {"BETA_ALLOWED_TELEGRAM_IDS": "123"},
            {"BETA_MODE": "1"},
            {"BETA_MODE": "1", "BETA_CONTACT": "https://example.test/"},
            *({"BETA_MODE": "1", "BETA_CONTACT": "@beta_contact", "BETA_ALLOWED_TELEGRAM_IDS": bad}
              for bad in ("12,garbage", "12,", "0", "-1", "１２", str(2 ** 52))),
        ):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                self.config(**env)


class BetaAccessTests(BotHarness):
    def configuration(self, directory):
        return replace(super().configuration(directory), beta_mode=True,
                       beta_allowed_ids=frozenset({5501, 5511}), beta_contact="@beta_contact")

    def as_user(self, uid, chat_type="private"):
        self.user = {**self.user, "id": uid}
        self.chat = {"type": chat_type, "id": uid if chat_type == "private" else -100123}

    async def test_uninvited_dispatch_never_creates_profile_reads_files_or_processes_links(self):
        self.as_user(7702)
        service = self.app.post_init.__self__
        db = service.store.db
        before = db.total_changes
        errors = []

        async def record(_, context):
            errors.append(context.error)

        self.app.add_error_handler(record)
        await self.send("/start")
        denied = self.last("sendMessage")["text"]
        self.assertIn("@beta_contact", denied)
        self.assertIn("7702", denied)
        await self.send("/whoami")
        self.assertEqual(self.last("sendMessage")["text"], "Твой Telegram ID: 7702.")
        await self.send("/privacy")
        self.assertIn("технический доступ", self.last("sendMessage")["text"])
        self.assertIn("не удаляет", self.last("sendMessage")["text"])
        count = len(self.outputs)
        for text in ("/task Закрытое дело", "/connect", "/timezone UTC", "/stop", "/tickets",
                     "Завтра созвон", "Запиши в список дел секрет"):
            await self.send(text)
        for media in (
            {"document": {"file_id": "f", "file_unique_id": "u", "file_name": "test.ics"}},
            {"document": {"file_id": "f", "file_unique_id": "u", "file_name": "ticket.pdf"}},
            {"photo": [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]},
            {"voice": {"file_id": "v", "file_unique_id": "v", "duration": 1}},
        ):
            msg = self.message("", self.user)
            msg.pop("text")
            msg.update(media)
            await self.app.process_update(Update.de_json({"update_id": 810, "message": msg}, self.app.bot))
        self.assertEqual(len(self.outputs), count)
        for link in ("/start google_not_an_invite", "/start ticket_" + "a" * 32):
            await self.send(link)
            self.assertEqual(self.last("sendMessage")["text"], denied)
        count = len(self.outputs)
        for callback in ("todo:list", "save:" + "a" * 32, "tfile:" + "a" * 32):
            await self.click(callback)
            self.assertTrue(self.last("answerCallbackQuery")["show_alert"])
        self.assertEqual(len(self.outputs), count)
        self.as_user(7702, "group")
        await self.send("/start")
        await self.send("/whoami")
        self.assertEqual(len(self.outputs), count)
        self.ai.interpret.assert_not_awaited()
        self.assertEqual(errors, [])
        self.assertNotIn(7702, service.sessions)
        self.assertNotIn(7702, service.web.logins)
        self.assertEqual(db.total_changes, before)
        self.assertFalse(any(name in {"getFile", "sendDocument", "sendPhoto"} for name, _ in self.calls))

    async def test_allowed_user_sees_welcome_and_can_use_existing_tasks(self):
        self.as_user(5501)
        await self.send("/start")
        welcome = self.last("sendMessage")["text"]
        self.assertIn("закрытая бета", welcome)
        self.assertIn("/privacy", welcome)
        await self.send("/task Проверить проект")
        await self.send("/tasks")
        self.assertIn("Проверить проект", self.last("sendMessage")["text"])
        await self.send("/stop")
        await self.send("/start")
        service = self.app.post_init.__self__
        self.assertTrue(service.profile(5501)[0].local_mode)
        self.assertEqual(service.store.db.execute(
            "SELECT alerts_paused FROM profiles WHERE user_id=5501"
        ).fetchone(), (0,))

    async def test_restart_skips_removed_profiles_and_owner_not_explicitly_invited(self):
        service = self.app.post_init.__self__
        db = service.store.db
        with db:
            db.executemany(
                "INSERT INTO profiles(user_id,connected,local_enabled,alerts_paused) VALUES (?,?,?,?)",
                [(5501, 0, 1, 0), (5511, 0, 1, 1), (7702, 0, 1, 0), (self.owner, 0, 1, 0)],
            )
        before = db.total_changes
        with patch.object(Reminders, "start", autospec=True) as start:
            await self.app.post_init(self.app)
            await service.activate(7702)
            self.assertEqual([call.args[0].settings.owner_telegram_id for call in start.await_args_list],
                             [5501])
        self.assertEqual(set(service.sessions), {5501})
        self.assertFalse(service.admitted(self.owner))
        self.assertEqual(db.total_changes, before)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 4)
