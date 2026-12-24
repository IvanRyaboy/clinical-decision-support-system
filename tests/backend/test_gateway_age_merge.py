"""Merge возраста FHIR / текст и атрибуция правил к источникам (чистые функции, без сети)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from services.gateway.app.graph import (
    _matching_sources,
    _merge_age,
    build_generate_messages,
    initial_state,
    route_after_rules,
    rules_with_missing_sources,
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


def test_topic_source_resolves_to_corpus_names() -> None:
    state = _attribution_state(
        [PREFIX + "Пневмония"],
        [PREFIX + "Антибиотики при ОРВИ", PREFIX + "Внебольничная пневмония"],
    )
    system, user = build_generate_messages(state)
    hit = json.loads(user["content"])["rule_hits"][0]
    assert hit["sources"] == [PREFIX + "Внебольничная пневмония"]
    assert "АТРИБУЦИЯ ПРАВИЛ К ИСТОЧНИКАМ" in system["content"]
    assert rules_with_missing_sources(state) == []


def test_missing_source_is_reported_and_not_offered_for_citation() -> None:
    # «Антибиотики при ОРВИ» близко по теме, но не является источником правила об ОРВИ.
    state = _attribution_state([PREFIX + "ОРВИ"], [PREFIX + "Антибиотики при ОРВИ"])
    _, user = build_generate_messages(state)
    assert json.loads(user["content"])["rule_hits"][0]["sources"] == []
    assert rules_with_missing_sources(state) == ["r1"]


def test_partially_missing_sources_are_reported() -> None:
    state = _attribution_state(
        [PREFIX + "Кашель", PREFIX + "Пневмония"], [PREFIX + "Кашель у взрослых"]
    )
    assert rules_with_missing_sources(state) == ["r1"]


def test_hit_without_sources_is_not_reported() -> None:
    assert rules_with_missing_sources(_attribution_state([], [])) == []


def test_every_rule_source_exists_in_corpus() -> None:
    """Защита от расхождения rules_v1.json, корпуса и таблицы сопоставления."""
    lines = (DATA / "guidelines" / "synthetic_v1.jsonl").read_text(encoding="utf-8").splitlines()
    corpus = [json.loads(line)["source"] for line in lines if line.strip()]
    ruleset = json.loads((DATA / "rules" / "rules_v1.json").read_text(encoding="utf-8"))
    unresolved = {
        source
        for rule in ruleset["rules"]
        for source in rule["sources"]
        if not _matching_sources(source, corpus)
    }
    assert not unresolved
