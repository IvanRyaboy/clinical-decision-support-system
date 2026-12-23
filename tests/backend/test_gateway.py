"""Smoke-тесты gateway без Docker: соседние сервисы мокаются через httpx.AsyncClient.post."""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.main import app as gateway_app
from shared.settings import settings
from tests.conftest import auth_headers

PATIENT_ID = "00000000-0000-0000-0000-000000000001"
EXTRACT_FACTS = [
    {
        "entity": "кашель",
        "value": "3 дня",
        "unit": None,
        "assertion_status": "present",
        "evidence_quote": None,
        "confidence": 0.9,
        "code": None,
        "code_system": None,
    },
    {
        "entity": "лихорадка",
        "value": 38.5,
        "unit": "C",
        "assertion_status": "present",
        "evidence_quote": None,
        "confidence": 0.85,
        "code": None,
        "code_system": None,
    },
]
RULE_HITS = [
    {
        "rule_id": "fever-derived",
        "severity": "info",
        "explanation": "Температура тела 38.5 °C ≥ 38.0 — выведена лихорадка",
        "supporting_facts": [EXTRACT_FACTS[1]],
    }
]


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "mock error",
                request=httpx.Request("POST", "http://mock"),
                response=httpx.Response(self.status_code),
            )

    def json(self) -> dict[str, Any]:
        return self._payload


def _payload_for(url: str) -> dict[str, Any]:
    if url.endswith("/extract") or "/extract" in url:
        return {"request_id": str(uuid4()), "facts": EXTRACT_FACTS, "model": "stub-extraction"}
    if url.endswith("/evaluate") or "/evaluate" in url:
        return {"request_id": str(uuid4()), "hits": RULE_HITS}
    if url.endswith("/search") or "/search" in url:
        return {"request_id": str(uuid4()), "chunks": []}
    if url.endswith("/event") or "/event" in url:
        return {
            "id": 1,
            "actor_id": "system",
            "service": "gateway",
            "action": "recommendation_completed",
        }
    raise AssertionError(f"Unexpected upstream URL in mock: {url}")


@pytest.fixture(autouse=True)
def template_generate_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unit-тесты gateway не ходят в LLM: шаблон фазы 3 остаётся детерминированным fallback.
    monkeypatch.setattr(settings, "generate_mode", "template")


@pytest.fixture
def mock_upstreams(monkeypatch: pytest.MonkeyPatch) -> None:
    original_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        url_str = str(url)
        # Клиент теста ходит в ASGI-приложение — его не перехватываем.
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_post(self, url, *args, **kwargs)
        return _FakeResponse(_payload_for(url_str))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    original_get = httpx.AsyncClient.get

    async def fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_get(self, url, *args, **kwargs)
        return _FakeResponse({"birthDate": "1980-01-01", "gender": "male"})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


@pytest.fixture
async def client(mock_upstreams: None):
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


async def test_recommend_endpoint(client: AsyncClient) -> None:
    response = await client.post(
        "/recommend",
        json={"patient_id": PATIENT_ID, "text": "кашель 3 дня, температура 38.5"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["facts"]
    assert body["rule_hits"]
    assert "Обнаружено клинических фактов:" in body["summary"]
