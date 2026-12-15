from dataclasses import replace
from unittest.mock import AsyncMock, patch

from telegram import Update

from calendar_assistant import deferred
from calendar_assistant.nutrition import Nutrition
from calendar_assistant.reminders import Reminders
from tests.test_conversation import BotHarness


class FoodAndTicketTests(BotHarness):
    def configuration(self, directory):
        return replace(super().configuration(directory), ai_model="local-test")

    def button(self, label):
        return next(b["callback_data"] for name, params in reversed(self.calls) if name == "sendMessage"
                    for row in params.get("reply_markup", {}).get("inline_keyboard", []) for b in row if b["text"] == label)

    async def upload(self):
        payload = self.message("", self.user)
        payload["document"] = {"file_id": "original", "file_unique_id": "sample", "file_name": "ticket.pdf"}
        await self.app.process_update(Update.de_json({"update_id": 750, "message": payload}, self.app.bot))

    async def test_real_chat_flow_ticket_starts_from_pdf_end_from_plain_reply_only_one_insert(self):
        await self.send("/start")
        svc = self.app.post_init.__self__
        event_day = self.tomorrow.strftime("%d.%m.%Y")
        extracted = f"Электронный билет\nГамлет\n{event_day} в 19:00\nДата покупки 01.01.2026 10:20"
        result = {"title": "Гамлет", "day": self.tomorrow.isoformat(), "start": "19:00", "end": "10:20",
                  "end_day": "", "origin": "", "destination": "", "flight": False, "multiple": False}
        with patch("calendar_assistant.tickets.read_attachment", AsyncMock(return_value=extracted)), \
                patch.object(svc.ai, "generate", AsyncMock(return_value=result)):
            await self.upload()
            self.assertIn("До скольких", self.last("sendMessage")["text"])
            self.assertEqual(svc.store.db.execute("SELECT COUNT(*) FROM local_events").fetchone()[0], 0)
            await self.send("до 21:30")
            self.assertIn("21:30", self.last("sendMessage")["text"])
            save = self.button("В моё расписание")
            await self.click(save)
            await self.click(save)
            self.assertEqual(svc.store.db.execute("SELECT COUNT(*) FROM local_events").fetchone()[0], 1)

    async def test_saved_event_reread_and_private_ownership(self):
        await self.send("/start")
        svc = self.app.post_init.__self__
        payload = self.message("", self.user)
        day = self.tomorrow.strftime("%d.%m.%Y")
        payload.update(document={"file_id": "original", "file_unique_id": "sample", "file_name": "ticket.pdf"},
                       caption=f"Записано вручную | {day} 16:00 | 18:00")
        await self.app.process_update(Update.de_json({"update_id": 751, "message": payload}, self.app.bot))
        await self.click(self.button("В моё расписание"))
        read = self.button("Прочитать файл")
        with patch("telegram.Bot.get_file", AsyncMock(return_value=object())) as download, \
                patch("calendar_assistant.tickets.read_telegram_file", AsyncMock(return_value=f"Гамлет {day} в 19:00")), \
                patch.object(svc.ai, "generate", AsyncMock(return_value={"title": "Гамлет","day": self.tomorrow.isoformat(), "start":"19:00"})):
            await self.click(read)
            self.assertIn("19:00", self.last("sendMessage")["text"])
            self.assertEqual(svc.store.db.execute("SELECT title FROM local_events").fetchone()[0], "Записано вручную")
            await self.click(read, {**self.user, "id": self.owner+1})
            self.assertEqual(download.await_count, 1)

    async def deferred_message(self, text):
        svc = self.app.post_init.__self__
        config = svc.profile(self.user["id"])[0]
        agenda = svc.session(config).agenda
        update = Update.de_json({"update_id": 770, "message": self.message(text, self.user)}, self.app.bot)
        command, _, arg = text.partition(" ")
        await deferred.respond(update, None, agenda, svc.store, svc.ai, command if text.startswith("/") else "", arg)

    async def deferred_click(self, data):
        svc = self.app.post_init.__self__
        update = Update.de_json({"update_id": 771, "message": self.message("", self.user)}, self.app.bot)
        await Nutrition(self.user["id"], svc.store.db, svc.ai).button(update.effective_message, *data.split(":"))

    async def test_diary_labels_meal_estimate_privacy_reminders_and_restart(self):
        await self.send("/start")
        svc = self.app.post_init.__self__
        await self.deferred_message("На завтрак был омлет 220 ккал, Б 14, Ж 12, У 14")
        await self.deferred_message("Я съела рис 150 г")
        estimate = self.button("Оценить КБЖУ")
        with patch.object(svc.ai, "estimate", AsyncMock(return_value={"kcal":195,"protein":4,"fat":0.4,"carbs":42})):
            await self.deferred_click(estimate)
        await self.deferred_message("/food")
        self.assertIn("415 ккал", self.last("sendMessage")["text"])
        self.assertIn("≈", self.last("sendMessage")["text"])
        await self.deferred_message("/mealtimes 12:45")
        cfg = svc.profile(self.owner)[0]
        worker = svc.session(cfg).reminders
        when = self.now.replace(hour=12,minute=45,second=0)
        for w in (worker, Reminders(cfg,worker.calendar,worker.state)):
            await deferred.routines(w, self.app.bot, when)
        self.assertEqual(sum(name=="sendMessage" and "Время поесть" in p["text"] for name,p in self.calls),1)
        self.user = {**self.user,"id":self.owner+2}
        self.chat = {"type":"private","id":self.owner+2}
        await self.deferred_message("/food")
        self.assertIn("пусто", self.last("sendMessage")["text"])
        await self.deferred_click(estimate)
        self.assertIn("нет", self.last("sendMessage")["text"])

    async def test_menu_shopping_chat_memory_and_calendar_confirm(self):
        await self.send("/start")
        svc = self.app.post_init.__self__
        meals = [{"kind":name,"dish":"Овощи","ingredients":[{"name":"Морковь","qty":100,"unit":"г"}]}
                 for name in ("Завтрак","Обед","Ужин")]
        with patch.object(svc.ai, "menu", AsyncMock(return_value={"meals":meals})):
            await self.deferred_message("/menu без мяса")
        await self.deferred_message("/shopping")
        self.assertIn("морковь — 300 г", self.last("sendMessage")["text"])
        with patch.object(svc.ai, "interpret", AsyncMock(side_effect=[
                {"action": "reply", "reply": "Привет, Лена!"},
                {"action": "add", "day": self.tomorrow.isoformat(), "time": "16:00", "title": "прогулка"}])):
            await self.send("Меня зовут Лена")
            await self.send("Завтра хочу прогуляться после работы")
        self.assertIn("Добавить", self.last("sendMessage")["text"])
        self.assertEqual(svc.store.db.execute("SELECT COUNT(*) FROM local_events").fetchone()[0],0)
        self.assertGreater(svc.store.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],0)
        await self.send("/forget")
        self.assertEqual(svc.store.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],0)
