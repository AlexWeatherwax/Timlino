"""Личный список дел без времени, независимо от календаря."""
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

HELP = "Добавить дело: /task купить лампу или /task завтра отправить смету. Список: /tasks."
WEEKLY_HELP = "Пример: /task уборка кухни по понедельникам. Список повторов — /taskweekly."
_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_EVERY = ("каждый понедельник", "каждый вторник", "каждую среду", "каждый четверг",
          "каждую пятницу", "каждую субботу", "каждое воскресенье")
_ON = ("по понедельникам", "по вторникам", "по средам", "по четвергам",
       "по пятницам", "по субботам", "по воскресеньям")
_SCHEDULES = {p: i for terms in (_ON, _EVERY) for i, p in enumerate(terms)}
_WEEKLY = re.compile(r"(.+?)\s+(" + "|".join(map(re.escape, _SCHEDULES)) + r")[.!]?", re.I)
_WEEKLY_PREFIX = re.compile(r"(" + "|".join(map(re.escape, _SCHEDULES)) + r")[,:]?\s+(.+)", re.I)
TITLE_LIMIT = 240
PAGE_SIZE = 8
TASK_TEXT = re.compile(r"(?:задача\s*[:—-]|(?:запиши|добавь) в список дел\b\s*[:—-]?)\s*(.+)", re.I)
TASK_LIST = re.compile(r"(?:покажи\s+)?(?:мой\s+)?список дел[.!?]?", re.I)
_WORDS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
_TIME = re.compile(r"\b\d{1,2}:\d{2}\b|\bв\s+\d{1,2}(?!\d)|\bна\s+\d*\s*(?:час(?:а|ов)?|минут[уы]?)\b", re.I)


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    day: date | None
    revision: int


