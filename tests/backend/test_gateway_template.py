"""Fallback-шаблон generate: explanation правил и источники вместо одних rule_id."""

from __future__ import annotations

from services.gateway.app.graph import (
    EXPANDED_SEARCH_WARNING,
    _guard_summary,
    initial_state,
    template_generate,
)

SOURCE = "Синтетическая сводка CDSS: Внебольничная пневмония"
HITS = [
    {
        "rule_id": "pneumonia-antibiotics-info",
        "severity": "info",
        "explanation": "Пневмония подтверждена. Обсудить с врачом показания к госпитализации.",
    },
    {
        "rule_id": "hypoxia-hospitalization",
        "severity": "critical",
        "explanation": "SpO2 90% < 93%.",
    },
]


def _state(hits: list[dict], sources: list[str]):
    state = initial_state("p-1", "текст")
    state["facts"] = [{"entity": "пневмония"}]
    state["rule_hits"] = hits
    state["retrieved"] = [{"source": source} for source in sources]
    return state


def test_template_with_hits() -> None:
    summary, requires_review = template_generate(_state(HITS, [SOURCE, SOURCE]))
    assert "Пациент p-1. Обнаружено клинических фактов: 1." in summary
    assert f"- [INFO] {HITS[0]['explanation']}" in summary
    assert f"- [CRITICAL] {HITS[1]['explanation']}" in summary
    assert f"Источники: {SOURCE}\n" in summary
    assert summary.endswith("Требует проверки врачом.")
    assert requires_review is True


def test_template_no_hits() -> None:
    summary, requires_review = template_generate(_state([], [SOURCE]))
    assert "Сработавших правил нет." in summary
    assert requires_review is True


def test_template_no_sources() -> None:
    summary, _ = template_generate(_state(HITS, []))
    assert "Источники: нет данных в корпусе." in summary


def test_template_warns_when_search_expanded() -> None:
    state = _state(HITS, [SOURCE])
    assert EXPANDED_SEARCH_WARNING not in template_generate(state)[0]
    state["expanded_search"] = True
    summary, _ = template_generate(state)
    assert EXPANDED_SEARCH_WARNING in summary
    assert summary.endswith("Требует проверки врачом.")


def test_guard_fallback_is_informative() -> None:
    fallback = _guard_summary(_state(HITS[:1], [SOURCE]), "CRB-65 3 балла")
    assert fallback is not None
    assert "CRB-65" not in fallback
    assert HITS[0]["explanation"] in fallback
    assert SOURCE in fallback
