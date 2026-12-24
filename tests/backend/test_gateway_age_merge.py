"""Merge возраста FHIR / текст и атрибуция правил к источникам (чистые функции, без сети)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from services.gateway.app.graph import (
    _age_months_from_birthdate,
    _format_age,
    _merge_age,
    build_generate_messages,
    initial_state,
    node_merge_patient_context,
    route_after_rules,
    rules_with_missing_sources,
    template_generate,
)

DATA = Path(__file__).resolve().parents[2] / "data"
PREFIX = "Синтетическая сводка CDSS: "


def _age_fact(value: Any, **extra: Any) -> dict[str, Any]:
    return {"entity": "patient_age", "canonical_entity": "patient_age", "value": value, **extra}


def _merge(fhir_age: int | None, *facts: dict[str, Any]) -> tuple[int | None, str, bool]:
    state = initial_state("p", "текст")
    state["patient_age"] = fhir_age
    state["facts"] = list(facts)
    result = _merge_age(state)
    return result["patient_age"], result["age_source"], result["age_conflict"]


def test_merge_fhir_only() -> None:
    assert _merge(45) == (45, "fhir", False)


def test_merge_text_only() -> None:
    assert _merge(None, _age_fact(5.0)) == (5, "text", False)


def test_merge_conflict_fhir_wins() -> None:
    assert _merge(45, _age_fact(5)) == (45, "fhir", True)


def test_merge_both_none() -> None:
    assert _merge(None) == (None, "none", False)


def test_merge_fhir_equals_text() -> None:
    assert _merge(45, _age_fact("45")) == (45, "fhir", False)


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("5", "years", 5),
        ("5 лет", None, 5),
        ("2,5", "years", 2),
        (0.5, "years", 0),
        # Вниз, а не round(): иначе ребёнок становится взрослым.
        (17.5, "years", 17),
        (18, "months", 1),
        ("6 месяцев", None, 0),
        (10, "дней", 0),
    ],
)
def test_text_age_parsing(value: Any, unit: str | None, expected: int) -> None:
    assert _merge(None, _age_fact(value, unit=unit)) == (expected, "text", False)


@pytest.mark.parametrize("value", [None, True, "взрослый", "", -1, 2015, float("nan")])
def test_unusable_text_age_is_ignored(value: Any) -> None:
    assert _merge(None, _age_fact(value)) == (None, "none", False)


@pytest.mark.parametrize("status", ["absent", "conditional"])
def test_negated_or_conditional_age_is_ignored(status: str) -> None:
    assert _merge(None, _age_fact(5, assertion_status=status)) == (None, "none", False)


def test_first_usable_age_wins() -> None:
    other = {"canonical_entity": "cough", "value": "3 дня"}
    assert _merge(None, other, _age_fact(None), _age_fact(7), _age_fact(40)) == (7, "text", False)


@pytest.mark.parametrize(
    ("value", "unit", "months"),
    [
        (0.17, "years", 2.04),
        (0.25, "years", 3.0),
        (2, "months", 2.0),
        (2, "years", 24.0),
        # 20 недель — не новорождённый, хотя в полных годах это тоже 0.
        (20, "weeks", 4.6),
        (10, "дней", 0.33),
    ],
)
async def test_text_age_months(value: float, unit: str, months: float) -> None:
    state = initial_state("p", "текст")
    state["facts"] = [_age_fact(value, unit=unit)]
    result = await node_merge_patient_context(state)
    assert result["patient_age_months"] == pytest.approx(months, abs=0.01)


async def test_age_months_follow_fhir_over_text() -> None:
    state = initial_state("p", "мальчик 2 месяца")
    state["patient_age"], state["fhir_age_months"] = 10, 120
    state["facts"] = [_age_fact(0.17, unit="years")]
    result = await node_merge_patient_context(state)
    assert (result["patient_age"], result["patient_age_months"]) == (10, 120)


async def test_age_months_none_without_age() -> None:
    result = await node_merge_patient_context(initial_state("p", "текст"))
    assert result["patient_age_months"] is None


@pytest.mark.parametrize("raw", [None, "", "2025", "не дата", "2999-01-01"])
def test_age_months_bad_birthdate(raw: str | None) -> None:
    assert _age_months_from_birthdate(raw) is None


def test_demographic_only_is_not_clinical_data() -> None:
    state = initial_state("p", "пациент 45 лет")
    state["facts"] = [_age_fact(45)]
    assert route_after_rules(state) == "node_generate"
    state["facts"].append({"canonical_entity": "cough"})
    assert route_after_rules(state) == "node_retrieve"


def _attribution_state(sources: list[str], retrieved: list[str]) -> Any:
    state = initial_state("p", "текст")
    state["rule_hits"] = [{"rule_id": "r1", "sources": sources}]
    state["retrieved"] = [{"source": source, "text": "t"} for source in retrieved]
    return state


def test_only_exact_retrieved_sources_are_offered_for_citation() -> None:
    state = _attribution_state(
        [PREFIX + "Внебольничная пневмония", PREFIX + "Пневмония (дети)"],
        [PREFIX + "Антибиотики при ОРВИ", PREFIX + "Внебольничная пневмония"],
    )
    system, user = build_generate_messages(state)
    hit = json.loads(user["content"])["rule_hits"][0]
    assert hit["sources"] == [PREFIX + "Внебольничная пневмония"]
    assert "АТРИБУЦИЯ ПРАВИЛ К ИСТОЧНИКАМ" in system["content"]
    # Второго источника (другой возраст) в выдаче нет — это не пропуск.
    assert rules_with_missing_sources(state) == []


@pytest.mark.parametrize(
    "retrieved",
    [
        [],
        [PREFIX + "Антибиотики при ОРВИ"],
        # Названия сравниваются дословно: таблицы алиасов нет.
        [PREFIX + "Пневмония"],
    ],
)
def test_rule_without_any_source_is_reported(retrieved: list[str]) -> None:
    state = _attribution_state([PREFIX + "Внебольничная пневмония"], retrieved)
    _, user = build_generate_messages(state)
    assert json.loads(user["content"])["rule_hits"][0]["sources"] == []
    assert rules_with_missing_sources(state) == ["r1"]


def test_hit_without_sources_is_not_reported() -> None:
    assert rules_with_missing_sources(_attribution_state([], [])) == []


@pytest.mark.parametrize("source", ["fhir", "text", "none"])
def test_prompt_carries_age_source(source: str) -> None:
    state = initial_state("p", "текст")
    state["age_source"] = source
    system, user = build_generate_messages(state)
    assert json.loads(user["content"])["age_source"] == source
    # Блок только при возрасте из текста: иначе модель копирует оговорку без повода.
    assert ("ВОЗРАСТ ИЗ ТЕКСТА" in system["content"]) is (source == "text")


@pytest.mark.parametrize("source", ["fhir", "text"])
def test_template_marks_text_age(source: str) -> None:
    state = initial_state("p", "текст")
    state["patient_age"], state["age_source"] = 70, source
    summary, _ = template_generate(state)
    assert ("Возраст указан по тексту: 70 лет;" in summary) is (source == "text")


@pytest.mark.parametrize(
    ("age", "months", "expected"),
    [
        (None, None, "неизвестен"),
        (0, 2.04, "2 мес."),
        (0.17, None, "2 мес."),
        (0, 0.69, "новорождённый"),
        (0, 0, "новорождённый"),
        (0, None, "менее 1 года"),
        (1, 12, "1 год"),
        (3, None, "3 года"),
        (5, None, "5 лет"),
        (11, None, "11 лет"),
        (21, None, "21 год"),
    ],
)
def test_format_age(age: float | None, months: float | None, expected: str) -> None:
    assert _format_age(age, months) == expected


def test_infant_age_is_not_shown_as_zero() -> None:
    state = initial_state("p", "мальчик 2 месяца")
    state["patient_age"], state["patient_age_months"], state["age_source"] = 0, 2.04, "text"
    summary, _ = template_generate(state)
    assert "Возраст указан по тексту: 2 мес.;" in summary
    _, user = build_generate_messages(state)
    assert json.loads(user["content"])["patient_age_formatted"] == "2 мес."


def test_every_rule_source_exists_in_corpus() -> None:
    """rules_v1.json называет источники дословно так же, как корпус."""
    lines = (DATA / "guidelines" / "synthetic_v1.jsonl").read_text(encoding="utf-8").splitlines()
    corpus = {json.loads(line)["source"] for line in lines if line.strip()}
    ruleset = json.loads((DATA / "rules" / "rules_v1.json").read_text(encoding="utf-8"))
    unknown = {s for rule in ruleset["rules"] for s in rule["sources"]} - corpus
    assert not unknown
