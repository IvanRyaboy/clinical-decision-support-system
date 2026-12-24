from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Header, HTTPException, Request, status
from jose import JWTError, jwt
from passlib.context import CryptContext

from shared.settings import settings

ALGORITHM = "HS256"
ACCESS_TOKEN_TTL = timedelta(hours=24)

_pwd_context = CryptContext(schemes=["argon2"], deprecated="auto")


def normalize_email(email: str) -> str:
    """Единый вид email для регистрации, входа и CLI create_user."""
    return email.strip().lower()


def hash_password(password: str) -> str:
    return _pwd_context.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return _pwd_context.verify(password, hashed_password)


def create_access_token(user_id: str, email: str) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": user_id,
        "email": email,
        "iat": now,
        "exp": now + ACCESS_TOKEN_TTL,
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> dict[str, Any]:
    """Декодирует и валидирует JWT (подпись, exp). Бросает jose.JWTError."""
    return jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])


def get_current_user(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Dependency: валидирует `Authorization: Bearer <token>`, возвращает payload токена.

    Отсутствующий/невалидный токен -> 401 (а не 422, как было бы с Header(...)).
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not authorization:
        raise unauthorized
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise unauthorized
    try:
        payload = decode_token(token.strip())
    except JWTError:
        raise unauthorized from None
    if "sub" not in payload:
        raise unauthorized
    request.state.user_id = payload["sub"]
    return payload
