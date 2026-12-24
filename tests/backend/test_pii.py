"""Маскирование PII: распознаватели и то, что gateway реально отправляет в extraction."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.gateway.app.graph import initial_state, node_extract
from services.gateway.app.main import app as gateway_app
from services.gateway.app.pii import mask_for_llm, mask_pii
from shared.settings import settings
from tests.conftest import auth_headers

NOTE = "Иванов Иван Иванович, 1965 г.р., тел. +375 29 123-45-67, кашель 3 дня, температура 38.5"
PII_FRAGMENTS = ("Иванов", "1965", "+375", "123-45-67")


class _Runtime:
    context = None


def _runtime() -> _Runtime:
    return _Runtime()


@pytest.mark.parametrize(
    "name",
    [
        "Иванов Иван Иванович",
        "Коваленко Анна Сергеевна",
        "Иван Иванович Коваленко",
        "Мария Ильинична",
        "Иванов И.И.",
        "Петрова А. С.",
        "А.С. Петрова",
        "Иван Иванов",
        "Иванов Иван",
        "Петрова Анна",
        "Салтыков-Щедрин М.Е.",
    ],
)
def test_mask_person_forms(name: str) -> None:
    masked, stats = mask_pii(f"{name}, кашель")
    assert masked == "<PERSON>, кашель"
    assert stats == {"pii_masked_count": 1, "pii_types": {"PERSON": 1}}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Пациент Петров, кашель", "Пациент <PERSON>, кашель"),
        ("Мальчик Петров Иван, кашель", "Мальчик <PERSON>, кашель"),
        ("Девочка Анна Петрова 5 лет", "Девочка <PERSON> 5 лет"),
    ],
)
def test_role_word_survives_next_to_name(text: str, expected: str) -> None:
    assert mask_pii(text)[0] == expected


@pytest.mark.parametrize(
    "phone",
    [
        "+375 29 123-45-67",
        "+375(29)1234567",
        "375 29 123 45 67",
        "8 (029) 123-45-67",
        "80291234567",
        "29 123-45-67",
        "8-917-123-45-67",
        "+7 (917) 123 45 67",
        "123-45-67",
    ],
)
def test_mask_phone_formats(phone: str) -> None:
    masked, stats = mask_pii(f"тел. {phone}, кашель")
    assert masked == "тел. <PHONE>, кашель"
    assert stats == {"pii_masked_count": 1, "pii_types": {"PHONE_NUMBER": 1}}


def test_mask_email() -> None:
    masked, _ = mask_pii("почта patient@example.com.")
    assert masked == "почта <EMAIL>."


@pytest.mark.parametrize(
    "identifier",
    [
        "123-456-789 00",
        "123-456-789-00",
        "4510 123456",
        "45 10 123456",
        "MP1234567",
        "МР 1234567",
        "3140965A001PB5",
    ],
)
def test_mask_document_numbers(identifier: str) -> None:
    masked, stats = mask_pii(f"документ {identifier}.")
    assert masked == "документ <ID>."
    assert stats["pii_types"] == {"ID": 1}


@pytest.mark.parametrize(
    "born",
    [
        "15.03.1965 г.р.",
        "1965 г.р.",
        "1965г. р.",
        "1965 года рождения",
        "родился 15.03.1965",
        "родилась в 1965 году",
        "Дата рождения: 15.03.1965",
        "д.р. 15/03/65",
    ],
)
def test_mask_date_of_birth(born: str) -> None:
    masked, stats = mask_pii(f"{born}, кашель")
    assert masked == "<DOB>, кашель"
    assert stats["pii_types"] == {"DATE_OF_BIRTH": 1}


def test_mask_multiple_pii() -> None:
    masked, stats = mask_pii("Иванов И.И., +375 29 111-22-33, mail@test.by")
    assert masked == "<PERSON>, <PHONE>, <EMAIL>"
    assert stats["pii_masked_count"] == 3
    assert stats["pii_types"] == {"PERSON": 1, "PHONE_NUMBER": 1, "EMAIL_ADDRESS": 1}


def test_mask_note_from_task() -> None:
    masked, stats = mask_pii(NOTE)
    assert masked == "<PERSON>, <DOB>, тел. <PHONE>, кашель 3 дня, температура 38.5"
    assert stats["pii_types"] == {"PERSON": 1, "DATE_OF_BIRTH": 1, "PHONE_NUMBER": 1}


@pytest.mark.parametrize(
    "text",
    [
        "мальчик 5 лет, температура 38.5",
        "пациент 70 лет, пневмония, ЧДД 32",
        "мальчик 2 месяца, температура 38.5",
        "кашель 3 дня, температура 38.5, парацетамол 500 мг",
        "принимает парацетамол давно, печёночная недостаточность",
        "АД 180/120, ЧСС 72, SpO2 92%",
        "АД 200/90, повторно АД 120/80",
        "Пациент Мужчина, жалобы на кашель",
        "Острый Коронарный Синдром под вопросом",
        "Болезнь Боткина в анамнезе, Болезнь Бехтерева",
        "Симптом Щёткина отрицательный",
        "Пьёт Аспирин, Принимает Ибупрофен",
        "лейкоциты 12000, тромбоциты 250000, рост 170 вес 80",
        "осмотр 24.12.2026, болеет с 20.12.2026",
        "Жалобы: Кашель\nСухой, Боль в груди",
    ],
)
def test_does_not_mask_clinical_text(text: str) -> None:
    assert mask_pii(text) == (text, {"pii_masked_count": 0, "pii_types": {}})


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_text(text: str) -> None:
    assert mask_pii(text) == (text, {"pii_masked_count": 0, "pii_types": {}})


@pytest.mark.parametrize(
    "text",
    [
        "Коваленко Иван",
        "Шевчук Мария",
        "Бойко Иван",
        "Иван Бойко",
        "Ковалевич Анна",
        "Черных Олег",
        "Долгих Мария",
        "Иван Иванович Бойко",
        "иванов иван иванович",
        "иванова анна петровна",
        "иванова ивана ивановича",
        "ИВАНОВ ИВАН ИВАНОВИЧ",
    ],
)
def test_mask_extended_name_forms(text: str) -> None:
    masked, stats = mask_pii(f"{text}, кашель")
    assert masked == "<PERSON>, кашель"
    assert stats == {"pii_masked_count": 1, "pii_types": {"PERSON": 1}}


def test_mask_lowercase_fio_keeps_temperature() -> None:
    masked, _ = mask_pii("иванов иван иванович, температура 38.5")
    assert masked == "<PERSON>, температура 38.5"


@pytest.mark.parametrize(
    "text",
    [
        "принимает парацетамол давно",
        "кашель 3 дня, температура 38.5, парацетамол 500 мг",
        "температура тела равна 38.5",
        "клиническая картина типична",
        "поверхность языка неровна",
        "глюкоза на прежнем уровне",
        "левый лицевой паралич",
        "Только Что осмотрен, Сухих Крепитаций нет",
    ],
)
def test_new_patterns_keep_clinical_text(text: str) -> None:
    assert mask_pii(text) == (text, {"pii_masked_count": 0, "pii_types": {}})


def test_log_has_counters_without_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    log = MagicMock()
    monkeypatch.setattr("services.gateway.app.pii.log", log)
    masked, stats = mask_for_llm(NOTE)
    log.info.assert_called_once_with(
        "pii_masked",
        pii_masked_count=3,
        pii_types=stats["pii_types"],
        original_len=len(NOTE),
        masked_len=len(masked),
    )
    assert not any(fragment in repr(log.mock_calls) for fragment in PII_FRAGMENTS)


def test_masking_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "pii_masking_enabled", False)
    assert mask_for_llm(NOTE) == (
        NOTE,
        {"pii_masked_count": 0, "pii_types": {}, "disabled": True},
    )


def test_masking_enabled_by_default() -> None:
    assert type(settings).model_fields["pii_masking_enabled"].default is True


async def test_node_extract_sends_masked_text(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_post(
        url: str,
        payload: dict[str, Any],
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
    ):
        del url, timeout, headers
        sent.append(payload)
        return {"request_id": str(uuid4()), "facts": [], "model": "stub-extraction"}

    monkeypatch.setattr("services.gateway.app.graph._post_json", fake_post)
    state = initial_state("00000000-0000-0000-0000-000000000001", NOTE)
    update = await node_extract(state, _runtime())
    assert sent[0]["text"] == update["masked_text"]
    assert not any(fragment in sent[0]["text"] for fragment in PII_FRAGMENTS)
    assert update["pii_stats"]["pii_masked_count"] == 3
    assert state["input_text"] == NOTE


@pytest.fixture
def sent_posts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Подмена соседей gateway; возвращает (url, тело) всех исходящих POST."""
    sent: list[tuple[str, str]] = []
    original_post = httpx.AsyncClient.post

    def reply(url: str, payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    async def fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        if isinstance(getattr(self, "_transport", None), ASGITransport):
            return await original_post(self, url, *args, **kwargs)
        sent.append((str(url), json.dumps(kwargs.get("json"), ensure_ascii=False)))
        if str(url).endswith("/extract"):
            return reply("http://mock/extract", {"facts": [], "model": "stub-extraction"})
        if str(url).endswith("/evaluate"):
            return reply("http://mock/evaluate", {"hits": [], "ruleset_version": "0.9.8"})
        return reply("http://mock/event", {})

    async def fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any):
        return httpx.Response(200, json={}, request=httpx.Request("GET", "http://mock/patient"))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(settings, "generate_mode", "template")
    return sent


