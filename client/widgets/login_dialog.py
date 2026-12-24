"""Диалоги входа и регистрации CDSS."""

from __future__ import annotations

import httpx
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from qasync import asyncSlot

from client.api import CDSSApi, UnauthorizedError


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, UnauthorizedError):
        return "Неверный email или пароль."
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 401:
            return "Неверный email или пароль."
        if status == 409:
            return "Этот email уже зарегистрирован."
        detail = ""
        try:
            payload = exc.response.json()
            if isinstance(payload, dict):
                detail = str(payload.get("detail") or "")
        except ValueError:
            detail = exc.response.text[:200]
        return detail or f"Ошибка сервера ({status})."
    if isinstance(exc, httpx.RequestError):
        return "Нет связи с сервером identity. Проверьте, что сервис запущен."
    return str(exc)


class RegisterDialog(QDialog):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self.setWindowTitle("CDSS — Регистрация")
        self.setModal(True)
        self.resize(360, 200)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.email_edit = QLineEdit()
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.full_name_edit = QLineEdit()
        form.addRow("Email", self.email_edit)
        form.addRow("Пароль", self.password_edit)
        form.addRow("Имя", self.full_name_edit)
        layout.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #c0392b")
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        self.register_btn = QPushButton("Зарегистрироваться")
        cancel_btn = QPushButton("Отмена")
        self.register_btn.clicked.connect(self._on_register_clicked)
        cancel_btn.clicked.connect(self.reject)
        self.password_edit.returnPressed.connect(self._on_register_clicked)
        buttons.addWidget(self.register_btn)
        buttons.addWidget(cancel_btn)
        layout.addLayout(buttons)

    def _on_register_clicked(self) -> None:
        self._submit()

    @asyncSlot()
    async def _submit(self) -> None:
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        full_name = self.full_name_edit.text().strip() or None
        if not email or not password:
            self.error_label.setText("Укажите email и пароль.")
            return
        self.register_btn.setEnabled(False)
        self.error_label.setText("")
        try:
            payload = await self.api.register(email, password, full_name)
            token = str(payload.get("access_token") or "")
            if not token:
                self.error_label.setText("Сервер не вернул токен.")
                return
            self.api.set_token(token)
            self.password_edit.clear()
            self.accept()
        except (UnauthorizedError, httpx.HTTPStatusError, httpx.RequestError) as exc:
            self.error_label.setText(_error_text(exc))
        except Exception as exc:  # noqa: BLE001 — UI: любая ошибка регистрации на форме
            self.error_label.setText(_error_text(exc))
        finally:
            self.password_edit.clear()
            self.register_btn.setEnabled(True)


class LoginDialog(QDialog):
    def __init__(self, api: CDSSApi, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self.setWindowTitle("CDSS — Вход")
        self.setModal(True)
        self.resize(360, 180)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.email_edit = QLineEdit()
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Email", self.email_edit)
        form.addRow("Пароль", self.password_edit)
        layout.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #c0392b")
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        self.login_btn = QPushButton("Войти")
        self.register_btn = QPushButton("Регистрация")
        self.login_btn.clicked.connect(self._on_login_clicked)
        self.register_btn.clicked.connect(self._on_register_clicked)
        self.password_edit.returnPressed.connect(self._on_login_clicked)
        buttons.addWidget(self.login_btn)
        buttons.addWidget(self.register_btn)
        layout.addLayout(buttons)

        self.email_edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_login_clicked(self) -> None:
        self._submit_login()

    @asyncSlot()
    async def _submit_login(self) -> None:
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        if not email or not password:
            self.error_label.setText("Укажите email и пароль.")
            return
        self.login_btn.setEnabled(False)
        self.error_label.setText("")
        try:
            payload = await self.api.login(email, password)
            token = str(payload.get("access_token") or "")
            if not token:
                self.error_label.setText("Сервер не вернул токен.")
                return
            self.api.set_token(token)
            self.accept()
        except (UnauthorizedError, httpx.HTTPStatusError, httpx.RequestError) as exc:
            self.error_label.setText(_error_text(exc))
        except Exception as exc:  # noqa: BLE001 — UI: любая ошибка входа на форме
            self.error_label.setText(_error_text(exc))
        finally:
            self.password_edit.clear()
            self.login_btn.setEnabled(True)

    def _on_register_clicked(self) -> None:
        dialog = RegisterDialog(self.api, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.accept()
