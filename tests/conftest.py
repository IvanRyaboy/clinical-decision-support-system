import os

import pytest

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


@pytest.fixture
def no_real_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Страховка: любой настоящий запрос к модели (api.deepseek.com) падает с ошибкой.

    TestModel/FunctionModel этот флаг не проверяют, так что оффлайн-тесты работают.
    """
    from pydantic_ai import models

    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)
