import hmac
import logging
import secrets
from collections import OrderedDict

from fastapi import HTTPException, Request, status

from app.config import Settings

logger = logging.getLogger("app.routers.general")


class SessionStore:
    def __init__(self, max_sessions: int = 256):
        self._max_sessions = max_sessions
        self._sessions: OrderedDict[str, None] = OrderedDict()

    def create(self) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[token] = None
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        return token

    def is_valid(self, token: str | None) -> bool:
        if not token:
            return False
        matched = False
        for existing in list(self._sessions):
            if hmac.compare_digest(token, existing):
                matched = True
        if matched and token in self._sessions:
            self._sessions.move_to_end(token)
        return matched

    def revoke(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)


def is_valid_api_key(supplied: str, settings: Settings) -> bool:
    if settings.allow_insecure or settings.testing:
        return True
    expected = settings.bridge_api_key.get_secret_value()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def validate_api_key(request: Request, settings: Settings) -> None:
    if not is_valid_api_key(request.query_params.get("apikey", ""), settings):
        logger.warning("Acceso rechazado en %s: API key inválida", request.url.path)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key inválida")


def valid_login(username: str, password: str, settings: Settings) -> bool:
    if settings.allow_insecure or settings.testing:
        return True
    return hmac.compare_digest(username, settings.bridge_username) and hmac.compare_digest(
        password, settings.bridge_password.get_secret_value()
    )
