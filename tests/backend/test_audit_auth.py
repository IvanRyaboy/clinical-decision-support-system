"""Audit: Bearer JWT на /events и /event, фильтр по actor_id."""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from services.audit.app.main import app as audit_app
from shared.db import engine
from shared.settings import settings
from tests.conftest import auth_headers


@pytest.fixture(autouse=True)
def _auth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_required", True)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    # Engine создаётся при импорте; пул нельзя переиспользовать на новом event loop pytest-asyncio.
    await engine.dispose()
    transport = ASGITransport(app=audit_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    await engine.dispose()


def _event_body(actor_id: str, action: str = "probe") -> dict:
    return {
        "actor_id": actor_id,
        "service": "test",
        "action": action,
        "payload": {"nonce": uuid4().hex},
    }


async def test_events_unauthorized(client: AsyncClient) -> None:
    response = await client.get("/events")
    assert response.status_code == 401


async def test_events_authorized(client: AsyncClient) -> None:
    response = await client.get("/events", headers=auth_headers())
    assert response.status_code == 200
    assert isinstance(response.json(), list)


async def test_events_filtered_by_actor(client: AsyncClient) -> None:
    actor_a = f"actor-a-{uuid4().hex[:8]}"
    actor_b = f"actor-b-{uuid4().hex[:8]}"
    created_a = await client.post(
        "/event", json=_event_body(actor_a, "from-a"), headers=auth_headers(actor_a, "a@test.com")
    )
    created_b = await client.post(
        "/event", json=_event_body(actor_b, "from-b"), headers=auth_headers(actor_b, "b@test.com")
    )
    assert created_a.status_code == 200, created_a.text
    assert created_b.status_code == 200, created_b.text

    listed = await client.get(
        "/events", params={"limit": 50}, headers=auth_headers(actor_a, "a@test.com")
    )
    assert listed.status_code == 200
    events = listed.json()
    assert events
    assert all(event["actor_id"] == actor_a for event in events)
    assert any(event["action"] == "from-a" for event in events)
    assert all(event["actor_id"] != actor_b for event in events)
    assert all(event["action"] != "from-b" for event in events)


async def test_post_event_unauthorized(client: AsyncClient) -> None:
    response = await client.post("/event", json=_event_body("user-1"))
    assert response.status_code == 401


async def test_post_event_authorized(client: AsyncClient) -> None:
    actor_id = f"actor-{uuid4().hex[:8]}"
    response = await client.post(
        "/event",
        json=_event_body(actor_id, "created"),
        headers=auth_headers(actor_id, "doc@test.com"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["actor_id"] == actor_id
    assert body["action"] == "created"
    assert body["id"]


async def test_health_stays_open(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code in {200, 503}
