"""JSON DSL экспертных правил: схема, загрузка и валидация ruleset."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator


class RuleCondition(BaseModel):
    fact: str
    op: Literal[
        "==",
        "!=",
        ">=",
        ">",
        "<=",
        "<",
        "in",
        # АД: факт — строка "120/80". Порог — число; у bp_ge — строка "180/120".
        "bp_systolic_ge",
        "bp_systolic_lt",
        "bp_diastolic_ge",
        "bp_diastolic_lt",
        "bp_diastolic_le",
        # bp_ge = оба >= target; для криза не используется (криз — «или»),
        # оставлен для других правил.
        "bp_ge",
    ] = "=="
    value: str | float | int | bool | list[str | float | int] | None = None
    assertion_status: Literal["present", "absent", "possible", "conditional"] | None = None
    # assertion_status=None → любой статус
    # value=None при op="==" → проверять только существование факта с этим entity и assertion_status


class RuleCount(BaseModel):
    """Сколько условий из списка должно выполниться: min ≤ n ≤ max."""

    min: int = Field(ge=0)
    max: int | None = None  # None — без верхней границы
    conditions: list[RuleCondition]

    @model_validator(mode="after")
    def _max_not_below_min(self) -> RuleCount:
        if self.max is not None and self.max < self.min:
            raise ValueError(f"count.max ({self.max}) меньше count.min ({self.min})")
        return self


class RuleNotExists(BaseModel):
    """Факт, которого не должно быть: при любом совпадении правило не срабатывает."""

    fact: str
    assertion_status: Literal["present", "absent", "possible", "conditional"] | None = None
    # True — «существует» только факт с числом: «лихорадит несколько дней» не закрывает
    # вопрос о длительности.
    numeric_value: bool = False


class RuleWhen(BaseModel):
    all: list[RuleCondition] = Field(default_factory=list)
    any: list[RuleCondition] = Field(default_factory=list)
    count: RuleCount | None = None
    not_exists: list[RuleNotExists] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def _not_exists_is_a_guard(self) -> RuleWhen:
        if "not_exists" in self.model_fields_set and not self.not_exists:
            raise ValueError("not_exists задан, но пуст")
        # Одного отрицания мало: такое правило не имело бы matched facts и молча не работало бы.
        if self.not_exists and not (self.all or self.any or self.count):
            raise ValueError("not_exists требует хотя бы одного условия all, any или count")
        return self


class RuleEmit(BaseModel):
    entity: str
    value: str | float | bool | None = None
    unit: str | None = None


class Rule(BaseModel):
    id: str
    version: str = "1.0.0"
    severity: Literal["info", "warning", "critical"]
    priority: int = 100
    when: RuleWhen
    emit: RuleEmit | None = None  # если задан — derived rule
    explanation: str
    sources: list[str] = Field(default_factory=list)


class Ruleset(BaseModel):
    ruleset_version: str
    created_at: str | None = None
    description: str | None = None
    rules: list[Rule]


def _format_validation_error(exc: ValidationError, raw: dict[str, Any] | None) -> str:
    parts: list[str] = []
    rules = (raw or {}).get("rules") if isinstance(raw, dict) else None
    for err in exc.errors():
        loc = err.get("loc") or ()
        field = ".".join(str(item) for item in loc)
        rule_hint = ""
        if (
            len(loc) >= 2
            and loc[0] == "rules"
            and isinstance(loc[1], int)
            and isinstance(rules, list)
        ):
            idx = loc[1]
            if 0 <= idx < len(rules) and isinstance(rules[idx], dict):
                rule_id = rules[idx].get("id") or f"#{idx}"
                rule_hint = f"правило {rule_id}: "
        parts.append(f"{rule_hint}поле {field}: {err.get('msg')}")
    return "; ".join(parts) or str(exc)


def load_ruleset(path: str) -> Ruleset:
    """Читает JSON, валидирует схемой и проверяет уникальность rule.id."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"не удалось прочитать ruleset {path}: {exc}") from exc

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ruleset {path} содержит невалидный JSON: {exc}") from exc

    if not isinstance(raw, dict):
        # RuntimeError: контракт load_ruleset; тесты ждут RuntimeError, не TypeError.
        raise RuntimeError(  # noqa: TRY004
            f"ruleset {path}: ожидался JSON-объект, получено {type(raw).__name__}"
        )

    try:
        ruleset = Ruleset.model_validate(raw)
    except ValidationError as exc:
        raise RuntimeError(
            f"ruleset {path} не прошёл валидацию: {_format_validation_error(exc, raw)}"
        ) from exc

    seen: set[str] = set()
    duplicates: list[str] = []
    for rule in ruleset.rules:
        if not isinstance(rule.priority, int):
            # RuntimeError: контракт load_ruleset; тесты ждут RuntimeError, не TypeError.
            raise RuntimeError(f"правило {rule.id}: priority должен быть int")  # noqa: TRY004
        if rule.id in seen:
            duplicates.append(rule.id)
        seen.add(rule.id)
    if duplicates:
        uniq = ", ".join(sorted(set(duplicates)))
        raise RuntimeError(f"ruleset {path}: неуникальные rule.id: {uniq}")

    if not ruleset.rules:
        raise RuntimeError(f"ruleset {path}: список rules пуст")
    return ruleset
