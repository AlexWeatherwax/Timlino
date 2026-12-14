"""Локальная авторизация: python -m calendar_assistant.auth."""

from __future__ import annotations

import argparse
import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

from .config import load_settings
from .errors import CalendarError, ConfigError
from .google_credentials import SCOPES, save_credentials


def main() -> None:
    parser = argparse.ArgumentParser(description="Авторизация личного Google Calendar.")
    parser.parse_args()
    try:
        settings = load_settings(require_bot=False, require_owner=False)
        try:
            client_config = json.loads(settings.credentials_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(
                "Не найден корректный credentials.json. Скачай OAuth client "
                "типа Desktop app и сохрани по пути GOOGLE_CREDENTIALS_FILE."
            ) from exc
        if not isinstance(client_config, dict) or "installed" not in client_config:
            raise ConfigError("Нужен OAuth client типа Desktop app (ключ installed в JSON).")

        flow = InstalledAppFlow.from_client_config(
            client_config, SCOPES, autogenerate_code_verifier=True
        )
        # Loopback-сервер доступен только на этом компьютере. port=0 выбирает
        # свободный порт; prompt=consent помогает получить refresh token повторно.
        credentials = flow.run_local_server(
            host="localhost",
            bind_addr="127.0.0.1",
            port=0,
            open_browser=True,
            timeout_seconds=180,
            prompt="consent",
            authorization_prompt_message="Открой ссылку на этом компьютере:\n{url}",
            success_message="Авторизация завершена. Можно закрыть эту вкладку.",
        )
        if not credentials.refresh_token:
            raise CalendarError(
                "Google не выдал refresh token. Повтори вход и проверь согласие "
                "на доступ к календарю выбранного аккаунта."
            )
        if credentials.granted_scopes is not None and not set(SCOPES).issubset(
            credentials.granted_scopes
        ):
            raise CalendarError("Доступ к событиям не предоставлен. Повтори авторизацию.")
        save_credentials(credentials, settings.token_file)
    except (CalendarError, ConfigError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("Авторизация прервана.", file=sys.stderr)
        raise SystemExit(130) from None
    except Exception as exc:
        # OAuth-ошибка может включать URL с кодом. В терминал выводим тип,
        # а не сырой ответ с чувствительными параметрами.
        print(
            f"Авторизация не завершена ({type(exc).__name__}). Проверь сеть, "
            "настройки OAuth и заверши вход в течение трёх минут.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    print("Google Calendar подключён. Токен сохранён локально.")
    print("Запуск бота: python -m calendar_assistant.bot")


if __name__ == "__main__":
    main()