class Tasks:
    def __init__(self, state):
        self.state = state
        self.uid = state.settings.owner_telegram_id
        if self.uid is None:
            raise ValueError("Для списка дел нужен участник.")

    @staticmethod
    def _row(row):
        return Task(row[0], row[1], date.fromisoformat(row[2]) if row[2] else None, row[3])

    def add(self, title, day, message_id, now):
        with self.state.db as db:
            changed = db.execute(
                "INSERT INTO untimed_tasks(user_id,id,message_id,title,day,created_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(user_id,message_id) DO NOTHING",
                (self.uid, uuid4().hex, message_id, title, day.isoformat() if day else None, int(now.timestamp())),
            ).rowcount
        return bool(changed)

    def add_weekly(self, title, weekday, message_id, today):
        first = today + timedelta(days=(weekday - today.weekday()) % 7)
        with self.state.db as db:
            changed = db.execute(
                "INSERT INTO weekly_task_rules(user_id,id,message_id,title,weekday,first_day) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(user_id,message_id) DO NOTHING",
                (self.uid, uuid4().hex, message_id, title, weekday, first.isoformat()),
            ).rowcount
        return bool(changed)

    def weekly(self, limit=PAGE_SIZE, offset=0):
        return self.state.db.execute(
            "SELECT id,title,weekday,active FROM weekly_task_rules WHERE user_id=? AND active>=0 "
            "ORDER BY active DESC,weekday,message_id LIMIT ? OFFSET ?", (self.uid, limit, offset)
        ).fetchall()

    def stop_weekly(self, ident):
        with self.state.db as db:
            return bool(db.execute(
                "UPDATE weekly_task_rules SET active=0 WHERE user_id=? AND id=? AND active=1",
                (self.uid, ident),
            ).rowcount)

    def rule_title(self, ident):
        row = self.state.db.execute(
            "SELECT title FROM weekly_task_rules WHERE user_id=? AND id=? AND active>=0",
            (self.uid, ident),
        ).fetchone()
        return row[0] if row else None

    def delete_weekly(self, ident):
        with self.state.db as db:
            changed = db.execute(
                "UPDATE weekly_task_rules SET active=-1, title='', first_day='', weekday=0 "
                "WHERE user_id=? AND id=? AND active>=0", (self.uid, ident)
            ).rowcount
            if not changed:
                return False
            db.execute(
                "DELETE FROM untimed_tasks WHERE user_id=? AND message_id IN ("
                "SELECT -occurrence_id FROM weekly_task_occurrences WHERE user_id=? AND rule_id=?)",
                (self.uid, self.uid, ident),
            )
            db.execute("DELETE FROM weekly_task_occurrences WHERE user_id=? AND rule_id=?", (self.uid, ident))
            return True

    def open_title(self, ident, revision):
        row = self.state.db.execute(
            "SELECT title FROM untimed_tasks WHERE user_id=? AND id=? AND revision=? AND done_at IS NULL",
            (self.uid, ident, revision),
        ).fetchone()
        return row[0] if row else None

    def delete_one(self, ident, revision, now):
        # Keep only a replay marker. A weekly occurrence must not reappear after deletion.
        with self.state.db as db:
            return bool(db.execute(
                "UPDATE untimed_tasks SET title='',day=NULL,created_at=0,done_at=?,revision=revision+1 "
                "WHERE user_id=? AND id=? AND revision=? AND done_at IS NULL",
                (int(now.timestamp()), self.uid, ident, revision),
            ).rowcount)

    def materialize(self, today, now):
        """Generate the most recent due occurrence; never fill weeks missed offline."""
        db = self.state.db
        rows = db.execute(
            "SELECT id,title,weekday,first_day FROM weekly_task_rules WHERE user_id=? AND active=1 AND first_day<=?",
            (self.uid, today.isoformat()),
        ).fetchall()
        for ident, title, weekday, first_day in rows:
            scheduled = (today - timedelta(days=(today.weekday() - weekday) % 7)).isoformat()
            if scheduled < first_day:
                continue
            if db.execute(
                "SELECT 1 FROM weekly_task_occurrences WHERE user_id=? AND rule_id=? AND scheduled_day=?",
                (self.uid, ident, scheduled),
            ).fetchone():
                continue
            with db:
                occurrence = db.execute(
                    "INSERT INTO weekly_task_occurrences(user_id,rule_id,scheduled_day) "
                    "SELECT user_id,id,? FROM weekly_task_rules WHERE user_id=? AND id=? AND active=1 "
                    "ON CONFLICT(user_id,rule_id,scheduled_day) DO NOTHING",
                    (scheduled, self.uid, ident),
                )
                if occurrence.rowcount:
                    # Telegram IDs are positive; negative IDs represent generated occurrences.
                    db.execute(
                        "INSERT INTO untimed_tasks(user_id,id,message_id,title,day,created_at) VALUES (?,?,?,?,?,?)",
                        (self.uid, uuid4().hex, -occurrence.lastrowid, title, scheduled, int(now.timestamp())),
                    )

    def opened(self, *, through=None, exact=None, limit=PAGE_SIZE, offset=0):
        conditions = ["user_id=?", "done_at IS NULL"]
        args = [self.uid]
        if through is not None:
            conditions.append("day<=?")
            args.append(through.isoformat())
        if exact is not None:
            conditions.append("day=?")
            args.append(exact.isoformat())
        rows = self.state.db.execute(
            "SELECT id,title,day,revision FROM untimed_tasks WHERE " + " AND ".join(conditions) +
            " ORDER BY day IS NULL,day,created_at,message_id,id LIMIT ? OFFSET ?", (*args, limit, offset),
        )
        return [self._row(row) for row in rows]

    def change(self, task_id, revision, now, *, done=False, day=None):
        with self.state.db as db:
            if done:
                sql, value = "done_at", int(now.timestamp())
            else:
                sql, value = "day", day.isoformat() if day else None
            return bool(db.execute(
                f"UPDATE untimed_tasks SET {sql}=?, revision=revision+1 "
                "WHERE user_id=? AND id=? AND revision=? AND done_at IS NULL",
                (value, self.uid, task_id, revision),
            ).rowcount)

    def plan(self, target, today):
        self.materialize(today, datetime.now(self.state.settings.timezone))
        rows = self.opened(through=target, limit=4) if target == today else self.opened(exact=target, limit=4)
        if not rows:
            return ""
        lines = ["Дела без времени:"] + [
            ("• Просрочено: " if task.day < target and target == today else "• ") + task.title
            for task in rows[:3]
        ]
        lines.append("Весь список — /tasks.")
        return "\n".join(lines)

    def evening_enabled(self):
        return self.state.db.execute(
            "SELECT 1 FROM untimed_task_review WHERE user_id=?", (self.uid,)
        ).fetchone() is not None

    def toggle_evening(self, enabled):
        with self.state.db as db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO untimed_task_review VALUES (?)", (self.uid,))
            else:
                db.execute("DELETE FROM untimed_task_review WHERE user_id=?", (self.uid,))


def parse_task(argument, today):
    argument = " ".join(argument.split())
    if not argument:
        raise ValueError(HELP)
    if _TIME.search(argument):
        raise ValueError("Для точного времени или длительности используй /add. " + HELP)
    first, _, tail = argument.partition(" ")
    day = None
    if first.lower() in _WORDS:
        day = today + timedelta(days=_WORDS[first.lower()])
        argument = tail
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", first):
        try:
            day = date.fromisoformat(first)
        except ValueError as exc:
            raise ValueError("Проверь дату. Пример: /task 2026-12-20 отправить смету.") from exc
        argument = tail
    if not argument or len(argument) > TITLE_LIMIT:
        raise ValueError(f"Дай делу название до {TITLE_LIMIT} символов. " + HELP)
    return argument, day


