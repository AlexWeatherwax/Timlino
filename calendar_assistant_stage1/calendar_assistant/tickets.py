"""Личные билеты Telegram. Файл остаётся в Telegram, в SQLite хранится его file_id."""

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import TelegramError

from .agenda import reply
from .changes import conflict_keys
from .config import Settings, parse_clock
from .domain import CalendarEvent, localize
from .errors import CalendarError
from .formatting import split_message
from .google_calendar import GoogleCalendarClient, TimeConflict
from .local_calendar import LocalCalendar
from .planning import conflicts, parse_appointment
from .state import AssistantState
from .ticket_intake import extract, resolve
from .ticket_reader import read_attachment, read_telegram_file

TICKET_GUIDE = (
    "Пришли фото или PDF билета. Можно и просто написать «У меня билеты на „Гамлета“ в пятницу в семь вечера». "
    "Посмотрю, что указано, и уточню недостающее. Перед записью в расписание ты увидишь название и время. "
    "Все твои билеты — в /tickets."
)
_STAMP = re.compile(
    r"(?:(\d{1,2}\.\d{1,2}\.\d{4}|\d{4}-\d{2}-\d{2})\s+)?(\d{1,2}:\d{2})(?:\s+(\S+))?"
)


def _stamp(value: str, tz, default_day: date | None = None) -> datetime:
    match = _STAMP.fullmatch(value.strip())
    if not match or (not default_day and not match[1]):
        raise ValueError("Для начала укажи дату и время, например «18.12.2026 19:00».")
    day = default_day
    if match[1]:
        try:
            day = (datetime.strptime(match[1], "%d.%m.%Y").date() if "." in match[1]
                   else date.fromisoformat(match[1]))
        except ValueError as exc:
            raise ValueError("Проверь календарную дату в билете.") from exc
    assert day is not None
    local = datetime.combine(day, parse_clock(match[2]))
    if match[3]:
        offset = re.fullmatch(r"([+-])(\d{2}):(\d{2})", match[3])
        if offset:
            hours, minutes = int(offset[2]), int(offset[3])
            if hours > 23 or minutes > 59:
                raise ValueError("Проверь смещение часового пояса.")
            shift = timedelta(hours=hours, minutes=minutes)
            tz = timezone(shift if offset[1] == "+" else -shift)
        else:
            try:
                tz = ZoneInfo(match[3])
            except (ValueError, ZoneInfoNotFoundError) as exc:
                raise ValueError("Укажи часовой пояс, например Europe/Moscow или +03:00.") from exc
    return localize(local, tz) if isinstance(tz, ZoneInfo) else local.replace(tzinfo=tz)


def ticket_details(text: str, reference: datetime, tz: ZoneInfo) -> tuple[str, datetime, datetime]:
    if "|" in text:
        fields = [part.strip() for part in text.split("|")]
        if len(fields) != 3 or not fields[0]:
            raise ValueError("Ожидаю три поля через | — название, начало и конец.")
        title, begin, finish = fields
        start = _stamp(begin, tz)
        end = _stamp(finish, start.tzinfo, start.date())
    elif re.search(r"\d{1,2}:\d{2}\s*(?:[-–—]|до)\s*\d{1,2}:\d{2}", text, re.I):
        appointment = parse_appointment(text, reference, tz)
        if appointment.start is None:
            raise ValueError("Укажи время по билету.")
        start = appointment.start
        end = (start.astimezone(UTC) + appointment.duration).astimezone(tz)
        title = appointment.title
    else:
        raise ValueError("Напиши, например, «Театр | 18.12.2026 19:00 | 21:30».")
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise ValueError("Окончание должно быть позже начала. Для ночного рейса укажи дату прилёта.")
    return title, start, end


def stamp_label(value: datetime) -> str:
    offset = value.strftime("%z")
    return f"{value:%d.%m.%Y %H:%M} (UTC{offset[:3]}:{offset[3:]})"


