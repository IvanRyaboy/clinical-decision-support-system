"""Evaluator правил: derived facts и action hits без LLM."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.rules.app.dsl import RuleCondition, Ruleset, load_ruleset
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


def _bp_ids(value: str) -> list[str]:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value=value)])
    return _ids(hits)


def test_hypertensive_crisis() -> None:
    hits, derived = evaluate(RULESET, [_fact("blood_pressure", value="180/120")])
    assert _ids(hits) == ["hypertensive-crisis"]
    assert hits[0].severity == "critical"
    assert "180/120" in hits[0].explanation
    assert derived == []


def test_hypertensive_crisis_or_systolic() -> None:
    assert _bp_ids("200/90") == ["hypertensive-crisis"]


def test_hypertensive_crisis_or_diastolic() -> None:
    assert _bp_ids("170/125") == ["hypertensive-crisis"]


def test_hypertensive_crisis_both() -> None:
    assert _bp_ids("180/120") == ["hypertensive-crisis"]


def test_crisis_systolic_boundary() -> None:
    assert _bp_ids("180/119") == ["hypertensive-crisis"]


def test_crisis_diastolic_boundary() -> None:
    assert _bp_ids("179/120") == ["hypertensive-crisis"]


def test_hypertensive_urgency() -> None:
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value="165/105")])
    assert _ids(hits) == ["hypertensive-urgency"]
    assert hits[0].severity == "warning"


def test_hypertensive_urgency_isolated() -> None:
    assert _bp_ids("165/105") == ["hypertensive-urgency"]


def test_hypertensive_urgency_boundary_upper() -> None:
    assert _bp_ids("179/119") == ["hypertensive-urgency"]


def test_hypertensive_urgency_boundary_lower() -> None:
    assert _bp_ids("160/100") == ["hypertensive-urgency"]


def test_below_urgency() -> None:
    assert _bp_ids("159/99") == []


def test_bp_below_urgency() -> None:
    assert _bp_ids("150/95") == []


def test_urgency_isolated_systolic() -> None:
    assert _bp_ids("170/95") == ["hypertensive-urgency"]


def test_urgency_isolated_diastolic() -> None:
    assert _bp_ids("150/110") == ["hypertensive-urgency"]


def test_urgency_systolic_boundary_lower() -> None:
    assert _bp_ids("160/80") == ["hypertensive-urgency"]


def test_urgency_diastolic_boundary_lower() -> None:
    assert _bp_ids("130/100") == ["hypertensive-urgency"]


def test_urgency_both_boundaries() -> None:
    assert _bp_ids("160/100") == ["hypertensive-urgency"]


def test_urgency_upper_boundary_systolic() -> None:
    assert _bp_ids("179/95") == ["hypertensive-urgency"]


def test_urgency_upper_boundary_diastolic() -> None:
    assert _bp_ids("150/119") == ["hypertensive-urgency"]


def test_no_urgency_isolated_low() -> None:
    assert _bp_ids("159/99") == []


def test_crisis_excludes_urgency_systolic() -> None:
    assert _bp_ids("180/95") == ["hypertensive-crisis"]


def test_crisis_excludes_urgency_diastolic() -> None:
    assert _bp_ids("150/120") == ["hypertensive-crisis"]


def test_crisis_double_boundary() -> None:
    assert _bp_ids("180/120") == ["hypertensive-crisis"]


def test_crisis_severe_isolated_systolic() -> None:
    assert _bp_ids("200/90") == ["hypertensive-crisis"]


def test_crisis_severe_isolated_diastolic() -> None:
    assert _bp_ids("150/130") == ["hypertensive-crisis"]


def test_bp_ge_operator_still_works() -> None:
    condition = RuleCondition(fact="blood_pressure", op="bp_ge", value="180/120")
    assert _match_condition(condition, [_fact("blood_pressure", value="180/120")]) is not None
    assert _match_condition(condition, [_fact("blood_pressure", value="200/90")]) is None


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


def _urgency_hit(*values: str):
    hits, _ = evaluate(RULESET, [_fact("blood_pressure", value=value) for value in values])
    return next(hit for hit in hits if hit.rule_id == "hypertensive-urgency")


def test_urgency_multi_bp_no_wrong_value_in_explanation() -> None:
    explanation = _urgency_hit("120/80", "170/95").explanation.lower()
    assert "120/80" not in explanation
    assert "170/95" not in explanation


def test_urgency_single_bp_generic_explanation() -> None:
    explanation = _urgency_hit("170/95").explanation
    assert explanation.startswith("АД в диапазоне повышения")
    assert "170/95" not in explanation
    assert "{value}" not in explanation


def test_urgency_multi_bp_supporting_facts_deduped() -> None:
    facts = _urgency_hit("120/80", "170/95").supporting_facts
    assert len(facts) == 2
    assert {fact.value for fact in facts} == {"120/80", "170/95"}


def test_urgency_single_bp_supporting_facts_deduped() -> None:
    facts = _urgency_hit("170/95").supporting_facts
    assert [fact.value for fact in facts] == ["170/95"]


def test_ruleset_version_updated() -> None:
    assert RULESET.ruleset_version == "0.9.0"
    assert len(RULESET.rules) == 14


def _crb65(age: int | None, *bp: str) -> list:
    facts = [_fact("pneumonia")] + [_fact("blood_pressure", value=value) for value in bp]
    hits, _ = evaluate(RULESET, facts, patient_age=age)
    return hits


def test_patient_age_pseudo_fact() -> None:
    ruleset = Ruleset.model_validate(
        {
            "ruleset_version": "test",
            "rules": [
                {
                    "id": "context-derived",
                    "severity": "info",
                    "when": {
                        "all": [
                            {"fact": "patient_age", "op": "==", "value": 75},
                            {"fact": "patient_sex", "op": "==", "value": "female"},
                        ]
                    },
                    "emit": {"entity": "elderly_female", "value": True},
                    "explanation": "x",
                }
            ],
        }
    )
    hits, derived = evaluate(ruleset, [], patient_age=75, patient_sex="female")
    assert _ids(hits) == ["context-derived"]
    assert [fact.evidence_quote for fact in hits[0].supporting_facts] == [
        "ehr:patient_age",
        "ehr:patient_sex",
    ]
    assert [fact.canonical_entity for fact in derived] == ["elderly_female"]


def test_patient_age_without_pneumonia() -> None:
    hits, _ = evaluate(RULESET, [], patient_age=75)
    assert hits == []


def test_crb65_age() -> None:
    hits = _crb65(75)
    assert _ids(hits) == ["pneumonia-crb65-age", "pneumonia-antibiotics-info"]
    assert hits[0].severity == "warning"
    assert "ehr:patient_age" in [fact.evidence_quote for fact in hits[0].supporting_facts]


def test_crb65_age_under_65() -> None:
    assert _ids(_crb65(64)) == ["pneumonia-antibiotics-info"]


def test_crb65_age_boundary() -> None:
    assert "pneumonia-crb65-age" in _ids(_crb65(65))


def test_crb65_hypotension() -> None:
    assert _ids(_crb65(45, "85/50")) == [
        "pneumonia-crb65-hypotension",
        "pneumonia-antibiotics-info",
    ]


def test_crb65_high() -> None:
    hits = _crb65(75, "85/50")
    assert _ids(hits) == [
        "pneumonia-crb65-high",
        "pneumonia-crb65-age",
        "pneumonia-crb65-hypotension",
        "pneumonia-antibiotics-info",
    ]
    assert hits[0].severity == "critical"


@pytest.mark.parametrize(
    ("bp", "hypotension"),
    [
        ("89/70", True),
        ("90/70", False),
        ("100/60", True),
        ("100/55", True),
        ("100/61", False),
    ],
)
def test_crb65_blood_pressure_boundaries(bp: str, hypotension: bool) -> None:
    ids = _ids(_crb65(75, bp))
    assert ("pneumonia-crb65-hypotension" in ids) is hypotension
    assert ("pneumonia-crb65-high" in ids) is hypotension


def test_patient_age_none_graceful() -> None:
    assert _ids(_crb65(None)) == ["pneumonia-antibiotics-info"]


def test_patient_age_not_in_derived_facts() -> None:
    _, derived = evaluate(
        RULESET,
        [_fact("body_temperature", value=38.5)],
        patient_age=75,
        patient_sex="male",
    )
    assert [fact.canonical_entity for fact in derived] == ["fever_present"]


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
