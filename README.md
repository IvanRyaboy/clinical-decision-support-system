# CDSS — диагностическая система поддержки врачебных решений

Десктоп-клиент на PySide6 (нативный процесс на хосте) и бэкенд из микросервисов в Docker Desktop.
Python 3.11+. Backend в Docker собран на 3.11. Скрипты на хосте (`scripts/verify.py`, клиент) запускайте из `.venv`: системный Python без зависимостей проекта не подходит. Проверено на Python 3.11–3.13; на 3.14 используйте `.venv`.

## Быстрый старт

```bash
cp .env.example .env
docker compose up --build -d
curl http://127.0.0.1:8000/health
```

В PowerShell: `Copy-Item .env.example .env`.

Если `.env` создан раньше v0.10.6, добавьте в него `ALLOW_REGISTRATION=true` (dev) и выполните
`docker compose up -d`: без этой переменной регистрация закрыта (см. «Production hardening»).

### Миграции БД

После первого `up` (и после появления новых миграций) один раз применить миграции Alembic:

```bash
docker compose run --rm gateway alembic upgrade head
```

Миграции написаны вручную (SQL через `op.execute()`), лежат в `migrations/versions/`.
Без них `audit` и `identity` не смогут работать с таблицами (`/health` у них покажет `ok` и без таблиц —
проверяется только `SELECT 1`).

## Extraction: stub vs DeepSeek

Сервис `extraction` (`:8001`) работает в одном из двух режимов, переключатель — `EXTRACTION_MODE`:

- **`stub`** (по умолчанию) — два захардкоженных факта, модель `stub-extraction`. Работает без
  API-ключа, нужен для dev.
- **`llm`** — реальное извлечение фактов моделью через DeepSeek API.

Включить LLM-режим: в `.env` задать `DEEPSEEK_API_KEY=sk-...` и `EXTRACTION_MODE=llm`, затем
`docker compose up -d extraction`. Если образ собран до появления `pydantic-ai`
(в логах `No module named 'pydantic_ai'`) — сначала `docker compose build extraction`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DEEPSEEK_API_KEY` | — | ключ API (обязателен в режиме `llm`) |
| `LLM_MODEL` | `deepseek-flash` | имя модели |
| `LLM_BASE_URL` | `https://api.deepseek.com` | endpoint OpenAI-совместимого API |
| `LLM_TIMEOUT_SECONDS` | `30` | общий лимит на вызов модели |
| `EXTRACTION_MODE` | `stub` | `stub` или `llm` |

- **Локальные LLM (Ollama, llama.cpp, vLLM) не используются** — все вызовы идут в облако
  (см. «LLM provider»).
- Реализация — `pydantic-ai` (`services/extraction/app/agent.py`): ответ модели валидируется по
  схеме `FactList`; `code`/`code_system` извлекатель не заполняет (это работа terminology),
  `source_span` вычисляется по `evidence_quote`, а не берётся у модели.
- **Thinking mode отключён.** У deepseek-flash он включён по умолчанию, а structured output через
  tool-calling в нём нестабилен (модель отвечает прозой, pydantic-ai уходит в retry). Рабочий
  способ — `ModelSettings(extra_body={"thinking": {"type": "disabled"}})`: pydantic-ai передаёт
  `extra_body` в тело запроса как есть. Унифицированный `ModelSettings(thinking=False)` не
  подходит — он превращается в `reasoning_effort="none"`. Проверка: `python scripts/smoke_llm.py`
  (на локальной заглушке, без ключа) и `python scripts/smoke_llm.py --real` (3 реальных вызова;
  каждый должен сделать ровно один запрос к модели, `requests=1`).
- `DeepSeekProvider` из pydantic-ai не принимает `base_url`, поэтому используется `OpenAIProvider`
  с профилем модели DeepSeek — так `LLM_BASE_URL` работает (например, для прокси-шлюза).
- Коды ответа в режиме `llm`: пустой `DEEPSEEK_API_KEY` → `503`; ошибка/таймаут провайдера
  (в т.ч. неверный ключ) → `502` с текстом ошибки; gateway на оба случая отвечает 5xx.
  `/health` без ключа: `status="degraded"`, `checks.deepseek_key=false`.
- Цена (ориентировочно): ~1–2 ¥ за 1M входных и 4–8 ¥ за 1M выходных токенов. Расход виден в поле
  `usage` ответа `/extract`.
- Известные ограничения: ответы модели недетерминированы (`temperature=0` снижает, но не
  исключает разброс); при пустом тексте фактов нет и модель не вызывается (это корректно);
  текст пациента уходит во внешнее облако. Gateway маскирует в нём PII (см. «PII masking»).
  Прямой вызов `POST /extract` требует Bearer JWT и PII не маскирует.

## PII masking (фаза 11a)

**Причина.** Врач пишет в заметке ФИО, телефон, год рождения. Без маскирования всё это уходит в
облачную LLM (DeepSeek, прокси Azati) — это нарушение врачебной тайны (152-ФЗ / GDPR).

**Где.** Только gateway: `POST /recommend` и `POST /recommend/stream` маскируют текст на входе, до
запуска графа. `node_extract` маскирует сам, только если граф вызван без `masked_text`.
Модуль — `services/gateway/app/pii.py`.

| state | содержимое |
|---|---|
| `input_text` | оригинал заметки; нужен retrieval (локальный, в облако не ходит) |
| `masked_text` | то, что получает extraction и LLM |
| `pii_stats` | `{pii_masked_count, pii_types}` |

`facts[*].evidence_quote` и `source_span` относятся к `masked_text`, а не к оригиналу. Оригинал
врач видит в поле ввода клиента. Generate исходного текста не получает вообще.

| placeholder | что маскируется |
|---|---|
| `<PERSON>` | ФИО с отчеством (в том числе строчными и прописными), фамилия с инициалами (до и после), «имя фамилия», «фамилия имя» (по списку имён), фамилия после «пациент» / «больной» / «ФИО» |
| `<PHONE>` | форматы BY и RU, международный с `+`, городской `123-45-67`, номер после «тел.» |
| `<EMAIL>` | адрес электронной почты |
| `<ID>` | СНИЛС, паспорт РФ и РБ, личный (идентификационный) номер РБ |
| `<DOB>` | дата или год с меткой: «г.р.», «года рождения», «родился», «дата рождения», «д.р.» |

**Не маскируются** возраст («5 лет»), пол, симптомы, препараты, диагнозы (включая эпонимы вроде
«болезнь Боткина»), дозы и даты без метки рождения.

- Presidio: `PatternRecognizer` и `AnonymizerEngine`, без `AnalyzerEngine` и spaCy-моделей.
  `IGNORECASE`, включённый в Presidio по умолчанию, отключён: с ним любые три слова похожи на ФИО.
- Без учёта регистра ищется только ФИО с отчеством: «слово + имя из списка + отчество» или
  «два слова + отчество на -ович/-евич». Женские «-овна/-ична» без имени из списка не считаются:
  так кончаются и обычные слова («неровна», «типична»).
- Без отчества заглавные обязательны, поэтому «принимает парацетамол давно» не маскируется.
- Фамилии на -енко/-ук/-юк распознаются в тех же сочетаниях, что и -ов/-ин. Фамилии на
  -ко/-ич/-ых/-их — только рядом с именем из списка («Бойко Иван», «Иван Бойко») или после «Имя
  Отчество»: так кончаются и обычные слова («Только», «Сухих»).
- Пересекающиеся находки объединяются в одну маску.
- Audit `recommendation_completed`: только `pii_stats`, без plaintext. Лог gateway: `pii_masked`
  (`pii_masked_count`, `pii_types`, `original_len`, `masked_len`).
- **Fail-closed:** если Presidio упал при `PII_MASKING_ENABLED=true`, `/recommend` и
  `/recommend/stream` отвечают `503` (обычный HTTP-ответ, не SSE), текст в extraction и LLM не
  отправляется. В логе — warning `pii_masking_failed` (только класс исключения) и error
  `pii_masking_blocked_request`. Audit-событие для заблокированного запроса не пишется.
- **Клиент** при `503` показывает понятное сообщение; при других ошибках — статус и `detail` из
  JSON-ответа, без URL запроса.
- **Логи:** текст заметки передаётся только в body. Access-лог uvicorn отключён, а middleware
  gateway пишет `path` без query string.
- `PII_MASKING_ENABLED=true|false` (по умолчанию `true`). `false` — только для отладки на
  синтетике; в stats будет `disabled: true`. После смены значения:
  `docker compose up -d gateway`.
- После обновления с предыдущей версии нужен `docker compose build`: новые зависимости.

### Ограничения фазы 11a

- Regex покрывает типовые записи, но не все. Не маскируются: одиночное имя («Иван жалуется»: без
  ложных срабатываний сложно, отложено) или фамилия без метки, «Фамилия Имя» с редким именем или
  фамилией без типового окончания («Мельник Иван»), имя в косвенном падеже без отчества, ФИО без
  отчества строчными или прописными, «имя отчество» строчными, женское ФИО строчными с редким
  именем, один инициал («Петров А.»).
- Качество на реальных заметках не измерено: это фаза 11a-validation (20–50 обезличенных заметок).
- Возможны ложные срабатывания на два слова с заглавной, если второе похоже на фамилию.
- Адрес, место работы, номер полиса и номер медкарты не маскируются (адрес сложно отделить без
  ложных срабатываний на анамнез).
- Год рождения маскируется вместе с меткой, поэтому возраст по нему не вычисляется. Для пациента
  вне EHR возраст указывайте числом («61 год»).
- `masked_text` не сохраняется в audit. Если нужно доказывать, что именно ушло в LLM, — фаза 11b.

## API рекомендаций

Текст заметки принимается только в JSON body, чтобы не попадать в URL, а с ним — в логи reverse
proxy и APM и в сообщения об ошибках.

```
POST /recommend
POST /recommend/stream
Content-Type: application/json
Authorization: Bearer <jwt>

{"patient_id": "<uuid>", "text": "<заметка>"}
```

| Ответ | Когда |
|---|---|
| `200` | `/recommend` — JSON; `/recommend/stream` — `text/event-stream` (`step`, `token`, `done`, `error`) |
| `401` | нет токена или он недействителен |
| `422` | некорректное тело запроса |
| `502` | только `/recommend`: сбой extraction (в stream такой сбой приходит событием `error`) |
| `503` | PII-маскирование не сработало; стрим не открывается |

**Breaking change (v0.10.2):** `GET /recommend/stream` и legacy `GET /recommend` удалены (`405`).

## LLM provider + canonical entities

### LLM provider

- По умолчанию в `.env.example`: `LLM_BASE_URL=https://api.deepseek.com` (прямой DeepSeek API).
- **Сейчас в рабочем `.env` используется прокси** `LLM_BASE_URL=https://llm.azati.ai/v1`:
  прокси Azati, ключ в `DEEPSEEK_API_KEY` — **от прокси, не от DeepSeek**. Текст пациента в этом
  случае проходит через прокси.
