"""Dense (sentence-transformers) и sparse (fastembed BM25) эмбеддинги.

Модели грузятся один раз на процесс; тяжёлые импорты отложены до первого использования.
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

from qdrant_client.models import SparseVector

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
SPARSE_MODEL_NAME = "Qdrant/bm25"
EMBEDDING_DIM = 384


@lru_cache(maxsize=1)
def get_model() -> Any:
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(MODEL_NAME)


@lru_cache(maxsize=1)
def get_sparse_model() -> Any:
    from fastembed import SparseTextEmbedding

    # language="russian": по умолчанию стоп-слова и стемминг английские.
    return SparseTextEmbedding(
        model_name=SPARSE_MODEL_NAME,
        language="russian",
        cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"),
    )


def embed_texts(texts: list[str]) -> list[list[float]]:
    vectors = get_model().encode(texts, normalize_embeddings=True, show_progress_bar=False)
    return vectors.tolist()


def embed_query(text: str) -> list[float]:
    return embed_texts([text])[0]


def _to_sparse(embedding: Any) -> SparseVector:
    return SparseVector(indices=embedding.indices.tolist(), values=embedding.values.tolist())


def sparse_embed_texts(texts: list[str]) -> list[SparseVector]:
    return [_to_sparse(item) for item in get_sparse_model().embed(texts)]


def sparse_embed_query(text: str) -> SparseVector:
    # query_embed, а не embed: у BM25 веса запроса и документа считаются по-разному.
    return _to_sparse(next(iter(get_sparse_model().query_embed(text))))


def warmup() -> None:
    embed_query("прогрев")
    sparse_embed_query("прогрев")
