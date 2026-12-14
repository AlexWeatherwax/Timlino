"""Отложенные сценарии питания и зарядки. Не подключены к текущей версии бота."""

from datetime import time
from .reminders import due_today

import re

from telegram.error import TelegramError

from .agenda import reply
from .nutrition import Nutrition, diary_day, food_fields

async def routines(worker, bot, local):
    day = local.date()
    for at in worker.settings.exercise_times:
        if due_today(local, at, grace_minutes=10):
            await worker.send_once(bot, f"exercise:{day}:{at:%H%M}",
                                 "Время для зарядки! Сделай короткий перерыв и разомнись.", local)

    times = worker.state.db.execute("SELECT at FROM meal_reminders WHERE user_id=?",
                                  (worker.settings.owner_telegram_id,)).fetchall()
    for at, in times:
        if due_today(local, time.fromisoformat(at), grace_minutes=10):
            await worker.send_once(bot, f"meal:{day}:{at}",
                                 "Время поесть. Когда будет удобно, можешь записать в чат, что было в порции.", local)


COMMANDS = {"food", "menu", "shopping", "mealtimes"}
_MENU = re.compile(r"^(?:(?:составь|подбери|придумай|предложи|покажи)\s+(?:мне\s+)?)?меню\b[\s,:—-]*(.*)", re.I)
_DIARY = re.compile(r"^(?:(?:покажи\s+)?(?:мой\s+)?дневник(?:\s+питания)?|что\s+я\s+(?:ел[аи]?|съел[аи]?)|сколько\s+(?:у меня\s+)?(?:бжу|кбжу|калорий))\b", re.I)


async def typing(message):
    try:
        await message.get_bot().send_chat_action(chat_id=message.chat_id, action="typing")
    except TelegramError:
        pass


async def respond(update, context, agenda, store, ai, cmd, arg):
    message = update.effective_message
    settings = agenda.settings
    uid = settings.owner_telegram_id
    db = store.db
    food = Nutrition(uid, db, ai)
    text = (message.text or "").strip()
    now = message.date.astimezone(settings.timezone)
    today = now.date()
    if not cmd and await food.portion_reply(message):
        return
    if cmd == "/mealtimes":
        await food.remind_at(message, arg)
        return
    if cmd == "/shopping" or (not cmd and re.fullmatch(r"(?:покажи\s+)?(?:мой\s+)?список\s+(?:покупок|продуктов)[.!?]?", text, re.I)):
        await food.shopping(message)
        return
    menu = _MENU.fullmatch(text) if not cmd else None
    if cmd == "/menu" or menu:
        wishes = arg if cmd else menu[1].strip()
        if wishes or not food.saved_menu():
            await typing(message)
        result = await food.menu(message, wishes)
        ai.remember(db, uid, text, result)
        return
    if cmd == "/food" and (arg.strip().lower() in {"", "сегодня", "вчера", "позавчера"}
                           or re.fullmatch(r"[\d.-]+", arg.strip())):
        await food.diary(message, diary_day(arg.strip(), today))
        return
    if not cmd and _DIARY.match(text):
        day = "позавчера" if "позавчера" in text.lower() else ("вчера" if "вчера" in text.lower() else "сегодня")
        await food.diary(message, diary_day(day, today))
        return
    if cmd == "/food" or not cmd:
        fields = food_fields(arg if cmd else text, today, explicit=bool(cmd))
        if fields is not None:
            await food.record(message, fields)
            return
    return False
