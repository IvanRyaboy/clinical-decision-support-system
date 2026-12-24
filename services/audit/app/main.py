import hashlib
import json

from fastapi import Depends, FastAPI, Query, Response
from sqlalchemy import text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from services.audit.app.models import AuditEvent
from shared.db import check_db, get_session
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import AuditEventIn, AuditEventOut, HealthStatus

SERVICE = "audit"
# Ключ advisory-lock: сериализует запись событий, чтобы цепочка хэшей не ветвилась.
CHAIN_LOCK_KEY = 726_001

configure_logging(SERVICE)
app = FastAPI(title="cdss-audit")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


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
) -> AuditEventOut:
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


@app.get("/events", response_model=list[AuditEventOut])
async def list_events(
    limit: int = Query(default=50, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),  # noqa: B008 — FastAPI Depends
) -> list[AuditEventOut]:
    rows = (
        await session.exec(select(AuditEvent).order_by(col(AuditEvent.id).desc()).limit(limit))
    ).all()
    return [AuditEventOut.model_validate(row.model_dump()) for row in rows]
