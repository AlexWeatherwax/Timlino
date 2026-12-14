"""Подключение Google в браузере с возвратом в исходный личный чат Telegram."""

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass
from html import escape
from time import monotonic

from aiohttp import web
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from .config import Settings
from .errors import CalendarAuthError, ConfigError
from .google_credentials import SCOPES

LOGGER = logging.getLogger(__name__)
EXPIRED = "Ссылка истекла или уже использована. Открой /connect в своём чате с ботом."


@dataclass
class Login:
    flow: Flow
    state: str
    expires: float
    code: str = ""
    proof: str = ""


class WebAuth:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.logins: dict[int, Login] = {}
        self.runner: web.AppRunner | None = None

    def _config(self) -> dict:
        try:
            config = json.loads(self.settings.web_credentials_file.read_text(encoding="utf-8"))
            web_client = config["web"]
            if not all(web_client.get(k) for k in ("client_id", "client_secret", "auth_uri", "token_uri")):
                raise ValueError
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ConfigError("Для /connect нужен файл GOOGLE_WEB_CREDENTIALS_FILE типа Web application.") from exc
        return config

    def _expire(self) -> None:
        now = monotonic()
        for uid in [uid for uid, login in self.logins.items() if login.expires <= now]:
            self.cancel(uid)

    def cancel(self, user_id: int) -> None:
        login = self.logins.pop(user_id, None)
        if login:
            login.flow.oauth2session.close()

    def begin(self, user_id: int) -> str:
        self._expire()
        self.cancel(user_id)
        flow = Flow.from_client_config(self._config(), SCOPES, redirect_uri=self.settings.oauth_redirect_uri,
                                       autogenerate_code_verifier=True)
        url, state = flow.authorization_url(access_type="offline", prompt="consent select_account")
        self.logins[user_id] = Login(flow, state, monotonic() + 600)
        return url

    def receive(self, state: str, code: str, error: str) -> str:
        self._expire()
        owner = next((uid for uid, item in self.logins.items() if item.state == state), None)
        if owner is None:
            raise CalendarAuthError(EXPIRED)
        login = self.logins[owner]
        if error or not code:
            self.cancel(owner)
            raise CalendarAuthError("Google не завершил подключение. Начать заново можно через /connect.")
        if login.code:
            if login.code != code:
                raise CalendarAuthError(EXPIRED)
        else:
            login.code = code
            login.proof = secrets.token_urlsafe(24)
        # Код Google остаётся в памяти сервера. В Telegram возвращается отдельное
        # одноразовое подтверждение, которое принимается только от автора /connect.
        return login.proof

    async def finish(self, user_id: int, proof: str) -> Credentials:
        self._expire()
        login = self.logins.get(user_id)
        if not login or not login.proof or not proof.isascii() or not secrets.compare_digest(login.proof, proof):
            raise CalendarAuthError(EXPIRED)
        del self.logins[user_id]

        def exchange():
            try:
                login.flow.fetch_token(code=login.code, timeout=self.settings.http_timeout_seconds)
                credentials = login.flow.credentials
                granted = credentials.granted_scopes
                if isinstance(granted, str):
                    granted = granted.split()
                if not credentials.refresh_token or (granted is not None and not set(SCOPES).issubset(granted)):
                    raise CalendarAuthError("Для календаря нужен длительный доступ к событиям. Повтори /connect.")
                return credentials
            except CalendarAuthError:
                raise
            except Exception as exc:
                LOGGER.warning("Обмен кода Google не завершён (%s)", type(exc).__name__)
                raise CalendarAuthError("Google не завершил вход. Повтори /connect.") from exc
            finally:
                login.flow.oauth2session.close()

        return await asyncio.to_thread(exchange)

    async def start(self, username: str) -> None:
        if not self.settings.oauth_redirect_uri:
            return
        self._config()

        async def callback(request: web.Request) -> web.Response:
            headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                       "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"}
            try:
                proof = self.receive(request.query.get("state", ""), request.query.get("code", ""),
                                     request.query.get("error", ""))
            except CalendarAuthError as exc:
                return web.Response(text=str(exc), status=400, headers=headers)
            link = escape(f"https://t.me/{username}?start=google_{proof}", quote=True)
            html = ('<!doctype html><html lang="ru"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>Подключение Google Календаря</title><h1>Остался один шаг</h1>'
                    '<p>Вернись в тот же аккаунт Telegram и нажми «Старт», чтобы подключить календарь.</p>'
                    f'<p><a rel="noreferrer" href="{link}">Завершить подключение в Telegram</a></p></html>')
            return web.Response(text=html, content_type="text/html", headers=headers)

        app = web.Application()
        app.router.add_get("/oauth/callback", callback, allow_head=False)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, "127.0.0.1", self.settings.oauth_listen_port).start()
        except OSError as exc:
            await self.stop()
            raise ConfigError("Не удалось открыть OAUTH_LISTEN_PORT на 127.0.0.1.") from exc

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        for uid in list(self.logins):
            self.cancel(uid)
