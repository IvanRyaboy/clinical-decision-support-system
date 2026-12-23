"""LangGraph-оркестрация: load_patient ∥ extract → rules → retrieve? → generate."""

import asyncio
import json
from datetime import date
from typing import Annotated, Any, TypedDict
from uuid import UUID

import httpx
import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from services.gateway.app.llm import LLMError, complete_chat, stream_chat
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
    "Недостаточно клинических данных для формирования рекомендации. "
    "Требует проверки врачом."
)

GENERATE_SYSTEM_PROMPT = (
    "Ты — помощник врача в системе поддержки врачебных решений (CDSS). "
    "Ты НЕ ставишь диагноз и НЕ назначаешь лечение самостоятельно. "
    "Сформируй краткое резюме для врача (до ~150 слов, по-русски) строго на основе "
    "переданных структурированных фактов, сработавших правил и найденных источников. "
    "Не придумывай факты и диагнозы, которых нет во входных данных. "
    "derived_facts — выводы правил (например, fever_present по порогу температуры); "
    "учитывай их как подтверждённые, если explanation правила клинически обосновывает. "
    "Учитывай assertion_status: факты со статусом absent/possible/conditional не подавай "
    "как подтверждённые. Если данных недостаточно — прямо скажи об этом. "
    "Если есть критическое правило — явно укажи необходимость срочного пересмотра врачом. "
    "Используй ТОЛЬКО переданные источники для ссылок. Если даёшь утверждение по клинической "
    "рекомендации — укажи source в квадратных скобках после утверждения, дословно как в поле "
    "source. Не ссылайся на фрагменты, не относящиеся к случаю. Если retrieved пуст — не "
    "ссылайся на источники и скажи, что рекомендации нет в базе. "
    "В конце добавь фразу «Требует проверки врачом». Не давай дозировки препаратов."
)

_RETRIEVED_TEXT_LIMIT = 500
_RETRIEVAL_TOP_K = 5
_RETRIEVAL_TIMEOUT = 15.0
# Фаза 7.x. Score — RRF Qdrant (ранговый), поэтому только relative-порог, без абсолютного.
_MIN_SCORE_RATIO = 0.40
_MIN_ABS_SCORE = 0.0
# band-aid, заменить на metadata filter population в фазе 10
_PEDIATRIC_EXCLUDE_TERMS = ("дет", "ребён", "ребен")
_ADULT_EXCLUDE_TERMS = ("взросл",)
_ADULT_AGE = 18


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


class RecommendationState(TypedDict):
    patient_id: str
    input_text: str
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
    patient_age: int | None
    patient_sex: str | None


def initial_state(
    patient_id: str | UUID,
    text: str,
    *,
    actor_id: str = "anonymous",
    actor_email: str = "",
) -> RecommendationState:
    return {
        "patient_id": str(patient_id),
        "input_text": text,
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
    }


