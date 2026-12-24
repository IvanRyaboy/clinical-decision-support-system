"""Панель статусов микросервисов."""

from __future__ import annotations

import asyncio

from PySide6.QtCore import QTimer
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from client.api import SERVICE_PORTS, CDSSApi

_OK_COLOR = "color: #2ecc71"
_DOWN_COLOR = "color: #95a5a6"
_REFRESH_MS = 15_000


class StatusPanel(QWidget):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._indicators: dict[str, QLabel] = {}
        self._refreshing = False

        layout = QVBoxLayout(self)
        for name in SERVICE_PORTS:
            row = QHBoxLayout()
            name_label = QLabel(name)
            indicator = QLabel("●")
            indicator.setStyleSheet(_DOWN_COLOR)
            row.addWidget(name_label)
            row.addStretch()
            row.addWidget(indicator)
            layout.addLayout(row)
            self._indicators[name] = indicator

        layout.addStretch()
        refresh_btn = QPushButton("Обновить")
        refresh_btn.clicked.connect(lambda: asyncio.create_task(self.refresh()))
        layout.addWidget(refresh_btn)
        self.logout_btn = QPushButton("Выйти")
        layout.addWidget(self.logout_btn)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(lambda: asyncio.create_task(self.refresh()))
        self._timer.start()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # show() может прийти до loop.run_forever(); откладываем refresh на тик Qt.
        QTimer.singleShot(0, lambda: asyncio.create_task(self.refresh()))

    async def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        try:
            statuses = await self.api.health_all()
        except Exception:  # noqa: BLE001 — health UI: любой сбой = все сервисы down
            statuses = {name: False for name in SERVICE_PORTS}
        finally:
            self._refreshing = False
        for name, indicator in self._indicators.items():
            ok = bool(statuses.get(name))
            indicator.setStyleSheet(_OK_COLOR if ok else _DOWN_COLOR)
