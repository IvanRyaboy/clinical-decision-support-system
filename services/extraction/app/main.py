from fastapi import FastAPI

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import ClinicalFact, ExtractionRequest, ExtractionResult, HealthStatus

SERVICE = "extraction"

configure_logging(SERVICE)
app = FastAPI(title="cdss-extraction")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.post("/extract", response_model=ExtractionResult)
async def extract(body: ExtractionRequest) -> ExtractionResult:
    # Заглушка: реальная LLM подключается на следующих фазах.
    return ExtractionResult(
        facts=[
            ClinicalFact(
                entity="кашель", value="3 дня", assertion_status="present", confidence=0.9
            ),
            ClinicalFact(
                entity="лихорадка",
                value=38.5,
                unit="C",
                assertion_status="present",
                confidence=0.85,
            ),
        ],
        model="stub-extraction",
    )
