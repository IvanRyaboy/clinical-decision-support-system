"""RecommendPanel: выбор пациента и панель «Контекст пациента» (offscreen, без сети)."""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("qasync")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from client.api import CDSSApi
from client.widgets.recommend_panel import RecommendPanel, render_context

ADULT = "00000000-0000-0000-0000-000000000001"
CHILD = "00000000-0000-0000-0000-000000000002"
PATIENTS = [
    {"patient_id": ADULT, "full_name": "Adult Test", "age": 46, "gender": "male"},
    {"patient_id": CHILD, "full_name": "Child Test", "age": 11, "gender": "male"},
]
CHILD_METADATA = {"patient_age": 11, "age_source": "fhir", "patient_sex": "male"}


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


class _Api:
    def __init__(self, patients: list[dict] | None = None) -> None:
        self.patients = PATIENTS if patients is None else patients
        self.requested: list[str] = []

    async def list_patients(self) -> list[dict]:
        return self.patients

    async def recommend(self, patient_id: str, text: str) -> dict[str, Any]:
        self.requested.append(patient_id)
        return {"summary": "Резюме", **CHILD_METADATA}

    async def stream_recommend(self, patient_id: str, text: str):
        self.requested.append(patient_id)
        yield {"event": "token", "data": {"text": "Резюме"}}
        yield {"event": "done", "data": CHILD_METADATA}


async def _panel(api: _Api) -> RecommendPanel:
    panel = RecommendPanel(api)
    await panel._load_task
    return panel


def test_render_context_age_fhir() -> None:
    text = render_context({"patient_age": 45, "age_source": "fhir", "patient_sex": "male"})
    assert "45 лет (EHR)" in text
    assert "male" in text


def test_render_context_age_text() -> None:
    text = render_context({"patient_age": 5, "age_source": "text"})
    assert "5 лет (по тексту" in text


@pytest.mark.parametrize(("age", "expected"), [(0, "менее 1 года"), (1, "1 год"), (3, "3 года")])
def test_render_context_age_wording(age: int, expected: str) -> None:
    text = render_context({"patient_age": age, "age_source": "text"})
    assert f"Возраст: {expected} (по тексту" in text


def test_render_context_age_none() -> None:
    assert "Возраст: неизвестен" in render_context({"age_source": "none"})


def test_render_context_age_conflict() -> None:
    assert "⚠" in render_context({"age_conflict": True})


def test_render_context_expanded() -> None:
    assert "расширен на взрослые" in render_context({"expanded_search": True})


def test_render_context_pii() -> None:
    stats = {"pii_masked_count": 3, "pii_types": {"PERSON": 1, "PHONE_NUMBER": 1, "DOB": 1}}
    text = render_context({"pii_stats": stats})
    assert "🔒" in text
    assert "3 (PERSON, PHONE_NUMBER, DOB)" in text


def test_render_context_no_pii_badge_for_clean_text() -> None:
    assert "🔒" not in render_context({"pii_stats": {"pii_masked_count": 0, "pii_types": {}}})


def test_render_context_missing() -> None:
    text = render_context({"rules_with_missing_sources": ["pneumonia-antibiotics-info"]})
    assert "pneumonia-antibiotics-info" in text


def test_render_context_missing_is_truncated_visibly() -> None:
    text = render_context({"rules_with_missing_sources": [f"r{i}" for i in range(7)]})
    assert "r4" in text
    assert "r5" not in text
    assert "и ещё 2" in text


def test_render_context_empty() -> None:
    assert render_context({}) == "—"


async def test_combo_lists_patients_and_manual(qt_app: QApplication) -> None:
    panel = await _panel(_Api())
    combo = panel.patient_combo
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Adult Test, 46 лет (male)",
        "Child Test, 11 лет (male)",
        "Unknown (ввести UUID вручную)",
    ]
    assert panel._patient_id() == ADULT
    assert panel.patient_manual.isHidden()

    combo.setCurrentIndex(2)
    assert not panel.patient_manual.isHidden()
    assert panel._patient_id() == "99999999-9999-9999-9999-999999999999"

    combo.setCurrentIndex(1)
    assert panel.patient_manual.isHidden()
    assert panel._patient_id() == CHILD


async def test_combo_without_registry_requires_explicit_choice(qt_app: QApplication) -> None:
    api = _Api(patients=[])
    panel = await _panel(api)
    combo = panel.patient_combo
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Реестр недоступен",
        "Unknown (ввести UUID вручную)",
    ]
    panel.text_edit.setPlainText("кашель")
    await panel._run_recommend()
    assert api.requested == []
    assert "Выберите пациента" in panel.summary_edit.toPlainText()


@pytest.mark.parametrize("run", ["_run_recommend", "_run_stream"])
async def test_context_is_shown_and_reset_on_patient_change(qt_app: QApplication, run: str) -> None:
    api = _Api()
    panel = await _panel(api)
    panel.patient_combo.setCurrentIndex(1)
    panel.text_edit.setPlainText("кашель")
    await getattr(panel, run)()
    assert api.requested == [CHILD]
    assert panel.context_label.text() == "Возраст: 11 лет (EHR)\nПол: male"
    assert panel.patient_combo.isEnabled()

    panel.patient_combo.setCurrentIndex(0)
    assert "11 лет" not in panel.context_label.text()


@pytest.mark.parametrize(("width", "height"), [(940, 560), (500, 560)])
async def test_context_is_not_clipped_in_small_window(
    qt_app: QApplication, width: int, height: int
) -> None:
    """Поля текста сжимаются, а панель контекста — нет: иначе предупреждения не видны."""
    panel = await _panel(_Api())
    panel.resize(width, height)
    panel.show()
    panel.context_label.setText(
        render_context(
            {
                **CHILD_METADATA,
                "age_conflict": True,
                "expanded_search": True,
                "pii_stats": {"pii_masked_count": 2, "pii_types": {"PERSON": 2}},
                "rules_with_missing_sources": [f"pneumonia-antibiotics-info-{i}" for i in range(5)],
            }
        )
    )
    qt_app.processEvents()
    label = panel.context_label
    full_height = label.height()
    assert full_height >= label.heightForWidth(label.width())

    # Короткий текст следующего пациента не должен сохранять высоту прошлого.
    label.setText("—")
    for _ in range(3):  # layout пересчитывается за несколько проходов
        qt_app.processEvents()
    assert label.height() < full_height
    panel.close()


async def _api_with(handler) -> CDSSApi:
    api = CDSSApi()
    await api.close()
    api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    return api


async def test_list_patients_calls_ehr_connector() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"patients": PATIENTS})

    api = await _api_with(handler)
    assert await api.list_patients() == PATIENTS
    await api.close()
    assert seen == ["http://127.0.0.1:8005/patients"]


def _refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _refuse,
        lambda _: httpx.Response(500, text="boom"),
        lambda _: httpx.Response(200, text="not json"),
        lambda _: httpx.Response(200, json=[]),
    ],
)
async def test_list_patients_returns_empty_on_failure(handler) -> None:
    api = await _api_with(handler)
    assert await api.list_patients() == []
    await api.close()
