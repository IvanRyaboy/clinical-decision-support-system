"""Retrieval без сервера Qdrant и без dense-модели: in-memory Qdrant + синтетические векторы.

Sparse BM25 — настоящий (fastembed скачивает небольшие файлы Qdrant/bm25 при первом запуске).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import ScoredPoint

from scripts.ingest_guidelines import DEFAULT_PATH, load_chunks
from services.retrieval.app import main as retrieval_main
from services.retrieval.app import store
from services.retrieval.app.embeddings import EMBEDDING_DIM
from shared.schemas import RetrievalRequest

_STEMS = ["лихорад", "кашел", "парацетамол"]
CHUNKS = [
    {
        "id": "fever-1",
        "source": "Лихорадка",
        "section": "Диагностика",
        "text": "Лихорадка у взрослых: повышение температуры тела до 38 градусов и выше.",
    },
    {
        "id": "cough-1",
        "source": "Кашель",
        "section": "Флаги",
        "text": "Кашель дольше трёх недель требует рентгенографии грудной клетки.",
    },
    {
        "id": "paracetamol-1",
        "source": "Парацетамол",
        "section": "Дозы",
        "text": "Парацетамол противопоказан при тяжёлой печёночной недостаточности.",
    },
]


def _fake_dense(text: str) -> list[float]:
    vector = [0.0] * EMBEDDING_DIM
    for index, stem in enumerate(_STEMS):
        vector[index] = float(text.lower().count(stem))
    vector[-1] = 0.1  # ненулевой вектор для текстов без ключевых слов
    return vector


@pytest.fixture
def fake_dense(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "embed_texts", lambda texts: [_fake_dense(t) for t in texts])
    monkeypatch.setattr(store, "embed_query", _fake_dense)


@pytest.fixture
async def memory_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncQdrantClient]:
    client = AsyncQdrantClient(location=":memory:")
    real_close = client.close

    async def _keep_open() -> None:
        return None

    # Эндпоинты закрывают клиент после запроса — in-memory данные должны пережить это.
    monkeypatch.setattr(client, "close", _keep_open)
    monkeypatch.setattr(retrieval_main, "make_client", lambda *args, **kwargs: client)
    yield client
    await real_close()


@pytest.fixture
async def api() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=retrieval_main.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_ensure_collection_has_dense_and_sparse(memory_client: AsyncQdrantClient) -> None:
    await store.ensure_collection(memory_client)
    await store.ensure_collection(memory_client)  # повторный вызов безопасен
    info = await memory_client.get_collection(store.COLLECTION)
    assert info.config.params.vectors.size == EMBEDDING_DIM
    assert store.SPARSE_VECTOR in info.config.params.sparse_vectors


@pytest.mark.usefixtures("fake_dense")
async def test_upsert_and_search(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(memory_client, CHUNKS)
    await store.upsert_chunks(memory_client, CHUNKS)  # идемпотентность по id
    assert (await memory_client.count(store.COLLECTION)).count == len(CHUNKS)

    # Порог отключён: здесь проверяются upsert и поиск, а не фильтрация.
    response = await api.post(
        "/search", json={"query": "лихорадка", "top_k": 2, "min_score_ratio": 0.0}
    )
    assert response.status_code == 200
    chunks = response.json()["chunks"]
    assert len(chunks) == 2
    assert chunks[0]["chunk_id"] == "fever-1"
    assert chunks[0]["section"] == "Диагностика"
    assert chunks[0]["score"] > 0


@pytest.mark.parametrize("query", ["", "   "])
async def test_empty_query_returns_no_chunks(api: AsyncClient, query: str) -> None:
    response = await api.post("/search", json={"query": query})
    assert response.status_code == 200
    assert response.json()["chunks"] == []


async def test_missing_collection(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    response = await api.post("/search", json={"query": "лихорадка"})
    assert response.json()["chunks"] == []
    health = (await api.get("/health")).json()
    assert health["status"] == "ok"
    assert health["checks"] == {"qdrant": True, "collection": False}


async def test_unreachable_qdrant(api: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class _DownClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def collection_exists(self, name: str) -> bool:
            raise httpx.ConnectError("qdrant is down")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(store, "AsyncQdrantClient", _DownClient)

    response = await api.post("/search", json={"query": "лихорадка"})
    assert response.status_code == 200
    assert response.json()["chunks"] == []
    health = (await api.get("/health")).json()
    assert health["status"] == "degraded"


def _points(*scores: float, sources: list[str] | None = None) -> list[ScoredPoint]:
    names = sources or [f"source-{i}" for i in range(len(scores))]
    return [
        ScoredPoint(id=i, version=0, score=score, payload={"source": name, "text": "текст"})
        for i, (score, name) in enumerate(zip(scores, names, strict=True))
    ]


def _kept_scores(points: list[ScoredPoint], **params: object) -> list[float]:
    request = RetrievalRequest(query="запрос", **params)
    return [p.score for p in retrieval_main.filter_points(points, request)]


def test_threshold_relative_ratio() -> None:
    kept = _kept_scores(_points(1.0, 0.7, 0.4, 0.3, 0.2), min_score_ratio=0.55, min_abs_score=0)
    assert len(kept) == 2
    assert all(score >= 0.55 for score in kept)


def test_threshold_with_abs_min() -> None:
    points = _points(1.0, 0.7, 0.4, 0.3, 0.2)
    assert _kept_scores(points, min_score_ratio=0.55, min_abs_score=0.15) == [1.0, 0.7]


def test_threshold_rrf_range() -> None:
    points = _points(0.02, 0.015, 0.01)
    assert _kept_scores(points, min_score_ratio=0.55, min_abs_score=0) == [0.02, 0.015]


def test_top1_kept_even_if_below_cutoff() -> None:
    points = _points(0.3, 0.05, 0.02)
    assert _kept_scores(points, min_score_ratio=0.55, min_abs_score=0.15) == [0.3]
    # При ratio <= 1 top-1 всегда выше cutoff; страховка срабатывает только при ratio > 1.
    assert _kept_scores(points, min_score_ratio=1.5) == [0.3]


def test_empty_result_below_abs_min() -> None:
    points = _points(0.05, 0.03)
    assert _kept_scores(points, min_score_ratio=0.55, min_abs_score=0.15) == []


def test_exclude_source_terms() -> None:
    points = _points(
        1.0, 0.9, 0.8, sources=["Кашель у взрослых", "Кашель у детей", "Лихорадка у взрослых"]
    )
    request = RetrievalRequest(query="кашель", exclude_source_terms=["дет"])
    kept = retrieval_main.filter_points(points, request)
    assert [p.payload["source"] for p in kept] == ["Кашель у взрослых", "Лихорадка у взрослых"]


def test_exclude_source_terms_ignores_text() -> None:
    """Взрослый чанк с упоминанием детей в тексте (аспирин) не отсекается."""
    point = ScoredPoint(
        id=1,
        version=0,
        score=1.0,
        payload={"source": "Ацетилсалициловая кислота", "text": "Противопоказан детям."},
    )
    request = RetrievalRequest(query="аспирин", exclude_source_terms=["дет"])
    assert retrieval_main.filter_points([point], request) == [point]


def test_corpus_is_well_formed() -> None:
    chunks = load_chunks(DEFAULT_PATH)
    assert 15 <= len(chunks) <= 20
    for chunk in chunks:
        assert chunk["section"]
        assert 200 <= len(chunk["text"]) <= 500, (chunk["id"], len(chunk["text"]))


def test_load_chunks_rejects_missing_field(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text('{"id": "a", "source": "s"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="text"):
        load_chunks(path)
