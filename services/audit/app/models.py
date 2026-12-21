from datetime import datetime, timezone

from sqlalchemy import JSON
from sqlmodel import Column, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AuditEvent(SQLModel, table=True):
    __tablename__ = "audit_event"

    id: int | None = Field(default=None, primary_key=True)
    timestamp: datetime = Field(default_factory=_utcnow)
    actor_id: str
    service: str
    action: str
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))
    prev_hash: str = "genesis"
    hash: str = ""
