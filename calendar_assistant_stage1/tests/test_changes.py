"""Проверки обычного входа через Telegram. Обработчики и SQLite настоящие."""

from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, patch

from telegram import Update

from calendar_assistant.assistant_ai import AIUnavailable
from calendar_assistant.domain import CalendarEvent, day_bounds
from calendar_assistant.state import AssistantState
from tests.test_conversation import BotHarness


class CalendarDialogTests(BotHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.send("/start")
        self.service = self.app.post_init.__self__
        self.profile = self.service.profile(self.owner)[0]
        self.agenda = self.service.session(self.profile).agenda
        self.db = self.service.store.db
        self.tz = self.profile.timezone

    async def tell(self, text, action, **fields):
        self.ai.interpret.return_value = {"action": action, **fields}
        await self.send(text)
        return self.last("sendMessage")["text"]

    def button(self, text):
        return next(b["callback_data"] for row in self.last("sendMessage")["reply_markup"]["inline_keyboard"]
                    for b in row if b["text"].startswith(text))

    def insert(self, title="Совещание", hour=15, ident="a"):
        first = datetime.combine(self.tomorrow, time(hour), self.tz)
        event = CalendarEvent(ident * 32, "local", title, first, first + timedelta(minutes=45), False)
        return self.agenda.calendar.book(event)

    def start_of(self, event):
        return self.agenda.calendar.find(event.id).start.astimezone(self.tz).strftime("%H:%M")

    async def ticket(self):
        await self.send(f"/ticket Гамлет | {self.tomorrow:%d.%m.%Y} 19:00 | 21:30")
        await self.click(self.button("В моё расписание"))
        return self.db.execute("SELECT id FROM tickets WHERE user_id=?", (self.owner,)).fetchone()[0]

    async def test_no_extra_commands_and_no_lost_food(self):
        with self.db:
            self.db.execute("INSERT INTO meal_reminders VALUES (?,?)", (self.owner, "11:00"))
        with patch("calendar_assistant.reminders.Reminders.start", AsyncMock()):
            await self.app.post_init(self.app)
        menu = {c["command"] for c in self.last("setMyCommands")["commands"]}
        self.assertTrue({"today", "tomorrow", "ticket", "tickets"} <= menu)
        removed = {"ai", "food", "menu", "shopping", "mealtimes"}
        self.assertFalse(removed & menu)
        await self.send("/help")
        self.assertFalse(any("/" + label in self.last("sendMessage")["text"] for label in removed))
        count = len(self.calls)
        for command in removed:
            await self.send("/" + command)
        self.assertEqual(len(self.calls), count)
        await self.send("/forget")
        self.assertEqual(self.db.execute("SELECT at FROM meal_reminders").fetchone()[0], "11:00")

    async def test_draft_followup_then_edit_saved_one_confirmation_only(self):
        await self.tell("Завтра в три часа дня стоматолог на 45 минут", "add",
                        title="Стоматолог", duration_minutes=45)
        stale = self.button("Добавить")
        await self.tell("Давай на час попозже", "edit_event", shift_minutes=60)
        self.assertIn("16:00–16:45", self.last("sendMessage")["text"])
        await self.click(stale)
        self.assertFalse(self.db.execute("SELECT id FROM local_events").fetchone())
        await self.tell("Да, всё верно", "confirm")
        event, = self.agenda.calendar.get_events(*day_bounds(self.tomorrow, self.tz))
        self.assertEqual(self.start_of(event), "16:00")
        await self.tell("Сдвинь стоматолога на полчаса раньше", "edit_event", target="стоматолога")
        button = self.button("Подтвердить")
        self.assertEqual(self.start_of(event), "16:00")
        await self.click(button)
        await self.click(button)
        self.assertEqual(self.start_of(event), "15:30")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM local_events").fetchone()[0], 1)
        self.assertEqual(self.ai.interpret.await_count, 4)

    async def test_same_title_selection_and_stale_buttons_are_scoped(self):
        first = self.insert(hour=10)
        second = self.insert(hour=16, ident="b")
        await self.tell("Сдвинь совещание на час позже", "edit_event", target="совещание")
        choice = self.button("2.")
        await self.click(choice, {**self.user, "id": self.owner + 1})
        self.assertEqual(self.start_of(second), "16:00")
        await self.tell("Второе", "choose")
        old = self.button("Подтвердить")
        await self.tell("Давай всё-таки в 18:30", "edit_event", time="18:30")
        current = self.button("Подтвердить")
        await self.click(old)
        self.assertEqual(self.start_of(second), "16:00")
        await self.click(current, {**self.user, "id": self.owner + 1})
        self.assertEqual(self.start_of(second), "16:00")
        await self.click(current)
        self.assertEqual(self.start_of(first), "10:00")
        self.assertEqual(self.start_of(second), "18:30")

    async def test_yes_quoted_on_superseded_preview_cannot_confirm_new_revision(self):
        initial = self.insert()
        await self.tell("Перенеси совещание на 16:00", "edit_event", target="совещание")
        older = self.outputs[-1]
        await self.tell("Лучше на 18:00", "edit_event", time="18:00")
        current = self.outputs[-1]
        self.ai.interpret.return_value = {"action": "confirm"}
        for reference, expected in ((older, "15:00"), (current, "18:00")):
            payload = self.message("да", self.user)
            payload["reply_to_message"] = reference
            await self.app.process_update(Update.de_json({"update_id": 591, "message": payload}, self.app.bot))
            self.assertEqual(self.start_of(initial), expected)

    async def test_reply_to_earlier_card_overrides_last_focus(self):
        first = self.insert("Созвон")
        other = self.insert("Собеседование", 18, "b")
        await self.tell("Покажи созвон", "show_event", target="Созвон")
        card = self.outputs[-1]
        await self.tell("Когда собеседование", "show_event", target="Собеседование")
        self.ai.interpret.return_value = {"action": "edit_event", "shift_minutes": -30}
        payload = self.message("На полчаса раньше", self.user)
        payload["reply_to_message"] = card
        await self.app.process_update(Update.de_json({"update_id": 560, "message": payload}, self.app.bot))
        await self.click(self.button("Подтвердить"))
        self.assertEqual(self.start_of(first), "14:30")
        self.assertEqual(self.start_of(other), "18:00")

    async def test_late_conflict_rechecks_and_has_an_explicit_confirmation(self):
        initial = self.insert()
        await self.tell("Перенеси совещание на 17:00", "edit_event", target="Совещание")
        initial_confirm = self.button("Подтвердить")
        self.insert("Врач", 17, "b")
        await self.click(initial_confirm)
        self.assertIn("Врач", self.last("sendMessage")["text"])
        self.assertEqual(self.start_of(initial), "15:00")
        await self.click(self.button("Подтвердить"))
        self.assertEqual(self.start_of(initial), "17:00")

    async def test_modified_between_preview_and_save(self):
        initial = self.insert()
        await self.tell("Удали совещание", "delete_event", target="Совещание")
        delete = self.button("Удалить")
        self.agenda.calendar.change(initial, replace(initial, title="Renamed"))
        await self.click(delete)
        self.assertIn("измени", self.last("sendMessage")["text"])
        self.assertEqual(self.agenda.calendar.find(initial.id).title, "Renamed")

    async def test_saved_ticket_and_linked_event_move_together_keep_manual_event(self):
        manual = self.insert("Гамлет", 10)
        ident = await self.ticket()
        await self.tell("В билете на Гамлета начало теперь в 19:30", "edit_ticket", target="Гамлета")
        self.assertIn("22:00", self.last("sendMessage")["text"])
        await self.tell("Да", "confirm")
        row = self.db.execute("SELECT starts,ends,local_saved FROM tickets WHERE id=?", (ident,)).fetchone()
        self.assertEqual((row[0][11:16], row[1][11:16], row[2]), ("19:30", "22:00", 1))
        self.assertEqual(self.start_of(self.agenda.calendar.find(ident)), "19:30")
        self.assertEqual(self.start_of(manual), "10:00")
        await self.tell("Добавь 8 ряд, место 17", "edit_ticket", note="8 ряд, место 17")
        await self.click(self.button("Подтвердить"))
        self.assertEqual(self.db.execute("SELECT note FROM tickets WHERE id=?", (ident,)).fetchone()[0], "Ряд 8, место 17")
        await self.tell("Удали билет на Гамлета", "delete_ticket", target="Гамлет")
        await self.click(self.button("Удалить"))
        self.assertIsNotNone(self.agenda.calendar.find(ident))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)

    async def test_extend_duration_instead_of_setting_new_total(self):
        initial = self.insert()
        text = await self.tell("Сделай совещание на 15 минут длиннее", "edit_event",
                               target="Совещание", duration_minutes=15)
        self.assertIn("15:00–16:00", text)
        await self.tell("да", "confirm")
        changed = self.agenda.calendar.find(initial.id)
        self.assertEqual(changed.end - changed.start, timedelta(hours=1))

    async def test_ticket_ready_yes_then_change_departure_only_with_two_timezones(self):
        await self.send(f"/ticket Рейс | {self.tomorrow:%d.%m.%Y} 09:00 +03:00 | 13:15 +05:00")
        await self.tell("Да, добавь", "confirm")
        ident, saved = self.db.execute("SELECT id,local_saved FROM tickets").fetchone()
        self.assertEqual(saved, 1)
        await self.tell("Исправь время вылета на 10:15, а прилет оставь как есть", "edit_ticket",
                        end_time="10:15")
        await self.click(self.button("Подтвердить"))
        start, end = self.db.execute("SELECT starts,ends FROM tickets").fetchone()
        self.assertTrue(start.endswith("10:15:00+03:00"))
        self.assertTrue(end.endswith("13:15:00+05:00"))
        changed = self.agenda.calendar.find(ident)
        self.assertEqual(changed.end - changed.start, timedelta(hours=1))

    async def test_saved_ticket_changed_after_preview_rolls_back_linked_event(self):
        ident = await self.ticket()
        await self.tell("В билете начало в 18:30", "edit_ticket", time="18:30")
        button = self.button("Подтвердить")
        with self.db:
            self.db.execute("UPDATE tickets SET note='Иное место' WHERE id=?", (ident,))
        await self.click(button)
        self.assertEqual(self.start_of(self.agenda.calendar.find(ident)), "19:00")
        self.assertIn("измени", self.last("sendMessage")["text"])

    async def test_replacing_file_requires_confirmation_and_preserves_ticket_identity(self):
        ident = await self.ticket()
        await self.tell("Замени файл билета", "replace_file")
        payload = self.message("", self.user)
        payload["document"] = {"file_id": "new_pdf", "file_unique_id": "unique", "file_name": "theatre.pdf"}
        with patch("calendar_assistant.editor.read_attachment", AsyncMock(return_value="")):
            await self.app.process_update(Update.de_json({"update_id": 661, "message": payload}, self.app.bot))
        self.assertEqual(self.db.execute("SELECT file_id FROM tickets").fetchone()[0], "")
        await self.click(self.button("Подтвердить"))
        self.assertEqual(self.db.execute("SELECT id,file_id FROM tickets").fetchall(), [(ident, "new_pdf")])
        self.assertEqual(self.start_of(self.agenda.calendar.find(ident)), "19:00")

    async def test_voice_and_text_share_the_same_confirmation_and_restart(self):
        initial = self.insert()
        payload = self.message("", self.user)
        payload["voice"] = {"file_id": "voice_fixture", "file_unique_id": "voice_1", "duration": 3}
        self.ai.interpret.return_value = {"action": "edit_event", "target": "совещание"}
        with patch("calendar_assistant.conversation.transcribe", AsyncMock(return_value="Совещание на час позже")):
            await self.app.process_update(Update.de_json({"update_id": 561, "message": payload}, self.app.bot))
        self.assertEqual(self.ai.interpret.call_args.args[0], "Совещание на час позже")
        self.assertEqual(self.start_of(initial), "15:00")
        state = AssistantState(self.profile)
        self.addCleanup(state.close)
        self.assertEqual(state.dialog()["pending"]["action"], "edit_event")
        await self.tell("да", "confirm")
        self.assertEqual(self.start_of(initial), "16:00")

    async def test_model_outage_never_creates_fallback_event_or_false_confirmation(self):
        initial = self.insert()
        await self.tell("Удали совещание", "delete_event", target="Совещание")
        await self.tell("да, но сначала перенеси на завтра", "confirm")
        self.assertIsNotNone(self.agenda.calendar.find(initial.id))
        self.ai.interpret.side_effect = AIUnavailable("Попробуй ещё раз.")
        await self.send("Перенеси совещание на 12:00")
        self.assertIn("Попробуй", self.last("sendMessage")["text"])
        self.assertEqual(self.start_of(initial), "15:00")

    async def test_new_ticket_cannot_overwrite_last_event_when_model_confuses_topics(self):
        meeting = self.insert()
        await self.tell("Когда совещание?", "show_event", target="Совещание")
        self.ai.generate = AsyncMock(return_value={"title": "Балет"})
        await self.tell("У меня билеты на балет в пятницу в семь вечера", "edit_event", target="Совещание")
        self.assertEqual(self.db.execute("SELECT title FROM tickets").fetchone()[0], "Балет")
        self.assertEqual(self.start_of(meeting), "15:00")
        self.assertIn("До скольких", self.last("sendMessage")["text"])

    async def test_all_day_and_linked_deletion(self):
        await self.tell("Завтра отпуск на весь день", "add", title="Отпуск", all_day=True)
        await self.click(self.button("Подтвердить"))
        event, = self.agenda.calendar.get_events(*day_bounds(self.tomorrow, self.tz))
        self.assertTrue(event.all_day)
        await self.tell("Перенеси на послезавтра", "edit_event", day="послезавтра")
        await self.click(self.button("Подтвердить"))
        self.assertEqual(self.agenda.calendar.find(event.id).start, self.tomorrow + timedelta(days=1))
        ident = await self.ticket()
        await self.tell("Убери и билет, и событие", "delete_both")
        await self.click(self.button("Удалить"))
        self.assertIsNone(self.agenda.calendar.find(ident))
        self.assertFalse(self.db.execute("SELECT id FROM tickets").fetchone())
