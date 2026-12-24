"""Retrieval без сервера Qdrant и без dense-модели: in-memory Qdrant + синтетические векторы.

Sparse BM25 — настоящий (fastembed скачивает небольшие файлы Qdrant/bm25 при первом запуске).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock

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
from shared.settings import settings

_STEMS = ["лихорад", "кашел", "парацетамол", "пневмони"]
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


@pytest.fixture(autouse=True)
def no_reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фильтры и порог проверяются на чистом RRF; reranker и минимум тесты включают сами."""
    monkeypatch.setattr(settings, "reranker_enabled", False)
    monkeypatch.setattr(settings, "retrieval_min_keep", 0)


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
    assert health["checks"]["qdrant"] is True
    assert health["checks"]["collection"] is False
    assert health["checks"]["reranker_enabled"] is False
    assert isinstance(health["checks"]["reranker_loaded"], bool)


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


_ADULT = "Кашель у взрослых"
_CHILD = "Кашель у детей"


async def _search_points(
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    points: list[ScoredPoint],
    exclude: list[str],
) -> list[str]:
    """/search с заданными score: RRF Qdrant точные значения задать не позволяет."""

    class _Client:
        async def close(self) -> None:
            return None

    async def _hybrid(*args: object) -> list[ScoredPoint]:
        return points

    monkeypatch.setattr(retrieval_main, "make_client", lambda *args, **kwargs: _Client())
    monkeypatch.setattr(retrieval_main, "hybrid_search", _hybrid)
    response = await api.post(
        "/search",
        json={"query": "кашель", "min_score_ratio": 0.55, "exclude_source_terms": exclude},
    )
    assert response.status_code == 200
    return [chunk["source"] for chunk in response.json()["chunks"]]


def _mixed_points() -> list[ScoredPoint]:
    return _points(1.0, 0.9, 0.8, 0.45, 0.40, sources=[_ADULT] * 3 + [_CHILD] * 2)


