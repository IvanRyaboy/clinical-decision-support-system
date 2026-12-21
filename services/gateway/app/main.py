import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, TypeVar
from uuid import UUID, uuid4

import httpx
import structlog
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from services.gateway.app.graph import graph, initial_state
from shared.clients import make_client
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import (
    AuditEventIn,
    ClinicalFact,
    ExtractionRequest,
    ExtractionResult,
    HealthStatus,
    Recommendation,
    RecommendationRequest,
    RuleEvaluationRequest,
    RuleEvaluationResult,
    RuleHit,
)
from shared.settings import settings

SERVICE = "gateway"

T = TypeVar("T", bound=BaseModel)

_NEXT_STEP_AFTER = {
    "node_extract": "rules",
    "node_retrieve": "generate",
}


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
log = structlog.get_logger()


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


def _thread_config(patient_id: str | UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(patient_id)}}


def recommendation_from_state(
    state: dict[str, Any], request_id: UUID | None = None
) -> Recommendation:
    retrieved = state.get("retrieved") or []
    sources = [str(chunk.get("source", "")) for chunk in retrieved if chunk.get("source")]
    return Recommendation(
        request_id=request_id or uuid4(),
        summary=state.get("summary") or "",
        facts=[ClinicalFact.model_validate(item) for item in state.get("facts") or []],
        rule_hits=[RuleHit.model_validate(item) for item in state.get("rule_hits") or []],
        sources=sources,
        requires_review=bool(state.get("requires_review")),
        generated_at=datetime.now(timezone.utc),
    )


async def emit_audit(patient_id: str, state: dict[str, Any]) -> None:
    """Пишет recommendation_completed; сбой audit не должен ломать ответ клиенту."""
    event = AuditEventIn(
        actor_id="system",
        service="gateway",
        action="recommendation_completed",
        payload={
            "patient_id": patient_id,
            "events": list(state.get("events") or []),
            "facts_count": len(state.get("facts") or []),
            "hits_count": len(state.get("rule_hits") or []),
        },
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{settings.audit_url}/event",
                json=event.model_dump(mode="json"),
            )
            response.raise_for_status()
    except Exception:
        log.exception("audit_emit_failed", patient_id=patient_id)


def _sse(event: str, data: dict[str, Any]) -> dict[str, str]:
    return {"event": event, "data": json.dumps(data, ensure_ascii=False)}


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.get("/recommend", response_model=Recommendation)
async def recommend_legacy(
    patient_id: UUID = Query(...),
    text: str = Query(...),
) -> Recommendation:
    """Старая ручная оркестрация extraction → rules, оставлена для сравнения."""
    extract_result = await _call(
        app.state.extraction,
        "/extract",
        ExtractionRequest(patient_id=patient_id, text=text),
        ExtractionResult,
    )
    rule_result = await _call(
        app.state.rules,
        "/evaluate",
        RuleEvaluationRequest(patient_id=patient_id, facts=extract_result.facts),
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


@app.post("/recommend", response_model=Recommendation)
async def recommend(body: RecommendationRequest) -> Recommendation:
    state_in = initial_state(body.patient_id, body.text)
    config = _thread_config(body.patient_id)
    try:
        final_state = await graph.ainvoke(state_in, config=config)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Recommendation graph failed: {exc!r}") from exc
    recommendation = recommendation_from_state(final_state)
    await emit_audit(str(body.patient_id), final_state)
    return recommendation


@app.get("/recommend/stream")
async def recommend_stream(
    patient_id: UUID = Query(...),
    text: str = Query(...),
) -> EventSourceResponse:
    async def event_stream() -> AsyncIterator[dict[str, str]]:
        request_id = uuid4()
        state_in = initial_state(patient_id, text)
        config = _thread_config(patient_id)
        merged: dict[str, Any] = dict(state_in)
        try:
            yield _sse("step", {"node": "extract"})
            async for update in graph.astream(state_in, config=config, stream_mode="updates"):
                if not isinstance(update, dict):
                    continue
                for node_name, node_update in update.items():
                    if isinstance(node_update, dict):
                        merged.update(node_update)
                    next_step = _NEXT_STEP_AFTER.get(node_name)
                    if node_name == "node_evaluate_rules":
                        # conditional_retrieve не стримим: сразу следующий рабочий шаг.
                        if merged.get("rule_hits") or len(merged.get("facts") or []) > 0:
                            next_step = "retrieve"
                        else:
                            next_step = "generate"
                    if next_step:
                        yield _sse("step", {"node": next_step})

            snapshot = await graph.aget_state(config)
            if snapshot and snapshot.values:
                merged.update(snapshot.values)

            summary = str(merged.get("summary") or "")
            for word in summary.split():
                yield _sse("token", {"text": f"{word} "})
                await asyncio.sleep(0.05)

            recommendation = recommendation_from_state(merged, request_id=request_id)
            await emit_audit(str(patient_id), merged)
            yield _sse(
                "done",
                {
                    "request_id": str(recommendation.request_id),
                    "requires_review": recommendation.requires_review,
                },
            )
        except Exception as exc:
            log.exception("recommend_stream_failed", patient_id=str(patient_id))
            yield _sse("error", {"message": str(exc)})

    return EventSourceResponse(event_stream())
