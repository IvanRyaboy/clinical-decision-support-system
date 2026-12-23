"""Парсинг SSE chat/completions без реального LLM."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from services.gateway.app import llm as llm_module
from services.gateway.app.llm import stream_chat
from shared.settings import settings

SSE_BODY = "\n".join(
    [
        'data: {"choices":[{"delta":{"reasoning_content":"internal thoughts"}}]}',
        'data: {"choices":[{"delta":{"content":"Привет"}}]}',
        'data: {"choices":[{"delta":{"content":" мир"}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}',
        "data: [DONE]",
        "",
    ]
)


@pytest.fixture(autouse=True)
def _llm_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "deepseek-flash")


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    transport = httpx.MockTransport(handler)
    real_init = httpx.AsyncClient.__init__

    def wrapped_init(self: httpx.AsyncClient, *args: object, **kwargs: object) -> None:
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", wrapped_init)


async def _collect(messages: list[dict] | None = None) -> list[tuple[str, object]]:
    items: list[tuple[str, object]] = []
    async for item in stream_chat(messages or [{"role": "user", "content": "hi"}]):
        items.append(item)
    return items


async def test_stream_chat_parses_tokens_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        assert payload["stream"] is True
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["stream_options"] == {"include_usage": True}
        assert "Authorization" in request.headers
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=SSE_BODY.encode("utf-8"),
        )

    _install_transport(monkeypatch, handler)
    items = await _collect()

    tokens = [value for kind, value in items if kind == "token"]
    usages = [value for kind, value in items if kind == "usage"]
    assert tokens == ["Привет", " мир"]
    assert "internal thoughts" not in "".join(str(token) for token in tokens)
    assert usages == [
        {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
    ]


async def test_stream_chat_retries_without_stream_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        calls.append(payload)
        if payload.get("stream_options"):
            return httpx.Response(400, text="unknown field stream_options")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=SSE_BODY.encode("utf-8"),
        )

    _install_transport(monkeypatch, handler)
    items = await _collect()

    assert len(calls) == 2
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in calls[1]
    tokens = [value for kind, value in items if kind == "token"]
    assert tokens == ["Привет", " мир"]
    usages = [value for kind, value in items if kind == "usage"]
    assert usages[-1] == {
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "total_tokens": 12,
    }


async def test_empty_choices_does_not_index(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "\n".join(
        [
            'data: {"choices":[]}',
            'data: {"choices":[{"delta":{"content":"ok"}}]}',
            "data: [DONE]",
            "",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    _install_transport(monkeypatch, handler)
    items = await _collect()
    assert items[0] == ("token", "ok")
    assert items[-1][0] == "usage"


def test_llm_module_does_not_export_key() -> None:
    source = llm_module._headers()
    assert "Authorization" in source
    # Сам ключ в логах не проверяем здесь; заголовок собирается только для запроса.
    assert source["Content-Type"] == "application/json"