- Проверить ключ: запрос списка моделей должен вернуть `200`. Переменные из `.env` в shell сами не
  попадают — задайте их перед вызовом.

```bash
curl -i "$LLM_BASE_URL/models" -H "Authorization: Bearer $DEEPSEEK_API_KEY"
```

```powershell
curl.exe -i "$env:LLM_BASE_URL/models" -H "Authorization: Bearer $env:DEEPSEEK_API_KEY"
```

### Canonical entities

**Проблема.** LLM называет одно и то же по-разному («АД» / «артериальное давление»), а один факт
может вернуть дважды под разными именами.

**Решение.** Постобработка `services/extraction/app/canonical.py` (в режимах `stub` и `llm`):

- `entity` — имя как вернул экстрактор (в нижнем регистре), только для трассировки;
- `canonical_entity` — имя из alias-словаря `CANONICAL_MAP`, для логики;
- `id` — идентификатор факта в пределах ответа;
- `duplicate_of` — `id` основного факта. Дубль — совпадение `canonical_entity`, `source_span` и
  `assertion_status`; основным остаётся факт с большей `confidence`. Дубли **не удаляются** из
  ответа.

**Правила (фаза 8) ДОЛЖНЫ писаться на `canonical_entity`, НЕ на `entity`**, и пропускать факты с
`duplicate_of != null`.

| canonical_entity | raw aliases |
|---|---|
| `cough` | кашель |
| `fever` | лихорадка, повышенная температура, лихорадит, температурит, febrile, fever_symptom |
| `fever_duration_days` | длительность лихорадки, длительность температуры, fever duration; «лихорадит» / «температурит» с `value` в днях |
| `cough_duration_days` | длительность кашля, cough duration; «кашляет» с `value` в днях |
| `headache` | головная боль |
| `dyspnea` | одышка |
| `chest_pain` | боль в груди |
| `nausea` | тошнота |
| `vomiting` | рвота |
| `confusion` | спутанность, спутанность сознания, нарушение сознания, дезориентация, оглушение, сопор, confusion, altered mental status |
| `blood_pressure` | ад, артериальное давление, давление |
| `heart_rate` | чсс, пульс, частота сердечных сокращений |
| `body_temperature` | температура, температура тела |
| `oxygen_saturation` | spo2, сатурация |
| `respiratory_rate` | чдд, чд, частота дыхания, частота дыхательных движений, rr, respiratory rate |
| `hemoglobin` | гемоглобин, hgb |
| `creatinine` | креатинин |
| `esr` | соэ |
| `wbc` | лейкоциты, wbc |
| `paracetamol` | парацетамол |
| `ibuprofen` | ибупрофен |
| `aspirin` | аспирин, ацетилсалициловая кислота |
| `antibiotic` | антибиотик, антибиотики, амоксициллин, азитромицин, цефтриаксон |
| `uri` | орви, острая респираторная вирусная инфекция |
| `pneumonia` | пневмония |
| `hypertension` | гипертоническая болезнь, гипертония |
| `liver_failure` | печеночная недостаточность, цирроз, liver failure |
| `gi_bleeding` | жкт кровотечение, жк кровотечение, желудочно-кишечное кровотечение, язвенная болезнь, gi bleeding |
| `patient_age` | возраст, возраст пациента, пациент, лет, год, года, мальчик, девочка, ребёнок, мужчина, женщина, age (на возраст влияет только факт с числовым `value`) |

**Новое непокрытое имя** проходит как есть (нормализованным), а в логах extraction появляется
`"event": "unknown_entity"`: `docker compose logs extraction | grep unknown_entity`
(PowerShell: `... | Select-String unknown_entity`). Добавьте алиас в `CANONICAL_MAP` и в таблицу выше.

**Ограничения:**

- `fever` (симптом) и `body_temperature` (витальный показатель) — разные сущности и не
  объединяются. На «температура 38.5» модель возвращает только `body_temperature`, на «лихорадит»
  без числа — только `fever`, поэтому `fever_present` выводят два правила: `fever-derived` (по
  значению) и `fever-from-symptom` (по слову). Если есть оба факта, это один признак, а не два.
- Дубли ищутся только при точном совпадении `source_span`: разные по длине цитаты одного факта
  не склеиваются; факты без `source_span` не сравниваются.
- `value` при поиске дублей не учитывается.

## LLM generation (phase 6a)

Gateway собирает рекомендацию узлом `node_generate`. Режим задаёт `GENERATE_MODE`:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `GENERATE_MODE` | `llm` | `llm` или `template` |
| `DEEPSEEK_API_KEY` | — | ключ LLM; при `GENERATE_MODE=llm` и пустом ключе — fallback на template с warning в логе |
| `LLM_MODEL` | `deepseek-flash` | имя модели |
| `LLM_BASE_URL` | `https://api.deepseek.com` | OpenAI-совместимый base URL (обычно с `/v1`) |

- **`llm`** — свободный текст через `httpx` (`services/gateway/app/llm.py`), без pydantic-ai.
  Non-stream `POST /recommend` вызывает `complete_chat` (`stream=false`).
  `POST /recommend/stream` вызывает `{LLM_BASE_URL}/chat/completions` с `stream=true`,
  `stream_options.include_usage=true` и `thinking: {"type": "disabled"}`.
- **`template`** — детерминированный шаблон (`template_generate`): число фактов, `explanation`
  каждого сработавшего правила с severity, до 5 источников. Он же fallback, если ключ пуст,
  non-stream вызов LLM завершился ошибкой или сработал guard. Ответ шаблона всегда
  `requires_review=true`.
- В поток и в `summary` попадает только `delta.content`. Поле `reasoning_content` игнорируется.
- Финальный usage-чанк приходит с `choices=[]` и обрабатывается отдельно, без обращения к
  `choices[0]`. Если прокси отвечает 400 на `stream_options`, клиент один раз повторяет запрос
  без этого поля (`usage` тогда может быть `null`).
- SSE-контракт прежний: `step` / `token` / `done` / `error`. Событие `step generate` всегда
  уходит до первого `token`. В `done` дополнительно может быть `usage`.
- Промпт generate содержит только возраст и пол (`patient`), факты, сработавшие правила и
  retrieved-фрагменты — без исходного текста пациента и без дозировок. Модель просят закончить
  фразой «Требует проверки врачом». Флаг `requires_review` считает код: пустые факты, правило
  `critical`, fallback после ошибки LLM или срабатывание guard (см. «Защита от LLM-вычисления
  шкал»).
- Стрим буферизуется: `token`-события уходят после того, как LLM закончила ответ и guard его
  проверил. В `done` есть `guard_triggered`.
- Прокси Azati: `LLM_BASE_URL=https://llm.azati.ai/v1`, ключ в `DEEPSEEK_API_KEY` — от прокси.
  Для прямого DeepSeek: `https://api.deepseek.com/v1` (или base, который требует провайдер) и
  ключ DeepSeek. Проверка: `curl $LLM_BASE_URL/models -H "Authorization: Bearer $DEEPSEEK_API_KEY"`.
- В логах gateway нет API-ключа и заголовка `Authorization`.

## RAG retrieval (phase 7)

`retrieval` (`:8003`) ищет клинические фрагменты в Qdrant, gateway передаёт их в generate и
заполняет `Recommendation.sources`.

### Корпус и ingest

Корпус — `data/guidelines/synthetic_v1.jsonl` (28 чанков по 200–600 символов), лежит в git.
Поля: `id`, `source`, `section`, `text`, `population` (см. «Population tags»).

```bash
docker compose build                 # после обновления кода фазы 7: новые зависимости
docker compose up -d
docker compose run --rm retrieval python scripts/ingest_guidelines.py
# Ingested 28 chunks into guidelines, dim=384
```

`data/` и `scripts/` уже смонтированы в контейнеры, дополнительный `-v` не нужен.

Чтобы добавить знание — допишите строку с новым `id` и перезапустите ingest. Повторный запуск
не создаёт дублей (point id — UUID, выведенный из `id` чанка). Удалённые из файла чанки остаются
в Qdrant, пока не выполнить `... ingest_guidelines.py --recreate`. При обновлении с версии до 10d
`--recreate` обязателен: иначе останутся старые `paracetamol-001`, `ibuprofen-001`, `asthma-001`
(29 точек вместо 26).

### Population tags

- Каждый чанк `synthetic_v1.jsonl` содержит `population`: `child`, `adult` или `both`. Ingest
  проверяет значение (иначе ошибка с `id` чанка) и записывает его в Qdrant payload.
- `/search` принимает `include_population`; пустой список — без фильтра. Чанк без `population`
  в payload считается `both`. После смены тегов и после обновления с версии до 10c нужен
  повторный ingest: без него все точки считаются `both`.
- Gateway выбирает значения по возрасту (EHR, иначе из текста — см. «Text age extraction»):

| `patient_age` | `include_population` | `exclude_source_terms` |
|---|---|---|
| None | `["both"]` | `взросл`, `дет`, `ребён`, `ребен` |
| < 18 | `["child", "both"]` | `взросл` |
| ≥ 18 | `["adult", "both"]` | `дет`, `ребён`, `ребен` |

- `exclude_source_terms` остаётся как defense-in-depth: substring по `source` плюс тег.

| population | чанки |
|---|---|
| `child` (8) | `fever-child-001`, `fever-child-kawasaki-001`, `cough-child-001`, `cough-chronic-child-001`, `pneumonia-child-001`, `paracetamol-child-001`, `ibuprofen-child-001`, `asthma-child-001` |
| `adult` (16) | `fever-adult-001`, `fever-adult-002`, `arvi-001`, `cough-adult-001`, `cough-chronic-adult-001`, `pneumonia-crb65-001`, `pneumonia-hosp-001`, `htn-crisis-001`, `bp-norms-001`, `acs-001`, `acs-002`, `hypertensive-crisis-001`, `hypertension-001`, `paracetamol-adult-001`, `ibuprofen-adult-001`, `asthma-adult-001` |
| `both` (4) | `aspirin-001`, `dyspnea-001`, `antibiotics-arvi-001`, `mono-001` |

- Парацетамол, ибупрофен и астма разделены по возрасту: дозировки и пороги различаются.
- `asthma-adult-001`: сальбутамол 2,5–5 мг через небулайзер; 400–800 мкг — доза дозированного
  ингалятора со спейсером, не небулайзера.
- `aspirin-001` остаётся `both`: противопоказание детям (синдром Рея) важно для обеих групп.
- `arvi-001` — `adult` (источник «ОРВИ у взрослых»).
- `pneumonia-child-001` — признаки пневмонии и показания к госпитализации у детей.
- `fever-child-001` («Лихорадка у детей») — тактика по возрасту и красные флаги; детский источник
  для `fever-derived`.
