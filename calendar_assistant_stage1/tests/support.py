from pathlib import Path
from zoneinfo import ZoneInfo

from calendar_assistant.config import Settings


def settings() -> Settings:
    # Это искусственные значения. Тесты не вызывают Telegram или Google по сети.
    return Settings(
        telegram_bot_token="123456:TEST_TOKEN_NOT_REAL",
        owner_telegram_id=10001,
        timezone=ZoneInfo("Europe/Moscow"),
        calendar_id="primary",
        credentials_file=Path("unused-credentials.json"),
        token_file=Path("unused-token.json"),
        http_timeout_seconds=20,
    )


def raw_event(event_id: str = "meeting-1") -> dict:
    return {
        "id": event_id,
        "summary": "Обсуждение проекта",
        "start": {"dateTime": "2026-12-07T10:00:00+03:00"},
        "end": {"dateTime": "2026-12-07T11:00:00+03:00"},
    }
