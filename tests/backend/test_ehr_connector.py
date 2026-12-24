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
from tests.conftest import auth_headers, make_access_token

ADULT = "00000000-0000-0000-0000-000000000001"
ELDERLY = "00000000-0000-0000-0000-000000000003"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(ehr.app) as test_client:
        yield test_client


def _get(client: TestClient, patient_id: str) -> dict:
    response = client.get(f"/patient/{patient_id}", headers=auth_headers())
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


def _list_patients(client: TestClient) -> list[dict]:
    response = client.get("/patients", headers=auth_headers())
    assert response.status_code == 200, response.text
    return response.json()["patients"]


def test_patients_list_unauthorized(client: TestClient) -> None:
    response = client.get("/patients")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "Adult" not in response.text


@pytest.mark.parametrize(
    "token", ["garbage", make_access_token(secret="other-secret"), make_access_token(ttl_hours=-1)]
)
def test_patients_list_invalid_token(client: TestClient, token: str) -> None:
    response = client.get("/patients", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert "Adult" not in response.text


def test_patients_list_open_when_auth_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    assert client.get("/patients").status_code == 200


@pytest.mark.parametrize("patient_id", [ADULT, "99999999-9999-9999-9999-999999999999"])
def test_patient_get_requires_auth(client: TestClient, patient_id: str) -> None:
    """Неизвестный id тоже 401: без токена нельзя даже проверить, есть ли пациент."""
    response = client.get(f"/patient/{patient_id}")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "birthDate" not in response.text


@pytest.mark.parametrize(
    "token", ["garbage", make_access_token(secret="other-secret"), make_access_token(ttl_hours=-1)]
)
def test_patient_get_invalid_token(client: TestClient, token: str) -> None:
    response = client.get(f"/patient/{ADULT}", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert "Adult" not in response.text


def test_patient_get_with_auth(client: TestClient) -> None:
    assert _get(client, ADULT)["birthDate"] == "1980-01-01"


def test_patient_get_open_when_auth_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    assert client.get(f"/patient/{ADULT}").status_code == 200


def test_health_needs_no_token(client: TestClient) -> None:
    assert client.get("/health").status_code == 200


def test_patients_list(client: TestClient) -> None:
    response = client.get("/patients", headers=auth_headers())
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
    patients = _list_patients(client)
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
        (patient,) = _list_patients(client)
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
        assert _list_patients(client) == []
