"""Локальная проверка JWT (gateway, ehr_connector): общий jwt_secret с identity, без сети."""

from __future__ import annotations

from fastapi import Header, HTTPException, status
from jose import JWTError, jwt

from shared.schemas import CurrentUser
from shared.settings import settings

ALGORITHM = "HS256"
_ANONYMOUS = CurrentUser(user_id="anonymous", email="anonymous@local")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _user_from_token(token: str) -> CurrentUser:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    except JWTError as exc:
        raise _unauthorized(f"Invalid token: {exc}") from exc
    # identity кладёт user_id в claim "sub"; "user_id" читаем на случай совместимости.
    user_id = payload.get("user_id") or payload.get("sub")
    email = payload.get("email")
    if not user_id or not email:
        raise _unauthorized("Token missing user_id/email")
    exp = payload.get("exp")
    return CurrentUser(
        user_id=str(user_id),
        email=str(email),
        exp=int(exp) if exp is not None else None,
    )


def get_current_user_with_token(
    authorization: str | None = Header(default=None),
) -> tuple[CurrentUser, str | None]:
    """Пользователь и исходный заголовок — чтобы передать его соседнему сервису."""
    return get_current_user(authorization), authorization


def get_current_user(authorization: str | None = Header(default=None)) -> CurrentUser:
    """Валидирует `Authorization: Bearer <jwt>`. При AUTH_REQUIRED=false пускает anonymous."""
    if not settings.auth_required:
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
            if token:
                try:
                    return _user_from_token(token)
                except HTTPException:
                    return _ANONYMOUS
        return _ANONYMOUS

    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("Missing or invalid Authorization header")
    token = authorization[7:].strip()
    if not token:
        raise _unauthorized("Missing or invalid Authorization header")
    return _user_from_token(token)
