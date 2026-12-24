import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, TypeVar
from uuid import UUID, uuid4

import httpx
import structlog
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from services.gateway.app.auth_dep import get_current_user
from services.gateway.app.graph import (
    graph,
    initial_state,
    route_after_rules,
    rules_with_missing_sources,
    unique_sources,
)
from services.gateway.app.pii import PIIMaskingError, mask_for_llm
from shared.clients import make_client
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import (
    AuditEventIn,
    ClinicalFact,
    CurrentUser,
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
    "node_retrieve": "generate",
}
_PARALLEL_BEFORE_RULES = frozenset({"node_load_patient", "node_extract"})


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

PII_BLOCKED_DETAIL = (
    "PII masking failed. Request blocked to protect personal data. Retry or contact admin."
)


@app.exception_handler(PIIMaskingError)
async def pii_masking_blocked(request: Request, exc: PIIMaskingError) -> JSONResponse:
    """503 для всех путей, где маскирование идёт до ответа клиенту."""
    log.error("pii_masking_blocked_request", path=request.url.path, error=str(exc))
    return JSONResponse(status_code=503, content={"detail": PII_BLOCKED_DETAIL})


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


def _thread_config(patient_id: str | UUID, *, emit_tokens: bool = False) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(patient_id), "emit_tokens": emit_tokens}}


def recommendation_from_state(
    state: dict[str, Any], request_id: UUID | None = None
) -> Recommendation:
    sources = unique_sources(state.get("retrieved") or [])
    usage = state.get("usage")
    if usage is not None and not isinstance(usage, dict):
        usage = None
    return Recommendation(
        request_id=request_id or uuid4(),
        summary=state.get("summary") or "",
        facts=[ClinicalFact.model_validate(item) for item in state.get("facts") or []],
        rule_hits=[RuleHit.model_validate(item) for item in state.get("rule_hits") or []],
        sources=sources,
        requires_review=bool(state.get("requires_review")),
        generated_at=datetime.now(timezone.utc),
        usage=usage,
        ruleset_version=state.get("ruleset_version"),
        patient_age=state.get("patient_age"),
        patient_sex=state.get("patient_sex"),
    )


