import os
from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt

# Settings() требует URL соседних сервисов; без .env (CI) подставляем заглушки.
# Реальные переменные окружения и .env имеют приоритет (setdefault их не трогает).
_REQUIRED_ENV = {
    "POSTGRES_URL": "postgresql+asyncpg://cdss:cdss@localhost:5432/cdss",
    "QDRANT_URL": "http://localhost:6333",
    "EXTRACTION_URL": "http://localhost:8001",
    "RULES_URL": "http://localhost:8002",
    "RETRIEVAL_URL": "http://localhost:8003",
    "TERMINOLOGY_URL": "http://localhost:8004",
    "EHR_URL": "http://localhost:8005",
    "AUDIT_URL": "http://localhost:8006",
    "POLICY_URL": "http://localhost:8007",
    "IDENTITY_URL": "http://localhost:8008",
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
