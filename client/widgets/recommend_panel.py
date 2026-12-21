"""Панель запроса рекомендации и SSE-стрима."""

from __future__ import annotations

import asyncio
from typing import Any

from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot

from client.api import CDSSApi

_DEFAULT_PATIENT_ID = "00000000-0000-0000-0000-000000000001"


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

    sources = payload.get("sources") or []
    if sources:
        lines.extend(["", "Источники:"])
        for source in sources:
            lines.append(f"  • {source}")

    if payload.get("requires_review"):
        lines.extend(["", "Требуется проверка врачом."])
    return "\n".join(lines).strip()


def _format_stream_event(event: str, data: dict[str, Any]) -> str:
    if event == "step":
        return f"→ step: {data.get('node', '')}"
    if event == "token":
        return f"→ token: {str(data.get('text', '')).strip()}"
    if event == "done":
        return "→ done"
    if event == "error":
        return f"→ error: {data.get('message', data)}"
    return f"→ {event}: {data}"


class RecommendPanel(QWidget):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._busy = False

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("patient_id"))
        self.patient_id_edit = QLineEdit(_DEFAULT_PATIENT_ID)
        layout.addWidget(self.patient_id_edit)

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

        layout.addWidget(QLabel("Рекомендация"))
        self.summary_edit = QTextEdit()
        self.summary_edit.setReadOnly(True)
        layout.addWidget(self.summary_edit)

        layout.addWidget(QLabel("Лог стриминга"))
        self.stream_log = QTextEdit()
        self.stream_log.setReadOnly(True)
        layout.addWidget(self.stream_log)

    @asyncSlot()
    async def _on_recommend_clicked(self) -> None:
        await self._run_recommend()

    def _on_stream_clicked(self) -> None:
        asyncio.create_task(self._run_stream())

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.recommend_btn.setEnabled(not busy)
        self.stream_btn.setEnabled(not busy)

    def _inputs(self) -> tuple[str, str]:
        return self.patient_id_edit.text().strip(), self.text_edit.toPlainText().strip()

    async def _run_recommend(self) -> None:
        if self._busy:
            return
        patient_id, text = self._inputs()
        if not patient_id or not text:
            self.summary_edit.setPlainText("Укажите patient_id и текст жалоб.")
            return
        self._set_busy(True)
        self.summary_edit.setPlainText("Запрос рекомендации...")
        try:
            payload = await self.api.recommend(patient_id, text)
            self.summary_edit.setPlainText(_format_recommendation(payload))
        except Exception as exc:
            self.summary_edit.setPlainText(f"Ошибка запроса: {exc}")
        finally:
            self._set_busy(False)

    async def _run_stream(self) -> None:
        if self._busy:
            return
        patient_id, text = self._inputs()
        if not patient_id or not text:
            self.stream_log.setPlainText("Укажите patient_id и текст жалоб.")
            return
        self._set_busy(True)
        self.stream_log.clear()
        try:
            async for item in self.api.stream_recommend(patient_id, text):
                event = str(item.get("event") or "message")
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                self.stream_log.append(_format_stream_event(event, data))
        except Exception as exc:
            self.stream_log.append(f"→ error: {exc}")
        finally:
            self._set_busy(False)
