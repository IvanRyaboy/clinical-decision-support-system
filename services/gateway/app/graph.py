"""LangGraph-оркестрация: load_patient ∥ extract → merge → rules → retrieve? → generate."""

import asyncio
import json
import math
import re
from datetime import date
from typing import Annotated, Any, TypedDict
from uuid import UUID

import httpx
import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from services.gateway.app.llm import LLMError, complete_chat, stream_chat
from services.gateway.app.pii import mask_for_llm
from shared.schemas import (
    ClinicalFact,
    ExtractionRequest,
    ExtractionResult,
    RetrievalRequest,
    RetrievalResult,
    RuleEvaluationRequest,
    RuleEvaluationResult,
)
from shared.settings import settings

log = structlog.get_logger()

INSUFFICIENT_DATA_SUMMARY = (
    "Недостаточно клинических данных для формирования рекомендации. Требует проверки врачом."
)

GENERATE_SYSTEM_PROMPT = (
    "Ты — помощник врача в системе поддержки врачебных решений (CDSS). "
    "Ты НЕ ставишь диагноз и НЕ назначаешь лечение самостоятельно. "
    "Сформируй краткое резюме для врача (до ~150 слов, по-русски) строго на основе "
    "переданных структурированных фактов, сработавших правил и найденных источников. "
    "Не придумывай факты и диагнозы, которых нет во входных данных. "
    "derived_facts — выводы правил (например, fever_present по порогу температуры или по "
    "упоминанию лихорадки); "
    "учитывай их как подтверждённые, если explanation правила клинически обосновывает. "
    "Учитывай assertion_status: факты со статусом absent/possible/conditional не подавай "
    "как подтверждённые. Если данных недостаточно — прямо скажи об этом. "
    "Если есть критическое правило — явно укажи необходимость срочного пересмотра врачом. "
    "Используй ТОЛЬКО переданные источники для ссылок. Если даёшь утверждение по клинической "
    "рекомендации — укажи source в квадратных скобках после утверждения, дословно как в поле "
    "source. Не ссылайся на фрагменты, не относящиеся к случаю. Если retrieved пуст — не "
    "ссылайся на источники и скажи, что рекомендации нет в базе. "
    "В конце добавь фразу «Требует проверки врачом». Не давай дозировки препаратов."
    "\n\n═══ КЛИНИЧЕСКИЕ ШКАЛЫ И ВОЗРАСТ ═══\n"
    "1. Ты НЕ вычисляешь клинические шкалы. CRB-65, CURB-65, PEWS, GCS, NEWS, qSOFA, APACHE "
    "и любые другие score-системы НЕ должны упоминаться и вычисляться тобой самостоятельно.\n"
    "2. Если шкала не упомянута в rule_hits (по rule_id или explanation) — НЕ упоминай её в "
    "summary. Не ссылайся на retrieved chunks, содержащие шкалы, если соответствующего "
    "rule_hit нет. «Не упоминать» значит не писать названия таких шкал вообще, в том числе "
    "в оговорках о том, что шкала неприменима или не рассчитывалась.\n"
    "3. Если patient.age < 18: НЕ упоминай CRB-65 и CURB-65 (они валидны только для взрослых). "
    "Не вычисляй никаких score — pediatric-specific scores тоже не твоя работа.\n"
    "4. Если patient.age == null: не упоминай шкалы, требующие возраст (CRB-65, CURB-65, PEWS). "
    "Не делай выводов о тяжести по возрасту.\n"
    "5. rule_hits — авторитетный источник клинических рекомендаций. Если правило сработало — "
    "цитируй его explanation. Если правило НЕ сработало — не выводи соответствующее "
    "предупреждение самостоятельно.\n"
    "6. В конце summary всегда добавляй «Требует проверки врачом.»\n"
    "7. Возраст в summary пиши так, как в patient_age_formatted («2 мес.», «5 лет»). "
    "НЕ пиши «0 лет»."
)

# Только при expanded_search: увидев фразу в промпте всегда, модель копирует её и без расширения.
UNKNOWN_AGE_PROMPT = (
    "\n\n═══ НЕИЗВЕСТНЫЙ ВОЗРАСТ ═══\n"
    "Если в user-message expanded_search=true:\n"
    "- Возраст пациента неизвестен, поиск источников расширен на взрослые рекомендации.\n"
    "- НЕ подавай взрослые критерии как окончательное заключение для пациента.\n"
    "- Указывай в summary: «Возраст пациента неизвестен; часть источников ориентирована на "
    "взрослых. Требуется уточнение возраста.»\n"
    "- Не выводи CRB-65/CURB-65/PEWS и другие возраст-зависимые шкалы (это правило уже есть "
    "выше)."
)

# Названия конкретных источников здесь не перечисляются: модель склонна их копировать.
ATTRIBUTION_PROMPT = (
    "\n\n═══ АТРИБУЦИЯ ПРАВИЛ К ИСТОЧНИКАМ ═══\n"
    "1. У каждого rule_hit есть поле sources — названия из retrieved, на которых основано это "
    "правило.\n"
    "2. Если rule_hit.sources не пуст — для вывода этого правила цитируй именно эти источники "
    "([source] после explanation).\n"
    "3. НЕ приписывай вывод правила источнику, которого нет в его rule_hit.sources, даже если "
    "этот источник близок по теме.\n"
    "4. Если rule_hit.sources пуст — не цитируй источник для этого правила, просто изложи "
    "explanation.\n"
    "5. Источник с общим или смежным контекстом из retrieved не используй для обоснования "
    "правила о другом состоянии."
)

