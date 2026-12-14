"""Утренний план и напоминания о ближайших событиях."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import TelegramError
from telegram.ext import Application

from .config import Settings
from .domain import day_bounds
from .errors import CalendarError
from .formatting import split_message
from .google_calendar import GoogleCalendarClient
from .local_calendar import LocalCalendar
from .planning import daily_plan
from .state import AssistantState
from .tasks import Tasks

LOGGER = logging.getLogger(__name__)


def due_today(now: datetime, at: time, grace_minutes: int) -> bool:
    scheduled = datetime.combine(now.date(), at, now.tzinfo)
    elapsed = now.astimezone(UTC) - scheduled.astimezone(UTC)
    return timedelta(0) <= elapsed < timedelta(minutes=grace_minutes)


class Reminders:
    def __init__(self, settings: Settings, calendar: GoogleCalendarClient | LocalCalendar, state: AssistantState):
        self.settings = settings
        self.calendar = calendar
        self.state = state
        self.task: asyncio.Task | None = None
        self.last_cleanup: date | None = None

    async def start(self, application: Application) -> None:
        self.task = asyncio.create_task(self.run(application.bot))

    async def stop(self, application: Application) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        self.state.close()

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                await self.tick(bot)
            except Exception as exc:
                # Ошибка одного опроса не должна выключить все будущие напоминания.
                LOGGER.error("Сбой проверки напоминаний (%s)", type(exc).__name__)
            await asyncio.sleep(30)

    async def send_once(self, bot: Bot, key: str, text: str, now: datetime,
                        buttons: InlineKeyboardMarkup | None = None):
        if self.state.was_sent(key):
            return
        # Один запрос на напоминание. Полный длинный план всегда доступен по /today.
        chunks = split_message(text)
        message = text if len(chunks) == 1 else chunks[0].rstrip() + "…\nПолное расписание — /today."
        try:
            sent = await bot.send_message(chat_id=self.settings.owner_telegram_id, text=message, reply_markup=buttons,
                                   parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramError as exc:
            LOGGER.warning("Telegram не подтвердил отправку (%s)", type(exc).__name__)
            return
        self.state.mark_sent(key, now)
        return sent

    async def tick(self, bot: Bot, now: datetime | None = None) -> None:
        tz = self.settings.timezone
        local = (now or datetime.now(tz)).astimezone(tz)
        day = local.date()
        if self.last_cleanup != day:
            self.state.prune(local)
            self.last_cleanup = day

        tasks = Tasks(self.state)
        tasks.materialize(day, local)
        evening_key = f"task-review:{day}"
        if (due_today(local, time(20), grace_minutes=60) and tasks.evening_enabled()
                and not self.state.was_sent(evening_key) and tasks.opened(through=day, limit=1)):
            await self.send_once(bot, evening_key, "Остались дела на сегодня или раньше. Разобрать список?",
                                 local, InlineKeyboardMarkup([[
                                     InlineKeyboardButton("Открыть список", callback_data="todo:list")
                                 ]]))
        morning_key = f"morning:{day}"
        morning = (self.settings.morning_time is not None
                   and due_today(local, self.settings.morning_time, grace_minutes=60)
                   and not self.state.was_sent(morning_key))
        lead = self.settings.reminder_minutes
        if not morning and not lead:
            return

        instant = local.astimezone(UTC)
        deadline = instant + timedelta(minutes=lead)
        # timeMax исключителен, Google игнорирует доли секунды.
        start, end = instant, deadline + timedelta(seconds=1)
        if morning:
            day_start, day_end = day_bounds(day, tz)
            start, end = day_start, max(end, day_end.astimezone(UTC))
        try:
            events = await asyncio.to_thread(self.calendar.get_events, start, end)
        except CalendarError as exc:
            LOGGER.warning("Ошибка календаря при проверке напоминаний (%s)", type(exc).__name__)
            return
        current = (now or datetime.now(tz)).astimezone(UTC)
        if morning:
            task_plan = tasks.plan(day, day)
            text = "Доброе утро! ☀️\n\n" + (
                task_plan + "\n\n" if task_plan else ""
            ) + daily_plan(events, day, local, self.settings)
            await self.send_once(bot, morning_key, text, local)
        if lead:
            for event in events:
                if event.all_day or not isinstance(event.start, datetime):
                    continue
                event_start = event.start.astimezone(UTC)
                if current < event_start <= deadline:
                    when = event.start.astimezone(tz)
                    key = f"event:{event.id}:{int(event_start.timestamp())}"
                    text = f"Напоминание на {when:%d.%m в %H:%M}\n{event.title}"
                    if event.location:
                        text += f"\nМесто: {event.location}"
                    ticket = self.state.db.execute("SELECT 1 FROM tickets WHERE id=? AND user_id=?",
                                                   (event.id, self.settings.owner_telegram_id)).fetchone()
                    buttons = InlineKeyboardMarkup([[
                        InlineKeyboardButton("Открыть билет", callback_data=f"tfile:{event.id}")
                    ]]) if ticket else None
                    sent = await self.send_once(bot, key, text, local, buttons)
                    if sent and isinstance(sent.message_id, int):
                        self.state.link({"kind": "ticket" if ticket else "event", "id": event.id,
                                         "day": when.date().isoformat(), "title": event.title}, sent)
