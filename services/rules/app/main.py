from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI, HTTPException

from services.rules.app.dsl import Ruleset, load_ruleset
from services.rules.app.evaluator import evaluate
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, RuleEvaluationRequest, RuleEvaluationResult
from shared.settings import settings

SERVICE = "rules"

configure_logging(SERVICE)
log = structlog.get_logger()


def resolve_ruleset_path() -> Path:
    configured = Path(settings.ruleset_path)
    if configured.exists():
        return configured
    fallback = Path(__file__).resolve().parents[3] / "data" / "rules" / "rules_v1.json"
    if fallback.exists():
        return fallback
    return configured


def _load_into_state(app: FastAPI) -> None:
    path = resolve_ruleset_path()
    try:
        ruleset = load_ruleset(str(path))
    except Exception as exc:  # noqa: BLE001 — fail-closed: сервис жив, ruleset=None
        log.error("ruleset_load_failed", path=str(path), error=str(exc)[:500])
        app.state.ruleset = None
        app.state.ruleset_mtime = None
        app.state.ruleset_path = str(path)
        return
    app.state.ruleset = ruleset
    app.state.ruleset_mtime = path.stat().st_mtime if path.exists() else None
    app.state.ruleset_path = str(path)
    log.info(
        "ruleset_loaded",
        path=str(path),
        ruleset_version=ruleset.ruleset_version,
        rules_count=len(ruleset.rules),
    )


def _maybe_reload(app: FastAPI) -> Ruleset | None:
    path = Path(getattr(app.state, "ruleset_path", "") or resolve_ruleset_path())
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return getattr(app.state, "ruleset", None)
    loaded = getattr(app.state, "ruleset", None)
    if loaded is None or mtime != getattr(app.state, "ruleset_mtime", None):
        _load_into_state(app)
    return getattr(app.state, "ruleset", None)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.ruleset = None
    app.state.ruleset_mtime = None
    app.state.ruleset_path = str(resolve_ruleset_path())
    _load_into_state(app)
    yield


app = FastAPI(title="cdss-rules", lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    ruleset = _maybe_reload(app)
    checks: dict = {"ruleset_loaded": ruleset is not None}
    if ruleset is not None:
        checks["rules_count"] = len(ruleset.rules)
    return HealthStatus(
        service=SERVICE,
        status="ok" if ruleset is not None else "degraded",
        checks=checks,
    )


@app.get("/rules")
async def list_rules() -> dict:
    ruleset = _maybe_reload(app)
    if ruleset is None:
        raise HTTPException(status_code=503, detail="ruleset not loaded")
    return {
        "ruleset_version": ruleset.ruleset_version,
        "rules": [
            {
                "id": rule.id,
                "severity": rule.severity,
                "explanation": rule.explanation,
                "priority": rule.priority,
            }
            for rule in sorted(ruleset.rules, key=lambda item: item.priority)
        ],
    }


@app.post("/evaluate", response_model=RuleEvaluationResult)
async def evaluate_rules(body: RuleEvaluationRequest) -> RuleEvaluationResult:
    ruleset = _maybe_reload(app)
    if ruleset is None:
        raise HTTPException(status_code=503, detail="ruleset not loaded")
    hits, derived = evaluate(
        ruleset,
        body.facts,
        patient_age=body.patient_age,
        patient_sex=body.patient_sex,
        patient_age_months=body.patient_age_months,
    )
    log.info(
        "rules_evaluated",
        facts_in=len(body.facts),
        patient_age=body.patient_age,
        patient_sex=body.patient_sex,
        hits=len(hits),
        derived=len(derived),
        ruleset_version=ruleset.ruleset_version,
    )
    return RuleEvaluationResult(
        hits=hits,
        derived_facts=derived,
        ruleset_version=ruleset.ruleset_version,
    )
