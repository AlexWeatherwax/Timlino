"""Расписание и обычные дела в личном календаре выбранного пользователя."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from .config import Settings
from .domain import CalendarEvent, day_bounds
from .errors import CalendarError
from .formatting import format_schedule, split_message
from .google_calendar import GoogleCalendarClient, TimeConflict
from .local_calendar import LocalCalendar
from .planning import (
    Appointment, choose_slot, conflicts, daily_plan, interval_label, parse_appointment, parse_day,
)
from .state import AssistantState

LOGGER = logging.getLogger(__name__)
_PLAN_QUERY = re.compile(
    r"(?:(?:покажи|пришли|составь)\s+(?:мне\s+)?)?"
    r"(?:план|расписание|что у меня|что запланировано|какие(?: у меня)? планы)"
    r"(?:\s+(.+?))?[?!.]*", re.I,
)


async def reply(message: Message, text: str, buttons: InlineKeyboardMarkup | None = None) -> Message:
    chunks = split_message(text)
    for index, chunk in enumerate(chunks):
        sent = await message.reply_text(
            chunk, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=buttons if index == len(chunks) - 1 else None,
        )
    return sent


class CalendarHandlers:
    def __init__(self, settings: Settings, calendar: GoogleCalendarClient | LocalCalendar,
                 state: AssistantState | None = None):
        self.settings = settings
        self.calendar = calendar
        self.state = state or AssistantState(settings)

    async def authorized(self, update: Update) -> bool:
        """Личное расписание отправляется только владельцу и только в личный чат."""
        if update.effective_chat is None or update.effective_chat.type != ChatType.PRIVATE:
            return False
        if update.effective_user is None or update.effective_message is None:
            return False
        if update.effective_user.id != self.settings.owner_telegram_id:
            await update.effective_message.reply_text("Доступ ограничен. Открой свой личный чат с ботом.")
            return False
        return True

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.authorized(update):
            return
        assert update.effective_message is not None
        schedule = self.settings
        morning = schedule.morning_time.strftime("%H:%M") if schedule.morning_time else "выключен"
        lead = f"за {schedule.reminder_minutes} мин." if schedule.reminder_minutes else "выключены"
        source = ("Расписание хранится в боте. /import и /export — обмен файлами .ics с Google.\n"
                  "/events — сохранённые дела\n" if schedule.local_mode else "Подключён Google Календарь.\n")
        await reply(update.effective_message,
                    "Расскажи о планах текстом или голосом. Например, «Завтра в три созвон с Дашей», "
                    "а потом «Давай на час позже». Можно ответить прямо на сообщение с нужной записью.\n\n"
                    "Пришли фото или PDF билета. Если что-то изменится, напиши «Вылет теперь в 11:40» "
                    "или «В билете на балет исправь ряд на пятый». Перед изменением покажу детали.\n\n"
                    "/today и /tomorrow — расписание и свободное время\n/plan в пятницу — план на день\n"
                    "/add — добавить дело\n/ticket — как добавить билет\n/tickets — мои билеты\n"
                    f"{source}/connect и /disconnect — подключение календаря\n"
                    "/timezone — часовой пояс\n/stop — приостановить напоминания\n"
                    "/start — возобновить их\n/forget — забыть контекст диалога\n/task — добавить дело без времени · /tasks — список\n/taskweekly — еженедельные дела\n/taskreview — вечерний разбор\n\n"
                    f"Утренний план — {morning}\nНапоминания — {lead}\nЧасовой пояс — {schedule.timezone.key}")

    async def today(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        target = datetime.now(self.settings.timezone).date()
        await self.show_day(update, target)

    async def tomorrow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        target = datetime.now(self.settings.timezone).date() + timedelta(days=1)
        await self.show_day(update, target)

    async def show_day(self, update: Update, target: date) -> None:
        if not await self.authorized(update):
            return
        assert update.effective_message is not None
        await self.send_day(update.effective_message, target)

    async def send_day(self, message: Message, target: date) -> str | None:
        start, end = day_bounds(target, self.settings.timezone)
        try:
            # Google SDK синхронный: выносим HTTP и обновление токенов из event loop.
            # За создание отдельного transport и lock отвечает сам адаптер.
            events = await asyncio.to_thread(self.calendar.get_events, start, end)
        except CalendarError as exc:
            LOGGER.warning("Запрос календаря не выполнен: %s", type(exc).__name__)
            await reply(message, str(exc))
            return

        plan = daily_plan(events, target, datetime.now(self.settings.timezone), self.settings)
        from .tasks import Tasks

        task_plan = Tasks(self.state).plan(target, datetime.now(self.settings.timezone).date())
        sent = await reply(message, task_plan + "\n\n" + plan if task_plan else plan)
        self.state.clear_pending()
        ref = {"kind": "day", "day": target.isoformat()}
        if len(events) == 1 and not task_plan:
            ref.update(kind="event", id=events[0].id, title=events[0].title)
        self.state.bind(ref, sent)
        return plan

    async def entry(self, update: Update, context: ContextTypes.DEFAULT_TYPE, text_override: str | None = None):
        if not await self.authorized(update):
            return
        message = update.effective_message
        assert message is not None
        text = (message.text if text_override is None else text_override) or ""
        text = text.strip()
        command = ""
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            command = parts[0].split("@")[0].lower()
            text = parts[1] if len(parts) == 2 else ""
        tz = self.settings.timezone
        now = datetime.now(tz)
        # Относительные даты отсчитываются от отправки, в том числе после простоя бота.
        reference = message.date.astimezone(tz)
        day_query = _PLAN_QUERY.fullmatch(text)
        try:
            if command == "/plan" or (not command and day_query):
                day_text = text if command == "/plan" else day_query[1]
                target = reference.date()
                if day_text and day_text.lower() != "на день":
                    target = parse_day(day_text, target)
                return await self.send_day(message, target)
            if not command and text.lower() in ("сегодня", "завтра", "послезавтра"):
                return await self.send_day(message, parse_day(text, reference.date()))
            request = parse_appointment(text, reference, tz)
            if request.day < now.date() or (request.start and request.start.astimezone(UTC) <= now.astimezone(UTC)):
                raise ValueError("Это время уже прошло. Выбери другое время или дату.")
            start, end = day_bounds(request.day, tz)
            if request.start:
                end = max(end.astimezone(UTC), request.start.astimezone(UTC) + request.duration)
            events = await asyncio.to_thread(self.calendar.get_events, start, end)
        except (ValueError, CalendarError) as exc:
            await reply(message, str(exc))
            return str(exc)
        return await self.offer(message, request, events, datetime.now(tz))

    async def offer(self, message: Message, request: Appointment, events: list[CalendarEvent],
                    now: datetime, location: str | None = None) -> str | None:
        tz = self.settings.timezone
        lines = [format_schedule(events, request.day, tz), ""]
        if request.start:
            end = request.start.astimezone(UTC) + request.duration
            busy = conflicts(events, request.start, end, tz)
            if busy:
                titles = ", ".join(f"«{event.title}»" for event in busy)
                lines.append(f"Время {interval_label(request.start, end, tz)} уже занято — {titles}.")
        chosen = choose_slot(request, events, now, self.settings)
        if chosen is None:
            minutes = int(request.duration.total_seconds() // 60)
            lines.append(f"На этот день свободного окна на {minutes} мин. нет в пределах "
                         f"{self.settings.planning_start:%H:%M}–{self.settings.planning_end:%H:%M}. "
                         "Укажи другую дату или время.")
            await reply(message, "\n".join(lines))
            return
        end = chosen + request.duration
        draft = CalendarEvent(uuid4().hex, self.settings.calendar_id, request.title,
                              chosen.astimezone(tz), end.astimezone(tz), False, location)
        self.state.pending({"type": "draft", "id": draft.id})
        self.state.save_draft(draft)
        if location:
            lines.append(f"Место — {location}")
        destination = "расписание бота" if self.settings.local_mode else "Google Календарь"
        lines.append(f"Предлагаю {request.day:%d.%m} в {interval_label(chosen, end, tz)} — {request.title}.\n"
                     f"Добавить в {destination}?")
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("Добавить", callback_data=f"save:{draft.id}"),
            InlineKeyboardButton("Отмена", callback_data=f"cancel:{draft.id}"),
        ]])
        preview = "\n".join(lines)
        sent = await reply(message, preview, buttons)
        self.state.bind({"kind": "draft", "id": draft.id, "title": draft.title, "day": request.day.isoformat()}, sent)
        return preview

    async def decision(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or not await self.authorized(update):
            return
        message = update.effective_message
        assert message is not None and isinstance(query.data, str)
        action, event_id = query.data.split(":", 1)
        draft = self.state.get_draft(event_id)
        if draft is None:
            await query.answer("Этот вариант уже закрыт. Посмотреть план можно командой /plan.")
            return
        await query.answer()
        await self.finish_draft(message, draft, action == "save", query)

    async def finish_draft(self, message, draft, accept, query=None):
        event_id = draft.id
        async def answer(text, **kwargs):
            if query:
                return await query.edit_message_text(text, **kwargs)
            return await message.reply_text(text, **kwargs)

        def close():
            data = self.state.dialog()
            if data.get("pending", {}).get("id") == event_id:
                data.pop("pending")
            if data.get("focus", {}).get("id") == event_id:
                data.pop("focus")
            self.state.set_dialog(data)
            self.state.remove_draft(event_id)

        if not accept:
            close()
            await answer("Предложение отменено.")
            return
        assert isinstance(draft.start, datetime) and isinstance(draft.end, datetime)
        now = datetime.now(self.settings.timezone)
        if draft.start.astimezone(UTC) <= now.astimezone(UTC):
            close()
            await answer("Предложенное время уже прошло. Пришли дело с новым временем.")
            return
        try:
            saved = await asyncio.to_thread(self.calendar.book, draft)
        except TimeConflict as exc:
            request = Appointment(
                draft.title, draft.start.date(), draft.end.astimezone(UTC) - draft.start.astimezone(UTC),
                draft.start,
            )
            await self.offer(message, request, exc.day_events, now, draft.location)
            close()
            await answer("Это время заняли. Ниже — обновлённое расписание.")
            return
        except CalendarError as exc:
            await reply(message, f"{exc}\nМожно повторно нажать «Добавить» после устранения ошибки.")
            return
        close()
        tz = self.settings.timezone
        if isinstance(saved.start, datetime) and isinstance(saved.end, datetime):
            when = f"{saved.start.astimezone(tz):%d.%m.%Y}, {interval_label(saved.start, saved.end, tz)}"
        else:
            when = f"{saved.start:%d.%m.%Y}, весь день"
        source = "В твоём расписании" if self.settings.local_mode else "В Google Календаре"
        confirmation = split_message(f"{source} — {when}\n{saved.title}")
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("Скачать .ics", callback_data=f"lexport:{saved.id}"),
            InlineKeyboardButton("Удалить", callback_data=f"lremove:{saved.id}"),
        ]]) if self.settings.local_mode else None
        sent = await answer(
            confirmation[0], parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=buttons,
        )
        self.state.bind({"kind": "event", "id": saved.id, "title": saved.title,
                         "day": saved.start.astimezone(tz).date().isoformat()}, sent if isinstance(sent, Message) else message)
        for chunk in confirmation[1:]:
            await reply(message, chunk)
