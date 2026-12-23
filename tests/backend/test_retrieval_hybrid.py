"""Гибридный поиск: вклад BM25 и RRF на синтетических dense-векторах (in-memory Qdrant)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct, SparseVector

from scripts.ingest_guidelines import DEFAULT_PATH, load_chunks
from services.retrieval.app import store
from services.retrieval.app.embeddings import (
    EMBEDDING_DIM,
    sparse_embed_query,
    sparse_embed_texts,
)


def _vector(x: float, y: float) -> list[float]:
    return [x, y] + [0.0] * (EMBEDDING_DIM - 2)


@pytest.fixture
async def client() -> AsyncIterator[AsyncQdrantClient]:
    memory = AsyncQdrantClient(location=":memory:")
    await store.ensure_collection(memory)
    yield memory
    await memory.close()


async def _upsert(
    client: AsyncQdrantClient, rows: list[tuple[str, list[float], SparseVector]]
) -> None:
    await client.upsert(
        collection_name=store.COLLECTION,
        points=[
            PointStruct(
                id=store.point_id(name),
                vector={store.DENSE_VECTOR: dense, store.SPARSE_VECTOR: sparse},
                payload={"chunk_id": name},
            )
            for name, dense, sparse in rows
        ],
    )


async def test_bm25_lifts_exact_term(client: AsyncQdrantClient) -> None:
    chunks = load_chunks(DEFAULT_PATH)
    sparse = sparse_embed_texts([chunk["text"] for chunk in chunks])
    # Dense намеренно «ошибается»: ближайший к запросу — не парацетамол, а ибупрофен.
    dense = {
        "ibuprofen-adult-001": _vector(1.0, 0.0),
        "paracetamol-adult-001": _vector(0.9, 0.1),
    }
    await _upsert(
        client,
        [
            (chunk["id"], dense.get(chunk["id"], _vector(0.1, 1.0)), vector)
            for chunk, vector in zip(chunks, sparse, strict=True)
        ],
    )
    points = await store.query_hybrid(
        client, _vector(1.0, 0.0), sparse_embed_query("парацетамол дозировка"), top_k=3
    )
    assert points[0].payload["chunk_id"] == "paracetamol-adult-001"


async def test_rrf_differs_from_dense_only(client: AsyncQdrantClient) -> None:
    term = SparseVector(indices=[7], values=[1.0])
    other = SparseVector(indices=[1], values=[1.0])
    await _upsert(
        client,
        [
            ("dense-best", _vector(1.0, 0.0), other),
            ("dense-second", _vector(0.8, 0.2), other),
            ("sparse-match", _vector(0.5, 0.5), term),
        ],
    )
    dense_only = await client.query_points(
        collection_name=store.COLLECTION, query=_vector(1.0, 0.0), limit=3
    )
    fused = await store.query_hybrid(client, _vector(1.0, 0.0), term, top_k=3)

    assert [p.payload["chunk_id"] for p in dense_only.points][0] == "dense-best"
    assert fused[0].payload["chunk_id"] == "sparse-match"
