"""Unit-тесты CDSSApi: Bearer-заголовок и обработка 401 без GUI."""

from __future__ import annotations

import httpx
import pytest

from client.api import CDSSApi, UnauthorizedError


def _install_mock(api: CDSSApi, handler) -> None:
    api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)


async def test_recommend_sends_bearer_token() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("Authorization", "")
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            json={
                "summary": "ok",
                "facts": [],
                "rule_hits": [],
                "sources": [],
                "requires_review": True,
            },
        )

    api = CDSSApi()
    await api.close()
    _install_mock(api, handler)
    api.set_token("abc")
    try:
        payload = await api.recommend("00000000-0000-0000-0000-000000000001", "кашель")
    finally:
        await api.close()
    assert payload["summary"] == "ok"
    assert seen["path"] == "/recommend"
    assert seen["authorization"] == "Bearer abc"


async def test_recommend_401_calls_callback_and_raises() -> None:
    called = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Missing or invalid Authorization header"})

    def on_unauthorized() -> None:
        called["n"] += 1

    api = CDSSApi()
    await api.close()
    _install_mock(api, handler)
    api.set_token("expired")
    api.set_on_unauthorized(on_unauthorized)
    try:
        with pytest.raises(UnauthorizedError):
            await api.recommend("00000000-0000-0000-0000-000000000001", "кашель")
    finally:
        await api.close()
    assert called["n"] == 1


async def test_list_patients_sends_auth() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization", "")))
        return httpx.Response(200, json={"patients": [{"patient_id": "p-1"}]})

    api = CDSSApi()
    await api.close()
    _install_mock(api, handler)
    api.set_token("abc")
    try:
        patients = await api.list_patients()
    finally:
        await api.close()
    assert patients == [{"patient_id": "p-1"}]
    assert seen == [("/patients", "Bearer abc")]


async def test_list_patients_401_triggers_unauthorized() -> None:
    """Истёкший токен — это повторный вход, а не «реестр недоступен»."""
    called: list[int] = []
    api = CDSSApi()
    await api.close()
    _install_mock(api, lambda _: httpx.Response(401, json={"detail": "Invalid token"}))
    api.set_token("expired")
    api.set_on_unauthorized(lambda: called.append(1))
    try:
        with pytest.raises(UnauthorizedError):
            await api.list_patients()
    finally:
        await api.close()
    assert called == [1]


async def test_get_audit_events_sends_auth() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("Authorization", "")
        seen["path"] = request.url.path
        return httpx.Response(200, json=[{"id": 1, "actor_id": "user-1"}])

    api = CDSSApi()
    await api.close()
    _install_mock(api, handler)
    api.set_token("abc")
    try:
        events = await api.get_audit_events(50)
    finally:
        await api.close()
    assert events == [{"id": 1, "actor_id": "user-1"}]
    assert seen["path"] == "/events"
    assert seen["authorization"] == "Bearer abc"


async def test_get_audit_events_401() -> None:
    called = {"n": 0}

    def on_unauthorized() -> None:
        called["n"] += 1

    api = CDSSApi()
    await api.close()
    _install_mock(api, lambda _: httpx.Response(401, json={"detail": "Invalid token"}))
    api.set_token("expired")
    api.set_on_unauthorized(on_unauthorized)
    try:
        with pytest.raises(UnauthorizedError):
            await api.get_audit_events()
    finally:
        await api.close()
    assert called["n"] == 1


async def test_health_all_does_not_send_token() -> None:
    headers_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers_seen.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"service": "x", "status": "ok", "checks": {}})

    api = CDSSApi()
    await api.close()
    _install_mock(api, handler)
    api.set_token("abc")
    try:
        statuses = await api.health_all()
    finally:
        await api.close()
    assert all(statuses.values())
    assert headers_seen
    assert all(value == "" for value in headers_seen)