@dataclass(frozen=True)
class Ticket:
    id: str
    kind: str
    file_id: str
    title: str
    start: datetime | None
    end: datetime | None
    saved: bool
    place: str = ""
    note: str = ""

    def label(self) -> str:
        lines = [self.title]
        if self.start:
            lines.append("Начало — " + stamp_label(self.start))
        if self.end:
            lines.append("Конец — " + stamp_label(self.end))
        if self.place:
            lines.append("Место — " + self.place)
        if self.note:
            lines.append(self.note)
        return "\n".join(lines)

    def ref(self):
        return {"kind": "ticket", "id": self.id, "title": self.title,
                "day": self.start.date().isoformat() if self.start else ""}

    def calendar_button(self, action: str) -> str:
        # Кнопка подтверждает именно показанные название и время.
        revision = hashlib.sha256(self.label().encode()).hexdigest()[:12]
        return f"{action}:{self.id}:{revision}"


class Tickets:
    def __init__(self, settings: Settings, state: AssistantState, ai=None):
        self.settings = settings
        self.state = AssistantState(settings, state)
        self.ai = ai
        self.uid = settings.owner_telegram_id
        self.saved_column = "local_saved" if settings.local_mode else "saved"
        assert self.uid is not None

    def get(self, ticket_id: str, db=None) -> Ticket | None:
        connection = db if db is not None else self.state.db
        row = connection.execute(
            f"SELECT id,file_kind,file_id,title,starts,ends,{self.saved_column},place,note FROM tickets WHERE user_id=? AND id=?",
            (self.uid, ticket_id),
        ).fetchone()
        if row is None:
            return None
        return Ticket(*row[:4], datetime.fromisoformat(row[4]) if row[4] else None,
                      datetime.fromisoformat(row[5]) if row[5] else None, bool(row[6]), row[7] or "", row[8] or "")

    def facts(self, ident):
        row = self.state.db.execute("SELECT facts FROM ticket_intake WHERE user_id=? AND ticket_id=?",
                                    (self.uid, ident)).fetchone()
        return json.loads(row[0]) if row else {}

    def store_facts(self, ident, facts):
        first, last, _, question = resolve(facts, self.settings.timezone)
        with self.state.db as db:
            db.execute("INSERT OR REPLACE INTO ticket_intake VALUES (?,?,?,NULL)",
                       (ident, self.uid, json.dumps(facts, ensure_ascii=False)))
            db.execute("UPDATE tickets SET title=?, starts=?, ends=? WHERE user_id=? AND id=?",
                       (facts["title"], first.isoformat() if first else None, last.isoformat() if last else None,
                        self.uid, ident))
            db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", (self.uid, ident))
        return question

    async def receive(self, message: Message, text: str | None = None) -> None:
        if text is not None:
            kind, file = "text", None
            name = text.strip()[:120] or "Билет"
        elif message.document:
            kind, file = "document", message.document
            name = file.file_name or "Билет"
        else:
            kind, file = "photo", message.photo[-1]
            name = "Фото билета"
        caption = (text if text is not None else message.caption or "").strip()
        title = caption.split("|", 1)[0].strip() or name
        start = end = None
        if caption and ("|" in caption or not self.ai or not self.ai.model):
            try:
                title, start, end = ticket_details(caption, message.date, self.settings.timezone)
            except ValueError:
                pass
        with self.state.db as db:
            inserted = db.execute(
                "INSERT INTO tickets (id,user_id,message_id,file_kind,file_id,title,starts,ends) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,message_id) DO NOTHING",
                (uuid4().hex, self.uid, message.message_id, kind, file.file_id if file else "", title,
                 start.isoformat() if start else None, end.isoformat() if end else None),
            ).rowcount
            ticket_id, = db.execute("SELECT id FROM tickets WHERE user_id=? AND message_id=?",
                                    (self.uid, message.message_id)).fetchone()
        self.state.clear_pending()
        self.state.link(self.get(ticket_id).ref(), message)
        if not inserted or start:
            await self.card(message, self.get(ticket_id), "Билет сохранён.")
            return
        recognised = ""
        attempted_read = False
        if file and self.ai and self.ai.model:
            is_image = kind == "photo" or (getattr(file, "mime_type", "") or "").startswith("image/")
            if is_image or name.lower().endswith((".pdf", ".jpg", ".jpeg", ".heic", ".png")) or getattr(file, "mime_type", "") == "application/pdf":
                attempted_read = True
                recognised = await read_attachment(file)
        reference = message.date.astimezone(self.settings.timezone)
        # Подпись пользователя уточняет прочитанное с билета.
        facts = await extract(self.ai, recognised, {}, reference, self.settings.timezone, name,
                              from_document=True) if recognised else {}
        if caption or not facts:
            facts = await extract(self.ai, caption, facts, reference, self.settings.timezone, title or name)
        question = self.store_facts(ticket_id, facts)
        ticket = self.get(ticket_id)
        note = "Билет сохранён."
        if recognised:
            note = "Вот что удалось прочитать в билете."
        elif attempted_read:
            note = "Файл сохранён. Мне не удалось разобрать в нём текст, можно уточнить детали сообщением."
        await self.card(message, ticket, note)
        if question and (caption or recognised):
            await self.ask_details(message, ticket, question)

    async def card(self, message: Message, ticket: Ticket, note: str = "") -> None:
        rows = [] if ticket.kind == "text" else [[InlineKeyboardButton("Открыть файл", callback_data=f"tfile:{ticket.id}")]]
        if ticket.kind != "text" and self.ai and self.ai.model:
            rows.append([InlineKeyboardButton("Прочитать файл", callback_data=f"tread:{ticket.id}")])
        facts = self.facts(ticket.id)
        if ticket.start and not ticket.end and not ticket.saved and facts and not facts.get("flight"):
            rows.append([InlineKeyboardButton("Оставить 1 час", callback_data=ticket.calendar_button("thour")),
                         InlineKeyboardButton("Оставить 2 часа", callback_data=ticket.calendar_button("thours"))])
        if ticket.start and ticket.end and not ticket.saved:
            action = "В моё расписание" if self.settings.local_mode else "В Google Календарь"
            rows.append([InlineKeyboardButton(action, callback_data=ticket.calendar_button("tbook"))])
        elif ticket.saved and self.settings.local_mode:
            rows.append([InlineKeyboardButton("Скачать .ics", callback_data=f"lexport:{ticket.id}")])
        edit = "Изменить билет" if ticket.end else "Указать дату и время"
        rows.append([InlineKeyboardButton(edit, callback_data=f"tedit:{ticket.id}")])
        rows.append([InlineKeyboardButton("Убрать из моих билетов", callback_data=f"tremove:{ticket.id}")])
        saved = "Добавлен в расписание бота." if self.settings.local_mode else "Добавлен в Google Календарь."
        ready = bool(ticket.start and ticket.end and not ticket.saved)
        status = saved if ticket.saved else ("Добавить в расписание?" if ready else "")
        body = "\n\n".join(filter(None, (note, ticket.label(), status)))
        sent = await reply(message, body, InlineKeyboardMarkup(rows))
        self.state.clear_pending()
        if ready:
            self.state.pending({"type": "ticket_ready", "id": ticket.id,
                                "version": ticket.calendar_button("tbook")})
        self.state.bind(ticket.ref(), sent)

    async def listing(self, message: Message, page: int = 0) -> None:
        rows = self.state.db.execute(
            "SELECT id,title,starts FROM tickets WHERE user_id=? ORDER BY message_id DESC LIMIT 9 OFFSET ?",
            (self.uid, page * 8),
        ).fetchall()
        if not rows:
            self.state.clear_pending()
            self.state.bind({"kind": "tickets", "items": []})
            await message.reply_text("Здесь пока нет билетов. Пришли PDF или фото в этот чат."
                                     if not page else "Эта страница пуста. Открой /tickets.")
            return
        buttons = []
        for ident, title, starts in rows[:8]:
            day = datetime.fromisoformat(starts).strftime("%d.%m · ") if starts else ""
            buttons.append([InlineKeyboardButton(day + title[:48], callback_data=f"tcard:{ident}")])
        pages = []
        if page:
            pages.append(InlineKeyboardButton("Назад", callback_data=f"tpage:{page - 1}"))
        if len(rows) > 8:
            pages.append(InlineKeyboardButton("Дальше", callback_data=f"tpage:{page + 1}"))
        if pages:
            buttons.append(pages)
        sent = await message.reply_text("Мои билеты", reply_markup=InlineKeyboardMarkup(buttons))
        self.state.clear_pending()
        self.state.bind({"kind": "tickets", "items": [row[0] for row in rows[:8]]}, sent)

    async def open_file(self, message: Message, ticket: Ticket) -> None:
        if ticket.kind == "text":
            await self.card(message, ticket)
            return
        caption = split_message(ticket.label(), max_length=950)[0].rstrip()
        try:
            if ticket.kind == "photo":
                sent = await message.reply_photo(ticket.file_id, caption=caption)
            else:
                sent = await message.reply_document(ticket.file_id, caption=caption)
            self.state.clear_pending()
            self.state.bind(ticket.ref(), sent)
        except TelegramError:
            await message.reply_text("Telegram не смог открыть файл. Попробуй ещё раз или пришли билет заново.")

    async def reread(self, message: Message, ticket: Ticket, *, reference=None):
        try:
            file = await message.get_bot().get_file(ticket.file_id)
            text = await read_telegram_file(file)
        except TelegramError:
            text = ""
        if not text:
            await reply(message, "Я не смогла прочесть текст на этом файле. Можешь прислать более чёткий снимок "
                        "или написать, куда и когда идёшь. Файл остаётся в /tickets.")
            return False
        when = (reference or message.date).astimezone(self.settings.timezone)
        facts = await extract(self.ai, text, {}, when, self.settings.timezone, "Билет", from_document=True)
        first, last, _, question = resolve(facts, self.settings.timezone)
        lines = ["Из файла удалось прочитать:", facts["title"]]
        if first:
            lines.append("Начало — " + stamp_label(first))
        if last:
            lines.append("Конец — " + stamp_label(last))
        if ticket.saved:
            if question:
                lines.append("Время окончания в файле не подтверждено." if first and not last else
                             "Часть данных из файла требует уточнения.")
            lines.append("В расписании уже есть твоя запись. Это результат отдельной проверки файла.")
            sent = await reply(message, "\n".join(lines))
            self.state.clear_pending()
            self.state.bind(ticket.ref(), sent)
        else:
            self.store_facts(ticket.id, facts)
            await self.card(message, self.get(ticket.id), "Перечитала оригинал.")
            if question:
                await self.ask_details(message, self.get(ticket.id), question)
        return True

    async def set_duration(self, message, ticket, hours):
        facts = self.facts(ticket.id)
        if not facts or facts.get("flight") or not ticket.start or ticket.end or ticket.saved:
            await self.card(message, ticket)
            return
        facts["duration"] = hours * 60
        self.store_facts(ticket.id, facts)
        await self.card(message, self.get(ticket.id), f"Оставим на событие {hours} ч. Так подходит?")

    async def ask_details(self, message: Message, ticket: Ticket, question: str = "") -> None:
        self.state.clear_pending()
        if ticket.saved or (ticket.end and not question):
            prompt = await reply(message, f"Что поменялось в билете «{ticket.title}»? Можно указать новое время, место или название.")
            self.state.bind(ticket.ref(), prompt)
            return
        facts = self.facts(ticket.id)
        if not question and facts:
            question = resolve(facts, self.settings.timezone)[3]
        prompt = await message.reply_text(question or "Что поправим в билете? Напиши обычными словами.",
                                          reply_markup=ForceReply())
        self.state.bind(ticket.ref(), prompt)
        self.state.pending({"type": "fill", "id": ticket.id, "question": prompt.text})
        with self.state.db as db:
            db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
            db.execute("INSERT INTO ticket_prompts VALUES (?,?,?)", (self.uid, prompt.message_id, ticket.id))
            db.execute("UPDATE ticket_intake SET asked_at=? WHERE user_id=? AND ticket_id=?",
                       (int(time.time()), self.uid, ticket.id))

    async def fill(self, message: Message, ticket: Ticket, text: str):
        if ticket.saved:
            await self.ask_details(message, ticket)
            return
        try:
            if "|" not in text:
                raise ValueError
            title, start, end = ticket_details(text, message.date, self.settings.timezone)
        except ValueError:
            prior = self.facts(ticket.id)
            if not prior and ticket.start and ticket.end:
                prior = {"title": ticket.title, "day": ticket.start.date().isoformat(),
                         "start": ticket.start.strftime("%H:%M"), "end_day": ticket.end.date().isoformat(),
                         "end": ticket.end.strftime("%H:%M"), "origin_zone": ticket.start.strftime("%z")[:3] + ":" + ticket.start.strftime("%z")[3:],
                         "destination_zone": ticket.end.strftime("%z")[:3] + ":" + ticket.end.strftime("%z")[3:]}
            updated = await extract(self.ai, text, prior, message.date.astimezone(self.settings.timezone),
                                    self.settings.timezone, ticket.title)
            question = self.store_facts(ticket.id, updated)
            fresh = self.get(ticket.id)
            if question:
                await self.ask_details(message, fresh, question)
            else:
                await self.card(message, fresh, "Вот что получается по билету.")
            return True
        with self.state.db as db:
            db.execute("UPDATE tickets SET title=?, starts=?, ends=? WHERE user_id=? AND id=?",
                       (title, start.isoformat(), end.isoformat(), self.uid, ticket.id))
            db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
            db.execute("DELETE FROM ticket_intake WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
        await self.card(message, self.get(ticket.id))
        return True

    async def book(self, message: Message, ticket: Ticket, calendar: GoogleCalendarClient | LocalCalendar,
                   username: str, allow_conflicts: bool, accepted_conflicts=()) -> None:
        if ticket.saved:
            await message.reply_text("Этот билет уже добавлен в календарь.")
            return
        if not ticket.start or not ticket.end:
            await self.ask_details(message, ticket)
            return
        event = CalendarEvent(ticket.id, self.settings.calendar_id, ticket.title, ticket.start, ticket.end, False, ticket.place or None)
        link = f"https://t.me/{username}?start=ticket_{ticket.id}"
        if allow_conflicts:
            pending = self.state.dialog().get("pending", {})
            if pending.get("type") == "ticket_conflict" and pending["id"] == ticket.id:
                accepted_conflicts = pending["conflicts"]
        try:
            saved = await asyncio.to_thread(calendar.book, event, accepted_conflicts=accepted_conflicts,
                                            description=f"Мой билет в Telegram\n{link}")
        except TimeConflict as exc:
            busy = conflicts(exc.day_events, ticket.start, ticket.end, self.settings.timezone)
            self.state.pending({"type": "ticket_conflict", "id": ticket.id,
                                "version": ticket.calendar_button("tforce"),
                                "conflicts": conflict_keys(busy, self.settings.timezone)})
            names = ", ".join(item.title for item in busy)
            text = f"{ticket.label()}\n\nВ это время уже запланировано — {names}.\nДобавить на время по билету?"
            sent = await reply(message, text, InlineKeyboardMarkup([[
                InlineKeyboardButton("Добавить на это время", callback_data=ticket.calendar_button("tforce")),
            ]]))
            self.state.bind(ticket.ref(), sent)
            return
        except CalendarError as exc:
            await message.reply_text(str(exc))
            return
        with self.state.db as db:
            db.execute(f"UPDATE tickets SET {self.saved_column}=1 WHERE user_id=? AND id=?", (self.uid, ticket.id))
            db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
        notice = ""
        if isinstance(saved.start, datetime) and isinstance(saved.end, datetime) and (
            saved.start != ticket.start or saved.end != ticket.end or saved.title != ticket.title
        ):
            notice = (f"Текущая запись в календаре — {saved.title}\n"
                      f"{stamp_label(saved.start)} — {stamp_label(saved.end)}")
        await self.card(message, self.get(ticket.id), notice)

    async def remove(self, message: Message, ticket: Ticket, confirmed: bool) -> None:
        if not confirmed:
            await message.reply_text("Убрать файл из /tickets? Событием в расписании можно управлять отдельно.",
                                     reply_markup=InlineKeyboardMarkup([[
                                         InlineKeyboardButton("Убрать билет", callback_data=f"tdrop:{ticket.id}")
                                     ]]))
            return
        with self.state.db as db:
            db.execute("DELETE FROM ticket_prompts WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
            db.execute("DELETE FROM ticket_intake WHERE user_id=? AND ticket_id=?", (self.uid, ticket.id))
            db.execute("DELETE FROM tickets WHERE user_id=? AND id=?", (self.uid, ticket.id))
        self.state.clear_pending()
        self.state.set_dialog({})
        await message.reply_text("Билет убран из списка.")