RULE_RETELL_PROMPT = (
    "\n\n═══ КАК ПЕРЕСКАЗЫВАТЬ ПРАВИЛА ═══\n"
    "1. Если rule_hit сработал — перескажи его explanation как есть. Не оценивай "
    "«применимо/неприменимо» самостоятельно.\n"
    "2. Если explanation содержит порог (например «≥ 39.0 °C» или «≥ 5 дней»), а в facts нет "
    "данных для проверки этого порога (например, длительность лихорадки неизвестна) — НЕ говори "
    "«порог неприменим». Скажи: «Данных о длительности лихорадки нет; критерий ≥ 5 дней "
    "оценить невозможно» (или аналог).\n"
    "3. НЕ исключай диагноз или состояние из дифференциального ряда, если данных недостаточно "
    "для его оценки. Неизвестные данные ≠ отрицание.\n"
    "4. Если правило не сработало — не выводи соответствующее предупреждение самостоятельно."
)

# Только при age_source="text": по той же причине, что и UNKNOWN_AGE_PROMPT.
TEXT_AGE_PROMPT = (
    "\n\n═══ ВОЗРАСТ ИЗ ТЕКСТА ═══\n"
    'Если в user-message age_source="text":\n'
    "- Возраст пациента указан по данным текста и не подтверждён EHR.\n"
    "- В summary укажи: «Возраст указан по тексту: <patient_age_formatted>; требует "
    "подтверждения».\n"
    "- Возраст меньше года указывай в месяцах («2 мес.»), а не как «0».\n"
    "- Правила и подбор источников уже выполнены с этим возрастом. Шкалы сам по-прежнему не "
    "вычисляй — только по rule_hits."
)

# Демографический факт: участвует в merge возраста, но клиническими данными не является.
_AGE_ENTITY = "patient_age"
_AGE_VALUE = re.compile(r"\s*(\d+(?:[.,]\d+)?)\s*([a-zа-яё]*)", re.IGNORECASE)
_MAX_AGE = 130

# Добавляется кодом, если LLM не привела фразу дословно: предупреждение не зависит от модели.
EXPANDED_SEARCH_WARNING = (
    "Возраст пациента неизвестен; часть источников ориентирована на взрослых. "
    "Требуется уточнение возраста."
)

_RETRIEVED_TEXT_LIMIT = 600
_RETRIEVAL_TOP_K = 5
_RETRIEVAL_TIMEOUT = 15.0
# Добор источника правила: нужен лучший чанк конкретного source, поэтому выдача шире обычной.
_BACKFILL_TOP_K = 10
# Добор по фактам: темы с отдельным источником в корпусе, canonical_entity → основа его названия.
_FACT_SOURCE_STEMS = {
    "cough": "кашел",
    "dyspnea": "одышк",
    "paracetamol": "парацетамол",
    "ibuprofen": "ибупрофен",
    "aspirin": "ацетилсалицил",
}
# Фаза 7.x. Score — RRF Qdrant (ранговый), поэтому только relative-порог, без абсолютного.
_MIN_SCORE_RATIO = 0.40
_MIN_ABS_SCORE = 0.0
# Defense-in-depth поверх include_population: substring по source.
_PEDIATRIC_EXCLUDE_TERMS = ("дет", "ребён", "ребен")
_ADULT_EXCLUDE_TERMS = ("взросл",)
_ADULT_AGE = 18
# Неизвестный возраст: мало чанков или низкий top_score — повторный поиск с adult.
_MIN_CHUNKS_UNKNOWN_AGE = 2
_UNKNOWN_AGE_FALLBACK_POPULATION = ("both", "adult")
# Чанки с этими шкалами в тексте не отдаются детям и пациентам с неизвестным возрастом.
_ADULT_SCORE_TEXT_TERMS = ("CRB-65", "CRB65", "CURB-65", "CURB65", "PEWS")
# Post-generation guard: новые шкалы добавлять сюда.
SCORE_KEYWORDS = ("crb-65", "crb65", "curb-65", "curb65", "pews", "gcs", "news2", "qsofa")
# LLM может написать «CRB–65» или «CRB 65» — сводим к «crb-65» перед поиском keywords.
_CRB_SPELLING = re.compile(r"(c(?:u)?rb)[\s\u2010-\u2015\u2212]+65")


# При добавлении нового параллельного узла: если он пишет в существующий ключ state
# (events, facts, …) — проверь, что для этого ключа есть reducer; иначе LangGraph упадёт на join.
def _merge_events(current: list[str] | None, update: list[str] | None) -> list[str]:
    """Склеивает events параллельных узлов; последовательный снимок заменяет целиком.

    Узлы возвращают полный список previous+step. Без reducer LangGraph отвергает
    одновременную запись load_patient и extract в один ключ.
    """
    left = list(current or [])
    right = list(update or [])
    if not left:
        return right
    if right[: len(left)] == left:
        return right
    merged = list(left)
    seen = set(left)
    for item in right:
        if item not in seen:
            merged.append(item)
            seen.add(item)
    return merged


class GraphContext(TypedDict, total=False):
    """Данные одного запроса, которые не должны оседать в checkpointer (в отличие от state)."""

    # Заголовок Authorization врача: его ждёт ehr_connector.
    authorization: str | None