async def emit_audit(patient_id: str, state: dict[str, Any]) -> None:
    """Пишет recommendation_completed; сбой audit не должен ломать ответ клиенту."""
    actor_id = str(state.get("actor_id") or "anonymous")
    actor_email = str(state.get("actor_email") or "")
    event = AuditEventIn(
        actor_id=actor_id,
        service="gateway",
        action="recommendation_completed",
        payload={
            "patient_id": patient_id,
            "email": actor_email,
            "patient_age": state.get("patient_age"),
            "patient_sex": state.get("patient_sex"),
            "age_source": state.get("age_source"),
            "age_conflict": bool(state.get("age_conflict", False)),
            "rules_with_missing_sources": rules_with_missing_sources(state),
            "events": list(state.get("events") or []),
            "facts_count": len(state.get("facts") or []),
            "hits_count": len(state.get("rule_hits") or []),
            "usage": state.get("usage"),
            # Только счётчики и типы: ни input_text, ни masked_text в audit не пишутся.
            "pii_stats": state.get("pii_stats"),
            "expanded_search": state.get("expanded_search", False),
            "population_notes": state.get("population_notes", []),
            "rule_evaluation": {
                "ruleset_version": state.get("ruleset_version"),
                "hit_count": len(state.get("rule_hits") or []),
                "hits": [
                    {
                        "rule_id": hit.get("rule_id"),
                        "rule_version": hit.get("rule_version"),
                        "severity": hit.get("severity"),
                    }
                    for hit in (state.get("rule_hits") or [])
                ],
            },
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


def _unpack_stream_chunk(chunk: Any) -> tuple[str, Any] | None:
    if isinstance(chunk, tuple) and len(chunk) == 2 and chunk[0] in {"updates", "custom"}:
        return str(chunk[0]), chunk[1]
    if isinstance(chunk, dict) and chunk.get("type") in {"updates", "custom"}:
        return str(chunk["type"]), chunk.get("data")
    if isinstance(chunk, dict):
        return "updates", chunk
    return None


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.get("/recommend", response_model=Recommendation)
async def recommend_legacy(
    patient_id: UUID = Query(...),
    text: str = Query(...),
    user: CurrentUser = Depends(get_current_user),
) -> Recommendation:
    """Старая ручная оркестрация extraction → rules, оставлена для сравнения."""
    log.info("recommend_legacy", user_id=user.user_id)
    masked_text, _ = mask_for_llm(text)
    extract_result = await _call(
        app.state.extraction,
        "/extract",
        ExtractionRequest(patient_id=patient_id, text=masked_text),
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
        ruleset_version=rule_result.ruleset_version,
    )


@app.post("/recommend", response_model=Recommendation)
async def recommend(
    body: RecommendationRequest,
    user: CurrentUser = Depends(get_current_user),
) -> Recommendation:
    log.info("recommend", user_id=user.user_id)
    state_in = initial_state(
        body.patient_id,
        body.text,
        actor_id=user.user_id,
        actor_email=user.email,
    )
    config = _thread_config(body.patient_id)
    try:
        final_state = await graph.ainvoke(state_in, config=config)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Recommendation graph failed: {exc!r}") from exc
    recommendation = recommendation_from_state(final_state)
    final_state["actor_id"] = user.user_id
    final_state["actor_email"] = user.email
    await emit_audit(str(body.patient_id), final_state)
    return recommendation


@app.get("/recommend/stream")
async def recommend_stream(
    patient_id: UUID = Query(...),
    text: str = Query(...),
    user: CurrentUser = Depends(get_current_user),
) -> EventSourceResponse:
    log.info("recommend_stream", user_id=user.user_id)
    actor_id = user.user_id
    actor_email = user.email
    # До EventSourceResponse: после начала стрима статус 503 вернуть уже нельзя.
    masked_text, pii_stats = mask_for_llm(text)

    async def event_stream() -> AsyncIterator[dict[str, str]]:
        request_id = uuid4()
        state_in = initial_state(
            patient_id,
            text,
            actor_id=actor_id,
            actor_email=actor_email,
        )
        state_in["masked_text"] = masked_text
        state_in["pii_stats"] = pii_stats
        config = _thread_config(patient_id, emit_tokens=True)
        merged: dict[str, Any] = dict(state_in)
        generate_step_sent = False
        rules_step_sent = False
        finished_before_rules: set[str] = set()
        usage: dict[str, Any] | None = None
        try:
            yield _sse("step", {"node": "extract"})
            async for raw in graph.astream(
                state_in, config=config, stream_mode=["updates", "custom"]
            ):
                unpacked = _unpack_stream_chunk(raw)
                if unpacked is None:
                    continue
                mode, data = unpacked
                if mode == "custom" and isinstance(data, dict):
                    event_type = data.get("type")
                    if event_type in {"generate_start", "token"} and not generate_step_sent:
                        yield _sse("step", {"node": "generate"})
                        generate_step_sent = True
                    if event_type == "token":
                        yield _sse("token", {"text": str(data.get("text") or "")})
                    elif event_type == "generate_done":
                        done_usage = data.get("usage")
                        if isinstance(done_usage, dict):
                            usage = done_usage
                    continue
                if mode != "updates" or not isinstance(data, dict):
                    continue
                for node_name, node_update in data.items():
                    if isinstance(node_update, dict):
                        merged.update(node_update)
                    if node_name in _PARALLEL_BEFORE_RULES:
                        finished_before_rules.add(node_name)
                        if (
                            not rules_step_sent
                            and finished_before_rules == _PARALLEL_BEFORE_RULES
                        ):
                            yield _sse("step", {"node": "rules"})
                            rules_step_sent = True
                    next_step = _NEXT_STEP_AFTER.get(node_name)
                    if node_name == "node_evaluate_rules":
                        # conditional_retrieve не стримим: сразу следующий рабочий шаг.
                        if route_after_rules(merged) == "node_retrieve":
                            next_step = "retrieve"
                        else:
                            next_step = "generate"
                    if next_step == "generate":
                        if not generate_step_sent:
                            yield _sse("step", {"node": "generate"})
                            generate_step_sent = True
                    elif next_step:
                        yield _sse("step", {"node": next_step})

            snapshot = await graph.aget_state(config)
            if snapshot and snapshot.values:
                merged.update(snapshot.values)
            if usage is None and isinstance(merged.get("usage"), dict):
                usage = merged.get("usage")
            merged["usage"] = usage
            merged["actor_id"] = actor_id
            merged["actor_email"] = actor_email

            recommendation = recommendation_from_state(merged, request_id=request_id)
            await emit_audit(str(patient_id), merged)
            yield _sse(
                "done",
                {
                    "request_id": str(recommendation.request_id),
                    "requires_review": recommendation.requires_review,
                    "usage": recommendation.usage,
                    "sources": recommendation.sources,
                    "hits": list(merged.get("rule_hits") or []),
                    "patient_age": recommendation.patient_age,
                    "patient_sex": recommendation.patient_sex,
                    "guard_triggered": bool(merged.get("guard_triggered")),
                    "expanded_search": bool(merged.get("expanded_search")),
                },
            )
        except Exception as exc:
            log.exception("recommend_stream_failed", patient_id=str(patient_id))
            yield _sse("error", {"message": str(exc)})

    return EventSourceResponse(event_stream())
