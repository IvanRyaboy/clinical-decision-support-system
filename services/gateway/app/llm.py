"""HTTP-клиент генерации: OpenAI-совместимый chat/completions через httpx."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import structlog

from shared.settings import settings

log = structlog.get_logger()


class LLMError(RuntimeError):
    pass


def _endpoint() -> str:
    # settings.llm_base_url должен быть OpenAI-совместимым base (обычно с /v1)
    return settings.llm_base_url.rstrip("/") + "/chat/completions"


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.deepseek_api_key}",
        "Content-Type": "application/json",
    }


def _normalize_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "prompt_tokens": int(raw.get("prompt_tokens") or 0),
        "completion_tokens": int(raw.get("completion_tokens") or 0),
        "total_tokens": int(raw.get("total_tokens") or 0),
    }


async def complete_chat(
    messages: list[dict], temperature: float = 0.2
) -> tuple[str, dict | None]:
    """Non-stream вызов. Возвращает (text, usage). Бросает LLMError."""
    if not settings.deepseek_api_key:
        raise LLMError("DEEPSEEK_API_KEY not configured")
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "stream": False,
        "temperature": temperature,
        "thinking": {"type": "disabled"},
    }
    timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(_endpoint(), headers=_headers(), json=payload)
        if r.status_code >= 400:
            raise LLMError(f"LLM complete {r.status_code}: {r.text[:300]}")
        data = r.json()
    try:
        text = data["choices"][0]["message"]["content"] or ""
    except Exception as e:
        raise LLMError(f"unexpected complete response: {e}") from e
    usage = _normalize_usage(data.get("usage"))
    return text, usage


async def _stream_chat_once(
    messages: list[dict],
    temperature: float,
    *,
    include_stream_options: bool,
) -> AsyncIterator[tuple[str, Any]]:
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "stream": True,
        "temperature": temperature,
        "thinking": {"type": "disabled"},
    }
    if include_stream_options:
        payload["stream_options"] = {"include_usage": True}
    timeout = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", _endpoint(), headers=_headers(), json=payload) as r:
            if r.status_code >= 400:
                body = await r.aread()
                raise LLMError(f"LLM stream {r.status_code}: {body[:300]!r}")
            usage: dict[str, int] | None = None
            async for line in r.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    # usage-чанк: choices=[] и есть usage
                    parsed = _normalize_usage(chunk.get("usage"))
                    if parsed:
                        usage = parsed
                    continue
                delta = choices[0].get("delta") or {}
                # игнорируем delta.reasoning_content — берём только content
                content = delta.get("content")
                if content:
                    yield ("token", content)
            yield ("usage", usage)


async def stream_chat(
    messages: list[dict], temperature: float = 0.2
) -> AsyncIterator[tuple[str, Any]]:
    """
    Async-генератор. yield-ит ("token", str) и в конце ("usage", dict|None).
    Бросает LLMError при ошибке до первого токена.
    ТОЛЬКО delta.content — reasoning_content игнорировать.
    Обрабатывать чанк с choices=[] (usage) без обращения к choices[0].
    """
    if not settings.deepseek_api_key:
        raise LLMError("DEEPSEEK_API_KEY not configured")

    emitted_token = False
    try:
        async for kind, value in _stream_chat_once(
            messages, temperature, include_stream_options=True
        ):
            if kind == "token":
                emitted_token = True
            yield (kind, value)
        return
    except LLMError as exc:
        if emitted_token or "stream_options" not in str(exc):
            raise
        log.warning("llm_stream_options_unsupported", error=str(exc)[:300])

    async for item in _stream_chat_once(
        messages, temperature, include_stream_options=False
    ):
        yield item
