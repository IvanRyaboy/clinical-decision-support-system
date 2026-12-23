"""SSE /recommend/stream без реального LLM."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.graph import build_retrieval_query, graph, initial_state
from services.gateway.app.main import app as gateway_app
from shared.settings import settings
from tests.conftest import auth_headers

EXTRACT_FACTS = [
    {
        "entity": "кашель",
        "canonical_entity": "cough",
        "value": "3 дня",
        "unit": None,
        "assertion_status": "present",
        "evidence_quote": None,
        "confidence": 0.9,
        "code": None,
        "code_system": None,
    },
    {
        "entity": "лихорадка",
        "canonical_entity": "fever",
        "value": 38.5,
        "unit": "C",
        "assertion_status": "present",
        "evidence_quote": None,
        "confidence": 0.85,
        "code": None,
        "code_system": None,
    },
]
RULE_HITS = [
    {
        "rule_id": "fever-derived",
        "rule_version": "1.0.0",
        "severity": "info",
        "explanation": "Температура тела 38.5 °C ≥ 38.0 — выведена лихорадка",
        "supporting_facts": [EXTRACT_FACTS[1]],
    }
]
DERIVED_FACTS = [
    {
        "entity": "fever_present",
        "canonical_entity": "fever_present",
        "value": True,
        "unit": None,
        "assertion_status": "present",
        "evidence_quote": "derived:fever-derived",
        "confidence": 1.0,
        "code": None,
        "code_system": None,
    }
]


FEVER_SOURCE = "Синтетическая сводка CDSS: Лихорадка у взрослых"
COUGH_SOURCE = "Синтетическая сводка CDSS: Кашель у взрослых"
RETRIEVED_CHUNKS = [
    {
        "chunk_id": chunk_id,
        "text": text,
        "source": source,
        "section": "Диагностика",
        "score": score,
    }
    for chunk_id, source, text, score in [
        ("fever-adult-001", FEVER_SOURCE, "Лихорадка — 38,0 °C и выше.", 0.9),
        ("fever-adult-002", FEVER_SOURCE, "Тактика при лихорадке.", 0.6),
        ("cough-adult-001", COUGH_SOURCE, "Кашель дольше 3 недель.", 0.5),
    ]
]


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "mock error",
                request=httpx.Request("POST", "http://mock"),
                response=httpx.Response(self.status_code),
            )

    def json(self) -> dict[str, Any]:
        return self._payload


def _payload_for(url: str) -> dict[str, Any]:
    if "/extract" in url:
        return {"request_id": str(uuid4()), "facts": EXTRACT_FACTS, "model": "stub-extraction"}
    if "/evaluate" in url:
        return {
            "request_id": str(uuid4()),
            "hits": RULE_HITS,
            "derived_facts": DERIVED_FACTS,
            "ruleset_version": "0.8.0",
        }
    if "/search" in url:
        return {"request_id": str(uuid4()), "chunks": RETRIEVED_CHUNKS}
    if "/event" in url:
        return {
            "id": 1,
            "actor_id": "system",
            "service": "gateway",
            "action": "recommendation_completed",
        }
    raise AssertionError(f"Unexpected upstream URL in mock: {url}")


@pytest.fixture(autouse=True)
def _fast_template_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("services.gateway.app.graph.asyncio.sleep", _no_sleep)


@pytest.fixture
def mock_upstreams(monkeypatch: pytest.MonkeyPatch) -> None:
    original_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        url_str = str(url)
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_post(self, url, *args, **kwargs)
        return _FakeResponse(_payload_for(url_str))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


@pytest.fixture
async def client(mock_upstreams: None) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


def _parse_sse(lines: list[str]) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event: str | None = None
    current_data: dict[str, Any] | None = None
    for raw in lines:
        line = raw.strip("\r")
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload = json.loads(line.split(":", 1)[1].strip() or "{}")
            current_data = payload if isinstance(payload, dict) else {"value": payload}
        elif line == "":
            if current_event:
                events.append((current_event, current_data or {}))
            current_event = None
            current_data = None
    if current_event:
        events.append((current_event, current_data or {}))
    return events


async def _read_stream(client: AsyncClient) -> list[tuple[str, dict[str, Any]]]:
    lines: list[str] = []
    async with client.stream(
        "GET",
        "/recommend/stream",
        params={
            "patient_id": "00000000-0000-0000-0000-000000000001",
            "text": "кашель 3 дня, температура 38.5",
        },
        headers=auth_headers(),
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            lines.append(line)
    return _parse_sse(lines)


def _assert_stream_contract(events: list[tuple[str, dict[str, Any]]]) -> None:
    names = [name for name, _ in events]
    assert "error" not in names, events
    steps = [data.get("node") for name, data in events if name == "step"]
    assert steps[0] == "extract"
    assert "rules" in steps
    assert "retrieve" in steps
    assert "generate" in steps
    generate_at = next(
        i for i, (name, data) in enumerate(events) if name == "step" and data.get("node") == "generate"
    )
    token_indexes = [i for i, (name, _) in enumerate(events) if name == "token"]
    assert token_indexes, events
    assert generate_at < token_indexes[0]
    assert names[-1] == "done"
    assert all(i < names.index("done") for i in token_indexes)
    sources = events[-1][1]["sources"]
    assert isinstance(sources, list)
    assert all(isinstance(source, str) and source for source in sources)
    hits = events[-1][1]["hits"]
    assert isinstance(hits, list)


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [([], []), (RETRIEVED_CHUNKS, [FEVER_SOURCE, COUGH_SOURCE])],
)
async def test_stream_done_has_sources(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[dict[str, Any]],
    expected: list[str],
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    monkeypatch.setattr(f"{__name__}.RETRIEVED_CHUNKS", chunks)
    events = await _read_stream(client)
    _assert_stream_contract(events)
    assert events[-1][1]["sources"] == expected


@pytest.mark.parametrize(
    ("text", "excluded"),
    [
        ("лихорадка 38.5 у взрослого", ["дет", "ребён", "ребен"]),
        ("кашель у ребёнка", []),
        ("лихорадка у младенца", []),
    ],
)
async def test_retrieve_sends_threshold_and_pediatric_filter(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, text: str, excluded: list[str]
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    mocked_post = httpx.AsyncClient.post
    sent: list[dict[str, Any]] = []

    async def spy(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/search" in str(url):
            sent.append(kwargs["json"])
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", spy)
    response = await client.post(
        "/recommend",
        json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": text},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert sent[0]["min_score_ratio"] == 0.40
    assert sent[0]["min_abs_score"] == 0.0
    assert sent[0]["exclude_source_terms"] == excluded


async def test_stream_template_event_order(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    events = await _read_stream(client)
    _assert_stream_contract(events)
    tokens = [data.get("text", "") for name, data in events if name == "token"]
    summary = "".join(tokens)
    assert "Обнаружено фактов:" in summary
    done = events[-1][1]
    assert done["requires_review"] is False
    assert "request_id" in done
    assert done["sources"] == [FEVER_SOURCE, COUGH_SOURCE]
    assert f"[{FEVER_SOURCE}]" in summary

    snapshot = await graph.aget_state(
        {"configurable": {"thread_id": "00000000-0000-0000-0000-000000000001"}}
    )
    assert len(snapshot.values["retrieved"]) == len(RETRIEVED_CHUNKS)
    assert snapshot.values["derived_facts"]
    assert snapshot.values["derived_facts"][0]["canonical_entity"] == "fever_present"
    assert snapshot.values["ruleset_version"] == "0.8.0"


async def test_recommend_returns_unique_sources_and_prompts_with_chunks(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    seen: list[list[dict]] = []

    async def fake_complete(messages: list[dict], temperature: float = 0.2):
        seen.append(messages)
        return f"Резюме [{FEVER_SOURCE}].", None

    monkeypatch.setattr("services.gateway.app.graph.complete_chat", fake_complete)
    response = await client.post(
        "/recommend",
        json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": "лихорадка 38.5"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["sources"] == [FEVER_SOURCE, COUGH_SOURCE]
    prompt = json.loads(seen[0][1]["content"])
    assert prompt["retrieved"][0] == {
        "source": FEVER_SOURCE,
        "section": "Диагностика",
        "text": "Лихорадка — 38,0 °C и выше.",
    }
    assert prompt["derived_facts"][0]["canonical_entity"] == "fever_present"
    assert "derived_facts" in seen[0][0]["content"]


@pytest.mark.parametrize("failure", ["connect", "status_500"])
async def test_recommend_survives_retrieval_failure(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    mocked_post = httpx.AsyncClient.post

    async def broken_search(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/search" in str(url):
            if failure == "connect":
                raise httpx.ConnectError("retrieval is down")
            return _FakeResponse({}, status_code=500)
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", broken_search)
    response = await client.post(
        "/recommend",
        json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": "кашель"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["sources"] == []


def test_retrieval_query_uses_facts_and_rules() -> None:
    state = initial_state("00000000-0000-0000-0000-000000000001", "жалобы")
    state["facts"] = [
        {"entity": "кашель", "assertion_status": "present"},
        {"entity": "боль в груди", "assertion_status": "absent"},
    ]
    state["rule_hits"] = [{"explanation": "правило"}]
    assert build_retrieval_query(state) == "жалобы кашель правило"
    assert build_retrieval_query(initial_state("p", "  ")) == ""


async def test_stream_llm_tokens_and_usage(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")

    async def fake_stream(messages: list[dict], temperature: float = 0.2):
        yield ("token", "Краткое ")
        yield ("token", "резюме.")
        yield (
            "usage",
            {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
        )

    monkeypatch.setattr("services.gateway.app.graph.stream_chat", fake_stream)
    events = await _read_stream(client)
    _assert_stream_contract(events)
    tokens = [data.get("text") for name, data in events if name == "token"]
    assert tokens == ["Краткое ", "резюме."]
    done = events[-1][1]
    assert done["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 3,
        "total_tokens": 14,
    }


def _live_gateway_url() -> str:
    if os.environ.get("GATEWAY_URL"):
        return os.environ["GATEWAY_URL"].rstrip("/")
    # docker compose run gateway: сам контейнер не слушает 8000, сервис доступен по имени.
    if Path("/.dockerenv").exists():
        return "http://gateway:8000"
    return "http://127.0.0.1:8000"


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
async def test_recommend_stream_real_llm(token: str) -> None:
    timeout = httpx.Timeout(15.0)
    events: list[tuple[str, dict[str, Any]]] = []
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "GET",
            f"{_live_gateway_url()}/recommend/stream",
            params={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "кашель 3 дня, температура 38.5",
            },
            headers={"Authorization": f"Bearer {token}"},
        ) as response:
            assert response.status_code == 200
            lines: list[str] = []
            async for line in response.aiter_lines():
                lines.append(line)
    events = _parse_sse(lines)
    names = [name for name, _ in events]
    assert "error" not in names, events
    generate_at = next(
        i for i, (name, data) in enumerate(events) if name == "step" and data.get("node") == "generate"
    )
    token_indexes = [i for i, (name, _) in enumerate(events) if name == "token"]
    assert token_indexes
    assert generate_at < token_indexes[0]
    summary = "".join(str(data.get("text") or "") for name, data in events if name == "token")
    assert summary.strip()
    assert names[-1] == "done"
    usage = events[-1][1].get("usage")
    if usage:
        assert usage.get("prompt_tokens", 0) > 0


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
async def test_recommend_rag_real_llm(token: str) -> None:
    """Нужен поднятый стек и выполненный scripts/ingest_guidelines.py."""
    async with httpx.AsyncClient(timeout=90.0) as client:
        response = await client.post(
            f"{_live_gateway_url()}/recommend",
            json={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "лихорадка 38.5, кашель 3 дня",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text[:200]
    body = response.json()
    assert body["sources"], "sources пуст: выполнен ли ingest?"
    assert any(source in body["summary"] for source in body["sources"]), body["summary"]


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
async def test_recommend_fever_derived_real_llm(token: str) -> None:
    async with httpx.AsyncClient(timeout=90.0) as client:
        response = await client.post(
            f"{_live_gateway_url()}/recommend",
            json={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "кашель 3 дня, температура 38.5",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text[:200]
    hits = response.json().get("rule_hits") or []
    rule_ids = [hit.get("rule_id") for hit in hits]
    assert hits, "hits пуст: extraction не вернул факты?"
    assert "fever-derived" in rule_ids, f"нет fever-derived: {rule_ids}"


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
async def test_recommend_paracetamol_liver_real_llm(token: str) -> None:
    async with httpx.AsyncClient(timeout=90.0) as client:
        response = await client.post(
            f"{_live_gateway_url()}/recommend",
            json={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "принимает парацетамол, печёночная недостаточность",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200, response.text[:200]
    hits = response.json().get("rule_hits") or []
    match = next((hit for hit in hits if hit.get("rule_id") == "paracetamol-liver-critical"), None)
    assert match is not None, (
        "нет paracetamol-liver-critical: extraction не извлёк paracetamol/liver_failure? "
        f"facts={response.json().get('facts')} hits={hits}"
    )
    assert match.get("severity") == "critical"
