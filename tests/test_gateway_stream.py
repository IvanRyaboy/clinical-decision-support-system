"""SSE /recommend/stream без реального LLM."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.main import app as gateway_app
from shared.settings import settings
from tests.conftest import auth_headers

EXTRACT_FACTS = [
    {
        "entity": "кашель",
        "canonical_entity": "cough",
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
        "canonical_entity": "fever",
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
        "rule_id": "stub-fever-rule",
        "severity": "info",
        "explanation": "Stub rule: fever detected",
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
    if "/extract" in url:
        return {"request_id": str(uuid4()), "facts": EXTRACT_FACTS, "model": "stub-extraction"}
    if "/evaluate" in url:
        return {"request_id": str(uuid4()), "hits": RULE_HITS}
    if "/search" in url:
        return {"request_id": str(uuid4()), "chunks": []}
    if "/event" in url:
        return {
            "id": 1,
            "actor_id": "system",
            "service": "gateway",
            "action": "recommendation_completed",
        }
    raise AssertionError(f"Unexpected upstream URL in mock: {url}")


@pytest.fixture(autouse=True)
def _fast_template_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("services.gateway.app.graph.asyncio.sleep", _no_sleep)


@pytest.fixture
def mock_upstreams(monkeypatch: pytest.MonkeyPatch) -> None:
    original_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        url_str = str(url)
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_post(self, url, *args, **kwargs)
        return _FakeResponse(_payload_for(url_str))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


@pytest.fixture
async def client(mock_upstreams: None) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


def _parse_sse(lines: list[str]) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event: str | None = None
    current_data: dict[str, Any] | None = None
    for raw in lines:
        line = raw.strip("\r")
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload = json.loads(line.split(":", 1)[1].strip() or "{}")
            current_data = payload if isinstance(payload, dict) else {"value": payload}
        elif line == "":
            if current_event:
                events.append((current_event, current_data or {}))
            current_event = None
            current_data = None
    if current_event:
        events.append((current_event, current_data or {}))
    return events


async def _read_stream(client: AsyncClient) -> list[tuple[str, dict[str, Any]]]:
    lines: list[str] = []
    async with client.stream(
        "GET",
        "/recommend/stream",
        params={
            "patient_id": "00000000-0000-0000-0000-000000000001",
            "text": "кашель 3 дня, температура 38.5",
        },
        headers=auth_headers(),
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            lines.append(line)
    return _parse_sse(lines)


def _assert_stream_contract(events: list[tuple[str, dict[str, Any]]]) -> None:
    names = [name for name, _ in events]
    assert "error" not in names, events
    steps = [data.get("node") for name, data in events if name == "step"]
    assert steps[0] == "extract"
    assert "rules" in steps
    assert "retrieve" in steps
    assert "generate" in steps
    generate_at = next(
        i for i, (name, data) in enumerate(events) if name == "step" and data.get("node") == "generate"
    )
    token_indexes = [i for i, (name, _) in enumerate(events) if name == "token"]
    assert token_indexes, events
    assert generate_at < token_indexes[0]
    assert names[-1] == "done"
    assert all(i < names.index("done") for i in token_indexes)


async def test_stream_template_event_order(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    events = await _read_stream(client)
    _assert_stream_contract(events)
    tokens = [data.get("text", "") for name, data in events if name == "token"]
    summary = "".join(tokens)
    assert "Обнаружено фактов:" in summary
    done = events[-1][1]
    assert done["requires_review"] is False
    assert "request_id" in done


async def test_stream_llm_tokens_and_usage(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")

    async def fake_stream(messages: list[dict], temperature: float = 0.2):
        yield ("token", "Краткое ")
        yield ("token", "резюме.")
        yield (
            "usage",
            {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
        )

    monkeypatch.setattr("services.gateway.app.graph.stream_chat", fake_stream)
    events = await _read_stream(client)
    _assert_stream_contract(events)
    tokens = [data.get("text") for name, data in events if name == "token"]
    assert tokens == ["Краткое ", "резюме."]
    done = events[-1][1]
    assert done["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 3,
        "total_tokens": 14,
    }


def _live_gateway_url() -> str:
    if os.environ.get("GATEWAY_URL"):
        return os.environ["GATEWAY_URL"].rstrip("/")
    # docker compose run gateway: сам контейнер не слушает 8000, сервис доступен по имени.
    if Path("/.dockerenv").exists():
        return "http://gateway:8000"
    return "http://127.0.0.1:8000"


def _live_identity_url() -> str:
    if os.environ.get("IDENTITY_URL") and "identity:" not in os.environ.get("IDENTITY_URL", ""):
        return os.environ["IDENTITY_URL"].rstrip("/")
    if Path("/.dockerenv").exists():
        return "http://identity:8008"
    return "http://127.0.0.1:8008"


async def _live_access_token() -> str:
    email = f"stream-{uuid4().hex[:10]}@test.com"
    password = "verify123"
    identity = _live_identity_url()
    async with httpx.AsyncClient(timeout=15.0) as client:
        register = await client.post(
            f"{identity}/auth/register",
            json={"email": email, "password": password, "full_name": "Stream Test"},
        )
        assert register.status_code in (200, 201), register.text[:200]
        login = await client.post(
            f"{identity}/auth/login",
            json={"email": email, "password": password},
        )
        assert login.status_code == 200, login.text[:200]
        token = login.json().get("access_token")
        assert token
        return str(token)


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
async def test_recommend_stream_real_llm() -> None:
    timeout = httpx.Timeout(15.0)
    events: list[tuple[str, dict[str, Any]]] = []
    token = await _live_access_token()
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "GET",
            f"{_live_gateway_url()}/recommend/stream",
            params={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "кашель 3 дня, температура 38.5",
            },
            headers={"Authorization": f"Bearer {token}"},
        ) as response:
            assert response.status_code == 200
            lines: list[str] = []
            async for line in response.aiter_lines():
                lines.append(line)
    events = _parse_sse(lines)
    names = [name for name, _ in events]
    assert "error" not in names, events
    generate_at = next(
        i for i, (name, data) in enumerate(events) if name == "step" and data.get("node") == "generate"
    )
    token_indexes = [i for i, (name, _) in enumerate(events) if name == "token"]
    assert token_indexes
    assert generate_at < token_indexes[0]
    summary = "".join(str(data.get("text") or "") for name, data in events if name == "token")
    assert summary.strip()
    assert names[-1] == "done"
    usage = events[-1][1].get("usage")
    if usage:
        assert usage.get("prompt_tokens", 0) > 0
