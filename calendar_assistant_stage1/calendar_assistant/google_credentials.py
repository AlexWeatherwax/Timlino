"""Чтение, обновление и атомарное сохранение OAuth-токенов.

Интерактивного входа здесь нет. Его запускает только отдельный модуль auth.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .errors import CalendarAuthError, CalendarUnavailableError

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
REAUTHORIZE_MESSAGE = (
    "Нужно подключить Google Календарь. Отправь /connect."
)


def save_credentials(credentials: Credentials, destination: Path) -> None:
    """Записываем новый файл целиком и атомарно заменяем старый.

    Если процесс завершится во время записи, прежний token.json останется целым.
    mkstemp создаёт файл с правами 0600 на POSIX; права Windows задаются ACL.
    """
    temporary: Path | None = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, name = tempfile.mkstemp(
            prefix=".oauth-", suffix=".tmp", dir=destination.parent
        )
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(credentials.to_json())
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, destination)
        temporary = None
    except OSError as exc:
        raise CalendarAuthError(
            "Не удалось сохранить OAuth-токен. Проверь права на папку secrets."
        ) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def translate_refresh_error(error: RefreshError) -> CalendarAuthError | CalendarUnavailableError:
    # Повторный вход не исправляет временный сбой сервера авторизации.
    if getattr(error, "retryable", False):
        return CalendarUnavailableError(
            "Google временно не может обновить доступ. Попробуй немного позже."
        )
    return CalendarAuthError(REAUTHORIZE_MESSAGE)


def load_valid_credentials(token_file: Path, timeout_seconds: int, *, write: bool = False) -> Credentials:
    """Загружаем существующую авторизацию; при необходимости обновляем access token.

    В приложении этот вызов сериализован блокировкой GoogleCalendarClient,
    поэтому два Telegram-запроса не перезаписывают токен одновременно.
    """
    try:
        credentials = Credentials.from_authorized_user_file(str(token_file))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise CalendarAuthError(REAUTHORIZE_MESSAGE) from exc

    allowed = ["calendar.events", "calendar"]
    if not write:
        allowed.extend(["calendar.events.readonly", "calendar.readonly"])
    if not any(credentials.has_scopes([f"https://www.googleapis.com/auth/{scope}"]) for scope in allowed):
        raise CalendarAuthError(
            ("Для записи событий нужно разрешение calendar.events. " if write else "")
            + REAUTHORIZE_MESSAGE
        )

    if credentials.valid:
        return credentials
    if not credentials.refresh_token:
        raise CalendarAuthError(REAUTHORIZE_MESSAGE)

    request = Request()

    def request_with_timeout(*args: Any, **kwargs: Any) -> Any:
        # Timeout задаём самому HTTP-запросу: отмена asyncio.to_thread не
        # останавливает выполняющийся в другом потоке сетевой вызов.
        kwargs.setdefault("timeout", timeout_seconds)
        return request(*args, **kwargs)

    try:
        credentials.refresh(request_with_timeout)
    except RefreshError as exc:
        raise translate_refresh_error(exc) from exc
    except TransportError as exc:
        raise CalendarUnavailableError(
            "Не удалось связаться с Google для обновления доступа. Попробуй позже."
        ) from exc
    finally:
        request.session.close()

    save_credentials(credentials, token_file)
    return credentials
