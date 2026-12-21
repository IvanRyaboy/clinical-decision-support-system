from fastapi import FastAPI

from shared.schemas import HealthStatus

app = FastAPI(title="cdss-extraction")


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service="extraction", status="ok", checks={})
