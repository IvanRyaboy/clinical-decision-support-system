"""Evaluator правил: derived facts и action hits без LLM."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.rules.app.dsl import RuleCondition, Ruleset, load_ruleset
from services.rules.app.evaluator import _match_condition, _parse_bp, evaluate
from shared.schemas import ClinicalFact

RULESET = load_ruleset(
    str(Path(__file__).resolve().parents[2] / "data" / "rules" / "rules_v1.json")
)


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


DURATION_UNKNOWN = "fever-duration-unknown"
KAWASAKI_UNKNOWN = "fever-child-kawasaki-unknown-duration"
# Лихорадка у ребёнка без длительности, в порядке priority.
CHILD_NO_DURATION = ["fever-derived", DURATION_UNKNOWN, KAWASAKI_UNKNOWN, "fever-child-info"]


def test_fever_derived() -> None:
    hits, derived = evaluate(RULESET, [_fact("body_temperature", value=38.5)])
    assert any(fact.canonical_entity == "fever_present" for fact in derived)
    assert "fever-derived" in _ids(hits)


def test_fever_derived_below_threshold() -> None:
    hits, derived = evaluate(RULESET, [_fact("body_temperature", value=37.5)])
    assert all(fact.canonical_entity != "fever_present" for fact in derived)
    assert "fever-derived" not in _ids(hits)


def test_fever_cough_workup() -> None:
    hits, derived = evaluate(
        RULESET,
        [_fact("body_temperature", value=38.5), _fact("cough")],
        patient_age=45,
    )
    assert any(fact.canonical_entity == "fever_present" for fact in derived)
    assert _ids(hits) == [
        "fever-derived",
        "fever-prolonged-info",
        "fever-cough-workup-info",
    ]


def _fever_ids(patient_age: int | None) -> list[str]:
    hits, _ = evaluate(RULESET, [_fact("body_temperature", value=38.5)], patient_age=patient_age)
    return _ids(hits)


def test_fever_prolonged_fires_adult() -> None:
    assert _fever_ids(45) == ["fever-derived", "fever-prolonged-info"]


def test_fever_prolonged_not_fires_child() -> None:
    assert _fever_ids(10) == CHILD_NO_DURATION


def test_fever_prolonged_not_fires_age_none() -> None:
    assert _fever_ids(None) == ["fever-derived"]


def test_fever_child_info_fires_age_10() -> None:
    hits, _ = evaluate(RULESET, [_fact("body_temperature", value=38.5)], patient_age=10)
    hit = next(item for item in hits if item.rule_id == "fever-child-info")
    assert hit.severity == "info"
    assert hit.rule_version == "2.0.0"
    assert "Кавасаки" not in hit.explanation
    assert "3 месяцев" not in hit.explanation
    assert hit.sources == ["Синтетическая сводка CDSS: Лихорадка у детей"]
    assert "fever-prolonged-info" not in _ids(hits)


def test_fever_child_info_not_fires_adult() -> None:
    ids = _fever_ids(45)
    assert "fever-child-info" not in ids
    assert "fever-prolonged-info" in ids


def test_fever_child_info_age_18_boundary() -> None:
    assert _fever_ids(18) == ["fever-derived", "fever-prolonged-info"]


def test_fever_child_info_age_17() -> None:
    assert _fever_ids(17) == CHILD_NO_DURATION


AGE_3MO = "fever-child-age-3mo"
CHILD_INFO = "fever-child-info"
KAWASAKI = "fever-child-kawasaki"


def _child_fever(age: int | None, *, months: float | None = None, days: float | str | None = None):
    facts = [_fact("body_temperature", value=38.5)]
    if days is not None:
        facts.append(_fact("fever_duration_days", value=days))
    hits, _ = evaluate(RULESET, facts, patient_age=age, patient_age_months=months)
    return hits


def test_fever_child_age_3mo_critical() -> None:
    hits = _child_fever(0, months=2.04)
    assert _ids(hits) == ["fever-child-age-3mo", *CHILD_NO_DURATION]
    assert hits[0].severity == "critical"
    assert "ehr:patient_age_months" in [f.evidence_quote for f in hits[0].supporting_facts]


@pytest.mark.parametrize(
    ("age", "months"), [(0, 3), (0, 6), (0, 11), (1, 12), (2, 24), (10, 120), (0, None)]
)
def test_fever_child_age_3mo_not_older(age: int, months: float | None) -> None:
    """Порог — месяцы: «patient_age < 3» сработал бы на двухлетнем."""
    ids = _ids(_child_fever(age, months=months))
    assert AGE_3MO not in ids
    assert CHILD_INFO in ids


def test_fever_child_age_3mo_needs_fever() -> None:
    hits, _ = evaluate(RULESET, [], patient_age=0, patient_age_months=2)
    assert hits == []


@pytest.mark.parametrize("days", [5, "5", 5.5, 14])
def test_fever_child_kawasaki_5days(days: float | str) -> None:
    hits = _child_fever(10, days=days)
    assert _ids(hits) == ["fever-derived", KAWASAKI, CHILD_INFO]
    hit = hits[1]
    assert hit.severity == "warning"
    assert hit.sources == ["Синтетическая сводка CDSS: Болезнь Кавасаки"]


@pytest.mark.parametrize("days", [3, 4, 4.5])
def test_fever_child_kawasaki_below_threshold(days: float) -> None:
    assert KAWASAKI not in _ids(_child_fever(10, days=days))


def test_fever_child_kawasaki_no_duration() -> None:
    assert KAWASAKI not in _ids(_child_fever(10))


def test_fever_child_kawasaki_adult_excluded() -> None:
    ids = _ids(_child_fever(45, days=7))
    assert KAWASAKI not in ids
    assert "fever-prolonged-info" in ids


def test_fever_child_age_none_no_kawasaki() -> None:
    assert _ids(_child_fever(None, days=7)) == ["fever-derived"]


def test_fever_child_kawasaki_needs_fever() -> None:
    hits, _ = evaluate(RULESET, [_fact("fever_duration_days", value=7)], patient_age=10)
    assert hits == []


def test_fever_from_symptom() -> None:
    hits, derived = evaluate(RULESET, [_fact("fever")])
    assert [f.canonical_entity for f in derived] == ["fever_present"]
    assert _ids(hits) == ["fever-from-symptom"]


@pytest.mark.parametrize("status", ["absent", "possible", "conditional"])
def test_fever_from_symptom_needs_present(status: str) -> None:
    hits, derived = evaluate(RULESET, [_fact("fever", assertion_status=status)], patient_age=10)
    assert hits == [] and derived == []


def test_fever_from_symptom_dedup_with_temp() -> None:
    facts = [_fact("fever"), _fact("body_temperature", value=38.5)]
    hits, derived = evaluate(RULESET, facts, patient_age=10)
    assert [f.canonical_entity for f in derived].count("fever_present") == 1
    ids = _ids(hits)
    # Оба основания видны врачу, а правила на fever_present срабатывают по одному разу.
    assert {"fever-derived", "fever-from-symptom"} <= set(ids)
    assert ids.count("fever-child-info") == 1
    assert ids.count(DURATION_UNKNOWN) == 1


def test_fever_duration_unknown_derived() -> None:
    hits, derived = evaluate(RULESET, [_fact("fever")], patient_age=10)
    assert [f.canonical_entity for f in derived] == ["fever_present", "fever_duration_unknown"]
    hit = next(item for item in hits if item.rule_id == KAWASAKI_UNKNOWN)
    assert hit.severity == "warning"
    assert hit.sources == ["Синтетическая сводка CDSS: Болезнь Кавасаки"]


@pytest.mark.parametrize("age", [18, 45, None])
def test_fever_duration_unknown_not_for_adult(age: int | None) -> None:
    hits, derived = evaluate(RULESET, [_fact("fever")], patient_age=age)
    assert all(f.canonical_entity != "fever_duration_unknown" for f in derived)
    assert KAWASAKI_UNKNOWN not in _ids(hits)


def test_fever_duration_known_no_unknown() -> None:
    facts = [_fact("fever"), _fact("fever_duration_days", value=3)]
    ids = _ids(evaluate(RULESET, facts, patient_age=10)[0])
    assert not {DURATION_UNKNOWN, KAWASAKI_UNKNOWN, KAWASAKI} & set(ids)


@pytest.mark.parametrize(
    "duration",
    [
        _fact("fever_duration_days"),
        _fact("fever_duration_days", value="несколько"),
        _fact("fever_duration_days", value=5, assertion_status="possible"),
    ],
    ids=["no-value", "not-a-number", "possible"],
)
def test_unusable_duration_keeps_safety_net(duration: ClinicalFact) -> None:
    ids = _ids(evaluate(RULESET, [_fact("fever"), duration], patient_age=10)[0])
    assert KAWASAKI_UNKNOWN in ids
    assert KAWASAKI not in ids


def test_fever_duration_unknown_needs_fever() -> None:
    assert evaluate(RULESET, [], patient_age=10)[0] == []


@pytest.mark.parametrize(("present", "fires"), [(False, True), (True, False)])
def test_not_exists_blocks_rule(present: bool, fires: bool) -> None:
    ruleset = Ruleset.model_validate(
        {
            "ruleset_version": "test",
            "rules": [
                {
                    "id": "guarded",
                    "severity": "info",
                    "when": {
                        "all": [{"fact": "cough"}],
                        "not_exists": [{"fact": "fever_duration_days"}],
                    },
                    "explanation": "x",
                }
            ],
        }
    )
    facts = [_fact("cough")]
    if present:
        facts.append(_fact("fever_duration_days", value=3))
    assert (_ids(evaluate(ruleset, facts)[0]) == ["guarded"]) is fires


def test_fever_child_kawasaki_with_symptom_fever() -> None:
    facts = [_fact("fever"), _fact("fever_duration_days", value=5)]
    ids = _ids(evaluate(RULESET, facts, patient_age=10)[0])
    assert ids == ["fever-from-symptom", KAWASAKI, "fever-child-info"]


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
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=10)
    hit = next(item for item in hits if item.rule_id == "aspirin-reye-info")
    assert hit.severity == "info"


def test_aspirin_reye_adult_excluded() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=45)
    assert "aspirin-reye-info" not in _ids(hits)


def test_aspirin_reye_child() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=10)
    assert "aspirin-reye-info" in _ids(hits)


def test_aspirin_reye_age_none_excluded() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=None)
    assert "aspirin-reye-info" not in _ids(hits)


def test_aspirin_reye_age_18_boundary() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=18)
    assert "aspirin-reye-info" not in _ids(hits)


def test_aspirin_reye_age_17() -> None:
    hits, _ = evaluate(RULESET, [_fact("aspirin")], patient_age=17)
    assert "aspirin-reye-info" in _ids(hits)


def _cough_ids(*, duration: float | None = None, patient_age: int | None = None) -> list[str]:
    facts = [_fact("cough")]
    if duration is not None:
        facts.append(_fact("cough_duration_days", value=duration))
    hits, _ = evaluate(RULESET, facts, patient_age=patient_age)
    return _ids(hits)


def test_cough_chronic_adult_4_weeks() -> None:
    hits, _ = evaluate(
        RULESET,
        [_fact("cough"), _fact("cough_duration_days", value=28)],
        patient_age=45,
    )
    ids = _ids(hits)
    assert "cough-chronic-adult" in ids
    assert "cough-chronic-child" not in ids
    hit = next(item for item in hits if item.rule_id == "cough-chronic-adult")
    assert hit.severity == "warning"


def test_cough_chronic_child_4_weeks() -> None:
    ids = _cough_ids(duration=28, patient_age=10)
    assert "cough-chronic-child" in ids
    assert "cough-chronic-adult" not in ids


def test_cough_chronic_boundary_21() -> None:
    assert "cough-chronic-adult" not in _cough_ids(duration=21, patient_age=45)
    assert "cough-chronic-child" not in _cough_ids(duration=21, patient_age=10)


def test_cough_chronic_boundary_22() -> None:
    assert "cough-chronic-adult" in _cough_ids(duration=22, patient_age=45)
    assert "cough-chronic-child" in _cough_ids(duration=22, patient_age=10)


def test_cough_chronic_age_none() -> None:
    ids = _cough_ids(duration=28, patient_age=None)
    assert "cough-chronic-adult" not in ids
    assert "cough-chronic-child" not in ids


def test_cough_chronic_no_duration() -> None:
    ids = _cough_ids(patient_age=45)
    assert "cough-chronic-adult" not in ids
    assert "cough-chronic-child" not in ids


def test_cough_acute_3_days() -> None:
    ids = _cough_ids(duration=3, patient_age=45)
    assert "cough-chronic-adult" not in ids
    assert "cough-chronic-child" not in ids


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
    assert RULESET.ruleset_version == "0.9.9"
    assert len(RULESET.rules) == 25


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


def _count_ids(minimum: int, maximum: int | None, *present: str) -> list[str]:
    ruleset = Ruleset.model_validate(
        {
            "ruleset_version": "test",
            "rules": [
                {
                    "id": "count-rule",
                    "severity": "info",
                    "when": {
                        "count": {
                            "min": minimum,
                            "max": maximum,
                            "conditions": [{"fact": "a"}, {"fact": "b"}, {"fact": "c"}],
                        }
                    },
                    "explanation": "x",
                }
            ],
        }
    )
    hits, _ = evaluate(ruleset, [_fact(name) for name in present])
    return _ids(hits)


def test_count_ge_1_passes() -> None:
    assert _count_ids(1, None, "b") == ["count-rule"]


def test_count_ge_1_fails() -> None:
    assert _count_ids(1, None, "d") == []


def test_count_range_1_to_1() -> None:
    assert _count_ids(1, 1, "a") == ["count-rule"]
    assert _count_ids(1, 1, "a", "b") == []


def test_count_ge_2() -> None:
    assert _count_ids(2, None, "a") == []
    assert _count_ids(2, None, "a", "b") == ["count-rule"]
    assert _count_ids(2, None, "a", "b", "c") == ["count-rule"]


def test_count_counts_conditions_not_facts() -> None:
    assert _count_ids(2, None, "a", "a") == []


SCORE_1 = "pneumonia-crb65-score-1"
SCORE_2 = "pneumonia-crb65-score-2-plus"


def _crb65_eval(
    age: int | None,
    *bp: str,
    rr: int | str | None = None,
    confusion: str | None = None,
    pneumonia: bool = True,
):
    facts = [_fact("pneumonia")] if pneumonia else []
    facts += [_fact("blood_pressure", value=value) for value in bp]
    if rr is not None:
        facts.append(_fact("respiratory_rate", value=rr))
    if confusion is not None:
        facts.append(_fact("confusion", assertion_status=confusion))
    return evaluate(RULESET, facts, patient_age=age)


def _scores(hits) -> list[str]:
    return [rule_id for rule_id in _ids(hits) if rule_id.startswith("pneumonia-crb65-")]


def test_crb65_all_zero_components() -> None:
    hits, derived = _crb65_eval(45)
    assert _ids(hits) == ["pneumonia-antibiotics-info"]
    assert derived == []


def test_crb65_score_1_age() -> None:
    hits, derived = _crb65_eval(75)
    assert [fact.canonical_entity for fact in derived] == ["crb65_age_65"]
    assert _ids(hits) == ["crb65-age-65", SCORE_1, "pneumonia-antibiotics-info"]
    assert hits[1].severity == "warning"
    assert "ehr:patient_age" in [fact.evidence_quote for fact in hits[0].supporting_facts]
    assert "derived:crb65-age-65" in [fact.evidence_quote for fact in hits[1].supporting_facts]


def test_crb65_age_65_boundary() -> None:
    hits, _ = _crb65_eval(65)
    assert _ids(hits) == ["crb65-age-65", SCORE_1, "pneumonia-antibiotics-info"]


def test_crb65_age_64_no_age_component() -> None:
    hits, derived = _crb65_eval(64)
    assert _ids(hits) == ["pneumonia-antibiotics-info"]
    assert derived == []


def _assert_no_crb65(age: int | None, *bp: str, **components) -> None:
    hits, derived = _crb65_eval(age, *bp, **components)
    assert _ids(hits) == ["pneumonia-antibiotics-info"]
    assert derived == []


def test_crb65_child_excluded_pneumonia_rr() -> None:
    _assert_no_crb65(10, rr=32)


def test_crb65_child_excluded_pneumonia_hypotension() -> None:
    _assert_no_crb65(10, "85/50")


def test_crb65_child_with_all_components() -> None:
    _assert_no_crb65(10, "85/50", rr=35, confusion="present")


def test_crb65_age_none_excluded() -> None:
    _assert_no_crb65(None, rr=32)


def test_crb65_age_none_with_bp_excluded() -> None:
    _assert_no_crb65(None, "85/50")


def test_crb65_age_17_excluded() -> None:
    _assert_no_crb65(17, rr=32)


def test_crb65_age_18_boundary() -> None:
    hits, _ = _crb65_eval(18, rr=32)
    assert _ids(hits) == ["crb65-rr-high", SCORE_1, "pneumonia-antibiotics-info"]


@pytest.mark.parametrize(("rr", "scored"), [(29, False), (30, True), (32, True), ("32", True)])
def test_crb65_score_1_rr(rr: int | str, scored: bool) -> None:
    hits, _ = _crb65_eval(45, rr=rr)
    assert _scores(hits) == ([SCORE_1] if scored else [])


@pytest.mark.parametrize(("status", "scored"), [("present", True), ("absent", False)])
def test_crb65_score_1_confusion(status: str, scored: bool) -> None:
    hits, _ = _crb65_eval(45, confusion=status)
    assert _scores(hits) == ([SCORE_1] if scored else [])


def test_crb65_score_1_hypotension() -> None:
    hits, _ = _crb65_eval(45, "85/50")
    assert _scores(hits) == [SCORE_1]


def test_crb65_two_bp_readings_are_one_component() -> None:
    hits, _ = _crb65_eval(45, "85/50", "80/55")
    assert _scores(hits) == [SCORE_1]


def test_crb65_score_2_age_hypotension() -> None:
    hits, _ = _crb65_eval(75, "85/50")
    assert _ids(hits)[0] == SCORE_2
    assert hits[0].severity == "critical"
    assert _scores(hits) == [SCORE_2]


def test_crb65_score_2_rr_confusion() -> None:
    hits, _ = _crb65_eval(45, rr=35, confusion="present")
    assert _scores(hits) == [SCORE_2]


def test_crb65_score_4_components() -> None:
    hits, _ = _crb65_eval(75, "85/50", rr=35, confusion="present")
    assert _ids(hits) == [
        SCORE_2,
        "crb65-confusion",
        "crb65-rr-high",
        "crb65-hypotension",
        "crb65-age-65",
        "pneumonia-antibiotics-info",
    ]
    assert hits[0].severity == "critical"
    assert hits[-1].severity == "info"


def test_crb65_diastolic_boundary() -> None:
    hits, derived = _crb65_eval(75, "100/60")
    assert "crb65_hypotension" in [fact.canonical_entity for fact in derived]
    assert _scores(hits) == [SCORE_2]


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
    hits, _ = _crb65_eval(75, bp)
    assert ("crb65-hypotension" in _ids(hits)) is hypotension
    assert _scores(hits) == [SCORE_2 if hypotension else SCORE_1]


def test_no_pneumonia_no_crb65_derived() -> None:
    hits, derived = _crb65_eval(75, "85/50", rr=35, confusion="present", pneumonia=False)
    assert hits == []
    assert derived == []


def test_no_pneumonia_age_75_no_noise() -> None:
    hits, derived = evaluate(RULESET, [], patient_age=75)
    assert hits == []
    assert derived == []


def test_crb65_derived_facts_in_result() -> None:
    _, derived = _crb65_eval(75, "85/50")
    assert {fact.canonical_entity for fact in derived} == {"crb65_age_65", "crb65_hypotension"}
    _, derived = _crb65_eval(45, "120/80")
    assert derived == []


def test_patient_age_none_graceful() -> None:
    hits, derived = _crb65_eval(None)
    assert _ids(hits) == ["pneumonia-antibiotics-info"]
    assert derived == []


def test_patient_age_not_in_derived_facts() -> None:
    _, derived = evaluate(
        RULESET,
        [_fact("body_temperature", value=38.5)],
        patient_age=75,
        patient_sex="male",
    )
    assert [fact.canonical_entity for fact in derived] == ["fever_present"]


@pytest.mark.parametrize(("age", "old"), [(45, False), (10, False), (None, False), (75, True)])
def test_text_age_fact_does_not_override_context(age: int | None, old: bool) -> None:
    """Факт «пациент 70 лет» из текста не участвует в правилах: возраст — только из запроса."""
    facts = [_fact("pneumonia"), _fact("patient_age", value=70)]
    hits, _ = evaluate(RULESET, facts, patient_age=age)
    assert ("crb65-age-65" in _ids(hits)) is old


def test_hit_carries_rule_sources() -> None:
    hits, _ = evaluate(RULESET, [_fact("body_temperature", value=38.5), _fact("cough")])
    expected = {rule.id: rule.sources for rule in RULESET.rules}
    assert hits
    assert all(hit.sources == expected[hit.rule_id] and hit.sources for hit in hits)


def test_priority_order() -> None:
    hits, _ = evaluate(
        RULESET,
        [
            _fact("aspirin"),
            _fact("paracetamol"),
            _fact("liver_failure"),
            _fact("oxygen_saturation", value=90),
        ],
        patient_age=10,
    )
    ids = _ids(hits)
    assert ids.index("paracetamol-liver-critical") < ids.index("hypoxia-hospitalization")
    assert ids.index("hypoxia-hospitalization") < ids.index("aspirin-reye-info")
    priorities = [
        next(rule.priority for rule in RULESET.rules if rule.id == hit.rule_id) for hit in hits
    ]
    assert priorities == sorted(priorities)
