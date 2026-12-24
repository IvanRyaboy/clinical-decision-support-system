"""Панель журнала аудита."""

from __future__ import annotations

import asyncio
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QHeaderView,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from client.api import APIError, CDSSApi, UnauthorizedError

_COLUMNS = ["id", "timestamp", "actor_id", "service", "action", "hash[:12]"]
_REFRESH_MS = 30_000


class AuditPanel(QWidget):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._refreshing = False

        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)

        refresh_btn = QPushButton("Обновить")
        refresh_btn.clicked.connect(lambda: asyncio.create_task(self.refresh()))
        layout.addWidget(refresh_btn)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(lambda: asyncio.create_task(self.refresh()))
        self._timer.start()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, lambda: asyncio.create_task(self.refresh()))

    def _fill_table(self, events: list[dict[str, Any]]) -> None:
        self.table.setRowCount(len(events))
        for row, event in enumerate(events):
            values = [
                str(event.get("id", "")),
                str(event.get("timestamp", "")),
                str(event.get("actor_id", "")),
                str(event.get("service", "")),
                str(event.get("action", "")),
                str(event.get("hash", ""))[:12],
            ]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))

    async def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        try:
            events = await self.api.get_audit_events(50)
            self._fill_table(events)
        except UnauthorizedError:
            self._show_error("Сессия истекла. Войдите снова.")
        except APIError as exc:
            self._show_error(f"Ошибка загрузки аудита: {exc.detail}")
        except Exception as exc:  # noqa: BLE001 — UI: показать ошибку, не ронять окно
            self._show_error(f"Ошибка: {exc}")
        finally:
            self._refreshing = False

    def _show_error(self, message: str) -> None:
        self.table.setRowCount(1)
        self.table.setItem(0, 0, QTableWidgetItem(message))
        for col in range(1, len(_COLUMNS)):
            self.table.setItem(0, col, QTableWidgetItem(""))
