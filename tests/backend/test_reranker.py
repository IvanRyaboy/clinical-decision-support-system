"""Cross-encoder на настоящей модели (~470 МБ, скачивается при первом прогоне). Без Qdrant и LLM."""

from __future__ import annotations

from services.retrieval.app.reranker import is_reranker_loaded, rerank

_PNEUMONIA = (
    "Пневмония у взрослых: тяжесть оценивают по шкале CRB-65, при 2 баллах и более "
    "нужна госпитализация."
)
_CHILD_COUGH = "Кашель у детей: чаще всего связан с вирусной инфекцией, обильное питьё."


def test_rerank_returns_scores() -> None:
    scores = rerank("пневмония", [_PNEUMONIA, _CHILD_COUGH])
    assert len(scores) == 2
    assert all(isinstance(s, float) and 0.0 <= s <= 1.0 for s in scores)
    assert scores[0] > scores[1]
    assert is_reranker_loaded()


def test_pneumonia_rerank_score_beats_irrelevant_text() -> None:
    relevant, irrelevant = rerank(
        "пневмония у взрослого",
        [_PNEUMONIA, "Артериальное давление измеряют в покое на обеих руках."],
    )
    assert relevant > irrelevant * 10


def test_rerank_empty_texts() -> None:
    assert rerank("пневмония", []) == []
