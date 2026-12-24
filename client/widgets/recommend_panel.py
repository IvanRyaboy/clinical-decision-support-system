"""Панель запроса рекомендации и SSE-стрима."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot

from client.api import APIError, CDSSApi, UnauthorizedError

_MANUAL_PATIENT = "__MANUAL__"
# Не из реестра: путь «возраст неизвестен».
_UNKNOWN_PATIENT_ID = "99999999-9999-9999-9999-999999999999"
_CONTEXT_PLACEHOLDER = "Контекст пациента появится после запроса"
_MISSING_SOURCES_SHOWN = 5
_REVIEW_NOTICE = "Требуется проверка врачом."
_PII_BLOCKED_MESSAGE = (
    "Не удалось обработать запрос: система защиты персональных данных недоступна. "
    "Повторите попытку позже или обратитесь к администратору."
)
_URL = re.compile(r"https?://[^\s'\"]+")


def _hide_urls(message: str) -> str:
    """URL в сообщениях об ошибках врачу не нужны и могут нести данные запроса."""
    return _URL.sub("<url>", message)


def _format_error(exc: Exception) -> str:
    if isinstance(exc, UnauthorizedError):
        return "Сессия истекла. Войдите снова."
    if isinstance(exc, APIError):
        if exc.status_code == 503:
            return _PII_BLOCKED_MESSAGE
        detail = _hide_urls(exc.detail)[:200]
        if exc.status_code == 502:
            return f"Ошибка сервиса LLM: {detail}"
        return f"Ошибка {exc.status_code}: {detail}"
    return f"Ошибка запроса: {_hide_urls(str(exc))}"


def _format_recommendation(payload: dict[str, Any]) -> str:
    lines = [str(payload.get("summary") or "").strip(), "", "Факты:"]
    facts = payload.get("facts") or []
    if not facts:
        lines.append("  (нет)")
    for fact in facts:
        entity = fact.get("entity", "")
        value = fact.get("value")
        unit = fact.get("unit") or ""
        status = fact.get("assertion_status", "")
        value_part = "" if value is None else f" = {value}{(' ' + unit) if unit else ''}"
        lines.append(f"  • {entity}{value_part} [{status}]")

    lines.extend(["", "Сработавшие правила:"])
    hits = payload.get("rule_hits") or []
    if not hits:
        lines.append("  (нет)")
    for hit in hits:
        rule_id = hit.get("rule_id", "")
        severity = hit.get("severity", "")
        explanation = hit.get("explanation", "")
        lines.append(f"  • {rule_id} ({severity}): {explanation}")

    if payload.get("requires_review"):
        lines.extend(["", _REVIEW_NOTICE])
    return "\n".join(lines).strip()


def _render_sources(sources: list[str]) -> str:
    """Текст блока «Источники»; пустая строка — блок не показывается."""
    return "\n".join(f"• {source}" for source in sources if source)


def _format_years(age: int) -> str:
    """«1 год», «3 года», «11 лет». 0 — это младенец, а не «0 лет»."""
    if age < 1:
        return "менее 1 года"
    if age % 10 == 1 and age % 100 != 11:
        return f"{age} год"
    if age % 10 in (2, 3, 4) and age % 100 not in (12, 13, 14):
        return f"{age} года"
    return f"{age} лет"


def _patient_label(patient: dict[str, Any]) -> str:
    age = patient.get("age")
    age_part = "возраст неизвестен" if age is None else _format_years(age)
    name = patient.get("full_name") or patient.get("patient_id")
    return f"{name}, {age_part} ({patient.get('gender') or 'unknown'})"


def render_context(body: dict[str, Any]) -> str:
    """Панель «Контекст пациента» из ответа /recommend или SSE done; «—», если нечего показать.

    PII — только количество и типы: plaintext в метаданных нет и показывать его нельзя.
    """
    age = body.get("patient_age")
    age_source = body.get("age_source")
    sex = body.get("patient_sex")
    pii = body.get("pii_stats") or {}
    missing = body.get("rules_with_missing_sources") or []

    lines: list[str] = []
    if age is not None:
        note = {"fhir": " (EHR)", "text": " (по тексту, требует подтверждения)"}.get(age_source, "")
        lines.append(f"Возраст: {_format_years(age)}{note}")
    elif age_source == "none":
        lines.append("Возраст: неизвестен")
    if sex:
        lines.append(f"Пол: {sex}")

    if body.get("age_conflict"):
        lines.append("⚠ Возраст в EHR расходится с текстом. Использован EHR.")
    if body.get("expanded_search"):
        lines.append("⚠ Возраст неизвестен — поиск источников расширен на взрослые.")
    if pii.get("pii_masked_count", 0) > 0:
        types = ", ".join(pii.get("pii_types", {}))
        lines.append(f"🔒 Замаскировано PII: {pii['pii_masked_count']} ({types})")
    if missing:
        shown = ", ".join(missing[:_MISSING_SOURCES_SHOWN])
        rest = len(missing) - _MISSING_SOURCES_SHOWN
        more = f" и ещё {rest}" if rest > 0 else ""
        lines.append(f"⚠ Источник не найден для правил: {shown}{more}")

    return "\n".join(lines) if lines else "—"


def _format_stream_event(event: str, data: dict[str, Any]) -> str:
    if event == "step":
        return f"→ step: {data.get('node', '')}"
    if event == "token":
        return f"→ token: {str(data.get('text', '')).strip()}"
    if event == "done":
        return "→ done"
    if event == "error":
        return f"→ error: {_hide_urls(str(data.get('message', data)))}"
    return f"→ {event}: {data}"


class _WrappedLabel(QLabel):
    """QLabel с переносом, который layout не может обрезать по высоте."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setText(text)

    def setText(self, text: str) -> None:
        super().setText(text)
        self._fit_height()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_height()

    def _fit_height(self) -> None:
        # Сброс перед расчётом: heightForWidth не бывает меньше прежнего минимума.
        self.setMinimumHeight(0)
        self.setMinimumHeight(self.heightForWidth(self.width()))


