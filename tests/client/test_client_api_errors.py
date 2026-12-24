"""CDSSApi: стрим через POST и ошибки с detail из JSON, без URL."""

from __future__ import annotations

import json

import httpx
import pytest

from client.api import APIError, CDSSApi, UnauthorizedError

PATIENT = "00000000-0000-0000-0000-000000000001"
NOTE = "Иванов Иван, кашель"
PII_DETAIL = "PII masking failed. Request blocked to protect personal data."


async def _mock_api(handler) -> CDSSApi:
    api = CDSSApi()
    await api.close()
    api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    return api


async def _drain_stream(api: CDSSApi) -> list[dict]:
    try:
        return [item async for item in api.stream_recommend(PATIENT, NOTE)]
    finally:
        await api.close()


async def test_stream_uses_post_with_text_in_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'event: token\ndata: {"text": "ok"}\n\nevent: done\ndata: {}\n\n',
        )

    events = await _drain_stream(await _mock_api(handler))
    assert [item["event"] for item in events] == ["token", "done"]
    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == "/recommend/stream"
    assert not request.url.query
    assert json.loads(request.content) == {"patient_id": PATIENT, "text": NOTE}


@pytest.mark.parametrize("stream", [False, True])
async def test_api_error_carries_detail_without_url(stream: bool) -> None:
    api = await _mock_api(lambda _: httpx.Response(503, json={"detail": PII_DETAIL}))
    with pytest.raises(APIError) as caught:
        if stream:
            await _drain_stream(api)
        else:
            await api.recommend(PATIENT, NOTE)
    await api.close()
    assert (caught.value.status_code, caught.value.detail) == (503, PII_DETAIL)
    message = str(caught.value)
    assert "http" not in message and "Иванов" not in message


async def test_stream_401_calls_callback_and_raises() -> None:
    api = await _mock_api(lambda _: httpx.Response(401, json={"detail": "expired"}))
    calls: list[int] = []
    api.set_on_unauthorized(lambda: calls.append(1))
    with pytest.raises(UnauthorizedError):
        await _drain_stream(api)
    assert calls == [1]


async def test_validation_error_detail_omits_input() -> None:
    """422 от FastAPI повторяет присланное в поле input — в сообщение оно не попадает."""
    errors = [{"loc": ["body", "patient_id"], "msg": "Input should be a valid UUID", "input": NOTE}]
    api = await _mock_api(lambda _: httpx.Response(422, json={"detail": errors}))
    with pytest.raises(APIError) as caught:
        await api.recommend("x", NOTE)
    await api.close()
    assert caught.value.detail == "body.patient_id: Input should be a valid UUID"


async def test_non_json_error_body() -> None:
    api = await _mock_api(lambda _: httpx.Response(500, text="Internal Server Error"))
    with pytest.raises(APIError) as caught:
        await api.get_audit_events()
    await api.close()
    assert (caught.value.status_code, caught.value.detail) == (500, "Internal Server Error")