class RecommendationState(TypedDict):
    patient_id: str
    input_text: str  # оригинал: виден врачу, в облачную LLM не уходит
    masked_text: str | None  # то, что получил extraction
    pii_stats: dict | None
    facts: list[dict]
    rule_hits: list[dict]
    derived_facts: list[dict]
    ruleset_version: str | None
    retrieved: list[dict]
    summary: str
    requires_review: bool
    events: Annotated[list[str], _merge_events]
    usage: dict | None
    actor_id: str
    actor_email: str
    # Ключ одного прогона графа: совпадает с thread_id и Recommendation.request_id.
    request_id: str
    # После node_merge_patient_context — итоговый возраст (FHIR, иначе из текста).
    patient_age: int | None
    patient_sex: str | None
    age_conflict: bool
    age_source: str  # "fhir" | "text" | "none"
    # Возраст в месяцах — только для правил о младенцах; источник тот же, что у patient_age.
    fhir_age_months: int | None
    patient_age_months: float | None
    guard_triggered: bool
    # Возраст неизвестен и в retrieved попали взрослые чанки.
    expanded_search: bool
    population_notes: list[str]
    # Заполняет node_generate: он есть на всех путях графа.
    rules_with_missing_sources: list[str]


def initial_state(
    patient_id: str | UUID,
    text: str,
    *,
    actor_id: str = "anonymous",
    actor_email: str = "",
    request_id: str = "",
) -> RecommendationState:
    return {
        "patient_id": str(patient_id),
        "input_text": text,
        "request_id": request_id,
        "masked_text": None,
        "pii_stats": None,
        "facts": [],
        "rule_hits": [],
        "derived_facts": [],
        "ruleset_version": None,
        "retrieved": [],
        "summary": "",
        "requires_review": False,
        "events": [],
        "usage": None,
        "actor_id": actor_id,
        "actor_email": actor_email,
        "patient_age": None,
        "patient_sex": None,
        # Каждый запрос — свой thread_id, прошлый state в checkpointer не подмешивается.
        "age_conflict": False,
        "age_source": "none",
        "fhir_age_months": None,
        "patient_age_months": None,
        "guard_triggered": False,
        "expanded_search": False,
        "population_notes": [],
        "rules_with_missing_sources": [],
    }


async def _post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        # ValueError: вызывающий код ловит (httpx.HTTPError, ValueError) → 502.
        raise ValueError(f"Unexpected response from {url}: {data!r}")  # noqa: TRY004
    return data