class RecommendPanel(QWidget):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._busy = False

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Пациент"))
        self.patient_combo = QComboBox()
        self.patient_combo.addItem("Загрузка...", userData=None)
        layout.addWidget(self.patient_combo)
        self.patient_manual = QLineEdit(_UNKNOWN_PATIENT_ID)
        self.patient_manual.setPlaceholderText("UUID пациента")
        self.patient_manual.setVisible(False)
        layout.addWidget(self.patient_manual)

        layout.addWidget(QLabel("Текст"))
        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText("Жалобы, анамнез...")
        layout.addWidget(self.text_edit)

        buttons = QHBoxLayout()
        self.recommend_btn = QPushButton("Получить рекомендацию")
        self.stream_btn = QPushButton("Стримить")
        self.recommend_btn.clicked.connect(self._on_recommend_clicked)
        self.stream_btn.clicked.connect(self._on_stream_clicked)
        buttons.addWidget(self.recommend_btn)
        buttons.addWidget(self.stream_btn)
        buttons.addStretch()
        layout.addLayout(buttons)

        context_box = QGroupBox("Контекст пациента")
        # Не сжимается вместе с полями текста: иначе предупреждения обрезаются в небольшом окне.
        context_box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        context_layout = QVBoxLayout(context_box)
        self.context_label = _WrappedLabel(_CONTEXT_PLACEHOLDER)
        context_layout.addWidget(self.context_label)
        layout.addWidget(context_box)

        layout.addWidget(QLabel("Рекомендация"))
        self.summary_edit = QTextEdit()
        self.summary_edit.setReadOnly(True)
        layout.addWidget(self.summary_edit)

        self.sources_label = QLabel("Источники")
        layout.addWidget(self.sources_label)
        self.sources_edit = QTextEdit()
        self.sources_edit.setReadOnly(True)
        self.sources_edit.setMaximumHeight(90)
        layout.addWidget(self.sources_edit)
        self._show_sources([])

        layout.addWidget(QLabel("Лог стриминга"))
        self.stream_log = QTextEdit()
        self.stream_log.setReadOnly(True)
        layout.addWidget(self.stream_log)

        self.patient_combo.currentIndexChanged.connect(self._on_patient_changed)
        self.patient_manual.textChanged.connect(self._reset_context)
        # Без запущенного цикла (синхронное создание виджета) список не грузится.
        self._load_task: asyncio.Task[None] | None = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._load_task = loop.create_task(self._load_patients())

    async def _load_patients(self) -> None:
        try:
            patients = await self.api.list_patients()
        except Exception:  # noqa: BLE001 — UI: без реестра остаётся ручной ввод UUID
            patients = []
        self.patient_combo.clear()
        for patient in patients:
            self.patient_combo.addItem(_patient_label(patient), userData=patient["patient_id"])
        if not patients:
            self.patient_combo.addItem("Реестр недоступен", userData=None)
        self.patient_combo.addItem("Unknown (ввести UUID вручную)", userData=_MANUAL_PATIENT)

    def _on_patient_changed(self, _index: int) -> None:
        self.patient_manual.setVisible(self.patient_combo.currentData() == _MANUAL_PATIENT)
        self._reset_context()

    def _reset_context(self) -> None:
        """Контекст прошлого запроса не должен висеть рядом с другим пациентом."""
        self.context_label.setText(_CONTEXT_PLACEHOLDER)

    def _patient_id(self) -> str:
        data = self.patient_combo.currentData()
        if data == _MANUAL_PATIENT:
            return self.patient_manual.text().strip()
        return data or ""

    @asyncSlot()
    async def _on_recommend_clicked(self) -> None:
        await self._run_recommend()

    def _on_stream_clicked(self) -> None:
        asyncio.create_task(self._run_stream())

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.recommend_btn.setEnabled(not busy)
        self.stream_btn.setEnabled(not busy)
        # Иначе ответ по одному пациенту покажется под именем другого.
        self.patient_combo.setEnabled(not busy)
        self.patient_manual.setEnabled(not busy)

    def _inputs(self) -> tuple[str, str]:
        return self._patient_id(), self.text_edit.toPlainText().strip()

    def _show_sources(self, sources: list[str]) -> None:
        text = _render_sources(sources)
        self.sources_edit.setPlainText(text)
        self.sources_label.setVisible(bool(text))
        self.sources_edit.setVisible(bool(text))

    async def _run_recommend(self) -> None:
        if self._busy:
            return
        self._reset_context()
        patient_id, text = self._inputs()
        if not patient_id or not text:
            self.summary_edit.setPlainText("Выберите пациента и укажите текст жалоб.")
            return
        self._set_busy(True)
        self.summary_edit.setPlainText("Запрос рекомендации...")
        self._show_sources([])
        try:
            payload = await self.api.recommend(patient_id, text)
            self.context_label.setText(render_context(payload))
            self.summary_edit.setPlainText(_format_recommendation(payload))
            self._show_sources(payload.get("sources") or [])
        except Exception as exc:  # noqa: BLE001 — UI: показать ошибку recommend, не ронять окно
            self.summary_edit.setPlainText(_format_error(exc))
        finally:
            self._set_busy(False)

    async def _run_stream(self) -> None:
        if self._busy:
            return
        self._reset_context()
        patient_id, text = self._inputs()
        if not patient_id or not text:
            self.stream_log.setPlainText("Выберите пациента и укажите текст жалоб.")
            return
        self._set_busy(True)
        self.stream_log.clear()
        # Иначе под новыми источниками остался бы текст прошлого запроса.
        self.summary_edit.clear()
        self._show_sources([])
        summary = ""
        try:
            async for item in self.api.stream_recommend(patient_id, text):
                event = str(item.get("event") or "message")
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                self.stream_log.append(_format_stream_event(event, data))
                if event == "token":
                    summary += str(data.get("text") or "")
                    self.summary_edit.setPlainText(summary)
                elif event == "done":
                    self.context_label.setText(render_context(data))
                    text = summary.strip()
                    hits = data.get("hits") or []
                    if hits:
                        lines = ["", "Правила:"]
                        for hit in hits:
                            rule_id = hit.get("rule_id", "")
                            severity = hit.get("severity", "")
                            explanation = hit.get("explanation", "")
                            lines.append(f"  • {rule_id} ({severity}): {explanation}")
                        text = f"{text}\n" + "\n".join(lines)
                    if data.get("requires_review"):
                        text = f"{text}\n\n{_REVIEW_NOTICE}"
                    self.summary_edit.setPlainText(text)
                    self._show_sources(data.get("sources") or [])
        except Exception as exc:  # noqa: BLE001 — UI: показать ошибку stream, не ронять окно
            message = _format_error(exc)
            self.summary_edit.setPlainText(message)
            self.stream_log.append(f"→ error: {message}")
        finally:
            self._set_busy(False)
