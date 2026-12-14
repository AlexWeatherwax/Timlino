"""Перенос .ics и управление делами, которые пользователь сохранил в боте."""

import asyncio
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import TelegramError

from .agenda import reply
from .edits import event_ref, label
from .errors import CalendarError
from .local_calendar import LocalCalendar, MAX_ICS_BYTES
from .state import AssistantState

IMPORT_HELP = (
    "На компьютере открой Google Календарь → Настройки → Импорт и экспорт → Экспорт. "
    "Распакуй архив и пришли сюда файл .ics нужного календаря (до 4 МБ).\n\n"
    "После подтверждения бот учтёт события в плане, при проверке занятости и в напоминаниях. "
    "Новая загрузка обновляет копию из Google. Дела, добавленные в боте, хранятся отдельно."
)


async def receive_calendar(message: Message, calendar: LocalCalendar) -> None:
    document = message.document
    assert document is not None
    if document.file_size and document.file_size > MAX_ICS_BYTES:
        await reply(message, "Максимальный размер файла календаря — 4 МБ. Пришли .ics одного календаря.")
        return
    try:
        file = await document.get_file()
        if file.file_size and file.file_size > MAX_ICS_BYTES:
            await reply(message, "Файл календаря превышает 4 МБ.")
            return
        contents = await file.download_as_bytearray()
        ident, count = await asyncio.to_thread(calendar.stage_import, bytes(contents))
    except TelegramError:
        await reply(message, "Telegram не передал файл. Отправь .ics ещё раз.")
        return
    except CalendarError as exc:
        await reply(message, str(exc))
        return
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Загрузить", callback_data=f"limport:{ident}"),
        InlineKeyboardButton("Отмена", callback_data=f"lskip:{ident}"),
    ]])
    await reply(message, f"В файле записей — {count}. Загрузить его как актуальную копию календаря? "
                "Она заменит предыдущую копию. Дела, созданные в боте, сохранятся.", buttons)


async def export_calendar(message: Message, calendar: LocalCalendar, ident: str | None = None) -> None:
    data = await asyncio.to_thread(calendar.export, ident)
    if data is None:
        await reply(message, "Для выгрузки пока нет сохранённых дел.")
        return
    await message.reply_document(data, filename="timlino-event.ics" if ident else "timlino-calendar.ics",
                                 caption="На компьютере в Google Календаре открой Настройки → Импорт и экспорт "
                                         "→ Импорт. Выбери этот файл и календарь.")


async def list_events(message: Message, calendar: LocalCalendar, state: AssistantState, page: int = 0) -> None:
    rows = state.db.execute(
        "SELECT id,title,start_at,first_day FROM local_events WHERE user_id=? "
        "ORDER BY (end_at>=?) DESC, CASE WHEN end_at>=? THEN start_at ELSE -start_at END,id LIMIT 9 OFFSET ?",
        (calendar.uid, int(message.date.timestamp()), int(message.date.timestamp()), page * 8),
    ).fetchall()
    if not rows:
        await reply(message, "На этой странице пока нет дел. Добавь дело сообщением, например «Завтра в 15:00 созвон».")
        return
    buttons = []
    for ident, title, first, first_day in rows[:8]:
        start = datetime.fromtimestamp(first, calendar.settings.timezone)
        stamp = f"{start:%d.%m} весь день" if first_day else f"{start:%d.%m %H:%M}"
        buttons.append([InlineKeyboardButton(f"{stamp} · {title[:44]}", callback_data=f"levent:{ident[:32]}")])
    pages = []
    if page:
        pages.append(InlineKeyboardButton("Назад", callback_data=f"lpage:{page - 1}"))
    if len(rows) > 8:
        pages.append(InlineKeyboardButton("Дальше", callback_data=f"lpage:{page + 1}"))
    if pages:
        buttons.append(pages)
    await reply(message, "Дела, добавленные в боте", InlineKeyboardMarkup(buttons))


async def local_button(message: Message, data: str, calendar: LocalCalendar, state: AssistantState) -> None:
    action, ident = data.split(":")
    if action in ("limport", "lskip"):
        changed = await asyncio.to_thread(calendar.finish_import, ident, action == "limport")
        if not changed:
            await reply(message, "Запрос уже закрыт или заменён более новой загрузкой.")
        elif action == "limport":
            await reply(message, "Календарь загружен. Посмотреть план — /today или /tomorrow.")
        else:
            await reply(message, "Загрузка отменена.")
        return
    if action != "lpage":
        # Telegram ограничивает callback_data 64 байтами. Для длинного UID проверяем уникальность префикса.
        matches = state.db.execute("SELECT id FROM local_events WHERE user_id=? AND substr(id,1,32)=?",
                                   (calendar.uid, ident)).fetchall()
        if len(matches) != 1:
            await reply(message, "Открой актуальную запись в /events.")
            return
        ident = matches[0][0]
    if action == "lexport":
        await export_calendar(message, calendar, ident)
        return
    if action == "lpage":
        await list_events(message, calendar, state, int(ident))
        return
    event = await asyncio.to_thread(calendar.find, ident)
    if not event:
        await reply(message, "В твоём расписании этого дела уже нет.")
        return
    if action == "ldrop":
        await asyncio.to_thread(calendar.remove, ident)
        await reply(message, "Дело удалено из расписания бота.")
    elif action == "lremove":
        await reply(message, f"Удалить «{event.title}» из расписания бота?", InlineKeyboardMarkup([[
            InlineKeyboardButton("Удалить", callback_data=f"ldrop:{ident[:32]}")
        ]]))
    else:
        tz = calendar.settings.timezone
        sent = await reply(message, label(event, tz), InlineKeyboardMarkup([[
            InlineKeyboardButton("Скачать .ics", callback_data=f"lexport:{ident[:32]}"),
            InlineKeyboardButton("Удалить", callback_data=f"lremove:{ident[:32]}"),
        ]]))
        state.clear_pending()
        state.bind(event_ref(event, tz), sent)
