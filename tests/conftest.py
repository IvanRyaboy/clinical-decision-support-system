import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from jose import jwt

pytest_plugins = ["pytest_asyncio"]

# Settings() требует URL соседних сервисов; без .env (CI) подставляем заглушки.
# Реальные переменные окружения и .env имеют приоритет (setdefault их не трогает).
_REQUIRED_ENV = {
    "POSTGRES_URL": "postgresql+asyncpg://cdss:cdss@127.0.0.1:5432/cdss",
    "QDRANT_URL": "http://127.0.0.1:6333",
    "EXTRACTION_URL": "http://127.0.0.1:8001",
    "RULES_URL": "http://127.0.0.1:8002",
    "RETRIEVAL_URL": "http://127.0.0.1:8003",
    "TERMINOLOGY_URL": "http://127.0.0.1:8004",
    "EHR_URL": "http://127.0.0.1:8005",
    "AUDIT_URL": "http://127.0.0.1:8006",
    "POLICY_URL": "http://127.0.0.1:8007",
    "IDENTITY_URL": "http://127.0.0.1:8008",
}
for _name, _value in _REQUIRED_ENV.items():
    os.environ.setdefault(_name, _value)


def make_access_token(
    user_id: str = "user-1",
    email: str = "user@test.com",
    *,
    secret: str | None = None,
    ttl_hours: int = 1,
) -> str:
    from shared.settings import settings

    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "user_id": user_id,
        "email": email,
        "iat": now,
        "exp": now + timedelta(hours=ttl_hours),
    }
    return jwt.encode(payload, secret or settings.jwt_secret, algorithm="HS256")


def auth_headers(
    user_id: str = "user-1",
    email: str = "user@test.com",
) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_access_token(user_id, email)}"}


@pytest.fixture
def no_real_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Страховка: любой настоящий запрос к модели (api.deepseek.com) падает с ошибкой.

    TestModel/FunctionModel этот флаг не проверяют, так что оффлайн-тесты работают.
    """
    from pydantic_ai import models

    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """В gateway-образе нет пакета client — не собираем tests/client, чтобы pytest tests/ не падал."""
    del config
    parts = Path(collection_path).parts
    if "tests" in parts and "client" in parts:
        try:
            import client.api  # noqa: F401
        except ImportError:
            return True
    return None


def _identity_base_url() -> str:
    env_url = os.environ.get("IDENTITY_URL", "").rstrip("/")
    if env_url and "identity:" not in env_url:
        return env_url
    if Path("/.dockerenv").exists():
        return "http://identity:8008"
    return "http://127.0.0.1:8008"


@pytest.fixture(scope="session")
def token() -> str:
    """Один JWT на сессию: регистрация + логин в identity. Для integration_llm и фазы 7."""
    email = f"pytest-{uuid4().hex[:10]}@test.com"
    password = "verify123"
    identity = _identity_base_url()
    with httpx.Client(timeout=15.0) as client:
        register = client.post(
            f"{identity}/auth/register",
            json={"email": email, "password": password, "full_name": "Pytest"},
        )
        assert register.status_code in (200, 201), register.text[:200]
        login = client.post(
            f"{identity}/auth/login",
            json={"email": email, "password": password},
        )
        assert login.status_code == 200, login.text[:200]
        access_token = login.json().get("access_token")
        assert access_token
        return str(access_token)
