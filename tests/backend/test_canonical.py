"""Unit-тесты канонизации и дедупликации (без LLM)."""

from typing import Any

import pytest

from services.extraction.app.canonical import (
    CANONICAL_MAP,
    apply_canonicalization,
    canonicalize,
    deduplicate,
)
from shared.schemas import ClinicalFact

SPAN = (0, 14)


def _fact(entity: str, **kwargs: Any) -> ClinicalFact:
    kwargs.setdefault("source_span", SPAN)
    return ClinicalFact(entity=entity, **kwargs)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("АД", "blood_pressure"),
        ("артериальное давление", "blood_pressure"),
        ("давление", "blood_pressure"),
        ("лихорадка", "fever"),
        ("температура тела", "body_temperature"),
        ("температура", "body_temperature"),
        ("SpO₂", "oxygen_saturation"),
        ("ЧДД", "respiratory_rate"),
        ("печёночная недостаточность", "liver_failure"),
        ("цирроз", "liver_failure"),
        ("желудочно-кишечное кровотечение", "gi_bleeding"),
        ("амоксициллин", "antibiotic"),
        ("сатурация", "oxygen_saturation"),
    ],
)
def test_canonicalize_known_aliases(raw: str, expected: str) -> None:
    assert canonicalize(raw) == expected


def test_rr_aliases() -> None:
    for raw in (
        "ЧДД",
        "ЧД",
        "частота дыхания",
        "частота дыхательных движений",
        "RR",
        "respiratory rate",
        "respiratory_rate",
    ):
        assert canonicalize(raw) == "respiratory_rate", raw
    assert canonicalize("ЧСС") == "heart_rate"


def test_confusion_aliases() -> None:
    for raw in (
        "спутанность",
        "спутанность сознания",
        "нарушение сознания",
        "дезориентация",
        "оглушение",
        "сопор",
        "confusion",
        "altered mental status",
    ):
        assert canonicalize(raw) == "confusion", raw


def test_patient_age_aliases() -> None:
    for raw in (
        "возраст",
        "возраст пациента",
        "пациент",
        "лет",
        "год",
        "года",
        "мальчик",
        "девочка",
        "ребёнок",
        "ребенок",
        "мужчина",
        "женщина",
        "age",
        "patient_age",
    ):
        assert canonicalize(raw) == "patient_age", raw


def test_fever_duration_aliases() -> None:
    for raw in (
        "длительность лихорадки",
        "длительность температуры",
        "fever duration",
        "fever_duration",
        "fever_duration_days",
    ):
        assert canonicalize(raw) == "fever_duration_days", raw
    assert canonicalize("кашель") == "cough"


def test_cough_duration_aliases() -> None:
    for raw in (
        "длительность кашля",
        "кашляет",
        "cough duration",
        "cough_duration",
        "cough_duration_days",
    ):
        assert canonicalize(raw) == "cough_duration_days", raw
    assert canonicalize("кашель") == "cough"


def test_fever_symptom_aliases() -> None:
    for raw in ("лихорадка", "лихорадит", "температурит", "febrile", "fever_symptom", "fever"):
        assert canonicalize(raw) == "fever", raw


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (None, None, "fever"),
        (5, "days", "fever_duration_days"),
        ("5", "дней", "fever_duration_days"),
        (38.5, "C", "fever"),
    ],
)
def test_fever_verb_with_duration_value(value: Any, unit: str | None, expected: str) -> None:
    [fact] = apply_canonicalization([_fact("лихорадит", value=value, unit=unit)])
    assert fact.canonical_entity == expected


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (None, None, "cough"),
        (21, "days", "cough_duration_days"),
        ("21", "дней", "cough_duration_days"),
    ],
)
def test_cough_verb_with_duration_value(value: Any, unit: str | None, expected: str) -> None:
    [fact] = apply_canonicalization([_fact("кашляет", value=value, unit=unit)])
    assert fact.canonical_entity == expected


def test_fever_and_temperature_stay_distinct() -> None:
    assert canonicalize("лихорадка") != canonicalize("температура")


def test_canonical_map_keys_are_normalized() -> None:
    for key in CANONICAL_MAP:
        # Латинская «x» вместо кириллической «х» выглядит так же, но ключ не сработает.
        assert not (any("а" <= c <= "я" for c in key) and any("a" <= c <= "z" for c in key)), key
        assert key == " ".join(key.lower().split()) and "ё" not in key, key


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("какой-то новый симптом", "какой-то новый симптом"),
        ("Какой-то  НОВЫЙ симптом.", "какой-то новый симптом"),
        ("Гемоглобин", "hemoglobin"),
        ("  АД  ", "blood_pressure"),
    ],
)
def test_canonicalize_unknown_passthrough(raw: str, expected: str) -> None:
    assert canonicalize(raw) == expected


def test_unknown_entity_is_logged() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        canonicalize("Варфарин")
        canonicalize("кашель")
        canonicalize("fever")

    assert [(e["event"], e["entity"]) for e in logs] == [("unknown_entity", "варфарин")]


def test_deduplicate_same_canonical_and_span() -> None:
    weak = _fact("fever", canonical_entity="fever", confidence=0.7)
    strong = _fact("лихорадка", canonical_entity="fever", confidence=0.9)

    first, second = deduplicate([weak, strong])

    assert second.duplicate_of is None and second.confidence == 0.9
    assert first.duplicate_of == second.id is not None
    assert weak.id is None and weak.duplicate_of is None  # вход не мутируется


def test_deduplicate_different_assertion_not_collapsed() -> None:
    facts = [
        _fact("кашель", canonical_entity="cough", assertion_status="present"),
        _fact("кашель", canonical_entity="cough", assertion_status="absent"),
    ]

    assert [f.duplicate_of for f in deduplicate(facts)] == [None, None]


def test_deduplicate_different_canonical_not_collapsed() -> None:
    facts = apply_canonicalization([_fact("лихорадка"), _fact("температура тела")])

    assert [f.canonical_entity for f in facts] == ["fever", "body_temperature"]
    assert [f.duplicate_of for f in facts] == [None, None]


def test_deduplicate_without_span_not_collapsed() -> None:
    facts = apply_canonicalization(
        [_fact("АД", source_span=None), _fact("давление", source_span=None)]
    )

    assert [f.duplicate_of for f in facts] == [None, None]


def test_apply_canonicalization_full() -> None:
    first, second = apply_canonicalization(
        [_fact("АД", confidence=0.9), _fact("артериальное давление", confidence=0.8)]
    )

    assert first.canonical_entity == second.canonical_entity == "blood_pressure"
    assert (first.entity, second.entity) == ("АД", "артериальное давление")
    assert first.duplicate_of is None
    assert second.duplicate_of == first.id


def test_apply_canonicalization_overwrites_llm_supplied_fields() -> None:
    fact = _fact("кашель", id="x", canonical_entity="pneumonia", duplicate_of="x")

    (result,) = apply_canonicalization([fact])

    assert result.id != "x"
    assert result.canonical_entity == "cough"
    assert result.duplicate_of is None