def _tag(day, today):
    if day is None:
        return "Без даты"
    if day < today:
        return "Просрочено"
    if day == today:
        return "Сегодня"
    if day == today + timedelta(days=1):
        return "Завтра"
    return day.strftime("%d.%m.%Y")


class TaskChat:
    def __init__(self, state):
        self.tasks = Tasks(state)
        self.tz = state.settings.timezone

    async def command(self, message, cmd, argument):
        from .agenda import reply

        if cmd == "/tasks":
            await self.listing(message)
            return
        if cmd == "/taskweekly" and not argument.strip():
            await self.weekly_listing(message)
            return
        if cmd == "/taskreview":
            value = argument.strip().lower()
            if value not in {"вкл", "выкл"}:
                await reply(message, "Вечерний разбор в 20:00 по твоему времени: "
                            "/taskreview вкл или /taskreview выкл.")
                return
            self.tasks.toggle_evening(value == "вкл")
            await reply(message, "Вечерний разбор включён. Для доставки нужен активный /start."
                        if value == "вкл" else "Вечерний разбор выключен.")
            return
        if getattr(message, "forward_origin", None):
            await reply(message, "Чтобы создать дело, отправь команду сам, не пересылай её. " + HELP)
            return
        now = message.date.astimezone(self.tz)
        argument = " ".join(argument.split())
        weekly = _WEEKLY.fullmatch(argument)
        weekly_prefix = _WEEKLY_PREFIX.fullmatch(argument)
        if weekly or weekly_prefix:
            title, schedule = weekly.groups() if weekly else (weekly_prefix[2], weekly_prefix[1])
            title = title.strip()
            if not title or len(title) > TITLE_LIMIT or _TIME.search(title):
                await reply(message, "Нужно название без времени, до 240 символов. " + WEEKLY_HELP)
                return
            weekday = _SCHEDULES[schedule.lower()]
            created = self.tasks.add_weekly(title, weekday, message.message_id, now.date())
            self.tasks.materialize(now.date(), now)
            await reply(message, f"Добавила: {title} ({_ON[weekday]}). Повторы — /taskweekly."
                        if created else "Это сообщение уже обработано. Повторы — /taskweekly.")
            return
        if cmd == "/taskweekly":
            await reply(message, WEEKLY_HELP)
            return
        try:
            title, day = parse_task(argument, now.date())
        except ValueError as exc:
            await reply(message, str(exc))
            return
        created = self.tasks.add(title, day, message.message_id, now)
        await reply(message, f"Дело добавлено ({_tag(day, now.date()).lower()}): {title}\nСписок — /tasks."
                    if created else "Это сообщение уже обработано. Список — /tasks.")

    async def weekly_listing(self, message, page=0, prefix=""):
        from .agenda import reply

        rows = self.tasks.weekly(PAGE_SIZE + 1, page * PAGE_SIZE)
        if page and not rows:
            await self.weekly_listing(message, 0, prefix)
            return
        lines = ["Еженедельные дела"]
        buttons = []
        for i, (ident, title, weekday, active) in enumerate(rows[:PAGE_SIZE], 1):
            lines.append(f"{i}. {title} ({_ON[weekday]})" + ("" if active else " · остановлено"))
            row = []
            if active:
                row.append(InlineKeyboardButton(f"{i}. Остановить повтор", callback_data=f"todo:ws:{ident}"))
            row.append(InlineKeyboardButton(f"{i}. Удалить серию", callback_data=f"todo:wx:{ident}"))
            buttons.append(row)
        if not rows:
            lines.append(WEEKLY_HELP)
        nav = []
        if page:
            nav.append(InlineKeyboardButton("Назад", callback_data=f"todo:wp:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            nav.append(InlineKeyboardButton("Дальше", callback_data=f"todo:wp:{page + 1}"))
        if nav:
            buttons.append(nav)
        await reply(message, (prefix + "\n\n" if prefix else "") + "\n".join(lines),
                    InlineKeyboardMarkup(buttons) if buttons else None)

    async def listing(self, message, page=0, prefix=""):
        from .agenda import reply

        now = datetime.now(self.tz)
        today = now.date()
        self.tasks.materialize(today, now)
        rows = self.tasks.opened(limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
        if page and not rows:
            await self.listing(message, 0, prefix)
            return
        lines = ["Дела без времени", *[f"{i}. [{_tag(task.day, today)}] {task.title}"
                 for i, task in enumerate(rows[:PAGE_SIZE], 1)]]
        keyboard = []
        for i, task in enumerate(rows[:PAGE_SIZE], 1):
            suffix = f"{task.id}:{task.revision}"
            keyboard.append([
                InlineKeyboardButton(f"{i}. Готово", callback_data=f"todo:d:{suffix}"),
                InlineKeyboardButton("На сегодня", callback_data=f"todo:m:{suffix}:{today:%Y%m%d}"),
                InlineKeyboardButton("На завтра", callback_data=f"todo:m:{suffix}:{today + timedelta(days=1):%Y%m%d}"),
                InlineKeyboardButton("Удалить", callback_data=f"todo:x:{suffix}"),
            ])
        if not rows:
            lines.append("Пока нет открытых дел. " + HELP)
        nav = []
        if page:
            nav.append(InlineKeyboardButton("Назад", callback_data=f"todo:p:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            nav.append(InlineKeyboardButton("Дальше", callback_data=f"todo:p:{page + 1}"))
        if nav:
            keyboard.append(nav)
        await reply(message, (prefix + "\n\n" if prefix else "") + "\n".join(lines),
                    InlineKeyboardMarkup(keyboard) if keyboard else None)

    async def button(self, message, data):
        from .agenda import reply

        if weekly_delete := re.fullmatch(r"todo:(wx|wz):([a-f0-9]{32})", data):
            action, ident = weekly_delete.groups()
            title = self.tasks.rule_title(ident)
            if action == "wx" and title:
                await reply(message, f"Удалить серию «{title}»? Исчезнут и все созданные по ней дела.",
                            InlineKeyboardMarkup([[
                                InlineKeyboardButton("Удалить всю серию", callback_data=f"todo:wz:{ident}"),
                                InlineKeyboardButton("Отмена", callback_data="todo:wp:0"),
                            ]]))
            elif action == "wz" and self.tasks.delete_weekly(ident):
                await self.weekly_listing(message, prefix="Серия и её дела удалены.")
            else:
                await self.weekly_listing(message, prefix="Этот повтор уже недоступен.")
            return
        if task_delete := re.fullmatch(r"todo:(x|z):([a-f0-9]{32}):(\d{1,12})", data):
            action, ident, revision_text = task_delete.groups()
            revision = int(revision_text)
            title = self.tasks.open_title(ident, revision)
            if action == "x" and title:
                await reply(message, f"Удалить только дело «{title}»? Если оно повторяется, серия останется.",
                            InlineKeyboardMarkup([[
                                InlineKeyboardButton("Удалить одно дело", callback_data=f"todo:z:{ident}:{revision}"),
                                InlineKeyboardButton("Отмена", callback_data="todo:list"),
                            ]]))
            elif action == "z" and self.tasks.delete_one(ident, revision, datetime.now(self.tz)):
                await self.listing(message, prefix="Дело удалено.")
            else:
                await self.listing(message, prefix="Это действие уже неактуально.")
            return
        if weekly_page := re.fullmatch(r"todo:wp:(\d{1,6})", data):
            await self.weekly_listing(message, int(weekly_page[1]))
            return
        if weekly_stop := re.fullmatch(r"todo:ws:([a-f0-9]{32})", data):
            stopped = self.tasks.stop_weekly(weekly_stop[1])
            await self.weekly_listing(message, prefix="Повтор остановлен. Созданные дела остались в списке."
                                      if stopped else "Этот повтор уже недоступен.")
            return
        if data == "todo:list":
            await self.listing(message)
            return
        page = re.fullmatch(r"todo:p:(\d{1,6})", data)
        if page:
            await self.listing(message, int(page[1]))
            return
        match = re.fullmatch(r"todo:(d|m):([a-f0-9]{32}):(\d{1,12})(?::(\d{8}))?", data)
        if not match:
            return
        action, ident, revision, day_string = match.groups()
        now = datetime.now(self.tz)
        try:
            day = date.fromisoformat(day_string) if day_string else None
        except ValueError:
            return
        if action == "m" and day not in (now.date(), now.date() + timedelta(days=1)):
            await self.listing(message, prefix="Дата на старой кнопке уже неактуальна. Выбери новую.")
            return
        if action == "d" and day is not None:
            return
        ok = self.tasks.change(ident, int(revision), now, done=action == "d", day=day)
        await self.listing(message, prefix=("Отметила как готовое." if action == "d" else "Перенесла дело.")
                           if ok else "Это действие уже неактуально. Вот текущий список.")
