"""Текст и голосовые в личном чате приходят в один диалог о планах и билетах."""

import re
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from telegram.error import TelegramError

from .agenda import reply
from .changes import Changed
from .config import parse_clock
from .domain import CalendarEvent, localize
from .editor import Editor
from .intent import NEW_TICKET, YES, checked
from .planning import Appointment, parse_appointment
from .voice import transcribe


async def typing(message):
    try:
        await message.get_bot().send_chat_action(chat_id=message.chat_id, action="typing")
    except TelegramError:
        pass


def model_context(state, focus, pending):
    context = {}
    if focus:
        context["запись"] = {key: focus[key] for key in ("kind", "title", "day") if focus.get(key)}
    if pending:
        context["ожидание"] = pending["type"]
        if pending.get("question"):
            context["вопрос"] = pending["question"]
        if pending.get("options"):
            context["выбор"] = [option["label"][:90] for option in pending["options"]]
        if pending.get("action"):
            context["предложение"] = pending["action"]
        if pending.get("type") == "new":
            context["начатое дело"] = pending["fields"]
    if not focus or pending.get("type") == "new":
        rows = state.db.execute("SELECT prompt,answer FROM conversations WHERE user_id=? ORDER BY id DESC LIMIT 2",
                                (state.settings.owner_telegram_id,)).fetchall()
        context["предыдущие реплики"] = [[r[0][:220], r[1][:220]] for r in reversed(rows)]
    return context


async def add(editor, intent, text, now):
    tz = editor.tz
    title = intent.get("title") or intent.get("target")
    day = date.fromisoformat(intent["day"]) if intent.get("day") else None
    clock = parse_clock(intent["time"]) if intent.get("time") else None
    if not title:
        try:
            title = parse_appointment(text, now, tz).title
        except ValueError:
            pass
    if not day and clock:
        day = now.date()
    if not title or not day:
        question = "Как назвать дело?" if not title else f"На какой день поставить «{title}»?"
        editor.state.pending({"type": "new", "fields": intent, "question": question})
        return await editor.say(question)
    if day < datetime.now(tz).date():
        raise ValueError("Эта дата уже прошла. На какой день поставить дело?")
    if intent.get("all_day"):
        last = date.fromisoformat(intent.get("end_day", day.isoformat())) + timedelta(days=1)
        event = CalendarEvent(uuid4().hex, editor.calendar_id, title, day, last, True, intent.get("location"))
        return await editor.new_all_day(event)
    start = localize(datetime.combine(day, clock), tz) if clock else None
    minutes = intent.get("duration_minutes", 30)
    if not 1 <= minutes <= 31 * 1440:
        raise ValueError("Уточни, пожалуйста, сколько займёт дело.")
    duration = timedelta(minutes=minutes)
    if start and intent.get("end_time") and not intent.get("duration_minutes"):
        last = parse_clock(intent["end_time"])
        end_day = date.fromisoformat(intent["end_day"]) if intent.get("end_day") else day + timedelta(days=last < clock)
        end = localize(datetime.combine(end_day, last), tz)
        duration = end.astimezone(UTC) - start.astimezone(UTC)
        if duration <= timedelta(0):
            raise ValueError("Уточни, пожалуйста, когда дело закончится.")
    return await editor.offer(Appointment(title, day, duration, start), intent.get("location"))


async def dispatch(editor, intent, text, now, focus, pending, direct):
    state = editor.state
    action = intent["action"]
    message = editor.message
    if action == "dismiss":
        state.clear_pending()
        return await editor.say("Хорошо, оставляю как было." if pending else "Что именно отменить?")
    if action == "confirm":
        return await editor.confirm(pending)
    if action == "choose":
        number = intent.get("option", 0)
        if pending.get("type") != "select" and focus.get("kind") == "tickets":
            return await editor.request({"action": "show_ticket", "option": number}, text, focus)
        return await editor.choose(pending, number)
    if pending.get("type") == "new" and action in ("plan", "add", "edit_event"):
        intent = {**pending["fields"], **intent, "action": "add"}
        action = "add"
    if action == "plan":
        day = date.fromisoformat(intent["day"]) if intent.get("day") else now.date()
        return await editor.agenda.send_day(message, day)
    if action == "tickets":
        return await editor.wallet.listing(message)
    if action == "add_ticket":
        return await editor.wallet.receive(message, text)
    if action == "reply":
        answer = intent.get("reply") or "Расскажи, что нужно запланировать или поменять в билете."
        return await editor.say(answer)
    if action == "add":
        return await add(editor, intent, text, now)
    if action == "fill_ticket" and focus.get("kind") == "ticket":
        return await editor.selected(intent, focus, text)
    return await editor.request(intent, text, focus, direct)


async def respond(message, agenda, wallet, ai, voice_slots):
    state = agenda.state
    await typing(message)
    text = await transcribe(message.voice, voice_slots) if message.voice else message.text.strip()
    if not text:
        return
    if message.voice:
        await reply(message, f"Я услышал «{text}»")
    now = message.date.astimezone(agenda.settings.timezone)
    dialog = state.dialog()
    pending = dialog.get("pending", {})
    direct = state.reply_ref(message)
    focus = direct or dialog.get("focus", {})
    if direct and direct.get("id") != dialog.get("focus", {}).get("id"):
        pending = {}
    if not pending and not message.reply_to_message and not getattr(message, "forward_origin", None):
        from .tasks import TASK_LIST, TASK_TEXT, TaskChat

        if TASK_LIST.fullmatch(text):
            await TaskChat(state).listing(message)
            return
        if task := TASK_TEXT.fullmatch(text):
            await TaskChat(state).command(message, "/task", task[1])
            return
    context = {} if NEW_TICKET.match(text) else model_context(state, focus, pending)
    result = await ai.interpret(text, now, context)
    if message.reply_to_message and YES.fullmatch(text):
        current = pending.get("token") or pending.get("version")
        if not pending or not direct or direct.get("proposal") != current:
            await reply(message, "Это ответ на другое сообщение. Подтверди актуальное предложение кнопкой под ним.")
            return
    intent = checked(result, text, now, focus, pending)
    if focus.get("kind") == "ticket" and (direct or pending.get("type") == "fill"):
        ticket = wallet.get(focus["id"])
        if ticket and not ticket.end and not ticket.saved and (
                "|" in text or re.fullmatch(r"(?:до\s+)?\d{1,2}:\d\d[.!]?", text, re.I)):
            intent = {"action": "fill_ticket"}
    editor = Editor(message, agenda, wallet)
    try:
        answer = await dispatch(editor, intent, text, now, focus, pending, bool(direct))
    except Changed:
        state.clear_pending()
        raise
    if isinstance(answer, str):
        ai.remember(state.db, wallet.uid, text, answer)


async def action_button(message, data, agenda, wallet):
    editor = Editor(message, agenda, wallet)
    state = agenda.state
    pending = state.dialog().get("pending", {})
    action, token, *rest = data.split(":")
    if token != pending.get("token"):
        await reply(message, "Это предложение уже закрыто. Покажи, что изменить сейчас.")
        return
    try:
        if action == "pick" and pending["type"] == "select":
            await editor.choose(pending, int(rest[0]))
        elif action == "apply" and pending["type"] == "edit":
            await editor.confirm(pending)
        elif action == "skip":
            state.clear_pending()
            await reply(message, "Хорошо, оставляю как было.")
    except Changed:
        state.clear_pending()
        raise
