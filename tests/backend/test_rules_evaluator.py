"""Evaluator правил: derived facts и action hits без LLM."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.rules.app.dsl import RuleCondition, load_ruleset
from services.rules.app.evaluator import _match_condition, _parse_bp, evaluate
from shared.schemas import ClinicalFact

RULESET = load_ruleset(str(Path(__file__).resolve().parents[2] / "data" / "rules" / "rules_v1.json"))


def _fact(
    canonical: str,
    *,
    value: str | float | bool | None = None,
    assertion_status: str = "present",
    entity: str | None = None,
) -> ClinicalFact:
    return ClinicalFact(
        entity=entity or canonical,
        canonical_entity=canonical,
        value=value,
        assertion_status=assertion_status,  # type: ignore[arg-type]
        confidence=0.9,
    )


def _ids(hits) -> list[str]:
    return [hit.rule_id for hit in hits]


def test_fever_derived() -> None:
    hits, derived = evaluate(RULESET, [_fact("body_temperature", value=38.5)])
    assert any(fact.canonical_entity == "fever_present" for fact in derived)
    assert "fever-derived" in _ids(hits)
    assert "fever-prolonged-info" in _ids(hits)


def test_fever_derived_below_threshold() -> None:
    hits, derived = evaluate(RULESET, [_fact("body_temperature", value=37.5)])
    assert all(fact.canonical_entity != "fever_present" for fact in derived)
    assert "fever-derived" not in _ids(hits)


def test_fever_cough_workup() -> None:
    hits, derived = evaluate(
        RULESET,
        [_fact("body_temperature", value=38.5), _fact("cough")],
    )
    assert any(fact.canonical_entity == "fever_present" for fact in derived)
    assert _ids(hits) == [
        "fever-derived",
        "fever-prolonged-info",
        "fever-cough-workup-info",
    ]


def test_hypoxia_hospitalization() -> None:
    hits, _ = evaluate(RULESET, [_fact("oxygen_saturation", value=90)])
    hypoxia = next(hit for hit in hits if hit.rule_id == "hypoxia-hospitalization")
    assert hypoxia.severity == "critical"
    assert "90" in hypoxia.explanation


def test_paracetamol_liver_critical() -> None:
    hits, _ = evaluate(
        RULESET,
        [_fact("paracetamol"), _fact("liver_failure")],
    )
    hit = next(item for item in hits if item.rule_id == "paracetamol-liver-critical")
    assert hit.severity == "critical"


def test_paracetamol_without_liver() -> None:
    hits, _ = evaluate(RULESET, [_fact("paracetamol")])
    assert "paracetamol-liver-critical" not in _ids(hits)
    assert "aspirin-reye-info" not in _ids(hits)
    assert hits == []


def test_ibuprofen_gi_critical() -> None:
    hits, _ = evaluate(RULESET, [_fact("ibuprofen"), _fact("gi_bleeding")])
    hit = next(item for item in hits if item.rule_id == "ibuprofen-gi-critical")
    assert hit.severity == "critical"


def test_uri_antibiotics() -> None:
    hits, _ = evaluate(RULESET, [_fact("uri"), _fact("antibiotic")])
    hit = next(item for item in hits if item.rule_id == "uri-no-antibiotics-warning")
    assert hit.severity == "warning"


def test_aspirin_reye() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")])
    hit = next(item for item in hits if item.rule_id == "aspirin-reye-info")
    assert hit.severity == "info"


def test_assertion_status_absent_not_matched() -> None:
    hits, derived = evaluate(
        RULESET,
        [_fact("body_temperature", value=38.5, assertion_status="absent")],
    )
    assert derived == []
    assert "fever-derived" not in _ids(hits)


def test_no_facts_no_hits() -> None:
    hits, derived = evaluate(RULESET, [])
    assert hits == []
    assert derived == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("120/80", (120.0, 80.0)),
        ("120 / 80", (120.0, 80.0)),
        ([120, 80], (120.0, 80.0)),
        ("120", None),
        (120, None),
        (None, None),
        ("н/д", None),
    ],
)
def test_parse_bp_variants(raw: object, expected: tuple[float, float] | None) -> None:
    assert _parse_bp(raw) == expected


def test_hypertensive_crisis() -> None:
    hits, derived = evaluate(RULESET, [_fact("blood_pressure", value="180/120")])
    hit = next(item for item in hits if item.rule_id == "hypertensive-crisis")
    assert hit.severity == "critical"
    assert "180/120" in hit.explanation
    assert derived == []
    assert "fever-derived" not in _ids(hits)


def test_hypertensive_urgency() -> None:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value="165/105")])
    assert _ids(hits) == ["hypertensive-urgency"]
    assert hits[0].severity == "warning"


def test_bp_below_urgency() -> None:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value="150/95")])
    assert hits == []


def test_bp_ge_boundary() -> None:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value="180/119")])
    assert _ids(hits) == ["hypertensive-urgency"]


def test_bp_ge_exact() -> None:
    # Правила не взаимоисключающие: urgency тоже срабатывает, но криз идёт первым.
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value="180/120")])
    assert _ids(hits) == ["hypertensive-crisis", "hypertensive-urgency"]


@pytest.mark.parametrize("raw", ["н/д", "высокое", "180", "180/", None])
def test_bp_malformed(raw: str | None) -> None:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value=raw)])
    assert hits == []


@pytest.mark.parametrize(
    ("op", "threshold", "matches"),
    [
        ("bp_systolic_lt", 121, True),
        ("bp_systolic_lt", 120, False),
        ("bp_diastolic_lt", 81, True),
        ("bp_diastolic_lt", 80, False),
        ("bp_systolic_ge", "abc", False),
        ("bp_ge", "180", False),
    ],
)
def test_bp_operator_thresholds(op: str, threshold: str | int, matches: bool) -> None:
    condition = RuleCondition.model_validate(
        {"fact": "blood_pressure", "op": op, "value": threshold}
    )
    fact = _fact("blood_pressure", value="120/80")
    assert (_match_condition(condition, [fact]) is not None) is matches


def test_ruleset_version_updated() -> None:
    assert RULESET.ruleset_version == "0.8.1"
    assert len(RULESET.rules) == 11


def test_priority_order() -> None:
    hits, _ = evaluate(
        RULESET,
        [
            _fact("aspirin"),
            _fact("paracetamol"),
            _fact("liver_failure"),
            _fact("oxygen_saturation", value=90),
        ],
    )
    ids = _ids(hits)
    assert ids.index("paracetamol-liver-critical") < ids.index("hypoxia-hospitalization")
    assert ids.index("hypoxia-hospitalization") < ids.index("aspirin-reye-info")
    priorities = [
        next(rule.priority for rule in RULESET.rules if rule.id == hit.rule_id) for hit in hits
    ]
    assert priorities == sorted(priorities)
