"""LangGraph-оркестрация рекомендации: extract → rules → retrieve? → generate."""

from typing import Any, TypedDict
from uuid import UUID

import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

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


class RecommendationState(TypedDict):
    patient_id: str
    input_text: str
    facts: list[dict]
    rule_hits: list[dict]
    retrieved: list[dict]
    summary: str
    requires_review: bool
    events: list[str]


def initial_state(patient_id: str | UUID, text: str) -> RecommendationState:
    return {
        "patient_id": str(patient_id),
        "input_text": text,
        "facts": [],
        "rule_hits": [],
        "retrieved": [],
        "summary": "",
        "requires_review": False,
        "events": [],
    }


async def _post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected response from {url}: {data!r}")
    return data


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
    request = RuleEvaluationRequest(patient_id=state["patient_id"], facts=facts)
    payload = await _post_json(
        f"{settings.rules_url}/evaluate",
        request.model_dump(mode="json"),
    )
    result = RuleEvaluationResult.model_validate(payload)
    return {
        "rule_hits": [hit.model_dump(mode="json") for hit in result.hits],
        "events": [*state.get("events", []), "rules"],
    }


async def node_retrieve(state: RecommendationState) -> dict[str, Any]:
    request = RetrievalRequest(query=state["input_text"])
    payload = await _post_json(
        f"{settings.retrieval_url}/search",
        request.model_dump(mode="json"),
    )
    result = RetrievalResult.model_validate(payload)
    return {
        "retrieved": [chunk.model_dump(mode="json") for chunk in result.chunks],
        "events": [*state.get("events", []), "retrieve"],
    }


async def node_generate(state: RecommendationState) -> dict[str, Any]:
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
    requires_review = (not facts) or any(hit.get("severity") == "critical" for hit in hits)
    return {
        "summary": summary,
        "requires_review": requires_review,
        "events": [*state.get("events", []), "generate"],
    }


async def node_conditional_retrieve(state: RecommendationState) -> dict[str, Any]:
    """Проходной узел: ветвление задаётся conditional edges."""
    return {}


def route_after_rules(state: RecommendationState) -> str:
    if state.get("rule_hits") or len(state.get("facts") or []) > 0:
        return "node_retrieve"
    return "node_generate"


def build_graph():
    builder = StateGraph(RecommendationState)
    builder.add_node("node_extract", node_extract)
    builder.add_node("node_evaluate_rules", node_evaluate_rules)
    builder.add_node("node_conditional_retrieve", node_conditional_retrieve)
    builder.add_node("node_retrieve", node_retrieve)
    builder.add_node("node_generate", node_generate)

    builder.add_edge(START, "node_extract")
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
