"""Валидация JSON DSL правил без LLM и без сети."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.rules.app.dsl import Rule, RuleCondition, load_ruleset

RULESET_PATH = Path(__file__).resolve().parents[2] / "data" / "rules" / "rules_v1.json"


def test_rule_requires_mandatory_fields() -> None:
    with pytest.raises(ValidationError):
        Rule.model_validate({"version": "1.0.0"})


def test_invalid_op_is_validation_error() -> None:
    with pytest.raises(ValidationError):
        RuleCondition.model_validate({"fact": "body_temperature", "op": "~="})


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("bp_systolic_ge", 180),
        ("bp_systolic_lt", 180),
        ("bp_diastolic_ge", 120),
        ("bp_diastolic_lt", 120),
        ("bp_diastolic_le", 60),
        ("bp_ge", "180/120"),
    ],
)
def test_bp_ops_are_accepted(op: str, value: int | str) -> None:
    condition = RuleCondition.model_validate(
        {"fact": "blood_pressure", "op": op, "value": value}
    )
    assert condition.op == op
    assert condition.value == value


def test_unknown_bp_op_is_validation_error() -> None:
    with pytest.raises(ValidationError):
        RuleCondition.model_validate({"fact": "blood_pressure", "op": "bp_le", "value": "90/60"})


def _count_rule(count: dict, **when: list) -> dict:
    return {
        "id": "count-rule",
        "severity": "info",
        "when": {**when, "count": {"conditions": [{"fact": "cough"}, {"fact": "fever"}], **count}},
        "explanation": "x",
    }


def test_count_field_valid() -> None:
    rule = Rule.model_validate(_count_rule({"min": 1, "max": 1}))
    assert rule.when.count is not None
    assert (rule.when.count.min, rule.when.count.max) == (1, 1)
    assert len(rule.when.count.conditions) == 2


@pytest.mark.parametrize("count", [{"min": 2, "max": 1}, {"min": -1}])
def test_count_max_lt_min_invalid(count: dict) -> None:
    with pytest.raises(ValidationError):
        Rule.model_validate(_count_rule(count))


def test_count_without_max() -> None:
    rule = Rule.model_validate(_count_rule({"min": 2}))
    assert rule.when.count is not None and rule.when.count.max is None


def test_count_combined_with_all() -> None:
    rule = Rule.model_validate(_count_rule({"min": 1}, all=[{"fact": "pneumonia"}]))
    assert [condition.fact for condition in rule.when.all] == ["pneumonia"]
    assert rule.when.count is not None


def _guarded_rule(**when: list) -> dict:
    return {"id": "guarded", "severity": "info", "when": when, "explanation": "x"}


def test_not_exists_field_valid() -> None:
    rule = Rule.model_validate(
        _guarded_rule(all=[{"fact": "cough"}], not_exists=[{"fact": "fever_duration_days"}])
    )
    assert [guard.fact for guard in rule.when.not_exists] == ["fever_duration_days"]
    assert rule.when.not_exists[0].assertion_status is None
    assert rule.when.not_exists[0].numeric_value is False


def test_not_exists_with_assertion_status() -> None:
    guard = {"fact": "fever_duration_days", "assertion_status": "present"}
    rule = Rule.model_validate(_guarded_rule(all=[{"fact": "cough"}], not_exists=[guard]))
    assert rule.when.not_exists[0].assertion_status == "present"


@pytest.mark.parametrize(
    "when",
    [
        {"all": [{"fact": "cough"}], "not_exists": []},
        {"all": [{"fact": "cough"}], "not_exists": [{"fact": "a"}] * 4},
        {"not_exists": [{"fact": "a"}]},
    ],
    ids=["empty", "too-many", "without-positive-condition"],
)
def test_not_exists_invalid(when: dict) -> None:
    with pytest.raises(ValidationError):
        Rule.model_validate(_guarded_rule(**when))


def test_duplicate_rule_ids_raise_runtime_error(tmp_path: Path) -> None:
    payload = {
        "ruleset_version": "0.0.1",
        "rules": [
            {
                "id": "dup",
                "severity": "info",
                "when": {"all": [{"fact": "cough"}]},
                "explanation": "a",
            },
            {
                "id": "dup",
                "severity": "warning",
                "when": {"all": [{"fact": "cough"}]},
                "explanation": "b",
            },
        ],
    }
    path = tmp_path / "dup.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RuntimeError, match="неуникальные rule.id"):
        load_ruleset(str(path))


def test_load_real_ruleset() -> None:
    ruleset = load_ruleset(str(RULESET_PATH))
    assert ruleset.ruleset_version == "0.9.8"
    assert len(ruleset.rules) == 23
    assert len({rule.id for rule in ruleset.rules}) == 23
    priorities = {rule.id: rule.priority for rule in ruleset.rules}
    assert priorities["hypertensive-crisis"] == 0
    assert priorities["hypertensive-urgency"] == 15


def test_broken_file_raises_runtime_error(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="невалидный JSON"):
        load_ruleset(str(path))