async def _get_json(
    url: str, timeout: float, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        # ValueError: вызывающий код ловит (httpx.HTTPError, ValueError) → 502.
        raise ValueError(f"Unexpected response from {url}: {data!r}")  # noqa: TRY004
    return data


def _age_from_birthdate(birth_date_iso: str) -> int | None:
    """Полных лет на сегодня; None для неполной, некорректной или будущей даты."""
    try:
        born = date.fromisoformat(birth_date_iso)
    except (TypeError, ValueError):
        return None
    today = date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return age if age >= 0 else None


def _age_months_from_birthdate(birth_date_iso: str) -> int | None:
    """Полных месяцев на сегодня; None там же, где и у _age_from_birthdate."""
    try:
        born = date.fromisoformat(birth_date_iso)
    except (TypeError, ValueError):
        return None
    today = date.today()
    months = (today.year - born.year) * 12 + today.month - born.month - (today.day < born.day)
    return months if months >= 0 else None


def _sex_from_gender(gender: object) -> str | None:
    """FHIR gender → patient_sex; 'other' и прочее сводится к 'unknown'."""
    if not gender:
        return None
    return str(gender) if gender in ("male", "female") else "unknown"


def _authorization_from_runtime(runtime: Runtime[GraphContext] | None) -> str | None:
    if runtime is None:
        return None
    return (runtime.context or {}).get("authorization")


def _auth_headers(runtime: Runtime[GraphContext] | None) -> dict[str, str]:
    authorization = _authorization_from_runtime(runtime)
    return {"Authorization": authorization} if authorization else {}


async def node_load_patient(
    state: RecommendationState, runtime: Runtime[GraphContext]
) -> dict[str, Any]:
    events = [*state.get("events", []), "load_patient"]
    try:
        patient = await _get_json(
            f"{settings.ehr_url}/patient/{state['patient_id']}",
            timeout=settings.ehr_timeout_seconds,
            headers=_auth_headers(runtime),
        )
    except (httpx.HTTPError, ValueError) as exc:
        # EHR — best-effort: без контекста возрастные правила просто не срабатывают.
        event = (
            "ehr_connector_timeout"
            if isinstance(exc, httpx.TimeoutException)
            else "patient_load_failed"
        )
        log.warning(event, error=repr(exc)[:300])
        return {"patient_age": None, "patient_sex": None, "events": events}
    return {
        "patient_age": _age_from_birthdate(patient.get("birthDate")),
        "fhir_age_months": _age_months_from_birthdate(patient.get("birthDate")),
        "patient_sex": _sex_from_gender(patient.get("gender")),
        "events": events,
    }


async def node_extract(
    state: RecommendationState, runtime: Runtime[GraphContext]
) -> dict[str, Any]:
    # HTTP-эндпоинты маскируют сами, до запуска графа; fallback — чтобы сырой текст не ушёл в
    # extraction при вызове графа в обход них.
    masked_text, pii_stats = state.get("masked_text"), state.get("pii_stats")
    if masked_text is None:
        masked_text, pii_stats = mask_for_llm(state["input_text"])
    request = ExtractionRequest(patient_id=state["patient_id"], text=masked_text)
    payload = await _post_json(
        f"{settings.extraction_url}/extract",
        request.model_dump(mode="json"),
        headers=_auth_headers(runtime),
    )
    result = ExtractionResult.model_validate(payload)
    return {
        "facts": [fact.model_dump(mode="json") for fact in result.facts],
        "masked_text": masked_text,
        "pii_stats": pii_stats,
        "events": [*state.get("events", []), "extract"],
    }


def _age_number_and_unit(fact: dict[str, Any]) -> tuple[float, str] | None:
    """Число и unit из факта patient_age; None — значения нет или факт не утверждается."""
    if fact.get("assertion_status") in ("absent", "conditional"):
        return None
    value = fact.get("value")
    unit = str(fact.get("unit") or "")
    if isinstance(value, str):
        match = _AGE_VALUE.match(value)
        if match is None:
            return None
        number = float(match.group(1).replace(",", "."))
        unit = unit or match.group(2)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
    else:
        return None
    return number, unit.strip().lower()


def _parse_text_age(fact: dict[str, Any]) -> int | None:
    """Полных лет из факта patient_age; None — значения нет или ему нельзя доверять."""
    parsed = _age_number_and_unit(fact)
    if parsed is None:
        return None
    number, unit = parsed
    # Модель может не перевести в годы: «18 месяцев» не должны стать 18 годами.
    if unit.startswith(("month", "мес")):
        number /= 12
    elif unit.startswith(("week", "day", "нед", "дн", "ден", "сут")):
        number = 0.0
    if not math.isfinite(number) or not 0 <= number <= _MAX_AGE:
        return None
    # Вниз, а не round(): 17,5 года — ещё ребёнок.
    return int(number)


def _merge_age(state: RecommendationState) -> dict[str, Any]:
    """Итоговый возраст: FHIR — источник истины, текст — fallback."""
    fhir_age = state.get("patient_age")
    text_age = None
    for fact in state.get("facts") or []:
        if fact.get("canonical_entity") == _AGE_ENTITY:
            text_age = _parse_text_age(fact)
            if text_age is not None:
                break

    if fhir_age is not None:
        conflict = text_age is not None and text_age != fhir_age
        if conflict:
            log.warning(
                "age_conflict",
                fhir_age=fhir_age,
                text_age=text_age,
                patient_id=state.get("patient_id"),
                resolution="fhir_wins",
            )
        return {"patient_age": fhir_age, "age_conflict": conflict, "age_source": "fhir"}
    if text_age is not None:
        return {"patient_age": text_age, "age_conflict": False, "age_source": "text"}
    return {"patient_age": None, "age_conflict": False, "age_source": "none"}


def _text_age_months(fact: dict[str, Any]) -> float | None:
    """Возраст из факта patient_age в месяцах, без округления до лет."""
    parsed = _age_number_and_unit(fact)
    if parsed is None or _parse_text_age(fact) is None:
        return None
    number, unit = parsed
    if unit.startswith(("month", "мес")):
        return number
    if unit.startswith(("week", "нед")):
        return number * 7 * 12 / 365.25
    if unit.startswith(("day", "дн", "ден", "сут")):
        return number * 12 / 365.25
    return number * 12


def _merge_age_months(state: RecommendationState, age_source: str) -> float | None:
    """Месяцы из того же источника (и того же факта), что и итоговый patient_age."""
    if age_source == "fhir":
        return state.get("fhir_age_months")
    if age_source == "text":
        for fact in state.get("facts") or []:
            if fact.get("canonical_entity") == _AGE_ENTITY:
                months = _text_age_months(fact)
                if months is not None:
                    return months
    return None


async def node_merge_patient_context(state: RecommendationState) -> dict[str, Any]:
    # Внутренний шаг: в events и SSE step не попадает.
    merged = _merge_age(state)
    return {**merged, "patient_age_months": _merge_age_months(state, merged["age_source"])}


def _clinical_facts(state: RecommendationState) -> list[dict]:
    """Факты без демографии: «пациент 45 лет» сам по себе — не клинические данные."""
    return [f for f in state.get("facts") or [] if f.get("canonical_entity") != _AGE_ENTITY]


def _lacks_source(hit: dict[str, Any], chunks: list[dict]) -> bool:
    """У правила есть источники, но ни одного нет в выдаче.

    Достаточно любого: у универсальных правил источники для обоих возрастов, а выдача — для одного.
    """
    sources = hit.get("sources") or []
    return bool(sources) and not set(sources) & set(unique_sources(chunks))


def rules_with_missing_sources(state: RecommendationState) -> list[str]:
    """Диагностика: правила без единого источника в retrieved. Ответ не блокирует."""
    result: list[str] = []
    for hit in state.get("rule_hits") or []:
        if _lacks_source(hit, state.get("retrieved") or []):
            log.warning(
                "rule_source_not_retrieved", rule_id=hit.get("rule_id"), missing=hit["sources"]
            )
            result.append(str(hit.get("rule_id")))
    return result


async def node_evaluate_rules(state: RecommendationState) -> dict[str, Any]:
    facts = [ClinicalFact.model_validate(item) for item in state.get("facts", [])]
    request = RuleEvaluationRequest(
        patient_id=state["patient_id"],
        facts=facts,
        patient_age=state.get("patient_age"),
        patient_age_months=state.get("patient_age_months"),
        patient_sex=state.get("patient_sex"),
    )
    events = [*state.get("events", []), "rules"]
    try:
        payload = await _post_json(
            f"{settings.rules_url}/evaluate",
            request.model_dump(mode="json"),
        )
        result = RuleEvaluationResult.model_validate(payload)
    except (httpx.HTTPError, ValueError) as exc:
        # Rules — best-effort: рекомендация формируется и без сработавших правил.
        log.warning("rules_failed", error=repr(exc)[:300])
        return {
            "rule_hits": [],
            "derived_facts": [],
            "ruleset_version": None,
            "events": events,
        }
    return {
        "rule_hits": [hit.model_dump(mode="json") for hit in result.hits],
        "derived_facts": [fact.model_dump(mode="json") for fact in result.derived_facts],
        "ruleset_version": result.ruleset_version,
        "events": events,
    }


def build_retrieval_query(state: RecommendationState) -> str:
    """Текст пациента + сущности фактов + объяснения правил. Отрицаемые факты не усиливаем."""
    facts = [f for f in _clinical_facts(state) if f.get("assertion_status") != "absent"]
    parts = [state.get("input_text") or ""]
    parts += [str(fact.get("entity") or "") for fact in facts[:5]]
    parts += [str(hit.get("explanation") or "") for hit in (state.get("rule_hits") or [])[:2]]
    return " ".join(part.strip() for part in parts if part.strip())


def age_include_population(patient_age: int | None) -> list[str]:
    """Значения population чанков для пациента. Возраст неизвестен — только общие."""
    if patient_age is None:
        return ["both"]
    return ["child", "both"] if patient_age < _ADULT_AGE else ["adult", "both"]


def age_exclude_terms(patient_age: int | None) -> list[str]:
    """Термины source, по которым отсекаются чанки не той возрастной группы.

    Возраст неизвестен — отсекаются обе группы. Текст жалоб не учитывается.
    """
    if patient_age is None:
        return [*_ADULT_EXCLUDE_TERMS, *_PEDIATRIC_EXCLUDE_TERMS]
    if patient_age < _ADULT_AGE:
        return list(_ADULT_EXCLUDE_TERMS)
    return list(_PEDIATRIC_EXCLUDE_TERMS)


def age_exclude_text_terms(patient_age: int | None) -> list[str]:
    """Термины text: взрослые шкалы не отдаются ребёнку и при неизвестном возрасте."""
    if patient_age is None or patient_age < _ADULT_AGE:
        return list(_ADULT_SCORE_TEXT_TERMS)
    return []


async def _call_retrieval(
    query: str,
    *,
    include_population: list[str],
    exclude_source_terms: list[str],
    exclude_text_terms: list[str],
    top_k: int = _RETRIEVAL_TOP_K,
    min_score_ratio: float = _MIN_SCORE_RATIO,
) -> RetrievalResult | None:
    """Ответ retrieval; None — сервис недоступен или ответил некорректно."""
    try:
        request = RetrievalRequest(
            query=query,
            top_k=top_k,
            min_score_ratio=min_score_ratio,
            min_abs_score=_MIN_ABS_SCORE,
            include_population=include_population,
            exclude_source_terms=exclude_source_terms,
            exclude_text_terms=exclude_text_terms,
        )
        payload = await _post_json(
            f"{settings.retrieval_url}/search",
            request.model_dump(mode="json"),
            timeout=_RETRIEVAL_TIMEOUT,
        )
        return RetrievalResult.model_validate(payload)
    except (httpx.HTTPError, ValueError) as exc:
        # Retrieval — best-effort: рекомендация формируется и без источников.
        log.warning("retrieval_failed", error=repr(exc)[:300])
        return None


def _chunk_dicts(result: RetrievalResult | None) -> list[dict[str, Any]]:
    if result is None:
        return []
    return [chunk.model_dump(mode="json") for chunk in result.chunks]


def _top_score(chunks: list[dict[str, Any]]) -> float:
    return float(chunks[0]["score"]) if chunks else 0.0


async def _backfill_rule_sources(
    state: RecommendationState, chunks: list[dict], **filters: list[str]
) -> list[dict]:
    """Добавляет по чанку источника тем правилам, у которых в выдаче нет ни одного.

    Запрос gateway общий на все темы, и доминирующая (например, лихорадка) опускает остальные ниже
    relative-порога. Фильтры — те же, что у основной выдачи: возрастные ограничения не ослабляются.
    """
    result = list(chunks)
    tried: set[frozenset[str]] = set()
    hits = state.get("rule_hits") or []
    # Шкала не сработала — не добираем чанк с ней: модель процитирует её, и guard отбросит ответ.
    if not any("crb65" in str(hit.get("rule_id")) for hit in hits):
        filters = {**filters, "exclude_text_terms": list(_ADULT_SCORE_TEXT_TERMS)}
    for hit in hits:
        sources = frozenset(hit.get("sources") or [])
        if sources in tried or not _lacks_source(hit, result):
            continue
        tried.add(sources)
        found = await _call_retrieval(
            f"{state.get('input_text') or ''} {hit.get('explanation') or ''}".strip(),
            top_k=_BACKFILL_TOP_K,
            min_score_ratio=0.0,
            **filters,
        )
        match = next((c for c in _chunk_dicts(found) if c.get("source") in sources), None)
        if match is not None:
            log.info(
                "retrieval_rule_source_backfilled",
                rule_id=hit.get("rule_id"),
                chunk_id=match.get("chunk_id"),
            )
            result.append(match)
    return result


async def _backfill_fact_sources(
    state: RecommendationState, chunks: list[dict], **filters: list[str]
) -> list[dict]:
    """Добавляет по чанку темам фактов (кашель, препараты), источника которых нет в выдаче.

    У таких фактов может не быть своего правила, а общий запрос уходит в доминирующую тему.
    Возрастные фильтры те же, что у основной выдачи; чанки со шкалами не добираются.
    """
    result = list(chunks)
    filters = {**filters, "exclude_text_terms": list(_ADULT_SCORE_TEXT_TERMS)}
    for fact in _clinical_facts(state):
        stem = _FACT_SOURCE_STEMS.get(str(fact.get("canonical_entity")))
        if stem is None or fact.get("assertion_status") == "absent":
            continue
        if any(stem in source.lower() for source in unique_sources(result)):
            continue
        found = await _call_retrieval(
            str(fact.get("entity") or ""),
            top_k=_BACKFILL_TOP_K,
            min_score_ratio=0.0,
            **filters,
        )
        match = next((c for c in _chunk_dicts(found) if stem in str(c.get("source")).lower()), None)
        if match is not None:
            log.info(
                "retrieval_fact_source_backfilled",
                canonical_entity=fact.get("canonical_entity"),
                chunk_id=match.get("chunk_id"),
            )
            result.append(match)
    return result


async def node_retrieve(state: RecommendationState) -> dict[str, Any]:
    query = build_retrieval_query(state)
    if not query:
        return {}
    age = state.get("patient_age")
    text_terms = age_exclude_text_terms(age)
    filters = {
        "include_population": age_include_population(age),
        "exclude_source_terms": age_exclude_terms(age),
        "exclude_text_terms": text_terms,
    }
    first = await _call_retrieval(query, **filters)
    chunks = _chunk_dicts(first)
    top_score_first = _top_score(chunks)
    expanded = False
    notes: list[str] = []

    # Fallback только при неизвестном возрасте и успешной первой попытке.
    if age is None and first is not None:
        should_expand = (
            len(chunks) < _MIN_CHUNKS_UNKNOWN_AGE
            or top_score_first < settings.retrieval_unknown_age_score_threshold
        )
        if should_expand:
            fallback = list(_UNKNOWN_AGE_FALLBACK_POPULATION)
            log.info(
                "retrieval_expanding_for_unknown_age",
                first_attempt_count=len(chunks),
                first_attempt_top_score=round(top_score_first, 3),
                threshold=settings.retrieval_unknown_age_score_threshold,
                fallback=fallback,
            )
            # «взросл» здесь не исключается: иначе источники «… (взрослые)» останутся скрыты.
            fallback_filters = {
                "include_population": fallback,
                "exclude_source_terms": list(_PEDIATRIC_EXCLUDE_TERMS),
                "exclude_text_terms": text_terms,
            }
            second = await _call_retrieval(query, **fallback_filters)
            chunks2 = _chunk_dicts(second)
            top_score_second = _top_score(chunks2)
            first_ids = {c["chunk_id"] for c in chunks}
            second_ids = {c["chunk_id"] for c in chunks2}
            has_new_chunks = bool(second_ids - first_ids)

            # Лучший top_score — берём fallback целиком; иначе при новых чанках объединяем.
            if top_score_second > top_score_first or has_new_chunks:
                if top_score_second > top_score_first:
                    chunks = chunks2
                else:
                    combined = list(chunks) + [c for c in chunks2 if c["chunk_id"] not in first_ids]
                    combined.sort(key=lambda c: c["score"], reverse=True)
                    chunks = combined[:_RETRIEVAL_TOP_K]
                expanded = True
                filters = fallback_filters
                notes.append("age_unknown_expanded_to_adult")
                log.info(
                    "retrieval_expanded_result",
                    final_count=len(chunks),
                    final_top_score=round(_top_score(chunks), 3),
                    top_score_second=round(top_score_second, 3),
                    has_new_chunks=has_new_chunks,
                )

    if first is not None:
        chunks = await _backfill_rule_sources(state, chunks, **filters)
        chunks = await _backfill_fact_sources(state, chunks, **filters)
    if age is None and first is not None and len(chunks) < _MIN_CHUNKS_UNKNOWN_AGE:
        notes.append("age_unknown_few_sources")

    return {
        "retrieved": chunks,
        "expanded_search": expanded,
        "population_notes": notes,
        "events": [*state.get("events", []), "retrieve"],
    }


def unique_sources(retrieved: list[dict]) -> list[str]:
    """Источники без повторов, в порядке релевантности."""
    return list(dict.fromkeys(str(c["source"]) for c in retrieved if c.get("source")))


def _format_age(age: float | None, age_months: float | None = None) -> str:
    """Возраст для текста: младше года — в месяцах.

    patient_age в state — полные годы (у двухмесячного это 0), поэтому месяцы передаются отдельно.
    """
    if age is None:
        return "неизвестен"
    if age < 1:
        if age_months is None:
            if age <= 0:
                return "менее 1 года"
            age_months = age * 12
        if age_months < 1:
            return "новорождённый"
        return f"{round(age_months)} мес."
    years = int(age)
    if years % 10 == 1 and years % 100 != 11:
        return f"{years} год"
    if years % 10 in (2, 3, 4) and years % 100 not in (12, 13, 14):
        return f"{years} года"
    return f"{years} лет"


def template_generate(state: RecommendationState) -> tuple[str, bool]:
    """Fallback без LLM (template, пустой ключ, ошибка LLM, guard): explanation правил и источники.

    Всегда требует проверки врачом.
    """
    facts = _clinical_facts(state)
    hits = state.get("rule_hits") or []
    sources = unique_sources(state.get("retrieved") or [])

    lines = [
        f"Пациент {state.get('patient_id', '?')}. Обнаружено клинических фактов: {len(facts)}."
    ]
    if hits:
        lines += ["", "Сработавшие правила:"]
        for hit in hits:
            severity = str(hit.get("severity") or "info").upper()
            explanation = hit.get("explanation") or hit.get("rule_id") or "?"
            lines.append(f"- [{severity}] {explanation}")
    else:
        lines.append("Сработавших правил нет.")
    if sources:
        lines += ["", "Источники: " + ", ".join(sources[:5])]
    else:
        lines.append("Источники: нет данных в корпусе.")
    if state.get("expanded_search"):
        lines += ["", EXPANDED_SEARCH_WARNING]
    if state.get("age_source") == "text":
        age = _format_age(state.get("patient_age"), state.get("patient_age_months"))
        lines += ["", f"Возраст указан по тексту: {age}; требует подтверждения."]
    lines += ["", "Требует проверки врачом."]
    return "\n".join(lines), True


def _deterministic_requires_review(facts: list[dict], hits: list[dict]) -> bool:
    return (not facts) or any(hit.get("severity") == "critical" for hit in hits)


def _contains_hallucinated_score(summary: str, rule_hits: list[dict]) -> str | None:
    """Упоминание клинической шкалы, не подтверждённой rule_hits.

    Возвращает найденный keyword (для лога) или None, если всё в порядке.
    """
    text = _CRB_SPELLING.sub(r"\1-65", summary.lower())
    rule_ids = [str(hit.get("rule_id") or "").lower().replace("-", "") for hit in rule_hits]
    for keyword in SCORE_KEYWORDS:
        if keyword not in text:
            continue
        normalized = keyword.replace("-", "")
        if not any(normalized in rule_id for rule_id in rule_ids):
            return keyword
    return None


def _guard_summary(state: RecommendationState, summary: str) -> str | None:
    """Template вместо LLM-текста с неподтверждённой шкалой; None — текст можно отдавать."""
    keyword = _contains_hallucinated_score(summary, state.get("rule_hits") or [])
    if keyword is None:
        return None
    log.warning("llm_hallucinated_score", keyword=keyword, summary_preview=summary[:200])
    fallback, _ = template_generate(state)
    return fallback


def _missing_age_warning(state: RecommendationState, summary: str) -> str:
    """Хвост, который нужно дописать к LLM-тексту при расширенном поиске; иначе пустая строка."""
    if not state.get("expanded_search") or EXPANDED_SEARCH_WARNING in summary:
        return ""
    return f"\n\n{EXPANDED_SEARCH_WARNING}"


def build_generate_messages(state: RecommendationState) -> list[dict[str, str]]:
    retrieved_sources = unique_sources(state.get("retrieved") or [])
    # Возраст модель получает только из patient.age: при конфликте факт из текста ему противоречит.
    facts_payload = [
        {
            "canonical_entity": fact.get("canonical_entity"),
            "entity": fact.get("entity"),
            "value": fact.get("value"),
            "unit": fact.get("unit"),
            "assertion_status": fact.get("assertion_status"),
            "confidence": fact.get("confidence"),
        }
        for fact in _clinical_facts(state)
    ]
    derived_payload = [
        {
            "canonical_entity": fact.get("canonical_entity"),
            "entity": fact.get("entity"),
            "value": fact.get("value"),
            "unit": fact.get("unit"),
            "assertion_status": fact.get("assertion_status"),
            "confidence": fact.get("confidence"),
        }
        for fact in (state.get("derived_facts") or [])
    ]
    hits_payload = [
        {
            "rule_id": hit.get("rule_id"),
            "severity": hit.get("severity"),
            "explanation": hit.get("explanation"),
            # Только названия, дословно присутствующие в retrieved: их можно цитировать.
            "sources": [s for s in retrieved_sources if s in (hit.get("sources") or [])],
        }
        for hit in (state.get("rule_hits") or [])
    ]
    retrieved_payload = []
    for chunk in state.get("retrieved") or []:
        text = str(chunk.get("text") or "")
        retrieved_payload.append(
            {
                "source": chunk.get("source"),
                "section": chunk.get("section"),
                "text": text[:_RETRIEVED_TEXT_LIMIT],
            }
        )
    user_payload = {
        "patient": {"age": state.get("patient_age"), "sex": state.get("patient_sex")},
        "patient_age_formatted": _format_age(
            state.get("patient_age"), state.get("patient_age_months")
        ),
        "age_source": state.get("age_source", "none"),
        "facts": facts_payload,
        "derived_facts": derived_payload,
        "rule_hits": hits_payload,
        "retrieved": retrieved_payload,
        "expanded_search": state.get("expanded_search", False),
        "population_notes": state.get("population_notes", []),
    }
    system_prompt = GENERATE_SYSTEM_PROMPT
    if state.get("expanded_search"):
        system_prompt += UNKNOWN_AGE_PROMPT
    if state.get("age_source") == "text":
        system_prompt += TEXT_AGE_PROMPT
    system_prompt += ATTRIBUTION_PROMPT + RULE_RETELL_PROMPT
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":")),
        },
    ]


