import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from qdrant_client.models import ScoredPoint

from services.retrieval.app.embeddings import warmup
from services.retrieval.app.reranker import is_reranker_loaded, rerank
from services.retrieval.app.store import COLLECTION, hybrid_search, make_client
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, RetrievalChunk, RetrievalRequest, RetrievalResult
from shared.settings import settings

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
    # Только состояние кэша: загрузка модели в /health не запускается и на status не влияет.
    checks["reranker_enabled"] = settings.reranker_enabled
    checks["reranker_loaded"] = is_reranker_loaded()
    return HealthStatus(service=SERVICE, status=status, checks=checks)


def _apply_filters(
    points: list[ScoredPoint], req: RetrievalRequest
) -> tuple[list[ScoredPoint], dict[str, int]]:
    """population → исключение по терминам. Вторым значением — счётчики этапов для лога."""
    if not points:
        return [], {}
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
            return [], {}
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
            return [], {}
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
            return [], {}

    return points, {
        "total_before": total_before,
        "after_population": after_population,
        "after_exclude": after_source_exclude,
        "after_text_exclude": len(points),
    }


def _rerank_points(points: list[ScoredPoint], req: RetrievalRequest) -> list[ScoredPoint] | None:
    """Первые N кандидатов с rerank-score вместо RRF, по убыванию; None — модель не сработала."""
    candidates = points[: max(settings.reranker_candidates_limit, req.top_k)]
    try:
        scores = rerank(req.query, [(p.payload or {}).get("text", "") for p in candidates])
    except Exception as exc:  # noqa: BLE001 — без модели лучше выдача по RRF, чем пустая
        log.warning("rerank_failed", error=repr(exc)[:300])
        return None
    scored = [p.model_copy(update={"score": s}) for p, s in zip(candidates, scores, strict=True)]
    return sorted(scored, key=lambda p: p.score, reverse=True)


def filter_points(points: list[ScoredPoint], req: RetrievalRequest) -> list[ScoredPoint]:
    """Фильтры → rerank (если включён) → относительный порог (и минимум по RRF) → top_k.

    points отсортированы по убыванию RRF-score. Порог считается от лучшего из оставшихся:
    иначе исключённый чанк задаёт cutoff и вытесняет релевантные. После rerank в score
    возвращаемых точек лежит rerank-score, и min_abs_score (шкала RRF) не применяется.
    """
    points, stages = _apply_filters(points, req)
    if not points:
        return []
    after_filters = len(points)
    top_rrf_score = float(points[0].score)

    reranked = _rerank_points(points, req) if settings.reranker_enabled else None
    min_abs_score = req.min_abs_score
    if reranked is not None:
        points, min_abs_score = reranked, 0.0

    top_score = float(points[0].score)
    if top_score <= 0:
        return []
    cutoff = max(top_score * req.min_score_ratio, min_abs_score)
    above_cutoff = sum(float(p.score) >= cutoff for p in points)
    # Минимум только для RRF: доминирующая тема не должна вытеснять остальные жалобы.
    min_keep = 0 if reranked is not None else settings.retrieval_min_keep
    floor = sum(float(p.score) >= min_abs_score for p in points[:min_keep])
    kept = points[: min(max(above_cutoff, floor), req.top_k)]
    # top-1 остаётся (если прошёл abs), чтобы валидный запрос не давал пустой результат.
    if not kept and top_score >= min_abs_score:
        kept = [points[0]]

    log.info(
        "retrieval_results",
        **stages,
        after_filters=after_filters,
        reranker_enabled=settings.reranker_enabled,
        reranked=reranked is not None,
        top_rrf_score=round(top_rrf_score, 4),
        top_rerank_score=round(top_score, 4) if reranked is not None else None,
        cutoff=round(cutoff, 4),
        abs_min=min_abs_score,
        final_chunks=len(kept),
        kept_below_cutoff=sum(float(p.score) < cutoff for p in kept),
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
        # Cross-encoder считает на CPU секунды — не в event loop.
        for point in await asyncio.to_thread(filter_points, points, req):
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
