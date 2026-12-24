"""Однопроходный evaluator: derived rules → action rules, без Rete/forward chaining."""

from __future__ import annotations

from shared.schemas import ClinicalFact, RuleHit

from .dsl import Rule, RuleCondition, RuleNotExists, Ruleset

# Extraction канонизирует препараты и диагнозы в свои имена (paracetamol, pneumonia),
# а DSL-условия пишут fact="medication"|"diagnosis" и value=<canonical>.
_ROLE_FACTS = frozenset({"medication", "diagnosis"})
# Контекст пациента берётся только из параметров запроса. Одноимённые факты из текста
# отбрасываются: иначе «пациент 70 лет» перебил бы возраст из FHIR в условиях правил.
_CONTEXT_ENTITIES = frozenset({"patient_age", "patient_age_months", "patient_sex"})


def _fact_entity(fact: ClinicalFact) -> str:
    return str(fact.canonical_entity or fact.entity or "")


def _values_equal(left: object, right: object) -> bool:
    if left == right:
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    try:
        return float(left) == float(right)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(left) == str(right)


def _role_matches(cond: RuleCondition, fact: ClinicalFact) -> bool:
    """Сопоставить условие medication/diagnosis с canonical_entity факта."""
    entity = _fact_entity(fact)
    value = fact.value
    if cond.op == "==" and cond.value is None:
        return entity == cond.fact or value == cond.fact
    target = cond.value
    if cond.op == "==":
        return entity == target or _values_equal(value, target)
    if cond.op == "!=":
        if entity == cond.fact:
            return not _values_equal(value, target)
        return entity != target
    if cond.op == "in" and isinstance(target, list):
        return entity in target or value in target
    return False


def _parse_bp(value: object) -> tuple[float, float] | None:
    """Парсит '120/80' или '120 / 80' → (120.0, 80.0). Возвращает None если не парсится."""
    if isinstance(value, (tuple, list)) and len(value) == 2:
        try:
            return float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
    if isinstance(value, str):
        parts = value.replace(" ", "").split("/")
        if len(parts) != 2:
            return None
        try:
            return float(parts[0]), float(parts[1])
        except ValueError:
            return None
    return None