def _stream_writer():
    try:
        from langgraph.config import get_stream_writer

        return get_stream_writer()
    except Exception:  # noqa: BLE001 — writer есть только внутри LangGraph stream
        return None


def _emit(writer: Any, payload: dict[str, Any]) -> None:
    if writer is None:
        return
    try:
        writer(payload)
    except Exception:  # noqa: BLE001 — сбой emit не должен рвать граф рекомендации
        return


def _should_emit_tokens(config: RunnableConfig | None) -> bool:
    if not config:
        return False
    configurable = config.get("configurable") or {}
    return bool(configurable.get("emit_tokens"))


def _llm_enabled() -> bool:
    if settings.generate_mode != "llm":
        return False
    if not settings.deepseek_api_key:
        log.warning("generate_fallback_template", reason="DEEPSEEK_API_KEY empty")
        return False
    return True


def _split_tokens(text: str) -> list[str]:
    """Слова вместе с пробелами после них: склейка токенов сохраняет переносы строк."""
    return re.findall(r"\S+\s*", text)


async def _emit_text_tokens(writer: Any, text: str) -> None:
    _emit(writer, {"type": "generate_start"})
    for token in _split_tokens(text):
        _emit(writer, {"type": "token", "text": token})
        await asyncio.sleep(0.05)
    _emit(writer, {"type": "generate_done", "usage": None})


