"""Точка входа десктоп-клиента CDSS: python -m client.main."""

from __future__ import annotations

import asyncio
import signal
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMenuBar,
    QSplitter,
    QTabWidget,
)
from qasync import QEventLoop, asyncSlot

from client.api import CDSSApi
from client.widgets.audit_panel import AuditPanel
from client.widgets.recommend_panel import RecommendPanel
from client.widgets.status_panel import StatusPanel


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.api = CDSSApi()
        self._closing = False
        self._api_closed = False

        self.setWindowTitle("CDSS — Система поддержки врачебных решений")
        self.resize(1200, 800)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.status_panel = StatusPanel(self.api)
        splitter.addWidget(self.status_panel)

        tabs = QTabWidget()
        self.recommend_panel = RecommendPanel(self.api)
        self.audit_panel = AuditPanel(self.api)
        tabs.addTab(self.recommend_panel, "Рекомендация")
        tabs.addTab(self.audit_panel, "Аудит")
        tabs.addTab(QLabel("CDSS v0.1.0"), "О системе")
        splitter.addWidget(tabs)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 940])
        self.setCentralWidget(splitter)

        menu_bar: QMenuBar = self.menuBar()
        menu_bar.setNativeMenuBar(False)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._api_closed:
            event.accept()
            return
        event.ignore()
        if not self._closing:
            self._closing = True
            self.close_from_ui()

    async def on_close(self) -> None:
        await self.api.close()

    @asyncSlot()
    async def close_from_ui(self) -> None:
        """Qt-слот: закрывает HTTP-клиент и завершает приложение."""
        await self.on_close()
        self._api_closed = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def main() -> None:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    window = MainWindow()
    window.show()

    # Qt на Windows не отдаёт SIGINT в Python, пока крутится event loop.
    signal_timer = QTimer()
    signal_timer.start(200)
    signal_timer.timeout.connect(lambda: None)

    def _handle_sigint(*_args: object) -> None:
        window.close()

    signal.signal(signal.SIGINT, _handle_sigint)

    try:
        with loop:
            loop.run_forever()
    except KeyboardInterrupt:
        window.close()
        if not loop.is_closed():
            loop.run_until_complete(window.on_close())


if __name__ == "__main__":
    main()
