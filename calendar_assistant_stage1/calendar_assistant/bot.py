"""Telegram-интерфейс. Запуск: python -m calendar_assistant.bot."""

from __future__ import annotations

import argparse
import logging
import re
import sys
import traceback

from telegram import Update
from telegram.constants import ChatType
from telegram.error import Conflict, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

from .agenda import CalendarHandlers
from .config import Settings, load_settings
from .errors import ConfigError
from .service import AssistantService

LOGGER = logging.getLogger(__name__)


class PrivateLogFormatter(logging.Formatter):
    def format(self, record):
        return re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}", "[скрыто]", super().format(record))


async def identify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Вспомогательный режим: сообщает только ID того, кто сам написал боту."""
    if (
        update.effective_chat is not None
        and update.effective_chat.type == ChatType.PRIVATE
        and update.effective_user is not None
        and update.effective_message is not None
    ):
        await update.effective_message.reply_text(
            f"Твой Telegram user_id: {update.effective_user.id}\n\n"
            "Запиши его в OWNER_TELEGRAM_ID, останови этот режим через Ctrl+C "
            "и запусти бота без --identify.",
            parse_mode=None,
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # У Telegram URL включает bot token. Не выводим сырой NetworkError или
    # полную строку HTTP-запроса в логи; тип и позиции в коде оставляем.
    error = context.error
    if isinstance(error, Conflict):
        LOGGER.error("Telegram сообщил о другом получателе обновлений. Останавливаю этот экземпляр.")
        if context.application.running:
            context.application.stop_running()
        return
    if error is not None:
        frames = traceback.extract_tb(error.__traceback__)
        locations = " -> ".join(f"{frame.name}:{frame.lineno}" for frame in frames[-5:])
        LOGGER.error("Необработанная ошибка %s (%s)", type(error).__name__, locations)
    # Повторная отправка из error handler при ошибке Telegram может сама упасть.
    # Обработчики календаря отдельно сообщают владельцу о сбоях Google.


def build_application(settings: Settings, *, identify_only: bool = False) -> Application:
    builder = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .connect_timeout(10)
        .read_timeout(20)
    )
    if identify_only:
        application = builder.build()
        application.add_handler(CommandHandler(["start", "whoami"], identify))
    else:
        service = AssistantService(settings)
        application = (
            builder.concurrent_updates(8)
            .post_init(service.start)
            .post_stop(service.stop)
            .post_shutdown(service.stop)
            .build()
        )
        service.register(application)
    application.add_error_handler(on_error)
    return application


def main() -> None:
    parser = argparse.ArgumentParser(description="Личный Google Calendar в Telegram.")
    parser.add_argument("--identify", action="store_true", help="Узнать свой Telegram user_id.")
    arguments = parser.parse_args()

    handler = logging.StreamHandler()
    handler.setFormatter(PrivateLogFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    for name in ("httpx", "httpcore", "googleapiclient", "oauthlib", "requests_oauthlib"):
        logging.getLogger(name).setLevel(logging.WARNING)

    try:
        settings = load_settings()
        application = build_application(settings, identify_only=arguments.identify)
        LOGGER.info("Запускаю бот%s. Остановка: Ctrl+C.", " в режиме identify" if arguments.identify else "")
        # run_polling сам управляет event loop. asyncio.run здесь не нужен.
        application.run_polling(allowed_updates=["message"] if arguments.identify else ["message", "callback_query"])
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except TelegramError as exc:
        print(
            f"Не удалось работать с Telegram ({type(exc).__name__}). "
            "Проверь токен, сеть и отсутствие второй копии бота.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
