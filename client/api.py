"""Тонкая async-обёртка над HTTP API CDSS."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from httpx_sse import aconnect_sse

# Порядок совпадает с портами 8000–8008.
SERVICE_PORTS: dict[str, int] = {
    "gateway": 8000,
    "extraction": 8001,
    "rules": 8002,
    "retrieval": 8003,
    "terminology": 8004,
    "ehr_connector": 8005,
    "audit": 8006,
    "policy": 8007,
    "identity": 8008,
}


class CDSSApi:
    def __init__(self, base_url: str = "http://localhost:8000") -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=60.0)

    def _url_for_port(self, port: int) -> str:
        parsed = urlparse(self.base_url)
        hostname = parsed.hostname or "localhost"
        scheme = parsed.scheme or "http"
        netloc = f"{hostname}:{port}"
        return urlunparse((scheme, netloc, "", "", "", "")).rstrip("/")

    def _url_for_service(self, service: str) -> str:
        if service == "gateway":
            return self.base_url
        return self._url_for_port(SERVICE_PORTS[service])

    async def _check_health(self, service: str) -> tuple[str, bool]:
        url = f"{self._url_for_service(service)}/health"
        try:
            response = await self._client.get(url)
            if response.status_code != 200:
                return service, False
            payload = response.json()
            return service, isinstance(payload, dict) and payload.get("status") == "ok"
        except (httpx.HTTPError, ValueError):
            return service, False

    async def health_all(self) -> dict[str, bool]:
        """Параллельно GET /health на портах 8000–8008."""
        results = await asyncio.gather(
            *[self._check_health(service) for service in SERVICE_PORTS]
        )
        return dict(results)

    async def recommend(self, patient_id: str, text: str) -> dict[str, Any]:
        response = await self._client.post(
            f"{self.base_url}/recommend",
            json={"patient_id": patient_id, "text": text},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Unexpected recommend response: {payload!r}")
        return payload

    async def stream_recommend(
        self, patient_id: str, text: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Читает SSE GET /recommend/stream и отдаёт {event, data}."""
        params = {"patient_id": patient_id, "text": text}
        async with aconnect_sse(
            self._client,
            "GET",
            f"{self.base_url}/recommend/stream",
            params=params,
        ) as event_source:
            async for sse in event_source.aiter_sse():
                data: Any
                if sse.data:
                    try:
                        data = json.loads(sse.data)
                    except json.JSONDecodeError:
                        data = {"raw": sse.data}
                else:
                    data = {}
                if not isinstance(data, dict):
                    data = {"value": data}
                yield {"event": sse.event or "message", "data": data}

    async def get_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        response = await self._client.get(
            f"{self._url_for_service('audit')}/events",
            params={"limit": limit},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError(f"Unexpected audit response: {payload!r}")
        return payload

    async def close(self) -> None:
        await self._client.aclose()