- `fever-child-kawasaki-001` («Болезнь Кавасаки») — диагностические критерии; источник
  правила `fever-child-kawasaki`.

**Добор по фактам (v0.9.5).** У кашля или препарата может не быть своего правила, а запрос уходит в
доминирующую тему: у ребёнка с «температура 38.5, кашель, парацетамол» не находились чанки ни про
кашель, ни про парацетамол. После добора по правилам gateway проверяет неотрицаемые факты `cough`,
`dyspnea`, `paracetamol`, `ibuprofen`, `aspirin`: если среди `source` нет соответствующей темы,
делается поиск по названию сущности (`top_k=10`, `min_score_ratio=0`) и добавляется один чанк этой
темы (лог `retrieval_fact_source_backfilled`). Возрастные фильтры те же; чанки со шкалами не
добираются.

### Unknown-age fallback

- При `patient_age` = None первая попытка — `include_population=["both"]`.
- Триггер fallback (`age is None`): `len(chunks) < 2` **или** `top_score < 0.5`. Порог 0.5 —
  эмпирический: RRF range `[0.1667..1.0]`; релевантные обычно ≥ 0.6, нерелевантные ≤ 0.25.
  Значение задаётся `settings.retrieval_unknown_age_score_threshold`
  (`RETRIEVAL_UNKNOWN_AGE_SCORE_THRESHOLD`).
- Повторный поиск — `include_population=["both", "adult"]`. Во втором запросе `взросл` не входит
  в `exclude_source_terms`, иначе источники «… (взрослые)» остались бы скрыты. Детские источники
  и чанки с названиями шкал по-прежнему исключены. Расширение выполняется ровно один раз
  (`both` → `both`+`adult`), без цепочки.
- Принятие fallback: если `top_score_fallback > top_score_first` — взять результат повтора;
  иначе если есть новые чанки — объединить оба списка (сортировка по score, обрезка до `top_k`);
  иначе оставить первую попытку (`expanded_search=false`). При принятии `expanded_search=true`,
  в `population_notes` — `age_unknown_expanded_to_adult`. Если после решения чанков меньше 2 —
  `age_unknown_few_sources`.
- `expanded_search` уходит в prompt (вместе с блоком «Неизвестный возраст»), в audit
  `recommendation_completed` (вместе с `population_notes`) и в SSE-событие `done`. В ответ
  `POST /recommend` поле не добавлено.
- При `expanded_search=true` в `summary` есть фраза «Возраст пациента неизвестен; часть
  источников ориентирована на взрослых. Требуется уточнение возраста.» — если LLM не привела её
  дословно, код дописывает сам; в fallback-шаблоне она тоже есть.
- Правила по-прежнему требуют `patient_age` ≥ 18: CRB-65 при неизвестном возрасте не срабатывает.
- Известное ограничение: порог 0.5 эмпирический; на другом корпусе или модели может потребоваться
  перенастройка (`settings.retrieval_unknown_age_score_threshold`).

### Поиск

- **Dense:** `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`, dim 384, cosine.
- **Sparse:** fastembed BM25 `Qdrant/bm25` с русским стеммингом; IDF считает Qdrant.
- **Fusion:** RRF (Qdrant Query API). `score` — ранговый, это не вероятность и не степень
  релевантности.
- **Порядок фильтрации:** из Qdrant берётся `top_k * 5` кандидатов (`top_k * 8` при
  `RERANKER_ENABLED=true`; prefetch обеих ветвей и итоговый limit) → `include_population` →
  `exclude_source_terms` → `exclude_text_terms` → reranker (если включён) → порог релевантности →
  не больше `top_k`.
- **Reranker:** cross-encoder, по умолчанию выключен, см. следующий раздел.
- Модели кэшируются в томе `hf_cache`. Первый старт retrieval скачивает их (нужен интернет);
  до конца загрузки (`"event": "models_loaded"` в логах) поиск может не уложиться в таймаут
  gateway, и ответ придёт без источников.
- `torch` ставится в образ в CPU-сборке (см. `Dockerfile`).

### Минимум по RRF (фаза 12)

Порог считается от лучшего чанка, и доминирующая тема отсекала остальные: «пневмония, кашель,
температура 38.5» у взрослого возвращала только лихорадку. Теперь `RETRIEVAL_MIN_KEEP` (default `3`)
лучших по RRF чанков после фильтров остаются и ниже порога. `top_k` и `min_abs_score` по-прежнему
ограничивают выдачу; `0` отключает минимум. В логах — `kept_below_cutoff`.

- Цена: на 12 пробных запросах стало 36 чанков вместо 27. Среди добавленных есть посторонние
  (например, астма в запросе про дозировку парацетамола).
- Это не решает случай, когда релевантный чанк стоит ниже третьего места.
- При неизвестном возрасте выдача меньше 2 чанков стала редкой: повторный поиск запускается в
  основном по порогу score.
- Добор источников правил (10f) и фактов (10i) остаётся.

### Cross-encoder reranker (фаза 12, по умолчанию выключен)

`RERANKER_ENABLED=false`. Включать только для экспериментов: см. ограничения ниже.

- Модель: `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` (~470 МБ на диске, multilingual, русский).
- До 20 кандидатов после фильтров (`RERANKER_CANDIDATES_LIMIT`, но не меньше `top_k`) оцениваются
  парами `(query, text)`; дальше относительный порог `min_score_ratio` и `top_k`.
- `RetrievalChunk.score` — rerank-score после sigmoid, `[0, 1]`. Сигмоида задана явно: на сырых
  логитах с отрицательными значениями порог `top_score * ratio` не работает.
- `min_abs_score` при работающем reranker игнорируется (его шкала — RRF).
- При `false` порог и `score` — по RRF. Если включённая модель не загрузилась, запрос тоже
  обслуживается по RRF (лог `rerank_failed`). Минимум по RRF при работающем reranker не действует.
- Модель грузится при первом `/search`, `/health` её не загружает (`checks.reranker_loaded`).
  С пустым томом `hf_cache` первый запрос ждёт скачивания (минуты), и gateway (таймаут 15 с)
  ответит без источников. С моделью в кэше первый запрос после пересоздания контейнера — около 11 с.
- Латентность на CPU в Docker: 1–3 с на запрос с 19 кандидатами. Gateway делает до нескольких
  вызовов retrieval на одну рекомендацию.

#### Ограничения фазы 12 (reranker включён, синтетический корпус)

- **Gap по пневмонии не закрыт.** «пневмония, кашель, температура 38.5» (взрослый):
  `pneumonia-hosp-001` третий и по RRF, и после rerank, но его score 0.01 против 0.13 у лихорадки,
  и порог 0.40 его отсекает. В выдаче остаётся один `fever-adult-001`.
- **Порог 0.5 для неизвестного возраста** (`RETRIEVAL_UNKNOWN_AGE_SCORE_THRESHOLD`) подобран под
  RRF. На длинном запросе gateway (текст + сущности + explanation) посторонний чанк получает до
  0.99, расширения на взрослых не происходит, и гипертонический криз остаётся без своего источника.
  Шаг `verify.py` 14.15 с включённым reranker падает.
- Оценки cross-encoder сильно разнесены: относительный порог часто оставляет один чанк.

### Порог релевантности

Описание ниже относится к RRF-score (режим по умолчанию); `min_score_ratio`,
`exclude_source_terms` и `exclude_text_terms` действуют в обоих режимах.

- `min_score_ratio`: `cutoff = top_score * ratio`, где `top_score` — лучший из оставшихся после
  `exclude_source_terms`. Default `0.55` действует для прямого `/search`;
  gateway передаёт `0.40`, чтобы при нескольких жалобах не терять вторую (например, кашель рядом с
  лихорадкой).
- `min_abs_score` (default `0.0`): абсолютный floor. Имеет смысл только для cosine-score (около `0.15`);
  для RRF оставить `0`. Qdrant считает RRF как сумму `1/(2 + rank)` по двум ветвям, поэтому score
  лежит примерно в `0.1–1.0` и похож на cosine, но отражает только ранг.
- Top-1 из оставшихся после `exclude_source_terms` сохраняется, если прошёл `min_abs_score`, чтобы
  валидный запрос не давал пустой результат. Если исключены все кандидаты, ответ пуст, в логах
  `"event": "retrieval_all_excluded"`.
- `exclude_source_terms`: второй слой защиты от источников не той возрастной группы поверх
  `include_population` (термины — в таблице «Population tags»). Слова в тексте жалоб на выбор не
  влияют. Проверяется только `source`: в `text` подстрока `дет` есть в «будет»,
  «свидетельствует», «противопоказан детям».
- `exclude_text_terms`: регистронезависимое исключение по `text`, только для однозначных названий
  шкал (см. «Защита от LLM-вычисления шкал»). Если исключено всё, в логах
  `"event": "retrieval_all_excluded_by_text"`.
- Как подобрать: смотрите `"event": "retrieval_results"` в логах retrieval (`total_before`,
  `after_population`, `after_exclude`, `after_text_exclude`, `after_filters`, `reranker_enabled`,
  `reranked`, `top_rrf_score`, `top_rerank_score`, `cutoff`, `final_chunks`, `kept_below_cutoff`, `exclude_terms`, `exclude_text_terms`, `include_population`) на 5–10 запросах. Если всё отсеял
  population-фильтр — `"event": "retrieval_all_excluded_by_population"`.

### Pipeline

`input_text` + `entity` фактов (кроме `absent`, до 5) + `explanation` правил (до 2) → query →
фильтр population и исключения по возрасту → порог релевантности → до 5 чанков → в промпт generate как JSON (`source`, `section`, `text` до 600 символов) →
уникальные `source` в `Recommendation.sources` (и в SSE-событии `done`).

**Добор источника правила.** В query попадают только два первых `explanation`, и при нескольких
жалобах один из диагнозов может не пройти порог: «пневмония, кашель, температура 38.5» у взрослого
возвращала только чанки про лихорадку и кашель. Если у сработавшего правила нет ни одного из его
`sources` среди найденных, gateway делает дополнительный поиск (`input_text` + `explanation` этого
правила, `top_k=10`, `min_score_ratio=0`) и добавляет один первый подходящий чанк (лог
`retrieval_rule_source_backfilled`). Возрастные фильтры те же, что у основного поиска; если
CRB-65 не сработал, чанки с названиями шкал не добираются. Поэтому чанков в промпте может быть
больше пяти. Основной запрос и порог 0.40 не менялись: снижение порога до 0.25 добавляло на
20 тестовых сценариях около 74% чанков.

Retrieval — best-effort: если Qdrant или сервис недоступен, `/recommend` отвечает 200 с
`sources=[]`, в логах `"event": "retrieval_failed"`. Узел retrieve вызывается, только если есть
факты или сработавшие правила.

