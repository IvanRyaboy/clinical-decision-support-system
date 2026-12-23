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

from scripts.ingest_guidelines import DEFAULT_PATH, load_chunks
from services.retrieval.app import main as retrieval_main
from services.retrieval.app import store
from services.retrieval.app.embeddings import EMBEDDING_DIM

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

    response = await api.post("/search", json={"query": "лихорадка", "top_k": 2})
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
