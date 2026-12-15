"""Конфигурация из переменных окружения и .env в корне проекта."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class Settings:
    telegram_bot_token: str
    owner_telegram_id: int | None
    timezone: ZoneInfo
    calendar_id: str
    credentials_file: Path
    token_file: Path
    http_timeout_seconds: int
    morning_time: time | None = time(8)
    exercise_times: tuple[time, ...] = (time(11), time(16))
    reminder_minutes: int = 15
    planning_start: time = time(9)
    planning_end: time = time(20)
    state_file: Path = PROJECT_ROOT / "secrets" / "assistant.sqlite3"
    web_credentials_file: Path = PROJECT_ROOT / "secrets" / "web-client.json"
    oauth_redirect_uri: str = ""
    oauth_listen_port: int = 8765
    local_mode: bool = False
    ai_model: str = "qwen3:8b"
    beta_mode: bool = False
    beta_allowed_ids: frozenset[int] = frozenset()
    beta_contact: str = ""
    beta_admin_id: int | None = None


def parse_clock(value: str) -> time:
    if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}", value.strip()):
        raise ValueError("Укажи время в формате ЧЧ:ММ.")
    hour, minute = value.split(":")
    try:
        return time(int(hour), int(minute))
    except ValueError as exc:
        raise ValueError("Укажи время от 00:00 до 23:59.") from exc


def beta_settings() -> tuple[bool, frozenset[int], str, int | None]:
    mode = os.environ.get("BETA_MODE", "0").strip()
    if mode not in {"0", "1"}:
        raise ConfigError("BETA_MODE должен быть 0 или 1.")
    raw = os.environ.get("BETA_ALLOWED_TELEGRAM_IDS", "").strip()
    pieces = [part.strip() for part in raw.split(",")] if raw else []
    if any(not re.fullmatch(r"[1-9][0-9]{0,15}", part) for part in pieces):
        raise ConfigError("В BETA_ALLOWED_TELEGRAM_IDS укажи положительные Telegram ID через запятую.")
    allowed = frozenset(map(int, pieces))
    if any(uid >= 2 ** 52 for uid in allowed):
        raise ConfigError("В BETA_ALLOWED_TELEGRAM_IDS есть ID вне диапазона Telegram.")
    if mode == "0" and allowed:
        raise ConfigError("Для списка BETA_ALLOWED_TELEGRAM_IDS включи BETA_MODE=1 или очисти список.")
    contact = os.environ.get("BETA_CONTACT", "").strip()
    if contact and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", contact):
        raise ConfigError("В BETA_CONTACT укажи публичное Telegram-имя для обращений, начиная с @.")
    admin = os.environ.get("BETA_ADMIN_TELEGRAM_ID", "").strip()
    if admin and (not re.fullmatch(r"[1-9][0-9]{0,15}", admin) or int(admin) >= 2 ** 52):
        raise ConfigError("BETA_ADMIN_TELEGRAM_ID должен быть положительным Telegram ID.")
    if admin and mode == "0":
        raise ConfigError("Для BETA_ADMIN_TELEGRAM_ID включи BETA_MODE=1 или очисти настройку.")
    if mode == "1" and not (admin or contact):
        raise ConfigError("Для закрытой беты укажи BETA_ADMIN_TELEGRAM_ID или публичный BETA_CONTACT.")
    return mode == "1", allowed, contact, int(admin) if admin else None


def load_settings(*, require_bot: bool = True, require_owner: bool = False) -> Settings:
    # Переменные процесса имеют приоритет: удобно при дальнейшем развёртывании.
    load_dotenv(PROJECT_ROOT / ".env", override=False)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if require_bot and (not token or token == "paste_your_bot_token_here"):
        raise ConfigError("Заполни TELEGRAM_BOT_TOKEN в .env.")

    owner_text = os.environ.get("OWNER_TELEGRAM_ID", "").strip()
    owner_id: int | None = None
    if owner_text:
        try:
            owner_id = int(owner_text)
        except ValueError as exc:
            raise ConfigError("OWNER_TELEGRAM_ID должен быть целым числом.") from exc
        if owner_id <= 0:
            raise ConfigError("OWNER_TELEGRAM_ID должен быть положительным user_id.")
    if require_owner and owner_id is None:
        raise ConfigError(
            "Заполни OWNER_TELEGRAM_ID. Узнать его можно командой "
            "python -m calendar_assistant.bot --identify."
        )

    try:
        user_timezone = ZoneInfo(os.environ.get("USER_TIMEZONE", "Europe/Moscow").strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            "Некорректный USER_TIMEZONE. Пример: Europe/Moscow. "
            "Убедись, что установлена зависимость tzdata."
        ) from exc

    try:
        timeout = int(os.environ.get("GOOGLE_HTTP_TIMEOUT_SECONDS", "20"))
    except ValueError as exc:
        raise ConfigError("GOOGLE_HTTP_TIMEOUT_SECONDS должен быть целым числом.") from exc
    if not 1 <= timeout <= 120:
        raise ConfigError("GOOGLE_HTTP_TIMEOUT_SECONDS должен быть от 1 до 120.")

    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID", "primary").strip()
    if not calendar_id:
        raise ConfigError("GOOGLE_CALENDAR_ID не может быть пустым.")

    def clock_setting(name: str, value: str) -> time:
        try:
            return parse_clock(value)
        except ValueError as exc:
            raise ConfigError(f"Проверь {name}. {exc}") from exc

    morning = os.environ.get("MORNING_TIME", "08:00").strip()
    exercises = os.environ.get("EXERCISE_TIMES", "11:00,16:00").strip()
    exercise_times = tuple(sorted({
        clock_setting("EXERCISE_TIMES", value) for value in exercises.split(",")
    })) if exercises else ()
    try:
        reminder_minutes = int(os.environ.get("EVENT_REMINDER_MINUTES", "15"))
    except ValueError as exc:
        raise ConfigError("EVENT_REMINDER_MINUTES должен быть целым числом.") from exc
    if not 0 <= reminder_minutes <= 1440:
        raise ConfigError("EVENT_REMINDER_MINUTES должен быть от 0 до 1440.")
    planning_start = clock_setting("PLANNING_START", os.environ.get("PLANNING_START", "09:00"))
    planning_end = clock_setting("PLANNING_END", os.environ.get("PLANNING_END", "20:00"))
    if planning_end <= planning_start:
        raise ConfigError("PLANNING_END должен быть позже PLANNING_START в пределах одного дня.")

    def project_path(variable: str, default: str) -> Path:
        value = os.environ.get(variable, default).strip()
        if not value:
            raise ConfigError(f"{variable} не может быть пустым.")
        path = Path(value).expanduser()
        # Относительный путь не зависит от того, из какой папки вызван модуль.
        return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()

    redirect = os.environ.get("GOOGLE_OAUTH_REDIRECT_URI", "").strip()
    if redirect:
        uri = urlsplit(redirect)
        local = uri.hostname in ("localhost", "127.0.0.1", "::1") and uri.scheme == "http"
        if (not uri.hostname or not (local or uri.scheme == "https") or
                uri.path != "/oauth/callback" or uri.query or uri.fragment or uri.username or uri.password):
            raise ConfigError("GOOGLE_OAUTH_REDIRECT_URI должен быть полным HTTPS-адресом /oauth/callback. "
                              "Для локальной проверки подходит http://localhost:8765/oauth/callback.")
    try:
        port = int(os.environ.get("OAUTH_LISTEN_PORT", "8765"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError as exc:
        raise ConfigError("OAUTH_LISTEN_PORT должен быть от 1 до 65535.") from exc

    beta_mode, beta_allowed_ids, beta_contact, beta_admin_id = beta_settings()
    return Settings(
        telegram_bot_token=token,
        owner_telegram_id=owner_id,
        timezone=user_timezone,
        calendar_id=calendar_id,
        credentials_file=project_path("GOOGLE_CREDENTIALS_FILE", "secrets/credentials.json"),
        token_file=project_path("GOOGLE_TOKEN_FILE", "secrets/token.json"),
        http_timeout_seconds=timeout,
        morning_time=clock_setting("MORNING_TIME", morning) if morning else None,
        exercise_times=exercise_times,
        reminder_minutes=reminder_minutes,
        planning_start=planning_start,
        planning_end=planning_end,
        state_file=project_path("ASSISTANT_STATE_FILE", "secrets/assistant.sqlite3"),
        web_credentials_file=project_path("GOOGLE_WEB_CREDENTIALS_FILE", "secrets/web-client.json"),
        oauth_redirect_uri=redirect,
        oauth_listen_port=port,
        ai_model=os.environ.get("OLLAMA_MODEL", "").strip() or "qwen3:8b",
        beta_mode=beta_mode,
        beta_allowed_ids=beta_allowed_ids,
        beta_contact=beta_contact,
        beta_admin_id=beta_admin_id,
    )
