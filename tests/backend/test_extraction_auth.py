"""Extraction: Bearer JWT на POST /extract, /health открыт."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from services.extraction.app.main import app as extraction_app
from shared.settings import settings
from tests.conftest import auth_headers

PATIENT_ID = "00000000-0000-0000-0000-000000000001"
BODY = {"patient_id": PATIENT_ID, "text": "кашель"}


@pytest.fixture(autouse=True)
def _auth_and_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "extraction_mode", "stub")


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=extraction_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


async def test_extract_unauthorized(client: AsyncClient) -> None:
    response = await client.post("/extract", json=BODY)
    assert response.status_code == 401


async def test_extract_authorized(client: AsyncClient) -> None:
    response = await client.post("/extract", json=BODY, headers=auth_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "stub"
    assert body["model"] == "stub-extraction"
    assert len(body["facts"]) == 2


async def test_health_unauthorized_ok(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "extraction"
