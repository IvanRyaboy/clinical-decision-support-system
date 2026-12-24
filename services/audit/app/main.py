import hashlib
import json

import structlog
from fastapi import Depends, FastAPI, Query, Response
from sqlalchemy import text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from services.audit.app.models import AuditEvent
from shared.auth_dep import get_current_user
from shared.db import check_db, get_session
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import AuditEventIn, AuditEventOut, CurrentUser, HealthStatus

SERVICE = "audit"
# Ключ advisory-lock: сериализует запись событий, чтобы цепочка хэшей не ветвилась.
CHAIN_LOCK_KEY = 726_001

configure_logging(SERVICE)
app = FastAPI(title="cdss-audit")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)
log = structlog.get_logger()


@app.get("/health", response_model=HealthStatus)
async def health(response: Response) -> HealthStatus:
    db_ok = await check_db()
    if not db_ok:
        response.status_code = 503
    return HealthStatus(
        service=SERVICE, status="ok" if db_ok else "down", checks={"postgres": db_ok}
    )


@app.post("/event", response_model=AuditEventOut)
async def create_event(
    body: AuditEventIn,
    session: AsyncSession = Depends(get_session),  # noqa: B008 — FastAPI Depends
    user: CurrentUser = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> AuditEventOut:
    log.info("audit_event", user_id=user.user_id, action=body.action)
    # Блокировка живёт до конца транзакции (commit).
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CHAIN_LOCK_KEY})
    last = (
        await session.exec(select(AuditEvent).order_by(col(AuditEvent.id).desc()).limit(1))
    ).first()
    prev_hash = last.hash if last else "genesis"
    event_hash = hashlib.sha256(
        (prev_hash + json.dumps(body.payload, sort_keys=True)).encode()
    ).hexdigest()

    event = AuditEvent(
        actor_id=body.actor_id,
        service=body.service,
        action=body.action,
        payload=body.payload,
        prev_hash=prev_hash,
        hash=event_hash,
    )
    session.add(event)
    await session.commit()
    await session.refresh(event)
    return AuditEventOut.model_validate(event.model_dump())


async def _fetch_events(
    session: AsyncSession, limit: int, actor_id: str | None = None
) -> list[AuditEventOut]:
    stmt = select(AuditEvent).order_by(col(AuditEvent.id).desc()).limit(limit)
    if actor_id is not None:
        stmt = stmt.where(AuditEvent.actor_id == actor_id)
    rows = (await session.exec(stmt)).all()
    return [AuditEventOut.model_validate(row.model_dump()) for row in rows]


@app.get("/events", response_model=list[AuditEventOut])
async def list_events(
    limit: int = Query(default=50, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),  # noqa: B008 — FastAPI Depends
    user: CurrentUser = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> list[AuditEventOut]:
    # Пока нет ролей (11b OPA): врач видит только свои события.
    return await _fetch_events(session, limit=limit, actor_id=user.user_id)
