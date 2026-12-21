from fastapi import FastAPI

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, RuleEvaluationRequest, RuleEvaluationResult, RuleHit

SERVICE = "rules"
FEVER_KEYWORDS = ("лихорадка", "температура")

configure_logging(SERVICE)
app = FastAPI(title="cdss-rules")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.post("/evaluate", response_model=RuleEvaluationResult)
async def evaluate(body: RuleEvaluationRequest) -> RuleEvaluationResult:
    # Заглушка: одно тестовое правило вместо реального движка правил.
    fever_facts = [
        fact
        for fact in body.facts
        if any(keyword in fact.entity.lower() for keyword in FEVER_KEYWORDS)
    ]
    if not fever_facts:
        return RuleEvaluationResult(hits=[])
    return RuleEvaluationResult(
        hits=[
            RuleHit(
                rule_id="stub-fever-rule",
                severity="info",
                explanation="Stub rule: fever detected",
                supporting_facts=fever_facts,
            )
        ]
    )
