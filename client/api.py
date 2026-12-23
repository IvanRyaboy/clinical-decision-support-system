"""Тонкая async-обёртка над HTTP API CDSS."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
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

# Loopback IPv4: на Windows PowerShell localhost сначала резолвится в ::1 (~21 с).
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8000"
DEFAULT_IDENTITY_URL = "http://127.0.0.1:8008"
IDENTITY_BASE_URL = os.environ.get("CLIENT_IDENTITY_URL", DEFAULT_IDENTITY_URL)
HEALTH_TIMEOUT_SECONDS = 3.0


class UnauthorizedError(Exception):
    """HTTP 401: токен отсутствует, истёк или недействителен."""


class CDSSApi:
    def __init__(
        self,
        base_url: str | None = None,
        identity_base_url: str | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("CLIENT_GATEWAY_URL") or DEFAULT_GATEWAY_URL
        ).rstrip("/")
        self.identity_base_url = (
            identity_base_url or os.environ.get("CLIENT_IDENTITY_URL") or DEFAULT_IDENTITY_URL
        ).rstrip("/")
        self._client = httpx.AsyncClient(timeout=60.0)
        self._token: str | None = None
        self._on_unauthorized: Callable[[], None] | None = None

    def set_token(self, token: str | None) -> None:
        self._token = token

    @property
    def token(self) -> str | None:
        return self._token

    def set_on_unauthorized(self, cb: Callable[[], None] | None) -> None:
        self._on_unauthorized = cb

    def _headers(self) -> dict[str, str]:
        if self._token:
            return {"Authorization": f"Bearer {self._token}"}
        return {}

    def _raise_unauthorized(self) -> None:
        if self._on_unauthorized is not None:
            self._on_unauthorized()
        raise UnauthorizedError("Unauthorized")

    def _check_unauthorized(self, response: httpx.Response) -> None:
        if response.status_code == 401:
            self._raise_unauthorized()

    def _url_for_port(self, port: int) -> str:
        parsed = urlparse(self.base_url)
        hostname = parsed.hostname or "127.0.0.1"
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
            response = await self._client.get(url, timeout=HEALTH_TIMEOUT_SECONDS)
            if response.status_code != 200:
                return service, False
            payload = response.json()
            return service, isinstance(payload, dict) and payload.get("status") == "ok"
        except (httpx.HTTPError, ValueError):
            return service, False

    async def health_all(self) -> dict[str, bool]:
        """Параллельно GET /health на портах 8000–8008. Без Authorization."""
        results = await asyncio.gather(
            *[self._check_health(service) for service in SERVICE_PORTS]
        )
        return dict(results)

    async def login(self, email: str, password: str) -> dict[str, Any]:
        response = await self._client.post(
            f"{self.identity_base_url}/auth/login",
            json={"email": email, "password": password},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Unexpected login response: {payload!r}")
        return payload

    async def register(
        self, email: str, password: str, full_name: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"email": email, "password": password}
        if full_name:
            body["full_name"] = full_name
        response = await self._client.post(
            f"{self.identity_base_url}/auth/register",
            json=body,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Unexpected register response: {payload!r}")
        return payload

    async def me(self) -> dict[str, Any]:
        response = await self._client.get(
            f"{self.identity_base_url}/auth/me",
            headers=self._headers(),
        )
        if response.status_code == 401:
            raise UnauthorizedError("Unauthorized")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Unexpected me response: {payload!r}")
        return payload

    async def recommend(self, patient_id: str, text: str) -> dict[str, Any]:
        response = await self._client.post(
            f"{self.base_url}/recommend",
            json={"patient_id": patient_id, "text": text},
            headers=self._headers(),
        )
        self._check_unauthorized(response)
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
            headers=self._headers(),
        ) as event_source:
            status = event_source.response.status_code
            if status == 401:
                self._raise_unauthorized()
            if status >= 400:
                event_source.response.raise_for_status()
            try:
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
            except httpx.HTTPStatusError as exc:
                if exc.response is not None and exc.response.status_code == 401:
                    if self._on_unauthorized is not None:
                        self._on_unauthorized()
                    return
                raise

    async def get_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        response = await self._client.get(
            f"{self._url_for_service('audit')}/events",
            params={"limit": limit},
            headers=self._headers(),
        )
        self._check_unauthorized(response)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError(f"Unexpected audit response: {payload!r}")
        return payload

    async def close(self) -> None:
        await self._client.aclose()