`/health`: `checks.qdrant=false` → `status="degraded"`; `checks.collection=false` до ingest —
это нормально.

### Ограничения

- **Корпус синтетический и не заменяет клинические протоколы** — поэтому источники названы
  «Синтетическая сводка CDSS».
- Порог релевантности относительный и ранговый: он не гарантирует, что найденное относится к случаю.
  `sources` — список найденного, а не процитированного.

### Политика источников

- Корпус для dev/тестов: синтетический (`data/guidelines/synthetic_v1.jsonl`), source = «Синтетическая сводка CDSS: <тема>».
- Prod-корпус: приоритет — клинические протоколы и рекомендации МЗ РБ; дополнительно — международные (NICE, WHO, ESC/ACC/AHA, UpToDate).
- Документы РФ в корпусе не используются.
- Формат source-строки: «<Название документа> (<год>)».
- У каждого документа указываются версия и дата; учитываются лицензии.

### Как проверить

```bash
curl -X POST http://127.0.0.1:8003/search -H 'Content-Type: application/json' \
  -d '{"query":"лихорадка 38.5","top_k":5}'
```

В PowerShell кириллицу в аргументах `curl.exe` легко испортить; надёжнее:

```powershell
$body = [Text.Encoding]::UTF8.GetBytes('{"query":"лихорадка 38.5","top_k":5}')
Invoke-RestMethod -Method Post http://127.0.0.1:8003/search -ContentType 'application/json' -Body $body
```

## Экспертные правила (фаза 8)

- Хранилище: `data/rules/rules_v1.json` (в git, монтируется в rules-сервис read-only).
- Формат: JSON-объект с `ruleset_version` и массивом `rules`. Каждое правило имеет `id`, `version`, `severity`, `priority`, `when` (`all`/`any`/`count`/`not_exists`), `emit` (если derived), `explanation`, `sources`.
- Evaluator: собственный Python-evaluator, два шага — derived rules (в порядке priority) → action rules (по working_facts с derived). Один проход, без fixed point.
- Derived facts: пример — `fever-derived` (`body_temperature` ≥ 38.0 → `fever_present`). Derived facts не попадают в `Recommendation.facts` (это выводы правил, не факты из текста); они видны через `rule_hits[].explanation` и в `state.derived_facts` (для generate).
- Canonical entity: правила пишутся на `canonical_entity`. Условия `fact: "medication"` / `fact: "diagnosis"` сопоставляются с каноническими именами препаратов и диагнозов (`paracetamol`, `pneumonia`, …). Расширение canonical map — при добавлении нового правила, которому нужна новая сущность.
- Версионирование: `ruleset_version` в Ruleset; `rule.version` в каждом hit; в аудит `recommendation_completed` пишется `rule_evaluation {ruleset_version, hit_count, hits: [{rule_id, rule_version, severity}]}`.
- Как добавить правило: (1) добавить в `rules_v1.json`, (2) если нужна новая `canonical_entity` — добавить алиасы в `canonical.py`, (3) перезапуск `docker compose restart rules` (простой путь; bind mount обновит файл, сервис перечитает его при следующем `/health`/`/evaluate`/`/rules`, если изменился mtime), (4) добавить unit-тест в `test_rules_evaluator.py` и смоук-кейс в `verify.py`, (5) обновить README (таблица правил).

В колонке `sources` опущен префикс «Синтетическая сводка CDSS: ».

| id | severity | condition summary | sources |
|---|---|---|---|
| `paracetamol-liver-critical` | critical | парацетамол + печёночная недостаточность | Парацетамол (взрослые); Парацетамол (дети) |
| `ibuprofen-gi-critical` | critical | ибупрофен + ЖКТ-кровотечение | Ибупрофен (взрослые); Ибупрофен (дети) |
| `hypoxia-hospitalization` | critical | SpO2 < 93% | Одышка |
| `fever-derived` | info | `body_temperature` ≥ 38.0 → `fever_present` | Лихорадка у взрослых; Лихорадка у детей |
| `fever-from-symptom` | info | derived: `fever` present → `fever_present`, priority 10 | Лихорадка у взрослых; Лихорадка у детей |
| `fever-duration-unknown` | info | derived: `fever_present` + `patient_age` < 18 + нет числового `fever_duration_days` → `fever_duration_unknown`, priority 11 | Болезнь Кавасаки |
| `fever-child-kawasaki-unknown-duration` | warning | `fever_duration_unknown`, priority 18 | Болезнь Кавасаки |
| `fever-prolonged-info` | info | `fever_present` + `patient_age` ≥ 18, priority 20 | Лихорадка у взрослых |
| `fever-child-age-3mo` | critical | `fever_present` + `patient_age_months` < 3, priority 3 | Лихорадка у детей |
| `fever-child-kawasaki` | warning | `fever_present` + `patient_age` < 18 + `fever_duration_days` ≥ 5, priority 18 | Болезнь Кавасаки |
| `fever-child-info` | info | `fever_present` + `patient_age` < 18, priority 20 | Лихорадка у детей |
| `uri-no-antibiotics-warning` | warning | ОРВИ + антибиотик | Антибиотики при ОРВИ |
| `pneumonia-antibiotics-info` | info | диагноз пневмония | Внебольничная пневмония; Пневмония (дети) |
| `fever-cough-workup-info` | info | `fever_present` + кашель | Кашель у взрослых; Кашель у детей; Внебольничная пневмония; Пневмония (дети) |
| `aspirin-reye-info` | info | аспирин + `patient_age` < 18 | Ацетилсалициловая кислота |
| `cough-chronic-adult` | warning | кашель + `cough_duration_days` > 21 + `patient_age` ≥ 18, priority 22 | Хронический кашель (взрослые) |
| `cough-chronic-child` | warning | кашель + `cough_duration_days` > 21 + `patient_age` < 18, priority 22 | Хронический кашель (дети) |
| `hypertensive-crisis` | critical | SBP ≥ 180 OR DBP ≥ 120, priority 0 | Гипертонический криз |
| `hypertensive-urgency` | warning | (SBP ≥ 160 OR DBP ≥ 100) AND (SBP < 180 AND DBP < 120), priority 15 | Гипертония |
| `crb65-confusion` | info | derived: пневмония + возраст ≥ 18 + `confusion` → `crb65_confusion`, priority 8 | Внебольничная пневмония |
| `crb65-rr-high` | info | derived: пневмония + возраст ≥ 18 + `respiratory_rate` ≥ 30 → `crb65_rr_high`, priority 8 | Внебольничная пневмония |
| `crb65-hypotension` | info | derived: пневмония + возраст ≥ 18 + (SBP < 90 OR DBP ≤ 60) → `crb65_hypotension`, priority 8 | Внебольничная пневмония |
| `crb65-age-65` | info | derived: пневмония + `patient_age` ≥ 65 → `crb65_age_65`, priority 8 | Внебольничная пневмония |
| `pneumonia-crb65-score-1` | warning | пневмония + возраст ≥ 18 + ровно 1 компонент CRB-65, priority 12 | Внебольничная пневмония |
| `pneumonia-crb65-score-2-plus` | critical | пневмония + возраст ≥ 18 + 2 и более компонентов CRB-65, priority 5 | Внебольничная пневмония |

Всего 25 правил, `ruleset_version` 0.9.9.

Хронический кашель и гейт аспирина (v0.10.8, фаза 10j):

- `aspirin-reye-info` срабатывает только при `patient_age` < 18. Взрослый пациент не видит
  pediatric-предупреждение. При `patient_age` = None правило молчит: возраст не подтверждён.
- `cough-chronic-adult` (warning): кашель + длительность > 21 дня + возраст ≥ 18.
- `cough-chronic-child` (warning): кашель + длительность > 21 дня + возраст < 18.
- Корпус: 28 чанков (`cough-chronic-adult-001`, `cough-chronic-child-001`).

Лихорадка без термометрии и неизвестная длительность (v0.9.7, фаза 10i):

- `fever-from-symptom` (derived) — факт `fever` present → `fever_present`. Extraction извлекает
  `fever` из «лихорадит», «температурит», «febrile» и из «37.5 на жаропонижающих».
- Если сработали и `fever-derived`, и `fever-from-symptom`, `fever_present` добавляется в
  `derived_facts` один раз (evaluator дедуплицирует по `entity`, `value`, `unit`); оба правила
  остаются в `rule_hits`.
- `fever-duration-unknown` (derived) + `fever-child-kawasaki-unknown-duration` (warning) — ребёнок
  с лихорадкой без названной длительности: «уточнить; при ≥ 5 днях — исключить болезнь
  Кавасаки». «Несколько дней» и факт без числа длительностью не считаются.

Правила о тактике при лихорадке разделены по возрасту:

- `fever-prolonged-info` — взрослый алгоритм лихорадки неясного генеза (> 3 недель), только при
  `patient_age` ≥ 18.
- `fever-child-age-3mo` (critical) — младше 3 месяцев: срочная госпитализация и обследование.
  Порог задан в **месяцах** (`patient_age_months`): `patient_age` — полные годы и не отличает
  2 месяца от 11.
- `fever-child-info` (info) — при `patient_age` < 18: общее состояние и красные флаги; 3–36
  месяцев и ≥ 39.0 °C без очага — ОАМ и посев крови.
- `fever-child-kawasaki` (warning) — при `patient_age` < 18 и лихорадке ≥ 5 дней: исключить
  болезнь Кавасаки; источник — `fever-child-kawasaki-001`.
- При `patient_age` = None не срабатывает ни одно из них; `fever-derived` и `fever-from-symptom`
  от возраста не зависят.

`sources` — точные `source`-строки корпуса. У правил, не зависящих от возраста, перечислены оба
варианта; пациенту достаётся тот, что прошёл фильтр `population`.

Тексты двух правил не зависят от возраста:

- `pneumonia-antibiotics-info`: «Пневмония подтверждена. Оценить тяжесть по валидной для возраста
  шкале; обсудить с врачом показания к госпитализации и антибактериальной терапии.»
- `fever-cough-workup-info`: «Лихорадка + кашель — дифференциальная диагностика ОРВИ / пневмонии;
  при подозрении на пневмонию оценить тяжесть по валидной для возраста шкале и обсудить с врачом
  показания к госпитализации.»

Проверка: `GET http://127.0.0.1:8002/health` (`ruleset_loaded`, `rules_count=25`), `GET http://127.0.0.1:8002/rules`. Если rules-сервис недоступен, `/recommend` отвечает 200 с пустыми `rule_hits`.

### DSL count

```json
"when": {
  "all": [{"fact": "pneumonia", "assertion_status": "present"}],
  "count": {"min": 1, "max": 1, "conditions": [
    {"fact": "crb65_confusion", "value": true, "assertion_status": "present"},
    {"fact": "crb65_rr_high", "value": true, "assertion_status": "present"}
  ]}
}
```

