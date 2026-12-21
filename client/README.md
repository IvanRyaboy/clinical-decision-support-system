# Клиент CDSS

Десктоп-клиент на PySide6. Запускается на хосте, не в Docker.

## Запуск

Из корня репозитория:

```bash
python -m venv .venv
source .venv/bin/activate  # или .venv\Scripts\activate на Windows
pip install -e ".[client]"
python -m client.main
```

Перед запуском должен работать бэкенд:

```bash
docker compose up -d
```

Клиент ходит на такие порты хоста:

| Сервис        | Порт |
|---------------|------|
| gateway       | 8000 |
| extraction    | 8001 |
| rules         | 8002 |
| retrieval     | 8003 |
| terminology   | 8004 |
| ehr_connector | 8005 |
| audit         | 8006 |
| policy        | 8007 |
| identity      | 8008 |

Рекомендации идут через gateway (`POST /recommend`, `GET /recommend/stream`).
Журнал аудита читается напрямую с `http://localhost:8006/events`.

## Если клиент не видит gateway

1. Проверьте, что контейнеры запущены: `docker compose ps`.
2. Gateway должен отвечать: `curl http://localhost:8000/health`.
3. Если порт занят или контейнер перезапускается, смотрите логи: `docker compose logs gateway`.
4. После первого `up` примените миграции, иначе audit может отдавать ошибки при записи событий:
   `docker compose run --rm gateway alembic upgrade head`.
