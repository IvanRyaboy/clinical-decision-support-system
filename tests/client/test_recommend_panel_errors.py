"""RecommendPanel: что видит врач при ошибке (offscreen, без сети)."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("qasync")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from client.api import APIError, UnauthorizedError
from client.widgets.recommend_panel import RecommendPanel, _format_error

PII_MESSAGE = "Не удалось обработать запрос: система защиты персональных данных недоступна."


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


class _BrokenApi:
    async def list_patients(self) -> list[dict]:
        return [{"patient_id": "00000000-0000-0000-0000-000000000001", "full_name": "Adult Test"}]

    async def recommend(self, patient_id: str, text: str):
        raise APIError(503, "PII masking failed.")

    async def stream_recommend(self, patient_id: str, text: str):
        raise APIError(503, "PII masking failed.")
        yield  # делает метод асинхронным генератором


@pytest.mark.parametrize("run", ["_run_recommend", "_run_stream"])
async def test_panel_shows_readable_503(qt_app: QApplication, run: str) -> None:
    panel = RecommendPanel(_BrokenApi())
    await panel._load_task
    panel.text_edit.setPlainText("Иванов Иван, кашель")
    await getattr(panel, run)()
    shown = panel.summary_edit.toPlainText()
    assert shown.startswith(PII_MESSAGE)
    assert "http" not in shown
    assert panel.recommend_btn.isEnabled() and panel.stream_btn.isEnabled()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UnauthorizedError(), "Сессия истекла. Войдите снова."),
        (APIError(502, "upstream timeout"), "Ошибка сервиса LLM: upstream timeout"),
        (APIError(500, "boom"), "Ошибка 500: boom"),
        (
            APIError(502, "failed for url 'http://extraction:8001/extract?text=x'"),
            "Ошибка сервиса LLM: failed for url '<url>'",
        ),
    ],
)
def test_format_error(error: Exception, expected: str) -> None:
    assert _format_error(error) == expected
