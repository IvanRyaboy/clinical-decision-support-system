import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import structlog
from fastapi import Depends, FastAPI
from fhir.resources.humanname import HumanName
from fhir.resources.patient import Patient

from shared.auth_dep import get_current_user
from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import CurrentUser, HealthStatus
from shared.settings import settings

SERVICE = "ehr_connector"

# Последний рубеж, если реестр не прочитался; штатный default лежит в patients.json.
_FALLBACK_DEFAULT = {
    # Возраст неизвестного пациента не выдумываем: возможно, это ребёнок.
    "birth_date": None,
    "gender": "unknown",
    "family_name": "Unknown",
    "given_name": "Patient",
}

configure_logging(SERVICE)
log = structlog.get_logger()


def resolve_patients_path() -> Path:
    configured = Path(settings.patients_path)
    if configured.exists():
        return configured
    fallback = Path(__file__).resolve().parents[3] / "data" / "patients.json"
    if fallback.exists():
        return fallback
    return configured


def load_registry(path: Path) -> tuple[dict[str, dict], dict]:
    """(patients, default). Ошибка чтения — пустой реестр и встроенный default."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        patients = dict(raw["patients"])
        default = dict(raw.get("default") or _FALLBACK_DEFAULT)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("patients_load_failed", path=str(path), error=str(exc)[:500])
        return {}, dict(_FALLBACK_DEFAULT)
    log.info("patients_loaded", path=str(path), count=len(patients))
    return patients, default


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.patients, app.state.default_patient = load_registry(resolve_patients_path())
    yield


app = FastAPI(title="cdss-ehr_connector", lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    loaded = bool(app.state.patients)
    return HealthStatus(
        service=SERVICE,
        status="ok" if loaded else "degraded",
        checks={"patients_loaded": loaded, "count": len(app.state.patients)},
    )


def _age_years(birth_date: str | None) -> int | None:
    """Полных лет на сегодня; None для пустой, некорректной или будущей даты."""
    try:
        born = date.fromisoformat(birth_date)
    except (TypeError, ValueError):
        return None
    today = date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return age if age >= 0 else None


@app.get("/patients")
async def list_patients(
    user: CurrentUser = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> dict[str, list[dict[str, Any]]]:
    """Пациенты реестра для выбора в клиенте. default сюда не входит: он для неизвестных id.

    Только с Bearer JWT: ФИО и даты рождения — врачебная тайна.
    """
    log.info("patients_listed", user_id=user.user_id)
    result = []
    for patient_id, record in app.state.patients.items():
        full_name = f"{record.get('family_name', '')} {record.get('given_name', '')}".strip()
        result.append(
            {
                "patient_id": patient_id,
                "full_name": full_name or patient_id,
                "birth_date": record.get("birth_date"),
                "gender": record.get("gender"),
                "age": _age_years(record.get("birth_date")),
            }
        )
    return {"patients": result}


@app.get("/patient/{patient_id}")
async def get_patient(
    patient_id: str,
    user: CurrentUser = Depends(get_current_user),  # noqa: B008 — FastAPI Depends
) -> dict[str, Any]:
    """FHIR Patient. Только с Bearer JWT: gateway передаёт токен врача из своего запроса."""
    record = app.state.patients.get(patient_id.lower())
    if record is None:
        log.warning("patient_not_found_default", patient_id=patient_id)
        record = app.state.default_patient
    patient = Patient(
        id=patient_id,
        name=[HumanName(family=record["family_name"], given=[record["given_name"]])],
        birthDate=record["birth_date"],
        gender=record["gender"],
    )
    return patient.model_dump(mode="json")
