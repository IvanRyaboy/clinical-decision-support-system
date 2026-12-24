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


_needs_llm = pytest.mark.skipif(
    not settings.deepseek_api_key or "replace-me" in settings.deepseek_api_key,
    reason="DEEPSEEK_API_KEY не задан",
)


async def _real_facts(text: str) -> dict[str, list]:
    facts, _ = await extract_facts(text)
    facts = apply_canonicalization(facts)
    print(
        f"{text!r} -> {[(f.canonical_entity, f.value, f.unit, f.assertion_status) for f in facts]}"
    )
    by_name: dict[str, list] = {}
    for fact in facts:
        by_name.setdefault(fact.canonical_entity, []).append(fact)
    return by_name


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_respiratory_rate():
    facts = await _real_facts("ЧДД 32, температура 38.5")
    assert "respiratory_rate" in facts, facts
    rr = facts["respiratory_rate"][0]
    assert float(rr.value) == pytest.approx(32, abs=1)
    assert rr.unit == "breaths/min"
    assert rr.assertion_status == "present"


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_confusion_present():
    facts = await _real_facts("спутанность сознания, лихорадка")
    assert [f.assertion_status for f in facts.get("confusion", [])] == ["present"], facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_clear_consciousness_is_not_confusion():
    facts = await _real_facts("в сознании, ориентирован, жалоб нет")
    assert all(f.assertion_status != "present" for f in facts.get("confusion", [])), facts


@pytest.mark.integration_llm
@_needs_llm
@pytest.mark.parametrize(
    ("text", "age", "quote"),
    [
        ("мальчик 5 лет, кашель", 5, "5 лет"),
        ("пациент 70 лет, боль в груди", 70, "70 лет"),
        ("ребёнок 3 лет, лихорадка", 3, "3 лет"),
        ("женщина 45 лет", 45, "45 лет"),
    ],
)
async def test_real_llm_patient_age(text: str, age: int, quote: str):
    facts = await _real_facts(text)
    found = facts.get("patient_age", [])
    assert found, facts
    assert float(found[0].value) == age
    assert quote in found[0].evidence_quote


@pytest.mark.integration_llm
@_needs_llm
@pytest.mark.parametrize(
    "text",
    [
        "противопоказан детям до 15 лет, аспирин",
        "болеет гипертонической болезнью 10 лет, кашель",
    ],
)
async def test_real_llm_no_patient_age_from_limits_or_durations(text: str):
    facts = await _real_facts(text)
    assert all(f.value is None for f in facts.get("patient_age", [])), facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_newborn_without_number_is_not_adult():
    facts = await _real_facts("новорождённый, кашель")
    assert all(f.value is None or float(f.value) < 1 for f in facts.get("patient_age", [])), facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_infant_age_in_months():
    facts = await _real_facts("грудничок 6 месяцев, кашель")
    found = facts.get("patient_age", [])
    assert found, facts
    assert float(found[0].value) < 1 or "month" in str(found[0].unit), facts


@pytest.mark.integration_llm
@_needs_llm
@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("болеет 5 дней, температура 38.5", 5),
        ("лихорадит 7 дней", 7),
        ("болеет неделю, температура 38.5", 7),
    ],
)
async def test_real_llm_fever_duration(text: str, days: int):
    facts = await _real_facts(text)
    found = facts.get("fever_duration_days", [])
    assert found, facts
    assert float(found[0].value) == days
    assert found[0].assertion_status == "present"
    assert found[0].evidence_quote in text


@pytest.mark.integration_llm
@_needs_llm
@pytest.mark.parametrize(
    "text",
    [
        "температура 38.5, кашель 3 недели",
        "гипертония 10 лет, температура 38.5",
    ],
)
async def test_real_llm_other_durations_are_not_fever_duration(text: str):
    facts = await _real_facts(text)
    assert "fever_duration_days" not in facts, facts


def _present(facts: dict[str, list], name: str) -> list:
    return [f for f in facts.get(name, []) if f.assertion_status == "present"]


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_fever_word_with_duration():
    facts = await _real_facts("лихорадит 5 дней")
    assert _present(facts, "fever"), facts
    assert [float(f.value) for f in _present(facts, "fever_duration_days")] == [5], facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_fever_on_antipyretics():
    facts = await _real_facts("температура 37.5 на жаропонижающих")
    assert _present(facts, "fever"), facts
    assert all(float(f.value) < 38 for f in _present(facts, "body_temperature")), facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_negated_fever():
    facts = await _real_facts("лихорадки нет, температура 36.6")
    assert not _present(facts, "fever"), facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_temperature_number_is_not_duplicated_as_fever():
    facts = await _real_facts("температура 38.5")
    assert [float(f.value) for f in _present(facts, "body_temperature")] == [38.5], facts
    assert not _present(facts, "fever"), facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_dyspnea_is_not_respiratory_rate():
    facts = await _real_facts("одышка")
    assert "dyspnea" in facts, facts
    assert "respiratory_rate" not in facts, facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_cough_duration_4_weeks():
    facts = await _real_facts("кашель 4 недели")
    assert _present(facts, "cough"), facts
    found = _present(facts, "cough_duration_days")
    assert found, facts
    assert float(found[0].value) == 28


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_cough_duration_month():
    facts = await _real_facts("кашляет месяц")
    found = _present(facts, "cough_duration_days")
    assert found, facts
    assert float(found[0].value) >= 28


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_cough_duration_3_days():
    facts = await _real_facts("кашель 3 дня")
    found = _present(facts, "cough_duration_days")
    assert found, facts
    assert float(found[0].value) == 3


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_fever_duration_is_not_cough_duration():
    facts = await _real_facts("температура 5 дней")
    found = _present(facts, "fever_duration_days")
    assert found, facts
    assert float(found[0].value) == 5
    assert "cough_duration_days" not in facts, facts


@pytest.mark.integration_llm
@_needs_llm
async def test_real_llm_cough_duration_not_from_copd_history():
    facts = await _real_facts("ХОБЛ 10 лет, кашель 2 недели")
    found = _present(facts, "cough_duration_days")
    assert found, facts
    assert float(found[0].value) == 14
