"""Тесты extraction-сервиса без сети: LLM заменяется на pydantic_ai TestModel."""

import asyncio
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from services.extraction.app import agent as agent_module
from services.extraction.app.agent import SYSTEM_PROMPT, FactList, LLMError, extract_facts
from services.extraction.app.main import app
from shared.schemas import ClinicalFact, ExtractionResult
from shared.settings import settings
from tests.conftest import auth_headers

pytestmark = pytest.mark.usefixtures("no_real_llm")

PATIENT_ID = "00000000-0000-0000-0000-000000000001"
BODY = {"patient_id": PATIENT_ID, "text": "кашель 3 дня, температура 38.5"}


def _test_agent(**model_kwargs: Any) -> Agent[None, FactList]:
    return Agent(TestModel(**model_kwargs), output_type=FactList, system_prompt=SYSTEM_PROMPT)


@pytest.fixture
async def client():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=auth_headers()
    ) as c:
        yield c


@pytest.fixture
def llm_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # settings — общий объект, импортированный во все модули; importlib.reload(settings)
    # создал бы новый объект, который main/agent не увидели бы, поэтому патчим атрибуты.
    monkeypatch.setattr(settings, "extraction_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    monkeypatch.setattr(settings, "llm_timeout_seconds", 5)


async def test_stub_mode_returns_two_facts(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXTRACTION_MODE", "stub")
    monkeypatch.setattr(settings, "extraction_mode", "stub")

    response = await client.post("/extract", json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert len(body["facts"]) == 2
    assert [f["canonical_entity"] for f in body["facts"]] == ["cough", "fever"]
    assert body["model"] == "stub-extraction"
    assert body["mode"] == "stub"
    assert body["usage"] is None
    ExtractionResult.model_validate(body)


async def test_llm_mode_with_test_model(monkeypatch: pytest.MonkeyPatch, llm_mode: None) -> None:
    monkeypatch.setattr(agent_module, "build_agent", lambda: _test_agent())

    facts, usage = await extract_facts("кашель и температура")

    assert facts
    for fact in facts:
        ClinicalFact.model_validate(fact.model_dump())
    assert usage is not None
    assert set(usage) == {"prompt_tokens", "completion_tokens", "total_tokens"}


async def test_llm_error_returns_502(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    test_agent = _test_agent()

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(test_agent, "run", boom)
    monkeypatch.setattr(agent_module, "build_agent", lambda: test_agent)

    response = await client.post("/extract", json=BODY)

    assert response.status_code == 502
    assert "provider exploded" in response.json()["detail"]


async def test_llm_mode_success_response(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    monkeypatch.setattr(agent_module, "build_agent", lambda: _test_agent())

    response = await client.post("/extract", json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "llm"
    assert body["model"] == settings.llm_model != "stub-extraction"
    assert body["facts"]
    assert all(f["canonical_entity"] and f["id"] for f in body["facts"])
    assert body["usage"]["total_tokens"] > 0


async def test_llm_mode_without_key_returns_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    called = False

    def must_not_build() -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(agent_module, "build_agent", must_not_build)

    response = await client.post("/extract", json=BODY)

    assert response.status_code == 503
    assert response.json() == {"detail": "DEEPSEEK_API_KEY not configured"}
    assert not called


async def test_empty_text_does_not_call_llm(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    def must_not_build() -> None:
        raise AssertionError("LLM must not be called for empty text")

    monkeypatch.setattr(agent_module, "build_agent", must_not_build)

    for text in ("", "   \n"):
        response = await client.post("/extract", json={"patient_id": PATIENT_ID, "text": text})
        assert response.status_code == 200
        body = response.json()
        assert body["facts"] == []
        assert body["mode"] == "llm"


async def test_llm_timeout_returns_502(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    monkeypatch.setattr(settings, "llm_timeout_seconds", 0.05)  # type: ignore[arg-type]
    test_agent = _test_agent()

    async def hang(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(test_agent, "run", hang)
    monkeypatch.setattr(agent_module, "build_agent", lambda: test_agent)

    response = await client.post("/extract", json=BODY)

    assert response.status_code == 502
    assert "timed out" in response.json()["detail"]


async def test_api_key_is_scrubbed_from_error_detail(
    monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    test_agent = _test_agent()

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("bad credentials sk-test-key rejected")

    monkeypatch.setattr(test_agent, "run", boom)
    monkeypatch.setattr(agent_module, "build_agent", lambda: test_agent)

    with pytest.raises(LLMError) as excinfo:
        await extract_facts("кашель")

    assert "sk-test-key" not in str(excinfo.value)
    assert "***" in str(excinfo.value)


async def test_postprocess_normalizes_facts(
    monkeypatch: pytest.MonkeyPatch, llm_mode: None
) -> None:
    text = "нет кашля, АД 120/80"
    llm_output = {
        "facts": [
            {
                "entity": "  Кашель ",
                "assertion_status": "absent",
                "evidence_quote": "нет кашля",
                "confidence": 0.95,
                "code": "R05",
                "code_system": "ICD-10",
                "source_span": [99, 100],  # LLM-овские смещения не доверяем
            },
            {"entity": "ад", "value": "120/80", "evidence_quote": "АД 120/80", "confidence": 0.9},
            {"entity": "выдумка", "evidence_quote": "этого нет в тексте", "confidence": 0.4},
            {"entity": "   ", "confidence": 0.9},
        ]
    }
    monkeypatch.setattr(
        agent_module, "build_agent", lambda: _test_agent(custom_output_args=llm_output)
    )

    facts, _ = await extract_facts(text)

    assert [f.entity for f in facts] == ["кашель", "ад", "выдумка"]  # пустой entity отброшен
    cough, bp, invented = facts
    assert cough.assertion_status == "absent"
    assert cough.code is None and cough.code_system is None
    assert cough.source_span == (0, 9) and text[0:9] == "нет кашля"
    assert bp.source_span == (11, 20) and text[11:20] == "АД 120/80"
    assert invented.source_span is None  # цитаты нет в тексте


async def test_health_reflects_mode_and_key(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "extraction_mode", "stub")
    body = (await client.get("/health")).json()
    assert body["status"] == "ok" and body["checks"] == {}

    monkeypatch.setattr(settings, "extraction_mode", "llm")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    body = (await client.get("/health")).json()
    assert body["status"] == "degraded" and body["checks"] == {"deepseek_key": False}

    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    body = (await client.get("/health")).json()
    assert body["status"] == "ok" and body["checks"] == {"deepseek_key": True}


def test_build_agent_disables_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-test-key")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.com")

    agent = agent_module.build_agent()

    assert agent.model_settings is not None
    assert agent.model_settings["extra_body"] == {"thinking": {"type": "disabled"}}
    assert agent.model.base_url.rstrip("/") == "https://api.deepseek.com"  # type: ignore[union-attr]
