import structlog
from fastapi import Depends, FastAPI, HTTPException

from services.extraction.app.agent import LLMError, extract_facts
from services.extraction.app.canonical import apply_canonicalization
from shared.auth_dep import get_current_user
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import (
    ClinicalFact,
    CurrentUser,
    ExtractionRequest,
    ExtractionResult,
    HealthStatus,
)
from shared.settings import settings

SERVICE = "extraction"

configure_logging(SERVICE)
app = FastAPI(title="cdss-extraction")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)
log = structlog.get_logger()


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    if settings.extraction_mode == "llm":
        key_ok = bool(settings.deepseek_api_key)
        return HealthStatus(
            service=SERVICE,
            status="ok" if key_ok else "degraded",
            checks={"deepseek_key": key_ok},
        )
    return HealthStatus(service=SERVICE, status="ok", checks={})


def _stub_result() -> ExtractionResult:
    # Режим для dev без API-ключа: фиксированные факты.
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
        mode="stub",
        usage=None,
    )


@app.post("/extract", response_model=ExtractionResult)
async def extract(
    body: ExtractionRequest,
    user: CurrentUser = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> ExtractionResult:
    log.info("extract", user_id=user.user_id)
    if settings.extraction_mode == "stub":
        result = _stub_result()
        result.facts = apply_canonicalization(result.facts)
        return result

    if not settings.deepseek_api_key:
        raise HTTPException(status_code=503, detail="DEEPSEEK_API_KEY not configured")
    try:
        facts, usage = await extract_facts(body.text)
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    facts = apply_canonicalization(facts)
    return ExtractionResult(facts=facts, model=settings.llm_model, mode="llm", usage=usage)
