from typing import Any

import structlog
from fastapi import Depends, FastAPI, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from services.identity.app.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    normalize_email,
    verify_password,
)
from services.identity.app.models import AppUser
from shared.db import check_db, get_session
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, LoginRequest, RegisterRequest, TokenResponse
from shared.settings import settings

SERVICE = "identity"

REGISTRATION_DISABLED_DETAIL = (
    "Registration is disabled. Use CLI: `docker compose run --rm identity python "
    "services/identity/scripts/create_user.py` or contact admin."
)

configure_logging(SERVICE)
log = structlog.get_logger()
app = FastAPI(title="cdss-identity")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


def _token_for(user: AppUser) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(str(user.id), user.email),
        user_id=str(user.id),
        email=user.email,
    )


@app.get("/health", response_model=HealthStatus)
async def health(response: Response) -> HealthStatus:
    db_ok = await check_db()
    if not db_ok:
        response.status_code = 503
    return HealthStatus(
        service=SERVICE, status="ok" if db_ok else "down", checks={"postgres": db_ok}
    )


@app.post("/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    session: AsyncSession = Depends(get_session),  # noqa: B008 — FastAPI Depends
) -> TokenResponse:
    if not settings.allow_registration:
        # Только домен: полный адрес того, кто пробует зарегистрироваться, в логи не попадает.
        _, at, domain = body.email.rpartition("@")
        log.warning("registration_blocked", email_domain=domain.strip().lower() if at else "?")
        raise HTTPException(status.HTTP_403_FORBIDDEN, REGISTRATION_DISABLED_DETAIL)

    email = normalize_email(body.email)
    existing = (await session.exec(select(AppUser).where(AppUser.email == email))).first()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")

    user = AppUser(
        email=email,
        hashed_password=await run_in_threadpool(hash_password, body.password),
        full_name=body.full_name,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:  # гонка двух одновременных регистраций
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered") from None
    await session.refresh(user)
    return _token_for(user)


@app.post("/auth/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    session: AsyncSession = Depends(get_session),  # noqa: B008 — FastAPI Depends
) -> TokenResponse:
    email = normalize_email(body.email)
    user = (await session.exec(select(AppUser).where(AppUser.email == email))).first()
    password_ok = bool(user) and await run_in_threadpool(
        verify_password,
        body.password,
        user.hashed_password,  # type: ignore[union-attr]
    )
    if user is None or not password_ok or not user.is_active:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _token_for(user)


@app.get("/auth/me")
async def me(
    payload: dict[str, Any] = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> dict[str, str]:
    return {"user_id": payload["sub"], "email": payload.get("email", "")}
