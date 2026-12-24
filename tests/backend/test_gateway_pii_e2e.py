"""HTTP-уровень fail-closed: все три пути gateway отвечают 503 и никуда не отправляют текст."""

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
    monkeypatch.setattr(gateway_app.state, "extraction", None, raising=False)
    monkeypatch.setattr(gateway_app.state, "rules", None, raising=False)
    monkeypatch.setattr(settings, "generate_mode", "template")
    return sent


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/recommend"), ("GET", "/recommend"), ("GET", "/recommend/stream")],
)
async def test_masking_failure_returns_503(outgoing: list[str], method: str, path: str) -> None:
    payload = {"patient_id": PATIENT, "text": NOTE}
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(
            method,
            path,
            headers=auth_headers(),
            **({"json": payload} if method == "POST" else {"params": payload}),
        )
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"  # не SSE
    assert response.json() == {"detail": PII_BLOCKED_DETAIL}
    assert outgoing == []
