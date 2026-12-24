"""SSE /recommend/stream без реального LLM."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.graph import (
    EXPANDED_SEARCH_WARNING,
    _age_from_birthdate,
    build_retrieval_query,
    graph,
    initial_state,
)
from services.gateway.app.main import app as gateway_app
from shared.settings import settings
from tests.conftest import auth_headers

# thread_id теперь uuid4 на запрос: снимок берём по request_id последнего вызова.
_LAST_REQUEST_ID = ""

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


def _fhir_patient(birth_date: str, gender: str = "male") -> dict[str, Any]:
    return {"resourceType": "Patient", "birthDate": birth_date, "gender": gender}


@pytest.fixture
def mock_upstreams(monkeypatch: pytest.MonkeyPatch) -> None:
    original_post = httpx.AsyncClient.post
    original_get = httpx.AsyncClient.get

    async def fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_get(self, url, *args, **kwargs)
        assert "/patient/" in str(url), f"Unexpected GET in mock: {url}"
        return _FakeResponse(_fhir_patient("1980-01-01"))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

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
        "POST",
        "/recommend/stream",
        json={
            "patient_id": "00000000-0000-0000-0000-000000000001",
            "text": "кашель 3 дня, температура 38.5",
        },
        headers=auth_headers(),
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            lines.append(line)
    events = _parse_sse(lines)
    global _LAST_REQUEST_ID
    if events and events[-1][0] == "done":
        _LAST_REQUEST_ID = str(events[-1][1].get("request_id") or "")
    return events


def _assert_stream_contract(events: list[tuple[str, dict[str, Any]]]) -> None:
    names = [name for name, _ in events]
    assert "error" not in names, events
    steps = [data.get("node") for name, data in events if name == "step"]
    # merge_patient_context — внутренний узел, своего step у него нет.
    assert steps == ["extract", "rules", "retrieve", "generate"]
    generate_at = next(
        i
        for i, (name, data) in enumerate(events)
        if name == "step" and data.get("node") == "generate"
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


PEDIATRIC_EXCLUDED = ["дет", "ребён", "ребен"]
ALL_AGE_EXCLUDED = ["взросл", *PEDIATRIC_EXCLUDED]


def _spy_posts(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """Последнее тело POST по пути: что gateway реально отправил соседям."""
    mocked_post = httpx.AsyncClient.post
    sent: dict[str, dict[str, Any]] = {}

    async def spy(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if not isinstance(getattr(self, "_transport", None), ASGITransport):
            sent[str(url).rsplit("/", 1)[-1]] = kwargs["json"]
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", spy)
    return sent


def _set_patient(monkeypatch: pytest.MonkeyPatch, response: _FakeResponse | Exception) -> None:
    mocked_get = httpx.AsyncClient.get

    async def fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/patient/" not in str(url):
            return await mocked_get(self, url, *args, **kwargs)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


async def _recommend(client: AsyncClient, text: str = "кашель") -> dict[str, Any]:
    response = await client.post(
        "/recommend",
        json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": text},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    global _LAST_REQUEST_ID
    _LAST_REQUEST_ID = str(body.get("request_id") or "")
    return body


@pytest.mark.parametrize(
    ("birth_date", "text", "excluded"),
    [
        ("1980-01-01", "лихорадка 38.5 у взрослого", PEDIATRIC_EXCLUDED),
        # Возраст берётся из EHR, а не из текста жалоб.
        ("1980-01-01", "кашель у ребёнка", PEDIATRIC_EXCLUDED),
        (f"{date.today().year - 10}-01-01", "кашель", ["взросл"]),
    ],
)
async def test_retrieve_sends_threshold_and_age_filter(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    birth_date: str,
    text: str,
    excluded: list[str],
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_patient(monkeypatch, _FakeResponse(_fhir_patient(birth_date)))
    sent = _spy_posts(monkeypatch)
    await _recommend(client, text)
    assert sent["search"]["min_score_ratio"] == 0.40
    assert sent["search"]["min_abs_score"] == 0.0
    assert sent["search"]["exclude_source_terms"] == excluded
    is_child = excluded == ["взросл"]
    group = "child" if is_child else "adult"
    assert sent["search"]["include_population"] == [group, "both"]
    assert ("CRB-65" in sent["search"]["exclude_text_terms"]) is is_child


@pytest.mark.parametrize(("gender", "sex"), [("female", "female"), ("other", "unknown")])
async def test_patient_context_reaches_rules_and_response(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, gender: str, sex: str
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_patient(monkeypatch, _FakeResponse(_fhir_patient("1950-01-01", gender)))
    sent = _spy_posts(monkeypatch)
    body = await _recommend(client)
    age = _age_from_birthdate("1950-01-01")
    assert (sent["evaluate"]["patient_age"], sent["evaluate"]["patient_sex"]) == (age, sex)
    assert (body["patient_age"], body["patient_sex"]) == (age, sex)
    assert sent["event"]["payload"]["patient_age"] == age


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("ehr is down"), httpx.ReadTimeout("slow"), _FakeResponse({}, 500)],
)
async def test_recommend_survives_ehr_failure(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: _FakeResponse | Exception,
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_patient(monkeypatch, failure)
    sent = _spy_posts(monkeypatch)
    body = await _recommend(client)
    assert body["patient_age"] is None
    assert body["patient_sex"] is None
    assert body["rule_hits"]
    assert sent["evaluate"]["patient_age"] is None
    assert sent["search"]["include_population"] == ["both"]
    assert sent["search"]["exclude_source_terms"] == ALL_AGE_EXCLUDED
    assert "CRB-65" in sent["search"]["exclude_text_terms"]


async def test_ehr_timeout_is_short_and_logged(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    monkeypatch.setattr(settings, "ehr_timeout_seconds", 0.5)
    log = MagicMock()
    monkeypatch.setattr("services.gateway.app.graph.log", log)
    mocked_get = httpx.AsyncClient.get
    timeouts: list[httpx.Timeout] = []

    async def slow_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/patient/" not in str(url):
            return await mocked_get(self, url, *args, **kwargs)
        timeouts.append(self.timeout)
        raise httpx.ConnectTimeout("")

    monkeypatch.setattr(httpx.AsyncClient, "get", slow_get)
    body = await _recommend(client)
    assert timeouts == [httpx.Timeout(0.5)]
    assert (body["patient_age"], body["patient_sex"]) == (None, None)
    assert body["rule_hits"]
    assert log.warning.call_args_list[0].args == ("ehr_connector_timeout",)


def test_ehr_timeout_default() -> None:
    assert type(settings).model_fields["ehr_timeout_seconds"].default == 2.0


async def _sleep(delay: float) -> None:
    """Реальная пауза: autouse-фикстура глушит asyncio.sleep в graph.py и в процессе."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    loop.call_later(delay, done.set_result, None)
    await done


