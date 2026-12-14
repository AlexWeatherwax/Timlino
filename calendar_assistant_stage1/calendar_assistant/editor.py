"""Поиск, предварительный просмотр и подтверждение изменений в личном чате."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .agenda import reply
from .changes import Changed, conflict_keys, event_data, overlapping, same_event, to_event
from .domain import CalendarEvent, day_bounds
from .edits import (day_of, edit_event, edit_ticket, event_ref, label, matches, save_ticket,
                    ticket_data, to_ticket)
from .google_calendar import TimeConflict
from .planning import Appointment, event_bounds
from .ticket_intake import extract, resolve
from .ticket_reader import read_attachment

TICKET_ACTIONS = {"edit_ticket", "delete_ticket", "delete_both", "book_ticket", "show_ticket",
                  "open_file", "read_ticket", "replace_file", "fill_ticket"}


class Editor:
    def __init__(self, message, agenda, wallet):
        self.message = message
        self.agenda = agenda
        self.calendar = agenda.calendar
        self.wallet = wallet
        self.state = agenda.state
        self.tz = agenda.settings.timezone
        self.today = message.date.astimezone(self.tz).date()
        self.calendar_id = agenda.settings.calendar_id

    async def say(self, text, ref=None, buttons=None):
        sent = await reply(self.message, text, buttons)
        if ref:
            self.state.bind(ref, sent)
        return text

    def event(self, data):
        return to_event(data, self.calendar_id) if data else None

    async def candidates(self, intent, focus, direct):
        ticket = intent["action"] in TICKET_ACTIONS
        target = intent.get("target", "")
        source = intent.get("source_day")
        clock = intent.get("source_time")
        kind = focus.get("kind")
        if kind == "tickets" and ticket and intent.get("option"):
            index = intent["option"] - 1
            if 0 <= index < len(focus["items"]):
                return [{"kind": "ticket", "id": focus["items"][index]}]
        if kind == "ticket" and not ticket and not target and not source and not clock:
            card = self.wallet.get(focus["id"])
            if not card or not card.saved:
                return []
            return [{**focus, "kind": "event"}]
        if kind in {"ticket", "event", "draft"}:
            compatible = ticket == (kind == "ticket")
            same_target = not target or matches(target, focus.get("title", ""))
            same_day = not source or source == focus.get("day")
            if compatible and (direct or (same_target and same_day and not clock and (not target or kind == "draft"))):
                return [focus]
        if not source and kind == "day" and not target and not ticket:
            source = focus["day"]
        if ticket:
            rows = self.state.db.execute("SELECT id FROM tickets WHERE user_id=? ORDER BY message_id DESC",
                                         (self.wallet.uid,)).fetchall()
            options = []
            for ident, in rows:
                item = self.wallet.get(ident)
                if not matches(target, item.title + " " + item.place):
                    continue
                if source and (not item.start or item.start.date().isoformat() != source):
                    continue
                if clock and (not item.start or item.start.strftime("%H:%M") != clock):
                    continue
                stamp = item.start.strftime("%d.%m.%Y %H:%M · ") if item.start else ""
                options.append({**item.ref(), "label": stamp + item.title})
            return options

        if source:
            bounds = day_bounds(date.fromisoformat(source), self.tz)
        else:
            bounds = (day_bounds(self.today - timedelta(days=30), self.tz)[0],
                      day_bounds(self.today + timedelta(days=366), self.tz)[1])
        events = await asyncio.to_thread(self.calendar.get_events, *bounds)
        events.sort(key=lambda e: event_bounds(e, self.tz)[0])
        options = []
        for event in events:
            if not matches(target, event.title + " " + (event.location or "")):
                continue
            if clock and (event.all_day or event.start.astimezone(self.tz).strftime("%H:%M") != clock):
                continue
            options.append({**event_ref(event, self.tz), "label": label(event, self.tz).replace("\n", " · ")})
        return options

    async def request(self, intent, text, focus=None, direct=False):
        focus = focus or {}
        action = intent["action"]
        pending = self.state.dialog().get("pending", {})
        if action in ("edit_event", "edit_ticket") and pending.get("type") == "edit":
            ref = pending["ref"]
            if (not direct or ref["id"] == focus.get("id")) and (
                    not intent.get("target") or matches(intent["target"], ref.get("title", ""))) and (
                    not intent.get("source_day") or intent["source_day"] == ref.get("day")) and (
                    (action == "edit_ticket") == (ref["kind"] == "ticket")):
                if pending.get("after") or pending.get("ticket_after"):
                    return await self.revise(pending, intent)
        options = await self.candidates(intent, focus, direct)
        if not options:
            self.state.clear_pending()
            if action in TICKET_ACTIONS:
                return await self.say("Не нашёл такой билет. Уточни название или открой /tickets.")
            return await self.say("Не нашёл подходящую запись. Уточни название или дату.")
        if len(options) == 1:
            return await self.selected(intent, options[0], text)
        key = uuid4().hex[:16]
        self.state.pending({"type": "select", "token": key, "options": options[:10], "intent": intent, "text": text})
        buttons = [[InlineKeyboardButton(f"{i}. {item['label'][:58]}", callback_data=f"pick:{key}:{i}")]
                   for i, item in enumerate(options[:10], 1)]
        question = "Какой именно билет?" if action in TICKET_ACTIONS else "Какую запись ты имеешь в виду?"
        if len(options) > 10:
            question += " Показываю первые десять. Можно уточнить дату."
        return await self.say(question, buttons=InlineKeyboardMarkup(buttons))

    async def choose(self, pending, number):
        if pending.get("type") != "select" or not 1 <= number <= len(pending["options"]):
            return await self.say("Выбери один из вариантов в сообщении со списком.")
        return await self.selected(pending["intent"], pending["options"][number - 1], pending["text"])

    async def selected(self, intent, ref, text):
        action = intent["action"]
        ident = ref["id"]
        if ref["kind"] == "draft":
            draft = self.state.get_draft(ident)
            if draft is None:
                saved = await asyncio.to_thread(self.calendar.find, ident)
                if saved is None:
                    raise Changed()
                return await self.selected(intent, event_ref(saved, self.tz), text)
            if action == "delete_event":
                return await self.agenda.finish_draft(self.message, draft, False)
            revised = edit_event(draft, intent, self.tz)
            if revised.all_day:
                return await self.new_all_day(revised)
            request = Appointment(revised.title, day_of(revised, self.tz),
                                  revised.end.astimezone(UTC) - revised.start.astimezone(UTC), revised.start)
            return await self.offer(request, revised.location)
        if ref["kind"] == "ticket":
            ticket = self.wallet.get(ident)
            if not ticket:
                raise Changed()
            if action == "show_ticket":
                return await self.wallet.card(self.message, ticket)
            if action == "read_ticket" and ticket.kind != "text":
                return await self.wallet.reread(self.message, ticket)
            if action in ("read_ticket", "open_file"):
                return await self.wallet.open_file(self.message, ticket)
            if action == "replace_file":
                if self.message.document or self.message.photo:
                    return await self.replacement(ticket)
                self.state.pending({"type": "replace", "id": ident})
                return await self.say(f"Пришли новый PDF или фото для билета «{ticket.title}».", ticket.ref())
            if action == "book_ticket":
                if ticket.saved:
                    return await self.wallet.card(self.message, ticket)
                if not ticket.end:
                    return await self.wallet.ask_details(self.message, ticket)
                return await self.propose("book_ticket", ticket.ref(), None, None, ticket, ticket)
            if action == "delete_ticket":
                return await self.propose(action, ticket.ref(), None, None, ticket, None)
            if action == "fill_ticket" and not ticket.end and not ticket.saved:
                return await self.wallet.fill(self.message, ticket, text)
            if action == "edit_ticket" and not ticket.end and not ticket.saved and any(
                    k in intent for k in ("day", "time", "end_time", "duration_minutes")):
                return await self.wallet.fill(self.message, ticket, text)
            previous = await asyncio.to_thread(self.calendar.find, ident) if ticket.saved else None
            if ticket.saved and not previous:
                raise Changed()
            return await self.prepare("delete_both" if action == "delete_both" else "edit_ticket",
                                      ticket.ref(), previous, ticket, intent)
        day = date.fromisoformat(ref["day"]) if ref.get("day") else None
        previous = await asyncio.to_thread(self.calendar.find, ident, day)
        if not previous:
            raise Changed()
        ref = event_ref(previous, self.tz)
        if action == "show_event":
            self.state.clear_pending()
            return await self.say(label(previous, self.tz), ref)
        linked = self.wallet.get(ident)
        return await self.prepare(action, ref, previous, linked if linked and linked.saved else None, intent)

    async def offer(self, request, location):
        now = datetime.now(self.tz)
        if request.day < now.date() or (request.start and request.start.astimezone(UTC) <= now.astimezone(UTC)):
            raise ValueError("Это время уже прошло. На какой день и час поставить дело?")
        start, end = day_bounds(request.day, self.tz)
        if request.start:
            end = max(end.astimezone(UTC), request.start.astimezone(UTC) + request.duration)
        events = await asyncio.to_thread(self.calendar.get_events, start, end)
        return await self.agenda.offer(self.message, request, events, now, location)

    async def new_all_day(self, event):
        return await self.propose("add", event_ref(event, self.tz), None, event, None, None)

    async def prepare(self, action, ref, previous, ticket, fields):
        if action == "delete_event":
            kept = replace(ticket, saved=False) if ticket else None
            return await self.propose(action, ref, previous, None, ticket, kept)
        if action == "delete_both":
            return await self.propose(action, ref, previous, None, ticket, None)
        return await self.revise({"action": action, "ref": ref, "before": event_data(previous) if previous else None,
                                  "ticket_before": ticket_data(ticket)}, fields)

    async def revise(self, pending, fields):
        previous = self.event(pending["before"])
        ticket = to_ticket(pending["ticket_before"])
        base = self.event(pending.get("after")) or previous
        old_card = to_ticket(pending.get("ticket_after")) or ticket
        ref = pending["ref"]
        desired, card = base, old_card
        if ref["kind"] == "ticket":
            card = edit_ticket(old_card, fields, self.wallet.facts(old_card.id))
            if base:
                desired = replace(base, title=card.title if card.title != old_card.title else base.title,
                                  location=(card.place or None) if card.place != old_card.place else base.location)
                if (card.start, card.end) != (old_card.start, old_card.end):
                    desired = replace(desired, start=card.start, end=card.end, all_day=False)
        elif base:
            desired = edit_event(base, fields, self.tz)
            if old_card:
                if desired.all_day:
                    raise ValueError("У этого события есть билет. Уточни время начала и окончания.")
                card = replace(old_card, title=desired.title, place=desired.location or "",
                               start=desired.start.astimezone(old_card.start.tzinfo),
                               end=desired.end.astimezone(old_card.end.tzinfo),
                               note=fields.get("note", old_card.note))
        if same_event(previous, desired) and ticket_data(ticket) == ticket_data(card):
            self.state.clear_pending()
            return await self.say(f"Что именно поменять в «{ref['title']}»?", ref)
        action = pending["action"]
        if action in ("delete_event", "delete_both", "delete_ticket", "book_ticket"):
            action = "edit_ticket" if ref["kind"] == "ticket" else "edit_event"
        return await self.propose(action, ref, previous, desired, ticket, card)

    async def replacement(self, ticket):
        file = self.message.document or self.message.photo[-1]
        kind = "document" if self.message.document else "photo"
        new = replace(ticket, file_id=file.file_id, kind=kind)
        text = await read_attachment(file)
        if text:
            facts = await extract(self.wallet.ai, text, {}, self.message.date.astimezone(self.tz),
                                  self.tz, ticket.title, from_document=True)
            start, end, _, _ = resolve(facts, self.tz)
            if start and end:
                new = replace(new, title=facts["title"], start=start, end=end)
        previous = await asyncio.to_thread(self.calendar.find, ticket.id) if ticket.saved else None
        if ticket.saved and not previous:
            raise Changed()
        desired = previous
        if previous and (ticket.start, ticket.end, ticket.title) != (new.start, new.end, new.title):
            desired = replace(previous, title=new.title, start=new.start, end=new.end, all_day=False)
        return await self.propose("replace_file", ticket.ref(), previous, desired, ticket, new)

    async def propose(self, action, ref, previous, desired, ticket, card):
        key = uuid4().hex[:16]
        pending = {"type": "edit", "token": key, "action": action, "ref": ref,
                   "before": event_data(previous) if previous else None,
                   "after": event_data(desired) if desired else None,
                   "ticket_before": ticket_data(ticket), "ticket_after": ticket_data(card)}
        if action == "delete_ticket":
            text = f"Убрать «{ticket.title}» из твоих билетов?"
            if ticket.saved:
                text += " Событие останется в расписании."
        elif action == "delete_both":
            text = "Убрать билет и связанную запись из расписания?" if previous else "Убрать билет?"
            text += "\n\n" + ticket.label()
        elif action == "delete_event":
            text = "Удалить из расписания?\n\n" + label(previous, self.tz)
            if ticket:
                text += "\n\nБилет останется в /tickets."
        elif action == "book_ticket":
            text = "Добавить в расписание?\n\n" + ticket.label()
            desired = CalendarEvent(ticket.id, self.calendar_id, ticket.title, ticket.start, ticket.end, False, ticket.place)
        elif action == "add":
            text = "Добавить в расписание?\n\n" + label(desired, self.tz)
        else:
            linked = previous and ticket and not same_event(previous, desired)
            if ticket:
                text = "Обновить билет и событие в расписании?" if linked else "Обновить карточку билета?"
                if action == "replace_file":
                    text = "Заменить файл билета?" + (" Обновлю и событие в расписании." if linked else "")
                if ticket.label() == card.label():
                    text += "\n\nСохраняю текущие данные\n" + ticket.label()
                else:
                    text += f"\n\nСейчас\n{ticket.label()}\n\nСтанет\n{card.label()}"
            else:
                text = f"Сейчас\n{label(previous, self.tz)}\n\nСтанет\n{label(desired, self.tz)}\n\nСохранить изменения?"
        if desired and (not previous or event_bounds(previous, self.tz) != event_bounds(desired, self.tz)):
            bounds = event_bounds(desired, self.tz)
            events = await asyncio.to_thread(self.calendar.get_events, *bounds)
            busy = overlapping(events, desired, self.tz)
            pending["conflicts"] = conflict_keys(busy, self.tz)
            if busy:
                text += "\n\nВ это время уже запланировано\n" + "\n".join(label(e, self.tz) for e in busy[:5])
                text += "\nСохранить с пересечением?"
        yes = "Удалить" if action.startswith("delete") else "Подтвердить"
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton(yes, callback_data=f"apply:{key}"),
            InlineKeyboardButton("Отмена", callback_data=f"skip:{key}"),
        ]])
        self.state.pending(pending)
        return await self.say(text, ref, buttons)

    async def confirm(self, pending):
        if pending["type"] == "draft":
            draft = self.state.get_draft(pending["id"])
            if not draft:
                raise Changed()
            return await self.agenda.finish_draft(self.message, draft, True)
        if pending["type"] in ("ticket_ready", "ticket_conflict"):
            ticket = self.wallet.get(pending["id"])
            force = pending["type"] == "ticket_conflict"
            if not ticket or ticket.calendar_button("tforce" if force else "tbook") != pending["version"]:
                raise Changed()
            return await self.wallet.book(self.message, ticket, self.calendar, self.message.get_bot().username, force)
        if pending["type"] != "edit":
            return await self.say("Сначала уточним детали. Какой вариант тебе подходит?")
        action = pending["action"]
        previous, desired = self.event(pending["before"]), self.event(pending["after"])
        ticket, card = to_ticket(pending["ticket_before"]), to_ticket(pending["ticket_after"])
        if ticket and ticket_data(self.wallet.get(ticket.id)) != pending["ticket_before"]:
            raise Changed()
        if action == "book_ticket":
            return await self.wallet.book(self.message, ticket, self.calendar, self.message.get_bot().username,
                                          False, pending.get("conflicts", []))
        update_card = None
        if ticket:
            update_card = partial(save_ticket, wallet=self.wallet, previous=pending["ticket_before"],
                                  desired=pending["ticket_after"])
        try:
            if action == "add":
                await asyncio.to_thread(self.calendar.book, desired, accepted_conflicts=pending.get("conflicts", []))
            elif previous:
                kwargs = {}
                if self.agenda.settings.local_mode:
                    kwargs["related"] = update_card
                    update_card = None
                await asyncio.to_thread(self.calendar.change, previous, desired, pending.get("conflicts", []), **kwargs)
            if update_card:
                with self.state.db as db:
                    db.execute("BEGIN IMMEDIATE")
                    update_card(db)
        except TimeConflict:
            return await self.propose(action, pending["ref"], previous, desired, ticket, card)
        self.state.set_dialog({})
        if action.startswith("delete"):
            if action == "delete_event":
                text = f"Убрал «{previous.title}» из расписания."
                if card:
                    text += " Билет сохранён."
            elif action == "delete_both" and previous:
                text = "Убрал билет и событие из расписания."
            else:
                text = "Убрал билет из списка."
            return await self.say(text, card.ref() if card else None)
        if card:
            note = "Обновил билет и расписание." if previous and not same_event(previous, desired) else "Обновил билет."
            return await self.wallet.card(self.message, card, note)
        return await self.say("В твоём расписании\n" + label(desired, self.tz), event_ref(desired, self.tz))
