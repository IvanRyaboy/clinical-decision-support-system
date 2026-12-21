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

### Миграции БД

После первого `up` (и после появления новых миграций) один раз применить миграции Alembic:

```bash
docker compose run --rm gateway alembic upgrade head
```

Миграции написаны вручную (SQL через `op.execute()`), лежат в `migrations/versions/`.
Без них `audit` и `identity` не смогут работать с таблицами (`/health` у них покажет `ok` и без таблиц —
проверяется только `SELECT 1`).

Локальная LLM (опционально): `docker compose --profile local-llm up -d`.

## Клиент

Десктоп-клиент запускается на хосте (не в Docker) из корня репозитория:

```bash
python -m venv .venv
source .venv/bin/activate  # или .venv\Scripts\activate на Windows
pip install -e ".[client]"
python -m client.main
```

Клиенту нужны поднятые сервисы на портах 8000–8008 (gateway, extraction, rules, retrieval,
terminology, ehr_connector, audit, policy, identity). Если окно открылось, но индикаторы серые
или запросы падают, проверьте `docker compose ps` и `curl http://localhost:8000/health`.
Подробности — в `client/README.md`.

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

- `shared/` — общий код сервисов: настройки (`settings.py`), схемы (`schemas.py`), HTTP-клиент с retry (`clients.py`),
  JSON-логирование structlog (`logging.py`), async-подключение к БД (`db.py`).
- `migrations/`, `alembic.ini` — миграции Alembic (audit_event, app_user, role, user_role).
- `services/` — микросервисы (FastAPI), по одному на папку: gateway, extraction, rules, retrieval,
  terminology, ehr_connector, audit, policy, identity.
- `client/` — десктоп-клиент на PySide6 (`pip install -e ".[client]"`).
- `data/` — локальные данные.
- `scripts/` — вспомогательные скрипты.
- `Dockerfile` — единый образ для всех сервисов; `docker-compose.yml` — запуск сервисов, postgres и qdrant.