def _generate_result(
    state: RecommendationState,
    summary: str,
    requires_review: bool,
    usage: dict | None,
    guard_triggered: bool = False,
) -> dict[str, Any]:
    return {
        "summary": summary,
        "requires_review": requires_review,
        "usage": usage,
        "guard_triggered": guard_triggered,
        "rules_with_missing_sources": rules_with_missing_sources(state),
        "events": [*state.get("events", []), "generate"],
    }


async def node_generate(
    state: RecommendationState, config: RunnableConfig | None = None
) -> dict[str, Any]:
    facts = _clinical_facts(state)
    hits = state.get("rule_hits") or []
    emit_tokens = _should_emit_tokens(config)
    writer = _stream_writer() if emit_tokens else None

    if not facts and not hits:
        summary = INSUFFICIENT_DATA_SUMMARY
        if emit_tokens:
            await _emit_text_tokens(writer, summary)
        return _generate_result(state, summary, True, None)

    if not _llm_enabled():
        summary, requires_review = template_generate(state)
        if emit_tokens:
            await _emit_text_tokens(writer, summary)
        return _generate_result(state, summary, requires_review, None)

    requires_review = _deterministic_requires_review(facts, hits)
    messages = build_generate_messages(state)

    if emit_tokens:
        tokens: list[str] = []
        usage: dict | None = None
        _emit(writer, {"type": "generate_start"})
        try:
            # Буферизация: токен нельзя отозвать, поэтому guard проверяет весь ответ до отправки.
            async for kind, value in stream_chat(messages):
                if kind == "token":
                    tokens.append(str(value))
                elif kind == "usage":
                    usage = value if isinstance(value, dict) else None
        except LLMError:
            log.exception("generate_stream_failed")
            raise
        summary = "".join(tokens)
        if not summary.strip():
            summary, _ = template_generate(state)
            await _emit_text_tokens(writer, summary)
            return _generate_result(state, summary, True, None)
        fallback = _guard_summary(state, summary)
        guard_triggered = fallback is not None
        if fallback is not None:
            summary, requires_review, usage = fallback, True, None
            tokens = _split_tokens(fallback)
        if warning := _missing_age_warning(state, summary):
            summary += warning
            tokens.append(warning)
        for token in tokens:
            _emit(writer, {"type": "token", "text": token})
        _emit(writer, {"type": "generate_done", "usage": usage})
        return _generate_result(state, summary, requires_review, usage, guard_triggered)

    try:
        summary, usage = await complete_chat(messages)
    except LLMError as exc:
        log.warning("generate_fallback_template", reason=str(exc)[:300])
        summary, _ = template_generate(state)
        return _generate_result(state, summary, True, None)
    if not str(summary).strip():
        summary, _ = template_generate(state)
        return _generate_result(state, summary, True, usage)
    fallback = _guard_summary(state, summary)
    if fallback is not None:
        return _generate_result(state, fallback, True, None, True)
    summary += _missing_age_warning(state, summary)
    return _generate_result(state, summary, requires_review, usage)