async def _post_json(url: str, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected response from {url}: {data!r}")
    return data


async def _get_json(url: str, timeout: float) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected response from {url}: {data!r}")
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


def _sex_from_gender(gender: object) -> str | None:
    """FHIR gender → patient_sex; 'other' и прочее сводится к 'unknown'."""
    if not gender:
        return None
    return str(gender) if gender in ("male", "female") else "unknown"


async def node_load_patient(state: RecommendationState) -> dict[str, Any]:
    events = [*state.get("events", []), "load_patient"]
    try:
        patient = await _get_json(
            f"{settings.ehr_url}/patient/{state['patient_id']}",
            timeout=settings.ehr_timeout_seconds,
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
        "patient_sex": _sex_from_gender(patient.get("gender")),
        "events": events,
    }


async def node_extract(state: RecommendationState) -> dict[str, Any]:
    request = ExtractionRequest(patient_id=state["patient_id"], text=state["input_text"])
    payload = await _post_json(
        f"{settings.extraction_url}/extract",
        request.model_dump(mode="json"),
    )
    result = ExtractionResult.model_validate(payload)
    return {
        "facts": [fact.model_dump(mode="json") for fact in result.facts],
        "events": [*state.get("events", []), "extract"],
    }


async def node_evaluate_rules(state: RecommendationState) -> dict[str, Any]:
    facts = [ClinicalFact.model_validate(item) for item in state.get("facts", [])]
    request = RuleEvaluationRequest(
        patient_id=state["patient_id"],
        facts=facts,
        patient_age=state.get("patient_age"),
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
    facts = [f for f in state.get("facts") or [] if f.get("assertion_status") != "absent"]
    parts = [state.get("input_text") or ""]
    parts += [str(fact.get("entity") or "") for fact in facts[:5]]
    parts += [str(hit.get("explanation") or "") for hit in (state.get("rule_hits") or [])[:2]]
    return " ".join(part.strip() for part in parts if part.strip())


def age_exclude_terms(patient_age: int | None) -> list[str]:
    """Термины source, по которым отсекаются чанки не той возрастной группы.

    Возраст неизвестен — считаем пациента взрослым. Текст жалоб не учитывается.
    """
    if patient_age is not None and patient_age < _ADULT_AGE:
        return list(_ADULT_EXCLUDE_TERMS)
    return list(_PEDIATRIC_EXCLUDE_TERMS)


async def node_retrieve(state: RecommendationState) -> dict[str, Any]:
    query = build_retrieval_query(state)
    if not query:
        return {}
    events = [*state.get("events", []), "retrieve"]
    try:
        request = RetrievalRequest(
            query=query,
            top_k=_RETRIEVAL_TOP_K,
            min_score_ratio=_MIN_SCORE_RATIO,
            min_abs_score=_MIN_ABS_SCORE,
            exclude_source_terms=age_exclude_terms(state.get("patient_age")),
        )
        payload = await _post_json(
            f"{settings.retrieval_url}/search",
            request.model_dump(mode="json"),
            timeout=_RETRIEVAL_TIMEOUT,
        )
        result = RetrievalResult.model_validate(payload)
    except (httpx.HTTPError, ValueError) as exc:
        # Retrieval — best-effort: рекомендация формируется и без источников.
        log.warning("retrieval_failed", error=repr(exc)[:300])
        return {"retrieved": [], "events": events}
    return {
        "retrieved": [chunk.model_dump(mode="json") for chunk in result.chunks],
        "events": events,
    }


def unique_sources(retrieved: list[dict]) -> list[str]:
    """Источники без повторов, в порядке релевантности."""
    return list(dict.fromkeys(str(c["source"]) for c in retrieved if c.get("source")))


def template_generate(state: RecommendationState) -> tuple[str, bool]:
    """Шаблон фазы 3: fallback при generate_mode=template, пустом ключе или ошибке LLM."""
    facts = state.get("facts") or []
    hits = state.get("rule_hits") or []
    retrieved = state.get("retrieved") or []
    summary = (
        f"Пациент: {state['patient_id']}. "
        f"Обнаружено фактов: {len(facts)}. "
        f"Сработало правил: {len(hits)}. "
        f"Найдено источников: {len(retrieved)}."
    )
    if hits:
        listed = ", ".join(f"{hit.get('rule_id')} ({hit.get('severity')})" for hit in hits)
        summary = f"{summary} Правила: {listed}."
    if retrieved:
        cited = " ".join(f"[{source}]" for source in unique_sources(retrieved))
        summary = f"{summary} Источники: {cited}."
    requires_review = _deterministic_requires_review(facts, hits)
    return summary, requires_review


def _deterministic_requires_review(facts: list[dict], hits: list[dict]) -> bool:
    return (not facts) or any(hit.get("severity") == "critical" for hit in hits)


def build_generate_messages(state: RecommendationState) -> list[dict[str, str]]:
    facts_payload = [
        {
            "canonical_entity": fact.get("canonical_entity"),
            "entity": fact.get("entity"),
            "value": fact.get("value"),
            "unit": fact.get("unit"),
            "assertion_status": fact.get("assertion_status"),
            "confidence": fact.get("confidence"),
        }
        for fact in (state.get("facts") or [])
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
        "facts": facts_payload,
        "derived_facts": derived_payload,
        "rule_hits": hits_payload,
        "retrieved": retrieved_payload,
    }
    return [
        {"role": "system", "content": GENERATE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":")),
        },
    ]


