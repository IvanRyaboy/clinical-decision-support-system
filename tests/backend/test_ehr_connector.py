"""ehr_connector: реестр пациентов и FHIR Patient, без сети и без LLM."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from fhir.resources.patient import Patient

from services.ehr_connector.app import main as ehr
from shared.settings import settings

ADULT = "00000000-0000-0000-0000-000000000001"
ELDERLY = "00000000-0000-0000-0000-000000000003"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(ehr.app) as test_client:
        yield test_client


def _get(client: TestClient, patient_id: str) -> dict:
    response = client.get(f"/patient/{patient_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_adult_patient(client: TestClient) -> None:
    body = _get(client, ADULT)
    assert body["birthDate"] == "1980-01-01"
    assert body["gender"] == "male"
    assert body["name"][0] == {"family": "Adult", "given": ["Test"]}


def test_elderly_patient(client: TestClient) -> None:
    body = _get(client, ELDERLY)
    assert body["birthDate"] == "1950-01-01"
    assert body["gender"] == "female"


def test_unknown_patient_gets_default_with_warning(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = MagicMock()
    monkeypatch.setattr(ehr, "log", log)
    patient_id = str(uuid4())
    body = _get(client, patient_id)
    assert body["id"] == patient_id
    assert body.get("birthDate") is None
    assert body["gender"] == "unknown"
    log.warning.assert_called_once_with("patient_not_found_default", patient_id=patient_id)


def test_response_is_valid_fhir_patient(client: TestClient) -> None:
    body = _get(client, ELDERLY)
    assert Patient.model_validate(body).birthDate.year == 1950


def test_health_reports_registry(client: TestClient) -> None:
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["checks"] == {"patients_loaded": True, "count": 3}


def test_patients_list(client: TestClient) -> None:
    response = client.get("/patients")
    assert response.status_code == 200
    patients = response.json()["patients"]
    assert len(patients) >= 3
    assert all(p["patient_id"] and isinstance(p["age"], int) for p in patients)
    adult = next(p for p in patients if p["patient_id"] == ADULT)
    assert (adult["full_name"], adult["gender"]) == ("Adult Test", "male")
    assert adult["birth_date"] == "1980-01-01"
    today = date.today()
    assert adult["age"] == today.year - 1980


def test_patients_list_excludes_default(client: TestClient) -> None:
    patients = client.get("/patients").json()["patients"]
    assert len(patients) == 3
    assert "Unknown Patient" not in [p["full_name"] for p in patients]


@pytest.mark.parametrize("birth_date", [None, "", "1980", "n/a", "2999-01-01"])
def test_patients_list_bad_birth_date_gives_no_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, birth_date: str | None
) -> None:
    record = {"birth_date": birth_date, "gender": "male", "family_name": "", "given_name": ""}
    path = tmp_path / "patients.json"
    path.write_text(json.dumps({"patients": {ADULT: record}}), encoding="utf-8")
    monkeypatch.setattr(settings, "patients_path", str(path))
    with TestClient(ehr.app) as client:
        (patient,) = client.get("/patients").json()["patients"]
    assert patient["age"] is None
    assert patient["full_name"] == ADULT


@pytest.mark.parametrize("content", ["{not json", "[]", "{}"])
def test_broken_registry_degrades_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    path = tmp_path / "patients.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(settings, "patients_path", str(path))
    with TestClient(ehr.app) as client:
        health = client.get("/health").json()
        assert health["status"] == "degraded"
        assert health["checks"] == {"patients_loaded": False, "count": 0}
        body = _get(client, ADULT)
        assert body["gender"] == "unknown"
        assert body.get("birthDate") is None
        assert client.get("/patients").json() == {"patients": []}
