import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from qdrant_client.models import ScoredPoint

from services.retrieval.app.embeddings import warmup
from services.retrieval.app.store import COLLECTION, hybrid_search, make_client
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, RetrievalChunk, RetrievalRequest, RetrievalResult

SERVICE = "retrieval"
# Короткий таймаут только для /health: индикатор status-панели должен краснеть быстро.
# /search оставляет make_client() с таймаутом 5 с.
HEALTH_QDRANT_TIMEOUT = 1.5


async def _warmup_models() -> None:
    """Фоновая загрузка моделей, чтобы первый /search не упирался в таймаут gateway."""
    try:
        await asyncio.to_thread(warmup)
        log.info("models_loaded")
    except Exception as exc:  # noqa: BLE001 — warmup best-effort: сервис стартует и без моделей
        log.warning("models_warmup_failed", error=str(exc)[:300])


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    task = asyncio.create_task(_warmup_models())
    try:
        yield
    finally:
        task.cancel()


configure_logging(SERVICE)
app = FastAPI(title="cdss-retrieval", lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)
log = structlog.get_logger()


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    # Нет коллекции — это нормально до ingest; degraded только при недоступном Qdrant.
    checks = {"qdrant": False, "collection": False}
    try:
        client = make_client(timeout=HEALTH_QDRANT_TIMEOUT)
        try:
            checks["collection"] = await asyncio.wait_for(
                client.collection_exists(COLLECTION),
                timeout=HEALTH_QDRANT_TIMEOUT,
            )
            checks["qdrant"] = True
        finally:
            await client.close()
    except Exception as exc:  # noqa: BLE001 — /health: любой сбой Qdrant → degraded
        log.warning("qdrant_unreachable", error=repr(exc)[:300])
    status = "ok" if checks["qdrant"] else "degraded"
    return HealthStatus(service=SERVICE, status=status, checks=checks)


def filter_points(points: list[ScoredPoint], req: RetrievalRequest) -> list[ScoredPoint]:
    """population → исключение по терминам → порог релевантности → top_k.

    points отсортированы по убыванию score. Порог считается от лучшего из оставшихся:
    иначе исключённый чанк задаёт cutoff и вытесняет релевантные.
    """
    if not points:
        return []
    total_before = len(points)

    if req.include_population:
        allow = set(req.include_population)
        points = [p for p in points if ((p.payload or {}).get("population") or "both") in allow]
        if not points:
            log.info(
                "retrieval_all_excluded_by_population",
                top_k=req.top_k,
                total_before=total_before,
                include_population=req.include_population,
            )
            return []
    after_population = len(points)

    terms = [t.lower() for t in req.exclude_source_terms if t.strip()]
    if terms:

        def _hit(point: ScoredPoint) -> bool:
            # source-only: text содержит «будет», «свидетельствует», «противопоказан детям» —
            # фильтр по text даёт ложные срабатывания и отрезает клинически релевантные чанки.
            source = str((point.payload or {}).get("source") or "").lower()
            return any(term in source for term in terms)

        points = [p for p in points if not _hit(p)]
        if not points:
            log.info(
                "retrieval_all_excluded",
                top_k=req.top_k,
                total_before=total_before,
                exclude_terms=req.exclude_source_terms,
            )
            return []
    after_source_exclude = len(points)

    text_terms = [t.lower() for t in req.exclude_text_terms if t.strip()]
    if text_terms:

        def _text_hit(point: ScoredPoint) -> bool:
            # Только для однозначных терминов (названия шкал): источник у чанка может быть
            # нейтральным, а содержимое — не для этой возрастной группы.
            text = str((point.payload or {}).get("text") or "").lower()
            return any(term in text for term in text_terms)

        points = [p for p in points if not _text_hit(p)]
        if not points:
            log.info(
                "retrieval_all_excluded_by_text",
                top_k=req.top_k,
                exclude_text_terms=req.exclude_text_terms,
            )
            return []

    top_score = float(points[0].score)
    if top_score <= 0:
        return []
    cutoff = top_score * req.min_score_ratio
    if req.min_abs_score > 0:
        cutoff = max(cutoff, req.min_abs_score)
    kept = [p for p in points if float(p.score) >= cutoff][: req.top_k]
    # top-1 остаётся (если прошёл abs), чтобы валидный запрос не давал пустой результат.
    if not kept and (req.min_abs_score == 0 or top_score >= req.min_abs_score):
        kept = [points[0]]

    log.info(
        "retrieval_results",
        total_before=total_before,
        after_population=after_population,
        after_exclude=after_source_exclude,
        after_text_exclude=len(points),
        after_threshold=len(kept),
        top_score=round(top_score, 4),
        cutoff=round(cutoff, 4),
        abs_min=req.min_abs_score,
        exclude_terms=req.exclude_source_terms,
        exclude_text_terms=req.exclude_text_terms,
        include_population=req.include_population,
    )
    return kept


@app.post("/search", response_model=RetrievalResult)
async def search(req: RetrievalRequest) -> RetrievalResult:
    if not req.query.strip():
        return RetrievalResult(chunks=[])
    try:
        client = make_client()
        try:
            points = await hybrid_search(client, req.query, req.top_k)
        finally:
            await client.close()
        chunks = []
        for point in filter_points(points, req):
            payload = point.payload or {}
            chunks.append(
                RetrievalChunk(
                    chunk_id=str(payload.get("chunk_id", point.id)),
                    text=payload.get("text", ""),
                    source=payload.get("source", ""),
                    section=payload.get("section"),
                    score=float(point.score),
                )
            )
    except Exception as exc:  # noqa: BLE001 — best-effort: пустой результат вместо 500
        # Retrieval — best-effort: gateway получает пустой результат, а не 500.
        log.warning("retrieval_failed", error=repr(exc)[:300])
        return RetrievalResult(chunks=[])

    # Тексты чанков не логируем.
    log.info(
        "retrieval_done",
        chunks=[
            {"chunk_id": c.chunk_id, "source": c.source, "score": round(c.score, 4)} for c in chunks
        ],
    )
    return RetrievalResult(chunks=chunks)