def _bp_matches(cond: RuleCondition, fact: ClinicalFact) -> bool:
    parsed = _parse_bp(fact.value)
    if parsed is None:
        return False
    systolic, diastolic = parsed
    if cond.op == "bp_ge":
        target = _parse_bp(cond.value)
        return target is not None and systolic >= target[0] and diastolic >= target[1]
    try:
        threshold = float(cond.value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if cond.op == "bp_systolic_ge":
        return systolic >= threshold
    if cond.op == "bp_systolic_lt":
        return systolic < threshold
    if cond.op == "bp_diastolic_ge":
        return diastolic >= threshold
    if cond.op == "bp_diastolic_lt":
        return diastolic < threshold
    if cond.op == "bp_diastolic_le":
        return diastolic <= threshold
    return False


def _direct_value_matches(cond: RuleCondition, fact: ClinicalFact) -> bool:
    # BP-операторы обрабатываются первыми: строка "120/80" не должна попасть в float().
    if cond.op.startswith("bp_"):
        return _bp_matches(cond, fact)
    if cond.op == "==" and cond.value is None:
        return True
    if cond.op == "==" and _values_equal(fact.value, cond.value):
        return True
    if cond.op == "!=" and not _values_equal(fact.value, cond.value):
        return True
    if cond.op == "in" and isinstance(cond.value, list) and fact.value in cond.value:
        return True
    if cond.op in {">=", ">", "<=", "<"}:
        try:
            fact_value = float(fact.value)  # type: ignore[arg-type]
            cond_value = float(cond.value) if cond.value is not None else 0.0
        except (TypeError, ValueError):
            return False
        if cond.op == ">=" and fact_value >= cond_value:
            return True
        if cond.op == ">" and fact_value > cond_value:
            return True
        if cond.op == "<=" and fact_value <= cond_value:
            return True
        if cond.op == "<" and fact_value < cond_value:
            return True
    return False


def _match_condition(cond: RuleCondition, facts: list[ClinicalFact]) -> ClinicalFact | None:
    """Возвращает первый подходящий факт или None."""
    for fact in facts:
        if fact.duplicate_of:
            continue
        entity = _fact_entity(fact)
        if cond.assertion_status is not None and fact.assertion_status != cond.assertion_status:
            continue
        if entity == cond.fact:
            if _direct_value_matches(cond, fact):
                return fact
            continue
        if cond.fact in _ROLE_FACTS and _role_matches(cond, fact):
            return fact
    return None


def _is_number(value: object) -> bool:
    try:
        float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True


def _exists(guard: RuleNotExists, facts: list[ClinicalFact]) -> bool:
    return any(
        not fact.duplicate_of
        and _fact_entity(fact) == guard.fact
        and guard.assertion_status in (None, fact.assertion_status)
        and (not guard.numeric_value or _is_number(fact.value))
        for fact in facts
    )


def _match_when(rule: Rule, facts: list[ClinicalFact]) -> list[ClinicalFact]:
    """Возвращает список matched facts или [] если не сработало."""
    matched: list[ClinicalFact] = []
    if rule.when.all:
        for cond in rule.when.all:
            found = _match_condition(cond, facts)
            if not found:
                return []
            matched.append(found)
    if rule.when.any:
        any_matched = [found for cond in rule.when.any if (found := _match_condition(cond, facts))]
        if not any_matched:
            return []
        matched.extend(any_matched)
    if rule.when.count is not None:
        count = rule.when.count
        count_matched = [
            found for cond in count.conditions if (found := _match_condition(cond, facts))
        ]
        # Считаются выполненные условия, а не подходящие факты: два измерения АД — один балл.
        total = len(count_matched)
        if total < count.min or (count.max is not None and total > count.max):
            return []
        matched.extend(count_matched)
    if any(_exists(guard, facts) for guard in rule.when.not_exists):
        return []
    # Один факт проходит несколько условий: в hit он нужен один раз. Порядок первых
    # вхождений сохраняется — от него зависит matched[0] в _render_explanation.
    seen = set()
    deduped = []
    for f in matched:
        key = (f.entity, f.canonical_entity, f.value, f.unit, f.assertion_status, f.evidence_quote)
        if key not in seen:
            seen.add(key)
            deduped.append(f)
    return deduped


def _render_explanation(template: str, matched: list[ClinicalFact]) -> str:
    if not matched:
        return template
    first = matched[0]
    value = "" if first.value is None else str(first.value)
    entity = first.entity or ""
    return template.replace("{value}", value).replace("{entity}", entity)


def _trace(matched: list[ClinicalFact]) -> dict:
    return {
        "matched_facts": [
            {
                "entity": fact.canonical_entity or fact.entity,
                "value": fact.value,
                "unit": fact.unit,
                "assertion_status": fact.assertion_status,
            }
            for fact in matched
        ]
    }


def _hit(rule: Rule, matched: list[ClinicalFact]) -> RuleHit:
    return RuleHit(
        rule_id=rule.id,
        rule_version=rule.version,
        severity=rule.severity,
        explanation=_render_explanation(rule.explanation, matched),
        supporting_facts=matched,
        trace=_trace(matched),
        sources=list(rule.sources),
    )


def _context_fact(name: str, value: str | float, unit: str | None = None) -> ClinicalFact:
    return ClinicalFact(
        entity=name,
        canonical_entity=name,
        value=value,
        unit=unit,
        assertion_status="present",
        confidence=1.0,
        evidence_quote=f"ehr:{name}",
    )


def evaluate(
    ruleset: Ruleset,
    initial_facts: list[ClinicalFact],
    patient_age: int | None = None,
    patient_sex: str | None = None,
    patient_age_months: float | None = None,
) -> tuple[list[RuleHit], list[ClinicalFact]]:
    """Один проход: все derived (по priority), затем все action (по working facts).

    Derived-правила тоже попадают в hits: врачу нужен след fever-derived, не только
    fever_present. Hits в ответе отсортированы по priority.

    patient_age / patient_age_months / patient_sex добавляются в working как pseudo-facts
    до derived-правил;
    в derived_facts они не попадают, но видны в supporting_facts сработавших правил.
    """
    working = [fact for fact in initial_facts if _fact_entity(fact) not in _CONTEXT_ENTITIES]
    if patient_age is not None:
        working.append(_context_fact("patient_age", float(patient_age), "years"))
    if patient_age_months is not None:
        working.append(_context_fact("patient_age_months", float(patient_age_months), "months"))
    if patient_sex is not None:
        working.append(_context_fact("patient_sex", patient_sex))
    derived: list[ClinicalFact] = []
    ranked_hits: list[tuple[int, RuleHit]] = []
    rules_sorted = sorted(ruleset.rules, key=lambda rule: rule.priority)

    for rule in [item for item in rules_sorted if item.emit is not None]:
        matched = _match_when(rule, working)
        if not matched or rule.emit is None:
            continue
        derived_fact = ClinicalFact(
            entity=rule.emit.entity,
            canonical_entity=rule.emit.entity,
            value=rule.emit.value,
            unit=rule.emit.unit,
            assertion_status="present",
            confidence=1.0,
            evidence_quote=f"derived:{rule.id}",
            source_span=None,
            code=None,
            code_system=None,
        )
        # Два правила могут вывести одно и то же (fever_present: по температуре и по
        # симптому): факт добавляется один раз, а в hits видны оба основания.
        known = any(
            _fact_entity(fact) == derived_fact.canonical_entity
            and fact.value == derived_fact.value
            and fact.unit == derived_fact.unit
            and fact.assertion_status == "present"
            for fact in working
        )
        if not known:
            working.append(derived_fact)
            derived.append(derived_fact)
        ranked_hits.append((rule.priority, _hit(rule, matched)))

    for rule in [item for item in rules_sorted if item.emit is None]:
        matched = _match_when(rule, working)
        if matched:
            ranked_hits.append((rule.priority, _hit(rule, matched)))

    ranked_hits.sort(key=lambda item: item[0])
    return [hit for _, hit in ranked_hits], derived
