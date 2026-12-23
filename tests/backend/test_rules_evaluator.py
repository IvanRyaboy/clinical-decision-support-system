"""Evaluator правил: derived facts и action hits без LLM."""

from __future__ import annotations

from pathlib import Path

from services.rules.app.dsl import load_ruleset
from services.rules.app.evaluator import evaluate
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