def _stream_writer():
    try:
        from langgraph.config import get_stream_writer

        return get_stream_writer()
    except Exception:
        return None


def _emit(writer: Any, payload: dict[str, Any]) -> None:
    if writer is None:
        return
    try:
        writer(payload)
    except Exception:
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


async def _emit_text_tokens(writer: Any, text: str) -> None:
    _emit(writer, {"type": "generate_start"})
    for word in text.split():
        _emit(writer, {"type": "token", "text": f"{word} "})
        await asyncio.sleep(0.05)
    _emit(writer, {"type": "generate_done", "usage": None})


def _generate_result(
    state: RecommendationState,
    summary: str,
    requires_review: bool,
    usage: dict | None,
) -> dict[str, Any]:
    return {
        "summary": summary,
        "requires_review": requires_review,
        "usage": usage,
        "events": [*state.get("events", []), "generate"],
    }


async def node_generate(
    state: RecommendationState, config: RunnableConfig | None = None
) -> dict[str, Any]:
    facts = state.get("facts") or []
    hits = state.get("rule_hits") or []
    emit_tokens = _should_emit_tokens(config)
    writer = _stream_writer() if emit_tokens else None

    if not facts and not hits:
        summary = INSUFFICIENT_DATA_SUMMARY
        if emit_tokens:
            await _emit_text_tokens(writer, summary)
        return _generate_result(state, summary, True, None)

    requires_review = _deterministic_requires_review(facts, hits)

    if not _llm_enabled():
        summary, _ = template_generate(state)
        if emit_tokens:
            await _emit_text_tokens(writer, summary)
        return _generate_result(state, summary, requires_review, None)

    messages = build_generate_messages(state)

    if emit_tokens:
        summary = ""
        usage: dict | None = None
        _emit(writer, {"type": "generate_start"})
        try:
            async for kind, value in stream_chat(messages):
                if kind == "token":
                    text = str(value)
                    summary += text
                    _emit(writer, {"type": "token", "text": text})
                elif kind == "usage":
                    usage = value if isinstance(value, dict) else None
        except LLMError:
            log.exception("generate_stream_failed")
            raise
        if not summary.strip():
            summary, _ = template_generate(state)
            requires_review = True
            usage = None
            await _emit_text_tokens(writer, summary)
            return _generate_result(state, summary, requires_review, usage)
        _emit(writer, {"type": "generate_done", "usage": usage})
        return _generate_result(state, summary, requires_review, usage)

    try:
        summary, usage = await complete_chat(messages)
    except LLMError as exc:
        log.warning("generate_fallback_template", reason=str(exc)[:300])
        summary, _ = template_generate(state)
        return _generate_result(state, summary, True, None)
    if not str(summary).strip():
        summary, _ = template_generate(state)
        return _generate_result(state, summary, True, usage)
    return _generate_result(state, summary, requires_review, usage)


async def node_conditional_retrieve(state: RecommendationState) -> dict[str, Any]:
    """Проходной узел: ветвление задаётся conditional edges."""
    return {}


def route_after_rules(state: RecommendationState) -> str:
    if state.get("rule_hits") or len(state.get("facts") or []) > 0:
        return "node_retrieve"
    return "node_generate"


def build_graph():
    builder = StateGraph(RecommendationState)
    builder.add_node("node_load_patient", node_load_patient)
    builder.add_node("node_extract", node_extract)
    builder.add_node("node_evaluate_rules", node_evaluate_rules)
    builder.add_node("node_conditional_retrieve", node_conditional_retrieve)
    builder.add_node("node_retrieve", node_retrieve)
    builder.add_node("node_generate", node_generate)

    builder.add_edge(START, "node_load_patient")
    builder.add_edge(START, "node_extract")
    builder.add_edge("node_load_patient", "node_evaluate_rules")
    builder.add_edge("node_extract", "node_evaluate_rules")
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
