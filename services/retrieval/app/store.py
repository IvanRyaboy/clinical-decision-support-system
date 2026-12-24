"""Qdrant: коллекция guidelines, upsert и гибридный поиск (dense + BM25, fusion RRF)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    Fusion,
    FusionQuery,
    Modifier,
    PointStruct,
    Prefetch,
    ScoredPoint,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from services.retrieval.app.embeddings import (
    EMBEDDING_DIM,
    embed_query,
    embed_texts,
    sparse_embed_query,
    sparse_embed_texts,
)
from shared.settings import settings

COLLECTION = "guidelines"
DENSE_VECTOR = ""  # безымянный вектор коллекции
SPARSE_VECTOR = "text"
# Кандидатов берётся с запасом: часть отсеет exclude_source_terms ещё до порога.
_OVERFETCH_FACTOR = 5
# Reranker нужно не меньше reranker_candidates_limit кандидатов уже после фильтров.
_RERANK_OVERFETCH_FACTOR = 8


def make_client(timeout: float = 5) -> AsyncQdrantClient:
    return AsyncQdrantClient(url=settings.qdrant_url, timeout=timeout, check_compatibility=False)


def point_id(chunk_id: str) -> str:
    """Qdrant принимает только int или UUID, поэтому id чанка отображается в стабильный UUID."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"cdss:{COLLECTION}:{chunk_id}"))


async def ensure_collection(client: AsyncQdrantClient | None = None) -> AsyncQdrantClient:
    client = client or make_client()
    if not await client.collection_exists(COLLECTION):
        await client.create_collection(
            collection_name=COLLECTION,
            vectors_config=VectorParams(size=EMBEDDING_DIM, distance=Distance.COSINE),
            # IDF считает сам Qdrant; без модификатора это не BM25, а частоты слов.
            sparse_vectors_config={SPARSE_VECTOR: SparseVectorParams(modifier=Modifier.IDF)},
        )
    return client


async def upsert_chunks(client: AsyncQdrantClient, chunks: list[dict[str, Any]]) -> int:
    texts = [chunk["text"] for chunk in chunks]
    dense = await asyncio.to_thread(embed_texts, texts)
    sparse = await asyncio.to_thread(sparse_embed_texts, texts)
    points = [
        PointStruct(
            id=point_id(chunk["id"]),
            vector={DENSE_VECTOR: dense_vector, SPARSE_VECTOR: sparse_vector},
            payload={
                "chunk_id": chunk["id"],
                "source": chunk["source"],
                "section": chunk.get("section"),
                "text": chunk["text"],
                "population": chunk.get("population", "both"),
            },
        )
        for chunk, dense_vector, sparse_vector in zip(chunks, dense, sparse, strict=True)
    ]
    await client.upsert(collection_name=COLLECTION, points=points, wait=True)
    return len(points)


async def query_hybrid(
    client: AsyncQdrantClient, dense: list[float], sparse: SparseVector, top_k: int
) -> list[ScoredPoint]:
    """До top_k * overfetch кандидатов по убыванию score; до top_k режет вызывающий."""
    factor = _RERANK_OVERFETCH_FACTOR if settings.reranker_enabled else _OVERFETCH_FACTOR
    limit = top_k * factor
    prefetch = [Prefetch(query=dense, using=DENSE_VECTOR, limit=limit)]
    if sparse.indices:  # запрос из одних стоп-слов даёт пустой sparse-вектор
        prefetch.append(Prefetch(query=sparse, using=SPARSE_VECTOR, limit=limit))
    response = await client.query_points(
        collection_name=COLLECTION,
        prefetch=prefetch,
        query=FusionQuery(fusion=Fusion.RRF),
        limit=limit,
        with_payload=True,
    )
    return response.points


async def hybrid_search(client: AsyncQdrantClient, query: str, top_k: int) -> list[ScoredPoint]:
    """Пустой список, если коллекции ещё нет (ingest не запускали)."""
    if not await client.collection_exists(COLLECTION):
        return []
    dense = await asyncio.to_thread(embed_query, query)
    sparse = await asyncio.to_thread(sparse_embed_query, query)
    return await query_hybrid(client, dense, sparse, top_k)