- `count` — `{min: int, max: int | None, conditions: [RuleCondition]}`. Правило срабатывает, если число
  условий, совпавших хотя бы с одним фактом, лежит в `[min, max]`. `max=None` — без верхней границы.
  `min < 0` или `max < min` — ошибка валидации ruleset.
- `count` комбинируется с `all` (базовые условия, например «пневмония present») и `any` (хотя бы
  одно из дополнительных).
- Одно условие — один компонент: если два измерения АД удовлетворяют одному условию, это 1.
- `min: 0` имеет смысл только вместе с `all` или `any`: правило без единого совпавшего факта не
  срабатывает.

### DSL not_exists

```json
"when": {
  "all": [{"fact": "fever_present", "value": true, "assertion_status": "present"}],
  "not_exists": [
    {"fact": "fever_duration_days", "assertion_status": "present", "numeric_value": true}
  ]
}
```

- `not_exists` — до 3 элементов `{fact, assertion_status?, numeric_value?}`. Правило не срабатывает,
  если есть хотя бы один факт с таким `canonical_entity` (и статусом, если задан).
- `numeric_value: true` — учитываются только факты с числовым `value`.
- Нужен хотя бы один положительный блок (`all`/`any`/`count`); пустой список — ошибка валидации.
- Derived facts, которые видит `not_exists`, должны быть выведены правилом с меньшим `priority`.

### CRB-65 полный

| компонент | факт | порог |
|---|---|---|
| C | `confusion` | present |
| R | `respiratory_rate` | ≥ 30/мин |
| B | `blood_pressure` | SBP < 90 OR DBP ≤ 60 |
| 65 | `patient_age` (из EHR, иначе из текста) | ≥ 65 лет |

- 1 компонент — `pneumonia-crb65-score-1` (warning); 2 и более — `pneumonia-crb65-score-2-plus`
  (critical); при 0 оба правила молчат (возможно амбулаторное лечение).
- Derived facts `crb65_*` есть только в working facts, в `Recommendation.facts` они не попадают;
  видны через `rule_hits[].supporting_facts`.
- **CRB-65 применяется только при `patient_age` ≥ 18.** Дети исключены: нормальные для ребёнка
  ЧДД ≥ 30 и ДАД ≤ 60 — не тахипноэ и не гипотензия, и для педиатрии шкала не валидирована.
  Педиатрическая оценка тяжести (PEWS / pediatric CRB) — отдельная фаза 10.x.
- `patient_age` = None (нет ни в EHR, ни в тексте) → CRB-65 не применяется. Это осознанный
  консервативный выбор: лучше потерять интерпретацию, чем дать ребёнку ложный critical.
- Компоненты `crb65-*` требуют `pneumonia` present: без пневмонии их нет в `rule_hits`.
- CURB-65 (U — urea) не реализован: мочевина не извлекается; отдельная фаза 10.x.

### BP-операторы

`value` факта `blood_pressure` — строка `"120/80"`. Для неё в DSL есть отдельные операторы:

| op | `value` в условии | срабатывает, если |
|---|---|---|
| `bp_systolic_ge` / `bp_systolic_lt` | число, например `180` | систолическое ≥ / < порога |
| `bp_diastolic_ge` / `bp_diastolic_lt` | число, например `120` | диастолическое ≥ / < порога |
| `bp_diastolic_le` | число, например `60` | диастолическое ≤ порога |
| `bp_ge` | строка `"180/120"` | систолическое ≥ 180 **и** диастолическое ≥ 120 |

`hypertensive-crisis` использует `any` (OR) из `bp_systolic_ge` и `bp_diastolic_ge`. `bp_ge` (оба значения) в правилах сейчас не используется и оставлен для других правил.

Парсятся `"120/80"` и `"120 / 80"`. Если значение не разбирается (`None`, `"н/д"`, одно число), правило не срабатывает.

### Ограничения фазы 8

- Multi-BP: условия сопоставляются с фактами независимо. При двух измерениях АД в одном тексте возможно двойное срабатывание `hypertensive-crisis` + `hypertensive-urgency`: пороги warning набираются из разных измерений, а криз по одному измерению не подавляет warning по другому. Нужен same-fact grouping в evaluator — фаза 9.x.
- `_render_explanation` берёт `{value}` и `{entity}` из `matched[0]` — первого факта, найденного по `all`. Для правил, где триггеры в `any`, а в `all` только ограничители (guards), в текст может попасть значение guard вместо триггера (`hypertensive-urgency` на «АД 120/80, повторно АД 170/95» показывал 120/80). С ruleset 0.8.4 `{value}` из `hypertensive-urgency` убран. Для других правил такого вида решение отложено до фазы 9.x (same-fact grouping или rule-level `render_value_from`). У `hypertensive-crisis` (только `any`) `{value}` — значение факта по первому сработавшему условию.
- `supporting_facts` и `trace.matched_facts` дедуплицируются по `(entity, canonical_entity, value, unit, assertion_status, evidence_quote)`: факт, прошедший несколько условий, указывается один раз.
- Многошаговый forward chaining (> 1 прохода) не реализован. Для текущих 25 правил достаточно; при росте — durable_rules/Drools.
- Шкала CRB-65 в фазе 8 отсутствовала; полная версия добавлена в фазе 10b (см. «CRB-65 полный»).
- Правила опираются на `canonical_entity`, не на SNOMED/LOINC/RxNorm. Терминологический grounding — фаза 10.
- Отдельного UI-экрана «Правила» нет: hits видны в RecommendPanel в ответе `/recommend` и в SSE `done.hits`.

## Patient context (фаза 9)

- `data/patients.json` — реестр из 3 предопределённых пациентов и `default`. Возраст не хранится,
  а вычисляется из `birth_date` на текущую дату.

| patient_id (последняя цифра) | birth_date | gender | назначение |
|---|---|---|---|
| `…000000000001` | 1980-01-01 | male | взрослый |
| `…000000000002` | 2015-01-01 | male | ребёнок |
| `…000000000003` | 1950-01-01 | female | пожилой |

- Неизвестный `patient_id` получает `default` (`birth_date: null`, `unknown`): ответ 200 без
  `birthDate`, `patient_age` = None и warning `patient_not_found_default`.
- `ehr_connector` `GET /patient/{id}` возвращает FHIR Patient с `birthDate` и `gender`.
  Реестр читается при старте (`PATIENTS_PATH`); после правки файла —
  `docker compose restart ehr_connector`. `/health`: `checks.patients_loaded`, `checks.count`.
  Если файл не читается, сервис стартует с `status="degraded"` и всем отдаёт встроенный default.
- Gateway: `node_load_patient` выполняется параллельно с `node_extract`
  (`START` → обе ветви → `node_merge_patient_context` → `node_evaluate_rules`). Он получает FHIR Patient (таймаут 2 с,
  `EHR_TIMEOUT_SECONDS`; по таймауту warning `ehr_connector_timeout`), считает возраст и передаёт `patient_age`, `patient_sex` в `RuleEvaluationRequest`. FHIR `gender`,
  отличный от `male`/`female`, превращается в `unknown`. При недоступном `ehr_connector`
  `/recommend` занимает ~5 с (таймаут EHR 2 с спрятан за LLM-извлечением), в здоровом
  состоянии — ~4.2 с. `events` у параллельных узлов сливается reducer'ом `_merge_events`.
  При добавлении нового параллельного узла: если он пишет в существующий ключ state
  (`events`, `facts`, …) — проверь, что для этого ключа есть reducer; иначе LangGraph
  упадёт на join.
- `patient_age` и `patient_sex` есть в `Recommendation`, в SSE-событии `done` и в audit
  `recommendation_completed`.
- Evaluator добавляет pseudo-facts `patient_age`, `patient_sex` в working facts. Это не derived
  facts, и в `Recommendation.facts` их нет. В `supporting_facts` сработавшего правила они видны с
  `evidence_quote="ehr:patient_age"`.
- CRB-65: компонент «65» берётся из `patient_age` (см. «CRB-65 полный»).
- Age-aware retrieval: чанки отбираются по тегу `population` и дополнительно по `source`
  (см. «Population tags»). Фильтры идут до расчёта порога, а запас `top_k * 5` позволяет
  подходящим чанкам подняться на место исключённых.

### UI (фаза 11d)

- Пациент выбирается из списка (`QComboBox`), который клиент загружает из
  `GET /patients` ehr_connector: 3 пациента реестра (без `default`) с ФИО, возрастом и полом, плюс
  «Unknown (ввести UUID вручную)». Ответ: `{"patients": [{patient_id, full_name, birth_date,
  gender, age}]}`; `age` — полные годы или `null`.
- `GET /patients` требует Bearer JWT, как `/recommend` (общий `shared/auth_dep.py`): без токена или
  с недействительным — `401`. Клиент передаёт `Authorization`; на `401` показывает повторный вход,
  а не «Реестр недоступен». При `AUTH_REQUIRED=false` список открыт.
- `GET /patient/{patient_id}` тоже требует Bearer JWT (с v0.10.6). Gateway передаёт заголовок
  `Authorization` врача в `node_load_patient`. `GET /health` открыт.
- Если реестр недоступен (таймаут 5 с, ошибка HTTP), в списке — «Реестр недоступен» и ручной ввод
  UUID. Пациент по умолчанию в этом случае не подставляется: врач выбирает ручной ввод явно.
- Панель «Контекст пациента» над рекомендацией: возраст и источник (EHR / по тексту / неизвестен),
  пол, предупреждения (`age_conflict`, `expanded_search`, `rules_with_missing_sources`) и PII badge
  «Замаскировано PII: N (типы)». Очищается перед каждым запросом и при смене пациента; выбор
  пациента заблокирован, пока запрос выполняется.
- `Recommendation` теперь содержит `age_source`, `age_conflict`, `expanded_search`, `pii_stats`,
  `rules_with_missing_sources`. Все поля опциональные, старые клиенты не ломаются. Plaintext PII в
  них нет: только счётчики, типы и `rule_id`.
- SSE-событие `done` `/recommend/stream` содержит те же поля, а также `patient_age`, `patient_sex`.
- `rules_with_missing_sources` считает `node_generate` и кладёт в state: ответ, `done` и audit
  получают один и тот же список.

### Ограничения фазы 11d

- PII badge показывает только типы (`PERSON`, `PHONE_NUMBER`, …), а не то, какое именно ФИО или
  номер замаскированы. Это сознательно: plaintext PII в подсказке не показывается.
- `usage` (токены LLM) в RecommendPanel не выводится (отложено, нужно только для отладки).
- Выбор пациента не показывает детали FHIR (дату рождения, адрес): только «ФИО, возраст, пол».
- Список пациентов загружается один раз при открытии окна. Если реестр был недоступен,
  перезапустите клиент.
- Реестр отдаётся любому аутентифицированному пользователю: ролей нет, а удаление пользователя не
  отзывает выданный JWT (см. «Production hardening»).
