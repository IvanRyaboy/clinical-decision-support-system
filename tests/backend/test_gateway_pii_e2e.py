"""HTTP-уровень: fail-closed (503, текст никуда не уходит) и отсутствие text в URL."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.main import PII_BLOCKED_DETAIL
from services.gateway.app.main import app as gateway_app
from shared.settings import settings
from tests.conftest import auth_headers

NOTE = "Иванов И.И., кашель"
PATIENT = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def outgoing(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Ломает Presidio и перехватывает исходящие POST gateway (стек может быть поднят)."""
    sent: list[str] = []
    original_post = httpx.AsyncClient.post

    def broken() -> None:
        raise RuntimeError(f"simulated engine failure on: {NOTE}")

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_post(self, url, *args, **kwargs)
        sent.append(str(url))
        return httpx.Response(200, json={}, request=httpx.Request("POST", "http://mock"))

    async def fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await self.request("GET", url, *args, **kwargs)
        return httpx.Response(200, json={}, request=httpx.Request("GET", "http://mock"))

    monkeypatch.setattr("services.gateway.app.pii._get_engines", broken)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(settings, "generate_mode", "template")
    return sent


@pytest.mark.parametrize("path", ["/recommend", "/recommend/stream"])
async def test_masking_failure_returns_503(outgoing: list[str], path: str) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            path, headers=auth_headers(), json={"patient_id": PATIENT, "text": NOTE}
        )
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"  # не SSE
    assert response.json() == {"detail": PII_BLOCKED_DETAIL}
    assert outgoing == []


@pytest.mark.parametrize("path", ["/recommend", "/recommend/stream"])
async def test_get_with_text_in_url_is_gone(path: str) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            path, headers=auth_headers(), params={"patient_id": PATIENT, "text": NOTE}
        )
    assert response.status_code == 405


def test_no_route_takes_text_from_url() -> None:
    in_url = [
        (path, method, parameter["name"])
        for path, operations in gateway_app.openapi()["paths"].items()
        for method, operation in operations.items()
        for parameter in operation.get("parameters", [])
        if parameter["name"] == "text"
    ]
    assert in_url == []
