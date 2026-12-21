import asyncio

import httpx


class RetryTransport(httpx.AsyncBaseTransport):
    """Транспорт с повтором запроса: ConnectError и ответы 5xx, exponential backoff."""

    def __init__(
        self,
        attempts: int = 3,
        backoff_base: float = 0.5,
        wrapped: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._attempts = attempts
        self._backoff_base = backoff_base
        self._wrapped = wrapped or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for attempt in range(1, self._attempts + 1):
            last = attempt == self._attempts
            try:
                response = await self._wrapped.handle_async_request(request)
            except httpx.ConnectError:
                if last:
                    raise
            else:
                if response.status_code < 500 or last:
                    return response
                await response.aclose()
            await asyncio.sleep(self._backoff_base * 2 ** (attempt - 1))
        raise RuntimeError("unreachable")  # pragma: no cover

    async def aclose(self) -> None:
        await self._wrapped.aclose()


def make_client(base_url: str, timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        transport=RetryTransport(attempts=3),
    )