- Предупреждение «Источник не найден» появляется и тогда, когда retrieval не ответил за 15 с:
  источников в таком ответе нет ни у одного правила.

### Text age extraction (v0.9.3)

- Extraction извлекает `patient_age` из текста («мальчик 5 лет», «пациент 70 лет»). `value` — число
  полных лет (0.5 для «6 месяцев»), `evidence_quote` — точная подстрока.
- Не извлекается из противопоказаний («детям до 15 лет»), длительностей («болеет 10 лет») и
  возраста родственников.
- Merge (`node_merge_patient_context`): возраст из FHIR — источник истины, возраст из текста —
  fallback. Если есть FHIR — побеждает он; при расхождении `age_conflict=true` и warning
  `age_conflict` в логе. Если FHIR = None — берётся текст (`age_source="text"`). Узел не пишет в
  `events` и не даёт SSE `step`.
- Gateway берёт первый факт с разбираемым значением, округляет вниз (17,5 года — ещё ребёнок),
  переводит месяцы, недели и дни по `unit`, отбрасывает `absent`/`conditional` и значения вне
  0–130.
- Если возраста нет ни в FHIR, ни в тексте — `age_source="none"` и fallback по score (см.
  «Unknown-age fallback»).
- Evaluator игнорирует факты `patient_age`/`patient_sex` из текста: правила видят только итоговый
  возраст из запроса.
- Факт `patient_age` есть в `Recommendation.facts`, но не считается клиническим: в промпт generate
  и в retrieval query он не попадает (модель видит только `patient.age`), а текст из одного лишь
  возраста даёт «Недостаточно клинических данных».
- В audit `recommendation_completed`: `age_source` (`fhir` | `text` | `none`), `age_conflict`.
- Закрывает дефект 10c: «мальчик 5 лет» вне реестра больше не считается взрослым (CRB-65 не
  срабатывает, population `child`).
- С v0.9.4 возраст из текста по-прежнему участвует в CRB-65, но помечается: в user-message
  generate передаётся `age_source`, и при `"text"` system prompt просит написать в `summary`
  «Возраст указан по тексту: <значение>; требует подтверждения». Это soft-prompt; в
  fallback-шаблоне строка добавляется кодом. При `"fhir"` оговорки нет.

### Форматирование возраста (v0.9.7)

- Младше года — в месяцах («2 мес.»), младше месяца — «новорождённый», не «0». Месяцы берутся из
  `patient_age_months`: `patient_age` — полные годы.
- Тот же текст уходит в generate как `patient_age_formatted`; fallback-шаблон форматирует кодом.
  Формулировку в ответе LLM код не проверяет.
- «Неприменимо по возрасту» в `summary` — не дефект: для 11-летнего порог «3–36 месяцев» из
  `fever-child-info` действительно неприменим. Запрет в prompt относится к выводам при
  недостатке данных, а не по возрасту.

### Длительность лихорадки и возраст в месяцах (v0.9.6)

- Extraction извлекает `fever_duration_days` (число дней, `unit="days"`) из фраз «болеет 5 дней»,
  «лихорадит 3 суток», «болеет неделю». Не извлекается из длительности других симптомов («кашель
  3 недели»), из анамнеза («гипертония 10 лет») и из «несколько дней».
- Extraction извлекает `cough_duration_days` из «кашель 4 недели» → 28, «кашляет месяц» → 30,
  «кашель 3 дня» → 3. Не извлекается из «температура 5 дней» (это `fever_duration_days`) и из
  анамнеза («ХОБЛ 10 лет»). Для длительности entity — «кашляет» / «длительность кашля», не
  «кашель»: «кашель» остаётся симптомом `cough`.
- `patient_age_months` — поле `RuleEvaluationRequest`, только для правил о младенцах. Берётся из
  того же источника, что и `patient_age` (`birthDate` из FHIR, иначе факт из текста). В
  `Recommendation`, audit и population-фильтр не входит.
- System prompt generate («Как пересказывать правила») запрещает рассуждать о неприменимости
  порогов при отсутствии данных: неизвестные данные ≠ отрицание.

### Rule→source attribution (v0.9.4)

- `RuleHit.sources` — это `rule.sources` из `rules_v1.json` как есть; виден в `/recommend` и в SSE
  `done.hits`.
- `sources` в `rules_v1.json` дословно совпадают с `source` корпуса, таблицы алиасов нет. В промпт
  уходят только названия, присутствующие в retrieved. Новое правило или переименование source —
  `test_every_rule_source_exists_in_corpus` проверит точное совпадение.
- System prompt требует цитировать для правила именно `rule_hit.sources`.
- Диагностика `rules_with_missing_sources` в audit: правила, ни одного источника которых нет в
  retrieved (warning `rule_source_not_retrieved`). Ответ не блокируется. Это сигнал о пробеле
  retrieval или корпуса, а не о неверной цитате.
- Soft-prompt не даёт гарантии: модель всё ещё может приписать вывод не тому источнику. Post-gen
  filter с заменой на template отложен.

### Защита от LLM-вычисления шкал (v0.8.2)

- Generation prompt получает `patient.age`; system prompt запрещает вычислять и упоминать
  CRB-65, CURB-65, PEWS, GCS и т. д., если их нет в `rule_hits`.
- Retrieval: при `patient_age < 18` или None чанки с CRB-65/CURB-65/PEWS в тексте исключаются
  (`exclude_text_terms`). Взрослым они доступны.
- Post-generation guard: ответ LLM проверяется на шкалы, не подтверждённые `rule_id` из
  `rule_hits`. При срабатывании `summary` заменяется на `template_generate` (`explanation`
  сработавших правил и источники, а не только `rule_id`),
  `requires_review=true`, `usage=null`, в логе warning `llm_hallucinated_score`, в SSE `done` —
  `guard_triggered: true`.
- Default patient: `birth_date: null` для неизвестных `patient_id` и при нечитаемом реестре.
  Возрастные правила не срабатывают, чанки про CRB-65 исключены.
- Тексты `pneumonia-antibiotics-info` и `fever-cough-workup-info` не называют шкалу.

Ограничения:

- При неизвестном возрасте врач не получает CRB-65. Отдельного предупреждения именно о CRB-65
  нет: в клиенте (с фазы 11d) видно «Возраст: неизвестен».
- `token`-события приходят после завершения ответа LLM, «живого» стрима нет.
- Guard знает только список `SCORE_KEYWORDS` (CRB-65, CURB-65, PEWS, GCS, NEWS2, qSOFA) в
  латинском написании; APACHE, NEWS без «2» и «шкала Глазго» словами он не ловит.
- Guard проверяет названия шкал, а не выводы. Текст «показана срочная госпитализация» без
  названия шкалы он пропустит.
- Взрослому с пневмонией и 0 компонентов CRB-65 упоминание шкалы в `summary` тоже приведёт к
  замене на template: hit'а `crb65` нет.

### Ограничения фазы 9

- CRB-65 в фазе 9 был частичным (возраст и АД); закрыто в фазе 10b.
- Извлечение возраста из текста добавлено в v0.9.3 (см. «Text age extraction»).
- При недоступности `ehr_connector` берётся возраст из текста; если его нет — `None`: возрастные
  правила не срабатывают, retrieval получает чанки `population: both`, а если их меньше двух — ещё
  и взрослые; чанки с названиями шкал исключаются. Таймаут EHR 2 с идёт параллельно с
  extraction, поэтому degraded median `/recommend` ~5.0 с (было 7.0 с), max ~7–8 с; при
  работающем сервисе медиана ~4.2 с (разброс — LLM).
- Ребёнок может не получить детский источник, если в корпусе его нет по теме или запрос лексически
  беден: фильтр не добавляет релевантности, а только убирает взрослые чанки.
- `patient_sex` в правилах пока не используется (CRB-65 от пола не зависит).
- Гипертонический криз (≥ 180 / ≥ 120) от возраста не зависит. Детские нормы АД не учитываются.
- Multi-BP из фазы 8 не закрыто: компоненты CRB-65 тоже сопоставляются с любым из измерений.
### Ограничения фазы 10b

- Только CRB-65; CURB-65 (urea) не учитывается.
- Педиатрическая пневмония: из правил пневмонии срабатывает только общий
  `pneumonia-antibiotics-info`; педиатрические шкалы не реализованы.
- CRB-65 при неизвестном возрасте не применяется, и `rule_hits` об этом отдельно не сообщают.
- `respiratory_rate` извлекается только при явном числе в тексте; «одышка» — это `dyspnea`.
- `confusion` — бинарный факт; степень нарушения сознания (шкала Глазго) не извлекается.
- Неизмеренный показатель не отличается от нормального: балл 0 или 1 при отсутствии ЧДД, АД или
  сведений о сознании — это нижняя оценка.

### Ограничения фазы 10c

- Теги `population` проставлены вручную по клиническому смыслу. Для нового чанка тег нужно задать
  вручную; чанк без тега считается `both` и виден всем. Авто-разметка по словам «детск»/«взросл»
  не делается: она ненадёжна.
- Фраза «госпитализация» в `summary` ребёнка с тяжёлой пневмонией допустима; `verify.py` запрещает
  только взрослую формулировку «критерии госпитализации» и CRB-65.
- Возраст неизвестен — см. «Unknown-age fallback».

### Ограничения фазы 10d

- Порог fallback 0.5 эмпирический (см. «Unknown-age fallback»); на другом корпусе или модели
  может потребоваться перенастройка.
- Расширение идёт только на взрослые чанки. Ребёнок без возраста и в FHIR, и в тексте может
  получить взрослые рекомендации с предупреждением.
- Извлечение возраста из текста сделано в фазе 10e; педиатрические шкалы — нет.
- Отдельный показ `expanded_search` в клиенте добавлен в фазе 11d.
- При разделении чанков не перенесены: у парацетамола — гиперчувствительность, алкоголь, низкая
  масса тела, комбинированные препараты; у ибупрофена — сердечная и печёночная недостаточность,
  бронхоспазм на НПВП; у астмы — пиковая скорость выдоха и «немое лёгкое».
- Расхождение названий в `rules_v1.json` и корпусе устранено в v0.9.4 (см. «Rule→source
  attribution»).

### Ограничения фазы 10e

- Pediatric PEWS / pediatric CRB не реализованы (отдельная фаза 10h/11, если педиатрия в целевой
  аудитории).
- Атрибуция источников — soft-prompt, не гарантия; post-gen filter отложен.
- «Около 5 лет», «5-6 лет», «до года» могут извлекаться неточно (зависит от LLM). Тестами
  покрыты основные шаблоны.
- Возраст из текста, которому доверяет код, извлечён LLM: при неизвестном `patient_id` он
  включает и взрослые правила («пациент 70 лет» → компонент CRB-65 «65»). Из нескольких возрастов
  в тексте берётся первый.
