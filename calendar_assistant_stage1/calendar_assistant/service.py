"""Личные чаты одного бота с раздельными календарями, файлами и напоминаниями."""

import asyncio
import logging
import re
import threading
from contextlib import suppress
from weakref import WeakValueDictionary
from dataclasses import dataclass, replace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import (BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat,
                      InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .agenda import CalendarHandlers, reply
from .assistant_ai import AIUnavailable, LocalAI
from .beta_requests import REQUEST, BetaRequests, request_button
from .config import Settings
from .conversation import action_button, respond, typing
from .editor import Editor
from .errors import CalendarError, ConfigError
from .google_calendar import GoogleCalendarClient
from .local_calendar import LocalCalendar
from .local_chat import IMPORT_HELP, export_calendar, list_events, local_button, receive_calendar
from .privacy import BETA_START, PRIVACY_REQUEST, denied_text, privacy_button, privacy_text
from .reminders import Reminders
from .state import AssistantState
from .tasks import TaskChat
from .tickets import TICKET_GUIDE, Tickets
from .web_auth import WebAuth


@dataclass
class CalendarSession:
    agenda: CalendarHandlers
    reminders: Reminders


class AssistantService:
    def __init__(self, base: Settings):
        self.base = base
        self.store = AssistantState(base)
        self.web = WebAuth(base)
        self.beta = BetaRequests(self)
        self.ai = LocalAI(base.ai_model)
        self.warm_task = None
        self.voice_slots = asyncio.Semaphore(1)
        self.sessions: dict[int, CalendarSession] = {}
        self.locks = WeakValueDictionary()
        self.chat_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.application: Application | None = None

    def profile(self, uid: int) -> tuple[Settings, bool]:
        row = self.store.db.execute("SELECT zone,connected,local_enabled FROM profiles WHERE user_id=?", (uid,)).fetchone()
        owner = uid == self.base.owner_telegram_id
        connected = bool(row[1]) if row else owner and self.base.token_file.is_file()
        token = self.base.token_file if owner else self.base.state_file.parent / "users" / str(uid) / "token.json"
        local = bool(row and row[2]) and not connected
        calendar_id = "local" if local else (self.base.calendar_id if owner else "primary")
        settings = replace(self.base, owner_telegram_id=uid, token_file=token, local_mode=local,
                           calendar_id=calendar_id,
                           timezone=ZoneInfo(row[0]) if row and row[0] else self.base.timezone)
        return settings, connected

    def session(self, settings: Settings) -> CalendarSession:
        uid = settings.owner_telegram_id
        assert uid is not None
        if uid not in self.sessions:
            backend = LocalCalendar if settings.local_mode else GoogleCalendarClient
            calendar = backend(settings, self.locks.setdefault(uid, threading.Lock()))
            state = AssistantState(settings, self.store)
            self.sessions[uid] = CalendarSession(CalendarHandlers(settings, calendar, state),
                                                 Reminders(settings, calendar, state))
        return self.sessions[uid]

    def admitted(self, uid: int) -> bool:
        # OWNER_TELEGRAM_ID binds a legacy calendar; it grants no beta access.
        return (not self.base.beta_mode or uid == self.beta.admin
                or uid in self.base.beta_allowed_ids or (self.beta.admin is not None and self.beta.approved(uid)))

    def user_lock(self, uid: int) -> asyncio.Lock:
        return self.chat_locks.setdefault(uid, asyncio.Lock())

    async def activate(self, uid: int) -> None:
        if not self.admitted(uid):
            self.web.cancel(uid)
            await self.retire(uid)
            return
        settings, connected = self.profile(uid)
        paused = self.store.db.execute("SELECT alerts_paused FROM profiles WHERE user_id=?", (uid,)).fetchone()
        if (connected or settings.local_mode) and self.application is not None and not (paused and paused[0]):
            worker = self.session(settings).reminders
            if worker.task is None:
                await worker.start(self.application)

    async def retire(self, uid: int) -> None:
        session = self.sessions.pop(uid, None)
        if session is not None and self.application is not None:
            await session.reminders.stop(self.application)

    async def start(self, application: Application) -> None:
        self.application = application
        hook = await application.bot.get_webhook_info()
        if hook.url:
            raise ConfigError("У бота уже работает webhook. Сначала согласуй переключение на polling.")
        self.warm_task = asyncio.create_task(self.ai.warmup())
        if self.base.oauth_redirect_uri:
            await self.web.start(application.bot.username)
        try:
            commands = [
                BotCommand("today", "План на сегодня"),
                BotCommand("tomorrow", "План на завтра"),
                BotCommand("add", "Добавить событие в календарь"),
                BotCommand("task", "Добавить дело без времени"),
                BotCommand("tasks", "Мои дела без времени"),
                BotCommand("taskweekly", "Мои еженедельные дела"),
                BotCommand("tickets", "Мои билеты"),
                BotCommand("ticket", "Добавить билет"),
                BotCommand("help", "Все команды и настройки"),
                BotCommand("privacy", "Какие данные хранит бот"),
                BotCommand("whoami", "Мой Telegram ID"),
            ]
            await application.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
            if self.beta.admin:
                await application.bot.set_my_commands([
                    BotCommand("requests", "Заявки и обращения"),
                    BotCommand("betausers", "Участники беты и отзыв доступа"),
                    *commands,
                ], scope=BotCommandScopeChat(self.beta.admin))
        except TelegramError as exc:
            logging.getLogger(__name__).warning("Меню Telegram не обновлено (%s)", type(exc).__name__)
        ids = {row[0] for row in self.store.db.execute(
            "SELECT user_id FROM profiles WHERE connected=1 OR local_enabled=1")}
        if self.base.owner_telegram_id:
            ids.add(self.base.owner_telegram_id)
        for uid in ids:
            await self.activate(uid)

    async def stop(self, application: Application) -> None:
        if self.warm_task is not None:
            self.warm_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.warm_task
            self.warm_task = None
        await self.web.stop()
        for uid in list(self.sessions):
            await self.retire(uid)
        self.store.close()
        self.application = None

    def register(self, application: Application) -> None:
        application.add_handler(CommandHandler(
            ["start", "help", "connect", "disconnect", "timezone", "ticket", "tickets",
             "today", "tomorrow", "add", "plan", "import", "export", "events", "stop", "forget", "task", "tasks", "taskreview", "taskweekly", "privacy", "whoami", "requests", "betausers"], self.handle,
        ))
        application.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO | filters.VOICE | (filters.TEXT & ~filters.COMMAND),
                                               self.handle))
        application.add_handler(CallbackQueryHandler(self.handle))

    def _connected(self, uid: int, value: bool) -> None:
        with self.store.db as db:
            db.execute("INSERT INTO profiles(user_id,connected) VALUES (?,?) "
                       "ON CONFLICT(user_id) DO UPDATE SET connected=excluded.connected", (uid, value))

    async def enable_local(self, uid: int) -> Settings:
        with self.store.db as db:
            db.execute("INSERT INTO profiles(user_id,connected,local_enabled) VALUES (?,0,1) "
                       "ON CONFLICT(user_id) DO UPDATE SET local_enabled=1", (uid,))
        await self.retire(uid)
        await self.activate(uid)
        return self.profile(uid)[0]

    async def change_connection(self, settings: Settings, credentials) -> None:
        uid = settings.owner_telegram_id
        assert uid is not None
        calendar = GoogleCalendarClient(settings, self.locks.setdefault(uid, threading.Lock()))
        await self.retire(uid)
        # Закрываем доступ старым черновикам до замены файла. После отказа диска
        # профиль можно вновь подключить командой /connect.
        with self.store.db as db:
            db.execute("INSERT INTO profiles(user_id,connected) VALUES (?,0) "
                       "ON CONFLICT(user_id) DO UPDATE SET connected=0,local_enabled=0", (uid,))
            scope = AssistantState(settings, self.store).scope
            db.execute("DELETE FROM drafts WHERE scope=?", (scope,))
            db.execute("DELETE FROM message_refs WHERE scope=?", (scope,))
            db.execute("DELETE FROM calendar_dialog WHERE scope=?", (scope,))
            db.execute("DELETE FROM conversations WHERE user_id=?", (uid,))
            db.execute("DELETE FROM deliveries WHERE scope=?", (scope,))
            db.execute("UPDATE tickets SET saved=0 WHERE user_id=?", (uid,))
        await asyncio.to_thread(calendar.set_credentials, credentials)
        if credentials is not None:
            self._connected(uid, True)
            await self.activate(uid)

    async def connection_command(self, message, uid: int, settings: Settings) -> None:
        if self.base.oauth_redirect_uri:
            try:
                url = self.web.begin(uid)
            except ConfigError:
                await reply(message, "Владелец бота ещё настраивает вход через Google. Билеты доступны в /tickets.")
                return
            buttons = InlineKeyboardMarkup([[InlineKeyboardButton("Подключить Google Календарь", url=url)]])
            await reply(message, "Выбери свой аккаунт в Google, затем вернись по ссылке в этот чат. "
                        "Ссылка для входа действует 10 минут.", buttons)
        elif uid == self.base.owner_telegram_id:
            if settings.token_file.is_file():
                await self.retire(uid)
                self._connected(uid, True)
                await self.activate(uid)
                await reply(message, "Локальный Google Календарь подключён. Расписание — /today.")
            else:
                await reply(message, "Для локального подключения выполни на компьютере "
                            "python -m calendar_assistant.auth, затем отправь /connect.")
        else:
            await reply(message, "Для прямого подключения Google владельцу бота нужно настроить вход через Google. "
                        "Для личного расписания отправь /start. Загрузить события из Google можно через /import.")

    async def timezone_command(self, message, settings: Settings, connected: bool, name: str) -> None:
        if not name:
            await reply(message, f"Твой часовой пояс — {settings.timezone.key}. "
                        "Чтобы изменить его, отправь, например, /timezone Europe/Moscow.")
            return
        try:
            zone = ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            await reply(message, "Такой часовой пояс не найден. Пример команды — /timezone Asia/Yekaterinburg.")
            return
        uid = settings.owner_telegram_id
        with self.store.db as db:
            db.execute("INSERT INTO profiles(user_id,connected,zone) VALUES (?,?,?) "
                       "ON CONFLICT(user_id) DO UPDATE SET zone=excluded.zone", (uid, connected, zone.key))
        await self.retire(uid)
        await self.activate(uid)
        await reply(message, f"Часовой пояс для твоего расписания и напоминаний — {zone.key}.")

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user, chat, message = update.effective_user, update.effective_chat, update.effective_message
        query = update.callback_query
        if not user or not chat or chat.type != ChatType.PRIVATE or chat.id != user.id or not message:
            if query:
                await query.answer()
            return
        uid = user.id
        head = [] if query else (message.text or "").strip().split(maxsplit=1)
        cmd = head[0].partition("@")[0].lower() if head and not query else ""
        if cmd == "/whoami":
            await reply(message, f"Твой Telegram ID: {uid}.")
            return
        if cmd == "/privacy":
            await reply(message, privacy_text(self.base.beta_contact, bool(self.beta.admin)),
                        privacy_button() if self.beta.private_contact else None)
            return
        if query and isinstance(query.data, str) and query.data.startswith("beta:"):
            if query.data in {REQUEST, PRIVACY_REQUEST}:
                async with self.user_lock(uid):
                    if query.data == PRIVACY_REQUEST:
                        await self.beta.request_privacy(query, uid, context.bot)
                    else:
                        await self.beta.request(query, uid, context.bot)
            else:
                await self.beta.admin_button(query, message, uid, query.data, context.bot)
            return
        if cmd in {"/requests", "/betausers"}:
            if uid == self.beta.admin:
                await self.beta.listing(message, approved=cmd == "/betausers")
                if cmd == "/requests":
                    await self.beta.privacy_listing(message)
            return
        if not self.admitted(uid):
            # Не открываем личное расписание, не скачиваем вложения и не вызываем ИИ.
            if query:
                await query.answer("Тимлино сейчас доступен только по приглашению.", show_alert=True)
            elif self.beta.admin:
                await self.beta.invite(message, uid)
            elif cmd == "/start":
                await reply(message, denied_text(uid, self.base.beta_contact))
            return
        # Один человек может быстро нажать две кнопки. Другие чаты в это время
        # обслуживаются независимо, включая ожидание Google или Telegram.
        async with self.user_lock(uid):
            # Повторно проверяем после ожидания: администратор мог отозвать доступ.
            if not self.admitted(uid):
                if query:
                    await query.answer("Доступ отозван.", show_alert=True)
                return
            try:
                await self.private_chat(update, context, uid)
            except (AIUnavailable, CalendarError, ValueError) as exc:
                await reply(message, str(exc))

    async def private_chat(self, update: Update, context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
        message = update.effective_message
        assert message is not None
        settings, connected = self.profile(uid)
        wallet = Tickets(settings, self.store, self.ai)
        if update.callback_query:
            await self.button(update, context, wallet, connected)
            return

        text = (message.text or "").strip()
        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower() if text.startswith("/") else ""
        argument = parts[1] if len(parts) == 2 else ""
        doc = message.document
        ics = doc is not None and ((doc.file_name or "").lower().endswith((".ics", ".ical"))
                                   or doc.mime_type in ("text/calendar", "application/ics"))
        ordinary = not cmd and (message.voice or text)
        previous_ticket = wallet.state.reply_ref(message) if ordinary and not (connected or settings.local_mode) else None
        if previous_ticket and previous_ticket["kind"] == "ticket":
            ticket = wallet.get(previous_ticket["id"])
            if ticket and not ticket.end and not ticket.saved:
                await respond(message, self.session(settings).agenda, wallet, self.ai, self.voice_slots)
                return
        first_contact = ordinary and not self.store.db.execute("SELECT 1 FROM profiles WHERE user_id=?", (uid,)).fetchone()
        if not connected and not settings.local_mode and ((cmd == "/start" and not argument) or first_contact or ics):
            settings = await self.enable_local(uid)
            wallet = Tickets(settings, self.store, self.ai)
        if cmd == "/start" and not argument:
            wallet.state.clear_pending()
            with self.store.db as db:
                resumed = db.execute("UPDATE profiles SET alerts_paused=0 WHERE user_id=? AND alerts_paused=1",
                                     (uid,)).rowcount
            if resumed:
                await self.activate(uid)
        if cmd == "/start" and argument.startswith("google_"):
            try:
                credentials = await self.web.finish(uid, argument.removeprefix("google_"))
                await self.change_connection(settings, credentials)
            except CalendarError as exc:
                await reply(message, str(exc))
                return
            await reply(message, "Google Календарь подключён. Посмотреть план — /today. Мои билеты — /tickets.")
        elif cmd == "/start" and argument.startswith("ticket_"):
            ticket = wallet.get(argument.removeprefix("ticket_"))
            if ticket:
                await wallet.open_file(message, ticket)
            else:
                await reply(message, "В твоём списке этот билет отсутствует. Открыть список — /tickets.")
        elif cmd == "/forget":
            wallet.state.forget()
            await reply(message, "Забыл предыдущий разговор. События, дела и билеты сохранены.")
        elif cmd == "/connect":
            await self.connection_command(message, uid, settings)
        elif cmd == "/stop":
            await self.retire(uid)
            with self.store.db as db:
                db.execute("INSERT INTO profiles(user_id,connected,alerts_paused) VALUES (?,?,1) "
                           "ON CONFLICT(user_id) DO UPDATE SET alerts_paused=1", (uid, connected))
            await reply(message, "Напоминания остановлены. Можно пользоваться расписанием и билетами. "
                        "Чтобы снова получать сообщения, отправь /start.")
        elif cmd == "/disconnect":
            self.web.cancel(uid)
            wallet.state.clear_pending()
            if connected or settings.token_file.is_file():
                await self.change_connection(settings, None)
            elif settings.local_mode:
                await self.retire(uid)
                with self.store.db as db:
                    db.execute("UPDATE profiles SET local_enabled=0 WHERE user_id=?", (uid,))
            await reply(message, "Автоматические сообщения остановлены. Твои билеты — /tickets. "
                        "Вернуться к расписанию бота можно через /start.")
        elif cmd == "/timezone":
            await self.timezone_command(message, settings, connected, argument)
        elif cmd in {"/task", "/tasks", "/taskreview", "/taskweekly"}:
            await TaskChat(wallet.state).command(message, cmd, argument)
        elif cmd == "/ticket" and argument:
            await wallet.receive(message, argument)
        elif cmd == "/ticket":
            await reply(message, TICKET_GUIDE)
        elif cmd == "/tickets":
            await wallet.listing(message)
        elif cmd == "/import":
            await reply(message, IMPORT_HELP if not connected else "Твой Google Календарь уже подключён напрямую. "
                        "Импортировать файл можно в его настройках на компьютере.")
        elif cmd in ("/export", "/events") or ics:
            if not settings.local_mode:
                await reply(message, "События подключённого Google Календаря доступны в /today. "
                            "Экспорт — в настройках Google Календаря." if connected else
                            "Начни личное расписание командой /start.")
                return
            calendar = self.session(settings).agenda.calendar
            if ics:
                await receive_calendar(message, calendar)
            elif cmd == "/export":
                await export_calendar(message, calendar)
            else:
                await list_events(message, calendar, self.store)
        elif message.document or message.photo:
            pending = wallet.state.dialog().get("pending", {})
            ref = wallet.state.reply_ref(message)
            replacement = pending.get("id") if pending.get("type") == "replace" else None
            if ref and ref["kind"] == "ticket" and re.search(r"замен|вместо|обнов|новый файл", message.caption or "", re.I):
                replacement = ref["id"]
            if not replacement and (connected or settings.local_mode) and re.search(
                    r"\b(?:замени\w*|обнови\w*|вместо|взамен|новая версия)\b", message.caption or "", re.I):
                await typing(message)
                agenda = self.session(settings).agenda
                focus = ref or wallet.state.dialog().get("focus", {})
                intent = await self.ai.interpret(message.caption, message.date.astimezone(settings.timezone),
                                                 {"вложение": "новый файл билета", "запись": focus.get("title", "")})
                intent["action"] = "replace_file"
                await Editor(message, agenda, wallet).request(intent, message.caption, focus, bool(ref))
                return
            if replacement and (connected or settings.local_mode):
                ticket = wallet.get(replacement)
                if ticket is None:
                    await reply(message, "Этого билета уже нет в списке. Открой /tickets.")
                    return
                await Editor(message, self.session(settings).agenda, wallet).replacement(ticket)
            else:
                await wallet.receive(message)
        elif not connected and not settings.local_mode:
            await reply(message, "Нажми /start для личного расписания и напоминаний. "
                        "События из Google можно перенести файлом .ics через /import.\n\n"
                        "/tickets — мои билеты\n/ticket — как добавить билет\n/timezone — мой часовой пояс")
        else:
            agenda = self.session(settings).agenda
            if cmd == "/start":
                await reply(message, "Привет, я Тимлино. Твоё личное расписание готово. "
                            "Напиши или скажи голосом, что запланировать. Например, «Завтра в три встреча с Аней». "
                            "Потом можно просто сказать «Давай на час позже».\n\n"
                            "Билеты принимаю фотографией, файлом или текстом. "
                            "Перед записью в календарь покажу детали.\n\n"
                            "/today — план на день · /tasks — дела без времени · /tickets — билеты · /help — команды"
                            + (BETA_START if self.base.beta_mode else "\n/privacy — о данных")
                            + ("\n\nТы администратор.\n/requests — заявки и обращения\n"
                               "/betausers — участники и отзыв доступа" if uid == self.beta.admin else ""))
            elif cmd == "/help":
                await agenda.help(update, context)
            elif cmd == "/today":
                await agenda.today(update, context)
            elif cmd == "/tomorrow":
                await agenda.tomorrow(update, context)
            elif cmd in ("/add", "/plan"):
                await agenda.entry(update, context)
            else:
                await respond(message, agenda, wallet, self.ai, self.voice_slots)

    async def button(self, update, context, wallet: Tickets, connected: bool) -> None:
        query, message = update.callback_query, update.effective_message
        data = query.data if isinstance(query.data, str) else ""
        local = wallet.settings.local_mode
        if re.fullmatch(r"(save|cancel):[a-f0-9]{32}", data) and (connected or local):
            await self.session(wallet.settings).agenda.decision(update, context)
            return
        await query.answer()
        if data.startswith("todo:"):
            await TaskChat(wallet.state).button(message, data)
            return
        if re.fullmatch(r"(?:apply|skip):[a-f0-9]{16}|pick:[a-f0-9]{16}:\d{1,2}", data):
            if connected or local:
                await action_button(message, data, self.session(wallet.settings).agenda, wallet)
            else:
                await reply(message, "Открой расписание через /start.")
            return
        if re.fullmatch(r"l(?:import|skip|export|event|remove|drop):[a-f0-9]{32}|lpage:\d{1,8}", data):
            if local:
                await local_button(message, data, self.session(wallet.settings).agenda.calendar, wallet.state)
            else:
                await reply(message, "Эта кнопка относится к расписанию, сохранённому в боте.")
            return
        if re.fullmatch(r"tpage:\d{1,8}", data):
            await wallet.listing(message, int(data.split(":")[1]))
            return
        if not re.fullmatch(r"(?:t(?:card|file|read|edit|remove|drop):[a-f0-9]{32}"
                            r"|t(?:book|force|hour|hours):[a-f0-9]{32}:[a-f0-9]{12})", data):
            return
        action, ident = data.split(":")[:2]
        ticket = wallet.get(ident)
        if ticket is None:
            await reply(message, "В твоём списке этот билет отсутствует. Открыть список — /tickets.")
        elif action == "tcard":
            await wallet.card(message, ticket)
        elif action == "tfile":
            await wallet.open_file(message, ticket)
        elif action == "tread" and ticket.kind != "text":
            await wallet.reread(message, ticket)
        elif action == "tedit":
            await wallet.ask_details(message, ticket)
        elif action in ("tremove", "tdrop"):
            await wallet.remove(message, ticket, action == "tdrop")
        elif data != ticket.calendar_button(action):
            await wallet.card(message, ticket, "Данные билета изменились. Проверь актуальное время.")
        elif action in {"thour", "thours"}:
            await wallet.set_duration(message, ticket, 1 if action == "thour" else 2)
        elif not connected and not local:
            await reply(message, "Билет сохранён. Для записи в расписание отправь /start "
                        "или подключи свой Google Календарь через /connect.")
        else:
            await wallet.book(message, ticket, self.session(wallet.settings).agenda.calendar,
                              context.bot.username, action == "tforce")