def _delay_upstreams(
    monkeypatch: pytest.MonkeyPatch,
    *,
    load_delay: float,
    extract_delay: float,
    load_error: Exception | None = None,
    birth_date: str = "1950-01-01",
    gender: str = "female",
) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
    """Задержки EHR/extract и метки старта/финиша, чтобы проверить перекрытие ветвей."""
    marks: dict[str, float] = {}
    sent: dict[str, dict[str, Any]] = {}
    mocked_get = httpx.AsyncClient.get
    mocked_post = httpx.AsyncClient.post

    async def delayed_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if "/patient/" not in str(url):
            return await mocked_get(self, url, *args, **kwargs)
        marks["load_start"] = time.perf_counter()
        await _sleep(load_delay)
        marks["load_end"] = time.perf_counter()
        if load_error is not None:
            raise load_error
        return _FakeResponse(_fhir_patient(birth_date, gender))

    async def delayed_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        url_str = str(url)
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await mocked_post(self, url, *args, **kwargs)
        if "/extract" in url_str:
            marks["extract_start"] = time.perf_counter()
            await _sleep(extract_delay)
            marks["extract_end"] = time.perf_counter()
        sent[url_str.rsplit("/", 1)[-1]] = kwargs["json"]
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "get", delayed_get)
    monkeypatch.setattr(httpx.AsyncClient, "post", delayed_post)
    return marks, sent


