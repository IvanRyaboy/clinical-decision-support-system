from typing import Any

from fastapi import FastAPI

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus

SERVICE = "terminology"

configure_logging(SERVICE)
app = FastAPI(title="cdss-terminology")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.get("/lookup")
async def lookup(q: str) -> dict[str, Any]:
    return {"query": q, "results": []}
