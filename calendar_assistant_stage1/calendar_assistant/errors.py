"""Ошибки приложения с сообщениями, которые допустимо отправить владельцу."""


class ConfigError(RuntimeError):
    """Неполная или некорректная локальная конфигурация."""


class CalendarError(RuntimeError):
    """Базовая ошибка календаря. Её текст не содержит сырых ответов API."""


class CalendarAuthError(CalendarError):
    """Нужно повторно авторизовать Google-аккаунт."""


class CalendarUnavailableError(CalendarError):
    """Временная ошибка сети, квоты или сервиса."""


class CalendarPermissionError(CalendarError):
    """Нет доступа к календарю или неверно настроен Google Cloud."""


class CalendarDataError(CalendarError):
    """Ответ API нельзя безопасно представить как полное расписание."""