async def test_load_patient_and_extract_run_in_parallel(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    marks, sent = _delay_upstreams(monkeypatch, load_delay=0.30, extract_delay=0.15)
    body = await _recommend(client)
    # Перекрытие интервалов доказывает параллелизм. Абсолютное время не проверяем: в него
    # входят накладные расходы httpx и хоста (на Windows — секунды).
    assert marks["load_start"] < marks["extract_end"]
    assert marks["extract_start"] < marks["load_end"]
    age = _age_from_birthdate("1950-01-01")
    assert sent["evaluate"]["patient_age"] == age
    assert sent["evaluate"]["patient_sex"] == "female"
    assert sent["evaluate"]["facts"]
    assert body["patient_age"] == age
    assert body["facts"]


async def test_rules_run_after_ehr_timeout_in_parallel_graph(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    marks, sent = _delay_upstreams(
        monkeypatch,
        load_delay=0.20,
        extract_delay=0.05,
        load_error=httpx.ReadTimeout("slow"),
    )
    body = await _recommend(client)
    assert marks["load_start"] < marks["extract_end"]
    assert marks["extract_start"] < marks["load_end"]
    assert sent["evaluate"]["patient_age"] is None
    assert sent["evaluate"]["patient_sex"] is None
    assert sent["evaluate"]["facts"]
    assert body["patient_age"] is None
    assert body["rule_hits"]


async def test_stream_rules_step_waits_for_parallel_nodes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _delay_upstreams(monkeypatch, load_delay=0.30, extract_delay=0.05)
    started = time.perf_counter()
    rules_at: float | None = None
    lines: list[str] = []
    current_event: str | None = None
    async with client.stream(
        "POST",
        "/recommend/stream",
        json={
            "patient_id": "00000000-0000-0000-0000-000000000001",
            "text": "кашель 3 дня, температура 38.5",
        },
        headers=auth_headers(),
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            lines.append(line)
            stripped = line.strip("\r")
            if stripped.startswith("event:"):
                current_event = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("data:") and current_event == "step":
                payload = json.loads(stripped.split(":", 1)[1].strip() or "{}")
                if payload.get("node") == "rules" and rules_at is None:
                    rules_at = time.perf_counter() - started
    events = _parse_sse(lines)
    _assert_stream_contract(events)
    assert rules_at is not None
    # extract заканчивается через 0.05 с; rules ждёт ещё и EHR (~0.30 с).
    assert rules_at >= 0.25
    steps = [data.get("node") for name, data in events if name == "step"]
    assert "load_patient" not in steps


def test_age_from_birthdate() -> None:
    today = date.today()
    # 1 января и 31 декабря: день рождения уже наступил / ещё, возможно, нет.
    assert _age_from_birthdate(f"{today.year - 30}-01-01") == 30
    december = 30 if (today.month, today.day) == (12, 31) else 29
    assert _age_from_birthdate(f"{today.year - 30}-12-31") == december
    for bad in (None, "", "1980", "n/a", f"{today.year + 1}-01-01"):
        assert _age_from_birthdate(bad) is None


async def test_stream_template_event_order(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    events = await _read_stream(client)
    _assert_stream_contract(events)
    tokens = [data.get("text", "") for name, data in events if name == "token"]
    summary = "".join(tokens)
    assert "Обнаружено клинических фактов:" in summary
    done = events[-1][1]
    assert done["requires_review"] is True
    assert "request_id" in done
    assert done["sources"] == [FEVER_SOURCE, COUGH_SOURCE]
    assert f"Источники: {FEVER_SOURCE}, {COUGH_SOURCE}" in summary
    # Переносы строк шаблона переживают разбиение на токены.
    assert "\n\nСработавшие правила:\n- [INFO] " in summary
    assert done["patient_age"] == _age_from_birthdate("1980-01-01")
    assert done["patient_sex"] == "male"

    snapshot = await graph.aget_state({"configurable": {"thread_id": done["request_id"]}})
    assert snapshot.values["request_id"] == done["request_id"]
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
    assert done["guard_triggered"] is False
    assert done["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 3,
        "total_tokens": 14,
    }


HALLUCINATED = ["По шкале CRB", "-65 3 балла ", "— срочная госпитализация."]
_USAGE = {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20}


def _fake_llm(monkeypatch: pytest.MonkeyPatch, chunks: list[str]) -> None:
    monkeypatch.setattr(settings, "generate_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")

    async def fake_stream(messages: list[dict], temperature: float = 0.2):
        for chunk in chunks:
            yield ("token", chunk)
        yield ("usage", _USAGE)

    async def fake_complete(messages: list[dict], temperature: float = 0.2):
        return "".join(chunks), _USAGE

    monkeypatch.setattr("services.gateway.app.graph.stream_chat", fake_stream)
    monkeypatch.setattr("services.gateway.app.graph.complete_chat", fake_complete)


async def test_stream_guard_replaces_hallucinated_score(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Название шкалы разорвано между чанками: проверяется только склеенный ответ."""
    _fake_llm(monkeypatch, HALLUCINATED)
    events = await _read_stream(client)
    _assert_stream_contract(events)
    summary = "".join(str(data.get("text")) for name, data in events if name == "token")
    assert "CRB" not in summary and "госпитализация" not in summary
    assert "Обнаружено клинических фактов:" in summary
    done = events[-1][1]
    assert done["guard_triggered"] is True
    assert done["requires_review"] is True
    assert done["usage"] is None


async def test_recommend_guard_replaces_hallucinated_score(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_llm(monkeypatch, HALLUCINATED)
    body = await _recommend(client)
    assert "CRB" not in body["summary"]
    assert "Обнаружено клинических фактов:" in body["summary"]
    assert body["requires_review"] is True
    assert body["usage"] is None


async def test_guard_flag_does_not_leak_to_next_request(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Новый thread_id на запрос: флаг прошлого прогона не должен переживать."""
    _fake_llm(monkeypatch, HALLUCINATED)
    assert (await _read_stream(client))[-1][1]["guard_triggered"] is True
    monkeypatch.setattr(settings, "generate_mode", "template")
    assert (await _read_stream(client))[-1][1]["guard_triggered"] is False


def _chunk(chunk_id: str, score: float = 0.5) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "text": "текст",
        "source": f"Источник {chunk_id}",
        "score": score,
    }


_SearchHit = str | tuple[str, float]


def _search_chunks(hits: list[_SearchHit]) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for hit in hits:
        if isinstance(hit, tuple):
            chunks.append(_chunk(hit[0], hit[1]))
        else:
            chunks.append(_chunk(hit))
    return chunks


def _mock_search(
    monkeypatch: pytest.MonkeyPatch,
    first: list[_SearchHit],
    wider: list[_SearchHit] | Exception,
    *,
    birth_date: str | None = None,
) -> list[dict[str, Any]]:
    """Разные ответы на первый и расширенный /search; возвращает тела запросов."""
    # Факт без темы в корпусе: добор по фактам не добавляет запросов и тестируется отдельно.
    monkeypatch.setattr(f"{__name__}.EXTRACT_FACTS", EXTRACT_FACTS[1:])
    patient = _fhir_patient(birth_date) if birth_date else {"resourceType": "Patient"}
    _set_patient(monkeypatch, _FakeResponse(patient))
    mocked_post = httpx.AsyncClient.post
    requests: list[dict[str, Any]] = []

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if not str(url).endswith("/search"):
            return await mocked_post(self, url, *args, **kwargs)
        requests.append(kwargs["json"])
        hits = first if len(requests) == 1 else wider
        if isinstance(hits, Exception):
            raise hits
        return _FakeResponse({"chunks": _search_chunks(hits)})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return requests


async def _snapshot() -> dict[str, Any]:
    assert _LAST_REQUEST_ID, "нет request_id: сначала вызовите /recommend или stream"
    config = {"configurable": {"thread_id": _LAST_REQUEST_ID}}
    return (await graph.aget_state(config)).values


async def test_unknown_age_expanded_search(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("dyspnea", 0.4)],
        [("acs-1", 0.8), ("acs-2", 0.6), ("dyspnea", 0.4)],
    )
    sent = _spy_posts(monkeypatch)
    body = await _recommend(client)
    state = await _snapshot()
    assert state["expanded_search"] is True
    assert state["population_notes"] == ["age_unknown_expanded_to_adult"]
    assert [c["chunk_id"] for c in state["retrieved"]] == ["acs-1", "acs-2", "dyspnea"]
    assert [r["include_population"] for r in requests] == [["both"], ["both", "adult"]]
    # Расширенный запрос не должен скрывать «… (взрослые)», но детские и шкалы — по-прежнему.
    assert requests[1]["exclude_source_terms"] == PEDIATRIC_EXCLUDED
    assert requests[1]["exclude_text_terms"] == requests[0]["exclude_text_terms"]
    assert EXPANDED_SEARCH_WARNING in body["summary"]
    assert sent["event"]["payload"]["expanded_search"] is True
    assert sent["event"]["payload"]["population_notes"] == ["age_unknown_expanded_to_adult"]


@pytest.mark.parametrize(
    ("first", "wider", "retrieved", "expanded", "notes"),
    [
        # Один общий чанк сменился одним взрослым — это тоже расширение.
        (
            [("dyspnea", 0.4)],
            [("paracetamol", 0.8)],
            ["paracetamol"],
            True,
            ["age_unknown_expanded_to_adult", "age_unknown_few_sources"],
        ),
        (["dyspnea"], ["dyspnea"], ["dyspnea"], False, ["age_unknown_few_sources"]),
        ([], [], [], False, ["age_unknown_few_sources"]),
        (
            ["dyspnea"],
            httpx.ConnectError("down"),
            ["dyspnea"],
            False,
            ["age_unknown_few_sources"],
        ),
    ],
)
async def test_unknown_age_fallback_outcomes(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    first: list[_SearchHit],
    wider: list[_SearchHit] | Exception,
    retrieved: list[str],
    expanded: bool,
    notes: list[str],
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _mock_search(monkeypatch, first, wider)
    await _recommend(client)
    state = await _snapshot()
    assert [c["chunk_id"] for c in state["retrieved"]] == retrieved
    assert (state["expanded_search"], state["population_notes"]) == (expanded, notes)


@pytest.mark.parametrize(
    ("first", "birth_date"),
    [
        # Два и больше чанков с top_score >= 0.5: fallback не нужен.
        ([("a", 0.9), ("b", 0.7), ("c", 0.6)], None),
        ([("a", 0.9), ("b", 0.7)], None),
        (["adult-1"], f"{date.today().year - 45}-01-01"),
        ([], f"{date.today().year - 10}-01-01"),
    ],
)
async def test_no_expand_when_enough_or_age_known(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    first: list[_SearchHit],
    birth_date: str | None,
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(monkeypatch, first, ["must-not-appear"], birth_date=birth_date)
    body = await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 1
    assert (state["expanded_search"], state["population_notes"]) == (False, [])
    assert EXPANDED_SEARCH_WARNING not in body["summary"]


@pytest.mark.parametrize("llm_text", ["Резюме.", f"Резюме. {EXPANDED_SEARCH_WARNING}"])
async def test_llm_summary_always_carries_age_warning(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_text: str
) -> None:
    """Предупреждение есть ровно один раз, даже если модель его пропустила."""
    _fake_llm(monkeypatch, [llm_text])
    _mock_search(monkeypatch, [], [("acs-1", 0.8), ("acs-2", 0.6)])
    body = await _recommend(client)
    assert body["summary"].count(EXPANDED_SEARCH_WARNING) == 1

    _mock_search(monkeypatch, [], [("acs-1", 0.8), ("acs-2", 0.6)])
    events = await _read_stream(client)
    tokens = "".join(str(data.get("text")) for name, data in events if name == "token")
    assert tokens.count(EXPANDED_SEARCH_WARNING) == 1
    assert events[-1][1]["expanded_search"] is True
    assert (await _snapshot())["summary"] == tokens


async def test_prompt_carries_expanded_search(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    seen: list[list[dict]] = []

    async def fake_complete(messages: list[dict], temperature: float = 0.2):
        seen.append(messages)
        return "Резюме.", None

    monkeypatch.setattr("services.gateway.app.graph.complete_chat", fake_complete)
    _mock_search(monkeypatch, [], [("acs-1", 0.8)])
    await _recommend(client)
    prompt = json.loads(seen[0][1]["content"])
    assert prompt["expanded_search"] is True
    assert "age_unknown_expanded_to_adult" in prompt["population_notes"]
    assert "НЕИЗВЕСТНЫЙ ВОЗРАСТ" in seen[0][0]["content"]

    # Без расширения фразы в промпте нет: модели нечего скопировать.
    _mock_search(monkeypatch, [("a", 0.9), ("b", 0.7)], [])
    await _recommend(client)
    assert json.loads(seen[1][1]["content"])["expanded_search"] is False
    assert EXPANDED_SEARCH_WARNING not in seen[1][0]["content"]


async def test_expanded_flag_does_not_leak_to_next_request(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _mock_search(monkeypatch, [], [("acs-1", 0.8)])
    assert (await _read_stream(client))[-1][1]["expanded_search"] is True
    _mock_search(monkeypatch, [("a", 0.9), ("b", 0.7)], [])
    assert (await _read_stream(client))[-1][1]["expanded_search"] is False
    assert (await _snapshot())["population_notes"] == []


async def test_score_based_fallback_low_top_score(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("both-1", 0.2), ("both-2", 0.15)],
        [("adult-1", 0.8), ("adult-2", 0.6), ("adult-3", 0.4)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 2
    assert state["expanded_search"] is True
    assert [c["chunk_id"] for c in state["retrieved"]] == ["adult-1", "adult-2", "adult-3"]
    assert state["retrieved"][0]["score"] == 0.8


async def test_score_based_fallback_no_expand_when_high_score(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("both-1", 0.9), ("both-2", 0.7)],
        [("must-not-appear", 0.95)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 1
    assert state["expanded_search"] is False
    assert [c["chunk_id"] for c in state["retrieved"]] == ["both-1", "both-2"]


async def test_fallback_len_based_still_works(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("both-1", 0.8)],
        [("adult-1", 0.85), ("adult-2", 0.7)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 2
    assert state["expanded_search"] is True
    assert [c["chunk_id"] for c in state["retrieved"]] == ["adult-1", "adult-2"]


async def test_fallback_combined_trigger(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("both-1", 0.3), ("both-2", 0.25), ("both-3", 0.2)],
        [("adult-1", 0.75), ("adult-2", 0.55)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 2
    assert state["expanded_search"] is True
    assert [c["chunk_id"] for c in state["retrieved"]] == ["adult-1", "adult-2"]


async def test_fallback_rejected_if_worse(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("a", 0.4), ("b", 0.3)],
        [("a", 0.35), ("b", 0.25)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 2
    assert state["expanded_search"] is False
    assert [c["chunk_id"] for c in state["retrieved"]] == ["a", "b"]
    assert [c["score"] for c in state["retrieved"]] == [0.4, 0.3]


async def test_fallback_accepted_if_new_chunks_even_lower_score(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("a", 0.4), ("b", 0.3)],
        [("c", 0.35), ("d", 0.25)],
    )
    await _recommend(client)
    state = await _snapshot()
    assert len(requests) == 2
    assert state["expanded_search"] is True
    assert [c["chunk_id"] for c in state["retrieved"]] == ["a", "c", "b", "d"]
    assert [c["score"] for c in state["retrieved"]] == [0.4, 0.35, 0.3, 0.25]


def _age_fact(age: int) -> dict[str, Any]:
    return {
        "entity": "patient_age",
        "canonical_entity": "patient_age",
        "value": age,
        "unit": "years",
        "evidence_quote": f"мальчик {age} лет",
    }


def _set_facts(monkeypatch: pytest.MonkeyPatch, facts: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(f"{__name__}.EXTRACT_FACTS", facts)


@pytest.mark.parametrize(
    ("birth_date", "age", "source", "conflict", "population"),
    [
        (None, 5, "text", False, ["child", "both"]),
        ("1950-01-01", _age_from_birthdate("1950-01-01"), "fhir", True, ["adult", "both"]),
    ],
)
async def test_merged_age_reaches_rules_retrieval_and_audit(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    birth_date: str | None,
    age: int,
    source: str,
    conflict: bool,
    population: list[str],
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_facts(monkeypatch, [*EXTRACT_FACTS, _age_fact(5)])
    patient = _fhir_patient(birth_date) if birth_date else {"resourceType": "Patient"}
    _set_patient(monkeypatch, _FakeResponse(patient))
    sent = _spy_posts(monkeypatch)
    body = await _recommend(client, "мальчик 5 лет, кашель")

    assert body["patient_age"] == age
    assert sent["evaluate"]["patient_age"] == age
    assert sent["search"]["include_population"] == population
    payload = sent["event"]["payload"]
    assert (payload["patient_age"], payload["age_source"], payload["age_conflict"]) == (
        age,
        source,
        conflict,
    )
    assert payload["rules_with_missing_sources"] == []
    assert "merge_context" not in payload["events"]
    # Демографический факт остаётся в ответе, но не считается клиническим.
    assert len(body["facts"]) == 3
    assert "Обнаружено клинических фактов: 2." in body["summary"]


async def test_age_state_does_not_leak_to_next_request(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Новый thread_id на запрос: возраст из текста прошлого прогона не должен переживать."""
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_patient(monkeypatch, _FakeResponse({"resourceType": "Patient"}))
    without_age = list(EXTRACT_FACTS)
    _set_facts(monkeypatch, [_age_fact(5), *without_age])
    assert (await _recommend(client))["patient_age"] == 5
    _set_facts(monkeypatch, without_age)
    assert (await _recommend(client))["patient_age"] is None
    assert (await _snapshot())["age_source"] == "none"


async def test_demographic_only_text_is_insufficient_data(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_facts(monkeypatch, [_age_fact(45)])
    mocked_post = httpx.AsyncClient.post

    async def no_hits(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if str(url).endswith("/evaluate"):
            return _FakeResponse({"hits": [], "derived_facts": [], "ruleset_version": "0.9.4"})
        assert not str(url).endswith("/search"), "retrieval не нужен без клинических фактов"
        return await mocked_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", no_hits)
    body = await _recommend(client, "пациент 45 лет")
    assert body["summary"].startswith("Недостаточно клинических данных")
    assert body["requires_review"] is True
    events = await _read_stream(client)
    assert [d["node"] for n, d in events if n == "step"] == ["extract", "rules", "generate"]


_RULE_SOURCE = "Источник adult-pneumonia"


def _set_rule_hits(monkeypatch: pytest.MonkeyPatch, *rule_ids: str) -> None:
    hits = [
        {
            "rule_id": rule_id,
            "severity": "info",
            "explanation": "Пневмония.",
            "sources": [_RULE_SOURCE, "Источник child-pneumonia"],
        }
        for rule_id in rule_ids
    ]
    monkeypatch.setattr(f"{__name__}.RULE_HITS", hits)


async def test_backfill_adds_missing_rule_source(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, "pneumonia-antibiotics-info", "second-rule-same-source")
    requests = _mock_search(
        monkeypatch,
        [("fever-1", 1.0), ("fever-2", 0.6)],
        [("other", 0.9), ("adult-pneumonia", 0.3)],
        birth_date="1980-01-01",
    )
    sent = _spy_posts(monkeypatch)
    await _recommend(client)
    state = await _snapshot()

    assert [c["chunk_id"] for c in state["retrieved"]] == ["fever-1", "fever-2", "adult-pneumonia"]
    # Один добор на набор источников; фильтры возраста не ослабляются.
    main_search, backfill = requests
    assert (backfill["min_score_ratio"], backfill["top_k"]) == (0.0, 10)
    for key in ("include_population", "exclude_source_terms"):
        assert backfill[key] == main_search[key]
    assert "CRB-65" in backfill["exclude_text_terms"]
    assert sent["event"]["payload"]["rules_with_missing_sources"] == []


@pytest.mark.parametrize(
    ("rule_id", "scores_excluded"),
    [("pneumonia-antibiotics-info", True), ("pneumonia-crb65-score-1", False)],
)
async def test_backfill_brings_score_chunk_only_with_score_rule(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, rule_id: str, scores_excluded: bool
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, rule_id)
    requests = _mock_search(monkeypatch, [("a", 0.9), ("b", 0.7)], [], birth_date="1980-01-01")
    await _recommend(client)
    assert ("CRB-65" in requests[1]["exclude_text_terms"]) is scores_excluded


async def test_no_backfill_when_rule_source_present(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, "pneumonia-antibiotics-info")
    requests = _mock_search(
        monkeypatch, [("adult-pneumonia", 0.9), ("b", 0.7)], [], birth_date="1980-01-01"
    )
    await _recommend(client)
    assert len(requests) == 1


async def test_unavailable_rule_source_stays_missing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, "pneumonia-antibiotics-info")
    _mock_search(monkeypatch, [("a", 0.9), ("b", 0.7)], [("other", 0.9)], birth_date="1980-01-01")
    sent = _spy_posts(monkeypatch)
    await _recommend(client)
    assert [c["chunk_id"] for c in (await _snapshot())["retrieved"]] == ["a", "b"]
    payload = sent["event"]["payload"]
    assert payload["rules_with_missing_sources"] == ["pneumonia-antibiotics-info"]


_METADATA_KEYS = (
    "patient_age",
    "patient_sex",
    "age_source",
    "age_conflict",
    "expanded_search",
    "pii_stats",
    "rules_with_missing_sources",
)


async def test_context_metadata_in_recommend_and_done(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, "pneumonia-antibiotics-info")
    _mock_search(monkeypatch, [("a", 0.9), ("b", 0.7)], [("other", 0.9)], birth_date="1980-01-01")

    body = await _recommend(client, "Иванов Иван Иванович, кашель")
    events = await _read_stream(client)

    age = _age_from_birthdate("1980-01-01")
    expected = (age, "male", "fhir", False, False)
    assert tuple(body[key] for key in _METADATA_KEYS[:5]) == expected
    assert body["pii_stats"] == {"pii_masked_count": 1, "pii_types": {"PERSON": 1}}
    assert body["rules_with_missing_sources"] == ["pneumonia-antibiotics-info"]
    done = events[-1][1]
    assert tuple(done[key] for key in _METADATA_KEYS[:5]) == expected
    assert done["pii_stats"] == {"pii_masked_count": 0, "pii_types": {}}
    assert done["rules_with_missing_sources"] == ["pneumonia-antibiotics-info"]
    assert "Иванов" not in json.dumps({key: body[key] for key in _METADATA_KEYS})


async def test_missing_sources_do_not_leak_to_next_request(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Новый thread_id на запрос: список прошлого прогона не должен переживать."""
    monkeypatch.setattr(settings, "generate_mode", "template")
    _set_rule_hits(monkeypatch, "pneumonia-antibiotics-info")
    _mock_search(monkeypatch, [("a", 0.9)], [("other", 0.9)], birth_date="1980-01-01")
    assert (await _recommend(client))["rules_with_missing_sources"]
    _set_rule_hits(monkeypatch)
    assert (await _recommend(client))["rules_with_missing_sources"] == []


def _set_topic_facts(monkeypatch: pytest.MonkeyPatch, *facts: tuple[str, str, str]) -> None:
    monkeypatch.setattr(
        f"{__name__}.EXTRACT_FACTS",
        [
            {
                "entity": entity,
                "canonical_entity": canonical,
                "assertion_status": status,
                "confidence": 0.9,
            }
            for entity, canonical, status in facts
        ],
    )


async def test_fact_backfill_adds_topics_without_rule(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch,
        [("fever-1", 1.0), ("fever-2", 0.6)],
        [("Кашель у детей", 0.3), ("Парацетамол (дети)", 0.2)],
        birth_date=f"{date.today().year - 10}-01-01",
    )
    _set_topic_facts(
        monkeypatch,
        ("температура тела", "body_temperature", "present"),
        ("кашель", "cough", "present"),
        ("парацетамол", "paracetamol", "present"),
    )
    await _recommend(client)

    assert [c["chunk_id"] for c in (await _snapshot())["retrieved"]] == [
        "fever-1",
        "fever-2",
        "Кашель у детей",
        "Парацетамол (дети)",
    ]
    main_search, *backfills = requests
    assert [r["query"] for r in backfills] == ["кашель", "парацетамол"]
    for backfill in backfills:
        assert (backfill["min_score_ratio"], backfill["top_k"]) == (0.0, 10)
        for key in ("include_population", "exclude_source_terms"):
            assert backfill[key] == main_search[key]
        assert "CRB-65" in backfill["exclude_text_terms"]


async def test_fact_backfill_skips_covered_absent_and_topicless(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch, [("Кашель у взрослых", 0.9), ("b", 0.7)], [], birth_date="1980-01-01"
    )
    _set_topic_facts(
        monkeypatch,
        ("кашель", "cough", "present"),
        ("парацетамол", "paracetamol", "absent"),
        ("температура тела", "body_temperature", "present"),
    )
    await _recommend(client)
    assert len(requests) == 1


async def test_fact_backfill_ignores_other_topics(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "generate_mode", "template")
    requests = _mock_search(
        monkeypatch, [("a", 0.9), ("b", 0.7)], [("other", 0.9)], birth_date="1980-01-01"
    )
    _set_topic_facts(monkeypatch, ("аспирин", "aspirin", "present"))
    await _recommend(client)
    assert len(requests) == 2
    assert [c["chunk_id"] for c in (await _snapshot())["retrieved"]] == ["a", "b"]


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
    async with (
        httpx.AsyncClient(timeout=timeout) as client,
        client.stream(
            "POST",
            f"{_live_gateway_url()}/recommend/stream",
            json={
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "text": "кашель 3 дня, температура 38.5",
            },
            headers={"Authorization": f"Bearer {token}"},
        ) as response,
    ):
        assert response.status_code == 200
        lines: list[str] = []
        async for line in response.aiter_lines():
            lines.append(line)
    events = _parse_sse(lines)
    names = [name for name, _ in events]
    assert "error" not in names, events
    generate_at = next(
        i
        for i, (name, data) in enumerate(events)
        if name == "step" and data.get("node") == "generate"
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


async def test_events_do_not_accumulate_for_same_patient(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Два прогона одного patient_id: events второго запроса не содержат шаги первого."""
    monkeypatch.setattr(settings, "generate_mode", "template")
    sent = _spy_posts(monkeypatch)

    first = await _recommend(client, "кашель 3 дня")
    first_events = list((sent["event"].get("payload") or {}).get("events") or [])
    first_request_id = first["request_id"]

    second = await _recommend(client, "температура 38.5")
    second_payload = sent["event"].get("payload") or {}
    second_events = list(second_payload.get("events") or [])

    assert first_request_id != second["request_id"]
    assert second_payload.get("request_id") == second["request_id"]
    assert first_events
    assert second_events
    assert second_events.count("extract") == 1
    assert len(second_events) == len(first_events)
    snapshot = await _snapshot()
    assert snapshot["events"] == second_events
    assert snapshot["request_id"] == second["request_id"]
