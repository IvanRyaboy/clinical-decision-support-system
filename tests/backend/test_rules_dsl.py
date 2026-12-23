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
    assert ruleset.ruleset_version == "0.8.0"
    assert len(ruleset.rules) == 9
    assert len({rule.id for rule in ruleset.rules}) == 9


def test_broken_file_raises_runtime_error(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="невалидный JSON"):
        load_ruleset(str(path))
