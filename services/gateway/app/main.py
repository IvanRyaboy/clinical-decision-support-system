from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import TypeVar

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from shared.clients import make_client
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import (
    ExtractionRequest,
    ExtractionResult,
    HealthStatus,
    Recommendation,
    RecommendationRequest,
    RuleEvaluationRequest,
    RuleEvaluationResult,
)
from shared.settings import settings

SERVICE = "gateway"

T = TypeVar("T", bound=BaseModel)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.extraction = make_client(settings.extraction_url)
    app.state.rules = make_client(settings.rules_url)
    try:
        yield
    finally:
        await app.state.extraction.aclose()
        await app.state.rules.aclose()


configure_logging(SERVICE)
app = FastAPI(title="cdss-gateway", lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


async def _call(
    client: httpx.AsyncClient, path: str, request: BaseModel, result_model: type[T]
) -> T:
    """POST в соседний сервис (retry — в транспорте клиента); любые сбои -> 502."""
    try:
        response = await client.post(path, json=request.model_dump(mode="json"))
        response.raise_for_status()
        return result_model.model_validate(response.json())
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Upstream call {path} failed: {exc!r}") from exc


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.post("/recommend", response_model=Recommendation)
async def recommend(body: RecommendationRequest) -> Recommendation:
    extract_result = await _call(
        app.state.extraction,
        "/extract",
        ExtractionRequest(patient_id=body.patient_id, text=body.text),
        ExtractionResult,
    )
    rule_result = await _call(
        app.state.rules,
        "/evaluate",
        RuleEvaluationRequest(patient_id=body.patient_id, facts=extract_result.facts),
        RuleEvaluationResult,
    )
    return Recommendation(
        summary="Stub recommendation",
        facts=extract_result.facts,
        rule_hits=rule_result.hits,
        sources=[],
        requires_review=True,
        generated_at=datetime.now(timezone.utc),
    )
