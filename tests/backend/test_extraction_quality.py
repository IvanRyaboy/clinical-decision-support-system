"""Регрессионные кейсы извлечения.

Оффлайн-вариант (по умолчанию) прогоняет кейсы через extract_facts с TestModel: он проверяет
контракт и постобработку (нормализация entity, фильтры, source_span, канонизация), но НЕ качество
модели.
Качество промпта ловит integration_llm-вариант (реальный DeepSeek, нужен ключ):

    pytest -m integration_llm tests/backend/test_extraction_quality.py
"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from services.extraction.app import agent as agent_module
from services.extraction.app.agent import SYSTEM_PROMPT, FactList, extract_facts
from services.extraction.app.canonical import CANONICAL_MAP, apply_canonicalization
from shared.settings import settings

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "extraction_cases.jsonl"
CASES: list[dict[str, Any]] = [
    json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line.strip()
]
IDS = [case["text"] for case in CASES]
# canonical -> первый русский алиас из словаря.
_ALIAS_FOR = {canonical: alias for alias, canonical in reversed(CANONICAL_MAP.items())}


def _model_answer(case: dict[str, Any]) -> dict[str, Any]:
    """Ответ «идеальной модели» для кейса: по факту на каждую ожидаемую сущность."""
    return {
        "facts": [
            {
                # upper(): проверяем, что extract_facts нормализует регистр
                "entity": _ALIAS_FOR[canonical].upper(),
                "evidence_quote": case["text"],
                "assertion_status": "present",
                "confidence": 0.9,
            }
            for canonical in case["expected_canonical"]
        ]
    }


def test_fixture_is_well_formed() -> None:
    assert len(CASES) >= 4
    for case in CASES:
        assert isinstance(case["text"], str) and case["text"]
        assert isinstance(case["expected_min_facts"], int) and case["expected_min_facts"] >= 0
        assert isinstance(case["expected_canonical"], list)
        assert set(case["expected_canonical"]) <= set(CANONICAL_MAP.values())


@pytest.mark.usefixtures("no_real_llm")
@pytest.mark.parametrize("case", CASES, ids=IDS)
async def test_extraction_cases_offline(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch):
    test_agent = Agent(
        TestModel(custom_output_args=_model_answer(case)),
        output_type=FactList,
        system_prompt=SYSTEM_PROMPT,
    )
    monkeypatch.setattr(agent_module, "build_agent", lambda: test_agent)

    facts, _ = await extract_facts(case["text"])
    facts = apply_canonicalization(facts)

    assert len(facts) >= case["expected_min_facts"]
    assert {f.canonical_entity for f in facts} >= set(case["expected_canonical"])
    for fact in facts:
        assert fact.entity == fact.entity.lower()
        assert 0.0 <= fact.confidence <= 1.0
        assert fact.code is None and fact.code_system is None
        assert fact.source_span == (0, len(case["text"]))


@pytest.mark.integration_llm
@pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)
@pytest.mark.parametrize("case", CASES, ids=IDS)
async def test_extraction_cases_real_llm(case: dict[str, Any]):
    facts, _ = await extract_facts(case["text"])
    facts = apply_canonicalization(facts)
    found = [(f.entity, f.canonical_entity, f.assertion_status, f.duplicate_of) for f in facts]
    print(f"{case['text']!r} -> {found}")  # видно с pytest -s / -rP

    assert len(facts) >= case["expected_min_facts"]
    assert all(f.canonical_entity for f in facts), found
    missing = set(case["expected_canonical"]) - {f.canonical_entity for f in facts}
    assert not missing, f"не найдены {missing} среди {found}"
    temperatures = [
        f for f in facts if f.canonical_entity == "body_temperature" and f.duplicate_of is None
    ]
    assert len(temperatures) <= 1, found
