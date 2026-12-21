from fastapi import FastAPI

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, PolicyCheckRequest, PolicyCheckResult

SERVICE = "policy"

configure_logging(SERVICE)
app = FastAPI(title="cdss-policy")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.post("/check", response_model=PolicyCheckResult)
async def check(body: PolicyCheckRequest) -> PolicyCheckResult:
    return PolicyCheckResult(allowed=True, reason="stub")
