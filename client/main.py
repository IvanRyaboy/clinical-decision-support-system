"""Точка входа десктоп-клиента CDSS: python -m client.main."""

from __future__ import annotations

import asyncio
import signal
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QMainWindow,
    QMenuBar,
    QMessageBox,
    QSplitter,
    QTabWidget,
)
from qasync import QEventLoop, asyncSlot

from client.api import CDSSApi
from client.widgets.audit_panel import AuditPanel
from client.widgets.login_dialog import LoginDialog
from client.widgets.recommend_panel import RecommendPanel
from client.widgets.status_panel import StatusPanel

_KEYRING_SERVICE = "cdss"
_KEYRING_USER = "jwt"


def load_saved_token() -> str | None:
    try:
        import keyring

        token = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USER)
        return token or None
    except Exception:  # noqa: BLE001 — keyring: бэкенды ОС бросают разные типы
        return None


def save_token(token: str) -> None:
    try:
        import keyring

        keyring.set_password(_KEYRING_SERVICE, _KEYRING_USER, token)
    except Exception:  # noqa: BLE001 — keyring: сохранение токена не должно ронять UI
        return


def delete_saved_token() -> None:
    try:
        import keyring

        keyring.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
    except Exception:  # noqa: BLE001 — keyring: удаление токена не должно ронять UI
        return


async def exec_dialog(dialog: QDialog) -> int:
    """Показывает QDialog без блокировки asyncio-цикла qasync."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[int] = loop.create_future()

    def _finished(code: int) -> None:
        if not future.done():
            future.set_result(int(code))

    dialog.finished.connect(_finished)
    dialog.setModal(True)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    return await future


class MainWindow(QMainWindow):
    def __init__(self, api: CDSSApi) -> None:
        super().__init__()
        self.api = api
        self._closing = False
        self._api_closed = False
        self.quit_on_close = True
        self._unauthorized_pending = False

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
        self.status_panel.logout_btn.clicked.connect(self._on_logout_clicked)
        self.api.set_on_unauthorized(self.handle_unauthorized)

    def closeEvent(self, event: QCloseEvent) -> None:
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
        """Qt-слот: закрывает окно; HTTP-клиент закрывается при выходе из приложения."""
        self._api_closed = True
        self.close()
        if self.quit_on_close:
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def _on_logout_clicked(self) -> None:
        self.api.set_token(None)
        delete_saved_token()
        self.quit_on_close = True
        self.close()

    def handle_unauthorized(self) -> None:
        if self._unauthorized_pending:
            return
        self._unauthorized_pending = True
        QTimer.singleShot(0, self._show_unauthorized)

    def _show_unauthorized(self) -> None:
        QMessageBox.warning(
            self,
            "CDSS",
            "Сессия истекла, требуется повторный вход",
        )
        self.api.set_token(None)
        delete_saved_token()
        self.quit_on_close = False
        self.close()


async def ensure_session(api: CDSSApi) -> bool:
    token = load_saved_token()
    if token:
        api.set_token(token)
        try:
            await api.me()
            return True
        except Exception:  # noqa: BLE001 — любой сбой /auth/me → повторный логин
            api.set_token(None)
            delete_saved_token()

    dialog = LoginDialog(api)
    result = await exec_dialog(dialog)
    if result != QDialog.DialogCode.Accepted:
        return False
    saved = api.token
    if saved:
        save_token(saved)
        return True
    return False


def main() -> None:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    # Иначе закрытие LoginDialog считается закрытием последнего окна и Qt завершает процесс
    # до того, как успевает открыться MainWindow.
    app.setQuitOnLastWindowClosed(False)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    api = CDSSApi()
    window_holder: dict[str, MainWindow | None] = {"window": None}

    async def show_main() -> None:
        window = MainWindow(api)
        window_holder["window"] = window

        original_handle = window.handle_unauthorized

        def _handle_unauthorized() -> None:
            original_handle()

            async def _relogin() -> None:
                # Дождаться закрытия окна после сообщения о 401.
                while window.isVisible():
                    await asyncio.sleep(0.05)
                ok = await ensure_session(api)
                if not ok:
                    app.quit()
                    return
                await show_main()

            asyncio.create_task(_relogin())

        window.handle_unauthorized = _handle_unauthorized  # type: ignore[method-assign]
        api.set_on_unauthorized(window.handle_unauthorized)
        window.show()

    async def bootstrap() -> None:
        ok = await ensure_session(api)
        if not ok:
            await api.close()
            app.quit()
            return
        await show_main()

    # Qt на Windows не отдаёт SIGINT в Python, пока крутится event loop.
    signal_timer = QTimer()
    signal_timer.start(200)
    signal_timer.timeout.connect(lambda: None)

    def _handle_sigint(*_args: object) -> None:
        window = window_holder["window"]
        if window is not None:
            window.close()
        else:
            app.quit()

    signal.signal(signal.SIGINT, _handle_sigint)

    try:
        with loop:
            loop.create_task(bootstrap())
            loop.run_forever()
    except KeyboardInterrupt:
        window = window_holder["window"]
        if window is not None:
            window.close()
    finally:
        if not loop.is_closed():
            loop.run_until_complete(api.close())


if __name__ == "__main__":
    main()
