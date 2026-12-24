"""Unit-тесты JWT-зависимости gateway без сети и без LLM."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from jose import jwt

from services.ehr_connector.app import main as ehr
from services.gateway.app.graph import graph
from services.gateway.app.main import app as gateway_app
from shared.auth_dep import get_current_user, get_current_user_with_token
from shared.schemas import CurrentUser
from shared.settings import settings
from tests.conftest import auth_headers, make_access_token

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
    }
]
RULE_HITS = [
    {
        "rule_id": "fever-derived",
        "severity": "info",
        "explanation": "fever derived",
        "supporting_facts": [],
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
    if "/extract" in url:
        return {"request_id": str(uuid4()), "facts": EXTRACT_FACTS, "model": "stub-extraction"}
    if "/evaluate" in url:
        return {"request_id": str(uuid4()), "hits": RULE_HITS}
    if "/search" in url:
        return {"request_id": str(uuid4()), "chunks": []}
    if "/event" in url:
        return {
            "id": 1,
            "actor_id": "user-1",
            "service": "gateway",
            "action": "recommendation_completed",
        }
    raise AssertionError(f"Unexpected upstream URL in mock: {url}")


@pytest.fixture(autouse=True)
def _auth_and_template(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "generate_mode", "template")


@pytest.fixture
def mock_upstreams(monkeypatch: pytest.MonkeyPatch) -> None:
    original_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        url_str = str(url)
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


def test_get_current_user_accepts_valid_token() -> None:
    token = make_access_token("user-42", "doc@clinic.test")
    user = get_current_user(authorization=f"Bearer {token}")
    assert isinstance(user, CurrentUser)
    assert user.user_id == "user-42"
    assert user.email == "doc@clinic.test"
    assert user.exp is not None


def test_get_current_user_reads_sub_claim() -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "sub-user",
            "email": "sub@clinic.test",
            "exp": now + timedelta(hours=1),
        },
        settings.jwt_secret,
        algorithm="HS256",
    )
    user = get_current_user(authorization=f"Bearer {token}")
    assert user.user_id == "sub-user"
    assert user.email == "sub@clinic.test"


def test_get_current_user_rejects_invalid_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        get_current_user(authorization="Bearer not-a-jwt")
    assert exc_info.value.status_code == 401


def test_get_current_user_rejects_missing_header() -> None:
    with pytest.raises(HTTPException) as exc_info:
        get_current_user(authorization=None)
    assert exc_info.value.status_code == 401


def test_get_current_user_anonymous_when_auth_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    user = get_current_user(authorization=None)
    assert user.user_id == "anonymous"
    assert user.email == "anonymous@local"


async def test_recommend_without_token_is_401(mock_upstreams: None) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/recommend",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
        )
    assert response.status_code == 401


async def test_recommend_stream_without_token_is_401(mock_upstreams: None) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/recommend/stream",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
        )
    assert response.status_code == 401


async def test_recommend_with_bearer_is_200(mock_upstreams: None) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/recommend",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
            headers=auth_headers("user-1", "user@test.com"),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["facts"]


def test_get_current_user_with_token_keeps_raw_header() -> None:
    header = f"Bearer {make_access_token('user-42', 'doc@clinic.test')}"
    user, raw = get_current_user_with_token(authorization=header)
    assert (user.user_id, raw) == ("user-42", header)


@pytest.mark.parametrize("path", ["/recommend", "/recommend/stream"])
async def test_gateway_forwards_authorization_to_ehr(
    mock_upstreams: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Запрос к настоящему ehr_connector: без токена врача он ответил бы 401."""
    patients, default = ehr.load_registry(ehr.resolve_patients_path())
    monkeypatch.setattr(ehr.app.state, "patients", patients, raising=False)
    monkeypatch.setattr(ehr.app.state, "default_patient", default, raising=False)
    mocked_get = httpx.AsyncClient.get
    calls: list[tuple[Any, int]] = []

    async def via_real_ehr(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await mocked_get(self, url, *args, **kwargs)
        async with AsyncClient(transport=ASGITransport(app=ehr.app), base_url="http://ehr") as c:
            response = await c.get(httpx.URL(str(url)).path, headers=kwargs.get("headers"))
        response.request = httpx.Request("GET", str(url))
        calls.append((kwargs.get("headers"), response.status_code))
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", via_real_ehr)
    headers = auth_headers()
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            path, json={"patient_id": PATIENT_ID, "text": "кашель"}, headers=headers
        )
    assert response.status_code == 200
    assert calls == [(headers, 200)]

    # Токен не должен оставаться в checkpointer (он живёт дольше запроса).
    saver = graph.checkpointer
    dump = repr((saver.storage, saver.writes, saver.blobs))
    if path == "/recommend":
        request_id = str(response.json().get("request_id") or "")
        assert request_id, response.json()
        assert request_id in dump
    assert headers["Authorization"].removeprefix("Bearer ") not in dump


async def test_health_stays_open() -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/recommend", "/recommend/stream"])
async def test_gateway_forwards_authorization_to_extraction(
    mock_upstreams: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    mocked_post = httpx.AsyncClient.post
    seen: list[dict[str, str] | None] = []

    async def spy_extract(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/extract" in str(url) and not isinstance(
            getattr(self, "_transport", None), ASGITransport
        ):
            seen.append(kwargs.get("headers"))
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", spy_extract)
    headers = auth_headers()
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            path, json={"patient_id": PATIENT_ID, "text": "кашель"}, headers=headers
        )
    assert response.status_code == 200
    assert seen == [headers]


async def test_recommend_events_no_accumulation(
    mock_upstreams: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повторный /recommend того же пациента не склеивает events прошлого прогона."""
    mocked_post = httpx.AsyncClient.post
    audit_payloads: list[dict[str, Any]] = []

    async def spy_audit(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if str(url).endswith("/event") and not isinstance(
            getattr(self, "_transport", None), ASGITransport
        ):
            audit_payloads.append(kwargs["json"])
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", spy_audit)
    headers = auth_headers()
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(
            "/recommend",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
            headers=headers,
        )
        second = await client.post(
            "/recommend",
            json={"patient_id": PATIENT_ID, "text": "температура 38.5"},
            headers=headers,
        )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["request_id"] != second.json()["request_id"]
    assert len(audit_payloads) == 2
    events_a = list((audit_payloads[0].get("payload") or {}).get("events") or [])
    events_b = list((audit_payloads[1].get("payload") or {}).get("events") or [])
    assert events_a
    assert events_b
    assert events_b.count("extract") == 1
    assert len(events_b) == len(events_a)
    assert audit_payloads[1]["payload"]["request_id"] == second.json()["request_id"]
    assert audit_payloads[0]["actor_id"] == "user-1"
