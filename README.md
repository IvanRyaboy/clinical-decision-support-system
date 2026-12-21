# CDSS — диагностическая система поддержки врачебных решений

Десктоп-клиент на PySide6 (нативный процесс на хосте) и бэкенд из микросервисов в Docker Desktop.
Python 3.11+.

## Быстрый старт

```bash
cp .env.example .env
docker compose up --build -d
curl http://localhost:8000/health
```

В PowerShell: `Copy-Item .env.example .env`.

Локальная LLM (опционально): `docker compose --profile local-llm up -d`.

## Проверка

```bash
curl http://localhost:8000/health   # gateway
curl http://localhost:8001/health   # extraction
curl http://localhost:8002/health   # rules
curl http://localhost:8003/health   # retrieval
curl http://localhost:8004/health   # terminology
curl http://localhost:8005/health   # ehr_connector
curl http://localhost:8006/health   # audit
curl http://localhost:8007/health   # policy
curl http://localhost:8008/health   # identity
```

Ожидаемый ответ: `{"service":"<name>","status":"ok","checks":{},"version":"0.1.0"}`.

Состояние инфраструктуры: `docker compose ps` (postgres и qdrant должны быть `healthy`).

## Структура проекта

- `shared/` — общий код сервисов: настройки (`settings.py`), схемы (`schemas.py`), HTTP-клиент с retry (`clients.py`).
- `services/` — микросервисы (FastAPI), по одному на папку: gateway, extraction, rules, retrieval,
  terminology, ehr_connector, audit, policy, identity.
- `client/` — десктоп-клиент на PySide6 (`pip install -e ".[client]"`).
- `data/` — локальные данные.
- `scripts/` — вспомогательные скрипты.
- `Dockerfile` — единый образ для всех сервисов; `docker-compose.yml` — запуск сервисов, postgres и qdrant.
