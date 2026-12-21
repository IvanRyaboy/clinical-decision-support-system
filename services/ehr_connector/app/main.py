from fastapi import FastAPI

from shared.schemas import HealthStatus

app = FastAPI(title="cdss-ehr_connector")


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service="ehr_connector", status="ok", checks={})