async def test_exclude_before_threshold(api: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sources = await _search_points(api, monkeypatch, _mixed_points(), ["дет"])
    assert sources == [_ADULT] * 3


async def test_exclude_child_takes_pediatric(
    api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Порог считается от 0.45, а не от взрослого 1.0.
    sources = await _search_points(api, monkeypatch, _mixed_points(), ["взросл"])
    assert sources == [_CHILD] * 2


async def test_exclude_all_returns_empty(api: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    log = MagicMock()
    monkeypatch.setattr(retrieval_main, "log", log)
    points = _points(1.0, 0.5, sources=[_CHILD] * 2)
    assert await _search_points(api, monkeypatch, points, ["дет"]) == []
    log.info.assert_any_call(
        "retrieval_all_excluded", top_k=5, total_before=2, exclude_terms=["дет"]
    )


def test_result_is_cut_to_top_k() -> None:
    assert _kept_scores(_points(1.0, 0.9, 0.8, 0.7), top_k=2) == [1.0, 0.9]


@pytest.mark.usefixtures("fake_dense")
async def test_excluded_chunks_are_backfilled_beyond_top_k(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    """Детский чанк ниже top_k в общей выдаче всё равно доходит до ребёнка."""
    rows = [(f"adult-{i}", _ADULT, "кашель кашель кашель") for i in range(4)]
    rows.append(("child", _CHILD, "лихорадка"))
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(
        memory_client,
        [{"id": i, "source": source, "text": text} for i, source, text in rows],
    )
    query = {"query": "кашель", "top_k": 2, "min_score_ratio": 0.55}
    unfiltered = (await api.post("/search", json=query)).json()["chunks"]
    assert [c["source"] for c in unfiltered] == [_ADULT] * 2
    filtered = await api.post("/search", json={**query, "exclude_source_terms": ["взросл"]})
    assert [c["chunk_id"] for c in filtered.json()["chunks"]] == ["child"]


@pytest.mark.usefixtures("fake_dense")
async def test_exclude_text_terms(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    rows = [
        ("crb", "Пневмония", "Пневмония CRB-65"),
        ("abx", "Пневмония", "Пневмония antibiotics"),
        ("cough", "Кашель", "Кашель у взрослых"),
    ]
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(
        memory_client,
        [{"id": i, "source": source, "text": text} for i, source, text in rows],
    )
    query = {"query": "пневмония кашель", "top_k": 3, "min_score_ratio": 0.0}
    unfiltered = (await api.post("/search", json=query)).json()["chunks"]
    assert {c["chunk_id"] for c in unfiltered} == {"crb", "abx", "cough"}
    # Регистронезависимо.
    filtered = await api.post("/search", json={**query, "exclude_text_terms": ["crb-65"]})
    assert {c["chunk_id"] for c in filtered.json()["chunks"]} == {"abx", "cough"}


def test_exclude_all_by_text_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    log = MagicMock()
    monkeypatch.setattr(retrieval_main, "log", log)
    request = RetrievalRequest(query="запрос", exclude_text_terms=["текст"])
    assert retrieval_main.filter_points(_points(1.0, 0.5), request) == []
    log.info.assert_called_once_with(
        "retrieval_all_excluded_by_text", top_k=5, exclude_text_terms=["текст"]
    )


_POPULATION_CHUNKS = [
    {"id": group, "source": "Пневмония", "text": "Пневмония: кашель.", "population": group}
    for group in ("adult", "child", "both")
]


async def _population_ids(
    memory_client: AsyncQdrantClient, api: AsyncClient, include: list[str]
) -> set[str]:
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(memory_client, _POPULATION_CHUNKS)
    response = await api.post(
        "/search",
        json={"query": "кашель", "min_score_ratio": 0.0, "include_population": include},
    )
    assert response.status_code == 200
    return {chunk["chunk_id"] for chunk in response.json()["chunks"]}


@pytest.mark.usefixtures("fake_dense")
async def test_include_population_child(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    assert await _population_ids(memory_client, api, ["child", "both"]) == {"child", "both"}


@pytest.mark.usefixtures("fake_dense")
async def test_include_population_adult(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    assert await _population_ids(memory_client, api, ["adult", "both"]) == {"adult", "both"}


@pytest.mark.usefixtures("fake_dense")
async def test_include_population_none_only_both(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    assert await _population_ids(memory_client, api, ["both"]) == {"both"}


@pytest.mark.usefixtures("fake_dense")
async def test_include_population_empty_no_filter(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    assert await _population_ids(memory_client, api, []) == {"adult", "child", "both"}


@pytest.mark.usefixtures("fake_dense")
async def test_include_population_missing_field_treated_as_both(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    """Точки, загруженные до фазы 10c, не имеют ключа population в payload."""
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(memory_client, _POPULATION_CHUNKS)
    await memory_client.delete_payload(
        store.COLLECTION, keys=["population"], points=[store.point_id("adult")]
    )
    response = await api.post(
        "/search",
        json={"query": "кашель", "min_score_ratio": 0.0, "include_population": ["child", "both"]},
    )
    assert {c["chunk_id"] for c in response.json()["chunks"]} == {"adult", "child", "both"}


def test_population_filter_runs_before_threshold() -> None:
    points = _points(1.0, 0.4)
    points[0].payload["population"] = "adult"
    points[1].payload["population"] = "child"
    assert _kept_scores(points, include_population=["child", "both"]) == [0.4]


def test_exclude_all_by_population_returns_empty() -> None:
    points = _points(1.0)
    points[0].payload["population"] = "adult"
    assert _kept_scores(points, include_population=["both"]) == []


@pytest.mark.usefixtures("fake_dense")
async def test_population_split_paracetamol(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(
        memory_client,
        [
            {
                "id": f"paracetamol-{group}-001",
                "source": "Парацетамол",
                "text": "Парацетамол: разовая доза.",
                "population": group,
            }
            for group in ("adult", "child")
        ],
    )
    for group in ("adult", "child"):
        response = await api.post(
            "/search",
            json={
                "query": "парацетамол",
                "min_score_ratio": 0.0,
                "include_population": [group, "both"],
            },
        )
        ids = [chunk["chunk_id"] for chunk in response.json()["chunks"]]
        assert ids == [f"paracetamol-{group}-001"]


async def _corpus_ids(
    memory_client: AsyncQdrantClient,
    api: AsyncClient,
    query: str,
    include: list[str],
    top_k: int = 5,
) -> list[str]:
    """Настоящий корпус и BM25; dense синтетический, поэтому порог отключён."""
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(memory_client, load_chunks(DEFAULT_PATH))
    response = await api.post(
        "/search",
        json={
            "query": query,
            "top_k": top_k,
            "min_score_ratio": 0.0,
            "include_population": include,
        },
    )
    return [chunk["chunk_id"] for chunk in response.json()["chunks"]]


@pytest.mark.usefixtures("fake_dense")
async def test_fever_child_found(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    ids = await _corpus_ids(memory_client, api, "лихорадка у ребёнка", ["child", "both"])
    assert "fever-child-001" in ids
    assert not any(i.startswith("fever-adult") for i in ids)


@pytest.mark.usefixtures("fake_dense")
async def test_kawasaki_found_for_child(memory_client: AsyncQdrantClient, api: AsyncClient) -> None:
    ids = await _corpus_ids(memory_client, api, "болезнь Кавасаки лихорадка", ["child", "both"])
    assert "fever-child-kawasaki-001" in ids


@pytest.mark.usefixtures("fake_dense")
async def test_pneumonia_found_for_adult(
    memory_client: AsyncQdrantClient, api: AsyncClient
) -> None:
    # top_k=8: с синтетическим dense чанк пневмонии пограничный; top-5 проверяет verify.py 14.23.
    ids = await _corpus_ids(
        memory_client, api, "пневмония, кашель, температура 38.5", ["adult", "both"], top_k=8
    )
    assert {"pneumonia-crb65-001", "pneumonia-hosp-001"} & set(ids), ids
    assert "pneumonia-child-001" not in ids


def test_corpus_population_tags() -> None:
    tags = {chunk["id"]: chunk.get("population") for chunk in load_chunks(DEFAULT_PATH)}
    assert len(tags) == 26
    assert tags["fever-child-kawasaki-001"] == "child"
    assert set(tags.values()) == {"child", "adult", "both"}
    assert tags["cough-child-001"] == tags["pneumonia-child-001"] == "child"
    assert tags["fever-child-001"] == "child"
    assert tags["pneumonia-hosp-001"] == tags["pneumonia-crb65-001"] == "adult"
    assert tags["aspirin-001"] == "both"
    for topic in ("paracetamol", "ibuprofen", "asthma"):
        assert f"{topic}-001" not in tags
        assert tags[f"{topic}-adult-001"] == "adult"
        assert tags[f"{topic}-child-001"] == "child"


def test_corpus_age_in_source_matches_population() -> None:
    """exclude_source_terms и population не должны противоречить друг другу."""
    for chunk in load_chunks(DEFAULT_PATH):
        source = chunk["source"].lower()
        if "дет" in source:
            assert chunk["population"] == "child", chunk["id"]
        if "взросл" in source:
            assert chunk["population"] == "adult", chunk["id"]


@pytest.mark.parametrize("value", ['"elderly"', "null", '["adult"]'])
def test_load_chunks_rejects_bad_population(tmp_path: Path, value: str) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(
        f'{{"id": "a", "source": "s", "text": "t", "population": {value}}}\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="chunk 'a': population"):
        load_chunks(path)


def test_corpus_is_well_formed() -> None:
    chunks = load_chunks(DEFAULT_PATH)
    assert len(chunks) == 26
    for chunk in chunks:
        assert chunk["section"]
        # Верхняя граница равна _RETRIEVED_TEXT_LIMIT gateway: чанк уходит в промпт целиком.
        assert 200 <= len(chunk["text"]) <= 600, (chunk["id"], len(chunk["text"]))


def test_load_chunks_rejects_missing_field(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text('{"id": "a", "source": "s"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="text"):
        load_chunks(path)


def test_min_keep_retains_top_ranks_below_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "retrieval_min_keep", 3)
    points = _points(1.0, 0.3, 0.2, 0.1)
    assert _kept_scores(points, min_score_ratio=0.55) == [1.0, 0.3, 0.2]
    assert _kept_scores(points, min_score_ratio=0.55, top_k=2) == [1.0, 0.3]
    assert _kept_scores(points, min_score_ratio=0.0) == [1.0, 0.3, 0.2, 0.1]
    # Абсолютный floor сильнее минимума.
    assert _kept_scores(points, min_score_ratio=0.55, min_abs_score=0.25) == [1.0, 0.3]


def test_min_keep_applies_after_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "retrieval_min_keep", 3)
    request = RetrievalRequest(query="кашель", exclude_source_terms=["дет"])
    kept = retrieval_main.filter_points(_mixed_points(), request)
    assert [p.payload["source"] for p in kept] == [_ADULT] * 3


def test_reranker_disabled_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def _must_not_run(*args: object) -> list[float]:
        raise AssertionError("reranker выключен")

    monkeypatch.setattr(retrieval_main, "rerank", _must_not_run)
    assert type(settings).model_fields["reranker_enabled"].default is False
    assert _kept_scores(_points(1.0, 0.7, 0.4), min_score_ratio=0.55) == [1.0, 0.7]


def test_reranker_failure_falls_back_to_rrf(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(*args: object) -> list[float]:
        raise OSError("model is not available")

    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(retrieval_main, "rerank", _broken)
    assert _kept_scores(_points(1.0, 0.7, 0.4), min_score_ratio=0.55) == [1.0, 0.7]


def test_reranker_score_drives_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Порог — по rerank-score; min_abs_score (шкала RRF) игнорируется."""
    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(retrieval_main, "rerank", lambda query, texts: [0.01, 0.09, 0.05])
    points = _points(1.0, 0.5, 0.3)
    assert _kept_scores(points, min_score_ratio=0.4, min_abs_score=0.15) == [0.09, 0.05]
    assert [p.score for p in points] == [1.0, 0.5, 0.3]  # исходные точки не меняются


def test_reranker_candidates_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(settings, "reranker_candidates_limit", 2)
    monkeypatch.setattr(retrieval_main, "rerank", lambda query, texts: [0.5] * len(texts))
    assert len(_kept_scores(_points(1.0, 0.9, 0.8), top_k=1)) == 1
    assert len(_kept_scores(_points(1.0, 0.9, 0.8), top_k=3)) == 3  # top_k больше лимита


@pytest.mark.usefixtures("fake_dense")
async def test_reranker_enabled_reorders(
    memory_client: AsyncQdrantClient, api: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Настоящий cross-encoder: по RRF первым идёт кашель, по смыслу — пневмония."""
    rows = [
        ("cough", "Кашель у детей", "Кашель, кашель, кашель: у детей чаще вирусный."),
        ("pneumonia", "Пневмония", "Пневмония: воспаление лёгких, лечение антибиотиками."),
    ]
    await store.ensure_collection(memory_client)
    await store.upsert_chunks(
        memory_client,
        [{"id": i, "source": source, "text": text} for i, source, text in rows],
    )
    query = {"query": "какие антибиотики при воспалении лёгких, кашель", "min_score_ratio": 0.0}
    rrf = (await api.post("/search", json=query)).json()["chunks"]
    monkeypatch.setattr(settings, "reranker_enabled", True)
    reranked = (await api.post("/search", json=query)).json()["chunks"]
    assert rrf[0]["chunk_id"] == "cough"
    assert reranked[0]["chunk_id"] == "pneumonia"