async def test_audit_gets_counters_only(sent_posts: list[tuple[str, str]]) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/recommend",
            json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": NOTE},
            headers=auth_headers(),
        )
    assert response.status_code == 200
    counters = {
        "pii_masked_count": 3,
        "pii_types": {"PERSON": 1, "DATE_OF_BIRTH": 1, "PHONE_NUMBER": 1},
    }
    # С фазы 11d счётчики есть и в ответе (badge в клиенте) — но только они.
    assert response.json()["pii_stats"] == counters
    assert not any(fragment in response.text for fragment in PII_FRAGMENTS)
    audit = next(body for url, body in sent_posts if url.endswith("/event"))
    assert json.loads(audit)["payload"]["pii_stats"] == counters
    for url, body in sent_posts:
        assert not any(fragment in body for fragment in PII_FRAGMENTS), url


async def test_stream_sends_only_masked_text_to_neighbours(
    sent_posts: list[tuple[str, str]],
) -> None:
    transport = ASGITransport(app=gateway_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/recommend/stream",
            json={"patient_id": "00000000-0000-0000-0000-000000000001", "text": NOTE},
            headers=auth_headers(),
        )
    assert response.status_code == 200
    assert "event: done" in response.text
    extract = next(body for url, body in sent_posts if url.endswith("/extract"))
    assert json.loads(extract)["text"] == (
        "<PERSON>, <DOB>, тел. <PHONE>, кашель 3 дня, температура 38.5"
    )
