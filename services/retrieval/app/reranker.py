"""Cross-encoder reranker: релевантность пары (query, chunk), финальная стадия /search.

Модель грузится по требованию, один раз на процесс; тяжёлые импорты отложены.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

RERANKER_MODEL = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"


@lru_cache(maxsize=1)
def get_reranker() -> Any:
    from sentence_transformers import CrossEncoder

    return CrossEncoder(RERANKER_MODEL, max_length=512)


def is_reranker_loaded() -> bool:
    """Только проверка кэша: загрузку не запускает."""
    return get_reranker.cache_info().currsize > 0


def rerank(query: str, texts: list[str]) -> list[float]:
    """Score в диапазоне [0, 1] для каждой пары (query, text), в порядке texts."""
    if not texts:
        return []
    from torch.nn import Sigmoid

    pairs = [(query, text) for text in texts]
    # Sigmoid задан явно: сырые логиты бывают отрицательными, и порог top_score * ratio
    # на них не работает (cutoff оказывается выше лучшего чанка).
    scores = get_reranker().predict(pairs, activation_fn=Sigmoid(), show_progress_bar=False)
    return [float(score) for score in scores]