- Расхождение FHIR и текста (`age_conflict`) с фазы 11d показывается в клиенте, но без самого
  значения из текста: его нет в метаданных ответа.

### Ограничения фазы 10f

- Детский источник для `fever-derived` описывает общий симптом, а не оценку тяжести: педиатрические
  шкалы (Yale Observation Scale, PEWS) не реализованы — фаза 10h/11.
- Срабатывание `fever-prolonged-info` у детей и пропуск тем без своего правила (кашель,
  парацетамол) исправлены в v0.9.5.
- Прямой `/search` по «пневмония, кашель, температура 38.5» с порогом 0.40 и 0.55 чанк пневмонии
  не возвращает (по ранжированию он третий); добор работает только в gateway.
- Оговорка о возрасте из текста — soft-prompt, не гарантия.

### Ограничения фазы 10g

Первые два пункта (длительность и чанк о Кавасаки) закрыты в фазе 10h.

- `fever-child-info` общее для всех детских возрастов: длительность лихорадки из текста не
  извлекается, поэтому «≥ 5 дней» (Кавасаки) и возрастные пороги оценивает врач. LLM может
  неверно истолковать отсутствие длительности как неприменимость критерия. Извлечение
  длительности — фаза 10h.
- Болезнь Кавасаки есть только в тексте правила: в `fever-child-001` её нет, хотя LLM ссылается для
  неё на «Лихорадка у детей». Дополнить чанк и повторить ingest — фаза 10h.
- Добор по фактам покрывает только `cough`, `dyspnea`, `paracetamol`, `ibuprofen`, `aspirin`.
  Другие факты без правил (например, боль в груди или диагноз ОРВИ) зависят от основного запроса.
- `aspirin-reye-info` срабатывает и у взрослых («противопоказан детям до 15 лет»). Гейт по
  возрасту или переформулировка — фаза 10h.

### Ограничения фазы 10h

Пункты о напоминании без длительности, лихорадке без цифры, «неприменимо по возрасту» и возрасте
«0» закрыты или пересмотрены в фазе 10i.

- `cough_duration_days` не извлекается — только `fever_duration_days`. Хронический кашель
  (> 3 недель) — отдельная фаза.
- «Несколько дней» без числа не извлекается.
- Без названной длительности напоминания о болезни Кавасаки в ответе нет вовсе: правило молчит.
- `fever_present` выводится только из измеренной температуры ≥ 38.0: «лихорадит 7 дней» без
  цифры, как и 37.5 °C на жаропонижающих, не включают ни одно правило о лихорадке.
- Критерии неполной формы Кавасаки у младенцев есть только в чанке, отдельного правила нет.
- Запрет «неприменимо» — soft-prompt, не гарантия; post-gen guard отложен. Модель всё ещё пишет,
  что порог 3–36 месяцев «неприменим по возрасту», когда возраст известен.
- Для ребёнка младше года `patient_age` = 0, и оговорка о возрасте из текста показывает «0».

### Ограничения фазы 10i

- `fever-from-symptom` зависит от extraction: если LLM не извлекла `fever`, правило молчит.
- Предупреждение «уточнить длительность» появляется при любой детской лихорадке без числа дней —
  возможен шум в первые часы болезни; safety net здесь важнее.
- Давность и динамика не различаются: «лихорадки сейчас нет, но была» модель может извлечь и как
  `present`, и как `absent`.
- Факт `fever` present включает `fever_present`, даже если названа температура ниже 38.0
  («лихорадит, утром 37.2»): слово врача важнее одного измерения.

### Ограничения фазы 10j

- Pediatric PEWS не реализован (defer).
- Хронический кашель: граница «3 недели» (> 21 дня) — по клиническим рекомендациям. У детей часто
  используется «> 3–4 недель» — в чанке указано, в правиле строго > 21.
- `aspirin-reye-info` при `patient_age` = None не срабатывает (возраст не подтверждён).
  Консервативно: без возраста pediatric-напоминание не показывается.

## Authentication (phase 6b)

`POST /recommend`, `POST /recommend/stream`, `GET /patients`, `GET /patient/{patient_id}`,
`GET /events`, `POST /event` и `POST /extract` требуют JWT. `GET /health` открыт у всех сервисов —
его используют мониторинг и `scripts/verify.py`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `AUTH_REQUIRED` | `true` | `true` — без валидного Bearer сервис отвечает 401; `false` — локальная отладка без логина, actor=`anonymous` |
| `JWT_SECRET` | `dev-secret` / значение из `.env` | общий секрет identity, gateway, ehr_connector, audit и extraction |
| `ALLOW_REGISTRATION` | `false` (в `.env.example` — `true`) | `false` — `POST /auth/register` отвечает 403 |

- Identity выдаёт JWT HS256: claims `sub` (user_id), `email`, `iat`, `exp` (24 часа). Секрет — `JWT_SECRET`.
- Gateway, ehr_connector, audit и extraction проверяют подпись **локально** (`shared/auth_dep.py`) и не ходят в identity на каждый запрос. Так запрос не зависит от доступности identity.
- `POST /auth/register` закрыт (`ALLOW_REGISTRATION`, default false). Пользователи через CLI `services/identity/scripts/create_user.py`.
- `GET /events` (audit `:8006`) требует Bearer JWT. Фильтрация по `actor_id`: врач видит только свои events (в single-user десктопе — все свои; в clinic-mode фильтр по роли отложен до 11b OPA).
- `POST /event` (audit `:8006`) требует Bearer JWT (gateway пробрасывает `Authorization`).
- `POST /extract` (extraction `:8001`) требует Bearer JWT. Gateway пробрасывает `Authorization` через runtime context (как в `node_load_patient`).
- В audit событие `recommendation_completed` пишет `actor_id` = `user_id` из токена, `email` и `request_id` в payload.
- Каждый `/recommend` и `/recommend/stream` получает свой `thread_id=uuid4()`: граф stateless, events одного запроса не склеиваются со следующим.
- Клиент при старте показывает экран входа. Токен хранится в системном keyring (`cdss` / `jwt`); если keyring недоступен — только в памяти процесса. Все вызовы `recommend` / stream / audit отправляют `Authorization`. Ответ 401 сбрасывает сессию и возвращает к логину.
- Ручная проверка:

```bash
# без токена → 401
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8000/recommend \
  -H "Content-Type: application/json" \
  --data-binary "{\"patient_id\":\"00000000-0000-0000-0000-000000000001\",\"text\":\"test\"}"

# логин
curl -s -X POST http://127.0.0.1:8008/auth/login \
  -H "Content-Type: application/json" \
  --data-binary "{\"email\":\"doctor@example.com\",\"password\":\"secret\"}"

# с токеном → 200
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8000/recommend \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  --data-binary "{\"patient_id\":\"00000000-0000-0000-0000-000000000001\",\"text\":\"test\"}"
```

В PowerShell удобнее `curl.exe` и переменная `$TOKEN`.

- Отладка без логина: `AUTH_REQUIRED=false` в `.env`, затем перезапуск gateway. `verify.py` при этом пропускает проверку 401 и всё равно пытается залогиниться.
- `/docs` и `/openapi.json` в dev открыты. В prod закройте их на reverse proxy (basic auth / deny) или отключите.
- Выход: кнопка «Выйти» удаляет токен из keyring и завершает приложение. Следующий запуск снова покажет экран входа.
- В логах gateway пишется `user_id`, полный JWT не логируется.

### Production hardening (11d-fix-2)

- `ALLOW_REGISTRATION=false`: `POST /auth/register` отвечает `403`, в лог пишется только домен email.
  `POST /auth/login` работает как раньше. `.env.example` ставит `true` — это настройка для разработки,
  в production замените на `false`.
- Значение применяется только при пересоздании контейнера: `docker compose up -d identity`
  (`restart` оставит прежнее).
- Пользователей при закрытой регистрации создаёт CLI (пароль от 8 символов):

  ```bash
  docker compose run --rm identity python services/identity/scripts/create_user.py \
    --email doctor@clinic.by --password "..." --name "Иванов И.И."
  ```

  Пароль в аргументе попадает в историю shell: очистите её или выдайте временный пароль осознанно
  (смены пароля пока нет). Кнопка «Регистрация» в клиенте при этом показывает отказ сервера.
- `verify.py` и `integration_llm` регистрируют пользователей сами, им нужен
  `ALLOW_REGISTRATION=true`.
- `GET /patient/{patient_id}` требует Bearer JWT, как `/patients`. Gateway берёт заголовок врача из
  запроса и передаёт его в `node_load_patient` через runtime context LangGraph, а не через state:
  state сохраняется в checkpointer.

### Ограничения фазы 11d-fix-3

- Фильтр audit по `actor_id` — простой (`WHERE actor_id = user_id`). Роли (doctor видит всех
  пациентов в клинике, nurse — ограниченно) отложены до 11b OPA.
- Token revocation: удалённый пользователь имеет до 24h окно (expiry JWT). Отложено до 11b
  (blacklist/Redis).
- Checkpointer: `thread_id=uuid4()` на каждый запрос. Многоходовых бесед (multi-turn) нет — CDSS
  stateless. Если понадобится диалог с пациентом — отдельная фаза (`thread_id=patient_id` + явный
  reset events). MemorySaver хранит прошлые треды до перезапуска процесса gateway.
- Прямой `POST /extract` с валидным JWT по-прежнему не маскирует PII: маскирование стоит в gateway.

Что **не** закрыто — исправить до работы с реальными данными:

- Остальные внутренние сервисы (`rules`, `retrieval`, `terminology`, `policy`) и qdrant без
  аутентификации.
- Все порты опубликованы на `0.0.0.0`. Клиенту по сети нужны gateway, identity, ehr_connector
  (список пациентов) и audit (вкладка «Аудит»); остальное наружу публиковать не нужно (индикаторы
  их `/health` в клиенте станут серыми).
- `JWT_SECRET` из `.env.example` заменить: зная секрет, можно выписать себе токен.

Отложено до фазы 11b (OPA):

- Токены удалённых пользователей не отзываются и действуют до истечения (24 ч).
- Ролей (doctor / admin / nurse) нет: любой аутентифицированный пользователь может всё.
- Admin-эндпоинтов для управления пользователями (list / delete) нет — только CLI.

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
или запросы падают, проверьте `docker compose ps` и `curl http://127.0.0.1:8000/health`.
Подробности — в `client/README.md`.

## Проверка

```bash
curl http://127.0.0.1:8000/health   # gateway
curl http://127.0.0.1:8001/health   # extraction
curl http://127.0.0.1:8002/health   # rules
curl http://127.0.0.1:8003/health   # retrieval
curl http://127.0.0.1:8004/health   # terminology
curl http://127.0.0.1:8005/health   # ehr_connector
curl http://127.0.0.1:8006/health   # audit
curl http://127.0.0.1:8007/health   # policy
curl http://127.0.0.1:8008/health   # identity
```

