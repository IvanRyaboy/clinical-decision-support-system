from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class HealthStatus(BaseModel):
    service: str
    status: Literal["ok", "degraded", "down"]
    checks: dict[str, Any] = {}
    version: str = "0.1.0"


class ClinicalFact(BaseModel):
    entity: str
    value: str | float | bool | None = None
    unit: str | None = None
    assertion_status: Literal["present", "absent", "possible", "conditional"] = "present"
    evidence_quote: str | None = None
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    code: str | None = None
    code_system: str | None = None
    # Позиция evidence_quote в исходном тексте: [start, end). Заполняет extraction, не LLM.
    source_span: tuple[int, int] | None = None
    # Три поля ниже заполняет канонизация extraction (canonical.py), значения от LLM затираются.
    id: str | None = None
    # Имя для логики (правила); entity остаётся как есть для трассировки.
    canonical_entity: str | None = None
    # id основного факта, если этот факт — дубль.
    duplicate_of: str | None = None


class ExtractionRequest(BaseModel):
    patient_id: UUID
    text: str


class ExtractionResult(BaseModel):
    request_id: UUID = Field(default_factory=uuid4)
    facts: list[ClinicalFact] = []
    model: str = "stub"
    # {"prompt_tokens": int, "completion_tokens": int, "total_tokens": int}; None для stub.
    usage: dict | None = None
    mode: Literal["stub", "llm"] = "stub"


class RuleHit(BaseModel):
    rule_id: str
    severity: Literal["info", "warning", "critical"]
    explanation: str
    supporting_facts: list[ClinicalFact] = []
    rule_version: str = "1.0.0"
    # Например {"matched_facts": [{"entity": "body_temperature", "value": 38.5, ...}]}
    trace: dict | None = None
    # Rule.sources из ruleset как есть: названия тем, не обязательно дословные source корпуса.
    sources: list[str] = []


class RuleEvaluationRequest(BaseModel):
    patient_id: UUID
    facts: list[ClinicalFact]
    # Контекст из EHR; в evaluator превращается в pseudo-facts.
    patient_age: int | None = None
    # Только для порогов младенцев: patient_age в полных годах не различает 2 и 11 месяцев.
    patient_age_months: float | None = None
    patient_sex: Literal["male", "female", "unknown"] | None = None


class RuleEvaluationResult(BaseModel):
    request_id: UUID = Field(default_factory=uuid4)
    hits: list[RuleHit] = []
    derived_facts: list[ClinicalFact] = []
    ruleset_version: str = "0.0.0"


class RetrievalRequest(BaseModel):
    query: str
    top_k: int = 5
    # Relative-порог: cutoff = top_score * min_score_ratio.
    min_score_ratio: float = 0.55
    # Абсолютный floor; 0.0 — отключён (RRF-score ранговый).
    min_abs_score: float = 0.0
    # Чанки с любым из этих терминов в source отбрасываются (text не проверяется).
    exclude_source_terms: list[str] = []
    # Термины для исключения по содержимому text (не source). Например ["CRB-65"] —
    # отсекает chunks, где в тексте упоминается CRB-65. Регистронезависимо.
    exclude_text_terms: list[str] = []
    # Оставить только чанки с таким payload.population (без тега — "both"). Пусто — без фильтра.
    include_population: list[Literal["child", "adult", "both"]] = []


class RetrievalChunk(BaseModel):
    chunk_id: str
    text: str
    source: str
    section: str | None = None
    score: float


class RetrievalResult(BaseModel):
    request_id: UUID = Field(default_factory=uuid4)
    chunks: list[RetrievalChunk] = []


class RecommendationRequest(BaseModel):
    patient_id: UUID
    text: str


class Recommendation(BaseModel):
    request_id: UUID = Field(default_factory=uuid4)
    summary: str
    facts: list[ClinicalFact] = []
    rule_hits: list[RuleHit] = []
    sources: list[str] = []
    requires_review: bool = True
    generated_at: datetime
    usage: dict | None = None
    ruleset_version: str | None = None
    # None — возраста нет ни в EHR, ни в тексте; пол берётся только из EHR.
    patient_age: int | None = None
    patient_sex: str | None = None
    # Метаданные клинического контекста для UI. PII не содержат: только счётчики, типы и rule_id.
    age_source: Literal["fhir", "text", "none"] | None = None
    age_conflict: bool = False
    expanded_search: bool = False
    pii_stats: dict | None = None  # {"pii_masked_count": N, "pii_types": {тип: N}}
    rules_with_missing_sources: list[str] = []


class AuditEventIn(BaseModel):
    actor_id: str
    service: str
    action: str
    payload: dict[str, Any] = {}


class AuditEventOut(AuditEventIn):
    id: int
    timestamp: datetime
    prev_hash: str
    hash: str


class PolicyCheckRequest(BaseModel):
    subject: str
    action: str
    resource: str


class PolicyCheckResult(BaseModel):
    allowed: bool
    reason: str


class RegisterRequest(BaseModel):
    email: str
    password: str
    full_name: str | None = None


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    email: str


class CurrentUser(BaseModel):
    user_id: str
    email: str
    exp: int | None = None
