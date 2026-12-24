"""identity: закрытая регистрация и CLI create_user (без БД)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from services.identity.app import main as identity
from services.identity.app.models import AppUser
from services.identity.scripts.create_user import UserExistsError, create_user, parse_args
from shared.db import get_session
from shared.settings import Settings, settings

PASSWORD = "S3cret-pass!"


class _Result:
    def __init__(self, users: list[AppUser]) -> None:
        self._users = users

    def first(self) -> AppUser | None:
        return self._users[0] if self._users else None


class _Session:
    """Только то, что нужно register/login/create_user: поиск по email и commit."""

    def __init__(self) -> None:
        self.users: list[AppUser] = []
        self._pending: list[AppUser] = []

    async def exec(self, statement: Any) -> _Result:
        (email,) = statement.compile().params.values()
        return _Result([user for user in self.users if user.email == email])

    def add(self, user: AppUser) -> None:
        self._pending.append(user)

    async def commit(self) -> None:
        self.users += self._pending
        self._pending = []

    async def refresh(self, user: AppUser) -> None:
        del user


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    fake = _Session()
    monkeypatch.setitem(identity.app.dependency_overrides, get_session, lambda: fake)
    return fake


@pytest.fixture
async def client(session: _Session) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=identity.app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client


async def test_register_disabled_by_default(
    client: AsyncClient, session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert Settings.model_fields["allow_registration"].default is False
    monkeypatch.setattr(settings, "allow_registration", False)
    log = MagicMock()
    monkeypatch.setattr(identity, "log", log)

    response = await client.post(
        "/auth/register", json={"email": "Intruder@Clinic.by", "password": PASSWORD}
    )

    assert response.status_code == 403
    assert "create_user.py" in response.json()["detail"]
    assert session.users == []
    # В лог — только домен, не адрес.
    log.warning.assert_called_once_with("registration_blocked", email_domain="clinic.by")


async def test_register_enabled(
    client: AsyncClient, session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "allow_registration", True)
    response = await client.post(
        "/auth/register", json={"email": "doc@clinic.by", "password": PASSWORD}
    )
    assert response.status_code == 201
    assert response.json()["access_token"]
    assert [user.email for user in session.users] == ["doc@clinic.by"]


async def test_login_works_when_registration_disabled(
    client: AsyncClient, session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "allow_registration", False)
    user = await create_user(session, " Doctor@Clinic.by ", PASSWORD, "Иванов И.И.")
    assert (user.email, user.full_name, user.is_active) == ("doctor@clinic.by", "Иванов И.И.", True)
    assert user.hashed_password != PASSWORD

    response = await client.post(
        "/auth/login", json={"email": "Doctor@clinic.by", "password": PASSWORD}
    )

    assert response.status_code == 200
    assert response.json()["user_id"] == str(user.id)


async def test_create_user_rejects_duplicate(session: _Session) -> None:
    await create_user(session, "doc@clinic.by", PASSWORD)
    with pytest.raises(UserExistsError):
        await create_user(session, "DOC@clinic.by", PASSWORD)
    assert len(session.users) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--email", "doc@clinic.by", "--password", "short"],
        ["--email", "not-an-email", "--password", PASSWORD],
        ["--email", "doc@clinic.by"],
    ],
)
def test_create_user_cli_rejects_bad_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args(argv)
