from typing import Any

from fastapi import FastAPI
from fhir.resources.humanname import HumanName
from fhir.resources.patient import Patient

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus

SERVICE = "ehr_connector"

configure_logging(SERVICE)
app = FastAPI(title="cdss-ehr_connector")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.get("/patient/{patient_id}")
async def get_patient(patient_id: str) -> dict[str, Any]:
    # Заглушка: валидный FHIR Patient с тестовым именем.
    patient = Patient(
        id=patient_id,
        name=[HumanName(family="Test", given=["Patient"])],
    )
    return patient.model_dump(mode="json")
