"""Детерминированная канонизация имён сущностей поверх LLM и пометка дублей.

Это лёгкий alias-словарь, а не terminology grounding (SNOMED/LOINC/RxNorm — отдельная фаза).
"""

import re
import unicodedata
from uuid import uuid4

import structlog

from shared.schemas import ClinicalFact

log = structlog.get_logger()

# Ключи — уже нормализованные (см. _normalize): нижний регистр, «е» вместо «ё», без пунктуации.
CANONICAL_MAP: dict[str, str] = {
    # Симптомы
    "кашель": "cough",
    "лихорадка": "fever",
    "повышенная температура": "fever",
    "лихорадит": "fever",
    "температурит": "fever",
    "febrile": "fever",
    "fever_symptom": "fever",
    "головная боль": "headache",
    "одышка": "dyspnea",
    "боль в груди": "chest_pain",
    "тошнота": "nausea",
    "рвота": "vomiting",
    "спутанность": "confusion",
    "спутанность сознания": "confusion",
    "нарушение сознания": "confusion",
    "дезориентация": "confusion",
    "оглушение": "confusion",
    "сопор": "confusion",
    "confusion": "confusion",
    "altered mental status": "confusion",
    # Витальные. «Температура» — измеряемый показатель, а не симптом «лихорадка».
    "ад": "blood_pressure",
    "артериальное давление": "blood_pressure",
    "давление": "blood_pressure",
    "чсс": "heart_rate",
    "пульс": "heart_rate",
    "частота сердечных сокращений": "heart_rate",
    "температура": "body_temperature",
    "температура тела": "body_temperature",
    "spo2": "oxygen_saturation",
    "сатурация": "oxygen_saturation",
    "чдд": "respiratory_rate",
    "чд": "respiratory_rate",
    "частота дыхания": "respiratory_rate",
    "частота дыхательных движений": "respiratory_rate",
    "rr": "respiratory_rate",
    "respiratory rate": "respiratory_rate",
    # Лабораторные
    "гемоглобин": "hemoglobin",
    "hgb": "hemoglobin",
    "креатинин": "creatinine",
    "соэ": "esr",
    "лейкоциты": "wbc",
    "wbc": "wbc",
    # Препараты (МНН)
    "парацетамол": "paracetamol",
    "ибупрофен": "ibuprofen",
    "аспирин": "aspirin",
    "ацетилсалициловая кислота": "aspirin",
    # Класс «антибиотик»: грубая эвристика, ATC-маппинг — фаза 10.
    "антибиотик": "antibiotic",
    "антибиотики": "antibiotic",
    "амоксициллин": "antibiotic",
    "азитромицин": "antibiotic",
    "цефтриаксон": "antibiotic",
    # Диагнозы
    "орви": "uri",
    "острая респираторная вирусная инфекция": "uri",
    "пневмония": "pneumonia",
    "гипертоническая болезнь": "hypertension",
    "гипертония": "hypertension",
    "печеночная недостаточность": "liver_failure",
    "цирроз": "liver_failure",
    "liver failure": "liver_failure",
    "жкт кровотечение": "gi_bleeding",
    "жк кровотечение": "gi_bleeding",
    "желудочно-кишечное кровотечение": "gi_bleeding",
    "желудочно кишечное кровотечение": "gi_bleeding",
    "gi bleeding": "gi_bleeding",
    "язвенная болезнь": "gi_bleeding",
    # Длительность лихорадки.
    "длительность лихорадки": "fever_duration_days",
    "длительность температуры": "fever_duration_days",
    "fever duration": "fever_duration_days",
    "fever_duration": "fever_duration_days",
    # Длительность кашля. «кашель» остаётся симптомом cough; «кашляет» — глагол длительности.
    "длительность кашля": "cough_duration_days",
    "кашляет": "cough_duration_days",
    "cough duration": "cough_duration_days",
    "cough_duration": "cough_duration_days",
    # Демография. Страховка на случай, если модель назовёт entity не «patient_age»:
    # без числового value такой факт на возраст не влияет. «ребёнок» нормализуется в «ребенок».
    "возраст": "patient_age",
    "возраст пациента": "patient_age",
    "пациент": "patient_age",
    "лет": "patient_age",
    "год": "patient_age",
    "года": "patient_age",
    "мальчик": "patient_age",
    "девочка": "patient_age",
    "ребенок": "patient_age",
    "мужчина": "patient_age",
    "женщина": "patient_age",
    "age": "patient_age",
}

_CANONICAL_NAMES = frozenset(CANONICAL_MAP.values())
_PUNCTUATION = re.compile(r"[^\w\s/-]")  # «_» входит в \w


def _normalize(raw: str) -> str:
    # NFKC: склеивает разложенную «ё» и превращает «SpO₂» в «SpO2».
    text = unicodedata.normalize("NFKC", raw).lower().replace("ё", "е")
    return " ".join(_PUNCTUATION.sub(" ", text).split())


def canonicalize(raw: str) -> str:
    """Каноническое имя; неизвестное возвращается нормализованным и логируется."""
    name = _normalize(raw) or raw.strip().lower()
    if name in CANONICAL_MAP:
        return CANONICAL_MAP[name]
    if name not in _CANONICAL_NAMES:  # модель могла сразу вернуть каноническое имя
        log.info("unknown_entity", entity=name)
    return name


def deduplicate(facts: list[ClinicalFact]) -> list[ClinicalFact]:
    """Помечает дубли через duplicate_of. Факты не удаляются, порядок сохраняется.

    Дубль — совпадение canonical_entity, source_span и assertion_status. Основным остаётся
    факт с максимальной confidence (при равенстве — тот, у которого есть value).
    """
    result = [
        fact.model_copy(update={"id": fact.id or str(uuid4()), "duplicate_of": None})
        for fact in facts
    ]
    groups: dict[tuple, list[ClinicalFact]] = {}
    for fact in result:
        if fact.canonical_entity is None or fact.source_span is None:
            continue
        key = (fact.canonical_entity, fact.source_span, fact.assertion_status)
        groups.setdefault(key, []).append(fact)

    for group in groups.values():
        kept = max(group, key=lambda f: (f.confidence, f.value is not None))
        for fact in group:
            if fact is not kept:
                fact.duplicate_of = kept.id
    return result


def _canonical_for(fact: ClinicalFact) -> str:
    """canonicalize() плюс случаи, где имени мало: глагол симптома со сроком в днях."""
    name = canonicalize(fact.entity)
    unit = str(fact.unit or "").lower()
    has_days = fact.value is not None and unit.startswith(("day", "дн", "ден", "сут"))
    if name == "fever" and has_days:
        return "fever_duration_days"
    # «кашляет» без числа дней — симптом кашля, не длительность.
    if _normalize(fact.entity) == "кашляет":
        return "cough_duration_days" if has_days else "cough"
    return name


def apply_canonicalization(facts: list[ClinicalFact]) -> list[ClinicalFact]:
    """Проставляет id и canonical_entity каждому факту и помечает дубли."""
    return deduplicate(
        [
            fact.model_copy(update={"id": str(uuid4()), "canonical_entity": _canonical_for(fact)})
            for fact in facts
        ]
    )