Ожидаемый ответ: `{"service":"<name>","status":"ok","checks":{},"version":"0.1.0"}`
(у `retrieval` в `checks` есть `qdrant` и `collection`, у `rules` — `ruleset_loaded` и
`rules_count`, у `ehr_connector` — `patients_loaded` и `count`).

Состояние инфраструктуры: `docker compose ps` (postgres и qdrant должны быть `healthy`).

Сквозная проверка всего стека (нужен запущенный `docker compose up`) — только из `.venv`, не из системного Python:

```bash
source .venv/bin/activate  # Windows: .venv\Scripts\activate
python scripts/verify.py
```

```powershell
.\.venv\Scripts\python.exe scripts\verify.py
```

Нужен dev-режим: `ALLOW_REGISTRATION=true` в `.env` (скрипт регистрирует тестовых пользователей).

Если `httpx` не установлен (типичный случай — системный Python), guard печатает в stderr `ERROR: httpx not found. Run from .venv: …` с командами активации и завершается с кодом 1 без traceback. При `AUTH_REQUIRED=true` скрипт проверяет 401 без токена, логинится и убеждается, что audit пишет `actor_id` пользователя.

### Как запускать тесты

Backend-тесты живут в `tests/backend/`, клиентские — в `tests/client/`. Образ gateway ставит `[dev]` (pytest), каталог `tests/` монтируется в контейнер.

В контейнере (backend, без сети к LLM):

```bash
docker compose run --rm gateway pytest tests/backend/ -v
```

На хосте (клиент, без GUI):

```bash
source .venv/bin/activate  # или .venv\Scripts\activate на Windows
pytest tests/client/ -v
```

Integration LLM (реальный DeepSeek, нужен `DEEPSEEK_API_KEY`):

```bash
docker compose run --rm gateway pytest tests/backend/ -m integration_llm -v
```

По умолчанию маркер `integration_llm` отключён (`addopts` в `pyproject.toml`).

## Разработка и troubleshooting

### Автоперезагрузка сервисов

В `docker-compose.yml` uvicorn запущен с `--reload --reload-dir services --reload-dir shared`:
правки `tests/`, `scripts/` и `migrations/` не перезапускают сервисы, в том числе retrieval с
моделью эмбеддингов (после его перезапуска первые поиски могут идти дольше таймаута gateway 15 с).
Правки `services/` и `shared/` по-прежнему перезапускают все сервисы.

`--reload-exclude 'tests/*'` не используется: под этот glob не попадают вложенные файлы вроде
`tests/backend/test_canonical.py`.

После `git pull` на другой машине выполните `docker compose up -d`, а не `restart`: новые команды
(например, `--reload-dir`) и переменные из `.env` применяются только при пересоздании контейнера.

- `docker compose restart identity` **не** применяет новый `.env`. После правок `.env` —
  `docker compose up -d identity` (пересоздание контейнера).
- После `git pull` — `docker compose up -d`, не `restart`.

### Сбои verify.py

- `502` от `/recommend` — обычно таймаут DeepSeek (`LLM_TIMEOUT_SECONDS`, 30 с). Сбой временный,
  повторите прогон. Настройки reload от него не защищают.
- `RemoteProtocolError` возможен, если во время прогона сервис перезагружается после правки `.py` в
  `services/` или `shared/`. Дождитесь, пока все `/health` отвечают, и запустите заново.

### Очистка тестовых пользователей

`verify.py` и smoke-прогоны регистрируют пользователей в identity.

```bash
# dry-run (по умолчанию): только список smoke-* и verify-*
docker compose run --rm identity python scripts/cleanup_test_users.py
# удалить
docker compose run --rm identity python scripts/cleanup_test_users.py --apply
# другие префиксы: pytest- оставляет integration_llm, остальные — ручные прогоны
docker compose run --rm identity python scripts/cleanup_test_users.py \
  --prefix pytest- --prefix measure- --prefix diag- --prefix gui-   # затем --apply
```

`--prefix` **заменяет** список по умолчанию, а не дополняет его. Удаляются только адреса на доменах
`example.com` / `test.com` (другой список — `--domain`, тоже заменяет). Удаление необратимо, записи
audit не меняются. Префикс без дефиса шире, чем кажется (`pc` совпадёт и с `pcook@test.com`):
сначала смотрите dry-run.

## Известные ограничения

### Windows / Docker Desktop: localhost и IPv6

Docker Desktop на Windows пробрасывает порты только на IPv4. В PowerShell 5.1 (и в некоторых других оболочках) localhost сначала резолвится в ::1 и ждёт ~21 с, прежде чем откатиться на 127.0.0.1. Если запросы из PowerShell идут ~20 с при живом бэкенде — используйте 127.0.0.1 вместо localhost. Python/httpx откатывается на IPv4 почти мгновенно, поэтому клиент CDSS и verify.py не страдают.
Все примеры в README и base_url в client/api.py уже используют 127.0.0.1.

## История версий

- v0.6.2 — fix: гипертонический криз = SBP ≥ 180 OR DBP ≥ 120 (в v0.6.1 требовались оба значения).
- v0.6.3 — fix: `hypertensive-urgency` = (SBP ≥ 160 OR DBP ≥ 100) вне диапазона криза (в v0.6.2 требовались оба значения).

- v0.7 — фаза 9: FHIR Patient из реестра, CRB-65 partial, age-aware retrieval.
- v0.7.1 — fix: `exclude_source_terms` применяется до порога (в v0.7 ребёнок мог остаться без
  детского источника); overfetch `top_k * 5`; таймаут `ehr_connector` 2 с.
- v0.7.2 — fix: `node_load_patient` параллельно с `node_extract`; degraded median `/recommend`
  при недоступном EHR ~5 с вместо 7 с.
- v0.8 — фаза 10b: полный CRB-65 (извлечение ЧДД и спутанности, DSL `count`, 4 derived и 2 score
  правила вместо 3 частичных); 17 правил, ruleset 0.9.1.
- v0.8.1 — fix: CRB-65 только для взрослых (`patient_age` ≥ 18), компоненты только при пневмонии;
  тест параллельности проверяет перекрытие интервалов, а не абсолютное время; ruleset 0.9.2.
- v0.8.2 — защита от LLM-вычисления шкал: возраст в промпте, `exclude_text_terms`,
  post-generation guard с буферизацией стрима, default patient без `birth_date`; ruleset 0.9.3.
- v0.9 — фаза 10c: теги `population` на чанках и фильтр `include_population`, нейтральные по
  возрасту тексты правил, информативный fallback-шаблон; ruleset 0.9.4.
- v0.9.1 — фаза 10d: парацетамол, ибупрофен и астма разделены по возрасту, добавлен
  `pneumonia-child-001` (24 чанка), расширение поиска при неизвестном возрасте
  (`expanded_search`).
- v0.9.2 — fix фазы 10d: fallback при неизвестном возрасте ещё и по `top_score < 0.5`;
  в `asthma-adult-001` исправлена доза сальбутамола через небулайзер (2,5–5 мг).
- v0.9.3 — фаза 10e: возраст из текста как fallback к FHIR (`age_source`, `age_conflict`),
  `RuleHit.sources`, soft-prompt атрибуции и диагностика `rules_with_missing_sources`.
- v0.9.4 — фаза 10f: `sources` правил совпадают с корпусом (без алиасов), добор источника
  сработавшего правила, `fever-child-001` (25 чанков), пометка возраста из текста; ruleset 0.9.5.
- v0.9.5 — фаза 10g: `fever-prolonged-info` только для взрослых, новое `fever-child-info`, добор
  источников по фактам; 18 правил, ruleset 0.9.6.
- v0.9.6 — фаза 10h: `fever_duration_days`, `fever-child-age-3mo` (critical) отделено от
  `fever-child-info`, новое `fever-child-kawasaki` и чанк `fever-child-kawasaki-001` (26 чанков);
  20 правил, ruleset 0.9.7.
- v0.9.7 — фаза 10i: лихорадка по симптому (`fever-from-symptom`), предупреждение о неизвестной
  длительности у детей, DSL `not_exists`, возраст младше года в месяцах; 23 правила, ruleset 0.9.8.
- v0.10 — фаза 11a: маскирование PII (Presidio + русские recognizers) перед extraction LLM,
  `pii_stats` в audit.
- v0.10.1 — фаза 11a fix: fail-closed (503) при ошибке Presidio; фамилии на -ко/-ич/-ых/-их рядом с
  именем, ФИО с отчеством без учёта регистра.
- v0.10.2 — фаза 11a fix 2: `POST /recommend/stream`, GET-эндпоинты с `text` в query удалены,
  клиент показывает `detail` из ответа.
- v0.10.3 — ruff cleanup: форматирование и безопасные исправления, без изменения поведения.
- v0.10.4 — фаза 11d: метаданные клинического контекста в `Recommendation` и SSE `done`,
  `GET /patients`, выбор пациента и панель «Контекст пациента» в клиенте.
- v0.10.5 — fix фазы 11d: `GET /patients` только с Bearer JWT (`shared/auth_dep.py`), reload только
  по `services/` и `shared/`, `scripts/cleanup_test_users.py`.
- v0.10.6 — регистрация закрыта по умолчанию (`ALLOW_REGISTRATION`), CLI `create_user.py`,
  `GET /patient/{id}` только с Bearer JWT, `--prefix` / `--domain` в очистке пользователей.
- v0.10.7 — фаза 11d-fix-3: Bearer JWT на audit `/events` и `/event` (фильтр по `actor_id`),
  на extraction `/extract`; `thread_id=uuid4()` на каждый запрос рекомендации.
- v0.10.8 — фаза 10j: `aspirin-reye-info` только при `patient_age` < 18; извлечение
  `cough_duration_days`; правила `cough-chronic-adult` / `cough-chronic-child`; 25 правил,
  ruleset 0.9.9, 28 чанков.

## Структура проекта

- `shared/` — общий код сервисов: настройки (`settings.py`), схемы (`schemas.py`), HTTP-клиент с retry (`clients.py`),
  JSON-логирование structlog (`logging.py`), async-подключение к БД (`db.py`).
- `migrations/`, `alembic.ini` — миграции Alembic (audit_event, app_user, role, user_role).
- `services/` — микросервисы (FastAPI), по одному на папку: gateway, extraction, rules, retrieval,
  terminology, ehr_connector, audit, policy, identity.
- `client/` — десктоп-клиент на PySide6 (`pip install -e ".[client]"`).
- `data/` — локальные данные; `data/guidelines/` — курируемый корпус для retrieval (в git);
  `data/rules/` — JSON DSL экспертных правил (в git); `data/patients.json` — тестовый реестр
  пациентов (в git).
- `scripts/` — вспомогательные скрипты.
- `Dockerfile` — единый образ для всех сервисов; `docker-compose.yml` — запуск сервисов, postgres и qdrant.
