"""Личные расписания, билеты, черновики и отметки об отправке напоминаний."""

import json
import sqlite3
from datetime import datetime, timedelta

from .config import Settings
from .domain import CalendarEvent


class AssistantState:
    def __init__(self, settings: Settings, shared: "AssistantState | None" = None):
        self.settings = settings
        self.scope = json.dumps([settings.owner_telegram_id, settings.calendar_id])
        self._connection: sqlite3.Connection | None = None
        self.shared = shared

    @property
    def db(self) -> sqlite3.Connection:
        if self.shared is not None:
            return self.shared.db
        if self._connection is None:
            path = self.settings.state_file
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            connection = sqlite3.connect(path)
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL,
                    start_at INTEGER NOT NULL, end_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    scope TEXT NOT NULL, key TEXT NOT NULL, sent_at INTEGER NOT NULL,
                    PRIMARY KEY (scope, key)
                );
                CREATE TABLE IF NOT EXISTS untimed_tasks (
                    user_id INTEGER NOT NULL, id TEXT NOT NULL, message_id INTEGER NOT NULL,
                    title TEXT NOT NULL, day TEXT, created_at INTEGER NOT NULL, done_at INTEGER,
                    revision INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id,id), UNIQUE(user_id,message_id)
                );
                CREATE INDEX IF NOT EXISTS untimed_tasks_open ON untimed_tasks(user_id,done_at,day);
                CREATE TABLE IF NOT EXISTS untimed_task_review (user_id INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS weekly_task_rules (
                    user_id INTEGER NOT NULL, id TEXT NOT NULL, message_id INTEGER NOT NULL,
                    title TEXT NOT NULL, weekday INTEGER NOT NULL CHECK(weekday BETWEEN 0 AND 6),
                    first_day TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(user_id,id), UNIQUE(user_id,message_id)
                );
                CREATE TABLE IF NOT EXISTS weekly_task_occurrences (
                    occurrence_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                    rule_id TEXT NOT NULL, scheduled_day TEXT NOT NULL,
                    UNIQUE(user_id,rule_id,scheduled_day)
                );
                CREATE TABLE IF NOT EXISTS beta_requests (
                    user_id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK(status IN ('pending','approved','denied','revoked')),
                    changed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS privacy_requests (
                    user_id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profiles (
                    user_id INTEGER PRIMARY KEY, connected INTEGER NOT NULL, zone TEXT
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    file_kind TEXT NOT NULL, file_id TEXT NOT NULL, title TEXT NOT NULL,
                    starts TEXT, ends TEXT, saved INTEGER NOT NULL DEFAULT 0, UNIQUE(user_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS tickets_by_user ON tickets(user_id, message_id DESC);
                CREATE TABLE IF NOT EXISTS ticket_prompts (
                    user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    ticket_id TEXT NOT NULL, PRIMARY KEY(user_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS ticket_intake (
                    ticket_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, facts TEXT NOT NULL, asked_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS local_events (
                    user_id INTEGER NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL,
                    start_at INTEGER NOT NULL, end_at INTEGER NOT NULL, description TEXT,
                    PRIMARY KEY(user_id, id)
                );
                CREATE INDEX IF NOT EXISTS local_events_by_time ON local_events(user_id, start_at);
                CREATE TABLE IF NOT EXISTS removed_local_events (
                    user_id INTEGER NOT NULL, id TEXT NOT NULL, PRIMARY KEY(user_id, id)
                );
                CREATE TABLE IF NOT EXISTS calendar_imports (
                    user_id INTEGER NOT NULL, phase TEXT NOT NULL, id TEXT NOT NULL,
                    contents BLOB NOT NULL, PRIMARY KEY(user_id, phase)
                );
                CREATE TABLE IF NOT EXISTS meals (
                    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    day TEXT NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL,
                    kcal REAL, protein REAL, fat REAL, carbs REAL, estimated INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(user_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS meals_by_day ON meals(user_id, day, message_id);
                CREATE TABLE IF NOT EXISTS meal_reminders (
                    user_id INTEGER NOT NULL, at TEXT NOT NULL, PRIMARY KEY(user_id, at)
                );
                CREATE TABLE IF NOT EXISTS meal_prompts (
                    user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, meal_id TEXT NOT NULL,
                    PRIMARY KEY(user_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS menus (user_id INTEGER PRIMARY KEY, contents TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, prompt TEXT NOT NULL, answer TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS conversations_by_user ON conversations(user_id, id);
                CREATE TABLE IF NOT EXISTS calendar_dialog (
                    scope TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_refs (
                    scope TEXT NOT NULL, message_id INTEGER NOT NULL, item TEXT NOT NULL,
                    PRIMARY KEY(scope,message_id)
                );
            """)
            for table, field in (("profiles", "local_enabled"), ("profiles", "alerts_paused"), ("tickets", "local_saved")):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if field not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
            for table, fields in (("tickets", ("place", "note")), ("local_events", ("location", "first_day", "last_day")),
                                  ("drafts", ("location",))):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                for field in fields:
                    if field not in columns:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT")
            if "blocks_time" not in {r[1] for r in connection.execute("PRAGMA table_info(local_events)")}:
                connection.execute("ALTER TABLE local_events ADD COLUMN blocks_time INTEGER NOT NULL DEFAULT 1")
            connection.commit()
            self._connection = connection
        return self._connection

    def save_draft(self, event: CalendarEvent) -> None:
        assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
        with self.db as db:
            db.execute("INSERT OR REPLACE INTO drafts(id,scope,title,start_at,end_at,location) VALUES (?,?,?,?,?,?)", (
                event.id, self.scope, event.title, int(event.start.timestamp()), int(event.end.timestamp()), event.location,
            ))

    def get_draft(self, event_id: str) -> CalendarEvent | None:
        row = self.db.execute("SELECT title, start_at, end_at,location FROM drafts WHERE scope=? AND id=?",
                              (self.scope, event_id)).fetchone()
        if row is None:
            return None
        title, start_ts, end_ts, location = row
        tz = self.settings.timezone
        return CalendarEvent(event_id, self.settings.calendar_id, title,
                             datetime.fromtimestamp(start_ts, tz), datetime.fromtimestamp(end_ts, tz), False, location)

    def dialog(self):
        row = self.db.execute("SELECT payload FROM calendar_dialog WHERE scope=?", (self.scope,)).fetchone()
        return json.loads(row[0]) if row else {}

    def set_dialog(self, data):
        with self.db as db:
            db.execute("INSERT OR REPLACE INTO calendar_dialog VALUES (?,?)", (self.scope, json.dumps(data, ensure_ascii=False)))

    def bind(self, ref, message=None):
        data = self.dialog()
        data["focus"] = ref
        self.set_dialog(data)
        if message is not None:
            pending = data.get("pending", {})
            key = pending.get("token") or pending.get("version")
            self.link({**ref, "proposal": key} if key else ref, message)

    def link(self, ref, message):
        with self.db as db:
            db.execute("INSERT OR REPLACE INTO message_refs VALUES (?,?,?)",
                       (self.scope, message.message_id, json.dumps(ref, ensure_ascii=False)))

    def clear_pending(self):
        data = self.dialog()
        pending = data.pop("pending", {})
        if pending.get("type") == "draft":
            self.remove_draft(pending["id"])
            if data.get("focus", {}).get("id") == pending["id"]:
                data.pop("focus")
        self.set_dialog(data)

    def pending(self, data):
        self.clear_pending()
        self.set_dialog({**self.dialog(), "pending": data})

    def forget(self):
        uid = self.settings.owner_telegram_id
        with self.db as db:
            db.execute("DELETE FROM conversations WHERE user_id=?", (uid,))
            db.execute("DELETE FROM ticket_prompts WHERE user_id=?", (uid,))
            db.execute("UPDATE ticket_intake SET asked_at=NULL WHERE user_id=?", (uid,))
            for table in ("message_refs", "calendar_dialog", "drafts"):
                db.execute(f"DELETE FROM {table} WHERE json_valid(scope) AND json_extract(scope, '$[0]')=?", (uid,))

    def reply_ref(self, message):
        if not message.reply_to_message:
            return None
        row = self.db.execute("SELECT item FROM message_refs WHERE scope=? AND message_id=?",
                              (self.scope, message.reply_to_message.message_id)).fetchone()
        if row:
            return json.loads(row[0])
        uid = self.settings.owner_telegram_id
        message_id = message.reply_to_message.message_id
        item = self.db.execute("SELECT id,title FROM tickets WHERE user_id=? AND (message_id=? OR id IN "
                               "(SELECT ticket_id FROM ticket_prompts WHERE user_id=? AND message_id=?))",
                               (uid, message_id, uid, message_id)).fetchone()
        if item:
            return {"kind": "ticket", "id": item[0], "title": item[1]}
        return None

    def remove_draft(self, event_id: str) -> None:
        with self.db as db:
            db.execute("DELETE FROM drafts WHERE scope=? AND id=?", (self.scope, event_id))

    def _delivery_scope(self, key: str) -> str:
        return f"untimed:{self.settings.owner_telegram_id}" if key.startswith("task-review:") else self.scope

    def was_sent(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM deliveries WHERE scope=? AND key=?",
                               (self._delivery_scope(key), key)).fetchone() is not None

    def mark_sent(self, key: str, now: datetime) -> None:
        with self.db as db:
            db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?)",
                       (self._delivery_scope(key), key, int(now.timestamp())))

    def prune(self, now: datetime) -> None:
        cutoff = int((now - timedelta(days=7)).timestamp())
        with self.db as db:
            db.execute("DELETE FROM drafts WHERE scope=? AND end_at < ?", (self.scope, cutoff))
            db.execute("DELETE FROM deliveries WHERE scope IN (?, ?) AND sent_at < ?",
                       (self.scope, self._delivery_scope("task-review:"), cutoff))

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None