async def node_conditional_retrieve(state: RecommendationState) -> dict[str, Any]:
    """Проходной узел: ветвление задаётся conditional edges."""
    return {}


def route_after_rules(state: RecommendationState) -> str:
    if state.get("rule_hits") or _clinical_facts(state):
        return "node_retrieve"
    return "node_generate"


def build_graph():
    builder = StateGraph(RecommendationState, context_schema=GraphContext)
    builder.add_node("node_load_patient", node_load_patient)
    builder.add_node("node_extract", node_extract)
    builder.add_node("node_merge_patient_context", node_merge_patient_context)
    builder.add_node("node_evaluate_rules", node_evaluate_rules)
    builder.add_node("node_conditional_retrieve", node_conditional_retrieve)
    builder.add_node("node_retrieve", node_retrieve)
    builder.add_node("node_generate", node_generate)

    builder.add_edge(START, "node_load_patient")
    builder.add_edge(START, "node_extract")
    builder.add_edge("node_load_patient", "node_merge_patient_context")
    builder.add_edge("node_extract", "node_merge_patient_context")
    builder.add_edge("node_merge_patient_context", "node_evaluate_rules")
    builder.add_edge("node_evaluate_rules", "node_conditional_retrieve")
    builder.add_conditional_edges(
        "node_conditional_retrieve",
        route_after_rules,
        {
            "node_retrieve": "node_retrieve",
            "node_generate": "node_generate",
        },
    )
    builder.add_edge("node_retrieve", "node_generate")
    builder.add_edge("node_generate", END)

    return builder.compile(checkpointer=MemorySaver())


graph = build_graph()
