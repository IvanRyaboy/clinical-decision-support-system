"""Post-generation guard: шкалы, не подтверждённые rule_hits, и промпт generate."""

from __future__ import annotations

import json

import pytest

from services.gateway.app.graph import (
    _contains_hallucinated_score,
    age_exclude_text_terms,
    build_generate_messages,
    initial_state,
)

NO_SCORE_HITS = [{"rule_id": "pneumonia-antibiotics-info"}]
CRB_HITS = [{"rule_id": "pneumonia-crb65-score-1"}]


def test_guard_detects_crb65_without_hit() -> None:
    assert _contains_hallucinated_score("CRB-65 3 балла", NO_SCORE_HITS) == "crb-65"


def test_guard_ok_crb65_with_hit() -> None:
    assert _contains_hallucinated_score("По CRB-65 1 балл.", CRB_HITS) is None
    assert _contains_hallucinated_score("По CRB65 1 балл.", CRB_HITS) is None


@pytest.mark.parametrize(
    ("summary", "keyword"),
    [
        ("crb65", "crb65"),
        ("CRB-65", "crb-65"),
        ("Curb-65", "curb-65"),
        # Типографские варианты написания: en dash, неразрывный дефис, пробел.
        ("CRB\u201365", "crb-65"),
        ("CRB\u201165", "crb-65"),
        ("CURB 65", "curb-65"),
    ],
)
def test_guard_case_insensitive(summary: str, keyword: str) -> None:
    assert _contains_hallucinated_score(summary, []) == keyword


def test_guard_curb65_not_covered_by_crb65_hit() -> None:
    assert _contains_hallucinated_score("CURB-65 = 2", CRB_HITS) == "curb-65"


def test_guard_pews_detected() -> None:
    assert _contains_hallucinated_score("PEWS 5", NO_SCORE_HITS) == "pews"


def test_guard_no_scores_clean() -> None:
    summary = "Пневмония, ЧДД 35/мин. Требует проверки врачом."
    assert _contains_hallucinated_score(summary, NO_SCORE_HITS) is None


@pytest.mark.parametrize("age", [None, 0, 11, 17])
def test_adult_scores_excluded_from_retrieval(age: int | None) -> None:
    assert "CRB-65" in age_exclude_text_terms(age)


@pytest.mark.parametrize("age", [18, 76])
def test_adults_keep_score_chunks(age: int) -> None:
    assert age_exclude_text_terms(age) == []


@pytest.mark.parametrize("age", [11, None])
def test_prompt_carries_patient_age_and_forbids_scores(age: int | None) -> None:
    state = initial_state("p", "текст")
    state["patient_age"], state["patient_sex"] = age, "male"
    system, user = build_generate_messages(state)
    assert json.loads(user["content"])["patient"] == {"age": age, "sex": "male"}
    assert "Ты НЕ вычисляешь клинические шкалы" in system["content"]
