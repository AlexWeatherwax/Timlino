"""Private Telegram requests for the closed beta."""
import logging
import re
import time
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .agenda import reply

LOG = logging.getLogger(__name__)
REQUEST = "beta:req"
PAGE_SIZE = 8
MAX_PENDING = 50
RETRY_AFTER = 86400


def request_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Запросить доступ", callback_data=REQUEST)]])


def decision_row(token, label=""):
    return [
        InlineKeyboardButton(label + "Одобрить", callback_data=f"beta:a:{token}"),
        InlineKeyboardButton(label + "Отклонить", callback_data=f"beta:d:{token}"),
    ]


def close_row(token, label=""):
    return [InlineKeyboardButton(label + "Закрыть обращение", callback_data=f"beta:close:{token}")]


class BetaRequests:
    def __init__(self, service):
        self.service = service
        self.settings = service.base

    @property
    def admin(self):
        return self.settings.beta_admin_id if self.settings.beta_mode else None

    @property
    def private_contact(self):
        return bool(self.admin and not self.settings.beta_contact)

    @property
    def db(self):
        return self.service.store.db

    def approved(self, uid):
        return self.db.execute(
            "SELECT 1 FROM beta_requests WHERE user_id=? AND status='approved'", (uid,)
        ).fetchone() is not None

    async def notify(self, bot, uid, text, buttons=None):
        try:
            await bot.send_message(chat_id=uid, text=text, reply_markup=buttons, parse_mode=None)
        except TelegramError as exc:
            LOG.warning("Telegram не подтвердил уведомление беты (%s)", type(exc).__name__)
            return False
        return True

    async def invite(self, message, uid):
        row = self.db.execute("SELECT status,changed_at FROM beta_requests WHERE user_id=?", (uid,)).fetchone()
        if row and row[0] == "pending":
            await reply(message, "Заявка на рассмотрении. Я напишу, когда администратор примет решение. О данных — /privacy.")
            return
        if row and row[0] in {"revoked", "denied"} and row[1] > time.time() - RETRY_AFTER:
            status = "Доступ отозван." if row[0] == "revoked" else "Заявка отклонена."
            await reply(message, f"{status} Подать новую заявку можно через сутки после решения. О данных — /privacy.")
            return
        await reply(message, "Это закрытая бета Тимлино. Нажми «Запросить доступ». "
                    "Администратор получит твой Telegram ID. О данных — /privacy.", request_button())

    async def request(self, query, uid, bot):
        if not self.admin:
            await query.answer("Запрос через бота пока недоступен.", show_alert=True)
            return
        if self.service.admitted(uid):
            await query.answer("Доступ уже есть. Отправь /start.", show_alert=True)
            return
        now = int(time.time())
        previous = self.db.execute(
            "SELECT status,changed_at FROM beta_requests WHERE user_id=?", (uid,)
        ).fetchone()
        if previous and previous[0] == "pending":
            await query.answer("Заявка уже на рассмотрении.", show_alert=True)
            return
        if previous and previous[1] > now - RETRY_AFTER:
            await query.answer("Повторную заявку можно отправить через сутки.", show_alert=True)
            return
        if self.db.execute("SELECT COUNT(*) FROM beta_requests WHERE status='pending'").fetchone()[0] >= MAX_PENDING:
            await query.answer("Список заявок заполнен. Попробуй позже.", show_alert=True)
            return
        token = uuid4().hex
        with self.db as db:
            db.execute(
                "INSERT INTO beta_requests(user_id,token,status,changed_at) VALUES (?,?,'pending',?) "
                "ON CONFLICT(user_id) DO UPDATE SET token=excluded.token,status='pending',changed_at=excluded.changed_at",
                (uid, token, now),
            )
        await query.answer("Заявка сохранена. Дождись решения.", show_alert=True)
        await self.notify(bot, self.admin, f"Новая заявка в Тимлино. Telegram ID: {uid}.",
                          InlineKeyboardMarkup([decision_row(token)]))

    async def request_privacy(self, query, uid, bot):
        if not self.private_contact:
            await query.answer("Открой /privacy, чтобы узнать, как связаться с администратором.", show_alert=True)
            return
        # Отдельная очередь. Запрос не меняет доступ и не удаляет данные участника.
        token = uuid4().hex
        with self.db as db:
            created = db.execute(
                "INSERT INTO privacy_requests(user_id,token,created_at) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO NOTHING", (uid, token, int(time.time())),
            ).rowcount
        if not created:
            await query.answer("Твоё обращение уже на рассмотрении.", show_alert=True)
            return
        await query.answer("Обращение сохранено. Администратор рассмотрит его вручную.", show_alert=True)
        await self.notify(
            bot, self.admin,
            f"Поступил запрос на удаление данных. Telegram ID пользователя — {uid}.\n"
            "После ручной обработки закрой обращение. Кнопка убирает только обращение из очереди.",
            InlineKeyboardMarkup([close_row(token)]),
        )

    async def privacy_listing(self, message):
        rows = self.db.execute(
            "SELECT user_id,token FROM privacy_requests ORDER BY created_at,user_id LIMIT ?", (PAGE_SIZE + 1,)
        ).fetchall()
        if not rows:
            return
        lines = ["Запросы на удаление данных", "Закрывай обращения после ручной обработки."]
        buttons = []
        for i, (uid, token) in enumerate(rows[:PAGE_SIZE], 1):
            lines.append(f"{i}. Telegram ID: {uid}")
            buttons.append(close_row(token, f"{i}. "))
        if len(rows) > PAGE_SIZE:
            lines.append("После обработки первых обращений открой /requests ещё раз.")
        await reply(message, "\n".join(lines), InlineKeyboardMarkup(buttons))

    async def listing(self, message, *, approved=False, page=0, prefix=""):
        status = "approved" if approved else "pending"
        rows = self.db.execute(
            "SELECT user_id,token FROM beta_requests WHERE status=? ORDER BY changed_at,user_id LIMIT ? OFFSET ?",
            (status, PAGE_SIZE + 1, page * PAGE_SIZE),
        ).fetchall()
        if page and not rows:
            await self.listing(message, approved=approved, prefix=prefix)
            return
        title = "Одобренные через бота" if approved else "Заявки на доступ"
        lines = [title, *[f"{i}. Telegram ID: {uid}" for i, (uid, _) in enumerate(rows[:PAGE_SIZE], 1)]]
        if approved:
            lines.append("Ручной список из .env здесь не показан.")
        if not rows:
            lines.append("Список пуст.")
        buttons = []
        for i, (_, token) in enumerate(rows[:PAGE_SIZE], 1):
            buttons.append([InlineKeyboardButton(f"{i}. Отозвать", callback_data=f"beta:r:{token}")]
                           if approved else decision_row(token, f"{i}. "))
        nav = []
        kind = "u" if approved else "p"
        if page:
            nav.append(InlineKeyboardButton("Назад", callback_data=f"beta:{kind}:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            nav.append(InlineKeyboardButton("Дальше", callback_data=f"beta:{kind}:{page + 1}"))
        if nav:
            buttons.append(nav)
        await reply(message, (prefix + "\n\n" if prefix else "") + "\n".join(lines),
                    InlineKeyboardMarkup(buttons) if buttons else None)

    async def admin_button(self, query, message, actor, data, bot):
        # A forwarded admin card or a known callback payload never grants admin rights.
        if not self.admin or actor != self.admin:
            await query.answer("Эта кнопка только для администратора.", show_alert=True)
            return
        if closing := re.fullmatch(r"beta:close:([0-9a-f]{32})", data):
            with self.db as db:
                closed = db.execute("DELETE FROM privacy_requests WHERE token=?", (closing[1],)).rowcount
            await query.answer("Обращение закрыто. Данные профиля не изменены." if closed else
                               "Обращение уже закрыто.", show_alert=True)
            return
        if page := re.fullmatch(r"beta:([pu]):(\d{1,5})", data):
            await query.answer()
            await self.listing(message, approved=page[1] == "u", page=int(page[2]))
            return
        decision = re.fullmatch(r"beta:([adr]):([0-9a-f]{32})", data)
        if not decision:
            await query.answer("Кнопка больше не действует.", show_alert=True)
            return
        action, token = decision.groups()
        old = "approved" if action == "r" else "pending"
        new = {"a": "approved", "d": "denied", "r": "revoked"}[action]
        target = self.db.execute("SELECT user_id FROM beta_requests WHERE token=? AND status=?", (token, old)).fetchone()
        if not target:
            await query.answer("По этой заявке решение уже принято.", show_alert=True)
            return
        uid = target[0]
        if action == "r" and uid in self.settings.beta_allowed_ids:
            await query.answer("Этот ID есть в .env. Удали его из списка и перезапусти бота.", show_alert=True)
            return
        lock = self.service.user_lock(uid)
        async with lock:
            with self.db as db:
                changed = db.execute(
                    "UPDATE beta_requests SET status=?,changed_at=? WHERE token=? AND status=?",
                    (new, int(time.time()), token, old),
                ).rowcount
            if not changed:
                await query.answer("По этой заявке решение уже принято.", show_alert=True)
                return
            if action == "r":
                self.service.web.cancel(uid)
                await self.service.retire(uid)
        confirmation, participant = {
            "a": ("Доступ одобрен.", "Заявка одобрена. Отправь /start, чтобы войти в Тимлино."),
            "d": ("Заявка отклонена.", "Заявка на доступ к Тимлино отклонена."),
            "r": ("Доступ отозван. Данные не удалены.", "Доступ к Тимлино отозван. Данные не удалены."),
        }[action]
        await query.answer(confirmation, show_alert=True)
        sent = await self.notify(bot, uid, participant)
        if not sent:
            await reply(message, confirmation + " Уведомить участника не удалось.")
